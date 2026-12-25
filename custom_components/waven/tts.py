"""Waven text-to-speech entity for Assist.

Implements the hybrid voice-routing policy (spec §5): the ``category`` option
selects the configured per-category voice (acks/confirmations use a fast Kokoro
stock voice; long announcements use the user's cloned gallery voice).
``notification_target`` selects a configured notification voice, and an explicit
``voice`` option always overrides. The daily cap gates the request.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import wave
from collections.abc import AsyncGenerator

from homeassistant.components import tts
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import (
    WavenAuthError,
    WavenConnectionError,
    WavenConsentError,
    WavenError,
    WavenModelRetiredError,
    WavenQuotaError,
    WavenScopeError,
)
from .const import (
    CATEGORIES,
    CHATTERBOX_LANGUAGES,
    CHATTERBOX_VOICE_LABEL,
    CHATTERBOX_VOICE_VALUE,
    DEFAULT_CATEGORY,
    DEFAULT_TTS_LANGUAGE,
    MAX_SPEECH_SPEED,
    MIN_SPEECH_SPEED,
    OPTION_CATEGORY,
    OPTION_NONCE,
    OPTION_NOTIFICATION_TARGET,
    OPTION_SPEED,
    OPTION_VOICE,
    TTS_SUPPORTED_LANGUAGES,
    VOICE_KIND_GALLERY,
    VOICE_KIND_KOKORO,
)
from .coordinator import WavenCoordinator, coordinator_for_request
from .entity import waven_device_info
from .quota import KIND_TTS
from .routing import (
    TtsSelection,
    format_voice_value,
    generate_language,
    normalize_language_hint,
    resolve_tts_request,
)
from .segments import SpeechSegmenter

_LOGGER = logging.getLogger(__name__)


async def _segments(
    message_gen: AsyncGenerator[str], model: str
) -> AsyncGenerator[tuple[str, bool]]:
    """Yield each piece as soon as it can be spoken, and whether it is the last.

    A piece released before the text has ended counts as not the last.
    """
    segmenter = SpeechSegmenter(model)
    async for text in message_gen:
        for piece in segmenter.feed(text):
            yield piece, False
    if rest := segmenter.flush():
        yield rest, True


def _split_wav(audio: bytes) -> tuple[bytes, bytes]:
    """Split a WAV clip into a header for an open-ended stream and its samples.

    The header declares zero frames, which is how Home Assistant's own Wyoming
    integration marks a stream whose length is not known yet.
    """
    try:
        with wave.open(io.BytesIO(audio), "rb") as clip:
            params = clip.getparams()
            pcm = clip.readframes(params.nframes)
    except (wave.Error, EOFError) as err:
        raise HomeAssistantError(f"Waven returned unreadable audio: {err}") from err
    header = io.BytesIO()
    with wave.open(header, "wb") as out:
        out.setparams(params._replace(nframes=0))
    return header.getvalue(), pcm


# Rough speaking rate (chars/sec) used ONLY to pre-flight the daily-cap gate
# and size its hold; the real billed duration comes back from the backend and
# is what we record.
# 15 was a guess that ran ~40% hot: Kokoro and the clone engine at speed 1.0 land nearer
# 21 chars/sec for ordinary Assist responses, so every announcement reserved
# half again more budget than it spent and the cap bit early. It is deliberately
# still an over-estimate rather than an under-estimate — the gate exists to
# decline before spending, so erring long is the safe direction.
_CHARS_PER_SECOND = 21.0


def estimate_seconds(message: str, speed: float) -> float:
    """Spoken length used to gate the daily cap: at least 1 s."""
    return max(1.0, len(message) / (_CHARS_PER_SECOND * speed))


def _call_speed(value: object, default: float) -> float:
    """The per-call ``speed`` option, or the household's speed without one."""
    if value is None:
        return default
    try:
        speed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        speed = math.nan
    if not MIN_SPEECH_SPEED <= speed <= MAX_SPEECH_SPEED:
        raise HomeAssistantError(
            f"Waven speech speed must be between {MIN_SPEECH_SPEED} "
            f"and {MAX_SPEECH_SPEED}"
        )
    return speed


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register the TTS entity on HA's event loop.

    Args:
        hass (HomeAssistant): Hosting instance; unused by this platform setup.
        entry (ConfigEntry): Loaded entry with a WavenCoordinator in runtime_data.
        async_add_entities (AddEntitiesCallback): HA callback accepting new entities.

    """
    async_add_entities([WavenTTSEntity(entry.runtime_data, entry)])


class WavenTTSEntity(tts.TextToSpeechEntity):
    """Cloud TTS backed by Waven Kokoro (stock) + Chatterbox (clone)."""

    _attr_has_entity_name = True
    _attr_name = "Text-to-speech"

    def __init__(self, coordinator: WavenCoordinator, entry: ConfigEntry) -> None:
        self.coordinator = coordinator
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}-tts"
        self._attr_device_info = waven_device_info(entry)

    @property
    def default_language(self) -> str:
        """str: Default language code used when HA supplies no language."""
        return DEFAULT_TTS_LANGUAGE

    @property
    def supported_languages(self) -> list[str]:
        """list[str]: Language codes advertised by this TTS platform."""
        return TTS_SUPPORTED_LANGUAGES

    @property
    def supported_options(self) -> list[str]:
        # ATTR_VOICE is HA's standard per-call voice override; category and
        # notification_target select the household's configured voices.
        """list[str]: Voice, category, target, speed and cache nonce keys."""
        return [
            tts.ATTR_VOICE,
            OPTION_CATEGORY,
            OPTION_NOTIFICATION_TARGET,
            OPTION_SPEED,
            OPTION_NONCE,
        ]

    @property
    def default_options(self) -> dict[str, str]:
        # HA keys its TTS cache by options, not by the resolved voice. Changing
        # an assignment or the speed must not replay the previous audio.
        """dict[str, str]: Default category and a hash of voice settings for caching."""
        routes = {
            "categories": self.coordinator.category_voices(),
            "notifications": self.coordinator.notification_voices(),
            "speed": self.coordinator.speech_speed,
        }
        revision = hashlib.sha256(
            json.dumps(routes, sort_keys=True).encode()
        ).hexdigest()
        return {OPTION_CATEGORY: DEFAULT_CATEGORY, OPTION_NONCE: revision}

    @callback
    def async_get_supported_voices(self, language: str) -> list[tts.Voice] | None:
        """Stock Kokoro voices (the coordinator's cached ``/api/v1/voices``
        roster, or the bundled fallback), Chatterbox's own voice and the user's
        cloned gallery voices, filtered to
        the requested language. ``voice_id`` is the encoded ``"<kind>:<id>"``
        value so it round-trips back through ATTR_VOICE into
        :func:`resolve_tts_request`. A clone with no declared language is always
        offered (its model is multilingual)."""
        lang = (language or "").split("-")[0].lower()
        voices: list[tts.Voice] = [
            tts.Voice(
                voice_id=format_voice_value(VOICE_KIND_KOKORO, v["id"]),
                name=v["label"],
            )
            for v in self.coordinator.stock_voices
            if not lang or v["language"] == lang
        ]
        if not lang or lang in CHATTERBOX_LANGUAGES:
            voices.append(
                tts.Voice(voice_id=CHATTERBOX_VOICE_VALUE, name=CHATTERBOX_VOICE_LABEL)
            )
        for gv in self.coordinator.voices:
            # Gallery hints are free text ("English", "en_US", "American
            # English"); comparing them raw dropped every clone that did not
            # happen to be stored as a bare lowercase code.
            hint = normalize_language_hint(gv.language)
            if lang and hint and hint.split("-")[0] != lang:
                continue
            # Filter on the normalised hint, but show what the uploader wrote:
            # "Clone: Ada (American English)" is what they will recognise in the
            # picker, where "Clone: Ada (en-us)" reads like a different voice.
            label_language = (gv.language or "").strip()
            suffix = f" ({label_language})" if label_language else ""
            voices.append(
                tts.Voice(
                    voice_id=format_voice_value(VOICE_KIND_GALLERY, gv.id),
                    name=f"Clone: {gv.name}{suffix}",
                )
            )
        return voices or None

    async def async_stream_tts_audio(
        self, request: tts.TTSAudioRequest
    ) -> tts.TTSAudioResponse:
        """Speak a long reply sentence by sentence, while the rest is generated.

        Home Assistant 2025.7 and later call this; older versions use
        ``async_get_tts_audio``. A reply that fits in one piece is returned in
        the household's audio format, as before. A longer one is a WAV stream,
        which HA converts for the player.

        Raises:
            HomeAssistantError: Nothing could be spoken. The same error raised
                later, from the stream, ends a reply that failed part-way, so
                HA does not cache the incomplete audio.

        """
        coordinator = coordinator_for_request(self.hass, self._entry, self.coordinator)
        segments = _segments(
            request.message_gen, self._selection(coordinator, request.options).model
        )
        first, complete = await anext(segments, ("", True))

        async def speak(
            text: str, fmt: str | None = None, *, check_cap: bool = True
        ) -> tuple[str, bytes]:
            extension, audio = await self._synthesize(
                text, request.language, request.options, fmt, check_cap=check_cap
            )
            if extension is None or audio is None:
                raise HomeAssistantError(f"No Waven speech for {self.entity_id}")
            return extension, audio

        if complete:
            extension, audio = await speak(first)

            async def whole() -> AsyncGenerator[bytes]:
                yield audio

            return tts.TTSAudioResponse(extension, whole())

        _, opening = await speak(first, "wav")

        async def stream() -> AsyncGenerator[bytes]:
            header, pcm = _split_wav(opening)
            yield header
            yield pcm
            async for text, _ in segments:
                # A reply that has started is allowed to finish.
                _, audio = await speak(text, "wav", check_cap=False)
                next_header, pcm = _split_wav(audio)
                if next_header != header:
                    raise HomeAssistantError("Waven changed audio format mid-reply")
                yield pcm

        return tts.TTSAudioResponse("wav", stream())

    @staticmethod
    def _selection(coordinator: WavenCoordinator, options: dict) -> TtsSelection:
        # HA delivers a per-call voice override under ATTR_VOICE; our resolver
        # reads it as `voice`. `category` selects the hybrid slot.
        return resolve_tts_request(
            {
                OPTION_CATEGORY: options.get(OPTION_CATEGORY, DEFAULT_CATEGORY),
                OPTION_VOICE: options.get(tts.ATTR_VOICE) or options.get(OPTION_VOICE),
                OPTION_NOTIFICATION_TARGET: options.get(OPTION_NOTIFICATION_TARGET),
            },
            coordinator.category_voices(),
            coordinator.notification_voices(),
        )

    async def async_get_tts_audio(
        self, message: str, language: str, options: dict | None = None
    ) -> tts.TtsAudioType:
        """Synthesize the whole message at once; see ``_synthesize``."""
        return await self._synthesize(message, language, options)

    async def _synthesize(
        self,
        message: str,
        language: str,
        options: dict | None,
        fmt: str | None = None,
        *,
        check_cap: bool = True,
    ) -> tts.TtsAudioType:
        # Core synthesizes in its own task, which can outlive waven.speak and
        # this entity's unload. Never spend or account on a detached tracker.
        """Synthesize on HA's event loop behind a cap hold of the estimated duration.

        Admission holds max(1, characters / 21 / speed) seconds until the call ends; the
        hold is then released and only the real duration is charged.
        WavenClient uses 30 s HTTP/10 s connect budgets and one retry after 0.25 s:
        POST only if unsent, GET for transient failures (a burned clip may then 404).

        Args:
            message (str): Text to speak.
            language (str): Requested language; empty uses the default.
            options (dict | None): Voice/category/notification/speed overrides.
            fmt (str | None): Audio format; None uses the household's.
            check_cap (bool): False speaks and counts the text even at the cap.

        Returns:
            tts.TtsAudioType: Extension and audio bytes, or (None, None) for cap or
                WavenError failures; HA reports failed TTS without another engine.

        Raises:
            HomeAssistantError: The speed option is out of range, or the entry is stale
                before synthesis or unavailable afterward.

        """
        coordinator = coordinator_for_request(self.hass, self._entry, self.coordinator)
        options = options or {}
        selection = self._selection(coordinator, options)
        speed = _call_speed(options.get(OPTION_SPEED), coordinator.speech_speed)
        estimate = estimate_seconds(message, speed)
        # Held while the backend synthesizes, so a concurrent request is
        # admitted against what is left.
        hold = coordinator.cap_reserve(estimate)
        if hold is None and check_cap:
            _LOGGER.info("Waven TTS declined: daily voice cap reached")
            return (None, None)

        try:
            result = await coordinator.client.async_generate_tts(
                message,
                selection,
                fmt=fmt or coordinator.tts_format,
                # The voice's own locale for a matching Kokoro voice (en-gb for
                # bf_/bm_), else the requested language (routing.generate_language).
                language=generate_language(selection, language or DEFAULT_TTS_LANGUAGE),
                retain_audio=coordinator.retain_audio,
                speed=speed,
            )
        except WavenAuthError as err:
            # A dead/revoked key. Don't wait for the next coordinator poll to
            # notice — start reauth so the user gets a repair card instead of
            # silently mute responses.
            _LOGGER.error("Waven TTS rejected the API key: %s", err)
            coordinator.note_auth_failure()
            return (None, None)
        except WavenScopeError as err:
            # A restricted key without tts:generate. Reauth can't fix that.
            _LOGGER.error("Waven TTS refused: %s", err)
            coordinator.notify_scope_missing(err)
            return (None, None)
        except WavenQuotaError:
            _LOGGER.warning("Waven TTS declined upstream: usage limit reached")
            return (None, None)
        except WavenConsentError as err:
            # Config flow can't pre-detect this (GET /user has no consent gate),
            # so tell the user how to fix it the first time TTS is used.
            _LOGGER.error("Waven TTS blocked: %s", err)
            coordinator.notify_consent_required()
            return (None, None)
        except WavenModelRetiredError as err:
            # Only an outdated integration asks for a retired engine; say so
            # once in the UI instead of failing silently on every clone.
            _LOGGER.error("Waven TTS refused: %s", err)
            coordinator.notify_model_retired()
            return (None, None)
        except WavenConnectionError as err:
            _LOGGER.error("Waven TTS unreachable: %s", err)
            coordinator.note_failure()
            return (None, None)
        except WavenError as err:
            # Catch-all for terminal 4xx, including the retain_audio=False 404:
            # a flagged clip is burned by its first complete download, so a
            # fetch that dies mid-transfer has no file left to retry against
            # (see api.async_generate_tts). Returning (None, None) is not a
            # fallback — HA core has no second TTS engine to try. It raises
            # "No TTS from waven", the pipeline run ends with `tts-failed`,
            # nothing is spoken for that utterance, and the rest of the
            # automation carries on. One lost response, no stale audio.
            _LOGGER.error("Waven TTS failed: %s", err)
            return (None, None)
        finally:
            # On the coordinator that granted the hold. Success records the
            # real duration below with no await in between.
            if hold is not None:
                coordinator.cap_release(hold)

        # A reload can also happen while the backend is producing the audio.
        # The audio is already generated and billed at this point, so unlike the
        # pre-flight check we do NOT insist on the same coordinator object: the
        # tracker is persisted per entry (async_load_store), so a replacement
        # for this entry_id is the same household's tracker and is the right
        # place to record. Only a genuinely dead household — entry gone or
        # unloading — has nowhere to account, and that still raises.
        coordinator = coordinator_for_request(self.hass, self._entry)
        coordinator.record_usage(
            KIND_TTS,
            result.duration_seconds,
            model=selection.model,
            voice=selection.voice_value,
            chars=len(message),
        )
        return (result.extension, result.audio)


# Re-exported so the options flow / tests can introspect the category list.
__all__ = ["WavenTTSEntity", "async_setup_entry", "CATEGORIES"]
