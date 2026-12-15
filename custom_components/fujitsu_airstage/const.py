DOMAIN = "fujitsu_airstage"
DEFAULT_SCAN_INTERVAL = 30

# Consecutive polls with no answer from the cloud before entities go unavailable
# and a Repairs issue is raised (3 × 30 s = 90 s)
CLOUD_FAILURE_THRESHOLD = 3

CONF_APP = "app"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"

# Options: local (LAN) control
CONF_UNIT_MODES = "unit_modes"    # {dsn: MODE_CLOUD | MODE_LOCAL}
MODE_CLOUD = "cloud"
MODE_LOCAL = "local"
UNIT_MODES = (MODE_CLOUD, MODE_LOCAL)
CONF_LOCAL_PORT = "local_port"
CONF_LOCAL_IP = "local_ip"
DEFAULT_LOCAL_PORT = 47823

# Config-entry data key holding what we need to start without the cloud:
# device list, LAN keys and property data types
DATA_CACHE = "cache"

# Local (LAN) mode. The session itself (heartbeat, re-keying, back-off) is
# handled by aioayla-lan; these are the integration's own timings.
LAN_COMMAND_TIMEOUT = 15     # s a unit may leave commands uncollected before the cloud takes over
LAN_POLL_INTERVAL = 60       # s between local reads of values units rarely push
LAN_RESTART_SETTLE = 600     # s to leave a restarted adapter alone before registering again
LAN_KEY_RECHECK = 600        # s without a local session before the LAN key is fetched again
# Read locally every LAN_POLL_INTERVAL: units push these rarely or never
LAN_POLLED_PROPERTIES = (
    "display_temperature",
    "outdoor_temperature",
    "op_status",
    "error_code",
)

# Read locally when a session starts (only those a unit has are answered)
LAN_REFRESH_PROPERTIES = (
    "operation_mode",
    "adjust_temperature",
    "display_temperature",
    "fan_speed",
    "af_vertical_swing",
    "af_vertical_move_step1",
    "min_heat",
    "device_capabilities",
    "outdoor_temperature",
    "error_code",
    "op_status",
    "filter_sign_reset_display",
    "monitor1",
    "af_vertical_direction",
    "af_horizontal_swing",
    "af_horizontal_direction",
    "af_horizontal_move_step1",
    "economy_mode",
    "powerful_mode",
    "outdoor_low_noise",
    "indoor_fan_control",
    "coil_dry_mode",
)
# Read once per session: they describe the unit and don't change
LAN_STATIC_PROPERTIES = (
    "device_name",
    "af_vertical_num_dir",
    "af_horizontal_num_dir",
)
_LOUVRES = (
    "af_vertical_swing",
    "af_vertical_direction",
    "af_horizontal_swing",
    "af_horizontal_direction",
)
# Also read back after a local write: what the unit changes by itself as a
# result, and does not report (picking a louvre position stops the swing; a
# mode change restores that mode's fan speed, setpoint and louvres).
LAN_READ_BACK = {
    "af_vertical_direction": ("af_vertical_swing",),
    "af_vertical_swing": ("af_vertical_direction",),
    "af_horizontal_direction": ("af_horizontal_swing",),
    "af_horizontal_swing": ("af_horizontal_direction",),
    "operation_mode": ("powerful_mode", "fan_speed", "adjust_temperature", *_LOUVRES),
    "powerful_mode": ("fan_speed", "adjust_temperature", *_LOUVRES),
}
# Data types for local writes when the cloud has not told us (Ayla base_type)
LAN_DEFAULT_BASE_TYPES = {
    "af_vertical_swing": "boolean",
    "af_horizontal_swing": "boolean",
    "economy_mode": "boolean",
    "powerful_mode": "boolean",
    "outdoor_low_noise": "boolean",
    "indoor_fan_control": "boolean",
    "coil_dry_mode": "boolean",
    "get_prop": "boolean",
    "min_heat": "boolean",
}

# Ayla Networks region servers
AYLA_USER_SERVERS = {
    "us": "user-field.aylanetworks.com",
    "eu": "user-field-eu.aylanetworks.com",
    "cn": "user-field.ayla.com.cn",
}
AYLA_DEVICES_SERVERS = {
    "us": "ads-field.aylanetworks.com",
    "eu": "ads-eu.aylanetworks.com",
    "cn": "ads-field.ayla.com.cn",
}

# Apps: prefix used to build app_id / app_secret, secret bytes from the official apps
APP_CONFIGS = {
    "fglair-eu": {
        "prefix": "FGLair-eu",
        "secret": b"\x82\x91[T\x14h\x88\x9f\x04\xdd\x05\x89\xf9\x04T,\xb2\xf7\x8fu",
        "region": "eu",
        "celsius": True,
    },
    "fglair-us": {
        "prefix": "CJIOSP",
        "secret": b"U\xbf\x0c@\xbf\xe5\x16&\x10\xec2\xa37G\x82\x15|\xe7)\x91",
        "region": "us",
        "celsius": False,
    },
    "fglair-cn": {
        "prefix": "FGLair-cn",
        "secret": b"s\xd61\xc0\x82\xa0\xac|Vw\xf8\x83o\x01\xee\xd6J\xfb!\xdf",
        "region": "cn",
        "celsius": True,
    },
    "hisense-eu": {
        "prefix": "Hisense",
        "secret": b"\xc0\xedK,\xff+X\xfa\xf6p\x87\xaa\xbcV\x88\xfbI\xb4\xcf\xad",
        "region": "eu",
        "celsius": True,
    },
    "hisense-us": {
        "prefix": "APP1",
        "secret": b"x\x04\xdf\xef6\x08\x8e\x06\n\x97\xfc\xed4m\xd8\xc7\xa3=\xce\x9f",
        "region": "us",
        "celsius": False,
    },
}

APP_LABELS = {
    "fglair-eu": "Fujitsu FGLair (EU)",
    "fglair-us": "Fujitsu FGLair (US)",
    "fglair-cn": "Fujitsu FGLair (China)",
    "hisense-eu": "Hisense (EU)",
    "hisense-us": "Hisense (US)",
}

# Device type detection patterns (FGLair app template_types.js):
#   template A: AP-WA1E..WA6E, AP-WC1E..WC4E, AP-WD1E
#   template F: AP-WF1E..WF4E
#   template B: AP-WB1E..WB4E  ("fglb" — different swing properties, 1 °C steps, no room temp)
FGL_MODEL_RE = r"AP-W[ACDF]\dE"
FGLB_MODEL_RE = r"AP-WB\dE"

# FGL / FGLb temperature: API stores tenths of degrees Celsius (210 = 21.0 °C),
# regardless of the app's display unit.
FGL_TEMP_SCALE = 10.0

# Setpoint step (adjust_temperature units): template B = 10 (1 °C), A/F = 5 (0.5 °C)
FGL_TEMP_STEP = 0.5
FGLB_TEMP_STEP = 1.0

# Setpoint range per mode (operation_modes.js): heat 16–30 °C, everything else 18–30 °C
FGL_MIN_TEMP_HEAT = 16.0
FGL_MIN_TEMP = 18.0
FGL_MAX_TEMP = 30.0

# Minimum Heat (min_heat = 1): unit holds a fixed 10 °C, setpoint not adjustable.
# Leaving it for normal heat: the app writes adjust_temperature = 240 (24 °C).
FGL_MIN_HEAT_TEMP = 10.0
FGL_HEAT_BASIC_ADJUST = 240

# display_temperature lookup table range (temperatures.js): 4000 (-10 °C) .. 9500 (45 °C)
FGL_DISPLAY_MIN = 4000
FGL_DISPLAY_MAX = 9500

# device_capabilities bitmask (device_capabilities.js / air_volumes.js)
FGL_CAP_MODES = {
    "cool": 1 << 0,
    "dry": 1 << 1,
    "fan_only": 1 << 2,
    "heat": 1 << 3,
    "auto": 1 << 4,
}
FGL_CAP_FANS = {
    "auto": 1 << 5,
    "high": 1 << 6,
    "medium": 1 << 7,
    "low": 1 << 8,
    "quiet": 1 << 9,
}
FGL_CAP_VERTICAL_SWING = 1 << 10
FGL_CAP_HORIZONTAL_SWING = 1 << 11
FGL_CAP_ECONOMY = 1 << 12
FGL_CAP_MIN_HEAT = 1 << 13
FGL_CAP_ENERGY_SAVING_FAN = 1 << 14
FGL_CAP_POWERFUL = 1 << 16
FGL_CAP_OUTDOOR_LOW_NOISE = 1 << 17
FGL_CAP_COIL_DRY = 1 << 18

# FglOperationMode int → HA HVACMode string
FGL_MODE_TO_HA = {
    0: "off",
    1: "off",    # "ON" wake command; the app treats it as off until the unit restores its mode
    2: "auto",
    3: "cool",
    4: "dry",
    5: "fan_only",
    6: "heat",
}
HA_MODE_TO_FGL = {
    "off": 0,
    "auto": 2,
    "cool": 3,
    "dry": 4,
    "fan_only": 5,
    "heat": 6,
}

# FglFanSpeed int → HA fan_mode string
FGL_FAN_TO_HA = {
    0: "quiet",
    1: "low",
    2: "medium",
    3: "high",
    4: "auto",
}
HA_FAN_TO_FGL = {v: k for k, v in FGL_FAN_TO_HA.items()}

# AcWorkMode int → HA HVACMode string
AC_MODE_TO_HA = {
    0: "fan_only",
    1: "heat",
    2: "cool",
    3: "dry",
    4: "auto",
}
HA_MODE_TO_AC = {v: k for k, v in AC_MODE_TO_HA.items()}

# AcFanSpeed int → HA fan_mode string
AC_FAN_TO_HA = {
    0: "auto",
    5: "lower",
    6: "low",
    7: "medium",
    8: "high",
    9: "higher",
}
HA_FAN_TO_AC = {v: k for k, v in AC_FAN_TO_HA.items()}
