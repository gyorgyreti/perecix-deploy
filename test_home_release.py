"""Offline publication observations and restart recovery."""

import json
import unittest
from unittest.mock import patch

from deploy.home_release import decide


class Release(unittest.TestCase):
    def setUp(self):
        repo = "example/home"
        sha = "a" * 40
        self.expected = {
            "repo": repo,
            "tag": "v1.2.3",
            "commit": sha,
            "assets": {str(i): {"size": i, "sha256": str(i) * 64} for i in range(1, 9)},
        }
        self.ref = {"ref": "refs/tags/v1.2.3", "object": {"type": "commit", "sha": sha}}
        self.files = [
            {
                "name": name,
                "state": "uploaded",
                "size": pin["size"],
                "digest": "sha256:" + pin["sha256"],
            }
            for name, pin in self.expected["assets"].items()
        ]
        self.release = {
            "id": 42,
            "url": f"https://api.github.com/repos/{repo}/releases/42",
            "tag_name": "v1.2.3",
            "target_commitish": sha,
            "draft": True,
            "prerelease": False,
            "assets": [],
        }
        self.snapshot = {"complete": True, "repo": repo, "tag": None, "releases": []}

    def test_restart(self):
        saved = None

        def step(op):
            nonlocal saved
            state, status = decide(self.expected, self.snapshot, saved)
            self.assertEqual(status, "ready")
            self.assertEqual(state["intent"]["op"], op)
            saved = json.loads(json.dumps(state))
            self.assertEqual(
                decide(self.expected, self.snapshot, saved), (saved, "unconfirmed")
            )

        step("tag")
        self.snapshot["tag"] = self.ref
        step("draft")
        self.snapshot["releases"].append(self.release)
        for item in self.files:
            step("upload")
            self.assertEqual(saved["intent"]["name"], item["name"])
            self.release["assets"].append(item)
        step("publish")
        with (
            patch.dict(self.release, id=43, url=self.release["url"][:-1] + "3"),
            self.assertRaises(ValueError),
        ):
            decide(self.expected, self.snapshot, saved)
        self.release["draft"] = False
        done, status = decide(self.expected, self.snapshot, saved)
        self.assertEqual(status, "success")
        self.assertEqual(decide(self.expected, self.snapshot, done), (done, status))
        with patch.dict(self.expected, run_id="other"), self.assertRaises(ValueError):
            decide(self.expected, self.snapshot, done)

    def test_conflicts(self):
        self.snapshot.update(tag=self.ref, releases=[self.release])
        self.release.update(assets=self.files, draft=False)
        for target, change in (
            (self.snapshot, {"complete": False}),
            (self.snapshot, {"releases": [self.release] * 2}),
            (self.ref["object"], {"type": "tag"}),
            (self.ref["object"], {"sha": "b" * 40}),
            (self.release, {"url": "foreign"}),
            (self.release, {"target_commitish": "main"}),
            (self.release, {"tag_name": "other"}),
            (self.release, {"assets": self.files[:-1]}),
            (self.release, {"assets": self.files * 2}),
            (self.files[0], {"name": "foreign"}),
            (self.files[0], {"size": True}),
            (self.files[0], {"state": "starter"}),
            (self.files[0], {"digest": "sha256:" + "0" * 64}),
        ):
            with (
                self.subTest(change=change),
                patch.dict(target, change),
                self.assertRaises(ValueError),
            ):
                decide(self.expected, self.snapshot)
        del self.files[0]["digest"]
        with self.assertRaises(ValueError):
            decide(self.expected, self.snapshot)
