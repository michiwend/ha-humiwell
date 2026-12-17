"""Humiwell: Philips humidifiers on the Air+ cloud in Home Assistant, with room control."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .hub import HumiwellHub

PLATFORMS = [Platform.BINARY_SENSOR, Platform.HUMIDIFIER, Platform.LIGHT, Platform.SENSOR, Platform.SWITCH]

type HumiwellConfigEntry = ConfigEntry[HumiwellHub]

async def async_setup_entry(hass: HomeAssistant, entry: HumiwellConfigEntry) -> bool:
    hub = HumiwellHub(hass, entry)
    await hub.async_start()            # raises ConfigEntryNotReady / ConfigEntryAuthFailed
    entry.runtime_data = hub
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    hub.start_control()                # after the humidifier entity restored the memory
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HumiwellConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded

