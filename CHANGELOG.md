# Release notes

## v0.1.0-beta.1 · 2026-12-11

First public beta candidate. Native controller baseline `06a0f0e`, superseding the separate July source export at `2fd5d15`.

- KitCom USB charging control, optional read-only RS485 diagnostics, no BLE dependency.
- Local SDM630 measurements, independent stale-data supervision, checked starts and current increases, verified headroom before recovery.
- Manual ownership, pause, configurable grid boost, renewable completion and separation of vehicle presence from measured charging.
- New public installer with a dedicated service user, local credentials, release directories, upgrade and code rollback.
- Authenticated loopback dashboard and REST API. First boot is monitoring only. No raw station setup, reset, commissioning or coil writes over HTTP.
- An explicit stop cancels in-flight decisions and latches pause in control mode. Unplugging while off leaves automatic operation off.
- Optional native HA package, vehicle-independent entity mapping, optional energy history card with reset detection and explicit price availability.

### Migration

Install separately from the July preview. The legacy wizard, remote administration scripts, Bluetooth package and production restore tool have been retired. Do not copy private runtime files or an old unit. Legacy trip profiles, household notifications, inverter priority automations and remote device maintenance are outside this beta. See [validation](docs/VALIDATION.md) for field checks still outstanding.
