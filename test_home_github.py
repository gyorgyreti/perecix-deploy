"""Offline Home GitHub process and observation contracts."""

import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from deploy import home_github as gh
from deploy.home_release import _observe

SHA = "a" * 40
TAG = "v1.2.3"
PROOF = {
    "full_name": gh.FULL,
    "permissions": {"push": True, "pull": True},
    "default_branch": "main",
}
REF = {"ref": "refs/tags/" + TAG, "object": {"type": "commit", "sha": SHA}}
RELEASE = {
    "id": 8,
    "url": gh.URL + "/releases/8",
    "tag_name": TAG,
    "target_commitish": SHA,
    "draft": True,
    "prerelease": False,
    "body": "secret",
    "assets": [],
}
ASSET = {
    "id": 9,
    "url": gh.URL + "/releases/assets/9",
    "name": "app.tar.gz",
    "size": 7,
    "state": "uploaded",
    "digest": "sha256:" + "b" * 64,
    "uploader": "secret",
}
EXPECTED = {
    "repo": gh.FULL,
    "tag": TAG,
    "commit": SHA,
    "assets": {"app.tar.gz": {"size": 7, "sha256": "b" * 64}},
}


def response(status, data, extra=b""):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return subprocess.CompletedProcess(
        [],
        int(status >= 400),
        f"HTTP/2.0 {status} Status\r\n".encode() + extra + b"\r\n" + body,
        b"secret HTTP 404",
    )


def snapshot():
    return gh.snapshot(gh.FULL, TAG)


class Adapter(unittest.TestCase):
    def setUp(self):
        self.sleep = self.enterContext(patch("deploy.network.time.sleep"))
        self.run = self.enterContext(patch.object(subprocess, "run"))

    def test_process(self):
        # Exercise real pipes with a local interpreter in place of gh.
        def fixture(args, **kwargs):
            self.assertEqual(
                args[:6],
                ["gh", "api", "--hostname", "github.com", "--include", "--method"],
            )
            self.assertFalse(kwargs["shell"])
            self.assertNotIn("-f", args)
            self.assertTrue(args[7].startswith(gh.ROOT))
            status = 201 if args[6] == "POST" else 200
            if args[6] != "GET":
                self.assertEqual(args[8:], ["--input", "-"])
            script = f"import sys; print('HTTP/2.0 {status} OK'); print(); print(sys.stdin.read() or {json.dumps(PROOF)!r})"
            if kwargs["input"] is None:
                kwargs["stdin"] = subprocess.DEVNULL
            return REAL_RUN([sys.executable, "-I", "-c", script], **kwargs)

        self.run.side_effect = fixture
        fields = {"tree": [{"path": "RELEASE.json", "sha": SHA}], "base_tree": SHA}
        self.assertEqual(gh.request(gh.REPO, "git/trees", "POST", **fields), fields)
        result = gh.request(
            gh.REPO, "git/refs/heads/main", "PATCH", sha=SHA, force=False
        )
        self.assertIs(result["force"], False)

    def test_scope(self):
        for repo, path, method in [
            ("other", "git/ref/heads/main", "GET"),
            (gh.REPO, "../releases", "GET"),
            (gh.REPO, "git/ref/heads/main?x", "GET"),
            (gh.REPO, "releases", "POST"),
            (gh.REPO, "git/trees", "PATCH"),
            (gh.REPO, "git/refs/heads/main", "PATCH"),
        ]:
            with self.assertRaises(ValueError):
                gh.request(
                    repo,
                    path,
                    method,
                    **({"sha": SHA, "force": True} if method == "PATCH" else {}),
                )
        for repo, tag in [
            (gh.REPO, TAG),
            (gh.FULL, TAG + "/x"),
            (gh.FULL, TAG + "?page=2"),
        ]:
            with self.assertRaises(ValueError):
                gh.snapshot(repo, tag)
        self.run.assert_not_called()

    def test_published(self):
        from deploy.home_release import publish_one

        names = [
            "app.tar.gz",
            "RELEASE.json",
            "perecix-home-linux-arm64.json",
            "perecix-home-1.2.3-linux-arm64.img.gz",
            "perecix-home-1.2.3-linux-arm64.update",
            *(p + "-runtime.tar.gz" for p in gh.RUNTIMES),
        ]
        assets = [
            ASSET | {"name": name, "id": i, "url": f"{gh.URL}/releases/assets/{i}"}
            for i, name in enumerate(names, 1)
        ]
        expected = EXPECTED | {
            "assets": dict.fromkeys(names, EXPECTED["assets"]["app.tar.gz"])
        }
        self.run.side_effect = [
            response(200, item)
            for item in [PROOF, REF, [RELEASE | {"draft": False}], assets, [], []]
        ]
        with patch("deploy.home_release._verified", return_value=(expected, {})):
            state, status = publish_one(
                gh.request,
                gh.snapshot,
                *([None] * 7),
                checkpoint=self.fail,
                writer=self.fail,
                upload=self.fail,
            )
        self.assertEqual((state["phase"], status), ("published", "success"))
        self.assertEqual(self.run.call_count, 6)
        for call in self.run.call_args_list:
            self.assertEqual(call.args[0][6], "GET")

    def test_proof(self):
        for change in [
            {"permissions": {}},
            {"permissions": {"pull": True, "push": 1}},
            {"default_branch": "other"},
            {"full_name": "other"},
        ]:
            self.run.side_effect = [response(200, PROOF | change)]
            with self.assertRaises(ValueError):
                snapshot()

    def test_absence(self):
        missing = response(404, {"message": "Not Found", "status": "404"})
        self.run.side_effect = [response(200, PROOF), missing, response(200, [])]
        self.assertEqual(_observe(EXPECTED, snapshot())[0], "absent")
        for answers in [
            [missing],
            [response(200, PROOF), missing, missing],
            [response(200, PROOF), response(404, {"message": "secret"})],
            [response(200, PROOF), response(404, b"secret")],
        ]:
            self.run.side_effect = answers
            with self.assertRaises((RuntimeError, gh.InvalidJSON)) as ctx:
                snapshot()
            self.assertNotIn("secret", str(ctx.exception))

    def test_errors(self):
        for status, attempts in [(403, 1), (429, 4), (503, 4)]:
            self.run.side_effect = [response(200, PROOF)] + [
                response(status, {"message": "secret 404"})
            ] * attempts
            with self.assertRaises(gh.HTTPError) as ctx:
                snapshot()
            self.assertEqual(ctx.exception.status, status)
            self.assertEqual(self.run.call_count, attempts + 1)
            self.run.reset_mock()
        for bad in [b"secret 404", b'{"a":1,"a":2}', b"NaN"]:
            self.run.side_effect = [response(200, PROOF), response(200, bad)]
            with self.assertRaises(gh.InvalidJSON):
                snapshot()

    def test_timeout(self):
        timeout = subprocess.TimeoutExpired("secret", 20)
        self.run.side_effect = [response(200, PROOF)] + [timeout] * 4
        with self.assertRaises(TimeoutError):
            snapshot()
        self.assertEqual(self.sleep.call_count, 3)
        for failure in [timeout, response(502, {})]:
            self.run.reset_mock()
            self.run.side_effect = [response(200, PROOF), failure]
            with self.assertRaises((TimeoutError, gh.HTTPError)):
                gh.request(
                    gh.REPO, "git/refs/heads/main", "PATCH", sha=SHA, force=False
                )
            self.assertEqual(self.run.call_count, 2)

    def test_pages(self):
        older = RELEASE | {
            "id": 1,
            "url": gh.URL + "/releases/1",
            "tag_name": TAG + "0",
        }
        second = ASSET | {
            "id": 10,
            "url": gh.URL + "/releases/assets/10",
            "name": "RELEASE.json",
        }
        with patch.object(
            gh,
            "_gh",
            side_effect=[PROOF, REF, [older], [RELEASE], [ASSET], [second], [], []],
        ) as fake:
            result = snapshot()
        self.assertNotIn("secret", str(result))
        expected = EXPECTED | {
            "assets": dict.fromkeys(
                ["app.tar.gz", "RELEASE.json"], EXPECTED["assets"]["app.tar.gz"]
            )
        }
        self.assertEqual(
            _observe(expected, result), ("draft", 8, ["RELEASE.json", "app.tar.gz"])
        )
        self.assertEqual(
            [c.args[1] for c in fake.call_args_list],
            [
                "",
                "git/ref/tags/" + TAG,
                "releases?per_page=100&page=1",
                "releases?per_page=100&page=2",
                *(f"releases/8/assets?per_page=100&page={i}" for i in range(1, 4)),
                "releases?per_page=100&page=3",
            ],
        )

    def test_conflicts(self):
        for pages in [
            [REF | {"ref": "wrong"}],
            [REF | {"object": {"type": "tag", "sha": SHA}}],
            [REF, [RELEASE], [], [RELEASE]],
            [REF, [RELEASE | {"url": "wrong"}]],
            [REF, [RELEASE], [ASSET], [ASSET]],
            *(
                [REF, [RELEASE], [ASSET | {key: value}]]
                for key, value in [
                    ("name", "secret"),
                    ("state", "new"),
                    ("id", True),
                    ("digest", "bad"),
                    ("size", False),
                    ("url", "wrong"),
                ]
            ),
        ]:
            with (
                patch.object(gh, "_gh", side_effect=[PROOF, *pages]),
                self.assertRaises(ValueError),
            ):
                snapshot()
        self.run.side_effect = [
            response(200, PROOF),
            response(200, REF),
            response(200, [], b'Link: <x>; rel="next"\r\n'),
        ]
        with self.assertRaises(ValueError):
            snapshot()


REAL_RUN = subprocess.run
