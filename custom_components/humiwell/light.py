"""The humidifier's light: off, the humidity light, or an ambient effect; brightness low/high."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ColorMode,
    LightEntity,
    LightEntityDescription,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HumiwellConfigEntry
from .entity import HumiwellEntity
from .hu5710 import AMBIENT_EFFECTS, LIGHT_AMBIENT, LIGHT_HUMIDITY

HUMIDITY = "humidity"                  # the effect that is the humidity light
LOW, HIGH = 128, 255                   # HA brightness for the device's two levels


async def async_setup_entry(hass: HomeAssistant, entry: HumiwellConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([HumiwellLight(entry.runtime_data, LightEntityDescription(key="light", translation_key="light"))])


class HumiwellLight(HumiwellEntity, LightEntity):
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_supported_features = LightEntityFeature.EFFECT
    _attr_effect_list = [HUMIDITY, *AMBIENT_EFFECTS.values()]

    @property
    def is_on(self) -> bool | None:
        light = self.hub.device.light
        return None if light is None else light != 0

    @property
    def brightness(self) -> int | None:
        return (HIGH if self.hub.device.light_high else LOW) if self.is_on else None

    @property
    def effect(self) -> str | None:
        dev = self.hub.device
        if dev.light == LIGHT_HUMIDITY:
            return HUMIDITY
        return dev.light_effect if dev.light == LIGHT_AMBIENT else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        dev = self.hub.device
        effect = kwargs.get(ATTR_EFFECT) or self.effect or HUMIDITY
        high = None if ATTR_BRIGHTNESS not in kwargs else kwargs[ATTR_BRIGHTNESS] > LOW
        if effect == HUMIDITY:
            dev.set_light(LIGHT_HUMIDITY, high=high)
        else:
            dev.set_light(LIGHT_AMBIENT, effect, high)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.hub.device.set_light(0)
