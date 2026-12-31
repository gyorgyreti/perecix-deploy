"""The owner's synthetic trial has to be a bundle the real guest code accepts."""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import home_bootstrap as guest
from deploy import home_receive as receive
from deploy import home_rehearsal as rehearsal
from deploy.home_export import verify_archive
from deploy.tart_probe import Blocked

BOOT = "12345678-1234-4234-8234-123456789abc"


class Rehearsal(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        text = Path(guest.__file__).read_text(encoding="ascii").encode()
        self.probe = rehearsal.Rehearsal(self.root, {}, text, b"")

    def test_bundle(self):
        r = self.probe.request
        raw, files, archive = receive.validate(
            r["receipt"], r["expected_seal"], r["task"], BOOT
        )
        self.assertEqual((self.root / "manifest.json").read_bytes(), raw)
        for name, item in files.items():
            data = (self.root / name).read_bytes()
            self.assertEqual(rehearsal.stage.metadata(data), item)
        found = {
            p.relative_to(self.root).as_posix()
            for p in self.root.rglob("*")
            if p.is_file()
        }
        self.assertEqual(found, {*files, "manifest.json"})
        with (self.root / "workshop.tar").open("rb") as stream:
            self.assertEqual(len(verify_archive(stream, archive["workshop"])), 1)

    def test_arguments(self):
        with patch.object(guest, "verified"):
            self.probe.blobs["package"] = b"{}"
            args = self.probe.arguments(BOOT)
        _, raw, _ = guest.unpack(list(args[8:]))
        self.assertEqual(guest.assignment(raw)["run"], self.probe.request["run"])

    def test_verify(self):
        passed = {"status": "passed", "retry": False, "detail": "modules OK\x1b"}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.probe.verify(passed)
            self.probe.report("container OK")
            with self.assertRaisesRegex(Blocked, "rehearsal-stopped"):
                self.probe.verify(dict(passed, status="stopped"))
            (self.root / "extra").touch()
            with self.assertRaisesRegex(Blocked, "share-changed"):
                self.probe.verify(passed)
        self.assertEqual(out.getvalue(), "container OK\nmodules OK?\n")

    def test_checks_name_their_failure(self):
        env = dict(os.environ, HOME_WORKSHOP_ID="x", PATH="")
        code = rehearsal.CHECKS.replace(
            b"'/usr/sbin/modprobe'", b"sys.executable, '-c', '1'"
        )
        code = code.replace(b"'docker'", b"sys.executable, '-c', 'raise SystemExit(3)'")
        result = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, check=False
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stdout.split(), [b"modules", b"OK", b"container", b"FAILED"]
        )


if __name__ == "__main__":
    unittest.main()
