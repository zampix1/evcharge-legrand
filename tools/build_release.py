#!/usr/bin/env python3
"""Build a deterministic archive of the reviewed Git tree. No working files."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path, PurePosixPath
import re
import subprocess
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = re.compile(rf"v{NUMBER}\.{NUMBER}\.{NUMBER}(?:-(alpha|beta|rc)\.{NUMBER})?")
LIST = "docs/PACKAGE_ALLOWLIST.md"
MANIFEST = "SHA256SUMS"
PRIVATE = re.compile(
    r"(?i)(?:\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b"
    r"|[A-Z]:[\\/]Users[\\/]|/home/[\w.-]+/|(?:\b[0-9a-f]{2}:){5}[0-9a-f]{2}\b"
    r"|FT232R_USB_UART_(?!EXAMPLE)[A-Z\d]{8}\b|SerialNumber:(?!000000)\d{6}\b"
    r"|-----BEGIN (?:RSA |OPENSSH )?PRIVATE KEY-----)"
)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def digest(data):
    return sha256(data).hexdigest()


def parse_tag(tag):
    match = VERSION.fullmatch(tag)
    require(match, "Expected vX.Y.Z or vX.Y.Z-(alpha|beta|rc).N")
    return bool(match[1])


def version_at(head, tag):
    tags = git("tag", "--points-at", head).decode().splitlines()
    if tag is not None:
        parse_tag(tag)
        require(tag in tags, "The requested tag must exist and point at HEAD")
        return tag
    valid = [name for name in tags if VERSION.fullmatch(name)]
    require(len(valid) <= 1, "Multiple release tags at HEAD, specify --tag")
    return valid[0] if valid else f"dev-{head[:12]}"


def release_notes(tag, files):
    require(tag is not None, "Publishing notes requires an explicit --tag")
    changelog = files.get("CHANGELOG.md", b"").decode()
    sections = re.split(r"^## ", changelog, flags=re.MULTILINE)[1:]
    matches = [s.partition("\n")[2].strip() for s in sections
               if s.split() and s.split()[0] == tag]
    require(len(matches) == 1 and matches[0], f"Need one nonempty CHANGELOG section for {tag}")
    return matches[0]


def validate(name, blob, allowed):
    path = PurePosixPath(name)
    require(not path.is_absolute() and ".." not in path.parts and str(path) == name and
            re.fullmatch(r"[a-zA-Z0-9_./-]+", name) and not path.parts[0] in
            {"out", "dist", "secrets", "private", ".git"}, f"unsafe path {name}")
    if name == "docs/dashboard.png":
        require(blob.startswith(b"\x89PNG\r\n\x1a\n"), "invalid dashboard image")
        return
    require(path.suffix in {".txt", ".md", ".py", ".sh", ".service", ".yaml", ".yml", ".js",
                            ".mjs", ".css", ".html", ".example"} or
            name in {"LICENSE", ".gitignore", ".gitattributes"}, f"unapproved type {name}")
    text = blob.decode("utf-8")
    require("\x00" not in text and "\ufffd" not in text and not PRIVATE.search(text),
            f"review text or private data in {name}")
    if name.endswith(".env.example"):
        for line in text.splitlines():
            key, _, value = line.partition("=")
            if key.endswith(("TOKEN", "PASSWORD", "KEY")):
                require(not value.strip(), f"nonempty credential in {name}")
    if name.endswith(".md"):
        for href in re.findall(r"\]\(([^)]+)\)", text):
            if href.startswith(("http://", "https://", "#")):
                continue
            resolved = (ROOT / path.parent / href.split("#")[0]).resolve()
            require(resolved.is_relative_to(ROOT) and resolved.relative_to(ROOT).as_posix() in allowed,
                    f"unpackaged link in {name}: {href}")


def build(out, tag=None, notes=False):
    require(not git("status", "--porcelain", "--untracked-files=no").strip(), "Commit tracked edits first")
    head = git("rev-parse", "HEAD").decode().strip()
    version = version_at(head, tag)
    package = f"evcharge-legrand-{version}"
    stamp = int(git("show", "-s", "--format=%ct", head))
    date = datetime.fromtimestamp(max(stamp, 315532800), timezone.utc).timetuple()[:6]
    raw = git("show", f"{head}:{LIST}").decode()
    names = raw.split("```text\n", 1)[1].split("\n```", 1)[0].splitlines()
    allowed = set(names)
    entries = {}
    for row in git("ls-tree", "-r", head).decode().splitlines():
        details, name = row.split("\t", 1)
        mode, kind, oid = details.split()
        require(kind == "blob" and mode in {"100644", "100755"}, f"unsupported entry {name}")
        entries[name] = (mode, oid)
    require(len(names) == len(allowed) and allowed == entries.keys(),
            f"Review package list versus tracked tree: {sorted(allowed.symmetric_difference(entries))}")
    files = {}
    for name in sorted(allowed):
        data = git("cat-file", "blob", entries[name][1])
        validate(name, data, allowed)
        files[name] = data
    files[MANIFEST] = "".join(f"{digest(blob)}  {name}\n" for name, blob in files.items()).encode()
    body = release_notes(tag, files) if notes else None
    out.mkdir(parents=True, exist_ok=True)
    require(not any(out.iterdir()), "Use an empty output directory")
    target = out / (package + ".zip")
    with ZipFile(target, "x", compression=ZIP_DEFLATED) as archive:
        for name, data in files.items():
            entry = ZipInfo(f"{package}/{name}", date_time=date)
            entry.create_system = 3
            entry.external_attr = int(entries.get(name, ("100644",))[0], 8) << 16
            archive.writestr(entry, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    with ZipFile(target) as archive:
        require(archive.testzip() is None and len(archive.infolist()) == len(files), "archive entries mismatch")
        for name, data in files.items():
            require(archive.read(f"{package}/{name}") == data, f"content mismatch: {name}")
    checksum = f"{digest(target.read_bytes())}  {target.name}\n"
    target.with_suffix(".zip.sha256").write_text(checksum, encoding="ascii", newline="\n")
    if body:
        url = f"https://github.com/zampix1/evcharge-legrand/blob/{tag}/docs"
        body += (f"\n\n### Verified package\n\nDownload **{target.name}** and "
                 f"**{target.name}.sha256**. [Verify and install]({url}/INSTALL.md) "
                 f"on a separate test system. See [validation and open field checks]({url}/VALIDATION.md).\n"
                 f"\nCommit: {head}\n\nSHA-256: {checksum.split()[0]}\n")
        (out / "release-notes.md").write_text(body, encoding="utf-8", newline="\n")
    print(f"{head} | {len(allowed)} sources + {MANIFEST}")
    print(checksum.strip())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument("--tag", help="Require this version tag at HEAD")
    parser.add_argument("--release-notes", action="store_true", help="Require and export the tag's changelog entry")
    args = parser.parse_args()
    build(args.out, args.tag, args.release_notes)
