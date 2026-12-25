"""The Waven integration — hosted STT + TTS for Home Assistant's Assist.

Wake word, VAD and intent matching stay local; this integration ships only the
post-wake utterance to Waven for transcription and the response text back for
synthesis (optionally in a cloned voice). See the spec in the monorepo:
``docs/home-assistant-integration-spec.md``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import WavenClient
from .const import (
    CONF_STT_LANGUAGE,
    CONF_STT_MODE,
    DEFAULT_REGION,
    DEFAULT_STT_LANGUAGE,
    DOMAIN,
    REGION_HOSTS,
    RETIRED_STT_LANGUAGES,
    STT_MODE_ACCURATE,
    STT_MODE_FAST,
)
from .coordinator import WavenCoordinator
from .services import async_register_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.STT,
    Platform.TTS,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.NUMBER,
]

type WavenConfigEntry = ConfigEntry[WavenCoordinator]

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register domain services once, independently of household entries."""
    async_register_services(hass)
    return True


def _without_fast(settings: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``settings`` with a saved "fast" STT mode replaced by "accurate"."""
    if settings.get(CONF_STT_MODE) == STT_MODE_FAST:
        return {**settings, CONF_STT_MODE: STT_MODE_ACCURATE}
    return dict(settings)


def _without_retired_language(settings: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``settings`` with a retired STT language replaced by the default."""
    if settings.get(CONF_STT_LANGUAGE) in RETIRED_STT_LANGUAGES:
        return {**settings, CONF_STT_LANGUAGE: DEFAULT_STT_LANGUAGE}
    return dict(settings)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Upgrade a stored household entry before setup; HA calls it once per bump.

    1.1 → 1.2: "fast" was the retired Moonshine tier and the server already ran
    it on Parakeet, exactly what "accurate" selects. Rewriting it in both data
    and options means the integration never sends ``latency_mode="fast"``;
    transcription is unchanged.

    1.2 → 1.3: Hindi ("hi") is no longer a speech-to-text language, so a saved
    Hindi STT language becomes DEFAULT_STT_LANGUAGE ("en"), the value the
    integration already uses when none is saved; the options form offers no
    other fallback, and a value outside its list would make the form
    unsavable. Hindi text-to-speech is unaffected.

    An older integration still loads a newer-minor entry: the same major
    version needs no migration there.

    Args:
        hass (HomeAssistant): Hosting instance.
        entry (ConfigEntry): The stored household, not yet set up.

    Returns:
        bool: False for an entry from a newer major version (a downgrade HA
            cannot undo); True once the entry is current.

    """
    # Keep the numbers in step with WavenConfigFlow.VERSION / MINOR_VERSION.
    if entry.version > 1:
        _LOGGER.error(
            "Waven entry %s is version %s.%s, newer than this integration supports",
            entry.title,
            entry.version,
            entry.minor_version,
        )
        return False
    if entry.minor_version < 2:
        hass.config_entries.async_update_entry(
            entry,
            data=_without_fast(entry.data),
            options=_without_fast(entry.options),
            minor_version=2,
        )
        _LOGGER.debug("Migrated Waven entry %s to version 1.2", entry.title)
    if entry.minor_version < 3:
        hass.config_entries.async_update_entry(
            entry,
            data=_without_retired_language(entry.data),
            options=_without_retired_language(entry.options),
            minor_version=3,
        )
        _LOGGER.debug("Migrated Waven entry %s to version 1.3", entry.title)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: WavenConfigEntry) -> bool:
    """Set up one Waven household from its config entry on HA's event loop.

    Restores the local cap tracker, runs the first poll, then forwards the six
    platforms and adds the update listener (it reloads only for connection or
    pipeline keys; voice, cap and privacy options apply live).

    Args:
        hass (HomeAssistant): Hosting instance.
        entry (WavenConfigEntry): The household; runtime_data receives the coordinator.

    Returns:
        bool: True once the platforms are forwarded.

    Raises:
        ConfigEntryAuthFailed: The first poll's key was rejected; HA starts reauth.
        ConfigEntryNotReady: The first poll could not connect or failed
            unclassified; HA retries. Quota, consent and scope refusals degrade
            the coordinator instead of raising.
        TypeError: The stored tracker holds a non-numeric field (hand edit).
        ValueError: The stored tracker holds an unparsable number (hand edit).

    """
    session = async_get_clientsession(hass)

    # Region host honours an options override; fall back to the entry data.
    region = entry.options.get("region", entry.data.get("region", DEFAULT_REGION))
    host = REGION_HOSTS.get(region, REGION_HOSTS[DEFAULT_REGION])

    api_key = entry.options.get("api_key", entry.data.get("api_key", ""))
    client = WavenClient(session, api_key, host)

    coordinator = WavenCoordinator(hass, entry, client)
    await coordinator.async_load_store()
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    @callback
    def remove_coordinator() -> None:
        hass.data[DOMAIN].pop(entry.entry_id, None)

    entry.async_on_unload(remove_coordinator)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: WavenConfigEntry) -> bool:
    """Unload one household on HA's event loop, persisting its cap first.

    Cancels and awaits in-flight ``waven.*`` service tasks (their callers get a
    HomeAssistantError), writes the tracker past the 5 s delayed save, then
    unloads the platforms. Assist's own STT/TTS calls are not cancelled; they
    re-resolve the household before recording usage.

    Args:
        hass (HomeAssistant): Hosting instance.
        entry (WavenConfigEntry): The household's loaded entry.

    Returns:
        bool: Whether every platform unloaded; False resets ``unloading`` so the
            coordinator stops refusing new work.

    """
    coordinator = entry.runtime_data
    await coordinator.async_cancel_service_tasks()
    # Service requests are stopped and `unloading` now refuses new accounting,
    # so the tracker is final. Persist it before the platforms go away: a
    # reload inside record_usage's 5 s delayed-save window would otherwise load
    # the previous write and hand the household back its spent minutes.
    await coordinator.async_flush_store()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unloaded:
        coordinator.unloading = False
    return unloaded


async def _async_reload_entry(hass: HomeAssistant, entry: WavenConfigEntry) -> None:
    """Reload connection / pipeline settings; apply other options live."""
    coordinator = entry.runtime_data
    if coordinator.reload_options() != coordinator.loaded_options:
        await hass.config_entries.async_reload(entry.entry_id)
    else:
        coordinator.async_update_listeners()
