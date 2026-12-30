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
        for i, inputs in enumerate(
            (WEB_INPUTS[:1], WEB_INPUTS[1:], WEB_INPUTS, WEB_INPUTS)
        ):
            self.inputs = inputs
            self.invoke.reset_mock()
            result = self.job("mac", step="arm64", id=str(i) * 32)
            if inputs != WEB_INPUTS:
                self.assertEqual(result["state"], "infra")
                self.invoke.assert_not_called()
                continue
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
