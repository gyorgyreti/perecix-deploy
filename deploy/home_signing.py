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
    pins = request(run)
    require(sign.setdefault("request", pins) == pins)
    if "binding" not in sign:
        return "awaiting_verified_statements"
    saved = sign["binding"]
    require(isinstance(saved, dict))
    require(
        saved
        == binding(pins, saved.get("controller_sha256"), saved.get("machine_sha256"))
    )
    return "awaiting_owner_signature"
