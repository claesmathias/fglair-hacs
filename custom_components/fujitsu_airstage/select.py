"""Airflow direction selects for FGLair units, like the app's direction sliders.

Options are the louvre positions, numbered from the top (vertical) or from the
left (horizontal) as the app shows them, plus "swing" when the unit can swing
on that axis. Picking a position stops the swing; the unit does that itself.
Only template A/F units: template B uses different direction properties.
"""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, FGL_CAP_HORIZONTAL_SWING, FGL_CAP_VERTICAL_SWING
from .coordinator import FglAirCoordinator
from .entity import FglAirEntity
from .models import (
    device_type,
    has_capability,
    horizontal_layout,
    horizontal_to_position,
    position_to_horizontal,
    vertical_positions,
)

SWING = "swing"


@dataclass(frozen=True, kw_only=True)
class FglDirectionDescription(SelectEntityDescription):
    horizontal: bool
    direction_prop: str
    swing_prop: str
    num_dir_prop: str
    swing_capability: int


VERTICAL = FglDirectionDescription(
    key="vertical_direction",
    translation_key="vertical_direction",
    horizontal=False,
    direction_prop="af_vertical_direction",
    swing_prop="af_vertical_swing",
    num_dir_prop="af_vertical_num_dir",
    swing_capability=FGL_CAP_VERTICAL_SWING,
    icon="mdi:arrow-up-down",
)
HORIZONTAL = FglDirectionDescription(
    key="horizontal_direction",
    translation_key="horizontal_direction",
    horizontal=True,
    direction_prop="af_horizontal_direction",
    swing_prop="af_horizontal_swing",
    num_dir_prop="af_horizontal_num_dir",
    swing_capability=FGL_CAP_HORIZONTAL_SWING,
    icon="mdi:arrow-left-right",
)


def _layout(description: FglDirectionDescription, num_dir) -> tuple[int, bool]:
    if description.horizontal:
        return horizontal_layout(num_dir)
    return vertical_positions(num_dir), False


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: FglAirCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    entities: list[SelectEntity] = []
    for dsn, info in coordinator.devices.items():
        if device_type(info.get("oem_model")) != "fgl":
            continue
        caps = coordinator.unit_fact(dsn, "device_capabilities")
        for description in (VERTICAL, HORIZONTAL):
            count, from_right = _layout(
                description, coordinator.unit_fact(dsn, description.num_dir_prop)
            )
            if count:
                can_swing = has_capability(caps, description.swing_capability)
                entities.append(
                    FglAirDirection(coordinator, dsn, info, description, count, from_right, can_swing)
                )
    async_add_entities(entities)


class FglAirDirection(FglAirEntity, SelectEntity):
    entity_description: FglDirectionDescription

    def __init__(
        self,
        coordinator: FglAirCoordinator,
        dsn: str,
        device_info: dict,
        description: FglDirectionDescription,
        count: int,
        from_right: bool,
        can_swing: bool,
    ) -> None:
        super().__init__(coordinator, dsn, device_info)
        self.entity_description = description
        self._attr_unique_id = f"{dsn}_{description.key}"
        self._count = count
        self._from_right = from_right
        self._can_swing = can_swing
        self._attr_options = ([SWING] if can_swing else []) + [
            str(n) for n in range(1, count + 1)
        ]

    def _position(self) -> int | None:
        raw = self._get(self.entity_description.direction_prop)
        if self.entity_description.horizontal:
            return horizontal_to_position(raw, self._count, self._from_right)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if 1 <= value <= self._count else None

    @property
    def current_option(self) -> str | None:
        if self._can_swing:
            try:
                if int(self._get(self.entity_description.swing_prop)) == 1:
                    return SWING
            except (TypeError, ValueError):
                pass
        position = self._position()
        return None if position is None else str(position)

    async def async_select_option(self, option: str) -> None:
        if not self.available:
            raise HomeAssistantError(f"{self._dsn} is offline — command not sent to the AC unit")
        description = self.entity_description
        if option == SWING:
            await self.coordinator.async_set_property(self._dsn, description.swing_prop, 1)
        else:
            position = int(option)
            value = (
                position_to_horizontal(position, self._count, self._from_right)
                if description.horizontal
                else position
            )
            await self.coordinator.async_set_property(self._dsn, description.direction_prop, value)
        await self.coordinator.async_request_refresh()

