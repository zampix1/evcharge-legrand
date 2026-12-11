"""Non-hardware install checks. Never invoke root commands or open a device."""

from contextlib import ExitStack, redirect_stdout, redirect_stderr
import io
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import yaml

GATEWAY = Path(__file__).resolve().parents[1] / "raspi-gateway"
sys.path.insert(0, str(GATEWAY))

import install_wizard as wizard
from evcharge_access import Access
from evcharge_gateway import build_arg_parser
from evcharge_smart import ControlConfig, SAFETY_SENSOR_MAX_AGE_S


def env_dict(text):
    return dict(line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#"))


class InstallContractTests(unittest.TestCase):
    def test_unit_matches_native_gateway_and_paths(self):
        unit = (GATEWAY / wizard.SERVICE).read_text(encoding="utf-8")
        command = next(line.partition("=")[2] for line in unit.splitlines() if line.startswith("ExecStart="))
        argv = shlex.split(command)
        script = "/opt/evcharge-gateway/current/evcharge_gateway.py"
        sample = wizard.options(["--plan", "--kitcom-port", "/dev/ttyUSB0"])
        env = env_dict(wizard.environment(sample))
        with patch.dict(os.environ, env, clear=True):
            args = build_arg_parser().parse_args(argv[argv.index(script) + 1:])
            self.assertTrue(Access.from_env().password)
        self.assertEqual(args.http_bind, "127.0.0.1")
        self.assertEqual(args.http_port, 8080)
        self.assertFalse(args.http_extra_ports)
        self.assertEqual(args.kitcom_port, "/dev/ttyUSB0")
        self.assertEqual(args.rs485_port, "")
        self.assertEqual(args.control_config, wizard.CONFIG.as_posix())
        self.assertEqual(args.web_root, "/opt/evcharge-gateway/current/web")
        self.assertFalse(args.disable_smart_controller)
        self.assertFalse(args.disable_kitcom)
        for setting in ("User=evcharge", "Group=evcharge", "SupplementaryGroups=dialout",
                        "ProtectSystem=strict", "NoNewPrivileges=yes", "UMask=0077",
                        "EnvironmentFile=" + wizard.ENV.as_posix(),
                        "ReadWritePaths=" + wizard.STATE.as_posix()):
            self.assertIn(setting, unit.splitlines())

    def test_example_and_fresh_install_are_conservative(self):
        values = yaml.safe_load((GATEWAY / "config/evcharge_control.example.yaml").read_text(encoding="utf-8"))
        self.assertEqual(values, yaml.safe_load(wizard.settings(wizard.options(["--plan"]))))
        config = ControlConfig(**values).normalized()
        self.assertEqual(config.mode, "off")
        self.assertEqual(config.max_amps, config.absolute_max_amps)
        self.assertEqual(config.max_amps, 8)
        self.assertFalse(config.grid_charge_enabled)
        self.assertEqual(config.ev_grid_boost_until_soc_pct, 0)
        self.assertEqual(config.ev_low_soc_force_start_pct, 0)
        self.assertEqual(config.actuation_backend, "kitcom_usb")
        self.assertEqual(config.kitcom_current_command, "CC")
        self.assertLessEqual(config.sensor_stale_s, SAFETY_SENSOR_MAX_AGE_S)
        self.assertEqual(config.esphome_host, "")

    def test_private_environment_unique_and_not_inherited(self):
        env = env_dict((GATEWAY / "config/evcharge_control.env.example").read_text(encoding="utf-8"))
        for name in ("HA_TOKEN", "EVCHARGE_ESPHOME_KEY", "HA_URL", "EVCHARGE_ESPHOME_HOST",
                     "EVCHARGE_KITCOM_PORT", "EVCHARGE_RS485_PORT", "EVCHARGE_API_TOKEN",
                     "EVCHARGE_WEB_PASSWORD"):
            self.assertEqual(env[name], "", name)
        args = wizard.options(["--plan", "--rs485-port", "/dev/ttySC0", "--meter-host", "meter.local"])
        with patch.dict(os.environ, {"EVCHARGE_CONTROL_ENABLED": "1", "HA_TOKEN": "unwanted",
                                     "EVCHARGE_WEB_PASSWORD": "unwanted", "EVCHARGE_API_TOKEN": "unwanted"}):
            first, second = [env_dict(wizard.environment(args)) for _ in range(2)]
        self.assertEqual(first["EVCHARGE_CONTROL_ENABLED"], "0")
        self.assertEqual(first["HA_TOKEN"], "")
        self.assertEqual(first["EVCHARGE_ESPHOME_HOST"], "meter.local")
        self.assertEqual(first["EVCHARGE_RS485_PORT"], "/dev/ttySC0")
        credentials = {env[name] for env in (first, second)
                       for name in ("EVCHARGE_WEB_PASSWORD", "EVCHARGE_API_TOKEN")}
        self.assertEqual(len(credentials), 4)
        self.assertTrue(all(len(item) >= 24 and item.isascii() for item in credentials))

    def test_plan_and_validation(self):
        with patch.object(wizard, "run") as run, patch.object(wizard, "stage") as stage, \
                patch.object(wizard, "environment") as env, redirect_stdout(io.StringIO()):
            for command in (["--plan"], ["--dry-run", "--upgrade"], ["--plan", "--rollback"], ["--plan", "--recover"]):
                wizard.main(command)
            run.assert_not_called()
            stage.assert_not_called()
            env.assert_not_called()
        for bad in (["--kitcom-port", "/dev/ttyUSB1\nOTHER=yes"], ["--meter-host", "m\nBAD=1"],
                    ["--contract-hard-w", "0"], ["--max-amps", "7"], ["--max-amps", "13"],
                    ["--l1-hard-a", "10"], ["--l1-hard-a", "33"], ["--kitcom-port", "/dev/ttySC0", "--rs485-port", "/dev/ttySC0"],
                    ["--upgrade", "--max-amps", "8"], ["--recover", "--meter-host", "meter.local"]):
            with self.subTest(bad=bad), self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                wizard.options(["--plan", *bad])

    def test_staged_files_are_complete_and_allowlisted(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wizard, "RELEASES", Path(tmp)), \
                patch.object(wizard, "run"):
            release = wizard.stage()
            self.assertEqual({p.relative_to(release).as_posix() for p in release.rglob("*") if p.is_file()},
                             set(wizard.FILES))
            self.assertNotIn("production_restore.py", wizard.FILES)
            self.assertTrue((release / "evcharge_access.py").exists())

    def test_require_explicit_monitor_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp).resolve() / "monitor.env"
            with patch.object(wizard, "ENV", env):
                with self.assertRaises(ValueError):
                    wizard.check_monitor()
                env.write_text(wizard.environment(wizard.options(["--plan"])), encoding="utf-8")
                wizard.check_monitor()
                off = "EVCHARGE_CONTROL_ENABLED=0"
                for text in ("", "# " + off, "EVCHARGE_CONTROL_ENABLED=1", off + "\n" + off,
                             "EVCHARGE_CONTROL_ENABLED=1\n" + off, "OTHER=x\\\n" + off,
                             'OTHER="x\n' + off + '\n"'):
                    with self.subTest(text=text):
                        env.write_text(text, encoding="utf-8")
                        with self.assertRaises(ValueError):
                            wizard.check_monitor()


@unittest.skipUnless(os.name == "posix", "POSIX permissions and release symlinks")
class OfflineLifecycleTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        releases = root / "releases"
        releases.mkdir()
        state = root / "state"
        self.pending = root / ".pending.json"
        stack.enter_context(patch.multiple(
            wizard, BASE=root, RELEASES=releases, CURRENT=root / "current",
            PREVIOUS=root / "previous", STATE=state, UNIT=root / wizard.SERVICE,
            CONFIG=state / "config/settings.yaml", ENV=root / "etc/secret.env"))
        stack.enter_context(patch.object(wizard, "check_devices_and_account"))
        stack.enter_context(patch.object(wizard, "check_stopped"))
        stack.enter_context(patch.object(wizard.shutil, "chown"))
        stack.enter_context(redirect_stdout(io.StringIO()))
        self.account = None

        def lookup(name):
            if self.account is None:
                raise KeyError(name)
            return self.account

        stack.enter_context(patch("pwd.getpwnam", side_effect=lookup))
        stack.enter_context(patch("grp.getgrall", return_value=[]))
        stack.enter_context(patch("grp.getgrnam", return_value=SimpleNamespace(gr_gid=123)))
        self.run = stack.enter_context(patch.object(wizard, "run", side_effect=self.fake_command))
        self.args = wizard.options(["--kitcom-port", "/dev/ttyUSB0"])

    def fake_command(self, *args):
        if "venv" in args:
            python = Path(args[-1]) / "bin/python"
            python.parent.mkdir(parents=True)
            python.touch()
        elif args[0] == "useradd":
            self.assertIsNone(self.account)
            self.account = SimpleNamespace(
                pw_gecos=args[args.index("--comment") + 1], pw_dir=str(wizard.STATE),
                pw_shell="/usr/sbin/nologin", pw_uid=123, pw_gid=123)
        self.assertNotIn("start", args)
        self.assertNotIn("enable", args)

    def test_offline_lifecycle(self):
        wizard.fresh(self.args)
        original = wizard.CURRENT.resolve()
        self.assertEqual(wizard.ENV.stat().st_mode & 0o777, 0o600)
        secret = wizard.ENV.read_bytes()
        custom = b'mode: "off"\n# Custom settings\n'
        wizard.CONFIG.write_bytes(custom)
        with self.assertRaises(ValueError):
            wizard.fresh(self.args)
        with patch.object(wizard, "stage", side_effect=ValueError("build failed")):
            with self.assertRaises(ValueError):
                wizard.upgrade(False)
        self.assertEqual(wizard.CURRENT.resolve(), original)
        wizard.upgrade(False)
        self.assertNotEqual(wizard.CURRENT.resolve(), original)
        self.assertEqual(wizard.PREVIOUS.resolve(), original)
        wizard.upgrade(True)
        self.assertEqual(wizard.CURRENT.resolve(), original)
        self.assertEqual(wizard.ENV.read_bytes(), secret)
        self.assertEqual(wizard.CONFIG.read_bytes(), custom)
        backups = list((wizard.BASE / "backups").iterdir())
        self.assertEqual(len(backups), 2)
        for backup in backups:
            self.assertEqual((backup / wizard.CONFIG.name).read_bytes(), custom)
            self.assertEqual((backup / wizard.ENV.name).stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.pending.exists())

    def test_resume_interrupted_fresh_with_same_credentials(self):
        with patch.object(wizard.shutil, "chown", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                wizard.fresh(self.args)
        self.assertEqual(self.pending.stat().st_mode & 0o777, 0o600)
        private = wizard.ENV.read_bytes()
        account = self.account
        wizard.recover()
        self.assertIs(account, self.account)
        self.assertEqual(wizard.ENV.read_bytes(), private)
        self.assertEqual(wizard.UNIT.read_bytes(), (wizard.CURRENT / wizard.SERVICE).read_bytes())
        self.assertFalse(self.pending.exists())
        with self.assertRaises(ValueError):
            wizard.recover()

    def test_recovery_refuses_changed_files_account_and_foreign_paths(self):
        with patch.object(wizard, "install_unit", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                wizard.fresh(self.args)
        marker = self.account.pw_gecos
        self.account.pw_gecos = "different account"
        with self.assertRaises(ValueError):
            wizard.recover()
        self.account.pw_gecos = marker
        wizard.CONFIG.write_bytes(b"locally changed")
        with self.assertRaises(ValueError):
            wizard.recover()
        self.assertEqual(wizard.CONFIG.read_bytes(), b"locally changed")
        self.assertFalse(wizard.UNIT.exists())
        self.assertTrue(self.pending.exists())

    def test_fresh_reload_error_retries_without_replacing_unit(self):
        def fail_reload(*command):
            if command == ("systemctl", "daemon-reload"):
                raise OSError("daemon unavailable")
            self.fake_command(*command)
        self.run.side_effect = fail_reload
        with self.assertRaises(OSError):
            wizard.fresh(self.args)
        inode = wizard.UNIT.stat().st_ino
        self.run.side_effect = self.fake_command
        wizard.recover()
        self.assertEqual(wizard.UNIT.stat().st_ino, inode)
        self.assertFalse(self.pending.exists())

    def test_update_requires_monitor_before_staging_or_rollback(self):
        wizard.fresh(self.args)
        wizard.upgrade(False)
        old = wizard.CURRENT.resolve(), wizard.PREVIOUS.resolve()
        wizard.ENV.write_bytes(b"EVCHARGE_CONTROL_ENABLED=1\n")
        with patch.object(wizard, "stage") as stage:
            for rollback in (False, True):
                with self.assertRaisesRegex(ValueError, "EVCHARGE_CONTROL_ENABLED=0"):
                    wizard.upgrade(rollback)
            stage.assert_not_called()
        self.assertEqual((wizard.CURRENT.resolve(), wizard.PREVIOUS.resolve()), old)
        self.assertEqual(wizard.ENV.read_bytes(), b"EVCHARGE_CONTROL_ENABLED=1\n")

    def test_failed_switch_restores_both_links_and_exact_unit(self):
        wizard.fresh(self.args)
        first = wizard.CURRENT.resolve()
        old_unit = wizard.UNIT.read_bytes()
        second = wizard.stage()
        (second / wizard.SERVICE).write_bytes(old_unit + b"\n# second\n")
        with patch.object(wizard, "stage", return_value=second):
            self.run.side_effect = [OSError("reload failed"), None]
            with self.assertRaises(OSError):
                wizard.upgrade(False)
            self.assertEqual(wizard.CURRENT.resolve(), first)
            self.assertFalse(wizard.PREVIOUS.is_symlink())
            self.assertEqual(wizard.UNIT.read_bytes(), old_unit)
            self.run.side_effect = self.fake_command
            wizard.upgrade(False)
        self.run.side_effect = [OSError("rollback reload failed"), None]
        with self.assertRaises(OSError):
            wizard.upgrade(True)
        self.assertEqual(wizard.CURRENT.resolve(), second)
        self.assertEqual(wizard.PREVIOUS.resolve(), first)
        self.assertEqual(wizard.UNIT.read_bytes(), (second / wizard.SERVICE).read_bytes())
        self.assertFalse(self.pending.exists())
        self.run.side_effect = self.fake_command
        wizard.upgrade(True)
        self.assertEqual(wizard.CURRENT.resolve(), first)

    def test_interrupted_switch_can_be_recovered_after_both_links_changed(self):
        wizard.fresh(self.args)
        wizard.upgrade(False)
        old = wizard.CURRENT.resolve(), wizard.PREVIOUS.resolve()
        with patch.object(wizard, "finish", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                wizard.upgrade(True)
        self.assertTrue(self.pending.exists())
        self.assertEqual((wizard.CURRENT.resolve(), wizard.PREVIOUS.resolve()), old[::-1])
        wizard.recover()
        self.assertEqual((wizard.CURRENT.resolve(), wizard.PREVIOUS.resolve()), old)
        self.assertFalse(self.pending.exists())


if __name__ == "__main__":
    unittest.main()
