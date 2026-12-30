"""Home Git metadata contract. Only injected transports, no live write adapter."""

import base64
import hashlib
import re
from dataclasses import dataclass

from .home_evidence import require
from .home_signing import request as signing_request

REPO = "perecix-home"
FILE = "RELEASE.json"
MAIN = "refs/heads/main"


def _oid(value):
    require(re.fullmatch("[0-9a-f]{40}", value))
    return value


def _main(request):
    ref = request(REPO, "git/ref/heads/main")
    require(ref["ref"] == MAIN and ref["object"]["type"] == "commit")
    return _oid(ref["object"]["sha"])


def _tree(request, commit, parent=None):
    info = request(REPO, "git/commits/" + _oid(commit))
    require(info["sha"] == commit)
    if parent is not None:
        require([p["sha"] for p in info["parents"]] == [parent])
    root = _oid(info["tree"]["sha"])
    # Nonrecursive: equal subtree IDs bind every nested path.
    result = request(REPO, "git/trees/" + root)
    require(result["sha"] == root and result["truncated"] is False)
    entries = {}
    for item in result["tree"]:
        path = item["path"]
        require(path and "/" not in path and path not in entries)
        entries[path] = item["mode"], item["type"], _oid(item["sha"])
    return root, entries


def _regular(entry):
    require(entry[:2] == ("100644", "blob"))
    return entry[2]


def _read(request, oid):
    blob = request(REPO, "git/blobs/" + oid)
    require(blob["sha"] == oid and blob["encoding"] == "base64")
    data = base64.b64decode("".join(blob["content"].splitlines()), validate=True)
    require(len(data) == blob["size"])
    return data


def _source(request, run, stage, data):
    """Caller supplies the freshly revalidated stage_publication result."""
    inputs = stage["inputs"]
    require(run["repo"] == REPO and run["branch"] == "main")
    require(inputs["source"] == run["steps"]["sign"]["request"] == signing_request(run))
    pin = stage["assets"][FILE]
    require(
        pin == inputs["assets"][FILE] == run["steps"]["sign"]["evidence"]["files"][FILE]
    )
    require(
        0 < len(data) == pin["size"]
        and hashlib.sha256(data).hexdigest() == pin["sha256"]
    )
    root, entries = _tree(request, run["sha"])
    version = _read(request, _regular(entries["VERSION"]))
    require(version.decode("ascii").strip() == run["version"])
    if FILE in entries:
        _regular(entries[FILE])
    return root, entries


@dataclass(frozen=True)
class Metadata:
    source: str
    commit: str
    tree: str
    stage_digest: str


def _verify(request, run, stage, data, pin):
    require(pin.source == run["sha"] and pin.stage_digest == stage["manifest_sha256"])
    before, original = _source(request, run, stage, data)
    after, changed = _tree(request, pin.commit, pin.source)
    require(before != after == pin.tree and pin.commit != pin.source)
    blob = _regular(changed.pop(FILE))
    previous = original.pop(FILE, None)
    require(original == changed and (previous is None or previous[2] != blob))
    require(_read(request, blob) == data)


def prepare(request, run, stage, data):
    """Create unattached objects. Persist the verified pin before advancing main."""
    require(_main(request) == run["sha"])
    root, entries = _source(request, run, stage, data)
    blob = _oid(
        request(
            REPO,
            "git/blobs",
            "POST",
            encoding="base64",
            content=base64.b64encode(data).decode("ascii"),
        )["sha"]
    )
    require(FILE not in entries or entries[FILE][2] != blob)
    entry = {"path": FILE, "mode": "100644", "type": "blob", "sha": blob}
    tree = _oid(request(REPO, "git/trees", "POST", base_tree=root, tree=[entry])["sha"])
    author = {"name": "Perecix", "email": "info@perecix.hu"}
    commit = request(
        REPO,
        "git/commits",
        "POST",
        tree=tree,
        parents=[run["sha"]],
        message="Record signed Home release " + run["version"],
        author=author,
        committer=author,
    )
    pin = Metadata(run["sha"], _oid(commit["sha"]), tree, stage["manifest_sha256"])
    _verify(request, run, stage, data, pin)
    require(_main(request) == pin.source)
    return pin


def observe(request, run, stage, data, pin):
    """Read-only reconciliation. Only the pinned M qualifies as the release tag target."""
    _verify(request, run, stage, data, pin)
    head = _main(request)
    require(head in (pin.source, pin.commit))
    return head


class Unconfirmed(ValueError):
    """The ref still points at S after the single write attempt."""


def advance(request, run, stage, data, pin):
    """One attempt only. After an uncertain write use observe, never retry blindly."""
    if observe(request, run, stage, data, pin) == pin.source:
        request(REPO, "git/refs/heads/main", "PATCH", sha=pin.commit, force=False)
        head = _main(request)
        if head == pin.source:
            raise Unconfirmed
        require(head == pin.commit)
    return pin.commit
