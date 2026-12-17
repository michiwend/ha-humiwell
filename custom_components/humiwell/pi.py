"""The PI controller: room humidity gap in, fan level out.

Pure Python, no Home Assistant imports. The memory (to_dict/from_dict) is kept across restarts.
"""

from __future__ import annotations

# --- output "demand" is in fan levels: 0 off, 1 sleep, 2 medium, 3 high ---
KP = 1.0                     # levels per % RH below target (tuned on a real room, HU5710)
TI_MINUTES = 10.0            # integral time: a steady gap doubles its push after this long
DOWN_MARGIN = 0.4            # step down only once demand is this far below the switching point
STEP_DOWN_SECONDS = 180      # at most one step down per this many seconds (stepping up is immediate)
OVERSHOOT_OFF = 3.0          # turn off only when room is this far above target
INTEGRAL_MAX = 3.0
MAX_DT_MINUTES = 5.0         # longer gaps between updates count as this long


class PI:
    """PI controller biased toward reaching the target (overshoot is acceptable).

    demand = KP * error + integral,   error = target - room (positive = too dry)
    Level k (0 off, 1 sleep, 2 medium, 3 high) is the demand section [k-0.5, k+0.5).
    - Up: immediately to the section demand is in (can skip levels).
    - Down: only once demand is DOWN_MARGIN below the current section, one level
      at a time, at most every STEP_DOWN_SECONDS.
    - Below target it always runs (at least sleep); OVERSHOOT_OFF above target
      switches off immediately.
    - The integral grows while below target (frozen while already on high) and
      shrinks while above, never below 0: it remembers how much power the room needs.
    - freeze=True (device can't humidify, or isn't under our control) holds the
      integral, so it doesn't wind up and overshoot later.

    update() expects to be called regularly (every minute), not only on new readings:
    the integral and the step-down timer advance with time, not with readings.
    """

    def __init__(self, kp: float = KP, ti_minutes: float = TI_MINUTES,
                 down_margin: float = DOWN_MARGIN, overshoot_off: float = OVERSHOOT_OFF,
                 step_down_seconds: float = STEP_DOWN_SECONDS):
        self.integral = 0.0
        self.level = 0
        self.p = self.demand = 0.0
        self.last_t: float | None = None
        self.last_down = 0.0
        self.tune(kp, ti_minutes, down_margin, overshoot_off, step_down_seconds)

    def tune(self, kp: float, ti_minutes: float, down_margin: float, overshoot_off: float,
             step_down_seconds: float):
        """Change the tuning; the memory (integral, level) stays."""
        self.kp, self.ki = kp, kp / ti_minutes
        self.down_margin, self.overshoot_off = down_margin, overshoot_off
        self.step_down_seconds = step_down_seconds

    def update(self, room: float, target: float, now: float, freeze: bool = False) -> int:
        error = target - room
        dt = 0.0 if self.last_t is None else min((now - self.last_t) / 60, MAX_DT_MINUTES)
        self.last_t = now

        if not freeze and not (self.level == 3 and error > 0):  # anti-windup
            self.integral = min(max(self.integral + self.ki * error * dt, 0.0), INTEGRAL_MAX)
        self.p = self.kp * error
        self.demand = self.p + self.integral

        if room >= target + self.overshoot_off:
            self.level = 0
            return self.level

        floor = 1 if error > 0 else 0          # below target: always run
        section = min(3, max(0, round(self.demand)))
        if max(section, floor) > self.level:    # up: immediate
            self.level = max(section, floor)
        elif (self.level > floor
              and self.demand < self.level - 0.5 - self.down_margin
              and now - self.last_down >= self.step_down_seconds):
            self.level -= 1                      # down: one step, with margin
            self.last_down = now
        return self.level

    # -- memory (restored across restarts) ---------------------------------------
    def to_dict(self) -> dict:
        return {"integral": round(self.integral, 4), "level": self.level}

    def from_dict(self, data: dict) -> None:
        self.integral = min(max(float(data.get("integral", 0.0)), 0.0), INTEGRAL_MAX)
        self.level = min(max(int(data.get("level", 0)), 0), 3)
