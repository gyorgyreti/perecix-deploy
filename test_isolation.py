"""No VM, driver, product, or network access required."""

import hashlib
import json
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import github, guest, isolation, packages
from deploy.engine import Engine, advance
from deploy.profiles import DEPLOYABLE


class Isolation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stop = threading.Event()
        self.report = Mock()
        self.sha = "a" * 40
        self.repo = "perecix-app"
        self.host = "windows"

    def data(self, repo, host):
        files = {
            pattern.replace("*", "sample"): "b" * 64
            for pattern in DEPLOYABLE[repo]["stages"][host]["files"]
        }
        meta = dict(platform=host, files=files, key="c" * 40, commit=self.sha)
        req = dict(input=meta, id="d" * 32, repo=repo, boot="1" * 32)
        result = dict(
            files=files,
            id=req["id"],
            sha=self.sha,
            boot=req["boot"],
            status="passed",
            checks=[
                dict(name=n, status="passed", seconds=0.25)
                for n in guest.SUITES[repo][host]
            ],
        )
        return req, result

    @patch.object(isolation, "GUEST_PROTOCOL", 1)
    def test_receipt_requires_complete_ordered_checks_and_correct_source(self):
        for repo, suites in guest.SUITES.items():
            for host in suites:
                req, ok = self.data(repo, host)
                for bad in [
                    dict(status="failed"),
                    dict(files={}),
                    dict(boot="old"),
                    dict(sha="0" * 40),
                    dict(id="other"),
                    dict(checks=ok["checks"][:-1]),
                    dict(checks=ok["checks"] * 2),
                ]:
                    with self.assertRaises(ValueError):
                        isolation.validate(req, ok | bad)
                meta = req["input"]
                meta["trial"] = isolation.validate(req, ok)
                self.assertEqual(
                    isolation.flags(repo, {host: dict(artifact=meta)}),
                    [isolation.FLAGS[host]],
                )
                meta["trial"]["checks"][0]["status"] = "failed"
                with self.assertRaises(ValueError):
                    isolation.flags(repo, {host: dict(artifact=meta)})

    def test_production_does_not_activate_guests(self):
        e, r = self.engine()
        with patch.object(isolation, "profile", side_effect=AssertionError):
            for host in isolation.PROVIDERS:
                self.assertEqual(isolation.capability(host), "guest_disabled")
                self.assertFalse(e.task(r, r["steps"][host])["guest_protocol"])
                with self.assertRaisesRegex(ValueError, "disabled"):
                    isolation.flags(self.repo, {host: dict(artifact=dict(trial={}))})

    def test_clean_os_routes_only_count_observed_jobs(self):
        for repo, reason in isolation.CLEAN_OS.items():
            jobs = [
                dict(name="windows-trial", status="success"),
                dict(name="macos", status="skipped"),
                dict(name="android-sign", status="skipped"),
            ]
            run = dict(
                repo=repo,
                steps=dict(build=dict(jobs=jobs), windows=dict(artifact={"key": "x"})),
            )
            routes = isolation.trial_routes(run)
            self.assertEqual(list(routes), ["windows"])
            self.assertEqual(routes["windows"]["reason"], reason)
            self.assertEqual(routes["windows"]["where"], "github")

    def test_real_job_contract(self):
        for repo, suites in guest.SUITES.items():
            for host, names in suites.items():
                with self.subTest(repo=repo, host=host):
                    run = dict(repo=repo, steps={host: dict(artifact={"key": "x"})})
                    name = "windows" if host == "windows" else "macos"
                    required = ["Verify " + host + " draft", *names]
                    if repo != "perecix-capture":
                        name += "-trial"
                    elif host == "mac":
                        required.extend(["Installer (.dmg)", "Trial start"])
                    job = dict(
                        name=name,
                        conclusion="success",
                        steps=[dict(name=n, conclusion="success") for n in required],
                    )
                    self.assertFalse(isolation.check_handoff(run, [job]))
                    self.assertTrue(isolation.check_handoff(run, [job, job]))
                    job["steps"][-1]["conclusion"] = "skipped"
                    self.assertTrue(isolation.check_handoff(run, [job]))

    def test_android_and_extension_handoff(self):
        for part, repo, name, checks in [
            (
                "android",
                "perecix-notes",
                "android-sign",
                ["Verify android draft", "Sign verified APK"],
            ),
            ("extension", "perecix-capture", "windows", ["Verify extension draft"]),
        ]:
            run = dict(repo=repo, steps={part: dict(artifact={"key": "x"})})
            job = dict(
                name=name,
                conclusion="success",
                steps=[dict(name=n, conclusion="success") for n in checks],
            )
            self.assertFalse(isolation.check_handoff(run, [job]))
            self.assertTrue(
                isolation.check_handoff(
                    run, [job, dict(name=part, conclusion="success")]
                )
            )
            self.assertTrue(isolation.check_handoff(run, []))

    def test_remote_evidence(self):
        for repo, suites in guest.SUITES.items():
            for host in suites:
                req, result = self.data(repo, host)
                run = dict(
                    repo=repo,
                    steps={
                        host: dict(artifact=dict(trial=isolation.validate(req, result)))
                    },
                )
                signing = repo == "perecix-capture" and host == "mac"
                name = (
                    "Verify mac draft"
                    if signing
                    else f"Verify isolated {host} result and promote exact inputs"
                )
                job = dict(
                    name="macos" if signing else "desktop-receipts",
                    conclusion="success",
                    steps=[dict(name=name, conclusion="success")],
                )
                self.assertFalse(isolation.hosted_conflict(run, [job]))
                self.assertTrue(isolation.hosted_conflict(run, []))
                self.assertTrue(isolation.hosted_conflict(run, [job, job]))
                if signing:
                    job["steps"].append(
                        dict(name=guest.SCREEN[0], conclusion="success")
                    )
                    self.assertTrue(isolation.hosted_conflict(run, [job]))
                else:
                    other = dict(
                        name=("windows" if host == "windows" else "macos") + "-trial",
                        conclusion="success",
                    )
                    self.assertTrue(isolation.hosted_conflict(run, [job, other]))

    def test_busy_and_cleanup(self):
        calls = []
        states = iter(["Running", "Off"])

        def hv(cfg, op):
            calls.append(op)
            if op == "status":
                return next(states)

        with patch.object(isolation, "hyperv", hv), patch.object(isolation, "pause"):
            with self.assertRaisesRegex(ValueError, "test failure"):
                with isolation.machine(
                    {"provider": "hyperv", "ip": "test"}, self.report, self.stop
                ):
                    raise ValueError("test failure")
        self.assertEqual(calls, ["status", "status", "boot", "reset"])
        self.assertEqual(self.report.call_args.kwargs["guest_state"], "waiting")

    def test_diagnostic_cannot_claim_active_worker_guest(self):
        with (
            patch.object(isolation, "HOME", self.root),
            isolation.guest_slot(self.stop, self.report),
        ):
            self.stop.set()
            with (
                self.assertRaises(InterruptedError),
                isolation.guest_slot(self.stop, self.report),
            ):
                self.fail("double assignment")
            self.assertEqual(self.report.call_args.kwargs["guest_state"], "waiting")

    def test_tart_busy_then_clone_removed_on_failure(self):
        proc = Mock()
        proc.poll.return_value = None
        states = iter(["running", "stopped"])

        def command(*args, **kwargs):
            if args[1] == "get":
                return json.dumps(dict(State=next(states)))
            if args[1] == "ip":
                return "192.168.10.8"

        with (
            patch.object(isolation, "command", side_effect=command) as cmd,
            patch.object(isolation, "pause"),
            patch.object(subprocess, "Popen") as popen,
        ):
            popen.return_value.__enter__.return_value = proc
            with self.assertRaisesRegex(ValueError, "failed"):
                with isolation.machine(dict(provider="tart"), self.report, self.stop):
                    raise ValueError("failed")
            self.assertEqual(
                [x.args[1] for x in cmd.call_args_list],
                ["get", "get", "clone", "ip", "delete"],
            )
            self.assertEqual(cmd.call_args.args[2], cmd.call_args_list[2].args[3])
            self.assertNotEqual(cmd.call_args.args[2], "perecix-clean")
            proc.terminate.assert_called_once()

    def test_transfer_failure_before_vs_after_start(self):
        req, _ = self.data(self.repo, self.host)
        ready = dict(
            host=self.host,
            arch="AMD64",
            agent=guest.digest(Path(guest.__file__)),
            image="v1",
            tools=True,
            boot=req["boot"],
        )
        with (
            patch.object(
                isolation, "profile", return_value=dict(provider="hyperv", image="v1")
            ),
            patch.object(isolation, "guest_slot", return_value=nullcontext()),
            patch.object(isolation, "machine", return_value=nullcontext("guest")),
            patch.object(isolation, "wait_json", return_value=ready),
            patch.object(
                isolation,
                "prepare",
                side_effect=lambda folder, *_: (folder / "request.zip").write_bytes(
                    b"fixture"
                ),
            ),
        ):

            def run():
                isolation.exercise(
                    dict(sha=self.sha, step=self.host),
                    self.root,
                    self.root / "packages",
                    req["input"],
                    self.stop,
                    self.report,
                )

            with (
                patch.object(isolation, "transfer", side_effect=TimeoutError),
                self.assertRaises(isolation.Unavailable),
            ):
                run()

            def send(ip, folder, name, upload):
                if name == "start":
                    raise TimeoutError

            with (
                patch.object(isolation, "transfer", side_effect=send),
                self.assertRaisesRegex(RuntimeError, "No fallback"),
            ):
                run()

    def engine(self):
        e = Engine(":memory:")
        self.addCleanup(e.db.close)
        e.data["products"][self.repo] = dict(
            repo=self.repo, sha=self.sha, version="1.0.0", pending=True
        )
        for h in ["windows", "mac"]:
            e.heartbeat(h, dict(os=h, capabilities=["app"]))
        rid = e.call(
            "start_deploy",
            dict(repo=self.repo, commit_sha=self.sha, configuration=dict(mode="trial")),
        )["run_id"]
        return e, e.data["runs"][rid]

    @patch.object(isolation, "GUEST_PROTOCOL", 1)
    def test_worker_controller_dispatch_and_views(self):
        e, r = self.engine()
        for host in ["windows", "mac"]:
            msg = dict(os=host, capabilities=["app"])
            task = e.heartbeat(host, msg)["task"]
            self.assertEqual(task["guest_protocol"], 1)
            req, result = self.data(self.repo, host)
            meta = req["input"]
            extra = {}
            if host == "windows":
                meta["trial"] = isolation.validate(req, result)
            else:
                extra["guest_reason"] = "guest_missing"
            meta["sha256"] = hashlib.sha256(
                json.dumps(meta, sort_keys=True).encode()
            ).hexdigest()
            e.heartbeat(
                host,
                msg
                | dict(
                    result=dict(
                        id=task["id"], artifact=meta, state="success", code=0, **extra
                    )
                ),
            )
            self.assertEqual(r["steps"][host]["state"], "success")
        b = r["steps"]["build"]
        b.update(start=time.time(), state="running")
        with patch.object(
            github, "api", side_effect=[[], {}, {}, dict(workflow_runs=[])]
        ) as api:
            github.reconcile(e, r, b)
        self.assertEqual(
            api.call_args_list[2].kwargs["inputs[local]"], "windows,mac,vm-win"
        )
        b["jobs"] = [
            dict(name="windows-trial", status="skipped"),
            dict(name="macos-trial", status="success"),
        ]
        routes = e.call("get_deploy_status", {"run_id": r["id"]})["trial_routes"]
        self.assertEqual(
            routes, e.call("snapshot", {}, web=True)["trial_routes"][r["id"]]
        )
        self.assertEqual(routes["windows"]["provider"], "hyperv")
        self.assertEqual(routes["mac"]["where"], "github")
        self.assertEqual(routes["mac"]["reason"], "guest_missing")

    @patch.object(isolation, "GUEST_PROTOCOL", 1)
    def test_failed_guest_never_hands_off_or_dispatches(self):
        e, r = self.engine()
        msg = dict(os=self.host, capabilities=["app"])
        task = e.heartbeat(self.host, msg)["task"]
        source = self.root / "checkout"
        wf = source / ".github/workflows/build.yml"
        wf.parent.mkdir(parents=True)
        wf.write_text("inputs.local vm-win")
        with (
            patch.object(packages, "run", return_value="a" * 40),
            patch.object(packages, "collect", return_value={}),
            patch.object(packages, "exercise", side_effect=ValueError("test failed")),
            patch.object(packages, "handoff") as send,
        ):
            result = packages.execute_packages(
                task,
                self.host,
                self.stop,
                self.report,
                "bash",
                source,
                {},
                lambda *args: None,
            )
            send.assert_not_called()
        self.assertTrue(result["guest_failed"])
        e.heartbeat(self.host, msg | dict(result=dict(id=task["id"], **result)))
        advance(r, e.workers)
        self.assertEqual(r["state"], "failed")
        self.assertEqual(r["steps"]["build"]["state"], "waiting")
        self.assertEqual(r["steps"]["publish"]["state"], "waiting")
        self.assertEqual(e.summary(r)["trial_routes"][self.host]["status"], "failed")
