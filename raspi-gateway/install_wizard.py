#!/usr/bin/env python3
"""Install the local KitCom gateway. Plan mode only needs the Python stdlib."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

SOURCE = Path(__file__).resolve().parent
BASE = Path("/opt/evcharge-gateway")
RELEASES = BASE / "releases"
CURRENT = BASE / "current"
PREVIOUS = BASE / "previous"
SERVICE = "evcharge-gateway.service"
UNIT = Path("/etc/systemd/system") / SERVICE
ENV = Path("/etc/evcharge-gateway/evcharge_control.env")
STATE = Path("/var/lib/evcharge-gateway")
CONFIG = STATE / "config/evcharge_control.yaml"
ACCOUNT = "evcharge"
FILES = (
    "evcharge_gateway.py", "evcharge_kitcom.py", "evcharge_rs485.py",
    "evcharge_smart.py", "evcharge_access.py", "requirements.txt", SERVICE,
    "web/index.html", "web/styles.css", "web/app.js",
)
SERIAL = re.compile(r"/dev/(?:serial/by-(?:id|path)/[a-zA-Z0-9_:.,+@-]+|tty(?:USB|ACM|SC|AMA|S)\d+)")
HOST = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?")


def list_ports():
    print("Candidate devices (names only, no serial traffic)")
    for pattern in ("serial/by-id/*", "serial/by-path/*", "ttyUSB*", "ttyACM*", "ttySC*"):
        for port in sorted(Path("/dev").glob(pattern)):
            print(" ", port)


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", "--dry-run", action="store_true", help="no writes, devices or network")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--list-ports", "--preflight", action="store_true")
    action.add_argument("--upgrade", action="store_true", help="stage code, keep settings")
    action.add_argument("--rollback", action="store_true", help="switch back to the previous code and unit")
    parser.add_argument("--kitcom-port")
    parser.add_argument("--rs485-port")
    parser.add_argument("--meter-host")
    parser.add_argument("--max-amps", type=int)
    parser.add_argument("--l1-hard-a", type=int)
    parser.add_argument("--contract-hard-w", type=int)
    args = parser.parse_args(argv)
    if args.upgrade or args.rollback or args.list_ports:
        if any(value is not None for key, value in vars(args).items()
               if key not in {"upgrade", "rollback", "plan", "list_ports"}):
            parser.error("device and limit settings are for fresh installs only")
        return args
    if args.kitcom_port is None and not args.plan and sys.stdin.isatty():
        list_ports()
        args.kitcom_port = input("KitCom USB full device path (required): ").strip()
        if args.rs485_port is None:
            args.rs485_port = input("Optional RS485 path (Enter to disable): ").strip()
        if args.meter_host is None:
            args.meter_host = input("ESPHome SDM host (Enter to configure later): ").strip()
        for key, label, default in (("max_amps", "Wallbox ceiling A", 8),
                                    ("l1_hard_a", "L1 hard ceiling A", 12),
                                    ("contract_hard_w", "Total grid hard ceiling W", 3000)):
            if getattr(args, key) is None:
                setattr(args, key, int(input(f"{label} [{default}]: ").strip() or default))
    if args.kitcom_port is None and args.plan:
        args.kitcom_port = "/dev/serial/by-id/EXAMPLE-only"
    args.rs485_port = args.rs485_port or ""
    args.meter_host = args.meter_host or ""
    if not SERIAL.fullmatch(args.kitcom_port or ""):
        parser.error("--kitcom-port must name a serial device under /dev")
    if args.rs485_port and not SERIAL.fullmatch(args.rs485_port):
        parser.error("invalid --rs485-port")
    if args.rs485_port == args.kitcom_port:
        parser.error("KitCom and RS485 require different devices")
    if args.meter_host and not HOST.fullmatch(args.meter_host):
        parser.error("expected a meter hostname or IPv4 address, without URL or port")
    if args.max_amps is None:
        args.max_amps = 8
    if args.l1_hard_a is None:
        args.l1_hard_a = 12
    if args.contract_hard_w is None:
        args.contract_hard_w = 3000
    if not 8 <= args.max_amps <= 32 or not args.max_amps <= args.l1_hard_a <= 32:
        parser.error("require 8 <= max-amps <= l1-hard-a <= 32")
    if args.l1_hard_a - 2 <= 8:
        parser.error("L1 soft limit must leave headroom above the 8 A minimum. Keep monitoring if unavailable")
    if not 1000 <= args.contract_hard_w <= 22000:
        parser.error("contract-hard-w must be in 1000..22000")
    return args


def render(template, values, separator):
    for key, value in values.items():
        template, count = re.subn(rf"^{key}{separator}.*$", f"{key}{separator}{value}",
                                  template, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f"missing or duplicate template setting {key}")
    return template


def settings(args):
    soft_l1 = args.l1_hard_a - 2
    soft_grid = args.contract_hard_w * 9 // 10
    return render((SOURCE / "config/evcharge_control.example.yaml").read_text(encoding="utf-8"), {
        "max_amps": args.max_amps, "absolute_max_amps": args.max_amps,
        "l1_current_soft_a": soft_l1, "l1_current_hard_a": args.l1_hard_a,
        "l1_power_soft_w": soft_l1 * 230, "l1_power_hard_w": args.l1_hard_a * 230,
        "contract_soft_w": soft_grid, "contract_hard_w": args.contract_hard_w,
        "ev_grid_boost_target_w": soft_grid,
    }, ": ")


def environment(args):
    # Never read credentials from the calling shell or an existing installation.
    return render((SOURCE / "config/evcharge_control.env.example").read_text(encoding="utf-8"), {
        "EVCHARGE_KITCOM_PORT": args.kitcom_port, "EVCHARGE_RS485_PORT": args.rs485_port,
        "EVCHARGE_ESPHOME_HOST": args.meter_host, "EVCHARGE_CONTROL_ENABLED": 0,
        "EVCHARGE_WEB_PASSWORD": secrets.token_urlsafe(32),
        "EVCHARGE_API_TOKEN": secrets.token_urlsafe(32),
    }, "=")


def describe(args):
    action = "upgrade" if args.upgrade else "rollback" if args.rollback else "install"
    print(f"{action} | code {CURRENT} | user {ACCOUNT} | unit {UNIT}")
    print(f"Credentials {ENV}\nSettings {CONFIG}")
    if args.upgrade or args.rollback:
        print("Back up local files and switch code + unit only. Existing credentials and settings stay in place.")
    else:
        print(f"KitCom {args.kitcom_port} | RS485 {args.rs485_port or 'off'} | SDM {args.meter_host or 'unset'}")
        print(f"Wallbox {args.max_amps} A | L1 {args.l1_hard_a} A | contract {args.contract_hard_w} W")
        print("Local only 127.0.0.1:8080 | read-only | mode off | two new local credentials")
    print("The installer never starts or enables the service.")


def run(*command):
    subprocess.run(command, check=True, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root"})


def write_new(path, data, mode=0o600):
    with path.open("xb") as handle:
        path.chmod(mode)
        handle.write(data)


def stage():
    directory = Path(tempfile.mkdtemp(prefix="build-", dir=RELEASES))
    (directory / "web").mkdir()
    for name in FILES:
        source = SOURCE / name
        if not source.is_file() or source.resolve() != source:
            raise ValueError(f"missing or linked source file {name}")
        write_new(directory / name, source.read_bytes(), 0o644)
    run(sys.executable, "-I", "-m", "venv", directory / ".venv")
    python = directory / ".venv/bin/python"
    run(python, "-I", "-m", "pip", "--isolated", "install", "--only-binary=:all:",
        "-r", directory / "requirements.txt")
    run(python, "-I", "-m", "pip", "check")
    run(python, "-E", "-s", "-B", directory / "evcharge_gateway.py", "--help")
    directory.chmod(0o755)
    return directory


def link_release(link, directory):
    tmp = link.with_name("." + link.name + "-" + secrets.token_hex(5))
    tmp.symlink_to(directory, target_is_directory=True)
    tmp.replace(link)


def existing(link):
    if not link.is_symlink() or link.resolve().parent != RELEASES:
        raise ValueError(f"no managed release at {link}")
    directory = link.resolve(strict=True)
    if not (directory / SERVICE).is_file() or not (directory / ".venv/bin/python").is_file():
        raise ValueError(f"incomplete release at {directory}")
    return directory


def install_unit(directory):
    with tempfile.NamedTemporaryFile(dir=UNIT.parent, delete=False) as handle:
        handle.write((directory / SERVICE).read_bytes())
        Path(handle.name).chmod(0o644)
    Path(handle.name).replace(UNIT)
    run("systemctl", "daemon-reload")


def backup():
    backups = BASE / "backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
    target = Path(tempfile.mkdtemp(prefix=stamp, dir=backups))
    for file in (ENV, CONFIG, UNIT):
        if file.resolve() != file or not file.is_file():
            raise ValueError(f"missing or linked private file {file}")
        write_new(target / file.name, file.read_bytes())
    print(f"Private backup {target}")


def check_stopped():
    state = subprocess.check_output(
        ["systemctl", "show", "-p", "ActiveState", "--value", SERVICE], text=True).strip()
    if state not in {"inactive", "failed"}:
        raise ValueError("stop the gateway outside a charging session before continuing")


def upgrade(rollback):
    original = existing(CURRENT)
    if UNIT.read_bytes() != (original / SERVICE).read_bytes():
        raise ValueError("local unit differs from managed version. Review it before upgrading")
    check_stopped()
    replacement = existing(PREVIOUS) if rollback else stage()
    check_stopped()
    backup()
    link_release(PREVIOUS, original)
    link_release(CURRENT, replacement)
    try:
        install_unit(replacement)
    except Exception:
        link_release(CURRENT, original)
        install_unit(original)
        raise


def check_devices_and_account(args):
    import grp
    import pwd
    if any(entry.pw_name == ACCOUNT for entry in pwd.getpwall()) or any(
            entry.gr_name == ACCOUNT for entry in grp.getgrall()):
        raise ValueError(f"reserved account or group already exists: {ACCOUNT}")
    devices = [Path(p) for p in (args.kitcom_port, args.rs485_port) if p]
    for port in devices:
        if not port.is_char_device() or not re.fullmatch(r"/dev/tty(?:USB|ACM|SC|AMA|S)\d+", str(port.resolve())):
            raise ValueError(f"not a supported serial device: {port}")
        if port.stat().st_gid != grp.getgrnam("dialout").gr_gid or port.stat().st_mode & 0o060 != 0o060:
            raise ValueError(f"serial device needs dialout group read/write access: {port}")
    if len(devices) == 2 and devices[0].samefile(devices[1]):
        raise ValueError("serial device aliases refer to the same adapter")
    if subprocess.check_output(
        ["systemctl", "show", "-p", "LoadState", "--value", SERVICE], text=True
    ).strip() != "not-found":
        raise ValueError("a service with this name exists. Refusing to replace it")


def fresh(args):
    for path in (CURRENT, PREVIOUS, UNIT, STATE, ENV.parent):
        if path.exists() or path.is_symlink():
            raise ValueError(f"refusing to overwrite {path}. Use --upgrade only for managed installs")
    check_devices_and_account(args)
    yaml_data = settings(args)
    env_data = environment(args)
    release = stage()
    run("useradd", "--system", "--user-group", "--no-create-home", "--home-dir", STATE,
        "--shell", "/usr/sbin/nologin", ACCOUNT)
    ENV.parent.mkdir(mode=0o700)
    write_new(ENV, env_data.encode())
    STATE.mkdir(mode=0o700)
    CONFIG.parent.mkdir(mode=0o700)
    write_new(CONFIG, yaml_data.encode())
    for item in (CONFIG, CONFIG.parent, STATE):
        shutil.chown(item, ACCOUNT, ACCOUNT)
    link_release(CURRENT, release)
    install_unit(release)


def main(argv=None):
    args = options(argv)
    if args.list_ports:
        list_ports()
        return
    describe(args)
    if args.plan:
        return
    if not sys.platform.startswith("linux") or os.geteuid() != 0 or sys.version_info < (3, 11):
        raise ValueError("installation needs Linux, sudo and Python 3.11+. Use --plan elsewhere")
    import grp
    import fcntl
    grp.getgrnam("dialout")
    run("systemctl", "show", "--property=Version")
    os.umask(0o022)
    for path in (BASE, RELEASES):
        path.mkdir(mode=0o755, exist_ok=True)
        if path.is_symlink() or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
            raise ValueError(f"untrusted installation directory {path}")
    with (BASE / ".install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.upgrade or args.rollback:
            upgrade(args.rollback)
        else:
            fresh(args)
    print("Review docs/INSTALL.md before starting the service.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, EOFError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Installation stopped: {error}")
