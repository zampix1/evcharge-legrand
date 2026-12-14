from __future__ import annotations

from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "raspi-gateway"))
import evcharge_kitcom as kitcom  # noqa: E402

from evcharge_kitcom import (  # noqa: E402
    DEFAULT_STATUS_QUERIES,
    EXTENDED_READ_ONLY_QUERIES,
    KITCOM_MODBUS_ROLLBACK_CONFIRM,
    KITCOM_MODBUS_WRITE_CONFIRM,
    KITCOM_AUTH_WRITE_CONFIRM,
    KITCOM_CURRENT_WRITE_CONFIRM,
    KITCOM_MODE_WRITE_CONFIRM,
    KITCOM_RESET_CONFIRM,
    KitComClient,
    KitComError,
    KitComStatusService,
    kitcom_ev_connected,
    decode_kitcom_values,
    normalize_kitcom_mode,
    normalize_current_write_command,
    normalize_guarded_write_command,
    normalize_read_only_query,
    parse_response_line,
    parse_response_values,
    _KITCOM_SERIAL_LOCK,
)


class FakeSerial:
    def __init__(self, responses: dict[str, list[str]]) -> None:
        self.responses = responses
        self.buffer = bytearray()
        self.writes: list[str] = []
        self.closed = False

    def write(self, data: bytes) -> int:
        command = data.decode("ascii").strip()
        self.writes.append(command)
        for line in self.responses.get(command, []):
            self.buffer.extend(line.encode("ascii") + b"\r\n")
        return len(data)

    def read(self, size: int = 1) -> bytes:
        if not self.buffer:
            return b""
        out = self.buffer[:size]
        del self.buffer[:size]
        return bytes(out)

    def flush(self) -> None:
        return None

    def reset_input_buffer(self) -> None:
        self.buffer.clear()

    def close(self) -> None:
        self.closed = True


class SlowSerial(FakeSerial):
    def read(self, size: int = 1) -> bytes:
        time.sleep(0.01)
        return super().read(size)


def read_available_fake_lines(_client, handle, timeout_s=None):
    """Drain deterministic fake responses; timeout behavior has separate tests."""
    response = bytearray()
    while chunk := handle.read(1):
        response.extend(chunk)
    return response.decode("ascii").splitlines()


class KitComTests(unittest.TestCase):
    def test_parse_response_line(self) -> None:
        self.assertEqual(parse_response_line("SoftwareVersion:V01.18.10"), ("SoftwareVersion", "V01.18.10"))
        self.assertEqual(parse_response_line("CCS:14\r\n"), ("CCS", "14"))
        self.assertEqual(parse_response_line("State:E CCI:12.84"), ("State", "E"))
        self.assertEqual(parse_response_values("CC:14 CCI:13.22"), {"cc": "14", "cci": "13.22"})
        self.assertIsNone(parse_response_line("Booting"))

    def test_read_only_query_validation(self) -> None:
        self.assertEqual(normalize_read_only_query("CCS?\r"), "CCS?")
        self.assertEqual(normalize_read_only_query("RaspberryPiMode?"), "RaspberryPiMode?")
        self.assertEqual(normalize_read_only_query("ModbusB?"), "ModbusB?")
        with self.assertRaises(ValueError):
            normalize_read_only_query("CCS:14")
        with self.assertRaises(ValueError):
            normalize_read_only_query("Unknown?")
        self.assertEqual(
            set(EXTENDED_READ_ONLY_QUERIES),
            {
                "RaspberryPiMode?",
                "Side?",
                "WeekYearProduction?",
                "HardwareVersion?",
                "FM?",
                "BT?",
                "ModbusP?",
                "ModbusB?",
                "ModbusSB?",
                "ModbusEMA?",
                "ModbusDLMA?",
                "CCCa?",
                "CCSL1?",
                "CCSL2?",
                "CCSL3?",
                "CCSL4?",
            },
        )
        self.assertEqual(parse_response_values("CCCa:32 CCSL4:16"), {"ccca": "32", "ccsl4": "16"})

    def test_guarded_write_command_validation(self) -> None:
        self.assertEqual(normalize_guarded_write_command("FM:5\r"), "FM:5")
        self.assertEqual(normalize_guarded_write_command("FM:2"), "FM:2")
        self.assertEqual(normalize_guarded_write_command("FM:4"), "FM:4")
        self.assertEqual(normalize_guarded_write_command("ModbusAddr:1"), "ModbusAddr:1")
        self.assertEqual(normalize_guarded_write_command("RFIDA:1"), "RFIDA:1")
        self.assertEqual(normalize_guarded_write_command("RFIDA:0"), "RFIDA:0")
        self.assertEqual(normalize_guarded_write_command("RFIDENOK"), "RFIDENOK")
        self.assertEqual(normalize_guarded_write_command("RFIDUMNOK"), "RFIDUMNOK")
        self.assertEqual(normalize_guarded_write_command("CAUOK"), "CAUOK")
        self.assertEqual(normalize_guarded_write_command("CAUNOK"), "CAUNOK")
        with self.assertRaises(ValueError):
            normalize_guarded_write_command("FM:6")
        with self.assertRaises(ValueError):
            normalize_guarded_write_command("RFIDA:2")
        with self.assertRaises(ValueError):
            normalize_guarded_write_command("ModbusAddr:0")
        with self.assertRaises(ValueError):
            normalize_guarded_write_command("SoftwareVersion?")

    def test_current_write_command_validation(self) -> None:
        self.assertEqual(normalize_current_write_command("CCS", 14), "CCS:14")
        self.assertEqual(normalize_current_write_command("CC", "8"), "CC:08")
        self.assertEqual(normalize_current_write_command("CCEl", 16), "CCEl:16")
        self.assertEqual(normalize_current_write_command("CCS", 8), "CCS:08")
        self.assertEqual(normalize_current_write_command("CCS", 9), "CCS:09")
        self.assertEqual(normalize_current_write_command("CCS", 10), "CCS:10")
        with self.assertRaises(ValueError):
            normalize_current_write_command("CCElx", 14)
        with self.assertRaises(ValueError):
            normalize_current_write_command("CCS", 7)
        with self.assertRaises(ValueError):
            normalize_current_write_command("CCS", 33)

    def test_mode_and_value_decoding(self) -> None:
        self.assertEqual(normalize_kitcom_mode("Permanent"), ("permanent", 1))
        self.assertEqual(normalize_kitcom_mode("HpHc"), ("hp_hc", 2))
        self.assertEqual(normalize_kitcom_mode("PlanningMode"), ("planning", 4))
        self.assertEqual(normalize_kitcom_mode("modbus"), ("modbus", 5))
        with self.assertRaises(ValueError):
            normalize_kitcom_mode("ocpp")
        decoded = decode_kitcom_values(
            {
                "state": "C",
                "fm": "5",
                "bt": "0",
                "initialized": "1",
                "kit_com": "1",
                "modbus_p": "1",
                "modbus_b": "3",
                "modbus_sb": "0",
            }
        )
        self.assertEqual(decoded["state"]["label"], "charging")
        self.assertEqual(decoded["fm"]["label"], "modbus")
        self.assertEqual(decoded["bt"]["label"], "disabled")
        # initialized:1 = provisioning/primo avvio (non "ready")
        self.assertTrue(decoded["initialized"]["provisioning"])
        self.assertFalse(decoded["initialized"]["operational"])
        self.assertEqual(decoded["initialized"]["label"], "provisioning")
        self.assertEqual(decoded["modbus"]["parity_label"], "even")
        self.assertEqual(decoded["modbus"]["baudrate_label"], "19200")

        decoded = decode_kitcom_values({"state": "E"})
        self.assertEqual(decoded["state"]["label"], "charging")

    def test_client_handshake_and_query(self) -> None:
        fake = FakeSerial(
            {
                "RaspberryPiModeOK": ["Device:Right"],
                "SoftwareVersion?": ["SoftwareVersion:V01.18.10"],
            }
        )

        client = KitComClient("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        result = client.query("SoftwareVersion?")

        self.assertEqual(fake.writes, ["RaspberryPiModeOK", "SoftwareVersion?"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["values"]["software_version"], "V01.18.10")
        self.assertEqual(result["handshake_raw"], ["Device:Right"])

    def test_open_fails_fast_when_serial_lock_is_busy(self) -> None:
        acquired = _KITCOM_SERIAL_LOCK.acquire(timeout=0.1)
        self.assertTrue(acquired)
        try:
            client = KitComClient("COM1", timeout_s=0.02, serial_factory=lambda *_args: FakeSerial({}))
            with self.assertRaises(KitComError):
                client.query("CCS?")
        finally:
            _KITCOM_SERIAL_LOCK.release()

    def test_status_snapshot_maps_default_queries(self) -> None:
        responses = {"RaspberryPiModeOK": ["Device:Right"]}
        responses.update(
            {
                "SoftwareVersion?": ["SoftwareVersion:V01.18.10"],
                "Reference?": ["Reference:058001"],
                "SerialNumber?": ["SerialNumber:000000"],
                "Error?": ["Error:0"],
                "State?": ["State:E CCI:12.84"],
                "KitCom?": ["KitCom:1"],
                "Initialized?": ["Initialized:0"],
                "FM?": ["FM:1"],
                "BT?": ["BT:1"],
                "ModbusAddr?": ["ModbusAddr:1"],
                "CC?": ["CC:14 CCI:13.22"],
                "CCS?": ["CCS:14 CCI:13.60"],
                "CCEl?": ["CCEl:16"],
            }
        )
        fake = FakeSerial(responses)

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        status = service.status()

        self.assertTrue(status["ok"])
        self.assertTrue(status["read_only"])
        self.assertEqual(status["values"]["software_version"], "V01.18.10")
        self.assertEqual(status["values"]["reference"], "058001")
        self.assertEqual(status["values"]["serial_number"], "000000")
        self.assertEqual(status["values"]["state"], "E")
        self.assertEqual(status["values"]["cc"], "14")
        self.assertEqual(status["values"]["ccs"], "14")
        self.assertEqual(status["values"]["cci"], "13.60")
        self.assertEqual(status["decoded"]["state"]["label"], "charging")
        self.assertEqual(status["decoded"]["fm"]["label"], "permanent")
        self.assertEqual(set(status["queries"]), set(DEFAULT_STATUS_QUERIES))

    def test_modbus_snapshot_includes_fm_bt_and_modbus_settings(self) -> None:
        fake = FakeSerial(
            {
                "RaspberryPiModeOK": ["Device:Right"],
                "SoftwareVersion?": ["SoftwareVersion:V01.18.10"],
                "Reference?": ["Reference:058001"],
                "SerialNumber?": ["SerialNumber:000000"],
                "Error?": ["Error:0"],
                "State?": ["State:S"],
                "Initialized?": ["Initialized:0"],
                "KitCom?": ["KitCom:1"],
                "FM?": ["FM:1"],
                "BT?": ["BT:1"],
                "ModbusAddr?": ["ModbusAddr:1"],
                "ModbusP?": ["ModbusP:1"],
                "ModbusB?": ["ModbusB:3"],
                "ModbusSB?": ["ModbusSB:0"],
                "ModbusEMA?": ["ModbusEMA:0"],
                "ModbusDLMA?": ["ModbusDLMA:0"],
            }
        )

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        snapshot = service.modbus_snapshot()

        self.assertTrue(snapshot["ok"])
        self.assertTrue(snapshot["read_only"])
        self.assertEqual(snapshot["values"]["fm"], "1")
        self.assertEqual(snapshot["values"]["bt"], "1")
        self.assertEqual(snapshot["values"]["modbus_addr"], "1")
        self.assertEqual(snapshot["values"]["modbus_sb"], "0")
        self.assertEqual(snapshot["values"]["modbus_ema"], "0")
        self.assertEqual(snapshot["values"]["modbus_dlma"], "0")
        self.assertEqual(snapshot["decoded"]["state"]["label"], "standby_or_stopped")
        self.assertEqual(snapshot["decoded"]["bt"]["label"], "enabled")

    def test_configure_modbus_dry_run_does_not_write_settings(self) -> None:
        fake = FakeSerial(
            {
                "RaspberryPiModeOK": ["Device:Right"],
                "FM?": ["FM:1"],
                "BT?": ["BT:1"],
                "ModbusAddr?": ["ModbusAddr:1"],
                "ModbusP?": ["ModbusP:1"],
                "ModbusB?": ["ModbusB:3"],
                "ModbusSB?": ["ModbusSB:0"],
            }
        )

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        result = service.configure_modbus(dry_run=True)

        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["planned_commands"], ["ModbusAddr:1", "ModbusP:1", "ModbusB:3", "ModbusSB:0"])
        self.assertNotIn("ModbusAddr:1", fake.writes)

    def test_live_write_requires_confirm(self) -> None:
        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: FakeSerial({}))

        result = service.enable_modbus(dry_run=False, confirm="")

        self.assertFalse(result["ok"])
        self.assertIn(KITCOM_MODBUS_WRITE_CONFIRM, result["last_error"])

    def test_enable_modbus_live_writes_fm5_with_snapshot(self) -> None:
        responses = {
            "RaspberryPiModeOK": ["Device:Right"],
            "FM?": ["FM:1"],
            "BT?": ["BT:1"],
            "FM:5": ["FM:5"],
        }
        fake = FakeSerial(responses)

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        result = service.enable_modbus(dry_run=False, confirm=KITCOM_MODBUS_WRITE_CONFIRM)

        self.assertTrue(result["ok"])
        self.assertIn("FM:5", fake.writes)
        self.assertEqual(result["writes"][0]["command"], "FM:5")
        self.assertIsNotNone(result["before"])
        self.assertIsNotNone(result["after"])

    def test_set_mode_modbus_plans_bt0_and_fm5(self) -> None:
        responses = {
            "RaspberryPiModeOK": ["Device:Right"],
            "FM?": ["FM:1"],
            "BT?": ["BT:1"],
            "BT:0": ["BT:0"],
            "FM:5": ["FM:5"],
        }
        fake = FakeSerial(responses)

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        dry = service.set_mode(mode="modbus", dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["planned_commands"], ["BT:0", "FM:5"])
        self.assertNotIn("BT:0", fake.writes)

        live = service.set_mode(mode="modbus", dry_run=False, confirm=KITCOM_MODE_WRITE_CONFIRM)
        self.assertTrue(live["ok"])
        self.assertIn("BT:0", fake.writes)
        self.assertIn("FM:5", fake.writes)

    def test_set_mode_hphc_and_planning_use_kitcom_fm_values(self) -> None:
        responses = {
            "RaspberryPiModeOK": ["Device:Right"],
            "FM?": ["FM:1"],
            "BT?": ["BT:1"],
            "FM:2": ["FM:2"],
            "FM:4": ["FM:4"],
        }
        fake = FakeSerial(responses)

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        hphc = service.set_mode(mode="HpHc", dry_run=False, confirm=KITCOM_MODE_WRITE_CONFIRM)
        planning = service.set_mode(mode="PlanningMode", dry_run=False, confirm=KITCOM_MODE_WRITE_CONFIRM)

        self.assertTrue(hphc["ok"])
        self.assertTrue(planning["ok"])
        self.assertIn("FM:2", fake.writes)
        self.assertIn("FM:4", fake.writes)

    def test_set_mode_live_requires_confirm(self) -> None:
        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: FakeSerial({}))

        result = service.set_mode(mode="permanent", dry_run=False, confirm="")

        self.assertFalse(result["ok"])
        self.assertIn(KITCOM_MODE_WRITE_CONFIRM, result["last_error"])

    def test_reset_dry_run_and_live_confirm(self) -> None:
        responses = {
            "RaspberryPiModeOK": ["Device:Right"],
            "FM?": ["FM:1"],
            "BT?": ["BT:1"],
            "Reset": ["ACK"],
        }
        fake = FakeSerial(responses)

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        dry = service.reset(dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertNotIn("Reset", fake.writes)

        denied = service.reset(dry_run=False, confirm="")
        self.assertFalse(denied["ok"])
        self.assertIn(KITCOM_RESET_CONFIRM, denied["last_error"])

        live = service.reset(dry_run=False, confirm=KITCOM_RESET_CONFIRM)
        self.assertTrue(live["ok"])
        self.assertIn("Reset", fake.writes)

    def test_rollback_modbus_can_optionally_restore_bt_flag(self) -> None:
        responses = {
            "RaspberryPiModeOK": ["Device:Right"],
            "FM?": ["FM:5"],
            "BT?": ["BT:0"],
            "FM:1": ["FM:1"],
            "BT:1": ["BT:1"],
        }
        fake = FakeSerial(responses)

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        result = service.rollback_modbus(bt_value=1, dry_run=False, confirm=KITCOM_MODBUS_ROLLBACK_CONFIRM)

        self.assertTrue(result["ok"])
        self.assertIn("FM:1", fake.writes)
        self.assertIn("BT:1", fake.writes)

    def test_current_snapshot_reads_current_family(self) -> None:
        fake = FakeSerial(
            {
                "RaspberryPiModeOK": ["Device:Right"],
                "State?": ["State:S"],
                "CC?": ["CC:32"],
                "CCS?": ["CCS:14"],
                "CCEl?": ["CCEl:16"],
            }
        )

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        snapshot = service.current_snapshot()

        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["values"]["state"], "S")
        self.assertEqual(snapshot["values"]["cc"], "32")
        self.assertEqual(snapshot["values"]["ccs"], "14")
        self.assertEqual(snapshot["values"]["ccel"], "16")

    def test_current_snapshot_merges_slow_diagnostics_with_ttl(self) -> None:
        slow_responses = {
            "RaspberryPiModeOK": ["Device:Right"],
            "State?": ["State:J"],
            "CC?": ["CC:12"],
            "CCS?": ["CCS:32"],
            "CCEl?": ["CCEl:20"],
            "FM?": ["FM:1"],
            "BT?": ["BT:0"],
            "Initialized?": ["Initialized:1"],
            "ModbusAddr?": ["ModbusAddr:1"],
            "ModbusEMA?": ["ModbusEMA:0"],
            "ModbusDLMA?": ["ModbusDLMA:0"],
            "Error?": ["Error:0"],
        }
        fast_only = {
            "RaspberryPiModeOK": ["Device:Right"],
            "State?": ["State:C"],
            "CC?": ["CC:14"],
            "CCS?": ["CCS:32"],
            "CCEl?": ["CCEl:20"],
        }
        first_fake = FakeSerial(slow_responses)
        second_fake = FakeSerial(fast_only)
        fakes = [first_fake, second_fake]
        service = KitComStatusService(
            "COM1", timeout_s=0.02, serial_factory=lambda *_args: fakes.pop(0)
        )

        first = service.current_snapshot()
        self.assertTrue(first["ok"])
        self.assertIn("FM?", first_fake.writes)
        self.assertEqual(first["values"]["fm"], "1")
        self.assertEqual(first["decoded"]["fm"]["label"], "permanent")
        self.assertEqual(first["decoded"]["bt"]["label"], "disabled")
        self.assertTrue(first["decoded"]["initialized"]["provisioning"])
        self.assertEqual(first["decoded"]["modbus"]["address"], 1)
        # ModbusEMA?/ModbusDLMA? confermati responsivi live: fanno parte dello
        # slow-poll e vengono decodificati come flag booleani.
        self.assertIn("ModbusEMA?", first_fake.writes)
        self.assertIn("ModbusDLMA?", first_fake.writes)
        self.assertEqual(first["values"]["modbus_ema"], "0")
        self.assertEqual(first["values"]["modbus_dlma"], "0")
        self.assertFalse(first["decoded"]["modbus"]["energy_meter_enabled"])
        self.assertFalse(first["decoded"]["modbus"]["dlm_enabled"])
        self.assertEqual(first["decoded"]["state"]["label"], "ev_connected_waiting")

        second = service.current_snapshot()
        self.assertTrue(second["ok"])
        # entro il TTL le query lente NON vanno sul filo
        self.assertNotIn("FM?", second_fake.writes)
        self.assertNotIn("ModbusEMA?", second_fake.writes)
        self.assertNotIn("ModbusDLMA?", second_fake.writes)
        # i flag Modbus restano fusi dalla cache lenta
        self.assertEqual(second["values"]["modbus_ema"], "0")
        # ma i valori diagnostici restano fusi dalla cache; i correnti sono freschi
        self.assertEqual(second["values"]["fm"], "1")
        self.assertEqual(second["values"]["cc"], "14")
        self.assertEqual(second["decoded"]["state"]["label"], "charging")

    def test_slow_refresh_does_not_expire_the_previous_current_during_the_next_poll(self):
        from evcharge_gateway import make_wallbox_reader
        from evcharge_smart import ControlConfig

        # Replay the 10 s control cadence across two 600 s diagnostic expiries.
        # Each serial question uses its full timeout plus a small overrun.
        fake = FakeSerial({"State?": ["State:E CCI:16.4"], "CC?": ["CC:17"],
                           "CCS?": ["CCS:32"], "CCEl?": ["CCEl:32"], "Error?": ["Error:0"]})
        service = KitComStatusService("COM1", timeout_s=0.8, serial_factory=lambda *_: fake)
        read = make_wallbox_reader(service, None)
        previous = None
        diagnostics = []
        clock = 0.0

        def timed_response(client, handle, timeout_s=None):
            nonlocal clock
            clock += (timeout_s or client.timeout_s) + 0.04
            return read_available_fake_lines(client, handle)

        with patch.object(KitComClient, "_read_lines", timed_response), patch.object(
            kitcom.time, "time", side_effect=lambda: clock
        ):
            for cycle in range(135):
                clock = 10000.0 + cycle * 10 + (0.35 if cycle % 3 == 0 else 0)
                fake.writes.clear()
                current = read(ControlConfig(), 220)
                if previous is not None:
                    self.assertTrue(previous.fresh_view(clock).charging, cycle)
                self.assertEqual(current.instant_current_a, 16.4)
                self.assertEqual(current.setpoint_a, 17)
                self.assertEqual(fake.writes[1:5], kitcom.KITCOM_CURRENT_SNAPSHOT_QUERIES)
                self.assertLessEqual(len(fake.writes[5:]), 1)
                diagnostics.extend(fake.writes[5:])
                previous = current
        # Unsupported optional fields do not monopolize the serial port.
        self.assertEqual(diagnostics, kitcom.KITCOM_SLOW_SNAPSHOT_QUERIES * 3)

    def test_interrupted_optional_poll_cannot_report_success_or_seed_cache(self):
        class LostLink(FakeSerial):
            def write(self, data):
                if data == b"Error?\r":
                    raise OSError("USB disconnected")
                return super().write(data)

        interrupted = LostLink({"State?": ["State:E CCI:16.4"], "CC?": ["CC:17"]})
        restored = FakeSerial({"State?": ["State:B"], "CC?": ["CC:12"], "Error?": ["Error:0"]})
        ports = iter([interrupted, restored])
        service = KitComStatusService("COM1", serial_factory=lambda *_: next(ports))
        with patch.object(KitComClient, "_read_lines", read_available_fake_lines):
            failed = service.current_snapshot()
            self.assertFalse(failed["ok"])
            self.assertFalse(failed["read_ok"])
            self.assertIn("USB disconnected", failed["last_error"])
            self.assertTrue(interrupted.closed)
            self.assertEqual(service.current_snapshot()["values"], {"state": "B", "cc": "12", "error": "0"})

    def test_mode_change_and_reset_clear_only_cached_diagnostics(self):
        for operation in ("mode", "reset"):
            with self.subTest(operation=operation), patch.object(
                KitComClient, "_read_lines", read_available_fake_lines
            ):
                fake = FakeSerial({"State?": ["State:E CCI:16.4"], "CC?": ["CC:17"],
                                   "CCS?": ["CCS:32"], "CCEl?": ["CCEl:32"], "FM?": ["FM:5"],
                                   "Error?": ["Error:1"], "FM:1": ["FM:1"], "Reset": ["Reset:1"]})
                service = KitComStatusService("COM1", serial_factory=lambda *_: fake)
                self.assertEqual(service.current_snapshot()["values"]["error"], "1")
                self.assertEqual(service.current_snapshot()["values"]["fm"], "5")
                if operation == "mode":
                    result = service.set_mode(mode="permanent", dry_run=False, confirm=KITCOM_MODE_WRITE_CONFIRM)
                else:
                    result = service.reset(dry_run=False, confirm=KITCOM_RESET_CONFIRM)
                self.assertTrue(result["ok"])
                fake.responses = {"State?": ["State:B"], "CC?": ["CC:12"], "Error?": ["Error:0"]}
                observed = service.current_snapshot()
                self.assertEqual(observed["values"], {"state": "B", "cc": "12", "error": "0"})
                self.assertIn("Error?", observed["queries"])

    def test_late_frames_do_not_override_or_replace_dedicated_current_and_state(self):
        for state, current, expected in (
            (["State:E CCI:13.6"], ["CC:14"], True),
            (["State:E"], [], False),
            ([], ["CC:14"], False),
            (["State:E"], ["CC:14 CC:16"], False),
            (["State:E"], ["CC:14.5"], False),
            (["State:E State:A"], ["CC:14"], False),
        ):
            with self.subTest(state=state, current=current):
                fake = FakeSerial({"State?": state, "CC?": current,
                                   "CCS?": ["CCS:32 CC:20 State:B"],
                                   "Error?": ["Error:0 CC:32 State:A CCI:0"]})
                service = KitComStatusService("COM1", serial_factory=lambda *_: fake)
                with patch.object(KitComClient, "_read_lines", read_available_fake_lines):
                    observed = service.current_snapshot()
                self.assertEqual(observed["ok"], expected)
                if expected:
                    self.assertEqual(observed["values"]["state"], "E")
                    self.assertEqual(observed["values"]["cc"], "14")
                    self.assertEqual(observed["values"]["cci"], "13.6")
                else:
                    self.assertNotIn("cci", observed["values"])

    def test_poll_time_and_diagnostic_expiry_are_checked_after_port_acquisition(self):
        fake = FakeSerial({"State?": ["State:E"], "CC?": ["CC:12"], "FM?": ["FM:5"]})
        with patch("time.time", return_value=1000) as clock:
            def acquire(*args):
                clock.return_value += 20
                return fake

            service = KitComStatusService("fake://slow-port", serial_factory=acquire)
            service._diagnostics = {"FM?": (410, "1"), "Error?": (900, "0")}
            with patch.object(KitComClient, "_read_lines", read_available_fake_lines):
                observed = service.current_snapshot()
        self.assertTrue(observed["ok"])
        self.assertEqual(observed["ts"], 1020)
        self.assertIn("FM?", fake.writes)
        self.assertEqual(observed["values"]["fm"], "5")

    def test_current_snapshot_accounts_for_elapsed_serial_io_and_clock_rollback(self):
        for elapsed, valid in ((2, True), (15, True), (15.1, False), (-1, False)):
            with self.subTest(elapsed=elapsed), patch("time.time", return_value=1000) as clock:
                fake = FakeSerial({"State?": ["State:E CCI:12"], "CC?": ["CC:14"]})
                service = KitComStatusService("fake://slow-query", serial_factory=lambda *_: fake)

                def delayed_read(client, handle, timeout_s=None):
                    if fake.writes[-1] == "CC?":
                        clock.return_value += elapsed
                    return read_available_fake_lines(client, handle, timeout_s)

                with patch.object(KitComClient, "_read_lines", delayed_read):
                    result = service.current_snapshot()
                self.assertEqual(result["ok"], valid)
                self.assertEqual(result["read_ok"], valid)
                if elapsed >= 0:
                    self.assertAlmostEqual(result["freshness_s"], elapsed)
                else:
                    self.assertIsNone(result["freshness_s"])
                if valid:
                    self.assertEqual(result["last_successful_read_ts"], 1000)
                else:
                    self.assertIsNone(result["last_successful_read_ts"])
                    self.assertEqual(result["values"], {})

    def test_partial_diagnostic_refresh_does_not_extend_missing_fields(self):
        fake = FakeSerial({"State?": ["State:E"], "CC?": ["CC:12"], "FM?": ["FM:1"], "Error?": ["Error:2"]})
        service = KitComStatusService("COM1", serial_factory=lambda *_: fake)
        with patch.object(KitComClient, "_read_lines", read_available_fake_lines), patch.object(
            kitcom.time, "time", return_value=1000
        ) as clock:
            self.assertEqual(service.current_snapshot()["values"]["error"], "2")
            clock.return_value = 1010
            second = service.current_snapshot()
            self.assertEqual(second["values"]["fm"], "1")
            self.assertEqual(second["diagnostics_ts"], 1000)
            fake.responses.pop("Error?")
            fake.responses["FM?"] = ["FM:5"]
            clock.return_value = 1600
            observed = service.current_snapshot()
            self.assertIn("Error?", observed["queries"])
            self.assertNotIn("error", observed["values"])
            self.assertEqual(observed["values"]["fm"], "1")
            self.assertEqual(observed["diagnostics_ts"], 1010)
            clock.return_value = 1610
            refreshed = service.current_snapshot()
            self.assertEqual(refreshed["diagnostics_ts"], 1610)
            self.assertEqual(refreshed["values"]["fm"], "5")
            self.assertNotIn("error", refreshed["values"])

    def test_current_snapshot_requires_fresh_state_and_current(self) -> None:
        for responses in ({"CC?": ["CC:24"]}, {"State?": ["State:B"]},
                          {"State?": ["State:X"], "CC?": ["CC:24"]},
                          {"State?": ["State:B"], "CC?": ["CC:invalid"]}):
            with self.subTest(responses=responses):
                healthy = FakeSerial({"State?": ["State:E"], "CC?": ["CC:24"]})
                partial = FakeSerial(responses)
                fakes = iter([healthy, partial])
                service = KitComStatusService("COM1", timeout_s=0.01, serial_factory=lambda *_: next(fakes))
                self.assertTrue(service.current_snapshot()["ok"])
                result = service.current_snapshot()
                self.assertFalse(result["ok"])
                self.assertFalse(result["read_ok"])
                self.assertIn("fresh State and CC", result["last_error"])

    def test_decode_state_j_is_labeled(self) -> None:
        decoded = decode_kitcom_values({"state": "J"})
        # Classe confermata dalle evidenze statiche (CurrentManagement.java
        # chargePointWaiting/waitingOnT2S): EV connesso lato Type-2, in attesa,
        # non in erogazione. La stringa "ev_connected_waiting" resta la nostra
        # label UI conservativa (heuristic=True).
        self.assertEqual(decoded["state"]["label"], "ev_connected_waiting")
        self.assertTrue(decoded["state"]["heuristic"])
        self.assertIs(kitcom_ev_connected("J"), True)

    def test_initialized_operational_vs_provisioning(self) -> None:
        operational = decode_kitcom_values({"initialized": "0"})["initialized"]
        self.assertTrue(operational["operational"])
        self.assertFalse(operational["provisioning"])
        self.assertEqual(operational["label"], "operational")

        provisioning = decode_kitcom_values({"initialized": "1"})["initialized"]
        self.assertFalse(provisioning["operational"])
        self.assertTrue(provisioning["provisioning"])
        self.assertEqual(provisioning["label"], "provisioning")

        unknown = decode_kitcom_values({})["initialized"]
        self.assertIsNone(unknown["operational"])
        self.assertIsNone(unknown["provisioning"])
        self.assertIsNone(unknown["label"])

    def test_current_family_decode_and_effective_cap(self) -> None:
        decoded = decode_kitcom_values(
            {"cc": "32", "ccs": "20", "ccel": "16", "ccca": "32", "cci": "15.60"}
        )["current"]
        self.assertEqual(decoded["requested_a"], 32)
        self.assertEqual(decoded["station_max_a"], 20)
        self.assertEqual(decoded["eliot_max_a"], 16)
        self.assertEqual(decoded["cable_max_a"], 32)
        self.assertEqual(decoded["measured_a"], 15.60)
        # corrente effettiva = minimo coerente dei cap presenti (qui CCEl=16)
        self.assertEqual(decoded["effective_cap_a"], 16)

    def test_effective_cap_ignores_missing_caps_and_measured(self) -> None:
        decoded = decode_kitcom_values({"cc": "8", "cci": "7.80"})["current"]
        # solo CC presente -> effective cap = CC; CCI (misura) non e' un cap
        self.assertEqual(decoded["effective_cap_a"], 8)
        self.assertEqual(decoded["measured_a"], 7.80)
        self.assertIsNone(decoded["station_max_a"])

        empty = decode_kitcom_values({})["current"]
        self.assertIsNone(empty["effective_cap_a"])
        self.assertIsNone(empty["measured_a"])

    def test_modbus_ema_dlma_decode_readonly(self) -> None:
        decoded = decode_kitcom_values({"modbus_ema": "1", "modbus_dlma": "0"})["modbus"]
        self.assertTrue(decoded["energy_meter_enabled"])
        self.assertFalse(decoded["dlm_enabled"])

    def test_kitcom_ev_connected_families(self) -> None:
        for state in ("A", "S", "a", " s "):
            self.assertIs(kitcom_ev_connected(state), False, state)
        for state in ("B", "C", "D", "E", "F", "G", "H", "I", "J", "j"):
            self.assertIs(kitcom_ev_connected(state), True, state)
        for state in ("X", "Z", "", None, "?"):
            self.assertIsNone(kitcom_ev_connected(state), state)
        # regressione mirata: J ora e' connesso (prima cadeva in None)
        self.assertIs(kitcom_ev_connected("J"), True)

    def test_current_set_dry_run_does_not_write(self) -> None:
        fake = FakeSerial(
            {
                "RaspberryPiModeOK": ["Device:Right"],
                "State?": ["State:S"],
                "CC?": ["CC:32"],
                "CCS?": ["CCS:14"],
                "CCEl?": ["CCEl:16"],
            }
        )

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        result = service.set_current(amps=14, command="CC", dry_run=True)

        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["planned_command"], "CC:14")
        self.assertNotIn("CC:14", fake.writes)

    def test_current_set_live_requires_confirm(self) -> None:
        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: FakeSerial({}))

        result = service.set_current(amps=14, command="CCS", dry_run=False, confirm="")

        self.assertFalse(result["ok"])
        self.assertIn(KITCOM_CURRENT_WRITE_CONFIRM, result["last_error"])

    def test_current_set_live_writes_with_snapshot(self) -> None:
        fake = FakeSerial(
            {
                "RaspberryPiModeOK": ["Device:Right"],
                "State?": ["State:S"],
                "CC?": ["CC:32"],
                "CCS?": ["CCS:14"],
                "CCEl?": ["CCEl:16"],
                "CCEl:20": ["CCEl:20"],
            }
        )

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        result = service.set_current(amps=20, command="CCEl", dry_run=False, confirm=KITCOM_CURRENT_WRITE_CONFIRM)

        self.assertTrue(result["ok"])
        self.assertIn("CCEl:20", fake.writes)
        self.assertIsNotNone(result["before"])
        self.assertIsNotNone(result["after"])

    def test_current_prepare_start_writes_current_only(self) -> None:
        fake = FakeSerial(
            {
                "RaspberryPiModeOK": ["Device:Right"],
                "State?": ["State:B"],
                "CC?": ["CC:32"],
                "CCS?": ["CCS:20"],
                "CCEl?": ["CCEl:20"],
                "CC:08": ["CC:08"],
            }
        )

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        result = service.set_current_and_prepare_start(
            amps=8,
            command="CC",
            dry_run=False,
            confirm=KITCOM_CURRENT_WRITE_CONFIRM,
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["planned_commands"], ["CC:08"])
        self.assertEqual(fake.writes, ["RaspberryPiModeOK", "State?", "CC?", "CCS?", "CCEl?", "CC:08", "State?", "CC?", "CCS?", "CCEl?"])
        self.assertIsNotNone(result["before"])
        self.assertIsNotNone(result["after"])

    def test_charge_authorization_live_uses_native_cauok(self) -> None:
        # Autorizzazione fedele al firmware nativo (ComPortUSB case 1602):
        # CAUOK autorizza/avvia, CAUNOK ferma. NON gated dal FM -> valido in FM:5.
        # (RFIDA e' OCPP-only -> RFIDAF:3; RFIDENOK/RFIDUMNOK sono del lettore NFC.)
        fake = FakeSerial(
            {
                "RaspberryPiModeOK": ["Device:Right"],
                "SoftwareVersion?": ["SoftwareVersion:V01.18.10"],
                "Reference?": ["Reference:058001"],
                "SerialNumber?": ["SerialNumber:000000"],
                "Error?": ["Error:0"],
                "State?": ["State:B"],
                "KitCom?": ["KitCom:1"],
                "Initialized?": ["Initialized:0"],
                "FM?": ["FM:5"],
                "BT?": ["BT:0"],
                "ModbusAddr?": ["ModbusAddr:1"],
                "CC?": ["CC:08"],
                "CCS?": ["CCS:20"],
                "CCEl?": ["CCEl:20"],
                "CAUOK": ["CAU:1"],
                "CAUNOK": ["CAU:0"],
            }
        )

        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        result = service.set_charge_authorization(
            authorized=True,
            dry_run=False,
            confirm=KITCOM_AUTH_WRITE_CONFIRM,
        )
        self.assertTrue(result["ok"])
        self.assertIn("CAUOK", fake.writes)
        self.assertNotIn("RFIDA:1", fake.writes)
        self.assertNotIn("RFIDENOK", fake.writes)
        self.assertEqual(result["planned_commands"], ["CAUOK"])

        deauth = service.set_charge_authorization(
            authorized=False,
            dry_run=False,
            confirm=KITCOM_AUTH_WRITE_CONFIRM,
        )
        self.assertTrue(deauth["ok"])
        self.assertEqual(deauth["planned_commands"], ["CAUNOK"])

    def test_fm5_state_b_start_cauok_stop_caunok(self) -> None:
        # Scenario validato live 2026-07-10 su wallbox 058001/000000 in FM:5:
        # EV a State:B (collegata, in attesa) -> start manda CAUOK e la scheda
        # risponde CAU:1 (autorizzato) -> B->C->E; stop manda CAUNOK -> E->B.
        # E' il percorso di controllo previsto da Legrand (ComPortUSB case 1602),
        # non gated dal FunctionningMode (a differenza di BTOK/BTNOK in FM:5/6).
        base_snapshot = {
            "RaspberryPiModeOK": ["Device:Right"],
            "State?": ["State:B"],
            "FM?": ["FM:5"],
            "CC?": ["CC:12"],
            "CCS?": ["CCS:32"],
            "CCEl?": ["CCEl:20"],
        }
        start_fake = FakeSerial({**base_snapshot, "CAUOK": ["CAU:1", "State:C"]})
        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: start_fake)
        start = service.set_charge_authorization(
            authorized=True, dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM
        )
        self.assertTrue(start["ok"])
        self.assertEqual(start["planned_commands"], ["CAUOK"])
        self.assertIn("CAUOK", start_fake.writes)
        self.assertEqual(start_fake.writes[start_fake.writes.index("CAUOK")+1:], ["State?", "CC?"])
        self.assertFalse(start["authorization_uncertain"])
        # la scheda conferma l'autorizzazione con CAU:1
        self.assertIn("CAU:1", start["writes"][0]["raw"])

        stop_fake = FakeSerial({**base_snapshot, "CAUNOK": ["CAU:0"]})
        service_stop = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: stop_fake)
        stop = service_stop.set_charge_authorization(
            authorized=False, dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM
        )
        self.assertTrue(stop["ok"])
        self.assertEqual(stop["planned_commands"], ["CAUNOK"])
        self.assertIn("CAUNOK", stop_fake.writes)

    def test_stop_precedes_diagnostics_and_reads_only_state_after_ack(self) -> None:
        fake = FakeSerial({
            "RaspberryPiModeOK": ["Device:Right"],
            "CAUNOK": ["CAU:0"],
            "State?": ["State:B"],
        })
        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)

        result = service.set_charge_authorization(
            authorized=False, dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM,
        )

        self.assertTrue(result["ok"])
        self.assertEqual(fake.writes, ["RaspberryPiModeOK", "CAUNOK", "State?"])
        self.assertIsNone(result["before"])
        self.assertEqual(result["after"]["values"]["state"], "B")
        self.assertEqual(result["writes"][0]["values"]["c_a_u"], "0")
        self.assertTrue(fake.closed)
        self.assertFalse(_KITCOM_SERIAL_LOCK.locked())

    def test_stop_requires_explicit_deauthorization_ack(self) -> None:
        for response in ([], ["NAK"], ["CAUNOK"], ["CAU:1"], ["State:B"]):
            with self.subTest(response=response):
                fake = FakeSerial({"RaspberryPiModeOK": ["Device:Right"], "CAUNOK": response})
                service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)

                result = service.set_charge_authorization(
                    authorized=False, dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM,
                )

                self.assertFalse(result["ok"])
                self.assertFalse(result["writes"][0]["ok"])
                self.assertIn("expected CAU:0", result["last_error"])
                self.assertEqual(fake.writes, ["RaspberryPiModeOK", "CAUNOK"])
                self.assertIsNone(result["after"])
                self.assertTrue(fake.closed)
                self.assertFalse(_KITCOM_SERIAL_LOCK.locked())

    def test_stop_does_not_bypass_busy_serial_lock(self) -> None:
        fake = FakeSerial({"CAUNOK": ["CAU:0"]})
        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        self.assertTrue(_KITCOM_SERIAL_LOCK.acquire(timeout=0.1))
        try:
            result = service.set_charge_authorization(
                authorized=False, dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM,
            )
            self.assertFalse(result["ok"])
            self.assertIn("serial busy", result["last_error"])
            self.assertEqual(fake.writes, [])
            self.assertTrue(_KITCOM_SERIAL_LOCK.locked())
        finally:
            _KITCOM_SERIAL_LOCK.release()

    def test_stop_releases_serial_lock_after_write_error(self) -> None:
        class BrokenStopSerial(FakeSerial):
            def write(self, data: bytes) -> int:
                if data == b"CAUNOK\r":
                    raise OSError("serial write failed")
                return super().write(data)

        fake = BrokenStopSerial({"RaspberryPiModeOK": ["Device:Right"]})
        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: fake)
        result = service.set_charge_authorization(
            authorized=False, dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM,
        )

        self.assertFalse(result["ok"])
        self.assertIn("serial write failed", result["last_error"])
        self.assertTrue(fake.closed)
        self.assertFalse(_KITCOM_SERIAL_LOCK.locked())
        self.assertFalse(kitcom._KITCOM_STOP_PENDING.is_set())

    def test_stop_interrupts_slow_diagnostics_between_frames(self) -> None:
        query_reading = threading.Event()
        release_read = threading.Event()
        results = {}

        class PausedDiagnostic(FakeSerial):
            pause_next_read = False

            def write(self, data: bytes) -> int:
                result = super().write(data)
                if data == b"State?\r":
                    self.pause_next_read = True
                return result

            def read(self, size: int = 1) -> bytes:
                if self.pause_next_read:
                    self.pause_next_read = False
                    query_reading.set()
                    if not release_read.wait(3):
                        raise TimeoutError("test diagnostic release missing")
                return super().read(size)

        diagnostic = PausedDiagnostic({"State?": ["State:E"], "CC?": ["CC:24"]})
        stopping = FakeSerial({"CAUNOK": ["CAU:0"], "State?": ["State:B"]})
        normal = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_: diagnostic)
        stop = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_: stopping)
        reader = threading.Thread(target=lambda: results.update(read=normal.current_snapshot()))
        stopper = threading.Thread(target=lambda: results.update(stop=stop.set_charge_authorization(
            authorized=False, dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM)))
        reader.start()
        try:
            self.assertTrue(query_reading.wait(2))
            stopper.start()
            self.assertTrue(kitcom._KITCOM_STOP_PENDING.wait(2))
            self.assertEqual(stopping.writes, [])
            with self.assertRaisesRegex(KitComError, "pending stop"):
                KitComClient("COM1", serial_factory=lambda *_: FakeSerial({}))._open()
        finally:
            release_read.set()
            reader.join(3)
            if stopper.ident is not None:
                stopper.join(3)
        self.assertFalse(reader.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertFalse(results["read"]["ok"])
        self.assertIn("pending stop", results["read"]["last_error"])
        self.assertEqual(diagnostic.writes, ["RaspberryPiModeOK", "State?"])
        self.assertTrue(diagnostic.closed)
        self.assertTrue(results["stop"]["ok"])
        self.assertEqual(stopping.writes, ["RaspberryPiModeOK", "CAUNOK", "State?"])
        self.assertFalse(kitcom._KITCOM_STOP_PENDING.is_set())
        self.assertFalse(_KITCOM_SERIAL_LOCK.locked())

    def test_waiting_normal_open_rechecks_stop_after_lock_acquisition(self) -> None:
        factory_calls = []
        client = KitComClient("COM1", serial_factory=lambda *_: factory_calls.append(True))

        class StopArrivesDuringAcquire:
            def acquire(self, **kwargs):
                acquired = _KITCOM_SERIAL_LOCK.acquire(**kwargs)
                kitcom._register_stop_request()
                return acquired

            def release(self):
                _KITCOM_SERIAL_LOCK.release()

        try:
            with patch.object(kitcom, "_KITCOM_SERIAL_LOCK", StopArrivesDuringAcquire()):
                with self.assertRaisesRegex(KitComError, "pending stop"):
                    client._open()
            self.assertEqual(factory_calls, [])
            self.assertFalse(_KITCOM_SERIAL_LOCK.locked())
        finally:
            kitcom._release_stop_request()

    def test_two_stop_requests_preserve_pending_until_factory_failure_cleanup(self) -> None:
        first = KitComClient("COM1", serial_factory=lambda *_: FakeSerial({}))._open(priority_stop=True)
        second_registered = threading.Event()
        factory_pending = []
        errors = []
        original_register = kitcom._register_stop_request

        def register_second():
            original_register()
            second_registered.set()

        def failing_factory(*_):
            factory_pending.append(kitcom._KITCOM_STOP_PENDING.is_set())
            raise OSError("serial unavailable")

        def second_stop():
            try:
                KitComClient("COM1", serial_factory=failing_factory)._open(priority_stop=True)
            except Exception as exc:
                errors.append(str(exc))

        with patch.object(kitcom, "_register_stop_request", register_second):
            second = threading.Thread(target=second_stop)
            second.start()
            try:
                self.assertTrue(second_registered.wait(2))
                self.assertTrue(kitcom._KITCOM_STOP_PENDING.is_set())
            finally:
                first.close()
                second.join(3)
        self.assertEqual(errors, ["serial unavailable"])
        self.assertEqual(factory_pending, [True])
        self.assertFalse(kitcom._KITCOM_STOP_PENDING.is_set())
        self.assertFalse(_KITCOM_SERIAL_LOCK.locked())

    def test_current_admission_runs_after_snapshot_and_blocks_wire_write(self) -> None:
        for method_name in ("set_current", "set_current_and_prepare_start"):
            with self.subTest(method=method_name):
                fake = FakeSerial({"State?": ["State:B"], "CC?": ["CC:08"]})
                calls = []

                def admission(amps, command, before):
                    calls.append((amps, command, before["values"], list(fake.writes)))
                    return {"error": "sensor_stale_before_write"}

                service = KitComStatusService("COM1", timeout_s=0.01,
                    serial_factory=lambda *_: fake, current_admission=admission)
                result = getattr(service, method_name)(amps=24, command="CC",
                    dry_run=False, confirm=KITCOM_CURRENT_WRITE_CONFIRM)
                self.assertFalse(result["ok"])
                self.assertEqual(result["last_error"], "sensor_stale_before_write")
                self.assertEqual(calls[0][:3], (24, "CC", {"state": "B", "cc": "08"}))
                self.assertEqual(calls[0][3][-1], "CCEl?")
                self.assertNotIn("CC:24", fake.writes)
                self.assertTrue(fake.closed)

    def test_start_pre_write_rejection_does_not_block_stop(self) -> None:
        for authorized in (True, False):
            with self.subTest(authorized=authorized):
                fake = FakeSerial({"CAUNOK": ["CAU:0"], "State?": ["State:B"]})
                calls = []

                def admission():
                    calls.append(True)
                    return {"error": "actuation_cancelled"}

                service = KitComStatusService("COM1", timeout_s=0.01, serial_factory=lambda *_: fake)
                result = service.set_charge_authorization(authorized=authorized,
                    dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM, pre_write=admission)
                self.assertEqual(result["ok"], not authorized)
                self.assertEqual(bool(calls), authorized)
                self.assertNotIn("CAUOK", fake.writes)
                self.assertFalse(kitcom._KITCOM_STOP_PENDING.is_set())

    def test_authorization_admission_sees_final_snapshot_and_only_gates_start(self) -> None:
        for authorized in (True, False):
            with self.subTest(authorized=authorized):
                fake = FakeSerial({"CAUNOK": ["CAU:0"], "State?": ["State:B"]})
                calls = []

                def admission(before):
                    calls.append((before["values"], list(fake.writes)))
                    return {"reason": "sensor_expired_during_snapshot"}

                service = KitComStatusService("COM1", timeout_s=0.01,
                    serial_factory=lambda *_: fake, authorization_admission=admission)
                result = service.set_charge_authorization(authorized=authorized,
                    dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM)
                self.assertEqual(result["ok"], not authorized)
                if authorized:
                    self.assertEqual(calls[0][0]["state"], "B")
                    self.assertTrue(calls[0][1][-1].endswith("?"))
                    self.assertEqual(result["last_error"], "sensor_expired_during_snapshot")
                else:
                    self.assertEqual(calls, [])
                self.assertNotIn("CAUOK", fake.writes)

    def test_service_rejects_write_like_query(self) -> None:
        service = KitComStatusService("COM1", timeout_s=0.02, serial_factory=lambda *_args: FakeSerial({}))
        result = service.query("CCS:14")

        self.assertFalse(result["ok"])
        self.assertIn("read-only", result["last_error"])

    def test_service_serializes_parallel_usb_access(self) -> None:
        state = {"active": 0, "max_active": 0}
        state_lock = threading.Lock()

        class CountingSerial(SlowSerial):
            def __init__(self) -> None:
                super().__init__({"RaspberryPiModeOK": ["Device:Right"], "SoftwareVersion?": ["SoftwareVersion:V01.18.10"]})
                with state_lock:
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"], state["active"])

            def close(self) -> None:
                if not self.closed:
                    with state_lock:
                        state["active"] -= 1
                super().close()

        service = KitComStatusService("COM1", timeout_s=0.03, serial_factory=lambda *_args: CountingSerial())

        threads = [threading.Thread(target=lambda: service.status(queries=["SoftwareVersion?"])) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(state["max_active"], 1)


class CurrentFramingTests(unittest.TestCase):
    """Run the real byte reader. Each write releases just one window of bytes."""

    def run_change(self, reply, *, following=b"CCS:32\r", retry=b"", ack=b"CC:20\r",
                   handshake=b"", state=b"State:E\r\n", stop_before_retry=False):
        replies = iter([b"CC:22\r", reply, retry])

        class Wire(FakeSerial):
            def write(self, data):
                command = data.decode().strip()
                self.writes.append(command)
                if command == "CC?":
                    block = next(replies)
                elif command == "CCS?" and "CC:20" in self.writes:
                    block = following
                else:
                    block = {"State?": state, "CCS?": b"CCS:32\r", "CCEl?": b"CCEl:32\n",
                             kitcom.KITCOM_HANDSHAKE: handshake, "CC:20": ack}.get(command, b"")
                if stop_before_retry and command == "CCEl?" and "CC:20" in self.writes:
                    kitcom._KITCOM_STOP_PENDING.set()
                self.buffer.extend(block)
                return len(data)

        wire = Wire({})
        # Consume bytes immediately, expire the window on the first empty read.
        with patch.object(kitcom, "time") as clock, patch.object(kitcom, "_KITCOM_STOP_PENDING", threading.Event()):
            clock.time.return_value = 1000
            clock.monotonic.return_value = 0

            def elapse(_):
                clock.monotonic.return_value += 5

            clock.sleep.side_effect = elapse
            service = KitComStatusService("fake://fragment", serial_factory=lambda *_: wire)
            result = service.set_current(amps=20, command="CC", dry_run=False, confirm=KITCOM_CURRENT_WRITE_CONFIRM)
        self.assertTrue(wire.closed)
        self.assertEqual([cmd for cmd in wire.writes if ":" in cmd], ["CC:20"])
        return result, wire.writes

    def test_fragmented_telemetry_at_20a_does_not_invalidate_dedicated_reply(self):
        result, sent = self.run_change(b"CC:20\rC", following=b"CI:19.75\r\nCCS:32\r")
        self.assertTrue(result["ok"], result.get("last_error"))
        self.assertEqual(sent.count("CC?"), 2)  # pre-write plus one verification
        after = result["after"]
        self.assertEqual(after["queries"]["CC?"]["raw"], ["CC:20"])
        self.assertEqual(after["values"]["cci"], "19.75")
        self.assertEqual(after["values"]["cc"], "20")
        self.assertEqual(after["values"]["ccs"], "32")
        self.assertNotIn("c_i", after["values"])

    def test_only_a_second_dedicated_query_can_confirm_missing_or_split_cc(self):
        for reply, following in ((b"", b"CCS:32\r"), (b"CCI:19.6\r", b"CC:20\rCCS:32\r"),
                                 (b"CC:2", b"0\rCCS:32\r")):
            with self.subTest(reply=reply):
                result, sent = self.run_change(reply, following=following, retry=b"CC:20\rCCI:19.45\r")
                self.assertTrue(result["ok"], result.get("last_error"))
                self.assertEqual(sent.count("CC?"), 3)
                self.assertEqual(sent[-1], "CC?")
                self.assertIn("readback_first", result)
                self.assertEqual(result["after"]["queries"]["CC?"]["raw"], ["CC:20", "CCI:19.45"])
                self.assertEqual(result["after"]["values"]["cc"], "20")
                self.assertEqual(result["after"]["decoded"]["current"]["requested_a"], 20)
                self.assertEqual(result["after"]["decoded"]["current"]["measured_a"], 19.45)

    def test_two_missing_readbacks_are_pending_but_not_success(self):
        result, sent = self.run_change(b"", retry=b"CCI:19.75\r")
        self.assertFalse(result["ok"])
        self.assertTrue(result["readback_pending"])
        self.assertIsInstance(result["actuation_generation"], int)
        self.assertEqual(sent.count("CC?"), 3)
        self.assertNotIn("cc", result["after"]["values"])

    def test_partial_measurement_before_snapshot_is_not_credited(self):
        result, _ = self.run_change(b"CC:20\r", handshake=b"CCI:22.", state=b"0\rState:E\r")
        self.assertNotIn("cci", result["before"]["values"])
        self.assertEqual(result["before"]["queries"]["State?"]["carried"], "CCI:22.0")

    def test_stop_preempts_second_query(self):
        result, sent = self.run_change(b"", retry=b"CC:20\r", stop_before_retry=True)
        self.assertFalse(result["ok"])
        self.assertIn("pending stop", result["last_error"])
        self.assertFalse(result.get("readback_pending"))
        self.assertEqual(sent.count("CC?"), 2)

    def test_no_retry_or_reconciliation_for_refusal_conflict_or_invalid_ack(self):
        for reply, following, ack in (
            (b"NAK\r", b"CCS:32\r", b"CC:20\r"),
            (b"CC:20\rNA", b"CK\rCCS:32\r", b"CC:20\r"),
            (b"CC:20\rCC:1", b"6\rCCS:32\r", b"CC:20\r"),
            (b"CC:21\r", b"CCS:32\r", b"CC:20\r"),
            (b"CC:20\rError:2\r", b"CCS:32\r", b"CC:20\r"),
            (b"CC:20 State:Z\r", b"CCS:32\r", b"CC:20\r"),
            (b"", b"CCS:32\r", b"NAK\r"),
            (b"CC:20\r", b"CCS:32\r", b"CC:20"),
        ):
            with self.subTest(reply=reply, following=following, ack=ack):
                result, sent = self.run_change(reply, following=following, ack=ack, retry=b"CC:20\r")
                self.assertFalse(result["ok"])
                self.assertFalse(result.get("readback_pending"))
                self.assertEqual(sent.count("CC?"), 2)

    def test_failed_retry_keeps_first_readback_and_cannot_override_rejection(self):
        for retry in (b"CC:21\r", b"CC:20\rNACK\r", b"CC:20\rCC:16\r", b"CC:20\rNA"):
            with self.subTest(retry=retry):
                result, sent = self.run_change(b"CCI:19.50\r", retry=retry)
                self.assertFalse(result["ok"])
                self.assertFalse(result.get("readback_pending"))
                self.assertEqual(result["readback_first"]["raw"], ["CCI:19.50"])
                self.assertEqual(sent.count("CC?"), 3)


class ChargeAcknowledgementTests(unittest.TestCase):
    def setUp(self) -> None:
        reader = patch.object(KitComClient, "_read_lines", read_available_fake_lines)
        reader.start()
        self.addCleanup(reader.stop)

    def test_start_and_stop_reject_unrelated_refused_or_conflicting_replies(self):
        for authorize, command, expected, opposite in (
            (True, "CAUOK", "CAU:1", "CAU:0"), (False, "CAUNOK", "CAU:0", "CAU:1")
        ):
            for reply in ([], [command], ["NAK"], ["State:C"], [opposite], ["X" + expected],
                          [expected + "0"], ["NAK", expected], [expected, "Error:2"],
                          [expected, opposite], [opposite, expected], [opposite + " " + expected]):
                with self.subTest(command=command, reply=reply):
                    fake = FakeSerial({command: reply, "State?": ["State:B"]})
                    service = KitComStatusService("COM1", serial_factory=lambda *_: fake)
                    result = service.set_charge_authorization(
                        authorized=authorize, dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM)
                    self.assertFalse(result["ok"])
                    self.assertFalse(result["writes"][0]["ok"])
                    self.assertIn("expected " + expected, result["last_error"])
                    self.assertEqual(fake.writes.count(command), 1)
                    if not authorize:
                        self.assertEqual(fake.writes, ["RaspberryPiModeOK", "CAUNOK"])

    def test_live_current_requires_matching_field_and_value_even_if_poll_matches(self):
        for field in ("CC", "CCS", "CCEl"):
            ack = field + ":08"
            for reply in ([], ["NAK"], ["CCI:8"], ["State:E"], ["X" + ack],
                          [field + ":8.0"], [field + ":16"], ["NACK", ack],
                          [field + ":16", ack], [ack + " " + field + ":16"]):
                with self.subTest(field=field, reply=reply):
                    fake = FakeSerial({"State?": ["State:E"], field + "?": [ack], ack: reply})
                    service = KitComStatusService("COM1", serial_factory=lambda *_: fake)
                    result = service.set_current(amps=8, command=field, dry_run=False,
                                                 confirm=KITCOM_CURRENT_WRITE_CONFIRM)
                    self.assertFalse(result["ok"])
                    self.assertFalse(result["writes"][0]["ok"])
                    self.assertIn("expected " + ack, result["last_error"])
                    self.assertEqual(fake.writes.count(ack), 1)

    def test_live_current_confirms_dedicated_readback_and_accepts_unpadded_value(self):
        for readback, success in ((["CC:8 CCI:7.8"], True), (["CC:08"], True),
                                  ([], False), (["CCS:08"], False), (["CC:16"], False),
                                  (["CC:16 CC:08"], False)):
            with self.subTest(readback=readback):
                fake = FakeSerial({"State?": ["State:E"], "CC:08": ["CC:8 CCI:7.8"],
                                   "CC?": readback, "CCS?": ["CC:08"]})
                service = KitComStatusService("COM1", serial_factory=lambda *_: fake)
                result = service.set_current(amps=8, command="CC", dry_run=False,
                                             confirm=KITCOM_CURRENT_WRITE_CONFIRM)
                self.assertTrue(result["writes"][0]["ok"])
                self.assertEqual(result["ok"], success)
                if not success:
                    self.assertIn("readback", result["last_error"])


class PreparedStartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.reader = patch.object(KitComClient, "_read_lines", read_available_fake_lines)
        self.reader.start()
        self.addCleanup(self.reader.stop)
        self.fake = FakeSerial({
            "State?": ["State:B"], "CC?": ["CC:32"],
            "CCS?": ["CCS:32"], "CCEl?": ["CCEl:32"],
            "CC:08": ["CC:08"], "CC:16": ["CC:16"],
            "CAUOK": ["CAU:1", "CC:08", "State:C"], "CAUNOK": ["CAU:0"],
        })
        self.service = KitComStatusService("COM1", serial_factory=lambda *_: self.fake)
        self.seen = []

        def require_preparation(before):
            self.seen.append(dict(before))
            return None if before.get("prepared_start_current_a") else {"error": "no preparation"}

        self.service.authorization_admission = require_preparation

    def prepare(self, amps=8):
        return self.service.set_current_and_prepare_start(amps=amps, command="CC", dry_run=False,
            confirm=KITCOM_CURRENT_WRITE_CONFIRM)

    def authorize(self):
        return self.service.set_charge_authorization(authorized=True, dry_run=False,
            confirm=KITCOM_AUTH_WRITE_CONFIRM)

    def test_acknowledged_target_survives_standby_readback_32_once(self) -> None:
        for amps in (8, 16):
            with self.subTest(amps=amps):
                self.fake.responses["CAUOK"] = [f"CAU:1 CC:{amps:02d} State:C"]
                prepared = self.prepare(amps)
                self.assertTrue(prepared["ok"])
                self.assertEqual(prepared["after"]["values"]["cc"], "32")
                self.assertTrue(self.authorize()["ok"])
                self.assertEqual(self.seen[-1]["prepared_start_current_a"], amps)
                self.assertEqual(self.seen[-1]["values"]["cc"], "32")
                self.assertFalse(self.authorize()["ok"])
                self.assertNotIn("prepared_start_current_a", self.seen[-1])

    def test_expiry_and_state_change_reject_before_wire(self) -> None:
        for invalidation in ("expired", "future", "state_changed"):
            with self.subTest(invalidation=invalidation):
                self.fake.responses["State?"] = ["State:B"]
                self.assertTrue(self.prepare()["ok"])
                if invalidation == "expired":
                    self.service._prepared_start_local.evidence["monotonic_ts"] -= 31
                elif invalidation == "future":
                    self.service._prepared_start_local.evidence["monotonic_ts"] += 31
                else:
                    self.fake.responses["State?"] = ["State:C"]
                result = self.authorize()
                self.assertFalse(result["ok"])
                self.assertIn("expired or invalidated", result["last_error"])
                self.assertNotIn("CAUOK", self.fake.writes)
                self.assertIsNone(self.service._prepared_start_local.evidence)

    def test_prepare_requires_exact_current_ack(self) -> None:
        for response in ([], ["NAK"], ["State:B"], ["CC:32"], ["CCS:08"], ["CC:8.5"],
                         ["NAK CC:08"], ["CC:32 CC:08"], ["CC:08", "CC:32"]):
            with self.subTest(response=response):
                self.fake.responses["CC:08"] = response
                result = self.prepare()
                self.assertFalse(result["ok"])
                self.assertIn("not acknowledged", result["last_error"])
                self.assertIsNone(self.service._prepared_start_local.evidence)
                self.assertFalse(self.authorize()["ok"])
                self.assertNotIn("CAUOK", self.fake.writes)

    def test_start_with_conflicting_current_consumes_preparation(self):
        self.assertTrue(self.prepare()["ok"])
        self.fake.responses["CAUOK"] = ["CAU:1 CC:32 State:C"]
        result = self.authorize()
        self.assertFalse(result["ok"])
        self.assertIn("contradicts prepared current", result["last_error"])
        self.assertTrue(result["authorization_uncertain"])
        self.assertEqual(self.fake.writes[-1], "CAUOK")
        self.assertFalse(self.authorize()["ok"])
        self.assertEqual(self.fake.writes.count("CAUOK"), 1)

    def test_active_readback_must_match_prepared_limit_after_authorization(self):
        for current, expected in ((["CC:8"], True), (["CC:32"], False), ([], False)):
            with self.subTest(current=current):
                self.fake.writes.clear()
                self.fake.responses.update({"State?": ["State:B"], "CC?": ["CC:32"]})
                self.assertTrue(self.prepare()["ok"])

                def switch_to_active(client, handle, timeout_s=None):
                    if self.fake.writes[-1] == "CAUOK":
                        self.fake.responses.update({"State?": ["State:E"], "CC?": current})
                    return read_available_fake_lines(client, handle, timeout_s)

                with patch.object(KitComClient, "_read_lines", switch_to_active):
                    result = self.authorize()
                self.assertEqual(result["ok"], expected)
                self.assertEqual(result["authorization_uncertain"], not expected)
                self.assertEqual(self.fake.writes[-3:], ["CAUOK", "State?", "CC?"])

    def test_other_thread_cannot_consume_prepared_target(self) -> None:
        self.assertTrue(self.prepare()["ok"])
        result = []
        worker = threading.Thread(target=lambda: result.append(self.authorize()))
        worker.start()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(result[0]["ok"])
        self.assertNotIn("prepared_start_current_a", self.seen[-1])
        self.assertTrue(self.authorize()["ok"])

    def test_concurrent_current_write_invalidates_preparation(self) -> None:
        for command in ("CC", "CCS", "CCEl"):
            with self.subTest(command=command):
                self.fake.responses[f"{command}:16"] = [f"{command}:16"]
                self.assertTrue(self.prepare()["ok"])
                result = []
                worker = threading.Thread(target=lambda: result.append(self.service.set_current(
                    amps=16, command=command, dry_run=False, confirm=KITCOM_CURRENT_WRITE_CONFIRM)))
                worker.start()
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertTrue(result[0]["ok"])
                self.assertFalse(self.authorize()["ok"])
                self.assertNotIn("CAUOK", self.fake.writes)

    def test_completed_stop_in_another_service_invalidates_preparation(self) -> None:
        self.assertTrue(self.prepare()["ok"])
        other_service = KitComStatusService("COM1", serial_factory=lambda *_: self.fake)
        stop = other_service.set_charge_authorization(authorized=False, dry_run=False,
            confirm=KITCOM_AUTH_WRITE_CONFIRM)
        self.assertTrue(stop["ok"])
        self.assertFalse(kitcom._KITCOM_STOP_PENDING.is_set())
        self.assertFalse(self.authorize()["ok"])
        self.assertNotIn("CAUOK", self.fake.writes)

    def test_expiry_during_authorization_snapshot_rejects_before_wire(self) -> None:
        self.assertTrue(self.prepare()["ok"])
        evidence = self.service._prepared_start_local.evidence

        def expire_during_read(client, handle, timeout_s=None):
            if self.fake.writes[-1] == "State?":
                evidence["monotonic_ts"] -= 31
            return read_available_fake_lines(client, handle, timeout_s)

        with patch.object(KitComClient, "_read_lines", expire_during_read):
            self.assertFalse(self.authorize()["ok"])
        self.assertNotIn("CAUOK", self.fake.writes)

    def test_failed_stop_open_invalidates_preparation_and_releases_pending(self) -> None:
        self.assertTrue(self.prepare()["ok"])

        def failed_open(*_args):
            raise OSError("device unavailable")

        other_service = KitComStatusService("COM1", serial_factory=failed_open)
        stop = other_service.set_charge_authorization(authorized=False, dry_run=False,
            confirm=KITCOM_AUTH_WRITE_CONFIRM)
        self.assertFalse(stop["ok"])
        self.assertFalse(kitcom._KITCOM_STOP_PENDING.is_set())
        self.assertFalse(self.authorize()["ok"])
        self.assertNotIn("CAUOK", self.fake.writes)

    def test_stop_during_prepare_readback_cannot_mint_fresh_evidence(self) -> None:
        read_available = read_available_fake_lines

        def interrupt_readback(client, handle, timeout_s=None):
            result = read_available(client, handle, timeout_s)
            if self.fake.writes[-1] == "State?" and "CC:08" in self.fake.writes:
                kitcom._register_stop_request()
                kitcom._release_stop_request()
            return result

        with patch.object(KitComClient, "_read_lines", interrupt_readback):
            result = self.prepare()
        self.assertFalse(result["ok"])
        self.assertIn("invalidated", result["last_error"])
        self.assertIsNone(self.service._prepared_start_local.evidence)

    def test_authorization_failure_consumes_target(self) -> None:
        self.assertTrue(self.prepare()["ok"])
        self.fake.responses["CAUOK"] = []
        self.assertFalse(self.authorize()["ok"])
        self.assertIsNone(self.service._prepared_start_local.evidence)
        previous_writes = len(self.fake.writes)
        self.assertFalse(self.authorize()["ok"])
        self.assertNotIn("CAUOK", self.fake.writes[previous_writes:])

    def test_prepare_readback_exception_does_not_preserve_previous_target(self) -> None:
        self.assertTrue(self.prepare()["ok"])

        def broken_readback(client, handle, timeout_s=None):
            if self.fake.writes[-1] == "State?":
                raise OSError("lost serial response")
            return read_available_fake_lines(client, handle, timeout_s)

        with patch.object(KitComClient, "_read_lines", broken_readback):
            self.assertFalse(self.prepare()["ok"])
        self.assertIsNone(self.service._prepared_start_local.evidence)
        self.assertFalse(self.authorize()["ok"])


class GatewayAdmissionIntegrationTests(unittest.TestCase):
    def _new_controller(self, config):
        from evcharge_smart import SmartController

        with patch("evcharge_smart.load_config", return_value=config):
            return SmartController("unused-test-config")

    def setUp(self) -> None:
        from evcharge_gateway import configure_kitcom_admission
        from evcharge_smart import ControlConfig, SensorSnapshot, WallboxSnapshot

        config = ControlConfig(actuation_backend="kitcom_usb", min_amps=8, max_amps=24,
            contract_hard_w=6600, l1_current_hard_a=28, l1_power_hard_w=6200)
        self.smart = self._new_controller(config)
        self.smart.last_sensor = SensorSnapshot(ok=True, source="mock", ts=time.time(),
            grid_total_w=1000, l1_voltage_v=230, l1_current_a=3, l1_power_w=500)
        self.smart.last_wallbox = WallboxSnapshot(connected=True, charging=True, ev_connected=True,
            setpoint_a=32, ev_power_w=7000, instant_current_a=30)
        self.service = KitComStatusService("COM1")
        configure_kitcom_admission(self.service, self.smart)
        self.bind = configure_kitcom_admission

    def _bind_charging_serial(self, initial_cc: int, draw_gap: float, *, late_replies=None):
        from evcharge_gateway import make_wallbox_reader

        class ChargingSerial(FakeSerial):
            def write(self, data):
                token = data.decode().strip()
                if token.startswith("CC:"):
                    self.responses[token] = [token]
                    self.responses["CC?"] = [f"{token} CCI:{int(token[3:]) - draw_gap:.2f}"]
                return super().write(data)

        fake = ChargingSerial({"State?": ["State:E"], "CC?": [f"CC:{initial_cc} CCI:{initial_cc - draw_gap:.2f}"],
                               "CCS?": ["CCS:32"], "CCEl?": ["CCEl:32"]})
        service = KitComStatusService("fake://charging", serial_factory=lambda *_: fake)
        self.bind(service, self.smart)

        def change(amps, command, source, reason):
            if late_replies:
                # The dedicated pre-write poll can differ from both control ticks.
                fake.responses.update(late_replies)
            result = service.set_current(amps=amps, command=command, source=source, reason=reason,
                                         dry_run=False, confirm=KITCOM_CURRENT_WRITE_CONFIRM)
            return (200 if result["ok"] else 400), result

        self.smart.kitcom_current_sender = change
        self.smart.config.kitcom_current_command = "CC"
        self.smart.wallbox_reader = make_wallbox_reader(service, None)
        return fake, service

    def test_controller_current_changes_republish_measured_draw_and_block_excess_import(self):
        fake, _ = self._bind_charging_serial(initial_cc=17, draw_gap=1.45)
        meter = self.smart.last_sensor
        with patch.object(KitComClient, "_read_lines", read_available_fake_lines), \
                patch("evcharge_smart.save_config"), patch("time.time", return_value=1000) as clock:
            _, mode = self.smart.handle_post("/api/control/mode", {"mode": "manual", "source": "MANUAL"})
            def request(amps):
                return self.smart.handle_post("/api/control/target-current", {
                    "source": "MANUAL", "manual_session": mode["manual_session"], "amps": amps})
            for target, previous in ((14, 15.55), (17, 12.55)):
                clock.return_value += 3
                meter.ts = time.time()
                meter.grid_total_w = 800 + previous * 230
                meter.l1_current_a = 2 + previous
                meter.l1_power_w = 400 + previous * 230
                code, result = request(target)
                self.assertEqual(code, 200, result)
                status = self.smart.status()
                self.assertFalse(status["kitcom_stale"])
                self.assertEqual(status["wallbox"]["setpoint_a"], target)
                self.assertAlmostEqual(status["wallbox"]["instant_current_a"], target - 1.45)
            clock.return_value += 3
            meter.ts = time.time()
            meter.grid_total_w, meter.l1_power_w, meter.l1_current_a = 6400, 5000, 23
            self.assertEqual(request(24)[0], 409)
            self.assertEqual([cmd for cmd in fake.writes if cmd.startswith("CC:")], ["CC:14", "CC:17"])
            clock.return_value += 16
            self.assertIsNone(self.smart.status()["wallbox"]["instant_current_a"])

    def _grid_tracking_ticks(self, *, late_grid_w=None, late_replies=None):
        from evcharge_smart import ControlConfig, SensorSnapshot

        config = ControlConfig(mode="raspi_auto", grid_charge_enabled=True,
            min_amps=12, max_amps=32, min_change_delta_a=2, grid_target_w=6000,
            contract_soft_w=6000, contract_hard_w=6600, import_stop_threshold_w=6600,
            l1_current_soft_a=24, l1_power_soft_w=5400, l1_current_hard_a=28, l1_power_hard_w=6200)
        self.smart = self._new_controller(config)
        fake, service = self._bind_charging_serial(initial_cc=19, draw_gap=2.3, late_replies=late_replies)

        def meter(grid):
            return SensorSnapshot(ok=True, source="esphome", ts=time.time(), grid_total_w=grid,
                import_total_w=grid, export_total_w=0, l1_voltage_v=220, l1_current_a=18.7, l1_power_w=4100)

        admission = service.current_admission

        def at_wire(amps, command, before):
            if late_grid_w is not None:
                # Another phase takes the remaining operating margin during USB I/O.
                clock.return_value += 1
                self.smart._publish_sensor(meter(late_grid_w))
            return admission(amps, command, before)

        with patch.object(KitComClient, "_read_lines", read_available_fake_lines), \
                patch.object(self.smart.provider_chain, "read_snapshot", side_effect=lambda _: meter(5200)), \
                patch.object(service, "current_admission", side_effect=at_wire) as check, \
                patch("time.time", return_value=1000) as clock:
            self.smart._tick()
            self.assertIsNone(self.smart.last_command)
            clock.return_value += 10
            self.smart._tick()
            check.assert_called_once()
            self.assertEqual(check.call_args.args[:2], (20, "CC"))
        return [cmd for cmd in fake.writes if cmd != kitcom.KITCOM_HANDSHAKE and not cmd.endswith("?")]

    def test_grid_tracking_step_confirms_ack_and_republishes_readback(self):
        self.assertEqual(self._grid_tracking_ticks(), ["CC:20"])
        self.assertTrue(self.smart.last_command["ok"], self.smart.last_command)
        self.assertEqual(self.smart.last_command["response"]["writes"][0]["raw"], ["CC:20"])
        self.assertEqual(self.smart.last_wallbox.setpoint_a, 20)
        self.assertAlmostEqual(self.smart.last_wallbox.instant_current_a, 17.7)

    def test_grid_tracking_measures_response_against_the_last_pre_write_current(self):
        self.assertEqual(self._grid_tracking_ticks(late_replies={"CC?": ["CC:19 CCI:17.30"]}), ["CC:20"])
        self.assertAlmostEqual(self.smart._last_grid_step.draw_a, 17.30)

    def test_grid_tracking_cancels_step_if_margin_disappears_at_wire(self):
        # Even 5850 + (20 - 16.7) * 220 = 6576 W would pass the hard guard alone.
        self.assertEqual(self._grid_tracking_ticks(late_grid_w=5850), [])
        self.assertEqual(self.smart.last_sensor.grid_total_w, 5850)
        self.assertFalse(self.smart.last_command["ok"])
        self.assertIsNone(self.smart._last_current_attempt_ts)

    def test_grid_tracking_cancels_step_if_station_feedback_changes_at_wire(self):
        for reply in ({"CCEl?": ["CCEl:19"]}, {"CCS?": ["CCS:19"]},
                      {"CC?": ["CC:19"]}, {"CC?": ["CC:21 CCI:16.70"]}):
            with self.subTest(reply=reply):
                self.assertEqual(self._grid_tracking_ticks(late_replies=reply), [])
                self.assertFalse(self.smart.last_command["ok"])
                self.assertIsNone(self.smart._last_current_attempt_ts)

    def test_fresh_start_with_projected_headroom_is_admitted(self) -> None:
        self.assertIsNone(self.service.authorization_admission({"ts": time.time(), "values": {"state": "B", "cc": "16"}}))

    def test_historical_standby_32_prepares_8_then_authorizes_under_real_guard(self) -> None:
        fake = FakeSerial({"State?": ["State:B"], "CC?": ["CC:32"],
            "CCS?": ["CCS:32"], "CCEl?": ["CCEl:32"],
            "CC:08": ["CC:08"], "CAUOK": ["CAU:1", "CC:08", "State:C"]})
        service = KitComStatusService("COM1", serial_factory=lambda *_: fake)
        self.bind(service, self.smart)
        with patch.object(KitComClient, "_read_lines", read_available_fake_lines):
            with self.smart.current_actuation(8):
                prepared = service.set_current_and_prepare_start(amps=8, command="CC", dry_run=False,
                    confirm=KITCOM_CURRENT_WRITE_CONFIRM)
                self.assertTrue(prepared["ok"])
                self.assertEqual(prepared["after"]["values"]["cc"], "32")
                result = service.set_charge_authorization(authorized=True, dry_run=False,
                    confirm=KITCOM_AUTH_WRITE_CONFIRM)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["before"]["prepared_start_current_a"], 8)
                self.assertLess(fake.writes.index("CC:08"), fake.writes.index("CAUOK"))
            standalone = service.set_charge_authorization(authorized=True, dry_run=False,
                confirm=KITCOM_AUTH_WRITE_CONFIRM)
            self.assertFalse(standalone["ok"])
            self.assertEqual(fake.writes.count("CAUOK"), 1)

    def test_station_cap_raise_with_unchanged_effective_current_allows_stale_grid(self) -> None:
        self.smart.last_sensor.ts = time.time() - 120
        before = {"ts": time.time(), "values": {"state": "E", "cc": "8", "ccs": "8"}}
        self.assertIsNone(self.service.current_admission(32, "CCS", before))

    def test_prepared_target_does_not_bypass_sensor_expiry_before_authorization(self) -> None:
        fake = FakeSerial({"State?": ["State:B"], "CC?": ["CC:32"],
            "CCS?": ["CCS:32"], "CCEl?": ["CCEl:32"], "CC:08": ["CC:08"]})
        service = KitComStatusService("COM1", serial_factory=lambda *_: fake)
        self.bind(service, self.smart)
        with patch.object(KitComClient, "_read_lines", read_available_fake_lines):
            with self.smart.current_actuation(8):
                self.assertTrue(service.set_current_and_prepare_start(amps=8, command="CC", dry_run=False,
                    confirm=KITCOM_CURRENT_WRITE_CONFIRM)["ok"])

                def expire_sensor(client, handle, timeout_s=None):
                    self.smart.last_sensor.ts = time.time() - 120
                    return read_available_fake_lines(client, handle, timeout_s)

                with patch.object(KitComClient, "_read_lines", expire_sensor):
                    result = service.set_charge_authorization(authorized=True, dry_run=False,
                        confirm=KITCOM_AUTH_WRITE_CONFIRM)
                self.assertFalse(result["ok"])
                self.assertEqual(result["before"]["prepared_start_current_a"], 8)
                self.assertNotIn("CAUOK", fake.writes)

    def test_station_cap_raise_with_effective_32_rejects_projected_overload(self) -> None:
        before = {"ts": time.time(), "values": {"state": "E", "cc": "32", "ccs": "8"}}
        self.assertIsNotNone(self.service.current_admission(32, "CCS", before))

    def test_station_cap_requires_valid_fresh_previous_cap(self) -> None:
        for cap in (None, "nan"):
            with self.subTest(cap=cap):
                before = {"ts": time.time(), "values": {"state": "E", "cc": "8", "ccs": cap}}
                self.assertIsNotNone(self.service.current_admission(32, "CCS", before))

    def test_start_rejects_projected_total_even_when_current_total_is_below_limit(self) -> None:
        self.smart.last_sensor.grid_total_w = 2000
        error = self.service.authorization_admission({"ts": time.time(), "values": {"state": "B", "cc": "24"}})
        self.assertIsNotNone(error)

    def test_fresh_hardware_cc_overrides_cached_larger_setpoint(self) -> None:
        self.smart.last_sensor.ts = time.time() - 120
        error = self.service.current_admission(16, "CC", {"ts": time.time(), "values": {"state": "E", "cc": "8"}})
        self.assertIsNotNone(error)
        self.assertIsNone(self.service.current_admission(8, "CC", {"ts": time.time(), "values": {"state": "E", "cc": "16"}}))

    def test_only_actual_current_in_fresh_serial_reply_is_credited(self) -> None:
        self.smart.last_sensor.grid_total_w = 3000
        self.smart.last_sensor.l1_current_a = 12
        self.smart.last_sensor.l1_power_w = 2700
        self.smart.last_command = {"ok": True, "backend": "kitcom_usb", "target_amps": 8,
            "response": {"ok": True, "after": {"values": {"cc": "8"}}}}
        self.smart.last_command_ts = time.time() - 5
        before = {"ts": time.time(), "values": {"state": "E", "cc": "8"}}
        self.assertIsNotNone(self.service.current_admission(16, "CC", before))
        before["values"]["cci"] = "8"
        self.assertIsNone(self.service.current_admission(16, "CC", before))
        for invalid in ("nan", "33", "-1"):
            before["values"]["cci"] = invalid
            self.assertIsNotNone(self.service.current_admission(16, "CC", before))

    def test_wire_guard_rejects_retimestamped_or_expired_usb_samples(self):
        for stamp in (None, time.time() - 17, time.time() + 120):
            with self.subTest(stamp=stamp):
                before = {"ts": stamp, "values": {"state": "E", "cc": "12", "cci": "11"}}
                self.assertIsNotNone(self.service.current_admission(16, "CC", before))
                self.assertIsNotNone(self.service.authorization_admission(before))

    def test_future_command_timestamp_cannot_override_actual_cc(self) -> None:
        self.smart.last_sensor.ts = time.time() - 120
        self.smart.last_command = {"ok": True, "backend": "kitcom_usb", "target_amps": 32,
            "response": {"ok": True, "after": {"values": {"cc": "32"}}}}
        self.smart.last_command_ts = time.time() + 300
        self.assertIsNotNone(self.service.current_admission(16, "CC", {"ts": time.time(), "values": {"state": "C", "cc": "8"}}))

    def test_start_rejects_missing_current_unknown_state_or_unplugged(self) -> None:
        for values in ({"state": "B"}, {"state": "X", "cc": "8"}, {"state": "A", "cc": "8"}):
            with self.subTest(values=values):
                self.assertIsNotNone(self.service.authorization_admission({"ts": time.time(), "values": values}))

    def test_disabled_smart_controller_denies_current_and_start(self) -> None:
        self.bind(self.service, None)
        before = {"ts": time.time(), "values": {"state": "B", "cc": "8"}}
        self.assertIsNotNone(self.service.current_admission(16, "CC", before))
        self.assertIsNotNone(self.service.authorization_admission(before))

    def test_final_wire_callback_sees_stop_after_admission(self) -> None:
        with self.smart.current_actuation(8):
            self.smart._stop_epoch += 1
            error = self.service.current_admission(8, "CC", {"ts": time.time(), "values": {"state": "B", "cc": "8"}})
            self.assertEqual(error["safety_state"], "stop_requested")

    def test_disabled_smart_controller_cannot_prevent_native_stop(self) -> None:
        fake = FakeSerial({"CAUNOK": ["CAU:0"], "State?": ["State:B"]})
        service = KitComStatusService("COM1", timeout_s=0.01, serial_factory=lambda *_: fake)
        self.bind(service, None)
        result = service.set_charge_authorization(authorized=False, dry_run=False, confirm=KITCOM_AUTH_WRITE_CONFIRM)
        self.assertTrue(result["ok"])
        self.assertIn("CAUNOK", fake.writes)


if __name__ == "__main__":
    unittest.main()
