"""Public Home history. Never serialize worker payloads or authorization records."""

import time

from .eligibility import HOME
from .profiles import PRODUCTS


def fields(item, names):
    return {key: item[key] for key in names.split() if key in item}


def public_run(run):
    result = fields(
        run,
        "id repo version sha dry state start end mode branch local_only blocker reason",
    )
    result["steps"] = {}
    now = run.get("end", time.time())
    for name, step in run["steps"].items():
        if name not in PRODUCTS[HOME]["stages"]:
            continue
        view = fields(
            step,
            "step where state attempt queued start end reason blocker uncertain required progress",
        )
        view["needs"] = list(PRODUCTS[HOME]["stages"][name]["needs"])
        view.update(
            log="",
            command="",
            jobs=[],
            history=[
                fields(old, "attempt state start end where")
                for old in step.get("history", [])
            ],
        )
        start = step.get("start")
        end = step.get("end", now)
        host = step["where"]
        if name == "sign" or (
            name == "publish"
            and not any(k in step for k in ("metadata", "publication"))
            and step["state"] != "success"
        ):
            host = "mac"
        view["execution_host"] = host if start or step["state"] == "success" else None
        if view["execution_host"]:
            view["where"] = host
        view["seconds"] = round(end - start, 2) if start else 0
        view["wait"] = (
            round((start or end) - step["queued"], 2) if step.get("queued") else None
        )
        view["proof_status"] = (
            "recorded"
            if any(step.get(k) for k in ("proof", "evidence", "stage_result"))
            else "missing"
            if step["state"] == "failed"
            else "pending"
        )
        if step.get("guest_state") in ("waiting", "starting", "running", "passed"):
            view["guest_state"] = step["guest_state"]
        result["steps"][name] = view
    return result
