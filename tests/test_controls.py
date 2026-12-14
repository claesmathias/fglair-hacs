"""Tests for the unit-function switches, airflow direction selects and horizontal swing."""
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from custom_components.fujitsu_airstage.climate import FglAirClimate  # noqa: E402
from custom_components.fujitsu_airstage.coordinator import FglAirCoordinator  # noqa: E402
from custom_components.fujitsu_airstage.models import (  # noqa: E402
    has_capability,
    horizontal_layout,
    horizontal_to_position,
    position_to_horizontal,
    vertical_positions,
)
from custom_components.fujitsu_airstage.select import (  # noqa: E402
    HORIZONTAL,
    VERTICAL,
    FglAirDirection,
)
from custom_components.fujitsu_airstage.switch import (  # noqa: E402
    SWITCHES,
    FglAirSwitch,
    switch_supported,
)

# device_capabilities of the real units (2026-12-14)
CAPS_WF2E = 229375  # Living Room: horizontal swing, economy, energy-saving fan, powerful, low noise
CAPS_WD1E = 227327  # Master Bedroom: same minus horizontal swing
SW = {d.key: d for d in SWITCHES}


def _coordinator(props: dict, cache: dict | None = None):
    coordinator = MagicMock()
    coordinator.data = {"DSN001": {"__online": True, **props}}
    coordinator.cache = cache or {}
    coordinator.async_set_property = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()
    coordinator.last_update_success = True
    # Real lookup logic: current data, then the offline cache
    coordinator.unit_fact = lambda dsn, name: FglAirCoordinator.unit_fact(coordinator, dsn, name)
    return coordinator


INFO = {"dsn": "DSN001", "oem_model": "AP-WF2E"}


class TestCapabilities:
    def test_real_units(self):
        assert has_capability(CAPS_WF2E, 1 << 11)
        assert not has_capability(CAPS_WD1E, 1 << 11)
        for bit in (12, 14, 16, 17):
            assert has_capability(CAPS_WF2E, 1 << bit) and has_capability(CAPS_WD1E, 1 << bit)
        assert not has_capability(CAPS_WF2E, 1 << 18)  # no coil dry

    def test_unknown(self):
        assert not has_capability(None, 1 << 12)
        assert not has_capability("x", 1 << 12)


class TestAirflowLayout:
    def test_vertical(self):
        assert vertical_positions(4) == 4
        assert vertical_positions(6) == 6
        assert vertical_positions(0) == 0
        assert vertical_positions(16) == 0
        assert vertical_positions(None) == 0

    def test_horizontal_from_left(self):
        # AP-WF2E reports 21: 5 positions, numbered from the left
        assert horizontal_layout(21) == (5, False)
        assert horizontal_to_position(1, 5, False) == 1
        assert position_to_horizontal(5, 5, False) == 5

    def test_horizontal_from_right(self):
        assert horizontal_layout(5) == (5, True)
        assert horizontal_to_position(1, 5, True) == 5
        assert position_to_horizontal(5, 5, True) == 1

    def test_horizontal_none(self):
        assert horizontal_layout(0) == (0, False)   # AP-WD1E
        assert horizontal_layout(16) == (0, False)
        assert horizontal_to_position(9, 5, False) is None


class TestSwitchSupport:
    def test_created_from_capabilities(self):
        c = _coordinator({"device_capabilities": CAPS_WD1E, "economy_mode": 0, "coil_dry_mode": 0})
        assert switch_supported(c, "DSN001", INFO, SW["economy_mode"])
        assert not switch_supported(c, "DSN001", INFO, SW["coil_dry"])        # capability missing
        assert not switch_supported(c, "DSN001", INFO, SW["powerful_mode"])   # property missing

    def test_cached_capabilities_when_no_data_yet(self):
        # Cloud down at startup: nothing reported yet, everything from the cache
        c = _coordinator({}, cache={
            "types": {"DSN001": {"economy_mode": "integer"}},
            "static": {"DSN001": {"device_capabilities": CAPS_WF2E}},
        })
        c.data = None
        assert switch_supported(c, "DSN001", INFO, SW["economy_mode"])

    def test_not_for_hisense(self):
        c = _coordinator({"device_capabilities": CAPS_WF2E, "economy_mode": 0})
        assert not switch_supported(c, "DSN001", {"oem_model": "AP-GENERIC"}, SW["economy_mode"])


class TestSwitch:
    @pytest.mark.asyncio
    async def test_turn_on_writes_property(self):
        c = _coordinator({"operation_mode": 3, "economy_mode": 0})
        s = FglAirSwitch(c, "DSN001", INFO, SW["economy_mode"])
        assert s.is_on is False
        await s.async_turn_on()
        c.async_set_property.assert_awaited_once_with("DSN001", "economy_mode", 1)

    @pytest.mark.asyncio
    async def test_energy_saving_fan_uses_indoor_fan_control(self):
        c = _coordinator({"indoor_fan_control": 1})
        s = FglAirSwitch(c, "DSN001", INFO, SW["energy_saving_fan"])
        assert s.is_on is True
        await s.async_turn_off()
        c.async_set_property.assert_awaited_once_with("DSN001", "indoor_fan_control", 0)

    @pytest.mark.asyncio
    async def test_powerful_blocked_while_off(self):
        c = _coordinator({"operation_mode": 0, "powerful_mode": 0})
        s = FglAirSwitch(c, "DSN001", INFO, SW["powerful_mode"])
        with pytest.raises(HomeAssistantError, match="off"):
            await s.async_turn_on()
        c.async_set_property.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_economy_blocked_in_minimum_heat_but_can_turn_off(self):
        c = _coordinator({"operation_mode": 6, "min_heat": 1, "economy_mode": 1})
        s = FglAirSwitch(c, "DSN001", INFO, SW["economy_mode"])
        with pytest.raises(HomeAssistantError, match="Minimum Heat"):
            await s.async_turn_on()
        await s.async_turn_off()
        c.async_set_property.assert_awaited_once_with("DSN001", "economy_mode", 0)

    @pytest.mark.asyncio
    async def test_offline(self):
        c = _coordinator({"economy_mode": 0})
        c.data["DSN001"]["__online"] = False
        s = FglAirSwitch(c, "DSN001", INFO, SW["economy_mode"])
        with pytest.raises(HomeAssistantError):
            await s.async_turn_on()


def _direction(description, props, count, from_right=False, can_swing=True):
    c = _coordinator(props)
    return c, FglAirDirection(c, "DSN001", INFO, description, count, from_right, can_swing)


class TestDirectionSelect:
    def test_vertical_options_and_state(self):
        _, s = _direction(VERTICAL, {"af_vertical_direction": 1, "af_vertical_swing": 0}, 4)
        assert s._attr_options == ["swing", "1", "2", "3", "4"]
        assert s.current_option == "1"

    def test_swinging_shows_swing(self):
        _, s = _direction(VERTICAL, {"af_vertical_direction": 2, "af_vertical_swing": 1}, 4)
        assert s.current_option == "swing"

    def test_no_swing_option_without_capability(self):
        _, s = _direction(HORIZONTAL, {"af_horizontal_direction": 3}, 5, can_swing=False)
        assert s._attr_options == ["1", "2", "3", "4", "5"]
        assert s.current_option == "3"

    def test_out_of_range_is_unknown(self):
        _, s = _direction(VERTICAL, {"af_vertical_direction": 65535, "af_vertical_swing": 0}, 4)
        assert s.current_option is None

    @pytest.mark.asyncio
    async def test_select_position(self):
        c, s = _direction(VERTICAL, {"af_vertical_swing": 1}, 6)
        await s.async_select_option("3")
        c.async_set_property.assert_awaited_once_with("DSN001", "af_vertical_direction", 3)

    @pytest.mark.asyncio
    async def test_select_swing(self):
        c, s = _direction(HORIZONTAL, {"af_horizontal_swing": 0}, 5)
        await s.async_select_option("swing")
        c.async_set_property.assert_awaited_once_with("DSN001", "af_horizontal_swing", 1)

    @pytest.mark.asyncio
    async def test_horizontal_numbered_from_right_is_mirrored(self):
        c, s = _direction(HORIZONTAL, {"af_horizontal_direction": 1, "af_horizontal_swing": 0}, 5, True)
        assert s.current_option == "5"
        await s.async_select_option("2")
        c.async_set_property.assert_awaited_once_with("DSN001", "af_horizontal_direction", 4)


def _climate(props, model="AP-WF2E"):
    c = _coordinator(props)
    return c, FglAirClimate(c, "DSN001", {"dsn": "DSN001", "oem_model": model}, True)


class TestHorizontalSwing:
    def test_feature_follows_capability(self):
        _, wf = _climate({"device_capabilities": CAPS_WF2E})
        _, wd = _climate({"device_capabilities": CAPS_WD1E}, "AP-WD1E")
        assert wf.supported_features & 512
        assert not wd.supported_features & 512

    def test_state(self):
        _, e = _climate({"af_horizontal_swing": 1})
        assert e.swing_horizontal_mode == "on"
        _, e = _climate({"af_horizontal_swing": 0})
        assert e.swing_horizontal_mode == "off"
        _, e = _climate({})
        assert e.swing_horizontal_mode is None

    @pytest.mark.asyncio
    async def test_set(self):
        c, e = _climate({"af_horizontal_swing": 0})
        await e.async_set_swing_horizontal_mode("on")
        c.async_set_property.assert_awaited_once_with("DSN001", "af_horizontal_swing", 1)

    @pytest.mark.asyncio
    async def test_set_template_b(self):
        c, e = _climate({"af_horizontal_move_step1": 0}, "AP-WB2E")
        await e.async_set_swing_horizontal_mode("on")
        c.async_set_property.assert_awaited_once_with("DSN001", "af_horizontal_move_step1", 3)
