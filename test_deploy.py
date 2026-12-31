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
        if not self.e.workers:
            self.beat("mac")
            self.beat("windows")
        rid = self.e.call("start_deploy", self.a | dict(configuration=config))["run_id"]
        self.r = self.e.data["runs"][rid]
        self.id = {"run_id": rid}
        return self.r["steps"]

    def beat(self, h, result=None):
        return self.e.heartbeat(h, dict(os=h, capabilities=["capture"], result=result))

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
        self.e.workers["mac"]["seen"] = 0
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

    def test_home_discovery(self):
        import base64

        from deploy.base import discover

        repo, sha = "perecix-home", "b" * 40
        replies = {
            "commits/main": {"sha": sha},
            "contents/VERSION?ref=" + sha: {
                "content": base64.b64encode(b"0.122.0\r\n")
            },
            "releases?per_page=50": [],
        }
        with patch("deploy.base.api", side_effect=lambda r, path: replies[path]):
            self.assertTrue(discover(repo)["pending"])
            for tag, pending in (("v0.99.0", True), ("v0.122.0", False)):
                replies["releases?per_page=50"] = [
                    dict(tag_name=tag, draft=False, prerelease=False)
                ]
                self.e.data["products"][repo] = discover(repo)
                p = self.e.call("list_repositories", {})[-1]
                self.assertEqual(
                    (p["repo"], p["sha"], p["version"], p["latest"], p["pending"]),
                    (repo, sha, "0.122.0", tag, pending),
                )
        args = dict(
            repo=repo,
            commit_sha=sha,
            configuration=dict(mode="release", version="0.122.0"),
        )
        for op in ("start_deploy", "configure", "verify_candidate"):
            with self.assertRaisesRegex(ValueError, "Read-only"):
                self.e.call(op, args)
        self.assertFalse(self.e.data["runs"])

    def test_home_plan(self):
        from graphlib import TopologicalSorter

        from deploy.base import api

        repo, sha = "perecix-home", "b" * 40
        self.e.data["products"][repo] = dict(repo=repo, sha=sha, version="0.122.0")
        args = dict(repo=repo, commit_sha=sha)
        for mode in ("local", "trial", "release"):
            args["configuration"] = dict(mode=mode, version="0.122.0")
            steps = self.e.call("get_release_plan", args)
            graph = {k: s["needs"] for k, s in steps.items()}
            self.assertEqual(
                list(TopologicalSorter(graph).static_order())[-1], "publish"
            )
            self.assertEqual(
                graph,
                {
                    "windows": [],
                    "mac": [],
                    "arm64": ["mac"],
                    "build": ["mac", "arm64"],
                    "integration": ["windows", "build"],
                    "update": ["build"],
                    "native": ["build"],
                    "python311": [],
                    "python313": [],
                    "sign": ["integration", "update", "native", "python311", "python313"],
                    "publish": ["sign"],
                },
            )
            self.assertEqual(steps["build"]["where"], "mac")
            self.assertTrue(all(s["required"] for s in steps.values()))
            for web in (True, False):
                with self.assertRaisesRegex(ValueError, "Read-only"):
                    self.e.call("start_deploy", args, web=web)
        args["configuration"] = dict(mode="ci")
        ci = self.e.call("get_release_plan", args)
        self.assertEqual(set(ci), {"python311", "python313", "windows", "api"})
        for key in ("python311", "python313"):
            self.assertEqual(ci[key]["where"], "windows")
            self.assertTrue(ci[key]["command"].startswith("ruff-full-"))
            self.assertTrue(ci[key]["required"])
        with self.assertRaisesRegex(ValueError, "Only discovered"):
            self.e.call("get_release_plan", args | dict(commit_sha="c" * 40))
        with patch("deploy.base.run") as run, self.assertRaises(ValueError):
            api(repo, "releases", "POST")
        run.assert_not_called()
        self.assertFalse(self.e.data["runs"])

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

    def test_candidate(self):
        self.beat("windows")
        self.beat("mac")
        args = self.a | dict(branch="feature/check", commit_sha="b" * 40)
        ref = dict(
            ref="refs/heads/feature/check",
            object=dict(type="commit", sha=args["commit_sha"]),
        )
        tree = dict(tree=[dict(type="tree", path=".github", sha="d" * 40)])
        with (
            patch("deploy.github.version", return_value="1.0.1"),
            patch(
                "deploy.github.api",
                side_effect=lambda repo, path: (
                    ref if path.startswith("git/ref/") else tree
                ),
            ),
        ):
            for bad in [
                dict(branch="main"),
                dict(commit_sha="c" * 40),
                dict(configuration=dict(mode="release", version="1.0.1")),
            ]:
                with self.assertRaises(ValueError):
                    self.e.call("verify_candidate", args | bad)
            run = self.e.call("verify_candidate", args)
            old = self.e.data["runs"][run["run_id"]]
            self.assertEqual(self.beat("windows")["task"]["sha"], args["commit_sha"])
            for k in ("windows", "mac", "build"):
                finish(old["steps"][k], "success")
            advance(old, {})
            self.assertEqual(old["steps"]["publish"]["state"], "skipped")
        build = old["steps"]["build"]
        build["remote"] = 8
        build["artifacts"] = [
            dict(name=n, id=i, digest="sha256:" + "a" * 64)
            for i, n in enumerate(
                [
                    "tested-" + "d" * 40,
                    "Perecix-Capture-mac",
                    "Perecix-Capture-extension",
                    "Perecix-Capture-windows",
                ]
            )
        ]
        assets = [
            x | dict(expired=False, workflow_run=dict(head_sha=old["sha"]))
            for x in build["artifacts"]
        ]
        meta = dict(
            conclusion="success",
            head_sha=old["sha"],
            head_repository=dict(full_name="gyorgyreti/" + self.repo),
            event="workflow_dispatch",
            path=".github/workflows/build.yml",
            head_branch="deploy-" + build["id"] + "-none",
        )
        from deploy.github import reusable

        tree = dict(tree=dict(sha="e" * 40))
        with patch(
            "deploy.github.api", side_effect=[tree, dict(tree=dict(sha="f" * 40))]
        ):
            self.assertFalse(reusable(self.repo, self.a["commit_sha"], old))
        with patch(
            "deploy.github.api",
            side_effect=[tree, tree, meta, dict(artifacts=assets[:-1])],
        ):
            self.assertFalse(reusable(self.repo, self.a["commit_sha"], old))
        self.start(mode="release", version="1.0.1")
        self.assertNotIn("task", self.beat("mac"))
        with patch(
            "deploy.github.api", side_effect=[tree, tree, meta, dict(artifacts=assets)]
        ):
            self.e.check_reuse(self.r)
        self.assertEqual(self.r["reused"], old["id"])
        self.assertEqual(self.r["steps"]["build"]["state"], "success")

    def test_release(self):
        for config in [
            dict(dry=False),
            dict(mode="release"),
            dict(mode="release", version="2.0.0"),
        ]:
            with self.assertRaises(ValueError):
                self.start(**config)
        steps = self.start(mode="release", version="1.0.1")
        for k in ("windows", "mac", "build"):
            finish(steps[k], "success")
        steps["build"]["remote"] = 77
        ref = "v1.0.1"
        sha = self.r["sha"]
        result = dict(
            head_branch=ref, head_sha=sha, id=7, html_url="test", conclusion="success"
        )
        with (
            patch("deploy.engine.threading.Thread") as thread,
            patch("deploy.github.version", return_value="1.0.1"),
            patch(
                "deploy.github.api",
                side_effect=[
                    dict(sha=sha),
                    [],
                    {},
                    {},
                    dict(workflow_runs=[result]),
                    result,
                    dict(jobs=[]),
                    dict(draft=False, assets=[1], html_url="test"),
                    dict(object=dict(sha=sha)),
                ],
            ) as api,
            patch("deploy.publication.publish", return_value="test"),
            patch(
                "deploy.engine.api",
                return_value={"tag_name": ref, "draft": False, "prerelease": False},
            ) as lookup,
        ):
            self.e.tick()
            thread.return_value.start.assert_called_once()
            self.assertEqual(steps["publish"]["state"], "running")
            revision = self.e.revision
            reconcile(self.e, self.r, steps["publish"])
            lookup.assert_called_once_with(self.repo, "releases/tags/" + ref)
            product = self.e.data["products"][self.repo]
            self.assertEqual(product["latest"], ref)
            self.assertFalse(product["pending"])
            self.assertEqual(self.e.revision - revision, 3)
            self.e.tick()
            self.assertEqual(self.r["state"], "success")
            self.assertEqual(
                [x.kwargs for x in api.call_args_list if "POST" in x.args],
                [
                    dict(ref="refs/tags/" + ref, sha=sha),
                    {"ref": ref, "inputs[build_id]": 77},
                ],
            )
            self.assertEqual(
                self.e.call(
                    "start_deploy",
                    self.a | dict(configuration=dict(mode="release", version="1.0.1")),
                ),
                self.id,
            )

    def test_verify_restart_and_retry(self):
        steps = self.start(mode="release", version="1.0.1")
        for k in ("windows", "mac", "build"):
            finish(steps[k], "success")
        s = steps["publish"]
        s.update(state="running", start=time.time())
        with patch("deploy.engine.api", side_effect=TimeoutError()):
            self.e.verify_publication(self.r, s)
        self.assertGreater(s["next"], time.time())
        self.e.db.close()
        self.e = Engine(self.path)
        r = self.e.data["runs"][self.r["id"]]
        s = r["steps"]["publish"]
        public = {"tag_name": "v1.0.1", "draft": False, "prerelease": False}
        with (
            patch("deploy.github.reconcile") as dispatch,
            patch(
                "deploy.engine.api",
                side_effect=[
                    dict(public, draft=True),
                    dict(public, tag_name="v1.0.0"),
                    public,
                ],
            ) as lookup,
        ):
            self.e.remote(r, s)
            self.assertEqual(r["state"], "running")
            self.e.remote(r, s)
            self.assertEqual(r["state"], "failed")
            self.assertEqual(lookup.call_count, 2)
            p = self.e.data["products"][self.repo]
            p.update(sha="b" * 40, pending=True)
            args = {
                "repo": self.repo,
                "commit_sha": p["sha"],
                "configuration": {"mode": "release", "version": p["version"]},
            }
            with self.assertRaisesRegex(ValueError, "already published"):
                self.e.call("start_deploy", args)
            self.e.call("retry_step", {"run_id": r["id"], "step_id": "publish"})
            p.update(version="1.0.2")
            self.e.remote(r, s)
            self.assertEqual(r["state"], "success")
            self.assertTrue(p["pending"])
            self.assertEqual(p["latest"], "v1.0.1")
            dispatch.assert_not_called()
            p.update(version="1.0.1", latest=None, pending=True)
            with self.assertRaisesRegex(ValueError, "already published"):
                self.e.call("start_deploy", args)

    def test_failed_release(self):
        steps = self.start(mode="release", version="1.0.1")
        finish(steps["build"], "failed")
        with patch("deploy.engine.threading.Thread") as thread:
            self.e.tick()
            thread.assert_not_called()
        self.assertEqual(self.r["state"], "failed")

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
