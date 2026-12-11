"""Exercise the actual HTTP listener with local objects and disposable credentials."""
import base64
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import yaml

GATEWAY = Path(__file__).resolve().parents[1] / "raspi-gateway"
sys.path.insert(0, str(GATEWAY))
from evcharge_access import Access, commissioning_error
from evcharge_gateway import build_arg_parser, gateway, start_http_server
from evcharge_smart import ESPHomeProvider, HAProvider, SmartController, WallboxSnapshot, read_entity_mapping, ControlDecision, SensorSnapshot


class CommissioningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "control.yaml"
        self.data = yaml.safe_load((GATEWAY / "config/evcharge_control.example.yaml").read_text())
        self.path.write_text(yaml.safe_dump(self.data))
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_device_ports_must_be_explicit_and_distinct(self):
        args = build_arg_parser().parse_args([])
        self.assertEqual((args.kitcom_port, args.rs485_port), ("", ""))
        self.assertEqual((args.http_bind, args.http_port), ("127.0.0.1", 8080))
        os.environ["EVCHARGE_KITCOM_PORT"] = "mock"
        args = build_arg_parser().parse_args(["--rs485-port", "mock"])
        with patch("evcharge_gateway.signal.signal"), self.assertRaises(ValueError):
            gateway(args)

    def test_no_default_or_shared_credentials(self):
        with self.assertRaises(ValueError):
            Access.from_env()
        with self.assertRaises(ValueError):
            Access("short", "x" * 24)
        with self.assertRaises(ValueError):
            Access("x" * 24, "x" * 24)

    def test_missing_devices_or_unconfirmed_limits_stay_in_monitor(self):
        self.assertEqual(commissioning_error(self.path, "port"), "monitor_only")
        os.environ["EVCHARGE_CONTROL_ENABLED"] = "1"
        self.assertEqual(commissioning_error(self.path, ""), "kitcom_unconfigured")
        self.assertEqual(commissioning_error(self.path, "port"), "meter_unconfigured")
        os.environ.update(EVCHARGE_ESPHOME_HOST="meter.example", EVCHARGE_ESPHOME_KEY="example")
        self.assertEqual(commissioning_error(self.path, "port"), "invalid_meter_key")
        os.environ["EVCHARGE_ESPHOME_KEY"] = base64.b64encode(secrets.token_bytes(32)).decode()
        self.assertEqual(commissioning_error(self.path, "port"), "")
        for key, value in (("contract_hard_w", 0), ("sensor_stale_s", 16),
                           ("l1_current_soft_a", float("nan")), ("max_amps", 33),
                           ("min_amps", 7), ("kitcom_current_command", "CCS"),
                           ("mqtt_enabled", True), ("mode", "invalid")):
            with self.subTest(key=key):
                self.path.write_text(yaml.safe_dump({**self.data, key: value}))
                self.assertTrue(commissioning_error(self.path, "port"))
        self.path.write_text("[")
        self.assertEqual(commissioning_error(self.path, "port"), "invalid_configuration")

    def test_monitor_samples_without_meter_and_never_acts(self):
        sampled = threading.Event()
        sender = Mock()
        def read(*_):
            sampled.set()
            return WallboxSnapshot(connected=True, charging=True)
        smart = SmartController(self.path, wallbox_reader=read, kitcom_authorization_sender=sender,
                                kitcom_current_sender=sender)
        smart.monitor_only = True
        smart.start()
        try:
            self.assertTrue(sampled.wait(3))
        finally:
            smart.stop()
        self.assertTrue(smart.last_wallbox.charging)
        self.assertIsNone(smart._safety_thread)
        sender.assert_not_called()

    def test_stop_during_poll_invalidates_pending_auto_start(self):
        import time
        sender = Mock()
        smart = SmartController(self.path, kitcom_current_sender=sender,
                                kitcom_authorization_sender=Mock(return_value=(200, {"ok": True})))
        smart.config.mode = "raspi_auto"
        smart.config.command_log_file = str(self.path.with_suffix(".jsonl"))
        smart.last_sensor = SensorSnapshot(ok=True, source="esphome", ts=time.time(), grid_total_w=0,
                                           l1_voltage_v=230, l1_current_a=0, l1_power_w=0)
        smart._sensor_thread = Mock()
        def poll(*_):
            smart.stop_charging("WEB_UI", "user", pause=True)
            return WallboxSnapshot(connected=True, ev_connected=True, status="KitComState:B")
        smart.wallbox_reader = Mock(side_effect=poll)
        with patch("evcharge_smart.compute_decision", return_value=ControlDecision(
                action="start", source="RASPI_AUTO", target_amps=8)):
            smart._tick()
        self.assertEqual(smart.config.mode, "safe")
        self.assertEqual(smart.wallbox_reader.call_count, 1)
        sender.assert_not_called()

    def test_unavailable_native_reading_is_not_a_fresh_zero(self):
        from types import SimpleNamespace
        provider = ESPHomeProvider()
        provider._entities = {1: "sdm630 l1 current"}
        provider._on_state(SimpleNamespace(key=1, state=0, missing_state=True))
        self.assertIsNone(provider.cached_snapshot().l1_current_a)

    def test_incomplete_mapping_falls_back_to_monitor(self):
        import evcharge_gateway
        os.environ["EVCHARGE_HA_ENTITIES"] = str(self.path.parent / "missing.json")
        args = build_arg_parser().parse_args(["--no-http", "--control-config", str(self.path)])
        errors = []
        with patch.object(evcharge_gateway, "commissioning_error", return_value=""), \
                patch("evcharge_gateway.signal.signal"), patch("evcharge_gateway.threading.Event"), \
                patch.object(SmartController, "start", lambda c: errors.append(c.monitor_only)):
            gateway(args)
        self.assertEqual(errors, [True])

    def test_mapping_is_explicit_and_scoped(self):
        mapping = {"sensors": {"ev_soc_pct": "sensor.my_car", "ev_soc_updated_at": "sensor.last_sync"},
                   "power": {"pv_w": "sensor.roof"}, "energy": {"wallbox_kwh": "sensor.meter"}}
        self.path.write_text(json.dumps(mapping))
        provider = HAProvider(read_entity_mapping(str(self.path))["sensors"])
        self.assertEqual(provider.ENTITY_MAP, {"sensor.my_car": "ev_soc_pct"})
        self.assertEqual(provider.EV_SOC_UPDATED_ENTITY, "sensor.last_sync")
        self.assertEqual(HAProvider({}).ENTITY_MAP, {})
        for bad in ({"sensors": {"grid_total_w": "sensor.example"}}, {"sensors": {"unknown": "sensor.example"}}, {"power": {"pv_w": "../invalid"}},
                    {"sensors": {"l1_power_w": "sensor.same", "l1_current_a": "sensor.same"}}):
            self.path.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                read_entity_mapping(str(self.path))


class GatewayHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.config = self.directory / "control.yaml"
        self.stop_sender = Mock(return_value=(200, {"ok": True}))
        self.smart = SmartController(self.config, kitcom_authorization_sender=self.stop_sender)
        self.smart.config.command_log_file = str(self.directory / "audit.jsonl")
        self.kitcom = Mock(port="example")
        self.password = secrets.token_urlsafe(32)
        self.token = secrets.token_urlsafe(32)
        self.basic = "Basic " + base64.b64encode(("evcharge:" + self.password).encode()).decode()

    def serve(self, enabled=False):
        self.smart.monitor_only = not enabled
        self.server = start_http_server(self.smart, self.kitcom, None, "127.0.0.1", 0,
                                        str(GATEWAY / "web"), access=Access(self.password, self.token,
                                                                          enabled, "" if enabled else "monitor_only"))
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, body=None, auth=None, **headers):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            client.request("GET" if body is None else "POST", path,
                           None if body is None else json.dumps(body),
                           {"Authorization": ("Bearer " + self.token) if auth is None else auth,
                            "Content-Type": "application/json", **headers})
            response = client.getresponse()
            text = response.read().decode()
            self.assertNotIn(self.password, text)
            self.assertNotIn(self.token, text)
            return response.status, text
        finally:
            client.close()

    def test_auth_covers_dashboard_files_api_and_stop(self):
        self.serve()
        for path in ("/", "/health", "/static/app.js", "/api/control/status", "/api/access"):
            self.assertEqual(self.request(path, auth="")[0], 401)
            self.assertEqual(self.request(path, auth=self.basic)[0], 200)
        self.assertEqual(self.request("/api/control/stop", {}, auth="Bearer wrong")[0], 401)
        self.assertEqual(self.request("/static/../evcharge_gateway.py")[0], 404)
        self.stop_sender.assert_not_called()

    def test_monitor_allows_only_explicit_stop(self):
        self.serve()
        self.assertFalse(json.loads(self.request("/api/access")[1])["control_enabled"])
        for path in ("control/mode", "control/target-current", "control/config", "kitcom/current/set",
                     "kitcom/reset", "kitcom/modbus/config", "rs485/write-coil"):
            self.assertEqual(self.request("/api/" + path, {})[0], 403)
        code, reply = self.request("/api/control/stop", {})
        self.assertEqual(code, 200)
        self.assertIsNone(json.loads(reply)["pause_persisted"])
        self.assertFalse(self.stop_sender.call_args.args[0])
        self.assertFalse(self.config.exists())
        self.kitcom.set_current.assert_not_called()

    def test_write_scope_and_browser_boundary(self):
        self.serve(True)
        self.assertTrue(json.loads(self.request("/api/access")[1])["control_enabled"])
        path = "/api/control/config"
        settings = {"ev_grid_boost_until_soc_pct": 51.5}
        self.assertEqual(self.request(path, settings, auth=self.basic, Origin="https://other.invalid")[0], 403)
        self.assertEqual(self.request(path, settings, **{"Content-Type": "text/plain"})[0], 415)
        for key, value in (("ev_grid_boost_until_soc_pct", 110), ("sensor_stale_s", 18),
                           ("command_log_file", "new"), ("esphome_host", "other"),
                           ("contract_hard_w", 8000), ("ev_low_soc_force_start_pct", float("nan"))):
            self.assertEqual(self.request(path, {key: value})[0], 400)
        self.assertEqual(self.request(path, settings, auth=self.basic)[0], 200)
        self.assertEqual(yaml.safe_load(self.config.read_text())["ev_grid_boost_until_soc_pct"], 51.5)
        for payload in ({"command": "CCS", "amps": 10}, {"command": "CC", "amps": 32}):
            self.assertEqual(self.request("/api/kitcom/current/set", payload)[0], 400)
        self.assertEqual(self.request("/api/kitcom/reset", {})[0], 404)
        self.assertEqual(self.request("/api/kitcom/modbus/config", {})[0], 404)
        self.kitcom.set_current.assert_not_called()

    def test_stop_latches_pause_even_without_telemetry(self):
        self.serve(True)
        self.smart.config.mode = "raspi_auto"
        self.assertEqual(self.request("/api/control/stop", {})[0], 200)
        self.assertEqual(yaml.safe_load(self.config.read_text())["mode"], "safe")
        with patch("evcharge_smart.save_config", side_effect=OSError):
            code, reply = self.request("/api/control/stop", {})
            self.assertEqual(code, 200)
            warning = json.loads(reply)
            self.assertTrue(warning["ok"])
            self.assertFalse(warning["pause_persisted"])
            self.assertIn("only in memory", warning["warning"])
            for path in ("/api/control/status", "/api/control/status/compact"):
                status = json.loads(self.request(path)[1])
                self.assertEqual(status["mode"], "safe")
                self.assertFalse(status["pause_persisted"])
                self.assertEqual(status["pause_warning"], warning["warning"])
        self.assertEqual(self.stop_sender.call_count, 2)
        saved = json.loads(self.request("/api/control/stop", {})[1])
        self.assertTrue(saved["pause_persisted"])
        self.assertIsNone(saved["pause_warning"])
        self.assertEqual(SmartController(self.config).config.mode, "safe")

    def test_delayed_manual_commands_cannot_outlive_stop_or_a_new_selection(self):
        self.serve(True)
        self.smart.last_sensor = SensorSnapshot(ok=True, source="esphome", ts=time.time(), grid_total_w=0,
                                               l1_voltage_v=230, l1_current_a=0, l1_power_w=0)
        self.smart.wallbox_reader = Mock(return_value=WallboxSnapshot(
            connected=True, ev_connected=True, status="KitComState:B", setpoint_a=8))
        current = self.smart.kitcom_current_sender = Mock(return_value=(200, {"ok": True}))
        mode = {"mode": "manual", "source": "MANUAL"}
        session = json.loads(self.request("/api/control/mode", mode)[1])["manual_session"]
        self.assertTrue(session)
        delayed = {"source": "MANUAL", "manual_session": session, "amps": 8}
        self.assertEqual(self.request("/api/control/stop", {}, auth=self.basic)[0], 200)
        for selected in ("safe", "manual"):
            if selected == "manual":
                new = json.loads(self.request("/api/control/mode", mode)[1])["manual_session"]
                self.assertTrue(new)
                self.assertNotEqual(session, new)
            for source in ("MANUAL", "WEB_UI", "RASPI_AUTO", "SAFETY", "HA"):
                code, _ = self.request("/api/control/target-current", dict(delayed, source=source))
                self.assertEqual(code, 409)
            self.assertEqual(self.request("/api/control/target-power", dict(delayed, watts=1840))[0], 409)
            self.assertEqual(self.request("/api/kitcom/current/set", dict(
                delayed, command="CC", dry_run=False, confirm="KITCOM_CURRENT_WRITE"))[0], 409)
            self.assertEqual(self.request("/api/control/target-current", {"amps": 8, "source": "WEB_UI"})[0], 409)
            self.assertEqual(self.smart.config.mode, selected)
            current.assert_not_called()
            self.kitcom.set_current.assert_not_called()
            self.assertEqual([call.args[0] for call in self.stop_sender.call_args_list], [False])
        self.assertEqual(self.request("/api/control/target-current", dict(delayed, manual_session=new))[0], 200)
        current.assert_called_once()
        self.assertEqual([call.args[0] for call in self.stop_sender.call_args_list], [False, True])

    def test_failed_mode_save_never_enables_control_or_clears_pause(self):
        self.serve(True)
        self.assertEqual(self.request("/api/control/mode", {"mode": "safe"})[0], 200)
        with patch("evcharge_smart.save_config", side_effect=OSError):
            self.assertEqual(self.request("/api/control/mode", {"mode": "raspi_auto"})[0], 503)
        self.assertEqual(self.smart.config.mode, "safe")
        self.assertIsNone(self.smart.status()["manual_session"])
        self.assertFalse(self.stop_sender.call_args.args[0])

    def test_blocked_mode_save_does_not_delay_stop_or_restore_cancelled_mode(self):
        from evcharge_smart import save_config
        entered, release, sent = threading.Event(), threading.Event(), threading.Event()
        self.stop_sender.side_effect = lambda *args: (sent.set() or (200, {"ok": True}))
        def delayed_save(path, cfg):
            if cfg.mode == "manual":
                entered.set()
                release.wait(timeout=5)
            save_config(path, cfg)
        responses = {}
        def call(op, payload):
            responses[op] = self.smart.handle_post("/api/control/" + op, payload)
        with patch("evcharge_smart.save_config", side_effect=delayed_save):
            first = threading.Thread(target=call, args=("mode", {"mode": "manual"}))
            second = threading.Thread(target=call, args=("stop", {"source": "WEB_UI"}))
            first.start()
            try:
                self.assertTrue(entered.wait(2))
                second.start()
                self.assertTrue(sent.wait(1), "STOP waited behind the filesystem")
                self.assertEqual(self.smart.status()["mode"], "safe")
            finally:
                release.set()
                first.join(3)
                if second.ident is not None:
                    second.join(3)
        self.assertEqual(responses["stop"][0], 200)
        self.assertFalse(responses["mode"][1]["ok"])
        self.assertIsNone(self.smart.status()["manual_session"])
        self.assertEqual(SmartController(self.config).config.mode, "safe")

    def test_mode_cannot_queue_behind_pause_persistence(self):
        entered, release = threading.Event(), threading.Event()
        def delayed_save(*args):
            entered.set()
            release.wait(timeout=4)
        with patch("evcharge_smart.save_config", side_effect=delayed_save):
            worker = threading.Thread(target=self.smart.handle_post, args=("/api/control/stop", {}))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                code, reply = self.smart.handle_post("/api/control/mode", {"mode": "raspi_auto"})
                self.assertFalse(reply["ok"])
                self.assertNotEqual(code, 200)
                self.assertEqual(self.smart.config.mode, "safe")
            finally:
                release.set()
                worker.join(2)

    def test_safety_stop_during_threshold_save_restores_prior_settings(self):
        from evcharge_smart import save_config
        old = self.smart.config.ev_grid_boost_until_soc_pct
        def interrupted(path, cfg):
            if cfg.ev_grid_boost_until_soc_pct != old:
                self.smart.stop_charging("SAFETY", "sensor_stale_stop")
            save_config(path, cfg)
        with patch("evcharge_smart.save_config", side_effect=interrupted):
            with self.assertRaises(ValueError):
                self.smart.update_config({"ev_grid_boost_until_soc_pct": 77})
        self.assertEqual(self.smart.config.ev_grid_boost_until_soc_pct, old)
        self.assertEqual(SmartController(self.config).config.ev_grid_boost_until_soc_pct, old)


if __name__ == "__main__":
    unittest.main()
