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

Both control status routes read the controller's latest observation without serial I/O.

| Field | Interpretation |
| --- | --- |
| `kitcom_age_s` | Seconds since the USB poll began after acquiring the serial port, or null if its timestamp is missing or invalid |
| `kitcom_stale` | True if the USB reading is unavailable, invalid, older than 15 seconds or replaced by an RS485 observation |
| `rs485_age_s` | Age of the optional RS485 reading in seconds, or null |
| `authorization_uncertain` | The controller attempted to authorize a start and is still waiting for a confirmed withdrawal after an ambiguous response |

Read `wallbox_operational_source` with these fields. A recent RS485 sample cannot make stale USB data fresh. The health endpoint evaluates only the selected source. Treat a null current as unavailable. Zero indicates a measured zero. A USB setpoint is a limit, even when it matches the last command exactly.

During a start, the controller discards the old idle sample before authorizing charging. For up to 15 seconds, `decision.reason` can show `actuation_in_progress` while that sample is missing. This grants no permission to increase current. If communication fails, `wallbox_offline` leaves the physical load unknown. Check an independent meter before assuming the vehicle has stopped.

## Requests that change operation

| POST | JSON fields | Behaviour |
| --- | --- | --- |
| `/api/control/stop` | `{}` | Request withdrawal of authorization. Also pause subsequent automatic restarts when commissioned |
| `/api/control/mode` | `mode` | One of `off`, `raspi_auto`, `manual`, `safe` or `ha_primary` |
| `/api/control/config` | One or more SOC thresholds | Rejects site settings, credentials and path changes |
| `/api/control/target-current` | `amps`, `source`, `manual_session` for manual control, optional `reason` | Guarded current request including start if idle |
| `/api/control/target-power` | `watts`, `source`, `manual_session` for manual control, optional `reason` | Converts power to a current target and applies the same checks |
| `/api/kitcom/current/set` | `command` must be `CC`, `amps`, `manual_session` for a live adjustment | Preview by default. The dashboard supplies explicit confirmation for a live adjustment without a start |
| `/api/control/heartbeat` | Controller metadata | For an external HA Primary controller only |

Target current is an integer in the commissioned range. The public package uses source `MANUAL` after switching to manual mode. External HA Primary targets must use `HA`. The smart controller retains sensor freshness, headroom and physical-state checks at the serial boundary. There is no API opt-in for control permission.

A rejected configuration or invalid input returns a client error. A rejected guarded action can return HTTP 409. On timeout, check the last command, stored settings and actual wallbox state before issuing another command. Never loop on a failed start.

## Manual control and stop

1. Select manual mode with an authenticated POST to `/api/control/mode` using `{"mode":"manual"}`. Read the opaque `manual_session` value from the successful response.
2. Include that value unchanged as `manual_session` in current or power target requests from `MANUAL` or `WEB_UI`. A live `/api/kitcom/current/set` request also requires it. A dry run does not. Keep using the normal HTTP credentials on every request.
3. Discard the value after Stop or a mode change. Select manual mode again only when the operator intends to resume manual control. HA Primary continues to use source `HA` and requires mode `ha_primary`.

**Stop requires normal authentication only.** Send `{}` to `/api/control/stop` even if you have no manual session. The stop response and both full and compact control status include `pause_persisted` (boolean or null) and `pause_warning` (text or null). A storage failure can leave the pause in memory only. If persistence fails, read the warning and check the stored mode before restarting the gateway. A null value gives no confirmation of persistence.

## Interpreting KitCom replies

The gateway requires an explicit `CAU:1` for authorization and `CAU:0` for withdrawal. A command echo, unrelated telemetry, a refusal or contradictory values cannot confirm either operation. A current write requires the requested current field and exact amp value. The driver accepts both `CC:8` and `CC:08` for 8 A.

The driver joins fragments on the same open port until it sees CR or LF. A line that began before a query cannot confirm its reply. A measured current (`CCI`) must originate in the current poll.

### Live current changes

1. After an acknowledged write during active charging, the driver checks the requested limit with `CC?`. If the value is missing it saves the first reply in `readback_first` and repeats the query once. It never repeats the write for verification. A refusal, error or conflicting value blocks recovery. Stop retains priority.
2. If both queries lack the value, the controller can still confirm its own live adjustment on the next independent USB poll. That poll must complete within 15 seconds of command completion, show state C or E and confirm the exact limit in the dedicated reply. An intervening write or Stop invalidates the pending check. Direct `/api/kitcom/current/set` requests have no pending check.
3. On late confirmation, full control status records the original error, HTTP status and timestamps in `last_command.late_readback`. The log event is `kitcom_current_confirmed_late`. The original HTTP response stands. Check actual draw separately.

### Start and stop

In standby state B a prepared limit can still read as the previous value until authorization. If the authorization reply also reports a current limit, it must agree with the prepared value.

A missing or contradictory acknowledgement after transmitting an authorization request triggers an immediate withdrawal attempt. This also applies if the station enters an active state and its dedicated current reply fails to confirm the prepared target. The supervisor retries an unconfirmed withdrawal and blocks further starts and increases while it is pending.

Authorization can leave the vehicle waiting. Verify actual current independently after a start, adjustment or stop. A missing confirmation leaves the outcome uncertain, even if the request reached the station.
