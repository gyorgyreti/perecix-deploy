import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import base, github, network, packages, worker
from deploy.engine import Engine, new_run


class Network(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "test.sqlite"
        self.e = Engine(self.db)
        self.addCleanup(self.e.db.close)
        self.repo = "perecix-safe"
        self.sha = "a" * 40
        p = dict(repo=self.repo, version="1.2.3", sha=self.sha, pending=True)
        self.e.data["products"][self.repo] = p
        r = self.r = new_run(p, dict(dry=False))
        r.update(mode="release", branch="main", approved=True)
        self.e.data["runs"][r["id"]] = r
        for s in r["steps"].values():
            s.update(state="success")
        r["steps"]["build"].update(remote=44, artifacts=[dict(name="tested")])
        self.s = r["steps"]["publish"]
        self.s.update(state="running", start=time.time())

    @patch("deploy.network.time.sleep")
    def test_reads_only(self, sleep):
        for message in [
            "lookup api.github.com: no such host",
            "dial tcp: connection refused",
            "net/http: TLS handshake timeout",
            "HTTP 429",
            "HTTP 503",
        ]:
            callback = Mock()
            with (
                network.observe(callback),
                patch.object(
                    base, "run", side_effect=[RuntimeError(message)] * 3 + ["{}"]
                ) as call,
            ):
                self.assertEqual(base.api(self.repo, "x"), {})
                self.assertEqual(call.call_count, 4)
                self.assertEqual(
                    [x.args[0] for x in callback.call_args_list], [2, 4, 8, 0]
                )
        for method in ["POST", "PATCH", "DELETE"]:
            with (
                patch.object(base, "run", side_effect=RuntimeError("HTTP 503")) as call,
                self.assertRaises(RuntimeError),
            ):
                base.api(self.repo, "x", method)
            self.assertEqual(call.call_count, 1)
        with (
            patch.object(base, "run", side_effect=RuntimeError("HTTP 429")) as call,
            self.assertRaises(RuntimeError),
        ):
            base.api(self.repo, "x")
        self.assertEqual(call.call_count, 4)
        self.assertFalse(network.transient(ValueError("test timeout")))

    def test_lost_dispatch_and_restart(self):
        with (
            patch.object(github, "version", return_value="1.2.3"),
            patch.object(
                github,
                "api",
                side_effect=[
                    dict(sha=self.sha),
                    [],
                    {},
                    RuntimeError("TLS handshake timeout"),
                ],
            ) as call,
        ):
            self.e.remote(self.r, self.s)
            self.assertEqual(
                sum("dispatches" in c.args[1] for c in call.call_args_list), 1
            )
        e = Engine(self.db)
        self.addCleanup(e.db.close)
        r = e.data["runs"][self.r["id"]]
        s = r["steps"]["publish"]
        self.assertEqual(s["dispatch_phase"], "sending")
        self.assertEqual(network.problem(s), "network_wait")
        row = dict(
            head_branch="v1.2.3",
            head_sha=self.sha,
            id=81,
            html_url="test",
            conclusion=None,
        )
        with patch.object(
            github,
            "api",
            side_effect=[
                dict(workflow_runs=[]),
                dict(workflow_runs=[row]),
                row,
                dict(jobs=[]),
            ],
        ) as call:
            e.remote(r, s)
            e.remote(r, s)
            self.assertTrue(all(len(c.args) == 2 for c in call.call_args_list))
            self.assertEqual(s["remote"], 81)
            self.assertFalse(network.problem(s))

    def test_ref_recovered_before_dispatch(self):
        self.s.update(intent="v1.2.3", dispatch_phase="creating_ref")
        with (
            patch.object(github, "version", return_value="1.2.3"),
            patch.object(
                github,
                "api",
                side_effect=[
                    dict(workflow_runs=[]),
                    dict(object=dict(type="commit", sha=self.sha)),
                    dict(sha=self.sha),
                    {},
                    dict(workflow_runs=[]),
                ],
            ) as call,
        ):
            github.reconcile(self.e, self.r, self.s)
            github.reconcile(self.e, self.r, self.s)
            self.assertEqual(sum("POST" in c.args for c in call.call_args_list), 1)
            self.assertEqual(call.call_args_list[3].kwargs["inputs[build_id]"], 44)

    def test_legacy_requires_two_complete_confirmations(self):
        tag = "v1.2.3"
        self.s.update(
            intent=tag,
            uncertain=True,
            state="failed",
            start=time.time() - 900,
            log="Uncertain dispatch. Reconcile GitHub ref v1.2.3 before any new action.",
        )
        self.r.update(state="failed")
        args = dict(run_id=self.r["id"], step_id="publish")
        self.e.call("retry_step", args)
        with self.assertRaises(ValueError):
            self.e.call("retry_step", args)
        empty = dict(workflow_runs=[], total_count=0)
        clear = dict(artifacts=[], total_count=0)
        with (
            patch.object(github, "verified_build", return_value=True),
            patch("deploy.publication.find_release", return_value=None),
            patch.object(github, "version", return_value="1.2.3"),
            patch.object(
                github,
                "api",
                side_effect=[empty, empty, empty, clear] * 2
                + [
                    dict(sha=self.sha),
                    dict(object=dict(type="commit", sha=self.sha)),
                    empty,
                    RuntimeError("HTTP 502"),
                    empty,
                ],
            ) as call,
        ):
            self.e.remote(self.r, self.s)
            self.s["absent_since"] -= 12
            self.e.remote(self.r, self.s)
            self.e.remote(self.r, self.s)
            self.assertEqual(sum("POST" in c.args for c in call.call_args_list), 1)

    def test_known_remote_network_retry_never_requests_rerun(self):
        r = self.r
        r.update(state="failed")
        self.s.update(state="waiting")
        s = r["steps"]["build"]
        s.update(state="failed", intent=github.build_ref(r), api_error=True)
        self.e.call("retry_step", dict(run_id=r["id"], step_id="build"))
        self.assertNotIn("rerun", s)
        with patch.object(
            github,
            "api",
            side_effect=[
                dict(head_sha=self.sha, head_branch=s["intent"], conclusion=None),
                dict(jobs=[]),
            ],
        ) as call:
            self.e.remote(r, s)
            self.assertTrue(all(len(c.args) == 2 for c in call.call_args_list))
            self.assertEqual(s["remote"], 44)

    def test_ambiguous_dispatch_fails_closed(self):
        self.s.update(intent="v1.2.3", dispatch_phase="sending")
        row = dict(head_branch="v1.2.3", head_sha=self.sha)
        with patch.object(
            github, "api", return_value=dict(workflow_runs=[row, row])
        ) as call:
            github.reconcile(self.e, self.r, self.s)
            self.assertTrue(self.s["publication_blocked"])
            self.assertEqual(self.s["state"], "failed")
            self.assertEqual(call.call_count, 1)

    def test_draft_response_lost(self):
        out = self.root / "packages"
        out.mkdir()
        (out / "ready.json").write_bytes(b"ready")
        (out / "binary").write_bytes(b"test")
        task = dict(repo=self.repo, sha=self.sha, batch="a" * 32, step="mac")
        info = dict(files={"binary": packages.digest(out / "binary")})
        draft = dict(
            tag_name="input-" + "a" * 32 + "-mac",
            draft=True,
            target_commitish=self.sha,
            assets=[],
        )
        complete = dict(
            draft,
            assets=[
                dict(
                    name=f.name, state="uploaded", digest="sha256:" + packages.digest(f)
                )
                for f in out.iterdir()
            ],
        )
        with (
            patch.object(
                packages, "api", side_effect=[[], [draft], [complete], [complete]]
            ),
            patch.object(
                packages, "run", side_effect=[RuntimeError("HTTP 502"), "", ""]
            ) as call,
        ):
            packages.handoff(task, out, info)
            packages.handoff(task, out, info)
            self.assertEqual(sum("create" in c.args for c in call.call_args_list), 1)
            self.assertEqual(call.call_count, 3)

    def test_manifest_retry_does_not_build(self):
        r = self.r
        r.update(repo="perecix-capture", state="failed", dry=True, mode="trial")
        self.s.update(state="waiting")
        s = r["steps"]["mac"]
        prior = s["id"]
        s.update(
            state="failed",
            code=-1,
            log='Get "https://api.github.com/repos/example/app/releases?per_page=100": TLS handshake timeout',
        )
        r["steps"]["windows"]["artifact"] = dict(key="a" * 40)
        out = self.root / "work" / ("profile-" + prior) / "packages"
        out.mkdir(parents=True)
        files = {}
        for name in ("drive", "record", "perecix-capture"):
            (out / name).write_bytes(b"test")
            files[name] = packages.digest(out / name)
        manifest = out / "ready.json"
        manifest.write_text(
            json.dumps(
                dict(commit=self.sha, key="a" * 40, platform="mac", files=files),
                sort_keys=True,
            )
        )
        self.e.call(
            "retry_step",
            dict(
                run_id=r["id"], step_id="mac", manifest_sha256=packages.digest(manifest)
            ),
        )
        t = self.e.task(r, s)
        with (
            patch.object(packages, "HOME", self.root),
            patch.object(packages, "run", return_value=self.sha),
            patch.object(packages, "handoff") as send,
            patch.object(worker, "execute_packages") as build,
        ):
            self.assertEqual(
                worker.execute(t, "mac", threading.Event(), Mock())["state"], "success"
            )
            (out / "drive").write_bytes(b"changed")
            with self.assertRaises(ValueError):
                worker.execute(t, "mac", threading.Event(), Mock())
            build.assert_not_called()
            send.assert_called_once()
