import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import home_linux, worker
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
        for name in home_linux.REQUIREMENTS:
            (self.root / name).write_bytes(name.encode())
        self.hashes = " " + " ".join(
            hashlib.sha256(n.encode()).hexdigest() for n in home_linux.REQUIREMENTS
        )
        git("add", "VERSION", *home_linux.REQUIREMENTS)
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

        self.enterContext(
            patch("deploy.profiles.chrome_path", return_value=self.root / "VERSION")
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
                "tests.test_updates" if host == "windows" else "build",
                command,
            )
            if host == "mac":
                self.assertIn(
                    ["npm", "run", "build"],
                    [c.args[0] for c in self.invoke.call_args_list],
                )

    def docker_fixture(self):
        image = "sha256:" + "1" * 64
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "PERECIX_HOME_PYTHON311_IMAGE": image,
                    "PERECIX_HOME_PYTHON313_IMAGE": image,
                    "DOCKER_HOST": "tcp://invalid",
                    "GH_TOKEN": "fixture",
                },
            )
        )
        self.enterContext(
            patch("deploy.home_linux.shutil.which", side_effect=lambda name: name)
        )
        return self.enterContext(patch("deploy.home_linux.inspect_output"))

    def test_linux_ci(self):
        from deploy.home_evidence import seal, valid_result

        probe = self.docker_fixture()
        for host, key, version in (
            ("windows", "python311", "3.11"),
            ("mac", "python313", "3.13"),
        ):
            marker = "HOME-CI 6.1.1 " + version + ".9" + self.hashes
            probe.side_effect = ["linux/x86_64", marker] * 3
            caps = capabilities(host)
            self.assertIn(key, caps)
            self.assertEqual(len({"python311", "python313"}.intersection(caps)), 1)
            self.invoke.assert_not_called()
            self.assertIn("--pull=never", probe.call_args.args[0])
            self.assertNotIn("pip install", probe.call_args.args[0][-1])

            def run_job(command, root, env, stop, report):
                self.assertEqual(command[:3], ["docker", "run", "--rm"])
                for flag in (
                    "--network=none",
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--user=10001:10001",
                    "--pull=never",
                    "--env=PYTHONIOENCODING=utf-8",
                ):
                    self.assertIn(flag, command)
                self.assertEqual(command.count("--mount"), 1)
                self.assertIn(
                    f"type=bind,src={root.resolve() / task['id'] / '.git'},dst=/input,readonly",
                    command,
                )
                self.assertNotIn("docker.sock", " ".join(command[:-3]))
                self.assertIn("test ! -e /var/run/docker.sock", command[-3])
                self.assertNotIn("--privileged", command)
                self.assertNotIn("GH_TOKEN", env)
                self.assertNotEqual(env.get("DOCKER_HOST"), "tcp://invalid")
                self.assertEqual(command[-1], task["sha"])
                self.assertEqual(command[-5:-3], ["/bin/sh", "-ec"])
                script = command[-3]
                # Exercise the container's Git extraction against the real fixture.
                checkout = root / "src"
                checkout.mkdir()
                source = root / task["id"] / ".git"
                for line in script.splitlines():
                    if line.startswith("git "):
                        args = [
                            part.replace("/input", str(source)).replace(
                                '"$1"', task["sha"]
                            )
                            for part in line.split()
                        ]
                        run(
                            *args,
                            cwd=checkout,
                            env=dict(env, GIT_INDEX_FILE=str(root / "ci-index")),
                        )
                self.assertEqual((checkout / "VERSION").read_bytes(), b"0.122.0\r\n")
                self.assertIn("--no-index", script)
                self.assertIn("-r requirements-dev.txt", script)
                self.assertTrue(
                    script.endswith(
                        "python -m ruff check .\npython tests/full.py\necho HOME-PASSED"
                    )
                )
                report(marker)
                report("HOME-CHECKS")
                report("HOME-PASSED")

            self.invoke.side_effect = run_job
            task = dict(self.task, step=key)
            result = self.job(host, **task)
            self.assertTrue(valid_result(task, result, host), result)
            self.assertFalse(
                valid_result(task, result, "windows" if host == "mac" else "mac")
            )
            self.assertFalse(valid_result(task | dict(run_id="1" * 32), result))
            self.assertFalse(valid_result(task | dict(sha="1" * 40), result))
            proof = result["evidence"].copy()
            proof.pop("manifest_sha256")
            self.assertEqual(proof["runtime"]["python"], version + ".9")
            proof["runtime"]["python"] = "3.10.0"
            self.assertFalse(valid_result(task, dict(result, evidence=seal(proof))))
            self.assertFalse(self.invoke.call_args.args[1].exists())
            self.invoke.reset_mock()

    def test_linux_unavailable(self):
        probe = self.docker_fixture()
        for value, reason in (
            (OSError(), "daemon"),
            ("linux/arm64", "x86-64"),
            ("windows/amd64", "x86-64"),
        ):
            probe.side_effect = [value] * 3
            self.assertNotIn("python311", capabilities("windows"))
            result = self.job(step="python311")
            self.assertEqual(result["state"], "infra")
            self.assertIn(reason, result["log"])
        self.invoke.assert_not_called()

    def test_linux_inputs(self):
        probe = self.docker_fixture()
        marker = "HOME-CI 6.1.1 3.11.9"
        with patch.dict(os.environ, {"PERECIX_HOME_PYTHON311_IMAGE": "python:latest"}):
            self.assertTrue(self.job(step="python311")["not_started"])
            probe.assert_not_called()
        with patch("deploy.home_linux.shutil.disk_usage", return_value=Mock(free=0)):
            self.assertTrue(self.job(step="python311")["not_started"])
            probe.assert_not_called()
        for suffix in ("", self.hashes[:-64] + "0" * 64):
            probe.side_effect = ["linux/amd64", marker + suffix]
            result = self.job(step="python311")
            self.assertTrue(result["not_started"])
            self.assertIn("mismatch" if suffix else "probe", result["log"])
        self.invoke.assert_not_called()

    def test_linux_stop(self):
        probe = self.docker_fixture()
        marker = "HOME-CI 6.1.1 3.11.9" + self.hashes
        probe.side_effect = ["linux/amd64", marker] * 3
        self.assertEqual(self.job(step="python311")["state"], "infra")

        def fail(command, root, env, stop, report):
            report(marker)
            report("HOME-CHECKS")
            return dict(state="failed", code=1)

        self.invoke.side_effect = fail
        self.assertEqual(self.job(step="python311"), dict(state="failed", code=1))
        self.wrong_head = True
        with self.assertRaisesRegex(ValueError, "Source mismatch"):
            self.job(step="python311")
        self.assertEqual(self.invoke.call_count, 2)

    def test_ci(self):
        from deploy.home_evidence import valid_result

        task = dict(self.task, step="api")
        result = self.job("mac", **task)
        self.assertTrue(valid_result(task, result))
        commands = [c.args[0] for c in self.invoke.call_args_list]
        self.assertEqual(commands[-2], ["npm", "run", "build"])
        self.assertEqual(
            commands[-1][1:],
            ["tests/e2e_smoke.py", "--quick", "--headless", "--models", "API"],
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

    def test_discard(self):
        other = self.root / "work" / ("f" * 32)
        other.mkdir(parents=True)
        for reply in (None, {"state": "failed", "code": 9}):
            self.invoke.return_value = reply
            self.job()
            self.invoke.assert_called()
            self.assertEqual(list((self.root / "work").iterdir()), [other])

        tag = ":deploy-" + "a" * 32
        passed = {"state": "success"}
        with (
            patch.object(worker.shutil, "which", return_value="docker"),
            patch.object(worker.subprocess, "run") as docker,
        ):
            for step, used, result in (
                ("build", tag, {"state": "failed"}),
                ("build", tag, None),
                ("arm64", tag, passed),
                ("build", ":latest", passed),
            ):
                task = {"id": "e" * 32, "step": step}
                worker.discard_home(task, {"PERECIX_BOOT_TAG": used}, result)
            docker.assert_not_called()
            task = {"id": "e" * 32, "step": "build"}
            docker.side_effect = subprocess.TimeoutExpired("docker", 60)
            worker.discard_home(task, {"PERECIX_BOOT_TAG": tag}, passed)
            self.assertEqual(
                docker.call_args.args[0],
                ["docker", "volume", "rm", "perecix-boot-work-deploy-" + "a" * 32],
            )
        self.assertTrue(other.is_dir())

    def test_failed_lines_end_the_log(self):
        code = (
            "print('[1s] FAILED the lamp'); print('failed quietly')\n"
            "for i in range(500): print('OK step', i)\nraise SystemExit(%d)"
        )
        for exit_code in (1, 0):
            rows = []
            result = self.actual_invoke(
                [sys.executable, "-I", "-c", code % exit_code],
                self.root,
                dict(os.environ),
                threading.Event(),
                rows.append,
            )
            if exit_code:
                self.assertEqual(result, {"state": "failed", "code": 1})
                self.assertEqual(rows[-1], "Failed lines:\n[1s] FAILED the lamp")
            else:
                self.assertIsNone(result)
                self.assertEqual(rows[-1], "OK step 499")

    def test_failure(self):
        self.invoke.return_value = {"state": "failed", "code": 9}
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
            self.assertNotIn("home-arm64", capabilities("mac"))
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

    image_id = "sha256:" + "b" * 64

    def inspect_image(self, args, *, env, timeout, stderr):
        tag = "perecix-boot/workshop" + env["PERECIX_BOOT_TAG"]
        self.assertEqual(args, ["docker", "image", "inspect", tag])
        return json.dumps(
            [dict(Id=self.image_id, Os="linux", Architecture="arm64", RepoTags=[tag])]
        ).encode()

    def write_iid(self, command):
        if command[:2] == ["docker", "build"]:
            Path(command[5]).write_text(self.image_id)

    def test_workshop_output(self):
        from deploy.home import matches_workshop

        env = {"PERECIX_BOOT_TAG": ":deploy-" + "a" * 32}
        tag = "perecix-boot/workshop" + env["PERECIX_BOOT_TAG"]
        row = dict(Id=self.image_id, Os="linux", Architecture="arm64", RepoTags=[tag])
        with patch("deploy.home.inspect_output") as inspect:
            for change in (
                dict(Id=None),
                dict(Id="sha256:" + "c" * 64),
                dict(Os="windows"),
                dict(Architecture="amd64"),
                dict(RepoTags=[tag + "x"]),
                dict(RepoTags=tag),
            ):
                inspect.return_value = json.dumps([row | change]).encode()
                self.assertFalse(matches_workshop("docker", env, self.image_id))
            for raw in (
                b"secret",
                b"[]",
                b"[{}]",
                b"\xff",
                json.dumps([row, row]).encode(),
                json.dumps([row]).replace('{"Id"', '{"Id":"bad","Id"').encode(),
            ):
                inspect.return_value = raw
                self.assertFalse(matches_workshop("docker", env, self.image_id))
            inspect.side_effect = subprocess.TimeoutExpired("docker", 10)
            self.assertFalse(matches_workshop("docker", env, self.image_id))

    @patch("deploy.home.arm_docker", return_value="docker")
    def test_pi(self, docker):
        inspect = self.enterContext(
            patch("deploy.home.inspect_output", side_effect=self.inspect_image)
        )

        def simulate(command, path, env, stop, report):
            self.write_iid(command)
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
                [
                    "docker",
                    "build",
                    "-t",
                    "perecix-boot/workshop" + tag,
                    "--iidfile",
                    str(Path(self.invoke.call_args.args[2]["HOME"]) / "workshop.iid"),
                    "boot/docker",
                ],
            )
            self.assertIn(self.image_id, probe)
            self.assertIn("--pull=never", probe)
            self.assertIn("aarch64", probe[-1])
            self.assertEqual(payload, ["python", "-m", "tools.boot_env", "payload"])
        self.assertEqual(len(tags), 2)
        with patch.object(self, "write_iid"):
            self.invoke.reset_mock()
            self.assertEqual(
                self.job("mac", step="arm64", id="d" * 32)["state"], "failed"
            )
            self.invoke.assert_called_once()
        inspect.side_effect = None
        inspect.return_value = b"secret"
        self.invoke.reset_mock()
        failed = self.job("mac", step="arm64", id="c" * 32)
        self.assertEqual(failed["state"], "failed")
        self.assertNotIn("secret", str(failed))
        self.invoke.assert_called_once()
        docker.return_value = None
        self.invoke.reset_mock()
        self.assertEqual(self.job("mac", step="arm64", id="e" * 32)["state"], "infra")
        self.invoke.assert_not_called()

    @patch("deploy.home.arm_docker", return_value="docker")
    def test_controller_handoff(self, docker):
        self.enterContext(
            patch("deploy.home.inspect_output", side_effect=self.inspect_image)
        )
        import json
        from copy import deepcopy

        from deploy import cli
        from deploy.engine import advance, new_run
        from deploy.home import BUILD_FILES
        from deploy.home_evidence import restore, valid_result
        from deploy.home_vm import RUNNER, validate_request
        from deploy.windows_smoke import RUNTIME
        from home_fixture import FixtureEngine as Engine

        # A tiny pinned contract exercises the real isolated interpreter.
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "__init__.py").touch()
        (tools / "release_artifacts.py").write_text(r"""
import sys
assert sys.flags.isolated
PAYLOAD = "data/boot/payload.tar.gz"
class sig:
    KEYS_FILE = "fixture.json"
    @staticmethod
    def load_keys(path):
        return path.read_bytes()
class package:
    MAX_HEAD = 262144
    MACHINE = "linux-arm64"
    MAGIC = b"perecix-home update 1\n"
    @staticmethod
    def file_name(version):
        return f"perecix-home-{version}-linux-arm64.update"
def statements(*args, **kwargs):
    return "controller", "machine"
def verify_outputs(folder, *args, **kwargs):
    assert (folder / "RELEASE.json").read_bytes() == b"x"*100
""")
        (self.root / "controller").mkdir()
        (self.root / "controller/fixture.json").write_bytes(b"fixture")
        env = home_environment(self.root)
        from deploy.base import run as git_run

        git_run("git", "add", "tools", "controller", cwd=self.root, env=env)
        git_run(
            "git",
            "-c",
            "user.name=Perecix",
            "-c",
            "user.email=info@perecix.hu",
            "commit",
            "-qm",
            "Fixture contract",
            cwd=self.root,
            env=env,
        )
        self.task["sha"] = git_run("git", "rev-parse", "HEAD", cwd=self.root, env=env)
        store = self.root / "home-signing"
        store.mkdir()
        (store / "approved-public.json").write_bytes(b"fixture")
        content = b"bundle" * 14000
        asset = "edge/frontend/dist/assets/main.js"

        def simulate(command, path, env, stop, report):
            self.write_iid(command)
            if command[-1] == "build":
                names = (*WEB_INPUTS, asset)
            elif command[-1] == "payload":
                self.assertEqual((path / asset).read_bytes(), b"bundle")
                names = PI_OUTPUTS
            elif command[-1] == "tools.controller_packages":
                for item in (
                    "requirements-controller.txt",
                    "dist/windows-x64/python.tar.gz",
                    "dist/windows-x64/wheels/winrt_windows_devices_bluetooth-4!10.0.28000.3231-py3-none-any.whl",
                ):
                    file = path / item
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_bytes(b"fixture")
                names = [
                    name for name in BUILD_FILES if name.startswith("data/controller/")
                ]
            elif command[-1] == "--reuse-payload":
                self.assertEqual(env["PERECIX_BOOT_TAG"], evidence["PERECIX_BOOT_TAG"])
                names = ["data/boot/perecix-home.img"]
            else:
                if command[-1] == "--isolated":
                    self.assertEqual((path / asset).read_bytes(), b"bundle")
                return
            for name in names:
                target = path / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content if name == RUNTIME else b"bundle")

        self.invoke.side_effect = simulate
        db = self.root / "controller.db"
        run_data = new_run(self.task, {"local_only": True})
        engine = Engine(db)
        engine.data["runs"][run_data["id"]] = run_data
        msg = {"os": "fixture", "capabilities": ["home", "home-arm64", "home-chrome"]}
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
            {"workshop": {}},
            {"workshop": dict(body["workshop"], id="sha256:" + "a" * 63)},
            {"workshop": dict(body["workshop"], architecture="amd64")},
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
        with patch("deploy.home.inspect_output", return_value=b"[]"):
            self.assertEqual(
                self.job("mac", **dict(build, id="c" * 32))["state"], "failed"
            )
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
        self.assertFalse(proof["image_requires_packaging"])
        self.assertFalse(
            any("--quick" in c.args[0] for c in self.invoke.call_args_list)
        )
        self.assertEqual(proof["payload_manifest_sha256"], evidence["manifest_sha256"])
        self.assertEqual(len(proof["packages"]), 6)
        unsigned = dict(proof)
        del unsigned["manifest_sha256"]
        for change in (
            {"workshop": dict(proof["workshop"], id="sha256:" + "c" * 64)},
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
        self.invoke.reset_mock()
        native = engine.heartbeat("windows", msg)["task"]
        self.assertEqual(native["step"], "native")
        with self.assertRaises(FileNotFoundError):
            self.job(**dict(native, id="a" * 32))
        incoming = self.root / "home-inputs" / native["run_id"] / build["id"] / RUNTIME
        incoming.parent.mkdir(parents=True)
        incoming.write_bytes(b"broken")
        with self.assertRaises(ValueError):
            self.job(**dict(native, id="e" * 32))
        self.invoke.assert_not_called()
        incoming.unlink()
        for parent in incoming.parents[:4]:
            parent.rmdir()
        self.exercise_transfer(engine, native, incoming, content)
        smoke = self.job(**native)
        self.assertTrue(valid_result(native, smoke))
        self.invoke.assert_called_once()
        cmd, _, env, *_ = self.invoke.call_args.args
        self.assertEqual(Path(cmd[-3]).name, "windows_smoke.py")
        self.assertEqual(cmd[-1], proof["windows_inventory"])
        self.assertEqual(env["PIP_NO_INDEX"], "1")
        for state in ("skipped", "fallback"):
            rejected = dict(smoke, state=state, id=native["id"])
            self.assertFalse(valid_result(native, rejected))
            isolated = Engine(":memory:")
            self.addCleanup(isolated.db.close)
            failed = deepcopy(engine.data["runs"][native["run_id"]])
            isolated.data["runs"][failed["id"]] = failed
            isolated.heartbeat("windows", dict(msg, result=rejected))
            self.assertEqual(failed["state"], "failed")
            self.assertEqual(failed["steps"]["native"]["state"], "failed")
        for key in ("run_id", "build_id", "batch", "id", "sha", "version", "repo"):
            self.assertFalse(valid_result(native | {key: "0" * 32}, smoke))
        engine.heartbeat("windows", dict(msg, result=dict(smoke, id=native["id"])))
        self.invoke.reset_mock()
        gui = engine.heartbeat("mac", msg)["task"]
        self.assertEqual(gui["step"], "integration")
        result = self.job("mac", **gui)
        self.assertTrue(valid_result(gui, result))
        self.assertFalse(valid_result(dict(gui, build_id="0" * 32), result))
        commands = [c.args[0] for c in self.invoke.call_args_list]
        self.assertEqual(
            [cmd[1:] for cmd in commands[-3:]],
            [
                ["ci"],
                ["tests/e2e_smoke.py", "--headless"],
                ["tests/e2e_devtool.py", "--headless", "--isolated"],
            ],
        )
        engine.heartbeat("mac", dict(msg, result=dict(result, id=gui["id"])))
        self.assertNotIn("task", engine.heartbeat("mac", msg))

        missing = deepcopy(engine.data["runs"][run_data["id"]])
        missing.update(start=0, reconnected=0, local_only=False)
        advance(missing, engine.workers)
        self.assertEqual(
            missing["steps"]["update"]["reason"], "isolated_kernel_required"
        )
        self.assertEqual(missing["state"], "failed")
        msg["capabilities"].append("home-disposable-arm64")
        update = engine.heartbeat("mac", msg)["task"]
        self.assertEqual(update["step"], "update")
        with patch("deploy.worker.trial_runner", return_value=None):
            self.assertEqual(self.job("mac", **update)["state"], "infra")
        self.invoke.reset_mock()
        with (
            patch("deploy.worker.trial_runner", return_value=RUNNER),
            patch("deploy.tart_mac.installed", return_value=True),
            patch(
                "deploy.tart_mac.run_update",
                return_value={"status": "passed", "retry": False},
            ) as provider,
            # The checkout is used again below.
            patch.object(worker, "discard_home"),
        ):
            with patch.object(self, "image_id", "sha256:" + "f" * 64):
                stale = self.job("mac", **dict(update, id="f" * 32))
                self.assertEqual(stale["state"], "failed")
                self.invoke.assert_not_called()
            result = self.job("mac", **update)
        self.assertTrue(valid_result(update, result))
        command, checkout, env = (
            provider.call_args.kwargs[k] for k in ("argv", "cwd", "env")
        )
        self.assertEqual(
            command,
            [
                RUNNER,
                "--inputs",
                env["HOME_INPUTS"],
                "--workshop",
                proof["PERECIX_BOOT_TAG"],
                "--",
                "python3",
                "-m",
                "tools.boot_env",
                "update",
                "--trial-id",
                update["id"],
                "--manifest",
                "data/boot/trial.json",
            ],
        )
        self.assertFalse((checkout / "data/boot/perecix-home.img").exists())
        pins = {"home": self.root, "task": update, "checkout_sha": self.task["sha"]}
        validate_request(command, checkout, **pins)
        for index in range(len(command)):
            altered = command.copy()
            altered[index] += "x"
            with self.subTest(index=index), self.assertRaises(ValueError):
                validate_request(altered, checkout, **pins)
        with self.assertRaises(ValueError):
            validate_request(command + ["--shell"], checkout, **pins)
        with self.assertRaises(ValueError):
            validate_request(command, self.root, **pins)
        with self.assertRaises(ValueError):
            validate_request(command, checkout, **dict(pins, checkout_sha="0" * 40))
        manifest = checkout / "data/boot/trial.json"
        original = manifest.read_bytes()
        manifest.write_bytes(b'{"extra":true,' + original[1:])
        with self.assertRaises(ValueError):
            validate_request(command, checkout, **pins)
        manifest.write_bytes(original)
        extra = Path(command[2]) / "unexpected"
        extra.touch()
        with self.assertRaises(ValueError):
            validate_request(command, checkout, **pins)
        extra.unlink()
        alias = self.root / "alias"
        alias.hardlink_to(manifest)
        with self.assertRaises(ValueError):
            validate_request(command, checkout, **pins)
        alias.unlink()
        if os.name != "nt":
            manifest.rename(alias)
            manifest.symlink_to(alias)
            with self.assertRaises(ValueError):
                validate_request(command, checkout, **pins)
            manifest.unlink()
            alias.rename(manifest)
        for name in json.loads(original):
            artifact = Path(command[2]) / name
            data = artifact.read_bytes()
            try:
                for bad in (data + b"x", bytes([data[0] ^ 1]) + data[1:]):
                    artifact.write_bytes(bad)
                    with self.assertRaises(ValueError):
                        validate_request(command, checkout, **pins)
            finally:
                artifact.write_bytes(data)
        self.assertEqual(
            self.invoke.call_args_list[-1].args[0][1:],
            ["-m", "unittest", "tests.test_migration", "tests.test_boot_migration"],
        )
        self.assertFalse(valid_result(dict(update, sha="0" * 40), result))
        engine.heartbeat("mac", dict(msg, result=dict(result, id=update["id"])))
        engine.db.close()
        engine = Engine(db)
        saved = engine.data["runs"][run_data["id"]]["steps"]
        for stage in ("integration", "update", "native"):
            self.assertEqual(
                saved[stage]["evidence"]["build_manifest_sha256"],
                proof["manifest_sha256"],
            )
        from deploy.home_evidence import record

        run = engine.data["runs"][run_data["id"]]
        engine.tick()
        self.assertEqual(run["state"], "running")
        msg["capabilities"].extend(["python311", "python313"])
        for key in ("python311", "python313"):
            check = engine.heartbeat("windows", msg)["task"]
            self.assertEqual(check["step"], key)
            receipt = record(
                None,
                check,
                None,
                None,
                runtime={
                    "host": "windows",
                    "kernel": "6.1",
                    "python": "3." + key[-2:] + ".1",
                    "arch": "x86_64",
                    "image": "sha256:" + "a" * 64,
                },
            )
            engine.heartbeat(
                "windows",
                msg
                | {
                    "result": {
                        "id": check["id"],
                        "state": "success",
                        "code": 0,
                        "evidence": receipt,
                    }
                },
            )
        self.exercise_trial_retry(run, msg)
        for mode in ("trial", "release", "local"):
            candidate = deepcopy(run)
            candidate.update(
                mode=mode,
                local_only=mode == "local",
                dry=mode != "release",
                approved=mode == "release",
                branch="main",
                request_id="release",
            )
            engine.data["runs"][run["id"]] = candidate
            engine.tick()
            self.assertEqual(
                candidate["state"], "running" if mode == "release" else "success"
            )
            self.assertEqual(candidate["steps"]["sign"]["state"], "waiting")
            self.assertEqual(candidate["steps"]["publish"]["state"], "waiting")
            if mode == "release":
                self.assertEqual(candidate["blocker"], "awaiting_verified_statements")
                sign = candidate["steps"]["sign"]
                pins = sign["request"]
                self.assertEqual(pins["manifest_sha256"], proof["manifest_sha256"])
                args = (
                    run["id"],
                    pins["request_id"],
                    *(
                        hashlib.sha256(v).hexdigest()
                        for v in (b"controller", b"machine")
                    ),
                )
                with self.assertRaises(ValueError):
                    engine.bind_home_statements(run["id"], "0" * 64, *args[2:])
                from deploy import home_sign_worker, home_signing

                for change in (
                    {"approved": False},
                    {"dry": True},
                    {"branch": "other"},
                    {"request_id": "trial"},
                ):
                    unauthorized = deepcopy(candidate)
                    unauthorized.update(change)
                    advance(unauthorized, {})
                    self.assertEqual(unauthorized["state"], "failed")
                msg["capabilities"].append("home-sign-v1")
                ws = Mock()
                ws.request.path = "/"
                ws.__iter__ = Mock(
                    return_value=iter([json.dumps(dict(msg, host="mac"))])
                )
                relay = Mock()
                relay.pending.is_set.return_value = False
                with patch.object(cli, "peer_host", return_value="mac"):
                    cli.handle_worker(ws, engine, relay)
                first = json.loads(ws.send.call_args.args[0])["task"]
                self.assertNotIn("binding", first["snapshot"]["steps"]["sign"])
                home_sign_worker.validate(first, "mac")
                with self.assertRaises(ValueError):
                    worker.execute(first, "windows", threading.Event(), Mock())
                bad = deepcopy(first)
                bad["snapshot"]["steps"]["native"]["evidence"]["manifest_sha256"] = (
                    "0" * 64
                )
                with self.assertRaises(ValueError):
                    worker.execute(bad, "mac", threading.Event(), Mock())
                binding = home_signing.binding(pins, *args[2:])
                output = binding["output_id"]

                def execute_sign(job):
                    return dict(
                        worker.execute(deepcopy(job), "mac", threading.Event(), Mock()),
                        id=job["id"],
                    )

                result = execute_sign(first)
                self.assertEqual(result.get("binding"), binding, result)
                self.assertFalse((store / "inputs").exists())
                engine.heartbeat("windows", dict(msg, result=result))
                self.assertNotIn("binding", sign)
                engine.heartbeat("mac", dict(msg, result=result))
                engine.db.close()
                engine = Engine(db)
                engine.tick()
                saved_run = engine.data["runs"][run["id"]]
                self.assertEqual(saved_run["blocker"], "awaiting_owner_signature")
                self.assertEqual(engine.bind_home_statements(*args), output)
                with self.assertRaises(ValueError):
                    engine.bind_home_statements(*args[:3], "c" * 64)
                for name in pins["proofs"]:
                    broken = deepcopy(saved_run)
                    broken["steps"][name].pop("evidence")
                    advance(broken, {})
                    self.assertEqual(broken["state"], "failed", name)
                for field in ("sha", "manifest_sha256"):
                    broken = deepcopy(saved_run)
                    broken["steps"]["sign"]["request"][field] = "0" * len(pins[field])
                    advance(broken, {})
                    self.assertEqual(broken["state"], "failed")
                self.assertEqual(saved_run["steps"]["sign"]["state"], "waiting")
                for field in ("controller_sha256", "machine_sha256", "output_id"):
                    broken = deepcopy(saved_run)
                    broken["steps"]["sign"]["binding"][field] = "0" * 64
                    advance(broken, {})
                    self.assertEqual(broken["state"], "failed")
                broken = deepcopy(saved_run)
                broken["steps"]["native"]["state"] = "waiting"
                advance(broken, {})
                self.assertEqual(broken["state"], "failed")
                poll = engine.heartbeat("mac", msg)["task"]
                self.assertNotEqual(poll["id"], first["id"])
                self.assertEqual(poll["snapshot"]["steps"]["sign"]["binding"], binding)
                engine.db.close()
                engine = Engine(db)
                self.assertEqual(engine.heartbeat("mac", msg)["task"], poll)
                result = execute_sign(poll)
                self.assertEqual(result.get("binding"), binding, result)
                self.assertNotIn("payload", json.dumps(result))
                self.assertTrue((store / "inputs" / (output + ".json")).is_file())
                engine.heartbeat("mac", dict(msg, result=result))
                self.assertEqual(engine.heartbeat("mac", msg), {})
                saved = engine.data["runs"][run["id"]]["steps"]["sign"]
                saved["next_poll"] = 0
                final = engine.heartbeat("mac", msg)["task"]
                with patch.object(worker, "checkout_job", side_effect=AssertionError):
                    self.assertEqual(execute_sign(final)["binding"], binding)
                folder = store / "outputs" / output
                folder.mkdir()
                (folder / "RELEASE.json").write_bytes(b"x" * 100)
                self.assertEqual(execute_sign(final)["state"], "failed")
                for name in (
                    "perecix-home-linux-arm64.json",
                    f"perecix-home-{run['version']}-linux-arm64.update",
                ):
                    (folder / name).write_bytes(b"x" * 100)
                result = execute_sign(final)
                self.assertIn("evidence", result)
                forged = deepcopy(result)
                forged["evidence"]["files"]["RELEASE.json"]["sha256"] = "0" * 64
                with self.assertRaises(ValueError):
                    home_signing.accept(
                        deepcopy(engine.data["runs"][run["id"]]), forged
                    )
                engine.heartbeat("mac", dict(msg, result=result))
                engine.db.close()
                engine = Engine(db)
                engine.tick()
                done = engine.data["runs"][run["id"]]
                self.assertEqual(done["steps"]["sign"]["state"], "success")
                self.assertEqual(done["steps"]["publish"]["state"], "waiting")
                self.assertEqual(done["blocker"], "awaiting_publication")
                broken = deepcopy(done)
                broken["steps"]["sign"]["evidence"]["files"]["RELEASE.json"][
                    "size"
                ] += 1
                advance(broken, {})
                self.assertEqual(broken["state"], "failed")
            else:
                self.assertNotIn("request", candidate["steps"]["sign"])
        engine.db.close()
        destination = self.root / "unsigned"
        destination.mkdir()
        restore(self.root, build, proof, destination)
        self.assertTrue(
            all(
                (destination / name).read_bytes()
                == (content if name == RUNTIME else b"bundle")
                for name in BUILD_FILES
            )
        )

    def exercise_transfer(self, engine, task, incoming, content):
        import json
        import ssl
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import nullcontext

        from websockets.exceptions import ConnectionClosed
        from websockets.sync.client import connect
        from websockets.sync.server import serve

        from deploy import base, cli
        from deploy import runtime_transfer as rt

        pin = rt.ticket(task)
        relay = rt.Relay(engine)
        for change in (
            {"manifest": "0" * 64},
            {"target": "1" * 32},
            {"producer": "../x"},
            {"path": "../image"},
            {"url": "https://example.invalid"},
            {"size": 1},
        ):
            with self.assertRaises(ValueError):
                relay.authorize(pin | change)
        with self.assertRaises(ValueError):
            rt.ticket(task | {"build": task["build"] | {"manifest_sha256": "0" * 64}})
        with patch.dict(engine.data["runs"][pin["run"]], state="cancelled"):
            with self.assertRaises(ValueError):
                relay.authorize(pin)
        stop = threading.Event()
        stop.set()
        with self.assertRaises(ValueError):
            rt.receive(Mock(), self.root, task, stop)
        stop.clear()
        for frames in (
            [content[: rt.CHUNK], OSError()],
            [b"bad"],
            [b"x" * n for n in rt.lengths(len(content))],
        ):
            ws = Mock()
            ws.recv.side_effect = frames
            with self.assertRaises((ValueError, OSError)):
                rt.receive(lambda: nullcontext(ws), self.root, task, stop)
            self.assertFalse(incoming.exists())

        with (
            patch.object(base, "HOME", self.root),
            patch.object(cli, "HOME", self.root),
        ):
            base.issue("controller", "127.0.0.1")
            clients = {}
            for host in base.HOSTS:
                base.issue(host)
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.load_verify_locations(self.root / "controller.crt")
                ctx.load_cert_chain(
                    self.root / (host + ".crt"), self.root / (host + ".key")
                )
                clients[host] = ctx
            relay = rt.Relay(engine)

            def handle(ws):
                try:
                    cli.handle_worker(ws, engine, relay)
                except ConnectionClosed:
                    pass

            with serve(
                handle,
                "127.0.0.1",
                0,
                ssl=base.tls(True),
                max_size=65536,
                origins=[None],
            ) as server:
                port = server.socket.getsockname()[1]
                threading.Thread(target=server.serve_forever, daemon=True).start()
                url = f"wss://127.0.0.1:{port}"

                def socket(host, path=""):
                    return connect(
                        url + path, ssl=clients[host], proxy=None, max_size=65536
                    )

                with socket("windows") as ws:
                    ws.send(json.dumps({"host": "mac"}))

                    with self.assertRaises(ConnectionClosed):
                        ws.recv(timeout=2)

                def mac():
                    self.assertTrue(relay.pending.wait(4))
                    with socket("mac") as heartbeat:
                        heartbeat.send(
                            json.dumps(
                                {
                                    "host": "mac",
                                    "capabilities": ["home"],
                                    "os": "fixture",
                                }
                            )
                        )
                        self.assertTrue(
                            json.loads(heartbeat.recv(timeout=3))["offer_runtime"]
                        )
                        with socket("mac", rt.CHANNEL) as ws:
                            rt.produce(ws, self.root)

                class Finished(BaseException):
                    pass

                spool = self.root / "spool"
                spool.mkdir()
                record = spool / (task["id"] + ".json")
                record.write_text(
                    json.dumps(
                        {"id": task["id"], "state": "running", "receiving": True}
                    )
                )

                completed = threading.Event()
                persist = worker.persist

                def saved(path, data):
                    persist(path, data)
                    if data["state"] != "running":
                        completed.set()

                def pause(seconds):
                    completed.wait(6)
                    raise Finished

                with (
                    ThreadPoolExecutor(1) as pool,
                    patch.object(worker, "persist", saved),
                    patch.object(worker, "PORT", port - 1),
                    patch.object(worker, "tls", return_value=clients["windows"]),
                    patch.object(worker, "sys", platform="win32"),
                    patch.object(worker, "capabilities", return_value=["home"]),
                    patch.object(worker, "capability", return_value="fixture"),
                    patch.object(worker, "time") as clock,
                    patch.object(
                        worker, "execute", return_value={"state": "success"}
                    ) as execute,
                ):
                    clock.sleep.side_effect = pause
                    future = pool.submit(mac)
                    with self.assertRaises(Finished):
                        worker.worker("127.0.0.1")
                    future.result()
                    self.assertTrue(completed.is_set())
                    self.assertEqual(
                        json.loads(record.read_bytes())["state"], "success"
                    )
                    execute.assert_called_once()
                    self.assertEqual(execute.call_args.args[0]["id"], task["id"])
                self.assertEqual(incoming.read_bytes(), content)
                unused = Mock()
                rt.receive(unused, self.root, task, stop)
                unused.assert_not_called()
                self.assertEqual(incoming.read_bytes(), content)

    def exercise_trial_retry(self, original, msg):
        from copy import deepcopy

        from deploy.eligibility import HOME, HomeGrant
        from deploy.engine import Engine

        sha, version = original["sha"], original["version"]
        grant = HomeGrant(sha, sha, version, "trial", time.time() + 300)
        for valid in (True, False):
            db = self.root / f"retry-{valid}.db"
            engine = Engine(db, home_grant=grant)
            engine.data["products"][HOME] = {
                "repo": HOME,
                "sha": sha,
                "version": version,
            }
            run = deepcopy(original)
            run.update(mode="trial", branch="main", approved=False, local_only=False)
            engine.data["runs"][run["id"]] = run
            retry = {"run_id": run["id"], "step_id": "native"}
            for name in ("native", "integration", "update"):
                item = run["steps"][name]
                item.pop("evidence")
                item.update(state="waiting")
            native = engine.heartbeat("windows", msg)["task"]
            gui = engine.heartbeat("mac", msg)["task"]
            self.assertEqual(gui["step"], "integration")
            engine.heartbeat(
                "windows",
                msg | {"result": {"id": native["id"], "state": "failed", "code": 1}},
            )
            with self.assertRaises(ValueError):
                engine.call("retry_step", retry)
            engine.db.close()
            engine = Engine(db, home_grant=grant)
            self.addCleanup(engine.db.close)
            run = engine.data["runs"][run["id"]]
            steps = run["steps"]
            late = deepcopy(original["steps"]["integration"])
            if not valid:
                late["evidence"]["build_manifest_sha256"] = "0" * 64
            engine.heartbeat("mac", msg | {"result": late})
            self.assertEqual(run["state"], "failed")
            self.assertNotIn("task", engine.heartbeat("mac", msg))
            sibling = steps["integration"]
            self.assertEqual(sibling["state"], "success" if valid else "failed")
            if not valid:
                sibling["uncertain"] = True
                with self.assertRaises(ValueError):
                    engine.call("retry_step", retry)
                self.assertEqual(steps["native"]["id"], native["id"])
                sibling.pop("uncertain")
            self.assertEqual(engine.call("retry_step", retry)["state"], "running")
            with patch.object(engine, "schedule_remote") as remote:
                engine.tick()
                remote.assert_not_called()
            for name in ("python311", "python313", "windows", "mac", "arm64", "build"):
                self.assertEqual(steps[name], original["steps"][name])
            again = engine.heartbeat("windows", msg)["task"]
            self.assertEqual(again["step"], "native")
            self.assertNotEqual(again["id"], native["id"])
            self.assertEqual(steps["native"]["history"][-1]["id"], native["id"])
            self.assertEqual(again["build"], native["build"])
            mac = engine.heartbeat("mac", msg)["task"]
            self.assertEqual(mac["step"], "update" if valid else "integration")
            if not valid:
                self.assertNotEqual(mac["id"], gui["id"])
                self.assertEqual(steps["integration"]["history"][-1]["id"], gui["id"])

    def test_cache_integrity(self):
        from deploy.home_evidence import restore, seal

        asset = "edge/frontend/dist/assets/main.js"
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

    def test_missing_chrome(self):
        with patch("deploy.profiles.chrome_path", return_value=self.root / "missing"):
            self.assertEqual(self.job("mac", step="integration")["state"], "infra")
        self.invoke.assert_not_called()

    def test_gui_stop(self):
        from deploy.home import execute_home

        seen = []

        def fail(command, *args):
            seen.append(command)
            if "tests/e2e_smoke.py" in command:
                return {"state": "failed", "code": 9}

        result = execute_home(
            "integration",
            "mac",
            self.root,
            home_environment(self.root),
            threading.Event(),
            Mock(),
            fail,
        )
        self.assertEqual(result["state"], "failed")
        self.assertEqual(seen[-1][1:], ["tests/e2e_smoke.py", "--headless"])

    def test_incomplete_web(self):
        for i, inputs in enumerate((WEB_INPUTS[:2], WEB_INPUTS[1:])):
            self.inputs = inputs
            with self.assertRaises((ValueError, FileNotFoundError)):
                self.job("mac", step="mac", id=str(i) * 32)

    def test_controller_rejects_unproven_tests(self):
        from deploy.engine import new_run
        from home_fixture import FixtureEngine as Engine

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
        self.assertEqual(data["state"], "failed")
        self.assertNotIn(
            "task",
            engine.heartbeat("mac", dict(msg, capabilities=["home", "home-chrome"])),
        )
