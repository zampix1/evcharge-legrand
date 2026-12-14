# Beta validation

## Repeatable checks

Use a disposable Python environment with `raspi-gateway/requirements.txt` installed and Node.js 22 or newer. Tests use synthetic data, temporary settings, simulated serial adapters and loopback HTTP. Keep production credentials and device environment variables unset. The hardware-free tests require no account or car.

```bash
TZ=Europe/Rome python3 -B -m unittest discover -s tests -q
node tests/test_dashboard_banner.js
node tests/test_dashboard_boost.js
node tests/test_ev3_storico_card.mjs
bash -n raspi-gateway/install.sh
python3 raspi-gateway/install_wizard.py --plan
```

## Hosted checks and release artifacts

The Linux CI matrix runs the Python suite with `TZ=Europe/Rome`. A separate
check compares ISO timestamps and epoch milliseconds in both UTC and
Europe/Rome. The same instant can fall on different local dates. The test
verifies that both formats contribute to the correct day's energy total.

The release workflow scans for credentials and verifies the packaged source.
For a published tag, repeat the [ZIP and manifest checks](INSTALL.md#verify-the-download)
and run the commands above from the extracted directory. See the
[release procedure](PACKAGE.md) for publication criteria and
[GitHub Releases](https://github.com/zampix1/evcharge-legrand/releases) for available builds.

## Beta.5 regression coverage · 2026-12-15

- A simulated vehicle draws less than its current limit. The controller moves from 19 A to 22 A in three confirmed steps. Tests vary the phase load, target, sample ages, station limits and vehicle response. A larger household load reduction alone cannot confirm a step.
- Simulated battery discharge and phase exports exercise preventive reductions, low cell warnings, stale optional data, mixed meter scans, a sudden drop in support at high SOC, failed Stop retries and restart gating. These cases test the software model. They cannot establish how fast physical equipment will respond.
- Serial tests split replies across reads and delay the current confirmation. Stop, a competing operation, conflicting replies or expiry must prevent late confirmation. Slow diagnostics must leave room for current readings without refreshing older fields.
- The dashboard and HA package distinguish pending authorization from confirmed charging. The pending state does not enable another start. An unsuccessful authorization leaves the station status unknown until fresh feedback arrives.

## Beta.4 regression coverage · 2026-12-12

- Fake serial tests exercise independent fast and diagnostic queries, lock contention, partial responses, clock changes and expiry after 15 seconds. The Linux pseudo-terminal also checks that a current of zero stays distinguishable from an unavailable reading.
- During simulated charging the controller changes the setpoint from 17 A to 14 A and back. The status shows the measured 12.55 A and 15.55 A. A later increase to 24 A with a simulated site import of 6400 W is rejected before that command reaches the fake serial port. These are test inputs, not recommended site settings.
- Authenticated loopback tests cover the full and compact status endpoints, source-specific health, a delayed poll during Stop in monitor mode and priority withdrawal after an uncertain authorization.
- Dashboard and Home Assistant checks cover age indicators, expired USB readings, RS485 fallback, manual controls and Stop. No physical station, vehicle or running HA instance participates in these tests.

## Local release checks · 2026-12-11

### Beta.3 regression coverage

- Simulated manual requests are delayed across Stop, a second manual selection and an observed unplug. Loopback HTTP tests verify that old requests are rejected and a fresh manual session still works. A stalled settings write must leave Stop available.
- The watchdog is exercised with a blocked log writer, a full queue, expired measurements and a failed first Stop. The retry must run while the writer remains blocked.
- Fake serial replies cover unrelated, negative and contradictory acknowledgements, active current readback and the standby exception. Missing current is tested separately from measured zero. Browser and HA tests cover manual session handling and unsaved pauses.
- POSIX installer tests simulate interrupted initialization, failed service reload, restoration of both release links, recovery with preserved credentials and refusal to upgrade while control is enabled. System commands and account creation are mocked.

### Baseline checks

- Linux under WSL, x86-64, Python 3.14. Disposable environment with actual Python packages, dependency check, all Python tests including simulated installer upgrade and rollback. The serial integration test starts a new gateway subprocess on loopback with a private Linux pseudo-terminal. It checks state B, 8 A requested, zero measured current, no write commands and no automatic intervention without a meter.
- Windows, Python 3.13, mocked station and controller, authenticated loopback tests and dashboard checks. POSIX installation and Linux pseudo-terminal tests run on Linux.
- Browser checks at 1260 and 390 CSS pixels with generated credentials and synthetic telemetry. Monitor mode shows only Stop and Refresh as available buttons. No external service or hardware required.
- The package resolver found binary distributions for the Linux ARM64 CPython 3.11 target. Resolution on another host does not run the ARM binaries. The direct dependency versions are pinned. The transitive dependency graph is resolved at installation.
- Home Assistant YAML, native entity references, REST contracts, Jinja syntax and the optional card are checked offline. Existing energy histories and tariffs are never shipped.

## Required before recommending unattended operation

These field checks remain open for the public beta. Use a separate compatible Pi and a clean HA instance. Do not migrate a running charging installation to test a release.

- Verify a clean ARM64 install from the extracted archive including pip, systemd startup, permissions, reboot, upgrade and rollback. Confirm credentials survive upgrades and no station authorization is inherited.
- Verify the physical serial devices and firmware, meter units, signs and phase assignment. Confirm monitoring observes a connected idle car without starting or stopping it. Test fault indications and manual recovery under supervision.
- On a controlled test stand confirm correct response to missing, late and unavailable SDM measurements, concurrent stop and start requests, disconnection, restoration and emergency stop using independent observations. A software acknowledgement cannot guarantee actual load removal.
- On a disposable HA instance verify the package, native dashboard and optional chart. Confirm that restarts, stale access flags, unavailable credentials and edits alone do not send charge commands. Check SOC and meter history with the site's own sensor mapping.

Check the GitHub Actions run for the exact commit under review. A passing run covers software checks only. The field checks above require separate evidence.
