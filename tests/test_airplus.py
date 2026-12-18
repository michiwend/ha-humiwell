"""The Air+ shadow client: following the shadow in order, and the raw debug log.

The sequences mirror a real command (2026-12-18): our `desired` write, then the device's
"control" report with the new mode, then its "status" report with the new fan level.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.humiwell.airplus import AirPlusDevice, ShadowChange

from .conftest import REPORTED, Shadow

LOGGER = "custom_components.humiwell.airplus"
SLEEP, FAN_1 = {"D0310C": 17}, {"D0310D": 1}


def connected() -> tuple[AirPlusDevice, Shadow]:
    """A device that has received the snapshot after connecting, and its shadow."""
    dev, shadow = AirPlusDevice(MagicMock(), "dev-123"), Shadow(REPORTED)
    dev._on_snapshot(shadow.snapshot())
    drain(dev)
    return dev, shadow


def drain(dev: AirPlusDevice) -> list[ShadowChange]:
    return [dev.updates.get_nowait() for _ in range(dev.updates.qsize())]


def command_carried_out(shadow: Shadow) -> tuple[dict, dict, dict]:
    """The three documents of one command: ours, the device's "control", its "status"."""
    return (shadow.command(), shadow.report(SLEEP, "control"), shadow.report(FAN_1))


def test_snapshot_is_a_resync() -> None:
    dev, shadow = AirPlusDevice(MagicMock(), "dev-123"), Shadow(REPORTED)
    dev._on_snapshot(shadow.snapshot())
    [change] = drain(dev)
    assert change.changed == REPORTED and change.report is None
    assert dev.version == shadow.version


def test_documents_in_order() -> None:
    dev, shadow = connected()
    for doc in command_carried_out(shadow):
        dev._on_document(doc)
    mode, fan = drain(dev)                          # our own write changes nothing reported
    assert mode.changed == {"D0310C": 17, "StatusType": "control"}
    assert mode.report["StatusType"] == "control"
    assert fan.changed == {"D0310D": 1, "StatusType": "status"}
    assert fan.report["StatusType"] == "status"
    assert dev.version == shadow.version


def test_one_missed_document_comes_from_previous() -> None:
    """The "control" report is lost: the next document's `previous` is that report."""
    dev, shadow = connected()
    ours, control, status = command_carried_out(shadow)
    dev._on_document(ours)
    dev._on_document(status)
    mode, fan = drain(dev)
    assert mode.changed["D0310C"] == 17 and mode.report["StatusType"] == "control"
    assert fan.changed["D0310D"] == 1 and fan.report["StatusType"] == "status"


def test_late_document_is_dropped() -> None:
    """The "status" report overtakes the "control" report: the late one changes nothing."""
    dev, shadow = connected()
    ours, control, status = command_carried_out(shadow)
    dev._on_document(ours)
    dev._on_document(status)
    drain(dev)
    dev._on_document(control)                       # late
    dev._on_document(status)                        # duplicate
    assert drain(dev) == []
    assert dev.reported["D0310D"] == 1 and dev.version == shadow.version


def test_larger_gap_is_a_resync() -> None:
    """Several documents lost: the changes are applied, but whose they are is unknown."""
    dev, shadow = connected()
    *lost, status = command_carried_out(shadow)
    dev._on_document(status)
    missed, fan = drain(dev)
    assert missed.changed["D0310C"] == 17 and missed.report is None
    assert fan.report["StatusType"] == "status"


def test_snapshot_after_reconnect_wins_even_if_older() -> None:
    """A snapshot is the whole shadow: taken even when its version is lower (recreated)."""
    dev, shadow = connected()
    dev._on_snapshot({"state": {"reported": {**REPORTED, **SLEEP}}, "version": 1})
    [change] = drain(dev)
    assert change.changed == SLEEP and change.report is None
    assert dev.version == 1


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
    sent, received, broken = (r.getMessage() for r in caplog.records
                              if r.name == LOGGER and ("sending" in r.getMessage() or "received" in r.getMessage()))
    assert sent.endswith('/shadow/update: {"state": {"desired": {"D0310C": 17}}}')
    assert topic in received and '"desired"' in received and '"StatusType": "status"' in received
    assert "not JSON" in broken

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        dev._on_message(None, None, SimpleNamespace(topic=topic, payload=json.dumps(document).encode()))
    assert not caplog.records
