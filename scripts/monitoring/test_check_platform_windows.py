"""Exercise the scheduled PowerShell monitor against a local synthetic server."""
import json
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT = Path(__file__).with_name("check-platform-windows.ps1")
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"


class Server(BaseHTTPRequestHandler):
    status = {"/api": 200, "/admin": 200, "/demo": 200}

    def do_GET(self):
        code = self.status.get(self.path, 404)
        self.send_response(code)
        self.send_header("Content-Type", "application/json" if self.path == "/api" else "text/html")
        self.end_headers()
        self.wfile.write(b'{"status":"healthy"}' if self.path == "/api" else b"fixture")

    def log_message(self, *args):
        pass


class MonitorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        Server.status = {"/api": 200, "/admin": 200, "/demo": 200}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def run_monitor(self, expected):
        base = f"http://127.0.0.1:{self.server.server_port}"
        run = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(SCRIPT), "-HealthUrl", base + "/api", "-AdminUrl", base + "/admin",
            "-DemoUrl", base + "/demo", "-StateDirectory", str(self.folder), "-NoNotification"],
            text=True, capture_output=True, timeout=40)
        self.assertEqual(run.returncode, expected, run.stdout + run.stderr)
        return json.loads((self.folder / "state.json").read_text(encoding="utf-8-sig"))

    def test_independent_failures_and_recovery(self):
        state = self.run_monitor(0)
        self.assertTrue(all(check["healthy"] for check in state["checks"].values()))
        Server.status["/demo"] = 503
        state = self.run_monitor(1)
        self.assertFalse(state["checks"]["demo"]["alerting"])
        state = self.run_monitor(1)
        self.assertTrue(state["checks"]["demo"]["alerting"])
        self.assertTrue(state["checks"]["api"]["healthy"])
        Server.status["/admin"] = 503
        self.run_monitor(1)
        state = self.run_monitor(1)
        self.assertTrue(state["checks"]["admin"]["alerting"])
        Server.status["/demo"] = 200
        state = self.run_monitor(1)
        self.assertFalse(state["checks"]["demo"]["alerting"])
        self.assertTrue(state["checks"]["admin"]["alerting"])
        Server.status["/admin"] = 200
        self.assertTrue(self.run_monitor(0)["healthy"])
        events = (self.folder / "events.log").read_text(encoding="utf-8-sig")
        self.assertEqual(len(events.splitlines()), 4)

    def test_legacy_api_counter_is_preserved(self):
        (self.folder / "state.json").write_text(json.dumps({"failures": 1, "alerting": False}), encoding="utf-8")
        Server.status["/api"] = 503
        state = self.run_monitor(1)
        self.assertTrue(state["checks"]["api"]["alerting"])
        self.assertTrue(state["checks"]["admin"]["healthy"])


if __name__ == "__main__":
    unittest.main()
