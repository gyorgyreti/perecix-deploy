import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import worker
from deploy.base import run
from deploy.engine import route, time
from deploy.home import home_environment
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

        def local(*args, **kwargs):
            if self.wrong_head and "rev-parse" in args:
                return "0" * 40
            if "fetch" in args:
                self.assertEqual(
                    args[-2], "https://github.com/gyorgyreti/perecix-home.git"
                )
                args = (*args[:-2], str(self.root), args[-1])
            return run(*args, **kwargs)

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
