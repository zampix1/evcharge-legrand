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

    @staticmethod
    def feedback(cc, cci, stamp=None):
        values = {"cc": str(cc), "state": "E"}
        if cci is not None:
            values["cci"] = str(cci)
        stamp = time.time() if stamp is None else stamp
        return {"ok": True, "after": {"ok": True, "ts": stamp, "values": values}}

    def set_active(self):
        self.smart.config.max_amps = 20
        self.smart.config.kitcom_current_command = "CC"
        self.smart.config.l1_current_hard_a = 28
        self.smart.config.l1_power_hard_w = 6200
        self.smart.last_sensor = SensorSnapshot(ok=True, source="esphome", ts=time.time(),
            grid_total_w=5200, l1_voltage_v=224, l1_current_a=16, l1_power_w=3600)
        self.smart.last_wallbox = WallboxSnapshot.from_kitcom(self.feedback(17, 14.7)["after"], 224)

    def test_manual_current_publishes_actual_response_in_both_payloads_without_serial_poll(self):
        self.set_active()
        self.serve(True)
        code, reply = self.request("/api/control/mode", {"mode": "manual", "source": "WEB_UI"})
        self.assertEqual(code, 200)
        selection = json.loads(reply)
        self.kitcom.set_current.return_value = self.feedback(14, 12.55)
        payload = dict(command="CC", amps=14, apply=True, confirm="KITCOM_CURRENT_WRITE",
                       manual_session=selection["manual_session"])
        self.assertEqual(self.request("/api/kitcom/current/set", payload)[0], 200)
        for endpoint in ("/api/control/status", "/api/control/status/compact"):
            code, reply = self.request(endpoint)
            self.assertEqual(code, 200)
            status = json.loads(reply)
            self.assertFalse(status["kitcom_stale"])
            self.assertGreaterEqual(status["kitcom_age_s"], 0)
            self.assertLessEqual(status["kitcom_age_s"], 15)
            self.assertEqual(status["wallbox"]["setpoint_a"], 14)
            self.assertEqual(status["wallbox"]["instant_current_a"], 12.55)
            self.assertEqual(status["wallbox"]["ev_power_w"], 12.55 * 224)
            reading = status["kitcom"] if endpoint.endswith("/compact") else status["wallbox"]["raw"]["kitcom"]
            self.assertEqual(reading["freshness_s"], status["kitcom_age_s"])
            self.assertEqual(reading["values"]["cc"], "14")
        self.assertTrue(json.loads(self.request("/health")[1])["wallbox_state_fresh"])
        self.kitcom.current_snapshot.assert_not_called()
        self.stop_sender.assert_not_called()

    def test_readback_preserves_unexpired_diagnostics_without_extending_them(self):
        self.set_active()
        previous = self.smart.last_wallbox.raw["kitcom"]
        previous["diagnostics_ts"] = 1000
        previous["values"].update(fm="5", error="42", modbus_addr="1", ccs="20")
        with patch("evcharge_smart._now", return_value=1599) as now:
            update = self.feedback(14, None, 1599)
            update["after"]["decoded"] = {"error": {"raw": None}}
            self.smart.publish_current_readback(update, self.smart._stop_epoch)
            raw = self.smart.last_wallbox.raw["kitcom"]
            self.assertEqual(raw["diagnostics_ts"], 1000)
            self.assertEqual(raw["decoded"]["error"]["raw"], "42")
            self.assertEqual(raw["decoded"]["modbus"]["address"], 1)
            self.assertEqual(raw["values"]["cc"], "14")
            self.assertNotIn("ccs", raw["values"])
            self.assertNotIn("cci", raw["values"])
            now.return_value = 1600
            self.smart.publish_current_readback(self.feedback(15, 13.7, 1600), self.smart._stop_epoch)
            self.assertNotIn("error", self.smart.last_wallbox.raw["kitcom"]["values"])

    def test_immediate_readback_does_not_invent_current_or_accept_old_values(self):
        for result in ({"ok": False}, {"ok": True}, self.feedback(14, 13, time.time() - 60),
                       self.feedback(14, None), self.feedback(14, float("nan"))):
            with self.subTest(result=result):
                self.set_active()
                self.smart.publish_current_readback(result, self.smart._stop_epoch)
                view = self.smart.status()["wallbox"]
                self.assertIsNone(view["instant_current_a"])
                self.assertIsNone(view["ev_power_w"])
                self.assertFalse(view["charging"])
        self.smart.publish_current_readback(self.feedback(14, 0), self.smart._stop_epoch)
        self.assertEqual(self.smart.status()["wallbox"]["instant_current_a"], 0)

    def test_expired_cached_observation_cannot_drive_ui_or_charge_decision(self):
        self.set_active()
        self.serve(True)
        self.smart.config.mode = "raspi_auto"
        stamp = self.smart.last_wallbox.raw["kitcom"]["ts"]
        with patch("evcharge_smart._now", return_value=stamp + 16):
            self.smart.last_sensor.ts = stamp + 16
            status = self.smart.status()
            self.assertTrue(status["kitcom_stale"])
            self.assertEqual(status["kitcom_age_s"], 16)
            self.assertIsNone(status["wallbox"]["setpoint_a"])
            self.assertFalse(status["wallbox_operational"])
            self.assertEqual(status["decision"]["action"], "noop")
            self.smart.last_sensor.grid_total_w = 6800
            self.assertEqual(self.smart.status()["decision"]["action"], "stop")
            compact = json.loads(self.request("/api/control/status/compact")[1])
            self.assertTrue(compact["kitcom_stale"])
            self.assertIsNone(compact["kitcom"]["values"].get("cc"))
            self.assertFalse(json.loads(self.request("/health")[1])["wallbox_state_fresh"])

    def test_wallbox_poll_started_before_write_cannot_cover_new_feedback(self):
        self.set_active()
        self.smart.config.mode = "manual"
        self.smart._sensor_thread = Mock()

        def slow_poll(*args):
            old = self.smart.last_wallbox
            self.smart.publish_current_readback(self.feedback(14, 12.55), self.smart._stop_epoch)
            return old

        self.smart.wallbox_reader = slow_poll
        self.smart._tick()
        self.assertEqual(self.smart.last_wallbox.setpoint_a, 14)
        self.assertEqual(self.smart.last_wallbox.instant_current_a, 12.55)

    def test_stop_cannot_be_undone_by_late_post_write_telemetry(self):
        self.set_active()
        old_epoch = self.smart._stop_epoch
        self.serve(True)
        self.assertEqual(self.request("/api/control/stop", {})[0], 200)
        self.smart.publish_current_readback(self.feedback(18, 15), old_epoch)
        view = self.smart.status()
        self.assertTrue(view["kitcom_stale"])
        self.assertFalse(view["wallbox"]["charging"])
        self.assertEqual(view["mode"], "safe")

    def test_uncertain_start_is_revoked_and_retried_without_waiting_for_a_meter_fault(self):
        self.set_active()
        self.smart.config.mode = "raspi_auto"
        self.smart.last_sensor.grid_total_w = 100
        self.smart.last_sensor.l1_current_a = 1
        self.smart.last_sensor.l1_power_w = 150
        self.smart.wallbox_reader = Mock(return_value=WallboxSnapshot(
            connected=True, ev_connected=True, status="KitComState:B", setpoint_a=12))
        self.smart.kitcom_current_sender = Mock(return_value=(200, {"ok": True}))
        self.stop_sender.side_effect = [(400, {"ok": False, "authorization_uncertain": True}),
                                        (400, {"ok": False}), (200, {"ok": True})]
        result = self.smart.apply_current(12, "start", "RASPI_AUTO")
        self.assertFalse(result["ok"])
        self.assertTrue(self.smart.status()["authorization_uncertain"])
        self.assertIsNotNone(self.smart.validate_current_admission(12, start_when_idle=True))
        self.smart._supervise_once()
        self.assertEqual([x.args[0] for x in self.stop_sender.call_args_list], [True, False, False])
        self.assertFalse(self.smart.status()["authorization_uncertain"])
        self.assertTrue(self.smart.status()["restart_lockout"])

    def test_incomplete_preparation_does_not_leave_previous_reading_live(self):
        self.set_active()
        self.smart.last_sensor.grid_total_w = 100
        self.smart.last_sensor.l1_current_a = 1
        self.smart.last_sensor.l1_power_w = 150
        self.smart.wallbox_reader = Mock(return_value=WallboxSnapshot(
            connected=True, ev_connected=True, status="KitComState:B", setpoint_a=12))
        self.smart.kitcom_current_sender = Mock(return_value=(400, {"ok": False}))
        result = self.smart.apply_current(12, "start", "MANUAL")
        self.assertFalse(result["ok"])
        self.assertIsNone(self.smart.status()["wallbox"]["setpoint_a"])
        self.stop_sender.assert_not_called()

    def test_auto_adjustment_uses_one_poll_and_actual_readback(self):
        self.set_active()
        self.smart._sensor_thread = Mock()
        self.smart.config.mode = "raspi_auto"
        self.smart.config.autopilot_dry_run = False
        self.smart.wallbox_reader = Mock(return_value=self.smart.last_wallbox)
        self.smart.kitcom_current_sender = Mock(return_value=(200, self.feedback(14, 12.55)))
        with patch("evcharge_smart.compute_decision", return_value=ControlDecision(
                action="set_current", source="RASPI_AUTO", target_amps=14, reason="grid_balance_adjust")):
            self.smart._tick()
        self.smart.wallbox_reader.assert_called_once()
        self.smart.kitcom_current_sender.assert_called_once()
        self.assertEqual(self.smart.status()["wallbox"]["setpoint_a"], 14)
        self.assertEqual(self.smart.status()["wallbox"]["instant_current_a"], 12.55)
        self.stop_sender.assert_not_called()

    def test_stop_during_monitor_poll_discards_the_in_flight_sample(self):
        self.serve()
        self.set_active()
        pending = self.smart.last_wallbox
        responses = []

        def stop_before_return(*_):
            # Run a single monitor cycle with Stop arriving during serial I/O.
            self.smart._stop.set()
            responses.append(self.request("/api/control/stop", {})[0])
            return pending

        self.smart.wallbox_reader = stop_before_return
        self.smart._observe_wallbox()
        self.assertEqual(responses, [200])
        self.assertEqual([call.args[0] for call in self.stop_sender.call_args_list], [False])
        status = json.loads(self.request("/api/control/status/compact")[1])
        self.assertTrue(status["kitcom_stale"])
        self.assertIsNone(status["wallbox"]["instant_current_a"])
        self.assertFalse(status["wallbox"]["charging"])
        self.assertEqual(status["safety_state"], "monitor_only")
        self.assertFalse(self.config.exists())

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
