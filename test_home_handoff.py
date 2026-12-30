"""Run with the Home checkout on PYTHONPATH. Uses only its ephemeral fixture."""

import hashlib
import json
import shutil
import unittest
from functools import partial
from unittest.mock import patch

from deploy import home_evidence as ev
from deploy import home_signing
from deploy.engine import Engine
from deploy.home_handoff import handoff

try:
    import tests.test_release_artifacts as fixture
except ModuleNotFoundError as error:
    if error.name not in ("tests", "tests.test_release_artifacts"):
        raise
    fixture = None


@unittest.skipUnless(fixture, "Home fixture required")
class Handoff(unittest.TestCase):
    def setUp(self):
        f = self.f = fixture.Artifacts
        self.addCleanup(f.doClassCleanups)
        f.setUpClass()
        self.home = f.root.parent
        self.run_data = run = {
            "repo": "perecix-home",
            "id": f.pins["run_id"],
            "sha": f.pins["sha"],
            "version": fixture.VERSION,
            "mode": "release",
            "dry": False,
            "steps": {},
        }
        for i, step in enumerate(("mac", "arm64", "build", "sign", "publish")):
            stage = run["steps"][step] = {
                "step": step,
                "where": "mac",
                "state": "waiting",
                "id": f.pins["producer_id"] if step == "build" else str(i) * 32,
            }
        for name in ev.WEB_INPUTS:
            path = f.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"web")
        for step in ("mac", "arm64", "build"):
            stage = run["steps"][step]
            task = Engine.task(run, stage)
            if step == "mac":
                proof = ev.record(self.home, task, f.root, {})
            elif step == "arm64":
                ev.copy_files(f.cache, f.root, ev.PI_OUTPUTS)
                proof = ev.record(
                    self.home,
                    task,
                    f.root,
                    {"PERECIX_BOOT_TAG": ":deploy-" + "1" * 32},
                )
            else:
                files = f.manifest["files"]
                proof = ev.seal(
                    dict(
                        ev.identity(task),
                        **ev.build_origin(task, files),
                        files=files,
                        windows_inventory="1" * 64,
                    )
                )
                cache = self.home / "home-cache" / run["id"] / stage["id"]
                f.cache.rename(cache)
                cache.with_suffix(".sha256").write_text(proof["manifest_sha256"])
            stage.update(state="success", evidence=proof)
        self.sign = run["steps"]["sign"]
        self.sign["request"] = home_signing.request(run)
        contract = fixture.contract
        self.enterContext(
            patch.object(
                contract,
                "statements",
                partial(
                    contract.statements,
                    app_files=fixture.FILES,
                    home_files=fixture.HOME,
                ),
            )
        )
        result = self.check()
        self.assertEqual(set(result), {"binding"})
        self.sign.update(result)
        self.folder = (
            self.home / "home-signing" / "outputs" / result["binding"]["output_id"]
        )

    def check(self, host="mac", keys=None):
        return handoff(
            self.home,
            self.f.root,
            self.run_data,
            host,
            self.f.keys if keys is None else keys,
        )

    def deliver(self):
        self.folder.mkdir(parents=True)
        for path in (self.f.update, self.f.sidecar, self.f.root / "RELEASE.json"):
            shutil.copyfile(path, self.folder / path.name)

    def test_wait_restart(self):
        inputs = self.check()
        self.assertEqual(inputs, self.check())
        for name, path in (
            ("controller", self.f.root / "RELEASE.json"),
            ("machine", self.f.sidecar),
        ):
            self.assertEqual(inputs[name], json.loads(path.read_bytes())["statement"])
        self.assertEqual(
            hashlib.sha256(inputs["payload"].read_bytes()).hexdigest(),
            json.loads(inputs["machine"])["sha256"],
        )
        self.deliver()
        result = self.check()
        self.assertEqual(len(result["evidence"]["files"]), 3)
        self.assertEqual(self.check(), result)
        self.assertNotIn("payload", result)
        with (self.folder / "RELEASE.json").open("ab") as file:
            file.write(b" ")
        with self.assertRaises(ValueError):
            self.check()
        shutil.rmtree(self.folder)
        with self.assertRaises(ValueError):
            self.check()

    def test_invalid_outputs(self):
        self.deliver()
        update = self.folder / self.f.update.name
        update.unlink()
        with self.assertRaises(ValueError):
            self.check()
        update.hardlink_to(self.f.update)
        with self.assertRaises(ValueError):
            self.check()
        update.unlink()
        update.write_bytes(self.f.update.read_bytes()[:-1])
        with self.assertRaises((ValueError, fixture.sig.Refused)):
            self.check()
        self.assertFalse(list(self.folder.parent.parent.glob("*.json")))

    def test_identity(self):
        with self.assertRaises(ValueError):
            self.check("windows")
        with self.assertRaises(ValueError):
            self.check(keys=dict(self.f.keys, extra=bytes(32)))
        for obj, key, value in (
            (self.run_data, "dry", True),
            (self.run_data, "mode", "trial"),
            (self.run_data, "sha", "0" * 40),
            (self.sign["request"], "manifest_sha256", "0" * 64),
            (self.sign["binding"], "machine_sha256", "0" * 64),
        ):
            with patch.dict(obj, {key: value}), self.assertRaises(ValueError):
                self.check()
        (self.f.root / ev.WEB_INPUTS[0]).write_bytes(b"bad")
        with self.assertRaises(ValueError):
            self.check()
