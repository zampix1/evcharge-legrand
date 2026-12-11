import os
import json
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import time
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "raspi-gateway"))

from evcharge_access import Access
from evcharge_gateway import _parse_extra_ports, build_arg_parser, gateway, make_wallbox_reader, start_http_server
from evcharge_smart import ControlConfig


class ParseExtraPortsTests(unittest.TestCase):
    def test_empty_returns_no_ports(self) -> None:
        self.assertEqual(_parse_extra_ports(""), [])
        self.assertEqual(_parse_extra_ports(None), [])
        self.assertEqual(_parse_extra_ports("   "), [])

    def test_single_port(self) -> None:
        self.assertEqual(_parse_extra_ports("8766"), [8766])

    def test_comma_and_semicolon_lists(self) -> None:
        self.assertEqual(_parse_extra_ports("8080,8766"), [8080, 8766])
        self.assertEqual(_parse_extra_ports("8080; 8766"), [8080, 8766])

    def test_ignores_invalid_and_dedupes_preserving_order(self) -> None:
        self.assertEqual(_parse_extra_ports("8766, x, 8766, 70000, 0, 9000"), [8766, 9000])

    def test_out_of_range_dropped(self) -> None:
        self.assertEqual(_parse_extra_ports("0,65536,65535,1"), [65535, 1])


class NativeGatewayTests(unittest.TestCase):
    def test_import_does_not_require_bluetooth_or_mqtt_packages(self) -> None:
        script = """
import builtins
original = builtins.__import__
def import_without_legacy(name, *args, **kwargs):
    if name.split('.')[0] in {'bleak', 'paho'}:
        raise AssertionError('legacy dependency imported: ' + name)
    return original(name, *args, **kwargs)
builtins.__import__ = import_without_legacy
import evcharge_gateway
"""
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "raspi-gateway")
        result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cli_only_exposes_native_transports_and_control(self) -> None:
        parser = build_arg_parser()
        args = parser.parse_args(["--http-port", "8080", "--http-extra-ports", "8766", "--rs485-port", "/dev/ttySC0"])
        self.assertEqual(args.http_port, 8080)
        self.assertEqual(args.http_extra_ports, "8766")
        self.assertEqual(args.rs485_port, "/dev/ttySC0")
        for name in ("ble_address", "disable_ble", "mqtt_host", "history_file", "enable_writes"):
            self.assertFalse(hasattr(args, name), name)

    def test_lifecycle_starts_and_stops_native_controller(self) -> None:
        args = build_arg_parser().parse_args(["--no-http"])
        with patch("evcharge_gateway.threading.Event") as event_class, \
                patch("evcharge_gateway.signal.signal"), \
                patch("evcharge_gateway.KitComStatusService") as kitcom_class, \
                patch("evcharge_gateway.RS485StatusService"), \
                patch("evcharge_gateway.SmartController") as smart_class:
            self.assertEqual(gateway(args), 0)
        event_class.return_value.wait.assert_called_once_with()
        smart_class.return_value.start.assert_called_once_with()
        smart_class.return_value.stop.assert_called_once_with()
        positional, keyword = smart_class.call_args
        self.assertEqual(positional, (args.control_config,))
        self.assertEqual(set(keyword), {"kitcom_current_sender", "kitcom_current_start_sender", "kitcom_authorization_sender", "wallbox_reader"})
        self.assertTrue(callable(kitcom_class.return_value.current_admission))
        self.assertTrue(callable(kitcom_class.return_value.authorization_admission))


class NativeWallboxReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kitcom = Mock()
        self.rs485 = Mock()
        self.kitcom.current_snapshot.return_value = {
            "ok": True, "ts": time.time(), "freshness_s": 0.0,
            "values": {"state": "C", "cc": "16", "cci": "15.5"},
        }
        self.rs485.status.return_value = {"ok": False, "last_error": "not connected"}
        self.read = make_wallbox_reader(self.kitcom, self.rs485)

    def test_kitcom_is_authoritative_and_does_not_add_legacy_fields(self) -> None:
        snapshot = self.read(ControlConfig(), 230)
        self.assertTrue(snapshot.connected)
        self.assertTrue(snapshot.ev_connected)
        self.assertTrue(snapshot.charging)
        self.assertEqual(snapshot.status, "KitComState:C")
        self.assertEqual(snapshot.setpoint_a, 16)
        self.assertEqual(snapshot.ev_power_w, 3565)
        self.assertEqual(snapshot.raw["operational_source"], "kitcom_usb")
        self.assertNotIn("ble_gateway", snapshot.raw)

    def test_native_authorization_without_a_measurement_is_not_zero_or_charging(self):
        for value in (None, "bad", "NaN", "inf", "-1", "0"):
            with self.subTest(value=value):
                values = {"state": "C", "cc": "16"}
                if value is not None:
                    values["cci"] = value
                self.kitcom.current_snapshot.return_value["values"] = values
                snapshot = make_wallbox_reader(self.kitcom, None)(ControlConfig(), 230)
                self.assertTrue(snapshot.ev_connected)
                self.assertFalse(snapshot.charging)
                self.assertEqual(snapshot.instant_current_a, 0.0 if value == "0" else None)
                self.assertEqual(snapshot.ev_power_w, 0.0 if value == "0" else None)

    def test_each_control_cycle_refreshes_usb_without_repolling_rs485(self):
        for cc in (17, 14, 18):
            self.kitcom.current_snapshot.return_value["values"]["cc"] = str(cc)
            self.assertEqual(self.read(ControlConfig(), 230).setpoint_a, cc)
        self.assertEqual(self.kitcom.current_snapshot.call_count, 3)
        self.rs485.status.assert_called_once_with()

    def test_expired_or_missing_timestamp_does_not_authorize_draw(self):
        with patch("evcharge_gateway.time.time", return_value=1000):
            self.kitcom.current_snapshot.return_value["ts"] = 985
            self.assertTrue(self.read(ControlConfig(), 230).charging)
            for stamp in (None, 984.99, 1001, float("nan")):
                with self.subTest(stamp=stamp):
                    self.kitcom.current_snapshot.return_value["ts"] = stamp
                    observed = self.read(ControlConfig(), 230)
                    self.assertFalse(observed.connected)
                    self.assertIsNone(observed.instant_current_a)
                    self.assertIsNone(observed.setpoint_a)

    def test_failed_usb_poll_requires_new_rs485_even_during_diagnostic_cache_window(self):
        registers = [0] * 19
        registers[18] = 1550
        self.rs485.status.side_effect = [
            {"ok": True, "ts": time.time(), "start_register": 0xB000, "registers": registers},
            {"ok": False, "last_error": "offline"},
        ]
        with patch("evcharge_gateway.time.monotonic", side_effect=[1000, 1001]):
            self.assertTrue(self.read(ControlConfig(), 230).charging)
            self.kitcom.current_snapshot.return_value = {"ok": False}
            observed = self.read(ControlConfig(), 230)
        self.assertEqual(self.rs485.status.call_count, 2)
        self.assertFalse(observed.connected)
        self.assertIsNone(observed.instant_current_a)

    def test_failed_native_transports_return_disconnected(self) -> None:
        self.kitcom.current_snapshot.return_value = {"ok": False, "last_error": "offline"}
        snapshot = self.read(ControlConfig(), 230)
        self.assertFalse(snapshot.connected)
        self.assertFalse(snapshot.charging)
        self.assertIsNone(snapshot.ev_connected)
        self.assertEqual(snapshot.raw["operational_source"], "none")

    def test_rs485_fallback_retains_measured_current_without_inventing_ev_presence(self) -> None:
        self.kitcom.current_snapshot.return_value = {"ok": False}
        registers = [0] * 19
        registers[12] = 3200
        registers[17] = 1600
        registers[18] = 1550
        self.rs485.status.return_value = {"ok": True, "ts": time.time(), "start_register": 0xB000, "registers": registers}
        snapshot = self.read(ControlConfig(), 230)
        self.assertEqual(snapshot.raw["operational_source"], "rs485_modbus")
        self.assertEqual(snapshot.setpoint_a, 16)
        self.assertEqual(snapshot.instant_current_a, 15.5)
        expired = snapshot.fresh_view(time.time() + 16)
        self.assertFalse(expired.connected)
        self.assertIsNone(expired.ev_power_w)
        self.assertTrue(snapshot.charging)
        self.assertIsNone(snapshot.ev_connected)

    def test_unknown_native_state_is_not_reported_as_connected_ev(self) -> None:
        self.kitcom.current_snapshot.return_value["values"] = {"state": "R", "cc": "16"}
        snapshot = self.read(ControlConfig(), 230)
        self.assertTrue(snapshot.connected)
        self.assertIsNone(snapshot.ev_connected)
        self.assertFalse(snapshot.charging)
        self.assertEqual(snapshot.status, "KitComState:R")


class NativeHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        class InMemoryHTTPServer:
            def __init__(self, address, handler):
                self.RequestHandlerClass = handler

            def serve_forever(self):
                pass

        cls.smart = Mock()
        cls.smart.config.min_amps, cls.smart.config.max_amps = 8, 32
        cls.kitcom = Mock()
        cls.rs485 = Mock()
        with patch("evcharge_gateway.ThreadingHTTPServer", InMemoryHTTPServer), patch("evcharge_gateway.threading.Thread"):
            cls.server = start_http_server(cls.smart, cls.kitcom, cls.rs485, "127.0.0.1", 0, "web", access=Access("P" * 24, "T" * 24, True, ""))

    def setUp(self) -> None:
        self.smart.reset_mock(side_effect=True)
        self.kitcom.reset_mock()
        self.rs485.reset_mock()
        self.smart.status.return_value = {
            "ok": True, "actuation_backend": "kitcom_usb", "wallbox_operational": True,
            "wallbox_operational_source": "kitcom_usb", "kitcom_age_s": 0, "kitcom_stale": False,
            "wallbox": {"connected": True, "status": "KitComState:B", "setpoint_a": 16,
                "raw": {"kitcom": {"ok": True, "connected": True, "read_ok": True, "freshness_s": 0, "values": {"state": "B", "cc": "16"}}}},
        }

    def request(self, path, payload=None):
        handler = object.__new__(self.server.RequestHandlerClass)
        handler.path = path
        body = b"" if payload is None else json.dumps(payload).encode()
        handler.headers = {"Authorization": "Bearer " + "T" * 24, "Content-Type": "application/json", "Content-Length": str(len(body))}
        handler.rfile = BytesIO(body)
        handler._send_json = Mock()
        if payload is None:
            handler.do_GET()
        else:
            handler.do_POST()
        return handler._send_json.call_args.args

    def test_removed_legacy_routes_return_404(self) -> None:
        for path in ("/api/state", "/api/metadata", "/api/history", "/api/stats", "/api/commands", "/api/ble/status"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        for path in ("/api/ble/recover", "/api/command/start", "/api/command/stop", "/api/command/set-current"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, {})[0], 404)
        self.kitcom.set_current.assert_not_called()
        self.smart.handle_post.assert_not_called()

    def test_health_uses_native_cached_status_and_no_serial_reads(self) -> None:
        status, payload = self.request("/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload["http_alive"])
        self.assertTrue(payload["wallbox_state_fresh"])
        self.assertTrue(payload["connected"])
        self.assertEqual(payload["wallbox_operational_source"], "kitcom_usb")
        self.assertFalse(any("ble" in name for name in payload))
        self.kitcom.current_snapshot.assert_not_called()
        self.rs485.status.assert_not_called()

    def test_compact_status_has_native_state_and_no_legacy_field(self) -> None:
        status, payload = self.request("/api/control/status/compact")
        self.assertEqual(status, 200)
        self.assertEqual(payload["kitcom"]["values"]["state"], "B")
        self.assertNotIn("ble_connected", payload)

    def test_ha_energy_history_and_solar_history_are_preserved(self) -> None:
        self.smart.energy_daily.return_value = {"ok": True, "source": "ha", "days": []}
        self.smart.solar_follow_history.return_value = {"ok": True, "samples": []}
        self.assertEqual(self.request("/api/energy/daily?days=7")[0], 200)
        self.smart.energy_daily.assert_called_once_with(days=7)
        self.assertEqual(self.request("/api/solar-follow/history?hours=6&limit=100")[0], 200)
        self.smart.solar_follow_history.assert_called_once_with(hours=6.0, limit=100)

    def test_control_settings_continue_to_reach_native_controller(self) -> None:
        self.smart.handle_post.return_value = (200, {"ok": True, "mode": "off"})
        payload = {"mode": "off", "source": "WEB_UI"}
        self.assertEqual(self.request("/api/control/mode", payload), (200, {"ok": True, "mode": "off"}))
        self.smart.handle_post.assert_called_once_with("/api/control/mode", payload)

    def test_native_current_preview_stays_dry_run_without_live_guard_or_write(self) -> None:
        self.kitcom.set_current.return_value = {"ok": True, "dry_run": True}
        self.assertEqual(self.request("/api/kitcom/current/set", {"amps": 16, "command": "CC"})[0], 200)
        self.assertTrue(self.kitcom.set_current.call_args.kwargs["dry_run"])
        self.smart.current_actuation.assert_not_called()

    def test_rs485_coil_write_is_rejected_without_calling_serial_service(self) -> None:
        for payload in ({"address": "0xB007", "value": True},
                {"address": "0xB007", "value": True, "apply": True,
                 "same_value_only": False, "confirm": "WRITE_RS485_COIL_B007_1"}):
            status, response = self.request("/api/rs485/write-coil", payload)
            self.assertEqual(status, 409)
            self.assertFalse(response["ok"])
            self.assertIn("diagnostic-only", response["error"])
        self.assertEqual(self.rs485.mock_calls, [])

    def test_rs485_diagnostic_reads_remain_available(self) -> None:
        self.rs485.status.return_value = {"ok": True, "source": "rs485_modbus"}
        self.rs485.manual_map.return_value = {"ok": True, "coils": []}
        self.assertEqual(self.request("/api/rs485/status"), (200, self.rs485.status.return_value))
        self.assertEqual(self.request("/api/rs485/manual-map"), (200, self.rs485.manual_map.return_value))
        self.rs485.status.assert_called_once_with()
        self.rs485.manual_map.assert_called_once_with()
        self.rs485.write_single_coil.assert_not_called()

    def test_live_current_still_enters_smart_admission_context(self) -> None:
        self.kitcom.set_current.return_value = {"ok": True}
        self.smart.current_actuation.return_value = nullcontext()
        self.smart.manual_epoch.return_value = 7
        payload = {"amps": 16, "command": "CC", "apply": True, "confirm": "test-only", "manual_session": "test"}
        self.assertEqual(self.request("/api/kitcom/current/set", payload)[0], 200)
        self.assertEqual(self.smart.manual_epoch.call_count, 2)
        self.smart.manual_epoch.assert_called_with("test")
        self.smart.current_actuation.assert_called_once_with(16, expected_epoch=7, admission_at_wire_only=False)
        self.assertFalse(self.kitcom.set_current.call_args.kwargs["dry_run"])
        self.smart.publish_current_readback.assert_called_once_with(self.kitcom.set_current.return_value, 7)

    def test_stop_during_live_readback_suppresses_stale_success(self):
        self.smart.manual_epoch.side_effect = [7, None]
        self.kitcom.set_current.return_value = {"ok": True}
        self.smart.current_actuation.return_value = nullcontext()
        code, result = self.request("/api/kitcom/current/set", {
            "amps": 16, "command": "CC", "apply": True, "manual_session": "test", "confirm": "test-only"})
        self.assertEqual(code, 409)
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
