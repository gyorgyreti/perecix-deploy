"""Controller-only evidence for the four independent Home workflows."""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote

from . import progress
from .base import OWNER
from .home_evidence import SOURCE_CHECKS, identity, require, seal

PATH = ".github/workflows/source.yml"
CI = ".github/workflows/ci.yml"
PINS = {
    CI: "e3ad09403c6d6076c0ca937647de36250afe0c1c",
    PATH: "0b949a45a143ff1ffeac2f69113be010e89fa367",
    ".github/verify_source.py": "a7eb94a274232812a3c7dd9f52e2142e509f25b4",
}
WORKFLOW = "actions/workflows/source.yml"


@dataclass(frozen=True)
class SourceAccess:
    """Controller-only approval. Never deserialize from a run or worker."""

    request: Callable
    main: str
    candidate: str

    def verify_main(self, repo):
        head = self.request(repo, "git/ref/heads/main")
        require(
            head["ref"] == "refs/heads/main"
            and head["object"]["type"] == "commit"
            and head["object"]["sha"] == self.main
        )

    def authorize(self, repo, sha):
        require(
            repo == "perecix-home"
            and sha == self.candidate
            and re.fullmatch("[0-9a-f]{40}", sha)
            and re.fullmatch("[0-9a-f]{40}", self.main)
        )
        # Anonymous public reads cannot establish authenticated push access.
        metadata = self.request(repo, "")
        require(
            metadata["full_name"] == OWNER + "/" + repo
            and metadata["default_branch"] == "main"
            and metadata["permissions"]["push"] is True
        )
        self.verify_main(repo)
        return self.request


def required_steps(key):
    names = ["Run actions/checkout@v4", "Verify source identity"]
    if key == "api":
        names.append("Run actions/setup-node@v4")
    names.append("Run actions/setup-python@v5")
    if key == "api":
        names.extend(["Run npm ci", "TypeScript", "Run npm run build"])
    names.append("Run python -m pip install -r requirements-dev.txt")
    if key == "api":
        return names + [
            "Run python -m playwright install --with-deps chromium",
            "E2E quick smoke",
        ]
    if key == "windows":
        return names + ["Run python -m unittest " + " ".join(SOURCE_CHECKS["windows"])]
    return names + ["Run python -m ruff check .", "Run python tests/full.py"]


def job_progress(get, path):
    """For the display only. A failed read never affects the run."""
    try:
        jobs = get(path + "/attempts/1/jobs?per_page=100")["jobs"]
        return progress.from_jobs(
            [
                {
                    "status": j["conclusion"] or j["status"],
                    "checks": [
                        {"status": c["conclusion"] or c["status"]}
                        for c in j.get("steps") or []
                    ],
                }
                for j in jobs
            ]
        )
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return None


def positive(value):
    return type(value) is int and value > 0


def contract(r, s):
    key, run, sid, sha = s["step"], r["id"], s["id"], r["sha"]
    require(
        key in SOURCE_CHECKS
        and not s["needs"]
        and not r.get("local_only")
        and r.get("mode") != "local"
    )
    inputs = {
        "run_id": run,
        "step_id": sid,
        "step": key,
        "version": r["version"],
        "sha": sha,
    }
    identity(dict(inputs, repo=r["repo"], id=sid))
    ref = f"deploy-home-source/{run}/{key}/{sid}/{sha}"
    title = f"Source {run} {sid} {key} {r['version']} {sha}"
    return inputs, ref, title


def selected_job(r, s, jobs):
    require(len(jobs) == len(SOURCE_CHECKS) == len({j["id"] for j in jobs}))
    require({j["name"] for j in jobs} == {"Source " + k for k in SOURCE_CHECKS})
    for j in jobs:
        require(
            positive(j["id"])
            and j["run_id"] == s["remote"]
            and j["run_attempt"] == 1
            and j["head_sha"] == r["sha"]
            and j["status"] == "completed"
        )
        if j["name"] != "Source " + s["step"]:
            require(j["conclusion"] == "skipped" and not j.get("steps"))
            continue
        selected = j
    return selected


def proof(r, s, jobs):
    inputs, ref, title = contract(r, s)
    require(
        s["intent"] == ref
        and s["operation"] == s["id"]
        and s["dispatch_phase"] == "confirmed"
    )
    require(
        positive(s["remote"]) and positive(s["workflow_id"]) and positive(s["attempt"])
    )
    j = selected_job(r, s, jobs)
    require(j["conclusion"] == "success")
    steps = j["steps"]
    required = required_steps(s["step"])
    require([x["name"] for x in steps if x["name"] in required] == required)
    require(
        all(x["status"] == "completed" and x["conclusion"] == "success" for x in steps)
    )
    return seal(
        {
            "inputs": inputs,
            "repo": OWNER + "/" + r["repo"],
            "event": "workflow_dispatch",
            "path": PATH,
            "workflow_id": s["workflow_id"],
            "ref": ref,
            "title": title,
            "remote": s["remote"],
            "attempt": s["attempt"],
            "run_attempt": 1,
            "pins": PINS.copy(),
            "jobs": jobs,
        }
    )


def valid(r, s):
    try:
        return (
            not s.get("uncertain")
            and s["code"] == 0
            and s["proof"] == proof(r, s, s["proof"]["jobs"])
        )
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def windows_receipt(r, s):
    from .home_evidence import hosted_windows

    require(
        s["where"] == "github"
        and s["workflow"] == "source"
        and s["step"] == "windows"
        and s["state"] == "success"
        and "evidence" not in s
        and valid(r, s)
    )
    return hosted_windows(
        dict(r, run_id=r["id"], id=s["id"], step="windows"),
        s["proof"]["manifest_sha256"],
    )


def reconcile(engine, r, s, record, submit):
    from .engine import advance, finish
    from .home_github import GitHubSource

    capability = access = engine.source_api
    restricted = type(access) is GitHubSource
    recovering = restricted and bool(s.get("intent"))
    if restricted:
        require(engine._source_allowed(r) or engine._source_readback(r, s))
        access = access.bind(engine, r, s)
    require(isinstance(access, SourceAccess))
    repo = r["repo"]
    inputs, ref, title = contract(r, s)
    full = "refs/heads/" + ref
    sha = r["sha"]
    historical = restricted and r.get("mode") == "trial" and r["state"] != "running"
    if historical:
        require(engine._source_readback(r, s))
        api = access.request
        require(api(repo, "")["full_name"] == OWNER + "/" + repo)
    else:
        api = access.authorize(repo, sha)

    def get(path):
        return api(repo, path)

    def verify_run(row):
        require(
            positive(row["id"])
            and row["workflow_id"] == s["workflow_id"]
            and row["path"] == PATH
            and row["event"] == "workflow_dispatch"
            and row["repository"]["full_name"]
            == row["head_repository"]["full_name"]
            == OWNER + "/" + repo
            and row["head_branch"] == ref
            and row["head_sha"] == sha
            and row["display_title"] == title
            and row["run_attempt"] == 1
        )

    def history():
        data = get(WORKFLOW + "/runs?branch=" + quote(ref, safe="") + "&per_page=100")
        rows = data["workflow_runs"]
        require(data["total_count"] == len(rows) <= 1)
        return rows

    def verify_ref():
        obj = get("git/ref/heads/" + ref)
        require(
            obj["ref"] == full
            and obj["object"]["type"] == "commit"
            and obj["object"]["sha"] == sha
        )

    def active():
        return r["state"] == "running"

    workflow = get(WORKFLOW)
    require(
        workflow["path"] == PATH
        and workflow["state"] == "active"
        and positive(workflow["id"])
    )
    if not s.get("intent") or s["dispatch_phase"] == "creating_ref":
        require(active())
        for path, pin in PINS.items():
            for revision in dict.fromkeys((access.main, sha)):
                blob = get(f"contents/{path}?ref={revision}")
                require(
                    blob["type"] == "file"
                    and blob["path"] == path
                    and blob["sha"] == pin
                )
        if not s.get("intent"):
            require(not get("git/matching-refs/heads/" + ref) and not history())
            with engine.lock:
                advance(r, engine.workers)
                if (
                    not active()
                    or inputs["step_id"] != s["id"]
                    or s.get("blocker") != "hosted_workflow_pending"
                    or s["state"] != "waiting"
                ):
                    return
                record(
                    intent=ref,
                    operation=s["id"],
                    workflow_id=workflow["id"],
                    workflow="source",
                    where="github",
                    command="source.yml",
                    state="running",
                    start=time.time(),
                    dispatch_phase="creating_ref",
                    blocker=None,
                )
            access.authorize(repo, sha)
            try:
                api(repo, "git/refs", "POST", ref=full, sha=sha)
            except (OSError, RuntimeError) as exc:
                raise ConnectionError("Confirm source ref before dispatch") from exc
    require(
        s["intent"] == ref
        and s["operation"] == s["id"]
        and s["workflow_id"] == workflow["id"]
    )
    verify_ref()
    if s["dispatch_phase"] == "creating_ref":
        require(not history() and active())
        if recovering:
            record(uncertain=True)
            raise ValueError("Source ref outcome unknown, dispatch withheld")
        access.authorize(repo, sha)
        try:
            submit(api, "source", ref, {"inputs": inputs})
        except (OSError, RuntimeError) as exc:
            raise ConnectionError("Confirm source dispatch before continuing") from exc
    require(s["dispatch_phase"] in ("sending", "accepted", "confirmed"))
    rows = history()
    if not rows:
        require(not s.get("remote") and time.time() - s["sent_at"] < 180)
        record(uncertain=True)
        return
    row = rows[0]
    verify_run(row)
    require(s.get("remote", row["id"]) == row["id"])
    if not s.get("remote"):
        record(
            remote=row["id"],
            dispatch_phase="confirmed",
            uncertain=False,
            url=f"https://github.com/{OWNER}/{repo}/actions/runs/{row['id']}",
        )
    path = "actions/runs/" + str(s["remote"])
    data = get(path)
    verify_run(data)
    require(data["id"] == s["remote"])
    if data["conclusion"] is None:
        require(
            data["status"]
            in ("queued", "waiting", "pending", "requested", "in_progress")
        )
        expired = time.time() - s["sent_at"] > 1800
        if not active() or expired:
            if not restricted and not s.get("cancel_sent"):
                record(cancel_sent=True)
                api(repo, path + "/cancel", "POST")
            require(not expired)
        elif shown := job_progress(get, path):
            record(progress=shown)
        return
    if not active():
        if restricted and r.get("mode") == "trial":
            # Never turn a discarded result into reusable source evidence.
            conclusion = data["conclusion"]
            require(
                data["status"] == "completed"
                and conclusion in ("success", "failure", "cancelled", "timed_out")
                and row["status"] == "completed"
                and row["conclusion"] == conclusion
            )
            result = get(path + "/attempts/1/jobs?per_page=100")
            require(result["total_count"] == len(result["jobs"]))
            job = selected_job(r, s, result["jobs"])
            require(job["conclusion"] == conclusion)
            with engine.lock:
                require(
                    engine.source_api is capability and engine._source_readback(r, s)
                )
                require(s["remote"] == data["id"] and s["intent"] == ref)
                finish(
                    s,
                    "cancelled",
                    remote_conclusion=conclusion,
                    remote_job=job["id"],
                    uncertain=False,
                    reason="result_discarded",
                )
                engine.save()
            return
        with engine.lock:
            if restricted and r.get("mode") == "release":
                require(data["status"] == "completed")
                finish(
                    s,
                    "cancelled",
                    remote_conclusion=data["conclusion"],
                    uncertain=False,
                    reason="result_discarded",
                )
                engine.save()
            else:
                finish(s, "cancelled")
        return
    if data["status"] != "completed" or data["conclusion"] != "success":
        raise ValueError(f"Source workflow did not pass: {data['conclusion']}")
    result = get(path + "/attempts/1/jobs?per_page=100")
    require(result["total_count"] == len(result["jobs"]))
    evidence = proof(r, s, result["jobs"])
    latest = history()
    require(len(latest) == 1 and latest[0]["id"] == s["remote"])
    verify_run(latest[0])
    require(latest[0]["status"] == "completed" and latest[0]["conclusion"] == "success")
    with engine.lock:
        require(active())
        if restricted:
            require(engine.source_api is capability and engine._source_allowed(r))
        finish(s, "success", code=0, proof=evidence, log=title)
        advance(r, engine.workers)
        engine.save()
