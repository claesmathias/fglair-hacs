"""DataUpdateCoordinator for the FGLair integration.

Each unit is read through one of two paths:
- local: an Ayla LAN session is up (see lan.py) — values are pushed by the unit
  and merged in immediately; commands go straight to the unit.
- cloud: the Ayla REST API, polled every DEFAULT_SCAN_INTERVAL seconds.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import FglAirApi, is_auth_error
from .const import (
    CLOUD_FAILURE_THRESHOLD,
    DATA_CACHE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LAN_REFRESH_PROPERTIES,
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
            lan.on_resend = self._resend_via_cloud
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

    def is_local(self, dsn: str) -> bool:
        return self.lan is not None and self.lan.is_alive(dsn)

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
            # Lost the local session: fall back to the cloud on the next refresh
            self.hass.async_create_task(self.async_request_refresh())
            return
        self.async_set_updated_data({**self.data, dsn: props})

    @callback
    def _resend_via_cloud(self, dsn: str, writes: list[tuple[str, Any]]) -> None:
        """Send writes a unit never collected locally through the cloud instead."""

        async def _send() -> None:
            for name, value in writes:
                try:
                    await self.api.set_property_with_retry(dsn, name, value)
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.warning(
                        "Could not send %s=%s to %s through the cloud: %s", name, value, dsn, exc
                    )
            await self.async_request_refresh()

        self.hass.async_create_task(_send())

    def _local_refresh(self, dsn: str) -> None:
        device = self.lan.devices[dsn]
        known = set(self.cache.get("types", {}).get(dsn, {})) | set(device.properties)
        names = [n for n in LAN_REFRESH_PROPERTIES if not known or n in known]
        device.queue_get(names)
        # Ask the unit to re-measure the room temperature (pushed back when done)
        if device_type(self.devices.get(dsn, {}).get("oem_model")) == "fgl":
            device.queue_set("get_prop", 1)

    async def async_set_property(self, dsn: str, name: str, value: Any) -> None:
        """Write a property: locally if a session is up, otherwise through the cloud."""
        if self.is_local(dsn):
            self.lan.devices[dsn].queue_set(name, value)
            self._handle_local_update(dsn)
            return
        await self.api.set_property_with_retry(dsn, name, value)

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
        """Apply IP changes from the cloud and re-fetch keys a unit rejected."""
        for dsn, device in self.lan.devices.items():
            ip = self.devices.get(dsn, {}).get("lan_ip")
            key = key_id = None
            if device.key_mismatch:
                try:
                    cfg = await self.api.get_lan_config_with_retry(dsn)
                    key, key_id = cfg["lanip_key"], cfg["lanip_key_id"]
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug("Could not refresh LAN key for %s: %s", dsn, exc)
            device.update_endpoint(ip, key, key_id)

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
                self._local_refresh(dsn)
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
