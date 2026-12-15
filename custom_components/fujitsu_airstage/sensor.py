"""Sensors for FGLair units: room and outdoor temperature, error code."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import FglAirCoordinator
from .entity import FglAirEntity
from .error_codes import ERROR_CODES
from .models import device_type, display_to_celsius


def error_code_text(raw: Any) -> str | None:
    """error_code → the code shown on the indoor unit ("none" when there is no error)."""
    try:
        code = int(raw)
    except (TypeError, ValueError):
        return None
    if code <= 0:
        return "none"
    return ERROR_CODES.get(code, str(code))


@dataclass(frozen=True, kw_only=True)
class FglSensorDescription(SensorEntityDescription):
    prop: str
    value_fn: Callable[[Any], Any]
    types: tuple[str, ...] = ("fgl", "fglb")
    # Only create the sensor if the unit reports a usable value: many units
    # have the property but report a placeholder (outdoor_temperature 65535)
    needs_value: bool = False


SENSORS: tuple[FglSensorDescription, ...] = (
    FglSensorDescription(
        key="room_temperature",
        translation_key="room_temperature",
        prop="display_temperature",
        value_fn=display_to_celsius,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        types=("fgl",),  # B-series units don't report a usable room temperature
    ),
    FglSensorDescription(
        key="outdoor_temperature",
        translation_key="outdoor_temperature",
        prop="outdoor_temperature",
        value_fn=display_to_celsius,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        needs_value=True,
    ),
    FglSensorDescription(
        key="error_code",
        translation_key="error_code",
        prop="error_code",
        value_fn=error_code_text,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


def unit_has_property(coordinator: FglAirCoordinator, dsn: str, prop: str) -> bool:
    """True if the unit has reported this property."""
    return prop in (coordinator.data or {}).get(dsn, {})


def _wanted(coordinator: FglAirCoordinator, dsn: str, description: FglSensorDescription) -> bool:
    if not unit_has_property(coordinator, dsn, description.prop):
        return False
    if description.needs_value:
        raw = coordinator.data[dsn][description.prop]
        return description.value_fn(raw) is not None
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: FglAirCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        FglAirSensor(coordinator, dsn, info, description)
        for dsn, info in coordinator.devices.items()
        for description in SENSORS
        if device_type(info.get("oem_model")) in description.types
        and _wanted(coordinator, dsn, description)
    )


class FglAirSensor(FglAirEntity, SensorEntity):
    entity_description: FglSensorDescription

    def __init__(
        self,
        coordinator: FglAirCoordinator,
        dsn: str,
        device_info: dict,
        description: FglSensorDescription,
    ) -> None:
        super().__init__(coordinator, dsn, device_info)
        self.entity_description = description
        self._attr_unique_id = f"{dsn}_{description.key}"

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self._get(self.entity_description.prop))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        prop = self.entity_description.prop
        attrs: dict[str, Any] = {}
        if self.entity_description.key == "error_code" and self._get(prop) is not None:
            attrs["raw_code"] = self._get(prop)
        if ts := self._get(f"__ts_{prop}"):
            attrs["last_reported"] = ts
        return attrs or None
