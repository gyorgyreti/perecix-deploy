"""Single-use Mac upload. Only dispatch from a durable Controller checkpoint."""

import hashlib
import http.client
import os
import re
import subprocess
import sys
from copy import deepcopy
from subprocess import run as _run
from urllib.parse import quote

from . import home_github as github
from . import home_metadata, home_release, home_stage
from .home_evidence import require, seal
from .home_publication import _protected, asset_size
from .home_signing import digest


def assignment(run, saved):
    """The authenticated Controller supplies the persisted publish_one state."""
    publish = run["steps"]["publish"]
    stage, _ = home_stage.accept(run, publish["stage_result"], "mac")
    meta = publish["metadata"]
    pin = home_metadata.Metadata(**meta["pin"])
    require(meta == {"state": "verified", "pin": meta["pin"], "intent": pin.commit})
    require(pin.source == run["sha"] and pin.stage_digest == stage["manifest_sha256"])
    require(pin.source != pin.commit and run["mode"] == "release")
    for oid in (pin.source, pin.commit, pin.tree):
        require(re.fullmatch(github.OID, oid))
    identity = {
        "schema": 1,
        "repo": github.FULL,
        "run_id": run["id"],
        "mode": "release",
        "source": pin.source,
        "commit": pin.commit,
        "tree": pin.tree,
        "output_id": stage["inputs"]["output_id"],
        "stage_digest": pin.stage_digest,
        "version": run["version"],
        "tag": "v" + run["version"],
        "assets": stage["assets"],
    }
    require(re.fullmatch(github.TAG, identity["tag"]) and len(identity["assets"]) == 8)
    rid, names = saved["release_id"], saved["confirmed"]
    require(type(rid) is int and rid > 0 and type(names) is list)
    require(names == sorted(set(names)) and set(names) < identity["assets"].keys())
    intent = home_release._next(identity, "draft", names)
    expected = {
        "identity": identity,
        "phase": "draft",
        "release_id": rid,
        "confirmed": names,
        "intent": intent,
    }
    require(digest(expected) == digest(saved))
    name = intent["name"]
    receipt = identity["assets"][name]
    asset_size(receipt["size"])
    require(re.fullmatch("[0-9a-f]{64}", receipt["sha256"]))
    snapshot = home_stage.assignment(run)["snapshot"]
    snapshot["steps"]["publish"].update(
        stage_result=publish["stage_result"], metadata=meta
    )
    intent_id = digest(expected)
    job = intent_id[:32]
    require(
        job != publish["stage_job"]
        and all(job != s["id"] for s in run["steps"].values())
    )
    task = seal(
        dict(
            step="upload_asset",
            id=job,
            intent_id=intent_id,
            repo=run["repo"],
            run_id=run["id"],
            sha=pin.source,
            commit=pin.commit,
            output_id=identity["output_id"],
            stage_digest=pin.stage_digest,
            release_id=rid,
            tag=identity["tag"],
            name=name,
            **receipt,
            snapshot=snapshot,
            saved=expected,
        )
    )
    home_stage.bounded({"task": task})
    return deepcopy(task)


def _result(task, state):
    return seal(
        {
            "id": task["id"],
            "intent_id": task["intent_id"],
            "task_digest": task["manifest_sha256"],
            "state": state,
            "code": 0 if state == "success" else 1,
        }
    )


def accept(run, saved, result, host):
    """Only acknowledge delivery. Both outcomes require Controller readback."""
    require(host == "mac" and result["state"] in ("success", "unconfirmed"))
    require(digest(result) == digest(_result(assignment(run, saved), result["state"])))
    return "readback_required"


def _claim(home, job):
    # Never remove this marker, including after a crash or a lost response.
    with (home / ("home-upload-" + job)).open("xb") as marker:
        marker.write(b"spent")
        marker.flush()
        os.fsync(marker.fileno())
    _sync_directory(home)


def _sync_directory(home):
    directory = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _post(task, stream):
    auth = _run(
        ["gh", "auth", "token", "--hostname", "github.com"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=20,
        check=True,
        env={**os.environ, "GH_DEBUG": "", "GH_PROMPT_DISABLED": "1"},
    )
    token = auth.stdout.strip().decode("ascii")
    require(re.fullmatch("[A-Za-z0-9_]+", token))
    target = f"/{github.ROOT}/releases/{task['release_id']}/assets?name=" + quote(
        task["name"], safe=""
    )
    client = http.client.HTTPSConnection("uploads.github.com", timeout=60)
    try:
        client.request(
            "POST",
            target,
            body=stream,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(task["size"]),
                "User-Agent": "Perecix-Deploy",
            },
        )
        require(client.getresponse().status == 201)
    finally:
        client.close()


def upload(home, root, task, host, trusted_keys):
    require(host == "mac" and sys.platform == "darwin")
    home_stage.bounded({"task": task})
    run, saved = task["snapshot"], task["saved"]
    require(digest(task) == digest(assignment(run, saved)))
    pin = home_metadata.Metadata(**run["steps"]["publish"]["metadata"]["pin"])
    identity, paths = home_release._verified(
        github.request, run, pin, home, root, host, trusted_keys
    )
    require(digest(identity) == digest(saved["identity"]))
    path = _protected(home, home / paths[task["name"]])
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        require(info.st_size == task["size"] and info.st_nlink == 1)
        require(hashlib.file_digest(stream, "sha256").hexdigest() == task["sha256"])
        stream.seek(0)
        observed, status = home_release.decide(
            identity, github.snapshot(github.FULL, task["tag"])
        )
        require(status == "ready" and digest(observed) == task["intent_id"])
        require(os.path.samestat(info, _protected(home, path).stat()))
        current = os.fstat(stream.fileno())
        require(
            os.path.samestat(info, current)
            and info.st_size == current.st_size
            and info.st_ctime_ns == current.st_ctime_ns
            and info.st_mtime_ns == current.st_mtime_ns
        )
        try:
            _claim(home, task["id"])
            _post(task, stream)
        except (
            OSError,
            ValueError,
            subprocess.SubprocessError,
            http.client.HTTPException,
        ):
            return _result(task, "unconfirmed")
    return _result(task, "success")
