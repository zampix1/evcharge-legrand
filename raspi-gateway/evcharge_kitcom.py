#!/usr/bin/env python3
from __future__ import annotations

import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable


DEFAULT_KITCOM_PORT = ""
DEFAULT_KITCOM_BAUDRATE = 115200
KITCOM_HANDSHAKE = "RaspberryPiModeOK"

DEFAULT_STATUS_QUERIES = [
    "SoftwareVersion?",
    "Reference?",
    "SerialNumber?",
    "Error?",
    "State?",
    "KitCom?",
    "Initialized?",
    "FM?",
    "BT?",
    "ModbusAddr?",
    "CC?",
    "CCS?",
    "CCEl?",
]

EXTENDED_READ_ONLY_QUERIES = [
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
]

READ_ONLY_QUERIES = frozenset(DEFAULT_STATUS_QUERIES + EXTENDED_READ_ONLY_QUERIES)
MODBUS_SNAPSHOT_QUERIES = [
    "SoftwareVersion?",
    "Reference?",
    "SerialNumber?",
    "Error?",
    "State?",
    "Initialized?",
    "KitCom?",
    "FM?",
    "BT?",
    "ModbusAddr?",
    "ModbusP?",
    "ModbusB?",
    "ModbusSB?",
    "ModbusEMA?",
    "ModbusDLMA?",
]
KITCOM_MODBUS_WRITE_CONFIRM = "KITCOM_MODBUS_WRITE"
KITCOM_MODBUS_ROLLBACK_CONFIRM = "KITCOM_MODBUS_ROLLBACK"
KITCOM_CURRENT_WRITE_CONFIRM = "KITCOM_CURRENT_WRITE"
KITCOM_AUTH_WRITE_CONFIRM = "KITCOM_AUTH_WRITE"
KITCOM_RESET_CONFIRM = "KITCOM_RESET_WRITE"
KITCOM_MODE_WRITE_CONFIRM = "KITCOM_MODE_WRITE"
KITCOM_CURRENT_SNAPSHOT_QUERIES = [
    "State?",
    "CC?",
    "CCS?",
    "CCEl?",
]
# Refresh optional diagnostics in small batches, prioritizing station faults.
KITCOM_SLOW_SNAPSHOT_QUERIES = [
    "Error?",
    "FM?",
    "BT?",
    "Initialized?",
    "ModbusAddr?",
    "ModbusP?",
    "ModbusB?",
    "ModbusSB?",
    # ModbusEMA?/ModbusDLMA? confermati responsivi live (read-only, 2026-07-09:
    # ModbusEMA:0 / ModbusDLMA:0) su firmware scheda V01.18.10. Attivazione
    # meter energia / dynamic load management, diagnostici a bassa frequenza.
    "ModbusEMA?",
    "ModbusDLMA?",
]
KITCOM_SLOW_SNAPSHOT_TTL_S = 600.0
KITCOM_DIAGNOSTIC_BUDGET_S = 0.8
KITCOM_MAX_AGE_S = 15.0
KITCOM_CURRENT_WRITE_COMMANDS = frozenset({"CC", "CCS", "CCEl"})
KITCOM_RESET_COMMAND = "Reset"
KITCOM_MODE_VALUES = {
    "permanent": 1,
    "direct": 1,
    "modbus": 5,
    "hphc": 2,
    "hp_hc": 2,
    "eco": 2,
    "planning": 4,
    "planningmode": 4,
}
_WRITE_RANGES = {
    "ModbusAddr": (1, 254),
    "ModbusP": (0, 2),
    "ModbusB": (0, 7),
    "ModbusSB": (0, 1),
    "ModbusEMA": (0, 1),
    "ModbusDLMA": (0, 1),
    "FM": (1, 6),
    "BT": (0, 1),
    "RFIDA": (0, 1),
}
_RAW_WRITE_COMMANDS = frozenset({
    "RFIDENOK",
    "RFIDEOK",
    "RFIDUMNOK",
    "RFIDUMOK",
    # Charge authorisation (native firmware ComPortUSB.dataBaseControlAndAction
    # case 1602): CAUOK = authorise/start charge, CAUNOK = de-authorise/stop.
    # NON gated dal FunctionningMode (a differenza di BTOK/BTNOK, saltati in
    # FM:5/6), quindi valido anche in Modbus. E' il comando corretto per il
    # nostro backend, non RFIDA (OCPP-only) ne' BTOK.
    "CAUOK",
    "CAUNOK",
})
_ALLOWED_FM_WRITE_VALUES = {1, 2, 4, 5}
_KITCOM_SERIAL_LOCK = threading.Lock()
_KITCOM_LOCK_TIMEOUT_S = 10.0
_KITCOM_STOP_REQUEST_LOCK = threading.Lock()
_KITCOM_STOP_PENDING = threading.Event()
_KITCOM_STOP_REQUESTS = 0
_KITCOM_ACTUATION_GENERATION = 0
_KITCOM_PREPARED_START_TTL_S = 30.0

_STATE_LABELS = {
    "A": "available_no_ev",
    "B": "ev_connected_ready",
    "C": "charging",
    "D": "ventilation_required",
    "E": "charging",
    "S": "standby_or_stopped",
    # Osservato live 2026-07-09 con EV collegata e carica ferma (plug on,
    # instant 0 A): etichetta euristica finche' non validato in altri scenari.
    "J": "ev_connected_waiting",
}

# Famiglie di stato dedotte dal firmware Legrand decompilato
# (chargepoint/SerialEventHandler.java): A/S = nessuna EV; B..J = connettore
# ingaggiato (tipo 1: B,C,D,E,I,J; tipo 2: F,G,H). X=reboot, Z=errore -> ignoti.
KITCOM_DISCONNECTED_STATES = frozenset({"A", "S"})
KITCOM_CONNECTED_STATES = frozenset({"B", "C", "D", "E", "F", "G", "H", "I", "J"})


def kitcom_ev_connected(state_value: Any) -> bool | None:
    """True se lo stato KitCom indica EV/cavo ingaggiato, False se libero,
    None se lo stato e' sconosciuto/ambiguo (reboot, errore, vuoto)."""
    state = str(state_value or "").strip().upper()
    if state in KITCOM_DISCONNECTED_STATES:
        return False
    if state in KITCOM_CONNECTED_STATES:
        return True
    return None
_FM_LABELS = {
    1: "permanent",
    2: "hp_hc",
    4: "planning",
    5: "modbus",
    6: "ocpp",
}
_MODBUS_PARITY_LABELS = {
    0: "none",
    1: "even",
    2: "odd",
}
_MODBUS_BAUD_LABELS = {
    0: "2400",
    1: "4800",
    2: "9600",
    3: "19200",
    4: "38400",
    5: "57600",
    6: "74880",
    7: "115200",
}


class KitComError(RuntimeError):
    pass


def _register_stop_request() -> None:
    global _KITCOM_STOP_REQUESTS, _KITCOM_ACTUATION_GENERATION
    with _KITCOM_STOP_REQUEST_LOCK:
        _KITCOM_STOP_REQUESTS += 1
        _KITCOM_ACTUATION_GENERATION += 1
        _KITCOM_STOP_PENDING.set()


def _release_stop_request() -> None:
    global _KITCOM_STOP_REQUESTS
    with _KITCOM_STOP_REQUEST_LOCK:
        _KITCOM_STOP_REQUESTS -= 1
        if _KITCOM_STOP_REQUESTS == 0:
            _KITCOM_STOP_PENDING.clear()


class _LockedSerialHandle:
    def __init__(self, handle: Any, lock: threading.Lock, *, priority_stop: bool = False) -> None:
        self._handle = handle
        self._lock = lock
        self._priority_stop = priority_stop
        self._closed = False
        self._rx_tail = bytearray()
        self._carried_line = ""

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self._handle, "close", None)
            if callable(close):
                close()
        finally:
            self._lock.release()
            if self._priority_stop:
                _release_stop_request()


def _snake_case(name: str) -> str:
    acronyms = {
        "FM": "fm",
        "BT": "bt",
        "CCS": "ccs",
        "CCEl": "ccel",
        "CC": "cc",
        "ModbusSB": "modbus_sb",
        "ModbusEMA": "modbus_ema",
        "ModbusDLMA": "modbus_dlma",
    }
    if name in acronyms:
        return acronyms[name]
    if name.startswith("CC"):
        return name.lower()
    name = re.sub(r"(?<!^)(?=[A-Z])", "_", name).replace("-", "_")
    return name.lower()


KITCOM_DIAGNOSTIC_FIELDS = frozenset(_snake_case(q.rstrip("?")) for q in KITCOM_SLOW_SNAPSHOT_QUERIES)


def _parse_int_or_none(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _parse_float_or_none(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def decode_kitcom_values(values: dict[str, Any] | None) -> dict[str, Any]:
    values = values or {}
    state = str(values.get("state") or "").strip()
    fm = _parse_int_or_none(values.get("fm"))
    bt = _parse_int_or_none(values.get("bt"))
    initialized = _parse_int_or_none(values.get("initialized"))
    kitcom = _parse_int_or_none(values.get("kit_com") if "kit_com" in values else values.get("kitcom"))
    modbus_p = _parse_int_or_none(values.get("modbus_p"))
    modbus_b = _parse_int_or_none(values.get("modbus_b"))
    modbus_sb = _parse_int_or_none(values.get("modbus_sb"))
    modbus_ema = _parse_int_or_none(values.get("modbus_ema"))
    modbus_dlma = _parse_int_or_none(values.get("modbus_dlma"))
    error = str(values.get("error") or "").strip()

    # Famiglia corrente (KitCom). Etichette confermate dai literal firmware
    # (SerialEventHandler): CC=setpoint richiesto/applicato, CCS=max current
    # station, CCEl=max current Eliot (cap installazione/cloud), CCCa=max
    # current cable, CCI=corrente istantanea misurata. Il clamp finale fra i
    # cap e' lato microcontroller (osservato empiricamente, NON implementato
    # nel Java KitCom): qui esponiamo solo il minimo coerente dei cap presenti
    # come stima read-only.
    cc = _parse_int_or_none(values.get("cc"))
    ccs = _parse_int_or_none(values.get("ccs"))
    ccel = _parse_int_or_none(values.get("ccel"))
    ccca = _parse_int_or_none(values.get("ccca"))
    cci = _parse_float_or_none(values.get("cci"))
    _present_caps = [value for value in (cc, ccs, ccel, ccca) if value is not None]
    effective_cap_a = min(_present_caps) if _present_caps else None

    decoded: dict[str, Any] = {
        "state": {
            "raw": state or None,
            "label": _STATE_LABELS.get(state, "unknown" if state else None),
            "heuristic": True,
        },
        "fm": {
            "raw": fm,
            "label": _FM_LABELS.get(fm, "unknown" if fm is not None else None),
            "kitcom_mode": True,
        },
        "bt": {
            "raw": bt,
            "label": "enabled" if bt == 1 else "disabled" if bt == 0 else "unknown" if bt is not None else None,
        },
        "initialized": {
            "raw": initialized,
            # Firmware SerialEventHandler.java:207: Initialized:1 innesca il
            # provisioning di primo avvio (reset credenziali web, IP statico,
            # RestartEth.sh); Initialized:0 = regime operativo normale.
            "operational": initialized == 0 if initialized is not None else None,
            "provisioning": initialized == 1 if initialized is not None else None,
            "label": (
                "operational"
                if initialized == 0
                else "provisioning"
                if initialized == 1
                else "unknown"
                if initialized is not None
                else None
            ),
            # DEPRECATO: semantica storica invertita e fuorviante (ready==1
            # indicava il provisioning, non l'operativita'). Mantenuto invariato
            # solo per retrocompatibilita' con la UI web esistente
            # (web/app.js). I nuovi consumatori devono usare
            # operational/provisioning/label.
            "ready": initialized == 1 if initialized is not None else None,
        },
        "kitcom": {
            "raw": kitcom,
            "present": kitcom == 1 if kitcom is not None else None,
        },
        "modbus": {
            "address": _parse_int_or_none(values.get("modbus_addr")),
            "parity": modbus_p,
            "parity_label": _MODBUS_PARITY_LABELS.get(modbus_p),
            "baudrate_code": modbus_b,
            "baudrate_label": _MODBUS_BAUD_LABELS.get(modbus_b),
            "stop_bit": modbus_sb,
            "stop_bit_label": "1" if modbus_sb == 0 else "2" if modbus_sb == 1 else None,
            "energy_meter_enabled": modbus_ema == 1 if modbus_ema is not None else None,
            "dlm_enabled": modbus_dlma == 1 if modbus_dlma is not None else None,
        },
        "current": {
            "requested_a": cc,
            "station_max_a": ccs,
            "eliot_max_a": ccel,
            "cable_max_a": ccca,
            "measured_a": cci,
            "effective_cap_a": effective_cap_a,
        },
        "error": {
            "raw": error or None,
            "label": "none" if error in {"", "0", "00", "None", "none"} else error or None,
        },
    }
    return decoded


def parse_response_line(line: str) -> tuple[str, str] | None:
    clean = line.strip()
    if not clean or ":" not in clean:
        return None
    match = re.search(r"([A-Za-z][A-Za-z0-9]*):([^\s]+)", clean)
    if not match:
        return None
    return match.group(1).strip(), match.group(2).strip()


def parse_response_values(line: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for key, value in re.findall(r"([A-Za-z][A-Za-z0-9]*):([^\s]+)", line.strip()):
        values[_snake_case(key)] = value.strip()
    return values


def _matches_ack(lines: list[str], field: str, expected: str, *, required: bool = True) -> bool:
    """Validate all wire tokens before a last-value-wins snapshot can hide a refusal."""
    accepted = {expected}
    if field in KITCOM_CURRENT_WRITE_COMMANDS:
        # Some firmware replies CC:8 to CC:08. Decimal or signed values are invalid.
        accepted.update((str(int(expected)), f"{int(expected):02d}"))
    seen = False
    for line in lines:
        for token in line.split():
            key, sep, value = token.partition(":")
            if not sep or not value or ":" in value:
                return False
            if key.upper() in {"NAK", "NACK", "NOK", "FAIL", "ERR"} or value.upper() in {
                "NAK", "NACK", "NOK", "FAIL", "ERR", "ERROR"
            }:
                return False
            if key.lower() == "error" and value.lower() not in {"0", "00", "none"}:
                return False
            if key == field:
                if value not in accepted:
                    return False
                seen = True
    return seen or not required


def kitcom_current_readback(snapshot: dict[str, Any], field: str, expected: str) -> bool | None:
    """True for dedicated proof, None for silence, False for a veto."""
    queries = snapshot.get("queries") or {}
    dedicated = queries.get(field + "?")
    if not dedicated or not isinstance(dedicated.get("raw"), list):
        return False
    state = (snapshot.get("values") or {}).get("state")
    # A late frame or another fast query can veto a change, never prove it.
    for query in KITCOM_CURRENT_SNAPSHOT_QUERIES:
        result = queries.get(query, {})
        lines = list(result.get("raw") or [])
        if result.get("carried"):
            lines.append(result["carried"])
        if not _matches_ack(lines, field, expected, required=False):
            return False
        if state and not _matches_ack(lines, "State", state, required=False):
            return False
    if snapshot.get("unfinished"):
        return False
    return True if _matches_ack(dedicated["raw"], field, expected) else None


def normalize_read_only_query(query: str) -> str:
    clean = query.strip().rstrip("\r\n")
    if not clean.endswith("?"):
        raise ValueError("KitCom query must be read-only and end with '?'")
    if clean not in READ_ONLY_QUERIES:
        allowed = ", ".join(sorted(READ_ONLY_QUERIES))
        raise ValueError(f"Unsupported KitCom read-only query. Allowed: {allowed}")
    return clean


def _coerce_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if number < minimum or number > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return number


def normalize_guarded_write_command(command: str) -> str:
    clean = command.strip().rstrip("\r\n")
    if "\r" in clean or "\n" in clean:
        raise ValueError("KitCom write command cannot contain line breaks")
    if clean.endswith("?"):
        raise ValueError("KitCom write command cannot be a read-only query")
    if clean in _RAW_WRITE_COMMANDS:
        return clean
    match = re.fullmatch(r"([A-Za-z0-9]+):([0-9]+)", clean)
    if not match:
        raise ValueError("Unsupported KitCom write command format")
    key, raw_value = match.groups()
    if key not in _WRITE_RANGES:
        raise ValueError(f"Unsupported KitCom write command: {key}")
    minimum, maximum = _WRITE_RANGES[key]
    value = _coerce_int(raw_value, key, minimum, maximum)
    if key == "FM" and value not in _ALLOWED_FM_WRITE_VALUES:
        allowed = ", ".join(f"FM:{value}" for value in sorted(_ALLOWED_FM_WRITE_VALUES))
        raise ValueError(f"Only these KitCom modes are allowed: {allowed}")
    return f"{key}:{value}"


def normalize_reset_command(command: str) -> str:
    clean = command.strip().rstrip("\r\n")
    if clean != KITCOM_RESET_COMMAND:
        raise ValueError("Only the exact KitCom Reset command is allowed")
    return clean


def normalize_kitcom_mode(value: Any) -> tuple[str, int]:
    clean = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if clean.isdigit():
        numeric = int(clean)
        if numeric not in _ALLOWED_FM_WRITE_VALUES:
            raise ValueError("Unsupported KitCom mode number")
        label = _FM_LABELS.get(numeric, str(numeric))
        return label, numeric
    compact = clean.replace("_", "")
    if clean in KITCOM_MODE_VALUES:
        numeric = KITCOM_MODE_VALUES[clean]
    elif compact in KITCOM_MODE_VALUES:
        numeric = KITCOM_MODE_VALUES[compact]
    else:
        allowed = ", ".join(sorted(KITCOM_MODE_VALUES))
        raise ValueError(f"Unsupported KitCom mode. Allowed: {allowed}")
    return _FM_LABELS.get(numeric, clean), numeric


def normalize_current_write_command(name: str, amps: Any) -> str:
    clean_name = str(name or "CCS").strip()
    if clean_name not in KITCOM_CURRENT_WRITE_COMMANDS:
        allowed = ", ".join(sorted(KITCOM_CURRENT_WRITE_COMMANDS))
        raise ValueError(f"Unsupported KitCom current command: {clean_name}. Allowed: {allowed}")
    value = _coerce_int(amps, "amps", 8, 32)
    return f"{clean_name}:{value:02d}"


def _default_serial_factory(port: str, baudrate: int, timeout: float, write_timeout: float) -> Any:
    try:
        import serial  # type: ignore[import-not-found]
    except ImportError as exc:
        raise KitComError("pyserial is not installed") from exc
    return serial.Serial(port=port, baudrate=baudrate, timeout=timeout, write_timeout=write_timeout)


def _port_exists(port: str) -> bool:
    if not port:
        return False
    # Let pyserial handle Windows COM ports and non-filesystem serial URLs.
    if re.fullmatch(r"COM\d+", port, flags=re.IGNORECASE) or "://" in port:
        return True
    return Path(port).exists()


class KitComClient:
    def __init__(
        self,
        port: str,
        baudrate: int = DEFAULT_KITCOM_BAUDRATE,
        timeout_s: float = 0.8,
        serial_factory: Callable[[str, int, float, float], Any] | None = None,
    ) -> None:
        self.port = port
        self.baudrate = int(baudrate)
        self.timeout_s = float(timeout_s)
        self._serial_factory = serial_factory or _default_serial_factory

    def _open(self, *, priority_stop: bool = False) -> Any:
        if priority_stop:
            _register_stop_request()
        acquired = False
        try:
            if not priority_stop and _KITCOM_STOP_PENDING.is_set():
                raise KitComError("KitCom operation interrupted for pending stop")
            acquired = _KITCOM_SERIAL_LOCK.acquire(timeout=max(_KITCOM_LOCK_TIMEOUT_S, self.timeout_s))
            if not acquired:
                raise KitComError("KitCom serial busy")
            # A normal caller may already have been waiting when stop arrived.
            if not priority_stop and _KITCOM_STOP_PENDING.is_set():
                raise KitComError("KitCom operation interrupted for pending stop")
            handle = self._serial_factory(self.port, self.baudrate, min(self.timeout_s, 0.2), self.timeout_s)
            return _LockedSerialHandle(handle, _KITCOM_SERIAL_LOCK, priority_stop=priority_stop)
        except Exception:
            if acquired:
                _KITCOM_SERIAL_LOCK.release()
            if priority_stop:
                _release_stop_request()
            raise

    @staticmethod
    def _write_line(
        handle: Any,
        line: str,
        *,
        pre_write: Callable[[], dict[str, Any] | None] | None = None,
    ) -> None:
        global _KITCOM_ACTUATION_GENERATION
        # Cooperate between complete frames: never close another transaction's
        # handle or bypass its mutex. The owner unwinds through its finally.
        with _KITCOM_STOP_REQUEST_LOCK:
            if _KITCOM_STOP_PENDING.is_set() and not getattr(handle, "_priority_stop", False):
                raise KitComError("KitCom operation interrupted for pending stop")
            if pre_write is not None:
                rejection = pre_write()
                if rejection is not None:
                    raise KitComError(str(rejection.get("error") or rejection.get("reason") or "KitCom write admission rejected"))
            if line != KITCOM_HANDSHAKE and not line.endswith("?"):
                # Invalidate prepared starts even if this write later fails.
                _KITCOM_ACTUATION_GENERATION += 1
                handle._actuation_generation = _KITCOM_ACTUATION_GENERATION
                handle._actuation_monotonic = time.monotonic()
            handle.write((line.rstrip("\r\n") + "\r").encode("ascii"))
        flush = getattr(handle, "flush", None)
        if callable(flush):
            flush()

    @staticmethod
    def _reset_input(handle: Any) -> None:
        handle._rx_tail = bytearray()
        handle._carried_line = ""
        reset = getattr(handle, "reset_input_buffer", None)
        if callable(reset):
            reset()

    def _read_lines(self, handle: Any, timeout_s: float | None = None) -> list[str]:
        deadline = time.monotonic() + float(timeout_s if timeout_s is not None else self.timeout_s)
        # A timeout is not a delimiter. Keep the tail only on this open port.
        buffer = handle._rx_tail
        carried = bool(buffer)
        handle._carried_line = ""
        lines: list[str] = []
        # Finish at most the current line if bytes are already arriving.
        # Never wait an extra timeout or delay a pending stop.
        while True:
            now = time.monotonic()
            if now >= deadline and (not buffer or now >= deadline + 0.03
                                    or _KITCOM_STOP_PENDING.is_set() or not getattr(handle, "in_waiting", 0)):
                break
            chunk = handle.read(1)
            if not chunk:
                time.sleep(0.01)
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", "replace")
            byte = chunk[0]
            if byte in (10, 13):
                if buffer:
                    line = ("<overlong>" if len(buffer) > 4096
                            else buffer.decode("utf-8", "replace").strip())
                    # Bytes received before this request cannot acknowledge it.
                    if carried:
                        handle._carried_line = line
                    elif line:
                        lines.append(line)
                    carried = False
                    buffer.clear()
                continue
            # Keep one byte over the limit as a marker until the delimiter.
            if len(buffer) <= 4096:
                buffer.append(byte)
        return lines

    def handshake(self, handle: Any) -> list[str]:
        self._reset_input(handle)
        self._write_line(handle, KITCOM_HANDSHAKE)
        return self._read_lines(handle, timeout_s=max(self.timeout_s, 0.5))

    def query_on_open_handle(self, handle: Any, query: str) -> dict[str, Any]:
        normalized = normalize_read_only_query(query)
        self._write_line(handle, normalized)
        lines = self._read_lines(handle)
        values: dict[str, str] = {}
        for line in lines:
            values.update(parse_response_values(line))
        return {
            "ok": bool(values),
            "query": normalized,
            "raw": lines,
            **({"carried": handle._carried_line} if handle._carried_line else {}),
            "values": values,
        }

    def snapshot_on_open_handle(self, handle: Any, queries: list[str] | None = None) -> dict[str, Any]:
        selected = queries or list(MODBUS_SNAPSHOT_QUERIES)
        payload: dict[str, Any] = {
            "ok": False,
            "source": "kitcom_usb",
            "read_only": True,
            "write": False,
            "queries": {},
            "values": {},
            "ts": time.time(),
        }
        prior_tail = bool(handle._rx_tail)
        for query in selected:
            result = self.query_on_open_handle(handle, query)
            if result.get("carried"):
                # Only standalone unsolicited CCI may span two questions.
                # Never credit a draw begun before this snapshot / write.
                match = re.fullmatch(r"CCI:([0-9]+(?:\.[0-9]+)?)", result["carried"])
                if match and not prior_tail:
                    result["values"].setdefault("cci", match.group(1))
                prior_tail = False
            payload["queries"][query] = result
            payload["values"].update(result.get("values") or {})
        if handle._rx_tail:
            payload["unfinished"] = handle._rx_tail.decode("utf-8", "replace")
        # A late frame received during CCS? or an optional diagnostic must
        # never replace State? or CC?, or make a missing readback look valid.
        # CCI has no query of its own. Only accept it from the fast poll.
        if "State?" in selected and "CC?" in selected:
            values = payload["values"]
            for field in ("State", "CC", "CCS", "CCEl"):
                result = payload["queries"].get(field + "?")
                if result is None:
                    continue
                key = _snake_case(field)
                values.pop(key, None)
                value = result["values"].get(key)
                if field != "State" and not re.fullmatch(r"[0-9]{1,2}", value or ""):
                    continue
                if value and _matches_ack(result["raw"], field, value) and all(
                    _matches_ack([item["carried"]], field, value, required=False)
                    for item in payload["queries"].values() if item.get("carried")
                ):
                    values[key] = value
            values.pop("cci", None)
            for query in KITCOM_CURRENT_SNAPSHOT_QUERIES:
                fast = payload["queries"].get(query, {}).get("values", {})
                if "cci" in fast:
                    values["cci"] = fast["cci"]
        payload["ok"] = bool(payload["values"])
        payload["decoded"] = decode_kitcom_values(payload["values"])
        return payload

    def write_command_on_open_handle(
        self,
        handle: Any,
        command: str,
        *,
        pre_write: Callable[[], dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        normalized = normalize_guarded_write_command(command)
        self._write_line(handle, normalized, pre_write=pre_write)
        lines = self._read_lines(handle, timeout_s=max(self.timeout_s, 0.5))
        values: dict[str, str] = {}
        for line in lines:
            values.update(parse_response_values(line))
        if normalized in {"CAUOK", "CAUNOK"}:
            acknowledged = not handle._rx_tail and _matches_ack(lines, "CAU", "1" if normalized == "CAUOK" else "0")
        else:
            acknowledged = bool(lines)
        return {
            "ok": acknowledged,
            "command": normalized,
            "raw": lines,
            "values": values,
        }

    def write_reset_command_on_open_handle(self, handle: Any, command: str = KITCOM_RESET_COMMAND) -> dict[str, Any]:
        normalized = normalize_reset_command(command)
        self._write_line(handle, normalized)
        lines = self._read_lines(handle, timeout_s=max(self.timeout_s, 0.5))
        values: dict[str, str] = {}
        for line in lines:
            values.update(parse_response_values(line))
        return {
            "ok": True,
            "command": normalized,
            "raw": lines,
            "response_seen": bool(lines),
            "values": values,
        }

    def write_current_command_on_open_handle(
        self,
        handle: Any,
        command: str,
        *,
        pre_write: Callable[[], dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        match = re.fullmatch(r"(CC|CCS|CCEl):([0-9]+)", command.strip().rstrip("\r\n"))
        if not match:
            raise ValueError("Unsupported KitCom current write command format")
        normalized = normalize_current_write_command(match.group(1), match.group(2))
        self._write_line(handle, normalized, pre_write=pre_write)
        lines = self._read_lines(handle, timeout_s=max(self.timeout_s, 0.5))
        values: dict[str, str] = {}
        for line in lines:
            values.update(parse_response_values(line))
        field, target = normalized.split(":")
        return {
            "ok": not handle._rx_tail and _matches_ack(lines, field, target),
            "command": normalized,
            "raw": lines,
            "values": values,
        }

    def query(self, query: str) -> dict[str, Any]:
        if not self.port:
            raise KitComError("KitCom port is not configured")
        if not _port_exists(self.port):
            raise KitComError(f"KitCom port not found: {self.port}")
        handle = self._open()
        try:
            handshake_lines = self.handshake(handle)
            result = self.query_on_open_handle(handle, query)
            result["handshake_raw"] = handshake_lines
            result["port"] = self.port
            result["baudrate"] = self.baudrate
            return result
        finally:
            close = getattr(handle, "close", None)
            if callable(close):
                close()


class KitComStatusService:
    def __init__(
        self,
        port: str | None = None,
        timeout_s: float = 0.8,
        baudrate: int = DEFAULT_KITCOM_BAUDRATE,
        serial_factory: Callable[[str, int, float, float], Any] | None = None,
        current_admission: Callable[[int, str, dict[str, Any]], dict[str, Any] | None] | None = None,
        authorization_admission: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> None:
        self.port = port if port is not None else os.environ.get("EVCHARGE_KITCOM_PORT", DEFAULT_KITCOM_PORT)
        self.timeout_s = float(os.environ.get("EVCHARGE_KITCOM_TIMEOUT", timeout_s))
        self.baudrate = int(os.environ.get("EVCHARGE_KITCOM_BAUDRATE", baudrate))
        self._serial_factory = serial_factory
        # Called under the serial and stop-request locks: cached checks only,
        # without I/O or acquisition of the Smart Controller's state lock.
        self.current_admission = current_admission
        self.authorization_admission = authorization_admission
        self._prepared_start_local = threading.local()
        self._last_success_ts: float | None = None
        self._last_error: str | None = None
        # Per-query poll timestamp and reply. A missing optional reply consumes
        # its turn without retaining the previous value or starving later fields.
        self._diagnostics: dict[str, tuple[float, str | None]] = {}

    def _base_status(self) -> dict[str, Any]:
        now = time.time()
        freshness = None if self._last_success_ts is None else max(0.0, now - self._last_success_ts)
        return {
            "ok": False,
            "source": "kitcom_usb",
            "read_only": True,
            "configured": bool(self.port),
            "port": self.port,
            "port_exists": _port_exists(self.port),
            "baudrate": self.baudrate,
            "handshake": KITCOM_HANDSHAKE,
            "connected": False,
            "read_ok": False,
            "values": {},
            "queries": {},
            "last_successful_read_ts": self._last_success_ts,
            "freshness_s": freshness,
            "last_error": self._last_error,
            "ts": now,
        }

    def status(self, queries: list[str] | None = None) -> dict[str, Any]:
        payload = self._base_status()
        if not self.port:
            payload["last_error"] = "KitCom port is not configured"
            return payload
        if not payload["port_exists"]:
            payload["last_error"] = f"KitCom port not found: {self.port}"
            self._last_error = payload["last_error"]
            return payload

        client = KitComClient(
            self.port,
            baudrate=self.baudrate,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        handle = None
        try:
            handle = client._open()
            payload["connected"] = True
            payload["handshake_raw"] = client.handshake(handle)
            selected = queries or list(DEFAULT_STATUS_QUERIES)
            for query in selected:
                result = client.query_on_open_handle(handle, query)
                payload["queries"][query] = result
                payload["values"].update(result.get("values") or {})
            payload["read_ok"] = bool(payload["values"])
            payload["decoded"] = decode_kitcom_values(payload["values"])
            payload["ok"] = payload["connected"] and payload["read_ok"]
            if payload["ok"]:
                self._last_success_ts = time.time()
                self._last_error = None
                payload["last_successful_read_ts"] = self._last_success_ts
                payload["freshness_s"] = 0.0
                payload["last_error"] = None
            return payload
        except Exception as exc:
            self._last_error = str(exc)
            payload["last_error"] = self._last_error
            return payload
        finally:
            if handle is not None:
                close = getattr(handle, "close", None)
                if callable(close):
                    close()

    def modbus_snapshot(self) -> dict[str, Any]:
        payload = self._base_status()
        payload.update(
            {
                "operation": "kitcom_modbus_snapshot",
                "read_only": True,
                "write": False,
                "guarded_write": False,
                "queries": {},
                "values": {},
            }
        )
        if not self.port:
            payload["last_error"] = "KitCom port is not configured"
            return payload
        if not payload["port_exists"]:
            payload["last_error"] = f"KitCom port not found: {self.port}"
            self._last_error = payload["last_error"]
            return payload
        client = KitComClient(
            self.port,
            baudrate=self.baudrate,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        handle = None
        try:
            handle = client._open()
            payload["connected"] = True
            payload["handshake_raw"] = client.handshake(handle)
            snapshot = client.snapshot_on_open_handle(handle)
            payload["queries"] = snapshot["queries"]
            payload["values"] = snapshot["values"]
            payload["decoded"] = snapshot.get("decoded") or decode_kitcom_values(payload["values"])
            payload["read_ok"] = bool(payload["values"])
            payload["ok"] = payload["read_ok"]
            if payload["ok"]:
                self._last_success_ts = time.time()
                self._last_error = None
                payload["last_successful_read_ts"] = self._last_success_ts
                payload["freshness_s"] = 0.0
                payload["last_error"] = None
            return payload
        except Exception as exc:
            self._last_error = str(exc)
            payload["last_error"] = self._last_error
            return payload
        finally:
            if handle is not None:
                close = getattr(handle, "close", None)
                if callable(close):
                    close()

    def current_snapshot(self) -> dict[str, Any]:
        payload = self._base_status()
        payload.update(
            {
                "operation": "kitcom_current_snapshot",
                "freshness_s": None,
                "read_only": True,
                "write": False,
                "guarded_write": False,
                "queries": {},
                "values": {},
            }
        )
        if not self.port:
            payload["last_error"] = "KitCom port is not configured"
            return payload
        if not payload["port_exists"]:
            payload["last_error"] = f"KitCom port not found: {self.port}"
            self._last_error = payload["last_error"]
            return payload
        client = KitComClient(
            self.port,
            baudrate=self.baudrate,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        handle = None
        try:
            handle = client._open()
            payload["connected"] = True
            payload["handshake_raw"] = client.handshake(handle)
            # At 0.8 s per query the full diagnostic sweep adds 8 s to a
            # 10 s control cycle, expiring the previous 15 s USB observation.
            # Always poll all current fields. Budget only the optional tail,
            # inside the serial lock and after any earlier mode change/reset.
            now = time.time()
            self._diagnostics = {
                q: entry for q, entry in self._diagnostics.items()
                if 0 <= now - entry[0] < KITCOM_SLOW_SNAPSHOT_TTL_S
            }
            slots = max(1, int(KITCOM_DIAGNOSTIC_BUDGET_S / self.timeout_s)) if self.timeout_s > 0 else 0
            due = [q for q in KITCOM_SLOW_SNAPSHOT_QUERIES if q not in self._diagnostics][:slots]
            queries = KITCOM_CURRENT_SNAPSHOT_QUERIES + due
            snapshot = client.snapshot_on_open_handle(handle, queries)
            # Time of the actual poll, excluding time queued for the serial lock.
            payload["ts"] = snapshot["ts"]
            payload["actuation_generation"] = _KITCOM_ACTUATION_GENERATION
            if "unfinished" in snapshot:
                payload["unfinished"] = snapshot["unfinished"]
            payload["queries"] = snapshot["queries"]
            # The first measurements age while later queries are still on
            # the wire. Never label an overdue poll as a fresh USB reading.
            elapsed = time.time() - snapshot["ts"]
            if snapshot["ts"] > 0 and elapsed >= 0:
                payload["freshness_s"] = elapsed
            if payload["freshness_s"] is None or elapsed > KITCOM_MAX_AGE_S:
                self._last_error = "expired or invalid current snapshot timestamp"
                payload["last_error"] = self._last_error
                return payload
            fresh_values = snapshot["values"] or {}
            # A field may have expired while the USB port was busy. Never
            # advance another field's age, nor cache State, CC, caps or CCI.
            now = time.time()
            cached = {
                _snake_case(q.rstrip("?")): value for q, (stamp, value) in self._diagnostics.items()
                if value is not None and 0 <= now - stamp < KITCOM_SLOW_SNAPSHOT_TTL_S
            }
            payload["values"] = {**cached, **fresh_values}
            payload["decoded"] = decode_kitcom_values(payload["values"])
            state_valid = kitcom_ev_connected(fresh_values.get("state")) is not None
            current = _parse_int_or_none(fresh_values.get("cc"))
            if state_valid and current is not None and 8 <= current <= 32:
                for query in due:
                    key = _snake_case(query.rstrip("?"))
                    value = snapshot["queries"][query]["values"].get(key)
                    self._diagnostics[query] = (snapshot["ts"], value)
                payload["read_ok"] = payload["ok"] = True
                # A post-write snapshot may carry the diagnostics as a group.
                # Preserve the oldest field's age to avoid extending any TTL.
                payload["diagnostics_ts"] = min(
                    (stamp for stamp, value in self._diagnostics.values()
                     if value is not None and 0 <= now - stamp < KITCOM_SLOW_SNAPSHOT_TTL_S),
                    default=None,
                )
                self._last_success_ts = snapshot["ts"]
                self._last_error = None
                payload["last_successful_read_ts"] = self._last_success_ts
                payload["last_error"] = None
            else:
                self._last_error = "incomplete current snapshot: valid fresh State and CC required"
                payload["last_error"] = self._last_error
            return payload
        except Exception as exc:
            self._last_error = str(exc)
            payload["last_error"] = self._last_error
            return payload
        finally:
            if handle is not None:
                close = getattr(handle, "close", None)
                if callable(close):
                    close()

    def set_current(
        self,
        *,
        amps: Any,
        command: str = "CCS",
        dry_run: bool = True,
        confirm: str = "",
        source: str = "MANUAL",
        reason: str = "kitcom_current_set",
    ) -> dict[str, Any]:
        planned_command = normalize_current_write_command(command, amps)
        payload: dict[str, Any] = {
            "ok": False,
            "source": "kitcom_usb",
            "operation": "kitcom_current_set",
            "read_only": False,
            "write": not dry_run,
            "guarded_write": True,
            "dry_run": bool(dry_run),
            "required_confirm": KITCOM_CURRENT_WRITE_CONFIRM,
            "confirm_ok": confirm == KITCOM_CURRENT_WRITE_CONFIRM,
            "command_source": source or "MANUAL",
            "reason": reason or "kitcom_current_set",
            "planned_command": planned_command,
            "writes": [],
            "before": None,
            "after": None,
            "warnings": [],
            "port": self.port,
            "baudrate": self.baudrate,
            "ts": time.time(),
        }
        if not self.port:
            payload["last_error"] = "KitCom port is not configured"
            return payload
        if not _port_exists(self.port):
            payload["last_error"] = f"KitCom port not found: {self.port}"
            self._last_error = payload["last_error"]
            return payload
        if not dry_run and confirm != KITCOM_CURRENT_WRITE_CONFIRM:
            payload["last_error"] = f"live KitCom current write requires confirm='{KITCOM_CURRENT_WRITE_CONFIRM}'"
            return payload

        client = KitComClient(
            self.port,
            baudrate=self.baudrate,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        handle = None
        try:
            handle = client._open()
            payload["connected"] = True
            payload["handshake_raw"] = client.handshake(handle)
            payload["before"] = client.snapshot_on_open_handle(handle, KITCOM_CURRENT_SNAPSHOT_QUERIES)
            if dry_run:
                payload["ok"] = True
                return payload
            admission = self.current_admission
            result = client.write_current_command_on_open_handle(
                handle,
                planned_command,
                pre_write=(lambda: admission(int(amps), command, payload["before"])) if admission else None,
            )
            payload["writes"].append(result)
            if not result.get("ok"):
                payload["warnings"].append(f"current not acknowledged: expected {planned_command}")
            payload["after"] = client.snapshot_on_open_handle(handle, KITCOM_CURRENT_SNAPSHOT_QUERIES)
            payload["ok"] = bool(result.get("ok"))
            # While active, a matching CC reply alone could be a serial echo.
            # Use the dedicated query, never a value merged from unrelated frames.
            field, target = planned_command.split(":")
            active = any(payload[phase]["queries"]["State?"]["values"].get("state") in {"C", "E"}
                         for phase in ("before", "after"))
            if payload["ok"] and active:
                # Fail closed if a pending stop or serial error interrupts verification.
                payload["ok"] = False
                after = payload["after"]
                confirmed = kitcom_current_readback(after, field, target)
                if confirmed is None:
                    # Preserve the first observation. Retry only the question,
                    # under the original port lock and normal stop priority.
                    query = field + "?"
                    payload["readback_first"] = after["queries"][query]
                    retry = client.query_on_open_handle(handle, query)
                    after["queries"][query] = retry
                    if handle._rx_tail:
                        after["unfinished"] = handle._rx_tail.decode("utf-8", "replace")
                    confirmed = kitcom_current_readback(after, field, target)
                    if confirmed is True:
                        # Do not refresh the age of the rest of the snapshot.
                        key = _snake_case(field)
                        after["values"][key] = retry["values"][key]
                        if "cci" in retry["values"]:
                            after["values"]["cci"] = retry["values"]["cci"]
                        after["decoded"] = decode_kitcom_values(after["values"])
                        after["ok"] = True
                    elif confirmed is None and field == "CC" and after["values"].get("state") in {"C", "E"}:
                        payload["readback_pending"] = True
                        payload["actuation_generation"] = handle._actuation_generation
                payload["ok"] = confirmed is True
                if not payload["ok"]:
                    payload["warnings"].append(f"current readback not confirmed: expected {planned_command}")
            if payload["ok"]:
                self._last_success_ts = time.time()
                self._last_error = None
            else:
                self._last_error = "; ".join(payload["warnings"]) or "KitCom current write failed"
                payload["last_error"] = self._last_error
            return payload
        except Exception as exc:
            self._last_error = str(exc)
            payload["last_error"] = self._last_error
            return payload
        finally:
            if handle is not None:
                close = getattr(handle, "close", None)
                if callable(close):
                    close()

    def set_charge_authorization(
        self,
        *,
        authorized: Any,
        dry_run: bool = True,
        confirm: str = "",
        source: str = "MANUAL",
        reason: str = "kitcom_charge_authorization",
        pre_write: Callable[[], dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        if isinstance(authorized, str):
            clean = authorized.strip().lower()
            if clean in {"1", "true", "on", "yes"}:
                value = 1
            elif clean in {"0", "false", "off", "no"}:
                value = 0
            else:
                raise ValueError("authorized must be boolean-like")
        else:
            value = 1 if bool(authorized) else 0
        # Autorizzazione carica fedele al firmware nativo (ComPortUSB
        # dataBaseControlAndAction case 1602): CAUOK autorizza/avvia, CAUNOK
        # disautorizza/ferma. Non e' gated dal FunctionningMode -> valido in
        # FM:5/Modbus (a differenza di BTOK/BTNOK, saltati in FM:5/6).
        # NOTE: RFIDA e' OCPP/RFID-only (rifiutato RFIDAF:3 nel nostro FM:5);
        # RFIDENOK/RFIDUMNOK sono comandi del lettore NFC. Non usarli qui.
        commands = ["CAUOK"] if value else ["CAUNOK"]
        prepared_start = getattr(self._prepared_start_local, "evidence", None) if value else None
        # One use only, including failed authorization, dry runs and stop.
        self._prepared_start_local.evidence = None
        return self._guarded_write_sequence(
            "kitcom_charge_authorization",
            commands,
            dry_run=dry_run,
            confirm=confirm,
            expected_confirm=KITCOM_AUTH_WRITE_CONFIRM,
            source=source,
            reason=reason,
            pre_write=pre_write if value else None,
            prepared_start=prepared_start,
        )

    def set_current_and_prepare_start(
        self,
        *,
        amps: Any,
        command: str = "CCS",
        dry_run: bool = True,
        confirm: str = "",
        source: str = "MANUAL",
        reason: str = "kitcom_current_prepare_start",
    ) -> dict[str, Any]:
        self._prepared_start_local.evidence = None
        planned_current_command = normalize_current_write_command(command, amps)
        # Native start prepares CC, then authorizes with CAUOK. In State:B the
        # subsequent CC? can still report 32 until CAUOK applies the prepared
        # target (observed live 2026-10-11 with CC:16 -> CAU:1 CC:16 State:C).
        planned_commands = [planned_current_command]
        payload: dict[str, Any] = {
            "ok": False,
            "source": "kitcom_usb",
            "operation": "kitcom_current_prepare_start",
            "read_only": False,
            "write": not dry_run,
            "guarded_write": True,
            "dry_run": bool(dry_run),
            "required_confirm": KITCOM_CURRENT_WRITE_CONFIRM,
            "confirm_ok": confirm == KITCOM_CURRENT_WRITE_CONFIRM,
            "command_source": source or "MANUAL",
            "reason": reason or "kitcom_current_prepare_start",
            "planned_command": planned_current_command,
            "planned_commands": planned_commands,
            "writes": [],
            "before": None,
            "after": None,
            "warnings": [],
            "port": self.port,
            "baudrate": self.baudrate,
            "ts": time.time(),
        }
        if not self.port:
            payload["last_error"] = "KitCom port is not configured"
            return payload
        if not _port_exists(self.port):
            payload["last_error"] = f"KitCom port not found: {self.port}"
            self._last_error = payload["last_error"]
            return payload
        if not dry_run and confirm != KITCOM_CURRENT_WRITE_CONFIRM:
            payload["last_error"] = f"live KitCom current write requires confirm='{KITCOM_CURRENT_WRITE_CONFIRM}'"
            return payload

        client = KitComClient(
            self.port,
            baudrate=self.baudrate,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        handle = None
        try:
            handle = client._open()
            payload["connected"] = True
            payload["handshake_raw"] = client.handshake(handle)
            payload["before"] = client.snapshot_on_open_handle(handle, KITCOM_CURRENT_SNAPSHOT_QUERIES)
            if dry_run:
                payload["ok"] = True
                return payload
            admission = self.current_admission
            current_result = client.write_current_command_on_open_handle(
                handle,
                planned_current_command,
                pre_write=(lambda: admission(int(amps), command, payload["before"])) if admission else None,
            )
            # The write validates the exact target. A standby CC? may still
            # report the previous value until authorization applies the target.
            payload["writes"].append(current_result)
            if not current_result.get("ok"):
                payload["warnings"].append(f"current not acknowledged: expected {planned_current_command}")
            else:
                for auth_command in planned_commands[1:]:
                    result = client.write_command_on_open_handle(handle, auth_command)
                    payload["writes"].append(result)
                    if not result.get("ok"):
                        payload["warnings"].append(f"command returned no response: {auth_command}")
                        break
            payload["after"] = client.snapshot_on_open_handle(handle, KITCOM_CURRENT_SNAPSHOT_QUERIES)
            payload["ok"] = bool(payload["writes"]) and all(item.get("ok") for item in payload["writes"])
            if payload["ok"]:
                self._last_success_ts = time.time()
                self._last_error = None
                if command == "CC":
                    with _KITCOM_STOP_REQUEST_LOCK:
                        if _KITCOM_STOP_PENDING.is_set() or handle._actuation_generation != _KITCOM_ACTUATION_GENERATION:
                            payload["ok"] = False
                            raise KitComError("current preparation invalidated by pending stop")
                        self._prepared_start_local.evidence = {
                            "amps": int(amps),
                            "monotonic_ts": handle._actuation_monotonic,
                            "generation": handle._actuation_generation,
                        }
            else:
                self._last_error = "; ".join(payload["warnings"]) or "KitCom current/start preparation failed"
                payload["last_error"] = self._last_error
            return payload
        except Exception as exc:
            self._last_error = str(exc)
            payload["last_error"] = self._last_error
            return payload
        finally:
            if handle is not None:
                close = getattr(handle, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        self._prepared_start_local.evidence = None
                        raise

    def _guarded_write_sequence(
        self,
        operation: str,
        commands: list[str],
        *,
        dry_run: bool,
        confirm: str,
        expected_confirm: str,
        source: str,
        reason: str,
        pre_write: Callable[[], dict[str, Any] | None] | None = None,
        prepared_start: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        planned_commands = [normalize_guarded_write_command(command) for command in commands]
        urgent_stop = planned_commands == ["CAUNOK"] and not dry_run
        payload: dict[str, Any] = {
            "ok": False,
            "source": "kitcom_usb",
            "operation": operation,
            "read_only": False,
            "write": not dry_run,
            "guarded_write": True,
            "dry_run": bool(dry_run),
            "required_confirm": expected_confirm,
            "confirm_ok": confirm == expected_confirm,
            "command_source": source or "MANUAL",
            "reason": reason or operation,
            "planned_commands": planned_commands,
            "writes": [],
            "before": None,
            "after": None,
            "warnings": [],
            "port": self.port,
            "baudrate": self.baudrate,
            "ts": time.time(),
        }
        if not self.port:
            payload["last_error"] = "KitCom port is not configured"
            return payload
        if not _port_exists(self.port):
            payload["last_error"] = f"KitCom port not found: {self.port}"
            self._last_error = payload["last_error"]
            return payload
        if not dry_run and confirm != expected_confirm:
            payload["last_error"] = f"live KitCom write requires confirm='{expected_confirm}'"
            return payload
        client = KitComClient(
            self.port,
            baudrate=self.baudrate,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        handle = None
        try:
            handle = client._open(priority_stop=urgent_stop)
            payload["connected"] = True
            payload["handshake_raw"] = client.handshake(handle)
            # Stop must reach the controller before any optional diagnostics.
            # Keep the same serial lock and handshake as every other command.
            if not urgent_stop:
                before_queries = KITCOM_CURRENT_SNAPSHOT_QUERIES if planned_commands == ["CAUOK"] else None
                payload["before"] = client.snapshot_on_open_handle(handle, before_queries)
            if dry_run:
                payload["ok"] = True
                return payload
            if planned_commands not in (["CAUOK"], ["CAUNOK"]):
                self._diagnostics.clear()
            for command in planned_commands:
                def admit_write() -> dict[str, Any] | None:
                    if command == "CAUOK" and prepared_start is not None:
                        age = time.monotonic() - prepared_start["monotonic_ts"]
                        state = str((payload["before"].get("values") or {}).get("state", "")).upper()
                        if state != "B" or not 0 <= age <= _KITCOM_PREPARED_START_TTL_S or prepared_start["generation"] != _KITCOM_ACTUATION_GENERATION:
                            return {"error": "prepared start current expired or invalidated; prepare current again"}
                        payload["before"]["prepared_start_current_a"] = prepared_start["amps"]
                    if command == "CAUOK" and self.authorization_admission is not None:
                        rejection = self.authorization_admission(payload["before"])
                        if rejection is not None:
                            return rejection
                    refusal = pre_write() if pre_write is not None else None
                    if command == "CAUOK" and refusal is None:
                        # From here transmission may succeed even on an I/O error.
                        payload["authorization_uncertain"] = True
                    return refusal

                result = client.write_command_on_open_handle(handle, command, pre_write=admit_write)
                payload["writes"].append(result)
                if command == "CAUOK" and prepared_start and result["ok"] and not _matches_ack(
                    result["raw"], "CC", str(prepared_start["amps"]), required=False
                ):
                    result["ok"] = False
                    payload["warnings"].append("start acknowledgement contradicts prepared current")
                    break
                if not result.get("ok"):
                    warning = {
                        "CAUNOK": "stop not acknowledged: expected CAU:0 for CAUNOK",
                        "CAUOK": "start not acknowledged: expected CAU:1 for CAUOK",
                    }.get(command, f"command returned no response: {command}")
                    payload["warnings"].append(warning)
                    break
            if urgent_stop:
                if payload["writes"] and payload["writes"][-1].get("ok"):
                    payload["after"] = client.snapshot_on_open_handle(handle, ["State?"])
            elif planned_commands == ["CAUOK"]:
                # Return immediately on an ambiguous authorization. Release
                # the port before the controller attempts a priority stop.
                if payload["writes"][-1]["ok"]:
                    payload["after"] = client.snapshot_on_open_handle(handle, ["State?", "CC?"])
                    active = payload["after"]["queries"]["State?"]["values"].get("state") in {"C", "E"}
                    if active and prepared_start and kitcom_current_readback(
                        payload["after"], "CC", str(prepared_start["amps"])
                    ) is not True:
                        payload["writes"][-1]["ok"] = False
                        payload["warnings"].append("active CC differs from prepared start or is unconfirmed")
                    else:
                        payload["authorization_uncertain"] = False
            else:
                payload["after"] = client.snapshot_on_open_handle(handle)
            payload["ok"] = bool(payload["writes"]) and all(item.get("ok") for item in payload["writes"])
            if payload["ok"]:
                self._last_success_ts = time.time()
                self._last_error = None
            else:
                self._last_error = "; ".join(payload["warnings"]) or "KitCom write sequence failed"
                payload["last_error"] = self._last_error
            return payload
        except Exception as exc:
            self._last_error = str(exc)
            payload["last_error"] = self._last_error
            return payload
        finally:
            if handle is not None:
                close = getattr(handle, "close", None)
                if callable(close):
                    close()

    def configure_modbus(
        self,
        *,
        address: Any = 1,
        parity: Any = 1,
        baudrate_code: Any = 3,
        stop_bit: Any = 0,
        energy_meter: Any | None = None,
        dlm: Any | None = None,
        dry_run: bool = True,
        confirm: str = "",
        source: str = "MANUAL",
        reason: str = "kitcom_modbus_config",
    ) -> dict[str, Any]:
        commands = [
            f"ModbusAddr:{_coerce_int(address, 'address', 1, 254)}",
            f"ModbusP:{_coerce_int(parity, 'parity', 0, 2)}",
            f"ModbusB:{_coerce_int(baudrate_code, 'baudrate_code', 0, 7)}",
            f"ModbusSB:{_coerce_int(stop_bit, 'stop_bit', 0, 1)}",
        ]
        if energy_meter is not None:
            commands.append(f"ModbusEMA:{_coerce_int(energy_meter, 'energy_meter', 0, 1)}")
        if dlm is not None:
            commands.append(f"ModbusDLMA:{_coerce_int(dlm, 'dlm', 0, 1)}")
        return self._guarded_write_sequence(
            "kitcom_modbus_config",
            commands,
            dry_run=dry_run,
            confirm=confirm,
            expected_confirm=KITCOM_MODBUS_WRITE_CONFIRM,
            source=source,
            reason=reason,
        )

    def enable_modbus(
        self,
        *,
        dry_run: bool = True,
        confirm: str = "",
        source: str = "MANUAL",
        reason: str = "kitcom_modbus_enable_fm5",
    ) -> dict[str, Any]:
        return self._guarded_write_sequence(
            "kitcom_modbus_enable",
            ["FM:5"],
            dry_run=dry_run,
            confirm=confirm,
            expected_confirm=KITCOM_MODBUS_WRITE_CONFIRM,
            source=source,
            reason=reason,
        )

    def set_mode(
        self,
        *,
        mode: Any,
        dry_run: bool = True,
        confirm: str = "",
        source: str = "MANUAL",
        reason: str = "kitcom_mode_set",
    ) -> dict[str, Any]:
        mode_label, fm_value = normalize_kitcom_mode(mode)
        commands = [f"FM:{fm_value}"]
        warnings: list[str] = []
        if fm_value == 5:
            # Mirrors the official KitCom webserver behavior: Modbus mode disables local Bluetooth on that side.
            commands = ["BT:0", "FM:5"]
            warnings.append("modbus mode plans BT:0 like the original KitCom webserver; BLE may be unavailable until rollback")
        elif fm_value in {1, 2, 4}:
            warnings.append("BT flag is not changed by this endpoint; use rollback_modbus with bt_value=1 if Bluetooth must be restored")
        payload = self._guarded_write_sequence(
            "kitcom_mode_set",
            commands,
            dry_run=dry_run,
            confirm=confirm,
            expected_confirm=KITCOM_MODE_WRITE_CONFIRM,
            source=source,
            reason=reason,
        )
        payload["mode"] = mode_label
        payload["fm_value"] = fm_value
        payload.setdefault("warnings", []).extend(warnings)
        return payload

    def reset(
        self,
        *,
        dry_run: bool = True,
        confirm: str = "",
        source: str = "MANUAL",
        reason: str = "kitcom_reset",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "source": "kitcom_usb",
            "operation": "kitcom_reset",
            "read_only": False,
            "write": not dry_run,
            "guarded_write": True,
            "dry_run": bool(dry_run),
            "required_confirm": KITCOM_RESET_CONFIRM,
            "confirm_ok": confirm == KITCOM_RESET_CONFIRM,
            "command_source": source or "MANUAL",
            "reason": reason or "kitcom_reset",
            "planned_command": KITCOM_RESET_COMMAND,
            "writes": [],
            "before": None,
            "after": None,
            "warnings": ["Reset can reboot the wallbox side; no automatic post-write command is sent."],
            "port": self.port,
            "baudrate": self.baudrate,
            "ts": time.time(),
        }
        if not self.port:
            payload["last_error"] = "KitCom port is not configured"
            return payload
        if not _port_exists(self.port):
            payload["last_error"] = f"KitCom port not found: {self.port}"
            self._last_error = payload["last_error"]
            return payload
        if not dry_run and confirm != KITCOM_RESET_CONFIRM:
            payload["last_error"] = f"live KitCom reset requires confirm='{KITCOM_RESET_CONFIRM}'"
            return payload

        client = KitComClient(
            self.port,
            baudrate=self.baudrate,
            timeout_s=self.timeout_s,
            serial_factory=self._serial_factory,
        )
        handle = None
        try:
            handle = client._open()
            payload["connected"] = True
            payload["handshake_raw"] = client.handshake(handle)
            payload["before"] = client.snapshot_on_open_handle(handle)
            if dry_run:
                payload["ok"] = True
                return payload
            self._diagnostics.clear()
            result = client.write_reset_command_on_open_handle(handle)
            payload["writes"].append(result)
            if not result.get("response_seen"):
                payload["warnings"].append("Reset command did not return a response before timeout; this can be normal during reboot")
            payload["ok"] = bool(result.get("ok"))
            if payload["ok"]:
                self._last_success_ts = time.time()
                self._last_error = None
            else:
                self._last_error = "KitCom reset failed"
                payload["last_error"] = self._last_error
            return payload
        except Exception as exc:
            self._last_error = str(exc)
            payload["last_error"] = self._last_error
            return payload
        finally:
            if handle is not None:
                close = getattr(handle, "close", None)
                if callable(close):
                    close()

    def rollback_modbus(
        self,
        *,
        mode: Any = 1,
        bt_value: Any | None = None,
        dry_run: bool = True,
        confirm: str = "",
        source: str = "MANUAL",
        reason: str = "kitcom_modbus_rollback",
    ) -> dict[str, Any]:
        commands = [f"FM:{_coerce_int(mode, 'mode', 1, 1)}"]
        if bt_value is not None:
            commands.append(f"BT:{_coerce_int(bt_value, 'bt_value', 0, 1)}")
        return self._guarded_write_sequence(
            "kitcom_modbus_rollback",
            commands,
            dry_run=dry_run,
            confirm=confirm,
            expected_confirm=KITCOM_MODBUS_ROLLBACK_CONFIRM,
            source=source,
            reason=reason,
        )

    def query(self, query: str) -> dict[str, Any]:
        try:
            client = KitComClient(
                self.port,
                baudrate=self.baudrate,
                timeout_s=self.timeout_s,
                serial_factory=self._serial_factory,
            )
            result = client.query(query)
            self._last_success_ts = time.time()
            self._last_error = None
            result.update({"ok": bool(result.get("values")), "source": "kitcom_usb", "read_only": True})
            return result
        except Exception as exc:
            self._last_error = str(exc)
            return {
                "ok": False,
                "source": "kitcom_usb",
                "read_only": True,
                "query": query,
                "port": self.port,
                "last_error": str(exc),
            }
