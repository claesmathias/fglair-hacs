"""Local (LAN) control of FGLair units using Ayla's LAN mode.

Protocol as implemented by deiger/AirCon and used by the FGLair app itself:

1. Every ~10 s we tell each unit where we are: ``PUT http://<unit>/local_reg.json``
   with our IP, port and ``notify=1`` when commands are waiting (``POST`` the
   first time, or after the unit stopped answering).
2. The unit connects back to our HTTP server:
   - ``POST /local_lan/key_exchange.json`` — agree session keys. They derive from
     the unit's ``lanip_key`` (fetched once from the cloud) and random values.
   - ``GET  /local_lan/commands.json``     — fetch the next queued command.
   - ``POST /local_lan/property/datapoint.json`` — report a property value, both
     in reply to our GET commands and on its own whenever something changes.
3. Bodies are AES-256-CBC encrypted (CBC state chained across messages, zero
   padding) and signed with HMAC-SHA256.
"""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import math
import random
import socket
import string
import time
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.http_exceptions import HttpProcessingError
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import (
    LAN_ALIVE_WINDOW,
    LAN_DEFAULT_BASE_TYPES,
    LAN_KEEPALIVE_INTERVAL,
    LAN_REQUEST_TIMEOUT,
    LAN_RESEND_MAX_AGE,
    LAN_STALL_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


class _ServerLogger(logging.LoggerAdapter):
    """Logger for the LAN server that keeps malformed requests out of the error log.

    Some units (seen on AP-WF2E) write the tail of their cloud echo request
    (``<datapoint>…</datapoint>…/datapoints.xml?echo=true``) after a valid
    datapoint post on the same connection. The valid post is handled; aiohttp
    rejects the leftover bytes and would log a traceback at ERROR each time.
    """

    def log(self, level: int, msg: object, *args: Any, **kwargs: Any) -> None:
        if isinstance(kwargs.get("exc_info"), HttpProcessingError):
            level = logging.DEBUG
        super().log(level, msg, *args, **kwargs)

_BLOCK = 16
_LAN_URI = "/local_lan"
_FAST_POLL = 0.15   # s between notifies while the unit is collecting commands
_RENOTIFY = 1.0     # s between notifies while it is not
_LAN_ONLY_WRITES = {"get_prop"}  # refresh triggers, not worth sending through the cloud


# ---------------------------------------------------------------------------
# Crypto
# ---------------------------------------------------------------------------

def _hmac(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def _derive(lanip_key: bytes, msg: bytes) -> bytes:
    return _hmac(lanip_key, _hmac(lanip_key, msg) + msg)


class LanChannel:
    """One direction of a session. The CBC state chains across messages."""

    def __init__(self, lanip_key: bytes, seed: bytes) -> None:
        self.sign_key = _derive(lanip_key, seed + b"0")
        crypto_key = _derive(lanip_key, seed + b"1")
        iv = _derive(lanip_key, seed + b"2")[:_BLOCK]
        cipher = Cipher(algorithms.AES(crypto_key), modes.CBC(iv))
        self._enc = cipher.encryptor()
        self._dec = cipher.decryptor()

    def seal(self, payload: dict) -> dict:
        text = json.dumps(payload, separators=(",", ":")).encode()
        padded = text.ljust(math.ceil(len(text) / _BLOCK) * _BLOCK, b"\0")
        return {
            "enc": base64.b64encode(self._enc.update(padded)).decode(),
            "sign": base64.b64encode(_hmac(self.sign_key, text)).decode(),
        }

    def open(self, body: dict) -> bytes:
        """Decrypt and verify; returns the plaintext (not parsed: units sometimes send invalid JSON)."""
        text = self._dec.update(base64.b64decode(body["enc"])).rstrip(b"\0")
        if not hmac.compare_digest(
            base64.b64encode(_hmac(self.sign_key, text)).decode(), body["sign"]
        ):
            raise ValueError("invalid signature")
        return text


def session_channels(
    lanip_key: str, random_1: str, time_1: Any, random_2: str, time_2: Any
) -> tuple[LanChannel, LanChannel]:
    """(to_unit, from_unit) channels for a session."""
    key = lanip_key.encode()
    r1, r2 = random_1.encode(), random_2.encode()
    t1, t2 = str(time_1).encode(), str(time_2).encode()
    return LanChannel(key, r1 + r2 + t1 + t2), LanChannel(key, r2 + r1 + t2 + t1)


def _random_id(k: int = 8) -> str:
    return "".join(random.choices(string.ascii_letters + string.digits, k=k))


def local_ip_towards(ip: str) -> str:
    """The address of our interface that routes to ``ip`` (blocking; run in executor)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((ip, 80))
        return sock.getsockname()[0]
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# One unit
# ---------------------------------------------------------------------------

class LanDevice:
    """Session state, command queue and last known properties of one unit."""

    def __init__(
        self,
        manager: LanManager,
        dsn: str,
        ip: str,
        lanip_key: str,
        lanip_key_id: int,
        base_types: dict[str, str] | None = None,
    ) -> None:
        self._manager = manager
        self.dsn = dsn
        self.ip = ip
        self.lanip_key = lanip_key
        self.lanip_key_id = lanip_key_id
        self.base_types: dict[str, str] = dict(base_types or {})
        self.properties: dict[str, Any] = {}
        self.received_at: dict[str, str] = {}
        self.key_mismatch = False

        self._to_unit: LanChannel | None = None
        self._from_unit: LanChannel | None = None
        # Never reset on a key exchange: units drop commands with a seq_no they
        # have already seen (the Ayla SDK keeps one counter for the app's lifetime)
        self._seq = 0
        self._cmd_id = 0
        self._queue: list[dict] = []
        self._registered = False
        self._last_ok: float | None = None
        self._was_alive = False
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._our_ip: str | None = None
        self._pending_since: float | None = None  # commands waiting, uncollected since
        self._awaiting_since: float | None = None  # a read was collected, unanswered since
        self._verified = False  # the unit answered a read in this session
        self._write_times: dict[str, float] = {}  # property -> when it was queued
        self._unconfirmed: dict[str, tuple[Any, float]] = {}  # collected, not yet followed by an answer
        self._fetched = False  # unit collected a command since our last notify
        self._stall_reported = False

    # -- state -------------------------------------------------------------

    @property
    def alive(self) -> bool:
        """A session is up, the unit answered a read in it, and accepted our last registration recently."""
        return (
            self._to_unit is not None
            and self._verified
            and self._last_ok is not None
            and time.monotonic() - self._last_ok < LAN_ALIVE_WINDOW
        )

    def update_endpoint(self, ip: str | None, lanip_key: str | None, lanip_key_id: int | None) -> None:
        """Apply a changed IP or key (from the cloud); restarts the session if needed."""
        changed = False
        if ip and ip != self.ip:
            self._manager.rebind_ip(self, self.ip, ip)
            self.ip, self._our_ip, changed = ip, None, True
        if lanip_key and (lanip_key != self.lanip_key or lanip_key_id != self.lanip_key_id):
            self.lanip_key, self.lanip_key_id, changed = lanip_key, lanip_key_id, True
            self.key_mismatch = False
        if changed:
            self._reset_session()

    def _reset_session(self) -> None:
        self._to_unit = self._from_unit = None
        self._registered = False
        self._verified = False
        self._awaiting_since = None
        self._wake.set()

    def _stalled(self, now: float) -> bool:
        """Commands sat uncollected, or a collected read went unanswered, for too long."""
        return any(
            since is not None and now - since > LAN_STALL_TIMEOUT
            for since in (self._pending_since, self._awaiting_since)
        )

    def _take_pending_writes(self, now: float) -> list[tuple[str, Any]]:
        """Empty the queue; return recent writes the unit may not have applied.

        That is writes still queued, and writes it collected without answering
        anything since. Older ones are left out: the unit may have been changed
        another way (app, remote) in the meantime.
        """
        writes = dict(self._unconfirmed)
        for item in self._queue:
            for p in item.get("properties", ()):
                name = p["property"]["name"]
                writes[name] = (p["property"]["value"], self._write_times.get(name, now))
        self._queue.clear()
        self._unconfirmed.clear()
        self._pending_since = None
        return [
            (name, value) for name, (value, queued) in writes.items()
            if name not in _LAN_ONLY_WRITES and now - queued <= LAN_RESEND_MAX_AGE
        ]

    def _handle_stall(self) -> None:
        """The unit doesn't collect or doesn't answer commands: start over.

        Seen on AP-WD1E: local_reg kept returning 202 while the unit ignored
        every command. A fresh POST makes it redo the key exchange; meanwhile
        the session is down, so the coordinator uses the cloud.
        """
        writes = self._take_pending_writes(time.monotonic())
        log = _LOGGER.debug if self._stall_reported else _LOGGER.warning
        log(
            "%s is not responding to local commands; restarting the local session%s",
            self.dsn, " and sending the pending changes through the cloud" if writes else "",
        )
        self._stall_reported = True
        self._reset_session()
        self._check_alive_change()
        if writes:
            self._manager.resend(self.dsn, writes)

    def _check_alive_change(self) -> None:
        alive = self.alive
        if alive != self._was_alive:
            self._was_alive = alive
            _LOGGER.info("Local connection to %s %s", self.dsn, "established" if alive else "lost")
            self._manager.notify(self.dsn)

    # -- queue -------------------------------------------------------------

    def _queued_reads(self) -> set[str]:
        return {
            c["cmd"]["resource"].partition("name=")[2]
            for item in self._queue for c in item.get("cmds", ())
        }

    def _mark_pending(self) -> None:
        if self._pending_since is None:
            self._pending_since = time.monotonic()

    def _append_get(self, name: str) -> None:
        self._queue.append({"cmds": [{"cmd": {
            "method": "GET",
            "resource": f"property.json?name={name}",
            "uri": f"{_LAN_URI}/property/datapoint.json",
            "data": "",
            "cmd_id": self._next_cmd_id(),
        }}]})

    def queue_get(self, names: Iterable[str]) -> None:
        pending = self._queued_reads()
        for name in names:
            if name in pending:
                continue  # already on its way; don't let the queue grow
            pending.add(name)
            self._append_get(name)
        if self._queue:
            self._mark_pending()
        self._wake.set()

    def queue_set(self, name: str, value: Any) -> None:
        base_type = self.base_types.get(name) or LAN_DEFAULT_BASE_TYPES.get(name, "integer")
        # A newer write to the same property replaces one still waiting
        self._queue = [
            item for item in self._queue
            if not any(p["property"]["name"] == name for p in item.get("properties", ()))
        ]
        self._queue.append({"properties": [{"property": {
            "base_type": base_type,
            "name": name,
            "value": value,
            "id": _random_id(),
        }}]})
        self._write_times[name] = time.monotonic()
        if name not in _LAN_ONLY_WRITES:
            # Units don't acknowledge every write: read it back, so an answer
            # shows the unit processed it (and gives the real value)
            self._append_get(name)
        # Assume it applied until the unit says otherwise (as AirCon does)
        self._store(name, value)
        self._mark_pending()
        self._wake.set()

    def _next_cmd_id(self) -> int:
        self._cmd_id += 1
        return self._cmd_id

    def _store(self, name: str, value: Any) -> None:
        # Timestamp moves only when the value changes, like the cloud's updated_at.
        # The periodic re-reads would otherwise change the "last updated"
        # attributes, and so write a new recorder state, every ~30 s.
        if name not in self.received_at or self.properties.get(name) != value:
            self.received_at[name] = datetime.now(timezone.utc).isoformat()
        self.properties[name] = value

    # -- HTTP handlers (called by the manager) --------------------------------

    def handle_key_exchange(self, key: dict) -> dict | None:
        if key.get("ver") != 1 or key.get("proto") != 1 or key.get("sec"):
            _LOGGER.warning("Unsupported key exchange from %s: %s", self.dsn, key)
            return None
        if key.get("key_id") != self.lanip_key_id:
            _LOGGER.warning(
                "LAN key of %s was replaced (unit has key_id %s, we have %s); "
                "it will be fetched from the cloud again",
                self.dsn, key.get("key_id"), self.lanip_key_id,
            )
            self.key_mismatch = True
            return None
        # Units start a fresh key exchange for nearly every notify, so only a
        # session that was down counts as new.
        new_session = not self.alive
        random_2 = _random_id(16)
        time_2 = time.monotonic_ns() % 2**40
        self._to_unit, self._from_unit = session_channels(
            self.lanip_key, key["random_1"], key["time_1"], random_2, time_2
        )
        _LOGGER.debug("Key exchange with %s complete", self.dsn)
        if new_session:
            # Read everything we care about when the session (re)starts
            self._manager.queue_initial_reads(self)
        return {"random_2": random_2, "time_2": time_2}

    def handle_commands(self) -> dict | None:
        if self._to_unit is None:
            return None
        item = self._queue.pop(0) if self._queue else {}
        body = {"seq_no": self._seq, "data": item}
        self._seq += 1
        now = time.monotonic()
        for p in item.get("properties", ()):
            name = p["property"]["name"]
            self._unconfirmed[name] = (p["property"]["value"], self._write_times.get(name, now))
        if item.get("cmds") and self._awaiting_since is None:
            self._awaiting_since = now  # a read: the unit must answer it
        # The unit is collecting: restart the stall timer for what is left
        self._pending_since = now if self._queue else None
        self._fetched = True
        if self._queue:
            self._wake.set()
        return self._to_unit.seal(body)

    def handle_datapoint(self, body: dict, answer: bool = False) -> bool:
        """Store a reported property; returns True if something changed.

        answer: the post answers one of our reads (it carries a cmd_id), as
        opposed to a change the unit reports by itself.
        """
        if self._from_unit is None:
            return False
        text = self._from_unit.open(body)  # ValueError on a bad signature
        if answer:
            self._command_answered()
        try:
            msg = json.loads(text)
        except ValueError:
            # Seen in practice for unset string properties; nothing usable in it
            _LOGGER.debug("Ignoring malformed datapoint from %s: %r", self.dsn, text[:120])
            return False
        data = msg.get("data") or {}
        name = data.get("name")
        if not name or "value" not in data:
            return False
        changed = self.properties.get(name) != data["value"]
        self._store(name, data["value"])
        return changed

    def _command_answered(self) -> None:
        """The unit processes our commands (in order): the session works."""
        self._awaiting_since = None
        self._unconfirmed.clear()
        self._stall_reported = False
        if not self._verified:
            self._verified = True
            self._check_alive_change()

    # -- keep-alive loop ----------------------------------------------------

    def start(self) -> None:
        self._task = self._manager.hass.async_create_background_task(
            self._run(), f"fglair lan {self.dsn}"
        )

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        last_reg = 0.0
        while True:
            now = time.monotonic()
            if self._stalled(now):
                self._handle_stall()
            if self._queue or now - last_reg >= LAN_KEEPALIVE_INTERVAL or not self._registered:
                self._fetched = False
                await self._register()
                last_reg = time.monotonic()
                self._check_alive_change()
            self._wake.clear()
            if self._queue:
                # Drain quickly while the unit collects; back off while it doesn't
                delay = _FAST_POLL if self._fetched else _RENOTIFY
            else:
                delay = LAN_KEEPALIVE_INTERVAL if self._registered else LAN_KEEPALIVE_INTERVAL / 2
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
                if self._queue:
                    await asyncio.sleep(_FAST_POLL)
            except TimeoutError:
                pass

    async def _register(self) -> None:
        if self._our_ip is None:
            self._our_ip = self._manager.local_ip or await self._manager.hass.async_add_executor_job(
                local_ip_towards, self.ip
            )
        body = {"local_reg": {
            "ip": self._our_ip,
            "notify": int(bool(self._queue)),
            "port": self._manager.port,
            "uri": _LAN_URI,
        }}
        # PUT refreshes a session; POST (re)starts one, until the unit does a key exchange
        method = "PUT" if self._registered and self._to_unit is not None else "POST"
        try:
            async with self._manager.session.request(
                method,
                f"http://{self.ip}/local_reg.json",
                json=body,
                timeout=aiohttp.ClientTimeout(total=LAN_REQUEST_TIMEOUT),
            ) as resp:
                if resp.status == 202:
                    self._registered = True
                    self._last_ok = time.monotonic()
                    return
                _LOGGER.debug("%s local_reg to %s: HTTP %s", method, self.dsn, resp.status)
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            _LOGGER.debug("%s local_reg to %s failed: %r", method, self.dsn, exc)
        self._registered = False


# ---------------------------------------------------------------------------
# All units + our HTTP server
# ---------------------------------------------------------------------------

class LanManager:
    """Runs the HTTP server units connect to, and one LanDevice per unit."""

    def __init__(
        self,
        hass,
        session: aiohttp.ClientSession,
        port: int,
        local_ip: str | None = None,
        initial_reads: Iterable[str] = (),
    ) -> None:
        self.hass = hass
        self.session = session
        self.port = port
        self.local_ip = local_ip or None
        self.devices: dict[str, LanDevice] = {}
        self._by_ip: dict[str, LanDevice] = {}
        self._initial_reads = tuple(initial_reads)
        self._runner: web.AppRunner | None = None
        self.on_update: Callable[[str], None] | None = None
        self.on_resend: Callable[[str, list[tuple[str, Any]]], None] | None = None

    # -- devices ------------------------------------------------------------

    def add_device(
        self, dsn: str, ip: str, lanip_key: str, lanip_key_id: int,
        base_types: dict[str, str] | None = None,
    ) -> LanDevice:
        device = LanDevice(self, dsn, ip, lanip_key, lanip_key_id, base_types)
        self.devices[dsn] = device
        self._by_ip[ip] = device
        if self._runner is not None:
            device.start()
        return device

    def rebind_ip(self, device: LanDevice, old: str, new: str) -> None:
        if self._by_ip.get(old) is device:
            del self._by_ip[old]
        self._by_ip[new] = device

    def is_alive(self, dsn: str) -> bool:
        device = self.devices.get(dsn)
        return bool(device and device.alive)

    def queue_initial_reads(self, device: LanDevice) -> None:
        device.queue_get(self._initial_reads)

    def notify(self, dsn: str) -> None:
        if self.on_update:
            self.on_update(dsn)

    def resend(self, dsn: str, writes: list[tuple[str, Any]]) -> None:
        """Hand writes a unit never collected back to the coordinator."""
        if self.on_resend:
            self.on_resend(dsn, writes)

    # -- server -------------------------------------------------------------

    async def async_start(self) -> None:
        """Bind the server and start keep-alives. Raises OSError if the port is taken."""
        app = web.Application()
        app.add_routes([
            web.post(f"{_LAN_URI}/key_exchange.json", self._key_exchange),
            web.get(f"{_LAN_URI}/commands.json", self._commands),
            web.post(f"{_LAN_URI}/property/datapoint.json", self._datapoint),
            web.post(f"{_LAN_URI}/property/datapoint/ack.json", self._datapoint),
            web.post(f"{_LAN_URI}/node/property/datapoint.json", self._datapoint),
            web.post(f"{_LAN_URI}/node/property/datapoint/ack.json", self._datapoint),
        ])
        runner = web.AppRunner(app, access_log=None, logger=_ServerLogger(_LOGGER))
        await runner.setup()
        try:
            await web.TCPSite(runner, port=self.port).start()
        except OSError:
            await runner.cleanup()
            raise
        self._runner = runner
        for device in self.devices.values():
            device.start()
        _LOGGER.debug("FGLair LAN server listening on port %s", self.port)

    async def async_stop(self) -> None:
        for device in self.devices.values():
            await device.stop()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def _device_for(self, request: web.Request) -> LanDevice:
        device = self._by_ip.get(request.remote or "")
        if device is None:
            raise web.HTTPNotFound()
        return device

    async def _key_exchange(self, request: web.Request) -> web.Response:
        device = self._device_for(request)
        try:
            key = (await request.json())["key_exchange"]
        except (ValueError, KeyError) as exc:
            raise web.HTTPBadRequest() from exc
        reply = device.handle_key_exchange(key)
        if reply is None:
            return web.Response(status=404)
        return web.json_response(reply)

    async def _commands(self, request: web.Request) -> web.Response:
        reply = self._device_for(request).handle_commands()
        if reply is None:
            return web.Response(status=400)
        return web.json_response(reply)

    async def _datapoint(self, request: web.Request) -> web.Response:
        device = self._device_for(request)
        try:
            changed = device.handle_datapoint(
                await request.json(), answer="cmd_id" in request.query
            )
        except (ValueError, KeyError) as exc:
            _LOGGER.debug("Rejected datapoint from %s: %s", device.dsn, exc)
            return web.Response(status=400)
        if changed:
            self.notify(device.dsn)
        return web.Response()
