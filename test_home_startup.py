import time
import unittest
from unittest.mock import patch

from deploy import cli, home_github


class Startup(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.expiry = int(time.time()) + 300
        self.trial = f"trial,1.2.3,{self.sha},{self.expiry}"
        self.release = self.trial.replace("trial", "release") + ",owner_approved=true"
        self.enterContext(patch.object(cli, "singleton"))
        self.enterContext(patch.object(cli, "secret"))
        self.enterContext(patch("http.server.ThreadingHTTPServer"))
        self.enterContext(patch.object(cli, "Relay", side_effect=StopIteration))
        self.enterContext(patch("deploy.base.run", side_effect=AssertionError))

    def start(self, value=None):
        args = ["deploy", "start"]
        if value is not None:
            args.extend(["--home-grant", value])
        engines = []

        def build(path, grant):
            engines.append(factory(":memory:", grant))
            self.addCleanup(engines[-1].db.close)
            return engines[-1]

        factory = cli._controller_engine
        with (
            patch("sys.argv", args),
            patch.object(cli, "_controller_engine", build),
            self.assertRaises(StopIteration),
        ):
            cli.main()
        return engines[0]

    def test_controller(self):
        self.assertIsNone(self.start().home_grant)
        for mode in ("local", "trial", "release"):
            value = (
                self.release if mode == "release" else self.trial.replace("trial", mode)
            )
            engine = self.start(value)
            grant = engine.home_grant
            self.assertEqual((grant.main, grant.candidate), (self.sha, self.sha))
            self.assertEqual(
                (grant.mode, grant.version, grant.expires), (mode, "1.2.3", self.expiry)
            )
            self.assertIs(grant.owner_approved, mode == "release")
            if mode == "local":
                self.assertIsNone(engine.source_api)
            else:
                self.assertIs(engine.source_api.grant, grant)
            self.assertIs(
                engine.metadata_api, home_github.request if mode == "release" else None
            )
            self.assertIs(
                engine.publication_api, home_github if mode == "release" else None
            )

    def test_absolute_limit(self):
        with patch("time.time", return_value=self.expiry):
            deadline = self.expiry + 86400
            value = f"trial,1.2.3,{self.sha},{deadline}"
            grant = self.start(value).home_grant
            self.assertEqual(grant.expires, deadline)
            with self.assertRaises(cli.argparse.ArgumentTypeError):
                cli._home_grant(f"trial,1.2.3,{self.sha},{deadline + 1}")
        with patch("time.time", return_value=deadline):
            self.assertIsNone(self.start(value).home_grant)
            self.assertFalse(
                grant.permits(
                    {"repo": "perecix-home", "sha": self.sha, "version": "1.2.3"},
                    "trial",
                )
            )

    def test_expired(self):
        with patch("time.time", return_value=self.expiry):
            trial = self.start(self.trial)
            self.assertIsNone(trial.home_grant)
            self.assertIsInstance(trial.source_api, home_github.GitHubSource)
            self.assertIsNone(trial.metadata_api)
            self.assertIsNone(trial.publication_api)
            engine = self.start(self.release)
            self.assertIsNone(engine.home_grant)
            self.assertIsInstance(engine.source_api, home_github.GitHubSource)
            self.assertIs(engine.metadata_api, home_github.request)

    def test_reject(self):
        option = ["--home-grant", self.trial]
        cases = [["mcp"], ["init"], ["start", "--mode", "worker"], ["start", *option]]
        for args in [a + option for a in cases] + [
            ["start", "--home-grant", v]
            for v in (
                self.release.split(",owner")[0],
                self.release.replace("true", "1"),
                self.trial + ",owner_approved=true",
                self.trial.replace("trial", "other"),
                self.trial.replace(self.sha, "abc"),
                self.trial.replace("1.2.3", "1.2"),
                self.trial.replace(str(self.expiry), str(self.expiry + 86400)),
                self.trial + " ",
                self.trial.replace(str(self.expiry), "NaN"),
            )
        ]:
            with patch("sys.argv", ["deploy", *args]), patch("sys.stderr"):
                with self.assertRaises(SystemExit) as error:
                    cli.main()
                self.assertEqual(error.exception.code, 2)
        cli.singleton.assert_not_called()
