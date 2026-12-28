import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.engine import Engine, advance, clean, finish, time
from deploy.github import reconcile


class Tests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "test.db"
        self.e = Engine(self.path)
        self.repo = "perecix-capture"
        self.a = dict(repo=self.repo, commit_sha="a" * 40)
        self.e.data["products"][self.repo] = dict(
            repo=self.repo, version="1.0.1", sha=self.a["commit_sha"], pending=True
        )

    def tearDown(self):
        self.e.db.close()

    def start(self, **config):
        rid = self.e.call("start_deploy", self.a | dict(configuration=config))["run_id"]
        self.r = self.e.data["runs"][rid]
        self.id = {"run_id": rid}
        return self.r["steps"]

    def beat(self, h, result=None):
        return self.e.heartbeat(h, dict(os=h, capabilities=[], result=result))

    def test_disconnect_resume(self):
        self.start()
        x = self.beat("windows")["task"]
        y = self.beat("mac")["task"]
        self.assertEqual(x["sha"], y["sha"])
        self.assertNotEqual(x["id"], y["id"])
        self.e.db.close()
        self.e = Engine(self.path)
        self.assertEqual(x, self.beat("windows")["task"])
        self.assertEqual(self.id, self.e.call("start_deploy", self.a))
        self.beat(
            "windows",
            dict(
                id=x["id"],
                state="success",
                artifact=dict(
                    commit=x["sha"], platform="windows", sha256="e" * 64, key="f" * 40
                ),
            ),
        )
        self.assertEqual(self.beat("windows"), {})

    def test_offline(self):
        steps = self.start()
        self.beat("windows")
        self.r["start"] -= 30
        advance(self.r, self.e.workers)
        self.assertEqual(steps["windows"]["state"], "running")
        self.assertEqual(steps["mac"]["state"], "fallback")
        self.assertEqual(self.beat("mac"), {})

    def test_failure_diagnostics_retry(self):
        steps = self.start()
        x = self.beat("windows")["task"]
        test = subprocess.run(
            [sys.executable, "-c", "assert 1 == 2, 'broken test'"],
            capture_output=True,
            text=True,
        )
        self.beat(
            "windows",
            dict(
                id=x["id"],
                state="failed",
                log=test.stderr + "\nTOKEN=notforlogs",
                code=test.returncode,
            ),
        )
        self.e.tick()
        self.assertEqual(self.r["state"], "failed")
        args = self.id | dict(step_id="windows")
        log = self.e.call("get_error_log", args)
        self.assertTrue(log["code"])
        self.assertIn("broken test", log["log"])
        self.assertNotIn("notforlogs", log["log"])
        self.assertEqual(self.e.call("get_failed_steps", self.id), ["windows"])
        self.assertEqual(self.e.call("wait_for_deploy", self.id)["state"], "failed")
        self.e.call("retry_step", args)
        self.assertEqual(steps["windows"]["history"][0]["id"], x["id"])
        self.assertNotEqual(steps["windows"]["id"], x["id"])

    def test_only_new_main(self):
        self.start()
        self.e.call("cancel_deploy", self.id)
        old = self.r
        self.a["commit_sha"] = "b" * 40
        with self.assertRaises(ValueError):
            self.start()
        self.e.data["products"][self.repo]["sha"] = self.a["commit_sha"]
        self.start()
        self.assertNotEqual(old["id"], self.r["id"])
        self.assertEqual(old["state"], "cancelled")

    def test_approval(self):
        steps = self.start(dry=False)
        for k in ("windows", "mac", "build"):
            finish(steps[k], "success")
        advance(self.r, {})
        self.assertEqual(self.r["state"], "approval")
        args = self.id | dict(confirm="v1.0.1")
        with self.assertRaises(ValueError):
            self.e.call("approve", args)
        self.e.call("approve", args, web=True)
        self.assertTrue(self.r["approved"])

    def test_dry(self):
        steps = self.start()
        for k in ("windows", "mac", "build"):
            finish(steps[k], "success")
        advance(self.r, {})
        self.assertEqual(steps["publish"]["state"], "skipped")
        self.assertEqual(self.r["state"], "success")

    def test_identity(self):
        steps = self.start()
        x = self.beat("mac")["task"]
        self.beat(
            "mac", dict(id=x["id"], state="success", artifact={"commit": "wrong"})
        )
        self.assertEqual(steps["mac"]["state"], "failed")

    def test_no_second_dispatch(self):
        s = self.start()["build"]
        s.update(intent="deploy-" + s["id"], state="running", start=time.time())
        with patch("deploy.github.api", return_value={"workflow_runs": []}) as gh:
            reconcile(self.e, self.r, s)
            reconcile(self.e, self.r, s)
            self.assertTrue(all(len(a.args) == 2 for a in gh.call_args_list))

    def test_cancel(self):
        self.start()
        x = self.beat("windows")["task"]
        self.e.call("cancel_deploy", self.id)
        self.assertEqual(
            self.beat("windows", dict(id=x["id"], state="running")), {"cancel": x["id"]}
        )

    def test_config(self):
        with self.assertRaises(ValueError):
            self.start(mac="windows")
        with self.assertRaises(ValueError):
            self.start(command="arbitrary")
        with self.assertRaises(ValueError):
            self.start(local_only=True, dry=False)

    def test_no_runner_only(self):
        from deploy.github import no_runner

        lost = dict(conclusion="failure", steps=[], runner_name=None)
        self.assertTrue(no_runner([lost, dict(conclusion="success")]))
        self.assertFalse(no_runner([lost, dict(lost, steps=[dict(name="Tests")])]))
        self.assertFalse(no_runner([dict(lost, runner_name="host")]))
        self.assertFalse(no_runner([]))

    def test_buffered_failure(self):
        from deploy.github import diagnosis

        log = (
            "TOKEN=placeholder\nAssertionError: never happened: the cutter\n"
            + "ok\n" * 2000
        )
        self.assertIn("the cutter", diagnosis(log))
        self.assertNotIn("placeholder", diagnosis(log))

    def test_secret(self):
        for s in [
            "Authorization: Bearer abc123",
            "TOKEN=abc123",
            "ghp_abc123",
            "https://abc123@localhost",
        ]:
            self.assertNotIn("abc123", clean(s))


if __name__ == "__main__":
    unittest.main()
