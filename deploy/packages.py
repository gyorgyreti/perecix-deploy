"""Verify isolated desktop and emulator outputs before private draft handoff."""

import fnmatch
import hashlib
import json
import os
import re
import shutil

from .base import HOME, OWNER, api, run
from . import isolation
from .isolation import FLAGS, Unavailable, exercise, verify_receipt
from .profiles import PRODUCTS, build_root, chrome_path, script


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def emulator_evidence(tests):
    return (
        isinstance(tests, list)
        and bool(tests)
        and all(isinstance(t, str) and t.strip() for t in tests)
        and len(set(tests)) == len(tests)
    )


def collect(task, source, out, key):
    repo, k = task["repo"], task["step"]
    raw = json.loads((source / "ready.json").read_bytes())
    if raw["commit"] != task["sha"]:
        raise ValueError("Wrong installer revision")
    out.mkdir()
    files = {}
    for pattern in PRODUCTS[repo]["stages"][k]["files"]:
        matches = list(source.glob(pattern))
        if len(matches) != 1:
            raise ValueError("Expected one " + pattern)
        f = matches[0]
        if (
            f.is_symlink()
            or not f.is_file()
            or not f.stat().st_size
            or not re.fullmatch(r"[a-zA-Z0-9_+.() -]+", f.name)
        ):
            raise ValueError("Invalid package")
        target = out / f.name.replace(" ", ".")
        shutil.copyfile(f, target)
        files[target.name] = digest(target)
    info = dict(commit=task["sha"], key=key, platform=k, files=files)
    if k == "android":
        tests = raw["android"]
        if not emulator_evidence(tests):
            raise ValueError("No emulator test evidence")
        info["android"] = tests
    (out / "ready.json").write_text(json.dumps(info, sort_keys=True), encoding="utf8")
    return info


def valid_manifest(repo, info):
    manifest = dict(info)
    sha = manifest.pop("sha256", None)
    if sha != hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest():
        return False
    files = info.get("files", {})
    patterns = PRODUCTS[repo]["stages"][info["platform"]]["files"]
    return (
        verify_receipt(repo, info)
        and isinstance(files, dict)
        and len(files) == len(patterns)
        and all(re.fullmatch(r"[a-zA-Z0-9_+.()-]+", f) for f in files)
        and all(any(fnmatch.fnmatchcase(f, p) for f in files) for p in patterns)
        and all(
            isinstance(d, str) and re.fullmatch("[a-f0-9]{64}", d)
            for d in files.values()
        )
        and (info["platform"] != "android" or emulator_evidence(info.get("android")))
    )


def handoff(task, out, info):
    repo = task["repo"]
    tag = "input-" + task["batch"] + "-" + task["step"]
    expected = {**info["files"], "ready.json": digest(out / "ready.json")}

    def drafts():
        return [r for r in api(repo, "releases?per_page=100") if r["tag_name"] == tag]

    journal = out.parent / (tag + ".handoff")
    marker = json.dumps(dict(commit=task["sha"], files=expected), sort_keys=True)

    def remaining(rows):
        if (
            len(rows) != 1
            or not rows[0]["draft"]
            or rows[0]["target_commitish"] != task["sha"]
        ):
            raise ValueError("Draft conflict")
        missing = set(expected)
        for x in rows[0]["assets"]:
            name = x["name"]
            if (
                name not in missing
                or x["state"] != "uploaded"
                or x.get("digest") != "sha256:" + expected[name]
            ):
                raise ValueError("Draft conflict")
            missing.remove(name)
        if missing and "ready.json" not in missing:
            raise ValueError("Partial draft with a committed manifest")
        return missing

    def gh(*args):
        run("gh", "release", *args, "--repo", OWNER + "/" + repo, cwd=out, timeout=900)

    from .network import transient

    rows = drafts()
    if rows:
        missing = remaining(rows)
        if not missing:
            return
        if not journal.is_file() or journal.read_text() != marker:
            raise ValueError("Unrecognized partial draft")
    else:
        if journal.exists():
            raise ValueError("Unconfirmed draft creation; cannot safely repeat")
        with journal.open("x") as f:
            f.write(marker)
        try:
            gh(
                "create",
                tag,
                "--draft",
                "--target",
                task["sha"],
                "--title",
                "Temporary build inputs",
                "--notes",
                "Consumed by Build",
            )
            missing = set(expected)
        except Exception as exc:
            if not transient(exc):
                raise
            rows = drafts()
            if not rows:
                raise
            missing = remaining(rows)
    for group in (list(info["files"]), ["ready.json"]):
        names = [name for name in group if name in missing]
        if names:
            try:
                gh("upload", tag, *names)
            except Exception as exc:
                if not transient(exc):
                    raise
                missing = remaining(drafts())
                if missing.intersection(names):
                    raise
    if remaining(drafts()):
        raise ValueError("Draft digest mismatch")


def resume_handoff(task, host, stop, report):
    prior = task["cache_id"]
    if (
        not re.fullmatch("[a-f0-9]{32}", prior)
        or task["step"] != host
        and task["step"] not in ("android", "extension")
    ):
        raise ValueError("Invalid cached assignment")
    out = HOME / "work" / ("profile-" + prior) / "packages"
    source = HOME / "work" / prior
    manifest = out / "ready.json"
    if out.resolve() != out or manifest.is_symlink() or source.resolve() != source:
        raise ValueError("Unsafe package path")
    sha = digest(manifest)
    info = json.loads(manifest.read_bytes())
    if (
        sha != task["cache_sha"]
        or not valid_manifest(task["repo"], {**info, "sha256": sha})
        or info["commit"] != task["sha"]
        or info["platform"] != task["step"]
        or info.get("trial")
        or (task["cache_key"] and info["key"] != task["cache_key"])
        or run("git", "rev-parse", "HEAD", cwd=source) != task["sha"]
        or any(
            (out / n).is_symlink() or digest(out / n) != d
            for n, d in info["files"].items()
        )
    ):
        raise ValueError("Cached package identity mismatch")
    if stop.is_set():
        return dict(state="cancelled")
    report("Verified cached packages without rebuilding", cache_sha=sha)
    handoff(task, out, info)
    return dict(state="success", code=0, artifact={**info, "sha256": sha})


def check_extension(path, home, env, stop, report, invoke):
    # Chrome has its own disposable --user-data-dir. Keep Windows known folders
    # consistent for the pipe helper and launch Node outside the build shell.
    report("Chrome: isolated extension checks")
    return invoke(
        ["node", "test/extension.mjs", str(home / "screens")],
        path / "app",
        dict(env, CHROME=str(chrome_path("windows"))),
        stop,
        report,
    )


def execute_packages(task, host, stop, report, bash, path, env, invoke):
    repo, k = task["repo"], task["step"]
    cfg = PRODUCTS[repo]
    if not re.fullmatch("[a-f0-9]{32}", task["batch"]):
        raise ValueError("Invalid batch")
    file = script(repo, k, host)
    if k == "chrome":
        if not chrome_path(host).is_file():
            return dict(state="infra", code=-1, log="Google Chrome unavailable")
        env["PERECIX_BUILD"] = str(build_root().resolve())
        report("Safe · Chrome extension, native bridge, pairing, autofill and lock")
        failure = invoke([bash, file], path, env, stop, report)
        return failure or {"state": "success", "code": 0, "tested": task["sha"]}
    if cfg["mobile"] and "PERECIX_PART" not in (path / file).read_text(encoding="utf8"):
        raise ValueError("Requires a split build script")
    if "inputs.local" not in (path / ".github/workflows/build.yml").read_text(
        encoding="utf8"
    ):
        raise ValueError("Missing package receiver")
    key = run(bash, cfg["tested"], "key", cwd=path)
    if not re.fullmatch("[a-f0-9]{40}", key):
        raise ValueError("Invalid content key")
    root = build_root().resolve()
    home = path.parent / ("profile-" + task["id"])
    home.mkdir()
    browser_env = env.copy() if k == "extension" and host == "windows" else None
    env.update(
        PERECIX_BUILD=str(root),
        PERECIX_PART=k,
        PERECIX_TEST_HOME=str(home),
        HOME=str(home),
        XDG_DATA_HOME=str(home / "data"),
        XDG_CONFIG_HOME=str(home / "config"),
        XDG_CACHE_HOME=str(home / "cache"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        CI="true",
    )
    if os.name == "nt":
        for name in ("APPDATA", "LOCALAPPDATA", "USERPROFILE"):
            d = home / name
            d.mkdir()
            env[name] = str(d)
    source = root / repo / "out"
    if k == "extension":
        env["CHROME"] = str(chrome_path(host))
        source = home / "out"
    elif cfg["adapter"] == "capture":
        env["CAPTURE_RUN"] = task["id"]
        parallel = root / repo / ("parallel-" + host)
        before = set(parallel.glob("run.*/ready.json"))
    report("Isolated " + k + " build and tests")
    if browser_env is not None and "--prepare" not in (path / file).read_text(
        encoding="utf8"
    ):
        raise ValueError("Update Capture extension adapter before testing")
    mode = "--prepare" if browser_env is not None else "--no-hand"
    failure = invoke([bash, file, mode], path, env, stop, report)
    if not failure and browser_env is not None:
        if stop.is_set():
            return dict(state="cancelled")
        failure = check_extension(path, home, browser_env, stop, report, invoke)
    if failure:
        return failure
    out = home / "packages"
    if cfg["adapter"] == "capture" and k != "extension":
        (ready,) = set(parallel.glob("run.*/ready.json")) - before
        source = ready.parent
    info = collect(task, source, out, key)
    if stop.is_set():
        return dict(state="cancelled")
    extra = {}
    if k in FLAGS and not isolation.GUEST_PROTOCOL:
        extra["guest_reason"] = isolation.CLEAN_OS[repo]
    elif k in FLAGS and task.get("guest_protocol") == 1:
        workflow = (path / ".github/workflows/build.yml").read_text(encoding="utf8")
        try:
            if FLAGS[k] not in workflow:
                raise Unavailable("guest_protocol")
            info["trial"] = exercise(task, path, out, info, stop, report)
            if not verify_receipt(repo, info) or any(
                digest(out / name) != sha for name, sha in info["files"].items()
            ):
                raise ValueError("Guest package or evidence mismatch")
            (out / "ready.json").write_text(
                json.dumps(info, sort_keys=True), encoding="utf8"
            )
            report("Verified isolated desktop trial", guest_state="passed")
        except Unavailable as exc:
            extra["guest_reason"] = str(exc)
            report("Isolated trial unavailable: " + str(exc))
        except InterruptedError:
            return dict(state="cancelled")
        except (
            RuntimeError,
            ValueError,
            OSError,
            KeyError,
            TypeError,
            AttributeError,
        ) as exc:
            return dict(
                state="failed",
                code=1,
                guest_failed=True,
                log="Isolated trial stopped: " + str(exc)[:280],
            )
    if stop.is_set():
        return dict(state="cancelled")
    if not task.get("local_only"):
        report("Manifest checked", cache_sha=digest(out / "ready.json"))
        report("Checking draft and uploading verified packages")
        handoff(task, out, info)
    info["sha256"] = digest(out / "ready.json")
    report("Verified " + ", ".join(info["files"]))
    return dict(state="success", code=0, artifact=info, **extra)
