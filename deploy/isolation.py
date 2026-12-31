"""Disposable guest lifecycle. Only infrastructure failures BEFORE start may fall back."""

import errno
import ipaddress
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path

from .base import HOME
from .guest import SUITES, digest

PROVIDERS = {"windows": "hyperv", "mac": "tart"}
FLAGS = {"windows": "vm-win", "mac": "vm-osx"}


# Production must never infer permission from a config file or a worker claim.
GUEST_PROTOCOL = 0
CLEAN_OS = {
    "perecix-app": "installed_apps",
    "perecix-safe": "credential_upgrade",
    "perecix-notes": "legacy_migration",
    "perecix-capture": "screen_install",
    "perecix-scripts": "administrator_install",
}


class Unavailable(Exception):
    pass


def profile(host):
    config = HOME / "guest.json"
    if not config.is_file():
        raise Unavailable("guest_missing")
    try:
        cfg = json.loads(config.read_bytes())
        if cfg["provider"] != PROVIDERS[host] or not re.fullmatch(
            r"[a-zA-Z0-9._-]{1,64}", cfg["image"]
        ):
            raise ValueError()
        if host == "windows":
            for k in ("machine", "checkpoint"):
                cfg[k] = str(uuid.UUID(cfg[k]))
            cfg["ip"] = str(ipaddress.IPv4Address(cfg["ip"]))
            if (
                not ipaddress.ip_address(cfg["ip"]).is_private
                or ipaddress.ip_address(cfg["ip"]).is_loopback
            ):
                raise ValueError()
        if not all(
            (HOME / f).is_file() for f in ("guest_known_hosts", "guest_identity.pub")
        ) or not shutil.which("scp"):
            raise ValueError()
        if host == "mac" and (
            platform.machine() != "arm64" or not shutil.which("tart")
        ):
            raise ValueError()
        return cfg
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        raise Unavailable("guest_config") from e


def command(*args, timeout=90, cwd=None):
    return subprocess.run(
        args, cwd=cwd, capture_output=True, check=True, timeout=timeout, text=True
    ).stdout.strip()


def hyperv(cfg, op):
    return command(
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-File",
        str(Path(__file__).with_name("hyperv.ps1")),
        cfg["machine"],
        cfg["checkpoint"],
        op,
        timeout=240,
    )


def pause(stop, seconds):
    if stop.wait(seconds):
        raise InterruptedError("Cancelled")


@contextmanager
def guest_slot(stop, report):
    """Serialize diagnostic replays with the worker even across processes."""
    with (HOME / "guest.lock").open("a+b") as f:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                report("Waiting for guest slot", guest_state="waiting")
                pause(stop, 5)
        yield


@contextmanager
def machine(cfg, report, stop):
    if cfg["provider"] == "hyperv":
        while hyperv(cfg, "status") != "Off":
            report("Waiting for dedicated Hyper-V VM", guest_state="waiting")
            pause(stop, 10)
        hyperv(cfg, "boot")
        try:
            yield cfg["ip"]
        finally:
            hyperv(cfg, "reset")
    else:
        name = "perecix-test-" + uuid.uuid4().hex
        # A local, powered-off template only. Never pull an image on demand.
        while True:
            template = json.loads(
                command("tart", "get", "perecix-clean", "--format", "json")
            )
            state = template.get("State", template.get("state"))
            if state == "stopped":
                break
            if state != "running":
                raise Unavailable("guest_incompatible")
            report("Waiting for dedicated Tart VM", guest_state="waiting")
            pause(stop, 10)
        command("tart", "clone", "perecix-clean", name, timeout=300)
        try:
            with subprocess.Popen(
                ["tart", "run", "--no-graphics", "--no-clipboard", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as proc:
                try:
                    for _ in range(60):
                        if proc.poll() is not None:
                            raise Unavailable("guest_boot")
                        try:
                            ip = str(
                                ipaddress.IPv4Address(
                                    command("tart", "ip", name, timeout=5)
                                )
                            )
                            if (
                                ipaddress.ip_address(ip).is_private
                                and not ipaddress.ip_address(ip).is_loopback
                            ):
                                break
                        except (subprocess.SubprocessError, ValueError):
                            pass
                        pause(stop, 3)
                    else:
                        raise Unavailable("guest_boot")
                    yield ip
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(30)
                        except subprocess.TimeoutExpired:
                            proc.kill()
        finally:
            command("tart", "delete", name)


def transfer(ip, folder, name, send=False):
    # SFTP only. No shell, host drives, inherited SSH configuration or agent forwarding.
    remote = f"perecixtrial@{ip}:PerecixInbox/{name}"
    args = [
        "scp",
        "-F",
        os.devnull,
        "-B",
        "-q",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ForwardAgent=no",
        "-o",
        "IdentitiesOnly=yes",
        "-i",
        str(HOME / "guest_identity.pub"),
        "-o",
        "HostKeyAlias=perecix-trial",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "GlobalKnownHostsFile=" + os.devnull,
        "-o",
        'UserKnownHostsFile="' + (HOME / "guest_known_hosts").as_posix() + '"',
    ]
    command(
        *args,
        *([name, remote] if send else [remote, name]),
        timeout=600 if send else 12,
        cwd=folder,
    )


def wait_json(ip, folder, name, stop, timeout):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            transfer(ip, folder, name)
            data = (folder / name).read_bytes()
            if len(data) > 65536:
                raise ValueError("Invalid guest response")
            return json.loads(data)
        except subprocess.SubprocessError:
            pause(stop, 4)
    raise TimeoutError("Guest did not respond")


def validate(req, result):
    meta = req["input"]
    host = meta["platform"]
    checks = result.get("checks", [])
    if (
        result.get("status") != "passed"
        or result.get("boot") != req["boot"]
        or result.get("id") != req["id"]
        or result.get("sha") != meta["commit"]
        or result.get("files") != meta["files"]
        or not isinstance(checks, list)
        or [c["name"] for c in checks] != SUITES[req["repo"]][host]
        or any(
            c.get("status") != "passed" or not 0 <= c["seconds"] <= 3600 for c in checks
        )
    ):
        failed = next(
            (c["name"] for c in checks if c.get("status") != "passed"),
            "missing or incorrect evidence",
        )
        raise ValueError("Isolated trial failed: " + str(failed)[:120])
    return dict(
        suite=host + "-v1",
        provider=PROVIDERS[host],
        sha=meta["commit"],
        files=meta["files"],
        status="passed",
        checks=[{k: c[k] for k in ("name", "seconds", "status")} for c in checks],
    )


def prepare(folder, task, src, out, meta, boot):
    archive = folder / "source.zip"
    command(
        "git",
        "archive",
        "--format=zip",
        "-o",
        str(archive),
        task["sha"],
        cwd=src,
    )
    req = dict(
        id=task["id"],
        repo=task["repo"],
        boot=boot,
        input=meta,
        source=digest(archive),
    )
    with zipfile.ZipFile(folder / "request.zip", "w") as z:
        z.write(archive, "source.zip")
        z.writestr("request.json", json.dumps(req))
        for name in meta["files"]:
            if (
                not re.fullmatch(r"[a-zA-Z0-9_+.()-]+", name)
                or (out / name).is_symlink()
                or digest(out / name) != meta["files"][name]
            ):
                raise ValueError("Package changed before guest transfer")
            z.write(out / name, name)
    return req


def exercise(task, src, out, meta, stop, report):
    host = meta["platform"]
    if task["sha"] != meta["commit"] or host != task["step"]:
        raise ValueError("Guest assignment mismatch")
    cfg = profile(host)
    started = False
    begin = time.monotonic()
    try:
        with (
            guest_slot(stop, report),
            tempfile.TemporaryDirectory(dir=out.parent) as tmp,
            machine(cfg, report, stop) as ip,
        ):
            folder = Path(tmp)
            report("Starting clean guest", guest_state="starting")
            ready = wait_json(ip, folder, "ready.json", stop, 240)
            if (
                ready.get("host") != host
                or ready.get("arch", "").lower()
                != dict(mac="arm64", windows="amd64")[host]
                or ready.get("agent") != digest(Path(__file__).with_name("guest.py"))
                or ready.get("image") != cfg["image"]
                or not ready.get("tools")
                or not re.fullmatch("[a-f0-9]{32}", ready.get("boot", ""))
            ):
                raise Unavailable("guest_incompatible")
            req = prepare(folder, task, src, out, meta, ready["boot"])
            transfer(ip, folder, "request.zip", True)
            (folder / "checksum").write_text(
                digest(folder / "request.zip"), encoding="ascii"
            )
            transfer(ip, folder, "checksum", True)
            (folder / "start").touch()
            pause(stop, 0)
            report(
                "Isolated tests: " + cfg["provider"] + " / " + cfg["image"],
                guest_state="running",
            )
            started = True
            transfer(ip, folder, "start", True)
            result = wait_json(ip, folder, "result.json", stop, 3000)
            receipt = validate(req, result)
            receipt.update(
                image=cfg["image"], seconds=round(time.monotonic() - begin, 2)
            )
            return receipt
    except InterruptedError:
        raise
    except (OSError, subprocess.SubprocessError) as e:
        if started:
            raise RuntimeError(
                "Guest result uncertain. No fallback after test submission."
            ) from e
        raise Unavailable("guest_boot") from e


def capability(host):
    if not GUEST_PROTOCOL:
        return "guest_disabled"
    try:
        return "guest:" + profile(host)["provider"]
    except Unavailable as e:
        return str(e)


def verify_receipt(repo, meta):
    if "trial" not in meta:
        return True
    t = meta["trial"]
    host = meta["platform"]
    if not isinstance(t, dict) or host not in PROVIDERS:
        return False
    if t.get("provider") != PROVIDERS[host] or t.get("suite") != host + "-v1":
        return False
    try:
        req = dict(input=meta, repo=repo, id=None, boot=None)
        validate(req, t)
        return True
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def flags(repo, steps):
    result = []
    for host, flag in FLAGS.items():
        meta = steps.get(host, {}).get("artifact", {})
        if "trial" in meta:
            if not GUEST_PROTOCOL:
                raise ValueError("Guest handoff disabled")
            if meta.get("platform") != host or not verify_receipt(repo, meta):
                raise ValueError("Invalid isolated trial evidence")
            result.append(flag)
    return result


def check_handoff(run, jobs):
    """Match successful hosted jobs to the actual local handoff, including mixed fallback."""
    by_name = {}
    for job in jobs:
        if job["conclusion"] == "skipped":
            continue
        name = job["name"]
        if name in by_name:
            return "Duplicate hosted job: " + name
        by_name[name] = job
    capture = run["repo"] == "perecix-capture"
    for part, step in run["steps"].items():
        if not step.get("artifact") or step["artifact"].get("trial"):
            continue
        platform = "macos" if part == "mac" else part
        if part == "extension":
            if "extension" in by_name:
                return "Duplicate hosted Chrome test"
            receivers = [
                j
                for j in by_name.values()
                if j["conclusion"] == "success"
                for x in j.get("steps") or []
                if x["name"] == "Verify extension draft"
                and x.get("conclusion") == "success"
            ]
            if len(receivers) != 1:
                return "Missing or duplicate extension handoff"
            continue
        if part == "android":
            if any(
                k.startswith(("android (", "android-trial")) or k == "android"
                for k in by_name
            ):
                return "Duplicate hosted Android build or test"
            name = "android-sign"
            required = ["Sign verified APK"]
        elif part in PROVIDERS:
            if not capture and (platform in by_name or platform + "-tests" in by_name):
                return "Duplicate hosted desktop build: " + platform
            name = platform if capture else platform + "-trial"
            required = SUITES[run["repo"]][part]
            if capture and part == "mac":
                required = [*required, "Installer (.dmg)", "Trial start"]
        else:
            continue
        job = by_name.get(name)
        if not job or job["conclusion"] != "success":
            return "Missing successful handoff job: " + name
        passed = [
            x["name"]
            for x in job.get("steps") or []
            if x.get("conclusion") == "success"
        ]
        if capture and any(
            n in passed
            for n in (
                "Tests",
                "The app that obeys the test",
                "The app, with sample screens",
                "Installer (NSIS)",
            )
        ):
            return "Duplicate Capture build or test: " + name
        for check in ["Verify " + part + " draft", *required]:
            if passed.count(check) != 1:
                return "Missing or duplicate check: " + name + " / " + check
    return ""


def hosted_conflict(run, jobs):
    """Check actual GitHub job evidence before accepting a combined build."""
    for host in PROVIDERS:
        if not run["steps"].get(host, {}).get("artifact", {}).get("trial"):
            continue
        packaged = run["repo"] == "perecix-capture" and host == "mac"
        platform = "windows" if host == "windows" else "macos"
        # Capture's macOS signing job still verifies and launches the final DMG payload.
        expected = (
            "Verify mac draft"
            if packaged
            else f"Verify isolated {host} result and promote exact inputs"
        )
        count = 0
        for job in jobs:
            if job["conclusion"] == "skipped":
                continue
            if job["name"] in (platform, platform + "-trial") and not packaged:
                return "Duplicate hosted trial: " + job["name"]
            for step in job.get("steps") or []:
                if step.get("conclusion") == "skipped":
                    continue
                if (
                    packaged
                    and job["name"] == "macos"
                    and step["name"] in SUITES["perecix-capture"]["mac"]
                ):
                    return "Duplicate Capture guest test: " + step["name"]
                if step["name"] == expected and step.get("conclusion") == "success":
                    count += 1
        if count != 1:
            return "Missing or duplicate guest receipt: " + host
    return ""


def trial_routes(run):
    """Report observed outcomes separately from intent, including older Build jobs."""
    if run.get("repo") == "perecix-home":
        return {}
    routes = {}
    steps = run["steps"]
    build = steps["build"]
    for host in PROVIDERS:
        s = steps.get(host, {})
        trial = s.get("artifact", {}).get("trial")
        if trial:
            routes[host] = dict(where=host, **trial)
        elif s.get("guest_failed"):
            routes[host] = dict(
                where=host,
                provider=PROVIDERS[host],
                status="failed",
                reason="guest_failed",
            )
        elif s.get("state") == "running" and s.get("guest_state"):
            routes[host] = dict(
                where=host, provider=PROVIDERS[host], status=s["guest_state"]
            )
        elif run.get("local_only"):
            if s.get("guest_reason"):
                routes[host] = dict(
                    where=None, status="not_run", reason=s["guest_reason"]
                )
        else:
            platform = "macos" if host == "mac" else "windows"
            job = next(
                (
                    j
                    for j in build.get("jobs", [])
                    if j.get("name") in (platform, platform + "-trial")
                    and j["status"] != "skipped"
                ),
                None,
            )
            if job or s.get("guest_reason"):
                reason = (
                    s.get("guest_reason")
                    or s.get("reason")
                    or (CLEAN_OS[run["repo"]] if s.get("artifact") else "offline")
                )
                routes[host] = dict(
                    where="github" if job else None,
                    reason=reason,
                    status=job["status"]
                    if job
                    else ("waiting" if run["state"] == "running" else "not_run"),
                    remote=build.get("remote"),
                    job=job,
                )
        if host == "mac" and run["repo"] == "perecix-capture":
            signed = next(
                (
                    j
                    for j in build.get("jobs", [])
                    if j["name"] == "macos" and j["status"] != "skipped"
                ),
                None,
            )
            if signed:
                routes["mac-package"] = dict(
                    where="github",
                    reason="mac_package",
                    status=signed["status"],
                    remote=build.get("remote"),
                    job=signed,
                )
    for job in build.get("jobs", []):
        name = job.get("name", "")
        if job["status"] == "skipped":
            continue
        if name == "android-sign":
            reason = "android_sign"
        elif name.startswith("linux-and-missing-windows (ubuntu"):
            reason = "linux_native"
        else:
            continue
        routes[reason] = dict(
            where="github",
            reason=reason,
            status=job["status"],
            remote=build.get("remote"),
            job=job,
        )
    return routes
