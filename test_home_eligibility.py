import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from deploy.base import api
from deploy.eligibility import HOME, HomeGrant
from deploy.engine import Engine
from deploy.home_source import SourceAccess
from deploy.profiles import DEPLOYABLE


class Eligibility(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "controller.db"
        sha = "a" * 40
        self.grant = HomeGrant(sha, sha, "1.0.0", "trial", time.time() + 300)
        self.args = {
            "repo": HOME,
            "commit_sha": sha,
            "configuration": {"mode": "trial"},
        }
        self.transport = Mock(side_effect=AssertionError("unexpected transport"))
        self.enterContext(patch("deploy.base.run", self.transport))
        self.open()
        self.engine.data["products"][HOME] = {
            "repo": HOME,
            "sha": sha,
            "version": "1.0.0",
        }
        self.addCleanup(lambda: self.engine.db.close())

    def open(self, grant=None):
        self.engine = Engine(
            self.path,
            home_grant=grant,
            source_api=SourceAccess(self.transport, self.grant.main, self.grant.main),
            metadata_api=self.transport,
            publication_api=self.transport,
        )

    def test_denied(self):
        self.assertNotIn(HOME, DEPLOYABLE)
        self.assertIn("build", self.engine.call("get_release_plan", self.args))
        for web in (True, False):
            for op in ("start_deploy", "configure", "verify_candidate"):
                with self.assertRaises(ValueError):
                    self.engine.call(
                        op, self.args | {"home_grant": vars(self.grant)}, web
                    )
        for changes in (
            {"candidate": "b" * 40},
            {"main": "b" * 40},
            {"version": "2.0.0"},
            {"expires": 0},
            {"mode": "release"},
        ):
            self.engine.home_grant = replace(self.grant, **changes)
            with self.assertRaises(ValueError):
                self.engine.call("start_deploy", self.args)
        self.engine.home_grant = self.grant
        for extra in (
            {"commit_sha": "b" * 40},
            {"body": {"ref": "main"}},
            {"configuration": {"mode": "trial", "request": {}}},
            {"configuration": {"mode": "local"}},
            {"configuration": {"mode": "release", "version": "1.0.0"}},
        ):
            with self.assertRaises(ValueError):
                self.engine.call("start_deploy", self.args | extra)
        with self.assertRaises(ValueError):
            api(HOME, "releases", "POST", body={})
        self.assertFalse(self.engine.data["runs"])
        self.transport.assert_not_called()

    def test_trials(self):
        for mode in ("local", "trial"):
            self.engine.home_grant = replace(self.grant, mode=mode)
            args = self.args | {"configuration": {"mode": mode}}
            key = self.engine.call("start_deploy", args, web=True)
            self.assertEqual(self.engine.call("start_deploy", args), key)
            run = self.engine.data["runs"][key["run_id"]]
            self.assertTrue(run["dry"])
            self.assertFalse(run["approved"])
            with self.assertRaises(ValueError):
                self.engine.call("approve", key | {"confirm": "v1.0.0"}, web=True)
            with (
                patch("deploy.home_signing.reconcile") as sign,
                patch.object(self.engine, "_home_metadata") as metadata,
                patch.object(self.engine, "schedule_remote") as remote,
            ):
                self.engine.tick()
                task = self.engine.heartbeat(
                    "windows", {"os": "windows", "capabilities": ["home"]}
                )["task"]
                self.assertEqual(task["step"], "windows")
                sign.assert_not_called()
                metadata.assert_not_called()
                remote.assert_not_called()
            self.engine.call("cancel_deploy", key)
            self.engine.heartbeat(
                "windows", {"os": "windows", "capabilities": ["home"]}
            )
        self.transport.assert_not_called()

    def test_restart_retry(self):
        self.engine.home_grant = self.grant
        key = self.engine.call("start_deploy", self.args)
        retry = key | {"step_id": "windows"}
        run = self.engine.data["runs"][key["run_id"]]
        run["state"] = run["steps"]["windows"]["state"] = "failed"
        self.engine.save()
        self.engine.db.close()
        self.open()
        for grant in (
            None,
            replace(self.grant, expires=0),
            replace(self.grant, mode="local"),
        ):
            self.engine.home_grant = grant
            with self.assertRaises(ValueError):
                self.engine.call("retry_step", retry)
        self.engine.home_grant = self.grant
        self.assertEqual(self.engine.call("retry_step", retry)["state"], "running")
        for grant in (None, replace(self.grant, expires=0)):
            self.engine.home_grant = grant
            self.engine.tick()
            self.assertEqual(
                self.engine.heartbeat(
                    "windows", {"os": "windows", "capabilities": ["home"]}
                ),
                {},
            )
            with self.assertRaises(ValueError):
                self.engine.call("cancel_deploy", key)
        self.transport.assert_not_called()

    def test_transport_stays_closed(self):
        self.engine.home_grant = self.grant
        key = self.engine.call("start_deploy", self.args)
        run = self.engine.data["runs"][key["run_id"]]
        run["start"] -= 60
        with patch.object(self.engine, "schedule_remote") as remote:
            self.engine.tick()
            self.assertEqual(
                run["steps"]["windows"]["blocker"], "hosted_workflow_pending"
            )
            remote.assert_not_called()
        run.update(mode="release", approved=True, dry=False, state="running")
        self.engine.home_grant = replace(self.grant, mode="release")
        with self.assertRaises(ValueError):
            self.engine.call(
                "start_deploy",
                self.args
                | {"configuration": {"mode": "release", "version": self.grant.version}},
            )
        with (
            patch.object(self.engine, "_home_metadata") as metadata,
            patch.object(self.engine, "_home_upload") as upload,
        ):
            self.engine.tick()
            self.engine.heartbeat(
                "mac", {"os": "mac", "capabilities": ["home", "home-sign-v1"]}
            )
            metadata.assert_not_called()
            upload.assert_not_called()
        self.transport.assert_not_called()
