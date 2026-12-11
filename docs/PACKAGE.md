# Release procedure

Use a clean checkout of the reviewed public branch. The historical preview and local recovery branches must stay private. Never publish all branches or the development working directory. The public root starts a new history.

1. Run the [validation suite](VALIDATION.md). Check the diff, author metadata, dependency choices and the rendered screenshot. Confirm only synthetic observations appear. Check that the release name and date match `tools/build_release.py`.
2. Run a redacted credential scan on the public branch (example below). Separately inspect paths, network details, private identifiers and image provenance. Scanner results alone cannot establish privacy.
3. Build from the committed Git tree. The tool rejects file list drift, symbolic links, private paths, unexpected files, invalid text, credential defaults and broken documentation links. The [allowlist](PACKAGE_ALLOWLIST.md) is explicit and includes every distributed file.
4. Verify the archive sidecar, extract it, verify the internal manifest and rerun tests there. A ZIP is a source release, with dependencies resolved during installation. A checksum checks consistency. It does not authenticate the publisher.

```bash
gitleaks git --log-opts=HEAD --redact=100 --no-banner .
python3 tools/build_release.py --out dist
cd dist
sha256sum -c evcharge-legrand-v0.1.0-beta.1.zip.sha256
unzip evcharge-legrand-v0.1.0-beta.1.zip
cd evcharge-legrand-v0.1.0-beta.1
sha256sum -c SHA256SUMS
```

Use an empty output directory for each build. The verification workflow on main and pull requests runs tests and checks package integrity. It has read-only repository permissions and performs no deployment or publication.
