"""The Waven integration — hosted STT + TTS for Home Assistant's Assist.

Wake word, VAD and intent matching stay local; this integration ships only the
post-wake utterance to Waven for transcription and the response text back for
synthesis (optionally in a cloned voice). See the spec in the monorepo:
``docs/home-assistant-integration-spec.md``.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import WavenClient
from .const import DEFAULT_REGION, DOMAIN, REGION_HOSTS
from .coordinator import WavenCoordinator
from .services import async_register_services

PLATFORMS: list[Platform] = [
    Platform.STT,
    Platform.TTS,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.NUMBER,
]

type WavenConfigEntry = ConfigEntry[WavenCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register domain services once, independently of household entries."""
    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: WavenConfigEntry) -> bool:
    """Set up Waven from a config entry."""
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
    """Unload a config entry."""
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
