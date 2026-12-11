from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "raspi-gateway"))

import evcharge_rs485 as rs485_module  # noqa: E402
from evcharge_rs485 import (  # noqa: E402
    DEFAULT_WALLBOX_RS485_PORT,
    RS485ModbusClient,
    RS485StatusService,
    append_crc,
    build_read_request,
    build_write_single_coil_request,
    extract_modbus_response,
    parse_read_response,
    parse_write_single_coil_response,
    validate_crc,
)


class FakeSerial:
    def __init__(self, response: bytes = b"") -> None:
        self.response = bytearray(response)
        self.writes: list[bytes] = []
        self.closed = False
        self.output_resets = 0

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        return len(data)

    def read(self, size: int = 1) -> bytes:
        if not self.response:
            return b""
        out = self.response[:size]
        del self.response[:size]
        return bytes(out)

    def flush(self) -> None:
        return None

    def reset_input_buffer(self) -> None:
        return None

    def reset_output_buffer(self) -> None:
        self.output_resets += 1

    def close(self) -> None:
        self.closed = True


class RS485Tests(unittest.TestCase):
    def test_build_request_has_valid_crc(self) -> None:
        frame = build_read_request(slave=1, function=3, start=0xB000, count=8)

        self.assertEqual(frame[:6], bytes.fromhex("0103b0000008"))
        self.assertTrue(validate_crc(frame))

    def test_build_discrete_input_request_has_valid_crc(self) -> None:
        frame = build_read_request(slave=1, function=2, start=0xB000, count=3)

        self.assertEqual(frame[:6], bytes.fromhex("0102b0000003"))
        self.assertTrue(validate_crc(frame))

    def test_build_write_single_coil_request_has_valid_crc(self) -> None:
        frame = build_write_single_coil_request(slave=1, address=0xB00C, value=True)

        self.assertEqual(frame[:6], bytes.fromhex("0105b00cff00"))
        self.assertTrue(validate_crc(frame))

    def test_parse_read_response(self) -> None:
        response = append_crc(bytes.fromhex("01030400010002"))
        parsed = parse_read_response(response, expected_slave=1, expected_function=3)

        self.assertEqual(parsed["registers"], [1, 2])
        self.assertEqual(parsed["byte_count"], 4)

    def test_parse_bit_read_response(self) -> None:
        response = append_crc(bytes.fromhex("01020105"))
        parsed = parse_read_response(response, expected_slave=1, expected_function=2, expected_count=3)

        self.assertEqual(parsed["bits"], [1, 0, 1])
        self.assertEqual(parsed["byte_count"], 1)

    def test_parse_write_single_coil_response(self) -> None:
        response = build_write_single_coil_request(slave=1, address=0xB00C, value=False)

        parsed = parse_write_single_coil_response(response, 1, 0xB00C, False)

        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["address_hex"], "0xB00C")
        self.assertFalse(parsed["value"])

    def test_client_reads_registers(self) -> None:
        response = append_crc(bytes.fromhex("010306000100020003"))
        fake = FakeSerial(response)
        client = RS485ModbusClient("COM2", timeout_s=0.02, serial_factory=lambda *_args: fake)

        result = client.read_registers(slave=1, function=3, start=0xB000, count=3)

        self.assertTrue(result["ok"])
        self.assertEqual(result["registers"], [1, 2, 3])
        self.assertEqual(fake.writes[0], build_read_request(1, 3, 0xB000, 3))
        self.assertEqual(fake.output_resets, 1)

    def test_client_ignores_rs485_local_tx_echo(self) -> None:
        request = build_read_request(slave=1, function=4, start=0xB00C, count=1)
        response = append_crc(bytes.fromhex("0104020c80"))
        fake = FakeSerial(request + response)
        client = RS485ModbusClient("COM2", timeout_s=0.02, serial_factory=lambda *_args: fake)

        result = client.read_registers(slave=1, function=4, start=0xB00C, count=1)

        self.assertTrue(result["ok"])
        self.assertEqual(result["registers"], [3200])
        self.assertEqual(result["raw"], response.hex())

    def test_extract_response_skips_echo_prefix(self) -> None:
        request = build_read_request(slave=1, function=2, start=0xB000, count=3)
        response = append_crc(bytes.fromhex("01020103"))

        extracted = extract_modbus_response(request + response, 1, 2, len(response))

        self.assertEqual(extracted, response)

    def test_client_retries_transient_missing_response(self) -> None:
        response = append_crc(bytes.fromhex("010302002a"))
        responses = iter([b"", response])

        client = RS485ModbusClient(
            "COM2",
            timeout_s=0.01,
            retries=1,
            inter_frame_delay_s=0,
            serial_factory=lambda *_args: FakeSerial(next(responses)),
        )

        result = client.read_registers(slave=1, function=3, start=0xB000, count=1)

        self.assertTrue(result["ok"])
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["registers"], [42])

    def test_client_writes_single_coil(self) -> None:
        response = build_write_single_coil_request(slave=1, address=0xB00C, value=False)
        fake = FakeSerial(response)
        client = RS485ModbusClient("COM2", timeout_s=0.02, serial_factory=lambda *_args: fake)

        result = client.write_single_coil(slave=1, address=0xB00C, value=False)

        self.assertTrue(result["ok"])
        self.assertEqual(fake.writes[0], response)

    def test_guarded_write_dry_run_reads_before_without_write(self) -> None:
        before = append_crc(bytes.fromhex("01010101"))
        fake = FakeSerial(before)
        service = RS485StatusService("COM2", timeout_s=0.02, serial_factory=lambda *_args: fake)

        result = service.write_single_coil(address=0xB007, value=True, dry_run=True)

        self.assertTrue(result["ok"])
        self.assertTrue(result["planned"])
        self.assertEqual(len(fake.writes), 1)

    def test_guarded_write_rejects_state_change_by_default(self) -> None:
        before = append_crc(bytes.fromhex("01010100"))
        service = RS485StatusService("COM2", timeout_s=0.02, serial_factory=lambda *_args: FakeSerial(before))

        result = service.write_single_coil(address=0xB007, value=True, dry_run=False)

        self.assertFalse(result["ok"])
        self.assertIn("same_value_only", result["last_error"])

    def test_guarded_write_rejects_unlisted_coil(self) -> None:
        service = RS485StatusService("COM2", timeout_s=0.02, serial_factory=lambda *_args: FakeSerial())

        result = service.write_single_coil(address=0xB000, value=True, dry_run=False)

        self.assertFalse(result["ok"])
        self.assertIn("allowlist", result["last_error"])

    def test_status_reports_failure_without_response(self) -> None:
        service = RS485StatusService("COM2", timeout_s=0.01, serial_factory=lambda *_args: FakeSerial())

        status = service.status()

        self.assertFalse(status["ok"])
        self.assertIn("no Modbus response", status["last_error"])

    def test_scan_collects_hits(self) -> None:
        response = append_crc(bytes.fromhex("010302002a"))
        service = RS485StatusService("COM2", timeout_s=0.02, serial_factory=lambda *_args: FakeSerial(response))

        scan = service.scan(ports=["COM2"], slaves=[1], baudrates=[19200], parities=["E"])

        self.assertTrue(scan["ok"])
        self.assertEqual(scan["hits"][0]["registers"], [42])

    def test_scan_collects_bit_hits(self) -> None:
        response = append_crc(bytes.fromhex("01010101"))
        service = RS485StatusService("COM2", timeout_s=0.02, serial_factory=lambda *_args: FakeSerial(response))

        scan = service.scan(
            ports=["COM2"],
            slaves=[1],
            baudrates=[19200],
            parities=["E"],
            functions=[1],
            starts=[0xB000],
        )

        self.assertTrue(scan["ok"])
        self.assertEqual(scan["hits"][0]["bits"], [1])
        self.assertNotIn("registers", scan["hits"][0])

    def test_scan_honors_max_attempts(self) -> None:
        service = RS485StatusService("COM2", timeout_s=0.01, serial_factory=lambda *_args: FakeSerial())

        scan = service.scan(
            ports=["COM2"],
            slaves=[1],
            baudrates=[19200, 9600],
            parities=["E", "N"],
            functions=[4, 3],
            starts=[0xB000, 0x5000],
            max_attempts=3,
        )

        self.assertFalse(scan["ok"])
        self.assertEqual(scan["attempt_count"], 3)
        self.assertTrue(scan["truncated"])

    def test_hat_port_is_default_and_prioritized(self) -> None:
        self.assertEqual(DEFAULT_WALLBOX_RS485_PORT, "/dev/ttySC0")
        with patch.object(
            rs485_module.glob,
            "glob",
            side_effect=lambda pattern: {
                "/dev/ttySC*": ["/dev/ttySC1", "/dev/ttySC0"],
                "/dev/serial/by-id/*": ["/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_EXAMPLE-if00-port0"],
                "/dev/ttyUSB*": ["/dev/ttyUSB0"],
                "/dev/ttyACM*": [],
            }.get(pattern, []),
        ):
            self.assertEqual(rs485_module.likely_rs485_ports()[0], "/dev/ttySC0")


if __name__ == "__main__":
    unittest.main()
