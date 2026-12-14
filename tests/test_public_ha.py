"""Offline checks for the optional HA package. No local secrets or HA server."""
from pathlib import Path
import json
import re
import sys
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
HA = ROOT / "home-assistant"
sys.path.insert(0, str(ROOT / "raspi-gateway"))
from evcharge_access import SOC_LIMITS
from evcharge_smart import read_entity_mapping


class PackageLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        if len(result) != len(node.value):
            raise ValueError(f"Duplicate YAML key at line {node.start_mark.line + 1}")
        return result


class SecretName(str):
    """The reference only. Never resolve a secret."""


PackageLoader.add_constructor("!secret", lambda loader, node: SecretName(loader.construct_scalar(node)))


def mappings(tree):
    if isinstance(tree, dict):
        yield tree
        for value in tree.values():
            yield from mappings(value)
    elif isinstance(tree, list):
        for value in tree:
            yield from mappings(value)


class PublicHomeAssistantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = (HA / "evcharge_smart_control.yaml").read_text(encoding="utf-8")
        cls.ui = (HA / "ev3_dashboard.yaml").read_text(encoding="utf-8")
        cls.guide = (HA / "README.md").read_text(encoding="utf-8")
        cls.package = yaml.load(cls.raw, Loader=PackageLoader)
        cls.dashboard = yaml.load(cls.ui, Loader=PackageLoader)

    def test_only_documented_authenticated_routes(self):
        urls = yaml.safe_load(re.search(r"```yaml\n(.*?)```", self.guide, re.S).group(1))
        self.assertEqual(urls.pop("evcharge_authorization"), "Bearer <EVCHARGE_API_TOKEN>")
        endpoints = {}
        for call in self.package["rest"] + list(self.package["rest_command"].values()):
            url = call.get("url", call.get("resource"))
            self.assertIsInstance(url, SecretName)
            auth = call["headers"]["Authorization"]
            self.assertIsInstance(auth, SecretName)
            self.assertEqual(auth, "evcharge_authorization")
            endpoints[urls[url].removeprefix("http://127.0.0.1:8080")] = call.get("method", "get")
        self.assertEqual(endpoints, {
            "/api/access": "get", "/api/control/status/compact": "get",
            "/api/control/mode": "post", "/api/control/target-current": "post",
            "/api/control/stop": "post", "/api/control/config": "post",
        })

    def test_native_dashboard_and_resolved_entities(self):
        self.assertNotIn("custom:", self.ui)
        self.assertNotIn("automation", self.package)
        self.assertNotRegex(self.raw + self.ui, r"(?i)https?://|/api/|notify\.|\bble\b")
        names = {f"{domain}.{key}" for domain in ("input_number", "script", "rest_command")
                 for key in self.package[domain]}
        names.update("sensor." + item["unique_id"] for item in mappings(self.package) if "unique_id" in item)
        refs = set(re.findall(r"\b(?:input_number|script|rest_command|sensor)\.evcharge_[a-z0-9_]+",
                              self.ui + self.raw))
        self.assertEqual(refs - names, set())
        actions = {item["perform_action"] for item in mappings(self.dashboard) if "perform_action" in item}
        self.assertEqual(actions, {"script.evcharge_stop", "script.evcharge_command"})

    def test_operations_match_gateway_limits(self):
        cmd = self.package["script"]["evcharge_command"]
        options = set(cmd["fields"]["operation"]["selector"]["select"]["options"])
        self.assertEqual(options, {item["operation"] for item in mappings(self.dashboard) if "operation" in item})
        fields = cmd["sequence"][0]["variables"]["settings"]
        self.assertEqual(options, set(fields) | {"auto", "manual"})
        self.assertEqual(set(fields.values()), set(SOC_LIMITS))
        for operation, name in fields.items():
            helper = self.package["input_number"]["evcharge_" + operation]
            self.assertEqual((helper["min"], helper["max"]), SOC_LIMITS[name])
        current = self.package["input_number"]["evcharge_manual_amps"]
        self.assertEqual((current["min"], current["max"], current["step"]), (8, 32, 1))

    def test_stop_and_acknowledgements(self):
        stop = self.package["script"]["evcharge_stop"]["sequence"]
        self.assertEqual([x["action"] for x in stop if x.get("action", "").startswith("rest_command.")],
                         ["rest_command.evcharge_stop"])
        self.assertNotIn("sensor.evcharge_access", str(stop))
        for call in mappings(self.package["script"]):
            if call.get("action", "").startswith("rest_command."):
                var = call["response_variable"]
                self.assertIn(f"{var}.status != 200", self.raw)
                self.assertIn(f"{var}.content.get('ok') is not true", self.raw)

    def test_session_requires_actual_current(self):
        session = self.package["template"][0]["sensor"][0]["state"]
        self.assertIn("instant_current_a", session)
        self.assertIn("ev_power_w", session)
        self.assertIn("wallbox_operational", session)
        self.assertIn("Assorbimento non verificato", session)
        self.assertNotIn("float(0)", session)
        self.assertIn("sensor.evcharge_power", self.ui)
        self.assertIn("in attesa", session)
        self.assertNotIn("setpoint_a", session)
        self.assertNotIn("ev_charging", session)

    def test_pending_authorization_changes_only_session_label(self):
        attrs = self.package["rest"][0]["sensor"][0]["json_attributes"]
        self.assertTrue({"wallbox_operational", "target_reason", "safety_state"} <= set(attrs))
        signals = {item["unique_id"]: item for item in self.package["template"][0]["sensor"]}
        session = signals["evcharge_session"]["state"]
        prompt = session[:session.index("Avvio in corso")]
        self.assertIn("state_attr(g, 'wallbox_operational') is false", prompt)
        self.assertIn("and state_attr(g, 'target_reason') == 'actuation_in_progress'", prompt)
        self.assertIn("and state_attr(g, 'safety_state') == 'cooldown'", prompt)
        self.assertNotIn("Lettura wallbox non aggiornata", prompt)
        for key in ("evcharge_current", "evcharge_power"):
            self.assertNotIn("actuation_in_progress", str(signals[key]))

    def test_local_readings_and_manual_start_require_current_telemetry(self):
        attrs = self.package["rest"][0]["sensor"][0]["json_attributes"]
        self.assertTrue({"kitcom_age_s", "kitcom_stale", "rs485_age_s"} <= set(attrs))
        signals = {item["unique_id"]: item for item in self.package["template"][0]["sensor"]}
        for signal in ("evcharge_session", "evcharge_current", "evcharge_power"):
            check = signals[signal]["state" if signal == "evcharge_session" else "availability"]
            self.assertIn("'rs485_age_s' if rs else 'kitcom_age_s'", check)
            self.assertIn("0 <= age | float(-1) <= 15", check)
            self.assertIn("'kitcom_stale') is false", check)
        self.assertIn("Lettura wallbox non aggiornata", signals["evcharge_session"]["state"])
        self.assertIn("Lettura KitCom", self.ui)
        self.assertIn("if fresh and w.get('connected')", self.ui)
        manual = self.package["script"]["evcharge_command"]["sequence"][2]["choose"][0]["sequence"]
        self.assertIn("'kitcom_stale') is false", manual[0]["if"])
        self.assertIn("== 'kitcom_usb'", manual[0]["if"])
        self.assertNotIn("kitcom_stale", str(self.package["script"]["evcharge_stop"]))

    def test_manual_target_uses_only_the_newly_confirmed_session(self):
        manual = self.package["script"]["evcharge_command"]["sequence"][2]["choose"][0]["sequence"]
        self.assertEqual(manual[1]["action"], "rest_command.evcharge_mode")
        self.assertEqual(manual[1]["response_variable"], "mode_reply")
        guard, target, _ = manual[3]["then"]
        self.assertIn("manual_session", guard["if"])
        self.assertIn("script.evcharge_stop", guard["if"])
        self.assertTrue(guard["then"][0]["error"])
        self.assertEqual(target["action"], "rest_command.evcharge_target")
        self.assertEqual(target["data"]["manual_session"], "{{ mode_reply.content['manual_session'] }}")
        self.assertIn('"manual_session": manual_session', self.package["rest_command"]["evcharge_target"]["payload"])
        self.assertNotIn("manual_session", self.ui)
        self.assertNotIn("manual_session", self.package["rest"][0]["sensor"][0]["json_attributes"])
        self.assertNotIn("manual_session", self.package["rest_command"]["evcharge_stop"]["payload"])

    def test_pause_warning_is_not_lost_on_a_successful_stop(self):
        attrs = self.package["rest"][0]["sensor"][0]["json_attributes"]
        self.assertTrue({"pause_persisted", "pause_warning"} <= set(attrs))
        stop = self.package["script"]["evcharge_stop"]["sequence"]
        self.assertEqual(stop[1]["response_variable"], "reply")
        for field in ("warning", "pause_warning", "pause_persisted"):
            self.assertIn(f"reply.content.get('{field}')", stop[2]["if"])
        create = stop[2]["then"][0]
        dismiss = stop[2]["else"][0]
        self.assertEqual(create["action"], "persistent_notification.create")
        self.assertIn("pause_persisted') is true", dismiss["if"])
        self.assertEqual(dismiss["then"][0]["action"], "persistent_notification.dismiss")
        self.assertEqual(create["data"]["notification_id"], dismiss["then"][0]["data"]["notification_id"])
        self.assertIn("Pausa non salvata", self.ui)
        self.assertIn("monitor_only", self.ui)
        self.assertIn("Stop richiede solo l’arresto", self.ui)

    def test_optional_mapping_accepted_by_gateway(self):
        data = re.search(r"```json\n(.*?)```", self.guide, re.S).group(1)
        with patch.object(Path, "read_text", return_value=data):
            self.assertEqual(read_entity_mapping("example.json"), json.loads(data))


if __name__ == "__main__":
    unittest.main()
