"""Persistent release state machine. Only one controller owns the database."""

import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import uuid

from . import home_signing, home_source, isolation, network, progress
from .base import HOSTS, PRODUCTS, VERSION_FILES, api, clean, discover
from .eligibility import HOME, READ_ONLY, HomeGrant, eligible_profiles
from .home_evidence import SOURCE_CHECKS, valid_result
from .home_status import fields, public_run
from .isolation import trial_routes
from .packages import valid_manifest
from .profiles import DEPLOYABLE, capable, script
from .publication import resume_blocker


def uid():
    return uuid.uuid4().hex


def step(name, where, needs, command):
    return dict(
        id=uid(),
        step=name,
        where=where,
        needs=needs,
        command=command,
        state="waiting",
        attempt=1,
        log="",
        history=[],
    )


def plan_specs(repo, ci):
    return {
        k: spec
        for k, spec in PRODUCTS[repo]["stages"].items()
        if (spec.get("ci") if ci else not spec.get("ci_only"))
    }


def plan(repo, config, *, ci=False):
    stages = {}
    profile = PRODUCTS[repo]
    for k, spec in plan_specs(repo, ci).items():
        if "where" in spec:
            stages[k] = step(k, spec["where"], list(spec["needs"]), spec["command"])
            stages[k]["required"] = spec["required"]
            continue
        host = config.get(k, spec["hosts"][0])
        if host not in spec["hosts"] + (["github"] if "build" in profile else []):
            raise ValueError("Incompatible platform")
        stages[k] = step(
            k,
            host,
            spec["needs"],
            profile["build"] if host == "github" else script(repo, k, host),
        )
        if "required" in spec:
            stages[k]["required"] = spec["required"]
        if spec.get("workflow"):
            stages[k]["workflow"] = spec["workflow"]
            if host == "github":
                stages[k]["command"] = spec["workflow"] + ".yml"
    if ci or "publish" in stages:
        return stages
    stages["build"] = step("build", "github", list(stages), profile["build"])
    stages["publish"] = step("publish", "github", ["build"], profile["publish"])
    return stages


def finish(s, state, **data):
    s.update(data, state=state, end=time.time())


def new_run(product, config):
    mode = config.get("mode") if product["repo"] == "perecix-home" else None
    return dict(
        id=uid(),
        **({"mode": mode} if mode else {}),
        local_only=config.get("local_only") is True or mode == "local",
        repo=product["repo"],
        version=product["version"],
        sha=product["sha"],
        dry=mode != "release" and config.get("dry", True) is not False,
        state="running",
        start=time.time(),
        steps=plan(product["repo"], config, ci=mode == "ci"),
    )


def route(repo, name, workers, preferred, exclude=()):
    hosts = PRODUCTS[repo]["stages"][name]["hosts"]
    if preferred not in [*hosts, "auto", "github", None]:
        raise ValueError("Incompatible platform")
    return next(
        (
            h
            for h in sorted(hosts, key=lambda h: h != preferred)
            if h not in exclude
            and time.time() - workers.get(h, {}).get("seen", 0) < 15
            and capable(repo, name, workers[h])
        ),
        None,
    )


def home_block(r, s, reason):
    finish(s, "failed", reason=reason, code=-1)
    finish(r, "failed")


def advance_home(r, workers):
    steps = r["steps"]
    ci = r.get("mode", "ci" if "build" not in steps else "trial") == "ci"
    specs = plan_specs(r["repo"], ci)
    if steps.keys() != specs.keys():
        finish(r, "failed", reason="invalid_home_plan")
        return
    sign = steps.get("sign", {})
    release = r.get("mode") == "release" and r.get("dry") is False
    if (
        sign.keys() & {"request", "binding", "poll", "evidence"}
        or sign.get("state") == "success"
    ):
        if (
            not release
            or "request" not in sign
            or any(
                steps[k]["state"] != "success"
                for k, spec in specs.items()
                if "hosts" in spec
            )
        ):
            return home_block(r, sign, "invalid_signing_history")
    now = time.time()
    complete = True
    for name, spec in specs.items():
        s = steps[name]
        if s["step"] != name or s["needs"] != list(spec["needs"]):
            return home_block(r, s, "invalid_home_plan")
        if "hosts" not in spec:
            allowed = ("waiting", "success") if name == "sign" else ("waiting",)
            if s["state"] not in allowed or s["where"] != spec["where"]:
                return home_block(r, s, "unsupported_release_stage")
            continue
        ready = all(steps[k]["state"] == "success" for k in s["needs"])
        host = s["where"]
        if host == "github":
            if (
                name not in SOURCE_CHECKS
                or not ready
                or r.get("local_only")
                or r.get("mode") == "local"
                or not s.get("intent")
                or s.get("workflow") != "source"
            ):
                return home_block(r, s, "invalid_home_route")
            if s["state"] == "running":
                complete = False
                continue
            if (
                s["state"] != "success"
                or "evidence" in s
                or not home_source.valid(r, s)
            ):
                return home_block(r, s, "invalid_home_evidence")
            continue
        if (
            s.get("intent")
            or host not in spec["hosts"]
            or s["state"]
            not in (
                "waiting",
                "running",
                "success",
            )
        ):
            return home_block(r, s, "invalid_home_route")
        if s["state"] == "success":
            if (
                not ready
                or s.get("uncertain")
                or not valid_result(Engine.task(r, s), s, host)
            ):
                return home_block(r, s, "invalid_home_evidence")
            continue
        complete = False
        if s["state"] == "running":
            if not ready:
                return home_block(r, s, "invalid_home_dependencies")
            if now - workers.get(host, {}).get("seen", 0) >= 15:
                s.update(uncertain=True, reason="awaiting_worker")
            continue
        if not ready:
            continue
        chosen = route(r["repo"], name, workers, host, s.get("excluded", ()))
        if chosen:
            s.pop("blocker", None)
            if chosen != host:
                s.update(
                    where=chosen,
                    command=script(r["repo"], name, chosen),
                    reason="other_local",
                )
            elif s.get("reason") in ("offline", "missing_capability"):
                s.pop("reason")
            continue
        s.pop("blocker", None)
        if now - r.get("reconnected", 0) < 15 or (
            now - r["start"] < 15 and not s.get("excluded")
        ):
            continue
        reason = (
            "missing_infrastructure"
            if s.get("excluded")
            else (
                "offline"
                if now - workers.get(host, {}).get("seen", 0) >= 15
                else "missing_capability"
            )
        )
        if name == "update" and reason != "offline":
            return home_block(r, s, "isolated_kernel_required")
        if r.get("local_only") or r.get("mode") == "local":
            return home_block(r, s, reason)
        # Only independent source checks can eventually run without a cache transfer.
        if name not in SOURCE_CHECKS:
            s["blocker"] = (
                "local_cache_required"
                if name != "native"
                else "windows_runtime_required"
            )
            return home_block(r, s, reason)
        s.update(reason=reason, blocker="hosted_workflow_pending")
    if complete:
        if ci or (r["dry"] and r.get("mode") != "release"):
            finish(r, "success")
        elif release:
            try:
                r["blocker"] = home_signing.reconcile(r)
            except (KeyError, TypeError, ValueError):
                return home_block(r, sign, "invalid_signing_history")
        else:
            return home_block(r, sign, "invalid_release_mode")


TRIAL_CONSUMERS = ("native", "integration", "update")


def failed_trial(run):
    return (
        run["repo"] == HOME
        and run.get("mode") == "trial"
        and run["dry"] is True
        and run["state"] == "failed"
    )


def retry_trial_consumers(run):
    # Validate the entire fork before replacing any attempt. Producers stay pinned.
    steps = run["steps"]
    specs = plan_specs(HOME, False)
    replacements = {}
    for name, old in steps.items():
        if old["state"] in ("success", "waiting"):
            continue
        if (
            name not in TRIAL_CONSUMERS
            or old["step"] != name
            or old["where"] not in specs[name]["hosts"]
            or old["needs"] != list(specs[name]["needs"])
            or old["state"] != "failed"
            or old["attempt"] >= int(os.getenv("DEPLOY_ATTEMPTS", "3"))
            or old.get("uncertain")
            or old.get("guest_failed")
            or old.get("verifying")
            or old.get("publication_blocked")
            or old.keys() & {"intent", "remote", "evidence", "workflow", "artifact"}
            or any(steps[k]["state"] != "success" for k in old["needs"])
        ):
            raise ValueError("Unsafe retry")
        previous = {k: v for k, v in old.items() if k != "history"}
        fresh = step(name, old["where"], old["needs"], script(HOME, name, old["where"]))
        fresh.update(
            required=specs[name]["required"],
            attempt=old["attempt"] + 1,
            history=old["history"] + [previous],
        )
        replacements[name] = fresh
    # Recheck all local and hosted evidence without dispatching or changing the run.
    now = time.time()
    candidate = dict(
        run,
        state="running",
        reconnected=now,
        steps={k: dict(v) for k, v in (steps | replacements).items()},
    )
    advance_home(candidate, {})
    if candidate["state"] != "running":
        raise ValueError("Unsafe retry")
    steps.update(replacements)
    run.pop("end", None)
    run.update(state="running", start_retry=now, reconnected=now)


def home_infra(r, s, h, result, workers):
    if (
        result.get("not_started") is not True
        or result.get("uncertain")
        or result.get("guest_failed")
    ):
        s["uncertain"] = True
        return home_block(r, s, "unconfirmed_execution")
    finish(s, "infra", code=result.get("code"), reason="missing_infrastructure")
    history = s["history"] + [{k: v for k, v in s.items() if k != "history"}]
    retry = step(s["step"], h, s["needs"], s["command"])
    retry.update(
        history=history,
        attempt=s["attempt"] + 1,
        required=True,
        excluded=[*s.get("excluded", []), h],
        queued=time.time(),
    )
    s.clear()
    s.update(retry)
    advance(r, workers)


def advance(r, workers):
    steps = r["steps"]
    if r["state"] != "running":
        return
    if any(s["state"] == "failed" for s in steps.values()):
        r.update(state="failed", end=time.time())
        return
    if r["repo"] == "perecix-home":
        return advance_home(r, workers)
    for name, s in steps.items():
        if s["state"] != "waiting" or not all(
            steps[k]["state"] in ("success", "fallback", "hosted") for k in s["needs"]
        ):
            continue
        if name in steps["build"]["needs"]:
            if s["where"] == "github":
                alternate = route(r["repo"], name, workers, None, s.get("excluded", []))
                if alternate and s.get("reason") == "offline":
                    s.update(
                        where=alternate,
                        command=script(r["repo"], name, alternate),
                        reason="other_local",
                    )
                else:
                    if not s.get("workflow"):
                        finish(s, "hosted")
            elif (
                time.time() - workers.get(s["where"], {}).get("seen", 0) > 15
                or not capable(r["repo"], name, workers.get(s["where"], {}))
            ) and time.time() - r["start"] > 15:
                if s.get("cache_id"):
                    continue
                alternative = route(
                    r["repo"], name, workers, None, s.get("excluded", [])
                )
                if alternative:
                    s.update(
                        where=alternative,
                        command=script(r["repo"], name, alternative),
                        reason="other_local",
                    )
                    continue
                s["reason"] = "offline"
                if s.get("workflow") and not r.get("local_only"):
                    s.update(where="github", command=s["workflow"] + ".yml")
                    continue
                finish(
                    s,
                    "failed" if r.get("local_only") else "fallback",
                    where=s["where"]
                    if r.get("local_only")
                    else PRODUCTS[r["repo"]]["fallback"],
                    log="Offline or missing capability before assignment",
                )
        elif name == "publish":
            if r["dry"]:
                finish(s, "skipped")
                r["state"] = "success"
            elif not r.get("approved"):
                r["state"] = "approval"
    if r.get("local_only") and all(
        steps[h]["state"] == "success" for h in steps["build"]["needs"]
    ):
        for k in ("build", "publish"):
            finish(steps[k], "skipped")
        r["state"] = "success"
    if steps["publish"]["state"] == "success":
        r["state"] = "success"
    if r["state"] in ("success", "failed"):
        r["end"] = time.time()


def version_key(tag):
    return tuple(map(int, tag.lstrip("v").split("."))) if tag else ()


def mark_published(product, tag):
    if tag and version_key(tag) >= version_key(product.get("latest")):
        product.update(
            latest=tag, pending=version_key(product["version"]) > version_key(tag)
        )


class Engine:
    def __init__(
        self,
        path,
        *,
        source_api=None,
        metadata_api=None,
        publication_api=None,
        home_grant=None,
    ):
        self.home_grant = home_grant
        self.publication_api = publication_api
        self.metadata_api = metadata_api
        self.source_api = source_api
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, body TEXT)"
        )
        row = self.db.execute("SELECT body FROM state WHERE id=1").fetchone()
        self.data = json.loads(row[0]) if row else dict(runs={}, products={}, config={})
        self.workers = {}
        for run in self.data["runs"].values():
            if run["repo"] == "perecix-home" and run["state"] == "running":
                run["reconnected"] = time.time()
        self.pending = set()
        self.cloud_seen = 0
        self.errors = {}
        self.events = threading.Condition(self.lock)
        self.revision = 0

    def _metadata_head(self, run, head):
        """Discovery may catch up with our own checkpointed main update."""
        from . import home_metadata as git
        from . import home_stage

        try:
            pub = run["steps"]["publish"]
            saved = pub["metadata"]
            pin = git.Metadata(**saved["pin"])
            if not (
                self.data["runs"].get(run["id"]) is run
                and run["state"] == "running"
                and set(saved) == {"pin", "state", "intent"}
                and saved["state"] in ("pending", "unconfirmed", "verified")
                and saved["intent"] == pin.commit == head
                and pin.source == run["sha"]
            ):
                return False
            stage, _ = home_stage.accept(run, pub["stage_result"], "mac")
            return pin.stage_digest == stage["manifest_sha256"]
        except (KeyError, TypeError, ValueError, AttributeError):
            return False

    def _observe_home(self, run):
        """Read back existing intents without advancing or issuing another one."""
        from copy import deepcopy

        from . import home_github, home_release, home_stage
        from . import home_metadata as git

        if self.metadata_api is None:
            return None
        snapshot = deepcopy(run)
        pub = snapshot["steps"]["publish"]
        if snapshot["state"] == "cancelled":
            # Validate the original staging receipt against its pre-stop state.
            snapshot["state"] = "running"
            pub.pop("uncertain", None)
        try:
            meta = pub["metadata"]
            pin = git.Metadata(**meta["pin"])
            if meta["intent"] != pin.commit or meta["state"] not in (
                "pending",
                "unconfirmed",
                "verified",
            ):
                return None
            stage, data = home_stage.accept(snapshot, pub["stage_result"], "mac")
            if git.observe(self.metadata_api, snapshot, stage, data, pin) != pin.commit:
                return None
            if "publication" not in pub:
                return "metadata_verified"
            if (
                self.publication_api is home_github
                and self.metadata_api is home_github.request
            ):
                identity = home_release.build_identity(snapshot, pin, stage)
                remote = home_github.snapshot(identity["repo"], identity["tag"])
                _, status = home_release.decide(identity, remote, pub["publication"])
                return status
        except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError):
            return None

    def _eligible(self, run):
        mode = run.get("mode")
        repo = run["repo"]
        products = self.data["products"]
        if repo == HOME and mode == "release":
            grant = self.home_grant
            product = products.get(HOME, {})
            if (
                type(grant) is not HomeGrant
                or not grant.permits(run, mode)
                or product.get("repo") != HOME
                or product.get("branch", "main") != "main"
                or product.get("version") != grant.version
                or "build" not in run.get("steps", {})
                or not home_signing.authorized(run)
                or run.get("local_only") is not False
                or run["state"] == "cancelled"
            ):
                return False
            head = product.get("sha")
            return head == grant.main or self._metadata_head(run, head)
        if repo not in eligible_profiles(self.home_grant, products, mode):
            return False
        return repo != HOME or (
            run.get("branch") == "main"
            and run.get("sha") == products[HOME]["sha"]
            and run.get("version") == products[HOME]["version"]
            and run.get("dry") is (mode != "release")
            and run.get("local_only") is (mode == "local")
            and run.get("approved") is (mode == "release")
        )

    @staticmethod
    def _home_managed(run):
        return run["repo"] == HOME and run.get("mode") in ("local", "trial", "release")

    def _stop_home(self, run):
        if not self._home_managed(run) or run["state"] not in ("running", "approval"):
            return
        finish(run, "cancelled")
        for step in run["steps"].values():
            if any(
                isinstance(step.get(key), dict) and step[key].get("intent")
                for key in ("metadata", "publication")
            ):
                step.update(uncertain=True, reason="remote_status_unknown")
                run["blocker"] = "remote_status_unknown"
            elif step["state"] == "waiting":
                finish(step, "cancelled")
            elif step["state"] == "running":
                if step["where"] in HOSTS:
                    step.update(uncertain=True, reason="cancel_pending")
                else:
                    step.update(uncertain=True, reason="remote_status_unknown")
                    run["blocker"] = "remote_status_unknown"
        self.notify()

    def _drain_home(self, run, host, result):
        if result and host == "mac":
            pub = run["steps"].get("publish", {})
            job = result["id"]
            if job and (
                job in pub.get("upload_jobs", {})
                or job
                in (pub.get("stage_job"), run["steps"].get("sign", {}).get("poll"))
            ):
                return {"cancel" if result["state"] == "running" else "ack": job}
        for step in run["steps"].values():
            if result and step["id"] == result["id"]:
                if step["where"] != host or host not in HOSTS:
                    return {}
                if step.get("reason") not in (
                    "cancel_pending",
                    "worker_idle",
                    "result_discarded",
                ):
                    return {}
                if result.get("state") == "running":
                    return {"cancel": step["id"]}
                if result.get("state") not in ("success", "failed", "cancelled"):
                    return {}
                if step["state"] == "running":
                    finish(step, "cancelled", reason="result_discarded")
                    if not result.get("uncertain"):
                        step.pop("uncertain", None)
                    self.notify()
                return {"ack": step["id"]}
            if (
                not result
                and step["where"] == host
                and host in HOSTS
                and step["state"] == "running"
            ):
                finish(step, "cancelled", reason="worker_idle")
                self.notify()

    def _source_readback(self, run, step):
        from .home_github import GitHubSource
        from .home_source import contract, positive

        if not (
            type(self.source_api) is GitHubSource
            and run["repo"] == HOME
            and self.data["runs"].get(run["id"]) is run
            and run["steps"].get(step["step"]) is step
            and step["state"] == "running"
            and step["where"] == "github"
            and step.get("intent")
        ):
            return False
        if run.get("mode") == "trial":
            try:
                return (
                    run["state"] in ("failed", "cancelled")
                    and run.get("dry") is True
                    and run.get("approved") is False
                    and run.get("local_only") is False
                    and run.get("branch") == "main"
                    and step.get("workflow") == "source"
                    and step.get("operation") == step["id"]
                    and step.get("dispatch_phase") == "confirmed"
                    and positive(step.get("remote"))
                    and positive(step.get("workflow_id"))
                    and step["intent"] == contract(run, step)[1]
                )
            except (KeyError, TypeError, ValueError):
                return False
        return (
            run.get("mode") == "release"
            and self.source_api.grant.mode == "release"
            and self.source_api.grant.owner_approved is True
            and self.source_api.grant.candidate
            == self.source_api.grant.main
            == run["sha"]
            and self.source_api.grant.version == run["version"]
            and run["state"] == "cancelled"
            and step.get("dispatch_phase") in ("sending", "accepted", "confirmed")
        )

    def _source_allowed(self, run):
        from .home_github import GitHubSource

        with self.lock:
            return (
                type(self.source_api) is GitHubSource
                and self.source_api.grant is self.home_grant
                and run["repo"] == HOME
                and run.get("mode") in ("trial", "release")
                and self.data["products"].get(HOME, {}).get("sha") == run["sha"]
                and run["state"] == "running"
                and self._eligible(run)
            )

    def bind_home_statements(
        self, run_id, request_id, controller_sha256, machine_sha256
    ):
        """Internal preparation receipt only. Never accepts a signature or completes sign."""
        with self.lock:
            run = self.data["runs"][run_id]
            if (
                not self._eligible(run)
                or run["repo"] != "perecix-home"
                or run["id"] != run_id
                or run["state"] != "running"
                or run.get("mode") != "release"
                or run["dry"] is not False
            ):
                raise ValueError("Invalid signing run")
            advance(run, self.workers)
            sign = run["steps"]["sign"]
            pins = sign.get("request")
            if (
                run["state"] != "running"
                or sign["state"] != "waiting"
                or "poll" in sign
                or not pins
                or pins["request_id"] != request_id
            ):
                self.notify()
                raise ValueError("Invalid signing request")
            receipt = home_signing.binding(pins, controller_sha256, machine_sha256)
            if sign.get("binding", receipt) != receipt:
                raise ValueError("Conflicting statements")
            sign["binding"] = receipt
            run["blocker"] = home_signing.reconcile(run)
            self.notify()
            return receipt["output_id"]

    def notify(self):
        self.save()
        self.revision += 1
        self.events.notify_all()

    def released(self, product, version):
        return version_key(product.get("latest")) >= version_key(version) or any(
            old["repo"] == product["repo"]
            and not old["dry"]
            and old["version"] == version
            and (
                old["state"] == "success"
                or old["steps"].get("publish", {}).get("verifying")
            )
            for old in self.data["runs"].values()
        )

    def continue_publication(self, r, s):
        from .publication import publish, transient

        # A durable phase boundary: from here on, never dispatch or rerun a workflow.
        with self.lock:
            if not s.get("publish_only"):
                s.update(publish_only=True, publication_errors=0)
                self.notify()
        try:
            url = publish(self, r, s)
        except Exception as exc:
            with self.lock:
                s["publication_errors"] = s.get("publication_errors", 0) + 1
                s["log"] += "\n" + clean(exc)[:700]
                if transient(exc) and s["publication_errors"] < 3:
                    delay = 2 ** s["publication_errors"]
                    s.update(
                        next=time.time() + delay, network_wait=delay, api_error=True
                    )
                    s["log"] += f"\nRetrying release reconciliation in {delay}s"
                else:
                    s["publication_blocked"] = not transient(exc)
                    finish(s, "failed", code=1)
                    advance(r, self.workers)
                self.notify()
            return
        with self.lock:
            s["log"] += "\n" + url
        self.verify_publication(r, s)

    def verify_publication(self, r, s):
        # Persist the read-only phase before I/O. Restarting must never dispatch again.
        with self.lock:
            if not s.get("verifying"):
                s.update(verifying=True, checks=0)
                self.notify()
        tag = "v" + r["version"]
        try:
            release = api(r["repo"], "releases/tags/" + tag)
            if s.get("signed"):
                from .publication import missing_assets

                if release["id"] != s.get(
                    "release_id", release["id"]
                ) or missing_assets(release, tag, s["signed"]):
                    raise ValueError("Release ID or package set changed")
            if release["tag_name"] != tag or release["draft"] or release["prerelease"]:
                raise ValueError("No matching public release")
        except (
            RuntimeError,
            ValueError,
            OSError,
            subprocess.SubprocessError,
            KeyError,
            TypeError,
        ) as exc:
            with self.lock:
                s["checks"] += 1
                if network.transient(exc):
                    s["api_error"] = True
                    s["network_wait"] = 2 ** s["checks"]
                s["log"] += "\nRelease lookup: " + clean(exc)[:300]
                if s["checks"] >= 3:
                    finish(s, "failed", code=-1)
                    advance(r, self.workers)
                else:
                    s["next"] = time.time() + 2 ** s["checks"]
                self.notify()
            return
        with self.lock:
            mark_published(self.data["products"][r["repo"]], tag)
            s.pop("verifying")
            s.pop("network_wait", None)
            s.pop("api_error", None)
            finish(s, "success", code=0)
            advance(r, self.workers)
            self.notify()

    def save(self):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO state VALUES(1,?)", (json.dumps(self.data),)
            )

    def hosts(self):
        return {
            k: dict(
                **self.workers.get(k, {}),
                online=time.time() - self.workers.get(k, {}).get("seen", 0) < 15,
            )
            for k in HOSTS
        } | {
            "github": dict(
                online=time.time() - self.cloud_seen < 220,
                seen=self.cloud_seen,
                os="GitHub Actions",
                capabilities=["Build", "Release"],
                busy=any(
                    s["state"] == "running" and s["where"] == "github"
                    for r in self.data["runs"].values()
                    for s in r["steps"].values()
                ),
            )
        }

    def _home_upload(self, run, host, msg):
        from . import home_github, home_stage, home_upload

        pub = run["steps"].get("publish", {})
        jobs = pub.get("upload_jobs", {})
        result = msg.get("result")
        job = result and result["id"]
        if result and job not in jobs:
            return None
        if host != "mac" or msg.get("host") != host:
            return {} if result else None
        caps = msg["capabilities"]
        saved = pub.get("publication") or {}
        active = (
            self.publication_api is home_github
            and self.metadata_api is home_github.request
            and run["state"] == "running"
            and self.data["runs"].get(run["id"]) is run
            and run.get("blocker") == "awaiting_publication"
            and isinstance(caps, list)
            and all(cap in caps for cap in ("home", "home-stage-v1", "home-upload-v1"))
            and isinstance(saved, dict)
            and isinstance(saved.get("intent"), dict)
            and saved["intent"].get("op") == "upload"
        )
        task = None
        if active:
            try:
                home_stage.bounded(msg)
                task = home_upload.assignment(run, saved)
            except (KeyError, TypeError, ValueError, AttributeError):
                if not result:
                    return {}
        if result:
            current = task and job == task["id"] and jobs[job] == task["manifest_sha256"]
            if result.get("state") == "running" and not result.get("uncertain"):
                return {} if current else {"cancel": job}
            if jobs[job] not in ("readback_required", "uncertain"):
                outcome = "uncertain"
                if current:
                    try:
                        outcome = home_upload.accept(run, saved, result, host)
                    except (KeyError, TypeError, ValueError):
                        pass
                self._record_upload(pub, job, outcome)
            return {"ack": job}
        if task:
            if self._observe_home(run) != "unconfirmed" or not self._eligible(run):
                return None
            job = task["id"]
            if job not in jobs:
                self._record_upload(pub, job, task["manifest_sha256"])
            elif jobs[job] != task["manifest_sha256"]:
                return None
            return {"task": task} if self._eligible(run) else {}
        return None

    def _record_upload(self, pub, job, value):
        old = pub.get("upload_jobs")
        pub["upload_jobs"] = {**(old or {}), job: value}
        try:
            self.save()
        except sqlite3.Error:
            if old is None:
                pub.pop("upload_jobs")
            else:
                pub["upload_jobs"] = old
            raise

    def _home_stage(self, run, host, msg):
        from . import home_stage

        publish = run["steps"].get("publish", {})
        job = publish.get("stage_job")
        result = msg.get("result")
        if result and (not job or job != result["id"]):
            return None
        if host != "mac" or msg.get("host", host) != host:
            return {} if result else None
        if run["state"] != "running" or run.get("blocker") != "awaiting_publication":
            if result and result.get("state") == "running":
                return {"cancel": job}
            return None
        if "stage_result" in publish:
            return None  # The shared ACK path drains duplicate spool entries.
        caps = msg["capabilities"]
        if not isinstance(caps, list) or not all(
            cap in caps for cap in ("home", "home-stage-v1")
        ):
            return {} if result else None
        if not result:
            home_stage.bounded(msg)
            if "stage_job" not in publish:
                publish["stage_job"] = uid()
                publish.setdefault("start", time.time())
                try:
                    self.save()
                except sqlite3.Error:
                    publish.pop("stage_job")
                    publish.pop("start", None)
                    raise
            try:
                task = home_stage.assignment(run)
            except (KeyError, TypeError, ValueError):
                home_block(run, publish, "invalid_staging_task")
                self.notify()
                return {}
            return {"task": task} if self._eligible(run) else {}
        if result.get("state") == "running":
            return {}
        try:
            home_stage.bounded(msg)
            manifest, _ = home_stage.accept(run, result, host)
        except (KeyError, TypeError, ValueError):
            home_block(run, publish, "invalid_staging_result")
        else:
            # Keep the canonical base64 wire representation in the JSON store.
            publish["stage_result"] = {
                "id": job,
                "state": "success",
                "code": 0,
                "manifest": manifest,
                "release": result["release"],
            }
        try:
            self.notify()
        except sqlite3.Error:
            publish.pop("stage_result", None)
            raise
        return {"ack": job}

    def heartbeat(self, h, msg):
        with self.lock:
            if h == "github":
                raise ValueError("Invalid worker")
            result = msg.get("result")
            if result is not None and (
                not isinstance(result, dict) or not isinstance(result.get("id"), str)
            ):
                return {}
            self.workers[h] = dict(
                seen=time.time(),
                busy=bool(result),
                os=msg["os"],
                capabilities=msg["capabilities"],
                task=result and result["id"],
            )
            runs = []
            reply = None
            for r in self.data["runs"].values():
                if r["repo"] == HOME:
                    eligible = self._eligible(r)
                    if not eligible:
                        self._stop_home(r)
                    if self._home_managed(r) and r["state"] == "cancelled":
                        drained = self._drain_home(r, h, result)
                        if drained is not None:
                            reply = drained
                        continue
                    if not eligible:
                        continue
                runs.append(r)
            if reply is not None:
                return reply
            for r in runs:
                if r["repo"] == "perecix-home" and r["state"] == "running":
                    before = json.dumps(r)
                    advance(r, self.workers)
                    if before != json.dumps(r):
                        self.save()
            # A poll is a separate spool job. The logical stage waits across polls.
            for r in runs:
                if r["repo"] != HOME or r.get("mode") != "release":
                    continue
                if not self._eligible(r):
                    self._stop_home(r)
                    continue
                reply = self._home_upload(r, h, msg)
                if reply is not None:
                    return reply
                reply = self._home_stage(r, h, msg)
                if reply is not None:
                    return reply
                if r["state"] != "running":
                    continue
                sign = r["steps"].get("sign", {})
                if sign.get("state") != "waiting" or "request" not in sign:
                    continue
                if result and result["id"] == sign.get("poll") and "poll" in sign:
                    if h != "mac":
                        return {}
                    if result["state"] == "running":
                        return {}
                    sign.pop("poll")
                    try:
                        bound = "binding" in sign
                        if home_signing.accept(r, result):
                            sign.pop("next_poll", None)
                            finish(sign, "success", code=0)
                        elif bound:
                            sign["next_poll"] = time.time() + 30
                        advance(r, self.workers)
                    except (KeyError, TypeError, ValueError):
                        home_block(r, sign, "invalid_signing_result")
                    self.notify()
                    return {"ack": result["id"]}
                if (
                    not result
                    and h == "mac"
                    and "home-sign-v1" in msg["capabilities"]
                    and time.time() >= sign.get("next_poll", 0)
                ):
                    sign.setdefault("poll", uid())
                    sign.setdefault("start", time.time())
                    self.save()
                    try:
                        task = home_signing.assignment(r)
                        return {"task": task} if self._eligible(r) else {}
                    except ValueError:
                        home_block(r, sign, "oversized_signing_task")
                        self.notify()
                        return {}
            for r in runs:
                s = next(
                    (
                        x
                        for x in r["steps"].values()
                        if x["where"] == h and x["state"] == "running"
                    ),
                    None,
                )
                if not s or s["where"] != h or s["state"] != "running":
                    continue
                if not result:
                    if r["state"] == "cancelled":
                        finish(s, "cancelled")
                        self.save()
                        return {}
                    if r["repo"] == "perecix-home" and (
                        r["state"] != "running"
                        or not capable(r["repo"], s["step"], self.workers[h])
                    ):
                        return {}
                    if r["repo"] == HOME and not self._eligible(r):
                        self._stop_home(r)
                        return {}
                    return {"task": self.task(r, s)}
                if s["id"] != result["id"]:
                    continue
                if r["state"] == "cancelled" and result["state"] == "running":
                    return {"cancel": s["id"]}
                if r["repo"] == "perecix-home":
                    if s.get("reason") == "awaiting_worker":
                        s.pop("reason")
                        s.pop("uncertain", None)
                    if result.get("uncertain"):
                        s["uncertain"] = True
                s["log"] = clean(result.get("log", ""))
                progress.read(s, s["log"], self.data["runs"].values(), r["repo"])
                s["network_wait"] = result.get("network_wait", 0)
                if result.get("cache_sha"):
                    s["cache_sha"] = result["cache_sha"]
                if result.get("api_error"):
                    s["api_error"] = True
                if result.get("guest_state") in (
                    "waiting",
                    "starting",
                    "running",
                    "passed",
                ):
                    s["guest_state"] = result["guest_state"]
                state = result["state"]
                if state == "running":
                    self.save()
                    return {}
                if r["state"] == "cancelled":
                    state = "cancelled"
                elif (
                    state == "infra"
                    and r["repo"] == "perecix-home"
                    and r["state"] == "running"
                ):
                    home_infra(r, s, h, result, self.workers)
                    self.save()
                    return {"ack": result["id"]}
                elif state == "infra" and r["repo"] != "perecix-home":
                    excluded = s.setdefault("excluded", [])
                    excluded.append(h)
                    alt = route(r["repo"], s["step"], self.workers, None, excluded)
                    if alt:
                        s["history"].append(
                            {k: v for k, v in s.items() if k != "history"}
                        )
                        s.update(
                            id=uid(),
                            where=alt,
                            command=script(r["repo"], s["step"], alt),
                            reason="fetch",
                            state="waiting",
                            attempt=s["attempt"] + 1,
                        )
                        s.pop("start", None)
                        progress.clear(s)
                        self.save()
                        return {"ack": result["id"]}
                    s["reason"] = "fetch"
                    state = "failed" if r.get("local_only") else "fallback"
                    if state == "fallback":
                        s["where"] = PRODUCTS[r["repo"]]["fallback"]
                        if s.get("workflow"):
                            s.update(
                                command=s["workflow"] + ".yml",
                                state="waiting",
                                id=uid(),
                            )
                            s.pop("start", None)
                            self.save()
                            return {"ack": result["id"]}
                elif state == "success" and r["repo"] == "perecix-home":
                    # A dispatched sibling may finish after a trial failure. Its
                    # result cannot reopen the run or authorize further work.
                    late = (
                        failed_trial(r)
                        and s["step"] in TRIAL_CONSUMERS
                        and h in PRODUCTS[HOME]["stages"][s["step"]]["hosts"]
                        and r["steps"][s["step"]] is s
                        and not s.get("intent")
                        and "evidence" not in s
                        and any(
                            r["steps"][name]["state"] == "failed"
                            for name in TRIAL_CONSUMERS
                        )
                        and all(r["steps"][k]["state"] == "success" for k in s["needs"])
                    )
                    if (
                        (r["state"] == "running" or late)
                        and not s.get("uncertain")
                        and not result.get("guest_failed")
                        and not {"proof", "remote", "workflow"} & result.keys()
                        and valid_result(self.task(r, s), result, h)
                    ):
                        s["evidence"] = result["evidence"]
                    else:
                        state = "failed"
                        s["log"] = "Invalid Home evidence"
                elif state == "success" and s.get("workflow"):
                    if result.get("tested") != r["sha"] or result.get("code") != 0:
                        state = "failed"
                        s["log"] = "Missing Chrome test evidence"
                elif state == "success":
                    a = result.get("artifact", {})
                    if (
                        not re.fullmatch("[a-f0-9]{40}", a.get("key", ""))
                        or a.get("commit") != r["sha"]
                        or a.get("platform") != s["step"]
                        or ("trial" in a and not isolation.GUEST_PROTOCOL)
                        or not valid_manifest(r["repo"], a)
                        or not re.fullmatch("[a-f0-9]{64}", a.get("sha256", ""))
                        or any(
                            q.get("artifact", {}).get("key", a.get("key"))
                            != a.get("key")
                            for q in r["steps"].values()
                        )
                    ):
                        state = "failed"
                        s["log"] = "Artifact identity mismatch"
                    else:
                        s["artifact"] = a
                        if s["step"] in HOSTS and "trial" not in a:
                            s["guest_reason"] = result.get(
                                "guest_reason", isolation.CLEAN_OS[r["repo"]]
                            )
                else:
                    state = "failed"
                if result.get("guest_failed"):
                    s.update(guest_failed=True, uncertain=True)
                finish(s, state, code=result.get("code"))
                if r["repo"] == "perecix-home" and state == "failed":
                    r.update(state="failed", end=time.time())
                self.save()
                return {"ack": s["id"]}
            if result:
                return {"ack": result["id"]}
            for r in runs:
                if r["state"] != "running":
                    continue
                s = next(
                    (
                        x
                        for x in r["steps"].values()
                        if x["where"] == h
                        and x["state"] == "waiting"
                        and (
                            r["repo"] != "perecix-home"
                            or h not in x.get("excluded", [])
                        )
                        and (
                            not x.get("cache_id")
                            or "resume-handoff-v1" in msg["capabilities"]
                        )
                        and capable(r["repo"], x["step"], self.workers[h])
                        and all(r["steps"][p]["state"] == "success" for p in x["needs"])
                    ),
                    None,
                )
                if (
                    r["state"] == "running"
                    and (r["repo"] != HOME or self._eligible(r))
                    and not r.get("reuse_pending")
                    and s
                    and s["where"] == h
                    and s["state"] == "waiting"
                ):
                    if r["repo"] != "perecix-home":
                        s["command"] = s["command"].split(" ")[0] + (
                            " --prepare + node test/extension.mjs"
                            if h == "windows" and s["step"] == "extension"
                            else ""
                            if s.get("workflow")
                            else " --no-hand"
                        )
                    s.update(state="running", start=time.time())
                    if s.get("cache_id"):
                        s["command"] = "Verify and transfer cached packages"
                    self.save()
                    if r["repo"] == HOME and not self._eligible(r):
                        self._stop_home(r)
                        return {}
                    return {"task": self.task(r, s)}
            return {}

    @staticmethod
    def task(r, s):
        task = {k: r[k] for k in ("repo", "sha", "dry", "version")} | dict(
            id=s["id"],
            guest_protocol=isolation.GUEST_PROTOCOL,
            **{k: s[k] for k in ("cache_id", "cache_sha", "cache_key") if k in s},
            step=s["step"],
            local_only=r.get("local_only", False),
        )

        if "build" in r["steps"]:
            task["batch"] = r["steps"]["build"]["id"]
        if r["repo"] == "perecix-home":
            task["run_id"] = r["id"]
            if s["step"] in ("arm64", "build", "integration", "update", "native"):
                mac = r["steps"]["mac"]
                task.update(web_id=mac["id"], web=mac.get("evidence"))
            if s["step"] in ("integration", "update", "native"):
                build = r["steps"]["build"]
                task.update(build_id=build["id"], build=build.get("evidence"))
                if s["step"] == "integration":
                    win = r["steps"]["windows"]
                    task["windows_id"] = win["id"]
                    if win["where"] == "github":
                        task["windows_hosted"] = home_source.windows_receipt(r, win)
                    else:
                        task["windows"] = win.get("evidence")
            if s["step"] in ("build", "integration", "update", "native"):
                arm = r["steps"]["arm64"]
                task.update(payload_id=arm["id"], payload=arm.get("evidence"))
        return task

    def _products(self):
        products = dict(self.data["products"])
        product = products.get(HOME, {"repo": HOME})
        modes = [
            mode
            for mode in ("local", "trial", "release")
            if HOME in eligible_profiles(self.home_grant, products, mode)
            and (
                mode != "release"
                or (
                    product.get("pending")
                    and not self.released(product, product["version"])
                )
            )
        ]
        mac = self.hosts()["mac"]
        products[HOME] = fields(product, "repo version latest pending sha seen") | {
            "eligible_modes": modes,
            "read_only": not modes,
            "guest_ready": mac["online"] and capable(HOME, "update", mac),
        }
        return products

    def call(self, op, a, web=False):
        if a.get("repo") not in DEPLOYABLE and op in (
            "verify_candidate",
            "configure",
        ):
            raise ValueError("Read-only repository / Csak olvasható tároló")
        candidate_product = None
        if op == "verify_candidate":
            from .github import candidate

            candidate_product = candidate(a["repo"], a["branch"], a["commit_sha"])
        if op == "wait_for_deploy":
            deadline = time.monotonic() + max(0, min(60, int(a.get("timeout", 45))))
            while time.monotonic() < deadline:
                status = self.call("get_deploy_status", a)
                if status["state"] != "running":
                    return status
                time.sleep(0.5)
            return self.call("get_deploy_status", a)
        with self.lock:
            runs = self.data["runs"]
            products = self.data["products"]
            repo = a.get("repo")
            if op == "snapshot" and web:
                return json.loads(
                    json.dumps(
                        {
                            "products": self._products(),
                            "config": {
                                k: v
                                for k, v in self.data["config"].items()
                                if k != HOME
                            },
                            "runs": {
                                k: public_run(r) if r["repo"] == HOME else r
                                for k, r in runs.items()
                            },
                            "trial_routes": {
                                k: trial_routes(r) for k, r in runs.items()
                            },
                            "server_time": time.time(),
                            "workers": self.hosts(),
                            "profiles": PRODUCTS,
                            "publication_blocks": {
                                x["id"]: resume_blocker(self.data, x)
                                for x in runs.values()
                                if x["repo"] != HOME
                                and x["steps"].get("publish", {}).get("state")
                                == "failed"
                            },
                            "max_attempts": int(os.getenv("DEPLOY_ATTEMPTS", "3")),
                            "errors": {
                                k: v for k, v in self.errors.items() if k != HOME
                            },
                            "problems": {
                                x["id"]: {}
                                if x["repo"] == HOME
                                else {
                                    k: network.problem(v) for k, v in x["steps"].items()
                                }
                                for x in runs.values()
                            },
                        }
                    )
                )
            if op == "list_workers":
                return self.hosts()
            if op == "list_repositories":
                return list(self._products().values())
            if op == "list_releases":
                return [self.summary(r) for r in runs.values() if r["repo"] == repo][
                    -30:
                ]
            if op in (
                "get_release_plan",
                "start_deploy",
                "configure",
                "verify_candidate",
            ):
                config = a.get("configuration", {})
                if not isinstance(config, dict):
                    raise ValueError("Invalid configuration")
                profiles = eligible_profiles(
                    self.home_grant,
                    products,
                    config.get("mode"),
                    preview=op == "get_release_plan",
                )
                if repo not in profiles:
                    raise ValueError(READ_ONLY)
                if repo == HOME and (
                    set(a) - {"repo", "commit_sha", "configuration", "request_id"}
                    or set(config) - {"mode", "version"}
                ):
                    raise ValueError(READ_ONLY)
                if repo == HOME and repo not in products:
                    raise ValueError(READ_ONLY)
                p = candidate_product or products[repo]
                if p["sha"] != a["commit_sha"]:
                    raise ValueError("Only discovered main revisions are accepted")
                defaults = {} if repo == HOME else self.data["config"].get(repo, {})
                cfg = defaults | config
                mode = cfg.pop("mode", None)
                expected = cfg.pop("version", None)
                if mode is None:
                    if cfg.get("dry", True) is not True:
                        raise ValueError(
                            "Choose mode=release explicitly with the exact version"
                        )
                    mode = "local" if cfg.get("local_only") is True else "trial"
                elif "dry" in cfg or "local_only" in cfg:
                    raise ValueError("Conflicting modes")
                ci = (
                    mode == "ci" and repo == "perecix-home" and op == "get_release_plan"
                )
                if not ci and mode not in ("local", "trial", "release"):
                    raise ValueError("Unknown mode")
                if expected is not None and expected != p["version"]:
                    raise ValueError("Version mismatch")
                if mode == "release" and (
                    candidate_product or expected != p["version"]
                ):
                    raise ValueError("Release requires main and an exact version")
                cfg.update(dry=mode != "release", local_only=mode == "local")
                specs = plan_specs(repo, ci)
                specs = {k: v for k, v in specs.items() if "hosts" in v}
                if set(cfg) - set(specs) - {"dry", "local_only"}:
                    raise ValueError("Unknown configuration")
                reasons = {}
                for k, spec in specs.items():
                    pref = cfg.get(k)
                    if pref == "auto" and len(spec["hosts"]) == 1:
                        raise ValueError("Incompatible platform")
                    host = route(repo, k, self.workers, pref)
                    if op == "configure":
                        if pref in ("auto", "github"):
                            cfg.pop(k)
                        continue
                    if host:
                        cfg[k] = host
                        if pref in HOSTS and host != pref:
                            reasons[k] = "other_local"
                    elif "fallback" not in PRODUCTS[repo]:
                        # A read-only plan can describe a required, offline host.
                        cfg[k] = spec["hosts"][0]
                        reasons[k] = "offline"
                    elif mode == "local":
                        raise ValueError("Local trial needs an available worker: " + k)
                    else:
                        cfg[k] = "github"
                        reasons[k] = "offline"
                steps = plan(repo, cfg, ci=ci)
                for k, v in reasons.items():
                    steps[k]["reason"] = v
                if op == "get_release_plan":
                    if repo == HOME:
                        info = self._products()[HOME]
                        for item in steps.values():
                            item.update(
                                eligible_modes=info["eligible_modes"],
                                can_start=mode in info["eligible_modes"],
                                guest_ready=info["guest_ready"],
                            )
                    return steps
                if op == "configure" and web:
                    self.data["config"][repo] = {
                        k: v for k, v in cfg.items() if k in specs
                    }
                    self.save()
                    return steps
                if op not in ("start_deploy", "verify_candidate"):
                    raise PermissionError()
                r = new_run(p, cfg)
                r["steps"] = steps
                for item in steps.values():
                    item["queued"] = r["start"]
                r.update(
                    routing=2,
                    mode=mode,
                    branch=a["branch"] if candidate_product else "main",
                    approved=mode == "release",
                )
                if r["local_only"] and (
                    not r["dry"]
                    or not PRODUCTS[repo]["local"]
                    or any(
                        s["where"] == "github" for k, s in steps.items() if k in specs
                    )
                ):
                    raise ValueError(
                        "Local trial requires capable local workers for every platform"
                    )
                if repo == HOME and mode == "release":
                    if set(a) != {"repo", "commit_sha", "configuration"}:
                        raise ValueError(READ_ONLY)
                    r["request_id"] = "release"
                if repo == HOME and not self._eligible(r):
                    raise ValueError(READ_ONLY)
                request_id = a.get("request_id", "default") if r["dry"] else "release"
                if not isinstance(request_id, str) or not re.fullmatch(
                    "[a-zA-Z0-9_-]{1,64}", request_id
                ):
                    raise ValueError("Invalid request id")
                r["request_id"] = request_id
                for old in reversed(list(runs.values())):
                    if old["repo"] != repo:
                        continue
                    if (
                        old["sha"] == r["sha"]
                        and old.get("branch", "main") == r["branch"]
                        and old["dry"] == r["dry"]
                        and old.get("local_only", False) == r["local_only"]
                        and (
                            old.get("request_id", "default" if r["dry"] else "release")
                            == request_id
                            or old["state"] in ("running", "approval")
                        )
                    ):
                        if repo == HOME and not self._eligible(old):
                            raise ValueError(READ_ONLY)
                        return {"run_id": old["id"]}
                    if (
                        repo == HOME
                        and mode == "release"
                        and not old["dry"]
                        and old["version"] == r["version"]
                    ):
                        raise ValueError(READ_ONLY)
                    if old["state"] in ("running", "approval") or any(
                        s["state"] == "running" for s in old["steps"].values()
                    ):
                        raise ValueError("Already active")
                if not r["dry"] and (
                    not p["pending"] or self.released(p, r["version"])
                ):
                    raise ValueError(
                        "Version already published or awaiting confirmation"
                    )
                if repo != HOME and mode != "local":
                    sources = [
                        x["id"]
                        for x in reversed(list(runs.values()))
                        if x["repo"] == repo
                        and x["dry"]
                        and not x.get("local_only")
                        and not x.get("reused")
                        and (
                            isolation.GUEST_PROTOCOL
                            or not any(
                                s.get("artifact", {}).get("trial")
                                for s in x["steps"].values()
                            )
                        )
                        and x["version"] == r["version"]
                        and x["state"] == "success"
                        and x["steps"]["build"].get("artifacts")
                    ]
                    if sources:
                        r["reuse_pending"] = sources[0]
                        r["reuse_sources"] = sources
                runs[r["id"]] = r
                self.notify()
                return {"run_id": r["id"]}
            r = runs[a["run_id"]]
            if op == "cancel_deploy" and self._home_managed(r):
                if set(a) != {"run_id"} or r["id"] != a["run_id"]:
                    raise ValueError(READ_ONLY)
                self._stop_home(r)
                return self.summary(r)
            if op in ("approve", "retry_step", "cancel_deploy"):
                if not self._eligible(r):
                    raise ValueError(READ_ONLY)
                if r["repo"] == HOME:
                    allowed = {"run_id", "step_id"} if op == "retry_step" else {"run_id"}
                    if op == "approve" or set(a) != allowed:
                        raise ValueError(READ_ONLY)
                    if op == "retry_step":
                        item = r["steps"].get(a["step_id"], {})
                        if (
                            item.get("where") not in HOSTS
                            or item.get("step") != a["step_id"]
                            or item.get("intent")
                            or item.get("verifying")
                            or a["step_id"] in ("sign", "publish")
                        ):
                            raise ValueError("Unsafe retry")
            steps = r["steps"]
            if op == "get_deploy_status":
                return self.summary(r)
            if op == "get_failed_steps":
                return [k for k, s in steps.items() if s["state"] == "failed"]
            if op == "cancel_deploy":
                if r["state"] not in ("running", "approval"):
                    return self.summary(r)
                if steps.get("publish", {}).get("state") == "running":
                    raise ValueError("Publication already authorized and submitted")
                r.update(state="cancelled", end=time.time())
                for s in steps.values():
                    if s["state"] == "waiting":
                        finish(s, "cancelled")
            elif (
                op == "approve"
                and web
                and r["state"] == "approval"
                and a.get("confirm") == "v" + r["version"]
            ):
                if products[r["repo"]]["sha"] != r["sha"]:
                    raise ValueError("Refresh main before publication")
                if self.released(products[r["repo"]], r["version"]):
                    raise ValueError("Version already published")
                r.update(approved=True, state="running")
            elif op in ("retry_step", "get_error_log"):
                s = steps[a["step_id"]]
                if op == "get_error_log":
                    if r["repo"] == HOME:
                        return public_run(r)["steps"][a["step_id"]]
                    return dict(
                        repo=r["repo"],
                        run_id=r["id"],
                        step_id=s["step"],
                        where=s["where"],
                        sha=r["sha"],
                        command=s["command"],
                        problem=network.problem(s),
                        code=s.get("code"),
                        log=s["log"][-1800:],
                    )
                if (
                    s["state"] == "failed"
                    and r["state"] == "failed"
                    and s["where"] == "github"
                    and s.get("intent")
                    and not s.get("publish_only")
                    and not s.get("verifying")
                    and not s.get("publication_blocked")
                    and (
                        s.get("api_error")
                        and s.get("remote")
                        or s["step"] != "publish"
                        and s.get("uncertain")
                        and not s.get("remote")
                    )
                ):
                    if (
                        s["step"] == "publish"
                        and resume_blocker(self.data, r)
                        or s["attempt"] >= int(os.getenv("DEPLOY_ATTEMPTS", "3"))
                        or any(
                            x["repo"] == r["repo"]
                            and (
                                x["state"] in ("running", "approval")
                                or any(
                                    y["state"] == "running" for y in x["steps"].values()
                                )
                            )
                            for x in runs.values()
                        )
                    ):
                        raise ValueError("Unsafe retry")
                    s["history"].append({k: v for k, v in s.items() if k != "history"})
                    for key in (
                        "end",
                        "code",
                        "network_errors",
                        "api_error",
                        "network_wait",
                    ):
                        s.pop(key, None)
                    s.update(
                        state="running",
                        start=time.time(),
                        next=0,
                        attempt=s["attempt"] + 1,
                        log="Checking existing workflow",
                    )
                    r.pop("end", None)
                    r.update(state="running", start_retry=time.time())
                    self.notify()
                    return self.summary(r)
                if s["step"] == "publish" and not s.get("verifying"):
                    if (
                        r["state"] == "running"
                        and s.get("publish_only")
                        and s["state"] == "running"
                    ):
                        return self.summary(r)
                    reason = resume_blocker(self.data, r)
                    if reason:
                        raise ValueError(
                            "Cannot resume publication: "
                            + reason
                            + "; "
                            + s["log"][-220:]
                        )
                    if s.get("uncertain") and not s.get("remote"):
                        s["history"].append(
                            {k: v for k, v in s.items() if k != "history"}
                        )
                        s.update(
                            state="running",
                            reconciling=True,
                            next=0,
                            start=time.time(),
                            attempt=s["attempt"] + 1,
                            log="Reconciling release tag and workflow",
                        )
                        for k in (
                            "end",
                            "code",
                            "api_error",
                            "network_wait",
                            "network_errors",
                        ):
                            s.pop(k, None)
                        r.pop("end", None)
                        r.update(state="running", start_retry=time.time())
                        self.notify()
                        return self.summary(r)
                    s["history"].append({k: v for k, v in s.items() if k != "history"})
                    s.update(
                        state="running",
                        publish_only=True,
                        publication_errors=0,
                        next=0,
                        attempt=s["attempt"] + 1,
                        start=time.time(),
                        log="Rechecking original build and signed release; no workflow dispatch",
                    )
                    for key in ("code", "end"):
                        s.pop(key, None)
                    r.pop("end", None)
                    r.update(state="running", start_retry=time.time())
                    self.notify()
                    return self.summary(r)
                if (
                    s.get("verifying")
                    and s["state"] == "failed"
                    and r["state"] == "failed"
                ):
                    s.update(state="running", checks=0, next=0)
                    s.pop("end", None)
                    s.pop("code", None)
                    r.pop("end", None)
                    r.update(state="running")
                    self.notify()
                    return self.summary(r)
                if not r["dry"] and self.released(products[r["repo"]], r["version"]):
                    raise ValueError("Version already published")
                if (
                    r["state"] != "failed"
                    or s.get("uncertain")
                    or s.get("publication_blocked")
                    or s["state"] != "failed"
                    or s["attempt"] >= int(os.getenv("DEPLOY_ATTEMPTS", "3"))
                    or any(x["state"] == "running" for x in steps.values())
                    or s["step"] == "publish"
                ):
                    raise ValueError("Unsafe retry")
                if any(
                    x != r
                    and x["repo"] == r["repo"]
                    and x["state"] in ("running", "approval")
                    for x in runs.values()
                ):
                    raise ValueError("Conflicting run")
                if failed_trial(r) and s["step"] in TRIAL_CONSUMERS:
                    retry_trial_consumers(r)
                    self.notify()
                    return self.summary(r)
                if network.interrupted_handoff(s):
                    pinned = s.get("cache_sha") or a.get("manifest_sha256", "")
                    if not re.fullmatch("[a-f0-9]{64}", pinned):
                        raise ValueError("Verified manifest SHA-256 required")
                    key = next(
                        (
                            x["artifact"]["key"]
                            for x in steps.values()
                            if x.get("artifact")
                        ),
                        None,
                    )
                    if not key and not s.get("cache_sha"):
                        raise ValueError("Missing independent content key")
                    s.update(
                        cache_id=s.get("cache_id", s["id"]),
                        cache_sha=pinned,
                        cache_key=key,
                    )
                previous = {k: v for k, v in s.items() if k != "history"}
                s["history"].append(previous)
                for key in (
                    "end",
                    "start",
                    "remote",
                    "intent",
                    "code",
                    "phase",
                    "next",
                    "jobs",
                    "guest_state",
                    "api_error",
                    "network_wait",
                    "guest_reason",
                    *progress.KEYS,
                ):
                    s.pop(key, None)
                s.update(id=uid(), attempt=s["attempt"] + 1, state="waiting", log="")
                if s["step"] == "build":
                    # Local drafts are bound to this ID and may already have been consumed.
                    s["id"] = previous["id"]
                    if previous.get("remote"):
                        s.update(
                            remote=previous["remote"],
                            intent=previous["intent"],
                            rerun="request",
                        )
                r.pop("end", None)
                r.update(state="running", start_retry=time.time())
            else:
                raise ValueError("Unavailable action")
            self.notify()
            return self.summary(r)

    def summary(self, r):
        if r["repo"] == HOME:
            view = public_run(r)
            steps = view.pop("steps")
            return view | dict(
                run_id=view["id"],
                commit_sha=view["sha"],
                steps={k: s["state"] for k, s in steps.items()},
                locations={k: s["where"] for k, s in steps.items()},
                measurements=steps,
                **fields(
                    self._products()[HOME], "eligible_modes read_only guest_ready"
                ),
            )
        return dict(
            run_id=r["id"],
            repo=r["repo"],
            version=r["version"],
            commit_sha=r["sha"],
            mode=r.get("mode"),
            **({"blocker": r["blocker"]} if r.get("blocker") else {}),
            branch=r.get("branch", "main"),
            reused=r.get("reused"),
            verifying=bool(r["steps"].get("publish", {}).get("verifying")),
            state=r["state"],
            dry=r["dry"],
            trial_routes=trial_routes(r),
            problems={k: network.problem(s) for k, s in r["steps"].items()},
            publication_block=resume_blocker(self.data, r)
            if r["steps"].get("publish", {}).get("state") == "failed"
            else None,
            measurements={
                k: dict(
                    where=s["where"],
                    network_wait=s.get("network_wait", 0),
                    operation=s.get("operation") or s.get("cache_id") or s["id"],
                    error_source="github_api" if network.problem(s) else None,
                    execution_host="controller"
                    if network.problem(s)
                    and s["where"] == "github"
                    and (
                        not s.get("remote")
                        or s.get("publish_only")
                        or s.get("verifying")
                    )
                    else s["where"],
                    reason=s.get("reason"),
                    **({"blocker": s["blocker"]} if s.get("blocker") else {}),
                    seconds=round(s.get("end", time.time()) - s["start"], 2)
                    if s.get("start")
                    else 0,
                    wait=round(
                        s.get("start", s.get("end", time.time())) - s["queued"], 2
                    )
                    if s.get("queued")
                    else None,
                    jobs=s.get("jobs", []),
                    progress=s.get("progress"),
                    trial=s.get("artifact", {}).get("trial"),
                    guest_reason=s.get("guest_reason"),
                    guest_failed=s.get("guest_failed", False),
                )
                for k, s in r["steps"].items()
            },
            locations={k: s["where"] for k, s in r["steps"].items()},
            artifacts={
                k: s["artifact"] for k, s in r["steps"].items() if "artifact" in s
            },
            steps={k: s["state"] for k, s in r["steps"].items()},
        )

    def scan(self):
        while True:
            for repo in VERSION_FILES:
                try:
                    p = discover(repo)
                    with self.lock:
                        # A scan started before publication may return a stale release list.
                        mark_published(
                            p, self.data["products"].get(repo, {}).get("latest")
                        )
                        self.data["products"][repo] = p
                        self.errors.pop(repo, None)
                        self.cloud_seen = time.time()
                        self.save()
                except Exception as e:
                    with self.lock:
                        self.errors[repo] = clean(e)[:250]
            time.sleep(120)

    def check_reuse(self, r):
        with network.observe(
            lambda delay: self.network_status(r["steps"]["build"], delay)
        ):
            self._check_reuse(r)

    def _check_reuse(self, r):
        from .github import reusable

        try:
            old = next(
                (
                    x
                    for sid in r.get("reuse_sources", [r["reuse_pending"]])
                    if reusable(r["repo"], r["sha"], (x := self.data["runs"][sid]))
                ),
                None,
            )
        except Exception as exc:
            with self.lock:
                r["reuse_checks"] = r.get("reuse_checks", 0) + 1
                b = r["steps"]["build"]
                b["log"] = clean(exc)
                if r["reuse_checks"] >= 3:
                    finish(b, "failed", code=-1, uncertain=True)
                    r.pop("reuse_pending", None)
                    advance(r, self.workers)
                else:
                    r["reuse_after"] = time.time() + 15
                self.pending.discard(r["id"])
                self.save()
            return
        with self.lock:
            if old and r["state"] == "running":
                r["reused"] = old["id"]
                for k, s in r["steps"].items():
                    if k == "publish":
                        continue
                    src = old["steps"][k]
                    for field in (
                        "remote",
                        "artifacts",
                        "url",
                        "artifact",
                        "jobs",
                        "guest_reason",
                        "reason",
                    ):
                        if field in src:
                            s[field] = src[field]
                    s["where"] = src["where"]
                    finish(
                        s,
                        src["state"],
                        code=0,
                        log="Verified identical tree and Build artifacts: "
                        + old["sha"],
                    )
            r.pop("reuse_pending", None)
            self.pending.discard(r["id"])
            self.save()

    def _home_metadata(self, run_id, run):
        """One Controller tick under the Engine lock. No default transport."""
        from copy import deepcopy
        from dataclasses import asdict

        from . import home_metadata as git
        from . import home_stage
        from .home_evidence import require

        publish = run["steps"].get("publish", {})
        if run["state"] != "running" or not publish.keys() & {
            "stage_result",
            "metadata",
            "publication",
        }:
            return

        snapshot = deepcopy(run)

        def unchanged():
            require(self.data["runs"].get(run_id) is run and snapshot == run)
            if not self._eligible(run):
                self._stop_home(run)
                raise OSError("Authorization expired")

        def request(repo, path, method="GET", **body):
            from . import home_github

            unchanged()
            if method != "GET" and self.metadata_api is home_github.request:
                body["before_write"] = unchanged
            try:
                return self.metadata_api(repo, path, method, **body)
            except RuntimeError as error:
                raise OSError("Metadata transport failed") from error

        try:
            require(run_id == run["id"] and run["blocker"] == "awaiting_publication")
            stage, data = home_stage.accept(snapshot, publish["stage_result"], "mac")
            args = request, snapshot, stage, data
            if "publication" in publish:
                require(publish["metadata"]["state"] == "verified")
                require(type(publish["publication"]) is dict)
            if "metadata" not in publish:
                pin = git.prepare(*args)
                unchanged()
                publish["metadata"] = {"pin": asdict(pin), "state": "prepared"}
                try:
                    self.save()
                except sqlite3.Error:
                    publish.pop("metadata")
                    raise
                return

            saved = publish["metadata"]
            pin = git.Metadata(**saved["pin"])
            phase = saved["state"]
            if phase == "prepared":
                require(set(saved) == {"pin", "state"})
                saved.update(state="pending", intent=pin.commit)
                snapshot["steps"]["publish"]["metadata"] = deepcopy(saved)
                self.save()
                unchanged()
                head = git.advance(*args, pin)
            else:
                require(set(saved) == {"pin", "state", "intent"})
                require(saved["intent"] == pin.commit)
                require(phase in ("pending", "unconfirmed", "verified"))
                if phase == "verified":
                    require(
                        pin.source == run["sha"]
                        and pin.stage_digest == stage["manifest_sha256"]
                    )
                    if self.publication_api is not None:
                        self._home_publication(run, snapshot, pin, unchanged)
                    else:
                        require(git.observe(*args, pin) == pin.commit)
                    return
                head = git.observe(*args, pin)
            unchanged()
            saved["state"] = "verified" if head == pin.commit else "unconfirmed"
        except (OSError, git.Unconfirmed):
            # Unattached preparation can restart. A submitted intent can only poll.
            if run == snapshot and "metadata" in publish:
                publish["metadata"]["state"] = "unconfirmed"
        except (KeyError, TypeError, ValueError, AttributeError):
            if run["state"] == "running":
                home_block(run, publish, "invalid_home_metadata")

    def _home_publication(self, run, snapshot, pin, unchanged):
        from copy import deepcopy

        from . import home_github as github
        from . import home_metadata as git
        from . import home_release, home_stage
        from .home_evidence import require

        publish = run["steps"]["publish"]
        saved = publish.get("publication")

        def observe():
            unchanged()
            require(
                self.publication_api is github and self.metadata_api is github.request
            )
            stage, data = home_stage.accept(snapshot, publish["stage_result"], "mac")
            expected = home_release.build_identity(snapshot, pin, stage)
            require(
                git.observe(github.request, snapshot, stage, data, pin) == pin.commit
            )
            remote = github.snapshot(expected["repo"], expected["tag"])
            unchanged()
            return expected, remote, None

        def checkpoint(old, new):
            unchanged()
            require(old == publish.get("publication"))
            publish["publication"] = new
            snapshot["steps"]["publish"]["publication"] = deepcopy(new)
            try:
                self.save()
            except sqlite3.Error:
                if old is None:
                    publish.pop("publication")
                else:
                    publish["publication"] = old
                raise
            return True

        try:
            state, status = home_release._one(
                observe, snapshot, pin, saved, checkpoint, github.WRITER, before_write=unchanged
            )
            unchanged()
            if status == "success":
                publish["publication"] = state
                finish(publish, "success")
                run.pop("blocker", None)
                finish(run, "success")
                product = self.data["products"].get(run["repo"])
                if product and product.get("version"):
                    mark_published(product, state["identity"]["tag"])
        except (OSError, RuntimeError):
            # Keep any durable intent. Only a complete observation can advance it.
            return
        except (KeyError, TypeError, ValueError, AttributeError):
            if run["state"] == "running":
                home_block(run, publish, "invalid_home_publication")

    def tick(self):
        with self.lock:
            before = json.dumps(self.data)
            for run_id, r in self.data["runs"].items():
                if r["repo"] == "perecix-home":
                    if not self._eligible(r) or (
                        r.get("mode") == "trial" and r["state"] in ("failed", "cancelled")
                    ):
                        self._stop_home(r)
                        if r["state"] == "cancelled" and r.get("mode") == "release":
                            pub = r["steps"]["publish"]
                            if (
                                pub.get("uncertain")
                                and self.metadata_api is not None
                                and pub.get("readback") in (None, "unconfirmed")
                                and time.time() >= pub.get("next_read", 0)
                            ):
                                pub["readback"] = self._observe_home(r)
                                pub["next_read"] = time.time() + 30
                        for k, step in r["steps"].items():
                            if k in SOURCE_CHECKS and self._source_readback(r, step):
                                self.schedule_remote(r, step)
                        continue
                    if self._home_managed(r) and r["state"] == "cancelled":
                        continue
                    advance(r, self.workers)
                    if r.get("mode") == "release" and self.metadata_api is not None:
                        self._home_metadata(run_id, r)
                    if self.source_api is not None and self._source_allowed(r):
                        for k, s in r["steps"].items():
                            if k not in SOURCE_CHECKS:
                                continue
                            queued = (
                                r["state"] == "running"
                                and s["state"] == "waiting"
                                and s.get("blocker") == "hosted_workflow_pending"
                            )
                            polling = (
                                s["where"] == "github"
                                and s["state"] == "running"
                                and s.get("intent")
                            )
                            if queued or polling:
                                self.schedule_remote(r, s)
                    continue
                if r.get("reuse_pending") and r["state"] == "running":
                    if r["id"] not in self.pending and time.time() >= r.get(
                        "reuse_after", 0
                    ):
                        self.pending.add(r["id"])
                        threading.Thread(
                            target=self.check_reuse, args=(r,), daemon=True
                        ).start()
                    continue
                advance(r, self.workers)
                for k, s in r["steps"].items():
                    if k not in ("build", "publish") and not (
                        s.get("workflow") and s["where"] == "github"
                    ):
                        continue
                    if (
                        s["state"] == "waiting"
                        and r["state"] == "running"
                        and all(
                            r["steps"][p]["state"] in ("success", "fallback", "hosted")
                            for p in s["needs"]
                        )
                        and (k != "publish" or r.get("approved"))
                    ):
                        s.update(state="running", start=time.time())
                        self.save()
                    if s["state"] == "running":
                        self.schedule_remote(r, s)
            if json.dumps(self.data) != before:
                self.save()

    def schedule_remote(self, r, s):
        if s["id"] not in self.pending and time.time() > s.get("next", 0):
            self.pending.add(s["id"])
            operation = s["id"]

            def poll():
                with self.lock:
                    if s["id"] != operation:
                        self.pending.discard(operation)
                        return
                self.remote(r, s)

            threading.Thread(target=poll, args=(), daemon=True).start()

    def network_status(self, s, delay):
        with self.lock:
            if delay:
                s.update(network_wait=delay)
            else:
                s.pop("network_wait", None)
            self.notify()

    def remote(self, r, s):
        with network.observe(lambda delay: self.network_status(s, delay)):
            self._remote(r, s)

    def _remote(self, r, s):
        from .github import reconcile

        operation = s["id"]
        try:
            if r["repo"] == "perecix-home":
                if not self._source_allowed(r) and not self._source_readback(r, s):
                    return
                reconcile(self, r, s)
            elif s.get("verifying"):
                self.verify_publication(r, s)
            elif s.get("publish_only"):
                self.continue_publication(r, s)
            else:
                reconcile(self, r, s)
            with self.lock:
                s.pop("network_errors", None)
                if not s.get("publish_only") and not s.get("verifying"):
                    s.pop("network_wait", None)
                    s.pop("api_error", None)
        except Exception as e:
            with self.lock:
                if (
                    r["repo"] == "perecix-home"
                    and not s.get("intent")
                    and (
                        operation != s["id"]
                        or s["state"] != "waiting"
                        or s.get("blocker") != "hosted_workflow_pending"
                    )
                ):
                    return
                if self._home_managed(r) and (
                    not self._eligible(r)
                    or r["state"] == "cancelled"
                    or (r.get("mode") == "trial" and r["state"] == "failed")
                ):
                    self._stop_home(r)
                    return
                s["log"] = clean(e)
                s["api_error"] = network.transient(e)
                if s.get("intent") and not s.get("remote"):
                    s["uncertain"] = True
                s["network_errors"] = s.get("network_errors", 0) + 1
                if s["api_error"] and s["network_errors"] < 3:
                    s["network_wait"] = 10
                else:
                    if not s["api_error"]:
                        s["publication_blocked"] = True
                    finish(s, "failed", code=-1)
                    advance(r, self.workers)
                self.notify()
        finally:
            with self.lock:
                self.pending.discard(operation)
                if not s.get("verifying") and not s.get("publish_only"):
                    s["next"] = time.time() + 10
                self.save()
