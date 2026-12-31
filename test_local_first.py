"""Exercise disconnects and publishing without contacting production services."""

import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from deploy.engine import Engine, advance
from deploy.publication import unpack


class LocalFirst(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(":memory:")
        self.addCleanup(self.engine.db.close)
        self.repo = "perecix-notes"
        self.sha = "a" * 40
        self.engine.data["products"][self.repo] = dict(
            repo=self.repo, sha=self.sha, pending=True, version="1.0.1"
        )
        self.msg = dict(os="test", capabilities=["notes", "android"])

    def start(self, mode="trial", **fields):
        rid = self.engine.call(
            "start_deploy",
            dict(
                repo=self.repo,
                commit_sha=self.sha,
                configuration=dict(mode=mode, version="1.0.1", **fields),
            ),
        )["run_id"]
        return self.engine.data["runs"][rid]

    def test_explicit_offline_release(self):
        self.engine.heartbeat("windows", self.msg)
        run = self.start("release", mac="mac", windows="github", android="mac")
        advance(run, self.engine.workers)
        self.assertEqual(
            self.engine.summary(run)["locations"],
            dict(
                windows="windows",
                android="windows",
                mac="github",
                build="github",
                publish="github",
            ),
        )
        self.assertEqual(run["steps"]["mac"]["reason"], "offline")
        self.assertEqual(run["steps"]["android"]["reason"], "other_local")
        self.assertTrue(run["approved"])

    def test_busy_is_not_offline(self):
        self.engine.heartbeat("windows", self.msg)
        run = self.start(android="mac")
        task = self.engine.heartbeat("windows", self.msg)["task"]
        self.engine.heartbeat(
            "windows", self.msg | dict(result=dict(id=task["id"], state="running"))
        )
        run["start"] -= 800
        advance(run, self.engine.workers)
        self.assertEqual(run["steps"]["android"]["state"], "waiting")
        self.assertEqual(run["steps"]["android"]["where"], "windows")

    def test_no_cloud_in_local_trial(self):
        self.engine.heartbeat("windows", self.msg)
        with self.assertRaises(ValueError):
            self.start("local", mac="mac")
        self.assertFalse(self.engine.data["runs"])

    def test_infrastructure_can_move_but_failure_stops(self):
        for h in ["mac", "windows"]:
            self.engine.heartbeat(h, self.msg)
        run = self.start("release", android="mac")
        for h in ["mac", "windows"]:
            run["steps"][h]["state"] = "success"
        t = self.engine.heartbeat("mac", self.msg)["task"]
        self.engine.heartbeat(
            "mac", self.msg | dict(result=dict(id=t["id"], state="infra"))
        )
        moved = self.engine.heartbeat("windows", self.msg)["task"]
        self.assertNotEqual(t["id"], moved["id"])
        self.assertEqual(moved["step"], "android")
        self.engine.heartbeat(
            "windows",
            self.msg
            | dict(result=dict(id=moved["id"], state="failed", log="bad assertion")),
        )
        self.engine.tick()
        self.assertEqual(run["state"], "failed")
        self.assertNotIn("intent", run["steps"]["publish"])

    def test_archive(self):
        names = ["app-setup.exe", "app.app.tar.gz", "app.dmg", "app.apk"]
        rooturl = (
            "https://github.com/gyorgyreti/perecix-notes/releases/download/v1.0.1/"
        )
        for bad in ["", "../extra"]:
            f = io.BytesIO()
            with zipfile.ZipFile(f, "w") as z:
                for n in names:
                    z.writestr(n, b"fixture")
                if bad:
                    z.writestr(bad, b"fixture")
                z.writestr(
                    "latest.json",
                    json.dumps(
                        dict(
                            version="1.0.1",
                            platforms={
                                n: dict(url=rooturl + n, signature="fixture")
                                for n in names[:2]
                            },
                        )
                    ),
                )
            digest = "sha256:" + hashlib.sha256(f.getvalue()).hexdigest()
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError):
                    unpack(
                        io.BytesIO(f.getvalue()), Path(tmp), "wrong", "1.0.1", self.repo
                    )
                if bad:
                    with self.assertRaises(ValueError):
                        unpack(
                            io.BytesIO(f.getvalue()),
                            Path(tmp),
                            digest,
                            "1.0.1",
                            self.repo,
                        )
                else:
                    self.assertEqual(
                        len(
                            unpack(
                                io.BytesIO(f.getvalue()),
                                Path(tmp),
                                digest,
                                "1.0.1",
                                self.repo,
                            )
                        ),
                        5,
                    )

    def test_windows_only_archive(self):
        from deploy import publication
        from deploy.profiles import profile

        repo, name = "perecix-scripts", "scripts-setup.exe"
        only = {repo: profile("Perecix-Scripts", hosts=("windows",))}
        self.enterContext(patch.dict(publication.PRODUCTS, only))
        url = f"https://github.com/gyorgyreti/{repo}/releases/download/v1.0.1/{name}"
        for names, good in [([name], True), (["other.dmg"], False)]:
            f = io.BytesIO()
            with zipfile.ZipFile(f, "w") as z:
                for n in names:
                    z.writestr(n, b"fixture")
                z.writestr(
                    "latest.json",
                    json.dumps(
                        dict(
                            version="1.0.1",
                            platforms=dict(windows=dict(url=url, signature="fixture")),
                        )
                    ),
                )
            digest = "sha256:" + hashlib.sha256(f.getvalue()).hexdigest()
            args = (io.BytesIO(f.getvalue()),)
            with tempfile.TemporaryDirectory() as tmp:
                if good:
                    self.assertEqual(
                        len(unpack(*args, Path(tmp), digest, "1.0.1", repo)), 2
                    )
                else:
                    with self.assertRaises(ValueError):
                        unpack(*args, Path(tmp), digest, "1.0.1", repo)

    def failed_publish(self):
        r = self.start("release")
        for step in r["steps"].values():
            step.update(state="success")
        r.update(state="failed")
        r["steps"]["build"].update(remote=10, artifacts=[{"name": "tested"}])
        s = r["steps"]["publish"]
        s.update(
            state="failed",
            intent="v1.0.1",
            remote=11,
            log="TLS handshake timeout",
            jobs=[{"status": "success"}],
        )
        return r, s, {"run_id": r["id"], "step_id": "publish"}

    def test_publication_retry_guard(self):
        r, s, args = self.failed_publish()
        self.assertEqual(
            self.engine.call("snapshot", {}, True)["publication_blocks"][r["id"]], ""
        )
        for key, bad in [
            ("jobs", [{"status": "failure"}]),
            ("intent", "v9"),
            ("remote", None),
            ("uncertain", True),
        ]:
            with (
                patch.dict(s, {key: bad}),
                self.assertRaisesRegex(ValueError, "signing"),
            ):
                self.engine.call("retry_step", args)
        with (
            patch.dict(r, approved=False),
            self.assertRaisesRegex(ValueError, "approval"),
        ):
            self.engine.call("retry_step", args)
        self.engine.data["products"][self.repo]["sha"] = "c" * 40
        with self.assertRaisesRegex(ValueError, "main"):
            self.engine.call("retry_step", args)

    def test_publication_network_limit(self):
        r, s, args = self.failed_publish()
        self.engine.call("retry_step", args)
        with (
            patch(
                "deploy.publication.api",
                side_effect=TimeoutError("TLS handshake timeout"),
            ),
            patch("deploy.github.reconcile") as dispatch,
        ):
            for i in range(3):
                self.engine.remote(r, s)
                if i < 2:
                    self.assertGreater(s["next"], 0)
                    self.assertEqual(r["state"], "running")
            self.assertEqual(r["state"], "failed")
            dispatch.assert_not_called()

    def test_release_api_is_idempotent(self):
        r, s, args = self.failed_publish()
        tag = s["intent"]
        files = {"one": "sha256:abc", "two": "sha256:def"}
        rel = {
            "id": 7,
            "draft": True,
            "prerelease": False,
            "assets": [],
            "tag_name": tag,
            "target_commitish": self.sha,
            "html_url": "fixture",
        }
        releases = []
        writes = []

        def fake(repo, path):
            if path.startswith("git/"):
                return {"object": {"type": "commit", "sha": self.sha}}
            if path.startswith("contents/"):
                return {"content": ""}
            if path == "commits/main":
                return {"sha": self.sha}
            if path.startswith("releases?"):
                return releases
            if path in ("releases/7", "releases/tags/" + tag):
                return rel
            raise AssertionError(path)

        def write(*cmd, **kwargs):
            if "POST" in cmd:
                releases.append(rel)
                writes.append("draft")
                return json.dumps(rel)
            if "upload" in cmd:
                asset = cmd[6][2:]
                rel["assets"].append(
                    {"name": asset, "digest": files[asset], "state": "uploaded"}
                )
                writes.append(asset)
                if asset == "one":
                    raise RuntimeError("TLS handshake timeout")
                return ""
            self.assertIn("PATCH", cmd)
            writes.append("publish")
            rel["draft"] = False
            raise TimeoutError("Lost PATCH response")

        with (
            patch("deploy.publication.api", side_effect=fake),
            patch("deploy.engine.api", side_effect=fake),
            patch("deploy.publication.validate_source", return_value={"id": 3}),
            patch("deploy.publication.download", return_value=files),
            patch("deploy.publication.run", side_effect=write),
            patch("deploy.github.reconcile") as dispatch,
        ):
            self.engine.call("retry_step", args)
            self.engine.call("retry_step", args, True)
            for _ in range(3):
                self.engine.remote(r, s)
                self.engine.data = json.loads(
                    self.engine.db.execute(
                        "SELECT body FROM state WHERE id=1"
                    ).fetchone()[0]
                )
                r = self.engine.data["runs"][r["id"]]
                s = r["steps"]["publish"]
            self.assertEqual(writes, ["draft", "one", "two", "publish"])
            self.assertEqual(r["state"], "success")
            self.assertEqual(s["history"][0]["log"], "TLS handshake timeout")
            self.assertFalse(self.engine.data["products"][self.repo]["pending"])
            dispatch.assert_not_called()

    def test_reject_mismatched_asset(self):
        from deploy.publication import missing_assets

        rel = {
            "tag_name": "v1",
            "draft": True,
            "prerelease": False,
            "assets": [{"name": "one", "state": "uploaded", "digest": "wrong"}],
        }
        with self.assertRaisesRegex(ValueError, "mismatched"):
            missing_assets(rel, "v1", {"one": "expected"})
