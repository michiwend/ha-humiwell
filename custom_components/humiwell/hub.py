"""The runtime for one HU5710 (the config entry's runtime_data).

It keeps the Air+ cloud connection, runs room control (the Controller) and tells the
entities when something changed. It's a push-style coordinator: nothing is polled, the
device's shadow updates and the control steps call async_update_listeners().
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .airplus import AirPlusAuthError, AirPlusCloud, AirPlusError
from .const import CONF_AUTH, CONF_DEVICE_ID, CONNECT_TIMEOUT, DOMAIN, RECONNECT_INTERVAL
from .controller import ROOM_CONTROL, Controller, Settings
from .hu5710 import HU5710

_LOGGER = logging.getLogger(__name__)

EVENT = f"{DOMAIN}_event"
MIN_STEP_GAP = 10   # s: a new room reading steps right away, but not more often than this
TARGET_SETTLE = 3   # s after the last target change before acting on it (dial, +/- taps)


class HumiwellHub(DataUpdateCoordinator[None]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        super().__init__(hass, _LOGGER, config_entry=entry, name=entry.title)
        self.entry = entry
        self.cloud = AirPlusCloud(async_get_clientsession(hass), entry.data[CONF_AUTH], self._save_auth)
        self.device = HU5710(self.cloud, entry.data[CONF_DEVICE_ID], entry.title)
        self.controller = Controller(self.device, Settings.from_options(dict(entry.options)),
                                     self._emit, self._step_later)
        self._was_connected = False
        self._reported_failure = False
        self._connect_lock = asyncio.Lock()
        self._unsub_loop: list[CALLBACK_TYPE] = []
        self._later: dict[str, CALLBACK_TYPE] = {}     # delayed steps by reason
        self._reading_step = Debouncer(hass, _LOGGER, cooldown=MIN_STEP_GAP, immediate=True,
                                       function=self._async_step)

    @property
    def connected(self) -> bool:
        return self.device.connected

    # -- lifecycle --------------------------------------------------------------------------
    async def async_start(self) -> None:
        """Connect (setup fails or retries if that's not possible) and follow the device."""
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await self.device.connect()
        except AirPlusAuthError as e:
            raise ConfigEntryAuthFailed(str(e)) from e
        except (AirPlusError, TimeoutError, OSError) as e:
            await self.device.async_close()
            raise ConfigEntryNotReady(f"Could not connect to the humidifier via the Air+ cloud: {e}") from e
        self._was_connected = True
        entry = self.entry
        entry.async_create_background_task(self.hass, self._follow(), "humiwell device changes")
        entry.async_on_unload(async_track_time_interval(
            self.hass, self._check_connection, timedelta(seconds=RECONNECT_INTERVAL)))
        entry.async_on_unload(self._reading_step.async_shutdown)
        entry.async_on_unload(self._stop_loop)
        entry.async_on_unload(entry.add_update_listener(self._options_updated))

    @callback
    def start_control(self) -> None:
        """After the entities were added (the humidifier entity restores the memory)."""
        self._start_loop()
        self.hass.async_create_task(self._async_step())

    async def async_stop(self) -> None:
        await self.device.async_close()

    # -- room control ------------------------------------------------------------------------
    @callback
    def _start_loop(self) -> None:
        self._stop_loop()
        s = self.controller.settings
        if s.sensors:
            self._unsub_loop.append(async_track_state_change_event(self.hass, list(s.sensors), self._reading))
        self._unsub_loop.append(async_track_time_interval(
            self.hass, self._async_step, timedelta(seconds=s.control_interval)))

    @callback
    def _stop_loop(self) -> None:
        for unsub in [*self._unsub_loop, *self._later.values()]:
            unsub()
        self._unsub_loop.clear()
        self._later.clear()

    async def _options_updated(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Options applied without a reload (a reload would reconnect to the cloud). Also
        called when the login token is saved: then nothing changed."""
        settings = Settings.from_options(dict(entry.options))
        if settings == self.controller.settings:
            return
        self.controller.apply_settings(settings)
        self._start_loop()
        await self._async_step()

    def _read(self, entity_ids) -> list[tuple[str, float | None, float | None]]:
        """(entity_id, value or None if unavailable, last reported) per room sensor."""
        out = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            value = None
            if state is not None and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                try:
                    value = float(state.state)
                except ValueError:
                    pass
            out.append((entity_id, value, state.last_reported.timestamp() if state else None))
        return out

    @callback
    def _reading(self, event: Event[EventStateChangedData]) -> None:
        self.controller.read(self._read([event.data["entity_id"]]), time.time())
        self._reading_step.async_schedule_call()

    async def _async_step(self, _now: Any = None) -> None:
        now = time.time()
        self.controller.read(self._read(self.controller.settings.sensors), now)
        self.controller.step(now)
        self.async_update_listeners()

    @callback
    def _step_later(self, delay: float, reason: str = "controller",
                    before: Callable[[], None] | None = None) -> None:
        """A control step in `delay` s (after `before`); a new request for the same reason
        replaces the old one."""
        if unsub := self._later.pop(reason, None):
            unsub()

        async def run(_now: Any) -> None:
            self._later.pop(reason, None)
            if before:
                before()
            await self._async_step()
        self._later[reason] = async_call_later(self.hass, delay, run)

    # -- commands from the humidifier entity -----------------------------------------------------
    @callback
    def set_target(self, target: float) -> None:
        """Shown right away; acted on once the target has settled for TARGET_SETTLE s."""
        self.controller.target = target
        self.async_update_listeners()
        self._step_later(TARGET_SETTLE, "target", self.controller.target_settled)

    async def async_turn_on(self) -> None:
        self.controller.turn_on()
        await self._async_step()

    async def async_set_mode(self, mode: str) -> None:
        """ROOM_CONTROL or a device mode (manual)."""
        if mode == ROOM_CONTROL:
            self.controller.turn_on()
        else:
            self.controller.set_manual(mode)
        await self._async_step()

    @callback
    def turn_off(self) -> None:
        self.controller.turn_off()
        self.async_update_listeners()

    # -- the device ------------------------------------------------------------------------------
    @callback
    def _emit(self, kind: str, text: str, data: dict) -> None:
        _LOGGER.info("[%s] %s", self.device.name, text)
        self.hass.bus.async_fire(EVENT, {"kind": kind, "message": text, "device": self.device.name, **data})

    @callback
    def _save_auth(self, state: dict[str, Any]) -> None:
        """The cloud client renewed its token: keep it in the config entry."""
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_AUTH: state})

    async def _follow(self) -> None:
        async for ch in self.device.changes():
            try:
                self.controller.check_errors(time.time())
                step_now = self.controller.on_device_change(ch)
            except Exception:   # noqa: BLE001 - one bad change mustn't stop following the device
                _LOGGER.exception("Handling a device change failed")
                step_now = False
            self.async_update_listeners()
            if step_now:
                self.hass.async_create_task(self._async_step())

    async def _check_connection(self, _now: Any = None) -> None:
        """Every RECONNECT_INTERVAL: notice a dropped connection and reconnect."""
        if self._connect_lock.locked():
            return
        async with self._connect_lock:
            if self.device.connected:
                if not self._was_connected:
                    self._was_connected = True
                    self.async_update_listeners()
                return
            if self._was_connected:
                _LOGGER.info("Lost the connection to %s; reconnecting", self.device.name)
                self._was_connected = False
                self.async_update_listeners()
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    await self.device.connect()
            except AirPlusAuthError as e:
                _LOGGER.error("Air+ refused the login for %s: %s", self.device.name, e)
                self.entry.async_start_reauth(self.hass)
                return
            except (AirPlusError, TimeoutError, OSError) as e:
                if not self._reported_failure:
                    _LOGGER.warning("Reconnecting to %s failed (%s); retrying every %s s",
                                    self.device.name, e, RECONNECT_INTERVAL)
                    self._reported_failure = True
                await self.device.async_close()
                return
            _LOGGER.info("Reconnected to %s", self.device.name)
            self._reported_failure = False
            self._was_connected = True
            self.async_update_listeners()
