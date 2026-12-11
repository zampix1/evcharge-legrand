#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import mimetypes
import os
from pathlib import Path
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from evcharge_access import Access, commissioning_error, finite, same_site, validate_settings
from evcharge_kitcom import DEFAULT_KITCOM_PORT, KITCOM_AUTH_WRITE_CONFIRM, KITCOM_CURRENT_WRITE_CONFIRM, KitComStatusService, kitcom_ev_connected, normalize_current_write_command
from evcharge_rs485 import RS485StatusService
from evcharge_smart import ControlConfig, SmartController, WallboxSnapshot


WALLBOX_FRESH_SECONDS = 120.0


def configure_kitcom_admission(kitcom: KitComStatusService, smart: SmartController | None) -> None:
    """Check all live CC/start paths at the serial write boundary, without I/O."""
    def wallbox_from_before(before: dict[str, Any]) -> WallboxSnapshot | None:
        values = before.get("values") or {}
        state = str(values.get("state") or "").strip()
        connected = kitcom_ev_connected(state)
        try:
            current = float(values.get("cc"))
        except (TypeError, ValueError):
            return None
        if connected is None or not current.is_integer() or not 8 <= current <= 32:
            return None
        # Some firmware replies include CCI alongside State/CC. Only that
        # freshly read actual current can be credited; never use cached EV draw.
        actual_a = 0.0
        voltage = smart.last_sensor.l1_voltage_v if smart else None
        try:
            reported_a = float(values.get("cci"))
            if state in {"C", "E"} and 0 <= reported_a <= 32 and voltage and voltage > 0:
                actual_a = reported_a
        except (TypeError, ValueError):
            pass
        return WallboxSnapshot(
            connected=True, ev_connected=connected, charging=state in {"C", "E"},
            status=f"KitComState:{state}", setpoint_a=int(current),
            instant_current_a=actual_a, ev_power_w=actual_a * voltage if voltage else 0.0,
            raw={"kitcom": {"ts": time.time(), "values": {"cc": str(int(current))}}},
        )

    def admission(amps: int, command: str, before: dict[str, Any], *, start: bool = False) -> dict[str, Any] | None:
        if smart is None:
            return {"ok": False, "error": "smart safety controller required for live current/start"}
        wallbox = wallbox_from_before(before)
        if wallbox is None:
            return {"ok": False, "error": "fresh valid wallbox State and current limit required"}
        if command in {"CCS", "CCEl"}:
            try:
                previous_cap = float((before.get("values") or {}).get(command.lower()))
            except (TypeError, ValueError):
                previous_cap = 0.0
            if not previous_cap.is_integer() or not 8 <= previous_cap <= 32:
                return {"ok": False, "error": "fresh valid station current cap required"}
            # A station/installation ceiling is not a request to draw that
            # current. Live tests (2026-06-06) show raising CCS leaves CC as is.
            # Compare effective limits while retaining the independently read CC.
            requested = wallbox.setpoint_a
            wallbox.setpoint_a = min(requested, int(previous_cap))
            wallbox.raw["kitcom"]["values"]["cc"] = str(wallbox.setpoint_a)
            amps = min(requested, amps)
        if start and wallbox.ev_connected is not True:
            return {"ok": False, "error": "EV not connected"}
        rejection = smart.validate_current_admission(amps, start_when_idle=start, wallbox=wallbox)
        if rejection is None:
            # This callback runs at the serial write boundary. A denied
            # software request must not invalidate newer measured EV draw.
            smart.note_current_wire_attempt()
        return rejection

    def authorize(before: dict[str, Any]) -> dict[str, Any] | None:
        wallbox = wallbox_from_before(before)
        if wallbox is None:
            return {"ok": False, "error": "fresh valid wallbox State and CC required before start"}
        # In State B a successfully queued CC:16 can still read back CC:32;
        # CAUOK then applies CC:16 (actual trace 2026-10-11). The serial service
        # supplies this one-shot target only after validating its exact ACK,
        # age, thread and unchanged write generation at the final write boundary.
        prepared = before.get("prepared_start_current_a")
        amps = prepared if wallbox.status == "KitComState:B" and isinstance(prepared, int) else wallbox.setpoint_a
        return admission(amps, "CC", before, start=True)

    kitcom.current_admission = admission
    kitcom.authorization_admission = authorize


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _parse_extra_ports(value: str) -> list[int]:
    """Parse una lista di porte extra ('8766' / '8080,8766') in interi validi.

    Read-only helper: nessun effetto su logica smart/KitCom/RS485. Ignora
    voci vuote/non numeriche e duplicati; mantiene l'ordine.
    """
    ports: list[int] = []
    for chunk in str(value or "").replace(";", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            port = int(chunk)
        except ValueError:
            continue
        if 1 <= port <= 65535 and port not in ports:
            ports.append(port)
    return ports


def start_http_server(
    smart: SmartController | None,
    kitcom: KitComStatusService | None,
    rs485: RS485StatusService | None,
    bind: str,
    port: int,
    web_root: str,
    extra_ports: str = "",
    *, access: Access | None = None,
) -> ThreadingHTTPServer:
    root = Path(web_root).resolve()
    policy = access or Access.from_env()

    def compact_control_status() -> dict[str, Any]:
        if not smart:
            return {"ok": False, "error": "smart controller disabled"}

        status = smart.status()
        sensors = status.get("sensors") if isinstance(status.get("sensors"), dict) else {}
        wallbox = status.get("wallbox") if isinstance(status.get("wallbox"), dict) else {}
        wallbox_raw = wallbox.get("raw") if isinstance(wallbox.get("raw"), dict) else {}
        kitcom = wallbox_raw.get("kitcom") if isinstance(wallbox_raw.get("kitcom"), dict) else {}
        kitcom_values = kitcom.get("values") if isinstance(kitcom.get("values"), dict) else {}
        kitcom_decoded = kitcom.get("decoded") if isinstance(kitcom.get("decoded"), dict) else {}
        decision = status.get("decision") if isinstance(status.get("decision"), dict) else {}
        details = decision.get("details") if isinstance(decision.get("details"), dict) else {}

        sensor_keys = (
            "ok", "source", "ts", "error", "age_s", "stale", "l1_voltage_v",
            "l1_current_a", "l1_power_w", "l2_power_w", "l3_power_w",
            "grid_total_w", "import_total_w", "export_total_w", "pv_power_w",
            "pv_battery_soc_pct", "pv_battery_power_w", "ev_plugged", "ev_charging",
            "ev_soc_pct",
        )
        wallbox_keys = (
            "connected", "status", "general_status", "mode", "setpoint_a",
            "instant_current_a", "ev_power_w", "ev_connected", "charging",
        )
        top_level_keys = (
            "ok", "mode", "effective_mode", "owner", "ha_heartbeat_age_s",
            "ha_heartbeat_stale", "sensor_source", "sensor_provider_status",
            "sensor_provider_error", "sensor_freshness_s", "local_fallback_available",
            "autopilot_dry_run", "actuation_backend", "kitcom_current_command",
            "control_config", "esphome_host", "esphome_port",
            "wallbox_operational", "wallbox_operational_source", "target_amps",
            "target_reason", "cooldown_remaining_s", "restart_lockout", "safety_state",
            "manual_override_remaining_s", "manual_session", "pause_persisted", "pause_warning", "log_dropped",
        )
        compact = {key: status.get(key) for key in top_level_keys if key in status}
        compact["sensors"] = {key: sensors.get(key) for key in sensor_keys if key in sensors}
        compact["wallbox"] = {key: wallbox.get(key) for key in wallbox_keys if key in wallbox}
        kitcom_skipped = bool(kitcom.get("skipped"))
        if kitcom_skipped:
            kitcom_read_status = "skipped"
        elif kitcom.get("read_ok"):
            kitcom_read_status = "read"
        elif kitcom.get("last_error"):
            kitcom_read_status = "error"
        elif kitcom:
            kitcom_read_status = "read_null"
        else:
            kitcom_read_status = "absent"
        compact["kitcom"] = {
            "ok": kitcom.get("ok", False),
            "connected": kitcom.get("connected", False),
            "read_ok": kitcom.get("read_ok", False),
            "skipped": kitcom_skipped,
            "read_status": kitcom_read_status,
            "freshness_s": kitcom.get("freshness_s"),
            "last_error": kitcom.get("last_error"),
            "values": {
                key: kitcom_values.get(key)
                for key in ("state", "cc", "ccs", "ccel", "fm", "bt", "initialized")
                if key in kitcom_values
            },
            "decoded": {
                key: kitcom_decoded.get(key)
                for key in ("state", "error", "fm", "bt", "initialized", "modbus")
                if key in kitcom_decoded
            },
        }
        compact["decision"] = {
            "action": decision.get("action"),
            "target_amps": decision.get("target_amps"),
            "reason": decision.get("reason"),
            "safety_state": decision.get("safety_state"),
            "details": {
                key: details.get(key)
                for key in ("pv_battery_ready", "pv_power_ready", "grid_start_ok")
                if key in details
            },
        }
        return compact

    def health_payload() -> dict[str, Any]:
        payload = {
            "ok": True,
            "http_alive": True,
            "connected": False,
            "wallbox_state_fresh": False,
        }
        payload["wallbox_operational"] = False
        payload["wallbox_operational_source"] = "none"
        if not smart:
            return payload

        try:
            smart_status = smart.status()
        except Exception as exc:
            payload["smart_error"] = str(exc)
            return payload

        wallbox = smart_status.get("wallbox") if isinstance(smart_status, dict) else {}
        raw = wallbox.get("raw") if isinstance(wallbox, dict) else {}
        kitcom = raw.get("kitcom") if isinstance(raw, dict) and isinstance(raw.get("kitcom"), dict) else {}
        rs485 = raw.get("rs485") if isinstance(raw, dict) and isinstance(raw.get("rs485"), dict) else {}
        kitcom_fresh = _number(kitcom.get("freshness_s"))
        rs485_fresh = _number(rs485.get("freshness_s"))
        operational_fresh = any(
            age is not None and age < WALLBOX_FRESH_SECONDS for age in (kitcom_fresh, rs485_fresh)
        )
        operational = bool(smart_status.get("wallbox_operational") or (wallbox or {}).get("connected"))

        payload["connected"] = operational
        payload["wallbox_operational"] = operational
        payload["wallbox_operational_source"] = smart_status.get("wallbox_operational_source") or "none"
        payload["wallbox_state_fresh"] = bool(operational and operational_fresh)
        payload["kitcom_connected"] = bool(kitcom.get("connected"))
        payload["rs485_connected"] = bool(rs485.get("connected"))
        payload["operational_mode"] = wallbox.get("mode") if isinstance(wallbox, dict) else None
        payload["operational_status"] = wallbox.get("status") if isinstance(wallbox, dict) else None
        payload["operational_current_a"] = wallbox.get("instant_current_a") if isinstance(wallbox, dict) else None
        payload["operational_setpoint_a"] = wallbox.get("setpoint_a") if isinstance(wallbox, dict) else None
        if payload["wallbox_state_fresh"]:
            payload["error"] = None
        return payload

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(12)

        def _authorized(self) -> bool:
            if not policy.authorized(self.headers.get("Authorization", "")):
                self._send_json(401, {"ok": False, "error": "authentication required"})
                return False
            if not same_site(self.headers):
                self._send_json(403, {"ok": False, "error": "cross-site request denied"})
                return False
            return True

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="EVCharge"')
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            cache = "no-store" if content_type.startswith(("text/html", "application/json")) else "max-age=60"
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            self._send_bytes(status, "application/json", body)

        def _send_file(self, relative: str) -> None:
            try:
                path = (root / relative).resolve()
                path.relative_to(root)
                if not path.is_file():
                    raise FileNotFoundError(relative)
                content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                if content_type.startswith("text/") or path.suffix in {".js", ".css", ".svg"}:
                    content_type = f"{content_type}; charset=utf-8"
                self._send_bytes(200, content_type, path.read_bytes())
            except (OSError, ValueError):
                self._send_json(404, {"ok": False, "error": "not found"})

        def do_GET(self) -> None:
            if not self._authorized():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if path in ("/", "/index.html"):
                self._send_file("index.html")
            elif path.startswith("/static/"):
                self._send_file(path.removeprefix("/static/"))
            elif path == "/api/access":
                self._send_json(200, {
                    "control_enabled": policy.control_enabled,
                    "reason": policy.reason,
                    "kitcom_configured": bool(kitcom and kitcom.port),
                    "min_amps": smart.config.min_amps if smart else 8,
                    "max_amps": smart.config.max_amps if smart else 8,
                    "history_enabled": False, "profile_enabled": False,
                })
            elif path == "/health":
                self._send_json(200, health_payload())
            elif path == "/api/kitcom/status":
                self._send_json(200, kitcom.status() if kitcom else {"ok": False, "error": "KitCom disabled"})
            elif path == "/api/kitcom/modbus/snapshot":
                self._send_json(200, kitcom.modbus_snapshot() if kitcom else {"ok": False, "error": "KitCom disabled"})
            elif path == "/api/kitcom/current/snapshot":
                self._send_json(200, kitcom.current_snapshot() if kitcom else {"ok": False, "error": "KitCom disabled"})
            elif path == "/api/kitcom/mode/snapshot":
                self._send_json(200, kitcom.modbus_snapshot() if kitcom else {"ok": False, "error": "KitCom disabled"})
            elif path == "/api/kitcom/query":
                if not kitcom:
                    self._send_json(503, {"ok": False, "error": "KitCom disabled"})
                    return
                query_name = query.get("query", query.get("name", [""]))[0]
                self._send_json(200, kitcom.query(query_name))
            elif path == "/api/rs485/status":
                self._send_json(200, rs485.status() if rs485 else {"ok": False, "error": "RS485 disabled"})
            elif path == "/api/rs485/scan":
                if not rs485:
                    self._send_json(503, {"ok": False, "error": "RS485 disabled"})
                    return
                try:
                    max_attempts = int(query.get("max_attempts", ["24"])[0])
                    max_attempts = max(1, min(max_attempts, 96))
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(200, rs485.scan(max_attempts=max_attempts))
            elif path == "/api/rs485/manual-map":
                if not rs485:
                    self._send_json(503, {"ok": False, "error": "RS485 disabled"})
                    return
                self._send_json(200, rs485.manual_map())
            elif path == "/api/control/status":
                self._send_json(200, smart.status() if smart else {"ok": False, "error": "smart controller disabled"})
            elif path == "/api/control/status/compact":
                self._send_json(200, compact_control_status())
            elif path == "/api/control/config":
                self._send_json(200, smart.get_config() if smart else {"ok": False, "error": "smart controller disabled"})
            elif path == "/api/control/debug-snapshot":
                self._send_json(200, smart.debug_snapshot() if smart else {"ok": False, "error": "smart controller disabled"})
            elif path == "/api/control/provider-status":
                self._send_json(200, smart.provider_status() if smart else {"ok": False, "error": "smart controller disabled"})
            elif path == "/api/solar-follow":
                self._send_json(200, smart.solar_follow_snapshot() if smart else {"ok": False, "error": "smart controller disabled"})
            elif path == "/api/solar-follow/history":
                if not smart:
                    self._send_json(200, {"ok": False, "error": "smart controller disabled"})
                    return
                try:
                    hours = float(query.get("hours", ["12"])[0])
                    limit = int(query.get("limit", ["1400"])[0])
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(200, smart.solar_follow_history(hours=hours, limit=limit))
            elif path == "/api/energy/daily":
                if not smart:
                    self._send_json(200, {"ok": False, "error": "smart controller disabled"})
                    return
                try:
                    days = int(query.get("days", ["30"])[0])
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(200, smart.energy_daily(days=days))
            else:
                self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if not 0 <= length <= 16384 or "Transfer-Encoding" in self.headers:
                    raise ValueError("invalid request size or encoding")
                body = self.rfile.read(length) if length else b"{}"
                if len(body) != length:
                    raise ValueError("incomplete body")
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            if not self._authorized():
                return
            if self.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
                self._send_json(415, {"ok": False, "error": "application/json required"})
                return
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
                if isinstance(payload, dict) and any(isinstance(v, (dict, list)) or
                        (isinstance(v, (float, int)) and not isinstance(v, bool) and not finite(v))
                        for v in payload.values()):
                    raise ValueError("expected flat JSON with finite values")
                if not isinstance(payload, dict):
                    raise ValueError("JSON body must be an object")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            parsed = urlparse(self.path)
            path = parsed.path

            if path != "/api/control/stop" and not policy.control_enabled:
                self._send_json(403, {"ok": False, "error": "monitor only", "reason": policy.reason})
                return
            # Maintenance writes (station mode, reset, commissioning and
            # station ceilings) are not part of the public charging API.
            if path == "/api/control/config":
                try:
                    validate_settings(payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
            if path in {"/api/kitcom/current/set", "/api/control/target-current"}:
                amps = payload.get("amps", payload.get("target_amps", payload.get("current_a")))
                if (not smart or type(amps) is not int or
                        not smart.config.min_amps <= amps <= smart.config.max_amps or
                        (path == "/api/kitcom/current/set" and payload.get("command") != "CC")):
                    self._send_json(400, {"ok": False, "error": "expected CC within configured amp limits"})
                    return
            if path == "/api/control/target-power":
                watts = payload.get("watts", payload.get("target_power_w"))
                if not finite(watts) or watts <= 0:
                    self._send_json(400, {"ok": False, "error": "positive watts required"})
                    return
            if path == "/api/control/manual-override":
                duration = payload.get("seconds", payload.get("duration_s", 600))
                if not finite(duration) or duration <= 0:
                    self._send_json(400, {"ok": False, "error": "positive duration required"})
                    return
            if path.startswith("/api/kitcom/current/"):
                if not kitcom:
                    self._send_json(503, {"ok": False, "error": "KitCom disabled"})
                    return
                dry_run = bool(payload.get("dry_run", not bool(payload.get("apply"))))
                confirm = str(payload.get("confirm", ""))
                source = str(payload.get("source", "MANUAL"))
                reason = str(payload.get("reason", path.rsplit("/", 1)[-1]))
                try:
                    if path == "/api/kitcom/current/snapshot":
                        response = kitcom.current_snapshot()
                    elif path == "/api/kitcom/current/set":
                        current_command = "CC"
                        amps = payload.get("amps", payload.get("current_a"))
                        normalized = normalize_current_write_command(current_command, amps)
                        if not dry_run and smart:
                            epoch = smart.manual_epoch(payload.get("manual_session"))
                            if epoch is None:
                                self._send_json(409, {"ok": False, "error": "select manual mode again before applying current"})
                                return
                            with smart.current_actuation(
                                int(normalized.split(":", 1)[1]),
                                expected_epoch=epoch,
                                admission_at_wire_only=normalized.split(":", 1)[0] != "CC",
                            ):
                                response = kitcom.set_current(
                                    amps=amps, command=current_command, dry_run=False,
                                    confirm=confirm, source=source, reason=reason,
                                )
                            if smart.manual_epoch(payload.get("manual_session")) != epoch:
                                self._send_json(409, {"ok": False, "error": "current superseded by stop or mode change"})
                                return
                        else:
                            response = kitcom.set_current(
                                amps=amps, command=current_command, dry_run=dry_run,
                                confirm=confirm, source=source, reason=reason,
                            )
                    else:
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                except (ValueError, RuntimeError) as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                status_code = 200 if response.get("ok") else 400
                if response.get("last_error") and "port" in str(response.get("last_error")).lower():
                    status_code = 503
                self._send_json(status_code, response)
                return

            if path == "/api/rs485/write-coil":
                self._send_json(409, {
                    "ok": False,
                    "error": "RS485 is diagnostic-only; use guarded native KitCom control",
                })
                return

            if path.startswith("/api/control/"):
                if not smart:
                    self._send_json(503, {"ok": False, "error": "smart controller disabled"})
                    return
                status, response = smart.handle_post(path, payload)
                self._send_json(status, response)
                return

            self._send_json(404, {"ok": False, "error": "not found"})

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    class EVChargeHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 32

    server = EVChargeHTTPServer((bind, port), Handler)
    thread = threading.Thread(target=server.serve_forever, name="evcharge-http", daemon=True)
    thread.start()
    print(f"http listening on {bind}:{port}", flush=True)
    # Listener aggiuntivi (es. porta legacy 8766 accanto alla canonica 8080).
    # Condividono lo stesso Handler: nessuna logica smart/KitCom/RS485 cambia,
    # e' solo un secondo socket verso lo stesso gateway.
    extra_servers: list[ThreadingHTTPServer] = []
    for extra in _parse_extra_ports(extra_ports):
        if extra == port:
            continue
        try:
            extra_server = EVChargeHTTPServer((bind, extra), Handler)
        except OSError as exc:
            print(f"http extra port {extra} unavailable: {exc}", flush=True)
            continue
        threading.Thread(
            target=extra_server.serve_forever, name=f"evcharge-http-{extra}", daemon=True
        ).start()
        extra_servers.append(extra_server)
        print(f"http also listening on {bind}:{extra}", flush=True)
    server.extra_servers = extra_servers
    return server


def make_wallbox_reader(
    kitcom: KitComStatusService | None,
    rs485: RS485StatusService | None,
) -> Callable[[ControlConfig, float], WallboxSnapshot]:
    """Read native wallbox state, reusing the bounded operational cache."""
    operational_wallbox_cache: dict[str, Any] = {"ts": 0.0, "kitcom": None, "rs485": None}
    operational_wallbox_cache_ttl_s = 30.0

    def read_operational_wallbox(config: ControlConfig, voltage: float) -> WallboxSnapshot:
        now = time.time()
        cache_fresh = bool(operational_wallbox_cache["ts"] and now - float(operational_wallbox_cache["ts"]) < operational_wallbox_cache_ttl_s)
        if cache_fresh:
            kitcom_snapshot = operational_wallbox_cache.get("kitcom") or {"ok": False, "last_error": "KitCom cache empty"}
            rs485_snapshot = operational_wallbox_cache.get("rs485") or {"ok": False, "last_error": "RS485 cache empty"}
        else:
            rs485_snapshot = rs485.status() if rs485 else {"ok": False, "last_error": "RS485 disabled"}
            kitcom_snapshot = kitcom.current_snapshot() if kitcom else {"ok": False, "last_error": "KitCom disabled"}
            if kitcom_snapshot.get("ok") or rs485_snapshot.get("ok"):
                operational_wallbox_cache.update({"ts": time.time(), "kitcom": kitcom_snapshot, "rs485": rs485_snapshot})

        kitcom_ok = bool(kitcom_snapshot.get("ok"))
        rs485_ok = bool(rs485_snapshot.get("ok"))
        if not kitcom_ok and not rs485_ok:
            return WallboxSnapshot(raw={
                "operational_source": "none",
                "kitcom": kitcom_snapshot,
                "rs485": rs485_snapshot,
            })

        values = kitcom_snapshot.get("values") if isinstance(kitcom_snapshot.get("values"), dict) else {}

        def parse_int(value: Any) -> int | None:
            try:
                if value is None:
                    return None
                return int(float(str(value).strip()))
            except (TypeError, ValueError):
                return None

        def parse_float(value: Any) -> float | None:
            try:
                if value is None:
                    return None
                return float(str(value).strip())
            except (TypeError, ValueError):
                return None

        def rs485_register(address: int) -> int | None:
            registers = rs485_snapshot.get("registers")
            start_register = parse_int(rs485_snapshot.get("start_register"))
            if not isinstance(registers, list) or start_register is None:
                return None
            offset = address - start_register
            if offset < 0 or offset >= len(registers):
                return None
            return parse_int(registers[offset])

        def rs485_scaled_current(address: int) -> float | None:
            value = rs485_register(address)
            if value is None:
                return None
            return value / 100.0

        rs485_values = {
            "status_word": rs485_register(0xB000),
            "error_word": rs485_register(0xB001),
            "rated_current_a": rs485_scaled_current(0xB00C),
            "max_assignable_current_a": rs485_scaled_current(0xB011),
            "phase1_instant_current_a": rs485_scaled_current(0xB012),
        }
        if kitcom_ok:
            setpoint = parse_int(values.get("cc")) or parse_int(values.get("ccs")) or parse_int(values.get("ccel"))
            state_value = str(values.get("state") or "").strip()
            instant = parse_float(values.get("cci"))
            if instant is not None and not 0 <= instant <= 32:
                instant = None
            charging = instant is not None and instant > 0.5
            # Mappa completa dal firmware: include J/D/I (prima cadevano in None).
            ev_connected = kitcom_ev_connected(state_value)
            status_label = f"KitComState:{state_value}" if state_value else "Managed"
            mode_label = "KitCom"
        else:
            rs485_setpoint = rs485_values["max_assignable_current_a"] or rs485_values["rated_current_a"]
            setpoint = None if rs485_setpoint is None else int(round(rs485_setpoint))
            state_value = ""
            instant = rs485_values["phase1_instant_current_a"]
            if instant is not None and not 0 <= instant <= 32:
                instant = None
            charging = instant is not None and instant > 0.5
            ev_connected = None
            status_label = "Charging" if charging else "Managed"
            mode_label = "Modbus"
        operational_source = "kitcom_usb" if kitcom_ok else "rs485_modbus"
        return WallboxSnapshot(
            connected=True,
            status=status_label,
            general_status="Managed",
            mode=mode_label,
            setpoint_a=setpoint,
            instant_current_a=instant,
            ev_power_w=instant * voltage if instant is not None else None,
            ev_connected=ev_connected,
            charging=charging,
            raw={
                "operational_source": operational_source,
                "kitcom": kitcom_snapshot,
                "rs485": rs485_snapshot,
                "rs485_values": rs485_values,
            },
        )
    return read_operational_wallbox


def gateway(args: argparse.Namespace) -> int:
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda _sig, _frame: stop.set())
        except (ValueError, OSError):
            # Signal registration is unavailable when embedded outside the main thread.
            pass

    if (args.kitcom_port and args.rs485_port and not args.disable_kitcom and not args.disable_rs485
            and Path(args.kitcom_port).resolve() == Path(args.rs485_port).resolve()):
        raise ValueError("KitCom and RS485 must use separate adapters")
    reason = ("controller_disabled" if args.disable_smart_controller else
              commissioning_error(Path(args.control_config), "" if args.disable_kitcom else args.kitcom_port))
    enabled = not reason
    access = None if args.no_http else Access.from_env(enabled, reason)
    if reason:
        print(f"monitor only: {reason}", flush=True)
    kitcom = None if args.disable_kitcom else KitComStatusService(args.kitcom_port, timeout_s=args.kitcom_timeout)
    rs485 = None if args.disable_rs485 else RS485StatusService(
        args.rs485_port, slave=args.rs485_slave, baudrate=args.rs485_baudrate,
        parity=args.rs485_parity, timeout_s=args.rs485_timeout,
    )
    smart: SmartController | None = None
    http_server = None
    try:
        if not args.disable_smart_controller:
            def send_kitcom_current(amps: int, command: str, source: str, reason: str) -> tuple[int, dict[str, Any]]:
                if not enabled:
                    return 403, {"ok": False, "error": "monitor only"}
                if not kitcom:
                    return 503, {"ok": False, "error": "KitCom disabled"}
                try:
                    response = kitcom.set_current(
                        amps=amps,
                        command=command,
                        dry_run=False,
                        confirm=KITCOM_CURRENT_WRITE_CONFIRM,
                        source=source,
                        reason=reason,
                    )
                except ValueError as exc:
                    return 400, {"ok": False, "error": str(exc)}
                status = 200 if response.get("ok") else 400
                if response.get("last_error") and "port" in str(response.get("last_error")).lower():
                    status = 503
                return status, response

            def send_kitcom_current_prepare_start(amps: int, command: str, source: str, reason: str) -> tuple[int, dict[str, Any]]:
                if not enabled:
                    return 403, {"ok": False, "error": "monitor only"}
                if not kitcom:
                    return 503, {"ok": False, "error": "KitCom disabled"}
                try:
                    response = kitcom.set_current_and_prepare_start(
                        amps=amps,
                        command=command,
                        dry_run=False,
                        confirm=KITCOM_CURRENT_WRITE_CONFIRM,
                        source=source,
                        reason=reason,
                    )
                except ValueError as exc:
                    return 400, {"ok": False, "error": str(exc)}
                status = 200 if response.get("ok") else 400
                if response.get("last_error") and "port" in str(response.get("last_error")).lower():
                    status = 503
                return status, response

            def send_kitcom_authorization(authorized: bool, source: str, reason: str) -> tuple[int, dict[str, Any]]:
                if not enabled and authorized:
                    return 403, {"ok": False, "error": "monitor only"}
                if not kitcom:
                    return 503, {"ok": False, "error": "KitCom disabled"}
                try:
                    response = kitcom.set_charge_authorization(
                        authorized=authorized,
                        dry_run=False,
                        confirm=KITCOM_AUTH_WRITE_CONFIRM,
                        source=source,
                        reason=reason,
                    )
                except ValueError as exc:
                    return 400, {"ok": False, "error": str(exc)}
                status = 200 if response.get("ok") else 400
                if response.get("last_error") and "port" in str(response.get("last_error")).lower():
                    status = 503
                return status, response

            smart = SmartController(
                args.control_config,
                kitcom_current_sender=send_kitcom_current,
                kitcom_current_start_sender=send_kitcom_current_prepare_start,
                kitcom_authorization_sender=send_kitcom_authorization,
                wallbox_reader=make_wallbox_reader(kitcom, rs485),
            )
            if kitcom:
                configure_kitcom_admission(kitcom, smart)
            if smart.mapping_error is True:
                enabled = False
                reason = "invalid_ha_mapping"
                print(f"monitor only: {reason}", flush=True)
                access = None if args.no_http else Access.from_env(False, reason)
            if not enabled:
                smart.monitor_only = True
                smart.config.mode = "off"
        elif kitcom:
            configure_kitcom_admission(kitcom, None)
        if not args.no_http:
            http_server = start_http_server(
                smart, kitcom, rs485, args.http_bind, args.http_port, args.web_root,
                extra_ports=args.http_extra_ports, access=access,
            )
        if smart:
            smart.start()
        stop.wait()
    finally:
        if http_server:
            for server in [*getattr(http_server, "extra_servers", []), http_server]:
                server.shutdown()
                server.server_close()
        if smart:
            smart.stop()
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Legrand EV Charge native KitCom/RS485 gateway and smart controller")
    parser.add_argument("--http-bind", default=os.environ.get("EVCHARGE_HTTP_HOST", "127.0.0.1"))
    parser.add_argument(
        "--http-port", type=int, default=int(os.environ.get("EVCHARGE_HTTP_PORT", "8080"))
    )
    parser.add_argument(
        "--http-extra-ports",
        default=os.environ.get("EVCHARGE_HTTP_EXTRA_PORTS", ""),
        help="comma-separated additional ports to also listen on (e.g. legacy 8766 alongside 8080)",
    )
    parser.add_argument("--no-http", action="store_true")
    parser.add_argument("--web-root", default="web", help="directory served at / for the local control UI")
    parser.add_argument("--control-config", default="config/evcharge_control.yaml", help="smart controller YAML/JSON config")
    parser.add_argument("--disable-smart-controller", action="store_true", help="disable smart control endpoints and loop")
    parser.add_argument("--kitcom-port", default=os.getenv("EVCHARGE_KITCOM_PORT", DEFAULT_KITCOM_PORT), help="KitCom USB serial port for control and diagnostics")
    parser.add_argument("--kitcom-timeout", type=float, default=0.8, help="seconds to wait for each KitCom serial response")
    parser.add_argument("--disable-kitcom", action="store_true", help="disable KitCom USB control and diagnostics")
    parser.add_argument("--rs485-port", default=os.getenv("EVCHARGE_RS485_PORT", ""), help="explicit RS485 USB serial port for read-only Modbus diagnostics; empty disables probing to avoid reserved adapters")
    parser.add_argument("--rs485-slave", type=int, default=1, help="Modbus RTU slave address for the wallbox")
    parser.add_argument("--rs485-baudrate", type=int, default=19200, help="Modbus RTU baudrate")
    parser.add_argument("--rs485-parity", default="E", choices=["N", "E", "O"], help="Modbus RTU parity")
    parser.add_argument("--rs485-timeout", type=float, default=0.35, help="seconds to wait for each RS485 response")
    parser.add_argument("--disable-rs485", action="store_true", help="disable RS485 Modbus diagnostic endpoints")
    return parser


def main() -> int:
    return gateway(build_arg_parser().parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
