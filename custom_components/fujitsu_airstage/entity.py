"""Base entity shared by all FGLair platforms."""
from __future__ import annotations

from typing import Any

from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import FglAirCoordinator
from .models import device_type


class FglAirEntity(CoordinatorEntity[FglAirCoordinator]):
    """An entity belonging to one AC unit."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: FglAirCoordinator, dsn: str, device_info: dict) -> None:
        super().__init__(coordinator)
        self._dsn = dsn
        self._device_info = device_info
        self._dtype = device_type(device_info.get("oem_model", ""))

    @property
    def device_info(self) -> DeviceInfo:
        info = self._device_info
        return DeviceInfo(
            identifiers={(DOMAIN, self._dsn)},
            name=self.coordinator.unit_name(self._dsn),
            manufacturer="Hisense / Fujitsu",
            model=info.get("oem_model"),
            serial_number=self._dsn,
            sw_version=info.get("sw_version"),
        )

    @property
    def _props(self) -> dict:
        if self.coordinator.data and self._dsn in self.coordinator.data:
            return self.coordinator.data[self._dsn]
        return {}

    def _get(self, key: str) -> Any:
        return self._props.get(key)

    @property
    def available(self) -> bool:
        # Unavailable when the coordinator update failed, or the unit is
        # reachable neither locally nor through the cloud.
        return super().available and self._props.get("__online", True)
