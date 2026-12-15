"""Binary sensors for FGLair units: unit error and filter-cleaning sign."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import FglAirCoordinator
from .entity import FglAirEntity
from .models import device_type
from .sensor import unit_has_property

# Template F units (AP-WF*) report the filter sign as field 17 of "monitor1"
_MONITOR1_FILTER_INDEX = 17


def _int(raw: Any) -> int | None:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def has_error(raw: Any) -> bool | None:
    code = _int(raw)
    return None if code is None else code > 0


def filter_sign_flag(raw: Any) -> bool | None:
    value = _int(raw)
    return None if value is None else value == 1


def filter_sign_monitor1(raw: Any) -> bool | None:
    """FGLair device.js isDisplayFilterSign for template F."""
    if not isinstance(raw, str):
        return None
    fields = raw.split(",")
    if len(fields) <= _MONITOR1_FILTER_INDEX:
        return None
    return _int(fields[_MONITOR1_FILTER_INDEX]) == 1


@dataclass(frozen=True, kw_only=True)
class FglBinarySensorDescription(BinarySensorEntityDescription):
    prop: str
    value_fn: Callable[[Any], bool | None]


ERROR = FglBinarySensorDescription(
    key="error",
    translation_key="error",
    prop="error_code",
    value_fn=has_error,
    device_class=BinarySensorDeviceClass.PROBLEM,
    entity_category=EntityCategory.DIAGNOSTIC,
)
# Template A/B units: filter_sign_reset_display; template F: monitor1 field 17
FILTER_FLAG = FglBinarySensorDescription(
    key="filter",
    translation_key="filter",
    prop="filter_sign_reset_display",
    value_fn=filter_sign_flag,
    device_class=BinarySensorDeviceClass.PROBLEM,
)
FILTER_MONITOR1 = FglBinarySensorDescription(
    key="filter",
    translation_key="filter",
    prop="monitor1",
    value_fn=filter_sign_monitor1,
    device_class=BinarySensorDeviceClass.PROBLEM,
)


def _descriptions_for(model: str | None) -> list[FglBinarySensorDescription]:
    if device_type(model) not in ("fgl", "fglb"):
        return []
    is_template_f = (model or "").replace("-dev", "").startswith("AP-WF")
    return [ERROR, FILTER_MONITOR1 if is_template_f else FILTER_FLAG]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: FglAirCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        FglAirBinarySensor(coordinator, dsn, info, description)
        for dsn, info in coordinator.devices.items()
        for description in _descriptions_for(info.get("oem_model"))
        if unit_has_property(coordinator, dsn, description.prop)
    )


class FglAirBinarySensor(FglAirEntity, BinarySensorEntity):
    entity_description: FglBinarySensorDescription

    def __init__(
        self,
        coordinator: FglAirCoordinator,
        dsn: str,
        device_info: dict,
        description: FglBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator, dsn, device_info)
        self.entity_description = description
        self._attr_unique_id = f"{dsn}_{description.key}"

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self._get(self.entity_description.prop))
