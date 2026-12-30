"""Public Mac staging contract. No transport or publication authority."""

import base64
import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path

from . import home_publication as pub
from . import home_signing
from .engine import advance_home
from .home_evidence import require, seal

FIELDS = [
    "repo",
    "id",
    "sha",
    "version",
    "approved",
    "branch",
    "request_id",
    "mode",
    "dry",
    "state",
]
STEP = [
    "id",
    "step",
    "where",
    "state",
    "needs",
    "code",
    "evidence",
    "request",
    "binding",
    "proof",
    "workflow",
    "intent",
    "operation",
    "dispatch_phase",
    "remote",
    "workflow_id",
    "attempt",
]


def bounded(message):
    require(len(json.dumps(message, allow_nan=False).encode()) <= 65536)


def assignment(run):
    require(home_signing.authorized(run) and not run.get("preview"))
    require(run["state"] == "running")
    steps = run["steps"]
    for name, stage in steps.items():
        require(re.fullmatch("[a-f0-9]{32}", stage["id"]))
        require(stage["state"] == ("waiting" if name == "publish" else "success"))
        require(not stage.get("uncertain"))
    require(len({s["id"] for s in steps.values()}) == len(steps))
    stage_job = steps["publish"].get("stage_job")
    require(isinstance(stage_job, str) and re.fullmatch("[a-f0-9]{32}", stage_job))
    require(all(stage_job != step["id"] for step in steps.values()))
    check = deepcopy(run)
    check.pop("blocker", None)
    advance_home(check, {})
    require(check.get("blocker") == "awaiting_publication")
    snapshot = {k: run[k] for k in FIELDS}
    snapshot["steps"] = {
        name: {k: stage[k] for k in STEP if k in stage} for name, stage in steps.items()
    }
    snapshot["steps"]["publish"]["stage_job"] = stage_job
    task = {
        "repo": run["repo"],
        "sha": run["sha"],
        "version": run["version"],
        "run_id": run["id"],
        "step": "stage_publication",
        "id": stage_job,
        "output_id": steps["sign"]["binding"]["output_id"],
        "snapshot": snapshot,
    }
    bounded({"task": task})
    return deepcopy(task)


def validate(task, host):
    require(host == "mac")
    bounded({"task": task})
    require(
        home_signing.digest(task) == home_signing.digest(assignment(task["snapshot"]))
    )


def stage(home, root, task, host, trusted_keys):
    validate(task, host)
    run = task["snapshot"]
    manifest = pub.stage_publication(home, root, run, host, trusted_keys)
    pin = manifest["assets"]["RELEASE.json"]
    require(pin["size"] <= 49152)
    path = pub._protected(home, home / manifest["paths"]["RELEASE.json"])
    with path.open("rb") as stream:
        data = stream.read(pin["size"] + 1)
    result = {
        "id": task["id"],
        "state": "success",
        "code": 0,
        "manifest": manifest,
        "release": base64.b64encode(data).decode("ascii"),
    }
    accept(run, result, host)
    return result


def accept(run, result, host):
    """Reconstruct every pin except the Mac-measured gzip receipt."""
    require(host == "mac")
    bounded({"result": result})
    task = assignment(run)
    if "log" in result:
        require(result["log"] == "")
        result = {key: value for key, value in result.items() if key != "log"}
    require(set(result) == {"id", "state", "code", "manifest", "release"})
    require(result["id"] == task["id"] and result["state"] == "success")
    require(type(result["code"]) is int and result["code"] == 0)
    inputs = pub.expected_inputs(run)
    name = inputs["pending_image"]["name"]
    require(len(name) <= 255)
    receipt = result["manifest"]["assets"][name]
    require(set(receipt) == {"size", "sha256"})
    pub.asset_size(receipt["size"])
    require(re.fullmatch("[0-9a-f]{64}", receipt["sha256"]))
    _, paths = pub._sources(inputs)
    paths[name] = Path("home-publication", task["output_id"], name)
    expected = seal(
        {
            "schema": 1,
            "inputs": inputs,
            "assets": {**inputs["assets"], name: receipt},
            "paths": {k: v.as_posix() for k, v in paths.items()},
        }
    )
    require(home_signing.digest(expected) == home_signing.digest(result["manifest"]))
    data = base64.b64decode(result["release"], validate=True)
    require(base64.b64encode(data).decode("ascii") == result["release"])
    require(
        inputs["assets"]["RELEASE.json"]
        == {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    )
    return deepcopy(expected), data
