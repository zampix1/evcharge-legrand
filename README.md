# EVCharge Legrand

**Local monitoring and guarded charging for a compatible Green'Up wallbox.**
Raspberry Pi · native KitCom USB · optional RS485 diagnostics · optional Home Assistant.

**Public beta** for testers with a separate Raspberry Pi and a verified installation. This independent project is unaffiliated with Legrand, BTicino or any vehicle manufacturer. The dashboard and Home Assistant controls are in Italian. The installation guide is in English.

![Dashboard in monitor mode with simulated vehicle, station and meter readings](docs/dashboard.png)

*Example with simulated readings. The car is already drawing power. In monitor mode the gateway observes it and only accepts a deliberate, authenticated stop request.*

## What you need

| Use | Requirements |
| --- | --- |
| Inspect the dashboard and station | 64-bit Raspberry Pi OS, systemd, Python 3.11+, a compatible station and its identified KitCom USB serial connection |
| Read Modbus diagnostics | Separate RS485 adapter, explicitly selected. Optional |
| Start, adjust current or run automatic control | Configured native ESPHome SDM630, signed net power, wallbox on L1, verified limits, explicit control opt-in |
| Add vehicle SOC, PV and home battery data | Optional Home Assistant API and an explicit sensor map. No specific car brand required |
| See daily energy and estimated cost | Optional HA card and a dedicated cumulative energy meter at the wallbox |

The native driver was developed on a Green'Up installation. Compatibility across all models, regional variants and firmware versions is unverified. Three-phase **metering** is supported. This controller models a **single-phase L1 charging load**. Keep it in monitoring on other topologies. An unverified station, active fault or locked connector requires the manufacturer's procedure.

## Start here

**Upgrading to beta.5?** Update the gateway, bundled dashboard and optional [Home Assistant package](home-assistant/README.md) together, then reload the browser. Review the [inverter assumptions](docs/SMART_CONTROL.md#loss-of-three-phase-inverter-support) before enabling control. The controller can now reserve headroom for lost inverter output. The new [battery pack inputs](docs/SMART_CONTROL.md#optional-battery-pack-signals) are optional.

**Coming from beta.1 or beta.2?** The [manual API](docs/KITCOM_USB.md#manual-control-and-stop) now requires a fresh manual session. On the dashboard select **Manuale** before Start or Apply. Stop remains accessible independently. Read the [upgrade and recovery instructions](docs/INSTALL.md#5-upgrade-or-roll-back) first.

Open [Releases](https://github.com/zampix1/evcharge-legrand/releases) and choose a beta. Download the `evcharge-legrand-v*.zip` asset and its matching `.zip.sha256` file. Follow the [archive verification steps](docs/INSTALL.md#verify-the-download) before installation.

From the extracted directory, preview settings without installing software or opening a serial device.

```bash
python3 raspi-gateway/install_wizard.py --plan
```

Read the [installation and rollback guide](docs/INSTALL.md) before running the wizard on a test Pi.

```bash
python3 raspi-gateway/install_wizard.py --list-ports
sudo bash raspi-gateway/install.sh
```

The installer leaves the service stopped, with control disabled, automatic mode off and both EV charge thresholds at zero. It generates separate credentials for browsers and automation. Follow the [first-start checklist](docs/INSTALL.md#3-inspect-the-first-start) to connect through a local SSH tunnel. The default HTTP listener is `127.0.0.1:8080`.

## How it works

```text
KitCom USB <----> Gateway on Raspberry Pi <----> Authenticated local dashboard
RS485       ---->       |       ^                        |
SDM630 / ESPHome ------>+       |                Optional HA controls
Vehicle and battery metadata ---+                    via REST
```

- A guarded start requires fresh electrical measurements. The independent watchdog caps their age at 15 seconds. The software cannot guarantee uninterrupted charging or prevent every meter trip.
- The current limit, physical current, vehicle connection and observed charging state are distinct. A requested setpoint alone does not confirm energy flow.
- The configurable grid boost ends at the vehicle SOC threshold. Solar surplus and eligible battery discharge can continue charging. The car retains its own final AC limit.
- Local monitoring works without the vendor cloud, a car account or Home Assistant. The base HA package uses built-in cards and has no startup automation.

## Guides and validation

- [Installation](docs/INSTALL.md) · [Control logic and sensor mapping](docs/SMART_CONTROL.md) · [API and diagnostics](docs/KITCOM_USB.md)
- [Home Assistant](home-assistant/README.md) · [Troubleshooting](docs/PLAYBOOK.md) · [Security and reporting](SECURITY.md)
- Manuali in italiano · [Uso quotidiano](docs/manuals/EVCHARGE_MANUALE_UTENTE_BASE.md) · [Soglie e modalità](docs/manuals/EVCHARGE_MANUALE_UTENTE_AVANZATO.md) · [Verifiche tecniche](docs/manuals/EVCHARGE_MANUALE_TECNICO.md)
- [Release notes](CHANGELOG.md) · [Tests and open hardware checks](docs/VALIDATION.md) · [Release procedure](docs/PACKAGE.md)

## License

[MIT](LICENSE). The release contains the independent gateway implementation. Manufacturer firmware, mobile applications, private device captures and vehicle artwork are excluded.
