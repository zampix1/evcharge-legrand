"""Non-hardware install checks. Never invoke root commands or open a device."""

from contextlib import redirect_stdout, redirect_stderr
import io
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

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
            for command in (["--plan"], ["--dry-run", "--upgrade"], ["--plan", "--rollback"]):
                wizard.main(command)
            run.assert_not_called()
            stage.assert_not_called()
            env.assert_not_called()
        for bad in (["--kitcom-port", "/dev/ttyUSB1\nOTHER=yes"], ["--meter-host", "m\nBAD=1"],
                    ["--contract-hard-w", "0"], ["--max-amps", "7"], ["--max-amps", "13"],
                    ["--l1-hard-a", "10"], ["--l1-hard-a", "33"], ["--kitcom-port", "/dev/ttySC0", "--rs485-port", "/dev/ttySC0"],
                    ["--upgrade", "--max-amps", "8"]):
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

    @unittest.skipUnless(os.name == "posix", "POSIX permissions and release symlinks")
    def test_offline_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            releases = root / "releases"
            releases.mkdir()
            state = root / "state"
            with patch.multiple(wizard, BASE=root, RELEASES=releases, CURRENT=root / "current",
                                PREVIOUS=root / "previous", STATE=state, UNIT=root / wizard.SERVICE,
                                CONFIG=state / "config/settings.yaml", ENV=root / "etc/secret.env"), \
                    patch.object(wizard, "check_devices_and_account"), patch.object(wizard, "check_stopped"), \
                    patch.object(wizard, "run") as run, patch.object(wizard.shutil, "chown"), \
                    redirect_stdout(io.StringIO()):
                def fake_command(*args):
                    if "venv" in args:
                        python = Path(args[-1]) / "bin/python"
                        python.parent.mkdir(parents=True)
                        python.touch()
                run.side_effect = fake_command
                args = wizard.options(["--kitcom-port", "/dev/ttyUSB0"])
                wizard.fresh(args)
                original = wizard.CURRENT.resolve()
                self.assertEqual(wizard.ENV.stat().st_mode & 0o777, 0o600)
                secret = wizard.ENV.read_bytes()
                custom = b'mode: "off"\n# Custom settings\n'
                wizard.CONFIG.write_bytes(custom)
                with self.assertRaises(ValueError):
                    wizard.fresh(args)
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
                backups = list((root / "backups").iterdir())
                self.assertEqual(len(backups), 2)
                for backup in backups:
                    self.assertEqual((backup / wizard.CONFIG.name).read_bytes(), custom)
                    self.assertEqual((backup / wizard.ENV.name).stat().st_mode & 0o777, 0o600)
                self.assertFalse(any("start" in call.args or "enable" in call.args for call in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
