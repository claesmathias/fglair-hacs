# FGLair — Home Assistant Integration

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)
[![GitHub release](https://img.shields.io/github/v/release/claesmathias/fglair-hacs)](https://github.com/claesmathias/fglair-hacs/releases)
[![License](https://img.shields.io/github/license/claesmathias/fglair-hacs)](LICENSE)

A HACS custom integration for **Fujitsu FGLair** and **Hisense** air conditioners. Controls your AC units via the Ayla Networks cloud API — the same backend used by the official FGLair and Hisense apps.

---

## Supported hardware

| Model pattern | Series | Notes |
|---|---|---|
| `AP-W[ACDF]nE` (e.g. AP-WD1E, AP-WF2E) | Fujitsu FGLair | Full support incl. swing |
| `AP-WBnE` | Fujitsu FGLair B-series | Full support incl. swing (no room temperature, as in the app) |
| AEH-W4B1 / AEH-W4E1 based units | Hisense AC | Full support incl. swing |

Any unit that can be controlled via the official **FGLair** or **Hisense Home** mobile app should work.

---

## Prerequisites

- An active account in the **FGLair** or **Hisense Home** app
- Your AC unit(s) already connected and visible in the app
- Home Assistant 2024.1 or newer

---

## Installation

### Via HACS (recommended)

1. Open HACS → **Integrations** → ⋮ menu → **Custom repositories**
2. Add `https://github.com/claesmathias/fglair-hacs` with category **Integration**
3. Search for **FGLair** and click **Download**
4. Restart Home Assistant

### Manual

1. Copy the `custom_components/fujitsu_airstage` folder to your HA `config/custom_components/` directory
2. Restart Home Assistant

---

## Setup

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **FGLair**
3. Enter your credentials and select the correct app / region:

| App | Region | Use if… |
|---|---|---|
| **Fujitsu FGLair (EU)** | Europe | You use the FGLair app in Europe |
| **Fujitsu FGLair (US)** | United States | You use the FGLair app in the US |
| **Fujitsu FGLair (China)** | China | You use the FGLair app with country set to China |
| **Hisense (EU)** | Europe | You use the Hisense Home app in Europe |
| **Hisense (US)** | United States | You use the Hisense Home app in the US |

---

## Features

Each AC unit is exposed as a **Climate** entity with the following controls:

| Feature | FGLair / FGLair-B | Hisense AC |
|---|---|---|
| HVAC modes | off / auto / cool / heat / dry / fan only | off / auto / cool / heat / dry / fan only |
| Fan modes | auto / quiet / low / medium / high | auto / lower / low / medium / high / higher |
| Swing (vertical) | ✅ on / off (if the unit supports it) | ✅ on / off |
| Target temperature | 16–30 °C in heat, 18–30 °C otherwise; 0.5 °C steps (1 °C on B-series) | 16–30 °C (1 °C steps) |
| Current temperature | ✅ (indoor sensor; not on B-series) | ✅ (indoor sensor) |
| Minimum Heat (10 °C) | shown as heat at 10 °C, `minimum_heat` attribute | — |
| Polling interval | 30 seconds (push in local mode) | 30 seconds |

Extra entities per unit (only when the unit reports the value):

| Entity | Type | Notes |
|---|---|---|
| Room temperature | sensor | indoor sensor of the unit (A/F units) |
| Outdoor temperature | sensor | outdoor unit sensor; much fresher in local mode |
| Error code | sensor (diagnostic) | code as shown on the unit's display, e.g. `0A`, `none` when OK |
| Error | binary sensor (problem) | on while the unit reports an error |
| Filter cleaning | binary sensor (problem) | on when the filter-sign is lit |

Controls per FGLair unit, created only when the unit supports them (the same `device_capabilities` check the app uses):

| Entity | Type | Notes |
|---|---|---|
| Horizontal swing | climate `swing_horizontal_mode` | HA 2024.12+; otherwise use the Horizontal airflow select |
| Vertical airflow | select | `swing` or a louvre position, 1 = top |
| Horizontal airflow | select | `swing` or a louvre position, 1 = leftmost |
| Economy | switch | not while Minimum Heat or coil dry is active |
| Powerful | switch | only while the unit is running, not in Minimum Heat |
| Outdoor unit low noise | switch | |
| Energy-saving fan | switch | not while Minimum Heat is active |
| Coil dry | switch | |

Picking an airflow position stops the swing on that axis, as in the app.

---

## Cloud or local control (FGLair units)

Each FGLair (Fujitsu) unit can be controlled through the FGLair cloud or **locally**, over your own network with the Ayla **LAN protocol** (the same one the mobile app uses when it is on the same WiFi). Pick per unit with the **Connection** setting on its device page (Settings → Devices & Services → FGLair → the unit). Switching takes effect at once. Units start in cloud mode. Hisense units are cloud-only.

| | Cloud | Local |
|---|---|---|
| State updates | every 30 s | pushed within a second |
| Commands | through the FGLair cloud | straight to the unit, read back to confirm |
| Internet or cloud down | unavailable | keeps working, also after a Home Assistant restart |
| Outdoor temperature | often not reported | yes |

In local mode the cloud is still used for login, the LAN key and the unit's IP address. While a unit's local connection is down, the cloud **stands in** for its status and commands, and a change the unit doesn't confirm locally within 15 s is sent through the cloud. The Connection setting's `connected_via` attribute (and the climate entity's `connection` attribute) shows which path is in use right now.

Local mode uses [aioayla-lan](https://github.com/Dr-Blank/aioayla-lan), developed against FGLair units. It is gentle with the unit's WiFi adapter: a unit that stops responding is retried with growing pauses, and after the adapter restarts it is left alone for 10 minutes before local control resumes.

**Requirements**
- Home Assistant and the AC units are on the same network (the units must be able to reach Home Assistant).
- The units connect back to Home Assistant on **TCP port 47823**. Allow it in your firewall; if Home Assistant runs in Docker, use host networking.
- **Don't use another cloud integration that refreshes the unit** (such as Home Assistant's built-in Fujitsu FGLair integration) for units in local mode: each refresh makes the unit ignore local commands for about 2 minutes. Opening the FGLair app is fine. Only one local controller works at a time, so also stop the AirCon add-on for these units.

**Options** (Settings → Devices & Services → FGLair → Configure)

| Option | Default | Use |
|---|---|---|
| Units controlled locally | none | the same choice as each unit's Connection setting |
| Local port | 47823 | change it if another service uses the port. If the port is taken, Repairs shows *FGLair local control could not start* and the units stay on the cloud |
| Home Assistant IP address | auto | the address the units should connect to, if auto-detection picks the wrong interface |

---

## Troubleshooting

### Integration not found after install
Make sure you restarted Home Assistant after copying the files or installing via HACS.

### Authentication fails
- Double-check your email and password — use the same credentials as the mobile app.
- EU and US accounts are on separate servers; make sure you selected the correct region.

### Temperature shows as 0 °C or very wrong value
Open an issue with your device's `oem_model` value (visible in the device info page in HA).

### Cannot connect / timeout
If the cloud can't be reached for about 90 seconds (internet outage, Ayla maintenance), **Settings → System → Repairs** shows a message. With local mode active for every unit it is a warning (*FGLair cloud connection lost — running locally*) and everything keeps working. Otherwise it is *FGLair cloud connection lost* and units without a local session become unavailable. Both clear automatically when the connection returns.

### Local mode does not connect
The unit keeps working through the cloud meanwhile (`connected_via: cloud`).
- Check that the units can reach Home Assistant on TCP 47823 (firewall, Docker host networking, VLANs).
- If Home Assistant has several network interfaces, set **Home Assistant IP address** in the options.
- Make sure no other integration refreshes the unit through the cloud, and no other local controller (AirCon add-on) is running.
- A unit whose WiFi adapter got stuck (it accepts a connection but ignores commands) needs a power cycle: switch the AC off at the breaker, wait a minute, switch it on and give it 10 minutes.
- Debug logging for `aioayla_lan` (below) shows the registration and session steps.

### A unit shows as unavailable
If the AC's WiFi adapter drops off, Repairs shows *<unit> is offline*. Check the unit's power and WiFi in the FGLair app; the message clears when it reconnects.

### Password changed
If FGLair rejects the stored password, Home Assistant shows a **Re-authenticate** prompt under Settings → Devices & Services. Enter the password you use in the mobile app.

### Logs
Enable debug logging by adding this to your `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.fujitsu_airstage: debug
    aioayla_lan: debug  # local mode sessions
```

---

## Credits

Protocol and authentication details derived from the excellent [deiger/AirCon](https://github.com/deiger/AirCon) project. Local mode runs on [aioayla-lan](https://github.com/Dr-Blank/aioayla-lan) by Dr-Blank, whose findings on FGLair adapters ([fujitsu-lan-ha](https://github.com/Dr-Blank/fujitsu-lan-ha)) shaped how this integration treats them. Temperature encoding formulas verified against the FGLair 3.4.2 APK.

---

## License

MIT — see [LICENSE](LICENSE).
