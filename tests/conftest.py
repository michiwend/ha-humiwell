"""Shared fixtures: a fake Air+ cloud and device, so tests never reach the network."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.humiwell.airplus import AirPlusDevice

MSECRET = "a_" + "0" * 32
DEVICE_ID = "dev-123"
DEVICE_LIST = [{"device_id": DEVICE_ID,
                "device_info": {"name": "Humidifier", "modelid": "HU5710/00", "is_online": True}}]
# A real-looking HU5710 shadow: on, medium, built-in 59 %, 21.5 °C, no error
REPORTED = {"D03102": 1, "D0310C": 19, "D0310D": 2, "D03125": 59, "D03128": 70,
            "D03224": 215, "D03240": 0, "D03130": 0, "D03135": 0, "D03137": 3, "D03105": 0,
            "StatusType": "status"}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def fake_device():
    """AirPlusDevice.connect/async_close without MQTT: connect marks it connected and
    delivers REPORTED like the shadow's get/accepted would."""
    sent: list[dict] = []

    async def connect(self, timeout=20):
        self._connected.set()
        self._merge(dict(REPORTED))

    async def async_close(self):
        self._connected.clear()

    def set_desired(self, desired):
        sent.append(desired)

    with patch.object(AirPlusDevice, "connect", connect), \
         patch.object(AirPlusDevice, "async_close", async_close), \
         patch.object(AirPlusDevice, "set_desired", set_desired):
        yield sent
