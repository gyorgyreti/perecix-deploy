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
                "id": int(name),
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
        with patch.dict(self.files[0], id=99), self.assertRaises(ValueError):
            decide(self.expected, self.snapshot, saved)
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
            (self.files[0], {"id": True}),
            (self.files[0], {"id": 2}),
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

    def test_one_operation(self):
        from unittest.mock import Mock

        from deploy.home_release import publish_one

        writer = Mock()
        upload = Mock()
        stored = None

        def persist(old, new):
            nonlocal stored
            if old != stored:
                return False
            stored = json.loads(json.dumps(new))
            return True

        def step():
            return publish_one(
                None,
                lambda *_: self.snapshot,
                *([None] * 6),
                stored,
                checkpoint=persist,
                writer=writer,
                upload=upload,
            )

        repo = self.expected["repo"]
        with (
            patch(
                "deploy.home_release._verified",
                return_value=(self.expected, self.expected["assets"]),
            ),
            patch("deploy.home_release._check_file", return_value="file"),
        ):
            writer.create_ref.side_effect = TimeoutError
            self.assertEqual(step()[1], "unconfirmed")
            self.assertEqual(step()[1], "unconfirmed")
            writer.create_ref.assert_called_once_with(
                repo, ref=self.ref["ref"], sha=self.expected["commit"]
            )
            self.snapshot["tag"] = self.ref

            def draft(*args, **kwargs):
                self.snapshot["releases"].append(self.release)
                raise TimeoutError

            writer.create_release.side_effect = draft
            self.assertEqual(step()[1], "ready")
            writer.create_release.assert_called_once_with(
                repo,
                draft=True,
                prerelease=False,
                tag_name=self.expected["tag"],
                target_commitish=self.expected["commit"],
            )
            self.assertFalse(upload.called)

            def attach(repo, rid, **kwargs):
                self.release["assets"].append(self.files[len(self.release["assets"])])
                raise TimeoutError

            upload.side_effect = attach
            for i, item in enumerate(self.files, 1):
                self.assertEqual(step()[1], "ready")
                self.assertEqual(upload.call_count, i)
                upload.assert_called_with(
                    repo,
                    42,
                    name=item["name"],
                    path="file",
                    clobber=False,
                    **self.expected["assets"][item["name"]],
                )

            def publish(*args, **kwargs):
                self.release["draft"] = False
                raise TimeoutError

            writer.publish.side_effect = publish
            self.assertEqual(step()[1], "success")
            self.assertEqual(step()[1], "success")
            writer.publish.assert_called_once_with(repo, 42, draft=False)

    def test_checkpoint_drift(self):
        from unittest.mock import Mock

        from deploy.home_release import publish_one

        self.snapshot.update(tag=self.ref, releases=[self.release])
        self.release.update(assets=self.files)
        writer = Mock()
        for target, change in (
            (self.snapshot, {"complete": False}),
            (self.snapshot, {"repo": "other"}),
            (self.release, {"id": 43, "url": self.release["url"][:-1] + "3"}),
            (self.files[0], {"digest": "foreign"}),
            (self.release, {"assets": self.files[:-1]}),
            (self.ref["object"], {"sha": "b" * 40}),
            (None, {}),
        ):

            def persist(*args, target=target, change=change):
                if target is None:
                    return False
                target.update(change)
                return True

            with (
                patch.dict(target if target is not None else {}),
                patch(
                    "deploy.home_release._verified",
                    return_value=(self.expected, self.expected["assets"]),
                ),
                self.assertRaises(ValueError),
            ):
                publish_one(
                    None,
                    lambda *_: self.snapshot,
                    *([None] * 7),
                    checkpoint=persist,
                    writer=writer,
                    upload=writer,
                )
        self.assertFalse(writer.mock_calls)
