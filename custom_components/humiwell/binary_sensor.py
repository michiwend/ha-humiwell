"""Binary sensors read from the humidifier: problems, drying, cloud connection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HumiwellConfigEntry
from .entity import HumiwellEntity
from .hu5710 import HU5710

PROBLEMS = ("water", "assembly", "wick")   # alert kinds, see hu5710.error_kinds; "error" below


@dataclass(frozen=True, kw_only=True)
class HumiwellBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[HU5710], bool | None]
    attrs_fn: Callable[[HU5710], dict[str, Any]] | None = None
    always_available: bool = False


BINARY_SENSORS = (
    *(HumiwellBinaryDescription(
        key=kind, translation_key=kind, device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d, kind=kind: kind in d.alerts) for kind in PROBLEMS),
    HumiwellBinaryDescription(   # bits not decoded yet: the raw code is the only clue
        key="error", translation_key="error", device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: "error" in d.alerts,
        attrs_fn=lambda d: {"error_code": d.error_label or None}),
    HumiwellBinaryDescription(
        key="drying", translation_key="drying", device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=lambda d: d.drying),
    HumiwellBinaryDescription(
        key="cloud", translation_key="cloud", device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC, always_available=True,
        value_fn=lambda d: d.connected),
)


async def async_setup_entry(hass: HomeAssistant, entry: HumiwellConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities(HumiwellBinarySensor(entry.runtime_data, d) for d in BINARY_SENSORS)


class HumiwellBinarySensor(HumiwellEntity, BinarySensorEntity):
    entity_description: HumiwellBinaryDescription

    @property
    def available(self) -> bool:
        return self.entity_description.always_available or super().available

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.hub.device)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        return fn(self.hub.device) if fn else None
