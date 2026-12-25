"""Async Waven API client used by the Home Assistant integration.

Thin network layer over the endpoints verified against ``backend/app/routers``:

  * ``GET  /api/v1/user``                   — validate key, read tier + quota
  * ``GET  /api/v1/voice-gallery``          — list cloned voices
  * ``GET  /api/v1/voices``                 — stock Kokoro catalogue
  * ``GET  /api/v1/usage/ha-audit``         — server HA audit + per-key cap
  * ``POST /api/v1/generate`` (multipart)   — TTS → ``{file: /api/v1/audio/...}``
  * ``GET  /api/v1/audio/{uid}/{name}``     — fetch the rendered audio bytes
  * ``WS   /api/v1/stt/transcribe/stream``  — streaming STT
  * ``POST /api/v1/stt/transcribe`` (multipart) — batch STT (``waven.transcribe``)

All request-building and audio conversion lives in the pure helpers
(``routing.py``, ``audio_util.py``); this module adds only aiohttp, auth
headers, retries and error mapping. It is the one integration module that
talks to Waven over aiohttp (which Home Assistant bundles); ``services.py``
uses aiohttp only to download ``waven.transcribe`` media, without Waven headers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import AsyncIterable, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TypeVar

import aiohttp

from . import audio_util
from .const import (
    DEFAULT_SPEECH_SPEED,
    CONSENT_URL,
    DEFAULT_STT_LANGUAGE,
    ERROR_MODEL_RETIRED,
    PATH_GENERATE,
    PATH_HA_AUDIT,
    PATH_STT_BATCH,
    PATH_STT_STREAM,
    PATH_USER,
    PATH_VOICE_GALLERY,
    PATH_VOICES,
    RETENTION_HEADER,
    SOURCE_HEADER,
    SOURCE_VALUE,
    STT_MODE_ACCURATE,
    STT_MODE_AUTO,
    STT_MODE_FAST,
    STT_WS_FORMAT,
)
from .routing import (
    Account,
    GalleryVoice,
    TtsSelection,
    parse_account,
    parse_gallery,
    parse_stock_voices,
)

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

# Tight-ish timeouts: HA voice is interactive. A stuck request should fail fast
# so Assist ends the run with a `tts-failed`/empty-transcript instead of hanging
# the pipeline (spec §8) — a fast silence beats a wedged one.
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=10)

# Batch STT (`waven.transcribe`) is not interactive and its body can be up to
# 25 MiB, so the 30 s Assist budget above would kill any upload over a slow
# uplink (25 MiB at 1 Mbit/s is ~210 s) before the backend even starts
# transcribing. The total budget scales with the upload: a fixed allowance
# for connect + queueing + a short clip, plus one second per
# `_STT_BATCH_BYTES_PER_SECOND`. That rate is deliberately low (≈ 256 kbit/s)
# because it has to cover the upload AND transcription of that much audio,
# with no bytes flowing back while the model runs (so a `sock_read` timeout
# alone would also be wrong). 25 MiB → 60 + 800 = 860 s.
_STT_BATCH_BASE_SECONDS = 60.0
_STT_BATCH_BYTES_PER_SECOND = 32 * 1024


def batch_stt_timeout(size_bytes: int) -> aiohttp.ClientTimeout:
    """Total budget for one batch-STT POST of ``size_bytes``."""
    total = _STT_BATCH_BASE_SECONDS + max(0, size_bytes) / _STT_BATCH_BYTES_PER_SECOND
    return aiohttp.ClientTimeout(total=total, connect=10)


# Backoff between the two attempts of a retried leg (see `_retry_once`).
_RETRY_BACKOFF_SECONDS = 0.25

# Failures that provably happen BEFORE a byte of the request is written: DNS,
# connection refused/reset during connect, TLS handshake, and the connect-phase
# timeout. Only these make it safe to replay a billable POST — anything later
# (a read timeout, a dropped connection, a 5xx from the edge) can arrive after
# the backend already synthesised and charged for the request.
_NOT_SENT_ERRORS: tuple[type[BaseException], ...] = (aiohttp.ClientConnectorError,)
_ConnectionTimeoutError = getattr(aiohttp, "ConnectionTimeoutError", None)
if _ConnectionTimeoutError is not None:  # aiohttp >= 3.10
    _NOT_SENT_ERRORS = (*_NOT_SENT_ERRORS, _ConnectionTimeoutError)

# --- WebSocket timeouts ------------------------------------------------------
# `ws_connect(timeout=...)` does NOT take a ClientTimeout: since aiohttp 3.10 a
# ClientTimeout passed here is funnelled through a deprecation branch that reads
# only its `total` as the *close* timeout, leaving `ws_receive` unset. The
# receive budget we actually want then never applies — a backend that answers
# pings but stops sending frames hangs `async for msg in ws` forever — and the
# eventual close() raises a swallowed TypeError, so every stream reports close
# code 1006. The correct type is `aiohttp.ClientWSTimeout`.
#
# HA 2025.1 (our hacs.json floor) ships aiohttp 3.11.x, so ClientWSTimeout is
# always present at runtime; the getattr guard only keeps an older aiohttp in a
# bare test environment working, where the pre-3.10 signature took a bare float
# receive timeout.
_WS_RECEIVE_TIMEOUT_SECONDS = 60.0
_WS_CLOSE_TIMEOUT_SECONDS = 10.0
_ClientWSTimeout = getattr(aiohttp, "ClientWSTimeout", None)
if _ClientWSTimeout is not None:
    _WS_TIMEOUT: object = _ClientWSTimeout(
        ws_receive=_WS_RECEIVE_TIMEOUT_SECONDS,
        ws_close=_WS_CLOSE_TIMEOUT_SECONDS,
    )
else:  # pragma: no cover - aiohttp < 3.10, below every supported HA release
    _WS_TIMEOUT = _WS_RECEIVE_TIMEOUT_SECONDS


class WavenError(Exception):
    """Base error for all Waven API failures."""


class WavenAuthError(WavenError):
    """Invalid API key, or the account is disabled (HTTP 401/403, WS 4001/4003,
    or a WS handshake the server refused with HTTP 401/403)."""


class WavenScopeError(WavenError):
    """The key is valid but lacks a scope this call needs (HTTP 403
    ``insufficient_scope``, WS 4003 ``insufficient_scope: …``).

    Deliberately NOT a :class:`WavenAuthError`: re-authenticating with the
    same key cannot fix it, so mapping it to reauth traps the user in a loop.
    The fix is a key minted with the listed scopes.
    """

    def __init__(
        self, message: str = "", required_scopes: list[str] | None = None
    ) -> None:
        self.required_scopes: list[str] = list(required_scopes or [])
        if not message:
            needed = ", ".join(self.required_scopes) or "a scope this request needs"
            message = f"This Waven API key is missing the required scope: {needed}"
        super().__init__(message)


class WavenQuotaError(WavenError):
    """Server-side usage limit hit (HTTP 402/429, WS 1008)."""


class WavenHouseholdCapError(WavenQuotaError):
    """The calling key's UTC-day household cap is exhausted."""


class WavenConsentError(WavenError):
    """Account hasn't accepted the current ToS/Privacy (HTTP 428
    ``consent_required``, or WS close 1008 with reason ``consent_required``).
    TTS (`/generate`), batch STT (`/transcribe`) and the streaming-STT
    WebSocket all gate on consent. Surfaced so the integration can send the
    user to :data:`CONSENT_URL` rather than reporting a usage limit."""

    def __init__(self, message: str = "", missing: list[str] | None = None) -> None:
        self.consent_url = CONSENT_URL
        self.missing: list[str] = list(missing or [])
        super().__init__(
            message
            or "This Waven account hasn't accepted the current Terms of Service "
            f"and Privacy Policy. Accept them at {CONSENT_URL}, then retry."
        )


class WavenModelRetiredError(WavenError):
    """The server retired the requested model (HTTP 400 ``model_retired``).

    Raised when an older client asks for an engine the backend no longer runs
    (OmniVoice, replaced by Chatterbox). Retrying cannot help and neither can
    reauth: the fix is updating this integration.
    """


class WavenSyncLimitError(WavenError):
    """The request is too long for the synchronous route (HTTP 422 refused
    before any work, or 504 cancelled at the server's ~90 s budget, error
    code ``use_async`` / ``sync_limit_exceeded``). Nothing was billed.

    Deliberately NOT a :class:`WavenConnectionError`: the server is
    reachable and answered; retrying the same audio/text cannot help. The
    fix is a shorter clip or message.
    """


class WavenConnectionError(WavenError):
    """Network failure, timeout, or a 5xx the retry didn't recover."""


class WavenRequestNotSentError(WavenConnectionError):
    """The connection failed before the request was sent (DNS, connect,
    TLS, connect timeout). The only failure a non-idempotent POST may replay."""


@dataclass
class TtsResult:
    """Rendered speech returned by :meth:`WavenClient.async_generate_tts`.

    Attributes:
        extension (str): The requested container (wav/mp3/ogg), echoed, not sniffed.
        audio (bytes): The complete downloaded clip.
        duration_seconds (float): Server-reported duration (0.0 when absent); the
            TTS entity records it as local cap usage.

    """

    extension: str
    audio: bytes
    duration_seconds: float


@dataclass
class SttResult:
    """A final transcript from :meth:`WavenClient.async_stream_stt` or the batch call.

    Attributes:
        text (str): Final transcript; empty when nothing was recognised.
        audio_seconds (float): Billable audio: f32le bytes sent (stream) or the
            server's ``audio_duration_seconds`` (batch).
        model (str | None): Batch: reported model, else the requested one; stream: None.

    """

    text: str
    audio_seconds: float
    model: str | None = None


class WavenClient:
    """Stateless-ish client. One per config entry; reuses HA's shared aiohttp
    session so connection pooling and DNS caching are handled by HA."""

    def __init__(self, session: aiohttp.ClientSession, api_key: str, host: str) -> None:
        self._session = session
        self._api_key = api_key
        self._host = host.rstrip("/")

    # --- helpers -------------------------------------------------------------
    def _headers(self, retain_audio: bool = True) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            SOURCE_HEADER: SOURCE_VALUE,
        }
        if not retain_audio:
            headers[RETENTION_HEADER] = "false"
        return headers

    @property
    def _ws_base(self) -> str:
        if self._host.startswith("https://"):
            return "wss://" + self._host[len("https://") :]
        if self._host.startswith("http://"):
            return "ws://" + self._host[len("http://") :]
        return self._host

    @staticmethod
    def _error_code(body: str) -> tuple[str | None, dict]:
        """``(code, context)`` from either backend error envelope.

        ``WavenAPIError`` sends ``{"detail": "<msg>", "error": {"code": …}}``;
        ``raise_api_error`` sends ``{"detail": {"error": "<code>", …}}``. The
        older draft's top-level ``error_code`` is accepted as well.
        """
        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            return None, {}
        if not isinstance(payload, dict):
            return None, {}
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            return error["code"], error
        detail = payload.get("detail")
        if isinstance(detail, dict) and isinstance(detail.get("error"), str):
            return detail["error"], detail
        if isinstance(payload.get("error_code"), str):
            return payload["error_code"], payload
        return None, {}

    @staticmethod
    def _error_text(status: int, body: str) -> str:
        """Human text for an error body: the backend's string ``detail`` when
        there is one, a sentence instead of a proxy's HTML error page (e.g.
        Cloudflare's 524 after its 100 s origin timeout), else the body."""
        try:
            payload = json.loads(body) if body else None
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            detail = payload.get("detail")
            if isinstance(detail, str) and detail:
                return detail[:300]
            if isinstance(detail, dict) and isinstance(detail.get("message"), str):
                return detail["message"][:300]
        head = body.lstrip()[:512].lower()
        if head.startswith(("<!doctype", "<html")) or "<body" in head:
            if status in (504, 522, 524):
                return "the server took too long to respond"
            return "the server returned an error page"
        return body[:200]

    @classmethod
    def _raise_for_status(cls, status: int, body: str = "") -> None:
        code, context = cls._error_code(body) if status >= 400 else (None, {})
        if code in ("use_async", "sync_limit_exceeded"):
            raise WavenSyncLimitError(
                f"Too long for Waven to process in one request ({status}): "
                f"{cls._error_text(status, body)}"
            )
        if status == 429 and code == "household_daily_cap":
            raise WavenHouseholdCapError("Household daily voice cap reached (UTC day)")
        if status == 403 and code == "insufficient_scope":
            scopes = context.get("required_scopes")
            raise WavenScopeError(
                required_scopes=[str(s) for s in scopes]
                if isinstance(scopes, list)
                else None
            )
        if status in (401, 403):
            raise WavenAuthError(f"Authentication failed ({status}): {body[:200]}")
        if status == 428:
            missing = context.get("missing")
            raise WavenConsentError(
                missing=[str(m) for m in missing] if isinstance(missing, list) else None
            )
        if status in (402, 429):
            raise WavenQuotaError(f"Usage limit reached ({status}): {body[:200]}")
        if status == 400 and code == ERROR_MODEL_RETIRED:
            raise WavenModelRetiredError(
                "Waven retired the requested voice model. Update the Waven "
                f"integration to the latest release: {body[:200]}"
            )
        if status >= 500:
            raise WavenConnectionError(
                f"Server error ({status}): {cls._error_text(status, body)}"
            )
        if status >= 400:
            raise WavenError(
                f"Request failed ({status}): {cls._error_text(status, body)}"
            )

    # --- account / voices ----------------------------------------------------
    async def async_validate(self, retain_audio: bool = True) -> Account:
        """``GET /api/v1/user`` — also the config-flow key validator. Raises
        :class:`WavenAuthError` on a bad key."""
        try:
            async with self._session.get(
                f"{self._host}{PATH_USER}",
                headers=self._headers(retain_audio),
                timeout=_HTTP_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    self._raise_for_status(resp.status, await resp.text())
                data = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise WavenConnectionError(f"Could not reach Waven: {err}") from err
        return parse_account(data)

    async def async_list_voices(self, retain_audio: bool = True) -> list[GalleryVoice]:
        """``GET /api/v1/voice-gallery`` — the user's cloned voices. Returns an
        empty list (never raises) on transient errors so the picker degrades to
        stock-voices-only rather than blocking the options flow.

        Takes ``retain_audio`` for the same reason every other call does: the
        privacy copy promises the opt-out header on *every* request, so the
        household's preference must reach the header builder here too, not
        only on the calls that move audio.
        """
        try:
            async with self._session.get(
                f"{self._host}{PATH_VOICE_GALLERY}",
                headers=self._headers(retain_audio),
                params={"limit": "200"},
                timeout=_HTTP_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug("voice-gallery list returned %s", resp.status)
                    return []
                return parse_gallery(await resp.json())
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug("voice-gallery list failed: %s", err)
            return []

    async def async_list_stock_voices(
        self, retain_audio: bool = True
    ) -> tuple[dict[str, str], ...] | None:
        """``GET /api/v1/voices`` — the stock Kokoro catalogue. ``None`` (never
        raises) when it is unreachable or unusable, so callers keep their
        cached roster or the bundled :data:`KOKORO_VOICES` fallback."""
        try:
            async with self._session.get(
                f"{self._host}{PATH_VOICES}",
                headers=self._headers(retain_audio),
                timeout=_HTTP_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug("voice catalogue returned %s", resp.status)
                    return None
                return parse_stock_voices(await resp.json())
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            _LOGGER.debug("voice catalogue unavailable: %s", err)
            return None

    async def async_fetch_ha_audit(
        self,
        from_: datetime | None = None,
        to_: datetime | None = None,
        retain_audio: bool = True,
    ) -> dict | list:
        """Best-effort server audit. Preserve both rows and the per-key cap;
        [] means unavailable, including an older server's 404."""
        params = {}
        if from_ is not None:
            params["from"] = from_.isoformat()
        if to_ is not None:
            params["to"] = to_.isoformat()
        try:
            async with self._session.get(
                f"{self._host}{PATH_HA_AUDIT}",
                headers=self._headers(retain_audio),
                params=params,
                timeout=_HTTP_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
                if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
                    return []
                if not isinstance(data.get("cap"), dict):
                    return []
                cap = data["cap"]
                if (
                    cap.get("scope") != "utc_day"
                    or not {"cap_seconds", "used_seconds"} <= cap.keys()
                ):
                    return []
                for value in (cap["cap_seconds"], cap["used_seconds"]):
                    if value is not None and (
                        type(value) not in (int, float)
                        or not math.isfinite(value)
                        or value < 0
                    ):
                        return []
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            _LOGGER.debug("HA audit unavailable: %s", err)
            return []

    async def async_transcribe_file(
        self,
        audio: bytes,
        *,
        filename: str = "audio.wav",
        content_type: str = "audio/wav",
        language: str | None = None,
        model: str = "auto",
        retain_audio: bool = True,
    ) -> SttResult:
        """Batch STT. Charge audio_duration_seconds, never inference time.
        The billable POST is not automatically replayed on failure."""
        form = aiohttp.FormData()
        form.add_field("file", audio, filename=filename, content_type=content_type)
        form.add_field("model", model)
        if language:
            form.add_field("language", language)
        try:
            async with self._session.post(
                f"{self._host}{PATH_STT_BATCH}",
                headers=self._headers(retain_audio),
                data=form,
                timeout=batch_stt_timeout(len(audio)),
            ) as resp:
                self._raise_for_status(
                    resp.status, await resp.text() if resp.status >= 400 else ""
                )
                data = await resp.json()
            duration = float(data["audio_duration_seconds"])
            if (
                not isinstance(data["text"], str)
                or not math.isfinite(duration)
                or duration < 0
            ):
                raise ValueError("Invalid text or duration")
            return SttResult(
                text=data["text"],
                audio_seconds=duration,
                model=str(data.get("model") or model),
            )
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise WavenConnectionError(f"STT request failed: {err}") from err
        except (KeyError, TypeError, ValueError) as err:
            raise WavenError("Invalid STT response") from err

    # --- TTS -----------------------------------------------------------------
    async def async_generate_tts(
        self,
        text: str,
        selection: TtsSelection,
        fmt: str,
        language: str | None,
        retain_audio: bool = True,
        speed: float = DEFAULT_SPEECH_SPEED,
    ) -> TtsResult:
        """``POST /api/v1/generate``, then fetch the rendered file.

        Each leg gets at most one retry (spec §8 — TTS responses are short, so
        a single retry fits the interactive budget), but the two legs retry
        **independently**, and the billable POST is replayed **only when it
        provably never left this host** (:class:`WavenRequestNotSentError`:
        DNS, connect, TLS or connect-timeout failure). ``/api/v1/generate``
        takes no ``Idempotency-Key``, so a read timeout, a dropped connection
        or a 5xx from the edge may arrive *after* the backend synthesised and
        charged for the text; replaying it would bill the quota/PAYG pool a
        second time for one spoken response. Those surface as one lost
        utterance instead. Likewise re-running the whole round trip because
        the *audio fetch* failed would re-synthesise the text, so after a
        successful POST only ``_fetch_audio`` is retried — the rendered file
        already exists server-side, so re-GETting it is free.

        **Except under ``retain_audio=False``.** A flagged clip is burned by
        the first *complete* GET: the backend deletes file + sidecar as soon as
        that response has been sent. A ranged read (HTTP ``Range``) deliberately
        does NOT burn it — a browser or media player probing the file must not
        be able to destroy it — but ``_fetch_audio`` never sends ``Range``, so
        every fetch from here is the burning kind. A full download that dies
        mid-transfer burns it too (the server cannot tell a finished download
        from a dropped one), so the retry gets 404 → :class:`WavenError`, which
        ``_retry_once`` treats as terminal (only :class:`WavenConnectionError`
        is retried) and ``tts.py`` turns into one lost utterance. That is
        deliberate — privacy over retention. The retry still earns its keep for
        the flagged case's *other* failure shapes (connect/DNS/timeout before
        any bytes were served, 5xx), where the file is untouched.
        """
        file_path, duration = await self._retry_once(
            lambda: self._post_generate(
                text, selection, fmt, language, retain_audio, speed
            ),
            "TTS generate",
            retry_on=WavenRequestNotSentError,
        )
        audio = await self._retry_once(
            lambda: self._fetch_audio(file_path, retain_audio), "TTS audio fetch"
        )
        return TtsResult(extension=fmt, audio=audio, duration_seconds=duration)

    @staticmethod
    async def _retry_once(
        call: Callable[[], Awaitable[_T]],
        label: str,
        *,
        retry_on: type[WavenConnectionError] = WavenConnectionError,
    ) -> _T:
        """Run ``call``, retrying it exactly once on a transient failure.

        Only ``retry_on`` (default: any :class:`WavenConnectionError` —
        network/timeout/5xx, right for an idempotent GET) is retried; a
        billable POST narrows it to :class:`WavenRequestNotSentError`. Auth,
        quota, consent and content errors are always terminal: re-issuing
        them just burns the interactive budget.
        """
        for attempt in (1, 2):
            try:
                return await call()
            except retry_on as err:
                if attempt == 1:
                    _LOGGER.debug("%s attempt 1 failed (%s); retrying once", label, err)
                    await asyncio.sleep(_RETRY_BACKOFF_SECONDS)
                    continue
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    async def _post_generate(
        self,
        text: str,
        selection: TtsSelection,
        fmt: str,
        language: str | None,
        retain_audio: bool,
        speed: float = DEFAULT_SPEECH_SPEED,
    ) -> tuple[str, float]:
        """The billable leg: one POST → ``(file_path, duration_seconds)``."""
        form = aiohttp.FormData()
        form.add_field("model", selection.model)
        form.add_field("text", text)
        form.add_field("format", fmt)
        form.add_field("language", language or "Auto")
        if selection.gallery_voice_id:
            form.add_field("gallery_voice_id", selection.gallery_voice_id)
        elif selection.speaker:
            form.add_field("speaker", selection.speaker)
        # Left out at 1.0: an explicit speed would override an SSML rate.
        if speed != DEFAULT_SPEECH_SPEED:
            form.add_field("speed", str(speed))

        try:
            async with self._session.post(
                f"{self._host}{PATH_GENERATE}",
                headers=self._headers(retain_audio),
                data=form,
                timeout=_HTTP_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    self._raise_for_status(resp.status, await resp.text())
                meta = await resp.json()
        except _NOT_SENT_ERRORS as err:
            raise WavenRequestNotSentError(f"TTS request not sent: {err}") from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise WavenConnectionError(f"TTS request failed: {err}") from err

        file_path = meta.get("file")
        if not file_path:
            raise WavenError("TTS response missing audio file reference")
        return str(file_path), float(meta.get("duration") or 0.0)

    async def _fetch_audio(self, file_path: str, retain_audio: bool = True) -> bytes:
        """The download leg. Plain (non-Range) GET on purpose: a ranged read
        does not burn a flagged clip server-side, and pretending to stream one
        would leave the file behind for the sweep to mop up instead of having
        it deleted the moment we have it."""
        url = file_path if file_path.startswith("http") else f"{self._host}{file_path}"
        try:
            async with self._session.get(
                url, headers=self._headers(retain_audio), timeout=_HTTP_TIMEOUT
            ) as resp:
                if resp.status != 200:
                    self._raise_for_status(resp.status, await resp.text())
                return await resp.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise WavenConnectionError(f"Audio fetch failed: {err}") from err

    # --- STT (streaming) -----------------------------------------------------
    async def async_stream_stt(
        self,
        audio: AsyncIterable[bytes],
        mode: str = STT_MODE_AUTO,
        language: str | None = None,
        retain_audio: bool = True,
    ) -> SttResult:
        """Open the streaming WS, push the (s16le→f32le-converted) utterance,
        and return the final transcript.

        ``audio`` yields raw 16-bit-PCM mono 16 kHz chunks exactly as HA's
        Assist pipeline produces them; we convert to the float32 format the
        backend wants frame-by-frame so memory stays flat.
        """
        url = f"{self._ws_base}{PATH_STT_STREAM}"
        config: dict = {"format": STT_WS_FORMAT}
        # The retired "fast" ran on the same engine as "accurate"; a stored one
        # is migrated on load, and this keeps any hand-edited leftover off the
        # wire. "auto" → omit latency_mode and let the backend resolve.
        if mode == STT_MODE_FAST:
            mode = STT_MODE_ACCURATE
        if mode and mode != STT_MODE_AUTO:
            config["latency_mode"] = mode
        config["language"] = language or DEFAULT_STT_LANGUAGE

        final_text = ""
        f32_bytes = 0
        try:
            async with self._session.ws_connect(
                url,
                headers=self._headers(retain_audio),
                timeout=_WS_TIMEOUT,
                heartbeat=20,
            ) as ws:
                await ws.send_json(config)

                async def send_audio() -> None:
                    nonlocal f32_bytes
                    async for chunk in audio:
                        if not chunk:
                            continue
                        converted = audio_util.pcm_s16le_to_f32le(chunk)
                        await ws.send_bytes(converted)
                        f32_bytes += len(converted)
                    await ws.send_json({"type": "end"})

                async def receive_result() -> str:
                    # aiohttp's iterator hides CLOSE frames and has no
                    # close_reason property. receive() preserves msg.extra.
                    while True:
                        msg = await ws.receive()
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            data = msg.json()
                            if data.get("type") == "final":
                                return data.get("text", "") or ""
                            if data.get("type") == "error":
                                raise WavenError(data.get("detail") or "STT error")
                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSE,
                            aiohttp.WSMsgType.CLOSING,
                            aiohttp.WSMsgType.CLOSED,
                        ):
                            self._raise_for_ws_close(ws.close_code, msg.extra or "")
                            return ""
                        elif msg.type == aiohttp.WSMsgType.ERROR:
                            raise WavenConnectionError("STT WebSocket error")

                # Admission can reject immediately after the config frame.
                # Receive while capturing so a 1008 stops the producer and its
                # reason survives even if the sender also sees a reset.
                sender = asyncio.create_task(send_audio())
                receiver = asyncio.create_task(receive_result())
                try:
                    done, _ = await asyncio.wait(
                        {sender, receiver},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if receiver not in done:
                        try:
                            await sender
                        except aiohttp.ClientConnectionError:
                            # Prefer the server's explicit rejection to the
                            # generic send failure, if it sent a close frame.
                            await receiver
                            raise
                    final_text = await receiver
                finally:
                    for task in (sender, receiver):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(sender, receiver, return_exceptions=True)
        except aiohttp.WSServerHandshakeError as err:
            # Every pre-accept WS refusal (bad/revoked key, disabled account,
            # missing scope) is collapsed by uvicorn into a bare HTTP 403 on
            # the upgrade — the close code and reason are discarded. That is
            # the server answering, not the network failing: report it as an
            # auth failure so reauth starts, not as "cloud unreachable".
            if err.status in (401, 403):
                raise WavenAuthError(
                    f"STT stream rejected the API key (HTTP {err.status})"
                ) from err
            if err.status in (402, 429):
                raise WavenQuotaError(
                    f"STT stream refused: usage limit (HTTP {err.status})"
                ) from err
            if err.status == 428:
                raise WavenConsentError() from err
            if err.status >= 500:
                raise WavenConnectionError(
                    f"STT stream unavailable (HTTP {err.status})"
                ) from err
            raise WavenError(
                f"STT stream handshake failed (HTTP {err.status})"
            ) from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise WavenConnectionError(f"STT stream failed: {err}") from err

        return SttResult(
            text=final_text, audio_seconds=audio_util.f32le_seconds(f32_bytes)
        )

    @staticmethod
    def _raise_for_ws_close(code: int | None, reason: str = "") -> None:
        """Map WS close codes (transcribe_stream.py) to client errors. Normal
        (1000/None) and our own protocol close are fine."""
        if code in (None, 1000, 1005):
            return
        if code == 4003 and reason.startswith("insufficient_scope"):
            # "insufficient_scope: stt:stream" (backend/app/deps/scopes.py).
            _, _, scopes = reason.partition(":")
            raise WavenScopeError(required_scopes=scopes.split() or None)
        if code in (4001, 4003):
            raise WavenAuthError(f"STT auth/account error (close {code})")
        if code == 1008:
            if reason == "household_daily_cap":
                raise WavenHouseholdCapError(
                    "Household daily voice cap reached (UTC day)"
                )
            if reason == "consent_required":
                # transcribe_stream.py accepts THEN closes 1008 so this
                # reason survives; it is a terms gate, not a usage limit.
                raise WavenConsentError()
            raise WavenQuotaError("STT usage/rate limit reached (close 1008)")
        if code == 1009:
            raise WavenConnectionError(
                "STT utterance exceeded the streaming buffer (close 1009)"
            )
        if code == 4500:
            raise WavenConnectionError("STT backend unavailable (close 4500)")
        if code == 1002:
            # Protocol/config rejection: bad audio format, unknown engine, or a
            # non-JSON first frame. A content-level error, not a network one.
            raise WavenError(
                "STT config rejected by server (bad format/engine; close 1002)"
            )
        raise WavenError(f"STT stream closed unexpectedly (close {code})")
