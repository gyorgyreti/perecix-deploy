"""No release, installed application or live secret is used here."""

import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from deploy.engine import Engine, advance, finish
from deploy.github import complete
from deploy.packages import collect, digest, handoff, valid_manifest
from deploy.profiles import DEPLOYABLE, build_ref


class Profiles(unittest.TestCase):
    def setUp(self):
        self.e = Engine(":memory:")
        self.addCleanup(self.e.db.close)
        self.sha = "a" * 40
        self.caps = [
            "app",
            "notes",
            "safe",
            "capture",
            "android",
            "extension",
            "chrome",
            "scripts",
        ]
        for repo in DEPLOYABLE:
            self.e.data["products"][repo] = dict(
                repo=repo, sha=self.sha, version="1.0.0", pending=True
            )
        for h in ("mac", "windows"):
            self.beat(h)

    def beat(self, h, result=None):
        return self.e.heartbeat(
            h, dict(os=h, capabilities=list(self.caps), result=result)
        )

    def start(self, repo, **cfg):
        args = dict(repo=repo, commit_sha=self.sha, configuration=cfg)
        rid = self.e.call("start_deploy", args)["run_id"]
        self.assertEqual(self.e.call("start_deploy", args)["run_id"], rid)
        return self.e.data["runs"][rid]

    def done(self, h, t):
        result = dict(
            id=t["id"],
            state="success",
            code=0,
            artifact=dict(
                key="e" * 40, platform=t["step"], sha256="b" * 64, commit=self.sha
            ),
        )
        a = result["artifact"]
        spec = DEPLOYABLE[t["repo"]]
        if spec["local"]:
            a.pop("sha256")
            a["files"] = {
                p.replace("*", "pkg"): "d" * 64
                for p in spec["stages"][t["step"]]["files"]
            }
            if t["step"] == "android":
                a["android"] = ["start"]
            a["sha256"] = hashlib.sha256(
                json.dumps(a, sort_keys=True).encode()
            ).hexdigest()
        self.assertEqual(self.beat(h, result), dict(ack=t["id"]))

    def test_platforms(self):
        for repo, spec in DEPLOYABLE.items():
            for mode in ["local", "trial"]:
                with self.subTest(repo=repo, mode=mode):
                    r = self.start(repo, mode=mode)
                    tasks = {
                        h: self.beat(h)["task"]
                        for h in ["mac", "windows"]
                        if h in spec["stages"]
                    }
                    for h, t in tasks.items():
                        self.assertEqual((t["sha"], t["step"]), (self.sha, h))
                        self.assertEqual(t, self.beat(h)["task"])
                        self.done(h, t)
                    if "extension" in spec["stages"]:
                        t = self.beat("windows")["task"]
                        self.assertEqual(t["step"], "extension")
                        self.done("windows", t)
                    if spec["mobile"]:
                        t = self.beat("mac")["task"]
                        self.assertEqual(t["step"], "android")
                        self.assertNotIn("task", self.beat("windows"))
                        self.done("mac", t)
                    if "chrome" in spec["stages"]:
                        t = self.beat("mac")["task"]
                        self.assertEqual(t["step"], "chrome")
                        self.beat(
                            "mac",
                            {
                                "id": t["id"],
                                "state": "success",
                                "tested": self.sha,
                                "code": 0,
                            },
                        )
                        self.assertNotIn("artifact", r["steps"]["chrome"])
                    self.assertNotIn("task", self.beat("mac"))
                    if mode == "trial":
                        if spec["local"]:
                            self.assertTrue(
                                build_ref(r).endswith(
                                    "-wma"
                                    if spec["mobile"]
                                    else (
                                        "-wme"
                                        if "extension" in spec["stages"]
                                        else ("-wm" if "mac" in spec["stages"] else "-w")
                                    )
                                )
                            )
                        finish(r["steps"]["build"], "success")
                    advance(r, self.e.workers)
                    self.assertEqual(r["steps"]["publish"]["state"], "skipped")
                    self.assertEqual(r["state"], "success")

    def test_chrome_failure_blocks_publication(self):
        r = self.start("perecix-safe", mode="release", version="1.0.0")
        for k in ("mac", "windows", "android"):
            finish(r["steps"][k], "success")
        t = self.beat("mac")["task"]
        self.assertEqual(t["step"], "chrome")
        self.beat(
            "mac",
            {"id": t["id"], "state": "failed", "log": "Pairing failed", "code": 1},
        )
        with patch("deploy.engine.threading.Thread") as thread:
            self.e.tick()
            thread.assert_not_called()
        self.assertEqual(r["state"], "failed")
        self.assertEqual(r["steps"]["chrome"]["where"], "mac")
        self.assertEqual(r["steps"]["publish"]["state"], "waiting")

    def test_chrome_fallback(self):
        self.caps.remove("chrome")
        self.beat("mac")
        with self.assertRaises(ValueError):
            self.start("perecix-safe", mode="local")
        r = self.start("perecix-safe", mode="trial")
        s = r["steps"]["chrome"]
        with patch("deploy.engine.threading.Thread") as thread:
            self.e.tick()
            thread.return_value.start.assert_called_once()
        self.assertEqual(s["where"], "github")
        self.assertEqual(r["steps"]["build"]["state"], "waiting")
        ref = "deploy-chrome-" + s["id"]
        result = {
            "head_branch": ref,
            "head_sha": self.sha,
            "id": 2,
            "html_url": "test",
            "conclusion": "success",
        }
        with patch(
            "deploy.github.api",
            side_effect=[
                [],
                {},
                {},
                {"workflow_runs": [result]},
                result,
                {
                    "jobs": [
                        {
                            "name": "chrome",
                            "status": "completed",
                            "conclusion": "success",
                            "started_at": "",
                            "completed_at": "",
                        }
                    ]
                },
                {"object": {"sha": self.sha}},
                {},
            ],
        ) as api:
            self.e.remote(r, s)
            self.assertEqual(
                api.call_args_list[2].args[1],
                "actions/workflows/test-safe-chrome.yml/dispatches",
            )
        self.assertEqual(s["state"], "success")
        self.assertNotIn("artifact", s)

    def test_auto_setting(self):
        repo = "perecix-notes"
        for value in ("windows", "auto"):
            self.e.call(
                "configure",
                dict(repo=repo, commit_sha=self.sha, configuration=dict(android=value)),
                web=True,
            )
        self.assertNotIn("android", self.e.data["config"][repo])
        self.assertEqual(
            self.start(repo, android="auto")["steps"]["android"]["where"], "mac"
        )

    def test_capability(self):
        self.caps.remove("android")
        self.beat("mac")
        r = self.start("perecix-safe")
        self.assertEqual(r["steps"]["android"]["where"], "windows")
        self.beat("windows")
        r = self.start("perecix-notes")
        advance(r, self.e.workers)
        self.assertEqual(r["steps"]["android"]["state"], "hosted")
        self.assertEqual(
            self.start("perecix-notes", android="mac")["steps"]["android"]["where"],
            "github",
        )
        with self.assertRaises(ValueError):
            self.start("perecix-app", command="unexpected")
        with self.assertRaises(ValueError):
            self.start("perecix-app", android="windows")

    def test_disconnect_before_android_claim(self):
        r = self.start("perecix-safe", android="auto")
        self.beat("mac")
        r["start"] -= 20
        self.e.workers["mac"]["seen"] = 0
        advance(r, self.e.workers)
        self.assertEqual(r["steps"]["mac"]["state"], "running")
        mobile = r["steps"]["android"]
        self.assertEqual(mobile["where"], "windows")
        self.assertTrue(mobile["command"].endswith("build-here-windows.sh"))
        self.assertEqual(self.beat("windows")["task"]["step"], "windows")
        self.e.workers["windows"]["seen"] = 0
        advance(r, self.e.workers)
        self.assertEqual(mobile["state"], "fallback")

    def test_fallback(self):
        for i, repo in enumerate(DEPLOYABLE):
            r = self.start(repo)
            h = "windows"
            t = self.beat(h)["task"]
            self.beat(h, dict(id=t["id"], state="infra", code=-1))
            self.assertEqual(r["steps"][h]["state"], "fallback")
            if "mac" not in DEPLOYABLE[repo]["stages"]:
                continue
            t = self.beat("mac")["task"]
            self.beat("mac", dict(id=t["id"], state="failed", code=1))
            advance(r, self.e.workers)
            self.assertEqual(r["state"], "failed")
            self.assertNotIn("intent", r["steps"]["publish"])

    def test_forged_manifest(self):
        r = self.start("perecix-safe")
        t = self.beat("windows")["task"]
        self.beat(
            "windows",
            dict(
                id=t["id"],
                state="success",
                code=0,
                artifact=dict(
                    key="e" * 40, platform="windows", sha256="b" * 64, commit=self.sha
                ),
            ),
        )
        self.assertEqual(r["steps"]["windows"]["state"], "failed")

    def test_retry_uses_the_same_run(self):
        from deploy.github import reconcile

        r = self.start("perecix-notes")
        for k in ("mac", "windows", "android"):
            finish(r["steps"][k], "hosted")
        s = r["steps"]["build"]
        ref = build_ref(r)
        finish(s, "failed", remote=7, intent=ref)
        advance(r, self.e.workers)
        self.e.call("retry_step", dict(run_id=r["id"], step_id="build"))
        import time

        s.update(start=time.time(), state="running")
        meta = dict(
            head_sha=r["sha"], head_branch=ref, run_attempt=1, conclusion="failure"
        )
        with patch("deploy.github.api", side_effect=[meta, {}, meta]) as api:
            reconcile(self.e, r, s)
            reconcile(self.e, r, s)
            self.assertEqual(
                [x.args[1] for x in api.call_args_list if "POST" in x.args],
                ["actions/runs/7/rerun-failed-jobs"],
            )

    def test_malformed_evidence_with_correct_checksum(self):
        def verify(**info):
            sha = hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()
            return valid_manifest("perecix-safe", dict(info, sha256=sha))

        for tests in (True, "ok", [], [False], [" "], ["start", "start"]):
            self.assertFalse(
                verify(
                    platform="android", files={"unsigned.apk": "a" * 64}, android=tests
                )
            )
        self.assertFalse(
            verify(platform="windows", files={"../bad-setup.exe": "a" * 64})
        )

    def test_inputs(self):
        for repo, spec in DEPLOYABLE.items():
            names = {s["outputs"][0] for s in spec["stages"].values() if s["outputs"]}
            self.assertTrue(complete(repo, names))
            self.assertFalse(complete(repo, names - {next(iter(names))}))
            for k, stage in spec["stages"].items():
                if stage.get("workflow"):
                    self.assertFalse(stage["files"] or stage["outputs"])
                    continue
                with TemporaryDirectory() as tmp:
                    source = Path(tmp)
                    out = source / "out"
                    for pattern in stage["files"]:
                        (source / pattern.replace("*", "Perecix Test")).write_bytes(
                            b"fixture"
                        )
                    (source / "ready.json").write_text(
                        json.dumps(dict(commit=self.sha, android=["start"]))
                    )
                    task = dict(repo=repo, step=k, batch="c" * 32, sha=self.sha)
                    info = collect(task, source, out, "e" * 40)
                    draft = dict(
                        tag_name="input-" + task["batch"] + "-" + k,
                        draft=True,
                        target_commitish=self.sha,
                        assets=[
                            dict(
                                name=f.name,
                                digest="sha256:" + digest(f),
                                state="uploaded",
                            )
                            for f in out.iterdir()
                        ],
                    )
                    with (
                        patch(
                            "deploy.packages.api",
                            side_effect=[[], [draft], [draft], [draft]],
                        ),
                        patch("deploy.packages.run") as gh,
                    ):
                        handoff(task, out, info)
                        handoff(task, out, info)
                        self.assertEqual(gh.call_count, 3)
                        self.assertIn("--draft", gh.call_args_list[0].args)
                        self.assertIn("ready.json", gh.call_args_list[-1].args)
                        draft["assets"][0]["digest"] = "wrong"
                        with self.assertRaises(ValueError):
                            handoff(task, out, info)
