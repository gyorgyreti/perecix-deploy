"""Exercise the owner's Mac update with a synthetic root and LaunchAgent."""

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import build_mac_owner as builder
import mac_owner as owner

SH = shutil.which("sh")
OLD = "a" * 64

# Only the macOS tools that differ from the host are replaced.
TOOLS = {
    "stat": '#!/bin/sh\necho "${FAKE_MODE:-0:755}"\n',
    "unzip": '#!/bin/sh\nexec "$FAKE_PYTHON" -m zipfile -e "$2" .\n',
    "shasum": "#!/bin/sh\nexec sha256sum -c -\n",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


@unittest.skipUnless(SH, "requires sh")
class Scripts(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.library = Path(folder.name) / "Library"
        self.root = self.library / "Perecix"
        self.root.mkdir(parents=True)
        self.bin = Path(folder.name) / "bin"
        self.bin.mkdir()
        for name, text in TOOLS.items():
            (self.bin / name).write_text(text, encoding="ascii", newline="\n")
            (self.bin / name).chmod(0o755)
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as z:
            z.writestr("__main__.py", "new")
        self.raw, self.proof = stream.getvalue(), b'{"new":1}'
        self.pin = sha(self.proof)

    def installed(self):
        worker = self.root / "worker"
        worker.mkdir()
        (worker / "approved.sha256").write_text(OLD, encoding="ascii")
        (worker / "__main__.py").write_text("old", encoding="ascii")

    def run_script(self, script, *args, data=b"", mode="0:755"):
        env = dict(os.environ, FAKE_MODE=mode, FAKE_PYTHON=sys.executable)
        env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        text = script.replace("/Library", self.library.as_posix())
        return subprocess.run(
            [SH, "-c", text, "install", *args],
            input=data,
            env=env,
            capture_output=True,
            check=False,
        ).returncode

    def install(self, old="", digest=None, **options):
        return self.run_script(
            owner.INSTALL,
            str(len(self.raw)),
            digest or sha(self.raw),
            self.pin,
            old,
            data=self.raw + self.proof,
            **options,
        )

    def names(self):
        return {p.name for p in self.root.iterdir()}

    def main_text(self, name="worker"):
        return (self.root / name / "__main__.py").read_text()

    def test_first(self):
        self.assertEqual(self.install(), 0)
        self.assertEqual(self.names(), {"worker"})
        self.assertEqual(self.main_text(), "new")
        self.assertEqual((self.root / "worker/approved.sha256").read_text(), self.pin)
        self.assertEqual(
            (self.root / "worker/tart-proof.json").read_bytes(), self.proof
        )

    def test_update_and_restore(self):
        self.installed()
        kept = "worker." + OLD[:12]
        self.assertEqual(self.install(OLD), 0)
        self.assertEqual(self.names(), {"worker", kept})
        self.assertEqual((self.main_text(), self.main_text(kept)), ("new", "old"))
        self.assertNotEqual(self.run_script(owner.RESTORE, OLD, OLD), 0)
        self.assertEqual(self.run_script(owner.RESTORE, OLD, self.pin), 0)
        self.assertEqual(self.main_text(), "old")
        self.assertEqual(self.names(), {"worker", "rejected." + self.pin[:12]})

    def test_refused(self):
        self.installed()
        kept = self.root / ("worker." + OLD[:12])
        for case in ("first", "other", "digest", "mode", "kept"):
            with self.subTest(case):
                options = {"old": OLD}
                if case == "first":
                    options["old"] = ""
                elif case == "other":
                    options["old"] = "b" * 64
                elif case == "digest":
                    options["digest"] = "c" * 64
                elif case == "mode":
                    options["mode"] = "501:755"
                else:
                    kept.mkdir()
                self.assertNotEqual(self.install(**options), 0)
                self.assertEqual(self.main_text(), "old")
                self.assertEqual(self.names() - {kept.name}, {"worker"})


class Update(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.spool = self.home / "spool"
        self.spool.mkdir()
        plist = self.home / f"Library/LaunchAgents/{owner.LABEL}.plist"
        plist.parent.mkdir(parents=True)
        plist.touch()
        self.plist = plist
        self.loaded = self.alive = True
        self.events = []
        for target, name, value in (
            (owner.os, "getuid", lambda: 501),
            (owner.Path, "home", lambda: self.home),
            (owner.cli, "HOME", self.home),
            (owner.time, "sleep", lambda _: None),
            (owner.Agent, "call", self.launchctl),
            (owner, "sudo_script", self.script),
        ):
            change = patch.object(target, name, value, create=True)
            change.start()
            self.addCleanup(change.stop)

    def launchctl(self, action, *_):
        if action == "print":
            text = "\tpid = 42\n" if self.loaded and self.alive else ""
            return subprocess.CompletedProcess((), int(not self.loaded), text)
        self.events.append(action)
        self.loaded = action == "bootstrap"
        return subprocess.CompletedProcess((), 0, "")

    def script(self, script, *_, data=None):
        self.assertFalse(self.loaded)
        self.events.append("install" if script is owner.INSTALL else "restore")

    def update(self, before=True, after=True):
        def ready(**_):
            if not (after if "install" in self.events else before):
                raise subprocess.CalledProcessError(1, "ready")

        with patch.object(owner, "ready", ready):
            owner.update(owner.Agent(), b"z", b"p", "d", "n" * 64, OLD)

    def test_success(self):
        for before in (True, False):
            self.events.clear()
            self.update(before)
            self.assertEqual(self.events, ["bootout", "install", "bootstrap"])
            self.assertTrue(self.loaded)

    def test_failed_check(self):
        # A release that could not start again is not put back.
        for before, middle in ((True, ["restore"]), (False, [])):
            self.events.clear()
            with self.assertRaises(subprocess.CalledProcessError):
                self.update(before, after=False)
            self.assertEqual(self.events, ["bootout", "install", *middle, "bootstrap"])
            self.assertTrue(self.loaded)

    def test_start_needs_a_lasting_process(self):
        self.alive = False
        with self.assertRaisesRegex(owner.Blocked, "launch-agent-start"):
            self.update()

    def test_stale_proof_still_serves(self):
        root = self.home / "worker"
        root.mkdir()
        proof = {"worker": ["10.0.0.2", True]}
        (root / "tart-proof.json").write_bytes(owner.guest.encode(proof))
        (root / "approved.sha256").write_text(OLD)
        for ok in (True, False):
            caps = ["home", "home-stage-v1"] + ["home-disposable-arm64"] * ok
            with (
                patch.object(owner.mac, "ROOT", root),
                patch.object(owner.mac, "installed", return_value=ok),
                patch.object(owner, "settings", side_effect=lambda x: x),
                patch.object(owner.worker, "worker_capabilities", return_value=caps),
                patch.object(owner.cli, "main") as main,
                patch.object(sys, "argv", ["worker"]),
            ):
                owner.serve(True)
                self.assertEqual(sys.argv[-2:], ["10.0.0.2", "--listen"])
                main.assert_called_once_with()
                if ok:
                    owner.serve(False)
                else:
                    with self.assertRaisesRegex(owner.Blocked, "provider"):
                        owner.serve(False)
                main.assert_called_once_with()

    def test_busy_or_unmanaged(self):
        task = self.spool / "task.json"
        task.touch()
        with self.assertRaisesRegex(owner.Blocked, "worker-busy"):
            self.update()
        task.rename(task.with_suffix(".done"))
        agent = owner.Agent()
        task.touch()
        with self.assertRaisesRegex(owner.Blocked, "worker-busy"):
            agent.stop()
        task.unlink()
        self.loaded = False
        with self.assertRaisesRegex(owner.Blocked, "launch-agent"):
            owner.Agent()
        self.loaded = True
        self.plist.unlink()
        with self.assertRaisesRegex(owner.Blocked, "launch-agent"):
            owner.Agent()
        self.assertEqual(self.events, [])

    def test_ready_needs_the_signature_library(self):
        root = self.home / "worker"
        root.mkdir()
        proof = {"worker": ["10.0.0.2", True]}
        (root / "tart-proof.json").write_bytes(owner.guest.encode(proof))
        caps = ["home", "home-disposable-arm64"]
        with (
            patch.object(owner.mac, "ROOT", root),
            patch.object(owner.mac, "installed", return_value=True),
            patch.object(owner, "settings", side_effect=lambda x: x),
            patch.object(owner.worker, "worker_capabilities", return_value=caps),
            self.assertRaisesRegex(owner.Blocked, "signature-library"),
        ):
            owner.serve(False)


class Wheels(unittest.TestCase):
    def test_only_pinned_libraries(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.whl"

            def files(*names):
                with zipfile.ZipFile(path, "w") as z:
                    for name in names:
                        z.writestr(name, name)
                pin = builder.guest.digest(path.read_bytes())
                return dict(builder.wheel_files(path, pin))

            good = ("cffi/api.py", "cffi-2.1.1.dist-info/licenses/LICENSE")
            self.assertEqual(list(files(*good)), list(good))
            for name in ("deploy/home.py", "cffi/../deploy/home.py", "/cffi/a", "x.so"):
                with self.subTest(name), self.assertRaises(ValueError):
                    files(name)
            with self.assertRaises(ValueError):
                list(builder.wheel_files(path, "0" * 64))


if __name__ == "__main__":
    unittest.main()
