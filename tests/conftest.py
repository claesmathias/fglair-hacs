"""Stub out homeassistant imports so tests run without a full HA installation."""
import sys
import types
from enum import Enum
from unittest.mock import MagicMock


def _make_module(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


# --- homeassistant.exceptions ---
class HomeAssistantError(Exception):
    pass

class ConfigEntryNotReady(HomeAssistantError):
    pass

class ConfigEntryAuthFailed(HomeAssistantError):
    pass

_make_module(
    "homeassistant.exceptions",
    HomeAssistantError=HomeAssistantError,
    ConfigEntryNotReady=ConfigEntryNotReady,
    ConfigEntryAuthFailed=ConfigEntryAuthFailed,
)

# --- homeassistant.const ---
class UnitOfTemperature:
    CELSIUS = "°C"
    FAHRENHEIT = "°F"

ATTR_TEMPERATURE = "temperature"
_make_module("homeassistant.const", UnitOfTemperature=UnitOfTemperature, ATTR_TEMPERATURE=ATTR_TEMPERATURE)

# --- homeassistant.components.climate ---
class HVACMode(str, Enum):
    OFF = "off"
    AUTO = "auto"
    COOL = "cool"
    HEAT = "heat"
    DRY = "dry"
    FAN_ONLY = "fan_only"

class ClimateEntityFeature(int, Enum):
    TARGET_TEMPERATURE = 1
    FAN_MODE = 2
    SWING_MODE = 4
    TURN_ON = 8
    TURN_OFF = 16
    SWING_HORIZONTAL_MODE = 512

class ClimateEntity:
    pass

_make_module(
    "homeassistant.components.climate",
    ClimateEntity=ClimateEntity,
    ClimateEntityFeature=ClimateEntityFeature,
    HVACMode=HVACMode,
)
_make_module("homeassistant.components", climate=sys.modules["homeassistant.components.climate"])

# --- homeassistant.helpers.update_coordinator ---
class DataUpdateCoordinator:
    def __init__(self, hass, logger, *, name, update_interval):
        self.data = None

    def async_update_listeners(self):
        pass

    def __class_getitem__(cls, item):
        return cls

class CoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator

    @property
    def available(self):
        return self.coordinator.last_update_success

    def __class_getitem__(cls, item):
        return cls

class UpdateFailed(Exception):
    pass

_make_module(
    "homeassistant.helpers.update_coordinator",
    DataUpdateCoordinator=DataUpdateCoordinator,
    CoordinatorEntity=CoordinatorEntity,
    UpdateFailed=UpdateFailed,
)

# --- homeassistant.helpers.entity ---
class DeviceInfo(dict):
    pass

_make_module("homeassistant.helpers.entity", DeviceInfo=DeviceInfo)
_make_module("homeassistant.helpers.entity_platform", AddEntitiesCallback=MagicMock)
# --- homeassistant.helpers.issue_registry (Repairs) ---
class IssueSeverity(str, Enum):
    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"

_make_module(
    "homeassistant.helpers.issue_registry",
    IssueSeverity=IssueSeverity,
    async_create_issue=MagicMock(),
    async_delete_issue=MagicMock(),
)
_make_module(
    "homeassistant.helpers",
    update_coordinator=sys.modules["homeassistant.helpers.update_coordinator"],
    issue_registry=sys.modules["homeassistant.helpers.issue_registry"],
)
_make_module(
    "homeassistant.config_entries",
    ConfigEntry=MagicMock,
    current_entry=MagicMock(),
)
_make_module("homeassistant.core", HomeAssistant=MagicMock, callback=lambda func: func)
_make_module("homeassistant.helpers.aiohttp_client", async_get_clientsession=MagicMock())

# --- sensor / binary_sensor platforms ---
from dataclasses import dataclass as _dataclass


@_dataclass(frozen=True, kw_only=True)
class _EntityDescription:
    key: str
    translation_key: str | None = None
    device_class: object = None
    state_class: object = None
    native_unit_of_measurement: object = None
    entity_category: object = None
    icon: str | None = None


class _Enum(str, Enum):
    pass


_make_module(
    "homeassistant.components.sensor",
    SensorEntity=type("SensorEntity", (), {}),
    SensorEntityDescription=_EntityDescription,
    SensorDeviceClass=Enum("SensorDeviceClass", {"TEMPERATURE": "temperature"}),
    SensorStateClass=Enum("SensorStateClass", {"MEASUREMENT": "measurement"}),
)
_make_module(
    "homeassistant.components.binary_sensor",
    BinarySensorEntity=type("BinarySensorEntity", (), {}),
    BinarySensorEntityDescription=_EntityDescription,
    BinarySensorDeviceClass=Enum("BinarySensorDeviceClass", {"PROBLEM": "problem"}),
)
_make_module(
    "homeassistant.components.switch",
    SwitchEntity=type("SwitchEntity", (), {}),
    SwitchEntityDescription=_EntityDescription,
)
_make_module(
    "homeassistant.components.select",
    SelectEntity=type("SelectEntity", (), {}),
    SelectEntityDescription=_EntityDescription,
)
sys.modules["homeassistant.const"].EntityCategory = Enum("EntityCategory", {"CONFIG": "config", "DIAGNOSTIC": "diagnostic"})

# --- homeassistant (top-level) ---
_make_module("homeassistant")
