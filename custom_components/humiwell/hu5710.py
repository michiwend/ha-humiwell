"""The Philips HU5710 humidifier over the Air+ cloud.

Everything specific to this device lives here:
its shadow keys, modes and error bits (captured 2026-11-27..29), how to tell its own
buttons from the Air+ app and from our commands (K_STATUS_TYPE), and its habit of
turning the beep back on when switched off.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import AsyncIterator

from .airplus import AirPlusCloud, AirPlusDevice, AirPlusError

_LOGGER = logging.getLogger(__name__)

K_POWER = "D03102"           # 1 on, 0 off (the device's own power button changes it too)
K_MODE = "D0310C"            # see MODE_NAMES
K_FAN_LEVEL = "D0310D"       # actual fan level 0..3; 0 = stopped by an error while on; stale while off
K_INTERNAL_RH = "D03125"     # the device's own humidity reading, %
K_ERROR = "D03240"           # error bitmask, sent as a signed 16-bit int (see ERROR_FLAGS)
K_BEEP = "D03130"            # key beep 1 on / 0 off; the device turns it back ON at every power change (off and on),
                             # also when sent together with the power command. Setting it off while on is silent;
                             # the switch-on beep and switch-off melody play regardless (tested 2026-12-15).
K_TARGET_RH = "D03128"       # the device's own target humidity, %: set in Auto (55 by default), 70 in manual modes.
                             # Setting it switches the device to Auto (tested 2026-12-15).
K_TEMPERATURE = "D03224"     # temperature x 10, °C
K_DRYING = "D0313A"          # wick drying progress: 1..100 % from the moment the tank runs empty,
                             # 0 when not drying (back to 0 on refill). Its pace depends on the fan.
# Light (tested 2026-12-15): off while the device is off, restored when it's switched on
K_LIGHT = "D03135"           # 0 off, 1 humidity light, 2 ambient light
K_EFFECT = "D03137"          # ambient effect, see AMBIENT_EFFECTS (kept while the light is off)
K_BRIGHTNESS = "D03105"      # 0 (light off), 115 low, 123 high; D03104 mirrors it (read-only).
                             # The device dims to low on its own at fan level 1.
LIGHT_HUMIDITY, LIGHT_AMBIENT = 1, 2
AMBIENT_EFFECTS = {1: "warm", 2: "dawn", 3: "calm", 4: "breath"}
BRIGHTNESS_LOW, BRIGHTNESS_HIGH = 115, 123
FIELDS = {K_POWER: "power", K_MODE: "mode", K_TARGET_RH: "target"}   # reported as DeviceChange.fields

# Modes. Humiwell only sets the manual ones: Auto (0) regulates on the built-in
# sensor, which over-reports.
MODE_NAMES = {0: "auto", 17: "sleep", 19: "medium", 65: "high"}
LEVEL_MODES = {1: 17, 2: 19, 3: 65}     # core level -> device mode
MODE_CODES = {name: code for code, name in MODE_NAMES.items()}

# Device values that change constantly and carry no information (not passed on as changes)
NOISY_KEYS = {"Runtime", "free_memory", "rssi"}

# D03240 is a bitmask: ERROR_PREFIX is set whenever anything is wrong, plus one bit
# per problem; several can be set at once (seen: 0xC120 = tank empty + wick,
# 0xC420 = not assembled + wick).
ERROR_PREFIX = 0xC000
DRIED_OFF = 0x0800           # drying reached 100 %: the device switched itself off (seen 2026-12-05/09).
                             # Not a fault; stays set, even after a refill, until it's switched on.
ERROR_FLAGS = {              # bit -> kind, most severe first
    0x0400: "assembly",      # unit taken apart (device on or off)
    0x0100: "water",         # tank empty
    0x0020: "wick",          # clean-wick reminder: D0520D countdown (hours, of D05207 = 360)
                             # reached 0. The device keeps running.
}
# Reminders: the device keeps humidifying (the rest stops it)
MAINTENANCE_KINDS = {"wick"}

# Who made a change. Every report of the device says why it was sent (verified 2026-11-27,
# confirmed 2026-12-18): "control" when it carries out a remote command (ours or the app's),
# "status" otherwise (its buttons, its own doing, routine reports). After a command it
# reports twice within about a second: the new mode with "control", then the new fan level
# with "status". Which report made a change is airplus' job (ShadowChange.report).
K_STATUS_TYPE = "StatusType"
REMOTE = "control"
COMMAND_WINDOW = 15          # a remote change within this many seconds of our command is ours
BEEP_WINDOW = 30             # the same for the beep, which the device reports more slowly


def error_code(raw) -> int:
    """The shadow reports the bitmask signed; make it unsigned 16-bit."""
    return (raw or 0) & 0xFFFF


def error_kinds(code: int) -> list[str]:
    """Decode the error bitmask into alert kinds, most severe first.

    Bits we don't know become "error" (shown with the code, treated as blocking).
    DRIED_OFF is no alert (see HU5710.dried_off).
    """
    if not code:
        return []
    kinds = [kind for bit, kind in ERROR_FLAGS.items() if code & bit]
    if code & ~(ERROR_PREFIX | DRIED_OFF | sum(ERROR_FLAGS)) or not (kinds or code & DRIED_OFF):
        kinds.insert(0, "error")
    return kinds


@dataclass(frozen=True)
class DeviceChange:
    """A change the humidifier reported, translated.

    fields: which of "power", "mode", "target" changed.
    origin: who changed it: "humiwell" (our own command), "app" (the Air+ app), "device"
            (its buttons, or the device on its own) or "unknown" (it changed while we
            weren't following: the state after connecting, or reports lost on the way).
    """
    fields: frozenset[str]
    origin: str


def _recent(ts: float, window: float) -> bool:
    return time.time() - ts < window


class HU5710:
    """One HU5710 on the Air+ cloud."""

    app_name = "Air+ app"

    def __init__(self, cloud: AirPlusCloud, device_id: str, name: str):
        self.id = device_id
        self.name = name
        self.dev = AirPlusDevice(cloud, device_id)
        self.last_command = 0.0
        self.keep_beep_off = False
        self.beep_sent = 0.0

    def _get(self, key):
        return self.dev.reported.get(key)

    # -- state ----------------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self.dev.connected

    @property
    def power(self) -> bool | None:
        p = self._get(K_POWER)
        return None if p is None else p == 1

    @property
    def mode(self) -> str | None:
        return MODE_NAMES.get(self._get(K_MODE))

    @property
    def fan_level(self) -> int | None:
        return 0 if self.power is False else self._get(K_FAN_LEVEL)   # the fan value is stale while off

    @property
    def internal_rh(self) -> int | None:
        return self._get(K_INTERNAL_RH)

    @property
    def temperature(self) -> float | None:
        t = self._get(K_TEMPERATURE)
        return None if t is None else t / 10

    @property
    def target_rh(self) -> int | None:
        return self._get(K_TARGET_RH)

    @property
    def beep(self) -> bool | None:
        b = self._get(K_BEEP)
        return None if b is None else bool(b)

    @property
    def light(self) -> int | None:
        """0 off, LIGHT_HUMIDITY or LIGHT_AMBIENT."""
        return 0 if self.power is False else self._get(K_LIGHT)

    @property
    def light_effect(self) -> str | None:
        return AMBIENT_EFFECTS.get(self._get(K_EFFECT))

    @property
    def light_high(self) -> bool:
        return self._get(K_BRIGHTNESS) == BRIGHTNESS_HIGH

    @property
    def error_code(self) -> int:
        return error_code(self._get(K_ERROR))

    @property
    def error_label(self) -> str:
        return f"0x{self.error_code:04X}" if self.error_code else ""

    @property
    def alerts(self) -> list[str]:
        return error_kinds(self.error_code)

    @property
    def blocking(self) -> bool:
        return any(k not in MAINTENANCE_KINDS for k in self.alerts)

    @property
    def drying_progress(self) -> int:
        """Wick drying after the tank ran empty, 0..100 %; 0 when not drying."""
        return self._get(K_DRYING) or 0

    @property
    def drying(self) -> bool:
        return self.drying_progress > 0

    @property
    def dried_off(self) -> bool:
        """The device switched itself off after drying the wick (not by a button)."""
        return bool(self.error_code & DRIED_OFF)

    # -- commands ---------------------------------------------------------------
    async def connect(self):
        """Connect and wait for the first full state."""
        if not self.dev.connected:
            await self.dev.connect()

    async def async_close(self):
        await self.dev.async_close()

    def _send(self, desired: dict):
        self.last_command = time.time()  # before sending: the device's reply can be quick
        try:
            self.dev.set_desired(desired)
        except AirPlusError as e:   # not connected: the hub reconnects, the next step resends
            _LOGGER.warning("[%s] could not send %s: %s", self.name, desired, e)

    def set_level(self, level: int):
        """0 off, 1 sleep, 2 medium, 3 high."""
        if level == 0:
            self._set({K_POWER: 0})
        else:
            self._set({K_POWER: 1, K_MODE: LEVEL_MODES[level]})

    def set_mode(self, mode: str, target: float | None = None):
        """Switch on in one of MODE_NAMES' modes; Auto with the device target, if given."""
        values = {K_POWER: 1, K_MODE: MODE_CODES[mode]}
        if mode == "auto" and target is not None:
            values[K_TARGET_RH] = round(target)
        self._set(values)

    def set_target(self, target: float):
        """The device's own target (Auto)."""
        self._set({K_TARGET_RH: round(target)})

    def set_light(self, light: int, effect: str | None = None, high: bool | None = None):
        """Light off (0), humidity light or ambient light with an effect; brightness low/high."""
        values: dict = {K_LIGHT: light}
        if light == LIGHT_AMBIENT and effect:
            values[K_EFFECT] = {v: k for k, v in AMBIENT_EFFECTS.items()}[effect]
        if light and high is not None:
            values[K_BRIGHTNESS] = BRIGHTNESS_HIGH if high else BRIGHTNESS_LOW
        self._set(values)

    def _set(self, values: dict):
        """Send only the keys that don't already match."""
        if not self.dev.connected:
            return
        if desired := {k: v for k, v in values.items() if self._get(k) != v}:
            self._send(desired)

    def set_keep_beep_off(self, on: bool):
        self.keep_beep_off = on
        self._keep_beep_off()

    def _keep_beep_off(self):
        """Switch the beep off again: the device turns it back on at every power change.
        Only while on: switching on resets it anyway, so sending it while off only costs a
        beep. Retried after BEEP_WINDOW if the device doesn't report it."""
        if not self.keep_beep_off or not self.beep or not self.power:
            return
        if _recent(self.beep_sent, BEEP_WINDOW):
            return   # just sent: wait for the device to report it
        self.beep_sent = time.time()
        _LOGGER.info("[%s] beep was on again, switching it off", self.name)
        self._send({K_BEEP: 0})

    # -- changes ----------------------------------------------------------------
    def _origin(self, report: dict | None) -> str:
        """Who made a change, from the report that made it (see K_STATUS_TYPE)."""
        if report is None:
            return "unknown"
        if report.get(K_STATUS_TYPE) == REMOTE:
            return "humiwell" if _recent(self.last_command, COMMAND_WINDOW) else "app"
        return "device"

    async def changes(self) -> AsyncIterator[DeviceChange]:
        """Every reported change that matters, translated. Also drains the device's update
        queue and keeps the beep off (the device sends updates every few seconds, so retries
        come too)."""
        while True:
            update = await self.dev.updates.get()
            changed, origin = update.changed, self._origin(update.report)
            # The beep turned on by hand (not the reset that comes with a power change, nor
            # the echo of ours): stop keeping it off
            if (origin != "unknown" and changed.get(K_BEEP) and K_POWER not in changed
                    and not _recent(self.beep_sent, BEEP_WINDOW)):
                self.keep_beep_off = False
            self._keep_beep_off()
            if changed.keys() <= NOISY_KEYS:
                continue
            yield DeviceChange(frozenset(name for key, name in FIELDS.items() if key in changed), origin)
