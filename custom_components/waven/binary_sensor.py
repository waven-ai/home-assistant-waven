"""Binary sensors: cloud reachability and daily-cap-reached state.

These drive the spec's graceful-degradation card — a user can self-diagnose
("cloud reachable: no") and see when voice has paused for the day without
filing a ticket.
"""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import WavenCoordinator
from .entity import WavenCoordinatorEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register reachability and cap sensors on HA's event loop.

    Args:
        hass (HomeAssistant): Hosting instance; unused by this platform setup.
        entry (ConfigEntry): Loaded entry with a WavenCoordinator in runtime_data.
        async_add_entities (AddEntitiesCallback): HA callback accepting new entities.

    """
    coordinator = entry.runtime_data
    async_add_entities(
        [
            CloudReachableSensor(coordinator, entry),
            DailyCapReachedSensor(coordinator, entry),
        ]
    )


class CloudReachableSensor(WavenCoordinatorEntity, BinarySensorEntity):
    """Connectivity sensor for the household's link to Waven; always available.

    On while the last poll that reached the backend (degraded answers count) is
    within REACHABLE_STALE_SECONDS (1860 s at the defaults). A connection failure,
    or a live request rejected as 401/403, turns it off until the next good poll.
    """

    _attr_name = "Cloud reachable"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: WavenCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "cloud_reachable")

    @property
    def is_on(self) -> bool:
        """bool: Whether the last successful cloud contact is still fresh."""
        return self.coordinator.is_reachable

    @property
    def available(self) -> bool:
        # Always available — its whole job is to report up/down.
        """bool: Always true so cloud outages remain visible."""
        return True


class DailyCapReachedSensor(WavenCoordinatorEntity, BinarySensorEntity):
    """Problem sensor: on once local-day usage reaches the cap (inclusive)."""

    _attr_name = "Daily cap reached"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: WavenCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "cap_reached")

    @property
    def is_on(self) -> bool:
        """bool: Whether recorded usage reaches the enabled local daily cap."""
        return self.coordinator.tracker.is_over_cap(self.coordinator.daily_cap_minutes)

    @property
    def available(self) -> bool:
        """bool: Always true, including during cloud outages."""
        return True
