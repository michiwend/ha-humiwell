"""Room control as a humidifier entity: target and on/off. The loop itself runs in the hub.

Away, night or laundry targets are automations that set the target (humidifier.set_humidity).
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components.humidifier import (
    HumidifierAction,
    HumidifierDeviceClass,
    HumidifierEntity,
    HumidifierEntityDescription,
    HumidifierEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity

from . import HumiwellConfigEntry
from .controller import MODES, TARGET_MAX, TARGET_MIN
from .entity import HumiwellEntity


async def async_setup_entry(hass: HomeAssistant, entry: HumiwellConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([HumiwellHumidifier(entry.runtime_data, HumidifierEntityDescription(key="controller"))])


class HumiwellHumidifier(HumiwellEntity, HumidifierEntity, RestoreEntity):
    _attr_name = None                      # the device's name
    _attr_translation_key = "humidifier"
    _attr_supported_features = HumidifierEntityFeature.MODES
    _attr_available_modes = list(MODES)
    _attr_device_class = HumidifierDeviceClass.HUMIDIFIER
    _attr_min_humidity = TARGET_MIN
    _attr_max_humidity = TARGET_MAX

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_extra_data()) is not None:
            self.hub.controller.from_dict(last.as_dict())

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return RestoredExtraData(self.hub.controller.to_dict())

    @property
    def available(self) -> bool:
        return True       # target and on/off can change while the cloud is unreachable

    @property
    def is_on(self) -> bool:
        return self.hub.controller.is_on

    @property
    def mode(self) -> str | None:
        return self.hub.controller.mode

    @property
    def target_humidity(self) -> float | None:
        """None in Sleep/Medium/High set by hand: they have no target. Changes are still
        accepted and kept for room control and Auto (device)."""
        controller = self.hub.controller
        fixed = controller.control == "manual" and self.hub.device.mode not in (None, "auto")
        return None if fixed else controller.target

    @property
    def current_humidity(self) -> float | None:
        room = self.hub.controller.room
        return None if room is None else round(room, 1)

    @property
    def action(self) -> HumidifierAction:
        dev = self.hub.device
        if not self.hub.controller.is_on or dev.power is False:
            return HumidifierAction.OFF
        if (dev.fan_level or 0) > 0 and not dev.blocking:
            return HumidifierAction.HUMIDIFYING
        return HumidifierAction.IDLE

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.hub.controller.attributes(time.time())

    async def async_set_humidity(self, humidity: int) -> None:
        self.hub.set_target(float(humidity))

    async def async_set_mode(self, mode: str) -> None:
        await self.hub.async_set_mode(mode)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.hub.async_turn_on()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.hub.turn_off()
