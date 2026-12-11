# Release notes

## v0.1.0-beta.3 · 2026-12-11

This beta fixes a race where a delayed manual request could authorize charging after Stop. It also removes synchronous log writes from the watchdog and tightens KitCom reply checks.

**Upgrade the gateway, dashboard and optional Home Assistant package together.** Select Manuale before using Start or Apply. Custom manual clients must pass the `manual_session` returned by the mode request. Old or missing sessions are rejected. Stop remains available with the usual authentication, including in monitor mode.

- Stop invalidates pending requests and the previous manual session. A fresh selection creates a new session. The dashboards distinguish a confirmed stop request from a pause that could not be saved.
- The electrical watchdog requests Stop before logging. A bounded background queue prevents blocked storage from delaying stop requests and retries. The 15-second measurement age ceiling and electrical checks remain in place.
- Start and Stop require the corresponding KitCom acknowledgement. Active current changes require a matching readback. Missing measurements stay unknown, distinct from a measured zero.
- The installer requires monitoring mode for upgrades and rollback. It preserves the previous release link on failure and supports `--recover` for interrupted installations.

See the [API changes](https://github.com/zampix1/evcharge-legrand/blob/v0.1.0-beta.3/docs/KITCOM_USB.md), [HA guide](https://github.com/zampix1/evcharge-legrand/blob/v0.1.0-beta.3/home-assistant/README.md) and [upgrade procedure](https://github.com/zampix1/evcharge-legrand/blob/v0.1.0-beta.3/docs/INSTALL.md#5-upgrade-or-roll-back). Validation uses simulated devices and isolated test services. Physical timing, ARM64 commissioning and live HA checks remain open.

## v0.1.0-beta.2 · 2026-12-11

This update changes CI, release packaging and documentation only. The gateway, installer, dashboard and Home Assistant integration are unchanged. If you already run beta.1, you can keep your installation as it is.

- GitHub Actions now checks how the same energy readings fall on different calendar days in UTC and Europe/Rome. The full Python suite uses the Rome time zone expected by the existing fixtures.
- The workflow quotes the pip command containing `--only-binary=:all:` so YAML parses it correctly. The pinned GitHub Actions use the Node.js 24 runtime.
- The release workflow scans for credentials and builds a ZIP named after the Git tag. Each ZIP includes a `SHA256SUMS` manifest. The matching `.zip.sha256` file lets you verify the download before extraction.
- Eligible beta tags automatically publish a GitHub pre-release after the checks pass. Use the packaged ZIP and its checksum from [Releases](https://github.com/zampix1/evcharge-legrand/releases).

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
