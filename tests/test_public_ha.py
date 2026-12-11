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
        self.assertIn("in attesa", session)
        self.assertNotIn("setpoint_a", session)
        self.assertNotIn("ev_charging", session)

    def test_optional_mapping_accepted_by_gateway(self):
        data = re.search(r"```json\n(.*?)```", self.guide, re.S).group(1)
        with patch.object(Path, "read_text", return_value=data):
            self.assertEqual(read_entity_mapping("example.json"), json.loads(data))


if __name__ == "__main__":
    unittest.main()
