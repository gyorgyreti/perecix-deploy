import errno
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import test_home_export as fixtures
from deploy import home_receive as receive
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
            json.dumps(
                {Path(n).name: files[n] for n in (IMAGE, *PI_OUTPUTS)}, sort_keys=True
            ).encode()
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

    def receiver(self):
        self.bundle_fixture()
        root, receipt, expected, _ = self.bundle()
        guest = receive.guest
        target = self.home / "perecix-workshop"
        for key, value in (("ROOT", self.home), ("STAGE", target)):
            self.enterContext(patch.object(guest, key, value))
        self.enterContext(patch.object(guest, "check_marker"))
        self.enterContext(patch.object(guest, "private"))
        self.enterContext(
            patch.object(receive, "mounted", return_value=nullcontext(root))
        )
        if os.name == "nt":
            self.enterContext(patch.object(receive, "entries", os.listdir))
            self.enterContext(patch.object(receive, "stamp", stage.stamp))
            self.enterContext(patch.object(receive, "open_input", stage.open_input))
        importer = self.enterContext(patch.object(guest, "import_workshop"))

        def run(data=receipt, seal=expected):
            return receive.receive_bundle(
                data,
                expected_seal=seal,
                task=self.task,
                boot="12345678-1234-4234-8234-123456789abc",
            )

        return root, target, receipt, importer, run

    def guest_fixture(self):
        from deploy import home_guest as entry

        _, target, receipt, importer, _ = self.receiver()
        boot = "12345678-1234-4234-8234-123456789abc"
        request = {
            "run": self.task["run_id"],
            "task": self.task,
            "boot": boot,
            "receipt": receipt,
            "expected_seal": json.loads(receipt)["manifest_sha256"],
        }
        marker = self.home / "marker"
        for obj, key, value in (
            (receive.guest, "MARKER", marker),
            (receive.guest, "current_boot", lambda: boot),
            (receive, "MOUNT", self.home / "mount"),
            (entry, "CONTAINER_MARKERS", (self.home / "container",)),
            (entry, "private", Mock()),
            (os, "getgid", lambda: 0),
            (os, "getegid", lambda: 0),
        ):
            self.enterContext(patch.object(obj, key, value, create=True))
        importer.return_value = {
            "HOME_WORKSHOP_ID": self.task["build"]["workshop"]["id"],
            "PERECIX_BOOT_TAG": self.argv[4],
        }
        process = self.enterContext(patch.object(subprocess, "run"))
        process.side_effect = [
            subprocess.CompletedProcess([], 1, b"none\n"),
            subprocess.CompletedProcess([], 0),
        ]
        return entry.run_update, request, marker, target, importer, process

    def test_guest_entry(self):
        run, request, marker, target, importer, process = self.guest_fixture()
        passed = {"status": "passed", "retry": False, "detail": ""}
        self.assertEqual(run(**request), passed)
        self.assertEqual(
            marker.read_bytes(), (request["boot"] + " " + self.task["id"]).encode()
        )
        self.assertEqual(process.call_count, 2)
        call = process.call_args
        self.assertEqual(call.args, (self.argv[6:],))
        self.assertEqual(call.kwargs["cwd"], target / "checkout")
        self.assertEqual(
            call.kwargs["env"],
            dict(
                importer.return_value,
                PATH="/usr/bin:/bin",
                PYTHONNOUSERSITE="1",
                PYTHONUNBUFFERED="1",
            ),
        )
        self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(call.kwargs["stdout"].name, str(target / "update.log"))
        self.assertEqual(call.kwargs["stderr"], subprocess.STDOUT)
        self.assertEqual(call.kwargs["timeout"], 3600)
        self.stopped(run(**request), "home_guest.")
        importer.assert_called_once()
        self.assertEqual(process.call_count, 2)

    def stopped(self, result, place):
        detail = result.pop("detail")
        self.assertEqual(result, {"status": "stopped", "retry": False})
        self.assertIn(place, detail)
        self.assertNotIn(str(self.home), detail)

    def test_guest_reject(self):
        run, request, marker, target, importer, process = self.guest_fixture()
        for change in (
            {"run": "0" * 32},
            {"task": dict(self.task, argv=[])},
            {"boot": "12345678-1234-4234-8234-123456789abd"},
            {"receipt": request["receipt"] + b" "},
            {"expected_seal": "0" * 64},
        ):
            self.stopped(run(**dict(request, **change)), "home_guest.run_update")
        for path in (
            target,
            receive.MOUNT,
            self.home / "container",
            self.home / ("perecix-update-" + self.task["id"]),
            marker,
        ):
            path.write_bytes(b"old")
            self.stopped(run(**request), "home_guest._preflight")
            self.assertEqual(path.read_bytes(), b"old")
            path.unlink()
        process.assert_not_called()
        process.side_effect = [subprocess.CompletedProcess([], 0, b"docker\n")]
        self.stopped(run(**request), "home_guest._preflight")
        self.assertFalse(marker.exists())
        importer.assert_not_called()

    def test_guest_failure(self):
        run, request, _, _, _, process = self.guest_fixture()

        def update(command, *, stdout, **kwargs):
            if command[0] != "python3":
                return subprocess.CompletedProcess([], 1, b"none\n")
            stdout.write(b"x" * 2000 + b"\nGood\x1b\xc3\nMissing phase\n")
            return subprocess.CompletedProcess([], 1)

        process.side_effect = update
        result = run(**request)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["detail"]), 1500)
        self.assertTrue(result["detail"].endswith("\nGood??\nMissing phase\n"))
        self.assertEqual(process.call_count, 2)

    def test_guest_progress(self):
        run, request, _, _, _, process = self.guest_fixture()
        sent = []

        def update(command, *, stdout, **kwargs):
            if command[0] != "python3":
                return subprocess.CompletedProcess([], 1, b"none\n")
            stdout.write(b"cut 1: OK\n\n")
            stdout.flush()
            for _ in range(500):  # It has to arrive while the trial still runs
                if sent:
                    break
                time.sleep(0.01)
            self.assertEqual(sent, [b"+ cut 1: OK\n"])
            stdout.write(b"cut 2\x1b\n" + b"y" * 300)
            stdout.flush()
            return subprocess.CompletedProcess([], 0)

        process.side_effect = update
        self.assertEqual(run(**request, send=sent.append)["status"], "passed")
        self.assertEqual(sent[1:], [b"+ cut 2?\n", b"+ " + b"y" * 200 + b"\n"])

    def test_guest_progress_is_bounded(self):
        from deploy import home_guest as entry

        path = self.home / "log"
        path.write_bytes(b"z" * 5000 + b"\n" + b"line\n" * 50000)
        sent, done = [], threading.Event()
        done.set()
        entry.follow(path, sent.append, done)
        self.assertGreater(len(sent), 5000)
        self.assertLess(sum(map(len, sent)), entry.PROGRESS + 1)
        broken = Mock(side_effect=BrokenPipeError)
        with entry.progress(path, broken):
            pass
        broken.assert_called_once()

    def test_guest_timeout(self):
        run, request, _, _, _, process = self.guest_fixture()
        process.side_effect = [
            subprocess.CompletedProcess([], 1, b"none\n"),
            subprocess.TimeoutExpired("secret", 1),
        ]
        result = run(**request)
        self.assertEqual(result["status"], "timeout")
        self.assertRegex(
            result["detail"], r"^\nTimeoutExpired > home_guest\.run_update\.\d+$"
        )
        self.assertEqual(process.call_count, 2)

    def test_guest_source_changed(self):
        run, request, _, target, importer, process = self.guest_fixture()

        def change(*args, **kwargs):
            (target / "checkout/tools/boot_env.py").write_bytes(b"changed")
            return importer.return_value

        importer.side_effect = change
        self.stopped(run(**request), "home_guest.")
        importer.assert_called_once()
        process.assert_called_once()

    def test_guest_space(self):
        run, request, _, _, importer, process = self.guest_fixture()

        def fill(*args, **kwargs):
            stage.shutil.disk_usage.return_value.free = (32 << 30) - 1
            return importer.return_value

        importer.side_effect = fill
        self.stopped(run(**request), "home_guest.")
        importer.assert_called_once()
        process.assert_called_once()

    def test_guest_wrong_import(self):
        run, request, _, _, importer, process = self.guest_fixture()
        importer.return_value["PERECIX_BOOT_TAG"] = ":deploy-" + "9" * 32
        self.stopped(run(**request), "home_guest.")
        importer.assert_called_once()
        process.assert_called_once()

    def test_receive(self):
        root, target, receipt, importer, run = self.receiver()
        checkout, _ = run()
        self.assertEqual(checkout, target / "checkout")
        record = json.loads(receipt)
        for name in record["files"]:
            dest = target if name == "workshop.tar" else checkout
            self.assertEqual((dest / name).read_bytes(), (root / name).read_bytes())
        self.assertEqual(list(target.rglob("workshop.tar")), [target / "workshop.tar"])
        importer.assert_called_once()
        self.assertEqual(json.loads(importer.call_args.args[0]), record["archive"])
        self.assertEqual(
            importer.call_args.kwargs["expected_seal"],
            record["archive"]["manifest_sha256"],
        )
        with self.assertRaises(FileExistsError):
            run()

    def test_receive_rejection(self):
        root, target, receipt, importer, run = self.receiver()
        with self.assertRaises(ValueError):
            run(seal="0" * 64)
        with self.assertRaises(ValueError):
            run(receipt + b" ")
        record = json.loads(receipt)
        del record["manifest_sha256"]
        record["files"]["../escape"] = record["files"].pop(stage.SOURCES[0])
        forged = seal(record)
        with self.assertRaises(ValueError):
            run(receive.encoded(forged), forged["manifest_sha256"])
        with patch.dict(self.task, sha="0" * 40), self.assertRaises(ValueError):
            run()
        self.assertFalse(target.exists())
        extra = root / "tools/extra"
        extra.touch()
        with self.assertRaises(ValueError):
            run()
        extra.unlink()
        target.rmdir()
        manifest = root / "manifest.json"
        raw = manifest.read_bytes()
        manifest.write_bytes(b"!" + raw[1:])
        with self.assertRaises(ValueError):
            run()
        target.rmdir()
        manifest.write_bytes(raw)
        link = self.home / "outside"
        link.hardlink_to(manifest)
        with self.assertRaises(ValueError):
            run()
        link.unlink()
        target.rmdir()
        archive = root / "workshop.tar"
        archive.write_bytes(b"!" + archive.read_bytes()[1:])
        with self.assertRaises(ValueError):
            run()
        importer.assert_not_called()

    def test_receive_space(self):
        _, _, _, importer, run = self.receiver()
        disk = stage.shutil.disk_usage
        from types import SimpleNamespace

        disk.side_effect = [
            SimpleNamespace(free=64 << 30),
            SimpleNamespace(free=stage.RESERVE - 1),
        ]
        with self.assertRaises(ValueError):
            run()
        importer.assert_not_called()

    def test_mount_probe(self):
        self.enterContext(patch.object(receive, "private"))
        point = self.home / "mount"
        share = point / "trial"
        control = self.home / "control"
        control.mkdir()

        def command(argv, **kwargs):
            if argv[0] == "/usr/bin/mount":
                self.assertEqual(
                    argv[1:],
                    [
                        "-t",
                        "virtiofs",
                        "-o",
                        "ro,nodev,nosuid,noexec",
                        receive.TAG,
                        str(point),
                    ],
                )
                share.mkdir()
            else:
                self.assertEqual(argv, ["/usr/bin/umount", str(point)])
                share.rmdir()

        self.enterContext(patch.object(receive, "MOUNT", point))
        self.enterContext(patch.object(receive.guest, "STAGE", control))
        self.enterContext(patch.object(receive.subprocess, "run", command))
        self.enterContext(patch.object(receive, "entries", os.listdir))
        self.enterContext(patch.object(os, "ST_RDONLY", 1, create=True))
        self.enterContext(
            patch.object(os, "statvfs", create=True)
        ).return_value.f_flag = 1
        self.enterContext(
            patch.object(
                Path,
                "read_text",
                return_value=f"1 0 0:1 / {point} ro,nosuid,nodev,noexec - virtiofs {receive.TAG} rw",
            )
        )
        for error in (errno.EROFS, errno.EACCES, None):
            with patch.object(
                receive,
                "probe",
                side_effect=[
                    (control / ".write-control").touch(),
                    OSError(error, "denied") if error else None,
                ],
            ) as probe:
                if error == errno.EROFS:
                    with receive.mounted() as path:
                        self.assertEqual(path, share)
                else:
                    with self.assertRaises(ValueError), receive.mounted():
                        self.fail()
                self.assertEqual(
                    [c.args[0] for c in probe.call_args_list], [control, share]
                )
                self.assertFalse(point.exists())

    def test_mount_evidence(self):
        line = f"1 0 0:1 / {receive.MOUNT} ro,nosuid,nodev,noexec - virtiofs {receive.TAG} rw"
        receive.check_mount([line])
        for bad in (
            [],
            [line, line],
            [line.replace("ro,", "rw,")],
            [line.replace("virtiofs", "ext4")],
            [line.replace(receive.TAG, "trial")],
            [line.replace("nodev,", "")],
            [line, line.replace(str(receive.MOUNT), str(receive.MOUNT) + "/trial")],
        ):
            with self.assertRaises(ValueError):
                receive.check_mount(bad)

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
