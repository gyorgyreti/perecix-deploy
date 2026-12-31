import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
        repo.mkdir(parents=True)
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
        self.enterContext(
            patch.object(
                stage,
                "SOURCES",
                {k: stage.metadata(v)["sha256"] for k, v in fixture.items()},
            )
        )
        stage.git(
            repo, "--work-tree", str(repo), "-c", "core.autocrlf=false", "add", "."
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
        t["sha"] = stage.head(repo)
        (repo / "tools/boot_env.py").write_text("raise AssertionError")
        (repo / "local").touch()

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
            workshop=workshop_identity(tag, "sha256:" + "0" * 64),
        )
        files = {n: stage.metadata(n.encode()) for n in BUILD_FILES}
        t["build"] = proof(
            "build", BUILD_FILES, windows_inventory="1" * 64, **build_origin(t, files)
        )
        inputs = self.home / "home-cache" / t["run_id"] / t["build_id"] / "data/boot"
        inputs.mkdir(parents=True)
        for n in (IMAGE, *PI_OUTPUTS):
            (inputs / Path(n).name).write_bytes(n.encode())
        self.image = inputs / Path(IMAGE).name
        self.trial = repo / "data/boot/trial.json"
        self.trial.parent.mkdir(parents=True)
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
        self.enterContext(
            patch.object(stage.shutil, "disk_usage")
        ).return_value.free = 64 << 30
        if os.name == "nt":
            self.enterContext(patch.object(stage, "private"))
            self.enterContext(
                patch.object(stage, "open_input", lambda p: os.open(p, os.O_RDONLY))
            )
            self.enterContext(patch.object(stage.stat, "S_IMODE", return_value=0o600))
            for flag in ("O_NOFOLLOW", "O_NONBLOCK"):
                self.enterContext(patch.object(os, flag, 0, create=True))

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
            b"120000 blob " + oid + b"\ta",
            b"160000 commit " + oid + b"\ta",
        ):
            tree = first + b"\0" + row + b"b\0"
            with (
                self.subTest(first=first),
                patch.object(
                    stage, "SOURCES", {"a": "", "b": stage.metadata(b"")["sha256"]}
                ),
                patch.object(
                    stage,
                    "git",
                    side_effect=[sha.encode(), b"commit\n", tree, b"0", b""],
                ),
                self.assertRaises(ValueError),
            ):
                stage.sources(self.repo, sha)

    def test_unreviewed_source(self):
        with (
            patch.dict(stage.SOURCES, {"boot/sample/rules.py": "0" * 64}),
            self.assertRaises(ValueError),
        ):
            self.stage()
