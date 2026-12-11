# Native gateway API

KitCom USB is the only control channel. The native driver reads the station through a serial session at 115200 baud. RS485 uses a separately selected port for Modbus diagnostics. The public HTTP interface has no coil, reset, station configuration or persistent current-ceiling writes.

Use a protected connection and authenticate all requests as described in [SECURITY](../SECURITY.md). Browser requests use Basic auth. Home Assistant uses its own gateway token. POST requests require `Content-Type: application/json` and a flat JSON object, maximum 16 KiB. Check the HTTP status **and** the JSON `ok` or access fields. Acknowledgement from the controller does not prove that the vehicle is drawing power.

## Reading state

| GET | Meaning |
| --- | --- |
| `/api/access` | Control permission, commissioning reason, serial configuration and permitted amp range |
| `/health` | HTTP service and cached wallbox communication. HTTP availability alone does not establish a working cable |
| `/api/control/status/compact` | Recommended HA poll. Mode, decision, sample age, phase, grid and wallbox readings |
| `/api/control/status` | Full diagnostic payload including raw local readings. Keep private |
| `/api/control/config` | Runtime parameters. Host credentials are not part of this response |
| `/api/kitcom/current/snapshot` | Direct read including state, requested current and actual current when reported |
| `/api/kitcom/status` | Slower station diagnostics. Can include hardware identifiers |
| `/api/rs485/status` | Status of the optional, explicitly configured diagnostic adapter |
| `/api/solar-follow` | Local measurements and optional HA chart data |

Use the compact cached response for routine polling. Avoid simultaneous direct serial queries. Report an active session only when local measurements support that interpretation. State B with a nonzero setpoint and no current is waiting.

## Requests that change operation

| POST | JSON fields | Behaviour |
| --- | --- | --- |
| `/api/control/stop` | `{}` | Request withdrawal of authorization. Also pause subsequent automatic restarts when commissioned |
| `/api/control/mode` | `mode` | One of `off`, `raspi_auto`, `manual`, `safe` or `ha_primary` |
| `/api/control/config` | One or more SOC thresholds | Rejects site settings, credentials and path changes |
| `/api/control/target-current` | `amps`, `source`, optional `reason` | Guarded current request including start if idle |
| `/api/kitcom/current/set` | `command` must be `CC`, `amps` | Preview by default. The dashboard supplies explicit confirmation for a live adjustment without a start |
| `/api/control/heartbeat` | Controller metadata | For an external HA Primary controller only |

Target current is an integer in the commissioned range. The public package uses source `MANUAL` after switching to manual mode. External HA Primary targets must use `HA`. The smart controller retains sensor freshness, headroom and physical-state checks at the serial boundary. There is no API opt-in for control permission.

A rejected configuration or invalid input returns a client error. A rejected guarded action can return HTTP 409. On timeout, check the last command, stored settings and actual wallbox state before issuing another command. Never loop on a failed start.
