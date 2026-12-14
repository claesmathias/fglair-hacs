"""Switches for FGLair unit functions: economy, powerful, outdoor low noise, ...

Each one is a 0/1 property. A switch is only created when the unit reports the
property and its device_capabilities bit is set, as the FGLair app decides.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DOMAIN,
    FGL_CAP_COIL_DRY,
    FGL_CAP_ECONOMY,
    FGL_CAP_ENERGY_SAVING_FAN,
    FGL_CAP_OUTDOOR_LOW_NOISE,
    FGL_CAP_POWERFUL,
)
from .coordinator import FglAirCoordinator
from .entity import FglAirEntity
from .models import device_type, has_capability
from .sensor import unit_has_property


def _flag(props: dict, name: str) -> bool:
    try:
        return int(props.get(name)) == 1
    except (TypeError, ValueError):
        return False


def _is_off(props: dict) -> bool:
    try:
        return int(props.get("operation_mode")) in (0, 1)
    except (TypeError, ValueError):
        return False


# Why the app greys a function out (operation_setting/*.vue); None = allowed
def _powerful_blocked(props: dict) -> str | None:
    if _is_off(props):
        return "the unit is off"
    if _flag(props, "min_heat"):
        return "Minimum Heat is on"
    if _flag(props, "coil_dry_mode"):
        return "coil dry is running"
    return None


def _economy_blocked(props: dict) -> str | None:
    if _flag(props, "min_heat"):
        return "Minimum Heat is on"
    if _flag(props, "coil_dry_mode"):
        return "coil dry is running"
    return None


def _fan_blocked(props: dict) -> str | None:
    if _flag(props, "min_heat"):
        return "Minimum Heat is on"
    return None


@dataclass(frozen=True, kw_only=True)
class FglSwitchDescription(SwitchEntityDescription):
    prop: str
    capability: int
    blocked_fn: Callable[[dict], str | None] = lambda props: None


SWITCHES: tuple[FglSwitchDescription, ...] = (
    FglSwitchDescription(
        key="economy_mode",
        translation_key="economy_mode",
        prop="economy_mode",
        capability=FGL_CAP_ECONOMY,
        blocked_fn=_economy_blocked,
        icon="mdi:leaf",
    ),
    FglSwitchDescription(
        key="powerful_mode",
        translation_key="powerful_mode",
        prop="powerful_mode",
        capability=FGL_CAP_POWERFUL,
        blocked_fn=_powerful_blocked,
        icon="mdi:rocket-launch",
    ),
    FglSwitchDescription(
        key="outdoor_low_noise",
        translation_key="outdoor_low_noise",
        prop="outdoor_low_noise",
        capability=FGL_CAP_OUTDOOR_LOW_NOISE,
        icon="mdi:volume-low",
    ),
    FglSwitchDescription(
        key="energy_saving_fan",
        translation_key="energy_saving_fan",
        prop="indoor_fan_control",
        capability=FGL_CAP_ENERGY_SAVING_FAN,
        blocked_fn=_fan_blocked,
        icon="mdi:fan-chevron-down",
    ),
    FglSwitchDescription(
        key="coil_dry",
        translation_key="coil_dry",
        prop="coil_dry_mode",
        capability=FGL_CAP_COIL_DRY,
        icon="mdi:water-off",
    ),
)


def switch_supported(
    coordinator: FglAirCoordinator, dsn: str, info: dict, description: FglSwitchDescription
) -> bool:
    return (
        device_type(info.get("oem_model")) in ("fgl", "fglb")
        and unit_has_property(coordinator, dsn, description.prop)
        and has_capability(coordinator.unit_fact(dsn, "device_capabilities"), description.capability)
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: FglAirCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        FglAirSwitch(coordinator, dsn, info, description)
        for dsn, info in coordinator.devices.items()
        for description in SWITCHES
        if switch_supported(coordinator, dsn, info, description)
    )


class FglAirSwitch(FglAirEntity, SwitchEntity):
    entity_description: FglSwitchDescription

    def __init__(
        self,
        coordinator: FglAirCoordinator,
        dsn: str,
        device_info: dict,
        description: FglSwitchDescription,
    ) -> None:
        super().__init__(coordinator, dsn, device_info)
        self.entity_description = description
        self._attr_unique_id = f"{dsn}_{description.key}"

    @property
    def is_on(self) -> bool | None:
        raw: Any = self._get(self.entity_description.prop)
        try:
            return int(raw) == 1
        except (TypeError, ValueError):
            return None

    async def _write(self, on: bool) -> None:
        if not self.available:
            raise HomeAssistantError(f"{self._dsn} is offline — command not sent to the AC unit")
        if on and (reason := self.entity_description.blocked_fn(self._props)):
            raise HomeAssistantError(f"Can't turn this on while {reason}")
        await self.coordinator.async_set_property(
            self._dsn, self.entity_description.prop, 1 if on else 0
        )
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._write(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._write(False)
