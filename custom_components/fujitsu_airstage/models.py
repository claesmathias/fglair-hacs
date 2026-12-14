"""Device model / template detection, mirroring FGLair's config/datasets/template_types.js."""
from __future__ import annotations

import math
import re

from .const import FGL_DISPLAY_MAX, FGL_DISPLAY_MIN, FGL_MODEL_RE, FGLB_MODEL_RE

_FGL_RE = re.compile(FGL_MODEL_RE)
_FGLB_RE = re.compile(FGLB_MODEL_RE)


def device_type(model: str | None) -> str:
    """Return "fgl" (FGLair template A/F), "fglb" (template B) or "ac" (Hisense).

    Development firmware reports models with a "-dev" suffix (e.g. "AP-WB2E-dev");
    the FGLair app strips it before looking up the template, so we do the same.
    """
    model = (model or "").replace("-dev", "")
    if _FGL_RE.fullmatch(model):
        return "fgl"
    if _FGLB_RE.fullmatch(model):
        return "fglb"
    return "ac"


def display_to_celsius(raw: int | str | None) -> float | None:
    """Decode a display_temperature / outdoor_temperature value.

    The TEMPERATURES table in the FGLair APK (temperatures.js) maps values
    4000..9500 in steps of 25 to 0.5 °C steps from -10 °C to 45 °C:
        celsius = trunc((value - 5000) / 50) * 0.5
    (truncation toward zero, so negative temperatures round up, e.g. 4025 → -9.5).
    Values outside the table are shown as unknown by the app.
    """
    if raw is None or raw == "":
        return None
    try:
        raw = int(raw)
    except (TypeError, ValueError):
        return None
    if not FGL_DISPLAY_MIN <= raw <= FGL_DISPLAY_MAX:
        return None
    return math.trunc((raw - 5000) / 50) * 0.5


def _int_or_none(raw) -> int | None:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def has_capability(caps, bit: int) -> bool:
    """device_capabilities check, as DeviceCapabilities.isOn in the app."""
    caps = _int_or_none(caps)
    return caps is not None and caps & bit == bit


def vertical_positions(num_dir) -> int:
    """Number of vertical airflow positions (af_vertical_num_dir; >15 means none)."""
    count = _int_or_none(num_dir)
    if count is None or not 0 < count <= 15:
        return 0
    return count


def horizontal_layout(num_dir) -> tuple[int, bool]:
    """(position count, numbered from the right) from af_horizontal_num_dir.

    1..15: that many positions, the unit numbers them from the right;
    17..31: value - 16 positions, numbered from the left; anything else: none.
    """
    raw = _int_or_none(num_dir)
    if raw is None:
        return 0, False
    if 1 <= raw <= 15:
        return raw, True
    if 17 <= raw <= 31:
        return raw - 16, False
    return 0, False


def horizontal_to_position(value, count: int, from_right: bool) -> int | None:
    """Unit value → position counted from the left (1..count); mirrors the app."""
    value = _int_or_none(value)
    if value is None or not 1 <= value <= count:
        return None
    return count + 1 - value if from_right else value


def position_to_horizontal(position: int, count: int, from_right: bool) -> int:
    return count + 1 - position if from_right else position
