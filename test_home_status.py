import io
import json
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from deploy import cli, monitor
from deploy.eligibility import HOME
from deploy.profiles import DEPLOYABLE


class HomeStatus(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.deadline = int(time.time()) + 7200
        self.args = {"repo": HOME, "commit_sha": self.sha}
        self.enterContext(patch("deploy.base.run", side_effect=AssertionError))
        self.connect()

    def connect(self, mode=None):
        value = f"{mode},1.2.3,{self.sha},{self.deadline}"
        if mode == "release":
            value += ",owner_approved=true"
        grant = cli._home_grant(value) if mode else None
        self.engine = cli._controller_engine(":memory:", grant)
        self.addCleanup(self.engine.db.close)
        products = self.engine.data["products"]
        for repo in DEPLOYABLE:
            products[repo] = {"repo": repo}
        products[HOME] = {
            "repo": HOME,
            "sha": self.sha,
            "version": "1.2.3",
            "pending": True,
        }
        with (
            patch("http.server.ThreadingHTTPServer") as server,
            patch.object(cli, "secret", side_effect=["browser", "mock"]),
            patch.object(cli, "_controller_engine", return_value=self.engine),
            patch.object(cli, "Relay", side_effect=StopIteration),
            self.assertRaises(StopIteration),
        ):
            cli.controller("127.0.0.1", grant)
        self.handler = server.call_args.args[1]

    def post(self, req, timeout):
        handler = object.__new__(self.handler)
        handler.path = urlsplit(req.full_url).path
        handler.headers = {
            "Host": req.host,
            "Content-Length": len(req.data),
            "Authorization": req.get_header("Authorization"),
        }
        handler.rfile = io.BytesIO(req.data)
        response = io.StringIO()
        handler.respond = lambda mime, body: response.write(body)
        handler.do_POST()
        response.seek(0)
        return response

    def rpc(self, name=None, args=None):
        request = {
            "id": 1,
            "method": "tools/call" if name else "tools/list",
            "params": {"name": name, "arguments": args or {}},
        }
        with (
            patch("sys.argv", ["deploy", "mcp"]),
            patch("deploy.mcp.HOME") as root,
            patch("urllib.request.build_opener") as opener,
            patch("sys.stdin", io.StringIO(json.dumps(request))),
            patch("sys.stdout", io.StringIO()) as out,
        ):
            (root / "mcp.token").read_text.return_value = "mock"
            opener.return_value.open.side_effect = self.post
            cli.main()
        result = json.loads(out.getvalue())["result"]
        return result["structuredContent"] if name else result["tools"]

    def test_trial_request_id(self):
        schemas = {tool["name"]: tool["inputSchema"] for tool in self.rpc()}
        schema = schemas.pop("start_deploy")
        self.assertNotIn("request_id", schema["required"])
        self.assertEqual(schema["properties"]["request_id"]["type"], "string")
        self.assertEqual(schema["if"], {"required": ["request_id"]})
        config = schema["then"]["properties"]["configuration"]
        self.assertEqual(config["properties"]["mode"]["enum"], ["local", "trial"])
        self.assertFalse(any("request_id" in s["properties"] for s in schemas.values()))
        self.connect("trial")
        args = self.args | {"configuration": {"mode": "trial"}}
        for invalid in ("", "a" * 65, "a/b", 1):
            self.assertIn(
                "error", self.rpc("start_deploy", args | {"request_id": invalid})
            )
        first = self.rpc("start_deploy", args)["result"]["run_id"]
        self.engine.data["runs"][first]["state"] = "failed"
        args["request_id"] = "trial_2-a"
        second = self.rpc("start_deploy", args)["result"]["run_id"]
        self.assertNotEqual(first, second)
        self.assertEqual(second, self.rpc("start_deploy", args)["result"]["run_id"])
        self.connect("release")
        args["configuration"] = {"mode": "release", "version": "1.2.3"}
        self.assertIn("error", self.rpc("start_deploy", args))
        self.assertFalse(self.engine.data["runs"])

    def test_default_and_expiry(self):
        self.assertTrue(self.rpc("list_repositories")["result"][-1]["read_only"])
        args = self.args | {"configuration": {"mode": "trial"}}
        self.assertIn("error", self.rpc("start_deploy", args))
        self.assertIn("error", self.rpc("start_deploy", args | {"home_grant": True}))
        for mode in ("local", "trial", "release"):
            self.connect(mode)
            args = self.args | {"configuration": {"mode": mode, "version": "1.2.3"}}
            self.assertEqual(
                self.rpc("list_repositories")["result"][-1]["eligible_modes"], [mode]
            )
            self.assertTrue(
                self.rpc("get_release_plan", args)["result"]["build"]["can_start"]
            )
            self.assertIn("run_id", self.rpc("start_deploy", args)["result"])
            with patch("time.time", return_value=self.deadline):
                self.assertTrue(
                    self.rpc("list_repositories")["result"][-1]["read_only"]
                )
                self.assertIn("error", self.rpc("start_deploy", args))
            self.engine.home_grant = None
            self.assertFalse(
                self.rpc("get_release_plan", args)["result"]["build"]["can_start"]
            )

    def test_products(self):
        data = self.engine.call("snapshot", {}, True)
        self.assertEqual(len(data["products"]), len(DEPLOYABLE) + 1)
        for repo, profile in DEPLOYABLE.items():
            self.assertEqual(data["profiles"][repo], profile)
            self.assertEqual(data["products"][repo], self.engine.data["products"][repo])
        self.assertTrue(cli.ui_path("/apps/perecix-home/history"))
        self.connect("release")
        self.engine.data["products"][HOME]["sha"] = "b" * 40
        self.assertTrue(self.rpc("list_repositories")["result"][-1]["read_only"])

    def stream(self, data):
        with patch.object(monitor, "ThreadingHTTPServer") as server:
            monitor.monitor("192.168.1.2/24")
        handler_type = server.call_args.args[1]
        self.assertFalse(hasattr(handler_type, "do_POST"))
        handler = object.__new__(handler_type)
        handler.server = server.return_value
        handler.server.server_port = 8080
        handler.client_address = ("192.168.1.3", 1234)
        handler.headers = {"Host": "192.168.1.2:8080"}
        handler.path = "/events"
        handler.headers_for = lambda mime: self.assertEqual(mime, "text/event-stream")
        handler.wfile = io.BytesIO()
        with patch.object(monitor, "HTTPConnection") as source:
            response = (
                source.return_value.getresponse.return_value.__enter__.return_value
            )
            response.status = 200
            response.__iter__.return_value = [b"data: " + json.dumps(data).encode()]
            handler.do_GET()
        return json.loads(handler.wfile.getvalue().removeprefix(b"data: "))

    def test_history(self):
        self.connect("trial")
        key = self.rpc(
            "start_deploy", self.args | {"configuration": {"mode": "trial"}}
        )["result"]
        rid = key["run_id"]
        run = self.engine.data["runs"][rid]
        run["blocker"] = "remote_status_unknown"
        run["steps"]["windows"].update(
            where="github", state="success", start=1, end=4, proof={"jobs": ["PRIVATE"]}
        )
        run["steps"]["publish"].update(
            stage_result={"release": "PRIVATE"},
            metadata={"intent": "PRIVATE"},
            log="PRIVATE",
            command="PRIVATE",
            artifact={"key": "PRIVATE"},
            jobs=[{"name": "PRIVATE"}],
        )
        run["steps"]["sign"].update(
            request="PRIVATE", binding="PRIVATE", history=[{"evidence": "PRIVATE"}]
        )
        self.engine.workers["mac"] = {
            "seen": time.time(),
            "capabilities": ["home", "home-disposable-arm64"],
        }
        data = self.engine.call("snapshot", {}, True)
        self.assertTrue(data["products"][HOME]["guest_ready"])
        lan = self.stream(data)
        self.assertEqual(len(lan["profiles"]), len(DEPLOYABLE) + 1)
        self.assertNotIn("eligible_modes", json.dumps(lan))
        self.assertEqual(lan["runs"][rid]["blocker"], run["blocker"])
        status = self.rpc("get_deploy_status", key)["result"]
        for step in (
            lan["runs"][rid]["steps"]["windows"],
            status["measurements"]["windows"],
        ):
            self.assertEqual(
                (step["execution_host"], step["seconds"], step["proof_status"]),
                ("github", 3, "recorded"),
            )
        for payload in (
            data,
            lan,
            status,
            self.rpc("list_releases", {"repo": HOME}),
            self.rpc("get_error_log", key | {"step_id": "publish"}),
        ):
            for forbidden in (
                "PRIVATE",
                "stage_result",
                "owner_approved",
                str(self.deadline),
            ):
                self.assertNotIn(forbidden, json.dumps(payload))
