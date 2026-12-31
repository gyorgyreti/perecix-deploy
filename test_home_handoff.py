"""Run with the Home checkout on PYTHONPATH. Uses only its ephemeral fixture."""

import hashlib
import json
import shutil
import unittest
from functools import partial
from unittest.mock import patch

from deploy import home_evidence as ev
from deploy import home_signing
from deploy.home_handoff import handoff
from home_fixture import FixtureEngine as Engine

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
                    {
                        "HOME_WORKSHOP_ID": "sha256:" + "1" * 64,
                        "PERECIX_BOOT_TAG": ":deploy-" + "1" * 32,
                    },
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

    def test_owner_wait(self):
        from deploy.home_handoff import local_exchange
        from deploy.home_sign_worker import waiting

        store = self.home / "home-signing"
        store.mkdir(exist_ok=True)
        (store / "approved-public.json").write_bytes(b"fixture")
        with patch.object(fixture.contract.sig, "load_keys", return_value=self.f.keys):
            local_exchange(self.home, self.f.root, self.run_data)
        task = {"snapshot": self.run_data}
        self.assertTrue(waiting(self.home, task))
        inbox = store / "inputs" / (self.folder.name + ".json")
        raw = inbox.read_bytes()
        body = json.loads(raw)
        body["manifest"]["sha"] = "0" * 40
        for invalid in (raw + b" ", json.dumps(body, sort_keys=True).encode()):
            inbox.write_bytes(invalid)
            with self.assertRaises(ValueError):
                waiting(self.home, task)

    def signed_run(self):
        from deploy.engine import plan_specs

        done = self.run_data
        done.update(state="running", approved=True, branch="main", request_id="release")
        steps = done["steps"]
        for i, (name, spec) in enumerate(plan_specs(done["repo"], False).items()):
            item = steps.setdefault(name, {"step": name, "id": f"{100 + i:032x}"})
            item.update(
                needs=spec["needs"], where=spec.get("where") or spec["hosts"][0]
            )
            if name in ("sign", "publish"):
                continue
            item.update(state="success", code=0)
            if "evidence" not in item:
                runtime = None
                if name in ev.PYTHONS:
                    runtime = {
                        "host": item["where"],
                        "kernel": "6.1",
                        "python": ev.PYTHONS[name] + ".1",
                        "arch": "x86_64",
                        "image": "sha256:" + "1" * 64,
                    }
                item["evidence"] = ev.record(
                    self.home, Engine.task(done, item), self.f.root, {}, runtime=runtime
                )
        self.sign.pop("binding")
        self.sign["request"] = home_signing.request(done)
        self.sign.update(self.check())
        self.folder = self.folder.with_name(self.sign["binding"]["output_id"])
        self.deliver()
        self.sign.update(self.check(), state="success")
        return done

    def test_stage_heartbeat(self):
        import sqlite3
        from ssl import DER_cert_to_PEM_cert
        from unittest.mock import MagicMock
        from uuid import UUID

        from deploy import cli, home_stage, worker

        run = self.signed_run()
        db = self.home / "engine.db"
        engine = Engine(db)
        engine.data["runs"][run["id"]] = run
        caps = ["home", "home-stage-v1"]
        for host in ("mac", "windows"):
            (self.home / (host + ".crt")).write_text(
                DER_cert_to_PEM_cert(host.encode())
            )

        def reconnect():
            nonlocal engine
            engine.db.close()
            engine = Engine(db)
            return engine.data["runs"][run["id"]]

        self.addCleanup(lambda: engine.db.close())

        def beat(result=None, host="mac", capabilities=caps):
            ws = MagicMock()
            ws.request.path = "/"
            envelope = {"host": host, "os": "test", "capabilities": capabilities}
            ws.__iter__.return_value = [worker.heartbeat(envelope, result)]
            relay = MagicMock()
            relay.pending.is_set.return_value = False
            ws.socket.getpeercert.return_value = host.encode()
            with patch.object(cli, "HOME", self.home):
                cli.handle_worker(ws, engine, relay)
            raw = ws.send.call_args.args[0]
            self.assertLessEqual(len(raw.encode()), 65536)
            return json.loads(raw)

        with (
            patch.object(worker.sys, "platform", "darwin"),
            patch.object(worker.subprocess, "run") as probe,
        ):
            self.assertFalse(worker.stage_capable("windows", ["home"]))
            self.assertFalse(worker.stage_capable("mac", []))
            probe.assert_not_called()
            self.assertTrue(worker.stage_capable("mac", ["home"]))
            with (
                patch.object(worker, "capabilities", return_value=["home"]),
                patch.object(worker, "capability", return_value="fixture"),
                patch.object(worker.shutil, "which", return_value=None) as which,
            ):
                self.assertNotIn("home-upload-v1", worker.worker_capabilities("mac"))
                which.return_value = "gh"
                self.assertIn("home-upload-v1", worker.worker_capabilities("mac"))
                self.assertNotIn(
                    "home-upload-v1", worker.worker_capabilities("windows")
                )
            probe.side_effect = OSError
            self.assertFalse(worker.stage_capable("mac", ["home"]))
        self.assertEqual(beat(host="windows"), {})
        self.assertEqual(beat(capabilities=["home", "home-sign-v1"]), {})
        self.assertEqual(beat(capabilities=["home-stage-v1"]), {})
        self.assertNotIn("stage_job", run["steps"]["publish"])
        with (
            patch.object(engine, "save", side_effect=sqlite3.OperationalError),
            self.assertRaises(sqlite3.OperationalError),
        ):
            beat()
        self.assertNotIn("stage_job", run["steps"]["publish"])
        job = beat()["task"]
        key = job["id"]
        self.assertEqual(UUID(key).hex, key)
        self.assertEqual(job["step"], "stage_publication")
        run = reconnect()
        self.assertEqual(run["steps"]["publish"]["stage_job"], key)
        self.assertEqual(beat(), {"task": job})
        running = {"id": key, "state": "running"}
        self.assertEqual(beat(running), {})
        result = home_stage.stage(self.home, self.f.root, job, "mac", self.f.keys)
        self.assertEqual(beat(result, "windows"), {})
        self.assertEqual(beat(result, capabilities=["home"]), {})
        self.assertEqual(beat(result | {"id": "0" * 32}), {"ack": "0" * 32})
        publish = run["steps"]["publish"]
        self.assertNotIn("stage_result", publish)
        snapshot = json.dumps(run)
        ack = {"ack": key}
        run["state"] = "cancelled"
        self.assertEqual(beat(running), {"cancel": key})
        self.assertEqual(beat(result), ack)
        self.assertNotIn("stage_result", publish)
        for change in ({"release": "YQ=="}, {"manifest": {}}, {"state": "failed"}):
            engine.data["runs"][run["id"]] = json.loads(snapshot)
            self.assertEqual(beat(result | change), ack)
            failed = reconnect()
            self.assertEqual(failed["state"], "failed")
            self.assertNotIn("stage_result", failed["steps"]["publish"])
        engine.data["runs"][run["id"]] = json.loads(snapshot)
        with (
            patch.object(engine, "save", side_effect=sqlite3.OperationalError),
            self.assertRaises(sqlite3.OperationalError),
        ):
            beat(result)
        self.assertNotIn(
            "stage_result", engine.data["runs"][run["id"]]["steps"]["publish"]
        )
        self.assertEqual(beat(result | {"log": ""}), ack)
        saved = reconnect()
        publish = saved["steps"]["publish"]
        self.assertEqual(publish["stage_result"], result)
        self.assertEqual(publish["state"], "waiting")
        with patch.object(home_stage, "accept") as accept:
            self.assertEqual(beat(result), ack)
            self.assertEqual(beat(), {})
            accept.assert_not_called()

    def test_release_controller(self):
        import time
        from copy import deepcopy
        from dataclasses import replace

        from deploy import home_github as gh
        from deploy import home_stage
        from deploy.eligibility import HOME, HomeGrant
        from deploy.engine import Engine as Controller
        from test_home_metadata import metadata_api

        run = self.signed_run()
        run["local_only"] = False
        pub = run["steps"]["publish"]
        pub["stage_job"] = "a" * 32
        pub["stage_result"] = home_stage.stage(
            self.home, self.f.root, home_stage.assignment(run), "mac", self.f.keys
        )
        sha, version = run["sha"], run["version"]
        grant = HomeGrant(sha, sha, version, "release", time.time() + 90, True)
        api, objects, writes, _, _, control = metadata_api(self, run, True)
        db = self.home / "release.db"
        key = {"run_id": run["id"]}
        empty = {"complete": True, "repo": gh.FULL, "tag": None, "releases": []}
        with (
            patch.object(gh, "request", api),
            patch.object(gh, "snapshot", return_value=empty),
            patch.object(gh, "_send") as send,
        ):

            def connect():
                engine = Controller(
                    db, home_grant=grant, metadata_api=gh.request, publication_api=gh
                )
                self.addCleanup(engine.db.close)
                return engine

            engine = connect()
            engine.data["products"][HOME] = {
                "repo": HOME,
                "sha": sha,
                "version": version,
                "pending": True,
            }
            args = {
                "repo": HOME,
                "commit_sha": sha,
                "configuration": {"mode": "release", "version": version},
            }
            # Match the offline producer's run and job IDs at the real entry point.
            names = engine.call("get_release_plan", args)
            ids = [run["steps"][name]["id"] for name in names]
            with patch("deploy.engine.uid", side_effect=[*ids, run["id"], *ids]):
                self.assertEqual(engine.call("start_deploy", args), key)
            active = engine.data["runs"][run["id"]]
            engine.tick()
            send.assert_not_called()
            self.assertNotIn("request", active["steps"]["sign"])
            for name, result in run["steps"].items():
                self.assertEqual(active["steps"][name]["id"], result["id"])
                active["steps"][name].update(result)
            pub = active["steps"]["publish"]
            engine.tick()
            self.assertEqual(pub["metadata"]["state"], "prepared")
            control["uncertain"] = True
            engine.tick()
            self.assertEqual(pub["metadata"]["state"], "unconfirmed")
            head = control["head"]
            engine.data["products"][HOME]["sha"] = head
            engine.save()
            engine.db.close()
            engine = connect()
            run = engine.data["runs"][key["run_id"]]
            pub = run["steps"]["publish"]
            engine.tick()
            self.assertEqual(pub["metadata"]["state"], "verified")
            for fault in ("foreign", "parent", "revoked", "stage", "version"):
                with self.subTest(fault=fault):
                    other = Controller(
                        ":memory:",
                        home_grant=grant,
                        metadata_api=gh.request,
                        publication_api=gh,
                    )
                    self.addCleanup(other.db.close)
                    other.data = deepcopy(engine.data)
                    candidate = other.data["runs"][run["id"]]
                    product = other.data["products"][HOME]
                    if fault == "foreign":
                        product["sha"] = "f" * 40
                    elif fault == "version":
                        product["version"] = "2.0.0"
                    elif fault == "stage":
                        candidate["steps"]["publish"]["stage_result"]["release"] = (
                            "YQ=="
                        )
                    elif fault == "parent":
                        objects["commits/" + head]["parents"].append({"sha": "f" * 40})

                    def read(*args, fault=fault, other=other):
                        if fault == "revoked":
                            other.home_grant = None
                        return empty

                    with patch.object(gh, "snapshot", side_effect=read):
                        other.tick()
                    objects["commits/" + head]["parents"] = [{"sha": sha}]
                    self.assertIn(candidate["state"], ("failed", "cancelled"))
                    send.assert_not_called()
            engine.tick()
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[:2], ("POST", "git/refs"))
            self.assertEqual(len(writes), 1)
            engine.call("cancel_deploy", key)
            engine.home_grant = None
            engine.tick()
            self.assertEqual(pub["readback"], "unconfirmed")
            self.assertTrue(pub["uncertain"])
            self.assertEqual(pub["publication"]["intent"]["op"], "tag")
            engine.home_grant = replace(grant, candidate=head, main=head)
            with self.assertRaises(ValueError):
                engine.call(
                    "start_deploy",
                    {
                        "repo": HOME,
                        "commit_sha": head,
                        "configuration": {"mode": "release", "version": version},
                    },
                )
            self.assertEqual(send.call_count, 1)

    def test_metadata_tick(self):
        from deploy import home_stage

        original = self.signed_run()
        pub = original["steps"]["publish"]
        pub["stage_job"] = "a" * 32
        pub["stage_result"] = home_stage.stage(
            self.home, self.f.root, home_stage.assignment(original), "mac", self.f.keys
        )

        for scenario in (
            "ok",
            "lost",
            "crash",
            "before",
            "unchanged",
            "race",
            "revoked",
            "cancel",
            "approval",
            "sha",
            "receipt",
            "pin_save",
            "intent_save",
            "prepare",
        ):
            with self.subTest(scenario=scenario):
                self.check_metadata_tick(original, scenario)

    def check_metadata_tick(self, original, scenario):
        import sqlite3
        from copy import deepcopy

        from test_home_metadata import metadata_api

        rid = original["id"]
        db = self.home / (scenario + ".db")
        fake = metadata_api(self, original)
        writes = []

        def api(repo, path, method, **body):
            if method != "GET":
                writes.append(method)
            if scenario == "prepare" and method == "POST" and writes == ["POST"]:
                raise TimeoutError
            if method == "PATCH":
                reader = Engine(db)
                try:
                    stored = reader.data["runs"][rid]["steps"]["publish"]["metadata"]
                    self.assertEqual(stored["state"], "pending")
                    self.assertEqual(stored["intent"], stored["pin"]["commit"])
                finally:
                    reader.db.close()
                if scenario == "unchanged":
                    return {}
                if scenario in ("before", "race"):
                    raise TimeoutError
            if (
                scenario == "revoked"
                and path == "git/ref/heads/main"
                and active["steps"]["publish"].get("metadata")
            ):
                active["approved"] = False
            response = fake(repo, path, method, **body)
            if (
                scenario == "race"
                and "PATCH" in writes
                and path == "git/ref/heads/main"
            ):
                response["object"]["sha"] = "f" * 40
            if method == "PATCH" and scenario == "lost":
                raise TimeoutError
            if method == "PATCH" and scenario == "crash":
                raise SystemExit
            return response

        active = None

        def tick(failure=None):
            nonlocal active
            engine = Engine(db, metadata_api=api)
            try:
                active = run = engine.data["runs"].setdefault(rid, deepcopy(original))
                if failure:
                    with (
                        patch.object(
                            engine, "save", side_effect=sqlite3.OperationalError
                        ),
                        self.assertRaises(sqlite3.Error),
                    ):
                        engine.tick()
                elif (
                    scenario == "crash"
                    and "PATCH" not in writes
                    and "metadata" in run["steps"]["publish"]
                ):
                    with self.assertRaises(SystemExit):
                        engine.tick()
                else:
                    engine.tick()
                return run
            finally:
                engine.db.close()

        if scenario == "pin_save":
            tick(True)
            self.assertNotIn("PATCH", writes)
        first = tick()
        if scenario == "prepare":
            self.assertNotIn("metadata", first["steps"]["publish"])
            first = tick()
        self.assertEqual(first["steps"]["publish"]["metadata"]["state"], "prepared")
        self.assertNotIn("PATCH", writes)
        if scenario in ("cancel", "approval", "sha", "receipt"):
            editor = Engine(db)
            run = editor.data["runs"][rid]
            if scenario == "cancel":
                run["state"] = "cancelled"
            elif scenario == "approval":
                run["approved"] = False
            elif scenario == "sha":
                run["sha"] = "f" * 40
            else:
                run["steps"]["publish"]["stage_result"]["release"] = "YQ=="
            editor.save()
            editor.db.close()
            self.assertIn(tick()["state"], ("failed", "cancelled"))
            self.assertNotIn("PATCH", writes)
            return
        if scenario == "intent_save":
            tick(True)
            self.assertNotIn("PATCH", writes)
        tick()
        tick()
        final = tick()
        if scenario == "revoked":
            self.assertNotIn("PATCH", writes)
            self.assertEqual(final["state"], "failed")
            return
        self.assertEqual(writes.count("PATCH"), 1)
        if scenario == "race":
            self.assertEqual(final["state"], "failed")
        else:
            self.assertEqual(final["state"], "running")
            self.assertEqual(
                final["steps"]["publish"]["metadata"]["state"],
                "unconfirmed" if scenario in ("before", "unchanged") else "verified",
            )

    def publication_fixture(self):
        from dataclasses import asdict

        from deploy import home_stage
        from deploy import home_upload as up
        from test_home_metadata import check_metadata

        run = self.signed_run()
        pub = run["steps"]["publish"]
        pub["stage_job"] = "a" * 32
        pub["stage_result"] = home_stage.stage(
            self.home, self.f.root, home_stage.assignment(run), "mac", self.f.keys
        )
        stage, data = home_stage.accept(run, pub["stage_result"], "mac")
        api, pin = check_metadata(self, run, stage, data)
        pub["metadata"] = {
            "pin": asdict(pin),
            "state": "verified",
            "intent": pin.commit,
        }
        identity = up.home_release.identity(
            api, run, pin, self.home, self.f.root, "mac", self.f.keys
        )
        tag = identity["tag"]
        release = {
            "id": 42,
            "url": up.github.URL + "/releases/42",
            "tag_name": tag,
            "target_commitish": pin.commit,
            "draft": True,
            "prerelease": False,
            "assets": [],
        }
        snapshot = {
            "repo": up.github.FULL,
            "complete": True,
            "tag": {
                "ref": "refs/tags/" + tag,
                "object": {"type": "commit", "sha": pin.commit},
            },
            "releases": [release],
        }
        return run, api, pin, identity, snapshot, stage, data

    def test_publication_guards(self):
        from copy import deepcopy

        from deploy import home_github as gh

        run, api, pin, _, remote, _, _ = self.publication_fixture()
        remote.update(tag=None, releases=[])

        def check(scenario):
            candidate = deepcopy(run)
            pub = candidate["steps"]["publish"]
            transport = {"disabled": None, "unknown": object()}.get(scenario, gh)
            if scenario == "cancel":
                candidate["state"] = "cancelled"
            if scenario == "approval":
                candidate["approved"] = False
            if scenario == "receipt":
                pub["stage_result"]["release"] = "YQ=="

            def request(repo, path, *args, **kwargs):
                result = api(repo, path, *args, **kwargs)
                if scenario == "main" and path == "git/ref/heads/main":
                    return {"object": {"type": "commit", "sha": pin.source}}
                return result

            def read(*args):
                if scenario == "race" and "publication" in pub:
                    candidate["approved"] = False
                return remote | {"complete": scenario != "read"}

            engine = Engine(":memory:", metadata_api=request, publication_api=transport)
            engine.data["runs"][run["id"]] = candidate
            with (
                self.subTest(scenario=scenario),
                patch.object(gh, "request", request),
                patch.object(gh, "snapshot", read),
                patch.object(gh, "_send") as send,
            ):
                engine.tick()
                engine.db.close()
                send.assert_not_called()
                self.assertEqual("publication" in pub, scenario == "race")

        for scenario in (
            "disabled",
            "unknown",
            "cancel",
            "approval",
            "main",
            "read",
            "receipt",
            "race",
        ):
            check(scenario)

    def test_publication_tick(self):
        from copy import deepcopy

        from deploy import home_github as gh
        from deploy import home_upload

        run, api, _, identity, remote, _, _ = self.publication_fixture()
        ref = remote.pop("tag")
        release = remote["releases"].pop()
        remote["tag"] = None
        db = self.home / "publication.db"
        writes = []

        def send(method, path, body):
            reader = Engine(db)
            try:
                stored = reader.data["runs"][run["id"]]["steps"]["publish"]
                writes.append((path, stored["publication"]["intent"]["op"]))
            finally:
                reader.db.close()
            raise TimeoutError

        def tick():
            engine = Engine(db, metadata_api=api, publication_api=gh)
            try:
                active = engine.data["runs"].setdefault(run["id"], deepcopy(run))
                engine.tick()
                return active["steps"]["publish"]["publication"]
            finally:
                engine.db.close()

        with (
            patch.object(gh, "request", api),
            patch.object(gh, "snapshot", side_effect=lambda *_: deepcopy(remote)),
            patch.object(gh, "_send", send),
            patch("deploy.home_release._verified", side_effect=AssertionError),
        ):
            first = tick()
            self.assertEqual(first["identity"], identity)
            self.assertEqual(tick(), first)
            self.assertEqual(writes, [("git/refs", "tag")])
            remote["tag"] = ref
            draft = tick()
            self.assertEqual(tick(), draft)
            self.assertEqual(writes[-1], ("releases", "draft"))
            remote["releases"].append(release)
            for i, name in enumerate(sorted(identity["assets"]), 1):
                saved = tick()
                self.assertEqual(saved["intent"], {"op": "upload", "name": name})
                self.assertEqual(home_upload.assignment(run, saved)["name"], name)
                self.assertEqual(tick(), saved)
                self.assertEqual(len(writes), 2)
                receipt = identity["assets"][name]
                release["assets"].append(
                    {
                        "id": i,
                        "name": name,
                        "state": "uploaded",
                        "size": receipt["size"],
                        "digest": "sha256:" + receipt["sha256"],
                    }
                )
            pending = tick()
            self.assertEqual(tick(), pending)
            self.assertEqual(writes[2:], [("releases/42", "publish")])
            release["draft"] = False
            self.assertEqual(tick()["phase"], "published")
            self.assertEqual(len(writes), 3)

    def test_upload_heartbeat(self):
        import sqlite3
        from ssl import DER_cert_to_PEM_cert
        from unittest.mock import MagicMock

        from deploy import cli, worker
        from deploy import home_upload as up

        run, api, _, _, remote, _, _ = self.publication_fixture()
        gh = up.github
        db = self.home / "upload.db"
        caps = ["home", "home-stage-v1", "home-upload-v1"]
        (self.home / "mac.crt").write_text(DER_cert_to_PEM_cert(b"mac"))

        def beat(result=None, capabilities=caps):
            ws = MagicMock()
            ws.socket.getpeercert.return_value = b"mac"
            envelope = {"host": "mac", "os": "fixture", "capabilities": capabilities}
            ws.__iter__.return_value = [worker.heartbeat(envelope, result)]
            cli.handle_worker(ws, engine, MagicMock())
            raw = ws.send.call_args.args[0]
            self.assertLessEqual(len(raw.encode()), 65536)
            return json.loads(raw)

        with (
            patch.object(cli, "HOME", self.home),
            patch.object(gh, "request", api),
            patch.object(gh, "snapshot", return_value=remote),
            patch.object(gh, "_send", side_effect=AssertionError),
        ):
            engine = Engine(db, metadata_api=api, publication_api=gh)
            self.addCleanup(lambda: engine.db.close())
            engine.data["runs"][run["id"]] = run
            engine.tick()
            pub = run["steps"]["publish"]
            self.assertNotIn("task", beat(capabilities=caps[:-1]))
            with patch.object(engine, "save", side_effect=sqlite3.OperationalError):
                self.assertRaises(sqlite3.Error, beat)
            self.assertNotIn("upload_jobs", pub)
            with patch.object(up.home_stage, "bounded", side_effect=ValueError):
                self.assertNotIn("task", beat())
            self.assertNotIn("upload_jobs", pub)
            first = beat()["task"]
            engine.db.close()
            engine = Engine(db)
            self.assertNotIn("task", beat())
            engine.publication_api, engine.metadata_api = gh, api
            pub = engine.data["runs"][run["id"]]["steps"]["publish"]
            self.assertEqual(pub["upload_jobs"][first["id"]], first["manifest_sha256"])
            self.assertEqual(first, beat()["task"])
            for index, state in enumerate(
                ("success", "unconfirmed", "failed", "late", "invalid"), 1
            ):
                task = beat()["task"]
                job = task["id"]
                self.assertNotEqual(job, pub["stage_job"])
                foreign = up._result(task, "success") | {"id": "e" * 32}
                self.assertNotIn("task", beat(foreign))
                self.assertEqual(beat()["task"], task)
                self.assertNotIn("task", beat({"id": job, "state": "running"}))
                result = up._result(
                    task, "success" if state != "unconfirmed" else state
                )
                if state == "success":
                    shutil.copyfile(
                        self.f.root / "controller" / fixture.contract.sig.KEYS_FILE,
                        self.home / "home-signing" / "approved-public.json",
                    )
                    with (
                        patch.object(up.sys, "platform", "darwin"),
                        patch.object(up, "_sync_directory"),
                        patch.object(up, "_post") as post,
                        patch(
                            "deploy.home_publication._compress",
                            side_effect=AssertionError,
                        ),
                    ):
                        self.check_stage_worker(task, result)
                        post.assert_called_once()
                if state == "failed":
                    result = {"id": job, "state": "failed", "uncertain": True}
                if state == "invalid":
                    result["intent_id"] = "0" * 64
                if state != "late":
                    self.assertEqual(beat(result | {"log": ""})["ack"], job)
                    expected = (
                        "uncertain"
                        if state in ("failed", "invalid")
                        else "readback_required"
                    )
                    self.assertEqual(pub["upload_jobs"][job], expected)
                    engine.tick()
                    self.assertNotIn("task", beat())
                    self.assertNotIn(task["name"], pub["publication"]["confirmed"])
                remote["releases"][0]["assets"].append(
                    {
                        "id": index,
                        "name": task["name"],
                        "state": "uploaded",
                        "size": task["size"],
                        "digest": "sha256:" + task["sha256"],
                    }
                )
                engine.tick()
                self.assertIn(task["name"], pub["publication"]["confirmed"])
                reply = beat(result)
                self.assertEqual(reply["ack"], job)
                self.assertNotIn("task", reply)
            last = beat()["task"]
            engine.data["runs"][run["id"]]["state"] = "cancelled"
            self.assertEqual(beat(up._result(last, "success"))["ack"], last["id"])
            self.assertNotIn("task", beat())

    def test_upload(self):
        from deploy import home_upload as up

        run, api, pin, identity, snapshot, stage, data = self.publication_fixture()
        release = snapshot["releases"][0]
        saved, _ = up.home_release.decide(identity, snapshot)
        task = up.assignment(run, saved)

        def execute(job=task):
            return up.upload(self.home, self.f.root, job, "mac", self.f.keys)

        with (
            patch.object(up.sys, "platform", "darwin"),
            patch.object(up.github, "request", api),
            patch.object(up.github, "snapshot", return_value=snapshot),
            patch.object(up, "_sync_directory"),
            patch.object(up, "_run") as gh,
            patch.object(up.http.client, "HTTPSConnection") as connect,
        ):
            gh.return_value.stdout = b"fake_secret"
            client = connect.return_value
            client.getresponse.return_value.status = 201
            sent = []

            def send(method, target, *, body, headers):
                sent.append((method, target, body.read(), headers["Content-Length"]))

            client.request.side_effect = send
            for change in (
                {"size": 0},
                {"name": "../x"},
                {"id": "f" * 32},
                {"commit": pin.source},
                {"path": "other"},
            ):
                with self.assertRaises(ValueError):
                    execute(task | change)
            for obj, change in (
                (snapshot, {"complete": False}),
                (release, {"id": 43}),
                (release, {"draft": False}),
                (release, {"target_commitish": pin.source}),
            ):
                with patch.dict(obj, change), self.assertRaises(ValueError):
                    execute()
            with (
                patch.object(up.sys, "platform", "win32"),
                self.assertRaises(ValueError),
            ):
                execute()
            gh.assert_not_called()
            result = execute()
            connect.assert_called_once_with("uploads.github.com", timeout=60)
            self.assertEqual(
                gh.call_args.args[0],
                ["gh", "auth", "token", "--hostname", "github.com"],
            )
            with self.assertRaises(ValueError):
                up.accept(run, saved, result | {"id": "f" * 32}, "mac")
            self.assertEqual(result["state"], "success")
            self.assertEqual(up.accept(run, saved, result, "mac"), "readback_required")
            self.assertEqual(
                sent,
                [
                    (
                        "POST",
                        "/" + up.github.ROOT + "/releases/42/assets?name=RELEASE.json",
                        data,
                        str(len(data)),
                    )
                ],
            )
            self.assertEqual(execute()["state"], "unconfirmed")
            self.assertEqual(len(sent), 1)
            release["assets"].append(
                {
                    "id": 1,
                    "name": task["name"],
                    "state": "uploaded",
                    "size": task["size"],
                    "digest": "sha256:" + task["sha256"],
                }
            )
            with self.assertRaises(ValueError):
                execute()
            saved, _ = up.home_release.decide(identity, snapshot)
            second = up.assignment(run, saved)
            client.getresponse.side_effect = TimeoutError("fake_secret")
            lost = execute(second)
            self.assertNotIn("fake_secret", str(lost))
            self.assertEqual(lost["state"], "unconfirmed")
            self.assertEqual(execute(second), lost)
            self.assertEqual(len(sent), 2)
            path = self.home / stage["paths"][second["name"]]
            self.assertEqual(sent[-1][2], path.read_bytes())
            release["assets"].append(
                {
                    "id": 2,
                    "name": second["name"],
                    "state": "uploaded",
                    "size": second["size"],
                    "digest": "sha256:" + second["sha256"],
                }
            )
            third = up.assignment(run, up.home_release.decide(identity, snapshot)[0])
            client.getresponse.side_effect = None
            client.getresponse.return_value.status = 422
            self.assertEqual(execute(third)["state"], "unconfirmed")
            self.assertEqual(execute(third)["state"], "unconfirmed")
            self.assertEqual(len(sent), 3)
            release["assets"].pop()
            path.write_bytes(b"x" * second["size"])
            with self.assertRaises(ValueError):
                execute(second)

    def test_stage_contract(self):
        from deploy import home_stage as stage

        done = self.signed_run()
        publish = done["steps"]["publish"]
        logical_id = publish["id"]
        for invalid in (None, "A" * 32, "a" * 31, logical_id, self.sign["id"]):
            publish["stage_job"] = invalid
            with self.assertRaises(ValueError):
                stage.assignment(done)
        publish["stage_job"] = "a" * 32
        job = stage.assignment(done)
        self.assertEqual(job["id"], "a" * 32)
        self.assertEqual(job["snapshot"]["steps"]["publish"]["id"], logical_id)
        stage.validate(job, "mac")
        for change in ({"command": "x"}, {"id": "0" * 32}, {"output_id": "0" * 64}):
            with self.assertRaises(ValueError):
                stage.validate(job | change, "mac")
        for change in ({"preview": True}, {"local_only": True}, {"dry": True}):
            with self.assertRaises(ValueError):
                stage.assignment(done | change)
        response = stage.stage(self.home, self.f.root, job, "mac", self.f.keys)
        self.check_stage_worker(job, response)
        manifest, data = stage.accept(done, response, "mac")
        self.assertEqual(
            stage.accept(done, response | {"log": ""}, "mac"), (manifest, data)
        )
        for change in (
            {"log": "x"},
            {"log": None},
            {"log": "", "extra": 1},
            {"id": logical_id},
        ):
            with self.assertRaises(ValueError):
                stage.accept(done, response | change, "mac")
        self.assertEqual(data, (self.folder / "RELEASE.json").read_bytes())
        self.assertEqual(len(manifest["assets"]), 8)
        for change in ({"release": "A" * 65536}, {"release": "YQ=="}, {"id": "0" * 32}):
            with self.assertRaises(ValueError):
                stage.accept(done, response | change, "mac")
        manifest["paths"]["RELEASE.json"] = "../bad"
        manifest.pop("manifest_sha256")
        with self.assertRaises(ValueError):
            stage.accept(done, response | {"manifest": stage.seal(manifest)}, "mac")

    def check_stage_worker(self, job, response):
        import threading
        from unittest.mock import MagicMock

        from deploy import home_sign_worker, worker

        stop = threading.Event()
        git = worker.run

        def local(*args, **kwargs):
            if "fetch" in args:
                self.assertEqual(args[-1], job["sha"])
                bundle = kwargs["cwd"].parent / "fixture.bundle"
                git("git", "bundle", "create", str(bundle), "HEAD", cwd=self.f.root)
                args = (*args[:-2], str(bundle), "HEAD")
                kwargs["env"]["GIT_ALLOW_PROTOCOL"] = "file"
            return git(*args, **kwargs)

        def child(command, *, cwd, env, stdin, stdout, stderr):
            self.assertEqual(git("git", "rev-parse", "HEAD", cwd=cwd), job["sha"])
            self.assertEqual(str(cwd.parent), env["HOME"])
            self.assertEqual(command[-1], str(cwd.resolve()))
            self.assertIn("child(local_stage)", command[4])
            self.assertEqual(json.load(stdin), job)
            ev.verify_checkout(cwd, job["snapshot"]["steps"]["mac"]["evidence"])
            if job["step"] == "upload_asset":
                self.assertIn("GH_CONFIG_DIR", env)
                self.assertEqual(
                    home_sign_worker.local_stage(self.home, cwd, job), response
                )
            stdout.write(json.dumps(response).encode())
            proc = MagicMock(returncode=0)
            proc.poll.return_value = 0
            proc.__enter__.return_value = proc
            return proc

        def execute(task=job, host="mac"):
            return worker.execute(task, host, stop, lambda line: None)

        with (
            patch.object(worker, "HOME", self.home),
            patch.object(worker, "run", side_effect=local) as checkout,
            patch.object(home_sign_worker, "subprocess") as process,
        ):
            self.assertEqual(execute(host="windows")["state"], "failed")
            self.assertEqual(execute(job | {"command": "x"})["state"], "failed")
            stop.set()
            self.assertEqual(execute()["state"], "cancelled")
            checkout.assert_not_called()
            stop.clear()
            process.Popen.side_effect = child
            self.assertEqual(execute(), response)
            process.Popen.side_effect = RuntimeError("private")
            if job["step"] == "upload_asset":
                self.assertTrue(execute()["uncertain"])
                return
            self.assertEqual(
                execute(), {"state": "failed", "code": -1, "log": "Home staging failed"}
            )
        envelope = {"host": "mac", "os": "", "capabilities": ["home"]}
        self.assertEqual(
            json.loads(worker.heartbeat(envelope, response))["result"], response
        )
        envelope["os"] = "x" * (65537 - len(worker.heartbeat(envelope, response)))
        message = worker.heartbeat(envelope, response)
        self.assertLessEqual(len(message.encode()), 65536)
        self.assertEqual(json.loads(message)["result"]["state"], "failed")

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

    def test_companion(self):
        import subprocess
        import sys

        self.deliver()
        run = self.run_data
        run.update(approved=True, branch="main", request_id="release")
        self.assertTrue(
            home_signing.accept(run, dict(self.check(), code=0, state="success"))
        )
        self.sign.update(state="success")
        stage = self.home / "desktop"
        stage.mkdir()
        cache = self.home / "home-cache" / run["id"] / self.f.pins["producer_id"]
        shutil.copyfile(self.folder / "RELEASE.json", stage / "RELEASE.json")
        shutil.copyfile(cache / fixture.contract.APP, stage / "app.tar.gz")
        for platform, path in fixture.contract.RUNTIMES.items():
            shutil.copyfile(cache / path, stage / f"{platform}-runtime.tar.gz")

        def receipts():
            return json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-m",
                        "server.controller_companion",
                        str(stage),
                        run["version"],
                        str(self.f.root / fixture.FILES[1]),
                    ]
                )
            )

        files = receipts()
        proof = home_signing.companion(run, files)
        self.assertEqual(proof["output_id"], self.folder.name)
        self.assertEqual(
            proof["manifest_sha256"], self.sign["request"]["manifest_sha256"]
        )
        for obj, key in (
            (run, "sha"),
            (self.sign["binding"], "output_id"),
            (run["steps"]["build"]["evidence"], "manifest_sha256"),
            (files["RELEASE.json"], "sha256"),
        ):
            with (
                patch.dict(obj, {key: "0" * len(obj[key])}),
                self.assertRaises(ValueError),
            ):
                home_signing.companion(run, files)
        # A gzip timestamp change preserves signed contents but breaks provenance.
        with (stage / "app.tar.gz").open("r+b") as stream:
            stream.seek(4)
            stream.write(b"TIME")
        with self.assertRaises(subprocess.CalledProcessError):
            receipts()
        changed = dict(files)
        changed["app.tar.gz"] = dict(
            files["app.tar.gz"],
            sha256=hashlib.sha256((stage / "app.tar.gz").read_bytes()).hexdigest(),
        )
        with self.assertRaises(ValueError):
            home_signing.companion(run, changed)

    def test_publication_inputs(self):
        from deploy.home_publication import asset_size, publication_inputs

        self.deliver()
        self.sign.update(self.check(), state="success")
        run = self.run_data
        run.update(approved=True, branch="main", request_id="release")
        check = partial(
            publication_inputs, self.home, self.f.root, run, "mac", self.f.keys
        )
        result = check()
        self.assertEqual(result, check())
        version = fixture.VERSION
        self.assertEqual(
            set(result["assets"]),
            {
                "RELEASE.json",
                "app.tar.gz",
                "macos-arm64-runtime.tar.gz",
                "macos-x64-runtime.tar.gz",
                "windows-x64-runtime.tar.gz",
                "perecix-home-linux-arm64.json",
                f"perecix-home-{version}-linux-arm64.update",
            },
        )
        self.assertEqual(result["source"], self.sign["request"])
        build = run["steps"]["build"]["evidence"]
        self.assertEqual(
            result["pending_image"],
            {
                "name": f"perecix-home-{version}-linux-arm64.img.gz",
                "raw": build["files"][ev.IMAGE],
            },
        )
        asset_size(2**31 - 1)
        for size in (0, True, 2**31, 2**31 + 1):
            with self.assertRaises(ValueError):
                asset_size(size)
        for value in ("99.99.99", "../1.0.0"):
            with patch.dict(run, version=value), self.assertRaises(ValueError):
                check()
        cache = self.home / "home-cache" / run["id"] / build["producer_id"]
        for path in [
            *self.folder.iterdir(),
            cache / "data/controller/app.tar.gz",
            cache / ev.IMAGE,
        ]:
            original = path.read_bytes()
            path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
            with self.assertRaises(ValueError):
                check()
            path.write_bytes(original)
        (self.folder / "RELEASE.json").unlink()
        with self.assertRaises(ValueError):
            check()

    def test_publication_metadata(self):
        from deploy.home_publication import stage_publication
        from test_home_metadata import check_metadata

        self.deliver()
        self.sign.update(self.check(), state="success")
        run = self.run_data
        run.update(approved=True, branch="main", request_id="release")
        result = stage_publication(self.home, self.f.root, run, "mac", self.f.keys)
        statement = self.home / result["paths"]["RELEASE.json"]
        request, pin = check_metadata(self, run, result, statement.read_bytes())
        from deploy.home_release import reconcile

        def read(repo, tag):
            self.assertEqual(tag, "v" + run["version"])
            return {"repo": repo, "complete": True, "tag": None, "releases": []}

        check = partial(
            reconcile,
            request,
            read,
            run,
            pin,
            self.home,
            self.f.root,
            "mac",
            self.f.keys,
        )
        state, decision = check()
        self.assertEqual(decision, "ready")
        self.assertEqual(state["identity"]["assets"], result["assets"])
        self.assertEqual(check(json.loads(json.dumps(state)))[1], "unconfirmed")
        from unittest.mock import Mock

        from deploy.home_release import publish_one

        repo = state["identity"]["repo"]
        tag = state["identity"]["tag"]
        release = {
            "id": 9,
            "url": f"https://api.github.com/repos/{repo}/releases/9",
            "draft": True,
            "prerelease": False,
            "tag_name": tag,
            "target_commitish": pin.commit,
            "assets": [],
        }

        def draft(repo, tag):
            return dict(
                read(repo, tag),
                releases=[release],
                tag={
                    "ref": "refs/tags/" + tag,
                    "object": {"type": "commit", "sha": pin.commit},
                },
            )

        upload = Mock(return_value=0)
        attempt = partial(
            publish_one,
            request,
            draft,
            run,
            pin,
            self.home,
            self.f.root,
            "mac",
            self.f.keys,
            None,
            writer=None,
            upload=upload,
        )
        self.assertEqual(attempt(checkpoint=lambda *_: True)[1], "unconfirmed")
        name = min(result["assets"])
        upload.assert_called_once_with(
            repo,
            9,
            name=name,
            path=self.home / result["paths"][name],
            clobber=False,
            **result["assets"][name],
        )

        def corrupt(*args):
            statement.write_bytes(b"changed")
            return True

        with self.assertRaises(ValueError):
            attempt(checkpoint=corrupt)
        self.assertEqual(upload.call_count, 1)
        with self.assertRaises(ValueError):
            check(state)

    def test_publication_stage(self):
        import gzip

        from deploy import home_publication as pub

        self.deliver()
        self.sign.update(self.check(), state="success")
        run = self.run_data
        run.update(approved=True, branch="main", request_id="release")
        stage = partial(
            pub.stage_publication, self.home, self.f.root, run, "mac", self.f.keys
        )
        raw = (
            self.home
            / "home-cache"
            / run["id"]
            / run["steps"]["build"]["id"]
            / ev.IMAGE
        )
        original = raw.read_bytes()
        final = self.home / "home-publication" / self.sign["binding"]["output_id"]
        with patch.object(pub, "LIMIT", 20), self.assertRaises(ValueError):
            stage()
        self.assertEqual(list(final.parent.iterdir()), [])
        with (
            patch.object(pub.os, "fsync", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            stage()
        self.assertEqual(list(final.parent.iterdir()), [])
        final.mkdir()
        with self.assertRaises(OSError):
            stage()
        final.rmdir()
        with patch.object(pub, "CHUNK", 3):
            result = stage()
        self.assertEqual(len(result["paths"]), 8)
        image = self.home / result["paths"][result["inputs"]["pending_image"]["name"]]
        data = image.read_bytes()
        self.assertEqual(gzip.decompress(data), original)
        self.assertEqual(data[3:8], bytes(5))
        other = self.home / "test.gz"
        pub._compress(raw, other, result["inputs"]["pending_image"]["raw"])
        self.assertEqual(data, other.read_bytes())
        self.assertEqual(set(final.iterdir()), {image, final / "manifest.json"})
        with patch.object(pub, "_compress", side_effect=AssertionError):
            self.assertEqual(stage(), result)
            for path, bad in [
                (image, data[:-1]),
                (image, gzip.compress(b"wrong")),
                (raw, b""),
                (final / "manifest.json", b"{}"),
                (self.folder / "RELEASE.json", b"{}"),
            ]:
                saved = path.read_bytes()
                path.write_bytes(bad)
                with self.assertRaises(ValueError):
                    stage()
                self.assertEqual(path.read_bytes(), bad)
                path.write_bytes(saved)
