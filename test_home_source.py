import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import home_source as source
from deploy.engine import new_run
from home_fixture import FixtureEngine as Engine


class Source(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "state"
        self.engine = Engine(self.db, source_api=self.access())
        self.addCleanup(lambda: self.engine.db.close())
        thread = self.enterContext(patch("deploy.engine.threading.Thread"))
        thread.side_effect = lambda target, args, daemon: type(
            "Inline", (), {"start": lambda _: target(*args)}
        )()
        self.reset()

    def access(self, request=None):
        return source.SourceAccess(request or self.api, "a" * 40, "b" * 40)

    def reset(self, key="python311", mode="ci"):
        self.r = new_run(
            {"repo": "perecix-home", "sha": "b" * 40, "version": "1.2.3"},
            {"mode": mode},
        )
        self.engine.data["runs"] = {self.r["id"]: self.r}
        self.r["start"] -= 30
        for step in self.r["steps"].values():
            step["next"] = float(10**12)
        self.s = self.r["steps"][key]
        self.s["next"] = 0
        self.posts = []
        self.rows = []
        self.change = self.lose = None

    def tick(self):
        self.s["next"] = 0
        self.engine.tick()

    def api(self, repo, path, method="GET", **fields):
        self.assertEqual(repo, "perecix-home")
        s, r = self.s, self.r
        key = s["step"]
        ref = f"deploy-home-source/{r['id']}/{key}/{s['id']}/{r['sha']}"
        if method == "POST":
            self.posts.append(path)
            if path == "git/refs":
                self.assertEqual(fields, {"ref": "refs/heads/" + ref, "sha": r["sha"]})
            elif path.endswith("/dispatches"):
                self.assertEqual(
                    fields,
                    {
                        "ref": ref,
                        "inputs": {
                            "step": key,
                            "step_id": s["id"],
                            "run_id": r["id"],
                            "version": r["version"],
                            "sha": r["sha"],
                        },
                    },
                )
                origin = {"full_name": "gyorgyreti/perecix-home"}
                row = {
                    "id": 42,
                    "workflow_id": 7,
                    "path": source.PATH,
                    "head_branch": ref,
                    "head_sha": r["sha"],
                    "repository": origin,
                    "head_repository": origin,
                    "event": "workflow_dispatch",
                    "display_title": f"Source {r['id']} {s['id']} {key} {r['version']} {r['sha']}",
                    "run_attempt": 1,
                    "status": "completed",
                    "conclusion": "success",
                }
                self.rows = [row]
                self.jobs = [
                    {
                        "id": i,
                        "run_id": 42,
                        "run_attempt": 1,
                        "head_sha": r["sha"],
                        "name": "Source " + k,
                        "status": "completed",
                        "conclusion": "success" if k == key else "skipped",
                        "steps": [
                            {"name": n, "status": "completed", "conclusion": "success"}
                            for n in source.required_steps(k)
                        ]
                        if k == key
                        else [],
                    }
                    for i, k in enumerate(source.SOURCE_CHECKS, 1)
                ]
                if self.change:
                    self.change(row, self.jobs)
            if self.lose == path:
                raise TimeoutError()
            return {}
        if path == "":
            return {
                "full_name": "gyorgyreti/perecix-home",
                "default_branch": "main",
                "permissions": {"push": True},
            }
        if path == "git/ref/heads/main":
            return {
                "ref": "refs/heads/main",
                "object": {"type": "commit", "sha": "a" * 40},
            }
        if path == source.WORKFLOW:
            return {"id": 7, "path": source.PATH, "state": "active"}
        if path.startswith("contents/"):
            name, rev = path[9:].split("?ref=")
            return {
                "path": name,
                "type": "file",
                "sha": "bad" if self.change == rev else source.PINS[name],
            }
        if path.startswith("git/matching-refs/"):
            return []
        if path == "git/ref/heads/" + ref:
            return {
                "ref": "refs/heads/" + ref,
                "object": {"type": "commit", "sha": r["sha"]},
            }
        if path.startswith(source.WORKFLOW + "/runs?"):
            return {"total_count": len(self.rows), "workflow_runs": self.rows}
        if path == "actions/runs/42":
            return self.rows[0]
        if path == "actions/runs/42/attempts/1/jobs?per_page=100":
            return {"total_count": 4, "jobs": self.jobs}
        raise AssertionError(path)

    def test_all(self):
        for key in source.SOURCE_CHECKS:
            self.rows = []
            self.s = self.r["steps"][key]
            self.tick()
            self.assertEqual(self.s["state"], "success", self.s["log"])
            self.assertTrue(source.valid(self.r, self.s))
        self.assertEqual(self.r["state"], "success")
        self.assertEqual(len(self.posts), 8)

    def test_lost(self):
        for path in ("git/refs", source.WORKFLOW + "/dispatches"):
            self.reset()
            self.lose = path
            self.tick()
            self.engine.db.close()
            self.engine = Engine(self.db, source_api=self.access())
            self.r = self.engine.data["runs"][self.r["id"]]
            self.s = self.r["steps"]["python311"]
            self.tick()
            self.assertEqual(self.s["state"], "success", self.s["log"])
            self.assertEqual(len(self.posts), 2)
            self.s["proof"]["remote"] = 1
            self.tick()
            self.assertEqual(self.r["state"], "failed")

    def test_invalid(self):
        for change in [
            *[
                lambda row, j, k=k: row.update({k: None})
                for k in (
                    "head_sha",
                    "event",
                    "head_branch",
                    "repository",
                    "path",
                    "display_title",
                    "workflow_id",
                    "run_attempt",
                    "id",
                )
            ],
            lambda row, j: self.rows.append(row),
            lambda row, j: j.pop(),
            lambda row, j: j[1].update(conclusion="success"),
            lambda row, j: j[0].update(conclusion="skipped"),
            lambda row, j: j[0].update(run_attempt=2),
            lambda row, j: j[0].update(run_id=43),
            lambda row, j: j[0].update(name="other"),
            lambda row, j: j[0]["steps"].pop(),
            lambda row, j: j[0]["steps"][1].update(conclusion="skipped"),
            lambda row, j: j[0].update(conclusion="failure"),
            lambda row, j: row.update(conclusion="cancelled"),
            lambda row, j: row.update(conclusion="timed_out"),
        ]:
            self.reset()
            self.change = change
            self.tick()
            self.assertEqual(self.r["state"], "failed")
            self.assertEqual(len(self.posts), 2)
            self.assertNotIn("proof", self.s)

    def test_main_moves_after_ref(self):
        def request(repo, path, method="GET", **fields):
            data = self.api(repo, path, method, **fields)
            if path == "git/ref/heads/main" and self.posts:
                data["object"]["sha"] = "c" * 40
            return data

        self.engine.source_api = self.access(request)
        self.tick()
        self.assertEqual(self.posts, ["git/refs"])
        self.assertEqual(self.r["state"], "failed")

    def test_activation(self):
        for fault in ("repo", "push", "main", "candidate", "source", "ci"):
            self.reset()

            def request(repo, path, method="GET", fault=fault, **fields):
                data = self.api(repo, path, method, **fields)
                if not path and fault == "repo":
                    data["full_name"] = "other/perecix-home"
                if not path and fault == "push":
                    data["permissions"]["push"] = False
                if path == "git/ref/heads/main" and fault == "main":
                    data["object"]["sha"] = "c" * 40
                if path.startswith(f"contents/.github/workflows/{fault}.yml?"):
                    data["sha"] = "c" * 40
                return data

            candidate = "c" if fault == "candidate" else "b"
            self.engine.source_api = source.SourceAccess(
                request, "a" * 40, candidate * 40
            )
            self.tick()
            self.assertEqual(self.r["state"], "failed", fault)
            self.assertFalse(self.posts)

    def test_pins(self):
        for rev in ("a" * 40, self.r["sha"]):
            self.reset()
            self.change = rev
            self.tick()
            self.assertEqual(self.r["state"], "failed")
            self.assertFalse(self.posts)

    def test_cancel(self):
        self.change = lambda row, j: row.update(status="queued", conclusion=None)
        self.tick()
        self.engine.call("cancel_deploy", {"run_id": self.r["id"]})
        self.tick()
        self.tick()
        self.assertEqual(self.posts.count("actions/runs/42/cancel"), 1)
        self.assertNotIn("proof", self.s)

    def test_missing(self):
        self.change = lambda row, j: self.rows.clear()
        self.tick()
        self.tick()
        self.s["sent_at"] -= 181
        self.tick()
        self.assertEqual(self.r["state"], "failed")
        self.assertEqual(len(self.posts), 2)

    def test_worker(self):
        with self.assertRaises(ValueError):
            self.engine.heartbeat("github", {})

        def beat(result=None):
            return self.engine.heartbeat(
                "windows",
                {"os": "windows", "capabilities": ["python311"], "result": result},
            )

        beat({"id": "busy", "state": "running"})
        self.tick()
        self.assertFalse(self.posts)
        task = beat()["task"]
        beat({"id": task["id"], "state": "infra", "not_started": True, "code": -1})
        self.tick()
        self.assertEqual(self.s["proof"]["attempt"], 2)

    def test_local_only(self):
        self.r["local_only"] = True
        self.tick()
        self.assertFalse(self.posts)
        self.assertEqual(self.r["state"], "failed")

    def test_return_before_intent(self):
        def returning(repo, path, method="GET", **fields):
            if path.startswith("git/matching-refs"):
                self.engine.heartbeat(
                    "mac",
                    {
                        "os": "mac",
                        "capabilities": ["python311"],
                        "result": {"id": "busy"},
                    },
                )
            return self.api(repo, path, method, **fields)

        with patch.object(self.engine, "source_api", self.access(returning)):
            self.tick()
        self.assertFalse(self.posts)
        self.assertEqual(self.s["where"], "mac")
        self.assertNotIn("intent", self.s)

    def test_missing_capability(self):
        self.engine.heartbeat("windows", {"os": "windows", "capabilities": []})
        self.tick()
        self.assertEqual(self.s["state"], "success")
        self.assertEqual(len(self.posts), 2)

    def test_no_live_api(self):
        with (
            patch.object(self.engine, "source_api", None),
            patch("deploy.github.api") as api,
        ):
            self.tick()
            api.assert_not_called()
            self.assertNotIn("intent", self.s)

    def test_running_timeout(self):
        self.change = lambda row, j: row.update(status="in_progress", conclusion=None)
        self.tick()
        self.s["sent_at"] -= 1801
        self.tick()
        self.assertEqual(self.r["state"], "failed")
        self.assertEqual(self.posts[-1], "actions/runs/42/cancel")

    def test_worker_cannot_supply_proof(self):
        self.reset("windows")
        msg = {"os": "windows", "capabilities": ["home"]}
        task = self.engine.heartbeat("windows", msg)["task"]
        from deploy.home_evidence import record

        msg["result"] = {
            "id": task["id"],
            "state": "success",
            "code": 0,
            "proof": {"remote": 42},
            "evidence": record(None, task, None, None),
        }
        self.engine.heartbeat("windows", msg)
        self.assertEqual(self.r["state"], "failed")
        self.assertNotIn("proof", self.s)

    def test_windows_handoff(self):
        import json

        from deploy import home_evidence as ev

        self.reset("windows", "trial")
        msg = {"os": "fixture", "capabilities": ["home", "home-arm64", "home-chrome"]}
        task = self.engine.heartbeat("mac", msg)["task"]
        self.tick()
        self.assertEqual(self.s["state"], "success", self.s)
        digest = self.s["proof"]["manifest_sha256"]
        for stage, names in (
            ("mac", ev.WEB_INPUTS),
            ("arm64", ev.PI_OUTPUTS),
            ("build", ev.BUILD_FILES),
        ):
            self.assertEqual(task["step"], stage)
            files = {n: {"size": 1, "sha256": "a" * 64} for n in names}
            body = dict(ev.identity(task), files=files)
            if stage == "arm64":
                body.update(
                    workshop=ev.workshop_identity(
                        ":deploy-" + task["id"], "sha256:" + "1" * 64
                    ),
                    PERECIX_BOOT_TAG=":deploy-" + task["id"],
                    web_id=task["web_id"],
                    web_manifest_sha256=task["web"]["manifest_sha256"],
                )
            if stage == "build":
                body.update(ev.build_origin(task, files), windows_inventory="b" * 64)
            result = {
                "state": "success",
                "code": 0,
                "id": task["id"],
                "evidence": ev.seal(body),
            }
            self.engine.heartbeat("mac", dict(msg, result=result))
            if stage != "build":
                task = self.engine.heartbeat("mac", msg)["task"]

        self.engine.db.close()
        self.engine = Engine(self.db, source_api=self.access())
        r = self.engine.data["runs"][self.r["id"]]
        win = r["steps"]["windows"]
        gui = self.engine.heartbeat("mac", msg)["task"]
        self.assertEqual(gui["step"], "integration")
        receipt = gui["windows_hosted"]
        self.assertNotIn("windows", gui)
        self.assertNotIn("jobs", json.dumps(gui))
        self.assertLess(len(json.dumps(receipt)), 1024)
        self.assertLess(len(json.dumps({"task": gui})), 65536)
        origin = ev.trial_origin(gui)
        self.assertEqual(origin["windows_proof_sha256"], digest)
        for field in (
            "sha",
            "version",
            "run_id",
            "producer_id",
            "checks",
        ):
            changed = dict(receipt)
            del changed["manifest_sha256"]
            changed[field] = "bad"
            bad = dict(gui, windows_hosted=ev.seal(changed))
            with self.assertRaises(ValueError):
                ev.trial_origin(bad)
        result = {
            "state": "success",
            "code": 0,
            "id": gui["id"],
            "evidence": ev.seal(dict(ev.identity(gui), **origin)),
        }
        from copy import deepcopy

        forged = dict(origin, windows_proof_sha256="0" * 64)
        wrong = dict(result, evidence=ev.seal(dict(ev.identity(gui), **forged)))
        self.assertFalse(ev.valid_result(gui, wrong))
        for corrupt in (False, True):
            isolated = Engine(":memory:")
            self.addCleanup(isolated.db.close)
            copy = deepcopy(r)
            isolated.data["runs"][r["id"]] = copy
            if corrupt:
                copy["steps"]["windows"]["proof"]["jobs"][0]["head_sha"] = "0" * 40
            isolated.heartbeat("mac", dict(msg, result=result if corrupt else wrong))
            self.assertEqual(copy["state"], "failed")
            self.assertNotEqual(copy["steps"]["integration"]["state"], "success")
        with (
            patch.dict(win["proof"], manifest_sha256="0" * 64),
            self.assertRaises(ValueError),
        ):
            self.engine.task(r, r["steps"]["integration"])
        self.engine.heartbeat("mac", dict(msg, result=result))
        self.assertEqual(r["steps"]["integration"]["state"], "success")

    def test_worker_cannot_issue_receipt(self):
        from deploy.home_evidence import hosted_windows

        self.reset("windows")
        msg = {"os": "windows", "capabilities": ["home"]}
        task = self.engine.heartbeat("windows", msg)["task"]
        result = {
            "state": "success",
            "code": 0,
            "id": task["id"],
            "evidence": hosted_windows(task, "c" * 64),
        }
        self.engine.heartbeat("windows", dict(msg, result=result))
        self.assertEqual(self.r["state"], "failed")
