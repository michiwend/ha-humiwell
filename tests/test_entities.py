"""Device entities follow the shadow; nothing is ever sent to the device (read-only step)."""

from __future__ import annotations

import asyncio

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.humiwell.const import CONF_AUTH, CONF_DEVICE_ID, CONF_MODEL, DOMAIN

from .conftest import DEVICE_ID, MSECRET, report


async def _flush(hass: HomeAssistant) -> None:
    """Let the hub's background task pick up queued device updates."""
    for _ in range(3):
        await asyncio.sleep(0)
    await hass.async_block_till_done()


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DEVICE_ID, title="Humidifier",
                            data={CONF_AUTH: {"msecret": MSECRET, "user_id": "uid", "jwt": "x"},
                                  CONF_DEVICE_ID: DEVICE_ID, CONF_MODEL: "HU5710/00"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_states_follow_device(hass: HomeAssistant, fake_device) -> None:
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED

    assert hass.states.get("sensor.humidifier_built_in_humidity").state == "59"
    assert hass.states.get("sensor.humidifier_temperature").state == "21.5"
    assert hass.states.get("sensor.humidifier_fan_level").state == "2"
    assert hass.states.get("sensor.humidifier_device_mode").state == "medium"
    assert hass.states.get("binary_sensor.humidifier_water_tank_empty").state == "off"
    assert hass.states.get("binary_sensor.humidifier_cloud_connection").state == "on"

    # The tank runs dry (0xC100 sent signed); the device reports its drying progress
    dev = entry.runtime_data.device.dev
    report(dev, {"D03240": 0xC100 - 0x10000})
    await _flush(hass)
    assert hass.states.get("binary_sensor.humidifier_water_tank_empty").state == "on"
    assert hass.states.get("binary_sensor.humidifier_drying_wick").state == "off"
    report(dev, {"D0313A": 7})
    await _flush(hass)
    assert hass.states.get("binary_sensor.humidifier_drying_wick").state == "on"
    assert hass.states.get("sensor.humidifier_drying_progress").state == "7"
    assert hass.states.get("binary_sensor.humidifier_other_error").state == "off"

    # A bit we can't decode: Other error, with the code
    report(dev, {"D03240": 0xC140 - 0x10000})
    await _flush(hass)
    err = hass.states.get("binary_sensor.humidifier_other_error")
    assert err.state == "on" and err.attributes["error_code"] == "0xC140"

    # Switched off on the device
    report(dev, {"D03102": 0})
    await _flush(hass)
    assert hass.states.get("sensor.humidifier_device_mode").state == "off"
    assert hass.states.get("sensor.humidifier_fan_level").state == "0"

    assert fake_device == []   # read-only: no command was sent

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_disconnect_makes_entities_unavailable(hass: HomeAssistant, fake_device) -> None:
    entry = await _setup(hass)
    hub = entry.runtime_data
    hub.device.dev._connected.clear()
    await hub._check_connection()      # reconnects (fake connect succeeds)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.humidifier_device_mode").state == "medium"

    # Reconnect fails: unavailable, but the cloud-connection sensor stays and says off
    async def fail(*a, **k):
        raise OSError("network down")
    hub.device.dev._connected.clear()
    hub.device.dev.connect = fail
    await hub._check_connection()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.humidifier_device_mode").state == "unavailable"
    assert hass.states.get("binary_sensor.humidifier_cloud_connection").state == "off"


async def test_setup_retries_when_cloud_unreachable(hass: HomeAssistant, fake_device) -> None:
    from unittest.mock import patch

    async def fail(self, timeout=20):
        raise OSError("network down")
    with patch("custom_components.humiwell.airplus.AirPlusDevice.connect", fail):
        entry = MockConfigEntry(domain=DOMAIN, unique_id=DEVICE_ID, title="Humidifier",
                                data={CONF_AUTH: {"msecret": MSECRET, "user_id": "uid"}, CONF_DEVICE_ID: DEVICE_ID})
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY


def test_error_kinds() -> None:
    from custom_components.humiwell.hu5710 import error_kinds
    assert error_kinds(0) == []
    assert error_kinds(0xC120) == ["water", "wick"]
    assert error_kinds(0xC900) == ["water"]          # dried and switched off: no alert of its own
    assert error_kinds(0xC800) == []
    assert error_kinds(0xC040) == ["error"]
    assert error_kinds(0xC000) == ["error"]


async def test_light(hass: HomeAssistant, fake_device) -> None:
    entry = await _setup(hass)
    dev = entry.runtime_data.device.dev
    light = "light.humidifier_light"
    assert hass.states.get(light).state == "off"

    async def call(service, **data):
        await hass.services.async_call("light", service, {"entity_id": light, **data}, blocking=True)

    await call("turn_on")                                    # default: the humidity light
    assert fake_device[-1] == {"D03135": 1}
    await call("turn_on", effect="dawn", brightness=60)      # ambient, low
    assert fake_device[-1] == {"D03135": 2, "D03137": 2, "D03105": 115}

    report(dev, {"D03135": 2, "D03137": 2, "D03105": 115, "D03104": 115})   # the device reports it
    await _flush(hass)
    st = hass.states.get(light)
    assert st.state == "on" and st.attributes["effect"] == "dawn" and st.attributes["brightness"] == 128
    assert st.attributes["effect_list"] == ["humidity", "warm", "dawn", "calm", "breath"]

    await call("turn_on", brightness=255)                    # keeps the effect
    assert fake_device[-1] == {"D03105": 123}
    await call("turn_off")
    assert fake_device[-1] == {"D03135": 0}

    report(dev, {"D03102": 0})                                # device off: so is its light
    await _flush(hass)
    assert hass.states.get(light).state == "off"
