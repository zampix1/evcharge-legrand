# Raspberry Pi installation

The gateway is a local service for a KitCom USB wallbox. This beta starts in
**monitor mode** with charging commands blocked except for an authenticated
stop request. The installer neither starts the service nor enables it at boot.
Use a trusted release and a separate test Pi. Do commissioning and updates
outside a charging session, with the vehicle disconnected. The gateway assumes
the wallbox is on L1. Leave control disabled on an unverified installation.

## Verify the download

Choose a tag on [GitHub Releases](https://github.com/zampix1/evcharge-legrand/releases).
Save the packaged ZIP and its matching `.zip.sha256` file in a new, empty
directory on the Pi. GitHub's automatic **Source code** downloads omit the
generated manifest. Use the two assets whose names begin with `evcharge-legrand-v`.

In that directory, run the following commands with Bash, `sha256sum` and `unzip`.

```bash
sha256sum -c evcharge-legrand-v*.zip.sha256 &&
  unzip evcharge-legrand-v*.zip &&
  cd evcharge-legrand-v*/ &&
  sha256sum -c SHA256SUMS
```

The first check covers the archive. The second checks each extracted file
against the manifest. Continue only if both checks pass. For the build steps
and publication checks, see the [release procedure](PACKAGE.md).

## 1. Check the target

The target is 64-bit Raspberry Pi OS with systemd, Python 3.11 or newer,
`python3-venv`, a `dialout` group and internet access to obtain Python wheels.
The optional RS485 adapter is for diagnostics. Home Assistant is optional.
An SDM630 with the ESPHome native API and its encryption key is required to
enable control. The wizard never installs OS packages.

Run from the root of the extracted release on the Pi.

```bash
python3 --version
sudo apt-get update
sudo apt-get install -y python3-venv
python3 raspi-gateway/install_wizard.py --list-ports
python3 raspi-gateway/install_wizard.py --plan
```

The port list only enumerates device names. Identify KitCom yourself. Prefer a
stable `/dev/serial/by-id/...` path. The installer checks that each selected
path resolves to a serial device with group read/write access for `dialout`.
Two aliases for the same device are rejected. No Bluetooth setup is required.

Only prebuilt wheels are accepted. Direct versions are in
`raspi-gateway/requirements.txt`. Transitive versions are resolved on the Pi.
The offline release checks include a cross-platform resolution for Linux ARM64 on CPython 3.11. Other combinations can differ. To check
the exact Python version and architecture before installation, run the following
as an ordinary user in a temporary directory on the Pi.

```bash
checkdir="$(mktemp -d)"
python3 -m venv "$checkdir/venv"
"$checkdir/venv/bin/python" -m pip --isolated download --only-binary=:all: \
  -r raspi-gateway/requirements.txt -d "$checkdir/wheels"
```

A missing wheel stops installation before switching the active release. Record
the package name, `uname -m` and Python version when reporting it. The offline
installer tests simulate system commands and cannot verify binary availability.

## 2. Install with controls disabled

```bash
sudo bash raspi-gateway/install.sh
```

The interactive wizard prompts for a KitCom device, optional separate RS485
device, optional ESPHome host and three site limits. Alternatively, preview a
non-interactive installation. Replace the port below with your actual device.

```bash
bash raspi-gateway/install.sh --plan --kitcom-port /dev/ttyUSB0 \
  --meter-host meter.local --max-amps 8 --l1-hard-a 12 --contract-hard-w 3000
```

For installation, use `sudo bash` and omit `--plan`. Add
`--rs485-port /dev/ttySC0` only if you have identified a dedicated adapter.
`--plan` and its alias `--dry-run` work without devices, network or root.
The plan never generates or prints credentials.

The example values are placeholders. The installer sets minimum current to 8 A
and sets both maximum current values to the chosen wallbox ceiling. The L1 soft
limit starts 2 A below its hard limit. Initial L1 power limits use those values
times 230 V. The soft grid target starts at 90% of the total hard limit. Review
**all** these limits against your installation before allowing commands.
A configuration passing validation does not establish suitability for a site.

| Installed path | Purpose |
| --- | --- |
| `/opt/evcharge-gateway/current` | Link to root-owned code and a per-release virtual environment |
| `/etc/systemd/system/evcharge-gateway.service` | Service running as the dedicated `evcharge` account with supplementary `dialout` access |
| `/etc/evcharge-gateway/evcharge_control.env` | Root-only file, mode 0600, loaded by systemd |
| `/var/lib/evcharge-gateway/config/evcharge_control.yaml` | Service-owned runtime settings |
| `/var/lib/evcharge-gateway/evcharge_commands.jsonl` | Private local command log, created on demand |

The installer refuses to take over an existing user, service or private config.
Legacy deployments require a separate installation. Keep old credentials, old
controller settings and private logs out of the source tree.

## 3. Inspect the first start

The installer generates a unique browser password and a separate API token.
Use a private terminal on the Pi to read the browser password from
`EVCHARGE_WEB_PASSWORD`. Set `EVCHARGE_ESPHOME_HOST` and
`EVCHARGE_ESPHOME_KEY` there once the SDM source is available. Use the native API encryption key (32 bytes encoded as Base64). The port defaults to 6053. Leave `EVCHARGE_CONTROL_ENABLED=0`.

```bash
sudoedit /etc/evcharge-gateway/evcharge_control.env
sudo systemctl start evcharge-gateway
sudo systemctl status evcharge-gateway --no-pager
curl -u evcharge http://127.0.0.1:8080/api/access
curl -u evcharge http://127.0.0.1:8080/api/kitcom/status
curl -u evcharge http://127.0.0.1:8080/api/control/status
```

Each curl invocation prompts for the browser password. Expect
`control_enabled: false` and `reason: monitor_only` on first start. Confirm
the wallbox response and actual state, then compare the meter values with the
source over several consecutive updates. Critical measurements are total net
power in W, plus L1 current in A, active power in W and voltage in V. Check
the sign of total power against known import and export. The ESPHome entity
names must match the gateway's `ESPHomeProvider.FIELD_KEYWORDS`, including
`SDM630 Total Power`, `SDM630 L1 Current`, `SDM630 L1 Active Power` and
`SDM630 L1 Voltage`. Use a sample interval comfortably below 15 seconds.

The listener defaults to loopback only. To open the dashboard remotely, run
the following on your workstation using your own Pi login and hostname.

```bash
ssh -N -L 18080:127.0.0.1:8080 pi-user@raspberrypi.local
```

Open [the forwarded dashboard](http://127.0.0.1:18080/) and sign in as
`evcharge`. The built-in HTTP server has no TLS. Keep credentials inside
the tunnel or a trusted TLS proxy. For automation, use the separate
`EVCHARGE_API_TOKEN` as a Bearer token over a protected connection. Optional
HA settings are `HA_URL`, `HA_TOKEN` and `EVCHARGE_HA_ENTITIES`. The last
one accepts a path to a service-readable JSON mapping, for example
`/var/lib/evcharge-gateway/config/ha-entities.json`. Back up that file
separately. Never paste passwords, tokens or local logs into an issue.

## 4. Opt in separately

Stop the service before editing its runtime settings. Confirm KitCom identity,
meter placement and freshness, L1 and total limits, and the wallbox ceiling.
Keep `mode: "off"`, `grid_charge_enabled: false` and both EV SOC thresholds
at zero for the first review. Set `EVCHARGE_CONTROL_ENABLED=1` in the
root-owned env file only after these checks. That setting permits authenticated
control requests independently of the automatic mode.

```bash
sudo systemctl stop evcharge-gateway
sudoedit /var/lib/evcharge-gateway/config/evcharge_control.yaml
sudoedit /etc/evcharge-gateway/evcharge_control.env
sudo systemctl start evcharge-gateway
curl -u evcharge http://127.0.0.1:8080/api/access
```

If access remains in monitor mode, inspect `reason` and the local service
journal. Keep control disabled until the problem is understood. The access
flag reports permission, while live measurements determine whether charging
can proceed. Enable automatic operation only after a supervised functional
check. Boot startup is an optional separate step with
`sudo systemctl enable evcharge-gateway`. To return to monitoring, finish
charging first, set the env flag to zero and restart the service. Stopping
the gateway service itself does not confirm that charging has stopped.

## 5. Upgrade or roll back

Finish charging and disconnect the vehicle. Stop the service and set
`EVCHARGE_CONTROL_ENABLED=0` in the private environment file. Both upgrade
and rollback check this before switching releases. They reject a missing,
duplicate or ambiguous flag, or multiline shell syntax. Use a single literal
flag line and one setting per line. Leave both existing credentials in place.
Run the installer from the new trusted release.

```bash
sudo systemctl stop evcharge-gateway
sudoedit /etc/evcharge-gateway/evcharge_control.env
sudo bash raspi-gateway/install.sh --upgrade
sudo systemctl start evcharge-gateway
curl -u evcharge http://127.0.0.1:8080/api/access
```

The installer stages dependencies and checks the gateway CLI before switching
code. It requires a stopped managed service and refuses an edited unit. It
copies the env file, YAML and unit to a new root-only directory under
`/opt/evcharge-gateway/backups/` and prints the path. Review the journal
with `sudo journalctl -u evcharge-gateway -n 50 --no-pager` if startup fails.

```bash
sudo systemctl stop evcharge-gateway
sudoedit /etc/evcharge-gateway/evcharge_control.env
sudo bash raspi-gateway/install.sh --rollback
sudo systemctl start evcharge-gateway
```

Rollback switches to the previous local code, virtual environment and unit.
Both operations preserve runtime settings, credentials and logs. Check
`/api/access` after restart and repeat the commissioning review in section 4
before opting back into control. For a schema mismatch, inspect the matching
private backup with the service stopped
and restore reviewed settings separately. Keep the prior release until
monitoring checks pass. No old releases or backups are deleted automatically.

## 6. Recover an interrupted installation

If a fresh installation stops while staging Python packages, fix the error
and rerun the original command. The wizard creates a private recovery record
at `/opt/evcharge-gateway/.pending.json` before making any account, configuration
or release changes. Keep this file private. During first installation it
contains the generated credentials, the initial settings and an identifier
for the new system account. Successful completion removes it.

If the wizard reports a pending operation, leave the vehicle disconnected and
the service stopped. Use the same verified release and run the following command.

```bash
sudo bash raspi-gateway/install.sh --recover
```

For a fresh installation, recovery completes the staged installation using
the same generated credentials. It refuses to adopt an unrelated service
account or replace changed private files. For an interrupted upgrade or
rollback it restores the original unit and both release links. The installer
also attempts this restoration immediately if the switch fails. If the
system manager remains unavailable, correct that problem and run
`--recover` again. Recovery never starts the service.

If the wizard reports a conflict or no valid record, leave the service
stopped and inspect the local files and backups before proceeding. Avoid
deleting accounts, credentials or release links to bypass these checks.
Once recovery succeeds, repeat the monitor checks in section 3.
