from __future__ import annotations

import asyncio
import json
import math
import os
import queue
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from evcharge_kitcom import (
    KITCOM_DIAGNOSTIC_FIELDS, KITCOM_MAX_AGE_S, KITCOM_SLOW_SNAPSHOT_TTL_S,
    decode_kitcom_values, kitcom_ev_connected,
)


CONTROL_MODES = {"off", "ha_primary", "raspi_auto", "safe", "manual"}
COMMAND_SOURCES = {"HA", "RASPI_AUTO", "WEB_UI", "SAFETY", "MANUAL"}
ACTUATION_BACKENDS = {"kitcom_usb"}
KITCOM_CURRENT_COMMANDS = {"CC", "CCS"}
CRITICAL_SENSOR_FIELDS = ("grid_total_w", "l1_current_a", "l1_power_w", "l1_voltage_v")
SENSOR_CLOCK_SKEW_S = 2.0
# A permissive UI/provider timeout must not authorize a new load on an old
# electrical sample. The independent watchdog uses the same ceiling.
# The physical Modbus sweep is about 5.25 s. Allow one delayed sweep without
# turning ordinary sampling jitter into repeated three-minute charge pauses.
SAFETY_SENSOR_MAX_AGE_S = 15.0
# Recycle a native-API session that stays open but stops delivering physical
# measurements. This does not extend the independent 15-second electrical guard.
ESPHOME_RECONNECT_STALE_S = 30.0
# Kia may be unavailable for tens of minutes. Keep its last observed SOC for
# a bounded boost window; afterwards fall back to local-energy charging.
EV_SOC_BOOST_MAX_AGE_S = 45 * 60.0
# Solarman SOC entities may report only on value changes and remain unchanged
# for hours while the home battery is idle. Reject only a day-old cached SOC;
# the live SDM still governs every increase and any grid-import reduction.
PV_BATTERY_SOC_MAX_AGE_S = 24 * 60 * 60.0
PV_INVERTER_CONNECTION_MAX_AGE_S = 180.0
RENEWABLE_PROBE_BACKOFF_S = 180.0

SOLAR_FOLLOW_STATE_ENTITIES = {
    "pv_w": ["sensor.pv_total_power", "sensor.inverter_pv_power"],
    "total_consumption_w": ["sensor.evcharge_total_consumption"],
    "wallbox_power_w": ["sensor.evcharge_wallbox_power", "sensor.evcharge_meter_power"],
    "ev_consumable_w": ["sensor.evcharge_ev_consumable_power"],
    "target_power_w": ["sensor.evcharge_target_power"],
    "grid_import_w": ["sensor.evcharge_grid_import_power", "sensor.grid_import_power", "sensor.sdm630_import_power"],
    "grid_export_w": ["sensor.evcharge_grid_export_power", "sensor.grid_export_power", "sensor.sdm630_export_power"],
    "battery_charge_w": ["sensor.evcharge_battery_charge_power", "sensor.home_battery_charge_power"],
    "battery_discharge_w": ["sensor.evcharge_battery_discharge_power", "sensor.home_battery_discharge_power"],
}

SOLAR_FOLLOW_HISTORY_ENTITIES = {
    "pv_w": "sensor.pv_total_power",
    "total_consumption_w": "sensor.evcharge_total_consumption",
    "wallbox_power_w": "sensor.evcharge_wallbox_power",
    "ev_consumable_w": "sensor.evcharge_ev_consumable_power",
    "target_power_w": "sensor.evcharge_target_power",
    "grid_import_w": "sensor.evcharge_grid_import_power",
    "grid_export_w": "sensor.evcharge_grid_export_power",
    "battery_charge_w": "sensor.evcharge_battery_charge_power",
    "battery_discharge_w": "sensor.evcharge_battery_discharge_power",
}

# Statistiche HA a lungo termine per la pagina storico 7/30 giorni.
# Ogni valore e' il "change" giornaliero in kWh della statistica indicata.
ENERGY_DAILY_STATISTICS = {
    "pv_kwh": "sensor.inverter_today_production",
    "import_kwh": "sensor.grid_import_energy",
    "export_kwh": "sensor.grid_export_energy",
    "wallbox_kwh": "sensor.evcharge_meter_energy",
    "battery_charge_kwh": "sensor.inverter_today_battery_charge",
    "battery_discharge_kwh": "sensor.inverter_today_battery_discharge",
}


def energy_daily_from_statistics(result: dict[str, Any], mapping: dict[str, str]) -> list[dict[str, Any]]:
    """Trasforma la risposta di recorder/statistics_during_period (period=day,
    types=[change]) in una lista di giorni ordinata: {date, pv_kwh, ...}."""
    by_day: dict[str, dict[str, float]] = {}
    for field, stat_id in mapping.items():
        for row in result.get(stat_id) or []:
            if not isinstance(row, dict):
                continue
            start = row.get("start")
            change = _number(row.get("change"))
            if start is None or change is None:
                continue
            if isinstance(start, str):
                try:
                    day_dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
                except ValueError:
                    continue
            else:
                number = _number(start)
                if number is None:
                    continue
                day_dt = datetime.fromtimestamp(number / 1000.0, tz=timezone.utc)
            day = day_dt.astimezone().strftime("%Y-%m-%d")
            bucket = by_day.setdefault(day, {})
            bucket[field] = round(bucket.get(field, 0.0) + change, 3)
    return [{"date": day, **values} for day, values in sorted(by_day.items())]


def _now() -> float:
    return time.time()


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text or text.lower() in {"unknown", "unavailable", "none", "nan"}:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _bool_state(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"on", "true", "yes", "1", "charging"}:
            return True
        if text in {"off", "false", "no", "0", "not_charging"}:
            return False
    return None


def _iso_to_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _clean_source(source: Any, default: str = "MANUAL") -> str:
    text = str(source or default).strip().upper()
    return text if text in COMMAND_SOURCES else default


@dataclass
class ControlConfig:
    mode: str = "off"
    min_amps: int = 8
    max_amps: int = 16
    absolute_max_amps: int = 32
    voltage_default: float = 230.0
    grid_target_w: float = -200.0
    grid_charge_enabled: bool = False
    export_start_margin_w: float = 2200.0
    plug_auto_start: bool = True
    plug_start_min_export_w: float = 300.0
    pv_battery_start_soc_pct: float = 50.0
    ev_low_soc_force_start_pct: float = 30.0
    ev_grid_boost_until_soc_pct: float = 0.0
    ev_grid_boost_target_w: float = 6000.0
    import_reduce_threshold_w: float = 300.0
    import_stop_threshold_w: float = 800.0
    l1_current_soft_a: float = 15.0
    l1_current_hard_a: float = 15.8
    l1_power_soft_w: float = 3500.0
    l1_power_hard_w: float = 3700.0
    contract_soft_w: float = 6200.0
    contract_hard_w: float = 6600.0
    min_change_delta_a: int = 2
    min_seconds_between_restarts: float = 180.0
    start_export_stable_s: float = 180.0
    stop_import_stable_s: float = 180.0
    sensor_stale_s: float = 15.0
    ha_heartbeat_timeout_s: float = 60.0
    manual_override_s: float = 600.0
    auto_restore_mode_on_unplug: bool = True
    actuation_backend: str = "kitcom_usb"
    kitcom_current_command: str = "CCS"
    autopilot_dry_run: bool = False
    control_interval_s: float = 10.0
    command_log_file: str = "evcharge_commands.jsonl"
    esphome_host: str = ""
    esphome_port: int = 6053
    esphome_host_env: str = "EVCHARGE_ESPHOME_HOST"
    esphome_port_env: str = "EVCHARGE_ESPHOME_PORT"
    esphome_encryption_key_env: str = "EVCHARGE_ESPHOME_KEY"
    ha_url_env: str = "HA_URL"
    ha_token_env: str = "HA_TOKEN"
    mqtt_enabled: bool = False
    mqtt_snapshot_file: str = ""
    provider_divergence_grid_w: float = 1500.0
    provider_divergence_phase_w: float = 1200.0
    provider_divergence_current_a: float = 6.0

    def normalized(self) -> "ControlConfig":
        data = asdict(self)
        data["mode"] = data["mode"] if data["mode"] in CONTROL_MODES else "off"
        grid_charge_enabled = data["grid_charge_enabled"]
        data["grid_charge_enabled"] = (grid_charge_enabled.strip().lower() in {"true", "1", "yes", "on"}
                                       if isinstance(grid_charge_enabled, str) else bool(grid_charge_enabled))
        data["min_amps"] = max(8, int(data["min_amps"]))
        data["absolute_max_amps"] = max(data["min_amps"], min(80, int(data["absolute_max_amps"])))
        data["max_amps"] = max(data["min_amps"], min(int(data["max_amps"]), data["absolute_max_amps"]))
        data["min_change_delta_a"] = max(1, int(data["min_change_delta_a"]))
        data["sensor_stale_s"] = max(3.0, float(data["sensor_stale_s"]))
        data["manual_override_s"] = max(30.0, float(data["manual_override_s"]))
        data["control_interval_s"] = max(3.0, float(data["control_interval_s"]))
        data["plug_start_min_export_w"] = max(0.0, float(data["plug_start_min_export_w"]))
        data["pv_battery_start_soc_pct"] = max(22.0, min(100.0, float(data["pv_battery_start_soc_pct"])))
        data["ev_low_soc_force_start_pct"] = max(0.0, min(100.0, float(data["ev_low_soc_force_start_pct"])))
        data["ev_grid_boost_until_soc_pct"] = max(0.0, min(100.0, float(data["ev_grid_boost_until_soc_pct"])))
        data["ev_grid_boost_target_w"] = max(0.0, float(data["ev_grid_boost_target_w"]))
        data["actuation_backend"] = data["actuation_backend"] if data["actuation_backend"] in ACTUATION_BACKENDS else "kitcom_usb"
        data["kitcom_current_command"] = data["kitcom_current_command"] if data["kitcom_current_command"] in KITCOM_CURRENT_COMMANDS else "CCS"
        data["provider_divergence_grid_w"] = max(300.0, float(data["provider_divergence_grid_w"]))
        data["provider_divergence_phase_w"] = max(300.0, float(data["provider_divergence_phase_w"]))
        data["provider_divergence_current_a"] = max(1.0, float(data["provider_divergence_current_a"]))
        return ControlConfig(**data)


@dataclass
class SensorSnapshot:
    ok: bool = False
    source: str = "none"
    ts: float | None = None
    error: str | None = None
    l1_voltage_v: float | None = None
    l1_current_a: float | None = None
    l1_power_w: float | None = None
    l2_power_w: float | None = None
    l3_power_w: float | None = None
    grid_total_w: float | None = None
    import_total_w: float | None = None
    export_total_w: float | None = None
    pv_power_w: float | None = None
    pv_battery_soc_pct: float | None = None
    pv_battery_power_w: float | None = None
    pv_inverter_connected: bool | None = None
    ev_plugged: bool | None = None
    ev_charging: bool | None = None
    ev_soc_pct: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    # Acquisition/report times, never connection keepalive times. An empty map
    # retains compatibility with providers supplying one atomic sample + ts.
    field_ts: dict[str, float | None] = field(default_factory=dict)

    def measurement_ts(self, name: str) -> float | None:
        return _number(self.field_ts.get(name)) if self.field_ts else _number(self.ts)

    def invalid_control_fields(self, config: ControlConfig, now: float | None = None) -> list[str]:
        now = _now() if now is None else now
        invalid = []
        for name in CRITICAL_SENSOR_FIELDS:
            value = _number(getattr(self, name))
            stamp = self.measurement_ts(name)
            if (value is None or (name == "l1_voltage_v" and value <= 0)
                    or stamp is None or stamp <= 0 or stamp > now + SENSOR_CLOCK_SKEW_S
                    or now - stamp > config.sensor_stale_s):
                invalid.append(name)
        return invalid

    def age_s(self, now: float | None = None) -> float | None:
        stamps = [self.measurement_ts(name) for name in CRITICAL_SENSOR_FIELDS]
        if any(stamp is None or stamp <= 0 for stamp in stamps):
            return None
        return max(0.0, (_now() if now is None else now) - min(stamps))

    def stale(self, config: ControlConfig, now: float | None = None) -> bool:
        return not self.ok or bool(self.invalid_control_fields(config, now))

    def as_dict(self, config: ControlConfig | None = None) -> dict[str, Any]:
        data = asdict(self)
        data["age_s"] = self.age_s()
        if config:
            data["stale"] = self.stale(config)
        return data


@dataclass
class WallboxSnapshot:
    connected: bool = False
    status: str = "unknown"
    general_status: str = "unknown"
    mode: str = "unknown"
    setpoint_a: int | None = None
    instant_current_a: float | None = None
    ev_power_w: float | None = None
    ev_connected: bool | None = None
    charging: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_kitcom(cls, snapshot: dict[str, Any], voltage: float, **diagnostics: Any) -> WallboxSnapshot:
        values = snapshot.get("values") or {}
        state = str(values.get("state") or "").strip()
        cc = _number(values.get("cc"))
        instant = _number(values.get("cci"))
        if instant is not None and not 0 <= instant <= 32:
            instant = None
        return cls(
            connected=True, status=f"KitComState:{state}" if state else "Managed",
            general_status="Managed", mode="KitCom", ev_connected=kitcom_ev_connected(state),
            setpoint_a=int(cc) if cc is not None and cc.is_integer() and 8 <= cc <= 32 else None,
            instant_current_a=instant, ev_power_w=instant * voltage if instant is not None else None,
            charging=instant is not None and instant > 0.5,
            raw={"operational_source": "kitcom_usb", "kitcom": snapshot, **diagnostics},
        )

    def age(self, now: float, key: str = "kitcom") -> float | None:
        stamp = _number((self.raw.get(key) or {}).get("ts"))
        return now - stamp if stamp is not None and 0 < stamp <= now else None

    def fresh_view(self, now: float) -> WallboxSnapshot:
        key = {"kitcom_usb": "kitcom", "rs485_modbus": "rs485"}.get(self.raw.get("operational_source"))
        if not key:
            return self
        age = self.age(now, key)
        if age is not None and age <= KITCOM_MAX_AGE_S:
            return self
        # The original timestamp remains available for diagnostics. Never
        # expose expired values as live readings (including in compact).
        return WallboxSnapshot(raw={"operational_source": "none", key: {
            "ok": False, "ts": (self.raw.get(key) or {}).get("ts"),
            "last_error": f"{key} reading missing or expired",
        }})


@dataclass
class ControlRuntime:
    now: float = 0.0
    export_stable_s: float = 0.0
    import_stable_s: float = 0.0
    below_min_stable_s: float = 0.0
    last_restart_age_s: float | None = None
    manual_override_active: bool = False
    ha_heartbeat_age_s: float | None = None
    ha_heartbeat_stale: bool = True
    effective_mode: str = "off"
    actuation_guard_active: bool = False
    control_setpoint_a: int | None = None
    control_setpoint_source: str = "wallbox"
    restart_block_reason: str | None = None
    last_current_attempt_ts: float | None = None
    renewable_probe_backoff_remaining_s: float = 0.0


@dataclass(frozen=True)
class RestartGate:
    reason: str
    until_mono: float
    min_sample_ts: float
    stable_since: float | None = None
    stable_sample_ts: float | None = None


@dataclass
class ControlDecision:
    action: str = "noop"
    target_amps: int | None = None
    reason: str = "idle"
    safety_state: str = "ok"
    source: str = "RASPI_AUTO"
    may_increase: bool = True
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class SensorProvider(Protocol):
    source: str

    def read_snapshot(self, config: ControlConfig) -> SensorSnapshot:
        ...


class NullProvider:
    source = "none"

    def read_snapshot(self, config: ControlConfig) -> SensorSnapshot:
        return SensorSnapshot(ok=False, source=self.source, error="no provider available")


class MockProvider:
    source = "mock"

    def __init__(self, snapshot: SensorSnapshot | None = None):
        self.snapshot = snapshot or SensorSnapshot(ok=True, source=self.source, ts=_now())

    def read_snapshot(self, config: ControlConfig) -> SensorSnapshot:
        snap = SensorSnapshot(**asdict(self.snapshot))
        snap.ts = snap.ts or _now()
        return snap


class HAProvider:
    source = "ha"
    EV_SOC_UPDATED_ENTITY = "sensor.vehicle_last_updated_at"

    ENTITY_MAP = {
        "sensor.sdm630_l1_voltage": "l1_voltage_v",
        "sensor.sdm630_l1_current": "l1_current_a",
        "sensor.sdm630_l1_active_power": "l1_power_w",
        "sensor.sdm630_l2_active_power": "l2_power_w",
        "sensor.sdm630_l3_active_power": "l3_power_w",
        "sensor.sdm630_total_power": "grid_total_w",
        "sensor.sdm630_import_power": "import_total_w",
        "sensor.sdm630_export_power": "export_total_w",
        "binary_sensor.vehicle_plugged": "ev_plugged",
        "binary_sensor.vehicle_charging": "ev_charging",
        "binary_sensor.vehicle_ev_battery_plug": "ev_plugged",
        "binary_sensor.vehicle_ev_battery_charge": "ev_charging",
        "sensor.vehicle_ev_battery_level": "ev_soc_pct",
        "sensor.inverter_pv_power": "pv_power_w",
        "sensor.inverter_battery": "pv_battery_soc_pct",
        "sensor.inverter_battery_soc": "pv_battery_soc_pct",
        "sensor.inverter_battery_power": "pv_battery_power_w",
        "binary_sensor.inverter_connection": "pv_inverter_connected",
    }

    def __init__(self, sensors: dict[str, str] | None = None):
        # The gateway passes an explicit list. Never infer an electrical
        # fallback from a similarly named HA entity on another installation.
        if sensors is not None:
            self.ENTITY_MAP = {entity: name for name, entity in sensors.items() if name != "ev_soc_updated_at"}
            self.EV_SOC_UPDATED_ENTITY = sensors.get("ev_soc_updated_at", "")

    def read_snapshot(self, config: ControlConfig) -> SensorSnapshot:
        url = os.environ.get(config.ha_url_env, "").rstrip("/")
        token = os.environ.get(config.ha_token_env, "")
        if not url or not token:
            return SensorSnapshot(ok=False, source=self.source, error="HA_URL/HA_TOKEN not configured")

        if not self.ENTITY_MAP:
            return SensorSnapshot(ok=False, source=self.source, error="No HA sensors mapped")

        request = Request(
            f"{url}/api/states",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with urlopen(request, timeout=5) as response:
                states = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            return SensorSnapshot(ok=False, source=self.source, error=str(exc))

        raw: dict[str, Any] = {}
        received_at = _now()
        field_ts: dict[str, float | None] = {}
        values: dict[str, Any] = {}
        for item in states if isinstance(states, list) else []:
            entity_id = item.get("entity_id")
            if entity_id == self.EV_SOC_UPDATED_ENTITY:
                raw[entity_id] = item
                continue
            if entity_id not in self.ENTITY_MAP:
                continue
            raw[entity_id] = item
            field_name = self.ENTITY_MAP[entity_id]
            # last_reported also advances for identical values. Neither a fresh
            # SOC nor the HTTP request time may refresh electrical measurements.
            stamp = None
            for key in ("last_reported", "last_updated"):
                candidate = _iso_to_ts(item.get(key))
                if candidate is not None and 0 < candidate <= received_at + SENSOR_CLOCK_SKEW_S:
                    stamp = candidate
                    break
            field_ts[field_name] = stamp
            if (field_name.startswith("ev_") and field_name != "ev_soc_pct") or field_name == "pv_inverter_connected":
                values[field_name] = _bool_state(item.get("state"))
            else:
                values[field_name] = _number(item.get("state"))

        if self.EV_SOC_UPDATED_ENTITY in raw:
            # Kia can refresh a vehicle snapshot without changing the SOC
            # entity's report time. Use the vehicle timestamp value itself;
            # HA reporting this timestamp entity is not a new vehicle sample.
            # Its presence is authoritative, including stale/invalid values.
            stamp = None
            source_value = raw[self.EV_SOC_UPDATED_ENTITY].get("state")
            if isinstance(source_value, str):
                try:
                    source_time = datetime.fromisoformat(source_value.replace("Z", "+00:00"))
                    if source_time.tzinfo is not None and source_time.utcoffset() is not None:
                        candidate = source_time.timestamp()
                        if 0 < candidate <= received_at:
                            stamp = candidate
                except (ValueError, OverflowError):
                    pass
            field_ts["ev_soc_pct"] = stamp

        snapshot = SensorSnapshot(ok=bool(raw), source=self.source, raw=raw, field_ts=field_ts, **values)
        _fill_grid_split(snapshot)
        _set_control_sample_time(snapshot)
        if not raw:
            snapshot.ok = False
            snapshot.error = "mapped HA entities not found"
        return snapshot


def read_entity_mapping(path: str | None) -> dict[str, dict[str, str]]:
    if not path:
        return {}
    mapping = json.loads(Path(path).read_text(encoding="utf-8"))
    allowed = {
        "sensors": {"ev_soc_pct", "ev_soc_updated_at", "ev_charging", "ev_plugged",
                    "pv_power_w", "pv_battery_soc_pct", "pv_battery_power_w", "pv_inverter_connected"},
        "power": set(SOLAR_FOLLOW_STATE_ENTITIES),
        "energy": set(ENERGY_DAILY_STATISTICS),
    }
    if not isinstance(mapping, dict) or mapping.keys() - allowed.keys():
        raise ValueError("Invalid HA entity mapping sections")
    for section, entries in mapping.items():
        if not isinstance(entries, dict) or entries.keys() - allowed[section]:
            raise ValueError(f"Unknown fields in {section}")
        for value in entries.values():
            if not isinstance(value, str) or not re.fullmatch(r"(?:binary_)?sensor\.[a-z0-9_]+", value):
                raise ValueError(f"Invalid HA entity ID in {section}")
        if section == "sensors" and len(set(entries.values())) != len(entries):
            raise ValueError("Repeated HA measurement")
    return mapping


class CachedHAProvider:
    """Optional HA I/O must never hold the native electrical sampling lane.

    urllib's socket timeout is not an overall response deadline. A slow but
    progressing /api/states response may take much longer than five seconds.
    The separate reader publishes original acquisition timestamps unchanged.
    """
    source = "ha"

    def __init__(self, provider: SensorProvider | None = None):
        self.provider = provider or HAProvider()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._config: ControlConfig | None = None
        self._snapshot = SensorSnapshot(ok=False, source="ha", error="HA cache warming up")

    def read_snapshot(self, config: ControlConfig) -> SensorSnapshot:
        with self._lock:
            self._config = config
            if self._worker is None or not self._worker.is_alive():
                self._stop.clear()
                self._worker = threading.Thread(target=self._run, name="evcharge-ha-reader", daemon=True)
                self._worker.start()
            return self._snapshot

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                config = self._config
            try:
                snapshot = self.provider.read_snapshot(config)
            except Exception as exc:
                snapshot = SensorSnapshot(ok=False, source="ha", error=f"HA reader failed: {exc}")
            with self._lock:
                self._snapshot = snapshot
            self._stop.wait(1.0)

    def stop(self) -> None:
        self._stop.set()
        if self._worker:
            self._worker.join(timeout=5)


class MQTTProvider:
    source = "mqtt"

    def read_snapshot(self, config: ControlConfig) -> SensorSnapshot:
        if not config.mqtt_enabled:
            return SensorSnapshot(ok=False, source=self.source, error="mqtt provider disabled")
        if not config.mqtt_snapshot_file:
            return SensorSnapshot(ok=False, source=self.source, error="mqtt_snapshot_file not configured")
        path = Path(config.mqtt_snapshot_file)
        if not path.is_file():
            return SensorSnapshot(ok=False, source=self.source, error="mqtt snapshot file not found")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return SensorSnapshot(ok=False, source=self.source, error=str(exc))
        return sensor_snapshot_from_mapping(data, source=self.source, config=config)


class ESPHomeProvider:
    source = "esphome"

    FIELD_KEYWORDS = {
        "l1_voltage_v": ("sdm630 l1 voltage",),
        "l1_current_a": ("sdm630 l1 current",),
        "l1_power_w": ("sdm630 l1 active power",),
        "l2_power_w": ("sdm630 l2 active power",),
        "l3_power_w": ("sdm630 l3 active power",),
        "grid_total_w": ("sdm630 total power",),
        "import_total_w": ("enel import power",),
        "export_total_w": ("enel export power",),
    }

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()
        self._signature: tuple[str, int, str] | None = None
        self._values: dict[int, Any] = {}
        self._value_ts: dict[int, float] = {}
        self._entities: dict[int, str] = {}
        self._last_update_ts: float | None = None
        self._last_error: str | None = None
        self._connected = False
        self._session: object | None = None

    def read_snapshot(self, config: ControlConfig) -> SensorSnapshot:
        key = os.environ.get(config.esphome_encryption_key_env, "")
        if not key:
            return SensorSnapshot(
                ok=False,
                source=self.source,
                error=f"{config.esphome_encryption_key_env} not configured",
            )
        host = os.environ.get(config.esphome_host_env, config.esphome_host) or config.esphome_host
        port = int(_number(os.environ.get(config.esphome_port_env, "")) or config.esphome_port)
        if not host:
            return SensorSnapshot(ok=False, source=self.source, error="No ESPHome host configured")
        self._ensure_worker(host, port, key)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with self._lock:
                has_values = bool(self._values and self._entities)
            if has_values:
                break
            time.sleep(0.05)

        return self.cached_snapshot()

    def cached_snapshot(self) -> SensorSnapshot:
        """Copy the live native-API cache without connecting or waiting on HA."""
        with self._lock:
            mapped: dict[str, Any] = {}
            raw: dict[str, Any] = {}
            field_ts: dict[str, float | None] = {}
            for key_value, name in self._entities.items():
                if key_value not in self._values:
                    continue
                raw[name or str(key_value)] = self._values[key_value]
                for field_name, needles in self.FIELD_KEYWORDS.items():
                    if any(needle in name for needle in needles):
                        mapped[field_name] = _number(self._values[key_value])
                        field_ts[field_name] = self._value_ts.get(key_value)
            last_error = self._last_error
            connected = self._connected

        snapshot = SensorSnapshot(
            ok=bool(mapped) and connected,
            source=self.source,
            raw=raw,
            field_ts=field_ts,
            error=last_error if not connected else None,
            **mapped,
        )
        _fill_grid_split(snapshot)
        _set_control_sample_time(snapshot)
        if not mapped:
            snapshot.ok = False
            snapshot.error = last_error or "mapped ESPHome entities not found"
        return snapshot

    def stop(self) -> None:
        self._stop.set()
        worker = self._worker
        if worker and worker.is_alive():
            worker.join(timeout=5)

    def _ensure_worker(self, host: str, port: int, key: str) -> None:
        signature = (host, port, key)
        with self._lock:
            if self._worker and self._worker.is_alive() and self._signature == signature:
                return
            self._stop.set()
            old_worker = self._worker
        if old_worker and old_worker.is_alive():
            old_worker.join(timeout=2)
        with self._lock:
            self._stop = threading.Event()
            self._signature = signature
            self._values = {}
            self._value_ts = {}
            self._entities = {}
            self._last_update_ts = None
            self._last_error = None
            self._connected = False
            self._worker = threading.Thread(
                target=self._worker_main,
                args=(host, port, key, self._stop),
                name="evcharge-esphome-provider",
                daemon=True,
            )
            self._worker.start()

    def _worker_main(self, host: str, port: int, key: str, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                asyncio.run(self._watch(host, port, key, stop))
            except Exception as exc:
                with self._lock:
                    if self._stop is stop:
                        self._connected = False
                        self._last_error = str(exc)
            stop.wait(5.0)

    async def _watch(self, host: str, port: int, key: str, stop: threading.Event) -> None:
        if stop.is_set():
            return
        try:
            from aioesphomeapi import APIClient
        except ImportError as exc:
            with self._lock:
                self._last_error = f"aioesphomeapi missing: {exc}"
            return

        client = APIClient(host, port, password=None, noise_psk=key)
        unsubscribe = None
        disconnected = asyncio.Event()
        session = object()
        with self._lock:
            if stop.is_set():
                return
            self._session = session
            self._connected = False

        async def on_stop(expected_disconnect: bool) -> None:
            with self._lock:
                if self._session is not session:
                    return
                self._connected = False
                self._last_error = "ESPHome connection closed"
            disconnected.set()

        def on_state(state: Any) -> None:
            with self._lock:
                if self._session is session and not disconnected.is_set() and not stop.is_set():
                    self._on_state(state)

        try:
            await asyncio.wait_for(client.connect(on_stop=on_stop, login=True), timeout=6)
            entity_info, _services = await asyncio.wait_for(client.list_entities_services(), timeout=6)
            entities: dict[int, str] = {}
            for entity in entity_info:
                name = str(getattr(entity, "name", "") or getattr(entity, "object_id", "") or "").lower()
                key_value = getattr(entity, "key", None)
                if key_value is not None:
                    entities[int(key_value)] = name
            with self._lock:
                if self._session is not session or disconnected.is_set() or stop.is_set():
                    return
                self._entities = entities
                self._values = {}
                self._value_ts = {}
                self._connected = True
                self._last_error = None

            unsubscribe = client.subscribe_states(on_state)
            last_progress = {name: time.monotonic() for name in CRITICAL_SENSOR_FIELDS}
            last_measurement: dict[str, float | None] = {}
            while not stop.is_set():
                if disconnected.is_set():
                    raise ConnectionError("ESPHome connection closed")
                with self._lock:
                    if self._session is not session:
                        return
                now_mono = time.monotonic()
                snapshot = self.cached_snapshot()
                for name in CRITICAL_SENSOR_FIELDS:
                    stamp = snapshot.measurement_ts(name)
                    if stamp is not None and stamp != last_measurement.get(name):
                        last_measurement[name] = stamp
                        last_progress[name] = now_mono
                stalled = [name for name, stamp in last_progress.items()
                           if now_mono - stamp >= ESPHOME_RECONNECT_STALE_S]
                if stalled:
                    raise TimeoutError("ESPHome electrical measurements stopped: " + ", ".join(stalled))
                try:
                    await asyncio.wait_for(disconnected.wait(), timeout=min(1.0, ESPHOME_RECONNECT_STALE_S))
                except asyncio.TimeoutError:
                    pass
        except Exception as exc:
            with self._lock:
                if self._session is session:
                    self._connected = False
                    self._last_error = str(exc)
            raise
        finally:
            with self._lock:
                if self._session is session:
                    self._session = None
                    self._connected = False
                    if stop.is_set():
                        self._last_error = "ESPHome provider stopped"
            if callable(unsubscribe):
                try:
                    unsubscribe()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(client.disconnect(force=True), timeout=2)
            except Exception:
                pass

    def _on_state(self, state: Any) -> None:
        key_value = getattr(state, "key", None)
        if key_value is not None:
            with self._lock:
                self._values[int(key_value)] = None if getattr(state, "missing_state", False) else getattr(state, "state", None)
                self._value_ts[int(key_value)] = _now()
                self._last_update_ts = self._value_ts[int(key_value)]
                self._connected = True
                self._last_error = None


def _set_control_sample_time(snapshot: SensorSnapshot) -> None:
    stamps = [snapshot.measurement_ts(name) for name in CRITICAL_SENSOR_FIELDS]
    snapshot.ts = min(stamps) if all(stamp is not None for stamp in stamps) else None


def _fill_grid_split(snapshot: SensorSnapshot) -> None:
    phase_names = ("l1_power_w", "l2_power_w", "l3_power_w")
    if snapshot.grid_total_w is None and all(getattr(snapshot, name) is not None for name in phase_names):
        snapshot.grid_total_w = sum(getattr(snapshot, name) for name in phase_names)
        if snapshot.field_ts:
            stamps = [snapshot.measurement_ts(name) for name in phase_names]
            snapshot.field_ts["grid_total_w"] = min(stamps) if all(stamp is not None for stamp in stamps) else None
    # HA/ESPHome import/export are templates that may republish an old Modbus
    # total every second. Only the raw total or all three physical phases count.
    if (snapshot.grid_total_w is None and snapshot.source not in {"ha", "esphome"}
            and snapshot.import_total_w is not None and snapshot.export_total_w is not None):
        snapshot.grid_total_w = snapshot.import_total_w - snapshot.export_total_w
        if snapshot.field_ts:
            stamps = [snapshot.measurement_ts(name) for name in ("import_total_w", "export_total_w")]
            snapshot.field_ts["grid_total_w"] = min(stamps) if all(stamp is not None for stamp in stamps) else None
    if snapshot.grid_total_w is not None:
        snapshot.import_total_w = max(snapshot.grid_total_w, 0.0)
        snapshot.export_total_w = max(-snapshot.grid_total_w, 0.0)
        if snapshot.field_ts:
            snapshot.field_ts["import_total_w"] = snapshot.measurement_ts("grid_total_w")
            snapshot.field_ts["export_total_w"] = snapshot.measurement_ts("grid_total_w")


def sensor_snapshot_from_mapping(data: dict[str, Any], source: str, config: ControlConfig) -> SensorSnapshot:
    def number(*names: str) -> float | None:
        return next((value for name in names if (value := _number(data.get(name))) is not None), None)

    fields = {
        "l1_voltage_v": number("l1_voltage_v", "l1_voltage"),
        "l1_current_a": number("l1_current_a", "l1_current"),
        "l1_power_w": number("l1_power_w", "l1_power"),
        "l2_power_w": number("l2_power_w", "l2_power"),
        "l3_power_w": number("l3_power_w", "l3_power"),
        "grid_total_w": number("grid_total_w", "total_power_w"),
        "import_total_w": number("import_total_w", "import_power_w"),
        "export_total_w": number("export_total_w", "export_power_w"),
        "pv_power_w": _number(data.get("pv_power_w") or data.get("pv_w")),
        "pv_battery_soc_pct": _number(data.get("pv_battery_soc_pct") or data.get("pv_battery_soc") or data.get("battery_soc_pct")),
        "pv_battery_power_w": _number(data.get("pv_battery_power_w") or data.get("pv_battery_power")),
        "pv_inverter_connected": _bool_state(data.get("pv_inverter_connected")),
        "ev_plugged": _bool_state(data.get("ev_plugged")),
        "ev_charging": _bool_state(data.get("ev_charging")),
        "ev_soc_pct": _number(data.get("ev_soc_pct")),
    }
    snapshot = SensorSnapshot(
        ok=bool(data.get("ok", True)),
        source=source,
        ts=_number(data.get("ts")),
        field_ts={name: _number(stamp) for name, stamp in data.get("field_ts", {}).items()} if isinstance(data.get("field_ts"), dict) else {},
        error=data.get("error"),
        raw=dict(data),
        **fields,
    )
    _fill_grid_split(snapshot)
    _set_control_sample_time(snapshot)
    return snapshot


class ProviderChain:
    def __init__(self, providers: list[SensorProvider]):
        self.providers = providers
        self.last_errors: dict[str, str] = {}

    def read_snapshot(self, config: ControlConfig) -> SensorSnapshot:
        self.last_errors = {}
        for index, provider in enumerate(self.providers):
            snapshot = provider.read_snapshot(config)
            if snapshot.ok and not snapshot.stale(config):
                if snapshot.source == "esphome":
                    # One HA request per cycle: an optional merge must not add
                    # a second timeout before publishing healthy direct SDM.
                    ha_snapshot = self._read_ha_snapshot(config, self.providers[index + 1 :])
                    if isinstance(provider, ESPHomeProvider):
                        # Native updates continued during optional HA I/O; do
                        # not publish the older pre-request copy afterwards.
                        snapshot = provider.cached_snapshot()
                    if snapshot.stale(config):
                        self.last_errors[snapshot.source] = "stale" if snapshot.ok else snapshot.error or "unavailable"
                        if ha_snapshot and ha_snapshot.ok and not ha_snapshot.stale(config):
                            return ha_snapshot
                        continue
                    if ha_snapshot and ha_snapshot.ok and not ha_snapshot.stale(config):
                        reason = _esphome_divergence_reason(snapshot, ha_snapshot, config)
                        if reason:
                            # HA mirrors the same SDM through independently
                            # updated entities; its mixed timestamps are not an
                            # independent meter vote. A complete fresh native
                            # sample remains authoritative, including real zero.
                            # Keep divergence visible without manufacturing a
                            # missing-sensor stop during ordinary load changes.
                            self.last_errors[ha_snapshot.source] = f"electrical mirror divergence: {reason}"
                            snapshot.raw["_selected_over_ha"] = reason
                    elif ha_snapshot is not None:
                        self.last_errors[ha_snapshot.source] = "stale" if ha_snapshot.ok else ha_snapshot.error or "unavailable"
                    if ha_snapshot is not None:
                        self._merge_ha_optional_fields(snapshot, config, [], ha_snapshot=ha_snapshot)
                return snapshot
            if snapshot.ok:
                self.last_errors[snapshot.source] = "stale"
            else:
                self.last_errors[snapshot.source] = snapshot.error or "unavailable"
        return SensorSnapshot(ok=False, source="none", error="; ".join(f"{k}: {v}" for k, v in self.last_errors.items()))

    def _merge_ha_optional_fields(
        self,
        selected: SensorSnapshot,
        config: ControlConfig,
        remaining_providers: list[SensorProvider],
        ha_snapshot: SensorSnapshot | None = None,
    ) -> None:
        optional_fields = (
            "ev_plugged",
            "ev_charging",
            "ev_soc_pct",
            "pv_power_w",
            "pv_battery_soc_pct",
            "pv_battery_power_w",
            "pv_inverter_connected",
        )
        if ha_snapshot is None:
            ha_snapshot = self._read_ha_snapshot(config, remaining_providers)
        if ha_snapshot is not None:
            if ha_snapshot.ok:
                for field_name in optional_fields:
                    if getattr(selected, field_name) is None and getattr(ha_snapshot, field_name) is not None:
                        setattr(selected, field_name, getattr(ha_snapshot, field_name))
                        if selected.field_ts and field_name in {"ev_soc_pct", "pv_battery_soc_pct", "pv_inverter_connected"}:
                            selected.field_ts[field_name] = (
                                ha_snapshot.measurement_ts(field_name) if field_name in ha_snapshot.field_ts
                                else _number(ha_snapshot.ts)
                            )
                selected.raw.setdefault("_merged_optional_source", "ha")
            else:
                self.last_errors[ha_snapshot.source] = ha_snapshot.error or "optional HA merge unavailable"

    def _read_ha_snapshot(self, config: ControlConfig, providers: list[SensorProvider]) -> SensorSnapshot | None:
        for provider in providers:
            if getattr(provider, "source", None) == "ha":
                return provider.read_snapshot(config)
        return None

    def _read_fresh_ha_snapshot(self, config: ControlConfig, providers: list[SensorProvider]) -> SensorSnapshot | None:
        ha_snapshot = self._read_ha_snapshot(config, providers)
        if ha_snapshot is None:
            return None
        if ha_snapshot.ok and not ha_snapshot.stale(config):
            return ha_snapshot
        if ha_snapshot.ok:
            self.last_errors[ha_snapshot.source] = "stale"
        else:
            self.last_errors[ha_snapshot.source] = ha_snapshot.error or "unavailable"
        return None

    def read_all_snapshots(self, config: ControlConfig) -> dict[str, SensorSnapshot]:
        snapshots: dict[str, SensorSnapshot] = {}
        for provider in self.providers:
            snapshot = provider.read_snapshot(config)
            snapshots[snapshot.source] = snapshot
        return snapshots

    def stop(self) -> None:
        for provider in self.providers:
            stop = getattr(provider, "stop", None)
            if callable(stop):
                stop()


def compare_provider_snapshots(snapshots: dict[str, SensorSnapshot]) -> dict[str, Any]:
    esphome = snapshots.get("esphome")
    ha = snapshots.get("ha")
    fields = [
        "l1_voltage_v",
        "l1_current_a",
        "l1_power_w",
        "l2_power_w",
        "l3_power_w",
        "grid_total_w",
        "import_total_w",
        "export_total_w",
        "pv_power_w",
        "pv_battery_soc_pct",
        "pv_battery_power_w",
    ]
    comparison: dict[str, Any] = {"ok": bool(esphome and esphome.ok and ha and ha.ok), "fields": {}}
    if not comparison["ok"]:
        comparison["reason"] = "both esphome and ha snapshots are required"
        return comparison
    for field_name in fields:
        ev = getattr(esphome, field_name)
        hv = getattr(ha, field_name)
        delta = None if ev is None or hv is None else ev - hv
        comparison["fields"][field_name] = {
            "esphome": ev,
            "ha": hv,
            "delta": delta,
        }
    return comparison


def _esphome_divergence_reason(esphome: SensorSnapshot, ha: SensorSnapshot, config: ControlConfig) -> str | None:
    checks = (
        ("grid_total_w", config.provider_divergence_grid_w),
        ("export_total_w", config.provider_divergence_grid_w),
        ("import_total_w", config.provider_divergence_grid_w),
        ("l1_power_w", config.provider_divergence_phase_w),
        ("l2_power_w", config.provider_divergence_phase_w),
        ("l3_power_w", config.provider_divergence_phase_w),
        ("l1_current_a", config.provider_divergence_current_a),
    )
    for field_name, threshold in checks:
        ev = getattr(esphome, field_name)
        hv = getattr(ha, field_name)
        if ev is None or hv is None:
            continue
        delta = abs(float(ev) - float(hv))
        if delta > threshold:
            return f"{field_name} delta {delta:.1f} > {threshold:.1f}"
    return None




def sensor_allows_local_fallback(sensor: SensorSnapshot, config: ControlConfig, now: float) -> bool:
    """Only the direct ESPHome provider is valid for autonomous HA-loss fallback."""
    return sensor.source == "esphome" and sensor.ok and not sensor.stale(config, now)


def _kitcom_values_from_raw(raw: dict[str, Any]) -> dict[str, Any]:
    kitcom = raw.get("kitcom") if isinstance(raw.get("kitcom"), dict) else {}
    if kitcom.get("ok") is False:
        return {}
    values = kitcom.get("values") if isinstance(kitcom.get("values"), dict) else {}
    return values


def _kitcom_current_from_last_command(last_command: dict[str, Any] | None) -> int | None:
    if not isinstance(last_command, dict) or last_command.get("backend") != "kitcom_usb" or last_command.get("ok") is not True:
        return None
    if last_command.get("started_via") == "kitcom_cauok":
        # While idle, CC? may still show the old limit after a valid CC ACK.
        # Once authorized, only the post-CAUOK observation confirms active CC.
        for step in reversed(last_command.get("steps") or []):
            if not isinstance(step, dict) or step.get("kind") != "kitcom_authorization" or step.get("authorized") is not True:
                continue
            authorization = step.get("response")
            if not isinstance(authorization, dict) or authorization.get("ok") is not True:
                continue
            after = authorization.get("after")
            values = after.get("values") if isinstance(after, dict) and isinstance(after.get("values"), dict) else {}
            value = _number(values.get("cc"))
            if value is not None:
                return int(round(value))
            for write in reversed(authorization.get("writes") or []):
                if not isinstance(write, dict) or write.get("command") != "CAUOK":
                    continue
                values = write.get("values") if isinstance(write.get("values"), dict) else {}
                value = _number(values.get("cc"))
                if str(values.get("c_a_u")) == "1" and value is not None:
                    return int(round(value))
        return None
    response = last_command.get("response")
    if not isinstance(response, dict):
        return None
    after = response.get("after")
    values = after.get("values") if isinstance(after, dict) and isinstance(after.get("values"), dict) else {}
    value = _number(values.get("cc"))
    if value is None and last_command.get("kitcom_command") == "CCS":
        value = _number(values.get("ccs"))
    return int(round(value)) if value is not None else None


def control_setpoint_from_wallbox(config: ControlConfig, wallbox: WallboxSnapshot) -> tuple[int | None, str]:
    if isinstance(wallbox.raw, dict):
        values = _kitcom_values_from_raw(wallbox.raw)
        value = _number(values.get("cc"))
        if value is not None:
            return int(round(value)), "kitcom_cc"
        if wallbox.raw.get("operational_source") in {"kitcom_usb", "rs485_modbus"}:
            return None, "kitcom_current_unknown"
    return wallbox.setpoint_a, "wallbox_setpoint"


def ev_soc_fresh_for_boost(sensors: SensorSnapshot, now: float) -> bool:
    stamp = sensors.measurement_ts("ev_soc_pct")
    return bool(sensors.ev_soc_pct is not None and stamp is not None
                and 0 <= now - stamp <= EV_SOC_BOOST_MAX_AGE_S)


def effective_grid_policy(config: ControlConfig, sensors: SensorSnapshot, mode: str,
                          now: float) -> tuple[bool, float]:
    """Temporary grid headroom below a configurable EV SOC, with no config mutation."""
    boost_active = bool(
        config.mode == "raspi_auto" and mode == "raspi_auto"
        and not config.grid_charge_enabled
        and config.ev_grid_boost_until_soc_pct > 0.0
        and ev_soc_fresh_for_boost(sensors, now)
        and sensors.ev_soc_pct < config.ev_grid_boost_until_soc_pct
    )
    if not boost_active:
        return False, config.grid_target_w
    # Keep an operating reserve beneath the contracted hard cap. Physical
    # SDM/L1 soft limits and the final serial admission may lower this further.
    return True, max(0.0, min(config.ev_grid_boost_target_w,
                              config.contract_soft_w, config.contract_hard_w - 600.0))


def renewable_completion_active(config: ControlConfig, sensors: SensorSnapshot, mode: str,
                                now: float) -> bool:
    """After the temporary grid boost, finish on local energy only."""
    return bool(
        config.mode == "raspi_auto" and mode == "raspi_auto"
        and not config.grid_charge_enabled
        and config.ev_grid_boost_until_soc_pct > 0.0
        and (not ev_soc_fresh_for_boost(sensors, now)
             or sensors.ev_soc_pct >= config.ev_grid_boost_until_soc_pct)
    )


def automatic_current_ceiling(
    config: ControlConfig, sensors: SensorSnapshot, wallbox: WallboxSnapshot,
    runtime: ControlRuntime, current_setpoint: int,
) -> tuple[int, dict[str, Any]]:
    """Bound an automatic increase before proposing it to the wire guard.

    Never infer actual draw from the advertised pilot limit. In particular,
    all load measurements must follow the last attempted current write before
    the existing EV load can be subtracted from the projected new demand.
    The final serial admission independently rechecks the latest measurements.
    """
    voltage = sensors.l1_voltage_v or config.voltage_default
    raw = wallbox.raw if isinstance(wallbox.raw, dict) else {}
    kitcom = raw.get("kitcom") if isinstance(raw.get("kitcom"), dict) else {}
    observed_at = _number(kitcom.get("ts"))
    actual_a, actual_w = _number(wallbox.instant_current_a), _number(wallbox.ev_power_w)
    last_write = runtime.last_current_attempt_ts or 0.0
    fresh_draw = bool(
        wallbox.connected and wallbox.charging
        and observed_at is not None and observed_at > last_write
        and 0 <= runtime.now - observed_at <= min(config.sensor_stale_s, SAFETY_SENSOR_MAX_AGE_S)
        and all((sensors.measurement_ts(name) or 0) > last_write for name in CRITICAL_SENSOR_FIELDS)
        and actual_a is not None and actual_a >= 0 and actual_w is not None and actual_w >= 0
    )
    credit = min(actual_a, actual_w / voltage, current_setpoint) if fresh_draw else 0.0
    # SDM current is an RMS magnitude even when L1 exports. Preserve the same
    # conservative current projection as serial admission; power keeps its sign.
    soft_ceiling = math.floor(credit + min(
        config.l1_current_soft_a - sensors.l1_current_a,
        (config.l1_power_soft_w - sensors.l1_power_w) / voltage,
    ))
    hard_headroom = min(
        config.l1_current_hard_a - sensors.l1_current_a,
        (config.l1_power_hard_w - sensors.l1_power_w) / voltage,
        (config.contract_hard_w - sensors.grid_total_w) / voltage,
    )
    # Admission uses strict '<': an integer exactly on the hard boundary fails.
    hard_ceiling = math.ceil(credit + hard_headroom) - 1
    ceiling = min(config.max_amps, soft_ceiling, hard_ceiling)
    return ceiling, {"automatic_current_ceiling_a": ceiling,
                     "credited_ev_current_a": round(credit, 3),
                     "ev_draw_credit_fresh": fresh_draw}


def compute_decision(
    config: ControlConfig,
    sensors: SensorSnapshot,
    wallbox: WallboxSnapshot,
    runtime: ControlRuntime,
) -> ControlDecision:
    config = config.normalized()
    mode = runtime.effective_mode if runtime.effective_mode in CONTROL_MODES else config.mode
    voltage = sensors.l1_voltage_v or config.voltage_default
    snapshot_setpoint, snapshot_setpoint_source = control_setpoint_from_wallbox(config, wallbox)
    control_setpoint = runtime.control_setpoint_a if runtime.control_setpoint_a is not None else snapshot_setpoint
    control_setpoint_source = runtime.control_setpoint_source if runtime.control_setpoint_a is not None else snapshot_setpoint_source
    current_setpoint = control_setpoint or config.min_amps
    grid_total = sensors.grid_total_w
    import_total = sensors.import_total_w
    if import_total is None and grid_total is not None:
        # Match the independent supervisor even if only signed SDM power is available.
        import_total = max(0.0, grid_total)
    export_total = sensors.export_total_w
    sensor_stale = sensors.stale(config, runtime.now)
    ev_grid_boost_active, effective_grid_target_w = effective_grid_policy(config, sensors, mode, runtime.now)
    ev_renewable_completion_active = renewable_completion_active(config, sensors, mode, runtime.now)
    ev_soc_stamp = sensors.measurement_ts("ev_soc_pct")

    details = {
        "mode": mode,
        "sensor_stale": sensor_stale,
        "grid_total_w": grid_total,
        "import_total_w": import_total,
        "export_total_w": export_total,
        "pv_power_w": sensors.pv_power_w,
        "pv_battery_soc_pct": sensors.pv_battery_soc_pct,
        "pv_battery_start_soc_pct": config.pv_battery_start_soc_pct,
        "ev_soc_pct": sensors.ev_soc_pct,
        "ev_soc_fresh_for_boost": ev_soc_fresh_for_boost(sensors, runtime.now),
        "ev_soc_age_s": None if ev_soc_stamp is None else round(max(0.0, runtime.now - ev_soc_stamp), 1),
        "ev_grid_boost_active": ev_grid_boost_active,
        "ev_renewable_completion_active": ev_renewable_completion_active,
        "ev_low_soc_force_start_pct": config.ev_low_soc_force_start_pct,
        "wallbox_status": wallbox.status,
        "wallbox_setpoint_a": wallbox.setpoint_a,
        "wallbox_control_setpoint_a": control_setpoint,
        "wallbox_control_setpoint_source": control_setpoint_source,
        "wallbox_instant_current_a": wallbox.instant_current_a,
        "wallbox_charging": wallbox.charging,
    }

    # Missing electrical feedback revokes charging permission in every mode.
    # Cached idle/unknown status cannot establish that an attached EV is safe.
    if sensor_stale:
        charge_possible = wallbox.charging or not wallbox.connected or wallbox.ev_connected is not False
        details["invalid_sensor_fields"] = sensors.invalid_control_fields(config, runtime.now)
        return ControlDecision(
            action="stop" if charge_possible else "noop",
            reason="sensor_stale_stop" if charge_possible else "sensor_stale_idle",
            safety_state="sensor_stale", source="SAFETY", may_increase=False, details=details,
        )

    # Hard electrical limits always outrank control ownership.  A manual
    # override suspends smart modulation, never contract/L1 protection.
    hard_l1 = (sensors.l1_current_a is not None and sensors.l1_current_a >= config.l1_current_hard_a) or (
        sensors.l1_power_w is not None and sensors.l1_power_w >= config.l1_power_hard_w
    )
    hard_contract = import_total is not None and import_total >= config.contract_hard_w
    details["hard_l1"] = hard_l1
    details["hard_contract"] = hard_contract
    details["contract_hard_w"] = config.contract_hard_w
    details["net_grid_import_w"] = import_total
    if (hard_l1 or hard_contract) and (wallbox.charging or not wallbox.connected or wallbox.ev_connected is not False):
        if not wallbox.connected or not wallbox.charging or control_setpoint is None or current_setpoint <= config.min_amps:
            return ControlDecision(
                action="stop",
                reason="hard_limit_stop",
                safety_state="hard_limit",
                source="SAFETY",
                may_increase=False,
                details=details,
            )
        voltage = max(1.0, sensors.l1_voltage_v or config.voltage_default)
        reduction_a = config.min_change_delta_a
        if hard_contract and import_total is not None:
            reduction_a = max(
                reduction_a,
                math.ceil(max(0.0, import_total - config.contract_soft_w) / voltage),
            )
        if sensors.l1_current_a is not None and sensors.l1_current_a >= config.l1_current_hard_a:
            reduction_a = max(
                reduction_a,
                math.ceil(max(0.0, sensors.l1_current_a - config.l1_current_soft_a)),
            )
        if sensors.l1_power_w is not None and sensors.l1_power_w >= config.l1_power_hard_w:
            reduction_a = max(
                reduction_a,
                math.ceil(max(0.0, sensors.l1_power_w - config.l1_power_soft_w) / voltage),
            )
        raw_target = current_setpoint - reduction_a
        details["hard_limit_reduction_a"] = reduction_a
        details["hard_limit_raw_target_a"] = raw_target
        details["hard_limit_voltage_v"] = voltage
        if raw_target < config.min_amps:
            details["hard_limit_target_a"] = None
            return ControlDecision(
                action="stop",
                reason="hard_limit_stop",
                safety_state="hard_limit",
                source="SAFETY",
                may_increase=False,
                details=details,
            )
        target = raw_target
        details["hard_limit_target_a"] = target
        return ControlDecision(
            action="set_current",
            target_amps=target,
            reason="hard_limit_reduce",
            safety_state="hard_limit",
            source="SAFETY",
            may_increase=False,
            details=details,
        )

    if mode == "off":
        return ControlDecision(reason="mode_off", details=details)
    if mode == "manual" or runtime.manual_override_active:
        return ControlDecision(reason="manual_override_active", details=details)
    if not wallbox.connected:
        details["wallbox_connected"] = False
        return ControlDecision(
            reason="wallbox_offline",
            safety_state="offline",
            source="SAFETY",
            details=details,
        )
    if mode == "ha_primary":
        if runtime.ha_heartbeat_stale:
            if sensor_allows_local_fallback(sensors, config, runtime.now):
                details["fallback"] = "raspi_auto"
                mode = "raspi_auto"
            else:
                details["fallback"] = "safe_no_local_provider"
                mode = "safe"
        else:
            return ControlDecision(reason="ha_primary_waiting_for_targets", source="HA", details=details)
    if mode == "safe":
        if wallbox.charging or wallbox.status in {"KitComState:C", "KitComState:E"}:
            return ControlDecision(action="stop", reason="safe_mode_stop", safety_state="safe", source="SAFETY", details=details)
        return ControlDecision(reason="safe_mode_idle", safety_state="safe", source="SAFETY", details=details)

    if wallbox.ev_connected is False:
        return ControlDecision(reason="ev_not_connected", details=details)

    # Native authorization and measured draw are independent. Do not send
    # another start while an authorized vehicle is waiting for current.
    if wallbox.status in {"KitComState:C", "KitComState:E"} and not wallbox.charging:
        return ControlDecision(reason="wallbox_current_unknown" if wallbox.instant_current_a is None
                               else "wallbox_waiting_for_draw", may_increase=False, details=details)

    if grid_total is None:
        return ControlDecision(reason="grid_total_unavailable", safety_state="sensor_incomplete", may_increase=False, details=details)

    if not wallbox.charging and runtime.restart_block_reason:
        return ControlDecision(reason=runtime.restart_block_reason, safety_state="recovery", may_increase=False, details=details)

    effective_import_stop_threshold_w = (config.contract_hard_w if ev_grid_boost_active
                                         else config.import_stop_threshold_w)
    details["effective_grid_target_w"] = effective_grid_target_w
    if (runtime.actuation_guard_active
            and not (ev_renewable_completion_active and wallbox.charging
                     and (import_total or 0.0) > config.import_reduce_threshold_w)):
        return ControlDecision(reason="actuation_in_progress", safety_state="cooldown", details=details)

    # No measured load means no credit for existing EV consumption.
    # Keep the actual reading unknown in all status and chart payloads.
    ev_power_w = _number(wallbox.ev_power_w) or 0.0
    target_ev_w = ev_power_w + (effective_grid_target_w - grid_total)
    target_amps_raw = math.floor(target_ev_w / voltage)
    details["target_ev_w"] = round(target_ev_w, 1)
    details["target_amps_raw"] = target_amps_raw

    available_export = export_total or max(-grid_total, 0.0)
    start_threshold = config.min_amps * voltage + config.export_start_margin_w
    pv_start_power_threshold = config.min_amps * voltage + config.plug_start_min_export_w
    pv_battery_ready = (
        sensors.pv_battery_soc_pct is not None
        and sensors.pv_battery_soc_pct >= config.pv_battery_start_soc_pct
    )
    battery_soc_ts = sensors.measurement_ts("pv_battery_soc_pct")
    battery_soc_fresh = bool(
        battery_soc_ts is not None
        and 0 <= runtime.now - battery_soc_ts <= PV_BATTERY_SOC_MAX_AGE_S
    )
    inverter_connection_ts = sensors.measurement_ts("pv_inverter_connected")
    inverter_connection_fresh = bool(
        sensors.pv_inverter_connected is True and inverter_connection_ts is not None
        and 0 <= runtime.now - inverter_connection_ts <= PV_INVERTER_CONNECTION_MAX_AGE_S
    )
    renewable_battery_ready = pv_battery_ready and battery_soc_fresh and inverter_connection_fresh
    if ev_renewable_completion_active and not renewable_battery_ready:
        # Hold measured export above the PV-only continuation floor. A -100 W
        # target would otherwise modulate into the <300 W stop band.
        effective_grid_target_w = min(
            effective_grid_target_w,
            -config.plug_start_min_export_w - 100.0,
        )
        target_ev_w = ev_power_w + (effective_grid_target_w - grid_total)
        target_amps_raw = math.floor(target_ev_w / voltage)
        details["effective_grid_target_w"] = effective_grid_target_w
        details["target_ev_w"] = round(target_ev_w, 1)
        details["target_amps_raw"] = target_amps_raw
    pv_power_ready = sensors.pv_power_w is not None and sensors.pv_power_w >= pv_start_power_threshold
    grid_start_ok = (import_total or 0.0) <= config.import_reduce_threshold_w
    projected_low_soc_start_import_w = (import_total or max(grid_total, 0.0)) + (config.min_amps * voltage)
    projected_low_soc_start_l1_current_a = (sensors.l1_current_a or 0.0) + config.min_amps
    projected_low_soc_start_l1_power_w = (sensors.l1_power_w or 0.0) + (config.min_amps * voltage)
    low_soc_start_requested = (
        not ev_renewable_completion_active
        and config.plug_auto_start
        and wallbox.ev_connected is not False
        and sensors.ev_soc_pct is not None
        and config.ev_low_soc_force_start_pct > 0.0
        and sensors.ev_soc_pct <= config.ev_low_soc_force_start_pct
    )
    low_soc_start_safe = (
        projected_low_soc_start_import_w < config.contract_hard_w
        and projected_low_soc_start_l1_current_a < config.l1_current_hard_a
        and projected_low_soc_start_l1_power_w < config.l1_power_hard_w
    )
    renewable_start_soft_safe = (
        projected_low_soc_start_import_w < config.contract_soft_w
        and projected_low_soc_start_l1_current_a <= config.l1_current_soft_a
        and projected_low_soc_start_l1_power_w <= config.l1_power_soft_w
    )
    # Explicit grid charging is an operator/profile intent, independent of
    # optional Kia SOC/PV telemetry. Start at the configured minimum, then let
    # ordinary modulation track the budget. Existing recovery/electrical gates
    # above and the final serial admission remain authoritative.
    grid_charge_requested = (
        (config.grid_charge_enabled or ev_grid_boost_active)
        and config.plug_auto_start
        and wallbox.ev_connected is True
        and effective_grid_target_w >= config.min_amps * voltage
    )
    projected_grid_start_w = max(grid_total + config.min_amps * voltage, 0.0)
    grid_charge_start_safe = (
        projected_grid_start_w <= effective_grid_target_w
        and projected_grid_start_w < config.contract_hard_w
        and projected_low_soc_start_l1_current_a < config.l1_current_hard_a
        and projected_low_soc_start_l1_power_w < config.l1_power_hard_w
    )
    details["start_threshold_w"] = round(start_threshold, 1)
    details["plug_start_min_export_w"] = round(config.plug_start_min_export_w, 1)
    details["pv_start_power_threshold_w"] = round(pv_start_power_threshold, 1)
    details["pv_battery_ready"] = pv_battery_ready
    details["renewable_battery_ready"] = renewable_battery_ready
    details["battery_soc_fresh"] = battery_soc_fresh
    details["pv_battery_soc_age_s"] = (None if battery_soc_ts is None
                                       else round(max(0.0, runtime.now - battery_soc_ts), 1))
    details["pv_inverter_connected"] = sensors.pv_inverter_connected
    details["pv_inverter_connection_fresh"] = inverter_connection_fresh
    details["pv_inverter_connection_age_s"] = (
        None if inverter_connection_ts is None else round(max(0.0, runtime.now - inverter_connection_ts), 1))
    details["renewable_probe_backoff_remaining_s"] = round(runtime.renewable_probe_backoff_remaining_s, 1)
    details["pv_power_ready"] = pv_power_ready
    details["grid_start_ok"] = grid_start_ok
    details["low_soc_start_requested"] = low_soc_start_requested
    details["low_soc_start_safe"] = low_soc_start_safe
    details["renewable_start_soft_safe"] = renewable_start_soft_safe
    details["grid_charge_enabled"] = config.grid_charge_enabled
    details["grid_charge_requested"] = grid_charge_requested
    details["grid_charge_start_safe"] = grid_charge_start_safe
    details["projected_grid_start_w"] = round(projected_grid_start_w, 1)
    details["projected_low_soc_start_import_w"] = round(projected_low_soc_start_import_w, 1)
    details["projected_low_soc_start_l1_current_a"] = round(projected_low_soc_start_l1_current_a, 2)
    details["projected_low_soc_start_l1_power_w"] = round(projected_low_soc_start_l1_power_w, 1)

    if wallbox.charging:
        if ev_renewable_completion_active:
            # Once the selected EV SOC is reached, stop taking grid energy.
            # The native SDM reading is the feedback; optional inverter power
            # is not required for each current step.
            if (import_total or 0.0) > config.import_reduce_threshold_w:
                reduction = max(config.min_change_delta_a,
                                math.ceil(((import_total or 0.0) - 100.0) / voltage))
                target = current_setpoint - reduction
                details["renewable_import_reduction_a"] = reduction
                if target < config.min_amps:
                    return ControlDecision(action="stop", reason="ev_renewable_grid_import_stop", details=details)
                return ControlDecision(action="set_current", target_amps=target,
                                       reason="ev_renewable_grid_import_reduce", may_increase=False, details=details)
            if not renewable_battery_ready:
                # Below the home-battery reserve, Solarman watt readings are
                # only diagnostics. Require surplus at the physical SDM meter.
                if available_export < config.plug_start_min_export_w:
                    return ControlDecision(action="stop", reason="ev_renewable_source_unavailable", details=details)
            elif (import_total or 0.0) <= 100.0:
                # Probe the battery/solar headroom one pilot step at a time.
                # A later SDM sample either permits another step or reverses it.
                step_a = max(2, config.min_change_delta_a)
                if (runtime.renewable_probe_backoff_remaining_s > 0
                        and available_export < step_a * voltage + 100.0):
                    return ControlDecision(reason="ev_renewable_probe_backoff", details=details)
                target_amps_raw = current_setpoint + step_a
                target_ev_w = target_amps_raw * voltage
                details["target_ev_w"] = round(target_ev_w, 1)
                details["target_amps_raw"] = target_amps_raw
            else:
                return ControlDecision(reason="ev_renewable_grid_hold", details=details)
        if target_ev_w < config.min_amps * voltage:
            details["below_min_stable_s"] = runtime.below_min_stable_s
            details["import_stable_s"] = runtime.import_stable_s
            actual_current_at_min = bool(
                wallbox.instant_current_a is not None
                and wallbox.instant_current_a > 0.0
                and wallbox.instant_current_a <= config.min_amps + 0.75
            )
            details["actual_current_at_min"] = actual_current_at_min
            if low_soc_start_requested:
                if (
                    current_setpoint > config.min_amps
                    and current_setpoint - config.min_amps >= config.min_change_delta_a
                    and not actual_current_at_min
                ):
                    return ControlDecision(
                        action="set_current",
                        target_amps=config.min_amps,
                        reason="ev_low_soc_reduce_to_min",
                        may_increase=False,
                        details=details,
                    )
                return ControlDecision(reason="ev_low_soc_hold_min", details=details)
            if (
                actual_current_at_min
                and (import_total or 0.0) >= effective_import_stop_threshold_w
                and runtime.import_stable_s >= config.stop_import_stable_s
            ):
                return ControlDecision(action="stop", reason="target_below_min_stop", details=details)
            if (
                current_setpoint > config.min_amps
                and current_setpoint - config.min_amps >= config.min_change_delta_a
                and (import_total or 0.0) >= config.import_reduce_threshold_w
                and not actual_current_at_min
            ):
                return ControlDecision(
                    action="set_current",
                    target_amps=config.min_amps,
                    reason="target_below_min_reduce",
                    may_increase=False,
                    details=details,
                )
            if (import_total or 0.0) >= effective_import_stop_threshold_w:
                if runtime.import_stable_s >= config.stop_import_stable_s:
                    return ControlDecision(action="stop", reason="target_below_min_stop", details=details)
                return ControlDecision(reason="import_stop_waiting_stability", details=details)
            if runtime.below_min_stable_s >= config.stop_import_stable_s:
                return ControlDecision(reason="target_below_min_hold_min", details=details)
            return ControlDecision(reason="target_below_min_waiting_stability", details=details)

        if import_total is not None and import_total >= effective_import_stop_threshold_w:
            details["import_stable_s"] = runtime.import_stable_s
            if low_soc_start_requested:
                if current_setpoint > config.min_amps and current_setpoint - config.min_amps >= config.min_change_delta_a:
                    return ControlDecision(
                        action="set_current",
                        target_amps=config.min_amps,
                        reason="ev_low_soc_reduce_to_min_import",
                        may_increase=False,
                        details=details,
                    )
                return ControlDecision(reason="ev_low_soc_hold_min_import", details=details)
            if runtime.import_stable_s >= config.stop_import_stable_s:
                return ControlDecision(action="stop", reason="target_below_min_stop", details=details)
            return ControlDecision(reason="import_stop_waiting_stability", details=details)

        target_amps = max(config.min_amps, min(config.max_amps, target_amps_raw))
        ceiling, ceiling_details = automatic_current_ceiling(config, sensors, wallbox, runtime, current_setpoint)
        details.update(ceiling_details)
        # Proactively reduce measured L1 excess towards the existing soft
        # setpoints. Do not derive a reduction from actual/advertised EV ratio:
        # that would alternate limits when the vehicle draws less than allowed.
        soft_excess = max(
            sensors.l1_current_a - config.l1_current_soft_a,
            (sensors.l1_power_w - config.l1_power_soft_w) / voltage,
        )
        if soft_excess > 0:
            target_amps = min(target_amps, max(config.min_amps, current_setpoint - math.ceil(soft_excess)))
            details["automatic_l1_soft_reduction_a"] = math.ceil(soft_excess)
        elif target_amps > current_setpoint:
            # If measurements cannot admit an increase, keep the present safe
            # charging level while waiting for fresh feedback instead of trying
            # the same rejected max repeatedly (or unnecessarily dropping to 8 A).
            target_amps = max(current_setpoint, min(target_amps, ceiling))
        delta = target_amps - current_setpoint
        if abs(delta) < config.min_change_delta_a:
            return ControlDecision(target_amps=target_amps, reason="delta_below_threshold", details=details)
        if (delta > 0 and runtime.last_restart_age_s is not None
                and runtime.last_restart_age_s < config.min_seconds_between_restarts):
            return ControlDecision(
                target_amps=target_amps,
                reason="restart_cooldown",
                safety_state="cooldown",
                details=details,
            )
        return ControlDecision(action="set_current", target_amps=target_amps,
                               reason="ev_renewable_step" if ev_renewable_completion_active and renewable_battery_ready
                               else "grid_balance_adjust", details=details)

    if grid_charge_requested:
        if grid_charge_start_safe:
            return ControlDecision(action="start", target_amps=config.min_amps, reason="grid_charge_min_start", details=details)
        return ControlDecision(reason="grid_charge_waiting_guardrail", safety_state="guardrail", may_increase=False, details=details)
    if available_export >= start_threshold:
        if runtime.export_stable_s < config.start_export_stable_s:
            return ControlDecision(reason="export_waiting_stability", details=details)
        target_amps = max(config.min_amps, min(config.max_amps, target_amps_raw))
        ceiling, ceiling_details = automatic_current_ceiling(config, sensors, wallbox, runtime, current_setpoint)
        details.update(ceiling_details)
        if ceiling < config.min_amps:
            return ControlDecision(reason="export_waiting_guardrail", safety_state="guardrail", may_increase=False, details=details)
        target_amps = min(target_amps, ceiling)
        return ControlDecision(action="start", target_amps=target_amps, reason="export_stable_start", details=details)
    if low_soc_start_requested:
        if low_soc_start_safe:
            return ControlDecision(action="start", target_amps=config.min_amps, reason="ev_low_soc_min_start", details=details)
        return ControlDecision(reason="ev_low_soc_waiting_guardrail", safety_state="guardrail", may_increase=False, details=details)
    if (ev_renewable_completion_active and config.plug_auto_start
            and wallbox.ev_connected is not False and renewable_battery_ready and grid_start_ok):
        if runtime.renewable_probe_backoff_remaining_s > 0:
            return ControlDecision(reason="ev_renewable_probe_backoff", details=details)
        if low_soc_start_safe and renewable_start_soft_safe:
            return ControlDecision(action="start", target_amps=config.min_amps,
                                   reason="ev_home_battery_start", details=details)
        return ControlDecision(reason="ev_home_battery_waiting_guardrail",
                               safety_state="guardrail", may_increase=False, details=details)
    if (not ev_renewable_completion_active and config.plug_auto_start
            and wallbox.ev_connected is not False and pv_battery_ready and pv_power_ready and grid_start_ok):
        return ControlDecision(action="start", target_amps=config.min_amps, reason="pv_battery_soc_start", details=details)
    if (not ev_renewable_completion_active and config.plug_auto_start
            and wallbox.ev_connected is not False and available_export >= config.plug_start_min_export_w):
        return ControlDecision(action="start", target_amps=config.min_amps, reason="plug_auto_min_start", details=details)
    if ev_renewable_completion_active:
        return ControlDecision(reason="not_enough_export", details=details)
    if sensors.pv_battery_soc_pct is not None and sensors.pv_battery_soc_pct < config.pv_battery_start_soc_pct:
        return ControlDecision(reason="pv_battery_waiting_soc", details=details)
    if pv_battery_ready and not pv_power_ready:
        return ControlDecision(reason="pv_battery_ready_waiting_pv", details=details)
    if pv_battery_ready and pv_power_ready and not grid_start_ok:
        return ControlDecision(reason="pv_battery_ready_grid_import", details=details)
    return ControlDecision(reason="not_enough_export", details=details)


def load_config(path: Path) -> ControlConfig:
    if not path.exists():
        return ControlConfig()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ControlConfig()
    data: dict[str, Any]
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        data = loaded if isinstance(loaded, dict) else {}
    except Exception:
        try:
            loaded = json.loads(text)
            data = loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            data = _parse_flat_yaml(text)
    return config_from_mapping(data)


def _parse_flat_yaml(text: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, raw_value = line.split(":", 1)
        key = key.strip()
        value = raw_value.strip().strip('"').strip("'")
        if not key:
            continue
        lower = value.lower()
        if lower in {"true", "false"}:
            data[key] = lower == "true"
        else:
            number = _number(value)
            data[key] = number if number is not None else value
    return data


def config_from_mapping(data: dict[str, Any]) -> ControlConfig:
    defaults = asdict(ControlConfig())
    clean: dict[str, Any] = {}
    for key, default in defaults.items():
        if key not in data:
            continue
        value = data[key]
        if isinstance(default, bool):
            clean[key] = bool(value) if not isinstance(value, str) else value.strip().lower() in {"true", "1", "yes", "on"}
        elif isinstance(default, int) and not isinstance(default, bool):
            number = _number(value)
            clean[key] = int(number) if number is not None else default
        elif isinstance(default, float):
            number = _number(value)
            clean[key] = float(number) if number is not None else default
        else:
            clean[key] = str(value)
    return ControlConfig(**{**defaults, **clean}).normalized()


def save_config(path: Path, config: ControlConfig) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = asdict(config.normalized())
    try:
        import yaml  # type: ignore

        text = yaml.safe_dump(data, sort_keys=True)
    except Exception:
        text = json.dumps(data, indent=2, sort_keys=True)
    # Keep the last complete configuration on power loss or a failed write.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            tmp.close()
            Path(tmp.name).unlink(missing_ok=True)


class SmartController:
    def __init__(
        self,
        config_path: str | Path,
        *,
        kitcom_current_sender: Callable[[int, str, str, str], tuple[int, dict[str, Any]]] | None = None,
        kitcom_current_start_sender: Callable[[int, str, str, str], tuple[int, dict[str, Any]]] | None = None,
        kitcom_authorization_sender: Callable[[bool, str, str], tuple[int, dict[str, Any]]] | None = None,
        wallbox_reader: Callable[[ControlConfig, float], WallboxSnapshot] | None = None,
        provider_chain: ProviderChain | None = None,
    ):
        self.monitor_only = False
        self.config_path = Path(config_path)
        self.kitcom_current_sender = kitcom_current_sender
        self.kitcom_current_start_sender = kitcom_current_start_sender
        self.kitcom_authorization_sender = kitcom_authorization_sender
        self.wallbox_reader = wallbox_reader
        self._lock = threading.RLock()
        self._config_io_lock = threading.Lock()
        self._pause_pending = 0
        self._log_queue: queue.Queue = queue.Queue(maxsize=256)
        self._log_shutdown = threading.Event()
        self._log_worker: threading.Thread | None = None
        self._log_dropped = 0
        self._actuation_lock = threading.RLock()
        self._stop_epoch = 0
        self._wallbox_revision = 0
        self._actuation_context = threading.local()
        self._last_current_attempt_ts: float | None = None
        self._renewable_probe_backoff_until: float = 0.0
        self._current_wire_sequence = 0
        self.config = load_config(self.config_path)
        self._manual_session = secrets.token_hex(16) if self.config.mode == "manual" else None
        self._pause_persisted = True if self.config.mode == "safe" else None
        self._pause_warning: str | None = None
        self.mapping_error = False
        try:
            mapping = read_entity_mapping(os.getenv("EVCHARGE_HA_ENTITIES"))
        except (ValueError, OSError):
            mapping = {}
            self.mapping_error = True
        self.solar_entities = {**SOLAR_FOLLOW_STATE_ENTITIES,
                               **{k: [v] for k, v in mapping.get("power", {}).items()}}
        self.history_entities = {**SOLAR_FOLLOW_HISTORY_ENTITIES, **mapping.get("power", {})}
        self.energy_statistics = {**ENERGY_DAILY_STATISTICS, **mapping.get("energy", {})}
        self.provider_chain = provider_chain or ProviderChain([
            ESPHomeProvider(), CachedHAProvider(HAProvider(mapping.get("sensors", {})))
        ])
        self.last_sensor = SensorSnapshot(ok=False, source="none")
        self.last_wallbox = WallboxSnapshot()
        self.last_decision = ControlDecision()
        self.last_command: dict[str, Any] | None = None
        self.last_command_ts: float | None = None
        self.last_restart_ts: float | None = None
        self.actuation_guard_until: float = 0.0
        self.ha_heartbeat_ts: float | None = None
        self.ha_payload: dict[str, Any] = {}
        self.manual_override_until: float = 0.0
        self._last_plug_state: bool | None = None
        self._restore_pending = False
        self._energy_daily_cache: dict[int, tuple[float, dict[str, Any]]] = {}
        self.export_condition_since: float | None = None
        self.import_condition_since: float | None = None
        self.below_min_condition_since: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sensor_thread: threading.Thread | None = None
        self._safety_thread: threading.Thread | None = None
        self._restart_gate: RestartGate | None = None
        self._last_sensor_publish_mono: float | None = None
        self._supervisor_stop_signature: tuple[str, int] | None = None
        self._authorization_uncertain = False
        self._supervisor_stop_ok = False
        self._supervisor_attempt_mono = 0.0
        self._supervisor_reason: str | None = None
        self._supervisor_last_check_mono: float | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        if not self.monitor_only:
            self._arm_restart_gate("startup", delay_s=0.0)
        self._log_shutdown.clear()
        if self._log_worker is None or not self._log_worker.is_alive():
            self._log_worker = threading.Thread(target=self._run_log_writer, name="evcharge-log", daemon=True)
            self._log_worker.start()
        if self.monitor_only:
            # No automatic commands, including unsolicited stops when a meter is absent.
            self._sensor_thread = threading.Thread(target=self._run_sensor_loop, name="evcharge-sensors", daemon=True)
            self._thread = threading.Thread(target=self._observe_wallbox, name="evcharge-monitor", daemon=True)
            self._sensor_thread.start()
            self._thread.start()
            return
        self._sensor_thread = threading.Thread(target=self._run_sensor_loop, name="evcharge-sensors", daemon=True)
        self._safety_thread = threading.Thread(target=self._run_safety_loop, name="evcharge-safety", daemon=True)
        self._sensor_thread.start()
        self._safety_thread.start()
        self._thread = threading.Thread(target=self._run_loop, name="evcharge-smart", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for worker in (self._thread, self._sensor_thread, self._safety_thread):
            if worker:
                worker.join(timeout=5)
        self.provider_chain.stop()
        self._log_shutdown.set()
        if self._log_worker:
            self._log_worker.join(timeout=1)

    def _safety_config(self) -> ControlConfig:
        config = self.config.normalized()
        return replace(config, sensor_stale_s=min(config.sensor_stale_s, SAFETY_SENSOR_MAX_AGE_S))

    def _arm_restart_gate(self, reason: str, *, delay_s: float | None = None) -> None:
        config = self.config.normalized()
        delay = config.min_seconds_between_restarts if delay_s is None else delay_s
        self._restart_gate = RestartGate(reason, time.monotonic() + max(0.0, delay), _now())

    @staticmethod
    def _restart_headroom_ok(config: ControlConfig, sensor: SensorSnapshot, amps: int) -> bool:
        if sensor.stale(config):
            return False
        added_w = amps * sensor.l1_voltage_v
        return bool(
            max(sensor.grid_total_w + added_w, 0.0) < min(config.contract_soft_w, config.contract_hard_w)
            and max(sensor.l1_power_w + added_w, 0.0) < min(config.l1_power_soft_w, config.l1_power_hard_w)
            and sensor.l1_current_a + amps < min(config.l1_current_soft_a, config.l1_current_hard_a)
        )

    def _publish_sensor(self, sensor: SensorSnapshot) -> None:
        # Sole normal writer of telemetry; serial I/O never owns this path.
        with self._lock:
            config = self._safety_config()
            previous = self.last_sensor
            if (not sensor.stale(config) and not previous.stale(config)
                    and any(sensor.measurement_ts(name) < previous.measurement_ts(name) for name in CRITICAL_SENSOR_FIELDS)):
                return  # A provider/cache switch must never move feedback backwards.
            now_mono = time.monotonic()
            publish_gap = self._last_sensor_publish_mono is not None and now_mono - self._last_sensor_publish_mono > config.sensor_stale_s
            self._last_sensor_publish_mono = now_mono
            self.last_sensor = sensor
            gate = self._restart_gate
            if gate is None:
                return
            if publish_gap and gate.stable_since is not None:
                gate = replace(gate, stable_since=None, stable_sample_ts=None)
                self._restart_gate = gate
            sample_ts = sensor.ts
            post_stop = all((sensor.measurement_ts(name) or 0.0) > gate.min_sample_ts for name in CRITICAL_SENSOR_FIELDS)
            if post_stop and self._restart_headroom_ok(config, sensor, config.min_amps):
                if gate.stable_since is None:
                    self._restart_gate = replace(gate, stable_since=time.monotonic(), stable_sample_ts=sample_ts)
            elif gate.stable_since is not None:
                self._restart_gate = replace(gate, stable_since=None, stable_sample_ts=None)

    def _restart_block(self, amps: int) -> dict[str, Any] | None:
        # Called at the serial boundary: no I/O and no controller lock.
        gate = self._restart_gate
        if gate is None:
            return None
        config = self._safety_config()
        sensor = self.last_sensor
        now_mono = time.monotonic()
        remaining = max(0.0, gate.until_mono - now_mono)
        stable_required = max(0.0, config.start_export_stable_s)
        post_stop = all((sensor.measurement_ts(name) or 0.0) > gate.min_sample_ts for name in CRITICAL_SENSOR_FIELDS)
        stable = (
            gate.stable_since is not None and gate.stable_sample_ts is not None
            and now_mono - gate.stable_since >= stable_required
            and (sensor.ts or 0.0) - gate.stable_sample_ts >= stable_required
        )
        if remaining <= 0.0 and stable and post_stop and self._restart_headroom_ok(config, sensor, amps):
            return None
        return {
            "ok": False, "error": "safety restart requires cooldown and stable fresh headroom",
            "safety_state": "recovery", "reason": "safety_restart_cooldown" if remaining else "safety_restart_waiting_headroom",
            "cooldown_remaining_s": remaining, "stop_reason": gate.reason,
        }

    def _read_sensor_once(self) -> SensorSnapshot:
        try:
            sensor = self.provider_chain.read_snapshot(self._safety_config())
        except Exception as exc:
            sensor = SensorSnapshot(ok=False, source="none", error=f"provider read failed: {exc}")
        self._publish_sensor(sensor)
        return sensor

    def _run_sensor_loop(self) -> None:
        while not self._stop.is_set():
            self._read_sensor_once()
            self._stop.wait(1.0)

    def _observe_wallbox(self) -> None:
        # Monitor mode must not require SDM or start the control workers.
        while not self._stop.is_set():
            started_at = time.monotonic()
            with self._lock:
                epoch, revision = self._stop_epoch, self._wallbox_revision
                voltage = self.last_sensor.l1_voltage_v or self.config.voltage_default
            try:
                wallbox = self._wallbox_snapshot(self.config, voltage)
            except Exception:
                wallbox = WallboxSnapshot(connected=False)
            with self._lock:
                if epoch == self._stop_epoch and revision == self._wallbox_revision:
                    self.last_wallbox = wallbox
            elapsed = time.monotonic() - started_at
            self._stop.wait(max(1.0, self.config.control_interval_s - elapsed))

    def _supervise_once(self) -> None:
        self._supervisor_last_check_mono = time.monotonic()
        config = self._safety_config()
        sensor = self.last_sensor
        if sensor.stale(config):
            reason = "sensor_stale_stop"
        elif (max(sensor.grid_total_w, 0.0) >= config.contract_hard_w
              or sensor.l1_power_w >= config.l1_power_hard_w
              or sensor.l1_current_a >= config.l1_current_hard_a):
            reason = "hard_limit_stop"
        elif self._authorization_uncertain:
            reason = "authorization_unconfirmed_stop"
        else:
            self._supervisor_reason = None
            self._supervisor_stop_signature = None
            return
        self._supervisor_reason = reason
        signature = (reason, self._current_wire_sequence)
        if signature == self._supervisor_stop_signature:
            if self._supervisor_stop_ok or time.monotonic() - self._supervisor_attempt_mono < 2.0:
                return
        self._supervisor_stop_signature = signature
        self._supervisor_attempt_mono = time.monotonic()
        self._supervisor_stop_ok = False
        # Preserve the triggering sample before stop I/O: the independent
        # sensor worker may recover while the authorization command is pending.
        trigger_at = _now()
        event = {
            "event": "safety_trigger", "ts": trigger_at, "source": "SAFETY", "reason": reason,
            "trigger_sensor": {
                "source": sensor.source, "ok": sensor.ok, "error": sensor.error,
                "ts": sensor.ts, "invalid_fields": sensor.invalid_control_fields(config, trigger_at),
                "field_age_s": {name: None if sensor.measurement_ts(name) is None else
                                trigger_at - sensor.measurement_ts(name) for name in CRITICAL_SENSOR_FIELDS},
                "grid_total_w": sensor.grid_total_w, "l1_current_a": sensor.l1_current_a,
                "l1_power_w": sensor.l1_power_w, "l1_voltage_v": sensor.l1_voltage_v,
            },
        }
        # Never poll wallbox/RS485 before this stop. CAUNOK can preempt the
        # synchronous start/status reads and invalidates pending authorization.
        try:
            result = self.stop_charging("SAFETY", reason)
            self._supervisor_stop_ok = bool(result.get("ok"))
        finally:
            self._append_control_log(event)

    def _run_safety_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._supervise_once()
            except Exception as exc:
                self._append_control_log({"event": "supervisor_error", "error": str(exc)})
            self._stop.wait(0.5)

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return {"ok": True, "config_path": str(self.config_path), "config": asdict(self.config)}

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Serialize file replacements, but never hold the safety lock over
        # mkdir/fsync/rename. A concurrent STOP must reach the serial sender.
        with self._config_io_lock:
            with self._lock:
                data = asdict(self.config)
                data.update({key: value for key, value in payload.items() if key in data and key != "mode"})
                candidate = config_from_mapping(data)
                epoch = self._stop_epoch
            save_config(self.config_path, candidate)
            with self._lock:
                if self._stop_epoch == epoch:
                    self.config = candidate
                    self._stop_epoch += 1
                    if self.config.mode == "safe":
                        self._pause_persisted, self._pause_warning = True, None
                    if self._restart_gate is not None:
                        self._restart_gate = replace(self._restart_gate, stable_since=None, stable_sample_ts=None)
                    return self.get_config()
                restore = replace(self.config)
            save_config(self.config_path, restore)
            raise ValueError("settings interrupted by stop, check status before retrying")

    def set_mode(self, mode: str, source: str = "MANUAL", *, expected_epoch: int | None = None) -> dict[str, Any]:
        if mode not in CONTROL_MODES:
            raise ValueError(f"mode must be one of: {', '.join(sorted(CONTROL_MODES))}")
        # Don't queue a new mode behind a STOP that is waiting for storage.
        with self._lock:
            if self._pause_pending:
                raise ValueError("stop in progress")
            epoch = self._stop_epoch if expected_epoch is None else expected_epoch
        with self._config_io_lock:
            with self._lock:
                if epoch != self._stop_epoch or self._pause_pending:
                    raise ValueError("mode change interrupted by stop")
                candidate = replace(self.config, mode=mode)
            save_config(self.config_path, candidate)
            with self._lock:
                if self._stop_epoch == epoch:
                    self.config = candidate
                    self._stop_epoch += 1
                    self._manual_session = secrets.token_hex(16) if mode == "manual" else None
                    self._restore_pending = False
                    self._pause_persisted = True if mode == "safe" else None
                    self._pause_warning = None
                    self.manual_override_until = _now() + self.config.manual_override_s if mode == "manual" else 0.0
                    self._append_control_log({"event": "mode", "mode": mode, "source": _clean_source(source)})
                    return self.status()
                restore = replace(self.config)
            # STOP took priority while the mode was being saved. Never
            # publish the cancelled mode, even after a later reboot.
            save_config(self.config_path, restore)
            raise ValueError("mode change interrupted by stop")

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.ha_heartbeat_ts = _now()
            self.ha_payload = dict(payload)
            return self.status()

    def manual_override(self, seconds: float | None = None, source: str = "WEB_UI", reason: str = "manual_override") -> dict[str, Any]:
        with self._lock:
            if self.config.mode == "safe":
                raise ValueError("paused, select manual mode explicitly")
            self.manual_override_until = _now() + float(seconds or self.config.manual_override_s)
            self._append_control_log({"event": "manual_override", "source": _clean_source(source), "reason": reason})
            return self.status()

    def _maybe_restore_mode_on_unplug(self, config: ControlConfig, wallbox: WallboxSnapshot) -> bool:
        # Only a fresh physical KitCom transition may release manual ownership.
        # Kia/HA metadata can lag or disappear while the cable is still attached.
        raw = wallbox.raw if isinstance(wallbox.raw, dict) else {}
        kitcom = raw.get("kitcom") if isinstance(raw.get("kitcom"), dict) else {}
        sampled_at = _number(kitcom.get("ts"))
        if (not wallbox.connected or kitcom.get("ok") is not True
                or not isinstance(wallbox.ev_connected, bool) or sampled_at is None
                or not 0 <= _now() - sampled_at <= min(config.sensor_stale_s, SAFETY_SENSOR_MAX_AGE_S)):
            return False
        plug = wallbox.ev_connected
        with self._lock:
            previous = self._last_plug_state
            self._last_plug_state = plug
            mode = self.config.mode
            if mode != "manual" or plug:
                self._restore_pending = False
                return False
            if previous is True:
                # Invalidate first, even if saving the new mode later fails.
                self._stop_epoch += 1
                self._manual_session = None
                self._restore_pending = self.config.auto_restore_mode_on_unplug
            if not self._restore_pending:
                return False
            epoch = self._stop_epoch
        self.set_mode("raspi_auto", source="AUTO_RESTORE", expected_epoch=epoch)
        self._append_control_log(
            {"event": "auto_restore_on_unplug", "from_mode": mode, "reason": "ev_unplugged"}
        )
        return True

    def note_manual_command(self, source: str, reason: str = "manual_command") -> None:
        source = _clean_source(source)
        if source in {"WEB_UI", "MANUAL"}:
            self.manual_override(seconds=None, source=source, reason=reason)

    def record_external_command(
        self,
        source: str,
        reason: str,
        path: str,
        payload: dict[str, Any],
        response: dict[str, Any],
    ) -> None:
        source = _clean_source(source)
        if source in {"WEB_UI", "MANUAL"}:
            self.manual_override_until = _now() + self.config.manual_override_s
        self._append_control_log(
            {
                "event": "external_command",
                "source": source,
                "reason": reason,
                "path": path,
                "payload": {key: value for key, value in payload.items() if key.lower() not in {"token", "password", "manual_session"}},
                "response": response,
            }
        )

    def manual_epoch(self, session: Any) -> int | None:
        # Bind the two separate mode/target requests to the same selection.
        # Mode alone cannot distinguish a delayed request after a new selection.
        with self._lock:
            if (self.monitor_only or self.config.mode != "manual" or self._pause_pending
                    or not self._manual_session or session != self._manual_session):
                return None
            return self._stop_epoch

    def apply_target_current(self, amps: int, source: str, reason: str, *, manual_session: Any = None) -> dict[str, Any]:
        source = source.strip().upper()
        with self._lock:
            if source == "HA" and self.config.mode == "ha_primary":
                epoch = self._stop_epoch
            elif source in {"WEB_UI", "MANUAL"}:
                epoch = self.manual_epoch(manual_session)
                if epoch is None:
                    return {"ok": False, "error": "select manual mode again before applying current"}
            else:
                return {"ok": False, "error": "target source does not own the active mode", "mode": self.config.mode}
        return self.apply_current(int(amps), reason=reason, source=source, expected_epoch=epoch)

    def apply_target_power(self, watts: float, source: str, reason: str, *, manual_session: Any = None) -> dict[str, Any]:
        sensor = self.last_sensor
        voltage = sensor.l1_voltage_v or self.config.voltage_default
        amps = math.floor(float(watts) / voltage)
        return self.apply_target_current(amps, source=source, reason=reason, manual_session=manual_session)

    def validate_current_admission(
        self, amps: int, *, start_when_idle: bool = False, wallbox: WallboxSnapshot | None = None,
    ) -> dict[str, Any] | None:
        """No I/O or controller lock: safe to call at the serial write boundary.

        Reductions remain available without telemetry. Starting or raising a
        limit requires complete, recent electrical measurements below hard limits.
        """
        config = self._safety_config()
        sensor = self.last_sensor
        expected_epoch = getattr(self._actuation_context, "epoch", self._stop_epoch)
        if expected_epoch != self._stop_epoch or config.mode == "safe" or self._pause_pending:
            return {"ok": False, "error": "current/start cancelled by stop", "safety_state": "stop_requested"}
        wallbox = wallbox if wallbox is not None else getattr(self._actuation_context, "wallbox", None) or self.last_wallbox
        raw = wallbox.raw if isinstance(wallbox.raw, dict) else {}
        kitcom = raw.get("kitcom") if isinstance(raw.get("kitcom"), dict) else {}
        observed_at = _number(kitcom.get("ts"))
        if observed_at is not None and 0 <= _now() - observed_at <= config.sensor_stale_s:
            current, _ = control_setpoint_from_wallbox(config, wallbox)
        else:
            current, _ = self._control_setpoint_locked(config, wallbox, _now())
        if (not start_when_idle and current is not None and int(amps) <= current
                and (wallbox.charging or self._restart_gate is None)):
            return None
        if self._authorization_uncertain:
            return {"ok": False, "error": "authorization unresolved, awaiting confirmed stop"}
        if start_when_idle or (self._restart_gate is not None and not wallbox.charging):
            blocked = self._restart_block(int(amps))
            if blocked is not None:
                return blocked
        invalid = sensor.invalid_control_fields(config, _now())
        if not sensor.ok or invalid:
            return {"ok": False, "error": "fresh electrical measurements required", "safety_state": "sensor_stale", "invalid_sensor_fields": invalid}
        if (max(sensor.grid_total_w, 0.0) >= config.contract_hard_w
                or sensor.l1_current_a >= config.l1_current_hard_a
                or sensor.l1_power_w >= config.l1_power_hard_w):
            return {"ok": False, "error": "electrical hard limit active", "safety_state": "hard_limit"}
        # Credit EV draw only when the actual current was observed recently.
        # A stored CC/CCS limit or cached idle state is not evidence of load.
        actual_a = _number(wallbox.instant_current_a)
        actual_w = _number(wallbox.ev_power_w)
        last_actuation_ts = self._last_current_attempt_ts or 0.0
        measured_after_actuation = bool(
            all(sensor.measurement_ts(name) > last_actuation_ts for name in CRITICAL_SENSOR_FIELDS)
            and observed_at is not None and observed_at > last_actuation_ts
        )
        recent_draw = bool(
            not start_when_idle and wallbox.connected and wallbox.charging
            and measured_after_actuation
            and observed_at is not None and 0 <= _now() - observed_at <= config.sensor_stale_s
            and actual_a is not None and actual_a >= 0 and actual_w is not None and actual_w >= 0
        )
        credited_a = min(actual_a, actual_w / sensor.l1_voltage_v, current or 0) if recent_draw else 0.0
        added_a = max(0.0, int(amps) - credited_a)
        added_w = added_a * sensor.l1_voltage_v
        if (max(sensor.grid_total_w + added_w, 0.0) >= config.contract_hard_w
                or max(sensor.l1_power_w + added_w, 0.0) >= config.l1_power_hard_w
                or sensor.l1_current_a + added_a >= config.l1_current_hard_a):
            return {"ok": False, "error": "requested current would exceed electrical hard limit", "safety_state": "projected_hard_limit"}
        return None

    def note_current_wire_attempt(self) -> None:
        """Called without I/O/locks after wire admission, immediately before write.

        Even a failed write may have reached the device. A software rejection
        before this boundary cannot invalidate otherwise fresh physical samples.
        """
        self._last_current_attempt_ts = _now()
        self._current_wire_sequence += 1

    @contextmanager
    def current_actuation(
        self, amps: int, *, start_when_idle: bool = False, wallbox: WallboxSnapshot | None = None,
        expected_epoch: int | None = None, admission_at_wire_only: bool = False,
    ):
        """Serialize mutations; cap callers may defer admission to the mandatory wire callback."""
        epoch = self._stop_epoch if expected_epoch is None else expected_epoch
        with self._actuation_lock:
            wire_sequence = self._current_wire_sequence
            revision = self._wallbox_revision
            previous_epoch = getattr(self._actuation_context, "epoch", None)
            previous_wallbox = getattr(self._actuation_context, "wallbox", None)
            self._actuation_context.epoch = epoch
            self._actuation_context.wallbox = wallbox
            try:
                if epoch != self._stop_epoch:
                    raise RuntimeError("current/start cancelled by stop")
                if not admission_at_wire_only:
                    error = self.validate_current_admission(amps, start_when_idle=start_when_idle, wallbox=wallbox)
                    if error:
                        raise RuntimeError(error["error"])
                yield
            finally:
                # Samples must also follow completion of I/O when a frame was
                # actually attempted. A rejected request leaves the barrier alone.
                if self._current_wire_sequence != wire_sequence:
                    self._last_current_attempt_ts = _now()
                    # A wire attempt can outlive a timeout, stop or mode change.
                    # Never retain the pre-write CC if no readback replaced it.
                    with self._lock:
                        if revision == self._wallbox_revision:
                            self.invalidate_wallbox()
                if previous_epoch is None:
                    del self._actuation_context.epoch
                else:
                    self._actuation_context.epoch = previous_epoch
                self._actuation_context.wallbox = previous_wallbox


    def apply_current(self, target_amps: int, reason: str, source: str, *, start_when_idle: bool = True,
                      expected_epoch: int | None = None,
                      observation: WallboxSnapshot | None = None) -> dict[str, Any]:
        source = _clean_source(source)
        epoch = self._stop_epoch if expected_epoch is None else expected_epoch
        with self._lock:
            if epoch != self._stop_epoch or self.monitor_only or self.config.mode == "safe" or self._pause_pending:
                return {"ok": False, "error": "current/start cancelled by stop or configuration change"}
            config = self.config.normalized()
            target_amps = int(target_amps)
            if target_amps < config.min_amps or target_amps > config.max_amps:
                return {
                    "ok": False,
                    "backend": "kitcom_usb",
                    "error": f"target amps must be between {config.min_amps} and {config.max_amps}",
                    "target_amps": target_amps,
                }
        wallbox = (observation.fresh_view(_now()) if observation is not None else
                   self._wallbox_snapshot(config, self.last_sensor.l1_voltage_v or config.voltage_default))
        with self._lock:
            if not wallbox.connected:
                return {"ok": False, "backend": "kitcom_usb", "error": "wallbox offline", "target_amps": target_amps}
            if wallbox.ev_connected is False:
                return {"ok": False, "backend": "kitcom_usb", "error": "EV not connected", "target_amps": target_amps}
            command = config.kitcom_current_command
            start_after_set_current = start_when_idle and not wallbox.charging and wallbox.status not in {
                "KitComState:C",
                "KitComState:E",
                "ChargeCompleted",
                "NotConnected",
                "ResettableError",
                "NonResettableError",
            }
            self.actuation_guard_until = _now() + max(10.0, config.control_interval_s * 2.0)

        steps: list[dict[str, Any]] = []

        if not self.kitcom_current_sender:
            result = {
                "ok": False,
                "backend": "kitcom_usb",
                "target_amps": target_amps,
                "source": source,
                "reason": reason,
                "error": "KitCom current sender is not configured",
                "ts": _now(),
            }
        else:
            sender = self.kitcom_current_sender
            step_kind = "kitcom_current"
            authorization_prepared = False
            if start_after_set_current and self.kitcom_current_start_sender:
                sender = self.kitcom_current_start_sender
                step_kind = "kitcom_current_prepare_start"
                authorization_prepared = True
            result = {"ok": False, "backend": "kitcom_usb", "target_amps": target_amps,
                      "kitcom_command": command, "source": source, "reason": reason, "steps": steps, "ts": _now()}
            try:
                with self.current_actuation(target_amps, start_when_idle=start_after_set_current, wallbox=wallbox, expected_epoch=epoch):
                    status, response = sender(target_amps, command, source, reason)
                    if start_after_set_current:
                        # Preparation in B can still report the old CC.
                        self.invalidate_wallbox()
                    else:
                        self.publish_current_readback(response, epoch)
                    steps.append({"kind": step_kind, "http_status": status, "response": response})
                    result.update(ok=status < 400 and response.get("ok", False), http_status=status, response=response)
                    if not result["ok"]:
                        result["error"] = response.get("error") or response.get("last_error") or "KitCom current write failed"
                    elif start_after_set_current:
                        error = self.validate_current_admission(target_amps, start_when_idle=True, wallbox=wallbox)
                        if error:
                            raise RuntimeError(error["error"])
                        result["not_started_reason"] = "kitcom_authorization_failed"
                        self._engage_charge_via_kitcom(source=source, reason=reason, steps=steps, authorization_prepared=authorization_prepared)
                        result["started_via"] = "kitcom_cauok"
                        result["not_started_reason"] = None
                    else:
                        result["not_started_reason"] = "already_charging_or_not_startable" if start_when_idle else "kitcom_current_only"
            except RuntimeError as exc:
                result.update(ok=False, error=str(exc))
                result.setdefault("not_started_reason", "current_or_authorization_denied")

        with self._lock:
            if epoch == self._stop_epoch:
                self.last_command = result
                self.last_command_ts = _now()
            elif result.get("ok"):
                result.update(ok=False, error="command superseded by stop or configuration change")
            self._append_control_log({"event": "apply_current_via_kitcom", **result})
        return result

    def _engage_charge_via_kitcom(
        self,
        source: str,
        reason: str,
        steps: list[dict[str, Any]],
        *,
        authorization_prepared: bool = False,
    ) -> None:
        # Ingaggio verificato sul firmware Legrand: CAUOK autorizza la carica
        # e riceve CAU:1. RFIDA appartiene al percorso RFID/OCPP e non sostituisce
        # questa autorizzazione. Con EV collegata e corrente >= minimo la carica
        # parte tramite il controller: NIENTE coil RS485,
        # NIENTE pulsante HMI B00C, NIENTE stop/start. La corrente e' gia' impostata
        # (CC) e si modula live.
        # authorization_prepared e' ignorato: set_current_and_prepare_start imposta
        # solo il limite CC, non autorizza.
        if not self.kitcom_authorization_sender:
            raise RuntimeError("KitCom authorization sender is not configured")
        self._write_kitcom_authorization(True, "charge_authorization_on", source, reason, steps)
        with self._lock:
            if getattr(self._actuation_context, "epoch", None) == self._stop_epoch:
                self._restart_gate = None

    def _write_kitcom_authorization(
        self,
        authorized: bool,
        label: str,
        source: str,
        reason: str,
        steps: list[dict[str, Any]],
    ) -> None:
        if not self.kitcom_authorization_sender:
            steps.append({
                "kind": "kitcom_authorization",
                "label": label,
                "authorized": bool(authorized),
                "skipped": True,
                "error": "KitCom authorization sender is not configured",
            })
            return
        epoch = getattr(self._actuation_context, "epoch", self._stop_epoch)
        try:
            status, response = self.kitcom_authorization_sender(bool(authorized), source, reason)
        finally:
            # Stop has priority and only checks State. Discard any older poll.
            self.invalidate_wallbox()
        if authorized and response.get("authorization_uncertain"):
            # CAUOK may have reached the station even if its answer was lost
            # or contradicted the prepared current. The serial lock is released.
            self._authorization_uncertain = True
            recovery = self.stop_charging("SAFETY", "authorization_unconfirmed_stop")
            steps.append({"kind": "revoke_uncertain_start", "ok": recovery["ok"]})
            raise RuntimeError("start unconfirmed, stop " + ("confirmed" if recovery["ok"] else "pending"))
        if authorized and status < 400:
            self.publish_current_readback(response, epoch)
        item = {
            "kind": "kitcom_authorization",
            "label": label,
            "authorized": bool(authorized),
            "http_status": status,
            "response": response,
        }
        steps.append(item)
        if status >= 400 or response.get("ok") is not True:
            raise RuntimeError(response.get("last_error") or response.get("error") or f"{label} failed")


    def invalidate_wallbox(self) -> None:
        # Never wait for serial or disk operations while publishing state.
        with self._lock:
            self._wallbox_revision += 1
            self.last_wallbox = WallboxSnapshot()

    def publish_current_readback(self, response: dict[str, Any], epoch: int) -> None:
        """Publish only a checked post-write observation, never the requested amps."""
        after = response.get("after") or {}
        with self._lock:
            if epoch != self._stop_epoch:
                return
            previous = self.last_wallbox.raw
            self.invalidate_wallbox()
            if response.get("ok") is not True or after.get("ok") is not True:
                return
            values = after.get("values") or {}
            if kitcom_ev_connected(values.get("state")) is None:
                return
            sample = dict(after, connected=True, read_ok=True, source="kitcom_usb")
            # Preserve slow diagnostic fields only. Never copy a previous
            # current, limit or state into the new observation.
            old = previous.get("kitcom") or {}
            diagnostic_ts = _number(old.get("diagnostics_ts"))
            if diagnostic_ts is not None and 0 <= _now() - diagnostic_ts < KITCOM_SLOW_SNAPSHOT_TTL_S:
                slow = {k: v for k, v in (old.get("values") or {}).items() if k in KITCOM_DIAGNOSTIC_FIELDS}
                sample["diagnostics_ts"] = diagnostic_ts
                sample["values"] = {**slow, **values}
                # Decode once after merging. A fast readback contains empty
                # diagnostic defaults that would otherwise hide real errors.
                sample["decoded"] = decode_kitcom_values(sample["values"])
            voltage = self.last_sensor.l1_voltage_v or self.config.voltage_default
            observed = WallboxSnapshot.from_kitcom(sample, voltage, **{
                key: previous[key] for key in ("rs485", "rs485_values") if key in previous
            })
            if observed.setpoint_a is not None:
                self.last_wallbox = observed.fresh_view(_now())

    def _wallbox_snapshot(self, config: ControlConfig, voltage: float) -> WallboxSnapshot:
        if self.wallbox_reader:
            snapshot = self.wallbox_reader(config, voltage)
            return snapshot.fresh_view(_now())
        return WallboxSnapshot()

    def apply_current_without_start(self, target_amps: int, reason: str, source: str) -> dict[str, Any]:
        return self.apply_current(target_amps, reason=reason, source=source, start_when_idle=False)

    def stop_charging(self, source: str, reason: str, *, pause: bool = False) -> dict[str, Any]:
        source = _clean_source(source, default="SAFETY")
        with self._lock:
            if pause:
                self.config.mode = "safe"
                self._restore_pending = False
                self.manual_override_until = 0.0
                self._pause_pending += 1
                self._pause_persisted = False
                self._pause_warning = "Pause is only in memory until storage confirms the change."
            self._manual_session = None
            # Invalidate pending CC/CAUOK before waiting for serial access.
            # CAUNOK bypasses the actuation lock and preempts diagnostic reads.
            self._stop_epoch += 1
            if source == "SAFETY":
                self._arm_restart_gate(reason)
        steps: list[dict[str, Any]] = []
        try:
            if not self.kitcom_authorization_sender:
                raise RuntimeError("KitCom authorization sender is not configured")
            self._write_kitcom_authorization(False, "charge_authorization_off", source, reason, steps)
            self._authorization_uncertain = False
            result = {"ok": True, "backend": "kitcom_usb", "stopped_via": "kitcom_caunok", "steps": steps, "reason": reason}
        except Exception as exc:
            result = {"ok": False, "backend": "kitcom_usb", "error": str(exc), "steps": steps, "reason": reason}
        if pause:
            # STOP is already on the wire (or failed). A stalled config
            # volume must not block supervision, retries or status requests.
            with self._config_io_lock:
                with self._lock:
                    paused = replace(self.config)
                try:
                    save_config(self.config_path, paused)
                    warning = None
                except OSError:
                    warning = "Pause is only in memory. Check storage before restarting."
                with self._lock:
                    self._pause_pending -= 1
                    self._pause_persisted = warning is None
                    self._pause_warning = warning
                if warning:
                    result["warning"] = warning
        with self._lock:
            result["pause_persisted"] = self._pause_persisted if pause else None
            result["pause_warning"] = self._pause_warning if pause else None
            self.last_command = result
            self.last_command_ts = _now()
            self._append_control_log({"event": "stop", "source": source, **result})
        return result

    def status(self) -> dict[str, Any]:
        now = _now()
        with self._lock:
            config = self._safety_config()
            sensor = self.last_sensor
            kitcom_age = self.last_wallbox.age(now)
            wallbox = self.last_wallbox.fresh_view(now)
            runtime = self._runtime_locked(now, config, sensor)
            decision = compute_decision(config, sensor, wallbox, runtime)
            cooldown = None
            if self.last_restart_ts:
                cooldown = max(0.0, config.min_seconds_between_restarts - (now - self.last_restart_ts))
            restart_block = self._restart_block(config.min_amps)
            if restart_block:
                cooldown = max(cooldown or 0.0, restart_block["cooldown_remaining_s"])
            actuation_guard = max(0.0, self.actuation_guard_until - now)
            sensor_stale = sensor.stale(self._safety_config(), now)
            provider_status = "ok" if sensor.ok and not sensor_stale else ("stale" if sensor.ok else "error")
            raw = wallbox.raw if isinstance(wallbox.raw, dict) else {}
            if self.monitor_only:
                decision = ControlDecision(reason="monitor_only", safety_state="monitor_only", may_increase=False)
            visible = asdict(wallbox)
            for channel in ("kitcom", "rs485"):
                if isinstance(visible["raw"].get(channel), dict):
                    visible["raw"][channel]["freshness_s"] = wallbox.age(now, channel)
            return {
                "ok": True,
                "mode": config.mode,
                "manual_session": self._manual_session if not self.monitor_only and config.mode == "manual" else None,
                "pause_persisted": self._pause_persisted if not self.monitor_only else None,
                "pause_warning": self._pause_warning if not self.monitor_only else None,
                "log_dropped": self._log_dropped,
                "control_enabled": not self.monitor_only,
                "kitcom_age_s": kitcom_age,
                "rs485_age_s": self.last_wallbox.age(now, "rs485"),
                "kitcom_stale": (kitcom_age is None or kitcom_age > KITCOM_MAX_AGE_S
                                  or raw.get("operational_source") != "kitcom_usb"),
                "effective_mode": runtime.effective_mode,
                "owner": self._owner_locked(runtime),
                "ha_heartbeat_age_s": runtime.ha_heartbeat_age_s,
                "ha_heartbeat_stale": runtime.ha_heartbeat_stale,
                "sensor_source": sensor.source,
                "sensor_provider_status": provider_status,
                "sensor_provider_error": sensor.error,
                "sensor_freshness_s": sensor.age_s(now),
                "sensor_provider_errors": getattr(self.provider_chain, "last_errors", {}),
                "local_fallback_available": sensor_allows_local_fallback(sensor, config, now),
                "autopilot_dry_run": config.autopilot_dry_run,
                "actuation_backend": config.actuation_backend,
                "kitcom_current_command": config.kitcom_current_command,
                "control_config": {
                    "min_amps": config.min_amps,
                    "max_amps": config.max_amps,
                    "grid_target_w": config.grid_target_w,
                    "grid_charge_enabled": config.grid_charge_enabled,
                    "export_start_margin_w": config.export_start_margin_w,
                    "plug_auto_start": config.plug_auto_start,
                    "plug_start_min_export_w": config.plug_start_min_export_w,
                    "pv_battery_start_soc_pct": config.pv_battery_start_soc_pct,
                    "ev_low_soc_force_start_pct": config.ev_low_soc_force_start_pct,
                    "ev_grid_boost_until_soc_pct": config.ev_grid_boost_until_soc_pct,
                    "ev_grid_boost_target_w": config.ev_grid_boost_target_w,
                    "import_reduce_threshold_w": config.import_reduce_threshold_w,
                    "import_stop_threshold_w": config.import_stop_threshold_w,
                    "actuation_backend": config.actuation_backend,
                    "kitcom_current_command": config.kitcom_current_command,
                },
                "esphome_host": os.environ.get(config.esphome_host_env, config.esphome_host) or config.esphome_host,
                "esphome_port": int(_number(os.environ.get(config.esphome_port_env, "")) or config.esphome_port),
                "sensors": sensor.as_dict(config),
                "wallbox": visible,
                "wallbox_operational": wallbox.connected,
                "wallbox_operational_source": raw.get("operational_source") or ("local_wallbox" if wallbox.connected else "none"),
                "target_amps": decision.target_amps,
                "target_reason": decision.reason,
                "decision": decision.as_dict(),
                "last_command": self.last_command,
                "last_command_age_s": max(0.0, now - self.last_command_ts) if self.last_command_ts else None,
                "cooldown_remaining_s": cooldown,
                "restart_lockout": bool(restart_block or (cooldown and cooldown > 0)),
                "safety_recovery": restart_block,
                "supervisor_reason": self._supervisor_reason,
                "authorization_uncertain": self._authorization_uncertain,
                "safety_sensor_max_age_s": self._safety_config().sensor_stale_s,
                "workers": {
                    "control": bool(self._thread and self._thread.is_alive()),
                    "sensors": bool(self._sensor_thread and self._sensor_thread.is_alive()),
                    "safety": bool(self._safety_thread and self._safety_thread.is_alive()),
                },
                "supervisor_check_age_s": None if self._supervisor_last_check_mono is None else max(0.0, time.monotonic() - self._supervisor_last_check_mono),
                "sensor_acquisition_age_s": None if self._last_sensor_publish_mono is None else max(0.0, time.monotonic() - self._last_sensor_publish_mono),
                "actuation_guard_remaining_s": actuation_guard,
                "safety_state": decision.safety_state,
                "manual_override_remaining_s": max(0.0, self.manual_override_until - now),
            }

    def debug_snapshot(self) -> dict[str, Any]:
        data = self.status()
        data["config"] = asdict(self.config)
        data["ha_payload"] = self.ha_payload
        data["provider_errors"] = getattr(self.provider_chain, "last_errors", {})
        config = self.config.normalized()
        snapshots = self.provider_chain.read_all_snapshots(config)
        data["provider_snapshots"] = {
            source: snapshot.as_dict(config) for source, snapshot in snapshots.items()
        }
        data["provider_comparison"] = compare_provider_snapshots(snapshots)
        return data

    def provider_status(self) -> dict[str, Any]:
        config = self.config.normalized()
        snapshots = self.provider_chain.read_all_snapshots(config)
        return {
            "ok": any(snapshot.ok for snapshot in snapshots.values()),
            "selected": self.last_sensor.source,
            "esphome_host": os.environ.get(config.esphome_host_env, config.esphome_host) or config.esphome_host,
            "esphome_port": int(_number(os.environ.get(config.esphome_port_env, "")) or config.esphome_port),
            "snapshots": {
                source: snapshot.as_dict(config) for source, snapshot in snapshots.items()
            },
            "comparison": compare_provider_snapshots(snapshots),
        }

    def _ha_api_json(
        self, path: str, params: dict[str, Any] | None = None, timeout: float = 8.0,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        config = self.config.normalized()
        url = os.environ.get(config.ha_url_env, "").rstrip("/")
        token = os.environ.get(config.ha_token_env, "")
        if not url or not token:
            raise RuntimeError("HA_URL/HA_TOKEN not configured")
        query = f"?{urlencode(params, doseq=True)}" if params else ""
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        request = Request(
            f"{url}{path}{query}",
            headers=headers,
            data=body,
        )
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def _ha_ws_statistics(self, statistic_ids: list[str], days: int, timeout: float = 20.0) -> dict[str, Any]:
        import websocket  # opzionale: presente nel venv del Raspberry

        config = self.config.normalized()
        url = os.environ.get(config.ha_url_env, "").rstrip("/")
        token = os.environ.get(config.ha_token_env, "")
        if not url or not token:
            raise RuntimeError("HA_URL/HA_TOKEN not configured")
        ws_url = url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
        ws = websocket.create_connection(ws_url, timeout=timeout)
        try:
            json.loads(ws.recv())  # auth_required
            ws.send(json.dumps({"type": "auth", "access_token": token}))
            auth = json.loads(ws.recv())
            if auth.get("type") != "auth_ok":
                raise RuntimeError(f"HA websocket auth failed: {auth.get('type')}")
            start = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            ws.send(
                json.dumps(
                    {
                        "id": 1,
                        "type": "recorder/statistics_during_period",
                        "start_time": start,
                        "statistic_ids": list(statistic_ids),
                        "period": "day",
                        "types": ["change"],
                    }
                )
            )
            while True:
                message = json.loads(ws.recv())
                if message.get("id") == 1 and message.get("type") == "result":
                    if not message.get("success"):
                        raise RuntimeError(str(message.get("error")))
                    return message.get("result") or {}
        finally:
            ws.close()

    def energy_daily(self, days: int = 30, cache_s: float = 600.0) -> dict[str, Any]:
        days = max(1, min(int(days), 90))
        now = _now()
        cached = self._energy_daily_cache.get(days)
        if cached and now - cached[0] < cache_s:
            return cached[1]
        try:
            result = self._ha_ws_statistics(list(self.energy_statistics.values()), days)
        except Exception as exc:  # noqa: BLE001 - superficie HA/rete/lib eterogenea
            stale = cached[1] if cached else None
            payload = {
                "ok": False,
                "error": str(exc),
                "days": days,
                "series": (stale or {}).get("series") or [],
                "stale": bool(stale),
            }
            return payload
        payload = {
            "ok": True,
            "days": days,
            "ts": now,
            "statistics": self.energy_statistics,
            "series": energy_daily_from_statistics(result, self.energy_statistics),
        }
        self._energy_daily_cache[days] = (now, payload)
        return payload

    def solar_follow_snapshot(self) -> dict[str, Any]:
        control = self.status()
        sensors = control.get("sensors") if isinstance(control.get("sensors"), dict) else {}
        wallbox = control.get("wallbox") if isinstance(control.get("wallbox"), dict) else {}
        voltage = _number(sensors.get("l1_voltage_v")) or self.config.voltage_default
        values: dict[str, float | None] = {
            "pv_w": None,
            "total_consumption_w": None,
            "wallbox_power_w": _number(wallbox.get("ev_power_w")),
            "ev_consumable_w": None,
            "target_power_w": None,
            "grid_import_w": _number(sensors.get("import_total_w")),
            "grid_export_w": _number(sensors.get("export_total_w")),
            "battery_charge_w": None,
            "battery_discharge_w": None,
        }
        entities_used: dict[str, str] = {}
        ha_error = None

        try:
            entity_ids = list(dict.fromkeys(
                entity_id for candidates in self.solar_entities.values() for entity_id in candidates
            ))
            # A catalog-sized /api/states response can exceed the socket timeout
            # while slowly progressing. Request only this dashboard's whitelist.
            template = (
                "{% set ids = " + json.dumps(entity_ids) + " %}"
                "{% set ns = namespace(rows=[]) %}"
                "{% for entity_id in ids %}"
                "{% set obj = states[entity_id] %}"
                "{% set reported = as_timestamp(obj.last_reported, none) "
                "if obj is defined and obj is not none and obj.last_reported is defined else none %}"
                "{% set ns.rows = ns.rows + [{'entity_id': entity_id, 'state': states(entity_id), "
                "'reported': reported}] %}"
                "{% endfor %}{{ ns.rows | to_json }}"
            )
            states = self._ha_api_json("/api/template", timeout=8, payload={"template": template})
            by_id = {
                item.get("entity_id"): item
                for item in states
                if isinstance(item, dict) and item.get("entity_id")
            }
            for field_name, candidates in self.solar_entities.items():
                for entity_id in candidates:
                    item = by_id.get(entity_id)
                    value = _number(item.get("state")) if isinstance(item, dict) else None
                    if value is not None and field_name == "wallbox_power_w":
                        reported = _number(item.get("reported"))
                        if reported is None or not 0 <= _now() - reported <= 30:
                            continue
                    if value is not None:
                        values[field_name] = value
                        entities_used[field_name] = entity_id
                        break
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError, json.JSONDecodeError) as exc:
            ha_error = str(exc)

        # A slow history/template request must not revive an old local sample.
        if "wallbox_power_w" not in entities_used:
            wallbox = self.status().get("wallbox") or {}
            values["wallbox_power_w"] = _number(wallbox.get("ev_power_w"))
        target_amps = _number(control.get("target_amps"))
        if values["target_power_w"] is None and target_amps is not None:
            values["target_power_w"] = target_amps * voltage
        battery_power_w = _number(sensors.get("pv_battery_power_w"))
        if battery_power_w is not None:
            if values["battery_charge_w"] is None and battery_power_w < 0:
                values["battery_charge_w"] = abs(battery_power_w)
            if values["battery_discharge_w"] is None and battery_power_w > 0:
                values["battery_discharge_w"] = battery_power_w
        if values["wallbox_power_w"] is None:
            instant_a = _number(wallbox.get("instant_current_a"))
            if instant_a is not None:
                values["wallbox_power_w"] = instant_a * voltage
        if values["ev_consumable_w"] is None and values["wallbox_power_w"] is not None:
            wallbox_w = values["wallbox_power_w"]
            export_w = _number(sensors.get("export_total_w")) or 0.0
            import_w = _number(sensors.get("import_total_w")) or 0.0
            values["ev_consumable_w"] = max(0.0, wallbox_w + export_w - import_w)

        return {
            "ok": any(value is not None for value in values.values()),
            "source": "ha" if not ha_error else "control_fallback",
            "ha_error": ha_error,
            "ts": _now(),
            "entities": entities_used,
            "values": values,
            "control": {
                "mode": control.get("mode"),
                "effective_mode": control.get("effective_mode"),
                "sensor_source": control.get("sensor_source"),
                "sensor_provider_status": control.get("sensor_provider_status"),
                "target_amps": control.get("target_amps"),
                "target_reason": control.get("target_reason"),
                "safety_state": control.get("safety_state"),
            },
        }

    def solar_follow_history(self, hours: float = 12.0, limit: int = 1400) -> dict[str, Any]:
        hours = max(0.25, min(float(hours), 72.0))
        limit = max(50, min(int(limit), 5000))
        start = datetime.now(timezone.utc) - timedelta(hours=hours)
        entity_ids = list(dict.fromkeys(self.history_entities.values()))
        params = {
            "filter_entity_id": ",".join(entity_ids),
            "minimal_response": "true",
        }
        path = f"/api/history/period/{start.isoformat().replace('+00:00', 'Z')}"
        try:
            data = self._ha_api_json(path, params=params, timeout=15)
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": str(exc), "series": {}, "entities": self.history_entities}

        by_entity: dict[str, list[dict[str, Any]]] = {}
        for entity_history in data if isinstance(data, list) else []:
            if not isinstance(entity_history, list) or not entity_history:
                continue
            entity_id = entity_history[0].get("entity_id") if isinstance(entity_history[0], dict) else None
            if not entity_id:
                continue
            samples: list[dict[str, Any]] = []
            for item in entity_history:
                if not isinstance(item, dict):
                    continue
                value = _number(item.get("state"))
                ts = _iso_to_ts(item.get("last_updated") or item.get("last_changed"))
                if value is None or ts is None:
                    continue
                samples.append({"ts": ts, "value": value})
            if len(samples) > limit:
                step = max(1, math.ceil(len(samples) / limit))
                samples = samples[::step]
            by_entity[entity_id] = samples

        series = {
            field_name: by_entity.get(entity_id, [])
            for field_name, entity_id in self.history_entities.items()
        }
        return {
            "ok": True,
            "source": "ha_history",
            "hours": hours,
            "limit": limit,
            "entities": self.history_entities,
            "series": series,
        }

    def handle_post(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            if path == "/api/control/config":
                return 200, self.update_config(payload)
            if path == "/api/control/mode":
                mode = str(payload.get("mode") or "")
                if mode == "safe":
                    return self.handle_post("/api/control/stop", payload)
                return 200, self.set_mode(mode, source=str(payload.get("source") or "MANUAL"))
            if path == "/api/control/heartbeat":
                return 200, self.heartbeat(payload)
            if path == "/api/control/target-current":
                amps = _number(payload.get("amps") or payload.get("target_amps"))
                if amps is None:
                    raise ValueError("missing amps")
                result = self.apply_target_current(
                    int(amps),
                    source=str(payload.get("source") or "HA"),
                    reason=str(payload.get("reason") or "ha_target_current"),
                    manual_session=payload.get("manual_session"),
                )
                return (200 if result.get("ok") else 409), result
            if path == "/api/control/stop":
                result = self.stop_charging(
                    source=str(payload.get("source") or "HA"),
                    reason=str(payload.get("reason") or "ha_stop"),
                    pause=not self.monitor_only,
                )
                return (200 if result.get("ok") else 409), result
            if path == "/api/control/target-power":
                watts = _number(payload.get("watts") or payload.get("target_power_w"))
                if watts is None:
                    raise ValueError("missing watts")
                result = self.apply_target_power(
                    float(watts),
                    source=str(payload.get("source") or "HA"),
                    reason=str(payload.get("reason") or "ha_target_power"),
                    manual_session=payload.get("manual_session"),
                )
                return (200 if result.get("ok") else 409), result
            if path == "/api/control/autopilot/enable":
                return 200, self.set_mode("raspi_auto", source=str(payload.get("source") or "MANUAL"))
            if path == "/api/control/autopilot/disable":
                return 200, self.set_mode("off", source=str(payload.get("source") or "MANUAL"))
            if path == "/api/control/manual-override":
                seconds = _number(payload.get("seconds") or payload.get("duration_s"))
                return 200, self.manual_override(
                    seconds=seconds,
                    source=str(payload.get("source") or "WEB_UI"),
                    reason=str(payload.get("reason") or "manual_override"),
                )
        except OSError:
            return 503, {"ok": False, "error": "could not save settings, check storage"}
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        return 404, {"ok": False, "error": "not found"}

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            started_at = time.monotonic()
            try:
                self._tick()
            except Exception as exc:
                with self._lock:
                    self._append_control_log({"event": "controller_error", "error": str(exc), "ts": _now()})
            # Count serial I/O in the period, without busy retrying a slow port.
            elapsed = time.monotonic() - started_at
            self._stop.wait(max(1.0, self.config.control_interval_s - elapsed))

    def _tick(self) -> None:
        with self._lock:
            epoch = self._stop_epoch
            revision = self._wallbox_revision
            config = self._safety_config()
        sampling = self._sensor_thread is not None and self._sensor_thread.is_alive()
        sensor = self.last_sensor if sampling else self._read_sensor_once()
        if sensor.stale(config, _now()):
            # Do not put a slow status poll ahead of an urgent stop. The previous
            # cached idle state cannot exclude charging since its last sample.
            wallbox = WallboxSnapshot(connected=False)
        else:
            wallbox = self._wallbox_snapshot(config, sensor.l1_voltage_v or config.voltage_default)
            with self._lock:
                if epoch != self._stop_epoch or revision != self._wallbox_revision:
                    return
            if self._maybe_restore_mode_on_unplug(config, wallbox):
                with self._lock:
                    config = self._safety_config()
                    epoch = self._stop_epoch
        now = _now()  # Provider/serial I/O may have consumed the freshness window.
        # A slow serial read must not overwrite a newer independent sample.
        sensor = self.last_sensor
        with self._lock:
            if epoch != self._stop_epoch or revision != self._wallbox_revision:
                return
            self._update_stability(now, config, sensor, wallbox)
            self.last_wallbox = wallbox
            runtime = self._runtime_locked(now, config, sensor)
            runtime.control_setpoint_a, runtime.control_setpoint_source = self._control_setpoint_locked(config, wallbox, now)
            decision = compute_decision(config, sensor, wallbox, runtime)
            self.last_decision = decision
            if decision.reason in {"ev_renewable_grid_import_reduce", "ev_renewable_grid_import_stop"}:
                self._renewable_probe_backoff_until = now + RENEWABLE_PROBE_BACKOFF_S
            dry_run = config.autopilot_dry_run
        if dry_run and decision.action != "noop" and decision.source != "SAFETY":
            with self._lock:
                self._append_control_log(
                    {
                        "event": "autopilot_dry_run",
                        "action": decision.action,
                        "target_amps": decision.target_amps,
                        "reason": decision.reason,
                        "source": decision.source,
                        "decision": decision.as_dict(),
                    }
                )
            return
        if decision.action in {"set_current", "start", "park_current"} and decision.target_amps is not None:
            self.apply_current(decision.target_amps, decision.reason, decision.source,
                               start_when_idle=decision.action != "park_current", expected_epoch=epoch,
                               observation=wallbox)
        elif decision.action == "stop":
            self.stop_charging(decision.source, decision.reason)

    def _control_setpoint_locked(self, config: ControlConfig, wallbox: WallboxSnapshot, now: float) -> tuple[int | None, str]:
        wallbox = wallbox.fresh_view(now)
        snapshot_setpoint, snapshot_source = control_setpoint_from_wallbox(config, wallbox)
        # A previous acknowledged command can bridge a poll in flight, not
        # fill in a missing CC for minutes or survive a later wire attempt.
        last_command_recent = bool(
            self.last_command_ts and 0 <= now - self.last_command_ts <= KITCOM_MAX_AGE_S
            and self.last_command_ts >= (self._last_current_attempt_ts or 0.0)
        )
        command_setpoint = _kitcom_current_from_last_command(self.last_command) if last_command_recent else None
        raw = wallbox.raw if isinstance(wallbox.raw, dict) else {}
        kitcom = raw.get("kitcom") if isinstance(raw.get("kitcom"), dict) else {}
        kitcom_ts = _number(kitcom.get("ts")) or 0.0
        if command_setpoint is not None and self.last_command_ts and self.last_command_ts >= kitcom_ts:
            return command_setpoint, "last_kitcom_command"
        if snapshot_source == "kitcom_cc" and snapshot_setpoint is not None:
            return snapshot_setpoint, snapshot_source
        if command_setpoint is not None:
            return command_setpoint, "last_kitcom_command"
        return snapshot_setpoint, snapshot_source

    def _update_stability(self, now: float, config: ControlConfig, sensor: SensorSnapshot, wallbox: WallboxSnapshot) -> None:
        grid = sensor.grid_total_w
        voltage = sensor.l1_voltage_v or config.voltage_default
        start_threshold = config.min_amps * voltage + config.export_start_margin_w
        export_ok = bool(grid is not None and max(-grid, 0.0) >= start_threshold)
        boost_active, grid_target_w = effective_grid_policy(config, sensor, config.mode, now)
        import_stop_w = config.contract_hard_w if boost_active else config.import_stop_threshold_w
        import_bad = bool(sensor.import_total_w is not None and sensor.import_total_w >= import_stop_w)
        target_ev_w = None if grid is None else (_number(wallbox.ev_power_w) or 0.0) + (grid_target_w - grid)
        below_min = bool(wallbox.charging and target_ev_w is not None and target_ev_w < config.min_amps * voltage)
        with self._lock:
            self.export_condition_since = self.export_condition_since if export_ok else None
            if export_ok and self.export_condition_since is None:
                self.export_condition_since = now
            self.import_condition_since = self.import_condition_since if import_bad else None
            if import_bad and self.import_condition_since is None:
                self.import_condition_since = now
            self.below_min_condition_since = self.below_min_condition_since if below_min else None
            if below_min and self.below_min_condition_since is None:
                self.below_min_condition_since = now

    def _runtime_locked(self, now: float, config: ControlConfig, sensor: SensorSnapshot) -> ControlRuntime:
        heartbeat_age = None if not self.ha_heartbeat_ts else max(0.0, now - self.ha_heartbeat_ts)
        heartbeat_stale = heartbeat_age is None or heartbeat_age > config.ha_heartbeat_timeout_s
        effective_mode = config.mode
        if config.mode == "ha_primary" and heartbeat_stale:
            effective_mode = "raspi_auto" if sensor_allows_local_fallback(sensor, config, now) else "safe"
        return ControlRuntime(
            now=now,
            export_stable_s=0.0 if not self.export_condition_since else max(0.0, now - self.export_condition_since),
            import_stable_s=0.0 if not self.import_condition_since else max(0.0, now - self.import_condition_since),
            below_min_stable_s=0.0 if not self.below_min_condition_since else max(0.0, now - self.below_min_condition_since),
            last_restart_age_s=None if not self.last_restart_ts else max(0.0, now - self.last_restart_ts),
            manual_override_active=self.manual_override_until > now,
            ha_heartbeat_age_s=heartbeat_age,
            ha_heartbeat_stale=heartbeat_stale,
            effective_mode=effective_mode,
            actuation_guard_active=self.actuation_guard_until > now,
            restart_block_reason=(self._restart_block(config.min_amps) or {}).get("reason"),
            last_current_attempt_ts=self._last_current_attempt_ts,
            renewable_probe_backoff_remaining_s=max(0.0, self._renewable_probe_backoff_until - now),
        )

    def _owner_locked(self, runtime: ControlRuntime) -> str:
        if runtime.manual_override_active or self.config.mode == "manual":
            return "MANUAL"
        if runtime.effective_mode == "ha_primary":
            return "HA"
        if runtime.effective_mode == "raspi_auto":
            return "RASPI_AUTO"
        if runtime.effective_mode == "safe":
            return "SAFETY"
        return "none"

    def _audit_context_locked(self) -> dict[str, Any]:
        config = self.config.normalized()
        sensor = self.last_sensor
        now = _now()
        runtime = self._runtime_locked(now, config, sensor)
        context: dict[str, Any] = {
            "mode": config.mode,
            "effective_mode": runtime.effective_mode,
            "sensor_provider": sensor.source,
            "sensor_freshness_s": sensor.age_s(now),
            "ha_heartbeat_age_s": runtime.ha_heartbeat_age_s,
            "ha_heartbeat_stale": runtime.ha_heartbeat_stale,
            "safety_state": self.last_decision.safety_state,
        }
        try:
            wallbox = self.last_wallbox
            context.update(
                {
                    "previous_setpoint_a": wallbox.setpoint_a,
                    "wallbox_status": wallbox.status,
                    "wallbox_charging": wallbox.charging,
                    "wallbox_instant_current_a": wallbox.instant_current_a,
                }
            )
        except Exception as exc:
            context["wallbox_error"] = str(exc)
        return context

    def _append_control_log(self, item: dict[str, Any]) -> None:
        # A stalled device must never hold the controller lock or delay STOP.
        # Keep a bounded backlog and expose dropped records in status.
        with self._lock:
            record = {"ts": _now(), **item}
            record.setdefault("audit", self._audit_context_locked())
            try:
                self._log_queue.put_nowait((self.config.command_log_file, record))
            except queue.Full:
                self._log_dropped += 1

    def _run_log_writer(self) -> None:
        while not self._log_shutdown.is_set() or not self._log_queue.empty():
            try:
                filename, record = self._log_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                self._write_log_record(Path(filename), record)
            except (OSError, ValueError, TypeError):
                with self._lock:
                    self._log_dropped += 1
            finally:
                self._log_queue.task_done()

    @staticmethod
    def _write_log_record(path: Path, record: dict[str, Any]) -> None:
        line = json.dumps(record, separators=(",", ":"), sort_keys=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
