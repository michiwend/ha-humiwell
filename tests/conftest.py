"""Shared fixtures: a fake Air+ cloud and device, so tests never reach the network."""

from __future__ import annotations

from typing import Any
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


class Shadow:
    """The device's shadow in the cloud: each device report makes the update/documents
    message the cloud sends (the whole shadow before and after, with versions)."""

    def __init__(self, reported: dict[str, Any]):
        self.reported = dict(reported)
        self.version = 1

    def snapshot(self) -> dict:
        """What get/accepted delivers after connecting."""
        return {"state": {"reported": dict(self.reported)}, "version": self.version}

    def command(self) -> dict:
        """A command written to `desired`: a version of its own, `reported` unchanged."""
        previous = self.snapshot()
        self.version += 1
        return {"previous": previous, "current": self.snapshot()}

    def report(self, values: dict[str, Any], status_type: str = "status") -> dict:
        """The device reports `values` ("control": carrying out a remote command)."""
        previous = self.snapshot()
        self.reported.update(values, StatusType=status_type)
        self.version += 1
        return {"previous": previous, "current": self.snapshot()}


def report(dev: AirPlusDevice, values: dict[str, Any], status_type: str = "status") -> None:
    """The device reports `values`, and the document arrives as usual."""
    dev._on_document(dev.shadow.report(values, status_type))


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def fake_device():
    """AirPlusDevice.connect/async_close without MQTT: connect marks it connected and
    delivers the shadow (REPORTED at first) like get/accepted would; the shadow is
    `dev.shadow`. Yields the list of commands sent."""
    sent: list[dict] = []

    async def connect(self, timeout=20):
        if not hasattr(self, "shadow"):
            self.shadow = Shadow(REPORTED)
        self._connected.set()
        self._on_snapshot(self.shadow.snapshot())

    async def async_close(self):
        self._connected.clear()

    def set_desired(self, desired):
        sent.append(desired)

    with patch.object(AirPlusDevice, "connect", connect), \
         patch.object(AirPlusDevice, "async_close", async_close), \
         patch.object(AirPlusDevice, "set_desired", set_desired):
        yield sent
