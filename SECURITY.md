# Access and incident reporting

The default listener is local HTTP. The installer generates two independent random values in the root-only environment file. Browser requests use HTTP Basic with user `evcharge`. Automation uses `Authorization: Bearer <EVCHARGE_API_TOKEN>`. Both grant full access to the charging functions allowed by the local commissioning policy, including STOP. Keep the two credentials separate. The optional HA token is a third credential for traffic in the other direction.

Keep the listener on loopback. Use the SSH tunnel in [INSTALL](docs/INSTALL.md) or an authenticated HTTPS reverse proxy on the same host. Preserve Host and Authorization, restrict network access to intended clients and avoid logging credentials. Never forward the HTTP port directly onto the internet. Basic and Bearer authentication do not encrypt traffic. A browser may remember its credentials, so use a trusted browser profile.

The installer runs locally as root. The gateway runs as a dedicated user with serial access. Treat members of the serial group, executable code, the service definition and the environment file as privileged. The web API accepts only the three SOC settings. Changes to ports, limits and the control opt-in require access to the host. A machine administrator can still change the controller's assumptions.

If a credential is exposed, isolate the gateway, verify the physical charging state, rotate the affected value on the host and update its clients. Revoke a leaked Home Assistant token in HA. Use distinct random strings of at least 24 printable ASCII characters for the gateway. Review service logs privately. Restart only after confirming a safe stationary state.

Report security problems privately to the maintainer using the repository host's private reporting channel when available. Do not attach live logs, raw responses, serial identifiers, private configuration, screenshots containing household data, tokens, backups or firmware. Include the release, a minimal simulated reproduction and the observed and expected outcomes.
