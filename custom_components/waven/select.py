"""Live voice assignments for the four response categories."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_VOICE_BY_CATEGORY, DEFAULT_CATEGORY_VOICES
from .coordinator import WavenCoordinator
from .entity import WavenLocalEntity
from .routing import build_voice_options


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([
        CategoryVoiceSelect(entry.runtime_data, entry, category)
        for category in CONF_VOICE_BY_CATEGORY
    ])


class CategoryVoiceSelect(WavenLocalEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: WavenCoordinator, entry: ConfigEntry, category: str) -> None:
        super().__init__(coordinator, entry, CONF_VOICE_BY_CATEGORY[category])
        self._category = category
        self._attr_name = f"Voice — {category}"

    @property
    def current_option(self) -> str:
        return self.coordinator.category_voices().get(
            self._category, DEFAULT_CATEGORY_VOICES[self._category],
        )

    @property
    def options(self) -> list[str]:
        values = [o.value for o in build_voice_options(self.coordinator.stock_voices, self.coordinator.voices)]
        # Keep a configured clone selectable through a gallery outage.
        if self.current_option not in values:
            values.append(self.current_option)
        return values

    async def async_select_option(self, option: str) -> None:
        entry = self.coordinator.entry
        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_VOICE_BY_CATEGORY[self._category]: option},
        )
