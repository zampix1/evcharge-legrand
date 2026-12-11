# Troubleshooting the beta

Start with the vehicle disconnected on a test installation. Inspect the local service and use the read-only diagnostics in [the API guide](KITCOM_USB.md).

| Observation | Check |
| --- | --- |
| Browser cannot connect | The listener defaults to loopback. Check the SSH tunnel, service status and local port |
| HTTP 401 or 403 | Browser login, separate HA token, proxy headers and `/api/access`. Control opt-in cannot be changed through the API |
| `monitor_only` | Normal on first boot. The software load controller is not active. The station can be charging independently |
| `invalid_ha_mapping` | Verify the optional JSON path, file ownership, field names and sensor IDs. Remove the setting to omit HA metadata |
| `invalid_limits` or `invalid_configuration` | Check YAML types, state, CC, the configured current range, soft/hard pairs and freshness. Do not copy production settings |
| `meter_unconfigured` or `sensor_stale` | Confirm the native encrypted endpoint, unit names and fresh physical measurements. A heartbeat or refreshed template is insufficient |
| KitCom unavailable | Verify the selected device and serial permissions, separate RS485 port, competing readers and station status |
| Vehicle connected but waiting | Check actual current, wallbox state, charge schedule and the vehicle limit. Inspect safety reason, recovery time and available headroom |
| Charging stopped | Compare meter sample ages, L1 current and power, net grid power and controller decision. A sample preceding an outage cannot establish the exact peak |
| Charge was stopped manually | STOP also pauses automatic operation when commissioned. Verify actual current has fallen. Resume only after resolving the cause |
| Red fault indication or stuck cable | Stop attempts to charge. Follow the station and vehicle instructions or obtain qualified service. No reset or unlocking automation is included |

In commissioned operation loss of the meter can trigger a stop request. In monitor mode the software does not intervene automatically. If the gateway is unreachable or the command fails, use the physical controls and verify the outcome separately. Save diagnostic evidence privately. See [security notes](../SECURITY.md) before sharing.

## Retirement

Outside charging, disable the managed service with `sudo systemctl disable --now evcharge-gateway`. Verify its inactive state. Archive the private environment and configuration separately if required. The paths in [INSTALL](INSTALL.md) identify the managed files. Remove only files, service registrations and accounts created by this installation after checking ownership. Reload systemd after retiring the unit. This release intentionally does not delete private backups.
