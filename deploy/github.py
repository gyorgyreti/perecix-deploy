import re
import time

from . import progress
from .base import OWNER, api, clean, run, version
from .engine import finish
from .profiles import PRODUCTS, build_ref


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


def candidate(repo, branch, sha):
    from urllib.parse import quote

    if (
        not isinstance(branch, str)
        or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]{0,199}", branch)
        or branch == "main"
        or branch.startswith("deploy-")
        or any(x in (".", "..", "") for x in branch.split("/"))
    ):
        raise ValueError("Expected a development branch")
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("Invalid commit SHA")
    ref = api(repo, "git/ref/heads/" + quote(branch, safe="/"))
    if (
        ref["ref"] != "refs/heads/" + branch
        or ref["object"]["type"] != "commit"
        or ref["object"]["sha"] != sha
    ):
        raise ValueError("Candidate must match the repository branch tip")

    # A candidate may not replace the trusted workflow or worker scripts.
    def automation(rev):
        tree = api(repo, "git/trees/" + rev)
        if tree.get("truncated"):
            raise ValueError("Incomplete tree")
        return next(
            x["sha"]
            for x in tree["tree"]
            if x["path"] == ".github" and x["type"] == "tree"
        )

    if automation(sha) != automation("main"):
        raise ValueError("Review automation changes separately")
    return dict(repo=repo, sha=sha, version=version(repo, sha), pending=False)


def complete(repo, names):
    profile = PRODUCTS[repo]
    return (
        all(
            set(s["outputs"]) & names
            for s in profile["stages"].values()
            if not s.get("workflow")
        )
        and set(profile.get("extra", [])) <= names
    )


def reusable(repo, sha, old):
    # Reuse only full hosted Build evidence, never a worker's checkout or a draft.
    def tree(rev):
        return api(repo, "git/commits/" + rev)["tree"]["sha"]

    build = old["steps"]["build"]
    if (
        not old["dry"]
        or old.get("local_only")
        or old["repo"] != repo
        or old["state"] != "success"
        or build["state"] != "success"
        or any(
            old["steps"].get(k, {}).get("state") != "success"
            for k, spec in PRODUCTS[repo]["stages"].items()
            if spec.get("workflow")
        )
        or tree(sha) != tree(old["sha"])
    ):
        return False
    return verified_build(repo, old)


def verified_build(repo, old):
    build = old["steps"]["build"]
    path = "actions/runs/" + str(build["remote"])
    meta = api(repo, path)
    if not (
        meta["conclusion"] == "success"
        and meta["head_sha"] == old["sha"]
        and meta["event"] == "workflow_dispatch"
        and meta["path"] == ".github/workflows/build.yml"
        and meta["head_repository"]["full_name"] == OWNER + "/" + repo
        and meta["head_branch"] == build_ref(old)
    ):
        return False
    assets = api(repo, path + "/artifacts?per_page=100")["artifacts"]

    def required(a):
        return not a["name"].startswith(("input-", "screenshots-"))

    saved = [a for a in build["artifacts"] if required(a)]
    if (
        not any(re.fullmatch("tested-[a-f0-9]{40}", a["name"]) for a in saved)
        or len(saved) < 2
    ):
        return False
    names = {a["name"] for a in saved}
    if not complete(repo, names):
        return False
    available = {
        a["id"]: a
        for a in assets
        if not a["expired"] and a["workflow_run"]["head_sha"] == old["sha"]
    }
    return all(
        re.fullmatch(r"sha256:[a-f0-9]{64}", a.get("digest") or "")
        and a["id"] in available
        and all(available[a["id"]].get(k) == a[k] for k in ("name", "digest"))
        for a in saved
    )


def legacy_absence(engine, r, s, tag):
    """Explicitly resumed pre-journal releases only. Never replay a recorded POST."""
    from .publication import find_release

    repo, sha = r["repo"], r["sha"]
    previous = s["history"][0]
    if (
        previous.get("log")
        != "Uncertain dispatch. Reconcile GitHub ref " + tag + " before any new action."
        or previous.get("intent") != tag
        or not previous.get("uncertain")
        or any(
            x.get("dispatch_phase")
            or x.get("remote")
            or x.get("archive")
            or x.get("signed")
            or x.get("uploading")
            for x in [*s["history"], s]
        )
        or time.time() - previous["start"] < 600
    ):
        raise ValueError("No verifiable legacy release operation")
    original = engine.data["runs"].get(r.get("reused"), r)
    if (
        original["repo"] != repo
        or original["sha"] != sha
        or original["steps"]["build"]["remote"] != r["steps"]["build"]["remote"]
        or not verified_build(repo, original)
    ):
        raise ValueError("Original Build could not be verified")
    if find_release(repo, tag):
        raise ValueError("Release exists without a matching signing run")
    for query in (
        "actions/workflows/release.yml/runs?branch=" + tag,
        "actions/workflows/release.yml/runs?head_sha=" + sha,
    ):
        listing = api(repo, query)
        if listing["total_count"] != 0 or listing["workflow_runs"]:
            raise ValueError("Conflicting release workflow evidence")
    assets = api(repo, "actions/artifacts?name=signed-release&per_page=100")
    if assets["total_count"] != len(assets["artifacts"]) or any(
        x["workflow_run"]["head_sha"] == sha for x in assets["artifacts"]
    ):
        raise ValueError("Existing or incomplete signing evidence")
    if not s.get("absent_since"):
        with engine.lock:
            s.update(
                absent_since=time.time(),
                log="Checking release and signing history again",
            )
            engine.save()
        return False
    return time.time() - s["absent_since"] >= 10


def reconcile(engine, r, s):
    repo, sha = r["repo"], r["sha"]

    def record(**fields):
        with engine.lock:
            if r["state"] != "running" and not (
                repo == "perecix-home"
                and s.get("intent")
                and fields.keys()
                <= {"remote", "dispatch_phase", "url", "uncertain", "cancel_sent"}
                and fields.get("dispatch_phase") != "sending"
            ):
                raise ValueError("Run no longer active")
            s.update(fields)
            engine.save()

    def dispatch(request, workflow, ref, fields):
        record(
            operation=s["id"],
            dispatch_phase="sending",
            sent_at=time.time(),
            log="Confirming GitHub workflow",
        )
        request(
            repo,
            f"actions/workflows/{workflow}.yml/dispatches",
            "POST",
            ref=ref,
            **fields,
        )
        record(dispatch_phase="accepted")

    if repo == "perecix-home":
        from . import home_source

        return home_source.reconcile(engine, r, s, record, dispatch)

    publish = s["step"] == "publish"
    check = s.get("workflow")
    workflow = check or ("release" if publish else "build")
    ref = "v" + r["version"] if publish else build_ref(r)
    if check:
        ref = "deploy-chrome-" + s["id"]
    if r["state"] == "cancelled" and not s.get("intent"):
        with engine.lock:
            finish(s, "cancelled")
        return
    kind = "tags" if publish else "heads"
    full = f"refs/{kind}/{ref}"

    def matches():
        result = api(
            repo,
            f"actions/workflows/{workflow}.yml/runs?head_sha={sha}&event=workflow_dispatch&per_page=100",
        )
        rows = result["workflow_runs"]
        if result.get("total_count", len(rows)) != len(rows):
            raise ValueError("Incomplete workflow history")
        return [x for x in rows if x["head_branch"] == ref and x["head_sha"] == sha]

    def authorized():
        if (
            r.get("branch", "main") != "main"
            or r["dry"]
            or not r.get("approved")
            or r["steps"]["build"]["state"] != "success"
        ):
            raise ValueError("Approval required")
        if (
            api(repo, "commits/main")["sha"] != sha
            or version(repo, sha) != r["version"]
        ):
            raise ValueError("Main or approved version changed")

    def verify_ref():
        obj = api(repo, f"git/ref/{kind}/{ref}")["object"]
        if obj["type"] != "commit" or obj["sha"] != sha:
            raise ValueError("GitHub ref mismatch")

    def submit():
        fields = {}
        if publish:
            fields["inputs[build_id]"] = r["steps"]["build"]["remote"]
        elif not check:
            from .isolation import flags

            local = {
                k: r["steps"][k]["artifact"]["sha256"]
                for k in s["needs"]
                if r["steps"][k].get("artifact")
            }
            fields = {
                "inputs[local]": ",".join([*local, *flags(repo, r["steps"])]) or "none",
                **{f"inputs[{k}]": v for k, v in local.items()},
            }
        dispatch(api, workflow, ref, fields)

    if not s.get("intent"):
        if publish:
            authorized()
        existing = api(repo, f"git/matching-refs/{kind}/{ref}")
        if existing and (
            publish
            or len(existing) != 1
            or existing[0]["object"]["sha"] != sha
            or existing[0].get("ref") != full
        ):
            raise ValueError("Tag already exists" if publish else "Ref collision")
        record(
            intent=ref,
            operation=s["id"],
            dispatch_phase="creating_ref",
            log="Submitting " + ref,
        )
        if not existing:
            api(repo, "git/refs", "POST", ref=full, sha=sha)
        submit()
    elif s["intent"] != ref and s.get("operation"):
        raise ValueError("Dispatch identity changed")

    if not s.get("remote"):
        found = matches()
        phase = s.get("dispatch_phase")
        if not found and phase == "creating_ref":
            # A crash or lost response at ref creation precedes any dispatch.
            verify_ref()
            if publish:
                authorized()
            submit()
            return
        if not found and publish and s.get("reconciling") and not phase:
            # One-time migration of old records without a durable dispatch phase.
            if not legacy_absence(engine, r, s, ref):
                return
            authorized()
            verify_ref()
            found = matches()
            if not found:
                submit()
                return
        if len(found) != 1:
            if len(found) > 1 or time.time() - s.get("sent_at", s["start"]) > 180:
                with engine.lock:
                    s.update(
                        log="Workflow dispatch could not be confirmed",
                        uncertain=True,
                        publication_blocked=len(found) > 1,
                    )
                    finish(s, "failed", code=-1)
            else:
                record(uncertain=True)
            return
        if publish and s.get("reconciling"):
            authorized()
            verify_ref()
        record(
            remote=found[0]["id"],
            url=found[0]["html_url"],
            dispatch_phase="confirmed",
            uncertain=False,
            reconciling=False,
        )
    path = "actions/runs/" + str(s["remote"])
    run_data = api(repo, path)
    if run_data["head_sha"] != sha or run_data["head_branch"] != ref:
        raise ValueError("GitHub source mismatch")
    if not run_data["conclusion"] and r["state"] == "cancelled":
        if not s.get("cancel_sent"):
            with engine.lock:
                s["cancel_sent"] = True
                engine.save()
            api(repo, path + "/cancel", "POST")
        return
    if s.get("rerun") and not publish and r["state"] == "running":
        attempt = run_data.get("run_attempt", 1)
        if s["rerun"] == "request":
            with engine.lock:
                s["rerun"] = attempt
                engine.save()
            if run_data["conclusion"] in ("failure", "timed_out", "cancelled"):
                api(repo, path + "/rerun-failed-jobs", "POST")
            return
        if attempt <= s["rerun"]:
            if time.time() - s["start"] > 180:
                with engine.lock:
                    finish(
                        s,
                        "failed",
                        code=-1,
                        log="Unable to confirm GitHub retry",
                        uncertain=True,
                    )
            return
        with engine.lock:
            s.pop("rerun")
    jobs = api(repo, path + "/jobs")["jobs"]
    with engine.lock:
        engine.cloud_seen = time.time()
        s["jobs"] = [
            dict(
                name=j["name"],
                runner=j.get("runner_name") or "",
                job_id=j.get("id"),
                checks=[
                    dict(
                        name=x["name"],
                        status=x.get("conclusion") or x.get("status"),
                        start=x.get("started_at"),
                        end=x.get("completed_at"),
                    )
                    for x in j.get("steps") or []
                    if x.get("conclusion") != "skipped"
                ],
                labels=j.get("labels", []),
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
        if shown := progress.from_jobs(s["jobs"]):
            s["progress"] = shown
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
        if check:
            if not any(
                j["name"] == "chrome" and j["conclusion"] == "success" for j in jobs
            ):
                state, extra = "failed", "Missing Chrome test evidence"
            else:
                extra = "Safe Chrome integration passed"
        elif publish:
            engine.continue_publication(r, s)
            return
        else:
            assets = api(repo, path + "/artifacts?per_page=100")["artifacts"]
            valid = [
                a
                for a in assets
                if not a["expired"]
                and a.get("workflow_run", {}).get("head_sha") == sha
                and re.fullmatch("sha256:[0-9a-f]{64}", a.get("digest") or "")
            ]
            keys = {
                x["artifact"]["key"] for x in r["steps"].values() if x.get("artifact")
            }
            from .isolation import check_handoff, hosted_conflict

            conflict = hosted_conflict(r, jobs) or check_handoff(r, jobs)
            if conflict:
                state, extra = "failed", conflict
            elif not complete(repo, {a["name"] for a in valid}) or not any(
                re.fullmatch("tested-[a-f0-9]{40}", a["name"])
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
    if not publish and state == "success":
        try:
            if state == "success":
                for k in s["needs"]:
                    if not r["steps"][k].get("artifact"):
                        continue
                    tag = f"input-{s['id']}-{k}"
                    for draft in api(repo, "releases?per_page=100"):
                        if (
                            draft["draft"]
                            and draft["tag_name"] == tag
                            and draft["target_commitish"] == sha
                        ):
                            api(repo, "releases/" + str(draft["id"]), "DELETE")
            if api(repo, "git/ref/heads/" + ref)["object"]["sha"] == sha:
                api(repo, "git/refs/heads/" + ref, "DELETE")
        except Exception:
            extra += "\nTemporary branch retained: " + ref
    with engine.lock:
        s["log"] += "\n" + extra
        finish(s, state, code=0 if state == "success" else 1)
