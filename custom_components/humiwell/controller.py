"""The control loop: room humidity in, fan level out.

No Home Assistant imports: the hub feeds it sensor readings and device changes and runs
step() on a timer (and right away on new readings, device buttons and target changes).
- Sensor-agnostic: any number of room sensors, time-weighted averaging window, a sensor
  without a report for `sensor_timeout` drops out.
- Without a usable room sensor it controls on the humidifier's built-in sensor, corrected
  by the offset it learned per fan level while the room sensors worked.
- `min_level` (off/sleep) with a safety switch-off above target + `safety_margin`.
- The device's own buttons pause control; its Auto button can resume it, optionally with
  the target chosen on the device (`device_auto`).
- Away, schedules and the like are left to Home Assistant automations (set the target).
"""

from __future__ import annotations

import logging
import statistics
import time
from collections import deque
from dataclasses import dataclass, fields
from typing import Any, Callable

from .hu5710 import HU5710, MODE_NAMES, DeviceChange
from .pi import DOWN_MARGIN, KP, OVERSHOOT_OFF, PI, STEP_DOWN_SECONDS, TI_MINUTES

_LOGGER = logging.getLogger(__name__)

TARGET_MIN, TARGET_MAX = 30, 70
LEVEL_NAMES = {0: "off", 1: "sleep", 2: "medium", 3: "high"}
LEVELS = {v: k for k, v in LEVEL_NAMES.items()}
# What the control is doing (the Control status sensor); the first two are in control
STATUSES = ("room", "room_builtin", "manual", "off_on_device", "off_in_ha",
            "device_problem", "handover", "no_room_reading", "no_sensors_chosen")
CONTROLLING = ("room", "room_builtin")
ROOM_CONTROL = "room"
MODES = (ROOM_CONTROL, *MODE_NAMES.values())   # the humidifier entity's modes: room control or a device mode
DEVICE_AUTO_CHOICES = ("resume", "resume_target", "pause")
HANDOVER_DELAY = 5          # s the device must stay on Auto (after the last press) before room control takes over
# Built-in sensor minus room humidity per fan level, until learned (HU5710, typical)
DEFAULT_OFFSETS = {0: 8.0, 1: 9.0, 2: 8.0, 3: 4.0}
OFFSET_SAMPLES = 60          # per fan level: the last this many minutes with a room sensor
ALERT_TEXT = {   # alert kind -> (event when it appears, event when it clears)
    "water": ("Water tank empty", "Tank refilled, resumed"),
    "assembly": ("Unit not assembled", "Unit reassembled, resumed"),
    "error": ("Other device error {label}", "Other device error cleared, resumed"),
    "wick": ("Wick needs cleaning", "Wick cleaned (reminder reset)"),
}


@dataclass
class Settings:
    """Everything adjustable in the options."""
    sensors: tuple[str, ...] = ()
    min_level: int = 0                   # lowest level while controlling: 0 off, 1 sleep
    safety_enabled: bool = True          # with min_level sleep: off above target + safety_margin
    safety_margin: float = 5.0
    device_auto: str = "resume"          # the device's Auto button: resume / resume_target / pause
    # sensors
    averaging_window: float = 300        # s, time-weighted per sensor; 0 = latest value
    sensor_timeout: float = 60           # min without a report before a sensor drops out
    builtin_fallback: bool = True        # no room sensor: use the built-in one, corrected
    # tuning
    control_interval: float = 60         # s between control steps
    kp: float = KP
    ti_minutes: float = TI_MINUTES
    down_margin: float = DOWN_MARGIN
    step_down_seconds: float = STEP_DOWN_SECONDS
    overshoot_off: float = OVERSHOOT_OFF
    # purge
    purge_threshold: float = 69          # built-in RH that starts a purge
    purge_duration: float = 240          # s on high

    @classmethod
    def from_options(cls, options: dict[str, Any]) -> Settings:
        flat = dict(options)
        for value in options.values():
            if isinstance(value, dict):  # sections
                flat.update(value)
        known = {f.name for f in fields(cls)}
        s = cls(**{k: v for k, v in flat.items() if k in known})
        s.sensors = tuple(s.sensors)
        s.min_level = LEVELS[s.min_level] if isinstance(s.min_level, str) else int(s.min_level)
        if s.device_auto not in DEVICE_AUTO_CHOICES:
            s.device_auto = "resume"
        return s


class RoomSensors:
    """Room humidity from any number of sensors: per sensor a time-weighted average over the
    window, then the mean of the sensors that are valid (reported within the timeout)."""

    def __init__(self):
        self._hist: dict[str, deque[tuple[float, float]]] = {}
        self._reported: dict[str, float] = {}
        self.used: list[str] = []

    def sample(self, entity_id: str, value: float | None, reported: float | None, now: float,
               settings: Settings):
        if reported is not None:
            self._reported[entity_id] = reported
        if value is None:
            self._hist.pop(entity_id, None)       # unavailable: forget its history
            return
        hist = self._hist.setdefault(entity_id, deque())
        if not hist or hist[-1][1] != value or now - hist[-1][0] >= settings.averaging_window:
            hist.append((now, value))
        keep = max(settings.averaging_window, 1)
        while len(hist) > 1 and hist[1][0] <= now - keep:
            hist.popleft()                        # hist[0] stays: the value in force at the window start

    def value(self, now: float, settings: Settings) -> float | None:
        values, self.used = [], []
        for entity_id in settings.sensors:
            hist = self._hist.get(entity_id)
            reported = self._reported.get(entity_id)
            if not hist or reported is None or now - reported > settings.sensor_timeout * 60:
                continue
            values.append(self._average(hist, now, settings.averaging_window))
            self.used.append(entity_id)
        return statistics.fmean(values) if values else None

    @staticmethod
    def _average(hist: deque[tuple[float, float]], now: float, window: float) -> float:
        if window <= 0 or len(hist) == 1:
            return hist[-1][1]
        start = now - window
        total = span = 0.0
        for i, (t, v) in enumerate(hist):
            begin = max(t, start)
            end = hist[i + 1][0] if i + 1 < len(hist) else now
            if end > begin:
                total += v * (end - begin)
                span += end - begin
        return total / span if span > 0 else hist[-1][1]


class BuiltinOffset:
    """How much the built-in sensor reads above the room, per fan level: the median of the
    last OFFSET_SAMPLES samples taken while a room sensor worked (one per control step)."""

    def __init__(self):
        self.samples: dict[int, deque[float]] = {k: deque(maxlen=OFFSET_SAMPLES) for k in LEVEL_NAMES}

    def learn(self, level: int, builtin: float, room: float):
        self.samples[level].append(builtin - room)

    def offset(self, level: int) -> float:
        if self.samples[level]:
            return statistics.median(self.samples[level])
        learned = [statistics.median(s) for s in self.samples.values() if s]
        return DEFAULT_OFFSETS[level] if not learned else statistics.median(learned)

    def to_dict(self) -> dict:
        return {str(k): round(self.offset(k), 2) for k, s in self.samples.items() if s}

    def from_dict(self, d: dict):
        for k, v in d.items():
            if int(k) in self.samples:
                self.samples[int(k)].append(float(v))


Emit = Callable[[str, str, dict], None]   # (kind, text, data): an event for the logbook


class Controller:
    def __init__(self, device: HU5710, settings: Settings, emit: Emit,
                 step_later: Callable[[float], None]):
        self.device = device
        self.emit = emit
        self.step_later = step_later          # ask for a control step in `delay` s
        self.sensors = RoomSensors()
        self.offsets = BuiltinOffset()
        self.pi = PI()
        self.apply_settings(settings)
        # state (kept across restarts: to_dict/from_dict)
        self.enabled = True                 # humidifier entity on: room control in charge
        self.target = 50.0
        # who controls the device: "room" (room control), "manual" (a mode chosen on the device
        # or in Home Assistant), "off" (switched off on the device)
        self.control = "room"
        # runtime
        self.room: float | None = None
        self.source: str | None = None      # "sensors" | "built-in" | None
        self.status: str | None = None      # one of STATUSES after the first step
        self.output: int | None = None      # the level we send; None = hands off
        self.purge_until = 0.0
        self.safety_off = False
        self.handover_until = 0.0           # Auto on the device: room control takes over at this time
        self.pending_target: float | None = None
        self.last_problem: tuple[int, list[str]] = (device.error_code, device.alerts)
        self.drying_since: float | None = None
        self.last_step = 0.0

    def apply_settings(self, settings: Settings):
        self.settings = s = settings
        self.pi.tune(s.kp, s.ti_minutes, s.down_margin, s.overshoot_off, s.step_down_seconds)

    # -- reacting to the device --------------------------------------------------------------
    def on_device_change(self, ch: DeviceChange) -> bool:
        """Track who controls the device: its own buttons pause room control; Auto on the
        device resumes it (as set in device_auto). True if a control step should follow now."""
        dev, f = self.device, ch.fields
        if ch.origin in ("humiwell", "unknown"):
            return False   # ours, or nobody can say whose: control stays as it is
        auto_resumes = self.settings.device_auto != "pause"
        adopt = self.settings.device_auto == "resume_target"
        if "target" in f and "mode" not in f and ch.origin == "device" and adopt and self.handover_until:
            self._start_handover()           # humidity button pressed: restart the wait
        if not f & {"power", "mode"}:
            return False
        what = "off" if dev.power is False else dev.mode or "an unknown mode"
        if ch.origin == "app":
            self.emit("app", f"Set to {what} in the {dev.app_name}", {})
            return True
        if dev.power is False and dev.dried_off:
            # It switched itself off after drying the wick (check_errors reports it), no button:
            # room control stays in charge and switches it on again once the tank is refilled
            return True
        if dev.power is not False and dev.mode == "auto" and auto_resumes:
            # Maybe only passing through Auto while cycling the modes: take over only once
            # the device has stayed on Auto for HANDOVER_DELAY
            if not self.handover_until:
                self.emit("device", f"Auto on the device: room control takes over in {HANDOVER_DELAY} s", {})
            self._start_handover()
            return True
        self.handover_until, self.pending_target = 0.0, None   # moved on from Auto
        new = "off" if dev.power is False else "manual"
        if new == self.control:
            self.emit("device", "Switched off on the device" if new == "off" else f"Set to {what} on the device", {})
        elif new == "off":
            self.set_control("off", "Switched off on the device")
        elif self.control == "off":
            self.set_control("manual", f"Switched on on the device ({what}): room control stays paused")
        else:
            self.set_control("manual", f"Set to {what} on the device: room control paused")
        return True

    def _start_handover(self):
        """(Re)start the wait before room control takes over from the device's Auto; with
        device_auto resume_target, remember the target set on the device."""
        t = self.device.target_rh
        adopt = self.settings.device_auto == "resume_target"
        self.pending_target = None if t is None or not adopt else min(max(float(t), TARGET_MIN), TARGET_MAX)
        self.handover_until = time.time() + HANDOVER_DELAY
        self.step_later(HANDOVER_DELAY + 0.5)

    def set_control(self, control: str, why: str):
        if control == self.control:
            return
        self.control = control
        self.purge_until = 0
        if control != "room":
            self.handover_until, self.pending_target = 0.0, None
        self.emit("control", why, {"control": control})

    def check_errors(self, now: float):
        """Problem and drying changes as events (called on every device change)."""
        dev = self.device
        if not dev.drying and self.drying_since is not None:
            mins = round((now - self.drying_since) / 60)
            if dev.dried_off:
                text = f"Wick dried after {mins} min: the humidifier switched itself off"
            elif "water" not in dev.alerts:
                text = f"Wick drying stopped after {mins} min: tank refilled"
            else:
                text = f"Wick drying stopped after {mins} min"
            self.emit("dried", text, {"minutes": mins, "finished": dev.dried_off})
            self.drying_since = None
        (old_code, old), problem = self.last_problem, (dev.error_code, dev.alerts)
        if problem != self.last_problem:
            code, new = problem
            for kind in new:
                if kind not in old or kind == "error":
                    if kind == "error":
                        _LOGGER.warning("[%s] unknown device error %s (bits not decoded yet)",
                                        dev.name, dev.error_label)
                    self.emit("error", ALERT_TEXT[kind][0].format(label=dev.error_label), {"code": code, "alert": kind})
            for kind in old:
                if kind not in new:
                    self.emit("resolved", ALERT_TEXT[kind][1], {"code": old_code, "alert": kind})
            self.last_problem = problem
        if dev.drying and self.drying_since is None:
            self.drying_since = now
            self.emit("drying", "Drying the wick", {})

    # -- the step ------------------------------------------------------------------------------
    def read(self, readings: list[tuple[str, float | None, float | None]], now: float):
        """New sensor states: (entity_id, value or None if unavailable, last reported time)."""
        for entity_id, value, reported in readings:
            self.sensors.sample(entity_id, value, reported, now, self.settings)

    def _room(self, now: float) -> tuple[float | None, str | None]:
        """Room humidity and where it comes from; learns the built-in offset on the way."""
        s, dev = self.settings, self.device
        room = self.sensors.value(now, s)
        builtin = dev.internal_rh
        fan = dev.fan_level if dev.power is not None else None
        usable = builtin is not None and fan in LEVEL_NAMES and not dev.blocking
        if room is not None:
            if usable:
                self.offsets.learn(fan, builtin, room)
            return room, "sensors"
        if s.builtin_fallback and usable:
            return builtin - self.offsets.offset(fan), "built-in"
        return None, None

    def step(self, now: float):
        s, dev = self.settings, self.device
        self.last_step = now
        room, source = self._room(now)
        if source != self.source and self.source is not None:
            self.emit("sensor", {"sensors": "Room sensor reporting again: controlling on it",
                                 "built-in": "No room sensor reporting: controlling on the built-in sensor "
                                             f"(minus {self.offsets.offset(dev.fan_level or 0):.1f}%)",
                                 None: "No room sensor and no built-in reading: holding the current level"}[source], {})
        self.room, self.source = room, source
        if self.handover_until and now >= self.handover_until:
            self.handover_until = 0.0
            self.set_control("room", "Auto on the device: room control resumed")
            if self.pending_target is not None and self.pending_target != self.target:
                self.emit("target", f"Target {self.pending_target:.0f}% taken from the device", {"target": self.pending_target})
                self.target = self.pending_target
            self.pending_target = None

        if not self.enabled:
            status = "off_in_ha"            # switched off once by turn_off, then hands off
        elif self.handover_until:
            status = "handover"             # Auto on the device: waiting before taking over
        elif self.control == "manual":
            status = "manual"
        elif self.control == "off":
            status = "off_on_device"
        elif not s.sensors:
            status = "no_sensors_chosen"    # not set up yet: leave the device alone
        elif dev.blocking:
            status = "device_problem"
        elif room is None:
            status = "no_room_reading"
        else:
            status = "room_builtin" if source == "built-in" else "room"
        self.status = status
        target = self.target

        if room is not None:
            self.pi.update(room, target, now, freeze=status not in CONTROLLING)
        else:
            self.pi.last_t = now            # no time credit for the gap
        level = self.pi.level

        output: int | None
        if status == "no_room_reading":
            output = self.output            # keep what we had (None: nothing yet)
        elif status not in CONTROLLING:
            output = None
            self.purge_until = 0
        else:
            output = max(level, s.min_level)
            if s.min_level and s.safety_enabled:
                limit = target + s.safety_margin
                if not self.safety_off and room >= limit:
                    self.safety_off = True
                    self.emit("safety", f"Room above {limit:.0f}%: switched off despite the lowest level", {})
                elif self.safety_off and room <= limit - 1:
                    self.safety_off = False
                if self.safety_off:
                    output = 0
            else:
                self.safety_off = False

        # Purge: the built-in sensor nears the device's own 70 % cutoff while we want humidity
        if output:
            if now < self.purge_until:
                output = 3
            elif (dev.internal_rh or 0) >= s.purge_threshold:
                self.purge_until = now + s.purge_duration
                self.emit("purge", f"Sensor purge, {s.purge_duration / 60:g} min on high",
                          {"internal_rh": dev.internal_rh})
                output = 3
        else:
            self.purge_until = 0
        self.output = output
        if output is not None:
            dev.set_level(output)

    def turn_off(self):
        """Entity off: switch the humidifier off once, then leave it alone."""
        self.enabled = False
        self.output = None
        self.handover_until, self.pending_target = 0.0, None
        self.device.set_level(0)
        self.emit("control", "Turned off in Home Assistant", {"control": "off"})

    def set_manual(self, mode: str):
        """A device mode chosen in Home Assistant: set it, room control stands aside."""
        self.enabled = True
        self.output = None
        self.handover_until, self.pending_target = 0.0, None
        if self.control == "manual":
            self.emit("control", f"Set to {mode} in Home Assistant", {"control": "manual"})
        else:
            self.set_control("manual", f"Set to {mode} in Home Assistant: room control paused")
        self.device.set_mode(mode, self.target)

    def target_settled(self):
        """A target change from Home Assistant has settled: in the device's own Auto (set by
        hand), it becomes the device's target too."""
        if self.enabled and self.control == "manual" and self.device.mode == "auto":
            self.device.set_target(self.target)

    def turn_on(self):
        """Entity on: in charge again (also after the device was used by hand)."""
        self.enabled = True
        self.control = "room"
        self.handover_until, self.pending_target = 0.0, None
        self.emit("resume", "Room control on", {"control": "room"})

    # -- memory ----------------------------------------------------------------------------------
    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "target": self.target, "control": self.control,
                "pi": self.pi.to_dict(), "offsets": self.offsets.to_dict()}

    def from_dict(self, d: dict):
        self.enabled = bool(d.get("enabled", True))
        self.target = float(d.get("target", self.target))
        control = d.get("control")
        self.control = control if control in ("manual", "off") else "room"
        self.pi.from_dict(d.get("pi", {}))
        self.offsets.from_dict(d.get("offsets", {}))

    @property
    def is_on(self) -> bool:
        """Off when turned off in Home Assistant or switched off on the device."""
        return self.enabled and self.control != "off"

    @property
    def mode(self) -> str | None:
        """Room control, or the device's own mode while it's set by hand."""
        return ROOM_CONTROL if self.control == "room" else self.device.mode

    def attributes(self, now: float) -> dict:
        pi = self.pi
        return {
            "level": LEVEL_NAMES[pi.level],
            "sending": None if self.output is None else LEVEL_NAMES[self.output],
            "gap": round(pi.p, 2), "history": round(pi.integral, 2), "demand": round(pi.demand, 2),
            "builtin_offset": self.offsets.to_dict(),
            "purge_left": max(0, int(self.purge_until - now)),
            "handover_target": self.pending_target if self.handover_until else None,
            "safety_off": self.safety_off,
            "sensors_used": list(self.sensors.used),
        }
