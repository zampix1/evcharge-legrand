#!/usr/bin/env python3
from __future__ import annotations

import glob
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable


DEFAULT_RS485_SLAVE = 1
DEFAULT_RS485_BAUDRATE = 19200
DEFAULT_RS485_PARITY = "E"
DEFAULT_RS485_TIMEOUT = 0.35
DEFAULT_RS485_RETRIES = 1
DEFAULT_RS485_INTER_FRAME_DELAY_S = 0.05
DEFAULT_RS485_STATION_START_REGISTER = 0xB000
DEFAULT_RS485_MEASUREMENT_START_REGISTER = 0x5000
DEFAULT_RS485_START_REGISTER = DEFAULT_RS485_STATION_START_REGISTER
DEFAULT_RS485_REGISTER_COUNT = 19
DEFAULT_WALLBOX_RS485_PORT = "/dev/ttySC0"


SAFE_RS485_COIL_WRITES: dict[int, str] = {
    0xB006: "charge_authorization",
    0xB007: "evplug_enable",
    0xB00C: "start_stop",
}

MANUAL_RS485_READS: tuple[dict[str, Any], ...] = (
    {"name": "station_discrete_inputs", "function": 2, "start": 0xB000, "count": 3},
    {"name": "coil_firmware_reset_b000", "function": 1, "start": 0xB000, "count": 1},
    {"name": "coil_statistics_reset_b001", "function": 1, "start": 0xB001, "count": 1},
    {"name": "coil_charge_authorization_b006", "function": 1, "start": 0xB006, "count": 1},
    {"name": "coil_evplug_disable_b007", "function": 1, "start": 0xB007, "count": 1},
    {"name": "coil_charge_level_base_b008", "function": 1, "start": 0xB008, "count": 2},
    {"name": "coil_start_stop_b00c", "function": 1, "start": 0xB00C, "count": 1},
    {"name": "coil_charge_level_extra_b00e", "function": 1, "start": 0xB00E, "count": 3},
    {"name": "station_input_registers", "function": 4, "start": 0xB000, "count": 46},
    {"name": "holding_settings", "function": 3, "start": 0xB000, "count": 8},
    {"name": "historic_record_1", "function": 4, "start": 0xB02E, "count": 27},
    {"name": "historic_record_2", "function": 4, "start": 0xB049, "count": 27},
    {"name": "historic_record_3", "function": 4, "start": 0xB064, "count": 27},
    {"name": "historic_record_4", "function": 4, "start": 0xB07F, "count": 27},
    {"name": "historic_record_5", "function": 4, "start": 0xB09A, "count": 27},
    {"name": "historic_record_6", "function": 4, "start": 0xB0B5, "count": 27},
    {"name": "historic_record_7", "function": 4, "start": 0xB0D0, "count": 27},
    {"name": "historic_record_8", "function": 4, "start": 0xB0EB, "count": 27},
    {"name": "historic_record_9", "function": 4, "start": 0xB106, "count": 27},
    {"name": "historic_record_10", "function": 4, "start": 0xB121, "count": 27},
    {"name": "meter_block_5000", "function": 4, "start": 0x5000, "count": 64},
    {"name": "meter_block_5040", "function": 4, "start": 0x5040, "count": 50},
    {"name": "meter_phase1_current", "function": 4, "start": 0x5000, "count": 2},
    {"name": "meter_active_power", "function": 4, "start": 0x503A, "count": 2},
    {"name": "meter_phase1_active_power", "function": 4, "start": 0x5047, "count": 2},
    {"name": "meter_positive_active_energy", "function": 4, "start": 0x5070, "count": 2},
)


class RS485Error(RuntimeError):
    pass


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def append_crc(frame: bytes) -> bytes:
    crc = crc16_modbus(frame)
    return frame + bytes([crc & 0xFF, (crc >> 8) & 0xFF])


def validate_crc(frame: bytes) -> bool:
    if len(frame) < 4:
        return False
    received = frame[-2] | (frame[-1] << 8)
    return received == crc16_modbus(frame[:-2])


def build_read_request(slave: int, function: int, start: int, count: int) -> bytes:
    if function not in (1, 2, 3, 4):
        raise ValueError("Only Modbus read functions 1, 2, 3 and 4 are supported")
    if not 1 <= slave <= 247:
        raise ValueError("Modbus slave must be 1..247")
    max_count = 2000 if function in (1, 2) else 64
    unit = "Bit" if function in (1, 2) else "Register"
    if not 1 <= count <= max_count:
        raise ValueError(f"{unit} count must be 1..{max_count}")
    body = bytes(
        [
            slave,
            function,
            (start >> 8) & 0xFF,
            start & 0xFF,
            (count >> 8) & 0xFF,
            count & 0xFF,
        ]
    )
    return append_crc(body)


def build_write_single_coil_request(slave: int, address: int, value: bool) -> bytes:
    if not 1 <= slave <= 247:
        raise ValueError("Modbus slave must be 1..247")
    if not 0 <= address <= 0xFFFF:
        raise ValueError("Coil address must be 0..65535")
    raw_value = 0xFF00 if value else 0x0000
    body = bytes(
        [
            slave,
            5,
            (address >> 8) & 0xFF,
            address & 0xFF,
            (raw_value >> 8) & 0xFF,
            raw_value & 0xFF,
        ]
    )
    return append_crc(body)


def parse_read_response(
    frame: bytes,
    expected_slave: int,
    expected_function: int,
    expected_count: int | None = None,
) -> dict[str, Any]:
    if len(frame) < 5:
        raise RS485Error("response too short")
    if not validate_crc(frame):
        raise RS485Error("invalid Modbus CRC")
    slave = frame[0]
    function = frame[1]
    if slave != expected_slave:
        raise RS485Error(f"unexpected slave {slave}")
    if function & 0x80:
        code = frame[2] if len(frame) >= 5 else None
        raise RS485Error(f"Modbus exception function=0x{function:02x} code={code}")
    if function != expected_function:
        raise RS485Error(f"unexpected function {function}")
    byte_count = frame[2]
    payload = frame[3:-2]
    if byte_count != len(payload):
        raise RS485Error("byte count mismatch")
    result: dict[str, Any] = {
        "slave": slave,
        "function": function,
        "byte_count": byte_count,
        "raw": frame.hex(),
    }
    if expected_function in (1, 2):
        bits = [(byte >> bit) & 1 for byte in payload for bit in range(8)]
        if expected_count is not None:
            bits = bits[:expected_count]
        result["bits"] = bits
        return result
    if byte_count % 2:
        raise RS485Error("odd register byte count")
    result["registers"] = [(payload[i] << 8) | payload[i + 1] for i in range(0, len(payload), 2)]
    return result


def expected_read_response_length(function: int, count: int) -> int:
    return 5 + (((count + 7) // 8) if function in (1, 2) else count * 2)


def extract_modbus_response(buffer: bytes, expected_slave: int, expected_function: int, expected_length: int) -> bytes:
    if not buffer:
        raise RS485Error("no Modbus response")
    for offset in range(0, len(buffer) - 4):
        for length in (expected_length, 5):
            candidate = buffer[offset : offset + length]
            if len(candidate) != length:
                continue
            if candidate[0] != expected_slave:
                continue
            function = candidate[1]
            if not (function == expected_function or function == (expected_function | 0x80)):
                continue
            if validate_crc(candidate):
                return candidate
    raise RS485Error("no valid Modbus response")


def parse_write_single_coil_response(
    frame: bytes,
    expected_slave: int,
    expected_address: int,
    expected_value: bool,
) -> dict[str, Any]:
    if len(frame) != 8:
        raise RS485Error("write response length mismatch")
    if not validate_crc(frame):
        raise RS485Error("invalid Modbus CRC")
    slave = frame[0]
    function = frame[1]
    if slave != expected_slave:
        raise RS485Error(f"unexpected slave {slave}")
    if function & 0x80:
        raise RS485Error(f"Modbus exception function=0x{function:02x} code={frame[2]}")
    if function != 5:
        raise RS485Error(f"unexpected function {function}")
    address = (frame[2] << 8) | frame[3]
    raw_value = (frame[4] << 8) | frame[5]
    expected_raw = 0xFF00 if expected_value else 0x0000
    if address != expected_address:
        raise RS485Error(f"unexpected coil address 0x{address:04X}")
    if raw_value != expected_raw:
        raise RS485Error(f"unexpected coil value 0x{raw_value:04X}")
    return {
        "ok": True,
        "slave": slave,
        "function": function,
        "address": address,
        "address_hex": f"0x{address:04X}",
        "value": bool(expected_value),
        "raw_value": raw_value,
        "raw": frame.hex(),
    }


def _default_serial_factory(
    port: str,
    baudrate: int,
    parity: str,
    timeout: float,
    write_timeout: float,
) -> Any:
    try:
        import serial  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RS485Error("pyserial is not installed") from exc

    parity_map = {
        "N": serial.PARITY_NONE,
        "E": serial.PARITY_EVEN,
        "O": serial.PARITY_ODD,
    }
    return serial.Serial(
        port=port,
        baudrate=baudrate,
        bytesize=serial.EIGHTBITS,
        parity=parity_map.get(parity.upper(), serial.PARITY_EVEN),
        stopbits=serial.STOPBITS_ONE,
        timeout=timeout,
        write_timeout=write_timeout,
    )


def list_candidate_ports() -> list[str]:
    paths: list[str] = []
    for pattern in (
        "/dev/ttySC*",
        "/dev/serial/by-id/*",
        "/dev/ttyUSB*",
        "/dev/ttyACM*",
    ):
        paths.extend(glob.glob(pattern))
    unique = []
    seen = set()
    for path in sorted(paths):
        if path in seen:
            continue
        seen.add(path)
        unique.append(path)
    return unique


def _reserved_realpaths() -> set[str]:
    paths = [os.getenv("EVCHARGE_KITCOM_PORT", "")]
    paths.extend(os.getenv("EVCHARGE_RESERVED_PORTS", "").split(os.pathsep))
    return {str(Path(path).resolve()) for path in paths if path}


def likely_rs485_ports() -> list[str]:
    reserved = _reserved_realpaths()
    candidates = [path for path in list_candidate_ports() if str(Path(path).resolve()) not in reserved]

    def score(path: str) -> tuple[int, str]:
        if path == "/dev/ttySC0":
            return (0, path)
        if path.startswith("/dev/ttySC"):
            return (1, path)
        if path.startswith("/dev/serial/by-id/") and "FTDI" in path:
            return (2, path)
        if path.startswith("/dev/ttyUSB"):
            return (3, path)
        if path.startswith("/dev/serial/by-id/"):
            return (4, path)
        if path.startswith("/dev/ttyACM"):
            return (5, path)
        return (6, path)

    return sorted(candidates, key=score)


def _port_exists(port: str) -> bool:
    if not port:
        return False
    if re.fullmatch(r"COM\d+", port, flags=re.IGNORECASE) or "://" in port:
        return True
    return Path(port).exists()


class RS485ModbusClient:
    def __init__(
        self,
        port: str,
        baudrate: int = DEFAULT_RS485_BAUDRATE,
        parity: str = DEFAULT_RS485_PARITY,
        timeout_s: float = DEFAULT_RS485_TIMEOUT,
        retries: int | None = None,
        inter_frame_delay_s: float = DEFAULT_RS485_INTER_FRAME_DELAY_S,
        serial_factory: Callable[[str, int, str, float, float], Any] | None = None,
    ) -> None:
        self.port = port
        self.baudrate = int(baudrate)
        self.parity = parity.upper()
        self.timeout_s = float(timeout_s)
        self.retries = max(
            0,
            int(os.environ.get("EVCHARGE_RS485_RETRIES", DEFAULT_RS485_RETRIES) if retries is None else retries),
        )
        self.inter_frame_delay_s = max(
            0.0,
            float(os.environ.get("EVCHARGE_RS485_INTER_FRAME_DELAY", inter_frame_delay_s)),
        )
        self._serial_factory = serial_factory or _default_serial_factory

    def _open(self) -> Any:
        return self._serial_factory(self.port, self.baudrate, self.parity, self.timeout_s, self.timeout_s)

    def read_registers(
        self,
        slave: int = DEFAULT_RS485_SLAVE,
        function: int = 3,
        start: int = DEFAULT_RS485_START_REGISTER,
        count: int = DEFAULT_RS485_REGISTER_COUNT,
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt_index in range(self.retries + 1):
            try:
                result = self._read_registers_once(slave=slave, function=function, start=start, count=count)
                result["attempts"] = attempt_index + 1
                result["retries"] = self.retries
                return result
            except ValueError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt_index >= self.retries or str(exc).startswith("Modbus exception"):
                    raise
                time.sleep(self.inter_frame_delay_s * (attempt_index + 1))
        raise RS485Error(str(last_error) if last_error else "RS485 read failed")

    def _read_registers_once(
        self,
        slave: int,
        function: int,
        start: int,
        count: int,
    ) -> dict[str, Any]:
        if not self.port:
            raise RS485Error("RS485 port is not configured")
        if not _port_exists(self.port):
            raise RS485Error(f"RS485 port not found: {self.port}")
        handle = self._open()
        try:
            reset = getattr(handle, "reset_input_buffer", None)
            if callable(reset):
                reset()
            reset_output = getattr(handle, "reset_output_buffer", None)
            if callable(reset_output):
                reset_output()
            if self.inter_frame_delay_s:
                time.sleep(self.inter_frame_delay_s)
            request = build_read_request(slave, function, start, count)
            handle.write(request)
            flush = getattr(handle, "flush", None)
            if callable(flush):
                flush()
            expected_len = expected_read_response_length(function, count)
            response = self._read_response(handle, request, expected_len, slave, function)
            parsed = parse_read_response(response, slave, function, expected_count=count)
            parsed.update(
                {
                    "ok": True,
                    "port": self.port,
                    "baudrate": self.baudrate,
                    "parity": self.parity,
                    "start_register": start,
                    "count": count,
                    "request": request.hex(),
                }
            )
            return parsed
        finally:
            close = getattr(handle, "close", None)
            if callable(close):
                close()

    def read_bits(
        self,
        slave: int = DEFAULT_RS485_SLAVE,
        function: int = 2,
        start: int = DEFAULT_RS485_START_REGISTER,
        count: int = 8,
    ) -> dict[str, Any]:
        if function not in (1, 2):
            raise ValueError("Only Modbus bit functions 1 and 2 are supported")
        return self.read_registers(slave=slave, function=function, start=start, count=count)

    def write_single_coil(
        self,
        slave: int = DEFAULT_RS485_SLAVE,
        address: int = 0xB00C,
        value: bool = False,
    ) -> dict[str, Any]:
        if not self.port:
            raise RS485Error("RS485 port is not configured")
        if not _port_exists(self.port):
            raise RS485Error(f"RS485 port not found: {self.port}")
        handle = self._open()
        try:
            reset = getattr(handle, "reset_input_buffer", None)
            if callable(reset):
                reset()
            reset_output = getattr(handle, "reset_output_buffer", None)
            if callable(reset_output):
                reset_output()
            if self.inter_frame_delay_s:
                time.sleep(self.inter_frame_delay_s)
            request = build_write_single_coil_request(slave, address, value)
            handle.write(request)
            flush = getattr(handle, "flush", None)
            if callable(flush):
                flush()
            response = self._read_response(handle, request, 8, slave, 5)
            parsed = parse_write_single_coil_response(response, slave, address, value)
            parsed.update(
                {
                    "port": self.port,
                    "baudrate": self.baudrate,
                    "parity": self.parity,
                    "request": request.hex(),
                }
            )
            return parsed
        finally:
            close = getattr(handle, "close", None)
            if callable(close):
                close()

    def _read_response(self, handle: Any, request: bytes, expected_length: int, slave: int, function: int) -> bytes:
        deadline = time.monotonic() + self.timeout_s
        buffer = bytearray()
        target_length = expected_length + len(request)
        while len(buffer) < target_length and time.monotonic() < deadline:
            chunk = handle.read(target_length - len(buffer))
            if not chunk:
                time.sleep(0.005)
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", "replace")
            buffer.extend(chunk)
        if not buffer:
            raise RS485Error("no Modbus response")
        return extract_modbus_response(bytes(buffer), slave, function, expected_length)


class RS485StatusService:
    def __init__(
        self,
        port: str | None = None,
        slave: int = DEFAULT_RS485_SLAVE,
        baudrate: int = DEFAULT_RS485_BAUDRATE,
        parity: str = DEFAULT_RS485_PARITY,
        timeout_s: float = DEFAULT_RS485_TIMEOUT,
        serial_factory: Callable[[str, int, str, float, float], Any] | None = None,
    ) -> None:
        self.port = port if port is not None else os.environ.get("EVCHARGE_RS485_PORT", "")
        self.slave = int(os.environ.get("EVCHARGE_RS485_SLAVE", slave))
        self.baudrate = int(os.environ.get("EVCHARGE_RS485_BAUDRATE", baudrate))
        self.parity = os.environ.get("EVCHARGE_RS485_PARITY", parity).upper()
        self.timeout_s = float(os.environ.get("EVCHARGE_RS485_TIMEOUT", timeout_s))
        self._serial_factory = serial_factory
        self._last_success_ts: float | None = None
        self._last_error: str | None = None
        self._lock = threading.Lock()

    def status(self) -> dict[str, Any]:
        now = time.time()
        selected_port = self.port
        payload: dict[str, Any] = {
            "ok": False,
            "source": "rs485_modbus",
            "read_only": True,
            "configured": bool(self.port),
            "port": selected_port,
            "candidate_ports": list_candidate_ports(),
            "likely_rs485_ports": likely_rs485_ports(),
            "slave": self.slave,
            "baudrate": self.baudrate,
            "parity": self.parity,
            "function": 4,
            "start_register": DEFAULT_RS485_START_REGISTER,
            "register_count": DEFAULT_RS485_REGISTER_COUNT,
            "connected": False,
            "read_ok": False,
            "last_successful_read_ts": self._last_success_ts,
            "freshness_s": None if self._last_success_ts is None else max(0.0, now - self._last_success_ts),
            "last_error": self._last_error,
            "ts": now,
        }
        if not selected_port:
            payload["last_error"] = "RS485 port is not configured; refusing auto-probe to avoid unrelated adapters"
            return payload
        if not _port_exists(selected_port):
            payload["last_error"] = f"RS485 port not found: {selected_port}"
            self._last_error = payload["last_error"]
            return payload

        client = RS485ModbusClient(
            selected_port,
            baudrate=self.baudrate,
            parity=self.parity,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        try:
            with self._lock:
                result = client.read_registers(
                    slave=self.slave,
                    function=4,
                    start=DEFAULT_RS485_START_REGISTER,
                    count=DEFAULT_RS485_REGISTER_COUNT,
                )
            payload.update(result)
            payload["connected"] = True
            payload["read_ok"] = True
            payload["ok"] = True
            self._last_success_ts = time.time()
            self._last_error = None
            payload["last_successful_read_ts"] = self._last_success_ts
            payload["freshness_s"] = 0.0
            return payload
        except Exception as exc:
            self._last_error = str(exc)
            payload["last_error"] = self._last_error
            return payload

    def scan(
        self,
        ports: list[str] | None = None,
        slaves: list[int] | None = None,
        baudrates: list[int] | None = None,
        parities: list[str] | None = None,
        functions: list[int] | None = None,
        starts: list[int] | None = None,
        max_attempts: int = 24,
    ) -> dict[str, Any]:
        selected_ports = ports or ([self.port] if self.port else [])
        selected_slaves = slaves or [self.slave]
        selected_baudrates = baudrates or [self.baudrate, 9600, 38400]
        selected_parities = parities or [self.parity, "N"]
        selected_functions = functions or [4, 3, 2, 1]
        selected_starts = starts or [
            DEFAULT_RS485_STATION_START_REGISTER,
            DEFAULT_RS485_STATION_START_REGISTER - 1,
            DEFAULT_RS485_STATION_START_REGISTER + 1,
            DEFAULT_RS485_STATION_START_REGISTER + 0x12,
            DEFAULT_RS485_MEASUREMENT_START_REGISTER,
            DEFAULT_RS485_MEASUREMENT_START_REGISTER + 0x3A,
            DEFAULT_RS485_MEASUREMENT_START_REGISTER + 0x47,
            DEFAULT_RS485_MEASUREMENT_START_REGISTER + 0x70,
        ]
        attempts: list[dict[str, Any]] = []
        hits: list[dict[str, Any]] = []
        refused = False
        with self._lock:
            for port in selected_ports:
                if str(Path(port).resolve()) in _reserved_realpaths():
                    attempts.append(
                        {
                            "port": port,
                            "ok": False,
                            "error": "reserved adapter; refused",
                        }
                    )
                    continue
                for baudrate in selected_baudrates:
                    for parity in selected_parities:
                        for slave in selected_slaves:
                            for function in selected_functions:
                                for start in selected_starts:
                                    if len(attempts) >= max_attempts:
                                        refused = True
                                        break
                                    attempt = {
                                        "port": port,
                                        "baudrate": int(baudrate),
                                        "parity": parity,
                                        "slave": int(slave),
                                        "function": int(function),
                                        "start_register": int(start),
                                    }
                                    try:
                                        client = RS485ModbusClient(
                                            port,
                                            baudrate=int(baudrate),
                                            parity=parity,
                                            timeout_s=self.timeout_s,
                                            serial_factory=self._serial_factory,
                                        )
                                        result = client.read_registers(slave=int(slave), function=int(function), start=int(start), count=1)
                                        attempt.update({"ok": True, "raw": result["raw"]})
                                        if "registers" in result:
                                            attempt["registers"] = result["registers"]
                                        if "bits" in result:
                                            attempt["bits"] = result["bits"]
                                        hits.append(attempt.copy())
                                    except Exception as exc:
                                        attempt.update({"ok": False, "error": str(exc)})
                                    attempts.append(attempt)
                                if refused:
                                    break
                            if refused:
                                break
                        if refused:
                            break
                    if refused:
                        break
                if refused:
                    break
        return {
            "ok": bool(hits),
            "source": "rs485_modbus",
            "read_only": True,
            "hits": hits,
            "attempts": attempts,
            "attempt_count": len(attempts),
            "max_attempts": max_attempts,
            "truncated": refused,
            "candidate_ports": list_candidate_ports(),
            "ts": time.time(),
        }

    def manual_map(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "source": "rs485_modbus",
            "read_only": True,
            "configured": bool(self.port),
            "port": self.port,
            "slave": self.slave,
            "baudrate": self.baudrate,
            "parity": self.parity,
            "reads": [],
            "hits": [],
            "candidate_ports": list_candidate_ports(),
            "ts": time.time(),
        }
        if not self.port:
            payload["last_error"] = "RS485 port is not configured; refusing auto-probe to avoid unrelated adapters"
            return payload
        if str(Path(self.port).resolve()) in _reserved_realpaths():
            payload["last_error"] = "reserved adapter; refused"
            return payload
        if not _port_exists(self.port):
            payload["last_error"] = f"RS485 port not found: {self.port}"
            return payload

        client = RS485ModbusClient(
            self.port,
            baudrate=self.baudrate,
            parity=self.parity,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        last_error: str | None = None
        with self._lock:
            for item in MANUAL_RS485_READS:
                attempt = {
                    "name": item["name"],
                    "function": int(item["function"]),
                    "start_register": int(item["start"]),
                    "start_hex": f"0x{int(item['start']):04X}",
                    "count": int(item["count"]),
                }
                try:
                    result = client.read_registers(
                        slave=self.slave,
                        function=int(item["function"]),
                        start=int(item["start"]),
                        count=int(item["count"]),
                    )
                    attempt.update(
                        {
                            "ok": True,
                            "raw": result["raw"],
                        }
                    )
                    if "registers" in result:
                        attempt["registers"] = result["registers"]
                    if "bits" in result:
                        attempt["bits"] = result["bits"]
                    payload["hits"].append(attempt.copy())
                except Exception as exc:
                    last_error = str(exc)
                    attempt.update({"ok": False, "error": last_error})
                payload["reads"].append(attempt)
        payload["ok"] = bool(payload["hits"])
        payload["last_error"] = None if payload["ok"] else last_error
        return payload

    def write_single_coil(
        self,
        address: int,
        value: bool,
        *,
        dry_run: bool = True,
        same_value_only: bool = True,
        confirm: str = "",
        source: str = "MANUAL",
        reason: str = "rs485_write_coil",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "source": "rs485_modbus",
            "write": not dry_run,
            "dry_run": dry_run,
            "guarded_write": True,
            "same_value_only": same_value_only,
            "requested_by": source,
            "reason": reason,
            "port": self.port,
            "slave": self.slave,
            "baudrate": self.baudrate,
            "parity": self.parity,
            "address": int(address),
            "address_hex": f"0x{int(address):04X}",
            "value": bool(value),
            "allowed_coils": {f"0x{key:04X}": name for key, name in SAFE_RS485_COIL_WRITES.items()},
            "ts": time.time(),
        }
        if address not in SAFE_RS485_COIL_WRITES:
            payload["last_error"] = f"coil 0x{address:04X} is not in the guarded write allowlist"
            return payload
        payload["coil_name"] = SAFE_RS485_COIL_WRITES[address]
        if not self.port:
            payload["last_error"] = "RS485 port is not configured; refusing write"
            return payload
        if str(Path(self.port).resolve()) in _reserved_realpaths():
            payload["last_error"] = "reserved adapter; refused"
            return payload
        if not _port_exists(self.port):
            payload["last_error"] = f"RS485 port not found: {self.port}"
            return payload

        expected_confirm = f"WRITE_RS485_COIL_{address:04X}_{1 if value else 0}"
        payload["expected_confirm"] = expected_confirm
        client = RS485ModbusClient(
            self.port,
            baudrate=self.baudrate,
            parity=self.parity,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        try:
            with self._lock:
                before = client.read_bits(slave=self.slave, function=1, start=address, count=1)
                current = bool(before.get("bits", [0])[0])
                payload["before"] = {
                    "ok": True,
                    "value": current,
                    "raw": before.get("raw"),
                }
                if same_value_only and current != bool(value):
                    payload["last_error"] = "same_value_only refused a state-changing write"
                    return payload
                if dry_run:
                    payload["ok"] = True
                    payload["planned"] = True
                    return payload
                if confirm != expected_confirm:
                    payload["last_error"] = f"live RS485 write requires confirm='{expected_confirm}'"
                    return payload
                result = client.write_single_coil(slave=self.slave, address=address, value=value)
                payload["write_response"] = result
                after = client.read_bits(slave=self.slave, function=1, start=address, count=1)
                payload["after"] = {
                    "ok": True,
                    "value": bool(after.get("bits", [0])[0]),
                    "raw": after.get("raw"),
                }
                payload["ok"] = bool(result.get("ok")) and payload["after"]["value"] == bool(value)
                if not payload["ok"]:
                    payload["last_error"] = "write acknowledged but readback did not match"
                else:
                    payload["last_error"] = None
                return payload
        except Exception as exc:
            payload["last_error"] = str(exc)
            return payload
