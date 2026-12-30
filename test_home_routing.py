import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.engine import new_run
from deploy.home_evidence import record
from home_fixture import FixtureEngine as Engine


class HomeRouting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "controller.db"
        self.engine = Engine(self.path)
        self.addCleanup(lambda: self.engine.db.close())
        self.run_data = new_run(
            {"repo": "perecix-home", "sha": "b" * 40, "version": "1.0.0"},
            {"mode": "ci"},
        )
        self.engine.data["runs"][self.run_data["id"]] = self.run_data
        self.steps = self.run_data["steps"]

    def beat(self, host="windows", caps=("python311",), result=None):
        return self.engine.heartbeat(
            host, {"os": host, "capabilities": list(caps), "result": result}
        )

    def test_ci(self):
        for host, key in (
            ("windows", "python311"),
            ("mac", "python313"),
            ("windows", "windows"),
            ("mac", "api"),
        ):
            caps = [key] if key.startswith("python") else ["home", "home-chrome"]
            task = self.beat(host, caps)["task"]
            self.assertNotIn("batch", task)
            self.assertEqual(task["step"], key)
            runtime = {
                "host": host,
                "kernel": "6.1",
                "python": "3." + key[-2:] + ".5",
                "arch": "x86_64",
                "image": "sha256:" + "a" * 64,
            }
            evidence = record(None, task, None, None, runtime=runtime)
            self.beat(
                host,
                caps,
                {"id": task["id"], "state": "success", "code": 0, "evidence": evidence},
            )
        self.engine.tick()
        status = self.engine.call("get_deploy_status", {"run_id": self.run_data["id"]})
        self.assertEqual(status["state"], "success")
        self.engine.call("snapshot", {}, web=True)

    def test_busy_and_infra(self):
        self.beat(result={"id": "busy", "state": "running"})
        self.assertEqual(self.beat("mac"), {})
        task = self.beat()["task"]
        failure = {"id": task["id"], "state": "infra", "code": -1, "not_started": True}
        self.beat(result=failure)
        self.assertEqual(self.beat(result=failure), {"ack": task["id"]})
        alt = self.beat("mac")["task"]
        self.assertNotEqual(task["id"], alt["id"])
        step = self.steps["python311"]
        self.assertEqual(step["attempt"], 2)
        self.assertEqual(step["history"][0]["id"], task["id"])
        self.beat("mac", result={"id": alt["id"], "state": "failed", "code": 1})
        self.assertEqual(self.run_data["state"], "failed")

    def test_restart(self):
        task = self.beat()["task"]
        self.engine.db.close()
        self.engine = Engine(self.path)
        self.engine.tick()
        run = self.engine.data["runs"][self.run_data["id"]]
        self.assertTrue(run["steps"]["python311"]["uncertain"])
        self.assertEqual(self.beat("mac"), {})
        self.assertEqual(self.beat()["task"], task)
        self.beat(result={"id": task["id"], "state": "infra", "code": -1})
        self.assertEqual(run["state"], "failed")
        self.assertTrue(run["steps"]["python311"]["uncertain"])

    def test_offline(self):
        self.run_data["start"] -= 30
        with patch("deploy.engine.threading.Thread") as remote:
            self.engine.tick()
            self.assertEqual(
                self.steps["python311"]["blocker"], "hosted_workflow_pending"
            )
            self.assertEqual(self.steps["python311"]["state"], "waiting")
            self.assertEqual(self.beat("mac")["task"]["step"], "python311")
            remote.assert_not_called()

    def test_local_only(self):
        self.run_data.update(local_only=True)
        self.run_data["start"] -= 30
        self.engine.tick()
        self.assertEqual(self.run_data["state"], "failed")
        self.assertEqual(self.steps["python311"]["reason"], "offline")

    def test_invalid_proof(self):
        for state in ("hosted", "fallback", "success"):
            self.run_data["state"] = "running"
            self.steps["python311"].update(state=state, code=0)
            self.engine.tick()
            self.assertEqual(self.run_data["state"], "failed")

    def test_infrastructure_without_alternative(self):
        task = self.beat()["task"]
        self.beat(
            result={"id": task["id"], "state": "infra", "code": -1, "not_started": True}
        )
        self.assertEqual(self.beat(), {})
        step = self.steps["python311"]
        self.assertEqual(step["blocker"], "hosted_workflow_pending")
        self.assertEqual(step["reason"], "missing_infrastructure")
        self.assertEqual(self.beat("mac")["task"]["id"], step["id"])

    def test_capability_loss_before_assignment(self):
        self.beat(result={"id": "busy", "state": "running"})
        self.beat("mac", result={"id": "busy", "state": "running"})
        self.assertEqual(self.beat(caps=[]), {})
        self.assertEqual(self.beat("mac")["task"]["step"], "python311")
