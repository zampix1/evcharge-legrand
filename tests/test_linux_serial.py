"""End-to-end monitor check over a private POSIX pseudo-terminal."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest


@unittest.skipUnless(sys.platform.startswith("linux") and importlib.util.find_spec("serial"),
                     "requires Linux PTY and pyserial")
class SimulatedStation(unittest.TestCase):
    def test_gateway_reads_only_queries_and_never_opens_real_hardware(self):
        import pty
        import select
        root = Path(__file__).resolve().parents[1] / "raspi-gateway"
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        observed = []
        done = threading.Event()

        def respond():
            pending = b""
            while not done.is_set():
                if not select.select([master], [], [], 0.1)[0]:
                    continue
                pending += os.read(master, 2048)
                while b"\r" in pending:
                    raw, pending = pending.split(b"\r", 1)
                    query = raw.decode("ascii").strip()
                    observed.append(query)
                    reply = {"RaspberryPiModeOK": "Device:Right", "State?": "State:B",
                             "CC?": "CC:8 CCI:0", "CCS?": "CCS:16", "CCEl?": "CCEl:16",
                             "FM?": "FM:5", "Initialized?": "Initialized:1"}.get(query, "OK")
                    os.write(master, (reply + "\r\n").encode("ascii"))

        thread = threading.Thread(target=respond, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(done.set)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        token = secrets.token_urlsafe(32)
        env = {"EVCHARGE_WEB_PASSWORD": secrets.token_urlsafe(32), "EVCHARGE_API_TOKEN": token,
               "EVCHARGE_KITCOM_PORT": os.ttyname(slave), "EVCHARGE_HTTP_PORT": str(port)}
        with tempfile.TemporaryDirectory() as tmp:
            process = subprocess.Popen([sys.executable, "-B", str(root / "evcharge_gateway.py"),
                                        "--web-root", str(root / "web"), "--kitcom-timeout", "0.06"],
                                       cwd=tmp, env=env, stdout=subprocess.DEVNULL)
            try:
                status = {}
                for _ in range(120):
                    self.assertIsNone(process.poll())
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    try:
                        connection.request("GET", "/api/control/status/compact",
                                           headers={"Authorization": "Bearer " + token})
                        response = connection.getresponse()
                        self.assertEqual(response.status, 200)
                        status = json.loads(response.read())
                        if status.get("wallbox_operational"):
                            break
                    except ConnectionRefusedError:
                        pass
                    finally:
                        connection.close()
                    time.sleep(0.1)
                self.assertEqual(status["wallbox"]["status"], "KitComState:B")
                self.assertEqual(status["wallbox"]["setpoint_a"], 8)
                self.assertFalse(status["kitcom_stale"])
                self.assertGreaterEqual(status["kitcom_age_s"], 0)
                self.assertLessEqual(status["kitcom_age_s"], 15)
                self.assertEqual(status["kitcom"]["freshness_s"], status["kitcom_age_s"])
                self.assertEqual(status["wallbox"]["instant_current_a"], 0)
                self.assertFalse(status["wallbox"]["charging"])
                self.assertTrue(status["wallbox"]["ev_connected"])
                self.assertEqual(status["safety_state"], "monitor_only")
                self.assertIn("CC?", observed)
                self.assertTrue(all(q.endswith("?") or q == "RaspberryPiModeOK" for q in observed))
            finally:
                process.terminate()
                process.wait(timeout=12)


if __name__ == "__main__":
    unittest.main()
