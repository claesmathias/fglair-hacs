"""Local (LAN) control of FGLair units, on top of aioayla-lan.

The unit is the HTTP client in Ayla's LAN mode: we register with it
(``local_reg.json``), it connects back to the small HTTP server run here, does a
key exchange, fetches commands and posts property values. aioayla-lan handles
the protocol: registration heartbeat, session crypto, the command queue, 206
replies so a queue drains without extra notifies, and backing off a unit that
stops collecting commands. Its behaviour comes from testing on FGLair units:
see https://github.com/Dr-Blank/aioayla-lan.

This module adds what the coordinator needs: the unit's last known values,
whether the local session can be trusted right now, and polling of the values
units rarely push by themselves.

Things learned on real units that shape the rest of the integration:

- A cloud-side refresh (writing ``get_prop`` through the cloud) makes a unit
  ignore local commands for about 2 minutes. The coordinator never sends one to
  a unit in local mode.
- Re-keying a quiet unit every few seconds can hang its Wi-Fi adapter until it
  is power-cycled; aioayla-lan backs off instead.
- Registering again straight after an adapter restart can leave it stuck,
  taking one command per session and nothing else. We wait ``LAN_RESTART_SETTLE``
  seconds first; the cloud covers the unit meanwhile.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
import logging
import socket
import time
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.http_exceptions import HttpProcessingError
from aioayla_lan import LAN_URI, AylaLanDevice, AylaLanServer, Datapoint, LanKey

from .const import (
    LAN_COMMAND_TIMEOUT,
    LAN_DEFAULT_BASE_TYPES,
    LAN_POLL_INTERVAL,
    LAN_POLLED_PROPERTIES,
    LAN_READ_BACK,
    LAN_RESTART_SETTLE,
)

_LOGGER = logging.getLogger(__name__)

_WATCHDOG_INTERVAL = 2.0  # s between checks for a unit whose session went quiet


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


def local_ip_towards(ip: str) -> str:
    """The address of our interface that routes to ``ip`` (blocking; run in executor)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((ip.partition(":")[0], 80))
        return sock.getsockname()[0]
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# One unit
# ---------------------------------------------------------------------------

class LanUnit:
    """The local session with one unit, and its last known property values."""

    def __init__(
        self,
        manager: LanManager,
        dsn: str,
        ip: str,
        lanip_key: str,
        lanip_key_id: int,
        callback_host: str,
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
        # Writes sent locally that the unit has not reported back since:
        # name -> (value, monotonic time queued)
        self.unconfirmed: dict[str, tuple[Any, float]] = {}
        self._verified = False  # a value arrived in this session (so the key works)
        self._polled_at = 0.0
        self._was_alive = False
        self._down_since: float | None = time.monotonic()
        self._task: asyncio.Task | None = None
        self.lan = AylaLanDevice(
            manager.session,
            ip,
            dsn,
            LanKey(lanip_key, lanip_key_id),
            callback_host,
            manager.port,
            on_datapoint=self._on_datapoint,
            on_connection_change=self._on_connection_change,
            prime_properties=manager.prime_properties,
            restart_settle=LAN_RESTART_SETTLE,
        )

    # -- state -------------------------------------------------------------

    @property
    def alive(self) -> bool:
        """The session is up, has delivered a value, and collects what we queue."""
        return self.lan.connected and self._verified and not self._stalled()

    def _stalled(self) -> bool:
        if (queued := self.lan.pending_since) is None:
            return False
        # A long-idle session has an old last_seen; count from the queueing.
        since = max(self.lan.last_seen or 0.0, queued)
        return time.monotonic() - since > LAN_COMMAND_TIMEOUT

    @property
    def down_for(self) -> float:
        """Seconds since the local session was last usable (0 while it is)."""
        if self._down_since is None:
            return 0.0
        return time.monotonic() - self._down_since

    def check_alive(self) -> None:
        """Tell the coordinator when the session becomes usable or stops being so."""
        alive = self.alive
        if alive == self._was_alive:
            return
        self._was_alive = alive
        self._down_since = None if alive else time.monotonic()
        _LOGGER.info("Local connection to %s %s", self.dsn, "established" if alive else "lost")
        self._manager.notify(self.dsn)

    # -- commands ------------------------------------------------------------

    def queue_get(self, names: Iterable[str]) -> None:
        self.lan.request_properties(names)

    def queue_set(self, name: str, value: Any) -> None:
        """Write a property, then read it back with what it affects.

        Units don't acknowledge every write, nor always echo it, so the read-back
        is what confirms the unit processed it. Nor do they report what a write
        changed elsewhere, such as the swing stopping when a position is picked.
        """
        base_type = self.base_types.get(name) or LAN_DEFAULT_BASE_TYPES.get(name, "integer")
        self.lan.set_property(name, value, base_type)
        # Only properties the unit has: it answers others with a malformed reply
        related = [n for n in LAN_READ_BACK.get(name, ()) if n in self.properties]
        self.lan.request_properties((name, *related))
        self.unconfirmed[name] = (value, time.monotonic())
        # Assume it applied until the unit says otherwise
        self._store(name, value)

    def poll(self) -> None:
        """Ask for the values units rarely push by themselves (temperatures, status)."""
        if not self.lan.connected:
            return
        now = time.monotonic()
        if now - self._polled_at < LAN_POLL_INTERVAL:
            return
        self._polled_at = now
        names = [n for n in LAN_POLLED_PROPERTIES if n in self.properties] or list(
            LAN_POLLED_PROPERTIES
        )
        self.lan.request_properties(names)

    # -- callbacks from aioayla-lan -----------------------------------------

    def _store(self, name: str, value: Any) -> bool:
        # Timestamp moves only when the value changes, like the cloud's updated_at.
        # Periodic re-reads would otherwise change the "last updated" attributes,
        # and so write a new recorder state, on every poll.
        changed = name not in self.properties or self.properties[name] != value
        if changed or name not in self.received_at:
            self.received_at[name] = datetime.now(timezone.utc).isoformat()
        self.properties[name] = value
        return changed

    def _on_datapoint(self, datapoint: Datapoint) -> None:
        self._verified = True
        self.unconfirmed.pop(datapoint.name, None)
        changed = self._store(datapoint.name, datapoint.value)
        if self.alive != self._was_alive:
            self.check_alive()
        elif changed:
            self._manager.notify(self.dsn)

    def _on_connection_change(self, connected: bool) -> None:
        # A new session has to prove itself again: a unit can complete a key
        # exchange and then ignore everything (seen on AP-WD1E).
        self._verified = False
        self._polled_at = time.monotonic() if connected else 0.0
        self.check_alive()

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        self._task = self._manager.hass.async_create_background_task(
            self.lan.run(), f"fglair lan {self.dsn}"
        )

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                # The session task died earlier; nothing left to stop
                _LOGGER.debug("Local session of %s had failed: %r", self.dsn, exc)
            self._task = None


# ---------------------------------------------------------------------------
# All units + our HTTP server
# ---------------------------------------------------------------------------

class LanManager:
    """Runs the HTTP server units connect to, and one LanUnit per unit in local mode."""

    def __init__(
        self,
        hass,
        session: aiohttp.ClientSession,
        port: int,
        local_ip: str | None = None,
        prime_properties: Iterable[str] = (),
    ) -> None:
        self.hass = hass
        self.session = session
        self.port = port
        self.local_ip = local_ip or None
        self.prime_properties = tuple(prime_properties)
        self.devices: dict[str, LanUnit] = {}
        self.server = AylaLanServer()
        self._runner: web.AppRunner | None = None
        self._watchdog: asyncio.Task | None = None
        self.on_update: Callable[[str], None] | None = None

    @property
    def started(self) -> bool:
        return self._runner is not None

    def is_alive(self, dsn: str) -> bool:
        device = self.devices.get(dsn)
        return bool(device and device.alive)

    def notify(self, dsn: str) -> None:
        if self.on_update:
            self.on_update(dsn)

    # -- units ----------------------------------------------------------------

    async def async_add_unit(
        self,
        dsn: str,
        ip: str,
        lanip_key: str,
        lanip_key_id: int,
        base_types: dict[str, str] | None = None,
    ) -> LanUnit:
        """Start a local session with a unit (replacing any existing one)."""
        await self.async_remove_unit(dsn)
        callback_host = self.local_ip or await self.hass.async_add_executor_job(
            local_ip_towards, ip
        )
        unit = LanUnit(self, dsn, ip, lanip_key, lanip_key_id, callback_host, base_types)
        self.devices[dsn] = unit
        self.server.add_device(unit.lan)
        if self.started:
            unit.start()
        return unit

    async def async_remove_unit(self, dsn: str) -> None:
        unit = self.devices.pop(dsn, None)
        if unit is None:
            return
        self.server.remove_device(unit.lan)
        await unit.stop()
        self.notify(dsn)

    # -- server ---------------------------------------------------------------

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        status, reply = self.server.handle(
            request.remote,
            request.method,
            request.match_info["path"],
            body,
            request.query_string,
        )
        return web.json_response(reply, status=status)

    async def async_start(self) -> None:
        """Bind the server and start the units. Raises OSError if the port is taken."""
        if self.started:
            return
        app = web.Application()
        app.router.add_route("*", f"{LAN_URI}/{{path:.+}}", self._handle)
        runner = web.AppRunner(app, access_log=None, logger=_ServerLogger(_LOGGER))
        await runner.setup()
        try:
            await web.TCPSite(runner, port=self.port).start()
        except OSError:
            await runner.cleanup()
            raise
        self._runner = runner
        for unit in self.devices.values():
            unit.start()
        self._watchdog = self.hass.async_create_background_task(
            self._watch(), "fglair lan watchdog"
        )
        _LOGGER.debug("FGLair LAN server listening on port %s", self.port)

    async def _watch(self) -> None:
        """Notice sessions that went quiet: nothing else reports that."""
        while True:
            await asyncio.sleep(_WATCHDOG_INTERVAL)
            for unit in list(self.devices.values()):
                unit.check_alive()

    async def async_stop(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            try:
                await self._watchdog
            except asyncio.CancelledError:
                pass
            self._watchdog = None
        for dsn in list(self.devices):
            unit = self.devices.pop(dsn)
            self.server.remove_device(unit.lan)
            await unit.stop()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
