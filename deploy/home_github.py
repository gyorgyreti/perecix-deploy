"""Opt-in Home metadata transport and complete release observations."""

import json
import os
import re
import subprocess
from dataclasses import dataclass
from types import SimpleNamespace
from urllib.parse import quote

from . import home_signing, network
from .base import OWNER
from .eligibility import HomeGrant
from .home import RUNTIMES
from .home_evidence import require
from .home_metadata import REPO
from .home_publication import asset_size

WRITER = object()  # Opt in through publish_one only.
MAX_PAGES = 100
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
    return _send(method, path, body)


def _send(method, path, body):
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
    if method == "POST" and path == "actions/workflows/source.yml/dispatches":
        if status != 204:
            raise HTTPError(status)
        if result.returncode or payload:
            raise RuntimeError("Invalid source dispatch response")
        return None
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
            or not (
                data.get("status") == "404"
                or (type(data.get("status")) is int and data["status"] == 404)
            )
        ):
            raise RuntimeError("Unconfirmed GitHub 404")
        raise HTTPError(status)
    if re.fullmatch(PAGE, path):
        require(type(data) is list)
        more = re.search(rb'(?im)^link:.*rel\s*=\s*"?next\b', headers)
        last = re.findall(
            rb'(?im)^link:.*?<[^>]*[?&]page=(\d+)[^>]*>;\s*rel="?last\b', headers
        )
        if more or last:
            require(data)
            page = int(path.rsplit("=", 1)[1])
            rows = _LinkedPage(data)
            rows.minimum = max(page + int(bool(more)), *(int(n) for n in last), page)
            return rows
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


def request(repo, path, method="GET", *, before_write=None, **fields):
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
    if before_write is not None:
        before_write()
    return _gh(method, path, body)


@dataclass(frozen=True)
class GitHubSource:
    """Controller capability tied to one in-memory approval."""

    grant: HomeGrant

    def bind(self, engine, run, step):
        from .home_source import PINS, WORKFLOW, SourceAccess, contract, positive

        inputs, ref, _ = contract(run, step)
        sha = self.grant.main
        historical = run.get("mode") == "trial" and engine._source_readback(run, step)
        if not historical:
            require(inputs["sha"] == sha and inputs["version"] == self.grant.version)
        reads = {
            "",
            "git/ref/heads/main",
            WORKFLOW,
            "git/ref/heads/" + ref,
            "git/matching-refs/heads/" + ref,
            WORKFLOW + "/runs?branch=" + quote(ref, safe="") + "&per_page=100",
            *(f"contents/{path}?ref={sha}" for path in PINS),
        }
        writes = (
            {
                "git/refs": ("creating_ref", {"ref": "refs/heads/" + ref, "sha": sha}),
                WORKFLOW + "/dispatches": ("sending", {"ref": ref, "inputs": inputs}),
            }
            if not historical and not step.get("intent")
            else {}
        )

        def request(repo, path, method="GET", **fields):
            require(repo == REPO)
            if method == "GET":
                remote = step.get("remote")
                require(
                    not fields
                    and (
                        path in reads
                        or (
                            positive(remote)
                            and path
                            in (
                                f"actions/runs/{remote}",
                                f"actions/runs/{remote}/attempts/1/jobs?per_page=100",
                            )
                        )
                    )
                )

                def read():
                    with engine.lock:
                        require(
                            engine.source_api is self
                            and (
                                engine._source_allowed(run)
                                or engine._source_readback(run, step)
                            )
                        )
                    return _send("GET", path, None)

                result = network.read(read)
                if not path:
                    require(result["permissions"]["pull"] is True)
                return result
            require(method == "POST" and path in writes)
            phase, expected = writes[path]
            require(fields == expected)
            body = json.dumps(expected, allow_nan=False).encode("utf8")
            with engine.lock:
                require(
                    engine.source_api is self
                    and engine._source_allowed(run)
                    and engine.data["runs"].get(inputs["run_id"]) is run
                    and run["steps"].get(inputs["step"]) is step
                    and contract(run, step)[0] == inputs
                    and step["state"] == "running"
                    and step["operation"] == inputs["step_id"]
                    and step["intent"] == ref
                    and step["dispatch_phase"] == phase
                )
                del writes[path]
                return _send(method, path, body)

        return SourceAccess(request, sha, sha)


class _LinkedPage(list):
    """Lower bound on the number of nonempty pages advertised by Link."""


def _pages(path, resource):
    seen = set()
    # Request the next page even after a short page. Never follow server URLs.
    minimum = 0
    for page in range(1, MAX_PAGES + 1):
        rows = _get(f"{path}?per_page=100&page={page}")
        require(isinstance(rows, list) and len(rows) <= 100)
        if isinstance(rows, _LinkedPage):
            minimum = max(minimum, rows.minimum)
        require(rows or page > minimum)
        if not rows:
            return
        for row in rows:
            require(type(row) is dict)
            ident = row.get("id")
            require(type(ident) is int and ident > 0 and ident not in seen)
            require(row.get("url") == f"{URL}/{resource}/{ident}")
            seen.add(ident)
            yield row
    raise ValueError("GitHub page limit exceeded")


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
    seen_tags = set()
    for row in _pages("releases", "releases"):
        name = row.get("tag_name")
        require(type(name) is str and name and name not in seen_tags)
        seen_tags.add(name)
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
        embedded = row.get("assets")
        require(type(embedded) is list)
        keys = ("id", "name", "state", "size", "digest")
        require(all(type(item) is dict for item in embedded))
        require(
            sorted(
                home_signing.digest({k: item.get(k) for k in keys}) for item in embedded
            )
            == sorted(home_signing.digest(item) for item in release["assets"])
        )
        releases.append(release)
    return {"complete": True, "repo": FULL, "tag": ref, "releases": releases}


def _bind(run, pin, state):
    """Bind one verified, checkpointed intent to one fixed request."""
    identity = state["identity"]
    tag, sha = identity["tag"], identity["commit"]
    require(home_signing.authorized(run) and identity["mode"] == "release")
    require(identity["repo"] == FULL and identity["run_id"] == run["id"])
    require(type(run["id"]) is str and run["id"])
    require(identity["source"] == pin.source == run["sha"])
    require(identity["version"] == run["version"] and tag == "v" + run["version"])
    require(re.fullmatch(TAG, tag) and sha == pin.commit and re.fullmatch(OID, sha))
    rid = state["release_id"]
    op = state["intent"]["op"]
    used = False

    def send(method, path, fields):
        nonlocal used
        require(not used)
        used = True
        return _send(method, path, json.dumps(fields, allow_nan=False).encode("utf8"))

    if op == "tag":
        require(state["phase"] == "absent" and rid is None)
        target = "refs/tags/" + tag

        def create_ref(repo, *, ref, sha):
            require(repo == FULL and ref == target and sha == pin.commit)
            return send("POST", "git/refs", {"ref": target, "sha": pin.commit})

        return SimpleNamespace(create_ref=create_ref)
    if op == "draft":
        require(state["phase"] == "tagged" and rid is None)

        def create_release(repo, *, tag_name, target_commitish, draft, prerelease):
            require(repo == FULL and tag_name == tag and target_commitish == sha)
            require(draft is True and prerelease is False)
            return send(
                "POST",
                "releases",
                {
                    "tag_name": tag,
                    "target_commitish": sha,
                    "draft": True,
                    "prerelease": False,
                },
            )

        return SimpleNamespace(create_release=create_release)
    require(op == "publish" and state["phase"] == "draft")
    require(type(rid) is int and rid > 0)
    require(
        len(identity["assets"]) == 8
        and state["confirmed"] == sorted(identity["assets"])
    )

    def publish(repo, release_id, *, draft):
        require(
            repo == FULL
            and type(release_id) is int
            and release_id == rid
            and draft is False
        )
        return send("PATCH", f"releases/{rid}", {"draft": False})

    return SimpleNamespace(publish=publish)
