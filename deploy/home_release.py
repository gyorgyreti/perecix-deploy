"""Home release decisions and single-step publication."""

import re
from contextlib import suppress
from copy import deepcopy

from . import home_metadata as git
from .home_evidence import require
from .home_publication import _check_file, stage_publication
from .home_signing import digest


def _verified(request, run, pin, home, root, host, trusted_keys):
    """Revalidate on every reconciliation, including recovery after a timeout."""
    stage = stage_publication(home, root, run, host, trusted_keys, existing=True)
    data = (home / stage["paths"][git.FILE]).read_bytes()
    require(git.observe(request, run, stage, data, pin) == pin.commit)
    return build_identity(run, pin, stage), stage["paths"]


def build_identity(run, pin, stage):
    from . import home_github as github

    require(run["repo"] == git.REPO and run["mode"] == "release")
    require(pin.source == run["sha"] and pin.stage_digest == stage["manifest_sha256"])
    require(pin.source != pin.commit)
    for oid in (pin.source, pin.commit, pin.tree):
        require(re.fullmatch(github.OID, oid))
    require(
        re.fullmatch(github.TAG, "v" + run["version"]) and len(stage["assets"]) == 8
    )
    return {
        "schema": 1,
        "repo": github.FULL,
        "run_id": run["id"],
        "mode": run["mode"],
        "source": pin.source,
        "commit": pin.commit,
        "tree": pin.tree,
        "output_id": stage["inputs"]["output_id"],
        "stage_digest": pin.stage_digest,
        "version": run["version"],
        "tag": "v" + run["version"],
        "assets": deepcopy(stage["assets"]),
    }


def identity(request, run, pin, home, root, host, trusted_keys):
    return _verified(request, run, pin, home, root, host, trusted_keys)[0]


def _observe(expected, snapshot):
    # The reader must exhaust all pages, including drafts. None means confirmed absence.
    repo, tag, commit = expected["repo"], expected["tag"], expected["commit"]
    require(snapshot["complete"] is True and snapshot["repo"] == repo)
    ref, releases = snapshot["tag"], snapshot["releases"]
    require(type(releases) is list and len(releases) <= 1)
    if ref is None:
        require(not releases)
        return "absent", None, {}
    require(ref["ref"] == "refs/tags/" + tag)
    require(ref["object"]["type"] == "commit" and ref["object"]["sha"] == commit)
    if not releases:
        return "tagged", None, {}
    release = releases[0]
    rid = release["id"]
    require(type(rid) is int and rid > 0)
    require(release["url"] == f"https://api.github.com/repos/{repo}/releases/{rid}")
    require(release["tag_name"] == tag and release["target_commitish"] == commit)
    require(type(release["draft"]) is bool and release["prerelease"] is False)
    require(type(release["assets"]) is list)
    seen = {}
    for item in release["assets"]:
        name = item["name"]
        require(name in expected["assets"] and name not in seen)
        pin = expected["assets"][name]
        require(item["state"] == "uploaded")
        require(type(item["size"]) is int and item["size"] == pin["size"])
        require(item.get("digest") == "sha256:" + pin["sha256"])
        aid = item["id"]
        require(type(aid) is int and aid > 0 and aid not in seen.values())
        seen[name] = aid
    if release["draft"]:
        return "draft", rid, seen
    require(seen.keys() == expected["assets"].keys())
    return "published", rid, seen


def _next(expected, phase, confirmed):
    if phase == "absent":
        return {"op": "tag"}
    if phase == "tagged":
        return {"op": "draft"}
    if phase == "draft":
        missing = sorted(expected["assets"].keys() - set(confirmed))
        if missing:
            return {"op": "upload", "name": missing[0]}
        return {"op": "publish"}
    require(phase == "published")
    return None


def reconcile(request, read, run, pin, home, root, host, trusted_keys, saved=None):
    """Return (JSON state, decision). Only a fresh intent permits one attempt.

    read(repo, tag) returns the exact ref and all matching releases with assets.
    An outstanding intent that has no visible effect stays unconfirmed.
    """
    expected = identity(request, run, pin, home, root, host, trusted_keys)
    return decide(expected, read(expected["repo"], expected["tag"]), saved)


def decide(expected, snapshot, saved=None):
    """Pure transition with a freshly verified identity and complete observation."""
    phase, rid, ids = _observe(expected, snapshot)
    confirmed = sorted(ids)
    state = {
        "identity": deepcopy(expected),
        "phase": phase,
        "release_id": rid,
        "confirmed": confirmed,
        "asset_ids": ids,
        "intent": None,
    }
    if saved is not None:
        require(type(saved) is dict and saved.keys() == state.keys())
        old = saved["phase"]
        previous = saved["release_id"]
        require(digest(saved["identity"]) == digest(expected))
        names = saved["confirmed"]
        require(names == sorted(set(names)) and set(names) <= expected["assets"].keys())
        if old in ("draft", "published"):
            require(type(previous) is int and previous > 0)
            require(old != "published" or len(names) == 8)
        else:
            require(previous is None and not names)
        if previous is not None:
            require(previous == rid)
        require(
            digest(saved["asset_ids"])
            == digest({name: ids.get(name) for name in names})
        )
        require(set(names) <= set(confirmed))
        intent = saved["intent"]
        require(intent == _next(expected, old, saved["confirmed"]))
        if intent is None:
            require(phase == "published")
        elif intent["op"] == "upload":
            require(phase in ("draft", "published"))
            if intent["name"] not in confirmed:
                return saved, "unconfirmed"
        elif phase == old:
            return saved, "unconfirmed"
        elif old == "tagged":
            require(rid is not None)
        elif old == "draft":
            require(phase == "published")
    state["intent"] = _next(expected, phase, confirmed)
    return state, "ready" if state["intent"] else "success"


def publish_one(
    request,
    read,
    run,
    pin,
    home,
    root,
    host,
    trusted_keys,
    saved,
    *,
    checkpoint,
    writer,
    upload,
):
    """Attempt at most one operation. Return (last checkpoint, observed status).

    checkpoint(old, new) must atomically persist iff old is current and acknowledge
    with True. Only this call frame can spend that acknowledgement. A ready result
    after a write describes the next step, which has not been checkpointed yet.
    """
    from . import home_github

    live = writer is home_github.WRITER
    if live:
        require(request is home_github.request and read is home_github.snapshot)
    args = request, run, pin, home, root, host, trusted_keys

    def observe():
        expected, paths = _verified(*args)
        snapshot = read(expected["repo"], expected["tag"])
        return expected, snapshot, paths

    return _one(observe, run, pin, saved, checkpoint, writer, home, upload)


def _one(
    observe,
    run,
    pin,
    saved,
    checkpoint,
    writer,
    home=None,
    upload=None,
    *,
    before_write=None,
):
    from . import home_github

    live = writer is home_github.WRITER
    expected, snapshot, _ = observe()
    state, status = decide(expected, snapshot, saved)
    if status != "ready":
        return state, status
    before = digest(snapshot)
    require(checkpoint(deepcopy(saved), deepcopy(state)) is True)

    if state["intent"]["op"] == "upload" and upload is None:
        return state, "awaiting_upload"

    current, snapshot, paths = observe()
    require(digest(current) == digest(expected))
    require(digest(snapshot) == before)
    require(decide(current, snapshot)[0] == state)
    repo, tag, commit = current["repo"], current["tag"], current["commit"]
    rid = state["release_id"]
    op = state["intent"]["op"]
    if op == "upload":
        name = state["intent"]["name"]
        receipt = current["assets"][name]
        path = _check_file(home, paths[name], receipt)
    elif live:
        writer = home_github._bind(run, pin, state)
    missing = object()
    result = missing
    if before_write is not None:
        before_write()
    # A lost response can mean either outcome. Always observe before proceeding.
    with suppress(Exception):
        if op == "tag":
            writer.create_ref(repo, ref="refs/tags/" + tag, sha=commit)
        elif op == "draft":
            result = writer.create_release(
                repo,
                tag_name=tag,
                target_commitish=commit,
                draft=True,
                prerelease=False,
            )
        elif op == "upload":
            upload(
                repo,
                rid,
                name=name,
                path=path,
                size=receipt["size"],
                sha256=receipt["sha256"],
                clobber=False,
            )
        else:
            writer.publish(repo, rid, draft=False)
    current, snapshot, _ = observe()
    observed, status = decide(current, snapshot, state)
    if live and op == "draft" and result is not missing:
        require(type(result) is dict)
        receipt_id = result.get("id")
        require(type(receipt_id) is int and receipt_id > 0)
        require(observed["release_id"] in (None, receipt_id))
    return (observed if status == "success" else state), status
