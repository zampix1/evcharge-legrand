import asyncio
import time
import unittest
import json
import threading
from datetime import datetime, timezone
from dataclasses import asdict
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "raspi-gateway"))

from evcharge_smart import (  # noqa: E402
    CachedHAProvider,
    ControlConfig,
    ControlRuntime,
    CRITICAL_SENSOR_FIELDS,
    ESPHomeProvider,
    GridSample,
    HAProvider,
    ProviderChain,
    SOLAR_FOLLOW_HISTORY_ENTITIES,
    SOLAR_FOLLOW_STATE_ENTITIES,
    SensorSnapshot,
    SmartController,
    WallboxSnapshot,
    compute_decision,
    read_entity_mapping,
    sensor_allows_local_fallback,
    sensor_snapshot_from_mapping,
    _kitcom_current_from_last_command,
)


def sensors(**items):
    base = dict(
        ok=True,
        source="mock",
        ts=time.time(),
        l1_voltage_v=230.0,
        l1_current_a=3.0,
        l1_power_w=500.0,
        l2_power_w=-800.0,
        l3_power_w=-600.0,
        grid_total_w=-2500.0,
        import_total_w=0.0,
        export_total_w=2500.0,
    )
    base.update(items)
    return SensorSnapshot(**base)


def wallbox(**items):
    base = dict(
        connected=True,
        status="Charging",
        general_status="Active",
        mode="Permanent",
        setpoint_a=12,
        instant_current_a=12.0,
        ev_power_w=2760.0,
        ev_connected=True,
        charging=True,
    )
    base.update(items)
    return WallboxSnapshot(**base)


def runtime(**items):
    base = dict(
        now=time.time(),
        export_stable_s=240,
        import_stable_s=0,
        last_restart_age_s=300,
        manual_override_active=False,
        ha_heartbeat_age_s=10,
        ha_heartbeat_stale=False,
        effective_mode="raspi_auto",
    )
    base.update(items)
    return ControlRuntime(**base)


class FixedProvider:
    def __init__(self, source, snapshot):
        self.source = source
        self.snapshot = snapshot

    def read_snapshot(self, config):
        snap = SensorSnapshot(**asdict(self.snapshot))
        snap.source = self.source
        return snap


class SmartDecisionTests(unittest.TestCase):
    def test_missing_native_reader_is_offline_at_startup(self):
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml")
            self.assertFalse(controller.last_wallbox.connected)
            self.assertFalse(controller.status()["wallbox_operational"])
            self.assertEqual(controller.status()["wallbox_operational_source"], "none")

    def test_disconnected_native_reader_cannot_become_operational_from_metadata(self):
        decision = compute_decision(ControlConfig(mode="raspi_auto"), sensors(),
            wallbox(connected=False), runtime())
        self.assertEqual(decision.reason, "wallbox_offline")
        self.assertEqual(decision.action, "noop")

    def test_export_increases_target_with_clamp(self):
        decision = compute_decision(ControlConfig(mode="raspi_auto", max_amps=16), sensors(),
            wallbox(raw={"kitcom": {"ts": time.time()}}), runtime())
        self.assertEqual(decision.action, "set_current")
        self.assertEqual(decision.target_amps, 16)

    def test_import_reduces_target(self):
        snap = sensors(grid_total_w=300, import_total_w=300, export_total_w=0)
        decision = compute_decision(ControlConfig(mode="raspi_auto", max_amps=16), snap, wallbox(setpoint_a=16), runtime())
        self.assertEqual(decision.action, "set_current")
        self.assertLess(decision.target_amps, 16)
        self.assertGreaterEqual(decision.target_amps, 8)

    def test_total_grid_balance_overrides_phase_import_export_split(self):
        snap = sensor_snapshot_from_mapping(
            {
                "ok": True,
                "ts": time.time(),
                "l1_voltage_v": 230.0,
                "l1_current_a": 21.7,
                "l1_power_w": 5000.0,
                "l2_power_w": -2000.0,
                "l3_power_w": -3000.0,
                "grid_total_w": 0.0,
                "import_total_w": 5000.0,
                "export_total_w": 5000.0,
            },
            "mock",
            ControlConfig(),
        )
        self.assertEqual(snap.import_total_w, 0.0)
        self.assertEqual(snap.export_total_w, 0.0)

    def test_triphase_compensation_does_not_stop_when_l1_is_importing(self):
        snap = sensors(
            pv_battery_soc_pct=72, pv_inverter_connected=True,
            l1_current_a=21.7,
            l1_power_w=5000.0,
            l2_power_w=-2000.0,
            l3_power_w=-3000.0,
            grid_total_w=0.0,
            import_total_w=0.0,
            export_total_w=0.0,
        )
        decision = compute_decision(
            ControlConfig(
                mode="raspi_auto",
                max_amps=24,
                l1_current_hard_a=28.0,
                l1_power_hard_w=6500.0,
                import_stop_threshold_w=1800.0,
            ),
            snap,
            wallbox(setpoint_a=14, instant_current_a=14.0, ev_power_w=3220.0),
            runtime(import_stable_s=240),
        )
        self.assertNotEqual(decision.action, "stop")
        self.assertNotEqual(decision.safety_state, "hard_limit")

    def test_target_under_min_stops_after_stability(self):
        snap = sensors(grid_total_w=2000, import_total_w=2000, export_total_w=0)
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", import_stop_threshold_w=1800, stop_import_stable_s=180),
            snap,
            wallbox(setpoint_a=8, instant_current_a=8, ev_power_w=1840),
            runtime(below_min_stable_s=240, import_stable_s=240),
        )
        self.assertEqual(decision.action, "stop")

    def test_target_under_min_holds_min_when_import_is_tolerable(self):
        snap = sensors(grid_total_w=900, import_total_w=900, export_total_w=0)
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", import_stop_threshold_w=1800, stop_import_stable_s=180),
            snap,
            wallbox(setpoint_a=8, instant_current_a=8, ev_power_w=1840),
            runtime(below_min_stable_s=240, import_stable_s=240),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "target_below_min_hold_min")

    def test_target_under_min_waits_before_import_stop(self):
        snap = sensors(grid_total_w=2000, import_total_w=2000, export_total_w=0)
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", import_stop_threshold_w=1800, stop_import_stable_s=180),
            snap,
            wallbox(setpoint_a=8, instant_current_a=8, ev_power_w=1840),
            runtime(below_min_stable_s=240, import_stable_s=30),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "import_stop_waiting_stability")

    def test_target_under_min_reduces_to_min_before_stopping(self):
        snap = sensors(grid_total_w=1200, import_total_w=1200, export_total_w=0)
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", min_amps=8, max_amps=14, import_reduce_threshold_w=300),
            snap,
            wallbox(setpoint_a=14, instant_current_a=13.6, ev_power_w=3128),
            runtime(below_min_stable_s=10),
        )
        self.assertEqual(decision.action, "set_current")
        self.assertEqual(decision.target_amps, 8)
        self.assertEqual(decision.reason, "target_below_min_reduce")
        self.assertFalse(decision.may_increase)

    def test_target_under_min_stops_when_actual_current_already_at_min(self):
        snap = sensors(grid_total_w=1200, import_total_w=1200, export_total_w=0)
        decision = compute_decision(
            ControlConfig(
                mode="raspi_auto",
                min_amps=8,
                max_amps=20,
                import_stop_threshold_w=900,
                stop_import_stable_s=90,
            ),
            snap,
            wallbox(setpoint_a=20, instant_current_a=7.9, ev_power_w=1817),
            runtime(below_min_stable_s=600, import_stable_s=600),
        )
        self.assertEqual(decision.action, "stop")
        self.assertEqual(decision.reason, "target_below_min_stop")

    def test_hard_l1_limit_stops_at_min(self):
        snap = sensors(l1_current_a=16.2, l1_power_w=3800, grid_total_w=1000, import_total_w=1000, export_total_w=0)
        decision = compute_decision(
            ControlConfig(mode="raspi_auto"),
            snap,
            wallbox(setpoint_a=8, instant_current_a=8, ev_power_w=1840),
            runtime(),
        )
        self.assertEqual(decision.action, "stop")
        self.assertEqual(decision.safety_state, "hard_limit")

    def test_hard_l1_limit_reduces_above_min(self):
        snap = sensors(l1_current_a=16.2, l1_power_w=3800, grid_total_w=1000, import_total_w=1000, export_total_w=0)
        decision = compute_decision(ControlConfig(mode="raspi_auto"), snap, wallbox(setpoint_a=14), runtime())
        self.assertEqual(decision.action, "set_current")
        self.assertEqual(decision.target_amps, 12)
        self.assertFalse(decision.may_increase)

    def test_hard_contract_reduces_during_manual_override(self):
        decision = compute_decision(
            ControlConfig(
                mode="raspi_auto",
                min_amps=8,
                contract_soft_w=6000,
                contract_hard_w=6600,
                min_change_delta_a=2,
            ),
            sensors(grid_total_w=7000, import_total_w=7000, export_total_w=0),
            wallbox(setpoint_a=18, instant_current_a=17.8, ev_power_w=4094),
            runtime(manual_override_active=True),
        )
        self.assertEqual(decision.action, "set_current")
        self.assertEqual(decision.target_amps, 13)
        self.assertEqual(decision.reason, "hard_limit_reduce")
        self.assertEqual(decision.source, "SAFETY")
        self.assertEqual(decision.safety_state, "hard_limit")
        self.assertTrue(decision.details["hard_contract"])
        self.assertEqual(decision.details["net_grid_import_w"], 7000)
        self.assertEqual(decision.details["hard_limit_reduction_a"], 5)

    def test_hard_contract_reduces_in_manual_ha_primary_and_off_modes(self):
        snap = sensors(grid_total_w=6800, import_total_w=6800, export_total_w=0)
        for mode in ("manual", "ha_primary", "off"):
            with self.subTest(mode=mode):
                decision = compute_decision(
                    ControlConfig(
                        mode=mode,
                        min_amps=8,
                        contract_soft_w=6000,
                        contract_hard_w=6600,
                        min_change_delta_a=2,
                    ),
                    snap,
                    wallbox(setpoint_a=14, instant_current_a=13.8, ev_power_w=3174),
                    runtime(effective_mode=mode, ha_heartbeat_stale=False),
                )
                self.assertEqual(decision.action, "set_current")
                self.assertEqual(decision.target_amps, 10)
                self.assertEqual(decision.source, "SAFETY")

    def test_hard_contract_stops_at_min_during_manual_override(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", min_amps=8, contract_hard_w=6600),
            sensors(grid_total_w=7100, import_total_w=7100, export_total_w=0),
            wallbox(setpoint_a=8, instant_current_a=7.9, ev_power_w=1817),
            runtime(manual_override_active=True),
        )
        self.assertEqual(decision.action, "stop")
        self.assertEqual(decision.reason, "hard_limit_stop")
        self.assertEqual(decision.source, "SAFETY")

    def test_hard_contract_stops_immediately_when_required_target_is_below_min(self):
        decision = compute_decision(
            ControlConfig(
                mode="manual",
                min_amps=8,
                contract_soft_w=6000,
                contract_hard_w=6600,
            ),
            sensors(grid_total_w=8000, import_total_w=8000, export_total_w=0),
            wallbox(setpoint_a=10, instant_current_a=9.8, ev_power_w=2254),
            runtime(effective_mode="manual"),
        )
        self.assertEqual(decision.action, "stop")
        self.assertEqual(decision.reason, "hard_limit_stop")
        self.assertEqual(decision.source, "SAFETY")
        self.assertLess(decision.details["hard_limit_raw_target_a"], 8)
        self.assertIsNone(decision.details["hard_limit_target_a"])

    def test_net_import_below_contract_does_not_override_manual_mode(self):
        decision = compute_decision(
            ControlConfig(mode="manual", contract_hard_w=6600, l1_current_hard_a=28, l1_power_hard_w=6500),
            sensors(grid_total_w=6200, import_total_w=6200, export_total_w=0, l1_current_a=20, l1_power_w=4600),
            wallbox(setpoint_a=18, instant_current_a=17.8, ev_power_w=4094),
            runtime(effective_mode="manual"),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "manual_override_active")
        self.assertFalse(decision.details["hard_contract"])

    def test_ha_heartbeat_stale_with_esphome_falls_back_to_raspi_auto(self):
        decision = compute_decision(
            ControlConfig(mode="ha_primary", max_amps=16),
            sensors(source="esphome"),
            wallbox(),
            runtime(ha_heartbeat_stale=True, effective_mode="ha_primary"),
        )
        self.assertIn(decision.action, {"set_current", "noop"})
        self.assertNotEqual(decision.reason, "ha_primary_waiting_for_targets")

    def test_ha_heartbeat_stale_with_ha_provider_goes_safe(self):
        decision = compute_decision(
            ControlConfig(mode="ha_primary", max_amps=16),
            sensors(source="ha"),
            wallbox(charging=False),
            runtime(ha_heartbeat_stale=True, effective_mode="ha_primary"),
        )
        self.assertEqual(decision.reason, "safe_mode_idle")
        self.assertEqual(decision.safety_state, "safe")
        self.assertEqual(decision.details.get("fallback"), "safe_no_local_provider")

    def test_ha_primary_with_fresh_heartbeat_but_wallbox_offline_blocks_commands(self):
        decision = compute_decision(
            ControlConfig(mode="ha_primary", max_amps=10),
            sensors(source="ha"),
            wallbox(connected=False, charging=True, status="Charging"),
            runtime(ha_heartbeat_stale=False, effective_mode="ha_primary"),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "wallbox_offline")
        self.assertEqual(decision.safety_state, "offline")
        self.assertEqual(decision.source, "SAFETY")

    def test_raspi_auto_with_wallbox_offline_blocks_commands(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", max_amps=16),
            sensors(source="esphome"),
            wallbox(connected=False, charging=False),
            runtime(effective_mode="raspi_auto"),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "wallbox_offline")
        self.assertEqual(decision.safety_state, "offline")

    def test_only_esphome_allows_local_fallback(self):
        config = ControlConfig()
        now = time.time()
        self.assertTrue(sensor_allows_local_fallback(sensors(source="esphome", ts=now), config, now))
        self.assertFalse(sensor_allows_local_fallback(sensors(source="ha", ts=now), config, now))

    def test_sensor_stale_never_increases(self):
        snap = sensors(ts=time.time() - 60)
        decision = compute_decision(ControlConfig(mode="raspi_auto"), snap, wallbox(setpoint_a=8), runtime())
        self.assertEqual(decision.reason, "sensor_stale_stop")
        self.assertEqual(decision.action, "stop")
        self.assertFalse(decision.may_increase)

    def test_restart_cooldown_blocks_change(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", min_seconds_between_restarts=180),
            sensors(),
            wallbox(setpoint_a=10),
            runtime(last_restart_age_s=30),
        )
        self.assertEqual(decision.reason, "restart_cooldown")

    def test_idle_native_wallbox_keeps_current_without_export(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", min_amps=8, max_amps=14, min_change_delta_a=2),
            sensors(grid_total_w=-100, export_total_w=100),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=12, instant_current_a=0.0, ev_power_w=0.0),
            runtime(),
        )
        self.assertEqual(decision.action, "noop")
        self.assertIsNone(decision.target_amps)
        self.assertEqual(decision.reason, "not_enough_export")

    def test_kitcom_backend_does_not_idle_park_from_rs485_setpoint(self):
        decision = compute_decision(
            ControlConfig(
                mode="raspi_auto",
                actuation_backend="kitcom_usb",
                min_amps=8,
                max_amps=20,
                min_change_delta_a=2,
            ),
            sensors(grid_total_w=-100, export_total_w=100),
            wallbox(charging=False, status="Managed", setpoint_a=20, instant_current_a=0.0, ev_power_w=0.0),
            runtime(),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "not_enough_export")

    def test_plug_auto_start_uses_min_current_with_partial_export(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", min_amps=8, max_amps=14, plug_start_min_export_w=300),
            sensors(grid_total_w=-900, export_total_w=900),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=8, instant_current_a=0.0, ev_power_w=0.0),
            runtime(export_stable_s=0),
        )
        self.assertEqual(decision.action, "start")
        self.assertEqual(decision.target_amps, 8)
        self.assertEqual(decision.reason, "plug_auto_min_start")

    def test_actuation_guard_blocks_transient_plug_restart(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", min_amps=8, max_amps=14, plug_start_min_export_w=300),
            sensors(grid_total_w=-900, export_total_w=900),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=8, instant_current_a=0.0, ev_power_w=0.0),
            runtime(export_stable_s=120, actuation_guard_active=True),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "actuation_in_progress")

    def test_plug_auto_start_can_be_disabled(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", plug_auto_start=False, plug_start_min_export_w=300),
            sensors(grid_total_w=-900, export_total_w=900),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=8, instant_current_a=0.0, ev_power_w=0.0),
            runtime(export_stable_s=0),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "not_enough_export")

    def test_kstar_battery_soc_start_uses_min_current_before_export(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", min_amps=8, max_amps=14, plug_start_min_export_w=150, pv_battery_start_soc_pct=50),
            sensors(
                grid_total_w=0,
                import_total_w=0,
                export_total_w=0,
                pv_power_w=4200,
                pv_battery_soc_pct=55,
            ),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=8, instant_current_a=0.0, ev_power_w=0.0),
            runtime(export_stable_s=0),
        )
        self.assertEqual(decision.action, "start")
        self.assertEqual(decision.target_amps, 8)
        self.assertEqual(decision.reason, "pv_battery_soc_start")

    def test_kstar_battery_soc_start_waits_below_threshold(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", pv_battery_start_soc_pct=50),
            sensors(
                grid_total_w=0,
                import_total_w=0,
                export_total_w=0,
                pv_power_w=4200,
                pv_battery_soc_pct=49,
            ),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=8, instant_current_a=0.0, ev_power_w=0.0),
            runtime(export_stable_s=0),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "pv_battery_waiting_soc")

    def test_kstar_battery_soc_start_waits_for_enough_pv(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", plug_start_min_export_w=150, pv_battery_start_soc_pct=50),
            sensors(
                grid_total_w=0,
                import_total_w=0,
                export_total_w=0,
                pv_power_w=1000,
                pv_battery_soc_pct=80,
            ),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=8, instant_current_a=0.0, ev_power_w=0.0),
            runtime(export_stable_s=0),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "pv_battery_ready_waiting_pv")

    def test_kstar_battery_soc_threshold_is_clamped(self):
        self.assertEqual(ControlConfig(pv_battery_start_soc_pct=1).normalized().pv_battery_start_soc_pct, 22.0)
        self.assertEqual(ControlConfig(pv_battery_start_soc_pct=101).normalized().pv_battery_start_soc_pct, 100.0)

    def test_low_ev_soc_forces_min_start_when_guardrails_allow(self):
        decision = compute_decision(
            ControlConfig(
                mode="raspi_auto",
                min_amps=8,
                max_amps=14,
                ev_low_soc_force_start_pct=30,
                contract_hard_w=6600,
                l1_current_hard_a=25.0,
                l1_power_hard_w=5800,
            ),
            sensors(grid_total_w=400, import_total_w=400, export_total_w=0, ev_soc_pct=22),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=8, instant_current_a=0.0, ev_power_w=0.0),
            runtime(export_stable_s=0),
        )
        self.assertEqual(decision.action, "start")
        self.assertEqual(decision.target_amps, 8)
        self.assertEqual(decision.reason, "ev_low_soc_min_start")

    def test_low_ev_soc_start_waits_when_projected_hard_limit_would_trip(self):
        decision = compute_decision(
            ControlConfig(
                mode="raspi_auto",
                min_amps=8,
                ev_low_soc_force_start_pct=30,
                contract_hard_w=2500,
                l1_current_hard_a=25.0,
                l1_power_hard_w=5800,
            ),
            sensors(grid_total_w=1000, import_total_w=1000, export_total_w=0, ev_soc_pct=22),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=8, instant_current_a=0.0, ev_power_w=0.0),
            runtime(export_stable_s=0),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "ev_low_soc_waiting_guardrail")
        self.assertEqual(decision.safety_state, "guardrail")

    def test_low_ev_soc_charging_holds_min_instead_of_stopping_on_import(self):
        decision = compute_decision(
            ControlConfig(
                mode="raspi_auto",
                ev_low_soc_force_start_pct=36,
                import_stop_threshold_w=900,
                stop_import_stable_s=90,
            ),
            sensors(grid_total_w=1400, import_total_w=1400, export_total_w=0, ev_soc_pct=25, l1_current_a=8.5, l1_power_w=1900),
            wallbox(charging=True, setpoint_a=8, instant_current_a=8.1, ev_power_w=1840),
            runtime(import_stable_s=180, below_min_stable_s=180),
        )
        self.assertEqual(decision.action, "noop")
        self.assertEqual(decision.reason, "ev_low_soc_hold_min")

    def test_low_ev_soc_charging_reduces_to_min_instead_of_stopping_on_import(self):
        decision = compute_decision(
            ControlConfig(
                mode="raspi_auto",
                ev_low_soc_force_start_pct=36,
                import_stop_threshold_w=900,
                stop_import_stable_s=90,
                min_change_delta_a=2,
            ),
            sensors(grid_total_w=1900, import_total_w=1900, export_total_w=0, ev_soc_pct=25, l1_current_a=14, l1_power_w=3200),
            wallbox(charging=True, setpoint_a=14, instant_current_a=14.0, ev_power_w=3220),
            runtime(import_stable_s=180, below_min_stable_s=180),
        )
        self.assertEqual(decision.action, "set_current")
        self.assertEqual(decision.target_amps, 8)
        self.assertEqual(decision.reason, "ev_low_soc_reduce_to_min")

    def test_low_ev_soc_start_does_not_override_manual_mode(self):
        decision = compute_decision(
            ControlConfig(mode="manual", ev_low_soc_force_start_pct=30),
            sensors(grid_total_w=400, import_total_w=400, export_total_w=0, ev_soc_pct=22),
            wallbox(charging=False, status="Waiting4Button", setpoint_a=8, instant_current_a=0.0, ev_power_w=0.0),
            runtime(effective_mode="manual"),
        )
        self.assertEqual(decision.action, "noop")
        self.assertIn(decision.reason, {"manual_mode", "manual_override_active"})

    def test_manual_override_blocks_autopilot(self):
        decision = compute_decision(
            ControlConfig(mode="raspi_auto"),
            sensors(),
            wallbox(),
            runtime(manual_override_active=True),
        )
        self.assertEqual(decision.reason, "manual_override_active")

    def test_manual_override_does_not_persist_manual_mode(self):
        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                provider_chain=ProviderChain([FixedProvider("esphome", sensors(source="esphome"))]),
            )
            controller.config = ControlConfig(mode="raspi_auto", manual_override_s=60)
            controller.manual_override(seconds=60, source="WEB_UI", reason="test")
            self.assertEqual(controller.config.mode, "raspi_auto")
            self.assertGreater(controller.manual_override_until, time.time())

    def test_uses_real_voltage_for_conversion(self):
        snap = sensors(l1_voltage_v=240, grid_total_w=-2400, export_total_w=2400)
        decision = compute_decision(
            ControlConfig(mode="raspi_auto", max_amps=16),
            snap,
            wallbox(setpoint_a=8, instant_current_a=8, ev_power_w=1920,
                    raw={"kitcom": {"ts": time.time()}}),
            runtime(),
        )
        self.assertEqual(decision.target_amps, 16)

    def test_provider_priority_esphome_before_ha(self):
        chain = ProviderChain(
            [
                FixedProvider("esphome", sensors(source="esphome")),
                FixedProvider("ha", sensors(source="ha", grid_total_w=-2450, export_total_w=2450)),
            ]
        )
        self.assertEqual(chain.read_snapshot(ControlConfig()).source, "esphome")

    def test_fresh_direct_provider_keeps_priority_over_conflicting_ha_mirror(self):
        now = time.time()
        chain = ProviderChain(
            [
                FixedProvider("esphome", sensors(source="esphome", ts=now - 1, grid_total_w=-50, export_total_w=50, l1_power_w=200)),
                FixedProvider("ha", sensors(source="ha", ts=now, grid_total_w=-6800, export_total_w=6800, l1_power_w=-2200)),
            ]
        )
        snap = chain.read_snapshot(ControlConfig(sensor_stale_s=15))
        self.assertEqual(snap.source, "esphome")
        self.assertEqual(snap.grid_total_w, -50)
        self.assertIn("mirror divergence", chain.last_errors.get("ha", ""))

    def test_provider_fallback_to_ha_when_esphome_fails(self):
        chain = ProviderChain(
            [
                FixedProvider("esphome", SensorSnapshot(ok=False, source="esphome", error="fail")),
                FixedProvider("ha", sensors(source="ha")),
            ]
        )
        self.assertEqual(chain.read_snapshot(ControlConfig()).source, "ha")

    def test_provider_fallback_to_ha_when_esphome_stale(self):
        chain = ProviderChain(
            [
                FixedProvider("esphome", sensors(source="esphome", ts=time.time() - 120)),
                FixedProvider("ha", sensors(source="ha")),
            ]
        )
        snap = chain.read_snapshot(ControlConfig(sensor_stale_s=15))
        self.assertEqual(snap.source, "ha")
        self.assertEqual(chain.last_errors.get("esphome"), "stale")

    def test_provider_none_when_all_fail(self):
        chain = ProviderChain(
            [
                FixedProvider("esphome", SensorSnapshot(ok=False, source="esphome", error="fail")),
                FixedProvider("ha", SensorSnapshot(ok=False, source="ha", error="fail")),
            ]
        )
        snap = chain.read_snapshot(ControlConfig())
        self.assertFalse(snap.ok)
        self.assertEqual(snap.source, "none")

    def test_dry_run_local_fallback_does_not_send_native_current(self):
        sender = Mock(side_effect=AssertionError("dry run must not actuate"))
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml",
                kitcom_current_sender=sender, wallbox_reader=lambda *args: wallbox(raw={"kitcom":{"ts":time.time()}}),
                provider_chain=ProviderChain([FixedProvider("esphome", sensors(source="esphome"))]))
            controller.config = ControlConfig(mode="ha_primary", max_amps=16, autopilot_dry_run=True)
            controller._tick()
        sender.assert_not_called()
        self.assertEqual(controller.last_decision.action, "set_current")
        self.assertEqual(controller.last_decision.reason, "grid_balance_adjust")

    def test_dry_run_does_not_suppress_hard_contract_safety(self):
        kitcom_calls = []
        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                kitcom_current_sender=lambda amps, command, source, reason: kitcom_calls.append(
                    (amps, command, source, reason)
                ) or (200, {"ok": True}),
                wallbox_reader=lambda config, voltage: wallbox(
                    connected=True,
                    status="KitComState:E",
                    setpoint_a=18,
                    instant_current_a=17.8,
                    ev_power_w=4094,
                    ev_connected=True,
                    charging=True,
                    raw={"operational_source": "kitcom_usb", "kitcom": {"ts": time.time(), "values": {"cc": "18"}}},
                ),
                provider_chain=ProviderChain([
                    FixedProvider(
                        "esphome",
                        sensors(
                            source="esphome",
                            grid_total_w=7000,
                            import_total_w=7000,
                            export_total_w=0,
                        ),
                    )
                ]),
            )
            controller.config = ControlConfig(
                mode="manual",
                min_amps=8,
                max_amps=22,
                contract_soft_w=6000,
                contract_hard_w=6600,
                actuation_backend="kitcom_usb",
                kitcom_current_command="CC",
                autopilot_dry_run=True,
            )
            controller._tick()

        self.assertEqual(controller.last_decision.source, "SAFETY")
        self.assertEqual(controller.last_decision.reason, "hard_limit_reduce")
        self.assertEqual(kitcom_calls, [(13, "CC", "SAFETY", "hard_limit_reduce")])

    def test_restart_cooldown_blocks_native_start_after_safety_stop(self):
        current = Mock(return_value=(200, {"ok": True}))
        authorize = Mock(return_value=(200, {"ok": True}))
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml",
                kitcom_current_sender=current, kitcom_authorization_sender=authorize,
                wallbox_reader=lambda *args: wallbox(status="KitComState:B", charging=False,
                    instant_current_a=0, ev_power_w=0))
            controller.config = ControlConfig(mode="raspi_auto", min_amps=8, max_amps=16,
                min_seconds_between_restarts=180)
            controller.last_sensor = sensors()
            self.assertTrue(controller.stop_charging("SAFETY", "hard_limit_stop")["ok"])
            result = controller.apply_current(12, reason="grid_charge_min_start", source="RASPI_AUTO")
        self.assertFalse(result["ok"])
        current.assert_not_called()
        self.assertEqual(authorize.call_count, 1)
        self.assertFalse(authorize.call_args.args[0])

    def test_restart_cooldown_does_not_block_native_safety_reduction(self):
        current = Mock(return_value=(200, {"ok": True}))
        authorize = Mock(return_value=(200, {"ok": True}))
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml",
                kitcom_current_sender=current, kitcom_authorization_sender=authorize,
                wallbox_reader=lambda *args: wallbox(setpoint_a=14, instant_current_a=14))
            controller.config = ControlConfig(mode="raspi_auto", min_amps=8, max_amps=16,
                min_seconds_between_restarts=180)
            controller.last_sensor = sensors()
            controller.stop_charging("SAFETY", "hard_limit_stop")
            result = controller.apply_current(12, reason="hard_limit_reduce", source="SAFETY")
        self.assertTrue(result["ok"])
        self.assertEqual(current.call_args.args[0], 12)
        self.assertEqual(authorize.call_count, 1)
        self.assertFalse(authorize.call_args.args[0])

    def test_native_current_update_while_charging_does_not_stop_or_reauthorize(self):
        current = Mock(return_value=(200, {"ok": True}))
        authorize = Mock(return_value=(200, {"ok": True}))
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml",
                kitcom_current_sender=current, kitcom_authorization_sender=authorize,
                wallbox_reader=lambda *args: wallbox(setpoint_a=12))
            controller.last_sensor = sensors()
            result = controller.apply_current(12, reason="ha_primary_target", source="HA")
        self.assertTrue(result["ok"])
        current.assert_called_once()
        authorize.assert_not_called()

    def test_charge_completed_does_not_auto_start_from_native_current_update(self):
        current = Mock(return_value=(200, {"ok": True}))
        authorize = Mock(return_value=(200, {"ok": True}))
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml",
                kitcom_current_sender=current, kitcom_authorization_sender=authorize,
                wallbox_reader=lambda *args: wallbox(status="ChargeCompleted", charging=False,
                    setpoint_a=8, instant_current_a=0, ev_power_w=0))
            controller.last_sensor = sensors()
            result = controller.apply_current(10, reason="ha_primary_target", source="HA")
        self.assertTrue(result["ok"])
        current.assert_called_once()
        authorize.assert_not_called()
        self.assertEqual(result.get("not_started_reason"), "already_charging_or_not_startable")

    def test_native_current_only_write_never_authorizes_start(self):
        current = Mock(return_value=(200, {"ok": True}))
        authorize = Mock(return_value=(200, {"ok": True}))
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml",
                kitcom_current_sender=current, kitcom_authorization_sender=authorize,
                wallbox_reader=lambda *args: wallbox(status="KitComState:B", charging=False,
                    setpoint_a=12, instant_current_a=0, ev_power_w=0))
            controller.last_sensor = sensors()
            result = controller.apply_current_without_start(8, reason="manual_current_only", source="MANUAL")
        self.assertTrue(result["ok"])
        current.assert_called_once()
        authorize.assert_not_called()
        self.assertEqual(result.get("not_started_reason"), "kitcom_current_only")

    def test_native_backend_never_actuates_without_operational_wallbox_reader(self):
        current = Mock(side_effect=AssertionError("offline wallbox must not receive writes"))
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml", kitcom_current_sender=current)
            result = controller.apply_current(12, reason="grid_balance_adjust", source="RASPI_AUTO")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "wallbox offline")
        current.assert_not_called()

    def test_native_operational_wallbox_reader_is_authoritative(self):
        calls = []

        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                wallbox_reader=lambda config, voltage: wallbox(
                    connected=True,
                    status="KitComState:S",
                    general_status="Managed",
                    mode="KitCom",
                    setpoint_a=14,
                    charging=False,
                    instant_current_a=0.0,
                    ev_power_w=0.0,
                    raw={"operational_source": "kitcom_usb", "kitcom": {"ts": time.time(), "ok": True}},
                ),
                provider_chain=ProviderChain([FixedProvider("esphome", sensors(source="esphome", grid_total_w=-100, export_total_w=100))]),
            )
            controller.config = ControlConfig(mode="raspi_auto", max_amps=16, actuation_backend="kitcom_usb")
            controller._tick()
            status = controller.status()

        self.assertNotEqual(controller.last_decision.reason, "wallbox_offline")
        self.assertTrue(status["wallbox_operational"])
        self.assertEqual(status["wallbox_operational_source"], "kitcom_usb")
        self.assertEqual(calls, [])

    def test_native_current_start_uses_kitcom_authorization(self):
        kitcom_calls = []
        auth_calls = []

        def kitcom_sender(amps, command, source, reason):
            kitcom_calls.append((amps, command, source, reason))
            return 200, {"ok": True, "planned_command": f"{command}:{amps}", "after": {"values": {"ccs": str(amps)}}}

        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                kitcom_current_sender=kitcom_sender,
                kitcom_authorization_sender=lambda authorized, source, reason: auth_calls.append((authorized, source, reason)) or (200, {"ok": True}),

                wallbox_reader=lambda config, voltage: wallbox(
                    status="KitComState:B",
                    mode="KitCom",
                    setpoint_a=20,
                    instant_current_a=0.0,
                    ev_power_w=0.0,
                    ev_connected=True,
                    charging=False,
                    raw={"operational_source": "kitcom_usb", "kitcom": {"ts": time.time(), "ok": True}},
                ),
                provider_chain=ProviderChain([FixedProvider("esphome", sensors(source="esphome"))]),
            )
            controller.config = ControlConfig(mode="raspi_auto", max_amps=16, actuation_backend="kitcom_usb",
                                              l1_current_hard_a=28, l1_power_hard_w=6200)
            controller.last_sensor = sensors()
            result = controller.apply_current(14, reason="grid_balance_adjust", source="RASPI_AUTO")

        self.assertTrue(result["ok"])
        self.assertEqual(result["backend"], "kitcom_usb")
        self.assertEqual(result["started_via"], "kitcom_cauok")
        self.assertEqual(kitcom_calls, [(14, "CCS", "RASPI_AUTO", "grid_balance_adjust")])
        # Ingaggio nativo: autorizzazione RFIDA:1 via KitCom, NESSUN coil RS485.
        self.assertEqual(auth_calls, [(True, "RASPI_AUTO", "grid_balance_adjust")])

    def test_kitcom_start_can_prepare_authorization_in_same_usb_session(self):
        kitcom_calls = []
        auth_calls = []

        def kitcom_start_sender(amps, command, source, reason):
            kitcom_calls.append((amps, command, source, reason))
            return 200, {
                "ok": True,
                "operation": "kitcom_current_prepare_start",
                "planned_commands": [f"{command}:{amps:02d}"],
            }

        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                kitcom_current_sender=lambda amps, command, source, reason: (200, {"ok": True}),
                kitcom_current_start_sender=kitcom_start_sender,
                kitcom_authorization_sender=lambda authorized, source, reason: auth_calls.append((authorized, source, reason)) or (200, {"ok": True}),

                wallbox_reader=lambda config, voltage: wallbox(
                    status="KitComState:B",
                    mode="KitCom",
                    setpoint_a=8,
                    instant_current_a=0.0,
                    ev_power_w=0.0,
                    charging=False,
                    ev_connected=True,
                    raw={"operational_source": "kitcom_usb", "kitcom": {"ts": time.time(), "ok": True}},
                ),
                provider_chain=ProviderChain([FixedProvider("esphome", sensors(source="esphome"))]),
            )
            controller.config = ControlConfig(mode="manual", max_amps=20, actuation_backend="kitcom_usb", kitcom_current_command="CC")
            controller.last_sensor = sensors()
            result = controller.apply_current(8, reason="manual_start", source="MANUAL")

        self.assertTrue(result["ok"])
        self.assertEqual(kitcom_calls, [(8, "CC", "MANUAL", "manual_start")])
        # prepare_start imposta solo CC; l'autorizzazione e' sempre RFIDA:1 (nativo).
        self.assertEqual(auth_calls, [(True, "MANUAL", "manual_start")])
        self.assertEqual(result["steps"][0]["kind"], "kitcom_current_prepare_start")
        self.assertTrue(any(step.get("kind") == "kitcom_authorization" for step in result["steps"]))

    def test_kitcom_engage_from_state_j_uses_rfida_not_coils(self):
        # State:J (EV collegata, in attesa): l'ingaggio deve autorizzare via
        # RFIDA:1 e NON scrivere coil RS485 (B00C/B006), coerente col nativo.
        auth_calls = []

        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                kitcom_current_sender=lambda amps, command, source, reason: (
                    200,
                    {"ok": True, "after": {"values": {"cc": str(amps), "ccs": "20", "ccel": "20"}}},
                ),
                kitcom_authorization_sender=lambda authorized, source, reason: auth_calls.append((authorized, source, reason)) or (200, {"ok": True}),

                wallbox_reader=lambda config, voltage: wallbox(
                    status="KitComState:J",
                    mode="KitCom",
                    setpoint_a=8,
                    instant_current_a=0.0,
                    ev_power_w=0.0,
                    charging=False,
                    ev_connected=True,
                    raw={"operational_source": "kitcom_usb", "kitcom": {"ts": time.time(), "ok": True}},
                ),
                provider_chain=ProviderChain([FixedProvider("esphome", sensors(source="esphome"))]),
            )
            controller.config = ControlConfig(mode="manual", max_amps=20, actuation_backend="kitcom_usb", kitcom_current_command="CC")
            controller.last_sensor = sensors()
            result = controller.apply_current(8, reason="manual_start", source="MANUAL")

        self.assertTrue(result["ok"])
        self.assertEqual(result["started_via"], "kitcom_cauok")
        self.assertEqual(auth_calls, [(True, "MANUAL", "manual_start")])
        self.assertFalse(any(step.get("kind") == "rs485_coil" for step in result["steps"]))

    def test_kitcom_start_stops_if_authorization_fails(self):
        auth_calls = []

        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                kitcom_current_sender=lambda amps, command, source, reason: (
                    200,
                    {"ok": True, "after": {"values": {"cc": str(amps), "ccs": "20", "ccel": "20"}}},
                ),
                kitcom_authorization_sender=lambda authorized, source, reason: auth_calls.append((authorized, source, reason)) or (
                    400,
                    {"ok": False, "last_error": "CAUOK write failed"},
                ),

                wallbox_reader=lambda config, voltage: wallbox(
                    status="KitComState:B",
                    mode="KitCom",
                    setpoint_a=8,
                    instant_current_a=0.0,
                    ev_power_w=0.0,
                    charging=False,
                    ev_connected=True,
                    raw={"operational_source": "kitcom_usb", "kitcom": {"ts": time.time(), "ok": True}},
                ),
                provider_chain=ProviderChain([FixedProvider("esphome", sensors(source="esphome"))]),
            )
            controller.config = ControlConfig(mode="manual", max_amps=20, actuation_backend="kitcom_usb", kitcom_current_command="CC")
            controller.last_sensor = sensors()
            result = controller.apply_current(8, reason="manual_start", source="MANUAL")

        self.assertFalse(result["ok"])
        self.assertEqual(auth_calls, [(True, "MANUAL", "manual_start")])
        self.assertEqual(result["not_started_reason"], "kitcom_authorization_failed")
        self.assertIn("CAUOK", result["error"])

    def test_kitcom_auto_delta_uses_live_cc_not_rs485_limit(self):
        kitcom_calls = []

        def kitcom_sender(amps, command, source, reason):
            kitcom_calls.append((amps, command, source, reason))
            return 200, {"ok": True, "after": {"values": {"cc": str(amps), "ccs": "20", "ccel": "20"}}}

        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                kitcom_current_sender=kitcom_sender,
                wallbox_reader=lambda config, voltage: wallbox(
                    status="KitComState:E",
                    mode="KitCom",
                    setpoint_a=20,
                    instant_current_a=10.0,
                    ev_power_w=2300.0,
                    charging=True,
                    ev_connected=True,
                    raw={
                        "operational_source": "rs485_modbus",
                        "kitcom": {"ts": time.time(), "ok": False, "values": {"cc": "32"}},
                        "rs485": {"ts": time.time(), "ok": True},
                        "rs485_values": {"rated_current_a": 20.0, "max_assignable_current_a": 20.0},
                    },
                ),
                provider_chain=ProviderChain([
                    FixedProvider(
                        "esphome",
                        sensors(source="esphome", grid_total_w=-4000.0, export_total_w=4000.0, import_total_w=0.0),
                    )
                ]),
            )
            controller.config = ControlConfig(
                mode="raspi_auto",
                max_amps=20,
                actuation_backend="kitcom_usb",
                kitcom_current_command="CC",
                l1_current_hard_a=28,
                l1_power_hard_w=6200,
            )
            controller.last_command = {
                "ok": True,
                "backend": "kitcom_usb",
                "target_amps": 10,
                "response": {"after": {"values": {"cc": "10", "ccs": "20", "ccel": "20"}}},
            }
            controller.last_command_ts = time.time()
            controller._tick()

        self.assertEqual(controller.last_decision.action, "set_current")
        self.assertEqual(controller.last_decision.reason, "grid_balance_adjust")
        self.assertEqual(controller.last_decision.details["wallbox_control_setpoint_a"], 10)
        self.assertEqual(controller.last_decision.details["wallbox_control_setpoint_source"], "last_kitcom_command")
        self.assertEqual(kitcom_calls, [(20, "CC", "RASPI_AUTO", "grid_balance_adjust")])

    def test_kitcom_auto_prefers_newer_command_over_cached_snapshot(self):
        kitcom_calls = []
        old_snapshot_ts = time.time() - 5.0

        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                kitcom_current_sender=lambda amps, command, source, reason: kitcom_calls.append((amps, command)) or (200, {"ok": True}),
                wallbox_reader=lambda config, voltage: wallbox(
                    status="KitComState:E",
                    mode="KitCom",
                    setpoint_a=10,
                    instant_current_a=19.6,
                    ev_power_w=4508.0,
                    charging=True,
                    ev_connected=True,
                    raw={
                        "operational_source": "kitcom_usb",
                        "kitcom": {"ts": old_snapshot_ts, "values": {"cc": "10", "ccs": "20", "ccel": "20"}},
                    },
                ),
                provider_chain=ProviderChain([
                    FixedProvider(
                        "esphome",
                        sensors(source="esphome", grid_total_w=-1200.0, export_total_w=1200.0, import_total_w=0.0),
                    )
                ]),
            )
            controller.config = ControlConfig(
                mode="raspi_auto",
                max_amps=20,
                actuation_backend="kitcom_usb",
                kitcom_current_command="CC",
            )
            controller.last_command = {
                "ok": True,
                "backend": "kitcom_usb",
                "target_amps": 20,
                "response": {"after": {"values": {"cc": "20", "ccs": "20", "ccel": "20"}}},
            }
            controller.last_command_ts = time.time()
            controller._tick()

        self.assertEqual(controller.last_decision.reason, "delta_below_threshold")
        self.assertEqual(controller.last_decision.details["wallbox_control_setpoint_a"], 20)
        self.assertEqual(controller.last_decision.details["wallbox_control_setpoint_source"], "last_kitcom_command")
        self.assertEqual(kitcom_calls, [])

    def test_kitcom_backend_respects_configured_command_and_amp_range(self):
        kitcom_calls = []
        with TemporaryDirectory() as tmp:
            controller = SmartController(
                Path(tmp) / "config.yaml",


                kitcom_current_sender=lambda amps, command, source, reason: kitcom_calls.append((amps, command)) or (200, {"ok": True}),
                wallbox_reader=lambda config, voltage: wallbox(status="KitComState:B", mode="KitCom", charging=False, ev_connected=True),
                provider_chain=ProviderChain([FixedProvider("esphome", sensors(source="esphome"))]),
            )
            controller.config = ControlConfig(mode="raspi_auto", min_amps=8, max_amps=14, actuation_backend="kitcom_usb", kitcom_current_command="CC")
            ok_result = controller.apply_current_without_start(10, reason="bench", source="MANUAL")
            bad_result = controller.apply_current_without_start(7, reason="bench", source="MANUAL")

        self.assertTrue(ok_result["ok"])
        self.assertFalse(bad_result["ok"])
        self.assertEqual(kitcom_calls, [(10, "CC")])

    def test_solar_follow_exposes_grid_and_battery_series(self):
        for key in {
            "pv_w",
            "total_consumption_w",
            "wallbox_power_w",
            "ev_consumable_w",
            "target_power_w",
            "grid_import_w",
            "grid_export_w",
            "battery_charge_w",
            "battery_discharge_w",
        }:
            self.assertIn(key, SOLAR_FOLLOW_STATE_ENTITIES)
            self.assertIn(key, SOLAR_FOLLOW_HISTORY_ENTITIES)

        self.assertIn("sensor.sdm630_import_power", SOLAR_FOLLOW_STATE_ENTITIES["grid_import_w"])
        self.assertIn("sensor.sdm630_export_power", SOLAR_FOLLOW_STATE_ENTITIES["grid_export_w"])
        self.assertEqual(
            SOLAR_FOLLOW_HISTORY_ENTITIES["grid_import_w"],
            "sensor.evcharge_grid_import_power",
        )


class SensorFreshnessTests(unittest.TestCase):
    def test_each_critical_field_expires_even_with_fresh_soc(self):
        stamps = {name: 1000.0 for name in CRITICAL_SENSOR_FIELDS}
        stamps["ev_soc_pct"] = 1020.0
        for field_name in CRITICAL_SENSOR_FIELDS:
            with self.subTest(field=field_name):
                field_stamps = dict(stamps, **{name: 1020.0 for name in CRITICAL_SENSOR_FIELDS})
                field_stamps[field_name] = 1000.0
                snap = sensors(ts=1020, ev_soc_pct=55, field_ts=field_stamps)
                self.assertTrue(snap.stale(ControlConfig(), 1020))
                self.assertEqual(snap.invalid_control_fields(ControlConfig(), 1020), [field_name])
                self.assertEqual(snap.age_s(1020), 20)

    def test_missing_invalid_and_future_measurements_fail_closed(self):
        config = ControlConfig(sensor_stale_s=15)
        for field_name in CRITICAL_SENSOR_FIELDS:
            for value in (None, float("nan"), float("inf")):
                with self.subTest(field=field_name, value=value):
                    self.assertTrue(sensors(ts=1000, **{field_name: value}).stale(config, 1000))
        self.assertTrue(sensors(ts=1000, l1_voltage_v=0).stale(config, 1000))
        self.assertFalse(sensors(ts=1000).stale(config, 1015))
        self.assertTrue(sensors(ts=1000).stale(config, 1015.001))
        self.assertTrue(sensors(ts=1000).stale(config, 997))

    def test_mapping_preserves_zero_without_inventing_timestamp_or_voltage(self):
        data = dict(ok=True, l1_voltage_v=230, l1_current_a=0, l1_power_w=0, grid_total_w=0)
        snap = sensor_snapshot_from_mapping(data, "mqtt", ControlConfig())
        self.assertEqual(snap.grid_total_w, 0)
        self.assertEqual(snap.l1_current_a, 0)
        self.assertIsNone(snap.ts)
        self.assertTrue(snap.stale(ControlConfig(), 1000))
        data["ts"] = 1000
        self.assertFalse(sensor_snapshot_from_mapping(data, "mqtt", ControlConfig()).stale(ControlConfig(), 1000))
        del data["l1_voltage_v"]
        self.assertIsNone(sensor_snapshot_from_mapping(data, "mqtt", ControlConfig()).l1_voltage_v)

    def test_derived_grid_uses_oldest_contributing_timestamp(self):
        data = dict(ts=1020, l1_voltage_v=230, l1_current_a=2, l1_power_w=100,
                    import_total_w=2000, export_total_w=100,
                    field_ts={name: 1020 for name in CRITICAL_SENSOR_FIELDS})
        data["field_ts"].update(import_total_w=1000, export_total_w=1020)
        snap = sensor_snapshot_from_mapping(data, "mqtt", ControlConfig())
        self.assertEqual(snap.grid_total_w, 1900)
        self.assertEqual(snap.measurement_ts("grid_total_w"), 1000)
        self.assertTrue(snap.stale(ControlConfig(), 1020))
        del data["export_total_w"]
        self.assertIsNone(sensor_snapshot_from_mapping(data, "mqtt", ControlConfig()).grid_total_w)

    def test_ha_templates_cannot_replace_missing_raw_total_or_phases(self):
        data = dict(ts=1000, l1_voltage_v=230, l1_current_a=2, l1_power_w=100,
                    import_total_w=2000, export_total_w=0)
        self.assertIsNone(sensor_snapshot_from_mapping(data, "ha", ControlConfig()).grid_total_w)
        data.update(l2_power_w=200, l3_power_w=300,
                    field_ts={name: 1000 for name in (*CRITICAL_SENSOR_FIELDS, "l2_power_w", "l3_power_w")})
        data["field_ts"]["l2_power_w"] = 980
        snap = sensor_snapshot_from_mapping(data, "ha", ControlConfig())
        self.assertEqual(snap.grid_total_w, 600)
        self.assertEqual(snap.measurement_ts("grid_total_w"), 980)
        self.assertTrue(snap.stale(ControlConfig(), 1000))

    def read_ha(self, stamps, *, reported=None):
        config = ControlConfig()
        def iso(stamp):
            return datetime.fromtimestamp(stamp, timezone.utc).isoformat()
        values = dict(l1_voltage_v=230, l1_current_a=2, l1_power_w=300, grid_total_w=400, ev_soc_pct=50)
        states = []
        for entity_id, field_name in HAProvider.ENTITY_MAP.items():
            if field_name in values:
                item = dict(entity_id=entity_id, state=str(values[field_name]), last_updated=iso(stamps[field_name]))
                if reported is not None:
                    item["last_reported"] = iso(reported)
                states.append(item)
        response = Mock()
        response.read.return_value = json.dumps(states).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.dict("os.environ", {config.ha_url_env: "http://test.invalid", config.ha_token_env: "test-only"}), \
                patch("evcharge_smart.urlopen", return_value=response), patch("evcharge_smart._now", return_value=1020):
            return HAProvider().read_snapshot(config)

    def test_ha_soc_cannot_refresh_old_electrical_values(self):
        stamps = {name: 1000 for name in CRITICAL_SENSOR_FIELDS}
        stamps["ev_soc_pct"] = 1020
        snap = self.read_ha(stamps)
        self.assertEqual(snap.ts, 1000)
        self.assertTrue(snap.stale(ControlConfig(), 1020))

    def test_ha_last_reported_handles_unchanged_values_but_rejects_future_clock(self):
        stamps = {name: 1000 for name in (*CRITICAL_SENSOR_FIELDS, "ev_soc_pct")}
        snap = self.read_ha(stamps, reported=1020)
        self.assertFalse(snap.stale(ControlConfig(), 1020))
        snap = self.read_ha(stamps, reported=1100)
        self.assertEqual(snap.ts, 1000)
        self.assertTrue(snap.stale(ControlConfig(), 1020))

    def test_esphome_templates_and_connection_cannot_refresh_modbus_dropout(self):
        config = ControlConfig(esphome_host="meter.invalid")
        provider = ESPHomeProvider()
        provider._ensure_worker = Mock()
        provider._entities = {1: "sdm630 l1 voltage", 2: "sdm630 l1 current",
                              3: "sdm630 l1 active power", 4: "sdm630 total power",
                              5: "enel import power", 6: "enel export power"}
        with patch("evcharge_smart._now", return_value=1000):
            for key, value in ((1, 230), (2, 2), (3, 300), (4, 400)):
                provider._on_state(SimpleNamespace(key=key, state=value))
        with patch("evcharge_smart._now", return_value=1020), \
                patch.dict("os.environ", {config.esphome_encryption_key_env: "test-only"}):
            provider._on_state(SimpleNamespace(key=5, state=400))
            provider._on_state(SimpleNamespace(key=6, state=0))
            snap = provider.read_snapshot(config)
        self.assertTrue(provider._connected)
        self.assertEqual(snap.ts, 1000)
        self.assertTrue(snap.stale(config, 1020))
        provider._connected = False
        with patch.dict("os.environ", {config.esphome_encryption_key_env: "test-only"}):
            self.assertFalse(provider.read_snapshot(config).ok)

    def test_stale_stops_all_owners_and_unknown_or_cached_idle_wallbox(self):
        for mode in ("manual", "off", "ha_primary", "raspi_auto", "safe"):
            for box in (wallbox(), wallbox(charging=False), wallbox(connected=False)):
                with self.subTest(mode=mode, box=box.status):
                    decision = compute_decision(ControlConfig(mode=mode), sensors(ts=1000), box,
                                                runtime(now=1020, effective_mode=mode, manual_override_active=True))
                    self.assertEqual((decision.action, decision.source), ("stop", "SAFETY"))
        idle = wallbox(charging=False, ev_connected=False)
        self.assertEqual(compute_decision(ControlConfig(), sensors(ts=1000), idle, runtime(now=1020)).action, "noop")

    def test_hard_limit_with_cached_idle_state_stops_before_mode_ownership(self):
        decision = compute_decision(ControlConfig(mode="off"), sensors(ts=1000, grid_total_w=6600, import_total_w=6600),
                                    wallbox(charging=False), runtime(now=1000, effective_mode="off"))
        self.assertEqual((decision.action, decision.reason), ("stop", "hard_limit_stop"))


class KiaSocTimestampTests(unittest.TestCase):
    NOW = 10000
    ABSENT = object()

    @staticmethod
    def iso(stamp):
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat()

    def config(self):
        return ControlConfig(mode="raspi_auto", min_amps=12, max_amps=32,
                             ev_grid_boost_until_soc_pct=58.5, sensor_stale_s=15)

    def read_ha(self, source_value=ABSENT, *, soc_report=1000,
                source_report=10000, electrical_stamp=9999, source_first=False):
        states = [
            {"entity_id": entity_id, "state": str(value),
             "last_reported": self.iso(electrical_stamp)}
            for entity_id, value in (
                ("sensor.sdm630_l1_voltage", 230),
                ("sensor.sdm630_l1_current", 2),
                ("sensor.sdm630_l1_active_power", 400),
                ("sensor.sdm630_total_power", 500),
            )
        ]
        states.append({"entity_id": "sensor.vehicle_ev_battery_level", "state": "31.5",
                       "last_reported": self.iso(soc_report)})
        if source_value is not self.ABSENT:
            item = {"entity_id": "sensor.vehicle_last_updated_at", "state": source_value,
                    "last_reported": self.iso(source_report),
                    "last_updated": self.iso(source_report)}
            states.insert(0 if source_first else len(states), item)
        response = Mock()
        response.read.return_value = json.dumps(states).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.dict("os.environ", {"HA_URL": "http://test.invalid", "HA_TOKEN": "test-only"}), \
                patch("evcharge_smart.urlopen", return_value=response), \
                patch("evcharge_smart._now", return_value=self.NOW):
            return HAProvider().read_snapshot(self.config())

    def decision(self, snapshot):
        return compute_decision(self.config(), snapshot,
                                wallbox(status="KitComState:B", charging=False,
                                        instant_current_a=0, ev_power_w=0),
                                runtime(now=self.NOW))

    def test_unchanged_soc_uses_fresh_vehicle_timestamp_and_enables_boost(self):
        for source_first in (False, True):
            with self.subTest(source_first=source_first):
                snapshot = self.read_ha(self.iso(9990), source_first=source_first)
                self.assertEqual(snapshot.ev_soc_pct, 31.5)
                self.assertEqual(snapshot.measurement_ts("ev_soc_pct"), 9990)
                self.assertEqual(snapshot.raw[HAProvider.EV_SOC_UPDATED_ENTITY]["state"], self.iso(9990))
                decision = self.decision(snapshot)
                self.assertTrue(decision.details["ev_grid_boost_active"])
                self.assertEqual((decision.action, decision.reason), ("start", "grid_charge_min_start"))

    def test_old_vehicle_timestamp_overrides_fresh_soc_and_timestamp_entity_reports(self):
        snapshot = self.read_ha(self.iso(6000), soc_report=9999, source_report=10000)
        self.assertEqual(snapshot.measurement_ts("ev_soc_pct"), 6000)
        decision = self.decision(snapshot)
        self.assertFalse(decision.details["ev_soc_fresh_for_boost"])
        self.assertFalse(decision.details["ev_grid_boost_active"])
        self.assertEqual(decision.reason, "not_enough_export")

    def test_invalid_or_future_vehicle_timestamp_does_not_fall_back_to_fresh_report(self):
        for source_value in (None, "unknown", "unavailable", "bad timestamp", 9999,
                             self.iso(10000.1), "1970-01-01T02:46:30", self.iso(0)):
            with self.subTest(source_value=source_value):
                snapshot = self.read_ha(source_value, soc_report=9999)
                self.assertIn("ev_soc_pct", snapshot.field_ts)
                self.assertIsNone(snapshot.measurement_ts("ev_soc_pct"))
                self.assertFalse(self.decision(snapshot).details["ev_grid_boost_active"])
                self.assertFalse(snapshot.stale(self.config(), self.NOW))

    def test_absent_vehicle_timestamp_preserves_soc_report_compatibility(self):
        for soc_report, expected_boost in ((9999, True), (1000, False)):
            with self.subTest(soc_report=soc_report):
                snapshot = self.read_ha(soc_report=soc_report)
                self.assertNotIn(HAProvider.EV_SOC_UPDATED_ENTITY, snapshot.raw)
                self.assertEqual(snapshot.measurement_ts("ev_soc_pct"), soc_report)
                self.assertEqual(self.decision(snapshot).details["ev_grid_boost_active"], expected_boost)

    def test_fresh_vehicle_timestamp_cannot_renew_stale_sdm_measurements(self):
        snapshot = self.read_ha(self.iso(9999), electrical_stamp=9980)
        self.assertEqual(snapshot.measurement_ts("ev_soc_pct"), 9999)
        self.assertTrue(all(snapshot.measurement_ts(name) == 9980 for name in CRITICAL_SENSOR_FIELDS))
        self.assertEqual(snapshot.ts, 9980)
        self.assertEqual(self.decision(snapshot).reason, "sensor_stale_stop")

    def merged(self, ha_snapshot):
        direct = sensors(source="esphome", ts=9999, grid_total_w=500,
                         l1_voltage_v=230, l1_current_a=2, l1_power_w=400,
                         field_ts={name: 9999 for name in CRITICAL_SENSOR_FIELDS})
        with patch("evcharge_smart._now", return_value=self.NOW):
            return ProviderChain([FixedProvider("esphome", direct),
                                  FixedProvider("ha", ha_snapshot)]).read_snapshot(self.config())

    def test_optional_ha_merge_preserves_vehicle_timestamp_and_native_sdm_times(self):
        snapshot = self.merged(self.read_ha(self.iso(9980)))
        self.assertEqual(snapshot.source, "esphome")
        self.assertEqual(snapshot.ev_soc_pct, 31.5)
        self.assertEqual(snapshot.measurement_ts("ev_soc_pct"), 9980)
        self.assertTrue(all(snapshot.measurement_ts(name) == 9999 for name in CRITICAL_SENSOR_FIELDS))
        self.assertTrue(self.decision(snapshot).details["ev_grid_boost_active"])

    def test_optional_ha_merge_preserves_invalid_vehicle_timestamp(self):
        snapshot = self.merged(self.read_ha("unavailable", soc_report=9999))
        self.assertEqual(snapshot.source, "esphome")
        self.assertEqual(snapshot.ev_soc_pct, 31.5)
        self.assertIsNone(snapshot.measurement_ts("ev_soc_pct"))
        self.assertFalse(snapshot.stale(self.config(), self.NOW))
        self.assertFalse(self.decision(snapshot).details["ev_grid_boost_active"])


class ESPHomeReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.provider = ESPHomeProvider()
        self.clients = []
        self.tasks = []
        self.seed = True
        owner = self

        class FakeAPIClient:
            def __init__(self, *_args, **_kwargs):
                self.ready = asyncio.Event()
                self.on_stop = None
                self.callback = None
                self.disconnected = False
                self.unsubscribed = False
                owner.clients.append(self)

            async def connect(self, on_stop=None, login=False):
                self.on_stop = on_stop

            async def list_entities_services(self):
                return [SimpleNamespace(key=i, name=name) for i, name in enumerate([
                    "sdm630 total power", "sdm630 l1 current", "sdm630 l1 active power",
                    "sdm630 l1 voltage", "enel import power"
                ], 1)], []

            def subscribe_states(self, callback):
                self.callback = callback
                if owner.seed:
                    self.publish()
                self.ready.set()
                return lambda: setattr(self, "unsubscribed", True)

            def publish(self):
                for key, value in [(1, 500), (2, 3), (3, 650), (4, 230)]:
                    self.callback(SimpleNamespace(key=key, state=value))

            async def disconnect(self, force=False):
                self.disconnected = True
                if self.on_stop:
                    await self.on_stop(True)

        self.api_module = patch.dict(sys.modules, {"aioesphomeapi": SimpleNamespace(APIClient=FakeAPIClient)})
        self.api_module.start()

    async def asyncTearDown(self):
        for task, stop in self.tasks:
            stop.set()
            if not task.done():
                task.cancel()
        await asyncio.gather(*(task for task, _stop in self.tasks), return_exceptions=True)
        self.api_module.stop()

    async def start_session(self):
        stop = threading.Event()
        task = asyncio.create_task(self.provider._watch("no-network.invalid", 6053, "test-only", stop))
        self.tasks.append((task, stop))
        while len(self.clients) < len(self.tasks):
            await asyncio.sleep(0)
        client = self.clients[-1]
        await asyncio.wait_for(client.ready.wait(), timeout=1)
        return task, stop, client

    async def test_disconnect_invalidates_cache_and_wakes_session_for_retry(self):
        task, _stop, client = await self.start_session()
        before = self.provider.cached_snapshot()
        self.assertTrue(before.ok)
        await client.on_stop(False)
        client.publish()  # A queued state from the closed session must not revive it.
        after = self.provider.cached_snapshot()
        self.assertFalse(after.ok)
        self.assertEqual(after.field_ts, before.field_ts)
        self.assertIn("connection closed", after.error)
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(task, timeout=1)
        self.assertTrue(client.disconnected)
        self.assertTrue(client.unsubscribed)

    async def test_reconnect_clears_old_values_and_ignores_old_session_callbacks(self):
        first_task, _stop, first = await self.start_session()
        await first.on_stop(False)
        with self.assertRaises(ConnectionError):
            await first_task
        self.seed = False
        _task, _stop, second = await self.start_session()
        self.assertFalse(self.provider.cached_snapshot().ok)
        self.assertEqual(self.provider.cached_snapshot().raw, {})
        second.publish()
        current = self.provider.cached_snapshot()
        self.assertTrue(current.ok)
        await first.on_stop(False)
        first.callback(SimpleNamespace(key=1, state=9999))
        self.assertTrue(self.provider.cached_snapshot().ok)
        self.assertEqual(self.provider.cached_snapshot().grid_total_w, 500)
        self.assertEqual(self.provider.cached_snapshot().field_ts, current.field_ts)

    async def test_normal_stop_invalidates_cache_and_ignores_late_states(self):
        with patch("evcharge_smart.ESPHOME_RECONNECT_STALE_S", .03):
            task, stop, client = await self.start_session()
            stop.set()
            await asyncio.wait_for(task, timeout=1)
        self.assertFalse(self.provider.cached_snapshot().ok)
        client.publish()
        self.assertFalse(self.provider.cached_snapshot().ok)
        self.assertTrue(client.disconnected)

    async def test_stopped_old_worker_cannot_claim_new_active_session(self):
        _task, _stop, _client = await self.start_session()
        current_session = self.provider._session
        current = self.provider.cached_snapshot()
        old_stop = threading.Event()
        old_stop.set()
        await self.provider._watch("old.invalid", 6053, "old-test-only", old_stop)
        self.assertIs(self.provider._session, current_session)
        self.assertEqual(len(self.clients), 1)
        self.assertTrue(self.provider.cached_snapshot().ok)
        self.assertEqual(self.provider.cached_snapshot().field_ts, current.field_ts)

    async def test_old_session_cleanup_does_not_invalidate_overlapping_replacement(self):
        first_task, first_stop, first = await self.start_session()
        first_stop.set()
        _task, _stop, second = await self.start_session()
        current_session = self.provider._session
        current = self.provider.cached_snapshot()
        await asyncio.wait_for(first_task, timeout=2)
        self.assertTrue(first.disconnected)
        self.assertFalse(second.disconnected)
        self.assertIs(self.provider._session, current_session)
        self.assertTrue(self.provider.cached_snapshot().ok)
        self.assertEqual(self.provider.cached_snapshot().field_ts, current.field_ts)

    async def test_template_updates_cannot_hide_stalled_critical_measurements(self):
        with patch("evcharge_smart.ESPHOME_RECONNECT_STALE_S", .03):
            task, _stop, client = await self.start_session()
            for _ in range(5):
                client.callback(SimpleNamespace(key=5, state=500))
                await asyncio.sleep(.01)
            with self.assertRaisesRegex(TimeoutError, "electrical measurements stopped"):
                await asyncio.wait_for(task, timeout=1)
        self.assertFalse(self.provider.cached_snapshot().ok)

    async def test_identical_physical_values_keep_subscription_fresh(self):
        with patch("evcharge_smart.ESPHOME_RECONNECT_STALE_S", .04):
            task, _stop, client = await self.start_session()
            initial = self.provider.cached_snapshot().ts
            for _ in range(8):
                await asyncio.sleep(.01)
                client.publish()
            self.assertFalse(task.done())
            self.assertTrue(self.provider.cached_snapshot().ok)
            self.assertGreater(self.provider.cached_snapshot().ts, initial)


class ESPHomeWorkerRetryTests(unittest.TestCase):
    def test_worker_retries_closed_session_with_backoff_and_stops_without_retry(self):
        provider = ESPHomeProvider()
        stop = provider._stop
        attempts = []

        async def watch(*_args):
            attempts.append(len(attempts))
            if len(attempts) == 1:
                raise ConnectionError("OTA disconnect")
            stop.set()

        with patch.object(provider, "_watch", side_effect=watch), patch.object(stop, "wait", return_value=False) as wait:
            provider._worker_main("no-network.invalid", 6053, "test-only", stop)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(all(call.args == (5.0,) for call in wait.call_args_list))
        self.assertTrue(stop.is_set())


class GridTrackingTests(unittest.TestCase):
    def setUp(self):
        self.config = ControlConfig(mode="raspi_auto", kitcom_current_command="CC", grid_charge_enabled=True,
            grid_target_w=6000, min_amps=12, max_amps=32, min_change_delta_a=2,
            contract_soft_w=6000, contract_hard_w=6600, import_stop_threshold_w=6600,
            l1_current_soft_a=24, l1_power_soft_w=5400, l1_current_hard_a=28, l1_power_hard_w=6200)
        self.sensor = sensors(source="esphome", ts=1000, grid_total_w=5172, import_total_w=5172,
                              export_total_w=0, l1_current_a=18.7, l1_power_w=4096, l1_voltage_v=220)
        self.box = self.reading()
        self.run = runtime(now=1000, last_current_attempt_ts=950)
        self.run.previous_grid_sample = GridSample.capture(sensors(ts=990), self.reading(990), 6000, False)

    @staticmethod
    def reading(ts=1000, cc=19, cci=16.7, **values):
        return WallboxSnapshot.from_kitcom(
            {"ok": True, "ts": ts, "values": dict(state="E", cc=str(cc), cci=str(cci), **values)}, 220)

    def decide(self):
        return compute_decision(self.config, self.sensor, self.box, self.run)

    def test_from_19_a_uses_real_response_and_holds_below_target_without_reversing(self):
        # Synthetic vehicle response, with constant household load across the three phases.
        with TemporaryDirectory() as tmp, patch("evcharge_smart._now", return_value=1000) as clock:
            smart = SmartController(Path(tmp) / "config.yaml")
            smart.config = self.config
            smart._append_control_log = Mock()
            smart._arm_restart_gate("startup", delay_s=0)
            commands = []

            def send(amps, command, source, reason):
                smart.note_current_wire_attempt()
                self.assertEqual(command, "CC")
                commands.append(amps)
                after = self.reading(clock.return_value, amps, self.box.instant_current_a + 0.9)
                return 200, {"ok": True, "after": after.raw["kitcom"]}

            smart.kitcom_current_sender = send
            smart.wallbox_reader = lambda *_: self.box
            smart.provider_chain = ProviderChain([FixedProvider("esphome", self.sensor)])
            for index in range(12):
                now = clock.return_value = 1000 + 10 * index
                extra = len(commands) * 0.9
                self.sensor.ts = now
                self.sensor.grid_total_w = self.sensor.import_total_w = 5172 + extra * 220
                self.sensor.l1_current_a, self.sensor.l1_power_w = 18.7 + extra, 4096 + extra * 220
                self.box = self.reading(now, 19 + len(commands), 16.7 + extra)
                smart._tick()
                if index == 0:
                    for _ in range(3):
                        smart.status()  # UI reads do not count as additional measurements.
                    self.assertEqual(commands, [])
                if index == 2:
                    self.assertEqual(smart.last_decision.reason, "actuation_in_progress")
            self.assertEqual(commands, [20, 21, 22])
            self.assertEqual(self.sensor.grid_total_w, 5766)
            self.assertEqual(smart.last_decision.details["target_amps_raw"], 20)
            self.assertEqual((smart.last_decision.action, smart.last_decision.target_amps), ("noop", 22))

    def test_every_field_and_kitcom_must_advance_after_the_previous_poll_and_write(self):
        for key in CRITICAL_SENSOR_FIELDS:
            with self.subTest(field=key):
                self.sensor.field_ts = dict.fromkeys(CRITICAL_SENSOR_FIELDS, 1000)
                self.sensor.field_ts[key] = 990
                self.assertEqual(self.decide().action, "noop")
        self.sensor.field_ts = {}
        self.box = self.reading(990)
        self.assertEqual(self.decide().action, "noop")
        self.box = self.reading()
        self.run.last_current_attempt_ts = 995
        self.assertEqual(self.decide().action, "noop")
        self.sensor.ts = 995
        self.assertFalse(self.decide().details["ev_draw_credit_fresh"])
        self.assertEqual(self.decide().action, "noop")

    def test_one_step_requires_distinct_recent_evidence_and_respects_cooldown(self):
        d = self.decide()
        self.assertEqual((d.action, d.target_amps), ("set_current", 20))
        self.assertEqual(d.details["credited_ev_current_a"], 16.7)
        self.assertEqual(d.details["grid_margin_w"], 828)
        self.run.last_restart_age_s = 2
        self.assertEqual(self.decide().reason, "restart_cooldown")
        self.run.last_restart_age_s = 300
        self.run.restart_block_reason = "safety_restart_waiting_headroom"
        self.assertEqual(self.decide().action, "noop")
        self.run.restart_block_reason = None
        self.run.previous_grid_sample = None
        self.assertEqual(self.decide().details["grid_tracking"], "first_sample")

    def test_full_pilot_projection_and_station_caps_still_bound_step(self):
        for key in ("ccs", "ccel", "ccca"):
            with self.subTest(cap=key):
                self.box = self.reading(**{key: "19"})
                self.assertEqual(self.decide().action, "noop")
        self.box = self.reading()
        self.config.max_amps = 19
        self.assertEqual(self.decide().action, "noop")
        self.config.max_amps = 32
        self.sensor.l1_current_a = 20.8  # Adding 20 - 16.7 would exceed 24 A.
        self.assertEqual(self.decide().action, "noop")
        self.sensor.l1_current_a, self.sensor.l1_power_w = 18.7, 4700
        self.assertEqual(self.decide().action, "noop")
        self.sensor.l1_power_w = 4096
        self.config.contract_hard_w = 5898  # 5172 + (20 - 16.7) * 220 exactly.
        self.config.contract_soft_w = 5600
        self.assertEqual(self.decide().action, "noop")

    def test_no_further_step_when_car_does_not_follow_the_pilot(self):
        self.box = self.reading(cc=20, cci=16.75)
        self.run.last_grid_step = self.run.previous_grid_sample
        self.run.previous_grid_sample = GridSample.capture(sensors(ts=990), self.reading(990, 20), 6000, False)
        self.assertEqual(self.decide().details["grid_tracking"], "waiting_for_draw")
        self.assertEqual(self.decide().action, "noop")

        # A household load disappearing must not be mistaken for an EV response.
        self.sensor.grid_total_w = self.sensor.import_total_w = 4800
        self.assertEqual(self.decide().action, "noop")
        self.box = self.reading(cc=20, cci=17.7)
        self.assertTrue(self.decide().details["grid_step_confirmed"])
        self.assertEqual(self.decide().action, "set_current")

    def test_startup_with_active_session_is_not_an_idle_restart(self):
        with TemporaryDirectory() as tmp, patch("evcharge_smart._now", return_value=1000):
            smart = SmartController(Path(tmp) / "config.yaml")
            smart.config, smart.last_sensor, smart.last_wallbox = self.config, self.sensor, self.box
            smart._arm_restart_gate("startup", delay_s=0)
            self.assertFalse(smart.status()["restart_lockout"])
            self.assertIsNotNone(smart.validate_current_admission(12, start_when_idle=True))
            smart.last_wallbox = self.reading(984)
            self.assertTrue(smart.status()["restart_lockout"])
            smart.last_wallbox = self.box
            smart._arm_restart_gate("hard_limit_stop")
            self.assertTrue(smart.status()["restart_lockout"])
            smart._previous_grid_sample = self.run.previous_grid_sample
            smart._publish_sensor(sensors(ts=980))
            self.assertIsNone(smart._previous_grid_sample)

    def test_near_target_hold_then_reduce_one_amp_on_excess(self):
        self.box = self.reading(cc=21, cci=19.9)
        self.sensor.grid_total_w = self.sensor.import_total_w = 5760
        self.assertEqual((self.decide().action, self.decide().target_amps), ("noop", 21))
        self.sensor.grid_total_w = self.sensor.import_total_w = 6040
        d = self.decide()
        self.assertEqual((d.action, d.target_amps), ("set_current", 20))

    def test_initial_large_ramp_is_still_available_with_native_feedback(self):
        self.sensor.grid_total_w = self.sensor.import_total_w = 2500
        self.sensor.l1_current_a, self.sensor.l1_power_w = 12, 2500
        self.box = self.reading(cc=12, cci=11)
        self.run.previous_grid_sample = None
        self.assertEqual((self.decide().action, self.decide().target_amps), ("set_current", 23))

    def test_station_cap_can_turn_a_large_ramp_into_a_single_guarded_step(self):
        self.sensor.grid_total_w = self.sensor.import_total_w = 4350
        self.box = self.reading(ccel=20)
        d = self.decide()
        self.assertEqual((d.action, d.target_amps, d.details["grid_tracking"]), ("set_current", 20, "step"))
        self.box = self.reading(ccel="unknown")
        self.assertEqual(self.decide().action, "noop")

    def test_no_special_step_in_other_policies_or_without_live_cc(self):
        for mode in ("manual", "safe", "off", "ha_primary"):
            with self.subTest(mode=mode):
                self.run.effective_mode = mode
                self.assertNotEqual(self.decide().action, "set_current")
        self.run.effective_mode = "raspi_auto"
        self.config.grid_charge_enabled = False
        self.assertEqual(self.decide().action, "noop")
        self.config.grid_charge_enabled = True
        self.config.kitcom_current_command = "CCS"
        self.assertEqual(self.decide().action, "noop")
        self.config.kitcom_current_command = "CC"
        self.sensor.source = "ha"
        self.assertEqual(self.decide().action, "noop")
        self.sensor.source = "esphome"
        self.box.raw["operational_source"] = "rs485_modbus"
        self.assertEqual(self.decide().action, "noop")
        self.box = self.reading(984)
        self.assertEqual(self.decide().action, "noop")
        self.box = self.reading(cci=None)
        self.assertEqual(self.decide().action, "noop")

    def test_boost_needs_its_own_samples_and_ends_on_soc_or_expiry(self):
        self.config.grid_charge_enabled = False
        self.config.grid_target_w = -100
        self.config.ev_grid_boost_until_soc_pct = 50
        self.sensor.ev_soc_pct = 45
        self.assertEqual(self.decide().action, "noop")
        self.run.previous_grid_sample = GridSample.capture(sensors(ts=990), self.reading(990), 6000, True)
        self.assertEqual(self.decide().target_amps, 20)
        for soc in (50, None):
            self.sensor.ev_soc_pct = soc
            self.assertEqual(self.decide().reason, "ev_renewable_grid_import_stop")

    def test_hard_limits_and_stale_stop_outrank_confirmed_margin(self):
        self.sensor.ts = 984
        self.assertEqual(self.decide().reason, "sensor_stale_stop")
        self.config.sensor_stale_s = 45
        self.assertEqual((self.decide().action, self.decide().reason), ("stop", "sensor_stale_stop"))
        self.sensor.ts = 1000
        self.sensor.l1_current_a = 28
        self.assertEqual(self.decide().safety_state, "hard_limit")
        self.sensor.l1_current_a = 18.7
        self.sensor.grid_total_w = self.sensor.import_total_w = 6600
        self.assertEqual(self.decide().safety_state, "hard_limit")


class AutomaticHeadroomTests(unittest.TestCase):
    def setUp(self):
        self.config = ControlConfig(mode="raspi_auto", max_amps=32, grid_target_w=6000,
            grid_charge_enabled=True, min_change_delta_a=1, import_stop_threshold_w=6600,
            l1_current_soft_a=24, l1_current_hard_a=28,
            l1_power_soft_w=5400, l1_power_hard_w=6200)
        self.sensor = sensors(ts=1000, l1_voltage_v=227, grid_total_w=-129,
            export_total_w=129, l1_current_a=5.936, l1_power_w=1280)
        self.box = wallbox(setpoint_a=8, instant_current_a=7.18, ev_power_w=7.18 * 227,
            raw={"operational_source":"kitcom_usb", "kitcom":{"ts":1000,"values":{"cc":"8"}}})
        self.run = runtime(now=1001, last_current_attempt_ts=990)

    def test_restart_at_eight_ramps_to_admissible_intermediate_not_rejected_32(self):
        d = compute_decision(self.config, self.sensor, self.box, self.run)
        self.assertEqual((d.action, d.target_amps), ("set_current",25))
        self.assertTrue(d.details["ev_draw_credit_fresh"])
        with TemporaryDirectory() as tmp, patch("evcharge_smart._now", return_value=1001):
            controller = SmartController(Path(tmp) / "config.yaml")
            controller.config, controller.last_sensor, controller.last_wallbox = self.config, self.sensor, self.box
            controller._last_current_attempt_ts = 990
            self.assertIsNotNone(controller.validate_current_admission(32))
            self.assertIsNone(controller.validate_current_admission(d.target_amps))

    def test_old_or_prewrite_ev_draw_is_never_credited(self):
        for observed, last_write, sensor_ts in ((980,990,1000),(995,996,1000),(1000,995,994)):
            with self.subTest(observed=observed,last_write=last_write,sensor_ts=sensor_ts):
                self.box.raw['kitcom']['ts'] = observed
                self.run.last_current_attempt_ts = last_write
                self.sensor.ts = sensor_ts
                d = compute_decision(self.config, self.sensor, self.box, self.run)
                self.assertFalse(d.details['ev_draw_credit_fresh'])
                self.assertEqual(d.target_amps,18)

    def test_large_advertised_limit_does_not_supply_missing_draw_credit(self):
        self.box.raw['kitcom']['ts'] = 980
        self.box.raw['kitcom']['values']['cc'] = '32'
        self.box.setpoint_a = 32
        d = compute_decision(self.config, self.sensor, self.box, self.run)
        self.assertEqual(d.action,'noop')
        self.assertEqual(d.details['credited_ev_current_a'],0)

    def test_soft_l1_reduction_uses_measured_excess_and_preserves_hard_guard(self):
        self.box.raw['kitcom']['values']['cc'] = '32'
        self.box.setpoint_a = 32
        self.box.instant_current_a, self.box.ev_power_w = 28.3, 28.3 * 227
        self.sensor.l1_current_a, self.sensor.l1_power_w = 25.2, 5700
        d = compute_decision(self.config, self.sensor, self.box, self.run)
        self.assertEqual((d.action,d.target_amps),('set_current',30))
        self.sensor.l1_current_a = 28
        d = compute_decision(self.config, self.sensor, self.box, self.run)
        self.assertEqual(d.safety_state,'hard_limit')

    def test_vehicle_drawing_less_than_pilot_does_not_oscillate_at_soft_boundary(self):
        self.box.raw['kitcom']['values']['cc'] = '32'
        self.box.setpoint_a = 32
        self.box.instant_current_a, self.box.ev_power_w = 28.3, 28.3 * 227
        self.sensor.l1_current_a, self.sensor.l1_power_w = 24, 5300
        d = compute_decision(self.config, self.sensor, self.box, self.run)
        self.assertEqual((d.action,d.target_amps),('noop',32))
        self.assertLess(d.details['automatic_current_ceiling_a'],32)

    def test_low_headroom_holds_present_charge_instead_of_retrying_max(self):
        self.sensor.l1_current_a, self.sensor.l1_power_w = 23, 5300
        d = compute_decision(self.config, self.sensor, self.box, self.run)
        self.assertEqual((d.action,d.target_amps),('noop',8))

    def test_negative_l1_power_does_not_turn_unsigned_rms_current_into_extra_credit(self):
        self.sensor.l1_current_a, self.sensor.l1_power_w = 10, -2200
        d = compute_decision(self.config, self.sensor, self.box, self.run)
        self.assertEqual(d.target_amps,21)
        self.assertLess(self.sensor.l1_current_a + d.target_amps - 7.18, 28)

    def test_grid_hard_projection_bounds_even_if_configured_economic_target_is_higher(self):
        self.config.grid_target_w=10000
        self.sensor.grid_total_w, self.sensor.import_total_w, self.sensor.export_total_w=6000,6000,0
        d=compute_decision(self.config,self.sensor,self.box,self.run)
        self.assertEqual(d.target_amps,9)
        self.assertLess(6000+(d.target_amps-7.18)*227,6600)

    def test_stale_electrical_measurement_still_stops(self):
        self.sensor.ts=980
        d=compute_decision(self.config,self.sensor,self.box,self.run)
        self.assertEqual((d.action,d.reason),('stop','sensor_stale_stop'))

    def test_soft_reduction_is_not_delayed_by_restart_cooldown(self):
        self.box.raw['kitcom']['values']['cc']='32'
        self.box.setpoint_a=32
        self.sensor.l1_current_a=25.2
        self.run.last_restart_age_s=5
        d=compute_decision(self.config,self.sensor,self.box,self.run)
        self.assertEqual((d.action,d.target_amps),('set_current',30))


class SafetyActuationTests(unittest.TestCase):
    def setUp(self):
        self.clock = [1000.0]
        patcher = patch("evcharge_smart._now", side_effect=lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        self.box = wallbox(raw={"operational_source": "kitcom_usb", "kitcom": {"ts": 1000, "values": {"cc": "12"}}})

    def controller(self, **overrides):
        args = dict(
                    kitcom_current_sender=lambda amps, *args: self.calls.append(("current", amps)) or (200, {"ok": True, "after": {"values": {"cc": str(amps)}}}),
                    kitcom_authorization_sender=lambda authorized, *args: self.calls.append(("authorization", authorized)) or (200, {"ok": True}),
                    wallbox_reader=lambda *args: self.box,
                    provider_chain=ProviderChain([FixedProvider("mock", sensors(ts=1000))]))
        args.update(overrides)
        controller = SmartController(Path(self.tmp.name) / "config.yaml", **args)
        controller.config = ControlConfig(mode="manual", actuation_backend="kitcom_usb", kitcom_current_command="CC",
                                          min_amps=8, max_amps=24, contract_hard_w=6600, l1_power_hard_w=6200,
                                          l1_current_hard_a=28, sensor_stale_s=15)
        controller.last_sensor = sensors(ts=1000)
        controller.last_wallbox = self.box
        controller._append_control_log = Mock()
        return controller

    def test_slow_wallbox_read_cannot_start_or_raise_after_measurement_expiry(self):
        def slow_reader(*args):
            self.clock[0] = 1020
            return self.box
        controller = self.controller(wallbox_reader=slow_reader)
        result = controller.apply_current(16, "manual", "MANUAL")
        self.assertFalse(result["ok"])
        self.assertEqual(self.calls, [])

    def test_tick_uses_clock_after_wallbox_io_and_stops(self):
        def slow_reader(*args):
            self.clock[0] = 1020
            return self.box
        controller = self.controller(wallbox_reader=slow_reader)
        controller._tick()
        self.assertEqual(controller.last_decision.reason, "sensor_stale_stop")
        self.assertEqual(self.calls, [("authorization", False)])

    def test_dropout_stop_does_not_wait_for_wallbox_poll(self):
        reader = Mock(side_effect=AssertionError("status must not precede stop"))
        controller = self.controller(wallbox_reader=reader)
        self.clock[0] = 1020
        controller._tick()
        reader.assert_not_called()
        self.assertEqual(self.calls, [("authorization", False)])

    def test_unexpected_provider_failure_revokes_charging_permission(self):
        provider = Mock()
        provider.read_snapshot.side_effect = RuntimeError("unexpected provider failure")
        reader = Mock(side_effect=AssertionError("status must not precede stop"))
        controller = self.controller(provider_chain=provider, wallbox_reader=reader)
        controller._tick()
        reader.assert_not_called()
        self.assertIn("unexpected provider failure", controller.last_sensor.error)
        self.assertEqual(controller.last_decision.reason, "sensor_stale_stop")
        self.assertEqual(self.calls, [("authorization", False)])

    def test_slow_current_response_cannot_authorize_charge(self):
        self.box.charging = False
        self.box.status = "KitComState:B"
        def slow_current(*args):
            self.clock[0] = 1020
            return 200, {"ok": True}
        controller = self.controller(kitcom_current_sender=slow_current)
        result = controller.apply_current(12, "manual", "MANUAL")
        self.assertFalse(result["ok"])
        self.assertEqual(self.calls, [])

    def test_stop_between_cc_and_authorization_cancels_start(self):
        self.box.charging = False
        self.box.status = "KitComState:B"
        controller = self.controller()
        def current_then_stop(*args):
            controller.stop_charging("SAFETY", "concurrent_stop")
            return 200, {"ok": True}
        controller.kitcom_current_sender = current_then_stop
        result = controller.apply_current(12, "manual", "MANUAL")
        self.assertFalse(result["ok"])
        self.assertIn("cancelled", result["error"])
        self.assertEqual(self.calls, [("authorization", False)])

    def test_concurrent_stop_does_not_wait_for_current_diagnostics(self):
        self.box.charging = False
        self.box.status = "KitComState:B"
        controller = self.controller()
        entered, release, stop_done = threading.Event(), threading.Event(), threading.Event()
        results = []
        def pending_current(*args):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test did not release current diagnostics")
            return 200, {"ok": True}
        def stop():
            controller.stop_charging("SAFETY", "concurrent_stop")
            stop_done.set()
        controller.kitcom_current_sender = pending_current
        current_thread = threading.Thread(target=lambda: results.append(controller.apply_current(12, "manual", "MANUAL")))
        stop_thread = threading.Thread(target=stop)
        current_thread.start()
        try:
            self.assertTrue(entered.wait(1))
            stop_thread.start()
            self.assertTrue(stop_done.wait(1), "stop blocked behind current diagnostics")
        finally:
            release.set()
            current_thread.join(2)
            if stop_thread.ident is not None:
                stop_thread.join(2)
        self.assertFalse(current_thread.is_alive())
        self.assertFalse(results[0]["ok"])
        self.assertEqual(self.calls, [("authorization", False)])

    def test_wire_callback_sees_stop_epoch_and_thread_context_is_restored(self):
        controller = self.controller()
        with controller.current_actuation(16, wallbox=self.box):
            controller.stop_charging("SAFETY", "concurrent_stop")
            error = controller.validate_current_admission(16)
            self.assertEqual(error["safety_state"], "stop_requested")
        # Stop revoked the cached observation. It must also have released
        # the previous write context, leaving the restart gate in control.
        self.assertIsNone(getattr(controller._actuation_context, "epoch", None))
        self.assertEqual(controller.validate_current_admission(16)["safety_state"], "recovery")

    def test_cap_admission_deferred_to_wire_still_enforces_freshness_and_stop_epoch(self):
        controller = self.controller()
        controller.last_sensor = sensors(ts=980)
        with controller.current_actuation(32, admission_at_wire_only=True):
            self.assertEqual(controller.validate_current_admission(16)["safety_state"], "sensor_stale")
            controller.stop_charging("SAFETY", "concurrent_stop")
            self.assertEqual(controller.validate_current_admission(8)["safety_state"], "stop_requested")
        with self.assertRaisesRegex(RuntimeError, "cancelled by stop"):
            with controller.current_actuation(32, admission_at_wire_only=True, expected_epoch=0):
                self.fail("obsolete epoch must not enter a deferred cap mutation")

    def test_stale_reduction_and_stop_remain_available(self):
        controller = self.controller()
        self.clock[0] = 1020
        # Only the grid sample expired. A fresh station limit still proves
        # this is a reduction, even with no usable SDM reading.
        self.box.raw["kitcom"]["ts"] = self.clock[0]
        self.assertTrue(controller.apply_current_without_start(8, "safety", "SAFETY")["ok"])
        self.assertTrue(controller.stop_charging("SAFETY", "safety")["ok"])
        self.assertEqual(self.calls, [("current", 8), ("authorization", False)])

    def test_manual_start_respects_projected_total_and_each_l1_limit(self):
        controller = self.controller()
        for changes in (dict(grid_total_w=2000), dict(l1_power_w=1000), dict(l1_current_a=5)):
            with self.subTest(changes=changes):
                controller.last_sensor = sensors(ts=1000, **changes)
                error = controller.validate_current_admission(24, start_when_idle=True)
                self.assertEqual(error["safety_state"], "projected_hard_limit")
        controller.last_sensor = sensors(ts=1000, grid_total_w=6600)
        self.assertEqual(controller.validate_current_admission(16)["safety_state"], "hard_limit")
        self.assertIsNone(controller.validate_current_admission(8))

    def test_pv_exports_on_other_phases_offset_projected_total_import(self):
        controller = self.controller()
        controller.config.max_amps = 32
        controller.config.l1_current_hard_a = 40
        controller.config.l1_power_hard_w = 12000
        controller.last_sensor = sensors(ts=1000, l1_power_w=3000, l2_power_w=-2000, l3_power_w=-2000,
                                         pv_battery_soc_pct=72, pv_inverter_connected=True,
                                         grid_total_w=-1000, import_total_w=0, export_total_w=1000)
        self.assertIsNone(controller.validate_current_admission(16, start_when_idle=True))  # -1000 + 3680 = 2680 W
        self.assertIsNone(controller.validate_current_admission(32, start_when_idle=True))  # -1000 + 7360 = 6360 W
        controller.last_sensor.grid_total_w = -760
        self.assertEqual(controller.validate_current_admission(32, start_when_idle=True)["safety_state"], "projected_hard_limit")  # 6600 W

    def test_net_three_phase_import_controls_contract_boundary(self):
        controller = self.controller()
        controller.config.l1_current_hard_a = 40
        controller.config.l1_power_hard_w = 10000
        controller.last_sensor = sensors(ts=1000, l1_power_w=6000, l2_power_w=-1000, l3_power_w=-1000,
                                         grid_total_w=4000, import_total_w=4000, export_total_w=0)
        self.assertIsNone(controller.validate_current_admission(10, start_when_idle=True))  # 4000 + 2300 = 6300 W
        controller.last_sensor.grid_total_w = 4300
        self.assertEqual(controller.validate_current_admission(10, start_when_idle=True)["safety_state"], "projected_hard_limit")

    def test_signed_l1_projection_preserves_independent_l1_protection(self):
        controller = self.controller()
        controller.config.max_amps = 32
        controller.config.l1_current_hard_a = 40
        controller.config.l1_power_hard_w = 6500
        controller.last_sensor = sensors(ts=1000, l1_power_w=-1000, l2_power_w=0, l3_power_w=0,
                                         grid_total_w=-1000, import_total_w=0, export_total_w=1000)
        self.assertIsNone(controller.validate_current_admission(32, start_when_idle=True))  # L1 and total become 6360 W
        controller.last_sensor.l1_current_a = 40
        self.assertEqual(controller.validate_current_admission(16, start_when_idle=True)["safety_state"], "hard_limit")
        controller.last_sensor.l1_current_a = 3
        controller.last_sensor.l1_power_w = 3000
        self.assertEqual(controller.validate_current_admission(16, start_when_idle=True)["safety_state"], "projected_hard_limit")  # L1 reaches 6680 W

    def test_only_recent_actual_ev_draw_is_credited_for_increase(self):
        controller = self.controller()
        controller.last_sensor = sensors(ts=1000, grid_total_w=4000, l1_power_w=3500, l1_current_a=16)
        self.assertIsNone(controller.validate_current_admission(16))
        self.box.raw["kitcom"]["ts"] = 980
        self.assertEqual(controller.validate_current_admission(16)["safety_state"], "projected_hard_limit")

    def test_pre_start_grid_cannot_credit_new_ev_draw_even_with_long_stale_window(self):
        controller = self.controller()
        controller.config.sensor_stale_s = 45
        self.clock[0] = 1020
        self.box.instant_current_a = 16
        self.box.ev_power_w = 3680
        self.box.raw["kitcom"] = {"ts": 1020, "values": {"cc": "16"}}
        controller.last_command = {"ok": True, "backend": "kitcom_usb", "response": {"after": {"values": {"cc": "16"}}}}
        controller.last_command_ts = 1010
        self.clock[0] = 1010
        controller.note_current_wire_attempt()
        self.clock[0] = 1020
        controller.last_sensor = sensors(ts=1000, grid_total_w=2000, l1_power_w=500, l1_current_a=3)
        self.assertEqual(controller.validate_current_admission(24)["safety_state"], "sensor_stale")
        controller.last_sensor.ts = 1010  # Still predates completion; within the independent safety ceiling.
        self.assertEqual(controller.validate_current_admission(24)["safety_state"], "projected_hard_limit")
        controller.last_sensor = sensors(ts=1020, grid_total_w=5600, l1_power_w=5000, l1_current_a=22)
        self.assertIsNone(controller.validate_current_admission(20))
        controller.last_sensor.grid_total_w = 5680
        self.assertEqual(controller.validate_current_admission(20)["safety_state"], "projected_hard_limit")

    def test_raw_current_attempt_invalidates_pre_write_ev_credit(self):
        controller = self.controller()
        controller.last_command = {"ok": True, "backend": "kitcom_usb", "response": {"after": {"values": {"cc": "12"}}}}
        controller.last_command_ts = 990
        controller.last_sensor = sensors(ts=1000, grid_total_w=4000, l1_power_w=3500, l1_current_a=16)
        self.assertIsNone(controller.validate_current_admission(16))
        with controller.current_actuation(8):
            controller.note_current_wire_attempt()
        self.assertEqual(controller.validate_current_admission(16)["safety_state"], "projected_hard_limit")

    def test_denied_request_does_not_poison_actual_ev_credit_or_advance_wire_barrier(self):
        self.box.setpoint_a = 8
        self.box.instant_current_a = 7.1
        self.box.ev_power_w = 1633
        self.box.raw["kitcom"]["values"]["cc"] = "8"
        controller = self.controller()
        controller.last_sensor = sensors(ts=1000, grid_total_w=2440, l1_power_w=2400, l1_current_a=10.5)
        for _ in range(2):
            result = controller.apply_current(24, "auto_ramp", "RASPI_AUTO")
            self.assertFalse(result["ok"])
            self.assertIsNone(controller._last_current_attempt_ts)
            self.assertEqual(self.calls, [])
        self.assertFalse(controller.last_command["ok"])
        def admitted_write(amps, *args):
            controller.note_current_wire_attempt()
            self.calls.append(("current", amps))
            return 200, {"ok": True, "after": {"values": {"cc": str(amps)}}}
        controller.kitcom_current_sender = admitted_write
        result = controller.apply_current(22, "auto_ramp", "RASPI_AUTO")
        self.assertTrue(result["ok"])
        self.assertEqual(self.calls, [("current", 22)])
        self.assertEqual(controller._last_current_attempt_ts, 1000)

    def test_ev_credit_requires_measurements_after_real_wire_completion(self):
        controller = self.controller()
        controller.last_sensor = sensors(ts=1000, grid_total_w=4000, l1_power_w=3500, l1_current_a=16)
        with controller.current_actuation(8):
            self.clock[0] = 1001
            controller.note_current_wire_attempt()
            controller.last_sensor.ts = 1002
            self.box.raw["kitcom"]["ts"] = 1002
            self.clock[0] = 1003
        self.assertEqual(controller._last_current_attempt_ts, 1003)
        controller.last_command = {"ok": False, "backend": "kitcom_usb", "target_amps": 24}
        controller.last_command_ts = 1003
        self.assertEqual(controller.validate_current_admission(16)["safety_state"], "projected_hard_limit")
        self.clock[0] = 1004
        controller.last_sensor.ts = 1004
        # A fresh SDM report alone must not grant credit for the previous
        # draw. The attempted write invalidated the previous observation.
        self.assertFalse(controller.last_wallbox.connected)
        self.assertEqual(controller.validate_current_admission(16)["safety_state"], "projected_hard_limit")
        self.box.raw["kitcom"]["ts"] = 1004
        controller.last_wallbox = controller._wallbox_snapshot(controller.config, 230)
        self.assertIsNone(controller.validate_current_admission(16))

    def test_fresh_actual_cc_overrides_failed_or_future_command_target(self):
        controller = self.controller()
        self.box.raw["kitcom"]["values"]["cc"] = "8"
        controller.last_sensor = sensors(ts=980)
        for ok in (True, False):
            controller.last_command = {"ok": ok, "backend": "kitcom_usb", "target_amps": 32,
                                       "response": {"after": {"values": {"cc": "32"}}}}
            controller.last_command_ts = 1100
            self.assertEqual(controller.validate_current_admission(16, wallbox=self.box)["safety_state"], "sensor_stale")

    def _missing_cc_readback(self, *, command="CC", **changes):
        self.clock[0] = 1000
        self.box = WallboxSnapshot.from_kitcom(
            {"ts": 999, "ok": True, "values": {"state": "E", "cc": "22", "cci": "21.6"}}, 230)
        planned = f"{command}:20"
        response = dict(
            ok=False, operation="kitcom_current_set", readback_pending=True, actuation_generation=7,
            planned_command=planned, writes=[{"command": planned, "ok": True, "raw": [planned]}],
            before={"values": {"state": "E", "cc": "22"}}, after={"values": {"state": "E"}},
            last_error="current readback not confirmed: expected CC:20",
        )
        response.update(changes)
        controller = self.controller()
        controller.config.kitcom_current_command = command

        def send(amps, *args):
            controller.note_current_wire_attempt()
            self.calls.append(("current", amps))
            self.clock[0] = 1002
            return 400, response

        controller.kitcom_current_sender = send
        result = controller.apply_current(20, "grid_balance_adjust", "RASPI_AUTO")
        self.assertFalse(result["ok"])
        self.assertFalse(controller.last_wallbox.connected)
        self.clock[0] = 1008
        self.box = WallboxSnapshot.from_kitcom({
            "ok": True, "read_ok": True, "ts": 1005, "actuation_generation": 7,
            "values": {"cc": "20", "state": "E", "cci": "19.61"},
            "queries": {"CC?": {"raw": ["CC:20", "CCI:19.61"]}, "State?": {"raw": ["State:E"]}},
        }, 230)
        return controller, result

    def test_late_cc_confirmation_preserves_original_failure_and_never_acts_as_cached_command(self):
        controller, original = self._missing_cc_readback()
        controller._tick()
        current = controller.status()["last_command"]
        self.assertTrue(current["ok"])
        self.assertFalse(original["ok"])
        self.assertEqual(current["response"], original["response"])
        self.assertEqual(current["late_readback"]["initial_error"], original["error"])
        self.assertEqual(current["late_readback"]["initial_http_status"], 400)
        self.assertEqual(current["late_readback"]["sample_ts"], 1005)
        self.assertEqual(current["ts"], original["ts"])
        self.assertEqual(controller.last_command_ts, 1002)
        self.assertEqual(controller._last_current_attempt_ts, 1002)
        self.assertIsNone(_kitcom_current_from_last_command(current))
        self.assertEqual(controller.last_wallbox.setpoint_a, 20)
        self.assertEqual(controller.last_wallbox.raw["kitcom"]["ts"], 1005)
        controller._tick()
        self.assertEqual(self.calls, [("current", 20)])
        events = [call.args[0]["event"] for call in controller._append_control_log.call_args_list]
        self.assertEqual(events, ["apply_current_via_kitcom", "kitcom_current_confirmed_late"])

    def test_late_cc_confirmation_requires_missing_readback_after_exact_active_ack(self):
        for changes in ({"readback_pending": False}, {"command": "CCS"}, {"actuation_generation": None},
                        {"writes": [{"ok": False, "command": "CC:20"}]},
                        {"after": {"values": {"state": "Z"}}},
                        {"planned_command": "CC:22"}, {"operation": "kitcom_current_prepare_start"}):
            with self.subTest(changes=changes):
                controller, result = self._missing_cc_readback(**changes)
                controller._tick()
                self.assertEqual(controller.last_command, result)

    def test_late_cc_confirmation_requires_first_fresh_unambiguous_poll_in_same_generation(self):
        for changes in ({"ts": 1002}, {"ts": 1009}, {"ok": False}, {"read_ok": False},
                        {"actuation_generation": 8}, {"actuation_generation": None},
                        {"values": {"state": "E", "cc": "20", "error": "32"}},
                        {"values": {"state": "B", "cc": "20"}},
                        {"values": {"state": "E", "cc": "22"}},
                        {"queries": {"CCS?": {"raw": ["CC:20"]}}},
                        {"queries": {"CC?": {"raw": ["CC:20"]}, "CCS?": {"raw": ["CC:22", "CCS:32"]}}},
                        {"queries": {"CC?": {"raw": ["CC:20", "CC:22"]}}},
                        {"queries": {"CC?": {"raw": ["CC:20", "NACK"]}}}):
            with self.subTest(changes=changes):
                controller, original = self._missing_cc_readback()
                box = self.box
                self.box = WallboxSnapshot.from_kitcom({**box.raw["kitcom"], **changes}, 230)
                controller._tick()
                self.box = box
                controller._tick()  # a later coincidence must not override a conflicting observation
                self.assertEqual(controller.last_command, original)

    def test_late_cc_confirmation_expires_on_delay_stop_mode_change_invalidation_or_new_attempt(self):
        for case in ("expiry", "stop", "mode", "invalidate", "wire"):
            with self.subTest(case=case):
                controller, original = self._missing_cc_readback()
                if case == "expiry":
                    self.clock[0] = 1018
                    self.box.raw["kitcom"]["ts"] = 1017
                    controller.provider_chain = ProviderChain([FixedProvider("mock", sensors(ts=1018))])
                elif case == "stop":
                    original = controller.stop_charging("MANUAL", "stop")
                elif case == "mode":
                    controller.set_mode("manual")
                elif case == "invalidate":
                    controller.invalidate_wallbox()
                else:
                    controller.note_current_wire_attempt()
                controller._tick()
                self.assertEqual(controller.last_command, original)

    def test_late_cc_confirmation_never_precedes_a_safety_stop_after_slow_poll(self):
        controller, _ = self._missing_cc_readback()
        self.box.raw["kitcom"]["ts"] = 1013
        def delayed(*_):
            self.clock[0] = 1016
            return self.box
        controller.wallbox_reader = delayed
        controller._tick()
        self.assertEqual(self.calls, [("current", 20), ("authorization", False)])
        self.assertEqual(controller.last_decision.reason, "sensor_stale_stop")
        events = [call.args[0]["event"] for call in controller._append_control_log.call_args_list]
        self.assertEqual(events, ["apply_current_via_kitcom", "stop"])

    def test_previous_cc_cannot_outlive_its_freshness_or_a_subsequent_attempt(self):
        controller = self.controller()
        controller.last_command = {"ok": True, "backend": "kitcom_usb",
                                   "response": {"after": {"values": {"cc": "24"}}}}
        controller.last_command_ts = 1000
        self.box.raw["kitcom"]["ts"] = 999
        def read():
            return controller._control_setpoint_locked(controller.config, self.box, self.clock[0])[0]

        self.assertEqual(read(), 24)
        self.clock[0] = 1001
        controller.note_current_wire_attempt()
        self.box = WallboxSnapshot()
        self.assertIsNone(read())  # newer write attempt supersedes the last command
        controller.last_command_ts = 1002
        self.clock[0] = 1018
        self.assertIsNone(read())  # even the newer acknowledged command has expired

    def test_failed_attempt_or_station_cap_cannot_raise_hard_reduction_base(self):
        controller = self.controller()
        self.box.raw["kitcom"]["values"]["cc"] = "8"
        self.box.setpoint_a = 8
        for response, ok in (({}, False), ({"after": {"values": {"ccs": "32"}}}, True)):
            controller.last_command = {"ok": ok, "backend": "kitcom_usb", "kitcom_command": "CC",
                                       "target_amps": 24, "response": response}
            controller.last_command_ts = 1000
            current, _ = controller._control_setpoint_locked(controller.config, self.box, 1000)
            self.assertEqual(current, 8)
            decision = compute_decision(controller.config, sensors(ts=1000, grid_total_w=7000, import_total_w=7000),
                                        self.box, runtime(now=1000, control_setpoint_a=current))
            self.assertEqual(decision.action, "stop")

    def test_start_retains_post_cauok_cc_instead_of_idle_prepare_cc(self):
        command = {"ok": True, "backend": "kitcom_usb", "kitcom_command": "CC", "target_amps": 16,
                   "started_via": "kitcom_cauok", "response": {"after": {"values": {"cc": "32"}}},
                   "steps": [{"kind": "kitcom_authorization", "authorized": True,
                              "response": {"ok": True, "after": {"values": {"cc": "16", "state": "C"}},
                                           "writes": [{"command": "CAUOK", "values": {"c_a_u": "1", "cc": "16"}}]}}]}
        self.assertEqual(_kitcom_current_from_last_command(command), 16)
        authorization = command["steps"][0]["response"]
        authorization["after"] = {"values": {"state": "E", "cci": "15.2", "c": "16"}}
        self.assertEqual(_kitcom_current_from_last_command(command), 16)
        authorization["writes"][0]["values"]["c_a_u"] = "0"
        self.assertIsNone(_kitcom_current_from_last_command(command))
        command["ok"] = False
        command["response"]["after"]["values"]["cc"] = "8"
        self.assertIsNone(_kitcom_current_from_last_command(command))


class EnergyDailyTests(unittest.TestCase):
    def test_transforms_statistics_into_sorted_days(self):
        from evcharge_smart import ENERGY_DAILY_STATISTICS, energy_daily_from_statistics

        result = {
            "sensor.inverter_today_production": [
                {"start": 1783375200000, "change": 53.8},
                {"start": 1783461600000, "change": 30.4},
            ],
            "sensor.grid_export_energy": [
                {"start": 1783375200000, "change": 18.44},
            ],
        }
        series = energy_daily_from_statistics(result, ENERGY_DAILY_STATISTICS)
        self.assertEqual(len(series), 2)
        self.assertLess(series[0]["date"], series[1]["date"])
        self.assertAlmostEqual(series[0]["pv_kwh"], 53.8)
        self.assertAlmostEqual(series[0]["export_kwh"], 18.44)
        self.assertNotIn("export_kwh", series[1])

    def test_ignores_bad_rows_and_accepts_iso_start(self):
        from evcharge_smart import energy_daily_from_statistics

        result = {
            "stat.a": [
                {"start": "2026-07-07T00:00:00+02:00", "change": 5.0},
                {"start": None, "change": 1.0},
                {"start": 1783375200000, "change": None},
                "not-a-dict",
            ]
        }
        series = energy_daily_from_statistics(result, {"pv_kwh": "stat.a"})
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["date"], "2026-07-07")
        self.assertAlmostEqual(series[0]["pv_kwh"], 5.0)


class AutoRestoreOnUnplugTests(unittest.TestCase):
    def _native_wallbox(self, plug, **changes):
        values = dict(ev_connected=plug, charging=False, instant_current_a=0.0,
                      ev_power_w=0.0, status="KitComState:B" if plug else "KitComState:A",
                      raw={"kitcom": {"ok": True, "ts": time.time()}})
        values.update(changes)
        return wallbox(**values)

    def _controller(self, tmp, mode="manual", enabled=True):
        controller = SmartController(
            Path(tmp) / "config.yaml",


            provider_chain=ProviderChain([FixedProvider("esphome", sensors(source="esphome"))]),
        )
        controller.config = ControlConfig(
            mode=mode,
            auto_restore_mode_on_unplug=enabled,
            command_log_file=str(Path(tmp) / "commands.jsonl"),
        )
        return controller

    def test_restores_raspi_auto_when_unplugged_in_manual(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp, mode="manual")
            config = controller.config.normalized()
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(True))
            self.assertEqual(controller.config.mode, "manual")
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(False))
            self.assertEqual(controller.config.mode, "raspi_auto")
            self.assertLessEqual(controller.manual_override_until, time.time())

    def test_disconnect_revokes_session_even_if_auto_restore_needs_retry(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp, mode="manual")
            session = controller.set_mode("manual")["manual_session"]
            controller._maybe_restore_mode_on_unplug(controller.config, self._native_wallbox(True))
            disconnected = self._native_wallbox(False)
            with patch("evcharge_smart.save_config", side_effect=OSError):
                with self.assertRaises(OSError):
                    controller._maybe_restore_mode_on_unplug(controller.config, disconnected)
            self.assertIsNone(controller.manual_epoch(session))
            self.assertTrue(controller._maybe_restore_mode_on_unplug(controller.config, disconnected))
            self.assertEqual(controller.config.mode, "raspi_auto")

    def test_off_stays_off_when_unplugged(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp, mode="off")
            config = controller.config.normalized()
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(True))
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(False))
            self.assertEqual(controller.config.mode, "off")

    def test_keeps_auto_modes_untouched_on_unplug(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp, mode="ha_primary")
            config = controller.config.normalized()
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(True))
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(False))
            self.assertEqual(controller.config.mode, "ha_primary")

    def test_requires_observed_plug_before_restore(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp, mode="manual")
            config = controller.config.normalized()
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(None))
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(False))
            self.assertEqual(controller.config.mode, "manual")

    def test_plug_none_after_true_does_not_restore(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp, mode="manual")
            config = controller.config.normalized()
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(True))
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(None))
            self.assertEqual(controller.config.mode, "manual")

    def test_flag_disables_restore(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp, mode="manual", enabled=False)
            config = controller.config.normalized()
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(True))
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(False))
            self.assertEqual(controller.config.mode, "manual")

    def test_tick_restores_from_native_disconnect_despite_stale_kia_plugged(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp)
            controller.provider_chain = ProviderChain([
                FixedProvider("esphome", sensors(source="esphome", ev_plugged=True))])
            observations = iter([self._native_wallbox(True), self._native_wallbox(False)])
            controller.wallbox_reader = lambda _config, _voltage: next(observations)
            controller._tick()
            self.assertEqual(controller.config.mode, "manual")
            controller._tick()
            self.assertEqual(controller.config.mode, "raspi_auto")
            self.assertEqual(controller.last_decision.reason, "ev_not_connected",
                             "same tick must use the mode restored from the physical unplug")

    def test_kia_disconnect_cannot_release_still_connected_native_manual_session(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp)
            provider = FixedProvider("esphome", sensors(source="esphome", ev_plugged=True))
            controller.provider_chain = ProviderChain([provider])
            controller.wallbox_reader = lambda _config, _voltage: self._native_wallbox(True)
            controller._tick()
            provider.snapshot.ev_plugged = False
            controller._tick()
            self.assertEqual(controller.config.mode, "manual")
            self.assertEqual(controller.last_decision.reason, "manual_override_active")

    def test_unavailable_or_stale_native_disconnect_cannot_restore_mode(self):
        invalid = [
            self._native_wallbox(False, connected=False),
            self._native_wallbox(None),
            self._native_wallbox(False, raw={}),
            self._native_wallbox(False, raw={"kitcom": {"ok": False, "ts": time.time()}}),
            self._native_wallbox(False, raw={"kitcom": {"ok": True, "ts": time.time() - 60}}),
            self._native_wallbox(False, raw={"kitcom": {"ok": True, "ts": time.time() + 60}}),
        ]
        for box in invalid:
            with self.subTest(box=box), TemporaryDirectory() as tmp:
                controller = self._controller(tmp)
                config = controller.config.normalized()
                controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(True))
                self.assertFalse(controller._maybe_restore_mode_on_unplug(config, box))
                self.assertEqual(controller.config.mode, "manual")
                self.assertTrue(controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(False)))

    def test_native_disconnect_never_clears_explicit_pause(self):
        with TemporaryDirectory() as tmp:
            controller = self._controller(tmp, mode="safe")
            config = controller.config.normalized()
            controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(True))
            self.assertFalse(controller._maybe_restore_mode_on_unplug(config, self._native_wallbox(False)))
            self.assertEqual(controller.config.mode, "safe")


class SupervisorRegressionTests(unittest.TestCase):
    def test_saturated_or_blocked_log_cannot_delay_stale_stop_or_retry(self):
        entered, release = threading.Event(), threading.Event()
        def blocked_write(*args):
            entered.set()
            release.wait(5)
        sender = Mock(side_effect=[(409, {"ok": False}), (200, {"ok": True})])
        controller = self.make_controller(kitcom_authorization_sender=sender)
        del controller._append_control_log  # exercise real queue instead of the fixture recorder
        controller._write_log_record = blocked_write
        worker = threading.Thread(target=controller._run_log_writer, daemon=True)
        worker.start()
        try:
            controller._append_control_log({"event": "busy"})
            self.assertTrue(entered.wait(1))
            for i in range(controller._log_queue.maxsize + 1):
                controller._append_control_log({"event": "busy", "n": i})
            self.advance(15.1)
            controller._supervise_once()
            self.assertFalse(controller._supervisor_stop_ok)
            self.advance(2.1)
            controller._supervise_once()
            self.assertTrue(controller._supervisor_stop_ok)
            self.assertEqual([call.args[0] for call in sender.call_args_list], [False, False])
            self.assertGreater(controller.status()["log_dropped"], 0)
            self.assertFalse(release.is_set())
        finally:
            release.set()
            controller._log_shutdown.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())

    def test_safety_stop_precedes_all_audit_callbacks(self):
        controller = self.make_controller()
        controller._append_control_log = lambda item: self.calls.append(item["event"])
        self.advance(16)
        controller._supervise_once()
        self.assertEqual(self.calls[0], ("authorization", False))
        self.assertIn("safety_trigger", self.calls)

    def test_missing_acknowledgement_is_never_an_accepted_stop(self):
        sender = Mock(side_effect=[(200, {}), (200, {"ok": True})])
        controller = self.make_controller(kitcom_authorization_sender=sender)
        self.assertFalse(controller.stop_charging("SAFETY", "test")["ok"])
        self.assertEqual(controller.stop_charging("SAFETY", "retry")["stopped_via"], "kitcom_caunok")

    def test_authorized_without_measured_draw_does_not_trigger_another_start(self):
        controller = self.make_controller()
        for state in ("C", "E"):
            for measured in (0.0, None):
                self.box.status = "KitComState:" + state
                self.box.instant_current_a = measured
                self.box.ev_power_w = measured
                result = controller.status()
                self.assertEqual(result["decision"]["action"], "noop")
                self.assertEqual(result["wallbox"]["instant_current_a"], measured)
                self.assertIn(result["target_reason"], ("wallbox_current_unknown", "wallbox_waiting_for_draw"))
                self.assertFalse(result["decision"]["may_increase"])
        controller.config.mode = "safe"
        self.assertEqual(controller.status()["decision"]["action"], "stop")
        self.advance(16)
        controller._supervise_once()
        self.assertEqual(self.calls, [("authorization", False)])

    def test_ha_primary_keeps_ownership_and_stops_revoke_it(self):
        controller = self.make_controller()
        controller.set_mode("ha_primary")
        payload = {"source": "HA", "amps": 12}
        self.assertEqual(controller.handle_post("/api/control/target-current", payload)[0], 200)
        controller.handle_post("/api/control/stop", {"source": "WEB_UI"})
        self.assertEqual(controller.handle_post("/api/control/target-current", payload)[0], 409)
        self.assertEqual(self.calls[-1], ("authorization", False))

    def test_trigger_log_preserves_original_stale_sample_before_stop_refreshes_it(self):
        controller=self.make_controller()
        controller.last_sensor=self.fresh(ts=980,grid_total_w=1234,error='old meter report')
        def recover_during_stop(*args):
            controller.last_sensor=self.fresh(grid_total_w=22)
            return {'ok':True}
        controller.stop_charging=Mock(side_effect=recover_during_stop)
        controller._supervise_once()
        event=next(call.args[0] for call in controller._append_control_log.call_args_list
                   if call.args[0].get('event')=='safety_trigger')
        self.assertEqual(event['reason'],'sensor_stale_stop')
        self.assertEqual(event['trigger_sensor']['grid_total_w'],1234)
        self.assertEqual(event['trigger_sensor']['error'],'old meter report')
        self.assertEqual(event['trigger_sensor']['field_age_s']['grid_total_w'],20)
        self.assertIn('grid_total_w',event['trigger_sensor']['invalid_fields'])
        self.assertEqual(controller.last_sensor.grid_total_w,22)

    def test_status_reports_worker_liveness_and_real_supervisor_progress(self):
        controller = self.make_controller()
        self.assertEqual(controller.status()["workers"], {"control": False, "sensors": False, "safety": False})
        self.assertIsNone(controller.status()["supervisor_check_age_s"])
        controller._thread = Mock(is_alive=Mock(return_value=True))
        controller._sensor_thread = Mock(is_alive=Mock(return_value=True))
        controller._safety_thread = Mock(is_alive=Mock(return_value=True))
        controller._supervise_once()
        self.advance(2)
        status = controller.status()
        self.assertTrue(all(status["workers"].values()))
        self.assertEqual(status["supervisor_check_age_s"], 2)
        self.assertEqual(status["sensor_acquisition_age_s"], 2)
        self.assertEqual(controller.status()["supervisor_check_age_s"], 2)

    def setUp(self):
        self.epoch = [1000.0]
        self.monotonic = [500.0]
        now_patch = patch("evcharge_smart._now", side_effect=lambda: self.epoch[0])
        mono_patch = patch("evcharge_smart.time.monotonic", side_effect=lambda: self.monotonic[0])
        now_patch.start()
        mono_patch.start()
        self.addCleanup(now_patch.stop)
        self.addCleanup(mono_patch.stop)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        self.box = wallbox(
            connected=True,
            status="KitComState:B",
            charging=False,
            instant_current_a=0.0,
            ev_power_w=0.0,
            setpoint_a=12,
            raw={"operational_source": "kitcom_usb", "kitcom": {"ts": 1000, "values": {"cc": "12"}}},
        )

    def make_controller(self, **overrides):
        def send_current(amps, *args):
            self.calls.append(("current", amps))
            return 200, {"ok": True, "after": {"values": {"cc": str(amps)}}}

        def authorize(authorized, *args):
            self.calls.append(("authorization", authorized))
            return 200, {"ok": True}

        provider = Mock()
        provider.read_snapshot.side_effect = lambda config: self.fresh()
        arguments = dict(


            kitcom_current_sender=send_current,
            kitcom_authorization_sender=authorize,
            wallbox_reader=lambda *args: self.box,
            provider_chain=provider,
        )
        arguments.update(overrides)
        controller = SmartController(Path(self.tmp.name) / "config.yaml", **arguments)
        controller.config = ControlConfig(
            mode="raspi_auto", actuation_backend="kitcom_usb", kitcom_current_command="CC",
            min_amps=12, max_amps=24, contract_soft_w=6000, contract_hard_w=6600,
            l1_power_soft_w=5400, l1_power_hard_w=6200,
            l1_current_soft_a=26, l1_current_hard_a=28,
            min_seconds_between_restarts=180, start_export_stable_s=30,
            sensor_stale_s=45, ev_low_soc_force_start_pct=62.3,
        )
        controller.last_wallbox = self.box
        controller._append_control_log = Mock()
        controller._publish_sensor(self.fresh())
        return controller

    def fresh(self, **overrides):
        values = dict(
            ts=self.epoch[0], grid_total_w=2000, import_total_w=2000,
            export_total_w=0, l1_power_w=500, l1_current_a=3,
            l1_voltage_v=230, ev_soc_pct=51.5,
        )
        values.update(overrides)
        return sensors(**values)

    def advance(self, seconds, *, wall_seconds=None):
        self.monotonic[0] += seconds
        self.epoch[0] += seconds if wall_seconds is None else wall_seconds

    def settle_headroom(self, controller, duration=35, **sensor_values):
        for _ in range(int(duration / 5) + 1):
            self.advance(5)
            controller._publish_sensor(self.fresh(**sensor_values))

    def test_watchdog_stops_hard_limit_with_cached_idle_without_serial_or_provider_reads(self):
        reader = Mock(side_effect=AssertionError("watchdog must not poll serial"))
        controller = self.make_controller(wallbox_reader=reader)
        controller._publish_sensor(self.fresh(grid_total_w=7500, import_total_w=7500))
        controller.provider_chain.read_snapshot.reset_mock()

        controller._supervise_once()

        reader.assert_not_called()
        controller.provider_chain.read_snapshot.assert_not_called()
        self.assertEqual(self.calls, [("authorization", False)])
        self.assertEqual(controller.last_command["reason"], "hard_limit_stop")

    def test_watchdog_hard_limit_remains_active_in_off_and_manual_modes(self):
        for mode in ("off", "manual", "ha_primary"):
            with self.subTest(mode=mode):
                self.calls.clear()
                controller = self.make_controller()
                controller.config.mode = mode
                controller._publish_sensor(self.fresh(grid_total_w=7000, import_total_w=7000))
                controller._supervise_once()
                self.assertEqual(self.calls, [("authorization", False)])

    def test_watchdog_uses_fifteen_second_ceiling_even_when_settings_allow_45_seconds(self):
        controller = self.make_controller()
        self.advance(15.1)

        controller._supervise_once()

        self.assertEqual(self.calls, [("authorization", False)])
        self.assertEqual(controller.last_command["reason"], "sensor_stale_stop")

    def test_shorter_configured_freshness_is_still_respected(self):
        controller = self.make_controller()
        controller.config.sensor_stale_s = 3
        self.advance(3.1)
        controller._supervise_once()
        self.assertEqual(self.calls, [("authorization", False)])

    def test_watchdog_rejects_stale_critical_field_despite_fresh_overall_timestamp(self):
        controller = self.make_controller()
        snapshot = self.fresh()
        snapshot.field_ts = {name: self.epoch[0] for name in ("grid_total_w", "l1_power_w", "l1_current_a", "l1_voltage_v")}
        snapshot.field_ts["grid_total_w"] = self.epoch[0] - 16
        controller._publish_sensor(snapshot)
        controller._supervise_once()
        self.assertEqual(self.calls, [("authorization", False)])

    def test_one_delayed_modbus_sweep_does_not_create_a_false_stale_stop(self):
        controller = self.make_controller()
        self.advance(11)
        controller._supervise_once()
        self.assertEqual(self.calls, [])
        self.advance(4.1)
        controller._supervise_once()
        self.assertEqual(self.calls, [("authorization", False)])

    def test_successful_stop_is_deduplicated_until_new_hazard(self):
        controller = self.make_controller()
        controller._publish_sensor(self.fresh(grid_total_w=7500, import_total_w=7500))
        controller._supervise_once()
        controller._supervise_once()
        controller._supervise_once()
        self.assertEqual(self.calls, [("authorization", False)])

    def test_failed_watchdog_stop_is_retried_instead_of_deduplicated(self):
        controller = self.make_controller()
        attempts = []

        def authorize(authorized, *args):
            attempts.append(authorized)
            return (500, {"ok": False, "error": "transient serial failure"}) if len(attempts) == 1 else (200, {"ok": True})

        controller.kitcom_authorization_sender = authorize
        controller._publish_sensor(self.fresh(grid_total_w=7500, import_total_w=7500))
        controller._supervise_once()
        self.advance(2.1)
        controller._supervise_once()
        controller._supervise_once()
        self.assertEqual(attempts, [False, False])

    def test_sampler_failure_revokes_permission_without_serial_status_read(self):
        controller = self.make_controller()
        controller.provider_chain.read_snapshot.side_effect = RuntimeError("meter transport failed")
        controller._read_sensor_once()
        self.assertFalse(controller.last_sensor.ok)
        controller._supervise_once()
        self.assertEqual(self.calls, [("authorization", False)])

    def test_sampler_and_watchdog_preempt_pending_start_and_cancel_authorization(self):
        entered, release, stop_done = threading.Event(), threading.Event(), threading.Event()
        results, errors = [], []

        def pending_current(amps, *args):
            self.calls.append(("current", amps))
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test did not release pending current command")
            return 200, {"ok": True}

        controller = self.make_controller(kitcom_current_sender=pending_current)

        def start():
            try:
                results.append(controller.apply_current(12, "ev_low_soc_min_start", "RASPI_AUTO"))
            except Exception as exc:
                errors.append(exc)

        def supervise():
            try:
                controller._read_sensor_once()
                controller._supervise_once()
                stop_done.set()
            except Exception as exc:
                errors.append(exc)

        current_thread = threading.Thread(target=start)
        safety_thread = threading.Thread(target=supervise)
        current_thread.start()
        try:
            self.assertTrue(entered.wait(1), "start did not enter its simulated serial operation")
            controller.provider_chain.read_snapshot.side_effect = lambda config: self.fresh(grid_total_w=7500, import_total_w=7500)
            safety_thread.start()
            self.assertTrue(stop_done.wait(1), "sampling/stop waited behind the pending serial start")
            self.assertEqual(controller.last_sensor.grid_total_w, 7500)
            self.assertIn(("authorization", False), self.calls)
        finally:
            release.set()
            current_thread.join(2)
            if safety_thread.ident is not None:
                safety_thread.join(2)
        self.assertFalse(current_thread.is_alive())
        self.assertFalse(safety_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertFalse(results[0]["ok"])
        self.assertNotIn(("authorization", True), self.calls)

    def test_latest_below_hard_household_load_can_reject_pending_ev_start(self):
        entered, release = threading.Event(), threading.Event()
        results = []

        def pending_current(amps, *args):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test did not release current preparation")
            return 200, {"ok": True}

        controller = self.make_controller(kitcom_current_sender=pending_current)
        worker = threading.Thread(target=lambda: results.append(controller.apply_current(12, "ev_low_soc_min_start", "RASPI_AUTO")))
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.advance(1)
            controller.provider_chain.read_snapshot.side_effect = lambda config: self.fresh(grid_total_w=5100, import_total_w=5100)
            controller._read_sensor_once()
            controller._supervise_once()
            self.assertEqual(self.calls, [], "household is below hard limit; only the extra EV load is unsafe")
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(results[0]["ok"])
        self.assertNotIn(("authorization", True), self.calls)

    def test_safety_stop_blocks_start_for_hold_and_new_stable_headroom(self):
        controller = self.make_controller()
        controller.stop_charging("SAFETY", "hard_limit_stop")
        self.advance(179)
        controller._publish_sensor(self.fresh())
        self.assertIsNotNone(controller._restart_block(12))
        self.advance(2)
        controller._publish_sensor(self.fresh())
        self.assertIsNotNone(controller._restart_block(12), "one new safe sample must not satisfy stable headroom")
        self.settle_headroom(controller)
        self.assertIsNone(controller._restart_block(12))

    def test_slow_tick_cannot_overwrite_new_independent_telemetry(self):
        entered, release = threading.Event(), threading.Event()
        failures = []

        def slow_wallbox_reader(*args):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test did not release wallbox read")
            return self.box

        controller = self.make_controller(wallbox_reader=slow_wallbox_reader)
        controller._sensor_thread = SimpleNamespace(is_alive=lambda: True)
        controller.provider_chain.read_snapshot.reset_mock()

        def tick():
            try:
                controller._tick()
            except Exception as exc:
                failures.append(exc)

        worker = threading.Thread(target=tick)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.advance(1)
            newer = self.fresh(grid_total_w=7500, import_total_w=7500)
            controller._publish_sensor(newer)
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        controller.provider_chain.read_snapshot.assert_not_called()
        self.assertIs(controller.last_sensor, newer)
        self.assertEqual(controller.last_decision.reason, "hard_limit_stop")
        self.assertEqual(self.calls, [("authorization", False)])

    def test_start_arms_recovery_before_workers_and_separates_logging(self):
        controller = self.make_controller()
        started = []

        class FakeThread:
            def __init__(self, *, target, name, daemon):
                self.name = name
                self.alive = False

            def start(self):
                self.alive = True
                started.append(self.name)
                self_gate = controller._restart_block(12)
                if self_gate is None:
                    raise AssertionError("thread started before startup recovery was armed")

            def is_alive(self):
                return self.alive

            def join(self, timeout=None):
                self.alive = False

        with patch("evcharge_smart.threading.Thread", FakeThread):
            controller.start()
            self.assertCountEqual(started, ["evcharge-sensors", "evcharge-safety", "evcharge-smart", "evcharge-log"])
            self.assertIsNotNone(controller.validate_current_admission(12, start_when_idle=True))
            controller.stop()
        self.assertEqual(self.calls, [])
        controller.provider_chain.stop.assert_called_once()

    def test_failed_safety_stop_still_prevents_immediate_reauthorization(self):
        controller = self.make_controller()
        controller.kitcom_authorization_sender = lambda *args: (500, {"ok": False, "error": "no acknowledgement"})
        result = controller.stop_charging("SAFETY", "hard_limit_stop")
        self.assertFalse(result["ok"])
        self.advance(1)
        controller._publish_sensor(self.fresh())
        self.assertIsNotNone(controller.validate_current_admission(12, start_when_idle=True))

    def test_brief_valley_is_reset_by_insufficient_projected_headroom(self):
        controller = self.make_controller()
        controller.stop_charging("SAFETY", "hard_limit_stop")
        self.advance(181)
        controller._publish_sensor(self.fresh())
        self.advance(5)
        controller._publish_sensor(self.fresh(grid_total_w=3500, import_total_w=3500))
        self.advance(5)
        controller._publish_sensor(self.fresh())
        self.assertIsNotNone(controller._restart_block(12))
        self.settle_headroom(controller)
        self.assertIsNone(controller._restart_block(12))

    def test_reusing_pre_stop_measurement_does_not_unlock_restart(self):
        controller = self.make_controller()
        old = self.fresh()
        controller.stop_charging("SAFETY", "hard_limit_stop")
        self.advance(181)
        for _ in range(8):
            controller._publish_sensor(old)
            self.advance(5)
        self.assertIsNotNone(controller._restart_block(12))

    def test_clock_jump_does_not_shorten_monotonic_restart_hold(self):
        controller = self.make_controller()
        controller.stop_charging("SAFETY", "hard_limit_stop")
        self.advance(1, wall_seconds=3601)
        controller._publish_sensor(self.fresh())
        self.settle_headroom(controller)
        self.assertIsNotNone(controller._restart_block(12), "wall-clock jump must not bypass the 180-second hold")

    def test_all_command_sources_respect_safety_gate_while_settings_remain_editable(self):
        controller = self.make_controller()
        controller.stop_charging("SAFETY", "hard_limit_stop")
        self.calls.clear()
        controller.update_config({"max_amps": 20, "ev_low_soc_force_start_pct": 75.5})
        self.assertEqual(controller.config.max_amps, 20)
        self.assertEqual(controller.config.ev_low_soc_force_start_pct, 75.5)
        for source in ("MANUAL", "WEB_UI", "HA", "RASPI_AUTO"):
            with self.subTest(source=source):
                result = controller.apply_current(12, "requested_start", source)
                self.assertFalse(result["ok"])
        self.assertEqual(self.calls, [])

    def test_safety_gate_does_not_prevent_reduction_or_repeated_stop(self):
        self.box.charging = True
        self.box.status = "KitComState:E"
        self.box.instant_current_a = 12
        self.box.ev_power_w = 2760
        controller = self.make_controller()
        controller.stop_charging("SAFETY", "hard_limit_stop")
        controller._publish_sensor(SensorSnapshot(ok=False, source="none"))
        result = controller.apply_current_without_start(12, "reduce", "SAFETY")
        self.assertTrue(result["ok"])
        self.assertTrue(controller.stop_charging("SAFETY", "repeat_stop")["ok"])

    def test_restart_headroom_credits_signed_net_export_on_other_phases(self):
        controller = self.make_controller()
        controller.config.contract_soft_w = 2500
        controller.stop_charging("SAFETY", "hard_limit_stop")
        self.advance(181)
        self.settle_headroom(controller, grid_total_w=-1000, import_total_w=0, export_total_w=1000)
        self.assertIsNone(controller._restart_block(12), "-1000 W net + 2760 W EV fits the 2500 W soft cap")

    def test_older_safe_feedback_cannot_replace_newer_fresh_high_load(self):
        controller = self.make_controller()
        self.advance(9)
        newer = self.fresh(ts=1008, grid_total_w=5100, import_total_w=5100)
        newer.field_ts = {name: 1008 for name in CRITICAL_SENSOR_FIELDS}
        controller._publish_sensor(newer)
        older = self.fresh(ts=1004, grid_total_w=2000, import_total_w=2000)
        older.field_ts = {name: 1004 for name in CRITICAL_SENSOR_FIELDS}
        controller._publish_sensor(older)
        self.assertIs(controller.last_sensor, newer)
        error = controller.validate_current_admission(12, start_when_idle=True)
        self.assertIsNotNone(error)
        self.assertEqual(error["safety_state"], "projected_hard_limit")

    def test_new_missing_feedback_replaces_old_good_snapshot_and_revokes_start(self):
        controller = self.make_controller()
        self.advance(1)
        dropout = SensorSnapshot(ok=False, source="none", ts=self.epoch[0], error="meter disconnected")
        controller._publish_sensor(dropout)
        self.assertIs(controller.last_sensor, dropout)
        error = controller.validate_current_admission(12, start_when_idle=True)
        self.assertIsNotNone(error)
        self.assertEqual(error["safety_state"], "sensor_stale")
        controller._supervise_once()
        self.assertEqual(self.calls, [("authorization", False)])

    def test_fresh_sample_after_long_publish_gap_restarts_headroom_stability(self):
        controller = self.make_controller()
        controller.stop_charging("SAFETY", "hard_limit_stop")
        self.advance(181)
        controller._publish_sensor(self.fresh())
        self.advance(31)
        controller._publish_sensor(self.fresh())
        self.assertIsNotNone(controller._restart_block(12), "fresh endpoints do not prove continuous feedback through a 31-second gap")
        self.settle_headroom(controller)
        self.assertIsNone(controller._restart_block(12))

    def test_healthy_direct_meter_does_not_request_failed_optional_ha_twice(self):
        direct = FixedProvider("esphome", self.fresh())
        failed_ha = Mock(source="ha")
        failed_ha.read_snapshot.return_value = SensorSnapshot(ok=False, source="ha", error="HA request timeout")
        chain = ProviderChain([direct, failed_ha])
        selected = chain.read_snapshot(ControlConfig(sensor_stale_s=10))
        self.assertTrue(selected.ok)
        self.assertEqual(selected.source, "esphome")
        self.assertEqual(selected.grid_total_w, 2000)
        failed_ha.read_snapshot.assert_called_once()

    def test_stale_ha_electrical_values_only_supply_optional_soc_to_fresh_direct_meter(self):
        direct = FixedProvider("esphome", self.fresh(ev_soc_pct=None))
        optional_ha = Mock(source="ha")
        optional_ha.read_snapshot.return_value = self.fresh(
            source="ha", ts=970, grid_total_w=200, import_total_w=200,
            l1_power_w=100, ev_soc_pct=51.5, pv_battery_soc_pct=29,
        )
        chain = ProviderChain([direct, optional_ha])
        selected = chain.read_snapshot(ControlConfig(sensor_stale_s=10))
        optional_ha.read_snapshot.assert_called_once()
        self.assertEqual(selected.source, "esphome")
        self.assertEqual(selected.ts, 1000)
        self.assertEqual(selected.grid_total_w, 2000)
        self.assertEqual(selected.l1_power_w, 500)
        self.assertEqual(selected.ev_soc_pct, 51.5)
        self.assertEqual(selected.pv_battery_soc_pct, 29)

    def test_real_worker_threads_stop_while_main_serial_read_remains_blocked(self):
        reader_entered, release_reader, stopped = threading.Event(), threading.Event(), threading.Event()
        load = {"watts": 2000}
        stop_was_independent = []

        def blocking_reader(*args):
            reader_entered.set()
            if not release_reader.wait(4):
                raise RuntimeError("test did not release serial status read")
            return self.box

        def authorize(authorized, *args):
            self.calls.append(("authorization", authorized))
            if not authorized:
                stop_was_independent.append(not release_reader.is_set())
                stopped.set()
            return 200, {"ok": True}

        controller = self.make_controller(wallbox_reader=blocking_reader, kitcom_authorization_sender=authorize)
        controller.config.mode = "off"
        controller.provider_chain.read_snapshot.side_effect = lambda config: self.fresh(grid_total_w=load["watts"], import_total_w=load["watts"])
        controller.start()
        try:
            self.assertTrue(reader_entered.wait(1), "main worker did not reach simulated serial status read")
            self.advance(1)
            load["watts"] = 7500
            self.assertTrue(stopped.wait(3), "actual sampler/watchdog workers did not interrupt while the main worker was blocked")
            self.assertEqual(controller.last_sensor.grid_total_w, 7500)
            self.assertTrue(stop_was_independent[0])
            self.assertFalse(release_reader.is_set())
            self.assertNotIn(("authorization", True), self.calls)
        finally:
            release_reader.set()
            controller.stop()
        self.assertFalse(controller._thread.is_alive())
        self.assertFalse(controller._sensor_thread.is_alive())
        self.assertFalse(controller._safety_thread.is_alive())

    def test_idle_current_write_cannot_bypass_safety_gate_after_failed_stop(self):
        controller = self.make_controller()
        controller.kitcom_authorization_sender = lambda *args: (500, {"ok": False, "error": "no stop acknowledgement"})
        self.assertFalse(controller.stop_charging("SAFETY", "hard_limit_stop")["ok"])
        self.advance(1)
        controller._publish_sensor(self.fresh())
        result = controller.apply_current_without_start(12, "idle_current_request", "MANUAL")
        self.assertFalse(result["ok"])
        self.assertEqual(self.calls, [], "an unchanged stored current cap must not bypass recovery while idle")

    def test_optional_ha_timeout_publishes_new_native_cache_without_reconnecting(self):
        direct = ESPHomeProvider()
        direct._entities = {
            1: "sdm630 l1 voltage",
            2: "sdm630 l1 current",
            3: "sdm630 l1 active power",
            4: "sdm630 total power",
        }
        direct._connected = True

        def native_update(total):
            for key, value in ((1, 230), (2, 3), (3, 500), (4, total)):
                direct._on_state(SimpleNamespace(key=key, state=value))

        native_update(2000)
        failed_ha = Mock(source="ha")

        def slow_optional_ha(config):
            self.advance(6)
            native_update(5100)
            return SensorSnapshot(ok=False, source="ha", error="HA request timeout")

        failed_ha.read_snapshot.side_effect = slow_optional_ha
        chain = ProviderChain([direct, failed_ha])
        config = ControlConfig(sensor_stale_s=10, esphome_host="meter.invalid", esphome_encryption_key_env="EVCHARGE_UNITTEST_KEY")
        with patch.dict("os.environ", {"EVCHARGE_UNITTEST_KEY": "fake-key-never-used"}), patch.object(direct, "_ensure_worker") as connection:
            selected = chain.read_snapshot(config)
        connection.assert_called_once()
        failed_ha.read_snapshot.assert_called_once()
        self.assertEqual(selected.source, "esphome")
        self.assertEqual(selected.grid_total_w, 5100)
        self.assertEqual(selected.ts, 1006)
        self.assertTrue(all(selected.measurement_ts(name) == 1006 for name in CRITICAL_SENSOR_FIELDS))
        self.assertFalse(selected.stale(config))


class DirectMeterAuthorityTests(unittest.TestCase):
    def test_mixed_ha_field_times_cannot_invalidate_fresh_native_electrical_measurements(self):
        direct=sensors(source='esphome',ts=1000,l1_current_a=21,grid_total_w=-100,
                       import_total_w=0,export_total_w=100,ev_soc_pct=None)
        direct.field_ts={name:1000 for name in CRITICAL_SENSOR_FIELDS}
        mirror=sensors(source='ha',ts=999,l1_current_a=7,grid_total_w=-110,
                       import_total_w=0,export_total_w=110,ev_soc_pct=56)
        mirror.field_ts={name:(1001 if index % 2 else 999) for index,name in enumerate(CRITICAL_SENSOR_FIELDS)}
        chain=ProviderChain([FixedProvider('esphome',direct),FixedProvider('ha',mirror)])
        with patch('evcharge_smart._now',return_value=1002):
            selected=chain.read_snapshot(ControlConfig(sensor_stale_s=15))
        self.assertTrue(selected.ok)
        self.assertEqual(selected.source,'esphome')
        self.assertEqual(selected.l1_current_a,21)
        self.assertTrue(all(selected.measurement_ts(name) == direct.measurement_ts(name)
                            for name in CRITICAL_SENSOR_FIELDS))
        self.assertEqual(selected.measurement_ts('ev_soc_pct'),999)
        self.assertEqual(selected.ev_soc_pct,56)
        self.assertIn('mirror divergence',chain.last_errors['ha'])

    def test_true_native_zero_is_preserved_despite_later_ha_mirror_value(self):
        direct=sensors(source='esphome',ts=1000,l1_current_a=0,l1_power_w=0,
                       grid_total_w=0,import_total_w=0,export_total_w=0)
        mirror=sensors(source='ha',ts=1001,l1_current_a=25,l1_power_w=5700,
                       grid_total_w=5700,import_total_w=5700,export_total_w=0)
        with patch('evcharge_smart._now',return_value=1002):
            selected=ProviderChain([FixedProvider('esphome',direct),FixedProvider('ha',mirror)]).read_snapshot(ControlConfig())
        self.assertEqual((selected.source,selected.l1_current_a,selected.grid_total_w),('esphome',0,0))

    def test_native_missing_or_stale_critical_field_uses_complete_fresh_ha(self):
        for override in ({'l1_current_a':None},{'ts':980}):
            with self.subTest(override=override),patch('evcharge_smart._now',return_value=1002):
                direct=sensors(source='esphome',ts=1000,**{k:v for k,v in override.items() if k!='ts'})
                if 'ts' in override:direct.ts=override['ts']
                mirror=sensors(source='ha',ts=1001,grid_total_w=4600,import_total_w=4600)
                selected=ProviderChain([FixedProvider('esphome',direct),FixedProvider('ha',mirror)]).read_snapshot(ControlConfig())
                self.assertEqual((selected.source,selected.grid_total_w),('ha',4600))

    def test_missing_native_and_stale_ha_still_revoke_electrical_feedback(self):
        with patch('evcharge_smart._now',return_value=1002):
            selected=ProviderChain([FixedProvider('esphome',SensorSnapshot(ok=False,source='esphome')),
                FixedProvider('ha',sensors(source='ha',ts=980))]).read_snapshot(ControlConfig())
        self.assertFalse(selected.ok)


class CachedHAProviderRegressionTests(unittest.TestCase):
    def setUp(self):
        self.config = ControlConfig(sensor_stale_s=10)
        self.caches = []
        self.releases = []

    def tearDown(self):
        for release in self.releases:
            release.set()
        for cache in self.caches:
            cache.stop()

    def cache(self, provider):
        cache = CachedHAProvider(provider=provider)
        self.caches.append(cache)
        return cache

    def wait_cached(self, cache, predicate):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            snapshot = cache.read_snapshot(self.config)
            if predicate(snapshot):
                return snapshot
            time.sleep(0.005)
        self.fail("background HA reader did not publish the expected snapshot")

    def blocking_provider(self, **values):
        entered, release = threading.Event(), threading.Event()
        self.releases.append(release)
        provider = Mock(source="ha")

        def read(config):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("test did not release the simulated HA response")
            return sensors(source="ha", **values)

        provider.read_snapshot.side_effect = read
        return provider, entered, release

    def test_warmup_returns_invalid_cache_before_http_response_finishes(self):
        provider, entered, release = self.blocking_provider(grid_total_w=5100)
        cache = self.cache(provider)
        started = time.monotonic()
        warming = cache.read_snapshot(self.config)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(warming.ok)
        self.assertEqual(warming.source, "ha")
        self.assertTrue(entered.wait(1))
        self.assertFalse(release.is_set())
        self.assertIsNot(cache._worker, threading.current_thread())
        self.assertTrue(cache._worker.is_alive())

    def test_slow_optional_http_does_not_block_native_feedback_or_hide_divergence(self):
        provider, entered, release = self.blocking_provider(
            grid_total_w=5100, import_total_w=5100, export_total_w=0,
            l1_power_w=3500, l1_current_a=16,
        )
        cache = self.cache(provider)
        direct = FixedProvider("esphome", sensors(source="esphome", ts=time.time() - 1, grid_total_w=2000,
            import_total_w=2000, export_total_w=0, l1_power_w=500))
        chain = ProviderChain([direct, cache])
        started = time.monotonic()
        selected = chain.read_snapshot(self.config)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(entered.wait(1))
        self.assertEqual(selected.source, "esphome")
        self.assertEqual(selected.grid_total_w, 2000)
        self.assertFalse(release.is_set())
        # HA is a delayed mirror of the same meter, not an independent vote.
        # Its disagreement remains visible without invalidating healthy SDM.
        release.set()
        self.wait_cached(cache, lambda snapshot: snapshot.ok)
        selected = chain.read_snapshot(self.config)
        self.assertEqual(selected.source, "esphome")
        self.assertEqual(selected.grid_total_w, 2000)
        self.assertIn("mirror divergence", chain.last_errors["ha"])

    def test_fresh_cached_ha_remains_electrical_fallback_when_native_meter_fails(self):
        provider = Mock(source="ha")
        provider.read_snapshot.side_effect = lambda config: sensors(source="ha", grid_total_w=4200,
            import_total_w=4200, export_total_w=0)
        cache = self.cache(provider)
        self.wait_cached(cache, lambda snapshot: snapshot.ok)
        direct = FixedProvider("esphome", SensorSnapshot(ok=False, source="esphome", error="native disconnected"))
        selected = ProviderChain([direct, cache]).read_snapshot(self.config)
        self.assertEqual(selected.source, "ha")
        self.assertEqual(selected.grid_total_w, 4200)
        self.assertFalse(selected.stale(self.config))

    def test_older_safe_ha_cache_cannot_hide_new_native_overload(self):
        provider = Mock(source="ha")
        provider.read_snapshot.return_value = sensors(source="ha", ts=time.time() - 4,
            grid_total_w=2000, import_total_w=2000, export_total_w=0,
            l1_power_w=500, l1_current_a=3, l2_power_w=750, l3_power_w=750)
        cache = self.cache(provider)
        self.wait_cached(cache, lambda snapshot: snapshot.ok)
        for total, l1, current, l2, l3 in ((7500, 6500, 29, 500, 500), (5100, 3500, 16, 700, 900)):
            with self.subTest(new_native_total=total):
                direct = FixedProvider("esphome", sensors(source="esphome",
                    grid_total_w=total, import_total_w=total, export_total_w=0,
                    l1_power_w=l1, l1_current_a=current, l2_power_w=l2, l3_power_w=l3))
                selected = ProviderChain([direct, cache]).read_snapshot(self.config)
                self.assertTrue(not selected.ok or selected.grid_total_w >= total,
                    "an older safe HA cache must not conceal newer actual load or the lack of start headroom")

    def test_cached_response_keeps_original_acquisition_times_and_expires(self):
        original_ts = time.time() - 30
        original = sensors(source="ha", ts=original_ts, grid_total_w=5100,
            import_total_w=5100, export_total_w=0)
        original.field_ts = {name: original_ts for name in CRITICAL_SENSOR_FIELDS}
        provider = Mock(source="ha")
        provider.read_snapshot.return_value = original
        cache = self.cache(provider)
        self.wait_cached(cache, lambda snapshot: snapshot.ok)
        for _ in range(3):
            cached = cache.read_snapshot(self.config)
            self.assertEqual(cached.ts, original_ts)
            self.assertEqual(cached.field_ts, original.field_ts)
            self.assertTrue(cached.stale(self.config))
        direct = FixedProvider("esphome", sensors(source="esphome", grid_total_w=2000))
        selected = ProviderChain([direct, cache]).read_snapshot(self.config)
        self.assertEqual(selected.source, "esphome")
        self.assertEqual(selected.grid_total_w, 2000)

    def test_reader_exception_is_published_as_invalid_feedback(self):
        provider = Mock(source="ha")
        provider.read_snapshot.side_effect = RuntimeError("simulated transport failure")
        cache = self.cache(provider)
        failed = self.wait_cached(cache, lambda snapshot: "simulated transport failure" in str(snapshot.error))
        self.assertFalse(failed.ok)
        self.assertEqual(failed.source, "ha")

    def test_concurrent_cache_reads_start_one_background_http_request(self):
        provider, entered, release = self.blocking_provider(grid_total_w=5100)
        cache = self.cache(provider)
        callers = [threading.Thread(target=cache.read_snapshot, args=(self.config,)) for _ in range(8)]
        for caller in callers:
            caller.start()
        for caller in callers:
            caller.join(1)
        self.assertTrue(entered.wait(1))
        self.assertTrue(all(not caller.is_alive() for caller in callers))
        self.assertEqual(provider.read_snapshot.call_count, 1)
        self.assertFalse(release.is_set())

    def test_stop_joins_background_worker_after_response_is_released(self):
        provider, entered, release = self.blocking_provider(grid_total_w=5100)
        cache = self.cache(provider)
        cache.read_snapshot(self.config)
        self.assertTrue(entered.wait(1))
        release.set()
        self.wait_cached(cache, lambda snapshot: snapshot.ok)
        cache.stop()
        self.assertTrue(cache._stop.is_set())
        self.assertFalse(cache._worker.is_alive())


class ExplicitGridChargeTests(unittest.TestCase):
    def config(self, **overrides):
        values = dict(mode="raspi_auto", actuation_backend="kitcom_usb", min_amps=8,
            max_amps=24, grid_target_w=6000, grid_charge_enabled=True,
            import_stop_threshold_w=6600, contract_hard_w=6600,
            l1_current_hard_a=28, l1_power_hard_w=6200)
        values.update(overrides)
        return ControlConfig(**values)

    def idle(self, **overrides):
        return wallbox(charging=False, status="KitComState:B", instant_current_a=0,
            ev_power_w=0, setpoint_a=8, **overrides)

    def no_cloud(self, **overrides):
        values = dict(grid_total_w=1000, import_total_w=1000, export_total_w=0,
            ev_soc_pct=None, pv_power_w=None, pv_battery_soc_pct=None,
            pv_battery_power_w=None, ev_plugged=None, ev_charging=None)
        values.update(overrides)
        return sensors(**values)

    def test_explicit_grid_start_does_not_require_kia_soc_or_pv(self):
        decision = compute_decision(self.config(), self.no_cloud(), self.idle(),
            runtime(export_stable_s=0))
        self.assertEqual((decision.action, decision.target_amps, decision.reason),
            ("start", 8, "grid_charge_min_start"))
        self.assertTrue(decision.details["grid_charge_requested"])

    def test_explicit_grid_start_respects_configured_minimum(self):
        decision = compute_decision(self.config(min_amps=12), self.no_cloud(), self.idle(), runtime())
        self.assertEqual((decision.action, decision.target_amps), ("start", 12))

    def test_grid_start_remains_off_by_default_and_normalizes_boolean_values(self):
        from evcharge_smart import config_from_mapping
        self.assertFalse(ControlConfig().grid_charge_enabled)
        self.assertFalse(config_from_mapping({"grid_target_w": 6000}).grid_charge_enabled)
        for value in (False, None, "false", "off", "0"):
            with self.subTest(disabled=value):
                self.assertFalse(ControlConfig(grid_charge_enabled=value).normalized().grid_charge_enabled)
        for value in (True, "true", "on", "1"):
            with self.subTest(enabled=value):
                self.assertTrue(config_from_mapping({"grid_charge_enabled": value}).grid_charge_enabled)

    def test_positive_grid_target_alone_does_not_change_solar_default(self):
        decision = compute_decision(self.config(grid_charge_enabled=False), self.no_cloud(), self.idle(), runtime())
        self.assertNotEqual(decision.action, "start")

    def test_grid_flag_is_persisted_by_existing_config_api_and_reported_in_status(self):
        from evcharge_smart import load_config
        with TemporaryDirectory() as directory:
            path = Path(directory) / "control.yaml"
            sender = Mock(side_effect=AssertionError("config updates must not actuate wallbox"))
            controller = SmartController(path, kitcom_current_sender=sender, kitcom_authorization_sender=sender)
            self.assertFalse(controller.get_config()["config"]["grid_charge_enabled"])
            controller.update_config({"grid_charge_enabled": True})
            self.assertTrue(load_config(path).grid_charge_enabled)
            self.assertTrue(controller.status()["control_config"]["grid_charge_enabled"])
            controller.update_config({"grid_charge_enabled": False})
            self.assertFalse(load_config(path).grid_charge_enabled)
            sender.assert_not_called()

    def test_default_solar_export_start_is_preserved(self):
        decision = compute_decision(self.config(grid_charge_enabled=False, grid_target_w=-100,
            export_start_margin_w=700),
            self.no_cloud(grid_total_w=-3500, import_total_w=0, export_total_w=3500),
            self.idle(), runtime(export_stable_s=240))
        self.assertEqual((decision.action, decision.reason), ("start", "export_stable_start"))

    def test_nonpositive_or_subminimum_grid_budget_cannot_trigger_grid_start(self):
        for budget in (-100, 0, 1000):
            with self.subTest(grid_target_w=budget):
                decision = compute_decision(self.config(grid_target_w=budget), self.no_cloud(), self.idle(), runtime())
                self.assertNotEqual(decision.action, "start")
                self.assertFalse(decision.details.get("grid_charge_requested", False))

    def test_grid_start_requires_projected_load_within_budget_and_hard_limits(self):
        for changes in (
            {"grid_total_w": 4300, "import_total_w": 4300},  # 6140 W: below hard but above target.
            {"grid_total_w": 5700, "import_total_w": 5700},
            {"l1_power_w": 5000},
            {"l1_current_a": 21},
        ):
            with self.subTest(measurements=changes):
                decision = compute_decision(self.config(), self.no_cloud(**changes), self.idle(), runtime())
                self.assertNotEqual(decision.action, "start")
                self.assertEqual(decision.reason, "grid_charge_waiting_guardrail")

    def test_grid_start_can_use_signed_export_without_double_counting_pv(self):
        decision = compute_decision(self.config(grid_target_w=1840),
            self.no_cloud(grid_total_w=-1000, import_total_w=0, export_total_w=1000),
            self.idle(), runtime())
        self.assertEqual(decision.action, "start")
        self.assertEqual(decision.details["projected_grid_start_w"], 840)

    def test_grid_flag_cannot_bypass_mode_or_manual_ownership(self):
        for mode in ("off", "manual", "ha_primary", "safe"):
            with self.subTest(mode=mode):
                decision = compute_decision(self.config(mode=mode), self.no_cloud(), self.idle(),
                    runtime(effective_mode=mode))
                self.assertNotEqual(decision.action, "start")
        decision = compute_decision(self.config(), self.no_cloud(), self.idle(),
            runtime(manual_override_active=True))
        self.assertNotEqual(decision.action, "start")

    def test_grid_flag_cannot_bypass_stale_or_hard_electrical_feedback(self):
        for changes in ({"ts": time.time() - 60}, {"grid_total_w": 7000, "import_total_w": 7000},
                        {"l1_power_w": 6300}, {"l1_current_a": 29}):
            with self.subTest(measurements=changes):
                decision = compute_decision(self.config(), self.no_cloud(**changes), self.idle(), runtime())
                self.assertEqual(decision.action, "stop")
                self.assertIn(decision.safety_state, ("sensor_stale", "hard_limit"))

    def test_grid_flag_cannot_bypass_recovery_or_pending_actuation(self):
        for changes, reason in (
            ({"restart_block_reason": "safety_restart_cooldown"}, "safety_restart_cooldown"),
            ({"restart_block_reason": "safety_restart_waiting_headroom"}, "safety_restart_waiting_headroom"),
            ({"actuation_guard_active": True}, "actuation_in_progress"),
        ):
            with self.subTest(runtime=changes):
                decision = compute_decision(self.config(), self.no_cloud(), self.idle(), runtime(**changes))
                self.assertEqual((decision.action, decision.reason), ("noop", reason))

    def test_grid_start_requires_confirmed_wallbox_connection_and_auto_start(self):
        for connection in (False, None):
            with self.subTest(ev_connected=connection):
                decision = compute_decision(self.config(), self.no_cloud(), self.idle(ev_connected=connection), runtime())
                self.assertNotEqual(decision.action, "start")
        decision = compute_decision(self.config(plug_auto_start=False), self.no_cloud(), self.idle(), runtime())
        self.assertNotEqual(decision.action, "start")

    def test_explicit_grid_flag_does_not_change_low_soc_hold_or_ordinary_import_policy(self):
        charging = wallbox(setpoint_a=8, instant_current_a=8, ev_power_w=1840)
        low_soc = self.no_cloud(grid_total_w=6500, import_total_w=6500, ev_soc_pct=20)
        decision = compute_decision(self.config(), low_soc, charging,
            runtime(import_stable_s=180, below_min_stable_s=180))
        self.assertEqual((decision.action, decision.reason), ("noop", "ev_low_soc_hold_min"))
        decision = compute_decision(self.config(import_stop_threshold_w=900), self.no_cloud(), charging,
            runtime(import_stable_s=180))
        self.assertEqual((decision.action, decision.reason), ("stop", "target_below_min_stop"))


class EvGridBoostTests(unittest.TestCase):
    def config(self, **changes):
        values = dict(mode="raspi_auto", min_amps=12, max_amps=32,
                      grid_target_w=-100, grid_charge_enabled=False,
                      ev_grid_boost_until_soc_pct=50, ev_grid_boost_target_w=6000,
                      ev_low_soc_force_start_pct=50.1,
                      import_stop_threshold_w=900, contract_soft_w=6000,
                      contract_hard_w=6600, l1_current_soft_a=24,
                      l1_current_hard_a=28, l1_power_soft_w=5400,
                      l1_power_hard_w=6200, min_change_delta_a=1)
        values.update(changes)
        return ControlConfig(**values)

    def sensor(self, **changes):
        values = dict(ts=1000, ev_soc_pct=21, l1_voltage_v=221.6,
                      grid_total_w=3200, import_total_w=3200,
                      export_total_w=0, l1_current_a=12.7,
                      l1_power_w=2770, l2_power_w=60, l3_power_w=370,
                      pv_power_w=0, pv_battery_soc_pct=29,
                      pv_inverter_connected=True)
        values.update(changes)
        return sensors(**values)

    def box(self, **changes):
        values = dict(setpoint_a=12, instant_current_a=10.8,
                      ev_power_w=2400, raw={"operational_source":"kitcom_usb",
                      "kitcom":{"ts":1000,"values":{"cc":"12"}}})
        values.update(changes)
        return wallbox(**values)

    def run_state(self, **changes):
        values = dict(now=1001, last_current_attempt_ts=990,
                      import_stable_s=240, below_min_stable_s=240)
        values.update(changes)
        return runtime(**values)

    def test_below_threshold_charging_uses_available_grid_headroom(self):
        decision = compute_decision(self.config(), self.sensor(), self.box(), self.run_state())
        self.assertEqual((decision.action, decision.reason, decision.target_amps),
                         ("set_current", "grid_balance_adjust", 22))
        self.assertTrue(decision.details["ev_grid_boost_active"])
        self.assertEqual(decision.details["effective_grid_target_w"], 6000)
        self.assertFalse(decision.details["grid_charge_enabled"])
        self.assertTrue(decision.details["grid_charge_requested"])

    def test_below_threshold_starts_from_grid_with_fresh_electrical_guards(self):
        box = self.box(charging=False, ev_power_w=0, instant_current_a=0,
                       status="KitComState:B")
        decision = compute_decision(self.config(), self.sensor(), box, self.run_state())
        self.assertEqual((decision.action, decision.target_amps, decision.reason),
                         ("start", 12, "grid_charge_min_start"))
        self.assertTrue(decision.details["ev_grid_boost_active"])

    def test_at_threshold_suppresses_urgent_grid_minimum(self):
        for soc in (50, 51):
            with self.subTest(soc=soc):
                decision = compute_decision(self.config(), self.sensor(ev_soc_pct=soc),
                                            self.box(), self.run_state())
                self.assertFalse(decision.details["ev_grid_boost_active"])
                self.assertTrue(decision.details["ev_renewable_completion_active"])
                self.assertFalse(decision.details["low_soc_start_requested"])
                self.assertEqual(decision.details["effective_grid_target_w"], -400)
                self.assertEqual((decision.action, decision.reason),
                                 ("stop", "ev_renewable_grid_import_stop"))
        unknown = compute_decision(self.config(), self.sensor(ev_soc_pct=None),
                                   self.box(), self.run_state())
        self.assertTrue(unknown.details["ev_renewable_completion_active"])
        self.assertFalse(unknown.details["ev_grid_boost_active"])

    def test_kia_soc_last_known_value_keeps_boost_for_30_minutes_then_fails_solar(self):
        stamps = {name: 4999 for name in CRITICAL_SENSOR_FIELDS}
        recent = compute_decision(self.config(),
                                  self.sensor(ts=4999, field_ts={**stamps, "ev_soc_pct": 3200}),
                                  self.box(), self.run_state(now=5000))
        self.assertTrue(recent.details["ev_grid_boost_active"])
        self.assertFalse(recent.details["ev_renewable_completion_active"])
        self.assertEqual(recent.details["ev_soc_age_s"], 1800)
        expired = compute_decision(self.config(),
                                   self.sensor(ts=4999, field_ts={**stamps, "ev_soc_pct": 2299}),
                                   self.box(), self.run_state(now=5000))
        self.assertFalse(expired.details["ev_grid_boost_active"])
        self.assertTrue(expired.details["ev_renewable_completion_active"])
        self.assertEqual((expired.action, expired.reason),
                         ("stop", "ev_renewable_grid_import_stop"))

    def test_disabled_boost_keeps_original_minimum_charge(self):
        decision = compute_decision(self.config(ev_grid_boost_until_soc_pct=0),
                                    self.sensor(), self.box(), self.run_state())
        self.assertEqual(decision.reason, "ev_low_soc_hold_min")
        self.assertFalse(decision.details["ev_grid_boost_active"])
        self.assertFalse(decision.details["ev_renewable_completion_active"])

    def test_renewable_phase_steps_up_on_battery_with_sdm_near_zero(self):
        decision = compute_decision(
            self.config(ev_low_soc_force_start_pct=100),
            self.sensor(ev_soc_pct=50, pv_battery_soc_pct=65,
                        grid_total_w=0, import_total_w=0, l1_current_a=11,
                        l1_power_w=2000), self.box(), self.run_state())
        self.assertEqual((decision.action, decision.target_amps, decision.reason),
                         ("set_current", 14, "ev_renewable_step"))
        self.assertTrue(decision.details["ev_renewable_completion_active"])
        self.assertTrue(decision.details["renewable_battery_ready"])

    def test_battery_step_waits_for_post_write_sdm_and_kitcom_feedback(self):
        sensor = self.sensor(ev_soc_pct=50, pv_battery_soc_pct=65,
                             grid_total_w=0, import_total_w=0,
                             l1_current_a=20, l1_power_w=4000)
        box = self.box(setpoint_a=20, instant_current_a=18, ev_power_w=4000,
                       raw={"operational_source":"kitcom_usb",
                            "kitcom":{"ts":1000,"values":{"cc":"20"}}})
        fresh = compute_decision(self.config(), sensor, box, self.run_state())
        self.assertEqual((fresh.action, fresh.target_amps), ("set_current", 22))
        pending = compute_decision(self.config(), sensor, box,
                                   self.run_state(last_current_attempt_ts=1000.5))
        self.assertNotEqual(pending.action, "set_current")
        self.assertFalse(pending.details["ev_draw_credit_fresh"])

    def test_renewable_phase_battery_only_start_obeys_soft_headroom(self):
        sensor = self.sensor(ev_soc_pct=50, pv_battery_soc_pct=65,
                             grid_total_w=0, import_total_w=0,
                             l1_current_a=1, l1_power_w=200)
        box = self.box(charging=False, ev_power_w=0, instant_current_a=0,
                       status="KitComState:B")
        decision = compute_decision(self.config(), sensor, box, self.run_state())
        self.assertEqual((decision.action, decision.target_amps, decision.reason),
                         ("start", 12, "ev_home_battery_start"))
        blocked = compute_decision(self.config(),
                                   self.sensor(ev_soc_pct=50, pv_battery_soc_pct=65,
                                               grid_total_w=0, import_total_w=0,
                                               l1_current_a=13, l1_power_w=3000),
                                   box, self.run_state())
        self.assertEqual(blocked.reason, "ev_home_battery_waiting_guardrail")

    def test_renewable_phase_reduces_or_stops_grid_import_immediately(self):
        sensor = self.sensor(ev_soc_pct=50, pv_battery_soc_pct=65,
                             grid_total_w=900, import_total_w=900,
                             l1_current_a=10, l1_power_w=1800)
        reduced = compute_decision(self.config(), sensor,
                                   self.box(setpoint_a=20, raw={"operational_source":"kitcom_usb",
                                      "kitcom":{"ts":1000,"values":{"cc":"20"}}}),
                                   self.run_state())
        self.assertEqual((reduced.action, reduced.target_amps, reduced.reason),
                         ("set_current", 16, "ev_renewable_grid_import_reduce"))
        stopped = compute_decision(self.config(), sensor, self.box(), self.run_state())
        self.assertEqual((stopped.action, stopped.reason),
                         ("stop", "ev_renewable_grid_import_stop"))
        guarded = compute_decision(self.config(), sensor, self.box(),
                                   self.run_state(actuation_guard_active=True))
        self.assertEqual((guarded.action, guarded.reason),
                         ("stop", "ev_renewable_grid_import_stop"))

    def test_renewable_probe_backs_off_after_import_reduction(self):
        sensor = self.sensor(ev_soc_pct=50, pv_battery_soc_pct=65,
                             grid_total_w=0, import_total_w=0,
                             l1_current_a=11, l1_power_w=2000)
        paused = compute_decision(self.config(), sensor, self.box(),
                                  self.run_state(renewable_probe_backoff_remaining_s=120))
        self.assertEqual((paused.action, paused.reason), ("noop", "ev_renewable_probe_backoff"))
        with_export = compute_decision(
            self.config(),
            self.sensor(ev_soc_pct=50, pv_battery_soc_pct=65,
                        grid_total_w=-1000, import_total_w=0, export_total_w=1000,
                        l1_current_a=11, l1_power_w=2000),
            self.box(), self.run_state(renewable_probe_backoff_remaining_s=120))
        self.assertEqual((with_export.action, with_export.target_amps),
                         ("set_current", 14))

    def test_controller_records_backoff_across_ticks(self):
        with TemporaryDirectory() as directory, patch("evcharge_smart._now", return_value=1001):
            controller = SmartController(Path(directory)/"config.yaml")
            controller.config = self.config()
            controller.last_sensor = self.sensor(ev_soc_pct=50,
                pv_battery_soc_pct=65, grid_total_w=900, import_total_w=900,
                l1_current_a=10, l1_power_w=1800)
            controller._sensor_thread = Mock()
            controller._sensor_thread.is_alive.return_value = True
            controller._wallbox_snapshot = Mock(return_value=self.box(
                setpoint_a=20, raw={"operational_source":"kitcom_usb",
                    "kitcom":{"ts":1000,"values":{"cc":"20"}}}))
            controller.apply_current = Mock()
            controller._tick()
            self.assertEqual(controller.last_decision.reason,
                             "ev_renewable_grid_import_reduce")
            self.assertEqual(controller._renewable_probe_backoff_until, 1181)
            controller.last_sensor = self.sensor(ts=1019, ev_soc_pct=50,
                pv_battery_soc_pct=65, grid_total_w=0, import_total_w=0,
                l1_current_a=10, l1_power_w=1800)
            self.assertEqual(controller._runtime_locked(1020, controller.config,
                                                         controller.last_sensor).renewable_probe_backoff_remaining_s,
                             161)

    def test_below_battery_reserve_can_use_pv_export_but_not_battery_only(self):
        box = self.box(charging=False, ev_power_w=0, instant_current_a=0,
                       status="KitComState:B")
        solar = compute_decision(self.config(),
                                 self.sensor(ev_soc_pct=50, pv_battery_soc_pct=49,
                                             pv_power_w=4500, grid_total_w=-5000,
                                             import_total_w=0, export_total_w=5000,
                                             l1_current_a=1, l1_power_w=-1000),
                                 box, self.run_state())
        self.assertEqual((solar.action, solar.reason), ("start", "export_stable_start"))
        no_sun = compute_decision(self.config(),
                                  self.sensor(ev_soc_pct=50, pv_battery_soc_pct=49,
                                              grid_total_w=0, import_total_w=0,
                                              l1_current_a=1, l1_power_w=200),
                                  box, self.run_state())
        self.assertNotEqual(no_sun.action, "start")
        draining = compute_decision(self.config(),
                                    self.sensor(ev_soc_pct=50, pv_battery_soc_pct=49,
                                                grid_total_w=0, import_total_w=0,
                                                l1_current_a=1, l1_power_w=200),
                                    self.box(), self.run_state())
        self.assertEqual((draining.action, draining.reason),
                         ("stop", "ev_renewable_source_unavailable"))

    def test_pv_only_target_keeps_sdm_export_above_stop_floor(self):
        sensor = self.sensor(ev_soc_pct=50, pv_battery_soc_pct=49,
                             grid_total_w=-600, import_total_w=0,
                             export_total_w=600, l1_current_a=11,
                             l1_power_w=1800)
        box = self.box(setpoint_a=14, instant_current_a=14,
                       ev_power_w=3100,
                       raw={"operational_source":"kitcom_usb",
                            "kitcom":{"ts":1000,"values":{"cc":"14"}}})
        decision = compute_decision(self.config(), sensor, box, self.run_state())
        self.assertEqual(decision.details["effective_grid_target_w"], -400)
        self.assertFalse(decision.details["renewable_battery_ready"])
        self.assertNotEqual(decision.action, "stop")
        self.assertTrue(decision.target_amps is None or decision.target_amps <= 14)

    def test_pv_only_uses_sdm_export_not_solarman_watt_values(self):
        fields = {name: 1000 for name in CRITICAL_SENSOR_FIELDS}
        fields.update(ev_soc_pct=1000, pv_battery_soc_pct=1000)
        sensor = self.sensor(ev_soc_pct=50, pv_battery_soc_pct=49,
                             pv_power_w=4500, pv_battery_power_w=800,
                             grid_total_w=0, import_total_w=0,
                             l1_current_a=10, l1_power_w=1800,
                             field_ts=fields)
        no_export = compute_decision(self.config(), sensor, self.box(), self.run_state())
        self.assertEqual((no_export.action, no_export.reason),
                         ("stop", "ev_renewable_source_unavailable"))
        sensor.grid_total_w = -600
        sensor.export_total_w = 600
        sensor.pv_power_w = 0
        sensor.pv_battery_power_w = 9000
        with_export = compute_decision(self.config(), sensor, self.box(), self.run_state())
        self.assertNotEqual(with_export.action, "stop")

    def test_battery_soc_event_age_allows_hours_unchanged_but_not_a_day(self):
        box = self.box(charging=False, ev_power_w=0, instant_current_a=0,
                       status="KitComState:B")
        fields = {name: 99999 for name in CRITICAL_SENSOR_FIELDS}
        fields["ev_soc_pct"] = 99999
        fields["pv_inverter_connected"] = 99999
        sensor = self.sensor(ts=99999, ev_soc_pct=50, pv_battery_soc_pct=65,
                             grid_total_w=0, import_total_w=0,
                             l1_current_a=1, l1_power_w=200,
                             field_ts={**fields, "pv_battery_soc_pct": 89200})
        allowed = compute_decision(self.config(), sensor, box, self.run_state(now=100000))
        self.assertTrue(allowed.details["renewable_battery_ready"])
        self.assertEqual(allowed.reason, "ev_home_battery_start")
        sensor.field_ts["pv_inverter_connected"] = 99800
        disconnected = compute_decision(self.config(), sensor, box,
                                        self.run_state(now=100000))
        self.assertFalse(disconnected.details["renewable_battery_ready"])
        self.assertFalse(disconnected.details["pv_inverter_connection_fresh"])
        self.assertNotEqual(disconnected.action, "start")
        sensor.field_ts["pv_inverter_connected"] = 99999
        sensor.pv_inverter_connected = False
        off = compute_decision(self.config(), sensor, box, self.run_state(now=100000))
        self.assertNotEqual(off.action, "start")
        sensor.pv_inverter_connected = True
        sensor.field_ts["pv_battery_soc_pct"] = 100000 - 25 * 3600
        expired = compute_decision(self.config(), sensor, box, self.run_state(now=100000))
        self.assertFalse(expired.details["renewable_battery_ready"])
        self.assertNotEqual(expired.action, "start")

    def test_solarman_connection_loss_stops_battery_only_but_not_grid_boost(self):
        stamps = {name: 1000 for name in CRITICAL_SENSOR_FIELDS}
        stamps.update(ev_soc_pct=1000, pv_battery_soc_pct=1000,
                      pv_inverter_connected=1000)
        sensor = self.sensor(ev_soc_pct=50, pv_battery_soc_pct=65,
                             pv_power_w=0, grid_total_w=0, import_total_w=0,
                             l1_current_a=11, l1_power_w=2000,
                             field_ts=stamps)
        for connected, stamp in ((False, 1000), (True, 800)):
            with self.subTest(connected=connected, stamp=stamp):
                sensor.pv_inverter_connected = connected
                sensor.field_ts["pv_inverter_connected"] = stamp
                renewable = compute_decision(self.config(), sensor,
                                             self.box(), self.run_state())
                self.assertEqual((renewable.action, renewable.reason),
                                 ("stop", "ev_renewable_source_unavailable"))
                self.assertFalse(renewable.details["renewable_battery_ready"])
                sensor.ev_soc_pct = 21
                sensor.grid_total_w = 3200
                sensor.import_total_w = 3200
                boosted = compute_decision(self.config(), sensor,
                                           self.box(), self.run_state())
                self.assertTrue(boosted.details["ev_grid_boost_active"])
                self.assertEqual(boosted.action, "set_current")
                self.assertGreater(boosted.target_amps, 12)
                sensor.ev_soc_pct = 50
                sensor.grid_total_w = 0
                sensor.import_total_w = 0

    def test_native_sdm_keeps_authority_when_ha_merges_optional_soc(self):
        self.assertEqual(HAProvider.ENTITY_MAP["binary_sensor.inverter_connection"],
                         "pv_inverter_connected")
        direct = self.sensor(source="esphome", ev_soc_pct=None,
                             pv_battery_soc_pct=None, pv_inverter_connected=None,
                             field_ts={name: 1000 for name in CRITICAL_SENSOR_FIELDS})
        ha = self.sensor(source="ha", ts=999, ev_soc_pct=21,
                         pv_battery_soc_pct=65, pv_inverter_connected=True,
                         field_ts={**{name: 999 for name in CRITICAL_SENSOR_FIELDS},
                                   "ev_soc_pct": 995,
                                   "pv_battery_soc_pct": 100,
                                   "pv_inverter_connected": 1000})
        with patch("evcharge_smart._now", return_value=1001):
            selected = ProviderChain([FixedProvider("esphome", direct),
                                      FixedProvider("ha", ha)]).read_snapshot(self.config())
        self.assertEqual(selected.source, "esphome")
        self.assertEqual(selected.grid_total_w, direct.grid_total_w)
        self.assertTrue(all(selected.measurement_ts(name) == 1000
                            for name in CRITICAL_SENSOR_FIELDS))
        self.assertEqual(selected.measurement_ts("ev_soc_pct"), 995)
        self.assertEqual(selected.measurement_ts("pv_battery_soc_pct"), 100)
        self.assertIs(selected.pv_inverter_connected, True)
        self.assertEqual(selected.measurement_ts("pv_inverter_connected"), 1000)

    def test_ha_solarman_connection_is_parsed_as_bool_with_report_timestamp(self):
        from unittest.mock import MagicMock
        reported = datetime.fromtimestamp(1000, timezone.utc).isoformat()
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps([
            {"entity_id":"binary_sensor.inverter_connection",
             "state":"on", "last_reported":reported}
        ]).encode()
        with patch.dict("os.environ", {"HA_URL":"http://ha.invalid", "HA_TOKEN":"test-only"}), \
                patch("evcharge_smart.urlopen", return_value=response), \
                patch("evcharge_smart._now", return_value=1001):
            snapshot = HAProvider().read_snapshot(self.config())
        self.assertIs(snapshot.pv_inverter_connected, True)
        self.assertEqual(snapshot.measurement_ts("pv_inverter_connected"), 1000)

    def test_sdm_age_15s_and_missing_values_stop_even_at_high_current(self):
        config = self.config(sensor_stale_s=60)
        with TemporaryDirectory() as directory:
            controller = SmartController(Path(directory)/"config.yaml")
            controller.config = config
            self.assertEqual(controller._safety_config().sensor_stale_s, 15)
        high_current = self.box(setpoint_a=32, instant_current_a=30,
                                ev_power_w=6600, raw={"operational_source":"kitcom_usb",
                                  "kitcom":{"ts":1000,"values":{"cc":"32"}}})
        fresh = compute_decision(self.config(), self.sensor(ts=986.1),
                                 high_current, self.run_state())
        self.assertNotEqual(fresh.reason, "sensor_stale_stop")
        stale = compute_decision(self.config(), self.sensor(ts=985.9),
                                 high_current, self.run_state())
        self.assertEqual((stale.action, stale.reason), ("stop", "sensor_stale_stop"))
        misleading_latest = self.sensor(ts=1001, field_ts={
            name: 985.9 for name in CRITICAL_SENSOR_FIELDS})
        last_value = compute_decision(self.config(), misleading_latest,
                                      high_current, self.run_state())
        self.assertEqual((last_value.action, last_value.reason),
                         ("stop", "sensor_stale_stop"))
        one_old_phase = self.sensor(ts=1001, field_ts={
            **{name: 1000 for name in CRITICAL_SENSOR_FIELDS}, "l1_power_w": 985.9})
        one_old = compute_decision(self.config(), one_old_phase,
                                   high_current, self.run_state())
        self.assertEqual((one_old.action, one_old.reason),
                         ("stop", "sensor_stale_stop"))
        missing = compute_decision(self.config(),
                                   self.sensor(grid_total_w=None),
                                   high_current, self.run_state())
        self.assertEqual((missing.action, missing.reason), ("stop", "sensor_stale_stop"))

    def test_explicit_grid_policy_is_never_overridden(self):
        decision = compute_decision(self.config(grid_charge_enabled=True, grid_target_w=5000),
                                    self.sensor(), self.box(), self.run_state())
        self.assertFalse(decision.details["ev_grid_boost_active"])
        self.assertEqual(decision.details["effective_grid_target_w"], 5000)

    def test_other_modes_do_not_get_boost(self):
        for mode in ("manual", "off", "safe", "ha_primary"):
            with self.subTest(mode=mode):
                decision = compute_decision(self.config(mode=mode), self.sensor(),
                                            self.box(), self.run_state(effective_mode=mode))
                self.assertNotEqual(decision.action, "set_current")

    def test_boost_keeps_stale_and_hard_guards(self):
        for measurement, expected in (
            ({"ts":980}, "sensor_stale"),
            ({"grid_total_w":6700,"import_total_w":6700}, "hard_limit"),
            ({"l1_current_a":29}, "hard_limit"),
            ({"l1_power_w":6300}, "hard_limit"),
        ):
            with self.subTest(measurement=measurement):
                decision = compute_decision(self.config(), self.sensor(**measurement),
                                            self.box(), self.run_state())
                self.assertIn(decision.action, ("stop", "set_current"))
                self.assertEqual(decision.safety_state, expected)
                self.assertFalse(decision.may_increase)

    def test_budget_and_soft_limit_bound_requested_current(self):
        decision = compute_decision(self.config(ev_grid_boost_target_w=9000),
                                    self.sensor(), self.box(), self.run_state())
        self.assertEqual(decision.details["effective_grid_target_w"], 6000)
        self.assertLessEqual(decision.target_amps, 22)
        with TemporaryDirectory() as directory, patch("evcharge_smart._now",return_value=1001):
            controller = SmartController(Path(directory)/"config.yaml")
            controller.config = self.config()
            controller.last_sensor = self.sensor()
            controller.last_wallbox = self.box()
            controller._last_current_attempt_ts = 990
            self.assertIsNone(controller.validate_current_admission(decision.target_amps))
            self.assertIsNotNone(controller.validate_current_admission(32))

    def test_stability_windows_follow_effective_target_then_reset_at_threshold(self):
        with TemporaryDirectory() as directory:
            controller = SmartController(Path(directory)/"config.yaml")
            cfg = self.config()
            sensor = self.sensor()
            controller._update_stability(1001, cfg, sensor, self.box())
            self.assertIsNone(controller.import_condition_since)
            self.assertIsNone(controller.below_min_condition_since)
            sensor.ev_soc_pct = 50
            controller._update_stability(1002, cfg, sensor, self.box())
            self.assertEqual(controller.import_condition_since, 1002)
            self.assertEqual(controller.below_min_condition_since, 1002)

    def test_threshold_persists_and_is_exposed_in_status_without_wallbox_write(self):
        from evcharge_smart import load_config
        with TemporaryDirectory() as directory:
            sender = Mock(side_effect=AssertionError("configuration must not actuate"))
            path = Path(directory)/"config.yaml"
            controller = SmartController(path, kitcom_current_sender=sender,
                                         kitcom_authorization_sender=sender)
            controller.update_config({"ev_grid_boost_until_soc_pct":50.1})
            self.assertEqual(load_config(path).ev_grid_boost_until_soc_pct,50.1)
            self.assertEqual(controller.status()["control_config"]["ev_grid_boost_until_soc_pct"],50.1)
            sender.assert_not_called()


class CompensationLossTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        clock = patch("evcharge_smart._now", return_value=1001)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.auth = Mock(return_value=(200, {"ok": True}))
        self.controller = SmartController(Path(temp.name) / "control.yaml", kitcom_authorization_sender=self.auth)
        self.controller._append_control_log = Mock()
        self.config = ControlConfig(mode="raspi_auto", min_amps=12, max_amps=32, kitcom_current_command="CC",
                                    grid_target_w=-100, ev_grid_boost_until_soc_pct=55,
                                    l1_current_soft_a=24, l1_current_hard_a=28, l1_power_soft_w=5400,
                                    l1_power_hard_w=6200, contract_soft_w=6000, contract_hard_w=6600)
        self.controller.config = self.config
        self.box = self.controller.last_wallbox = self.reading()
        self.sample = self.controller.last_sensor = sensors(
            source="esphome", ts=1000, l1_voltage_v=220, l1_current_a=20, l1_power_w=4400,
            l2_power_w=-3000, l3_power_w=100, grid_total_w=1500, import_total_w=1500, export_total_w=0,
            ev_soc_pct=45, pv_battery_soc_pct=30, pv_inverter_connected=True, pv_battery_power_w=9600)

    @staticmethod
    def reading(cc=32, draw=31.5, state="E", ts=1000):
        return WallboxSnapshot.from_kitcom(
            {"ok": True, "ts": ts, "values": {"state": state, "cc": str(cc), "cci": str(draw)}}, 220)

    def decide(self, **kw):
        return compute_decision(self.config, self.sample, self.box, runtime(now=self.clock.return_value, **kw))

    def test_exposure_stop_before_low_soc_hold_in_all_modes(self):
        for mode in ("raspi_auto", "manual", "ha_primary", "off"):
            with self.subTest(mode=mode):
                d = self.decide(effective_mode=mode, actuation_guard_active=True, manual_override_active=True)
                self.assertEqual((d.action, d.source, d.reason), ("stop", "SAFETY", "compensation_loss_stop"))
                self.assertEqual(d.details["compensation_loss_w"], 9600)
                self.assertEqual(d.details["compensation_ceiling_a"], 8)
                self.assertFalse(d.may_increase)

    def test_sdm_only_with_ha_down_or_old_dc_keeps_phase_reserve_even_on_mixed_scan(self):
        self.sample.pv_battery_soc_pct = self.sample.pv_inverter_connected = None
        self.sample.field_ts = {k: 1000 for k in (*CRITICAL_SENSOR_FIELDS, "l2_power_w", "l3_power_w")}
        for stamp in (None, 969, 1100):
            self.sample.field_ts["pv_battery_power_w"] = stamp
            self.sample.l1_power_w = 4550
            d = self.decide()
            self.assertEqual(d.action, "stop")
            self.assertEqual(d.details["compensation_loss_w"], 9000)
            self.assertEqual(d.details["compensation_ceiling_a"], 11)

    def test_active_boost_with_healthy_bank_preserved_but_low_cell_overrides_high_soc(self):
        self.sample.pv_battery_soc_pct = 75
        self.assertEqual(self.decide().action, "noop")
        self.sample.pv_battery_warning = "pv_pack_3_min_cell_v"
        self.assertEqual(self.decide().reason, "compensation_loss_stop")
        self.controller._supervise_once()
        self.auth.assert_called_once_with(False, "SAFETY", "compensation_loss_stop")
        self.assertIsNotNone(self.controller._restart_gate)

    def test_preventive_reduction_before_alarm_and_no_second_start_or_stop_on_same_scan(self):
        self.sample.pv_battery_soc_pct = 35
        self.sample.pv_battery_power_w = 8800
        self.sample.grid_total_w = self.sample.import_total_w = 0
        self.sample.l1_power_w, self.sample.l1_current_a = 4400, 20
        self.sample.l2_power_w, self.sample.l3_power_w = -2800, -1600
        d = self.decide(actuation_guard_active=True)
        self.assertEqual((d.action, d.source, d.target_amps), ("set_current", "SAFETY", 18))
        self.assertFalse(d.may_increase)
        c = self.controller
        c._wallbox_snapshot = Mock(return_value=self.box)
        c._read_sensor_once = Mock(return_value=self.sample)
        def reduce(amps, command, source, reason):
            self.assertEqual((amps, source, reason), (18, "SAFETY", "compensation_loss_reduce"))
            c.note_current_wire_attempt()
            c._supervise_once()
            return 200, {"ok": True, "after": self.reading(18, 17, ts=1001).raw["kitcom"]}
        c.kitcom_current_sender = Mock(side_effect=reduce)
        c._tick()
        c.kitcom_current_sender.assert_called_once()
        c._supervise_once()
        self.auth.assert_not_called()
        c.last_sensor.grid_total_w = 6600
        c._supervise_once()
        self.auth.assert_called_once_with(False, "SAFETY", "hard_limit_stop")

    def test_no_credit_for_stale_prewrite_or_unknown_cci(self):
        for box, last_write in [(self.reading(ts=984), 0), (self.reading(), 1000), (self.reading(draw=""), 0)]:
            self.box = box
            self.assertEqual(self.decide(last_current_attempt_ts=last_write).action, "stop")

    def test_l1_alone_limits_and_below_minimum_stops(self):
        s = self.sample
        s.pv_battery_power_w = 3600
        s.l2_power_w, s.l3_power_w = -1200, -1200
        s.l1_power_w, s.l1_current_a = 4100, 19.2
        s.grid_total_w = s.import_total_w = 1700
        self.box = self.reading(21, 20)
        d = self.decide()
        self.assertEqual(d.reason, "compensation_loss_reduce")
        self.assertEqual(d.target_amps, 19)
        self.box = self.reading(12, 12)
        self.assertEqual(self.decide().reason, "compensation_loss_stop")

    def test_boost_in_bypass_without_support_and_ordinary_grid_ramp(self):
        s = self.sample
        s.grid_total_w = s.import_total_w = 5740
        s.l1_power_w, s.l1_current_a, s.l1_voltage_v = 4100, 19, 220
        s.l2_power_w, s.l3_power_w = 1100, 540
        s.pv_battery_power_w, s.pv_battery_soc_pct = 0, 21
        s.pv_battery_warning = "pv_pack_3_soc_pct"
        self.box = self.reading(17, 16.4)
        self.box.ev_power_w = 3608
        self.assertTrue(self.decide().details["ev_grid_boost_active"])
        self.assertEqual(self.decide().action, "noop")
        self.assertNotIn("compensation_loss_w", self.decide().details)
        self.controller._supervise_once()
        self.auth.assert_not_called()

    def test_block_start_and_final_admission_when_battery_drops_during_preparation(self):
        c = self.controller
        self.sample.l1_current_a, self.sample.l1_power_w = 7, 1400
        self.sample.l2_power_w, self.sample.l3_power_w = 60, 40
        self.box = self.reading(12, 0, "B")
        self.assertEqual(self.decide().reason, "compensation_waiting_headroom")
        self.assertFalse(c._restart_headroom_ok(self.config, self.sample, 12))
        self.assertEqual(c.validate_current_admission(12, start_when_idle=True,
                         wallbox=self.box)["safety_state"], "compensation_loss")
        self.sample.pv_battery_soc_pct = 55
        self.assertEqual(self.decide().action, "start")
        def sender(*args):
            self.sample.pv_battery_soc_pct = 35
            return 200, {"ok": True}
        c.kitcom_current_sender = sender
        result = c.apply_current(12, "start", "HA", observation=self.box)
        self.assertFalse(result["ok"])
        self.assertIn("inverter", result["error"])
        self.auth.assert_not_called()

    def test_sudden_support_loss_at_high_soc_between_ticks_and_failed_stop_retry(self):
        c = self.controller
        self.sample.pv_battery_soc_pct = 75
        c._supervise_once()
        self.auth.assert_not_called()
        self.clock.return_value = 1006
        c.last_sensor = sensors(ts=1005, grid_total_w=6150, l1_current_a=23, l1_power_w=5200,
                                l2_power_w=600, l3_power_w=350, pv_battery_power_w=0, pv_battery_soc_pct=75,
                                pv_inverter_connected=True)
        self.auth.side_effect = [(503, {"ok": False}), (200, {"ok": True})]
        c._supervise_once()
        self.auth.assert_called_once_with(False, "SAFETY", "compensation_loss_stop")
        c._supervise_once()
        self.assertEqual(self.auth.call_count, 1)
        c._supervisor_attempt_mono -= 3
        c._supervise_once()
        self.assertEqual(self.auth.call_count, 2)
        self.assertTrue(c._supervisor_stop_ok)

    def test_ramp_without_loss_is_not_a_collapse(self):
        self.sample.pv_battery_soc_pct = 75
        self.controller._supervise_once()
        self.controller.last_sensor = sensors(ts=1001, grid_total_w=6090, l1_power_w=5530, l1_current_a=25,
                                              l2_power_w=-3000, l3_power_w=3560, pv_battery_soc_pct=75,
                                              pv_battery_power_w=9600, pv_inverter_connected=True)
        self.controller._supervise_once()
        self.auth.assert_not_called()

    def test_pack_mapping_rejects_unknown_signals_and_duplicate_sources(self):
        path = self.controller.config_path.parent / "entities.json"
        for fields in ({"pv_pack_5_soc_pct": "sensor.extra"},
                       {"pv_pack_1_fault_status": "sensor.unclassified"},
                       {"pv_pack_1_soc_pct": "sensor.level", "pv_pack_2_soc_pct": "sensor.level"}):
            with self.subTest(fields=fields):
                path.write_text(json.dumps({"sensors": fields}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    read_entity_mapping(str(path))

    def test_only_mapped_recent_numeric_pack_warnings_are_used(self):
        from unittest.mock import MagicMock
        self.clock.return_value = 100000
        recent = datetime.fromtimestamp(99995, timezone.utc).isoformat()
        old = datetime.fromtimestamp(10000, timezone.utc).isoformat()
        future = datetime.fromtimestamp(100030, timezone.utc).isoformat()
        key = "pv_pack_1_min_cell_v"
        provider = HAProvider({key: "sensor.cell"})
        for value, stamp, expected in [("3.00", recent, key), ("3.01", recent, None),
                                       ("2.97", old, None), ("2.97", future, None),
                                       ("unavailable", recent, None), ("2.97", None, None)]:
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps([
                {"entity_id": "sensor.cell", "state": value, "last_reported": stamp},
                {"entity_id": "sensor.unmapped_cell", "state": "2.5", "last_reported": recent},
            ]).encode()
            with self.subTest(value=value, stamp=stamp), patch.dict("os.environ", {
                    "HA_URL": "http://ha.invalid", "HA_TOKEN": "test-only"
            }), patch("evcharge_smart.urlopen", return_value=response):
                sample = provider.read_snapshot(self.config)
                self.assertTrue(sample.ok)
                self.assertEqual(sample.pv_battery_warning, expected)

    def test_ha_merge_retains_real_battery_report_times_and_native_grid(self):
        from unittest.mock import MagicMock
        reported = datetime.fromtimestamp(995, timezone.utc).isoformat()
        response = MagicMock()
        for key, value in [("pv_pack_3_warning_flags", 32768), ("pv_pack_2_min_cell_v", 2.98),
                           ("pv_pack_4_soc_pct", 0), ("pv_pack_1_protect_flags", 1)]:
            name = "sensor.example_pack_status"
            mapping = self.controller.config_path.parent / "entities.json"
            mapping.write_text(json.dumps({"sensors": {
                key: name, "pv_battery_power_w": "sensor.example_discharge"
            }}), encoding="utf-8")
            provider = HAProvider(read_entity_mapping(str(mapping))["sensors"])
            response.__enter__.return_value.read.return_value = json.dumps([
                {"entity_id": name, "state": str(value), "last_reported": reported},
                {"entity_id": "sensor.example_discharge", "state": "9600", "last_reported": reported},
                {"entity_id": "sensor.example_grid", "state": "50000", "last_reported": reported},
            ]).encode()
            self.sample.pv_battery_power_w = None
            self.sample.pv_battery_soc_pct = 71
            self.sample.field_ts = {k: 1000 for k in (*CRITICAL_SENSOR_FIELDS, "pv_battery_soc_pct", "pv_inverter_connected")}
            with patch.dict("os.environ", {"HA_URL": "http://ha.invalid", "HA_TOKEN": "test-only"}), \
                    patch("evcharge_smart.urlopen", return_value=response):
                merged = ProviderChain([FixedProvider("esphome", self.sample), provider]).read_snapshot(self.config)
            self.assertEqual(merged.pv_battery_warning, key)
            self.assertEqual(merged.measurement_ts("pv_battery_warning"), 995)
            self.assertEqual(merged.measurement_ts("pv_battery_power_w"), 995)
            self.assertEqual((merged.ts, merged.grid_total_w), (1000, 1500))
            self.assertEqual(compute_decision(self.config, merged, self.box, runtime(now=1001)).action, "stop")

    def test_in_flight_authorization_reports_progress_without_faking_connectivity(self):
        c = self.controller
        self.sample.l1_current_a, self.sample.l1_power_w = 7, 1400
        self.sample.pv_battery_soc_pct = 70
        c.kitcom_current_sender = Mock(return_value=(200, {"ok": True}))
        def authorize(*args):
            status = c.status()
            self.assertFalse(status["wallbox_operational"])
            self.assertTrue(status["kitcom_stale"])
            self.assertEqual(status["target_reason"], "actuation_in_progress")
            self.assertIsNone(status["wallbox"]["instant_current_a"])
            return 503, {"ok": False}
        c.kitcom_authorization_sender = authorize
        self.assertFalse(c.apply_current(12, "test", "MANUAL", observation=self.reading(12, 0, "B"))["ok"])
        c.kitcom_current_sender.assert_called_once()
        self.assertEqual(c.status()["target_reason"], "wallbox_offline")

    def test_rs485_cap_alone_is_never_used_for_a_preventive_current_write(self):
        self.sample.pv_battery_power_w = 7400
        self.box.raw = {"operational_source": "rs485_modbus", "rs485": {"ts": 1000, "ok": True}}
        d = self.decide(control_setpoint_a=32)
        self.assertEqual((d.action, d.reason), ("stop", "compensation_loss_stop"))

    def test_failed_preventive_reduction_revokes_authorization_and_blocks_restart(self):
        c = self.controller
        self.sample.pv_battery_power_w = 8000
        self.sample.l2_power_w, self.sample.l3_power_w = -2000, -900
        self.assertEqual(self.decide().reason, "compensation_loss_reduce")
        c._wallbox_snapshot = Mock(return_value=self.box)
        c._read_sensor_once = Mock(return_value=self.sample)
        c.kitcom_current_sender = Mock(return_value=(503, {"ok": False}))
        c._tick()
        self.auth.assert_called_once_with(False, "SAFETY", "compensation_loss_stop")
        self.assertEqual(c._restart_gate.reason, "compensation_loss_stop")

    def test_atomic_native_sample_does_not_refresh_ha_discharge(self):
        self.sample.pv_battery_power_w = None
        mirror = sensors(ts=900, pv_battery_power_w=9600)
        selected = ProviderChain([FixedProvider("esphome", self.sample),
                                  FixedProvider("ha", mirror)]).read_snapshot(self.config)
        self.assertEqual(selected.measurement_ts("pv_battery_power_w"), 900)
        self.assertEqual(selected.measurement_ts("grid_total_w"), 1000)
        d = compute_decision(self.config, selected, self.box, runtime(now=1001))
        self.assertEqual(d.details["compensation_loss_w"], 9000)

    def test_exposed_inverter_stop_is_independent_of_usb_poll_and_never_uses_ha_grid(self):
        c = self.controller
        c.last_wallbox = WallboxSnapshot()
        c.wallbox_reader = Mock(side_effect=AssertionError("watchdog cannot poll"))
        c._supervise_once()
        self.auth.assert_called_once_with(False, "SAFETY", "compensation_loss_stop")
        c.wallbox_reader.assert_not_called()

    def test_waiting_charge_recovers_only_after_stable_uncompensated_headroom(self):
        c = self.controller
        c.stop_charging("SAFETY", "compensation_loss_stop")
        self.config.start_export_stable_s = 5
        with patch("evcharge_smart.time.monotonic", return_value=c._restart_gate.until_mono + 1) as mono:
            self.clock.return_value = self.sample.ts = 1200
            c._publish_sensor(self.sample)
            self.assertIsNotNone(c._restart_block(12))
            for stamp in (1205, 1210):
                self.clock.return_value = stamp
                mono.return_value += 5
                c._publish_sensor(sensors(ts=stamp, grid_total_w=1500, l1_power_w=1100, l1_current_a=5,
                                           l2_power_w=300, l3_power_w=100, pv_battery_power_w=0,
                                           pv_battery_soc_pct=21))
                if stamp == 1205:
                    self.assertIsNotNone(c._restart_block(12))
            self.assertIsNone(c._restart_block(12))


class NativeTransportAndSolarFetchTests(unittest.TestCase):
    def test_default_and_loaded_configuration_select_only_native_kitcom(self):
        from evcharge_smart import ACTUATION_BACKENDS, config_from_mapping
        self.assertEqual(ACTUATION_BACKENDS, {"kitcom_usb"})
        self.assertEqual(ControlConfig().actuation_backend, "kitcom_usb")
        self.assertEqual(config_from_mapping({"actuation_backend": "retired_transport"}).actuation_backend, "kitcom_usb")

    def test_missing_native_authorization_cannot_report_a_successful_stop(self):
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml")
            controller._append_control_log = Mock()
            result = controller.stop_charging("SAFETY", "sensor_stale_stop")
        self.assertFalse(result["ok"])
        self.assertIn("KitCom authorization sender", result["error"])
        self.assertIsNotNone(controller._restart_gate)

    def test_solar_snapshot_fetches_small_whitelist_and_preserves_numeric_fallbacks(self):
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml")
            controller.status = Mock(return_value={
                "sensors": {"l1_voltage_v": 230, "import_total_w": 600,
                    "export_total_w": 0, "pv_battery_power_w": -900},
                "wallbox": {"ev_power_w": 2500}, "target_amps": 12,
            })
            controller._ha_api_json = Mock(return_value=[
                {"entity_id": "sensor.pv_total_power", "state": "unavailable"},
                {"entity_id": "sensor.inverter_pv_power", "state": "1250"},
                {"entity_id": "sensor.evcharge_total_consumption", "state": "3300"},
                {"entity_id": "sensor.evcharge_wallbox_power", "state": "2550", "reported": time.time()},
            ])
            result = controller.solar_follow_snapshot()
        call = controller._ha_api_json.call_args
        self.assertEqual(call.args, ("/api/template",))
        template = call.kwargs["payload"]["template"]
        for entity_ids in SOLAR_FOLLOW_STATE_ENTITIES.values():
            for entity_id in entity_ids:
                self.assertIn(json.dumps(entity_id), template)
        self.assertNotIn("states.sensor", template)
        self.assertEqual(result["source"], "ha")
        self.assertEqual(result["values"]["pv_w"], 1250)
        self.assertEqual(result["values"]["wallbox_power_w"], 2550)
        self.assertEqual(result["values"]["battery_charge_w"], 900)
        self.assertEqual(result["values"]["grid_import_w"], 600)
        self.assertEqual(result["values"]["target_power_w"], 2760)

    def test_stale_wallbox_power_cannot_survive_a_slow_solar_template(self):
        with TemporaryDirectory() as tmp, patch("evcharge_smart._now", return_value=2000):
            controller = SmartController(Path(tmp) / "config.yaml")
            for stamp in (None, 1969, 2001):
                for actual in (None, 0, 1720):
                    with self.subTest(stamp=stamp, actual=actual):
                        controller.status = Mock(side_effect=[
                            {"wallbox": {"ev_power_w": 3200, "instant_current_a": 14}},
                            {"wallbox": {"ev_power_w": actual}},
                        ])
                        controller._ha_api_json = Mock(return_value=[{
                            "entity_id": "sensor.evcharge_wallbox_power",
                            "reported": stamp, "state": "5100",
                        }])
                        result = controller.solar_follow_snapshot()
                        self.assertEqual(result["values"]["wallbox_power_w"], actual)
                        self.assertNotIn("wallbox_power_w", result["entities"])

    def test_template_failure_preserves_control_only_solar_snapshot(self):
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml")
            controller.status = Mock(return_value={"sensors": {"import_total_w": 500,
                "export_total_w": 0, "pv_battery_power_w": 800}, "wallbox": {"ev_power_w": 2500}})
            controller._ha_api_json = Mock(side_effect=TimeoutError("optional template request timed out"))
            result = controller.solar_follow_snapshot()
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "control_fallback")
        self.assertEqual(result["values"]["wallbox_power_w"], 2500)
        self.assertEqual(result["values"]["battery_discharge_w"], 800)

    def test_json_helper_posts_template_but_keeps_get_for_history(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b"[]"
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml")
            with patch.dict("os.environ", {"HA_URL": "http://ha.invalid", "HA_TOKEN": "unit-test-only"}), \
                    patch("evcharge_smart.urlopen", return_value=response) as opened:
                self.assertEqual(controller._ha_api_json("/api/template", payload={"template": "[]"}), [])
                posted = opened.call_args.args[0]
                self.assertEqual(posted.get_method(), "POST")
                self.assertEqual(json.loads(posted.data), {"template": "[]"})
                self.assertEqual(posted.get_header("Content-type"), "application/json")
                controller._ha_api_json("/api/history/period/test", params={"filter_entity_id": "sensor.allowed"})
                history = opened.call_args.args[0]
                self.assertEqual(history.get_method(), "GET")
                self.assertIsNone(history.data)
                self.assertIn("filter_entity_id=sensor.allowed", history.full_url)

    def test_solar_history_still_uses_read_only_history_endpoint(self):
        with TemporaryDirectory() as tmp:
            controller = SmartController(Path(tmp) / "config.yaml")
            controller._ha_api_json = Mock(return_value=[])
            result = controller.solar_follow_history(hours=1)
        call = controller._ha_api_json.call_args
        self.assertTrue(call.args[0].startswith("/api/history/period/"))
        self.assertNotIn("payload", call.kwargs)
        self.assertEqual(result["source"], "ha_history")


if __name__ == "__main__":
    unittest.main()
