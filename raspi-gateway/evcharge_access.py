"""HTTP access and commissioning policy for the independent public gateway."""
from __future__ import annotations

import base64
import binascii
import hmac
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SOC_LIMITS = {
    "ev_grid_boost_until_soc_pct": (0, 100),
    "ev_low_soc_force_start_pct": (0, 100),
    "pv_battery_start_soc_pct": (22, 100),
}


@dataclass(frozen=True)
class Access:
    password: str = field(repr=False)
    token: str = field(repr=False)
    control_enabled: bool = False
    reason: str = "monitor_only"

    def __post_init__(self):
        if (self.password == self.token or
                not all(len(s) >= 24 and s.isascii() and s.isprintable() and s == s.strip()
                        for s in (self.password, self.token))):
            raise ValueError("Set distinct EVCHARGE_WEB_PASSWORD and EVCHARGE_API_TOKEN (24+ printable ASCII characters)")

    @classmethod
    def from_env(cls, enabled: bool = False, reason: str = "monitor_only") -> Access:
        return cls(os.getenv("EVCHARGE_WEB_PASSWORD", ""), os.getenv("EVCHARGE_API_TOKEN", ""),
                   enabled, reason)

    def authorized(self, header: str) -> bool:
        scheme, _, value = header.partition(" ")
        if not value.isascii():
            return False
        if scheme.lower() == "bearer":
            return hmac.compare_digest(self.token, value)
        if scheme.lower() == "basic":
            expected = base64.b64encode(("evcharge:" + self.password).encode()).decode()
            return hmac.compare_digest(expected, value)
        return False


def same_site(headers) -> bool:
    # Browser Basic auth may be sent automatically. Reject cross-site requests.
    if headers.get("Sec-Fetch-Site", "none") not in {"same-origin", "none"}:
        return False
    if "Origin" not in headers:
        return True
    try:
        origin = urlsplit(headers["Origin"])
        return (origin.scheme in {"http", "https"} and bool(origin.netloc)
                and origin.netloc.lower() == headers.get("Host", "").lower())
    except ValueError:
        return False


def finite(value: Any) -> bool:
    return type(value) in (float, int) and abs(value) <= 1e12 and math.isfinite(value)


def commissioning_error(path: Path, port: str) -> str:
    """Fail closed before creating any automatic control thread."""
    if os.getenv("EVCHARGE_CONTROL_ENABLED") != "1":
        return "monitor_only"
    if not port:
        return "kitcom_unconfigured"
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ImportError, ValueError):
        return "configuration_unavailable"
    except yaml.YAMLError:
        return "invalid_configuration"
    if not isinstance(data, dict):
        return "invalid_configuration"
    for soft, hard in (("contract_soft_w", "contract_hard_w"),
                       ("l1_current_soft_a", "l1_current_hard_a"),
                       ("l1_power_soft_w", "l1_power_hard_w")):
        if not (finite(data.get(soft)) and finite(data.get(hard)) and 0 < data[soft] < data[hard]):
            return "invalid_limits"
    fields = ("min_amps", "max_amps", "absolute_max_amps")
    if not (all(type(data.get(k)) is int for k in fields)
            and 8 <= data["min_amps"] <= data["max_amps"] <= data["absolute_max_amps"] <= 32
            and data["l1_current_soft_a"] > data["min_amps"]
            and finite(data.get("sensor_stale_s")) and 3 <= data["sensor_stale_s"] <= 15):
        return "invalid_limits"
    if (data.get("mode") not in ("off", "safe", "manual", "raspi_auto", "ha_primary")
            or data.get("kitcom_current_command") != "CC"
            or data.get("actuation_backend") != "kitcom_usb"
            or data.get("mqtt_enabled", False) is not False
            or data.get("autopilot_dry_run", False) is not False):
        return "invalid_configuration"
    host = os.getenv("EVCHARGE_ESPHOME_HOST") or data.get("esphome_host")
    if not isinstance(host, str) or not host.strip() or not os.getenv("EVCHARGE_ESPHOME_KEY"):
        return "meter_unconfigured"
    try:
        if len(base64.b64decode(os.environ["EVCHARGE_ESPHOME_KEY"], validate=True)) != 32:
            return "invalid_meter_key"
    except (binascii.Error, ValueError):
        return "invalid_meter_key"
    return ""


def validate_settings(payload: dict[str, Any]) -> None:
    fields = payload.keys() - {"source", "reason"}
    if not fields or not fields <= SOC_LIMITS.keys():
        raise ValueError("Only SOC thresholds can be configured through HTTP")
    for name in fields:
        low, high = SOC_LIMITS[name]
        if not finite(payload[name]) or not low <= payload[name] <= high:
            raise ValueError(f"{name} must be a number in {low}..{high}")
