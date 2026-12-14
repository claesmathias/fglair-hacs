"""Tests for sensor / binary sensor value decoding."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from custom_components.fujitsu_airstage.models import display_to_celsius  # noqa: E402
from custom_components.fujitsu_airstage.sensor import error_code_text  # noqa: E402
from custom_components.fujitsu_airstage.binary_sensor import (  # noqa: E402
    _descriptions_for,
    filter_sign_flag,
    filter_sign_monitor1,
    has_error,
)


class TestOutdoorTemperature:
    def test_values_seen_on_real_units(self):
        # Probe of AP-WF2E / AP-WD1E on 2026-12-14; HA outdoor sensor read 9.5 °C
        assert display_to_celsius(5700) == 7.0
        assert display_to_celsius(5900) == 9.0

    def test_string_and_garbage(self):
        assert display_to_celsius("5700") == 7.0
        assert display_to_celsius("") is None
        assert display_to_celsius(65535) is None


class TestErrorCode:
    def test_no_error(self):
        assert error_code_text(0) == "none"
        assert has_error(0) is False

    def test_code_from_apk_table(self):
        assert error_code_text(4095) == "UU.U"
        assert error_code_text(10) == "0A"
        assert has_error(10) is True

    def test_unknown_code_falls_back_to_number(self):
        assert error_code_text(64) == "64"

    def test_missing(self):
        assert error_code_text(None) is None
        assert has_error(None) is None


class TestFilterSign:
    def test_flag(self):
        assert filter_sign_flag(1) is True
        assert filter_sign_flag(0) is False

    def test_monitor1_field_17(self):
        fields = ["0"] * 20
        assert filter_sign_monitor1(",".join(fields)) is False
        fields[17] = "1"
        assert filter_sign_monitor1(",".join(fields)) is True
        assert filter_sign_monitor1("1,2,3") is None

    def test_template_f_uses_monitor1(self):
        props = [d.prop for d in _descriptions_for("AP-WF2E")]
        assert props == ["error_code", "monitor1"]
        assert [d.prop for d in _descriptions_for("AP-WD1E")] == ["error_code", "filter_sign_reset_display"]
        assert _descriptions_for("AEH-W4E1") == []
