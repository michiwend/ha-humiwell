"""Sensors: the device's readings, and what room control uses and does."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HumiwellConfigEntry
from .controller import STATUSES
from .entity import HumiwellEntity
from .hu5710 import MODE_NAMES
from .hub import HumiwellHub


@dataclass(frozen=True, kw_only=True)
class HumiwellSensorDescription(SensorEntityDescription):
    value_fn: Callable[[HumiwellHub], Any]
    available_fn: Callable[[HumiwellHub], bool] = lambda hub: hub.connected


def _room(hub: HumiwellHub) -> float | None:
    room = hub.controller.room
    return None if room is None else round(room, 1)


SENSORS = (
    HumiwellSensorDescription(
        key="room_humidity", translation_key="room_humidity", device_class=SensorDeviceClass.HUMIDITY,
        native_unit_of_measurement=PERCENTAGE, state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=_room, available_fn=lambda hub: hub.controller.room is not None),  # works without the cloud
    HumiwellSensorDescription(
        key="control_status", translation_key="control_status", device_class=SensorDeviceClass.ENUM,
        options=list(STATUSES),
        value_fn=lambda hub: hub.controller.status,
        available_fn=lambda hub: hub.controller.status is not None),   # works without the cloud
    HumiwellSensorDescription(
        key="internal_humidity", translation_key="internal_humidity",
        device_class=SensorDeviceClass.HUMIDITY, native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda hub: hub.device.internal_rh),
    HumiwellSensorDescription(
        key="temperature", device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS, state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda hub: hub.device.temperature),
    HumiwellSensorDescription(
        key="fan_level", translation_key="fan_level", state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda hub: hub.device.fan_level),
    HumiwellSensorDescription(
        key="mode", translation_key="mode", device_class=SensorDeviceClass.ENUM,
        options=["off", *MODE_NAMES.values()],
        value_fn=lambda hub: (None if hub.device.power is None
                              else "off" if not hub.device.power else hub.device.mode)),
    HumiwellSensorDescription(
        key="device_target", translation_key="device_target", native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda hub: hub.device.target_rh),
    HumiwellSensorDescription(
        key="drying_progress", translation_key="drying_progress", native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda hub: hub.device.drying_progress),
)


async def async_setup_entry(hass: HomeAssistant, entry: HumiwellConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities(HumiwellSensor(entry.runtime_data, d) for d in SENSORS)


class HumiwellSensor(HumiwellEntity, SensorEntity):
    entity_description: HumiwellSensorDescription

    @property
    def available(self) -> bool:
        return self.entity_description.available_fn(self.hub)

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.hub)
