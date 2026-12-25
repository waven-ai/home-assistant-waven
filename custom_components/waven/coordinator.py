"""Coordinator: polls account/quota, owns the daily-cap tracker, tracks cloud
reachability, and fires the 80%/100% cap notifications.

The STT and TTS entities do their real work live (they don't block on the
coordinator), but they consult it for the daily-cap gate and report usage back
to it. Sensors read ``coordinator.data`` (the parsed account) plus the tracker.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    WavenAuthError,
    WavenClient,
    WavenConnectionError,
    WavenConsentError,
    WavenError,
    WavenQuotaError,
    WavenScopeError,
)
from .const import (
    CONF_API_KEY,
    CONF_AUDIT_ENABLED,
    CONF_DAILY_CAP_MINUTES,
    CONF_NOTIFICATION_VOICES,
    CONF_REGION,
    CONF_RETAIN_AUDIO,
    CONF_SPEECH_SPEED,
    CONF_STT_LANGUAGE,
    CONF_STT_MODE,
    CONF_TTS_FORMAT,
    CONF_VOICE_BY_CATEGORY,
    CONSENT_URL,
    DEFAULT_DAILY_CAP_MINUTES,
    DEFAULT_SPEECH_SPEED,
    DEFAULT_REGION,
    DEFAULT_STT_LANGUAGE,
    DEFAULT_STT_MODE,
    DEFAULT_TTS_FORMAT,
    DOMAIN,
    KOKORO_VOICES,
    NOTIFY_CAP_80,
    NOTIFY_CAP_100,
    NOTIFY_CONSENT,
    NOTIFY_MODEL_RETIRED,
    NOTIFY_SCOPE,
    REACHABLE_STALE_SECONDS,
    REGION_HOSTS,
    STOCK_VOICES_TTL_SECONDS,
    UPDATE_INTERVAL_SECONDS,
    _RELOAD_KEYS,
)
from .quota import DailyCapTracker
from .routing import Account, GalleryVoice

_LOGGER = logging.getLogger(__name__)
_STORE_VERSION = 1
RELOADED_ERROR = "Waven entry reloaded during the request; retry"


@callback
def coordinator_for_request(
    hass: HomeAssistant,
    entry: ConfigEntry,
    expected: WavenCoordinator | None = None,
) -> WavenCoordinator:
    """Resolve the loaded household and reject work owned by a stale instance."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if (
        entry.state is not ConfigEntryState.LOADED
        or coordinator is None
        or coordinator.unloading
        or (expected is not None and coordinator is not expected)
    ):
        raise HomeAssistantError(RELOADED_ERROR)
    return coordinator


class WavenCoordinator(DataUpdateCoordinator[Account]):
    """Single source of truth for account state + the household daily cap."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: WavenClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} ({entry.title})",
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        )
        self.entry = entry
        self.client = client
        self.tracker = DailyCapTracker()
        self.voices: list[GalleryVoice] = []
        # Stock Kokoro roster: the bundled tuple until GET /api/v1/voices
        # answers, then that catalogue, refetched at most every
        # STOCK_VOICES_TTL_SECONDS (a failed fetch keeps the last good one).
        self.stock_voices: tuple[dict[str, str], ...] = KOKORO_VOICES
        self._stock_voices_fetched_at: float | None = None
        self.server_audit: dict | None = None
        self.service_tasks: set[asyncio.Task] = set()
        self.unloading = False
        self.loaded_options = self.reload_options()
        self.reachable: bool = False
        self.last_contact: float | None = None
        # Set when the poll reached the backend but it answered with a
        # recoverable account-level condition (over quota, terms not accepted).
        # The entry stays LOADED; this is how the UI says why the numbers are
        # stale. See _async_update_data.
        self.degraded: bool = False
        self.degraded_reason: str | None = None
        self._store: Store = Store(
            hass, _STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.quota"
        )

    # --- config accessors (entry.options wins over entry.data) ---------------
    def _opt(self, key: str, default=None):
        if key in self.entry.options:
            return self.entry.options[key]
        return self.entry.data.get(key, default)

    def reload_options(self) -> dict:
        """Effective settings captured at setup, compared by the update listener."""
        defaults = {
            CONF_API_KEY: "",
            CONF_REGION: DEFAULT_REGION,
            CONF_STT_MODE: DEFAULT_STT_MODE,
            CONF_STT_LANGUAGE: DEFAULT_STT_LANGUAGE,
            CONF_TTS_FORMAT: DEFAULT_TTS_FORMAT,
        }
        return {key: self._opt(key, defaults[key]) for key in _RELOAD_KEYS}

    @property
    def host(self) -> str:
        """str: API host for the effective region, falling back to the default."""
        region = self._opt(CONF_REGION, DEFAULT_REGION)
        return REGION_HOSTS.get(region, REGION_HOSTS[DEFAULT_REGION])

    @property
    def daily_cap_minutes(self) -> int:
        """int: Effective local daily limit in minutes; nonpositive disables it."""
        return int(self._opt(CONF_DAILY_CAP_MINUTES, DEFAULT_DAILY_CAP_MINUTES))

    @property
    def speech_speed(self) -> float:
        """float: Household speech speed factor; 1.0 is the voice's own pace."""
        return float(self._opt(CONF_SPEECH_SPEED, DEFAULT_SPEECH_SPEED))

    @property
    def retain_audio(self) -> bool:
        """bool: Effective retention preference, defaulting to true."""
        return bool(self._opt(CONF_RETAIN_AUDIO, True))

    @property
    def audit_enabled(self) -> bool:
        """bool: Whether local audit rows include voice and failure detail."""
        return bool(self._opt(CONF_AUDIT_ENABLED, True))

    @property
    def tts_format(self) -> str:
        """str: Effective output format, defaulting to the bundled TTS format."""
        return str(self._opt(CONF_TTS_FORMAT, DEFAULT_TTS_FORMAT))

    @property
    def stt_mode(self) -> str:
        """str: Effective streaming mode, defaulting to auto."""
        return str(self._opt(CONF_STT_MODE, DEFAULT_STT_MODE))

    @property
    def stt_language(self) -> str:
        """str: Effective fallback language for streaming transcription."""
        return str(self._opt(CONF_STT_LANGUAGE, DEFAULT_STT_LANGUAGE))

    def category_voices(self) -> dict[str, str]:
        """The user's per-category voice assignments (spec §5)."""
        out: dict[str, str] = {}
        for category, conf_key in CONF_VOICE_BY_CATEGORY.items():
            value = self._opt(conf_key)
            if value:
                out[category] = value
        return out

    def notification_voices(self) -> dict[str, str]:
        """Read notification overrides live, independently for each household."""
        return dict(self._opt(CONF_NOTIFICATION_VOICES, {}))

    # --- lifecycle -----------------------------------------------------------
    async def async_cancel_service_tasks(self) -> None:
        """Stop household service requests before detaching their cap tracker."""
        self.unloading = True
        tasks = tuple(self.service_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def async_flush_store(self) -> None:
        """Write the tracker through, cancelling the pending delayed save.

        ``record_usage`` debounces writes by 5 s (``async_delay_save``). A
        reload landing inside that window rebuilds the tracker from the store
        in ``async_load_store``, so anything recorded since the last write —
        including the request that triggered the reload — would come back as
        unspent budget. Store.async_save cancels the delay handle and writes
        immediately, so flushing before teardown closes the window.
        """
        await self._store.async_save(self.tracker.to_dict())

    async def async_load_store(self) -> None:
        """Restore the tracker via HA Store and roll it to the current local day.

        Runs on HA's event loop; Store owns disk I/O. Missing data starts empty.
        Malformed numeric fields propagate TypeError or ValueError from from_dict.
        """
        self.tracker = DailyCapTracker.from_dict(await self._store.async_load())
        self.tracker.ensure_day(self._local_today())

    async def _async_update_data(self) -> Account:
        # A failed poll must not present yesterday's UTC cap as today's.
        self.server_audit = None
        try:
            account = await self.client.async_validate(retain_audio=self.retain_audio)
        except WavenAuthError as err:
            # Trigger HA's reauth flow rather than spinning on a dead key.
            raise ConfigEntryAuthFailed(str(err)) from err
        except WavenQuotaError as err:
            # 402/429 — the backend answered, the account is just out of
            # minutes. Recoverable, and nothing the entry does needs this poll:
            # STT/TTS gate themselves live and every sensor is either local or
            # tolerates stale data. Note that UpdateFailed is NOT enough here:
            # on the FIRST refresh HA re-raises it as ConfigEntryNotReady
            # (DataUpdateCoordinator.async_config_entry_first_refresh), which
            # would still tear the whole entry down at setup — the exact bug
            # this maps away. So: don't raise, degrade.
            return self._degraded("quota", err)
        except WavenConsentError as err:
            # 428 — terms not accepted. Same reasoning as quota; TTS surfaces
            # its own notification when a live request hits it.
            return self._degraded("consent", err)
        except WavenScopeError as err:
            # 403 insufficient_scope — the key is valid, it just can't read the
            # account. Reauth with the same key cannot fix that, so starting
            # it (the old WavenAuthError mapping) looped forever. Degrade and
            # say which scope is missing.
            self.notify_scope_missing(err)
            return self._degraded("scope", err)
        except WavenConnectionError as err:
            self.reachable = False
            raise UpdateFailed(str(err)) from err
        except WavenError as err:
            # Terminal catch-all for anything unclassified. The entry survives
            # (UpdateFailed after a successful first refresh only marks the data
            # stale), but an unknown failure on the very first poll is still a
            # legitimate ConfigEntryNotReady — we don't know it's recoverable.
            raise UpdateFailed(str(err)) from err
        self.degraded = False
        self.degraded_reason = None
        self._mark_contact()
        # Refresh the cloned-voice list for the TTS picker (best-effort; never
        # raises). Skipped on the very first refresh only if it would slow setup
        # — but it's cheap, so we keep it inline.
        self.voices = await self.client.async_list_voices(
            retain_audio=self.retain_audio
        )
        await self._async_refresh_stock_voices()
        if account.capabilities.get("ha_audit") is True:
            audit = await self.client.async_fetch_ha_audit(
                retain_audio=self.retain_audio
            )
            if isinstance(audit, dict):
                self.server_audit = audit
        # A poll is a good moment to roll the local day over.
        self.tracker.ensure_day(self._local_today())
        return account

    async def _async_refresh_stock_voices(self) -> None:
        """Refresh the stock-voice roster when the cached copy has expired.

        Best-effort: ``None`` (or anything that isn't a parsed roster) keeps
        what we have — the bundled tuple on a fresh start — and leaves the
        cache expired so the next poll tries again.
        """
        now = time.monotonic()
        fetched = self._stock_voices_fetched_at
        if fetched is not None and now - fetched < STOCK_VOICES_TTL_SECONDS:
            return
        voices = await self.client.async_list_stock_voices(
            retain_audio=self.retain_audio
        )
        if isinstance(voices, tuple) and voices:
            self.stock_voices = voices
            self._stock_voices_fetched_at = now

    def _degraded(self, reason: str, err: Exception) -> Account:
        """Keep the entry alive on a recoverable account-level condition.

        Returns the last-known account so the sensors keep their previous
        values (a placeholder on the very first poll, when there is none), and
        flags the coordinator so the UI can say why. The backend *answered*, so
        this still counts as cloud contact — reachability is about the network,
        not about the account's standing.
        """
        self.degraded = True
        self.degraded_reason = reason
        _LOGGER.warning(
            "Waven account is %s (%s); keeping the entry loaded with stale data",
            reason,
            err,
        )
        self._mark_contact()
        self.tracker.ensure_day(self._local_today())
        return self.data if self.data is not None else Account()

    # --- reachability --------------------------------------------------------
    @callback
    def _mark_contact(self) -> None:
        self.reachable = True
        self.last_contact = dt_util.utcnow().timestamp()

    @callback
    def note_failure(self) -> None:
        """Called by the entities when a live request can't reach the cloud."""
        self.reachable = False

    @callback
    def note_auth_failure(self) -> None:
        """Called by the entities when a LIVE request is rejected as 401/403.

        The poll raises ConfigEntryAuthFailed and starts reauth on its own, but
        that is up to UPDATE_INTERVAL_SECONDS away — until then every utterance
        fails with nothing in the UI saying the key is dead. Start the same
        reauth flow immediately; HA de-duplicates concurrent reauth flows for
        one entry, so a burst of failing requests still shows one repair card.
        """
        self.reachable = False
        self.entry.async_start_reauth(self.hass)

    @property
    def is_reachable(self) -> bool:
        """Fresh-enough successful contact within the staleness window."""
        if not self.reachable or self.last_contact is None:
            return False
        return (
            dt_util.utcnow().timestamp() - self.last_contact
        ) <= REACHABLE_STALE_SECONDS

    # --- daily cap -----------------------------------------------------------
    def _local_today(self) -> str:
        return dt_util.now().date().isoformat()

    def cap_allows(self, estimated_seconds: float) -> bool:
        """Return False when charging ``estimated_seconds`` would reach the cap.

        False → the entity declines (the waven.* services raise
        HomeAssistantError). For TTS that means no audio, so HA raises
        "No TTS from waven" and the pipeline run ends `tts-failed` with nothing
        spoken (HA core has no second TTS engine to fall back to); for STT it
        means an ERROR result with no text. Everything that isn't speech keeps
        running (spec §7). ``daily_cap_minutes <= 0`` disables the cap.

        Counts the holds of requests in flight but places none; the STT and
        TTS entities admit through :meth:`cap_reserve`. The ``waven.*``
        services call this as an early check. ``waven.transcribe`` passes 0
        (duration unknown until transcribed).
        """
        self.tracker.ensure_day(self._local_today())
        return not self.tracker.would_exceed(self.daily_cap_minutes, estimated_seconds)

    @callback
    def cap_reserve(self, estimated_seconds: float) -> object | None:
        """Admit a request and hold ``estimated_seconds`` against the cap.

        Returns None (decline) exactly when :meth:`cap_allows` is False, else a
        token. Pass it to :meth:`cap_release` in a ``finally`` once the cloud
        call ends, then :meth:`record_usage` the real duration with no
        ``await`` in between. Reserving does not refresh the entities (a state
        change per request); releasing does, so a shown hold never outlives its
        request. A reload or restart drops every hold.
        """
        if not self.cap_allows(estimated_seconds):
            return None
        return self.tracker.reserve(estimated_seconds)

    @callback
    def cap_release(self, hold: object) -> None:
        """End a :meth:`cap_reserve` hold; idempotent and safe on a detached household."""
        if self.tracker.release(hold):
            self.async_update_listeners()

    @callback
    def record_usage(
        self,
        kind: str,
        seconds: float,
        *,
        model: str | None = None,
        voice: str | None = None,
        chars: int | None = None,
        ok: bool = True,
        detail: str | None = None,
    ) -> None:
        """Record a completed request, persist, and fire cap notifications."""
        today = self._local_today()
        self.tracker.record(
            kind,
            seconds,
            today_iso=today,
            ts=dt_util.utcnow().isoformat(),
            model=model,
            voice=voice if self.audit_enabled else None,
            chars=chars,
            ok=ok,
            detail=detail if self.audit_enabled else None,
        )
        self._fire_cap_notifications()
        self._store.async_delay_save(self.tracker.to_dict, 5)
        # Refresh sensor state without a network round-trip.
        self.async_update_listeners()

    @callback
    def _fire_cap_notifications(self) -> None:
        cap = self.daily_cap_minutes
        for threshold in self.tracker.newly_crossed(cap):
            from homeassistant.components import persistent_notification

            if threshold >= 100:
                persistent_notification.async_create(
                    self.hass,
                    (
                        "Waven has reached today's voice cap "
                        f"({cap} min). Cloud voice is paused until local "
                        "midnight; your automations keep running."
                    ),
                    title="Waven daily voice cap reached",
                    notification_id=NOTIFY_CAP_100,
                )
            else:
                used = round(self.tracker.used_minutes, 1)
                persistent_notification.async_create(
                    self.hass,
                    (
                        f"Waven voice usage is at {threshold}% of today's "
                        f"{cap} min cap ({used} min used)."
                    ),
                    title="Waven daily voice cap warning",
                    notification_id=NOTIFY_CAP_80,
                )

    def api_key(self) -> str:
        """Return the effective API key as str, preferring options over entry data."""
        return str(self._opt(CONF_API_KEY, ""))

    @callback
    def notify_consent_required(self) -> None:
        """Surface the one HTTP-428 case the config flow can't pre-detect:
        the account validated fine but hasn't accepted the current ToS/Privacy,
        so `/generate` (TTS) and batch STT return 428. The notification id is
        fixed so repeated fires replace rather than stack."""
        from homeassistant.components import persistent_notification

        persistent_notification.async_create(
            self.hass,
            (
                "Waven voice is blocked because this account hasn't accepted "
                "the current Terms of Service and Privacy Policy. Accept them "
                f"in the Waven dashboard at [{CONSENT_URL}]({CONSENT_URL}), "
                "then try again."
            ),
            title="Waven: accept the terms to enable voice",
            notification_id=NOTIFY_CONSENT,
        )

    @callback
    def notify_model_retired(self) -> None:
        """The server retired the voice model this build asked for (HTTP 400
        ``model_retired``, e.g. OmniVoice after the move to Chatterbox). Only an
        integration update fixes it; the fixed id makes repeats replace."""
        from homeassistant.components import persistent_notification

        persistent_notification.async_create(
            self.hass,
            (
                "Waven retired the voice model this version of the integration "
                "uses for cloned voices. Update the Waven integration in HACS to "
                "the latest release, then restart Home Assistant. Stock voices "
                "are unaffected."
            ),
            title="Waven: update the integration",
            notification_id=NOTIFY_MODEL_RETIRED,
        )

    @callback
    def notify_scope_missing(self, err: WavenScopeError) -> None:
        """The key is restricted and lacks a scope a request needs (HTTP 403
        ``insufficient_scope`` / WS 4003). Not an auth failure — reauth with the
        same key cannot fix it — so say which scope to grant instead."""
        from homeassistant.components import persistent_notification

        scopes = ", ".join(f"`{s}`" for s in err.required_scopes) or "a scope it needs"
        persistent_notification.async_create(
            self.hass,
            (
                f"This Waven API key is missing {scopes}. Create a key with "
                "that scope (or an unrestricted key) in the Waven dashboard "
                "under Account → API keys, then re-configure the integration "
                "with it."
            ),
            title="Waven: API key is missing a scope",
            notification_id=NOTIFY_SCOPE,
        )
