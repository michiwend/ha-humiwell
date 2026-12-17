"""Config flow: signing value + Philips account e-mail → one-time code → pick the humidifier."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_EMAIL
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .airplus import MSECRET_RE, AirPlusAuthError, AirPlusCloud, AirPlusError
from .controller import DEVICE_AUTO_CHOICES, LEVEL_NAMES, Settings
from .const import CONF_AUTH, CONF_CODE, CONF_DEVICE_ID, CONF_MODEL, CONF_SIGNING_VALUE, DOMAIN

_LOGGER = logging.getLogger(__name__)


def _account_schema() -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_SIGNING_VALUE): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        vol.Required(CONF_EMAIL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="email")),
    })


class HumiwellConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HumiwellOptionsFlow()

    def __init__(self) -> None:
        self._cloud: AirPlusCloud | None = None
        self._email = ""
        self._vtoken = ""
        self._devices: dict[str, dict] = {}

    # -- 1. signing value + e-mail --------------------------------------------------
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._account_step("user", user_input)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._account_step("reauth_confirm", user_input)

    async def _account_step(self, step_id: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            signing_value = user_input[CONF_SIGNING_VALUE].strip()
            self._email = user_input[CONF_EMAIL].strip()
            if not MSECRET_RE.match(signing_value):
                errors[CONF_SIGNING_VALUE] = "invalid_signing_value"
            else:
                self._cloud = AirPlusCloud(async_get_clientsession(self.hass), {"msecret": signing_value})
                try:
                    self._vtoken = await self._cloud.send_code(self._email)
                except AirPlusAuthError:
                    errors[CONF_EMAIL] = "invalid_email"
                except AirPlusError:
                    errors["base"] = "cannot_connect"
                else:
                    return await self.async_step_code()
        default_value = ""
        if step_id == "reauth_confirm":
            default_value = self._get_reauth_entry().data[CONF_AUTH].get("msecret", "")
        return self.async_show_form(
            step_id=step_id, errors=errors,
            data_schema=self.add_suggested_values_to_schema(
                _account_schema(), user_input or {CONF_SIGNING_VALUE: default_value}))

    # -- 2. one-time code -------------------------------------------------------------
    async def async_step_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            assert self._cloud
            try:
                await self._cloud.login(self._email, user_input[CONF_CODE].strip(), self._vtoken)
            except AirPlusAuthError:
                errors[CONF_CODE] = "invalid_code"
            except AirPlusError:
                errors["base"] = "cannot_connect"
            else:
                try:
                    devices = await self._cloud.list_devices()   # also proves the signing value
                except AirPlusAuthError:
                    errors["base"] = "invalid_auth"
                except AirPlusError:
                    errors["base"] = "cannot_connect"
                else:
                    if self.source == SOURCE_REAUTH:
                        return self.async_update_reload_and_abort(
                            self._get_reauth_entry(), data_updates={CONF_AUTH: self._cloud.state})
                    self._devices = {d["device_id"]: d.get("device_info", {}) for d in devices}
                    if not self._devices:
                        return self.async_abort(reason="no_devices")
                    return await self.async_step_device()
        return self.async_show_form(
            step_id="code", errors=errors, description_placeholders={"email": self._email},
            data_schema=vol.Schema({vol.Required(CONF_CODE): TextSelector()}))

    # -- 3. which humidifier ------------------------------------------------------------
    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            device_id = user_input[CONF_DEVICE_ID]
            await self.async_set_unique_id(device_id)
            self._abort_if_unique_id_configured()
            info = self._devices[device_id]
            assert self._cloud
            return self.async_create_entry(
                title=info.get("name") or "Humidifier",
                data={CONF_AUTH: self._cloud.state, CONF_DEVICE_ID: device_id,
                      CONF_MODEL: info.get("modelid")})
        options = [SelectOptionDict(value=dev_id, label=f"{info.get('name')} ({info.get('modelid')}"
                                    f"{'' if info.get('is_online') else ', offline'})")
                   for dev_id, info in self._devices.items()]
        return self.async_show_form(step_id="device", data_schema=vol.Schema({
            vol.Required(CONF_DEVICE_ID, default=options[0]["value"]): SelectSelector(
                SelectSelectorConfig(options=options))}))


def _number(lo: float, hi: float, step: float, unit: str | None = None) -> NumberSelector:
    config = NumberSelectorConfig(min=lo, max=hi, step=step, mode=NumberSelectorMode.BOX)
    if unit:
        config["unit_of_measurement"] = unit
    return NumberSelector(config)


def options_schema() -> vol.Schema:
    """Main settings first, the rest in collapsed sections. Defaults are Settings'."""
    d = Settings()
    return vol.Schema({
        vol.Optional("sensors", default=[]): EntitySelector(EntitySelectorConfig(
            domain="sensor", device_class="humidity", multiple=True)),
        vol.Required("min_level", default=LEVEL_NAMES[d.min_level]): SelectSelector(SelectSelectorConfig(
            options=["off", "sleep"], translation_key="level")),
        vol.Required("safety_enabled", default=d.safety_enabled): BooleanSelector(),
        vol.Required("safety_margin", default=d.safety_margin): _number(1, 20, 0.5, "%"),
        vol.Required("device_auto", default=d.device_auto): SelectSelector(SelectSelectorConfig(
            options=list(DEVICE_AUTO_CHOICES), translation_key="device_auto")),
        vol.Required("sensor_settings"): section(vol.Schema({
            vol.Required("averaging_window", default=d.averaging_window): _number(0, 1800, 10, "s"),
            vol.Required("sensor_timeout", default=d.sensor_timeout): _number(5, 720, 1, "min"),
            vol.Required("builtin_fallback", default=d.builtin_fallback): BooleanSelector(),
        }), {"collapsed": True}),
        vol.Required("tuning"): section(vol.Schema({
            vol.Required("kp", default=d.kp): _number(0.1, 5, 0.1),
            vol.Required("ti_minutes", default=d.ti_minutes): _number(1, 120, 1, "min"),
            vol.Required("overshoot_off", default=d.overshoot_off): _number(0.5, 20, 0.5, "%"),
            vol.Required("down_margin", default=d.down_margin): _number(0, 1.5, 0.05),
            vol.Required("step_down_seconds", default=d.step_down_seconds): _number(0, 1800, 10, "s"),
            vol.Required("control_interval", default=d.control_interval): _number(30, 600, 10, "s"),
        }), {"collapsed": True}),
        vol.Required("purge"): section(vol.Schema({
            vol.Required("purge_threshold", default=d.purge_threshold): _number(50, 70, 1, "%"),
            vol.Required("purge_duration", default=d.purge_duration): _number(0, 1800, 10, "s"),
        }), {"collapsed": True}),
    })


class HumiwellOptionsFlow(OptionsFlow):
    """Room sensors and control settings; applied without a restart."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(options_schema(), dict(self.config_entry.options)))
