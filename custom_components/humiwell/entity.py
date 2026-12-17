"""Base entity: one device per humidifier, updated through the hub (a push coordinator)."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MODEL, DOMAIN, MANUFACTURER
from .hub import HumiwellHub


class HumiwellEntity(CoordinatorEntity[HumiwellHub]):
    _attr_has_entity_name = True

    def __init__(self, hub: HumiwellHub, description: EntityDescription):
        super().__init__(hub)
        self.hub = hub
        self.entity_description = description
        dev = hub.device
        self._attr_unique_id = f"{dev.id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, dev.id)},
            name=dev.name,
            manufacturer=MANUFACTURER,
            model=hub.entry.data.get(CONF_MODEL),
        )

    @property
    def available(self) -> bool:
        return self.hub.connected     # while disconnected the device's values are stale
