"""Exercise the manual CLI with the existing disposable Home build."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_home_handoff as handoff
from deploy import home_owner as cli
from deploy.home_handoff import local_exchange

fixture = handoff.fixture


@unittest.skipUnless(fixture, "Home fixture required")
class Owner(unittest.TestCase):
    def setUp(self):
        case = self.case = handoff.Handoff()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.target = case.folder
        self.output = case.folder.name
        store = case.folder.parent.parent
        store.mkdir(exist_ok=True)
        self.trust = store / "approved-public.json"
        shutil.copyfile(case.f.root / fixture.FILES[1], self.trust)
        local_exchange(case.home, case.f.root, case.run_data)
        self.path = store / "inputs" / (self.output + ".json")
        self.enterContext(patch.object(cli, "HOME", case.home))
        self.log = io.StringIO()
        for name in ("stdout", "stderr"):
            self.enterContext(patch("sys." + name, self.log))
        self.confirm = self.enterContext(patch.object(cli, "approve"))
        self.secret = fixture.signer.private_text(case.f.private)
        self.prompt = self.enterContext(
            patch("getpass.getpass", return_value=self.secret)
        )

    def test_module(self):
        result = subprocess.run(
            [sys.executable, "-m", "deploy.home_owner", "--dry-run", self.output],
            env=dict(os.environ, DEPLOY_HOME=str(self.case.home)),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(self.output.encode(), result.stdout)
        self.assertFalse(self.target.exists())

    def test_decline(self):
        self.confirm.side_effect = ValueError
        self.assertEqual(cli.main([self.output]), 1)
        self.prompt.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_roundtrip(self):
        self.assertEqual(cli.main(["--preflight", self.output]), 0)
        self.confirm.assert_not_called()
        self.prompt.assert_not_called()
        publish = cli.publish

        def atomic(stage, target):
            self.assertFalse(target.exists())
            self.assertEqual(len(list(stage.iterdir())), 3)
            publish(stage, target)

        with patch.object(cli, "publish", side_effect=atomic):
            self.assertEqual(cli.main([self.output]), 0)
        self.assertIn("evidence", self.case.check())
        self.assertEqual(cli.main([self.output]), 0)
        self.confirm.assert_called_once()
        self.prompt.assert_called_once()
        self.assertNotIn(self.secret, self.log.getvalue())
        for value in (self.output, fixture.VERSION, self.case.run_data["sha"]):
            self.assertIn(value, self.log.getvalue())

    def test_signed_archives(self):
        from server import controller_companion as companion
        from server import controller_store

        self.assertEqual(cli.main([self.output]), 0)
        self.assertIn("evidence", self.case.check())
        source = self.case.home / "desktop"
        source.mkdir()
        shutil.copyfile(self.target / "RELEASE.json", source / "RELEASE.json")
        cache = self.case.home / "home-cache"
        cache = cache / self.case.f.pins["run_id"] / self.case.f.pins["producer_id"]
        contract = fixture.contract
        shutil.copyfile(cache / contract.APP, source / companion.APP)
        for platform, path in contract.RUNTIMES.items():
            shutil.copyfile(cache / path, source / companion.RUNTIMES[platform])
        keys = self.case.f.keys
        companion.verify(source, keys, fixture.VERSION)
        controller_store.admit(source, self.case.home, keys, fixture.VERSION)

    def test_archive_pins_before_prompt(self):
        body = json.loads(self.path.read_bytes())
        statement = json.loads(body["controller"])
        pins = statement.pop("downloads")
        changed = {**pins["app.tar.gz"], "sha256": "0" * 64}
        for downloads in (
            {**pins, "app.tar.gz": changed},
            None,
            {},
            {**pins, "app.tar.gz": {}},
            {**pins, "extra": {}},
        ):
            changed = statement.copy()
            if downloads is not None:
                changed["downloads"] = downloads
            body["controller"] = json.dumps(changed, sort_keys=True)
            body["binding"] = cli.home_signing.binding(
                body["request"],
                hashlib.sha256(body["controller"].encode()).hexdigest(),
                hashlib.sha256(body["machine"].encode()).hexdigest(),
            )
            output = body["binding"]["output_id"]
            self.path.with_name(output + ".json").write_bytes(
                json.dumps(body, sort_keys=True).encode()
            )
            self.assertEqual(cli.main([output]), 1)
        original = json.loads(self.path.read_bytes())
        original["manifest"]["files"][fixture.contract.APP]["size"] += 1
        self.path.write_bytes(json.dumps(original, sort_keys=True).encode())
        self.assertEqual(cli.main([self.output]), 1)
        self.confirm.assert_not_called()
        self.prompt.assert_not_called()

    def test_input(self):
        self.assertEqual(cli.main(["../bad"]), 1)
        raw = self.path.read_bytes()
        for section, key in (
            ("binding", "output_id"),
            ("request", "request_id"),
            ("request", "sha"),
            ("request", "producer_id"),
            ("request", "manifest_sha256"),
        ):
            body = json.loads(raw)
            body[section][key] = "0" * len(body[section][key])
            self.path.write_bytes(json.dumps(body, sort_keys=True).encode())
            self.assertEqual(cli.main([self.output]), 1)
        for key in ("controller", "machine"):
            body = json.loads(raw)
            body[key] += " "
            self.path.write_bytes(json.dumps(body, sort_keys=True).encode())
            self.assertEqual(cli.main([self.output]), 1)
        self.path.write_bytes(raw)
        payload = self.case.check()["payload"]
        original = payload.read_bytes()
        for data in (original[:-1], bytes(len(original))):
            payload.write_bytes(data)
            self.assertEqual(cli.main([self.output]), 1)
        payload.write_bytes(original)
        self.trust.write_bytes(b'{"keys":[]}')
        self.assertEqual(cli.main([self.output]), 1)
        self.confirm.assert_not_called()
        self.prompt.assert_not_called()

    def test_existing(self):
        self.case.deliver()
        extra = self.target / "extra"
        extra.touch()
        self.assertEqual(cli.main([self.output]), 1)
        extra.unlink()
        update = self.target / self.case.f.update.name
        update.write_bytes(update.read_bytes()[:-1] + b"x")
        self.assertEqual(cli.main([self.output]), 1)
        update.unlink()
        self.assertEqual(cli.main([self.output]), 1)
        self.assertFalse(update.exists())
        self.confirm.assert_not_called()
        self.prompt.assert_not_called()

    def test_wrong_key(self):
        wrong = fixture.signer.private_text(fixture.Ed25519PrivateKey.generate())
        for value in (wrong, "invalid-secret"):
            self.prompt.return_value = value
            self.assertEqual(cli.main([self.output]), 1)
            self.assertNotIn(value, self.log.getvalue())
            self.assertFalse(self.target.exists())
        self.assertEqual(self.prompt.call_count, 2)
