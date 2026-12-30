"""Opt-in Home metadata transport and complete release observations."""

import json
import os
import re
import subprocess
from itertools import count

from . import network
from .base import OWNER
from .home import RUNTIMES
from .home_evidence import require
from .home_metadata import REPO
from .home_publication import asset_size

FULL = f"{OWNER}/{REPO}"
ROOT = f"repos/{FULL}"
URL = "https://api.github.com/" + ROOT
OID = r"[0-9a-f]{40}"
TAG = r"v[0-9]+\.[0-9]+\.[0-9]+"
PAGE = r"releases(?:/[1-9][0-9]*/assets)?\?per_page=100&page=[1-9][0-9]*"
GIT = rf"git/(?:ref/heads/main|(?:blobs|trees|commits)/{OID})"
WRITES = {
    ("POST", "git/blobs"): {"encoding", "content"},
    ("POST", "git/trees"): {"base_tree", "tree"},
    ("POST", "git/commits"): {"tree", "parents", "message", "author", "committer"},
    ("PATCH", "git/refs/heads/main"): {"sha", "force"},
}


class HTTPError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"GitHub HTTP {status}")


class InvalidJSON(ValueError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Invalid GitHub JSON ({status})")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(_):
    raise ValueError


def _gh(method, path, body):
    if method == "GET":
        require(
            body is None
            and (path == "" or re.fullmatch(rf"{GIT}|git/ref/tags/{TAG}|{PAGE}", path))
        )
    else:
        require((method, path) in WRITES and body is not None)
    args = [
        "gh",
        "api",
        "--hostname",
        "github.com",
        "--include",
        "--method",
        method,
        ROOT + ("/" + path if path else ""),
    ]
    if body is not None:
        args.extend(["--input", "-"])
    try:
        result = subprocess.run(
            args,
            check=False,
            input=body,
            capture_output=True,
            shell=False,
            timeout=20,
            env={
                **os.environ,
                "GH_PROMPT_DISABLED": "1",
                "GH_NO_UPDATE_NOTIFIER": "1",
                "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
                "NO_COLOR": "1",
                "GH_DEBUG": "",
            },
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("GitHub timeout") from None
    except OSError:
        raise RuntimeError("GitHub CLI unavailable") from None
    headers, sep, payload = result.stdout.replace(b"\r\n", b"\n").partition(b"\n\n")
    match = re.fullmatch(
        rb"HTTP/[0-9]+(?:\.[0-9]+)? ([1-5][0-9]{2})(?: [^\n]*)?",
        headers.split(b"\n")[0],
    )
    if not match or not sep:
        if network.transient(RuntimeError(result.stderr.decode("utf8", "replace"))):
            raise ConnectionError("GitHub connection failed")
        raise RuntimeError("Missing GitHub status")
    status = int(match[1])
    if status != 404 and status != (201 if method == "POST" else 200):
        raise HTTPError(status)
    if result.returncode and status != 404:
        raise RuntimeError("GitHub CLI failed")
    try:
        data = json.loads(
            payload.decode("utf8"),
            object_pairs_hook=_unique,
            parse_constant=_invalid_constant,
        )
    except (ValueError, RecursionError):
        raise InvalidJSON(status) from None
    if status == 404:
        if (
            result.returncode != 1
            or not isinstance(data, dict)
            or "errors" in data
            or data.get("message") != "Not Found"
            or data.get("status", "404") != "404"
        ):
            raise RuntimeError("Unconfirmed GitHub 404")
        raise HTTPError(status)
    if not data and re.search(rb'(?im)^link:.*rel="next"', headers):
        raise ValueError("Incomplete GitHub page")
    return data


def _get(path):
    return network.read(lambda: _gh("GET", path, None))


def _prove():
    repo = _get("")
    require(isinstance(repo, dict) and repo.get("full_name") == FULL)
    require(repo.get("default_branch") == "main")
    permissions = repo.get("permissions")
    require(
        isinstance(permissions, dict)
        and permissions.get("pull") is True
        and permissions.get("push") is True
    )


def request(repo, path, method="GET", **fields):
    """Injected home_metadata request. Only reads may be retried."""
    require(repo == REPO)
    if method == "GET":
        require(not fields and re.fullmatch(GIT, path))
        _prove()
        return _get(path)
    require(WRITES.get((method, path)) == fields.keys())
    if method == "PATCH":
        require(fields["force"] is False and re.fullmatch(OID, fields["sha"]))
    body = json.dumps(fields, allow_nan=False).encode("utf8")
    _prove()
    return _gh(method, path, body)


def _pages(path, resource):
    seen = set()
    # Request the next page even after a short page. Never follow server URLs.
    for page in count(1):
        rows = _get(f"{path}?per_page=100&page={page}")
        require(type(rows) is list and len(rows) <= 100)
        if not rows:
            return
        for row in rows:
            require(type(row) is dict)
            ident = row.get("id")
            require(type(ident) is int and ident > 0 and ident not in seen)
            require(row.get("url") == f"{URL}/{resource}/{ident}")
            seen.add(ident)
            yield row


def _assets(rid, tag):
    prefix = f"perecix-home-{tag[1:]}-linux-arm64"
    allowed = {
        "RELEASE.json",
        "perecix-home-linux-arm64.json",
        "app.tar.gz",
        prefix + ".img.gz",
        prefix + ".update",
        *(p + "-runtime.tar.gz" for p in RUNTIMES),
    }
    assets = []
    for row in _pages(f"releases/{rid}/assets", "releases/assets"):
        name = row.get("name")
        require(isinstance(name, str) and name in allowed)
        allowed.remove(name)
        require(row.get("state") == "uploaded")
        asset_size(row.get("size"))
        require(re.fullmatch(r"sha256:[0-9a-f]{64}", row.get("digest") or ""))
        assets.append(
            {key: row[key] for key in ("id", "name", "state", "size", "digest")}
        )
    return assets


def snapshot(repo, tag):
    """Read callback for home_release.publish_one, including authenticated drafts."""
    require(repo == FULL and re.fullmatch(TAG, tag))
    _prove()
    ref = None
    try:
        raw = _get("git/ref/tags/" + tag)
    except HTTPError as exc:
        if exc.status != 404:
            raise
    else:
        require(type(raw) is dict and raw.get("ref") == "refs/tags/" + tag)
        obj = raw.get("object")
        require(type(obj) is dict and obj.get("type") == "commit")
        require(re.fullmatch(OID, obj.get("sha") or ""))
        ref = {"ref": raw["ref"], "object": {"type": "commit", "sha": obj["sha"]}}
    releases = []
    for row in _pages("releases", "releases"):
        name = row.get("tag_name")
        require(type(name) is str and name)
        if name != tag:
            continue
        require(
            ref and not releases and row.get("target_commitish") == ref["object"]["sha"]
        )
        require(type(row.get("draft")) is bool and row.get("prerelease") is False)
        release = {
            k: row[k]
            for k in (
                "id",
                "url",
                "tag_name",
                "target_commitish",
                "draft",
                "prerelease",
            )
        }
        release["assets"] = _assets(row["id"], tag)
        releases.append(release)
    return {"complete": True, "repo": FULL, "tag": ref, "releases": releases}
