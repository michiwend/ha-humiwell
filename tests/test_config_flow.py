"""The setup flow: signing value + e-mail → code → device; errors; reauth."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.humiwell.airplus import AirPlusAuthError
from custom_components.humiwell.const import CONF_AUTH, CONF_DEVICE_ID, DOMAIN

from .conftest import DEVICE_ID, DEVICE_LIST, MSECRET

CLOUD = "custom_components.humiwell.config_flow.AirPlusCloud"


def _cloud_mock(cls):
    cls.return_value.send_code = AsyncMock(return_value="vtoken")

    async def login(email, code, vtoken):
        if code != "123456":
            raise AirPlusAuthError("bad code")
        cls.return_value.state = {"msecret": MSECRET, "user_id": "uid", "jwt": "jwt"}
    cls.return_value.login = AsyncMock(side_effect=login)
    cls.return_value.list_devices = AsyncMock(return_value=DEVICE_LIST)


async def test_full_flow(hass: HomeAssistant) -> None:
    with patch(CLOUD) as cls, patch("custom_components.humiwell.async_setup_entry", return_value=True):
        _cloud_mock(cls)
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        assert r["step_id"] == "user"

        r = await hass.config_entries.flow.async_configure(
            r["flow_id"], {"signing_value": "not-a-secret", "email": "me@example.com"})
        assert r["errors"] == {"signing_value": "invalid_signing_value"}

        r = await hass.config_entries.flow.async_configure(
            r["flow_id"], {"signing_value": MSECRET, "email": "me@example.com"})
        assert r["step_id"] == "code"

        r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "000000"})
        assert r["errors"] == {"code": "invalid_code"}

        r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "123456"})
        assert r["step_id"] == "device"

        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_DEVICE_ID: DEVICE_ID})
        assert r["type"] is FlowResultType.CREATE_ENTRY
        assert r["title"] == "Humidifier"
        assert r["data"][CONF_DEVICE_ID] == DEVICE_ID
        assert r["data"][CONF_AUTH]["user_id"] == "uid"


async def test_refused_signing_value(hass: HomeAssistant) -> None:
    with patch(CLOUD) as cls:
        _cloud_mock(cls)
        cls.return_value.list_devices = AsyncMock(side_effect=AirPlusAuthError("token refused"))
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        r = await hass.config_entries.flow.async_configure(
            r["flow_id"], {"signing_value": MSECRET, "email": "me@example.com"})
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "123456"})
        assert r["errors"] == {"base": "invalid_auth"}


async def test_already_configured(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=DEVICE_ID, data={}).add_to_hass(hass)
    with patch(CLOUD) as cls:
        _cloud_mock(cls)
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        r = await hass.config_entries.flow.async_configure(
            r["flow_id"], {"signing_value": MSECRET, "email": "me@example.com"})
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "123456"})
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_DEVICE_ID: DEVICE_ID})
        assert r["type"] is FlowResultType.ABORT
        assert r["reason"] == "already_configured"


async def test_reauth(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DEVICE_ID, title="Humidifier",
                            data={CONF_AUTH: {"msecret": MSECRET, "user_id": "old"}, CONF_DEVICE_ID: DEVICE_ID})
    entry.add_to_hass(hass)
    with patch(CLOUD) as cls, patch("custom_components.humiwell.async_setup_entry", return_value=True):
        _cloud_mock(cls)
        r = await entry.start_reauth_flow(hass)
        assert r["step_id"] == "reauth_confirm"
        r = await hass.config_entries.flow.async_configure(
            r["flow_id"], {"signing_value": MSECRET, "email": "me@example.com"})
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "123456"})
        assert r["type"] is FlowResultType.ABORT
        assert r["reason"] == "reauth_successful"
    assert entry.data[CONF_AUTH]["user_id"] == "uid"
