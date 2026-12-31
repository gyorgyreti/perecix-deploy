import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import test_home_trial_stage as stage
from deploy import home_bootstrap as guest
from deploy import home_transfer as transfer


class Transfer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bootstrap = Path(guest.__file__).read_text(encoding="ascii").encode()
        cls.files = {
            name: subprocess.check_output(
                [
                    "git",
                    "--no-replace-objects",
                    "show",
                    f"{guest.REVISION}:deploy/{name}",
                ],
                cwd=Path(__file__).parent,
            ).decode()
            for name in guest.MANIFEST
        }
        cls.package = transfer.package_bytes(
            {k: v.encode() for k, v in cls.files.items()}
        )

    def stopped(self, raw):
        value = transfer.read_result(raw)
        self.assertRegex(value.pop("detail"), "^bootstrap [A-Za-z]+ > receive")
        self.assertEqual(value, guest.STOP)

    def test_longest_reply_fits(self):
        for text in ("\\" * 1500, "\n" * 1500):
            value = {"status": "timeout", "retry": False, "detail": text}
            self.assertEqual(transfer.read_result(guest.result(value)), value)

    def test_entry(self):
        fixture = stage.TrialStage()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _, request, marker, _, _, process = fixture.guest_fixture()
        args = transfer.update_args(
            bootstrap=self.bootstrap, package=self.package, **request
        )
        self.assertEqual(
            args[:8],
            (
                "/usr/bin/sudo",
                "-n",
                "--",
                "/usr/bin/python3",
                "-I",
                "-B",
                "-c",
                self.bootstrap.decode(),
            ),
        )
        self.assertTrue(all(len(item) <= 32768 for item in args))
        package, raw, receipt = guest.unpack(list(args[8:]))
        self.assertEqual(package, self.package)
        self.assertEqual(dict(json.loads(raw), receipt=receipt), request)

        with self.assertRaises(ValueError):
            transfer.update_args(
                bootstrap=self.bootstrap + b" ", package=package, **request
            )
        with patch.object(guest, "preflight") as guard:
            for index, bad in (
                (0, package + b" "),
                (1, raw + b" "),
                (0, guest.encode({**self.files, "home.py": "changed"})),
            ):
                blocks = [package, raw, receipt]
                blocks[index] = bad
                invalid = [
                    chunk
                    for i, block in enumerate(blocks)
                    for chunk in transfer.chunks(i, block)
                ]
                self.stopped(guest.receive(invalid))
            guard.assert_not_called()
        invoke = guest.invoke

        def isolated(root, assignment, data, send):
            self.assertEqual(
                {p.name: p.read_bytes().decode() for p in (root / "deploy").iterdir()},
                self.files,
            )
            with patch.dict(sys.modules), patch.object(sys, "path", sys.path.copy()):
                for key in list(sys.modules):
                    if key == "deploy" or key.startswith("deploy."):
                        del sys.modules[key]
                # Exercise the actual isolated import with an invalid receipt,
                # forcing a stop before any system checks or trial operations.
                stopped = invoke(root, assignment, b"{}", send)
                self.assertIn("home_receive.validate", stopped.pop("detail"))
                self.assertEqual(stopped, guest.STOP)
                entry = sys.modules["deploy.home_guest"]
                self.assertEqual(Path(entry.__file__), root / "deploy/home_guest.py")
                entry.receive.validate(
                    data,
                    assignment["expected_seal"],
                    assignment["task"],
                    assignment["boot"],
                )
            from deploy.home_guest import run_update

            return run_update(receipt=data, send=send, **assignment)

        with (
            patch.object(guest, "preflight", return_value=fixture.home),
            patch.object(guest, "private"),
            patch.object(os, "O_NOFOLLOW", getattr(os, "O_NOFOLLOW", 0), create=True),
            patch.object(guest, "invoke", side_effect=isolated),
        ):
            value = guest.receive(list(args[8:]))
        self.assertEqual(
            transfer.read_result(value),
            {"status": "passed", "retry": False, "detail": ""},
        )
        self.assertTrue(marker.exists())
        self.assertEqual(process.call_count, 2)

    def test_split_and_limits(self):
        import base64
        import random
        import zlib

        blocks = [self.package, b"{}", random.Random(1).randbytes(40000)]
        args = [part for i, b in enumerate(blocks) for part in transfer.chunks(i, b)]
        self.assertEqual(len(args), 5)
        self.assertEqual(guest.unpack(args.copy()), blocks)
        bomb = "2" + base64.b64encode(zlib.compress(b"x" * 40001)).decode()
        with self.assertRaises(ValueError):
            guest.unpack([*args[:3], bomb])

    def test_no_overwrite(self):
        import tempfile

        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent)
            with (
                patch.object(guest.tempfile, "mkdtemp", return_value=parent),
                patch.object(guest, "private"),
            ):
                (root / "deploy").mkdir()
                with self.assertRaises(FileExistsError):
                    guest.install(root, self.files)

    def test_rejection(self):
        for files in (
            dict(self.files, extra=""),
            dict(self.files, **{"../x": ""}),
            dict(self.files, home_guest=""),
            {**self.files, "home.py": "changed"},
            {},
        ):
            with self.assertRaises(ValueError):
                guest.verified(guest.encode(files))
        for raw in (
            b'{"status":"passed","status":"passed","retry":false}',
            b'{"retry":0,"status":"passed"}',
            b'{"retry":false,"status":"other"}',
            b'{"detail":"\\u001b","retry":false,"status":"failed"}',
            b'{"other":"","retry":false,"status":"failed"}',
            guest.encode({"status": "failed", "retry": False, "detail": "x" * 1501}),
            b"x" * guest.REPLY,
        ):
            with self.assertRaises(ValueError):
                transfer.read_result(raw)
        with self.assertRaises(ValueError):
            list(transfer.chunks(2, b"x" * 40001))
        with patch.object(guest, "preflight") as preflight:
            for args in ([], ["0" * 32769, "1", "2"], ["0x", "1x", "2x"]):
                self.stopped(guest.receive(args))
            preflight.assert_not_called()
