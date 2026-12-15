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
    CONF_LOCAL_IP,
    CONF_LOCAL_PORT,
    CONF_PASSWORD,
    CONF_UNIT_MODES,
    CONF_USERNAME,
    DATA_CACHE,
    DEFAULT_LOCAL_PORT,
    DOMAIN,
    LAN_REFRESH_PROPERTIES,
    LAN_STATIC_PROPERTIES,
    MODE_LOCAL,
)
from .coordinator import FglAirCoordinator, port_issue_id, supports_local
from .lan import LanManager

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["climate", "sensor", "binary_sensor", "switch", "select"]


def _unit_modes(entry: ConfigEntry) -> dict[str, str]:
    return dict(entry.options.get(CONF_UNIT_MODES) or {})


def _lan_manager(hass: HomeAssistant, entry: ConfigEntry, devices: list[dict]) -> LanManager | None:
    """A LAN manager when any unit can be controlled locally.

    It binds its port only once a unit is switched to local mode.
    """
    if not any(supports_local(d["device"]) for d in devices):
        return None
    return LanManager(
        hass,
        async_get_clientsession(hass),
        entry.options.get(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT),
        entry.options.get(CONF_LOCAL_IP) or None,
        prime_properties=LAN_REFRESH_PROPERTIES + LAN_STATIC_PROPERTIES,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_get_clientsession(hass)
    api = FglAirApi(
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data[CONF_APP],
        session,
    )
    cache: dict = entry.data.get(DATA_CACHE) or {}
    modes = _unit_modes(entry)
    local_possible = any(
        modes.get(dsn) == MODE_LOCAL for dsn in cache.get("lan", {})
    )

    try:
        await api.authenticate()
        devices = await api.get_devices()
    except (aiohttp.ClientError, TimeoutError) as exc:
        if is_auth_error(exc):
            # Starts the re-authentication flow (shown under Settings)
            raise ConfigEntryAuthFailed(f"FGLair rejected the credentials: {exc}") from exc
        if not (local_possible and cache.get("devices")):
            raise ConfigEntryNotReady(f"Cannot connect to FGLair API: {exc}") from exc
        _LOGGER.warning("FGLair cloud unreachable (%s); starting with local control only", exc)
        devices = [{"device": dict(d)} for d in cache["devices"]]

    lan = _lan_manager(hass, entry, devices)
    coordinator = FglAirCoordinator(hass, api, devices, entry.entry_id, lan, cache, modes)
    try:
        for dsn, mode in modes.items():
            if mode == MODE_LOCAL and dsn in coordinator.devices:
                if not await coordinator.async_start_local(dsn):
                    _LOGGER.warning(
                        "Local control of %s could not start; using the cloud",
                        coordinator.unit_name(dsn),
                    )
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
