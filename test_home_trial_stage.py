import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_home_export as fixtures
from deploy import home_trial_stage as stage
from deploy.home import BUILD_FILES, IMAGE, PI_OUTPUTS, WEB_INPUTS, workshop_identity
from deploy.home_evidence import build_origin, identity, seal
from deploy.home_vm import RUNNER


class TrialStage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        t = {
            "repo": "perecix-home",
            "run_id": "a" * 32,
            "id": "b" * 32,
            "step": "update",
            "version": "1.2.3",
            "web_id": "c" * 32,
            "payload_id": "d" * 32,
            "build_id": "e" * 32,
            "batch": "e" * 32,
        }
        self.task = t
        repo = self.repo = self.home / "work" / t["id"]
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        fixture = {name: b"" for name in stage.SOURCES}
        fixture["tools/boot_env.py"] = b"""import argparse
from tools.update_trial import check
p=argparse.ArgumentParser()
p.add_argument('command', choices=['update'])
p.add_argument('--trial-id')
p.add_argument('--manifest')
check(p.parse_args())
"""
        fixture["tools/update_trial.py"] = b"""import json
def check(args):
    with open(args.manifest) as f:
        assert len(json.load(f)) == 3
    print(args.trial_id)
"""
        for name, data in fixture.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_bytes(data)
        self.commit_sources()
        self.authorize()
        (repo / "tools/boot_env.py").write_text("raise AssertionError")
        (repo / "local").touch()

        self.enterContext(
            patch.object(stage.shutil, "disk_usage")
        ).return_value.free = 64 << 30
        if os.name == "nt":
            # Windows lstat reports creation time, fstat may report change time.
            stamp = stage.stamp
            self.enterContext(
                patch.object(stage, "stamp", lambda info: stamp(info)[:-1])
            )
            self.enterContext(patch.object(stage, "private"))
            self.enterContext(
                patch.object(stage, "open_input", lambda p: os.open(p, os.O_RDONLY))
            )
            self.enterContext(patch.object(stage.stat, "S_IMODE", return_value=0o600))
            for flag in ("O_NOFOLLOW", "O_NONBLOCK"):
                self.enterContext(patch.object(os, flag, 0, create=True))

    def commit_sources(self):
        repo = self.repo
        stage.git(
            repo,
            "--work-tree",
            str(repo),
            "-c",
            "core.autocrlf=false",
            "add",
            *stage.SOURCES,
        )
        stage.git(
            repo,
            "--work-tree",
            str(repo),
            "-c",
            "user.name=Perecix",
            "-c",
            "user.email=info@perecix.hu",
            "commit",
            "-qm",
            "Fixture",
        )

    def authorize(self, iid="sha256:" + "0" * 64):
        repo, t = self.repo, self.task
        t["sha"] = stage.head(repo)

        def proof(step, names, **extra):
            return seal(
                dict(
                    identity(dict(t, step=step, id=t[step_id[step]])),
                    files={n: stage.metadata(n.encode()) for n in names},
                    **extra,
                )
            )

        step_id = {"mac": "web_id", "arm64": "payload_id", "build": "build_id"}
        t["web"] = proof("mac", WEB_INPUTS)
        tag = ":deploy-" + "f" * 32
        t["payload"] = proof(
            "arm64",
            PI_OUTPUTS,
            web_id=t["web_id"],
            web_manifest_sha256=t["web"]["manifest_sha256"],
            PERECIX_BOOT_TAG=tag,
            workshop=workshop_identity(tag, iid),
        )
        files = {n: stage.metadata(n.encode()) for n in BUILD_FILES}
        t["build"] = proof(
            "build", BUILD_FILES, windows_inventory="1" * 64, **build_origin(t, files)
        )
        inputs = self.home / "home-cache" / t["run_id"] / t["build_id"] / "data/boot"
        inputs.mkdir(parents=True, exist_ok=True)
        for n in (IMAGE, *PI_OUTPUTS):
            (inputs / Path(n).name).write_bytes(n.encode())
        self.image = inputs / Path(IMAGE).name
        self.trial = repo / "data/boot/trial.json"
        self.trial.parent.mkdir(parents=True, exist_ok=True)
        self.trial.write_bytes(
            json.dumps({Path(n).name: files[n] for n in (IMAGE, *PI_OUTPUTS)}).encode()
        )
        self.argv = [
            RUNNER,
            "--inputs",
            str(inputs),
            "--workshop",
            tag,
            "--",
            "python3",
            "-m",
            "tools.boot_env",
            "update",
            "--trial-id",
            t["id"],
            "--manifest",
            "data/boot/trial.json",
        ]

    def stage(self):
        return stage.stage_trial(
            self.home, self.argv, self.repo, home=self.home, task=self.task
        )

    def test_entry(self):
        root, receipt = self.stage()
        actual = {
            p.relative_to(root).as_posix(): stage.metadata(p.read_bytes())
            for p in root.rglob("*")
            if p.is_file()
        }
        self.assertEqual(actual, receipt["files"])
        self.assertEqual(len(actual), 24)
        code = "import sys,runpy;sys.path.insert(0,'.');runpy.run_module('tools.boot_env',run_name='__main__')"
        output = subprocess.check_output(
            [sys.executable, "-I", "-B", "-S", "-c", code, *self.argv[9:]],
            cwd=root,
            timeout=5,
        )
        self.assertEqual(output.decode().strip(), self.task["id"])

    def test_bad_input(self):
        for path in (self.image, self.trial):
            original = path.read_bytes()
            path.write_bytes(b"x" + original[1:])
            with self.assertRaises(ValueError):
                self.stage()
            self.assertFalse(list(self.home.glob(".trial-*")))
            path.write_bytes(original)
        (self.home / "alias").hardlink_to(self.image)
        with self.assertRaises(ValueError):
            self.stage()

    def test_mutation(self):
        write = stage.write

        def change(target, *args):
            write(target, *args)
            if target.name == "trial.json":
                self.image.write_bytes(b"changed")

        with patch.object(stage, "write", change), self.assertRaises(ValueError):
            self.stage()

    def test_wrong_head(self):
        with (
            patch.object(stage, "head", return_value="0" * 40),
            self.assertRaises(ValueError),
        ):
            self.stage()

    def test_invalid_tree(self):
        sha = self.task["sha"]
        oid = b"0" * 40
        row = b"100644 blob " + oid + b"\t"
        for first in (
            row + b"../a",
            row + b"b",
            row + b".git/config",
            row + b".env",
            b"120000 blob " + oid + b"\ta",
            b"160000 commit " + oid + b"\ta",
        ):
            tree = first + b"\0" + row + b"b\0"
            with (
                self.subTest(first=first),
                patch.object(stage, "SOURCES", ("a", "b")),
                patch.object(
                    stage,
                    "git",
                    side_effect=[sha.encode(), b"commit\n", tree, b"0", b""],
                ),
                self.assertRaises(ValueError),
            ):
                stage.sources(self.repo, sha)

    def test_next_commit(self):
        _, old = self.stage()
        name = "tools/boot_env.py"
        changed = (self.repo / name).read_bytes()
        self.commit_sources()
        with self.assertRaises(ValueError):
            self.stage()
        self.authorize()
        root, new = self.stage()
        self.assertEqual((root / name).read_bytes(), changed)
        self.assertEqual(new["files"][name], stage.metadata(changed))
        self.assertNotEqual(old["files"][name], new["files"][name])
        self.assertFalse((root / "local").exists())

    def test_corrupt_blob(self):
        sha = self.task["sha"]
        tree = b"100644 blob " + b"0" * 40 + b"\ta\0"
        with (
            patch.object(stage, "SOURCES", ("a",)),
            patch.object(
                stage,
                "git",
                side_effect=[sha.encode(), b"commit\n", tree, b"1", b"blob\n", b"x"],
            ),
            self.assertRaises(ValueError),
        ):
            stage.sources(self.repo, sha)

    def test_unknown_stops_cleanup(self):
        def inject(target, *args):
            (target.parents[2] / "unknown").touch()
            raise ValueError

        with patch.object(stage, "write", inject), self.assertRaises(ValueError):
            self.stage()
        self.assertEqual(len(list(self.home.glob(".trial-*/unknown"))), 1)

    def bundle_fixture(self):
        fake = fixtures.ExportTest()
        fake.setUp()
        self.addCleanup(fake.doCleanups)
        self.authorize(fake.pin["id"])
        pin = self.task["build"]["workshop"]
        fake.image["RepoTags"] = [pin["tag"]]
        fake.env.update(
            ROW=json.dumps([fake.image]),
            PERECIX_BOOT_TAG=self.argv[4],
            TOKEN="never-stage-this",
        )
        (fake.root / "fixture").write_bytes(fixtures.archive(fake.files))
        self.fake = fake

    def bundle(self):
        return stage.stage_bundle(
            self.home,
            self.argv,
            self.repo,
            home=self.home,
            task=self.task,
            docker=self.fake.cli,
            env=self.fake.env,
        )

    def test_bundle(self):
        self.bundle_fixture()
        root, receipt, expected, owned = self.bundle()
        raw = (root / "manifest.json").read_bytes()
        body = json.loads(raw)
        self.assertEqual(stage.metadata(raw)["sha256"], expected)
        self.assertEqual(seal(body), json.loads(receipt))
        self.assertNotIn(b"never-stage-this", receipt)
        self.assertEqual(body["sha"], self.task["sha"])
        self.assertEqual(body["build_id"], self.task["build_id"])
        self.assertEqual(
            body["archive"],
            seal(
                dict(
                    body["files"]["workshop.tar"],
                    workshop=self.task["build"]["workshop"],
                    run_id=self.task["run_id"],
                    task_id=self.task["id"],
                )
            ),
        )
        actual = {
            p.relative_to(root).as_posix(): stage.metadata(p.read_bytes())
            for p in root.rglob("*")
            if p.is_file()
        }
        actual.pop("manifest.json")
        self.assertEqual(actual, body["files"])
        self.assertEqual(len(actual), 25)
        stage.cleanup(owned)
        self.assertFalse(root.exists())

    def test_bundle_rejection(self):
        self.bundle_fixture()
        fake = self.fake
        with patch.object(
            stage, "sources", return_value={n: b"" for n in stage.SOURCES}
        ):
            stage.shutil.disk_usage.return_value.free = stage.RESERVE + stage.LIMIT
            with self.assertRaises(ValueError):
                self.bundle()
            self.assertFalse((fake.root / "called").exists())
            stage.shutil.disk_usage.return_value.free = 64 << 30
            fake.env["FAIL"] = "1"
            with self.assertRaises(ValueError):
                self.bundle()
            self.assertFalse(list(self.home.glob(".trial-*")))
            del fake.env["FAIL"]
            original = stage.export_workshop

            def corrupt(*args, **kwargs):
                path, record = original(*args, **kwargs)
                path.write_bytes(b"x" * record["size"])
                return path, record

            with (
                patch.object(stage, "export_workshop", side_effect=corrupt) as save,
                self.assertRaises(ValueError),
            ):
                self.bundle()
            save.assert_called_once()
            self.assertFalse(list(self.home.glob(".trial-*")))

            def missing(*args, **kwargs):
                path, record = original(*args, **kwargs)
                path.unlink()
                return path, record

            with (
                patch.object(stage, "export_workshop", side_effect=missing) as save,
                self.assertRaises(FileNotFoundError),
            ):
                self.bundle()
            save.assert_called_once()
            # Missing owned entries stop cleanup, leaving the private root unshared.
            self.assertEqual(len(list(self.home.glob(".trial-*"))), 1)
