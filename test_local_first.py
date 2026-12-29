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
from deploy.publication import publish, unpack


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

    def test_release_api_is_idempotent(self):
        r = self.start("release")
        s = r["steps"]["publish"]
        s.update(signed={"file": "sha256:abc"})
        rel = dict(
            id=1,
            draft=True,
            assets=[dict(name="file", digest="sha256:abc", state="uploaded")],
            tag_name="v1.0.1",
            html_url="fixture",
        )

        def fake(repo, path):
            if path.startswith("git/"):
                return dict(object=dict(sha=self.sha))
            if path.startswith("commits/"):
                return dict(sha=self.sha)
            return [rel]

        with (
            patch("deploy.publication.api", side_effect=fake),
            patch(
                "deploy.publication.run",
                return_value=json.dumps(rel | {"draft": False}),
            ) as call,
        ):
            r["dry"] = True
            with self.assertRaises(ValueError):
                publish(self.engine, r, s)
            r["dry"] = False
            self.assertEqual(publish(self.engine, r, s), "fixture")
            rel["draft"] = False
            self.assertEqual(publish(self.engine, r, s), "fixture")
            call.assert_called_once()
            self.assertIn("PATCH", call.call_args.args)
