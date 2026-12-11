# Public beta maintenance

Read [package selection](docs/PACKAGE_ALLOWLIST.md), [validation](docs/VALIDATION.md) and [commissioning](docs/INSTALL.md) first. Use isolated temporary state, fake serial interfaces and local-only HTTP tests. Do not deploy from this checkout or include private settings, secrets, captures, operational logs, proprietary binaries or vehicle art.

Preserve manual STOP, guarded native KitCom control, the independent 15-second ceiling and the separate monitor-only startup. Never infer physical charging from a target. Add regression tests for charging and UI changes. No Bluetooth dependency or raw commissioning writes over HTTP.

Keep deployment examples portable. Run the tests on the extracted release, then verify the manifest. Historical archive branches are for private recovery only. Publish the reviewed main branch and release tag only.
