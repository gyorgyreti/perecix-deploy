import threading
import unittest
from unittest.mock import Mock, patch

import test_home_transfer as fixtures
import test_tart_mac
from deploy import home, home_evidence, tart_mac, worker
from deploy import home_trial_stage as stage
from deploy.home_provider import Assignment


class Provider(unittest.TestCase):
    def test_closed(self):
        self.assertIsNone(home.trial_runner())

    def test_worker(self):
        fixtures.Transfer.setUpClass()
        trial = fixtures.stage.TrialStage()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        repo = trial.repo
        (repo / "VERSION").write_text("1.2.3")
        stage.git(repo, "--work-tree", str(repo), "add", "VERSION")
        trial.commit_sources()
        trial.bundle_fixture()
        source = repo.rename(trial.home / "source")
        task = trial.task
        cache = trial.image.parents[2]
        for name in task["build"]["files"]:
            target = cache / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(name.encode())
        cache.with_suffix(".sha256").write_text(task["build"]["manifest_sha256"])

        storage = test_tart_mac.Storage()
        self.addCleanup(storage.doCleanups)
        storage.setUp()
        proof = tart_mac._HostProof(
            storage.home,
            "a" * 64,
            "test",
            tart_mac.transfer.guest.encode(
                {k: tart_mac.stamp((storage.vm / k).lstat()) for k in tart_mac.FILES}
            ),
            fixtures.Transfer.bootstrap,
            fixtures.Transfer.package,
        )
        run = worker.run

        def local(*args, **kwargs):
            if "fetch" in args:
                args = (*args[:-2], str(source), args[-1])
            return run(*args, **kwargs)

        def export(root, *, docker, env, **kwargs):
            self.assertEqual(docker, ["docker"])
            return original(
                root,
                docker=trial.fake.cli,
                env=env | {"ROW": trial.fake.env["ROW"]},
                **kwargs,
            )

        def boot(session, *args):
            session.update.arguments("00000000-1111-4222-8333-000000000000")
            session.update.report("It stays.")
            return {"status": "passed", "retry": False, "detail": "It stays."}

        original = stage.export_workshop
        with (
            patch.object(worker, "HOME", trial.home),
            patch.object(worker, "run", local),
            patch.object(worker, "invoke", return_value=None) as invoke,
            # The checkout is used again below.
            patch.object(worker, "discard_home") as discard,
            patch.object(home, "home_tools", return_value=(["python"], "npm")),
            patch.object(home, "arm_docker", return_value="docker"),
            patch.object(
                home, "inspect_output", return_value=trial.fake.env["ROW"].encode()
            ),
            patch.object(stage, "export_workshop", export),
            patch.object(tart_mac, "installed", return_value=True),
            patch.object(tart_mac, "_host_proof", return_value=proof),
            patch.object(
                tart_mac, "preflight", return_value=(storage.home, "tart", None)
            ),
            patch.object(tart_mac, "boot", side_effect=boot) as vm,
        ):
            report = Mock()
            result = worker.execute(task, "mac", threading.Event(), report)
            report.assert_any_call("It stays.")
            self.assertTrue(home_evidence.valid_result(task, result), result)
            vm.assert_called_once()
            discard.assert_called_once()
            self.assertEqual(invoke.call_count, 3)
            self.assertFalse(list(trial.home.glob(".trial-*")))
            self.assertEqual(list(storage.home.iterdir()), [storage.home / "vms"])
            cancelled = threading.Event()
            cancelled.set()
            call = Assignment(trial.home, task, repo, {}, cancelled)
            self.assertEqual(call(trial.argv, "docker"), {"state": "cancelled"})
            for reply in (
                None,
                {"status": "failed", "retry": False, "detail": "Missing phase"},
                {"status": "passed", "retry": 0},
                tart_mac.transfer.guest.STOP,
                dict(tart_mac.transfer.guest.STOP, reason="vm-timeout"),
            ):
                stop = threading.Event()
                call = Assignment(trial.home, task, repo, {}, stop)
                with patch.object(
                    tart_mac, "run_update", return_value=reply
                ) as provider:
                    failed = call(trial.argv, "docker")
                    self.assertEqual(failed["state"], "failed")
                    self.assertRegex(
                        failed["log"],
                        "STOP: (reply|guest-failed|guest-stopped|vm-timeout)$",
                    )
                    # Only an answer of a discarded guest is a certain outcome.
                    answered = "STOP: guest-" in failed["log"]
                    self.assertEqual(failed.get("uncertain", False), not answered)
                    with self.assertRaises(ValueError):
                        call(trial.argv, "docker")
                    provider.assert_called_once()
