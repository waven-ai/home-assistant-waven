"""Waven streaming speech-to-text entity for Assist.

HA's pipeline hands us raw 16-bit PCM mono 16 kHz; we convert it to float32 and
stream it to Waven's STT WebSocket, returning the final transcript. The daily
cap gates the request: if the household is already over cap we decline and the
pipeline falls through to whatever local STT the user had (spec §7).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterable

from homeassistant.components import stt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import (
    WavenAuthError,
    WavenConnectionError,
    WavenConsentError,
    WavenError,
    WavenQuotaError,
    WavenScopeError,
)
from .const import STT_SUPPORTED_LANGUAGES
from .coordinator import RELOADED_ERROR, WavenCoordinator, coordinator_for_request
from .entity import waven_device_info
from .quota import KIND_STT

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([WavenSTTEntity(entry.runtime_data, entry)])


class WavenSTTEntity(stt.SpeechToTextEntity):
    """Cloud STT backed by Waven's streaming endpoint."""

    _attr_has_entity_name = True
    _attr_name = "Speech-to-text"

    def __init__(self, coordinator: WavenCoordinator, entry: ConfigEntry) -> None:
        self.coordinator = coordinator
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}-stt"
        self._attr_device_info = waven_device_info(entry)

    @property
    def supported_languages(self) -> list[str]:
        return STT_SUPPORTED_LANGUAGES

    @property
    def supported_formats(self) -> list[stt.AudioFormats]:
        return [stt.AudioFormats.WAV]

    @property
    def supported_codecs(self) -> list[stt.AudioCodecs]:
        return [stt.AudioCodecs.PCM]

    @property
    def supported_bit_rates(self) -> list[stt.AudioBitRates]:
        return [stt.AudioBitRates.BITRATE_16]

    @property
    def supported_sample_rates(self) -> list[stt.AudioSampleRates]:
        return [stt.AudioSampleRates.SAMPLERATE_16000]

    @property
    def supported_channels(self) -> list[stt.AudioChannels]:
        return [stt.AudioChannels.CHANNEL_MONO]

    async def async_process_audio_stream(
        self, metadata: stt.SpeechMetadata, stream: AsyncIterable[bytes]
    ) -> stt.SpeechResult:
        # The Assist pipeline owns this call, not waven.speak, so it is NOT in
        # coordinator.service_tasks and unload cancels nothing: a reload
        # mid-utterance leaves `self.coordinator` pointing at a detached
        # tracker whose spend nobody reads. Resolve the loaded household
        # instead. STT has no way to signal "retry" to the pipeline, so unlike
        # TTS a stale household is an ERROR result rather than a raise — but
        # only while there is still something to salvage by refusing. Once the
        # transcript exists the audio is paid for, and the result is returned
        # even if there is nowhere left to record it (see below).
        try:
            coordinator = coordinator_for_request(self.hass, self._entry, self.coordinator)
        except HomeAssistantError:
            _LOGGER.info("Waven STT declined: %s", RELOADED_ERROR)
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)

        # We can't know the utterance length up front; the only honest pre-flight
        # gate is "are we already over the cap?". A single over-run utterance is
        # fine — it just trips the 100% notification and blocks the *next* one.
        if not coordinator.cap_allows(0):
            _LOGGER.info("Waven STT declined: daily voice cap reached")
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)

        language = (metadata.language or coordinator.stt_language).split("-")[0]
        # Pin the mode we actually dispatched: a replacement coordinator may be
        # configured differently, and the audit trail must record what ran.
        mode = coordinator.stt_mode
        try:
            result = await coordinator.client.async_stream_stt(
                stream,
                mode=mode,
                language=language,
                retain_audio=coordinator.retain_audio,
            )
        except WavenAuthError as err:
            # A dead/revoked key. The coordinator poll would eventually raise
            # ConfigEntryAuthFailed, but that is up to one poll interval away —
            # every utterance until then fails silently with nothing in the UI
            # saying why. Start reauth now so the repair card appears.
            _LOGGER.error("Waven STT rejected the API key: %s", err)
            coordinator.note_auth_failure()
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)
        except WavenQuotaError:
            _LOGGER.warning("Waven STT declined upstream: usage limit reached")
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)
        except WavenConsentError as err:
            # WS close 1008 "consent_required": terms, not a usage limit.
            _LOGGER.error("Waven STT blocked: %s", err)
            coordinator.notify_consent_required()
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)
        except WavenScopeError as err:
            _LOGGER.error("Waven STT refused: %s", err)
            coordinator.notify_scope_missing(err)
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)
        except WavenConnectionError as err:
            # Only a genuine connection failure flips the reachability flag.
            _LOGGER.error("Waven STT unreachable: %s", err)
            coordinator.note_failure()
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)
        except WavenError as err:
            # Content/protocol error (e.g. backend error frame) — not a network
            # outage, so leave reachability alone.
            _LOGGER.error("Waven STT failed: %s", err)
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)

        # Streaming an utterance takes seconds, so the reload can also land
        # while we were transcribing. The audio is spent either way; the
        # tracker is persisted per entry, so a replacement coordinator for this
        # entry_id is the same household and is where the usage belongs. Only a
        # household that is gone outright has nowhere to record.
        try:
            coordinator = coordinator_for_request(self.hass, self._entry)
        except HomeAssistantError:
            # The transcript is already in hand and the backend already billed
            # the audio, so discarding it would cost the user the utterance on
            # top of the money. There is simply no live tracker to account on:
            # log it and hand the pipeline the words it paid for. The local cap
            # under-counts by this one request until the next poll.
            _LOGGER.warning(
                "Waven STT recorded no usage for a completed transcript: %s",
                RELOADED_ERROR,
            )
            return stt.SpeechResult(result.text, stt.SpeechResultState.SUCCESS)

        coordinator.record_usage(
            KIND_STT,
            result.audio_seconds,
            model=mode,
            chars=len(result.text),
            ok=bool(result.text),
        )
        return stt.SpeechResult(result.text, stt.SpeechResultState.SUCCESS)
