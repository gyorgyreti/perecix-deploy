import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import worker
from deploy.base import run
from deploy.engine import route, time
from deploy.home import PI_OUTPUTS, WEB_INPUTS, home_environment
from deploy.profiles import capabilities


class HomeWorker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = home_environment(self.root)

        def git(*args):
            return run("git", *args, cwd=self.root, env=env)

        git("init", "-q")
        (self.root / "VERSION").write_bytes(b"0.122.0\r\n")
        git("add", "VERSION")
        git(
            "-c",
            "user.name=Perecix",
            "-c",
            "user.email=info@perecix.hu",
            "commit",
            "-qm",
            "Fixture",
        )
        self.task = dict(
            repo="perecix-home",
            sha=git("rev-parse", "HEAD"),
            id="a" * 32,
            run_id="b" * 32,
            version="0.122.0",
            step="windows",
        )

        self.actual_invoke = worker.invoke
        self.wrong_head = False
        self.inputs = ()

        def local(*args, **kwargs):
            if self.wrong_head and "rev-parse" in args:
                return "0" * 40
            if "fetch" in args:
                self.assertEqual(
                    args[-2], "https://github.com/gyorgyreti/perecix-home.git"
                )
                args = (*args[:-2], str(self.root), args[-1])
            result = run(*args, **kwargs)
            if "checkout" in args:
                for name in self.inputs:
                    target = kwargs["cwd"] / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(b"fixture")
            return result

        self.enterContext(patch.object(worker, "HOME", self.root))
        self.enterContext(patch.object(worker, "run", local))
        self.enterContext(
            patch("deploy.home.home_tools", return_value=(["python"], "npm"))
        )
        self.invoke = self.enterContext(
            patch.object(worker, "invoke", return_value=None)
        )

    def job(self, host="windows", **kwargs):
        return worker.execute(self.task | kwargs, host, threading.Event(), Mock())

    def test_jobs(self):
        for host in ("windows", "mac"):
            self.inputs = WEB_INPUTS if host == "mac" else ()
            self.invoke.reset_mock()
            with patch.dict(
                os.environ,
                {"GH_TOKEN": "fake", "PYTHONPATH": "fake", "HOME_API_KEY": "fake"},
            ):
                self.assertEqual(
                    self.job(host, step=host, id=host[0].encode().hex() * 16)["state"],
                    "success",
                )
            command, path, env, *_ = self.invoke.call_args.args
            self.assertEqual(path.parent, self.root / "work")
            self.assertFalse(Path(env["HOME"]).exists())
            self.assertFalse({"GH_TOKEN", "PYTHONPATH", "HOME_API_KEY"} & env.keys())
            self.assertIn(
                "tests.test_updates" if host == "windows" else "tests/e2e_smoke.py",
                command,
            )
            if host == "mac":
                self.assertIn(
                    ["npm", "run", "build"],
                    [c.args[0] for c in self.invoke.call_args_list],
                )

    def test_rejections(self):
        for args in (
            dict(id="../bad"),
            dict(step="mac"),
            dict(step="arm64"),
            dict(command="bad"),
            dict(cache_id="bad"),
            dict(sha="main"),
            dict(version="0.0.0"),
        ):
            with self.assertRaises(ValueError):
                self.job(**args)
        self.invoke.assert_not_called()

    def test_wrong_head(self):
        self.wrong_head = True
        with self.assertRaisesRegex(ValueError, "Source mismatch"):
            self.job()
        self.invoke.assert_not_called()

    def test_disposable_process(self):
        def simulate(command, path, env, stop, report):
            if "unittest" in command:
                return self.actual_invoke(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        "import os, pathlib; assert 'GH_TOKEN' not in os.environ; "
                        "assert pathlib.Path('VERSION').read_text().strip() == '0.122.0'; "
                        "assert str(pathlib.Path.home()) == os.environ['HOME']; pathlib.Path.home().joinpath('fixture').write_text('fake')",
                    ],
                    path,
                    env,
                    stop,
                    report,
                )

        self.invoke.side_effect = simulate
        with patch.dict(os.environ, {"GH_TOKEN": "fake"}):
            self.assertEqual(self.job()["state"], "success")
        self.assertFalse(Path(self.invoke.call_args.args[2]["HOME"]).exists())

    def test_failure(self):
        self.invoke.return_value = dict(state="failed", code=9)
        self.assertEqual(self.job(), self.invoke.return_value)
        self.invoke.assert_called_once()

    def test_capability(self):
        with (
            patch("deploy.profiles.build_root", return_value=self.root),
            patch(
                "deploy.home.shutil.which",
                side_effect=lambda name: name if name in ("git", "py") else None,
            ),
            patch("deploy.home.subprocess.check_output", return_value="Python 3.11.9"),
        ):
            caps = capabilities("windows")
            self.assertEqual(caps, ["home"])
            self.assertEqual(capabilities("mac"), [])
            workers = {"windows": dict(seen=time.time(), capabilities=caps)}
            self.assertEqual(route("perecix-home", "windows", workers, None), "windows")
            self.assertIsNone(route("perecix-home", "mac", workers, None))

    def test_arm_route(self):
        with (
            patch("deploy.profiles.home_tools", return_value=(["python"], "npm")),
            patch("deploy.profiles.build_root", return_value=self.root),
            patch("deploy.home.shutil.which", return_value="docker"),
            patch("deploy.home.subprocess.check_output") as probe,
        ):
            for reply, expected in (
                ("linux/amd64 local", None),
                ("windows/arm64 local", None),
                ("linux/arm64 remote", None),
                (subprocess.TimeoutExpired("docker", 5), None),
                ("linux/aarch64 local", "mac"),
            ):
                probe.side_effect = [reply]
                caps = capabilities("mac")
                workers = {"mac": {"seen": time.time(), "capabilities": caps}}
                self.assertEqual(
                    route("perecix-home", "arm64", workers, None), expected
                )
                self.assertEqual(probe.call_args.args[0][:2], ["docker", "info"])

    @patch("deploy.home.arm_docker", return_value="docker")
    def test_pi(self, docker):
        def simulate(command, path, env, stop, report):
            if command[-1] == "payload":
                for name in PI_OUTPUTS:
                    target = path / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(b"fixture")

        self.invoke.side_effect = simulate
        tags = set()
        self.inputs = WEB_INPUTS
        web = self.job("mac", step="mac")["evidence"]
        self.inputs = ()
        self.task.update(web=web, web_id=self.task["id"])
        for i in range(2):
            self.invoke.reset_mock()
            result = self.job("mac", step="arm64", id=str(i) * 32)
            self.assertEqual(
                result["evidence"]["PERECIX_BOOT_TAG"],
                self.invoke.call_args.args[2]["PERECIX_BOOT_TAG"],
            )
            self.assertEqual(result["state"], "success")
            build, probe, payload = [c.args[0] for c in self.invoke.call_args_list]
            tag = self.invoke.call_args.args[2]["PERECIX_BOOT_TAG"]
            self.assertRegex(tag, "^:deploy-[a-f0-9]{32}$")
            tags.add(tag)
            self.assertEqual(
                build,
                ["docker", "build", "-t", "perecix-boot/workshop" + tag, "boot/docker"],
            )
            self.assertIn(build[3], probe)
            self.assertIn("aarch64", probe[-1])
            self.assertEqual(payload, ["python", "-m", "tools.boot_env", "payload"])
        self.assertEqual(len(tags), 2)
        docker.return_value = None
        self.invoke.reset_mock()
        self.assertEqual(self.job("mac", step="arm64", id="e" * 32)["state"], "infra")
        self.invoke.assert_not_called()

    @patch("deploy.home.arm_docker", return_value="docker")
    def test_controller_handoff(self, docker):
        from deploy.engine import Engine, new_run
        from deploy.home import BUILD_FILES
        from deploy.home_evidence import restore, valid_result

        asset = "central/dist/assets/main.js"

        def simulate(command, path, env, stop, report):
            if command[-1] == "build":
                names = (*WEB_INPUTS, asset)
            elif command[-1] == "payload":
                self.assertEqual((path / asset).read_bytes(), b"bundle")
                names = PI_OUTPUTS
            elif command[-1] == "tools.controller_packages":
                names = [
                    name for name in BUILD_FILES if name.startswith("data/controller/")
                ]
            elif command[-1] == "--reuse-payload":
                self.assertEqual(env["PERECIX_BOOT_TAG"], evidence["PERECIX_BOOT_TAG"])
                names = ["data/boot/perecix-home.img"]
            else:
                return
            for name in names:
                target = path / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"bundle")

        self.invoke.side_effect = simulate
        db = self.root / "controller.db"
        run_data = new_run(self.task, {"local_only": True})
        engine = Engine(db)
        engine.data["runs"][run_data["id"]] = run_data
        msg = {"os": "fixture", "capabilities": ["home", "home-arm64"]}
        for host, step in (("windows", "windows"), ("mac", "mac"), ("mac", "arm64")):
            task = engine.heartbeat(host, msg)["task"]
            self.assertEqual(task["step"], step)
            result = self.job(host, **task)
            self.assertTrue(valid_result(task, result))
            for change in (
                {"sha": "0" * 40},
                {"version": "1.0.0"},
                {"run_id": "1" * 32},
                {"id": "2" * 32},
            ):
                self.assertFalse(valid_result(task | change, result))
            evidence = result["evidence"]
            self.assertFalse(
                valid_result(
                    task,
                    dict(result, evidence=dict(evidence, manifest_sha256="0" * 64)),
                )
            )
            engine.heartbeat(host, dict(msg, result=dict(result, id=task["id"])))
            engine.db.close()
            engine = Engine(db)
            saved = engine.data["runs"][run_data["id"]]["steps"][step]
            self.assertEqual(saved["state"], "success")
            self.assertEqual(saved["evidence"], evidence)
        with patch("deploy.engine.threading.Thread") as remote:
            engine.tick()
            build = engine.heartbeat("mac", msg)["task"]
            engine.tick()
            remote.assert_not_called()
        self.assertEqual(build["step"], "build")
        self.assertEqual(set(evidence["files"]), set(PI_OUTPUTS))
        from deploy.home_evidence import seal

        body = dict(evidence)
        del body["manifest_sha256"]
        for change in (
            {"PERECIX_BOOT_TAG": ":latest"},
            {"web_id": "f" * 32},
            {"files": {PI_OUTPUTS[0]: body["files"][PI_OUTPUTS[0]]}},
            {
                "files": {
                    **body["files"],
                    "runtime.tar.gz": body["files"][PI_OUTPUTS[0]],
                }
            },
        ):
            self.assertFalse(
                valid_result(task, dict(result, evidence=seal(body | change)))
            )
        self.assertEqual(
            evidence["web_manifest_sha256"], task["web"]["manifest_sha256"]
        )
        target = self.root / "later"
        target.mkdir()
        restore(self.root, task, evidence, target)
        self.assertEqual((target / PI_OUTPUTS[0]).read_bytes(), b"bundle")
        self.assertEqual(
            sum(call.args[0][-1] == "build" for call in self.invoke.call_args_list), 1
        )

        self.invoke.reset_mock()
        wrong_tag = seal(body | {"PERECIX_BOOT_TAG": ":deploy-" + "a" * 32})
        with self.assertRaises(ValueError):
            self.job("mac", **dict(build, id="d" * 32, payload=wrong_tag))
        self.invoke.assert_not_called()
        result = self.job("mac", **build)
        commands = [c.args[0] for c in self.invoke.call_args_list]
        self.assertEqual(
            [cmd[1:] for cmd in commands[2:]],
            [
                ["devtool/python/build_runtime.py", "--platform", target]
                for target in ("macos-arm64", "macos-x64", "windows-x64")
            ]
            + [
                ["-m", "tools.controller_packages"],
                ["-m", "tools.boot_env", "image", "--reuse-payload"],
            ],
        )
        proof = result["evidence"]
        self.assertTrue(valid_result(build, result))
        self.assertEqual(set(proof["files"]), set(BUILD_FILES))
        self.assertEqual(proof["payload_manifest_sha256"], evidence["manifest_sha256"])
        self.assertEqual(len(proof["packages"]), 6)
        unsigned = dict(proof)
        del unsigned["manifest_sha256"]
        for change in (
            {"packages": {}},
            {"payload_id": "a" * 32},
            {"kind": "signed"},
            {
                "files": {
                    **proof["files"],
                    PI_OUTPUTS[0]: {"size": 1, "sha256": "0" * 64},
                }
            },
            {"files": {**proof["files"], "linux-x64": proof["files"][PI_OUTPUTS[0]]}},
        ):
            self.assertFalse(
                valid_result(build, dict(result, evidence=seal(unsigned | change)))
            )
        engine.heartbeat("mac", dict(msg, result=dict(result, id=build["id"])))
        engine.db.close()
        engine = Engine(db)
        self.assertEqual(
            engine.data["runs"][run_data["id"]]["steps"]["build"]["evidence"], proof
        )
        engine.db.close()
        destination = self.root / "unsigned"
        destination.mkdir()
        restore(self.root, build, proof, destination)
        self.assertTrue(
            all((destination / name).read_bytes() == b"bundle" for name in BUILD_FILES)
        )

    def test_cache_integrity(self):
        from deploy.home_evidence import restore, seal

        asset = "central/dist/assets/main.js"
        self.inputs = (*WEB_INPUTS, asset)
        task = dict(self.task, step="mac")
        evidence = self.job("mac", **task)["evidence"]
        cache = self.root / "home-cache" / task["run_id"] / task["id"]
        target = self.root / "target"
        target.mkdir()
        for bad in (
            "central/dist/../x",
            "central/dist//x",
            "central/dist/a\\b",
            "/tmp/file",
            "D:/file",
        ):
            body = dict(evidence)
            del body["manifest_sha256"]
            body["files"] = {**body["files"], bad: body["files"][asset]}
            with self.assertRaises(ValueError):
                restore(self.root, task, seal(body), target)
        extra = cache / "extra"
        extra.write_bytes(b"x")
        with self.assertRaises(ValueError):
            restore(self.root, task, evidence, target)
        extra.unlink()
        (cache / asset).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            restore(self.root, task, evidence, target)
        (cache / asset).unlink()
        with self.assertRaises(ValueError):
            restore(self.root, task, evidence, target)
        self.assertEqual(list(target.iterdir()), [])
        # Simulate a symlink without requiring Windows developer mode.
        import stat

        original = Path.lstat

        def symlink_info(path):
            if path == cache / "central":
                return Mock(st_mode=stat.S_IFLNK, st_file_attributes=0)
            return original(path)

        (cache / asset).write_bytes(b"fixture")
        with patch.object(Path, "lstat", symlink_info), self.assertRaises(ValueError):
            restore(self.root, task, evidence, target)

    def test_incomplete_web(self):
        for i, inputs in enumerate((WEB_INPUTS[:1], WEB_INPUTS[1:])):
            self.inputs = inputs
            with self.assertRaises((ValueError, FileNotFoundError)):
                self.job("mac", step="mac", id=str(i) * 32)

    def test_controller_rejects_unproven_tests(self):
        from deploy.engine import Engine, new_run

        engine = Engine(":memory:")
        self.addCleanup(engine.db.close)
        data = new_run(self.task, {})
        engine.data["runs"][data["id"]] = data
        msg = {"os": "fixture", "capabilities": ["home"]}
        task = engine.heartbeat("windows", msg)["task"]
        result = {
            "id": task["id"],
            "state": "success",
            "code": 0,
            "tested": task["sha"],
        }
        engine.heartbeat("windows", dict(msg, result=result))
        self.assertEqual(data["steps"]["windows"]["state"], "failed")
