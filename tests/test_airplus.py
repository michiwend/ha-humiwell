"""The Air+ shadow client: raw MQTT messages in the debug log."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.humiwell.airplus import AirPlusDevice

LOGGER = "custom_components.humiwell.airplus"


async def test_raw_messages_are_logged_at_debug(caplog) -> None:
    dev = AirPlusDevice(MagicMock(), "dev-123")
    dev._loop = asyncio.get_running_loop()
    dev._client = MagicMock()
    dev._connected.set()
    document = {"current": {"state": {"desired": {"D0310C": 17},
                                      "reported": {"D0310C": 17, "StatusType": "status"}}},
                "version": 42}
    topic = "$aws/things/dev-123/shadow/update/documents"

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        dev.set_desired({"D0310C": 17})
        dev._on_message(None, None, SimpleNamespace(topic=topic, payload=json.dumps(document).encode()))
        dev._on_message(None, None, SimpleNamespace(topic=topic, payload=b"not json"))
    sent, received, broken = (r.getMessage() for r in caplog.records if r.name == LOGGER)
    assert sent.endswith('/shadow/update: {"state": {"desired": {"D0310C": 17}}}')
    assert topic in received and '"desired"' in received and '"StatusType": "status"' in received
    assert "not JSON" in broken

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        dev._on_message(None, None, SimpleNamespace(topic=topic, payload=json.dumps(document).encode()))
    assert not caplog.records
