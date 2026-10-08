"""Household's local-day cap, applied without restarting voice entities."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DAILY_CAP_MINUTES, MAX_DAILY_CAP_MINUTES, MIN_DAILY_CAP_MINUTES
from .coordinator import WavenCoordinator
from .entity import WavenLocalEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([DailyVoiceCapNumber(entry.runtime_data, entry)])


class DailyVoiceCapNumber(WavenLocalEntity, NumberEntity):
    _attr_name = "Daily voice cap"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = "min"
    _attr_native_min_value = MIN_DAILY_CAP_MINUTES
    _attr_native_max_value = MAX_DAILY_CAP_MINUTES
    _attr_native_step = 5
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: WavenCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "daily_cap")

    @property
    def native_value(self) -> float:
        return self.coordinator.daily_cap_minutes

    async def async_set_native_value(self, value: float) -> None:
        entry = self.coordinator.entry
        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_DAILY_CAP_MINUTES: int(value)},
        )
