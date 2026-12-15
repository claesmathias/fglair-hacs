"""Tests for local (LAN) control on top of aioayla-lan (lan.py)."""
import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import sys
import time
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp import web
from aioayla_lan import Datapoint
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from custom_components.fujitsu_airstage import lan as lan_mod  # noqa: E402
from custom_components.fujitsu_airstage.lan import LanManager  # noqa: E402

KEY = "Abc123TestLanKey"
KEY_ID = 4711


def _manager(port=0, session=None):
    hass = MagicMock()
    hass.async_create_background_task = lambda coro, name: asyncio.ensure_future(coro)

    async def executor(func, *args):
        return func(*args)

    hass.async_add_executor_job = executor
    return LanManager(
        hass, session or MagicMock(), port, "127.0.0.1",
        prime_properties=("operation_mode", "display_temperature"),
    )


async def _unit(mgr, ip="192.0.2.10"):
    return await mgr.async_add_unit("DSN1", ip, KEY, KEY_ID, {"economy_mode": "boolean"})


def _session_up(unit, verified=True):
    """Pretend the unit completed a key exchange (and sent a value)."""
    unit.lan = MagicMock(connected=True, pending_since=None, last_seen=time.monotonic())
    unit._on_connection_change(True)
    if verified:
        unit._on_datapoint(Datapoint("operation_mode", 3))
    return unit.lan


class TestLanUnit:
    @pytest.mark.asyncio
    async def test_local_only_after_a_value_arrives_in_the_session(self):
        mgr = _manager()
        events = []
        mgr.on_update = events.append
        unit = await _unit(mgr)
        assert not unit.alive
        _session_up(unit, verified=False)
        # Key exchange alone is not enough: AP-WD1E key-exchanged and then ignored everything
        assert not unit.alive
        unit._on_datapoint(Datapoint("operation_mode", 3))
        assert unit.alive and unit.down_for == 0
        assert events == ["DSN1"]
        # A new session has to prove itself again
        unit._on_connection_change(True)
        assert not unit.alive

    @pytest.mark.asyncio
    async def test_commands_left_uncollected_end_local_control(self):
        mgr = _manager()
        unit = await _unit(mgr)
        lan = _session_up(unit)
        assert unit.alive
        lan.pending_since = time.monotonic() - lan_mod.LAN_COMMAND_TIMEOUT - 1
        lan.last_seen = lan.pending_since
        assert not unit.alive
        events = []
        mgr.on_update = events.append
        unit.check_alive()  # the watchdog's job
        assert events == ["DSN1"] and unit.down_for >= 0
        # Recently heard from: queue still draining, not a stall
        lan.last_seen = time.monotonic()
        assert unit.alive

    @pytest.mark.asyncio
    async def test_write_is_read_back_optimistic_and_confirmed_by_the_unit(self):
        mgr = _manager()
        unit = await _unit(mgr)
        lan = _session_up(unit)
        unit.queue_set("economy_mode", 1)
        lan.set_property.assert_called_once_with("economy_mode", 1, "boolean")
        lan.request_properties.assert_called_with(("economy_mode",))
        assert unit.properties["economy_mode"] == 1
        assert unit.unconfirmed["economy_mode"][0] == 1
        unit._on_datapoint(Datapoint("economy_mode", 1))
        assert "economy_mode" not in unit.unconfirmed

    @pytest.mark.asyncio
    async def test_picking_a_louvre_position_reads_back_the_swing(self):
        # The unit stops the swing itself and doesn't report it; without the
        # read-back the select kept showing "swing" in local mode
        mgr = _manager()
        unit = await _unit(mgr)
        lan = _session_up(unit)
        unit._on_datapoint(Datapoint("af_vertical_swing", 1))
        unit.queue_set("af_vertical_direction", 3)
        lan.request_properties.assert_called_with(("af_vertical_direction", "af_vertical_swing"))

    @pytest.mark.asyncio
    async def test_mode_change_reads_back_only_related_properties_the_unit_has(self):
        mgr = _manager()
        unit = await _unit(mgr)
        lan = _session_up(unit)
        for name in ("fan_speed", "adjust_temperature", "af_vertical_swing"):
            unit._on_datapoint(Datapoint(name, 1))
        unit.queue_set("operation_mode", 3)
        lan.request_properties.assert_called_with(
            ("operation_mode", "fan_speed", "adjust_temperature", "af_vertical_swing")
        )

    @pytest.mark.asyncio
    async def test_default_base_types(self):
        mgr = _manager()
        unit = await _unit(mgr)
        lan = _session_up(unit)
        unit.queue_set("af_vertical_swing", 1)
        unit.queue_set("operation_mode", 3)
        assert [c.args for c in lan.set_property.call_args_list] == [
            ("af_vertical_swing", 1, "boolean"), ("operation_mode", 3, "integer"),
        ]

    @pytest.mark.asyncio
    async def test_poll_reads_rarely_pushed_values_at_most_every_interval(self):
        mgr = _manager()
        unit = await _unit(mgr)
        lan = _session_up(unit)
        unit.poll()  # session just started: its prime reads cover these
        lan.request_properties.assert_not_called()
        unit._polled_at -= lan_mod.LAN_POLL_INTERVAL + 1
        unit.poll()
        assert set(lan.request_properties.call_args.args[0]) == set(lan_mod.LAN_POLLED_PROPERTIES)
        lan.request_properties.reset_mock()
        unit.poll()
        lan.request_properties.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_skips_values_the_unit_does_not_have(self):
        mgr = _manager()
        unit = await _unit(mgr)
        lan = _session_up(unit)
        unit._on_datapoint(Datapoint("display_temperature", 7100))
        unit._polled_at = 0
        unit.poll()
        assert lan.request_properties.call_args.args[0] == ["display_temperature"]

    @pytest.mark.asyncio
    async def test_timestamp_moves_only_when_value_changes(self):
        mgr = _manager()
        unit = await _unit(mgr)
        unit._on_datapoint(Datapoint("display_temperature", 7100))
        first = unit.received_at["display_temperature"]
        await asyncio.sleep(0.01)
        unit._on_datapoint(Datapoint("display_temperature", 7100))
        assert unit.received_at["display_temperature"] == first
        unit._on_datapoint(Datapoint("display_temperature", 7200))
        assert unit.received_at["display_temperature"] != first

    @pytest.mark.asyncio
    async def test_only_changes_are_reported(self):
        mgr = _manager()
        unit = await _unit(mgr)
        _session_up(unit)
        events = []
        mgr.on_update = events.append
        unit._on_datapoint(Datapoint("operation_mode", 3))
        assert events == []
        unit._on_datapoint(Datapoint("operation_mode", 6))
        assert events == ["DSN1"]

    @pytest.mark.asyncio
    async def test_remove_unit_stops_accepting_its_callbacks(self):
        mgr = _manager()
        unit = await _unit(mgr)
        assert mgr.server.handle("192.0.2.10", "GET", "commands.json", b"")[0] != 403
        events = []
        mgr.on_update = events.append
        await mgr.async_remove_unit("DSN1")
        assert "DSN1" not in mgr.devices and events == ["DSN1"]
        assert mgr.server.handle("192.0.2.10", "GET", "commands.json", b"")[0] == 403
        assert unit._task is None


# ---------------------------------------------------------------------------
# Server and end to end
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_trailing_garbage_after_request_is_not_an_error(unused_tcp_port_factory, caplog):
    # AP-WF2E writes the tail of its cloud echo after a valid datapoint post
    port = unused_tcp_port_factory()
    mgr = _manager(port)
    await mgr.async_start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        body = b"{}"
        writer.write(
            b"POST /local_lan/property/datapoint.json HTTP/1.1\r\nHost: x\r\n"
            b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
        )
        await writer.drain()
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)  # first response is out
        with caplog.at_level("DEBUG"):
            writer.write(b"<datapoint><value>6</value></datapoint>on_mode/datapoints.xml?echo=true HTTP/1.1\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(reader.read(), 5)
        writer.close()
    finally:
        await mgr.async_stop()
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    assert any("Error handling request" in r.getMessage() for r in caplog.records)


def _hmac(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


class _Channel:
    """One direction of an Ayla LAN session; CBC state chains across messages."""

    def __init__(self, seed: bytes) -> None:
        key = KEY.encode()
        derive = lambda m: _hmac(key, _hmac(key, m) + m)  # noqa: E731
        self.sign_key = derive(seed + b"0")
        cipher = Cipher(algorithms.AES(derive(seed + b"1")), modes.CBC(derive(seed + b"2")[:16]))
        self._enc, self._dec = cipher.encryptor(), cipher.decryptor()

    def seal(self, payload: dict) -> dict:
        text = json.dumps(payload).encode()
        padded = text.ljust(math.ceil(len(text) / 16) * 16, b"\0")
        return {
            "enc": base64.b64encode(self._enc.update(padded)).decode(),
            "sign": base64.b64encode(_hmac(self.sign_key, text)).decode(),
        }

    def open(self, body: dict) -> dict:
        text = self._dec.update(base64.b64decode(body["enc"])).rstrip(b"\0")
        assert base64.b64encode(_hmac(self.sign_key, text)).decode() == body["sign"]
        return json.loads(text)


class FakeUnit:
    """A unit on the LAN: accepts local_reg, then talks to our server like a real one.

    stuck: like AP-WD1E today, and the stuck UTY adapters in aioayla-lan's
    history: after each key exchange it takes one command, never answers it,
    and ignores every notify.
    """

    def __init__(self, props: dict, stuck: bool = False):
        self.props = dict(props)
        self.writes: list[tuple[str, object]] = []
        self.reg: dict | None = None
        self.stuck = stuck
        self.registered = asyncio.Event()
        self.notify = asyncio.Event()
        self.posts = 0

    async def local_reg(self, request):
        self.reg = (await request.json())["local_reg"]
        if request.method == "POST":
            self.posts += 1
            self.registered.set()
        if self.reg["notify"]:
            self.notify.set()
        return web.Response(status=202)

    async def run(self, session):
        seq = 0
        while True:
            await self.registered.wait()
            self.registered.clear()
            base = f'http://127.0.0.1:{self.reg["port"]}{self.reg["uri"]}'
            async with session.post(f"{base}/key_exchange.json", json={"key_exchange": {
                    "ver": 1, "proto": 1, "random_1": "unitrandom", "time_1": 777,
                    "key_id": KEY_ID}}) as r:
                k = await r.json()
            rx = _Channel(b"unitrandom" + k["random_2"].encode() + b"777" + str(k["time_2"]).encode())
            tx = _Channel(k["random_2"].encode() + b"unitrandom" + str(k["time_2"]).encode() + b"777")
            if self.stuck:
                async with session.get(f"{base}/commands.json") as r:
                    rx.open(await r.json())
                continue  # ignores notifies until the next registration
            while not self.registered.is_set():
                # Fetch while the server answers 206 (more queued), like a real unit
                more = True
                while more:
                    async with session.get(f"{base}/commands.json") as r:
                        more = r.status == 206
                        cmd = rx.open(await r.json())["data"]
                    for c in cmd.get("cmds", []):
                        name = c["cmd"]["resource"].split("name=")[1]
                        if name in self.props:
                            seq += 1
                            async with session.post(
                                f"{base}/property/datapoint.json?cmd_id={c['cmd']['cmd_id']}&status=200",
                                json=tx.seal({"seq_no": seq, "data": {
                                    "name": name, "value": self.props[name]}}),
                            ) as r:
                                more = more or r.status == 206
                    for p in cmd.get("properties", []):
                        prop = p["property"]
                        self.writes.append((prop["name"], prop["value"]))
                        self.props[prop["name"]] = prop["value"]
                self.notify.clear()
                waiters = [asyncio.ensure_future(e.wait()) for e in (self.notify, self.registered)]
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                for w in waiters:
                    w.cancel()


async def _run_with_fake_unit(unused_tcp_port_factory, unit, body):
    unit_port, our_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    app = web.Application()
    app.add_routes([web.post("/local_reg.json", unit.local_reg), web.put("/local_reg.json", unit.local_reg)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", unit_port).start()
    async with aiohttp.ClientSession() as session:
        mgr = _manager(our_port, session)
        updates = []
        mgr.on_update = updates.append
        dev = await mgr.async_add_unit("DSN1", f"127.0.0.1:{unit_port}", KEY, KEY_ID)
        # Callbacks come from 127.0.0.1: route them to the unit
        mgr.server._devices["127.0.0.1"] = dev.lan
        await mgr.async_start()
        unit_task = asyncio.ensure_future(unit.run(session))
        try:
            await body(dev, updates)
        finally:
            unit_task.cancel()
            await mgr.async_stop()
            await runner.cleanup()


async def _until(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


@pytest.mark.asyncio
async def test_end_to_end_with_fake_unit(unused_tcp_port_factory):
    unit = FakeUnit({"operation_mode": 3, "display_temperature": 7100})

    async def body(dev, updates):
        assert await _until(lambda: dev.alive)
        assert dev.properties == {"operation_mode": 3, "display_temperature": 7100}
        assert "DSN1" in updates
        dev.queue_set("operation_mode", 6)
        assert await _until(lambda: unit.writes)
        assert unit.writes == [("operation_mode", 6)]
        # The read-back confirms it
        assert await _until(lambda: "operation_mode" not in dev.unconfirmed)
        assert dev.alive

    await _run_with_fake_unit(unused_tcp_port_factory, unit, body)


@pytest.mark.asyncio
async def test_end_to_end_stuck_unit_never_counts_as_local(unused_tcp_port_factory):
    unit = FakeUnit({"operation_mode": 3}, stuck=True)

    async def body(dev, updates):
        assert await _until(lambda: dev.lan.connected)
        await asyncio.sleep(0.5)
        # Key exchanged, but nothing ever came back: the cloud keeps serving it
        assert not dev.alive
        assert dev.properties == {}
        # And we don't hammer it with new sessions (aioayla-lan waits 30 s first)
        assert unit.posts == 1

    await _run_with_fake_unit(unused_tcp_port_factory, unit, body)
