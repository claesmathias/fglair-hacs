#!/usr/bin/env python3
"""Probe what FGLair / Ayla units expose over the local LAN API.

Two steps:

  discover  Log in to the cloud once; save each unit's LAN key, IP and the full
            cloud property list (names + values) as the baseline.
  probe     Using ONLY the saved file (no cloud), register with each unit on the
            LAN, ask for every property, record unsolicited pushes, and print a
            cloud-vs-local comparison.

The probe is read-only: it sends GET requests for properties, never writes.

Run (from the repo root):
  uv run --no-project --with aiohttp --with cryptography python tools/lan_probe.py discover --app fglair-eu
  uv run --no-project --with aiohttp --with cryptography python tools/lan_probe.py probe

Protocol: Ayla LAN mode, as implemented by https://github.com/deiger/AirCon.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import hashlib
import hmac
import importlib.util
import json
import math
import os
import random
import socket
import string
import sys
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = Path(os.environ.get("FGLAIR_PROBE_DIR") or Path(__file__).resolve().parent / "probe_output")
KEYS_FILE = OUT_DIR / "lan_keys.json"  # contains secrets — git-ignored
USER_AGENT = "Dalvik/2.1.0 (Linux; U; Android 9.0; SM-G850F Build/LRX22G)"
BLOCK = 16


def _load_const():
    # Load const.py by path: importing the package would pull in Home Assistant.
    path = ROOT / "custom_components" / "fujitsu_airstage" / "const.py"
    spec = importlib.util.spec_from_file_location("fglair_const", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# discover (cloud)
# ---------------------------------------------------------------------------

async def discover(app: str) -> None:
    const = _load_const()
    cfg = const.APP_CONFIGS[app]
    user_srv = const.AYLA_USER_SERVERS[cfg["region"]]
    dev_srv = const.AYLA_DEVICES_SERVERS[cfg["region"]]
    secret = base64.b64encode(cfg["secret"]).decode().rstrip("=").replace("+", "-").replace("/", "_")
    app_id, app_secret = f'{cfg["prefix"]}-id', f'{cfg["prefix"]}-{secret}'

    username = os.environ.get("FGLAIR_USERNAME") or input("FGLair e-mail: ")
    password = os.environ.get("FGLAIR_PASSWORD") or getpass.getpass("FGLair password: ")

    async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as s:
        async with s.post(
            f"https://{user_srv}/users/sign_in.json",
            json={"user": {"email": username, "password": password,
                           "application": {"app_id": app_id, "app_secret": app_secret}}},
        ) as r:
            r.raise_for_status()
            token = (await r.json(content_type=None))["access_token"]
        h = {"Authorization": f"auth_token {token}", "Accept": "application/json"}

        async def get(path):
            async with s.get(f"https://{dev_srv}/apiv1/{path}", headers=h) as r:
                r.raise_for_status()
                return await r.json(content_type=None)

        units = []
        for d in await get("devices.json"):
            dev = d["device"]
            dsn = dev["dsn"]
            lan = (await get(f"dsns/{dsn}/lan.json"))["lanip"]
            props = await get(f"dsns/{dsn}/properties.json")
            cloud = {p["property"]["name"]: {
                        "value": p["property"]["value"],
                        "direction": p["property"].get("direction"),
                        "base_type": p["property"].get("base_type"),
                        "updated_at": p["property"].get("data_updated_at") or p["property"].get("updated_at"),
                     } for p in props}
            units.append({
                "dsn": dsn,
                "name": dev.get("product_name") or dsn,
                "model": dev.get("oem_model"),
                "lan_ip": dev.get("lan_ip"),
                "lan_enabled": dev.get("lan_enabled"),
                "connection_status": dev.get("connection_status"),
                "lanip_key": lan["lanip_key"],
                "lanip_key_id": lan["lanip_key_id"],
                "cloud_properties": cloud,
            })
            print(f'{dev.get("product_name")!r:24} {dev.get("oem_model"):10} ip={dev.get("lan_ip"):15} '
                  f'lan_enabled={dev.get("lan_enabled")} status={dev.get("connection_status")} '
                  f'properties={len(cloud)}')

    OUT_DIR.mkdir(exist_ok=True)
    KEYS_FILE.write_text(json.dumps({"app": app, "units": units}, indent=2))
    KEYS_FILE.chmod(0o600)
    print(f"\nSaved {len(units)} unit(s) to {KEYS_FILE} (contains LAN keys — keep private).")


# ---------------------------------------------------------------------------
# Ayla LAN crypto (AES-256-CBC with chained state + HMAC-SHA256)
# ---------------------------------------------------------------------------

def _hmac(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def _build_key(lanip_key: bytes, msg: bytes) -> bytes:
    return _hmac(lanip_key, _hmac(lanip_key, msg) + msg)


class Channel:
    """One direction of the session. The CBC state chains across messages."""

    def __init__(self, lanip_key: bytes, seed: bytes):
        self.sign_key = _build_key(lanip_key, seed + b"0")
        crypto_key = _build_key(lanip_key, seed + b"1")
        iv = _build_key(lanip_key, seed + b"2")[:BLOCK]
        cipher = Cipher(algorithms.AES(crypto_key), modes.CBC(iv))
        self._enc = cipher.encryptor()
        self._dec = cipher.decryptor()

    def seal(self, payload: dict) -> dict:
        text = json.dumps(payload).encode()
        padded = text.ljust(math.ceil(len(text) / BLOCK) * BLOCK, b"\0")
        return {"enc": base64.b64encode(self._enc.update(padded)).decode(),
                "sign": base64.b64encode(_hmac(self.sign_key, text)).decode()}

    def open(self, body: dict) -> dict:
        text = self._dec.update(base64.b64decode(body["enc"])).rstrip(b"\0")
        if base64.b64encode(_hmac(self.sign_key, text)).decode() != body["sign"]:
            raise ValueError(f"bad signature: {text[:200]!r}")
        return json.loads(text)


def session_channels(lanip_key: str, r1: str, t1, r2: str, t2) -> tuple[Channel, Channel]:
    k = lanip_key.encode()
    r1, r2, t1, t2 = r1.encode(), r2.encode(), str(t1).encode(), str(t2).encode()
    app = Channel(k, r1 + r2 + t1 + t2)   # we -> unit
    dev = Channel(k, r2 + r1 + t2 + t1)   # unit -> we
    return app, dev


# ---------------------------------------------------------------------------
# probe (LAN only)
# ---------------------------------------------------------------------------

class Unit:
    def __init__(self, info: dict, device_port: int):
        self.info = info
        self.ip = info["lan_ip"]
        self.port = device_port
        self.app: Channel | None = None
        self.dev: Channel | None = None
        self.seq = 0
        self.cmd_id = 0
        self.queue: list[dict] = []
        self.local: dict[str, dict] = {}   # name -> {value, how, t}
        self.events: list[str] = []
        self.registered = False
        self.key_exchanged_at: float | None = None

    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {self.info['name']}: {msg}"
        self.events.append(line)
        print(line)


def _local_ip_towards(ip: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ip, 80))
        return s.getsockname()[0]
    finally:
        s.close()


async def probe(listen_port: int, local_ip: str | None, seconds: int, device_port: int,
                only: str | None) -> None:
    data = json.loads(KEYS_FILE.read_text())
    units = [Unit(u, device_port) for u in data["units"]
             if u.get("lan_ip") and (not only or only in (u["dsn"], u["name"]))]
    if not units:
        sys.exit("No units with a lan_ip in the keys file.")
    by_ip = {u.ip: u for u in units}
    my_ip = local_ip or _local_ip_towards(units[0].ip)
    print(f"Listening on {my_ip}:{listen_port}; probing {len(units)} unit(s) for {seconds}s (no cloud).\n")

    def unit_for(req: web.Request) -> Unit:
        u = by_ip.get(req.remote)
        if u is None and len(units) == 1:
            u = units[0]
        if u is None:
            raise web.HTTPNotFound()
        return u

    async def key_exchange(req: web.Request):
        u = unit_for(req)
        key = (await req.json())["key_exchange"]
        if key.get("key_id") != u.info["lanip_key_id"]:
            u.log(f"key_id mismatch: unit has {key.get('key_id')}, saved {u.info['lanip_key_id']} "
                  "(re-run discover)")
            return web.Response(status=404)
        r2 = "".join(random.choices(string.ascii_letters + string.digits, k=16))
        t2 = time.monotonic_ns() % 2**40
        u.app, u.dev = session_channels(u.info["lanip_key"], key["random_1"], key["time_1"], r2, t2)
        u.seq = 0
        u.key_exchanged_at = time.monotonic()
        u.log(f"key exchange OK (ver={key.get('ver')} proto={key.get('proto')})")
        return web.json_response({"random_2": r2, "time_2": t2})

    async def commands(req: web.Request):
        u = unit_for(req)
        if not u.app:
            return web.Response(status=400)
        body = {"seq_no": u.seq, "data": u.queue.pop(0) if u.queue else {}}
        u.seq += 1
        return web.json_response(u.app.seal(body))

    async def datapoint(req: web.Request):
        u = unit_for(req)
        if not u.dev:
            return web.Response(status=400)
        try:
            msg = u.dev.open(await req.json())
        except Exception as exc:  # noqa: BLE001
            u.log(f"could not decrypt {req.path}: {exc}")
            return web.Response(status=400)
        d = msg.get("data") or {}
        how = "reply" if req.query.get("cmd_id") else "push"
        if "name" in d:
            first = d["name"] not in u.local
            u.local[d["name"]] = {"value": d.get("value"), "how": how, "t": time.monotonic()}
            if how == "push" or first:
                u.log(f"{how:5} {d['name']} = {d.get('value')!r}")
        else:
            u.log(f"{how} on {req.path} {dict(req.query)}: {json.dumps(msg)[:200]}")
        return web.Response()

    app = web.Application()
    app.add_routes([
        web.post("/local_lan/key_exchange.json", key_exchange),
        web.get("/local_lan/commands.json", commands),
        web.post("/local_lan/property/datapoint.json", datapoint),
        web.post("/local_lan/property/datapoint/ack.json", datapoint),
        web.post("/local_lan/node/property/datapoint.json", datapoint),
        web.post("/local_lan/node/property/datapoint/ack.json", datapoint),
    ])
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", listen_port).start()

    async def register(session: aiohttp.ClientSession, u: Unit) -> None:
        body = {"local_reg": {"ip": my_ip, "notify": int(bool(u.queue)), "port": listen_port,
                              "uri": "/local_lan"}}
        method = "PUT" if u.registered else "POST"
        try:
            async with session.request(method, f"http://{u.ip}:{u.port}/local_reg.json", json=body,
                                       timeout=aiohttp.ClientTimeout(total=5)) as r:
                if r.status == 202:
                    if not u.registered:
                        u.log(f"local_reg accepted ({method})")
                    u.registered = True
                else:
                    u.log(f"local_reg {method} -> HTTP {r.status}: {(await r.text())[:200]}")
                    u.registered = False
        except Exception as exc:  # noqa: BLE001
            u.log(f"cannot reach unit at {u.ip}:{u.port}: {exc!r}")
            u.registered = False

    async def drive(session: aiohttp.ClientSession, u: Unit) -> None:
        queued = False
        last_reg = 0.0
        while True:
            if u.app and not queued:
                for name in sorted(u.info["cloud_properties"]):
                    u.queue.append({"cmds": [{"cmd": {
                        "method": "GET", "resource": f"property.json?name={name}",
                        "uri": "/local_lan/property/datapoint.json", "data": "", "cmd_id": u.cmd_id}}]})
                    u.cmd_id += 1
                queued = True
                u.log(f"queued GET for {len(u.queue)} properties")
            now = time.monotonic()
            if u.queue or now - last_reg >= 10:
                await register(session, u)
                last_reg = now
            await asyncio.sleep(0.15 if u.queue else 1)

    async with aiohttp.ClientSession() as session:
        tasks = [asyncio.create_task(drive(session, u)) for u in units]
        await asyncio.sleep(seconds)
        for t in tasks:
            t.cancel()
    await runner.cleanup()
    report(units)


def report(units: list[Unit]) -> None:
    OUT_DIR.mkdir(exist_ok=True)
    results = []
    for u in units:
        cloud = u.info["cloud_properties"]
        print(f"\n=== {u.info['name']} ({u.info['model']}, {u.ip}) ===")
        if not u.key_exchanged_at:
            print("  No LAN session was established — see the log lines above.")
        rows = []
        for name in sorted(set(cloud) | set(u.local)):
            c = cloud.get(name, {})
            l = u.local.get(name)
            lv = l["value"] if l else None
            same = l is not None and str(lv) == str(c.get("value"))
            status = ("same" if same else "differs") if l and name in cloud else (
                "local only" if l else "MISSING locally")
            rows.append({"name": name, "direction": c.get("direction"), "cloud": c.get("value"),
                         "local": lv, "status": status, "how": l["how"] if l else None})
        width = max(len(r["name"]) for r in rows) if rows else 10
        for r in rows:
            print(f"  {r['name']:{width}}  {str(r['direction'] or ''):14} cloud={str(r['cloud'])[:24]:24} "
                  f"local={str(r['local'])[:24]:24} {r['status']}")
        got = sum(r["status"] in ("same", "differs", "local only") for r in rows)
        print(f"  -> {got}/{len(cloud)} cloud properties answered locally; "
              f"{sum(r['status'] == 'MISSING locally' for r in rows)} missing")
        results.append({"dsn": u.info["dsn"], "name": u.info["name"], "model": u.info["model"],
                        "lan_session": bool(u.key_exchanged_at), "properties": rows,
                        "log": u.events})
    out = OUT_DIR / f"probe_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(results, indent=2, default=str))
    print(f"\nFull results (no keys) saved to {out}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover", help="cloud: fetch LAN keys, IPs and cloud property baseline")
    d.add_argument("--app", default="fglair-eu")
    pr = sub.add_parser("probe", help="LAN only: query every property locally")
    pr.add_argument("--port", type=int, default=47823, help="port this probe listens on (default 47823)")
    pr.add_argument("--local-ip", help="IP to give the units (default: auto-detect)")
    pr.add_argument("--seconds", type=int, default=60, help="how long to listen (default 60)")
    pr.add_argument("--device-port", type=int, default=80, help=argparse.SUPPRESS)  # for the simulator
    pr.add_argument("--only", help="probe a single unit (DSN or name)")
    a = p.parse_args()
    if a.cmd == "discover":
        asyncio.run(discover(a.app))
    else:
        asyncio.run(probe(a.port, a.local_ip, a.seconds, a.device_port, a.only))


if __name__ == "__main__":
    main()
