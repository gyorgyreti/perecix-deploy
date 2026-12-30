import json
import subprocess
import time
import unittest
from unittest.mock import patch

import test_home_source
from deploy import home_github as gh
from deploy import home_source as source
from deploy.eligibility import HOME, HomeGrant
from deploy.engine import Engine


class BoundSource(unittest.TestCase):
    api = test_home_source.Source.api
    tick = test_home_source.Source.tick

    mode = "trial"

    def setUp(self):
        import tempfile
        from pathlib import Path

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "state"
        self.addCleanup(lambda: self.engine.db.close())
        thread = self.enterContext(patch("deploy.engine.threading.Thread"))
        thread.side_effect = lambda target, args, daemon: type(
            "Inline", (), {"start": lambda _: target(*args)}
        )()
        self.enterContext(patch("deploy.network.time.sleep"))
        self.process = self.enterContext(
            patch("deploy.home_github.subprocess.run", side_effect=self.fake)
        )
        sha = "b" * 40
        self.grant = HomeGrant(
            sha, sha, "1.2.3", self.mode, time.time() + 300, self.mode == "release"
        )
        self.open()
        self.engine.data["products"][HOME] = {
            "repo": HOME,
            "sha": sha,
            "version": "1.2.3",
            "pending": True,
        }
        self.key = self.engine.call(
            "start_deploy",
            {
                "repo": HOME,
                "commit_sha": sha,
                "configuration": {"mode": self.mode, "version": "1.2.3"},
            },
        )
        self.select()
        self.s["excluded"] = ["mac", "windows"]
        for step in self.r["steps"].values():
            step["next"] = 10**12
        self.rows, self.posts = [], []
        self.change = self.lose = self.fault = None

    def open(self):
        self.engine = Engine(
            self.db, home_grant=self.grant, source_api=gh.GitHubSource(self.grant)
        )

    def select(self):
        self.r = self.engine.data["runs"][self.key["run_id"]]
        self.s = self.r["steps"]["python311"]

    def fake(self, args, **opts):
        self.assertEqual(
            args[:6], ["gh", "api", "--hostname", "github.com", "--include", "--method"]
        )
        method, url = args[6:8]
        path = url.removeprefix(gh.ROOT).lstrip("/")
        self.assertEqual(url, gh.ROOT + ("/" + path if path else ""))
        fields = json.loads(opts["input"]) if method == "POST" else {}
        if method == "POST":
            self.assertEqual(args[8:], ["--input", "-"])
        if self.fault == "retry":
            self.fault = None
            raise subprocess.TimeoutExpired(args, 20)
        data = self.api(HOME, path, method, **fields)
        if not path:
            data["permissions"]["pull"] = True
        if path == "git/ref/heads/main":
            data["object"]["sha"] = self.grant.main
            if self.fault == "early" and self.s.get("intent"):
                self.engine.home_grant = None
            if self.posts:
                if self.fault == "revoke":
                    self.engine.home_grant = None
                if self.fault == "cancel":
                    self.engine.call("cancel_deploy", self.key)
                if self.fault == "move":
                    data["object"]["sha"] = "c" * 40
        status = 200 if method == "GET" else 201 if path == "git/refs" else 204
        payload = json.dumps(data).encode() if status != 204 else b""
        return subprocess.CompletedProcess(
            args, 0, f"HTTP/2.0 {status}\r\n\r\n".encode() + payload, b""
        )

    def test_before_ref(self):
        self.fault = "early"
        self.tick()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.r["state"], "cancelled")

    def test_replaced_grant(self):
        from dataclasses import replace

        self.engine.home_grant = replace(self.grant)
        self.tick()
        self.process.assert_not_called()

    def test_invalid_dispatch_response(self):
        for status, body, code in [(201, b"{}", 0), (204, b"{}", 0), (204, b"", 1)]:
            self.process.side_effect = None
            self.process.return_value = subprocess.CompletedProcess(
                [], code, f"HTTP/2.0 {status}\r\n\r\n".encode() + body, b""
            )
            with self.assertRaises(RuntimeError):
                gh._send("POST", source.WORKFLOW + "/dispatches", b"{}")

    def test_trial(self):
        self.fault = "retry"
        self.tick()
        self.assertEqual(self.s["state"], "success", self.s["log"])
        self.assertTrue(source.valid(self.r, self.s))
        self.assertEqual(self.posts, ["git/refs", source.WORKFLOW + "/dispatches"])

    def test_revoke(self):
        self.fault = "revoke"
        self.tick()
        self.assertEqual(self.posts, ["git/refs"])
        self.assertEqual(self.r["state"], "cancelled")

    def test_cancel(self):
        self.fault = "cancel"
        self.tick()
        self.assertEqual(self.posts, ["git/refs"])
        self.assertEqual(self.r["state"], "cancelled")

    def test_move(self):
        self.fault = "move"
        self.tick()
        self.assertEqual(self.posts, ["git/refs"])
        self.assertTrue(self.s["uncertain"])

    def restart(self):
        self.tick()
        self.assertTrue(self.s["uncertain"])
        self.engine.db.close()
        self.open()
        self.select()
        self.tick()

    def test_lost_dispatch(self):
        self.lose = source.WORKFLOW + "/dispatches"
        self.restart()
        self.assertEqual(self.s["state"], "success", self.s["log"])
        self.assertEqual(len(self.posts), 2)

    def test_lost_ref(self):
        self.lose = "git/refs"
        self.restart()
        self.assertTrue(self.s["uncertain"])
        self.assertEqual(self.posts, ["git/refs"])

    def test_denied(self):
        api = self.engine.source_api.bind(self.engine, self.r, self.s).request
        inputs, ref, _ = source.contract(self.r, self.s)
        dispatch = source.WORKFLOW + "/dispatches"
        for path, method, fields in [
            ("git/ref/heads/other", "GET", {}),
            ("git/refs", "DELETE", {}),
            ("git/refs", "POST", {"ref": "refs/heads/main", "sha": self.r["sha"]}),
            (
                "actions/workflows/ci.yml/dispatches",
                "POST",
                {"ref": ref, "inputs": inputs},
            ),
            (dispatch, "POST", {"ref": ref, "inputs": inputs | {"extra": "x"}}),
            (dispatch, "POST", {"ref": ref, "inputs": inputs | {"sha": "c" * 40}}),
            (dispatch, "POST", {"ref": "main", "inputs": inputs}),
            (dispatch, "GET", {"ref": ref, "inputs": inputs}),
        ]:
            with self.assertRaises(ValueError):
                api(HOME, path, method, **fields)
        self.process.assert_not_called()


class ReleaseSource(BoundSource):
    mode = "release"

    def test_stop_after_dispatch(self):
        self.lose = source.WORKFLOW + "/dispatches"
        self.tick()
        self.engine.call("cancel_deploy", self.key)
        self.engine.db.close()
        self.open()
        self.select()
        self.engine.home_grant = None
        self.tick()
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.r["state"], "cancelled")
        self.assertEqual(self.s["remote_conclusion"], "success")
        self.assertNotIn("proof", self.s)
