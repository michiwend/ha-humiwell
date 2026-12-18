# The Air+ cloud protocol in this module is adapted from
# https://github.com/Yooork/HA_Philips_Air_Plus, under this license:
#
# MIT License
#
# Copyright (c) 2026 Ka3seBr0t
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Minimal Philips Air+ cloud client for the air-matters/"gaoda" backend (unofficial).

The login state is a dict owned by the caller (the config entry), saved through a
callback. The MQTT client is built and stopped in an executor (TLS setup and thread joins
block). A rejected login or signing value raises AirPlusAuthError (→ reauth in HA).

Chain:
    email + one-time code  -> Gigya UID  (= account user_id, stored)
    user_id + mSecret      -> signed getToken -> 7-day JWT
    JWT                    -> deviceList, mqttInfo (pre-signed 1h single-use WSS URL)
    WSS MQTT               -> AWS IoT device shadow: read `reported`, write `desired`

Following the shadow (AirPlusDevice):
    The device writes its complete state to `reported`, we write commands to `desired`.
    Every write raises the shadow's `version` by one. update/documents carries the
    whole shadow before (`previous`) and after (`current`) each write; get/accepted
    carries the whole shadow once, after connecting.

    MQTT delivery is neither ordered nor guaranteed, so the version decides:
    - a document not newer than the last one applied is late or a duplicate: dropped
    - a document whose `previous` is the one after ours means one write was missed:
      `previous` is that write, so it's applied first, as the device reported it
    - any larger gap, and the snapshot after connecting, are a resync: the changes are
      applied, but nobody can say which report made them (ShadowChange.report is None)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import ssl
import time
from dataclasses import dataclass
from typing import Any, Callable

import aiohttp
import paho.mqtt.client as mqtt

_LOGGER = logging.getLogger(__name__)

GIGYA_BASE = "https://cdc.accounts.home.id"
GIGYA_API_KEY = "4_JGZWlP8eQHpEqkvQElolbA"
AM_HOST = "https://www.api.air.philips.com/"
AM_APP_ID = "9fd505fa9c7111e9a1e3061302926720"
UA = "okhttp/4.9.3"
MSECRET_RE = re.compile(r"^a_[0-9a-f]{32}$")


class AirPlusError(Exception):
    """Something went wrong talking to the cloud (often transient)."""


class AirPlusAuthError(AirPlusError):
    """The cloud rejected the login, the one-time code or the signing value."""


def _java_urlencode(s: str) -> str:
    out = []
    for ch in s:
        if ch.isalnum() or ch in "-._*":
            out.append(ch)
        elif ch == " ":
            out.append("+")
        else:
            out.extend("%%%02X" % b for b in ch.encode())
    return "".join(out)


def _hmac_hex(data: str, key: str) -> str:
    return hmac.new(key.encode(), data.encode(), hashlib.sha256).hexdigest()


def _jwt_exp(jwt: str) -> int:
    p = jwt.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))["exp"]


class AirPlusCloud:
    """Account login, JWT handling and REST calls.

    state: {"msecret", "user_id", "jwt"}; on_save(state) is called whenever it changes.
    """

    def __init__(self, session: aiohttp.ClientSession, state: dict[str, Any],
                 on_save: Callable[[dict[str, Any]], None] | None = None):
        self.s = session
        self.state: dict[str, Any] = dict(state)
        self._on_save = on_save

    def _save(self):
        if self._on_save:
            self._on_save(dict(self.state))

    # -- e-mail login (config flow) -------------------------------------------
    async def _gigya(self, path: str, data: dict) -> dict:
        try:
            async with self.s.post(f"{GIGYA_BASE}/{path}", data={**data, "apiKey": GIGYA_API_KEY,
                                                                 "format": "json"}) as r:
                res = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            raise AirPlusError(f"{path}: {e}") from e
        if res.get("errorCode", -1) != 0:
            raise AirPlusAuthError(f"{path}: {res.get('errorMessage')} (code {res.get('errorCode')})")
        return res

    async def send_code(self, email: str) -> str:
        """Send a one-time code to the account's e-mail; returns the token for login()."""
        return (await self._gigya("accounts.auth.otp.email.sendCode", {"email": email}))["vToken"]

    async def login(self, email: str, code: str, vtoken: str):
        res = await self._gigya("accounts.auth.otp.email.login",
                                {"email": email, "code": code, "vToken": vtoken})
        self.state["user_id"] = res["UID"]
        self.state.pop("jwt", None)
        self._save()

    async def ensure_ready(self):
        if not self.state.get("msecret"):
            raise AirPlusAuthError("no signing value")
        if not self.state.get("user_id"):
            raise AirPlusAuthError("not logged in")
        jwt = self.state.get("jwt")
        if not jwt or _jwt_exp(jwt) - time.time() < 24 * 3600:
            self.state["jwt"] = await self._get_jwt()
            self._save()

    # -- REST -----------------------------------------------------------------
    async def _am(self, method: str, path: str, *, body: dict | None = None,
                  headers: dict | None = None) -> Any:
        """air-matters request; retries the LB's transient 503s and code 16002."""
        hdrs = {"User-Agent": UA, "Content-Type": "application/json;charset:utf-8", **(headers or {})}
        last = None
        for _ in range(8):
            try:
                async with self.s.request(method, AM_HOST + path, headers=hdrs,
                                          data=json.dumps(body, separators=(",", ":")) if body else None,
                                          timeout=aiohttp.ClientTimeout(total=60)) as r:
                    text = await r.text()
                data = json.loads(text)
            except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError) as e:
                last = e
                await asyncio.sleep(2)
                continue
            code = data.get("meta", {}).get("code")
            if code == 0:
                return data.get("data")
            if code == 16002:  # "not binding to the device": intermittent, clears on retry
                last = data
                await asyncio.sleep(2)
                continue
            raise AirPlusError(f"{path}: {text[:300]}")
        raise AirPlusError(f"{path}: gave up after retries ({last})")

    async def _get_jwt(self) -> str:
        username = "PHILIPS:" + self.state["user_id"]
        ts = str(int(time.time()))
        params = f"app_id={AM_APP_ID}&timestamp={ts}&username={_java_urlencode(username)}"
        sig = _hmac_hex(_hmac_hex(params, self.state["msecret"]), username)
        try:
            data = await self._am("POST", "enduser/v2/getToken/",
                                  body={"timestamp": ts, "username": username, "app_id": AM_APP_ID},
                                  headers={"Signature": sig})
        except AirPlusError as e:
            if "gave up" in str(e):
                raise
            raise AirPlusAuthError(f"token refused (signing value or login no longer valid): {e}") from e
        return data["token"]

    def _jwt_hdr(self) -> dict:
        return {"Authorization": "jwt " + self.state["jwt"]}

    async def list_devices(self) -> list[dict]:
        await self.ensure_ready()
        return await self._am("GET", "enduser/deviceList/", headers=self._jwt_hdr()) or []

    async def mqtt_info(self, device_id: str) -> dict:
        await self.ensure_ready()
        data = await self._am("POST", "enduser/v2/mqttInfo/", body={"device_id": [device_id]},
                              headers=self._jwt_hdr())
        for mi in data["mqttinfos"]:
            if mi["device_id"] == device_id:
                return mi
        raise AirPlusError(f"mqttInfo returned nothing for {device_id}")


@dataclass(frozen=True)
class ShadowChange:
    """Reported values that changed, and the device report that changed them.

    report: the device's complete report that made the change, or None when that is
            unknown (the snapshot after connecting, or writes missed in a gap).
    """
    changed: dict[str, Any]
    report: dict[str, Any] | None


class AirPlusDevice:
    """One device's AWS IoT shadow over a pre-signed WSS URL (see the module docstring).

    The URL is single-use, so every connect() fetches fresh mqttInfo.
    `reported` holds the device's latest reported state, `version` the shadow version
    it belongs to; every change to it is queued in `updates`, in order.
    """

    def __init__(self, cloud: AirPlusCloud, device_id: str):
        self.cloud = cloud
        self.id = device_id
        self.reported: dict[str, Any] = {}
        self.version: int | None = None          # shadow version of `reported`; None until the first state
        self.updates: asyncio.Queue[ShadowChange] = asyncio.Queue()
        self._client: mqtt.Client | None = None
        self._connected = asyncio.Event()
        self._have_state = asyncio.Event()     # the first full state after connecting arrived
        self._loop: asyncio.AbstractEventLoop | None = None

    def _t(self, suffix: str) -> str:
        return f"$aws/things/{self.id}/shadow/{suffix}"

    async def connect(self, timeout: float = 20):
        self._loop = asyncio.get_running_loop()
        await self.async_close()
        self._connected.clear()
        self._have_state.clear()
        mi = await self.cloud.mqtt_info(self.id)
        self._client = await self._loop.run_in_executor(None, self._start_client, mi)
        await asyncio.wait_for(self._have_state.wait(), timeout)

    def _start_client(self, mi: dict) -> mqtt.Client:
        """Build and start the client (blocking: TLS setup, thread start)."""
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=mi["client_id"],
                        transport="websockets", clean_session=True, reconnect_on_failure=False)
        c.tls_set(cert_reqs=ssl.CERT_REQUIRED, tls_version=ssl.PROTOCOL_TLS)

        def strip_origin(headers):  # AWS IoT rejects paho's default Origin header
            headers.pop("Origin", None)
            return headers

        c.ws_set_options(path=mi["path"], headers=strip_origin)
        c.on_connect = self._on_connect
        c.on_message = self._on_message
        c.on_disconnect = lambda *a, **k: self._loop.call_soon_threadsafe(self._connected.clear)
        c.connect_async(mi.get("endpoint") or mi["host"], 443, keepalive=30)
        c.loop_start()
        return c

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def close(self):
        """Stop the client (blocking: joins its thread). In HA use async_close()."""
        c, self._client = self._client, None
        if c:
            c.loop_stop()
            c.disconnect()
        if self._loop:
            self._loop.call_soon_threadsafe(self._connected.clear)

    async def async_close(self):
        if self._client:
            await asyncio.get_running_loop().run_in_executor(None, self.close)

    def _on_connect(self, client, userdata, flags, rc, props=None):
        if rc != 0:
            _LOGGER.warning("MQTT connect rejected: %s", rc)
            return
        for t in ("get/accepted", "get/rejected", "update/accepted", "update/rejected", "update/documents"):
            client.subscribe(self._t(t), qos=1)
        client.publish(self._t("get"), "{}", qos=1)
        self._loop.call_soon_threadsafe(self._connected.set)

    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        try:
            pl = json.loads(msg.payload)
        except ValueError:
            _LOGGER.debug("[%s] received on %s (not JSON): %r", self.id, topic, msg.payload)
            return
        # Raw, before anything is picked out: StatusType, desired, metadata and version included
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("[%s] received on %s: %s", self.id, topic, msg.payload.decode(errors="replace"))
        # update/accepted is not used: update/documents carries the same write, with `previous`
        if topic.endswith("/get/accepted"):
            self._loop.call_soon_threadsafe(self._on_snapshot, pl)
            self._loop.call_soon_threadsafe(self._have_state.set)   # after the snapshot
        elif topic.endswith("/update/documents"):
            self._loop.call_soon_threadsafe(self._on_document, pl)
        elif topic.endswith("rejected"):
            _LOGGER.warning("[%s] shadow rejected on %s: %s", self.id, topic, pl)

    # -- following the shadow (in the event loop) ----------------------------------------
    def _on_snapshot(self, shadow: dict):
        """get/accepted, after connecting: the whole shadow, whatever version we had before
        (the shadow may even have been recreated). A resync: who made the changes is unknown."""
        self._apply(_reported(shadow), shadow.get("version"), report=None)

    def _on_document(self, doc: dict):
        """update/documents: one write, with the shadow before and after it."""
        previous, current = doc.get("previous") or {}, doc.get("current") or {}
        version = current.get("version")
        if self.version is not None and version is not None and version <= self.version:
            _LOGGER.debug("[%s] dropped shadow version %s: have %s", self.id, version, self.version)
            return
        if previous.get("version") != self.version:
            # Missed writes: `previous` is the shadow after them. If it was a single write,
            # it is `previous` itself, as the device reported it
            single = self.version is not None and previous.get("version") == self.version + 1
            _LOGGER.debug("[%s] missed shadow versions %s..%s", self.id,
                          None if self.version is None else self.version + 1, previous.get("version"))
            self._apply(_reported(previous), previous.get("version"),
                        report=_reported(previous) if single else None)
        self._apply(_reported(current), version, report=_reported(current))

    def _apply(self, reported: dict, version: int | None, report: dict | None):
        changed = {k: v for k, v in reported.items() if self.reported.get(k) != v}
        self.reported.update(reported)
        self.version = version
        if changed:
            self.updates.put_nowait(ShadowChange(changed, report))

    def set_desired(self, desired: dict):
        if not self._client or not self.connected:
            raise AirPlusError(f"{self.id} not connected")
        payload = json.dumps({"state": {"desired": desired}})
        _LOGGER.debug("[%s] sending on %s: %s", self.id, self._t("update"), payload)
        self._client.publish(self._t("update"), payload, qos=1)


def _reported(shadow: dict) -> dict[str, Any]:
    """The `reported` part of a shadow document ({} if it has none)."""
    return (shadow.get("state") or {}).get("reported") or {}
