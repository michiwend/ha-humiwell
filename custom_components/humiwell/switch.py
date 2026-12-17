"""Keep key beep off: the HU5710 turns its key beep back on whenever it's switched off;
while this is on, it's switched off again. Turning the beep on on the device or in the app
turns this off."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import STATE_ON, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import HumiwellConfigEntry
from .entity import HumiwellEntity


async def async_setup_entry(hass: HomeAssistant, entry: HumiwellConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([KeepBeepOffSwitch(entry.runtime_data, SwitchEntityDescription(
        key="keep_beep_off", translation_key="keep_beep_off", entity_category=EntityCategory.CONFIG))])


class KeepBeepOffSwitch(HumiwellEntity, SwitchEntity, RestoreEntity):
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None and last.state == STATE_ON:
            self.hub.device.set_keep_beep_off(True)

    @property
    def is_on(self) -> bool:
        return self.hub.device.keep_beep_off

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.hub.device.set_keep_beep_off(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.hub.device.set_keep_beep_off(False)
        self.async_write_ha_state()
