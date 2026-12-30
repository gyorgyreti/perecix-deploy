import unittest
from pathlib import Path

from deploy.monitor import monitor, page


class MonitorTests(unittest.TestCase):
    def test_only_latest_public_fields(self):
        run = {
            "repo": "perecix-safe",
            "start": 1,
            "dry": True,
            "version": "1.0.0",
            "state": "running",
            "branch": "private",
            "steps": {"windows": {"state": "success", "log": "private"}},
        }
        html = page([run, dict(run, start=2, version="1.0.1")], False)
        self.assertIn("Safe 1.0.1", html)
        self.assertIn("Sikeres", html)
        self.assertNotIn("private", html)
        self.assertNotIn("1.0.0", html)
        self.assertNotIn(
            "<script>", page([dict(run, version="<script>", state="<script>")], True)
        )

    def test_only_private_subnets(self):
        for addr in ("0.0.0.0/0", "192.168.1.1/8", "127.0.0.1/8"):
            with self.assertRaises(ValueError):
                monitor(addr, Path("unused"))
