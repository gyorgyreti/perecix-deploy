import re
import time

from .base import OWNER, api, clean, run, version
from .engine import finish


def diagnosis(raw):
    # Buffered stdout can arrive after the traceback. Prioritize error context.
    rows = raw.splitlines()
    hits = [
        i
        for i, line in enumerate(rows)
        if re.search(
            r"(?i)(?:\w*error:|exception:|panic[k]?ed at|failed assertion|^error\[)",
            line,
        )
        and "Process completed with exit code" not in line
    ]
    if not hits:
        return clean(raw)[-1750:]
    index = hits[-1]
    return clean("\n".join(rows[max(0, index - 7) : index + 1]))[-1750:]


def failure_log(repo, remote):
    return diagnosis(
        run("gh", "run", "view", str(remote), "-R", OWNER + "/" + repo, "--log-failed")
    )


def no_runner(jobs):
    failed = [j for j in jobs if j["conclusion"] not in ("success", "skipped")]
    return bool(failed) and all(
        j["conclusion"] in ("failure", "cancelled", "timed_out")
        and not j.get("steps")
        and not j.get("runner_name")
        for j in failed
    )


def reconcile(engine, r, s):
    repo, sha = r["repo"], r["sha"]
    publish = s["step"] == "publish"
    workflow = "release" if publish else "build"
    ref = "v" + r["version"] if publish else "deploy-" + s["id"]
    if r["state"] == "cancelled" and not s.get("intent"):
        with engine.lock:
            finish(s, "cancelled")
        return
    if not s.get("intent"):
        if publish:
            if (
                r["dry"]
                or not r.get("approved")
                or r["steps"]["build"]["state"] != "success"
            ):
                raise ValueError("Approval required")
            if api(repo, "commits/main")["sha"] != sha:
                raise ValueError(
                    "Main changed before approval. Review the newer version."
                )
            if version(repo, sha) != r["version"]:
                raise ValueError("Version mismatch")
            if api(repo, f"git/matching-refs/tags/{ref}"):
                raise ValueError("Tag already exists")
        else:
            existing = api(repo, "git/matching-refs/heads/" + ref)
            if not existing:
                api(repo, "git/refs", "POST", ref="refs/heads/" + ref, sha=sha)
            elif len(existing) != 1 or existing[0]["object"]["sha"] != sha:
                raise ValueError("Ref collision")
        with engine.lock:
            if r["state"] != "running":
                finish(s, "cancelled")
                return
            s.update(intent=ref, log="Submitting " + ref)
            engine.save()
        if publish:
            api(repo, "git/refs", "POST", ref="refs/tags/" + ref, sha=sha)
        else:
            api(repo, "actions/workflows/build.yml/dispatches", "POST", ref=ref)
    if not s.get("remote"):
        matches = api(
            repo,
            f"actions/workflows/{workflow}.yml/runs?head_sha={sha}&event="
            + ("push" if publish else "workflow_dispatch"),
        )["workflow_runs"]
        matches = [
            x for x in matches if x["head_branch"] == ref and x["head_sha"] == sha
        ]
        if len(matches) != 1:
            if len(matches) > 1 or time.time() - s["start"] > 180:
                with engine.lock:
                    s["log"] = (
                        "Uncertain dispatch. Reconcile GitHub ref "
                        + ref
                        + " before any new action."
                    )
                    s["uncertain"] = True
                    finish(s, "failed", code=-1)
            return
        with engine.lock:
            s.update(remote=matches[0]["id"], url=matches[0]["html_url"])
            engine.save()
    path = "actions/runs/" + str(s["remote"])
    run_data = api(repo, path)
    if run_data["head_sha"] != sha or run_data["head_branch"] != ref:
        raise ValueError("GitHub source mismatch")
    if not run_data["conclusion"] and r["state"] == "cancelled":
        api(repo, path + "/cancel", "POST")
        return
    jobs = api(repo, path + "/jobs")["jobs"]
    with engine.lock:
        engine.cloud_seen = time.time()
        s["jobs"] = [
            dict(
                name=j["name"],
                status=j["conclusion"] or j["status"],
                phase=next(
                    (
                        x["name"]
                        for x in (j.get("steps") or [])
                        if x["status"] == "in_progress"
                    ),
                    "",
                ),
                start=j["started_at"],
                end=j["completed_at"],
            )
            for j in jobs
        ]
        s["log"] = "\n".join(
            f"{j['name']} {j['status']} {j['phase']}" for j in s["jobs"]
        )
    if not run_data["conclusion"]:
        return
    # Retry only runner starvation. Persist the attempt before making the request.
    attempt = run_data.get("run_attempt", 1)
    if (
        not publish
        and run_data["conclusion"] in ("failure", "timed_out")
        and r["state"] == "running"
        and attempt <= 3
        and no_runner(jobs)
    ):
        with engine.lock:
            retries = s.setdefault("runner_retries", {})
            token = f"{s['remote']}-{attempt}"
            if token in retries:
                if time.time() - retries[token]["time"] < 120:
                    return
            else:
                retries[token] = {"time": time.time(), "jobs": s["jobs"]}
                engine.save()
                token = None
        if token is None:
            api(repo, path + "/rerun-failed-jobs", "POST")
            return
    state = "success" if run_data["conclusion"] == "success" else "failed"
    if r["state"] == "cancelled":
        state = "cancelled"
    extra = ""
    if state == "success":
        if publish:
            rel = api(repo, "releases/tags/" + ref)
            if (
                rel["draft"]
                or not rel["assets"]
                or api(repo, "git/ref/tags/" + ref)["object"]["sha"] != sha
            ):
                state, extra = "failed", "Publication mismatch"
            else:
                extra = rel["html_url"]
        else:
            assets = api(repo, path + "/artifacts?per_page=100")["artifacts"]
            valid = [
                a
                for a in assets
                if not a["expired"] and a.get("workflow_run", {}).get("head_sha") == sha
            ]
            keys = {
                x["artifact"]["key"] for x in r["steps"].values() if x.get("artifact")
            }
            if not any(
                a["name"].startswith("tested-")
                and (not keys or a["name"] == "tested-" + next(iter(keys)))
                for a in valid
            ):
                state, extra = "failed", "No matching tested artifact"
            else:
                extra = ", ".join(a["name"] for a in valid)
                with engine.lock:
                    s["artifacts"] = [
                        dict(name=a["name"], id=a["id"], digest=a.get("digest"))
                        for a in valid
                    ]
    elif state == "failed":
        try:
            extra = failure_log(repo, s["remote"])
        except Exception:
            extra = "See GitHub checks"
    if not publish:
        try:
            if api(repo, "git/ref/heads/" + ref)["object"]["sha"] == sha:
                api(repo, "git/refs/heads/" + ref, "DELETE")
        except Exception:
            extra += "\nTemporary branch retained: " + ref
    with engine.lock:
        s["log"] += "\n" + extra
        finish(s, state, code=0 if state == "success" else 1)
