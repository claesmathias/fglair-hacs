"""DataUpdateCoordinator for the FGLair integration.

Each unit has a connection mode, chosen by the user:
- cloud: the Ayla REST API, polled every DEFAULT_SCAN_INTERVAL seconds. FGL
  units are asked to re-measure (``get_prop``) after each poll, as the app does.
- local: an Ayla LAN session (see lan.py). Values are pushed by the unit and
  merged in immediately; commands go straight to the unit. While the session is
  down or stalled the cloud stands in, but without the ``get_prop`` refresh: a
  cloud refresh makes the unit ignore local commands for about 2 minutes, which
  would keep it from ever coming back.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import FglAirApi, is_auth_error
from .const import (
    CLOUD_FAILURE_THRESHOLD,
    CONF_UNIT_MODES,
    DATA_CACHE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LAN_COMMAND_TIMEOUT,
    LAN_KEY_RECHECK,
    MODE_CLOUD,
    MODE_LOCAL,
    UNIT_MODES,
)
from .lan import LanManager
from .models import device_type

_LOGGER = logging.getLogger(__name__)

# Device fields kept in the offline cache
_CACHED_STATIC_PROPERTIES = (
    "device_capabilities", "af_vertical_num_dir", "af_horizontal_num_dir",
)
_CACHED_DEVICE_FIELDS = (
    "dsn", "oem_model", "product_name", "friendly_name", "sw_version",
    "lan_ip", "lan_enabled", "mac", "connection_status",
)


def cloud_issue_id(entry_id: str) -> str:
    return f"cloud_unreachable_{entry_id}"


def device_issue_id(dsn: str) -> str:
    return f"device_offline_{dsn}"


def port_issue_id(entry_id: str) -> str:
    return f"port_in_use_{entry_id}"


def supports_local(device: dict) -> bool:
    """FGLair units with a LAN module the cloud knows an address for."""
    return (
        device_type(device.get("oem_model")) in ("fgl", "fglb")
        and bool(device.get("lan_ip"))
        and device.get("lan_enabled", True) is not False
    )


class FglAirCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Keep one property dict per unit, from the LAN when possible, else the cloud."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: FglAirApi,
        devices: list[dict],
        entry_id: str = "",
        lan: LanManager | None = None,
        cache: dict | None = None,
        modes: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.hass = hass
        self.api = api
        self.entry_id = entry_id
        self.lan = lan
        if lan is not None:
            lan.on_update = self._handle_local_update
        # Connection mode per unit (MODE_CLOUD when not set)
        self.modes: dict[str, str] = dict(modes or {})
        # Keyed by DSN for fast lookup; refreshed on every poll
        self.devices: dict[str, dict] = {
            d["device"]["dsn"]: d["device"] for d in devices
        }
        self.cache: dict = cache or {}
        self._cloud_failures = 0
        self._cloud_issue_key: str | None = None
        self._offline_issues: set[str] = set()
        # Cloud snapshot per locally-connected unit: fills in what the LAN
        # session has not (yet) sent, and gives us the property types.
        self._cloud_baseline: dict[str, dict[str, Any]] = {}
        # When each unit's LAN key was last re-fetched (monotonic)
        self._key_checked: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Repairs (Settings → System → Repairs)
    # ------------------------------------------------------------------

    def unit_fact(self, dsn: str, name: str) -> Any:
        """A property that describes the unit (capabilities, airflow positions).

        Current value if known, else the cached one, so entities can be set up
        while the cloud is down and the local session has not reported yet.
        """
        value = ((self.data or {}).get(dsn) or {}).get(name)
        if value is None:
            value = self.cache.get("static", {}).get(dsn, {}).get(name)
        return value

    def unit_name(self, dsn: str) -> str:
        """Name as the FGLair app shows it (the unit's device_name), with fallbacks."""
        dev = self.devices.get(dsn, {})
        return (
            ((self.data or {}).get(dsn) or {}).get("device_name")
            or self.cache.get("names", {}).get(dsn)
            or dev.get("friendly_name")
            or dev.get("product_name")
            or dsn
        )

    _device_name = unit_name

    def _set_device_offline_issue(self, dsn: str, offline: bool) -> None:
        issue_id = device_issue_id(dsn)
        if offline and dsn not in self._offline_issues:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="device_offline",
                translation_placeholders={"name": self._device_name(dsn), "dsn": dsn},
            )
            self._offline_issues.add(dsn)
        elif not offline and dsn in self._offline_issues:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self._offline_issues.discard(dsn)

    def _cloud_failed(self, exc: BaseException, all_local: bool) -> None:
        self._cloud_failures += 1
        if self._cloud_failures < CLOUD_FAILURE_THRESHOLD:
            return
        key = "cloud_unreachable_local" if all_local else "cloud_unreachable"
        if key == self._cloud_issue_key:
            return
        if self._cloud_failures == CLOUD_FAILURE_THRESHOLD:
            _LOGGER.warning("FGLair cloud unreachable: %s", exc)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            cloud_issue_id(self.entry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING if all_local else ir.IssueSeverity.ERROR,
            translation_key=key,
            translation_placeholders={"error": str(exc) or type(exc).__name__},
        )
        self._cloud_issue_key = key

    def _cloud_ok(self) -> None:
        if self._cloud_failures >= CLOUD_FAILURE_THRESHOLD:
            _LOGGER.info("FGLair cloud connection restored")
            ir.async_delete_issue(self.hass, DOMAIN, cloud_issue_id(self.entry_id))
        self._cloud_failures = 0
        self._cloud_issue_key = None

    def clear_issues(self) -> None:
        """Remove every Repairs issue this coordinator raised (on unload)."""
        ir.async_delete_issue(self.hass, DOMAIN, cloud_issue_id(self.entry_id))
        for dsn in list(self._offline_issues):
            ir.async_delete_issue(self.hass, DOMAIN, device_issue_id(dsn))
        self._offline_issues.clear()

    # ------------------------------------------------------------------
    # Local (LAN) path
    # ------------------------------------------------------------------

    def unit_mode(self, dsn: str) -> str:
        mode = self.modes.get(dsn, MODE_CLOUD)
        return mode if mode in UNIT_MODES else MODE_CLOUD

    def supports_local(self, dsn: str) -> bool:
        return self.lan is not None and supports_local(self.devices.get(dsn, {}))

    def is_local(self, dsn: str) -> bool:
        """Whether the unit is served over its local session right now."""
        return (
            self.lan is not None
            and self.unit_mode(dsn) == MODE_LOCAL
            and self.lan.is_alive(dsn)
        )

    def _local_props(self, dsn: str) -> dict[str, Any] | None:
        if not self.is_local(dsn):
            return None
        device = self.lan.devices[dsn]
        # Start from what we last knew (e.g. cloud-only properties), overlay the unit's values
        props = dict(self._cloud_baseline.get(dsn, {}))
        previous = (self.data or {}).get(dsn, {})
        props.update({k: v for k, v in previous.items() if not k.startswith("__")})
        props.update(device.properties)
        for name, ts in device.received_at.items():
            props[f"__ts_{name}"] = ts
        props["__online"] = True
        props["__source"] = "local"
        return props

    @callback
    def _handle_local_update(self, dsn: str) -> None:
        """A unit pushed a value, or its local session came up or went down."""
        if self.data is None:
            return
        props = self._local_props(dsn)
        if props is None:
            # Lost the local session: the cloud stands in from the next refresh
            self.hass.async_create_task(self.async_request_refresh())
            return
        self.async_set_updated_data({**self.data, dsn: props})

    def _confirm_local_write(self, dsn: str, name: str, value: Any, queued: float) -> None:
        """Send a local write through the cloud if the unit never confirmed it."""
        device = self.lan.devices.get(dsn) if self.lan is not None else None
        if device is None or device.unconfirmed.get(name) != (value, queued):
            return  # confirmed, replaced by a newer write, or local mode was switched off
        del device.unconfirmed[name]
        _LOGGER.warning(
            "%s did not confirm %s=%s locally within %s s; sending it through the cloud",
            self.unit_name(dsn), name, value, LAN_COMMAND_TIMEOUT,
        )

        async def _send() -> None:
            try:
                await self.api.set_property_with_retry(dsn, name, value)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning(
                    "Could not send %s=%s to %s through the cloud: %s",
                    name, value, self.unit_name(dsn), exc,
                )
            await self.async_request_refresh()

        self.hass.async_create_task(_send())

    async def async_set_property(self, dsn: str, name: str, value: Any) -> None:
        """Write a property: locally if a session is up, otherwise through the cloud."""
        if self.is_local(dsn):
            device = self.lan.devices[dsn]
            device.queue_set(name, value)
            _, queued = device.unconfirmed[name]
            asyncio.get_running_loop().call_later(
                LAN_COMMAND_TIMEOUT, self._confirm_local_write, dsn, name, value, queued
            )
            self._handle_local_update(dsn)
            return
        await self.api.set_property_with_retry(dsn, name, value)

    # ------------------------------------------------------------------
    # Switching between cloud and local
    # ------------------------------------------------------------------

    async def _lan_keys(self, dsn: str, refresh: bool = False) -> dict | None:
        """The unit's LAN key: cached, or fetched from the cloud."""
        keys = self.cache.get("lan", {}).get(dsn)
        if keys is None or refresh:
            try:
                keys = await self.api.get_lan_config_with_retry(dsn)
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise ConfigEntryAuthFailed(
                        f"FGLair rejected the credentials: {exc}"
                    ) from exc
                _LOGGER.debug("Could not fetch the LAN key for %s: %s", dsn, exc)
                return keys
            self.cache = {**self.cache, "lan": {**self.cache.get("lan", {}), dsn: {
                "lanip_key": keys["lanip_key"], "lanip_key_id": keys["lanip_key_id"],
            }}}
            self._save_cache()
        return keys

    async def _ensure_server(self) -> bool:
        """Start the LAN server; False (and a Repairs issue) if the port is taken."""
        if self.lan.started:
            return True
        try:
            await self.lan.async_start()
        except OSError as exc:
            _LOGGER.warning(
                "Local control unavailable: cannot listen on port %s: %s", self.lan.port, exc
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                port_issue_id(self.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="port_in_use",
                translation_placeholders={"port": str(self.lan.port), "error": str(exc)},
            )
            return False
        ir.async_delete_issue(self.hass, DOMAIN, port_issue_id(self.entry_id))
        return True

    async def async_start_local(self, dsn: str, refresh_key: bool = False) -> bool:
        """Start (or restart) the local session of a unit in local mode."""
        if not self.supports_local(dsn):
            return False
        keys = await self._lan_keys(dsn, refresh_key)
        if not keys:
            return False
        if not await self._ensure_server():
            return False
        await self.lan.async_add_unit(
            dsn,
            self.devices[dsn]["lan_ip"],
            keys["lanip_key"],
            keys["lanip_key_id"],
            {**self.cache.get("types", {}).get(dsn, {}), **self.api.property_types.get(dsn, {})},
        )
        return True

    async def async_set_unit_mode(self, dsn: str, mode: str) -> None:
        """Switch a unit between cloud and local, and remember the choice."""
        if mode not in UNIT_MODES:
            raise HomeAssistantError(f"Unknown connection mode: {mode}")
        if mode == MODE_LOCAL and not self.supports_local(dsn):
            raise HomeAssistantError(f"{self.unit_name(dsn)} cannot be controlled locally")
        if mode == self.unit_mode(dsn):
            return
        if mode == MODE_LOCAL:
            if not await self.async_start_local(dsn):
                raise HomeAssistantError(
                    f"Could not start local control of {self.unit_name(dsn)}; "
                    "check the log for details"
                )
        elif self.lan is not None:
            await self.lan.async_remove_unit(dsn)
        self.modes[dsn] = mode
        _LOGGER.info("%s now uses %s control", self.unit_name(dsn), mode)
        self._save_modes()
        # Show the new mode now; the refresh below may be debounced
        self.async_update_listeners()
        await self.async_request_refresh()

    def _save_modes(self) -> None:
        entry = self.hass.config_entries.async_get_entry(self.entry_id) if self.entry_id else None
        if entry is None:
            return
        options = {**entry.options, CONF_UNIT_MODES: dict(self.modes)}
        # Applied already: tell the update listener not to reload the entry
        data = self.hass.data.get(DOMAIN, {}).get(self.entry_id)
        if isinstance(data, dict):
            data["options"] = options
        self.hass.config_entries.async_update_entry(entry, options=options)

    # ------------------------------------------------------------------
    # Offline cache (stored in the config entry)
    # ------------------------------------------------------------------

    def _update_cache_from_cloud(self, result: dict[str, dict[str, Any]]) -> None:
        names = dict(self.cache.get("names", {}))
        static = {dsn: dict(v) for dsn, v in self.cache.get("static", {}).items()}
        for dsn, props in result.items():
            if props.get("device_name"):
                names[dsn] = props["device_name"]
            for name in _CACHED_STATIC_PROPERTIES:
                if props.get(name) is not None:
                    static.setdefault(dsn, {})[name] = props[name]
        cache = {
            "names": names,
            "static": static,
            "devices": [
                {k: d.get(k) for k in _CACHED_DEVICE_FIELDS} for d in self.devices.values()
            ],
            "lan": dict(self.cache.get("lan", {})),
            "types": {
                dsn: dict(types)
                for dsn, types in {**self.cache.get("types", {}), **self.api.property_types}.items()
            },
        }
        if self.lan is not None:
            for dsn, device in self.lan.devices.items():
                cache["lan"][dsn] = {
                    "lanip_key": device.lanip_key, "lanip_key_id": device.lanip_key_id,
                }
        if cache != self.cache:
            self.cache = cache
            self._save_cache()

    def _save_cache(self) -> None:
        entry = self.hass.config_entries.async_get_entry(self.entry_id) if self.entry_id else None
        if entry is not None:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, DATA_CACHE: self.cache}
            )

    async def _refresh_lan_endpoints(self) -> None:
        """Follow IP changes from the cloud; re-fetch the key of a unit long without a session.

        A unit re-paired in the FGLair app gets a new LAN key and then refuses
        the old one, which looks like a session that never comes up.
        """
        for dsn, device in list(self.lan.devices.items()):
            ip = self.devices.get(dsn, {}).get("lan_ip")
            if ip and ip != device.ip:
                _LOGGER.info("%s moved to %s; restarting its local session", dsn, ip)
                await self.async_start_local(dsn)
            elif (
                device.down_for > LAN_KEY_RECHECK
                and time.monotonic() - self._key_checked.get(dsn, 0.0) > LAN_KEY_RECHECK
            ):
                self._key_checked[dsn] = time.monotonic()
                keys = await self._lan_keys(dsn, refresh=True)
                if keys and (keys["lanip_key"], keys["lanip_key_id"]) != (
                    device.lanip_key, device.lanip_key_id,
                ):
                    _LOGGER.info("%s has a new LAN key; restarting its local session", dsn)
                    await self.async_start_local(dsn)

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        last_exc: BaseException | None = None
        cloud_reached = False
        local_served: set[str] = set()

        # Refresh connection_status (and LAN IPs) for all devices
        try:
            fresh = await self.api.get_devices_with_retry()
            cloud_reached = True
            for d in fresh:
                dev = d["device"]
                dsn = dev["dsn"]
                if dsn in self.devices:
                    self.devices[dsn] = dev
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise ConfigEntryAuthFailed(f"FGLair rejected the credentials: {exc}") from exc
            _LOGGER.debug("Could not refresh device list: %s", exc)
            last_exc = exc

        if cloud_reached and self.lan is not None:
            await self._refresh_lan_endpoints()

        for dsn in self.devices:
            if self.is_local(dsn) and cloud_reached and dsn not in self._cloud_baseline:
                try:
                    baseline = await self.api.get_properties_with_retry(dsn)
                    self._cloud_baseline[dsn] = {
                        k: v for k, v in baseline.items() if not k.startswith("__")
                    }
                except Exception as exc:  # noqa: BLE001
                    if is_auth_error(exc):
                        raise ConfigEntryAuthFailed(
                            f"FGLair rejected the credentials: {exc}"
                        ) from exc
                    _LOGGER.debug("Could not read cloud baseline for %s: %s", dsn, exc)

            if self.is_local(dsn):
                result[dsn] = self._local_props(dsn)
                local_served.add(dsn)
                self.lan.devices[dsn].poll()
                if cloud_reached:
                    self._set_device_offline_issue(dsn, False)
                continue

            # Without a fresh device list the cached status may be stale, so
            # only trust it (and touch Repairs) when the cloud answered.
            connection_status = self.devices[dsn].get("connection_status", "Online")
            if cloud_reached:
                self._set_device_offline_issue(dsn, connection_status != "Online")
            if connection_status != "Online":
                _LOGGER.debug("Device %s is offline (status: %s)", dsn, connection_status)
                result[dsn] = {"__online": False}
                continue

            try:
                props = await self.api.get_properties_with_retry(dsn)
                cloud_reached = True
                props["__online"] = True
                props["__source"] = "cloud"
                result[dsn] = props
                if self.lan is not None and dsn in self.lan.devices and self.unit_mode(dsn) == MODE_LOCAL:
                    # Standing in for a local session that is down: keep the
                    # values its last session sent (the cloud lacks some, like
                    # the outdoor temperature) but don't refresh through the
                    # cloud, or the unit ignores local commands for minutes.
                    local = self.lan.devices[dsn]
                    for name, value in local.properties.items():
                        props.setdefault(name, value)
                    continue

                # FGL devices: trigger a fresh sensor read from the AC unit by
                # writing get_prop=1. The AC responds by pushing a new
                # display_temperature to the cloud; the next poll picks it up.
                # Template B units have no room temperature in the app, so skip them.
                model = self.devices[dsn].get("oem_model")
                if "get_prop" in props and device_type(model) == "fgl":
                    try:
                        await self.api.set_device_property(dsn, "get_prop", 1)
                    except Exception:  # noqa: BLE001
                        pass  # Non-critical; next poll reads whatever the cloud has

            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise ConfigEntryAuthFailed(
                        f"FGLair rejected the credentials: {exc}"
                    ) from exc
                _LOGGER.debug("Failed to update %s from the cloud: %s", dsn, exc)
                last_exc = exc
                # Keep the last known state if we have one
                if self.data and dsn in self.data:
                    result[dsn] = self.data[dsn]

        if cloud_reached:
            self._cloud_ok()
            self._update_cache_from_cloud(result)
            return result

        # Nothing answered from the cloud.
        if last_exc is None:  # only possible with no devices at all
            return result
        all_local = bool(local_served) and local_served == set(self.devices)
        self._cloud_failed(last_exc, all_local)

        if self.lan is None or not self.lan.devices:
            # Cloud-only setup: entities become unavailable instead of showing stale state
            if not self.data or self._cloud_failures >= CLOUD_FAILURE_THRESHOLD:
                raise UpdateFailed(f"FGLair cloud unreachable: {last_exc}") from last_exc
            return result  # short blip: keep the last known state

        # Local mode available: never fail the whole update; units without a
        # local session become unavailable (they may connect locally any moment).
        for dsn in self.devices:
            if dsn in local_served:
                continue
            if dsn not in result or self._cloud_failures >= CLOUD_FAILURE_THRESHOLD:
                result[dsn] = {"__online": False}
        return result
