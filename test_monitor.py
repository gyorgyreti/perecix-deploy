import json
import threading
import unittest
from http.client import HTTPConnection
from unittest.mock import patch

from deploy.monitor import monitor, snapshot


class MonitorTests(unittest.TestCase):
    def test_only_status_fields(self):
        step = {
            "state": "running",
            "command": "private",
            "log": "private",
            "history": [{"log": "private", "attempt": 1}],
            "jobs": [{"name": "Build", "runner": "private"}],
        }
        run = {
            "repo": "perecix-safe",
            "steps": {"build": step},
            "request_id": "private",
        }
        data = snapshot(
            {
                "runs": {"id": run},
                "products": {},
                "workers": {},
                "config": {},
                "errors": {"x": "private"},
            }
        )
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(data["runs"]["id"]["steps"]["build"]["state"], "running")

    def test_only_private_subnets(self):
        for addr in ("0.0.0.0/0", "192.168.1.1/8", "127.0.0.1/8"):
            with self.assertRaises(ValueError):
                monitor(addr, 0)

    def test_routes_and_stream(self):
        with patch("deploy.monitor.ThreadingHTTPServer") as constructor:
            monitor("192.168.1.2/24", 0)
            handler = constructor.call_args.args[1]
        from http.server import ThreadingHTTPServer

        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            server.finish_request = lambda sock, addr: handler(
                sock, ("192.168.1.3", addr[1]), server
            )
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)

            def request(path, method="GET", host="192.168.1.2"):
                c = HTTPConnection(*server.server_address, timeout=3)
                c.request(
                    method, path, headers={"Host": f"{host}:{server.server_port}"}
                )
                response = c.getresponse()
                return response.status, response.read()

            path = "/apps/perecix-safe/runs/" + "a" * 32 + "/timeline"
            status, body = request(path)
            self.assertEqual(status, 200)
            self.assertIn(b'data-monitor="on"', body)
            self.assertNotIn(b"__AUTH__", body)
            self.assertEqual(request("/", host="localhost")[0], 403)
            self.assertEqual(request("/api/start_deploy", "POST")[0], 501)
            self.assertEqual(request("/api/snapshot")[0], 404)
            with patch("deploy.monitor.HTTPConnection") as source:
                response = (
                    source.return_value.getresponse.return_value.__enter__.return_value
                )
                response.status = 200
                response.__iter__.return_value = [
                    b'data: {"runs":{},"products":{},"workers":{},"config":{},"secret":"private"}\n'
                ] * 2
                status, events = request("/events")
                self.assertEqual(events.count(b"data: "), 2)
                self.assertNotIn(b"private", events)
            server.shutdown()
