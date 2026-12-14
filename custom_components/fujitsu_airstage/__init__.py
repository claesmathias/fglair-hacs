"""FGLair / Hisense AC integration for Home Assistant."""
from __future__ import annotations

import logging

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import FglAirApi, is_auth_error
from .const import (
    CONF_APP,
    CONF_LOCAL_ENABLED,
    CONF_LOCAL_IP,
    CONF_LOCAL_PORT,
    CONF_PASSWORD,
    CONF_USERNAME,
    DATA_CACHE,
    DEFAULT_LOCAL_PORT,
    DOMAIN,
    LAN_REFRESH_PROPERTIES,
    LAN_STATIC_PROPERTIES,
)
from .coordinator import FglAirCoordinator
from .lan import LanManager
from .models import device_type

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["climate", "sensor", "binary_sensor", "switch", "select"]


def port_issue_id(entry_id: str) -> str:
    return f"port_in_use_{entry_id}"


async def _async_start_lan(
    hass: HomeAssistant,
    entry: ConfigEntry,
    api: FglAirApi,
    devices: list[dict],
    cache: dict,
    cloud_ok: bool,
) -> LanManager | None:
    """Start local control for FGLair units we have (or can fetch) LAN keys for."""
    options = entry.options
    if not options.get(CONF_LOCAL_ENABLED, True):
        return None

    lan_cache: dict = dict(cache.get("lan", {}))
    candidates = [
        d["device"] for d in devices
        if device_type(d["device"].get("oem_model")) in ("fgl", "fglb")
        and d["device"].get("lan_ip")
        and d["device"].get("lan_enabled", True)
    ]
    if cloud_ok:
        for dev in candidates:
            try:
                lan_cache[dev["dsn"]] = await api.get_lan_config_with_retry(dev["dsn"])
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("No LAN key for %s: %s", dev["dsn"], exc)
    candidates = [d for d in candidates if d["dsn"] in lan_cache]
    if not candidates:
        return None

    port = options.get(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT)
    lan = LanManager(
        hass,
        async_get_clientsession(hass),
        port,
        options.get(CONF_LOCAL_IP) or None,
        initial_reads=LAN_REFRESH_PROPERTIES + LAN_STATIC_PROPERTIES,
    )
    for dev in candidates:
        keys = lan_cache[dev["dsn"]]
        lan.add_device(
            dev["dsn"],
            dev["lan_ip"],
            keys["lanip_key"],
            keys["lanip_key_id"],
            cache.get("types", {}).get(dev["dsn"]),
        )
    try:
        await lan.async_start()
    except OSError as exc:
        _LOGGER.warning("Local control disabled: cannot listen on port %s: %s", port, exc)
        ir.async_create_issue(
            hass,
            DOMAIN,
            port_issue_id(entry.entry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="port_in_use",
            translation_placeholders={"port": str(port), "error": str(exc)},
        )
        return None
    ir.async_delete_issue(hass, DOMAIN, port_issue_id(entry.entry_id))
    return lan


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_get_clientsession(hass)
    api = FglAirApi(
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data[CONF_APP],
        session,
    )
    cache: dict = entry.data.get(DATA_CACHE) or {}
    local_possible = entry.options.get(CONF_LOCAL_ENABLED, True) and bool(cache.get("lan"))

    cloud_ok = True
    try:
        await api.authenticate()
        devices = await api.get_devices()
    except (aiohttp.ClientError, TimeoutError) as exc:
        if is_auth_error(exc):
            # Starts the re-authentication flow (shown under Settings)
            raise ConfigEntryAuthFailed(f"FGLair rejected the credentials: {exc}") from exc
        if not (local_possible and cache.get("devices")):
            raise ConfigEntryNotReady(f"Cannot connect to FGLair API: {exc}") from exc
        _LOGGER.warning("FGLair cloud unreachable (%s); starting in local mode", exc)
        cloud_ok = False
        devices = [{"device": dict(d)} for d in cache["devices"]]

    lan = await _async_start_lan(hass, entry, api, devices, cache, cloud_ok)
    coordinator = FglAirCoordinator(hass, api, devices, entry.entry_id, lan, cache)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        if lan is not None:
            await lan.async_stop()
        raise

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "api": api,
        "lan": lan,
        "options": dict(entry.options),
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    # Fires for every entry update, including our own cache writes; only
    # reload when the user changed the options.
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if data is not None and data["options"] != dict(entry.options):
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id)
        data["coordinator"].clear_issues()
        if data["lan"] is not None:
            await data["lan"].async_stop()
        ir.async_delete_issue(hass, DOMAIN, port_issue_id(entry.entry_id))
    return unload_ok
