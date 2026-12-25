"""Domain services for automations; each call selects a loaded household."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from functools import partial
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
import voluptuous as vol

from homeassistant.components import media_source
from homeassistant.components.media_player import async_process_play_media_url
from homeassistant.components.tts.helper import get_engine_instance
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    WavenAuthError,
    WavenConnectionError,
    WavenConsentError,
    WavenError,
    WavenScopeError,
)
from .const import (
    CATEGORIES,
    DEFAULT_CATEGORY,
    DOMAIN,
    MAX_SPEECH_SPEED,
    MIN_SPEECH_SPEED,
    OPTION_CATEGORY,
    OPTION_NONCE,
    OPTION_NOTIFICATION_TARGET,
    OPTION_SPEED,
    OPTION_VOICE,
    STT_SUPPORTED_LANGUAGES,
)
from .coordinator import RELOADED_ERROR, WavenCoordinator, coordinator_for_request
from .quota import KIND_STT
from .routing import (
    language_for_selection,
    normalize_notification_target,
    resolve_tts_request,
)
from .tts import estimate_seconds

_MAX_MEDIA_BYTES = 25 * 1024 * 1024
# The download streams in 64 KiB chunks, so bound the gap between reads
# rather than the whole transfer: a 30 s total cut off a 25 MiB file on any
# link slower than ~7 Mbit/s. The size cap below bounds the transfer itself.
_MEDIA_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=10, sock_read=30)
# A reload cancels `waven.speak` anywhere between the cap gate and the end of a
# blocking `tts.speak`, so the caller cannot simply be told "retry": the
# announcement may already have been synthesized (and charged, on the
# replacement household) and played out of the media player. `waven.transcribe`
# has no such side effect — it is cancelled before anything is recorded — so it
# keeps the plain RELOADED_ERROR.
SPEAK_RELOADED_ERROR = (
    "Waven entry reloaded during the request; the announcement may already "
    "have played — retry only if it did not"
)
_NONEMPTY_STRING = vol.All(cv.string, vol.Length(min=1))


def _notification_target(value: str) -> str:
    target = normalize_notification_target(value)
    if target is None:
        raise vol.Invalid(
            "Notification source or target must contain 1 to 128 characters"
        )
    return target


_ENTRY_FIELDS = {
    vol.Exclusive("entry_id", "household"): _NONEMPTY_STRING,
    vol.Exclusive("device_id", "household"): _NONEMPTY_STRING,
}
_TRANSCRIBE_SCHEMA = vol.All(
    vol.Schema(
        {
            **_ENTRY_FIELDS,
            vol.Exclusive("media_id", "media"): _NONEMPTY_STRING,
            vol.Exclusive("url", "media"): vol.Url(),
            vol.Optional("language"): vol.In(STT_SUPPORTED_LANGUAGES),
            # `voxtral` is the multilingual engine's older name: the backend
            # accepts it forever and saved automations send it, so it stays
            # valid here although services.yaml no longer offers it.
            vol.Optional("model", default="auto"): vol.In(
                ("auto", "parakeet", "cohere", "voxtral")
            ),
        }
    ),
    cv.has_at_least_one_key("media_id", "url"),
)
_SPEAK_SCHEMA = vol.Schema(
    {
        **_ENTRY_FIELDS,
        vol.Required("message"): _NONEMPTY_STRING,
        vol.Required("media_player_entity_id"): vol.All(
            cv.entity_id, vol.Match(r"^media_player\.")
        ),
        vol.Optional(OPTION_CATEGORY, default=DEFAULT_CATEGORY): vol.In(CATEGORIES),
        vol.Optional(OPTION_VOICE): cv.string,
        vol.Optional(OPTION_NOTIFICATION_TARGET): _notification_target,
        vol.Optional(OPTION_SPEED): vol.All(
            vol.Coerce(float), vol.Range(min=MIN_SPEECH_SPEED, max=MAX_SPEECH_SPEED)
        ),
    }
)


@callback
def _entry_for_call(hass: HomeAssistant, call: ServiceCall) -> ConfigEntry:
    entries = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]
    if entry_id := call.data.get("entry_id"):
        entries = [entry for entry in entries if entry.entry_id == entry_id]
    elif device_id := call.data.get("device_id"):
        device = dr.async_get(hass).async_get(device_id)
        entries = [
            entry
            for entry in entries
            if device and entry.entry_id in device.config_entries
        ]
    if len(entries) != 1:
        raise ServiceValidationError(
            "Select one loaded Waven household using entry_id or device_id"
        )
    return entries[0]


async def _async_handle_entry_service(
    hass: HomeAssistant,
    handler: Callable[
        [ServiceCall, ConfigEntry, WavenCoordinator], Coroutine[Any, Any, dict | None]
    ],
    reloaded_error: str,
    call: ServiceCall,
) -> dict | None:
    entry = _entry_for_call(hass, call)
    coordinator = coordinator_for_request(hass, entry)
    # Own a task for this request, so unloading can cancel and await it without
    # cancelling (or waiting on) the calling automation's entire task.
    task = hass.async_create_task(
        handler(call, entry, coordinator), f"Waven {call.service}"
    )
    coordinator.service_tasks.add(task)
    try:
        return await task
    except asyncio.CancelledError as err:
        if coordinator.unloading:
            raise HomeAssistantError(reloaded_error) from err
        raise
    finally:
        coordinator.service_tasks.discard(task)


async def _async_fetch_media(hass: HomeAssistant, data: dict) -> tuple[bytes, str, str]:
    if media_id := data.get("media_id"):
        media = await media_source.async_resolve_media(hass, media_id, None)
        # Core expands and signs HA-local media URLs for authenticated reads.
        url = async_process_play_media_url(hass, media.url)
    else:
        url = data["url"]
    if urlsplit(url).scheme not in ("http", "https"):
        raise ServiceValidationError("Audio must resolve to an HTTP or HTTPS URL")
    try:
        # Media may be hosted outside Waven. Never attach the Waven key or
        # source/retention headers to this download.
        async with async_get_clientsession(hass).get(
            url,
            timeout=_MEDIA_DOWNLOAD_TIMEOUT,
        ) as response:
            response.raise_for_status()
            content_type = response.content_type
            audio = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                audio.extend(chunk)
                if len(audio) > _MAX_MEDIA_BYTES:
                    raise ServiceValidationError(
                        "Audio exceeds the 25 MiB transcription limit"
                    )
    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
        raise HomeAssistantError("Could not download audio for transcription") from err
    if not audio:
        raise ServiceValidationError("Audio is empty")
    return bytes(audio), urlsplit(url).path.rsplit("/", 1)[-1] or "audio", content_type


@callback
def async_register_services(hass: HomeAssistant) -> None:
    """Register ``waven.transcribe`` and ``waven.speak`` once per domain.

    Called by async_setup, not per entry. Each call resolves exactly one loaded
    household (``entry_id`` or ``device_id``) and runs in a task that unloading
    the household cancels. Both pre-check with ``cap_allows``, which counts
    in-flight holds but places none. Transcribe checks 0 s (duration unknown),
    so a completed file can cross the cap. Speak checks max(1, characters / 21 /
    speed) seconds; the TTS entity it calls places the hold and records the usage.

    Calls raise ServiceValidationError for a missing or ambiguous household,
    non-HTTP(S), empty or over-25 MiB media, or an unavailable TTS entity; and
    HomeAssistantError for an exhausted local cap, a failed download, any
    WavenError (after the entities' notifications) or a reload mid-call
    (``RELOADED_ERROR`` / ``SPEAK_RELOADED_ERROR``). media_source and tts.speak
    errors propagate.

    Args:
        hass (HomeAssistant): Hosting instance; the handlers run on its event loop.

    """

    async def transcribe(
        call: ServiceCall, entry: ConfigEntry, coordinator: WavenCoordinator
    ) -> dict:
        if not coordinator.cap_allows(0):
            raise HomeAssistantError("Waven daily voice cap reached")
        audio, filename, content_type = await _async_fetch_media(hass, call.data)
        # Downloading can yield long enough for a reload to replace this
        # household. Resolve its current client immediately before inference.
        coordinator = coordinator_for_request(hass, entry, coordinator)
        # Like streaming STT, duration is unknown before inference. One
        # completed upload can cross the cap and blocks the next request.
        if not coordinator.cap_allows(0):
            raise HomeAssistantError("Waven daily voice cap reached")
        try:
            result = await coordinator.client.async_transcribe_file(
                audio,
                filename=filename,
                content_type=content_type,
                language=call.data.get("language", coordinator.stt_language),
                model=call.data["model"],
                retain_audio=coordinator.retain_audio,
            )
        except WavenError as err:
            if isinstance(err, WavenAuthError):
                coordinator.note_auth_failure()
            elif isinstance(err, WavenConsentError):
                coordinator.notify_consent_required()
            elif isinstance(err, WavenScopeError):
                coordinator.notify_scope_missing(err)
            elif isinstance(err, WavenConnectionError):
                coordinator.note_failure()
            raise HomeAssistantError(str(err)) from err
        coordinator_for_request(hass, entry, coordinator)
        coordinator.record_usage(
            KIND_STT,
            result.audio_seconds,
            model=result.model,
            chars=len(result.text),
            ok=bool(result.text),
        )
        response = {
            "entry_id": entry.entry_id,
            "text": result.text,
            "audio_seconds": result.audio_seconds,
            "model": result.model,
        }
        hass.bus.async_fire("waven_transcription", response, context=call.context)
        return response

    async def speak(
        call: ServiceCall, entry: ConfigEntry, coordinator: WavenCoordinator
    ) -> None:
        message = call.data["message"]
        speed = call.data.get(OPTION_SPEED, coordinator.speech_speed)
        if not coordinator.cap_allows(estimate_seconds(message, speed)):
            raise HomeAssistantError("Waven daily voice cap reached")
        selection = resolve_tts_request(
            call.data,
            coordinator.category_voices(),
            coordinator.notification_voices(),
        )
        entity_id = er.async_get(hass).async_get_entity_id(
            "tts", DOMAIN, f"{entry.entry_id}-tts"
        )
        if entity_id is None or hass.states.get(entity_id) is None:
            raise ServiceValidationError(
                "The selected household's Waven TTS entity is unavailable"
            )
        try:
            entity = get_engine_instance(hass, entity_id)
        except KeyError as err:
            # get_engine_instance indexes hass.data for the TTS manager, so it
            # raises KeyError (not None) when the tts component never loaded.
            # Let that surface as a service error, not an unhandled traceback.
            raise ServiceValidationError(
                "The Home Assistant text-to-speech integration is not loaded"
            ) from err
        if entity is None:
            raise ServiceValidationError(
                "The selected household's Waven TTS entity is unavailable"
            )
        # Core owns media playback; WavenTTSEntity gates again and records the
        # actual synthesis once. HA still consults its memory cache with
        # cache=False; a unique supported option gives each call its own key.
        await hass.services.async_call(
            "tts",
            "speak",
            {
                "entity_id": entity_id,
                "message": message,
                "cache": False,
                "language": language_for_selection(
                    selection,
                    coordinator.voices,
                    supported_languages=entity.supported_languages,
                    default_language=entity.default_language,
                    stock_voices=coordinator.stock_voices,
                ),
                "media_player_entity_id": call.data["media_player_entity_id"],
                "options": {
                    OPTION_CATEGORY: selection.category,
                    OPTION_VOICE: selection.voice_value,
                    OPTION_SPEED: speed,
                    OPTION_NONCE: uuid4().hex,
                },
            },
            blocking=True,
            context=call.context,
        )

    hass.services.async_register(
        DOMAIN,
        "transcribe",
        partial(_async_handle_entry_service, hass, transcribe, RELOADED_ERROR),
        schema=_TRANSCRIBE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "speak",
        partial(_async_handle_entry_service, hass, speak, SPEAK_RELOADED_ERROR),
        schema=_SPEAK_SCHEMA,
    )
