"""Tests for FglAirCoordinator offline detection and get_prop refresh."""
import sys
import os
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from unittest.mock import AsyncMock, MagicMock, patch
from custom_components.fujitsu_airstage.coordinator import FglAirCoordinator


def _make_coordinator(devices: list[dict]) -> tuple[FglAirCoordinator, MagicMock]:
    api = MagicMock()
    api.get_devices_with_retry = AsyncMock(return_value=devices)
    api.get_properties_with_retry = AsyncMock(return_value={
        "operation_mode": 3,
        "display_temperature": 7100,
        "get_prop": 0,
        "__online": True,
    })
    api.set_device_property = AsyncMock()
    api.property_types = {}
    hass = MagicMock()
    hass.config_entries.async_get_entry.return_value = None
    coord = FglAirCoordinator(hass, api, devices, "ENTRY1")
    return coord, api


def _online_device(dsn: str) -> dict:
    return {"device": {"dsn": dsn, "connection_status": "Online", "oem_model": "AP-WD1E"}}


def _offline_device(dsn: str) -> dict:
    return {"device": {"dsn": dsn, "connection_status": "Offline", "oem_model": "AP-WD1E"}}


class TestCoordinatorOfflineDetection:
    @pytest.mark.asyncio
    async def test_online_device_returns_props(self):
        devices = [_online_device("DSN001")]
        coord, api = _make_coordinator(devices)
        result = await coord._async_update_data()
        assert result["DSN001"]["__online"] is True
        assert result["DSN001"]["operation_mode"] == 3

    @pytest.mark.asyncio
    async def test_offline_device_marked_not_online(self):
        devices = [_online_device("DSN001")]
        coord, api = _make_coordinator(devices)
        # Simulate device going offline before the poll
        api.get_devices_with_retry = AsyncMock(return_value=[_offline_device("DSN001")])
        result = await coord._async_update_data()
        assert result["DSN001"]["__online"] is False
        api.get_properties_with_retry.assert_not_called()

    @pytest.mark.asyncio
    async def test_offline_device_skips_property_fetch(self):
        devices = [_offline_device("DSN001")]
        coord, api = _make_coordinator(devices)
        await coord._async_update_data()
        api.get_properties_with_retry.assert_not_called()

    @pytest.mark.asyncio
    async def test_mixed_devices_online_and_offline(self):
        devices = [_online_device("DSN001"), _online_device("DSN002")]
        coord, api = _make_coordinator(devices)
        api.get_devices_with_retry = AsyncMock(return_value=[
            _online_device("DSN001"),
            _offline_device("DSN002"),
        ])
        result = await coord._async_update_data()
        assert result["DSN001"]["__online"] is True
        assert result["DSN002"]["__online"] is False


class TestCoordinatorGetPropRefresh:
    @pytest.mark.asyncio
    async def test_get_prop_written_for_fgl_device(self):
        devices = [_online_device("DSN001")]
        coord, api = _make_coordinator(devices)
        await coord._async_update_data()
        api.set_device_property.assert_called_once_with("DSN001", "get_prop", 1)

    @pytest.mark.asyncio
    async def test_get_prop_not_written_for_ac_device(self):
        devices = [_online_device("DSN001")]
        coord, api = _make_coordinator(devices)
        # AC devices don't have get_prop in their properties
        api.get_properties_with_retry = AsyncMock(return_value={
            "t_power": 1,
            "t_work_mode": 2,
            "f_temp_in": 72.0,
            "__online": True,
        })
        await coord._async_update_data()
        api.set_device_property.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_prop_failure_does_not_raise(self):
        devices = [_online_device("DSN001")]
        coord, api = _make_coordinator(devices)
        api.set_device_property = AsyncMock(side_effect=Exception("network error"))
        # Should not raise — get_prop is non-critical
        result = await coord._async_update_data()
        assert result["DSN001"]["__online"] is True

    @pytest.mark.asyncio
    async def test_failed_property_fetch_falls_back_to_last_known(self):
        devices = [_online_device("DSN001")]
        coord, api = _make_coordinator(devices)
        # Prime coordinator with prior data
        coord.data = {"DSN001": {"operation_mode": 2, "__online": True}}
        api.get_properties_with_retry = AsyncMock(side_effect=Exception("timeout"))
        result = await coord._async_update_data()
        assert result["DSN001"]["operation_mode"] == 2


class TestCoordinatorTemplateB:
    @pytest.mark.asyncio
    async def test_get_prop_not_written_for_template_b(self):
        # Template B (AP-WB*) units have no room temperature in the FGLair app
        devices = [{"device": {"dsn": "DSN001", "connection_status": "Online", "oem_model": "AP-WB2E"}}]
        coord, api = _make_coordinator(devices)
        await coord._async_update_data()
        api.set_device_property.assert_not_called()


# ---------------------------------------------------------------------------
# Repairs issues and auth failures
# ---------------------------------------------------------------------------

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed


@pytest.fixture(autouse=True)
def _reset_issue_registry():
    ir.async_create_issue.reset_mock()
    ir.async_delete_issue.reset_mock()


def _created_issue_ids():
    return [c.args[2] for c in ir.async_create_issue.call_args_list]


def _deleted_issue_ids():
    return [c.args[2] for c in ir.async_delete_issue.call_args_list]


def _cloud_down(api):
    err = aiohttp.ClientConnectionError("Cannot connect to host")
    api.get_devices_with_retry = AsyncMock(side_effect=err)
    api.get_properties_with_retry = AsyncMock(side_effect=err)


class TestDeviceOfflineIssue:
    @pytest.mark.asyncio
    async def test_issue_created_when_device_goes_offline(self):
        coord, api = _make_coordinator([_online_device("DSN001")])
        api.get_devices_with_retry = AsyncMock(return_value=[_offline_device("DSN001")])
        await coord._async_update_data()
        assert _created_issue_ids() == ["device_offline_DSN001"]
        kwargs = ir.async_create_issue.call_args.kwargs
        assert kwargs["translation_key"] == "device_offline"
        assert kwargs["translation_placeholders"]["dsn"] == "DSN001"

    @pytest.mark.asyncio
    async def test_issue_created_only_once(self):
        coord, api = _make_coordinator([_offline_device("DSN001")])
        api.get_devices_with_retry = AsyncMock(return_value=[_offline_device("DSN001")])
        await coord._async_update_data()
        await coord._async_update_data()
        assert ir.async_create_issue.call_count == 1

    @pytest.mark.asyncio
    async def test_issue_removed_when_device_back_online(self):
        coord, api = _make_coordinator([_offline_device("DSN001")])
        api.get_devices_with_retry = AsyncMock(return_value=[_offline_device("DSN001")])
        await coord._async_update_data()
        api.get_devices_with_retry = AsyncMock(return_value=[_online_device("DSN001")])
        await coord._async_update_data()
        assert _deleted_issue_ids() == ["device_offline_DSN001"]

    @pytest.mark.asyncio
    async def test_no_issue_for_online_device(self):
        coord, api = _make_coordinator([_online_device("DSN001")])
        await coord._async_update_data()
        ir.async_create_issue.assert_not_called()
        ir.async_delete_issue.assert_not_called()


class TestCloudUnreachable:
    @pytest.mark.asyncio
    async def test_first_refresh_failure_raises(self):
        coord, api = _make_coordinator([_online_device("DSN001")])
        _cloud_down(api)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_short_blip_keeps_last_state_without_issue(self):
        coord, api = _make_coordinator([_online_device("DSN001")])
        coord.data = {"DSN001": {"operation_mode": 2, "__online": True}}
        _cloud_down(api)
        result = await coord._async_update_data()
        assert result["DSN001"]["operation_mode"] == 2
        ir.async_create_issue.assert_not_called()

    @pytest.mark.asyncio
    async def test_sustained_outage_raises_and_creates_issue(self):
        coord, api = _make_coordinator([_online_device("DSN001")])
        coord.data = {"DSN001": {"operation_mode": 2, "__online": True}}
        _cloud_down(api)
        await coord._async_update_data()
        await coord._async_update_data()
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()
        assert _created_issue_ids() == ["cloud_unreachable_ENTRY1"]
        kwargs = ir.async_create_issue.call_args.kwargs
        assert kwargs["translation_key"] == "cloud_unreachable"
        assert kwargs["severity"] == ir.IssueSeverity.ERROR
        # A device's cached status must not raise an offline issue while the cloud is down
        assert "device_offline_DSN001" not in _created_issue_ids()

    @pytest.mark.asyncio
    async def test_issue_removed_when_cloud_returns(self):
        coord, api = _make_coordinator([_online_device("DSN001")])
        coord.data = {"DSN001": {"operation_mode": 2, "__online": True}}
        good_devices = api.get_devices_with_retry
        good_props = api.get_properties_with_retry
        _cloud_down(api)
        for _ in range(3):
            try:
                await coord._async_update_data()
            except UpdateFailed:
                pass
        api.get_devices_with_retry = good_devices
        api.get_properties_with_retry = good_props
        result = await coord._async_update_data()
        assert result["DSN001"]["__online"] is True
        assert "cloud_unreachable_ENTRY1" in _deleted_issue_ids()

    @pytest.mark.asyncio
    async def test_clear_issues_removes_everything(self):
        coord, api = _make_coordinator([_offline_device("DSN001")])
        api.get_devices_with_retry = AsyncMock(return_value=[_offline_device("DSN001")])
        await coord._async_update_data()
        coord.clear_issues()
        assert set(_deleted_issue_ids()) == {"cloud_unreachable_ENTRY1", "device_offline_DSN001"}


class TestAuthFailure:
    @pytest.mark.asyncio
    async def test_rejected_credentials_on_device_list_start_reauth(self):
        coord, api = _make_coordinator([_online_device("DSN001")])
        api.get_devices_with_retry = AsyncMock(
            side_effect=aiohttp.ClientResponseError(MagicMock(), (), status=401)
        )
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_rejected_credentials_on_properties_start_reauth(self):
        coord, api = _make_coordinator([_online_device("DSN001")])
        api.get_properties_with_retry = AsyncMock(
            side_effect=aiohttp.ClientResponseError(MagicMock(), (), status=403)
        )
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_server_error_is_not_auth_failure(self):
        coord, api = _make_coordinator([_online_device("DSN001")])
        coord.data = {"DSN001": {"operation_mode": 2, "__online": True}}
        api.get_properties_with_retry = AsyncMock(
            side_effect=aiohttp.ClientResponseError(MagicMock(), (), status=500)
        )
        result = await coord._async_update_data()
        assert result["DSN001"]["operation_mode"] == 2


# ---------------------------------------------------------------------------
# Local (LAN) mode
# ---------------------------------------------------------------------------

class _FakeLanUnit:
    def __init__(self, props, ip="192.0.2.10", key="k", key_id=1):
        self.properties = dict(props)
        self.received_at = {"display_temperature": "2026-12-14T21:00:00+00:00"}
        self.unconfirmed = {}
        self.gets, self.sets, self.polls = [], [], 0
        self.ip, self.lanip_key, self.lanip_key_id = ip, key, key_id
        self.down_for = 0.0
        self.alive = True

    def queue_get(self, names):
        self.gets.append(list(names))

    def queue_set(self, name, value):
        self.sets.append((name, value))
        self.properties[name] = value
        self.unconfirmed[name] = (value, 123.0)

    def poll(self):
        self.polls += 1


class _FakeLan:
    port = 47823

    def __init__(self, alive: dict):
        self.devices = {}
        for dsn, up in alive.items():
            unit = _FakeLanUnit({"operation_mode": 6, "display_temperature": 7200})
            unit.alive = up
            self.devices[dsn] = unit
        self.on_update = None
        self.started = True
        self.added, self.removed = [], []
        self.start_error = None

    def is_alive(self, dsn):
        unit = self.devices.get(dsn)
        return bool(unit and unit.alive)

    async def async_start(self):
        if self.start_error:
            raise self.start_error
        self.started = True

    async def async_add_unit(self, dsn, ip, key, key_id, base_types=None):
        self.added.append((dsn, ip, key, key_id))
        unit = _FakeLanUnit({}, ip, key, key_id)
        unit.alive = False
        self.devices[dsn] = unit
        return unit

    async def async_remove_unit(self, dsn):
        self.removed.append(dsn)
        self.devices.pop(dsn, None)


def _lan_device(dsn: str, ip="192.0.2.10") -> dict:
    return {"device": {"dsn": dsn, "connection_status": "Online", "oem_model": "AP-WD1E",
                       "lan_ip": ip}}


def _local_coordinator(alive: dict, devices=None):
    """Units in local mode; alive says whether each one's local session is up."""
    devices = devices or [_lan_device(dsn) for dsn in alive]
    coord, api = _make_coordinator(devices)
    coord.lan = _FakeLan(alive)
    coord.lan.on_update = coord._handle_local_update
    coord.modes = {dsn: "local" for dsn in alive}
    api.set_property_with_retry = AsyncMock()
    return coord, api


class TestLocalMode:
    @pytest.mark.asyncio
    async def test_local_unit_is_read_locally_without_any_refresh(self):
        coord, api = _local_coordinator({"DSN001": True})
        result = await coord._async_update_data()
        assert result["DSN001"]["__source"] == "local"
        assert result["DSN001"]["operation_mode"] == 6
        assert result["DSN001"]["__ts_display_temperature"].startswith("2026-12-14")
        dev = coord.lan.devices["DSN001"]
        assert dev.polls == 1
        # No get_prop, neither locally nor through the cloud
        assert dev.sets == []
        api.set_device_property.assert_not_called()
        # One cloud read as a baseline (types, names, properties the LAN has not sent yet) ...
        api.get_properties_with_retry.assert_awaited_once()
        # ... and never again while the local session is up
        coord.data = result
        await coord._async_update_data()
        api.get_properties_with_retry.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cloud_baseline_fills_gaps_local_values_win(self):
        coord, api = _local_coordinator({"DSN001": True})
        api.get_properties_with_retry.return_value = {
            "operation_mode": 0, "device_name": "Living Room", "outdoor_temperature": 5700,
        }
        result = await coord._async_update_data()
        assert result["DSN001"]["operation_mode"] == 6          # local value wins
        assert result["DSN001"]["outdoor_temperature"] == 5700  # filled from the cloud
        coord.data = result
        assert coord.unit_name("DSN001") == "Living Room"
        assert coord.cache["names"]["DSN001"] == "Living Room"

    @pytest.mark.asyncio
    async def test_unit_name_from_cache_when_no_data(self):
        coord, api = _local_coordinator({"DSN001": True})
        coord.cache["names"] = {"DSN001": "Living Room"}
        assert coord.unit_name("DSN001") == "Living Room"

    @pytest.mark.asyncio
    async def test_session_down_cloud_stands_in_without_refresh(self):
        coord, api = _local_coordinator({"DSN001": False})
        coord.lan.devices["DSN001"].properties["outdoor_temperature"] = 5600
        result = await coord._async_update_data()
        assert result["DSN001"]["__source"] == "cloud"
        assert result["DSN001"]["operation_mode"] == 3            # cloud value
        assert result["DSN001"]["outdoor_temperature"] == 5600    # kept from the last session
        api.get_properties_with_retry.assert_awaited_once()
        # A cloud refresh would make the unit ignore local commands for minutes
        api.set_device_property.assert_not_called()

    @pytest.mark.asyncio
    async def test_cloud_mode_unit_keeps_the_refresh(self):
        coord, api = _local_coordinator({"DSN001": True})
        coord.modes["DSN001"] = "cloud"
        result = await coord._async_update_data()
        assert result["DSN001"]["__source"] == "cloud"
        api.set_device_property.assert_awaited_once_with("DSN001", "get_prop", 1)

    @pytest.mark.asyncio
    async def test_command_goes_local_when_session_up(self):
        coord, api = _local_coordinator({"DSN001": True})
        coord.data = await coord._async_update_data()
        coord.async_set_updated_data = MagicMock()
        with patch("asyncio.get_running_loop") as loop:
            await coord.async_set_property("DSN001", "operation_mode", 3)
        assert ("operation_mode", 3) in coord.lan.devices["DSN001"].sets
        api.set_property_with_retry.assert_not_called()
        # Optimistic state pushed to entities right away
        pushed = coord.async_set_updated_data.call_args.args[0]
        assert pushed["DSN001"]["operation_mode"] == 3
        # Confirmation checked after LAN_COMMAND_TIMEOUT
        delay, check, *args = loop.return_value.call_later.call_args.args
        assert delay == 15 and args == ["DSN001", "operation_mode", 3, 123.0]

    @pytest.mark.asyncio
    async def test_command_goes_to_cloud_without_session(self):
        coord, api = _local_coordinator({"DSN001": False})
        await coord.async_set_property("DSN001", "operation_mode", 3)
        api.set_property_with_retry.assert_awaited_once_with("DSN001", "operation_mode", 3)

    @pytest.mark.asyncio
    async def test_unconfirmed_local_write_is_sent_through_cloud(self):
        coord, api = _local_coordinator({"DSN001": True})
        coord.async_request_refresh = AsyncMock()
        tasks = []
        coord.hass.async_create_task = tasks.append
        dev = coord.lan.devices["DSN001"]
        dev.unconfirmed["operation_mode"] = (6, 100.0)
        coord._confirm_local_write("DSN001", "operation_mode", 6, 100.0)
        await tasks[0]
        api.set_property_with_retry.assert_awaited_once_with("DSN001", "operation_mode", 6)
        assert "operation_mode" not in dev.unconfirmed
        coord.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_confirmed_or_replaced_write_is_not_resent(self):
        coord, api = _local_coordinator({"DSN001": True})
        tasks = []
        coord.hass.async_create_task = tasks.append
        dev = coord.lan.devices["DSN001"]
        coord._confirm_local_write("DSN001", "operation_mode", 6, 100.0)  # confirmed
        dev.unconfirmed["operation_mode"] = (3, 200.0)
        coord._confirm_local_write("DSN001", "operation_mode", 6, 100.0)  # replaced
        await coord.lan.async_remove_unit("DSN001")
        coord._confirm_local_write("DSN001", "operation_mode", 3, 200.0)  # switched to cloud
        assert tasks == []

    @pytest.mark.asyncio
    async def test_cloud_down_but_all_local_keeps_working(self):
        coord, api = _local_coordinator({"DSN001": True})
        coord.data = {"DSN001": {"operation_mode": 2, "__online": True}}
        _cloud_down(api)
        for _ in range(3):
            result = await coord._async_update_data()  # never raises
        assert result["DSN001"]["__online"] is True and result["DSN001"]["__source"] == "local"
        kwargs = ir.async_create_issue.call_args.kwargs
        assert kwargs["translation_key"] == "cloud_unreachable_local"
        assert kwargs["severity"] == ir.IssueSeverity.WARNING

    @pytest.mark.asyncio
    async def test_cloud_down_unit_without_session_goes_unavailable(self):
        coord, api = _local_coordinator({"DSN001": True, "DSN002": False})
        coord.data = {"DSN001": {"__online": True}, "DSN002": {"operation_mode": 2, "__online": True}}
        _cloud_down(api)
        for _ in range(3):
            result = await coord._async_update_data()
        assert result["DSN001"]["__online"] is True
        assert result["DSN002"]["__online"] is False
        assert ir.async_create_issue.call_args.kwargs["translation_key"] == "cloud_unreachable"

    @pytest.mark.asyncio
    async def test_push_updates_entities_immediately(self):
        coord, api = _local_coordinator({"DSN001": True})
        coord.data = await coord._async_update_data()
        coord.async_set_updated_data = MagicMock()
        coord.lan.devices["DSN001"].properties["fan_speed"] = 2
        coord.lan.on_update("DSN001")
        assert coord.async_set_updated_data.call_args.args[0]["DSN001"]["fan_speed"] == 2

    @pytest.mark.asyncio
    async def test_new_lan_key_restarts_a_long_dead_session(self):
        coord, api = _local_coordinator({"DSN001": False})
        coord.lan.devices["DSN001"].down_for = 3600
        api.get_lan_config_with_retry = AsyncMock(return_value={"lanip_key": "new", "lanip_key_id": 2})
        await coord._async_update_data()
        assert coord.lan.added == [("DSN001", "192.0.2.10", "new", 2)]
        assert coord.cache["lan"]["DSN001"] == {"lanip_key": "new", "lanip_key_id": 2}
        # Not fetched again on every poll
        await coord._async_update_data()
        api.get_lan_config_with_retry.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unchanged_key_leaves_session_alone(self):
        coord, api = _local_coordinator({"DSN001": False})
        coord.lan.devices["DSN001"].down_for = 3600
        api.get_lan_config_with_retry = AsyncMock(return_value={"lanip_key": "k", "lanip_key_id": 1})
        await coord._async_update_data()
        assert coord.lan.added == []

    @pytest.mark.asyncio
    async def test_ip_change_restarts_session(self):
        coord, api = _local_coordinator({"DSN001": True})
        coord.cache["lan"] = {"DSN001": {"lanip_key": "k", "lanip_key_id": 1}}
        api.get_devices_with_retry.return_value = [_lan_device("DSN001", "192.0.2.99")]
        await coord._async_update_data()
        assert coord.lan.added == [("DSN001", "192.0.2.99", "k", 1)]


class TestSwitchingMode:
    def _coordinator(self, mode="cloud"):
        coord, api = _local_coordinator({})
        coord.devices = {"DSN001": _lan_device("DSN001")["device"]}
        coord.modes = {"DSN001": mode}
        coord.async_request_refresh = AsyncMock()
        coord._save_modes = MagicMock()
        coord.async_update_listeners = MagicMock()
        api.get_lan_config_with_retry = AsyncMock(return_value={"lanip_key": "k", "lanip_key_id": 1})
        return coord, api

    @pytest.mark.asyncio
    async def test_switch_to_local_fetches_key_and_starts_session(self):
        coord, api = self._coordinator()
        await coord.async_set_unit_mode("DSN001", "local")
        assert coord.lan.added == [("DSN001", "192.0.2.10", "k", 1)]
        assert coord.unit_mode("DSN001") == "local"
        coord._save_modes.assert_called_once()
        coord.async_update_listeners.assert_called_once()  # shown at once, not after a debounce
        coord.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_switch_to_local_uses_cached_key(self):
        coord, api = self._coordinator()
        coord.cache["lan"] = {"DSN001": {"lanip_key": "cached", "lanip_key_id": 7}}
        await coord.async_set_unit_mode("DSN001", "local")
        api.get_lan_config_with_retry.assert_not_called()
        assert coord.lan.added == [("DSN001", "192.0.2.10", "cached", 7)]

    @pytest.mark.asyncio
    async def test_switch_to_cloud_stops_session(self):
        coord, api = self._coordinator("local")
        coord.lan.devices["DSN001"] = _FakeLanUnit({})
        await coord.async_set_unit_mode("DSN001", "cloud")
        assert coord.lan.removed == ["DSN001"]
        assert coord.unit_mode("DSN001") == "cloud"

    @pytest.mark.asyncio
    async def test_port_in_use_keeps_cloud_and_raises_repair(self):
        from homeassistant.exceptions import HomeAssistantError

        coord, api = self._coordinator()
        coord.lan.started = False
        coord.lan.start_error = OSError("address in use")
        with pytest.raises(HomeAssistantError):
            await coord.async_set_unit_mode("DSN001", "local")
        assert coord.unit_mode("DSN001") == "cloud"
        assert ir.async_create_issue.call_args.kwargs["translation_key"] == "port_in_use"
        coord._save_modes.assert_not_called()

    @pytest.mark.asyncio
    async def test_unit_without_lan_module_cannot_go_local(self):
        from homeassistant.exceptions import HomeAssistantError

        coord, api = self._coordinator()
        coord.devices["DSN001"]["lan_ip"] = None
        assert not coord.supports_local("DSN001")
        with pytest.raises(HomeAssistantError):
            await coord.async_set_unit_mode("DSN001", "local")

    @pytest.mark.asyncio
    async def test_unknown_or_missing_mode_means_cloud(self):
        coord, api = self._coordinator("bogus")
        assert coord.unit_mode("DSN001") == "cloud"
        assert coord.unit_mode("OTHER") == "cloud"
