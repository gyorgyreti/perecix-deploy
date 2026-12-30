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

        assets, expected = complete()
        self.run.side_effect = [
            response(200, item)
            for item in [
                PROOF,
                REF,
                [RELEASE | {"draft": False, "assets": assets}],
                assets,
                [],
                [],
            ]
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
            side_effect=[
                PROOF,
                REF,
                [older],
                [RELEASE | {"assets": [ASSET, second]}],
                [ASSET],
                [second],
                [],
                [],
            ],
        ) as fake:
            result = snapshot()
        self.assertNotIn("secret", str(result))
        expected = EXPECTED | {
            "assets": dict.fromkeys(
                ["app.tar.gz", "RELEASE.json"], EXPECTED["assets"]["app.tar.gz"]
            )
        }
        self.assertEqual(
            _observe(expected, result),
            ("draft", 8, {"RELEASE.json": 10, "app.tar.gz": 9}),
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


def complete():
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
    return assets, expected


class Publication(unittest.TestCase):
    def setUp(self):
        from deploy.home_metadata import Metadata

        self.assets, self.expected = complete()
        self.pin = Metadata("b" * 40, SHA, "c" * 40, "d" * 64)
        self.expected.update(
            run_id="run", mode="release", version="1.2.3", source=self.pin.source
        )
        self.job = {
            "repo": gh.REPO,
            "id": "run",
            "mode": "release",
            "approved": True,
            "dry": False,
            "version": "1.2.3",
            "branch": "main",
            "request_id": "release",
            "sha": self.pin.source,
            "steps": {"build": {"where": "mac"}},
        }
        self.enterContext(
            patch("deploy.home_release._verified", return_value=(self.expected, {}))
        )
        self.process = self.enterContext(patch.object(subprocess, "run"))
        self.saved = None

    def step(self):
        from deploy.home_release import publish_one

        def checkpoint(old, new):
            self.assertEqual(old, self.saved)
            self.saved = new
            return True

        return publish_one(
            gh.request,
            gh.snapshot,
            self.job,
            self.pin,
            None,
            None,
            None,
            None,
            self.saved,
            checkpoint=checkpoint,
            writer=gh.WRITER,
            upload=self.fail,
        )[1]

    def pages(self, phase, **change):
        result = [
            response(200, PROOF),
            response(200, REF)
            if phase
            else response(404, {"message": "Not Found", "status": 404}),
        ]
        if phase >= 2:
            assets = self.assets if phase >= 3 else []
            row = RELEASE | {"assets": assets, "draft": phase < 4} | change
            result += [response(200, [row]), response(200, assets)]
            if assets:
                result.append(response(200, []))
        return result + [response(200, [])]

    def writes(self):
        return [
            (c.args[0][6], c.args[0][7], c.kwargs["input"])
            for c in self.process.call_args_list
            if c.args[0][6] != "GET"
        ]

    def test_lost_responses(self):
        for phase, method, path, body in [
            (0, "POST", "git/refs", {"ref": REF["ref"], "sha": SHA}),
            (
                1,
                "POST",
                "releases",
                {
                    "tag_name": TAG,
                    "target_commitish": SHA,
                    "draft": True,
                    "prerelease": False,
                },
            ),
            (3, "PATCH", "releases/8", {"draft": False}),
        ]:
            for applied in (False, True):
                self.saved = None
                self.process.reset_mock()
                after = self.pages(phase + applied)
                self.process.side_effect = (
                    self.pages(phase) * 2
                    + [subprocess.TimeoutExpired("gh", 20)]
                    + after * 2
                )
                self.assertEqual(
                    self.step(),
                    ("success" if phase == 3 else "ready")
                    if applied
                    else "unconfirmed",
                )
                if not applied or phase == 3:
                    self.assertEqual(
                        self.step(), "success" if applied else "unconfirmed"
                    )
                self.assertEqual(
                    self.writes(),
                    [(method, gh.ROOT + "/" + path, json.dumps(body).encode())],
                )

    def test_foreign(self):
        for phase, after in [
            (
                0,
                [
                    response(200, PROOF),
                    response(
                        200, REF | {"object": {"type": "commit", "sha": "b" * 40}}
                    ),
                    response(200, []),
                ],
            ),
            (1, self.pages(2, id=12, url=gh.URL + "/releases/12")),
            (3, self.pages(4, id=12, url=gh.URL + "/releases/12")),
            (3, self.pages(4, target_commitish="main")),
        ]:
            self.saved = None
            self.process.reset_mock()
            self.process.side_effect = (
                self.pages(phase) * 2
                + [response(200 if phase == 3 else 201, RELEASE)]
                + after
            )
            with self.assertRaises(ValueError):
                self.step()
            self.assertEqual(len(self.writes()), 1)

    def test_denied(self):
        for change in (
            {"approved": 1},
            {"mode": "trial"},
            {"id": "other"},
            {"version": "2.0.0"},
        ):
            self.saved = None
            self.process.side_effect = self.pages(0) * 2
            with patch.dict(self.job, change), self.assertRaises(ValueError):
                self.step()
        self.assertFalse(self.writes())

    def test_incomplete(self):
        older = RELEASE | {"tag_name": "older"}
        for pages in [
            [response(200, [older], b'Link: <x>; rel="next"\r\n'), response(200, [])],
            [
                response(200, [older]),
                response(
                    200,
                    [
                        older
                        | {"id": 9, "url": gh.URL + "/releases/9", "tag_name": "older2"}
                    ],
                ),
            ],
            [
                response(200, [RELEASE | {"assets": [ASSET]}]),
                response(200, []),
                response(200, []),
            ],
            [
                response(
                    200,
                    [older],
                    b'Link: <https://example.invalid/?page=3>; rel="last"\r\n',
                ),
                response(200, []),
            ],
            [response(200, [older]), response(403, {})],
        ]:
            self.process.side_effect = [
                response(200, PROOF),
                response(200, REF),
            ] + pages
            with (
                patch.object(gh, "MAX_PAGES", 2),
                self.assertRaises((ValueError, gh.HTTPError)),
            ):
                self.step()
        self.assertFalse(self.writes())

    def test_single_use_and_types(self):
        from deploy.home_release import decide

        self.process.side_effect = self.pages(3)
        state, _ = decide(self.expected, snapshot())
        writer = gh._bind(self.job, self.pin, state)
        for rid, draft in [(8.0, False), (True, False), (9, False), (8, 0), (8, True)]:
            with self.assertRaises(ValueError):
                writer.publish(gh.FULL, rid, draft=draft)
        self.assertFalse(self.writes())
        self.process.side_effect = [response(503, {})]
        with self.assertRaises(gh.HTTPError):
            writer.publish(gh.FULL, 8, draft=False)
        with self.assertRaises(ValueError):
            writer.publish(gh.FULL, 8, draft=False)
        self.assertEqual(len(self.writes()), 1)

    def test_draft_response_id(self):
        for rid in (None, True, 0, -1, 8.0, "8", 8):
            self.saved = None
            self.process.side_effect = (
                self.pages(1) * 2
                + [response(201, RELEASE | {"id": rid})]
                + self.pages(2)
            )
            if type(rid) is int and rid == 8:
                self.assertEqual(self.step(), "ready")
            else:
                with self.assertRaises(ValueError):
                    self.step()
