# Changelog

All notable changes to this project will be documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [1.8.0b2] — 2026-12-15 (pre-release)

### Fixed
- Local mode: picking a fixed airflow position while the louvre was swinging left the select showing *Swing*. The unit stops the swing itself without reporting it; the integration now also reads back what a change affects (swing and position for each other; fan speed, target temperature and louvres after a mode or Powerful change)

---

## [1.8.0b1] — 2026-12-15 (pre-release)

1.7.0–1.7.4 were withdrawn: their local mode could stop a unit from responding (see *Fixed*). This release replaces them.

### Added
- **Cloud or local control, per unit.** A new **Connection** setting on each FGLair unit's device page (and in Configure) switches it between the FGLair cloud and local control over your network. Switching takes effect at once. Units start in cloud mode, which works exactly as in 1.6.0
- **Local mode** (Ayla LAN protocol, as used by the mobile app on the same WiFi), built on the [aioayla-lan](https://github.com/Dr-Blank/aioayla-lan) library, which was developed against FGLair units:
  - state is pushed by the unit within a second; commands go over the LAN and are read back to confirm them
  - while a unit's local session is down or stalled, the cloud stands in for status and commands, and a local change the unit doesn't confirm within 15 s is sent through the cloud
  - keeps working while the cloud or internet is down, also across HA restarts (LAN keys and device list are cached)
  - the Connection setting's `connected_via` attribute and the climate entity's `connection` attribute show which path is in use right now
  - options: units controlled locally, local port (default 47823), HA IP override
  - Repairs: *FGLair local control could not start* (port in use); a cloud outage with every unit local is a warning instead of an error
- Sensors: **Room temperature**, **Outdoor temperature**, **Error code** (as shown on the unit's display)
- Binary sensors: **Error**, **Filter cleaning**
- **Horizontal swing** on the climate entity (units that support it, HA 2024.12+)
- Selects: **Vertical airflow** / **Horizontal airflow** — swing or a fixed louvre position, as the app's direction sliders
- Switches: **Economy**, **Powerful**, **Outdoor unit low noise**, **Energy-saving fan**, **Coil dry**, shown only when the unit supports them
- Device page shows the room name from the FGLair app and the serial number

### Fixed (compared with the withdrawn 1.7.x)
- A unit in local mode is never sent the cloud refresh (`get_prop`) any more. It made the unit ignore local commands for about 2 minutes, so a unit that once fell back to the cloud never came back to local control
- No more rapid re-registering: 1.7.x restarted the local session of a quiet unit every ~3 s and notified up to 6 times a second, which can hang the unit's WiFi adapter until it is power-cycled. A stalled unit is now given 30 s, then backed off up to 2 minutes, then left alone for 10 minutes
- After a unit's WiFi adapter restarts, it is left alone for 10 minutes before local control resumes (the cloud covers it meanwhile); registering at once can leave the adapter stuck
- Pending commands are drained with *206 Partial Content* replies instead of a notify per command
- A malformed reply from the unit (sent for properties it doesn't have) is skipped instead of rejected, which made the unit start a new session
- Local mode no longer logs `Error handling request from <unit IP>` when a unit sends leftover bytes after an update (seen on AP-WF2E)
- The `temperature_last_updated` / `last_reported` attributes only change when the unit reports a different value, so the recorder doesn't store a new state on every re-read
- Climate entity uses the `native_*` temperature properties on HA 2026.12+, removing the deprecation warnings (the old names stop working in HA 2027.11)

---

## [1.6.0] — 2026-11-22

### Added
- **Repairs messages** (Settings → System → Repairs):
  - *FGLair cloud connection lost*, raised after 3 failed polls in a row (~90 s); entities go unavailable instead of showing stale state
  - *<unit> is offline*, raised when the cloud reports a unit's WiFi adapter offline
  - Both clear automatically on recovery
- **Re-authentication prompt** when the cloud rejects the stored password, instead of failing silently

### Fixed
- Target temperature step was never applied: HA reads `target_temperature_step`, the integration set `target_temp_step`. The 0.5 °C (A/F) and 1 °C (B-series) steps now take effect
- The first command after the access token expired showed an error although it was applied
- The device list (used for offline detection) now re-authenticates when the token expires
- A lost cloud connection no longer keeps entities "available" with stale data

---

## [1.5.0] — 2026-11-07

Aligned with the FGLair 3.4.3 Android app.

### Added
- **Fujitsu FGLair (China)** app/region option (`FGLair-cn` credentials, `ayla.com.cn` servers)
- B-series (`AP-WB*`) swing control via `af_vertical_move_step1`, which is how the app does it on these units
- HVAC modes, fan speeds and swing support now follow the unit's `device_capabilities` bitmask
- `minimum_heat` attribute; while Minimum Heat is active the target shows 10 °C, and choosing Heat leaves it by writing the 24 °C basic setpoint, as the app does

### Changed
- Target temperature step is 0.5 °C on A/F-template units (AP-WA/WC/WD/WF) and stays 1 °C on B-series
- Minimum setpoint is 18 °C in auto/cool/dry/fan and 16 °C in heat, matching the app's per-mode ranges
- `operation_mode = 1` (the transient value right after power-on) now reads as **off** instead of auto, matching the app
- Model names with a `-dev` suffix are recognised

### Fixed
- `display_temperature` decoding for sub-zero values (truncate instead of floor), and out-of-table values now read as unknown
- FGLair units on the US app were labelled °F although the cloud reports °C; they now report °C and HA converts
- B-series units no longer show a room temperature or get a `get_prop` refresh write every poll, since the app shows neither for them

---

## [1.4.1] — 2026-06-16

### Fixed
- Offline error message now shows the device DSN instead of the entity name (avoids `AttributeError` in edge cases where the entity name is not yet resolved)

### Added
- Full unit test suite (68 tests) covering mode/fan mappings, temperature conversion, API retry logic, coordinator offline detection, and climate entity command guards

---

## [1.4.0] — 2026-06-16

### Fixed
- Entity is now marked **Unavailable** in HA when the AC's WiFi module is offline — prevents stale state being shown as if commands were applied
- All commands (set mode, temperature, fan, swing, turn on/off) now raise a visible error notification when the device is offline instead of silently writing to the Ayla cloud cache
- Device connection status is refreshed on every poll cycle via the Ayla device list endpoint

---

## [1.3.0] — 2026-05-30

### Fixed
- Current temperature now refreshes automatically every poll cycle — writes `get_prop = 1` after each read to ask the AC unit to push a fresh `display_temperature` to the Ayla cloud, matching the behaviour of the refresh button in the official FGLair app

---

## [1.2.0] — 2026-05-30

### Fixed
- Turn-on command now sends `operation_mode = 1` (the wake/ON signal the device expects) instead of `2` (AUTO), which the device rejects when powered off — matching the behaviour of the official FGLair app

---

## [1.1.0] — 2026-05-30

### Added
- HTTP timeout (15 s) on all cloud API requests
- Automatic retry (up to 3 attempts, exponential backoff) on transient errors such as connection resets and timeouts
- `temperature_last_updated` state attribute on climate entities — shows the exact timestamp the AC unit last pushed a temperature reading to the Ayla cloud

---

## [1.0.0] — 2026-05-25

### Added
- Initial release
- Cloud polling via the Ayla Networks REST API (same backend as the official FGLair and Hisense apps)
- Support for three device families: Fujitsu FGLair (`AP-W[ACDF]nE`), FGLair B-series (`AP-WBnE`), and Hisense AC
- Climate entity per device with HVAC modes, fan modes, swing, target temperature, and current temperature
- Config flow with username / password and region selector (FGLair EU/US, Hisense EU/US)
- Automatic token refresh on 401 — no manual re-authentication needed
- Correct `display_temperature` decoding (lookup-table formula derived from FGLair 3.4.2 APK)
- Brand icons in `brand/` directory for HA integrations panel
