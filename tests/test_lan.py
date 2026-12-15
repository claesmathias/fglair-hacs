"""Tests for the Ayla LAN protocol implementation (lan.py)."""
import asyncio
import base64
import json
import math
import os
import sys
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp import web

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from custom_components.fujitsu_airstage import lan as lan_mod  # noqa: E402
from custom_components.fujitsu_airstage.lan import (  # noqa: E402
    LanManager,
    session_channels,
)

KEY = "Abc123TestLanKey"
KEY_ID = 4711


class TestCrypto:
    def test_round_trip_and_cbc_chaining(self):
        to_unit, _ = session_channels(KEY, "r1", 1, "r2", 2)
        # The unit derives the same channel from the same inputs
        unit_side, _ = session_channels(KEY, "r1", 1, "r2", 2)
        for i in range(3):  # several messages: CBC state must chain identically
            sealed = to_unit.seal({"seq_no": i, "data": {"name": "x" * (i * 7), "value": i}})
            assert json.loads(unit_side.open(sealed)) == {
                "seq_no": i, "data": {"name": "x" * (i * 7), "value": i}
            }

    def test_directions_use_different_keys(self):
        to_unit, from_unit = session_channels(KEY, "r1", 1, "r2", 2)
        assert to_unit.sign_key != from_unit.sign_key

    def test_bad_signature_rejected(self):
        a, _ = session_channels(KEY, "r1", 1, "r2", 2)
        b, _ = session_channels(KEY, "r1", 1, "r2", 2)
        sealed = a.seal({"a": 1})
        sealed["sign"] = "AAAA"
        with pytest.raises(ValueError):
            b.open(sealed)


def _manager(port=0):
    hass = MagicMock()
    hass.async_create_background_task = lambda coro, name: asyncio.ensure_future(coro)

    async def executor(func, *args):
        return func(*args)

    hass.async_add_executor_job = executor
    return LanManager(hass, MagicMock(), port, "127.0.0.1", initial_reads=("operation_mode",))


class TestLanDevice:
    def test_key_id_mismatch_is_flagged(self):
        dev = _manager().add_device("DSN1", "10.0.0.5", KEY, KEY_ID)
        reply = dev.handle_key_exchange({"ver": 1, "proto": 1, "random_1": "a", "time_1": 1, "key_id": 99})
        assert reply is None and dev.key_mismatch

    def test_key_exchange_queues_initial_reads(self):
        dev = _manager().add_device("DSN1", "10.0.0.5", KEY, KEY_ID)
        reply = dev.handle_key_exchange({"ver": 1, "proto": 1, "random_1": "a", "time_1": 1, "key_id": KEY_ID})
        assert set(reply) == {"random_2", "time_2"}
        assert dev._queue and "operation_mode" in json.dumps(dev._queue[0])

    def test_rekey_of_live_session_does_not_requeue(self):
        # Real units re-run the key exchange for nearly every notify
        dev = _manager().add_device("DSN1", "10.0.0.5", KEY, KEY_ID)
        kx = {"ver": 1, "proto": 1, "random_1": "a", "time_1": 1, "key_id": KEY_ID}
        dev.handle_key_exchange(kx)
        dev._last_ok = lan_mod.time.monotonic()  # registration accepted: session alive
        dev._queue.clear()
        dev.handle_key_exchange({**kx, "random_1": "b"})
        assert dev._queue == []

    def test_queue_get_skips_reads_already_queued(self):
        dev = _manager().add_device("DSN1", "10.0.0.5", KEY, KEY_ID)
        dev.queue_get(["operation_mode", "fan_speed"])
        dev.queue_get(["fan_speed", "operation_mode", "error_code"])
        assert len(dev._queue) == 3

    def _live_device(self):
        mgr = _manager()
        resent = []
        mgr.on_resend = lambda dsn, writes: resent.append((dsn, writes))
        dev = mgr.add_device("DSN1", "10.0.0.5", KEY, KEY_ID)
        dev.handle_key_exchange({"ver": 1, "proto": 1, "random_1": "a", "time_1": 1, "key_id": KEY_ID})
        dev._last_ok = lan_mod.time.monotonic()
        dev._registered = True
        dev._queue.clear()
        dev._pending_since = None
        return dev, resent

    def test_newer_write_replaces_queued_one(self):
        dev, _ = self._live_device()
        dev.queue_set("operation_mode", 3)
        dev.queue_set("operation_mode", 6)
        assert len(dev._queue) == 1
        assert dev._queue[0]["properties"][0]["property"]["value"] == 6

    def test_collecting_commands_restarts_stall_timer(self):
        dev, _ = self._live_device()
        dev.queue_set("operation_mode", 6)
        dev.queue_set("fan_speed", 1)
        now = lan_mod.time.monotonic()
        dev._pending_since = now - 60
        dev.handle_commands()
        assert not dev._stalled(lan_mod.time.monotonic())
        dev.handle_commands()
        assert dev._pending_since is None

    def test_stalled_unit_restarts_session_and_resends_through_cloud(self):
        # Seen on AP-WD1E: local_reg accepted, commands never collected
        dev, resent = self._live_device()
        dev.queue_get(["display_temperature"])
        dev.queue_set("get_prop", 1)
        dev.queue_set("operation_mode", 6)
        assert dev.alive
        now = lan_mod.time.monotonic()
        assert not dev._stalled(now)
        dev._pending_since = now - lan_mod.LAN_STALL_TIMEOUT - 1
        assert dev._stalled(now)
        dev._handle_stall()
        assert not dev.alive and dev._queue == [] and dev._pending_since is None
        assert resent == [("DSN1", [("operation_mode", 6)])]  # get_prop is LAN-only

    @pytest.mark.asyncio
    async def test_register_posts_until_key_exchange(self):
        dev, _ = self._live_device()
        methods = []

        class _Resp:
            status = 202
            async def __aenter__(self):
                return self
            async def __aexit__(self, *exc):
                return False

        def request(method, url, **kw):
            methods.append(method)
            return _Resp()

        dev._manager.session = MagicMock(request=request)
        dev._our_ip = "10.0.0.2"
        await dev._register()
        assert methods == ["PUT"]
        dev._reset_session()
        await dev._register()
        await dev._register()
        assert methods == ["PUT", "POST", "POST"]

    def test_timestamp_moves_only_when_value_changes(self):
        dev = _manager().add_device("DSN1", "10.0.0.5", KEY, KEY_ID)
        dev._store("display_temperature", 7100)
        first = dev.received_at["display_temperature"] = "2026-01-01T00:00:00+00:00"
        dev._store("display_temperature", 7100)  # periodic re-read, same value
        assert dev.received_at["display_temperature"] == first
        dev._store("display_temperature", 7150)
        assert dev.received_at["display_temperature"] != first

    def test_datapoint_stored_and_malformed_ignored(self):
        dev = _manager().add_device("DSN2", "10.0.0.6", KEY, KEY_ID)
        reply = dev.handle_key_exchange({"ver": 1, "proto": 1, "random_1": "a", "time_1": 1, "key_id": KEY_ID})
        # The unit encrypts with a channel identical to our receiving one
        _, unit_sends = session_channels(KEY, "a", 1, reply["random_2"], reply["time_2"])
        assert dev.handle_datapoint(unit_sends.seal({"seq_no": 1, "data": {"name": "fan_speed", "value": 3}}))
        assert dev.properties["fan_speed"] == 3
        # Same value again: not a change
        assert not dev.handle_datapoint(unit_sends.seal({"seq_no": 2, "data": {"name": "fan_speed", "value": 3}}))
        # Malformed JSON (seen on real units for unset properties) is ignored, not an error
        text = b'{"seq_no":3,"data":{"name":"zone_setting","value":}}'
        padded = text.ljust(math.ceil(len(text) / 16) * 16, b"\0")
        body = {"enc": base64.b64encode(unit_sends._enc.update(padded)).decode(),
                "sign": base64.b64encode(lan_mod._hmac(unit_sends.sign_key, text)).decode()}
        assert dev.handle_datapoint(body) is False
        # ...and the CBC chain is still in sync afterwards
        assert dev.handle_datapoint(unit_sends.seal({"seq_no": 4, "data": {"name": "fan_speed", "value": 1}}))

    def test_queue_set_uses_base_type_and_is_optimistic(self):
        dev = _manager().add_device("DSN1", "10.0.0.5", KEY, KEY_ID, {"operation_mode": "integer"})
        dev.queue_set("af_vertical_swing", 1)
        prop = dev._queue[-1]["properties"][0]["property"]
        assert prop["base_type"] == "boolean" and prop["value"] == 1
        assert dev.properties["af_vertical_swing"] == 1


class FakeUnit:
    """A unit on the LAN: accepts local_reg, then talks to our server like a real one."""

    def __init__(self, props: dict):
        self.props = dict(props)
        self.writes: list[tuple[str, object]] = []
        self.reg: dict | None = None
        self.notify = asyncio.Event()

    async def local_reg(self, request):
        self.reg = (await request.json())["local_reg"]
        if self.reg["notify"]:
            self.notify.set()
        return web.Response(status=202)

    async def run(self, session):
        while self.reg is None:
            await asyncio.sleep(0.01)
        base = f'http://127.0.0.1:{self.reg["port"]}{self.reg["uri"]}'
        async with session.post(f"{base}/key_exchange.json", json={"key_exchange": {
                "ver": 1, "proto": 1, "random_1": "unitrandom1", "time_1": 777, "key_id": KEY_ID}}) as r:
            k = await r.json()
        # Unit side: decrypt what we send with "to_unit", encrypt with "from_unit"
        rx, tx = session_channels(KEY, "unitrandom1", 777, k["random_2"], k["time_2"])
        seq = 0
        while True:
            await self.notify.wait()
            self.notify.clear()
            async with session.get(f"{base}/commands.json") as r:
                cmd = json.loads(rx.open(await r.json()))["data"]
            for c in cmd.get("cmds", []):
                name = c["cmd"]["resource"].split("name=")[1]
                if name in self.props:
                    seq += 1
                    await session.post(f"{base}/property/datapoint.json?cmd_id={c['cmd']['cmd_id']}&status=200",
                                       json=tx.seal({"seq_no": seq, "data": {"name": name, "value": self.props[name]}}))
            for p in cmd.get("properties", []):
                prop = p["property"]
                self.writes.append((prop["name"], prop["value"]))
                self.props[prop["name"]] = prop["value"]


@pytest.mark.asyncio
async def test_end_to_end_with_fake_unit(unused_tcp_port_factory):
    unit_port, our_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    unit = FakeUnit({"operation_mode": 3, "display_temperature": 7100})
    app = web.Application()
    app.add_routes([web.post("/local_reg.json", unit.local_reg), web.put("/local_reg.json", unit.local_reg)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", unit_port).start()

    async with aiohttp.ClientSession() as session:
        mgr = _manager(our_port)
        mgr.session = session
        updates = []
        mgr.on_update = updates.append
        dev = mgr.add_device("DSN1", f"127.0.0.1:{unit_port}", KEY, KEY_ID)
        # requests come from 127.0.0.1: map that address to the unit
        mgr._by_ip["127.0.0.1"] = dev
        await mgr.async_start()
        unit_task = asyncio.ensure_future(unit.run(session))
        try:
            for _ in range(100):
                if dev.properties.get("operation_mode") == 3:
                    break
                await asyncio.sleep(0.05)
            assert dev.alive
            assert dev.properties["operation_mode"] == 3
            assert "DSN1" in updates

            dev.queue_set("operation_mode", 6)
            for _ in range(100):
                if unit.writes:
                    break
                await asyncio.sleep(0.05)
            assert unit.writes == [("operation_mode", 6)]
        finally:
            unit_task.cancel()
            await mgr.async_stop()
            await runner.cleanup()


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
