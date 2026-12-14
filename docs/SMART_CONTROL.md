# Smart control and sensor mapping

## Operating states

| Selection | Behaviour |
| --- | --- |
| Monitor only | No automatic actuation or software load protection. Read the station even without a meter. Authenticated STOP remains available |
| `off` | Control commissioned, no automatic regulation. The electrical watchdog remains active. Removing the cable leaves this mode off |
| `manual` | Operator controls current. The default return to Auto requires a fresh physical connected-to-disconnected transition |
| `raspi_auto` | Local decisions from the meter and optional vehicle and home battery observations |
| `safe` | Pause. Automatic restart stays suspended across cable changes. Select Auto explicitly to resume |
| `ha_primary` | External controller with heartbeat and targets. Only for an independently configured HA automation. The example package does not send periodic targets |

STOP requests immediate withdrawal of authorization. In commissioned mode it also latches pause. A failed serial response leaves the physical outcome uncertain. Confirm the result at the station. A software stop is not electrical isolation.

Select **Manuale** before starting or applying a live current from the web dashboard. Each manual selection creates a [new session](KITCOM_USB.md#manual-control-and-stop). Stop, a different selection, an observed unplug or a controller restart invalidates earlier requests. Clients must discard old session IDs. An HA Primary integration continues to use its own mode and source.

When storage fails, a Stop can reach the station while the pause exists only in memory. Treat a pause warning as unresolved until the pause is saved. The gateway may reload the last saved mode on restart. In monitor mode Stop requests withdrawal without storing a pause.

## Station readings

Monitor mode reads KitCom even without an SDM. During commissioned operation the controller polls the station once per cycle with valid meter data. It counts time spent on serial I/O toward the configured interval, which defaults to 10 seconds. Final command checks still read the station at the write boundary.

A station sample is usable for up to 15 seconds. The controller publishes the post-write observation as soon as the station responds. It discards earlier polls after a write or Stop. An acknowledged limit can bridge a poll in progress for up to 15 seconds and expires on a later write attempt. Subtracting existing vehicle load from projected demand requires actual measurements after the write completes.

Each USB poll asks for `State?`, `CC?`, `CCS?` and `CCEl?`. The driver spreads optional diagnostics across polls, starting with `Error?`. The nominal 0.8-second budget allows one extra query per poll at the default timeout. Each diagnostic expires independently after ten minutes. Expect gaps while the cache fills. Diagnostics cannot refresh state, current or limits.

Optional RS485 diagnostics can be reused for 30 seconds while USB works. A USB failure triggers a fresh RS485 read if one was not already made in the same cycle. The operational age limit applies independently to each source. See [status fields](KITCOM_USB.md#reading-state).

## Electrical inputs

Only the native SDM path supplies critical measurements in the public runtime. The encrypted ESPHome API must expose these sensor names (matched case-insensitively).

| Measurement | Unit | Meaning |
| --- | --- | --- |
| SDM630 Total Power | W | Signed net total, positive import, negative export |
| SDM630 L1 Current | A | Measured phase current |
| SDM630 L1 Active Power | W | Signed active power on the charging phase |
| SDM630 L1 Voltage | V | Positive line voltage |
| SDM630 L2 Active Power, SDM630 L3 Active Power | W | Optional individual phases. Fresh readings of all three phases can supply the signed sum if the total is absent |

Use one unambiguous reading for each name. Unit conversion and wiring polarity are site-specific. Verify readings at idle and under known load, including the sign during export. The current model assumes charging on **L1 only**. Never use derived inverter load, import or export in place of the meter.

Critical inputs retain their own sample times. A newly published import template, HA heartbeat or inverter value cannot renew a missing phase measurement. The watchdog uses the stricter of the configured timeout and 15 seconds. A separate ESPHome reconnect after stale telemetry is not extra permission to charge.

The watchdog's age ceiling applies to meter samples independently of station freshness. The time to actual load removal also depends on scheduling, serial access, station response and the vehicle. The watchdog captures the triggering sample in memory and requests Stop before submitting its log event. The log writer has a 256-entry queue. If storage stalls or fails, records can be dropped. Full and compact status expose the `log_dropped` counter for this process. Use event timestamps when inspecting the recorded order.

The controller checks site limits, measured load and projected additional draw before starting or increasing current. It checks again at the serial boundary. During a loss of electrical telemetry the controller can request STOP. Recovery needs fresh measurements and stable headroom after the lockout. In Auto a new start is possible when the charging policy also permits it. Manual operation can require a new explicit request. A gateway outage removes this software supervision.

### Tracking grid import

The target applies to net SDM import across all three phases. The initial calculation adds the remaining grid margin to measured EV power, divides by L1 voltage and rounds down to whole amps. The vehicle may draw less current (`CCI`) than the station offers (`CC`). Small changes normally fall below `min_change_delta_a`.

In `raspi_auto` with grid charging enabled or SOC boost active, the controller can trim `CC` in 1 A steps near a positive grid target. This requires ESPHome meter data and measured draw in KitCom USB state C or E. Manual control and renewable completion use their own policies.

- A 1 A increase needs two observations with the same limit and target. Every critical SDM timestamp and the KitCom timestamp must advance after the last write attempt. Refreshing the dashboard cannot advance these readings.
- The grid margin must cover 1 A at the measured L1 voltage plus 50 W. The controller checks projected load at the full proposed limit, station and cable limits, L1 constraints and restart delays. It checks headroom again just before writing.
- After a step, measured EV current must rise by at least 0.25 A from the last pre-write reading before another increase. A household load switching off cannot confirm that response. If import exceeds the target, the controller can reduce the limit based on the excess watts.

Check `grid_margin_w` and `grid_tracking` in `decision.details` for the remaining margin and the reason for holding or trimming. Compare `target_amps_raw`, `automatic_current_ceiling_a` and `ev_draw_credit_fresh` if import stays below target. Whole-amp steps, vehicle demand or a tighter phase limit can leave unused capacity.

### Loss of three-phase inverter support

The controller can reserve headroom for a sudden loss of inverter output. **Before enabling control** at a site with an inverter, verify that it supplies roughly balanced power across three phases. For battery systems, check that the fixed thresholds below suit the battery chemistry and model. Verify sensor units and polarity. These software estimates cannot replace battery or electrical protection.

- A reported home battery SOC at or below 35% or a recent [pack warning](#optional-battery-pack-signals) triggers the reserve calculation. This threshold is independent of the adjustable battery start threshold and the vehicle SOC target.
- With no warning, SOC above 35% reported within 24 hours and an online inverter report within 180 seconds, the controller relies on reactive protection.
- When battery status is uncertain, the reserve calculation requires recent positive discharge or at least 1,200 W of estimated export per phase.

The estimate uses the larger of two indications of support per phase.

- The larger measured export on L2 or L3. If either phase reading is unavailable or stale, the estimate uses the positive part of `(L1 power − total power) / 2`.
- One third of battery discharge power, using data at most 30 seconds old. Battery charging adds no headroom.

For estimated support of Q watts per phase, the controller adds 3 × Q to net import, Q to L1 power and Q divided by L1 voltage to L1 current. The tightest projected limit applies. Only fresh, measured EV draw after the latest write attempt counts toward existing load. Phase imbalance and local consumption can hide part of the loss. Solar generation and readings from different scans can also make the estimate conservative.

| Decision reason | Meaning |
| --- | --- |
| `compensation_loss_reduce` | Lower the live current without starting a session. A failed reduction triggers a Stop request |
| `compensation_loss_stop` | Request Stop when the minimum current cannot fit, feedback is insufficient for a safe reduction or the watchdog detects a loss under load |
| `compensation_waiting_feedback` | Wait for fresh measurements after a current change |
| `compensation_waiting_headroom` | Hold automatic restart until projected headroom covers the minimum |

At any SOC the watchdog can request Stop between control cycles. It looks for a rise of at least 1,200 W in total or L1 power that reaches the corresponding soft limit, together with a fall in discharge of at least 1,200 W or in measured phase export of at least 400 W. A projected hard overload with a pack warning or insufficient feedback can also trigger Stop.

These checks also apply during grid boost and manual charging. Actual hard limits and stale meter data take priority. Inspect `compensation_reason`, `compensation_loss_w`, `compensation_ceiling_a` and `compensation_hard_exposed` in the full decision details when the reserve applies. Software cannot guarantee that load will fall before a supply trip.

## Optional data from Home Assistant

Set `HA_URL`, `HA_TOKEN` and `EVCHARGE_HA_ENTITIES` in the root-owned environment. The last setting names a service-readable JSON file such as `/var/lib/evcharge-gateway/config/ha-entities.json`. Omit unused keys. The [HA guide](../home-assistant/README.md) has a copyable vehicle and battery example.

- `sensors` supports `ev_soc_pct`, `ev_soc_updated_at`, `ev_charging`, `ev_plugged`, `pv_power_w`, `pv_battery_soc_pct`, `pv_battery_power_w` and `pv_inverter_connected`. Use percentages, booleans, W (positive battery discharge), and a timezone-aware ISO timestamp for the vehicle update.
- `power` supplies optional chart series in W. Keys are `pv_w`, `total_consumption_w`, `wallbox_power_w`, `ev_consumable_w`, `target_power_w`, `grid_import_w`, `grid_export_w`, `battery_charge_w` and `battery_discharge_w`.
  The live chart accepts HA wallbox power only when reported in the past 30 seconds. Otherwise it checks the latest local measurement again.
- `energy` maps HA recorder statistics in kWh. Supported keys are `pv_kwh`, `import_kwh`, `export_kwh`, `wallbox_kwh`, `battery_charge_kwh` and `battery_discharge_kwh`.

Each value is a single HA sensor or binary sensor ID. An unreadable or invalid mapping selects monitoring. Without vehicle data there is no SOC boost. Without valid inverter availability and battery SOC, battery assistance is withheld. Signed SDM surplus remains usable. Chart inputs never authorize charging.

### Optional battery pack signals

Map each available input explicitly under `sensors`. Replace the pack number `1` with `2`, `3` or `4` for additional packs. The controller does not infer entity names. Any one mapped warning reported within 24 hours can restrict charging even if aggregate SOC is high.

| Mapping key | Numeric warning condition |
| --- | --- |
| `pv_pack_1_soc_pct` | Pack SOC is 0% |
| `pv_pack_1_min_cell_v` | Minimum cell voltage is 0 to 3.00 V inclusive |
| `pv_pack_1_warning_flags` | Warning flags are greater than zero |
| `pv_pack_1_protect_flags` | Protection flags are greater than zero |

## SOC settings

1. **Grid boost** (`ev_grid_boost_until_soc_pct`, 0–100%). Below this level and with a valid vehicle SOC, Auto uses available headroom up to its configured target and safety limits. Vehicle SOC has a maximum age of 45 minutes for boost. A vehicle timestamp, when mapped, takes precedence over HA refresh time.
2. **Home battery threshold** (`pv_battery_start_soc_pct`, 22–100%). Enables battery assistance subject to data availability and meter feedback. Surplus generation can work independently.
3. **Low-SOC minimum start** (`ev_low_soc_force_start_pct`, 0–100%). Optional minimum-current rule when grid boost is disabled. A value of zero disables it.

After boost, Auto can continue from local generation or available storage. Reaching the threshold never changes the vehicle's own AC charge limit. A setting change does not override pause, stale measurements, hard limits or the recovery gate.
