"""The control loop as a humidifier entity, against a fake device and fake room sensors."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.humiwell.const import CONF_AUTH, CONF_DEVICE_ID, DOMAIN

from .conftest import DEVICE_ID, MSECRET, report

ENTITY = "humidifier.humidifier"
ROOM = "sensor.room"
HIGH, MEDIUM, SLEEP = {"D0310C": 65}, {"D0310C": 19}, {"D0310C": 17}
OFF = {"D03102": 0}


def room(hass: HomeAssistant, value) -> None:
    hass.states.async_set(ROOM, str(value), {"device_class": "humidity", "unit_of_measurement": "%"},
                          force_update=True)


async def flush(hass: HomeAssistant) -> None:
    for _ in range(3):
        await asyncio.sleep(0)
    await hass.async_block_till_done()


async def setup(hass: HomeAssistant, **advanced) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DEVICE_ID, title="Humidifier",
                            data={CONF_AUTH: {"msecret": MSECRET, "user_id": "uid", "jwt": "x"},
                                  CONF_DEVICE_ID: DEVICE_ID},
                            options={"sensors": [ROOM], "sensor_settings": advanced})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await flush(hass)
    return entry


async def call(hass: HomeAssistant, service: str, **data) -> None:
    await hass.services.async_call("humidifier", service, {"entity_id": ENTITY, **data}, blocking=True)
    await flush(hass)


async def set_target(hass: HomeAssistant, freezer: FrozenDateTimeFactory, humidity: int) -> None:
    """Set the target and let it settle (it's acted on 3 s after the last change)."""
    await call(hass, "set_humidity", humidity=humidity)
    freezer.tick(timedelta(seconds=4))
    async_fire_time_changed(hass)
    await flush(hass)


def status(hass: HomeAssistant) -> str:
    return hass.states.get("sensor.humidifier_control_status").state


async def minutes(hass: HomeAssistant, freezer: FrozenDateTimeFactory, n: float) -> None:
    """Let n minutes pass, one control step per minute."""
    for _ in range(int(n)):
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await flush(hass)


async def test_controls_from_room_sensor(hass, fake_device, freezer) -> None:
    room(hass, 50)
    await setup(hass, averaging_window=0)
    await set_target(hass, freezer, 55)
    st = hass.states.get(ENTITY)
    assert st.state == "on"
    assert st.attributes["current_humidity"] == 50
    assert st.attributes["humidity"] == 55
    assert fake_device[-1] == HIGH                 # 5 % below target: high

    room(hass, 58.5)                               # 3.5 % above: off
    await minutes(hass, freezer, 1)
    assert fake_device[-1] == OFF
    assert hass.states.get(ENTITY).attributes["sending"] == "off"


async def test_history_grows_between_slow_readings(hass, fake_device, freezer) -> None:
    """An on-change sensor that stays quiet: the history term still builds up every minute."""
    room(hass, 54)
    await setup(hass)
    await set_target(hass, freezer, 55)
    first = hass.states.get(ENTITY).attributes["history"]
    await minutes(hass, freezer, 10)               # no new reading
    assert hass.states.get(ENTITY).attributes["history"] > first + 0.5


async def test_no_sensor_falls_back_to_builtin(hass, fake_device, freezer) -> None:
    """Built-in 59 % at medium while the room reads 51: offset 8. Without the room sensor
    the room is estimated as built-in minus 8."""
    room(hass, 51)
    entry = await setup(hass, averaging_window=0)
    await set_target(hass, freezer, 55)
    await minutes(hass, freezer, 5)                # learn the offset
    events = async_capture_events(hass, f"{DOMAIN}_event")
    hass.states.async_set(ROOM, "unavailable")
    await minutes(hass, freezer, 1)
    st = hass.states.get(ENTITY)
    assert status(hass) == "room_builtin"
    assert st.attributes["current_humidity"] == 51
    report(entry.runtime_data.device.dev, {"D03125": 66})   # built-in rises: room ~58, above target
    await minutes(hass, freezer, 1)
    assert fake_device[-1] == OFF
    assert any(e.data["kind"] == "sensor" for e in events)

    room(hass, 50)                                 # back
    await minutes(hass, freezer, 1)
    assert status(hass) == "room"


async def test_no_sensor_without_fallback_holds(hass, fake_device, freezer) -> None:
    room(hass, 50)
    await setup(hass, builtin_fallback=False)
    await set_target(hass, freezer, 55)
    assert fake_device[-1] == HIGH
    hass.states.async_set(ROOM, "unavailable")
    await minutes(hass, freezer, 120)
    assert status(hass) == "no_room_reading"
    assert fake_device[-1] == HIGH                 # kept


async def test_stale_sensor_times_out(hass, fake_device, freezer) -> None:
    room(hass, 50)
    await setup(hass, sensor_timeout=15, builtin_fallback=False)
    await minutes(hass, freezer, 16)               # the sensor never reports again
    st = hass.states.get(ENTITY)
    assert st.attributes["sensors_used"] == []
    assert status(hass) == "no_room_reading"


async def test_min_level_sleep_and_safety(hass, fake_device, freezer) -> None:
    room(hass, 59)                                 # 4 % above target 55
    await setup(hass, min_level="sleep", safety_margin=5, averaging_window=0)
    await set_target(hass, freezer, 55)
    assert fake_device[-1] == SLEEP                # would be off; lowest level is sleep
    room(hass, 60.5)                               # above target + 5: safety off
    await minutes(hass, freezer, 1)
    assert fake_device[-1] == OFF
    room(hass, 59.5)                               # less than 1 % below the limit: stays off
    await minutes(hass, freezer, 1)
    assert fake_device[-1] == OFF
    room(hass, 58.9)
    await minutes(hass, freezer, 1)
    assert fake_device[-1] == SLEEP


async def test_turn_off_switches_off_once_then_hands_off(hass, fake_device, freezer) -> None:
    room(hass, 50)
    await setup(hass)
    await set_target(hass, freezer, 55)
    await call(hass, "turn_off")
    assert fake_device[-1] == OFF
    fake_device.clear()
    await minutes(hass, freezer, 5)
    assert fake_device == []                       # hands off while off
    await call(hass, "turn_on")
    assert fake_device[-1] == HIGH


async def test_button_on_device_pauses_until_turned_on(hass, fake_device, freezer) -> None:
    room(hass, 50)
    entry = await setup(hass)
    await set_target(hass, freezer, 55)
    fake_device.clear()
    # Someone presses the mode button: sleep, reported without StatusType "control"
    report(entry.runtime_data.device.dev, {"D0310C": 17})
    await flush(hass)
    await minutes(hass, freezer, 3)
    assert status(hass) == "manual"
    assert fake_device == []
    await call(hass, "turn_on")
    assert status(hass) == "room"
    assert fake_device[-1] == HIGH


async def command_sent(hass, freezer) -> tuple:
    """Room control sends high; returns the device and the three documents that carry it
    out: our `desired` write, the device's "control" report, its "status" report."""
    room(hass, 50)
    entry = await setup(hass)
    await set_target(hass, freezer, 55)
    dev = entry.runtime_data.device.dev
    return dev, (dev.shadow.command(), dev.shadow.report(HIGH, "control"), dev.shadow.report({"D0310D": 3}))


async def test_own_command_keeps_control(hass, fake_device, freezer) -> None:
    dev, documents = await command_sent(hass, freezer)
    for doc in documents:
        dev._on_document(doc)
    await flush(hass)
    assert status(hass) == "room"


async def test_own_command_with_its_control_report_lost(hass, fake_device, freezer) -> None:
    dev, (ours, control, status_report) = await command_sent(hass, freezer)
    dev._on_document(ours)
    dev._on_document(status_report)                # "previous" holds the lost report
    await flush(hass)
    assert status(hass) == "room"


async def test_own_command_with_its_reports_swapped(hass, fake_device, freezer) -> None:
    """The likely cause of a night in manual: "status" overtook "control"."""
    dev, (ours, control, status_report) = await command_sent(hass, freezer)
    dev._on_document(ours)
    dev._on_document(status_report)
    dev._on_document(control)
    await flush(hass)
    assert status(hass) == "room"
    assert dev.reported["D0310D"] == 3


async def test_changes_while_away_keep_control(hass, fake_device, freezer) -> None:
    """Nobody can say who changed what while we weren't following: control stays."""
    dev, documents = await command_sent(hass, freezer)
    dev._on_document(documents[-1])                # two documents lost
    await flush(hass)
    assert status(hass) == "room"
    dev.shadow.report({"D0310C": 17})              # a change while disconnected...
    await dev.connect()                            # ...seen in the snapshot after reconnecting
    await flush(hass)
    assert status(hass) == "room"


async def test_purge_when_builtin_sensor_nears_cutoff(hass, fake_device, freezer) -> None:
    room(hass, 54.5)                               # needs a little: sleep
    entry = await setup(hass)
    await set_target(hass, freezer, 55)
    assert fake_device[-1] == SLEEP
    report(entry.runtime_data.device.dev, {"D03125": 69})
    await flush(hass)
    await minutes(hass, freezer, 1)
    assert fake_device[-1] == HIGH
    assert hass.states.get(ENTITY).attributes["purge_left"] > 0
    report(entry.runtime_data.device.dev, {"D03125": 60})
    await minutes(hass, freezer, 5)                # 4 min purge over
    assert fake_device[-1] != HIGH


def press(entry, **shadow) -> None:
    """A button on the device: reported without StatusType 'control'."""
    report(entry.runtime_data.device.dev, shadow)


async def test_auto_on_device_resumes(hass, fake_device, freezer) -> None:
    room(hass, 50)
    entry = await setup(hass)
    await set_target(hass, freezer, 55)
    press(entry, D0310C=17)                        # sleep: paused
    await flush(hass)
    assert status(hass) == "manual"
    fake_device.clear()
    press(entry, D0310C=0)                         # Auto: resumed
    await flush(hass)
    await minutes(hass, freezer, 1)
    assert status(hass) == "room"
    assert fake_device[-1] == HIGH


async def test_auto_on_device_can_pause(hass, fake_device, freezer) -> None:
    room(hass, 50)
    entry = await setup(hass, device_auto="pause")
    press(entry, D0310C=0)
    await flush(hass)
    assert status(hass) == "manual"


async def test_auto_on_device_takes_its_target(hass, fake_device, freezer) -> None:
    room(hass, 50)
    entry = await setup(hass, device_auto="resume_target")
    await set_target(hass, freezer, 55)
    fake_device.clear()
    press(entry, D0310C=0, D03128=55)              # Auto
    await flush(hass)
    for target in (60, 58):                        # humidity button, 3 s apart: the wait restarts
        freezer.tick(timedelta(seconds=3))
        press(entry, D03128=target)
        await flush(hass)
    freezer.tick(timedelta(seconds=3))
    async_fire_time_changed(hass)
    await flush(hass)
    assert status(hass) == "handover"
    assert fake_device == []                       # leaves the device in Auto meanwhile
    freezer.tick(timedelta(seconds=3))
    async_fire_time_changed(hass)
    await flush(hass)
    assert hass.states.get(ENTITY).attributes["humidity"] == 58
    assert status(hass) == "room"
    assert fake_device[-1] == HIGH


async def test_cycling_through_auto_does_not_take_over(hass, fake_device, freezer) -> None:
    """Mode button: sleep, Auto, medium, one second apart. Passing Auto mustn't resume."""
    room(hass, 50)
    entry = await setup(hass)
    await set_target(hass, freezer, 55)
    for mode in (17, 0, 19):
        press(entry, D0310C=mode)
        await flush(hass)
        freezer.tick(timedelta(seconds=1))
    fake_device.clear()
    await minutes(hass, freezer, 2)
    assert status(hass) == "manual"
    assert fake_device == []                       # left on medium as chosen


async def test_beep_is_kept_off(hass, fake_device, freezer) -> None:
    room(hass, 50)
    entry = await setup(hass)
    switch = "switch.humidifier_keep_key_beep_off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    fake_device.clear()
    press(entry, D03130=1, D03102=0)               # switched off: the device turns its beep on
    await flush(hass)
    assert {"D03130": 0} not in fake_device        # not while off: switching on resets it anyway
    press(entry, D03130=1, D03102=1)               # switched on: beep on again
    await flush(hass)
    assert {"D03130": 0} in fake_device
    assert hass.states.get(switch).state == "on"
    report(entry.runtime_data.device.dev, {"D03130": 0})   # the device confirms
    await flush(hass)
    freezer.tick(timedelta(seconds=60))
    fake_device.clear()
    press(entry, D03130=1)                         # beep turned on by hand: stop keeping it off
    await flush(hass)
    assert hass.states.get(switch).state == "off"
    assert {"D03130": 0} not in fake_device


async def test_target_changes_settle_first(hass, fake_device, freezer) -> None:
    """Dragging the dial: only the final target is acted on."""
    room(hass, 54.5)                               # target 55: sleep; 58 or 60 would be high
    await setup(hass, averaging_window=0)
    await set_target(hass, freezer, 55)
    assert fake_device[-1] == SLEEP
    fake_device.clear()
    for t in (56, 58, 60, 57, 55):
        await call(hass, "set_humidity", humidity=t)
        freezer.tick(timedelta(seconds=1))
    assert hass.states.get(ENTITY).attributes["humidity"] == 55
    freezer.tick(timedelta(seconds=4))
    async_fire_time_changed(hass)
    await flush(hass)
    assert all(sent == SLEEP for sent in fake_device)   # the passing 58 and 60 were never acted on


async def test_options_apply_without_restart(hass, fake_device, freezer) -> None:
    hass.states.async_set("sensor.other", "50", {"device_class": "humidity"})
    room(hass, 60)
    entry = await setup(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(
        r["flow_id"], {"sensors": ["sensor.other"], "min_level": "sleep", "safety_enabled": True, "safety_margin": 5,
                             "device_auto": "resume", "sensor_settings": {}, "tuning": {}, "purge": {}})
    await flush(hass)
    assert entry.options["sensors"] == ["sensor.other"]
    assert hass.states.get(ENTITY).attributes["sensors_used"] == ["sensor.other"]


async def test_room_humidity_sensor(hass, fake_device, freezer) -> None:
    room(hass, 51.26)
    await setup(hass, averaging_window=0)
    await minutes(hass, freezer, 1)
    assert hass.states.get("sensor.humidifier_room_humidity").state == "51.3"
    assert status(hass) == "room"
    hass.states.async_set(ROOM, "unavailable")
    await minutes(hass, freezer, 1)
    assert status(hass) == "room_builtin"


async def test_dried_and_switched_off_resumes_after_refill(hass, fake_device, freezer) -> None:
    """Tank empty: the device dries the wick, then switches itself off (bit 0x0800). That's no
    button press: once the tank is refilled, room control switches it on again."""
    room(hass, 50)
    entry = await setup(hass, averaging_window=0)
    await set_target(hass, freezer, 55)
    dev = entry.runtime_data.device.dev
    events = async_capture_events(hass, f"{DOMAIN}_event")
    report(dev, {"D03240": 0xC100 - 0x10000, "D0313A": 1})
    await minutes(hass, freezer, 1)
    assert status(hass) == "device_problem"
    report(dev, {"D03102": 0, "D0313A": 0, "D03240": 0xC900 - 0x10000})   # dried: off by itself
    await minutes(hass, freezer, 1)
    assert status(hass) == "device_problem"
    assert hass.states.get("binary_sensor.humidifier_other_error").state == "off"
    dried = [e.data for e in events if e.data["kind"] == "dried"]
    assert dried and dried[0]["finished"] and "switched itself off" in dried[0]["message"]

    fake_device.clear()
    report(dev, {"D03240": 0xC800 - 0x10000})                          # refilled, still off
    await minutes(hass, freezer, 1)
    assert status(hass) == "room"
    assert fake_device[-1] == {"D03102": 1, **HIGH}


async def test_refill_while_drying(hass, fake_device, freezer) -> None:
    room(hass, 50)
    entry = await setup(hass, averaging_window=0)
    dev = entry.runtime_data.device.dev
    events = async_capture_events(hass, f"{DOMAIN}_event")
    report(dev, {"D03240": 0xC100 - 0x10000, "D0313A": 1})
    await flush(hass)
    await minutes(hass, freezer, 16)
    report(dev, {"D03240": 0, "D0313A": 0})
    await flush(hass)
    dried = [e.data for e in events if e.data["kind"] == "dried"]
    assert dried == [{"kind": "dried", "message": "Wick drying stopped after 16 min: tank refilled",
                      "device": "Humidifier", "minutes": 16, "finished": False}]


async def test_device_modes_from_home_assistant(hass, fake_device, freezer) -> None:
    """Modes: room control, or one of the device's own (manual, room control stands aside)."""
    room(hass, 50)
    entry = await setup(hass, averaging_window=0)
    await set_target(hass, freezer, 55)
    st = hass.states.get(ENTITY)
    assert st.attributes["mode"] == "room"
    assert st.attributes["available_modes"] == ["room", "auto", "sleep", "medium", "high"]

    await call(hass, "set_mode", mode="auto")                # the device's own Auto, with the target
    assert fake_device[-1] == {"D0310C": 0, "D03128": 55}
    dev = entry.runtime_data.device.dev
    report(dev, {"D0310C": 0}, "control")    # our command's echo: no handover
    await flush(hass)
    fake_device.clear()
    await minutes(hass, freezer, 10)
    assert fake_device == []
    assert status(hass) == "manual"
    assert hass.states.get(ENTITY).attributes["mode"] == "auto"

    report(dev, {"D0310C": 65})              # high pressed on the device
    await flush(hass)
    assert hass.states.get(ENTITY).attributes["mode"] == "high"

    report(dev, {"D03102": 0})               # switched off on the device
    await flush(hass)
    assert hass.states.get(ENTITY).state == "off"
    assert status(hass) == "off_on_device"

    await call(hass, "set_mode", mode="room")                # take control again
    assert hass.states.get(ENTITY).state == "on"
    assert status(hass) == "room"
    assert fake_device[-1] == {"D03102": 1}                  # on again; it's still on high


async def test_target_goes_to_the_device_in_its_auto(hass, fake_device, freezer) -> None:
    """Auto (device) chosen in HA: it gets the target, and later target changes too
    (the same number). In a fixed mode the target is only kept for room control."""
    room(hass, 50)
    entry = await setup(hass, averaging_window=0)
    await set_target(hass, freezer, 55)
    dev = entry.runtime_data.device.dev
    await call(hass, "set_mode", mode="auto")
    assert fake_device[-1] == {"D0310C": 0, "D03128": 55}
    report(dev, {"D0310C": 0, "D03128": 55}, "control")
    await flush(hass)
    await set_target(hass, freezer, 48)
    assert fake_device[-1] == {"D03128": 48}

    await call(hass, "set_mode", mode="medium")
    report(dev, {"D0310C": 19, "D03128": 70}, "control")
    await flush(hass)
    fake_device.clear()
    await set_target(hass, freezer, 52)
    assert fake_device == []                       # medium has no target: nothing sent
    assert "humidity" not in hass.states.get(ENTITY).attributes      # and none shown
    await call(hass, "set_mode", mode="room")
    assert hass.states.get(ENTITY).attributes["humidity"] == 52        # kept for room control
