"""Public Home signing identities. No signing authority or filesystem access."""

import hashlib
import json
import re

from .home_evidence import require


def digest(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def request(run):
    steps = run["steps"]
    build = steps["build"]["evidence"]
    proofs = {
        name: stage["proof" if stage["where"] == "github" else "evidence"][
            "manifest_sha256"
        ]
        for name, stage in steps.items()
        if name not in ("sign", "publish")
    }
    body = {
        "schema": 1,
        "repo": run["repo"],
        "sha": run["sha"],
        "version": run["version"],
        "run_id": run["id"],
        "producer_id": build["producer_id"],
        "manifest_sha256": build["manifest_sha256"],
        "proofs": proofs,
    }
    return dict(body, request_id=digest(body))


def binding(pins, controller_sha256, machine_sha256):
    """Hashes of the exact UTF-8 statements returned by release_artifacts."""
    for value in (controller_sha256, machine_sha256):
        require(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value))
    body = {
        "request_id": pins["request_id"],
        "controller_sha256": controller_sha256,
        "machine_sha256": machine_sha256,
    }
    return dict(body, output_id=digest(body))


def reconcile(run):
    """Called only after validating every local and hosted predecessor."""
    sign = run["steps"]["sign"]
    require(authorized(run))
    require((sign["state"] == "success") == ("evidence" in sign))
    if sign["state"] == "success":
        require("request" in sign and "binding" in sign and "poll" not in sign)
    pins = request(run)
    require(digest(sign.setdefault("request", pins)) == digest(pins))
    if "poll" in sign:
        require(re.fullmatch("[a-f0-9]{32}", sign["poll"]))
    if "next_poll" in sign:
        require(type(sign["next_poll"]) in (int, float) and "binding" in sign)
    if "binding" not in sign:
        return "awaiting_verified_statements"
    saved = sign["binding"]
    require(isinstance(saved, dict))
    require(
        saved
        == binding(pins, saved.get("controller_sha256"), saved.get("machine_sha256"))
    )
    if sign["state"] == "success":
        verify_receipt(run, sign["evidence"])
        return "awaiting_publication"
    return "awaiting_owner_signature"


def authorized(run):
    return (
        run["repo"] == "perecix-home"
        and run.get("approved") is True
        and run.get("branch") == "main"
        and run.get("request_id") == "release"
        and run.get("mode") == "release"
        and run.get("dry") is False
        and not run.get("local_only")
        and run["steps"]["build"]["where"] == "mac"
    )


def verify_receipt(run, evidence):
    from .home_evidence import seal

    steps = run["steps"]
    files = evidence["files"]
    update = f"perecix-home-{run['version']}-linux-arm64.update"
    require(set(files) == {"RELEASE.json", "perecix-home-linux-arm64.json", update})
    payload = steps["build"]["evidence"]["files"]["data/boot/payload.tar.gz"]["size"]
    for name, item in files.items():
        require(set(item) == {"size", "sha256"})
        require(re.fullmatch("[a-f0-9]{64}", item["sha256"]))
        base = payload + len(b"perecix-home update 1\n") + 7 if name == update else 0
        require(type(item["size"]) is int and base < item["size"] <= base + 262144)
    expected = seal(dict(schema=1, **steps["sign"]["binding"], files=files))
    require(digest(expected) == digest(evidence))


def assignment(run):
    """Send only manifests needed for local replay and pins for other checks."""
    snapshot = {
        k: run[k]
        for k in (
            "repo",
            "id",
            "sha",
            "version",
            "approved",
            "branch",
            "request_id",
            "mode",
            "dry",
        )
    }
    snapshot["steps"] = stages = {}
    for name, step in run["steps"].items():
        stage = stages[name] = {k: step[k] for k in ("id", "step", "where", "state")}
        if name == "sign":
            stage["request"] = step["request"]
            if "binding" in step:
                stage["binding"] = step["binding"]
        elif name in ("mac", "arm64", "build"):
            stage["evidence"] = step["evidence"]
        elif name != "publish":
            key = "proof" if step["where"] == "github" else "evidence"
            stage[key] = {"manifest_sha256": step[key]["manifest_sha256"]}
    task = dict(
        repo=run["repo"],
        sha=run["sha"],
        version=run["version"],
        step="sign",
        id=run["steps"]["sign"]["poll"],
        snapshot=snapshot,
    )
    encoded = json.dumps(task).encode()
    require(len(encoded) < 63000)
    return json.loads(encoded)


def accept(run, result):
    sign = run["steps"]["sign"]
    require(set(result) <= {"state", "code", "binding", "id", "log", "evidence"})
    require(
        type(result["code"]) is int
        and result["code"] == 0
        and result["state"] == "success"
    )
    saved = result["binding"]
    require(
        saved
        == binding(sign["request"], saved["controller_sha256"], saved["machine_sha256"])
    )
    if "binding" not in sign:
        require("evidence" not in result)
        sign["binding"] = saved
    else:
        require(saved == sign["binding"])
        if "evidence" in result:
            verify_receipt(run, result["evidence"])
            sign["evidence"] = result["evidence"]
            return True
    return False


def companion(run, files):
    """Match Home verifier receipts to an already validated Controller run."""
    from .engine import Engine
    from .home import RUNTIMES
    from .home_evidence import validate

    build = run["steps"]["build"]
    sign = run["steps"]["sign"]
    require(build["state"] == sign["state"] == "success")
    validate(Engine.task(run, build), build["evidence"])
    require(reconcile(run) == "awaiting_publication")
    source = build["evidence"]["files"]
    expected = {
        "RELEASE.json": sign["evidence"]["files"]["RELEASE.json"],
        "app.tar.gz": source["data/controller/app.tar.gz"],
        **{
            f"{p}-runtime.tar.gz": source[f"data/controller/{p}/runtime.tar.gz"]
            for p in RUNTIMES
        },
    }
    require(digest(files) == digest(expected))
    return dict(
        sha=run["sha"],
        version=run["version"],
        manifest_sha256=build["evidence"]["manifest_sha256"],
        output_id=sign["binding"]["output_id"],
        files=files,
    )
