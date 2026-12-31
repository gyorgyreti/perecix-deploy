"""Run-scoped Home evidence. The controller pins metadata, never local paths."""

import hashlib
import json
import re
import shutil
import stat
import tempfile
from pathlib import Path

from .home import (
    BUILD_FILES,
    BUILD_PARTS,
    FULL,
    IMAGE,
    MIGRATIONS,
    PI_OUTPUTS,
    PYTHONS,
    QUICK,
    WEB_INPUTS,
    WINDOWS_CHECKS,
    workshop_identity,
)
from .file_digest import digest
from .windows_smoke import IMPORTS, RUNTIME, fingerprint

KINDS = {
    **{key: ("linux", "ruff-full-" + v) for key, v in PYTHONS.items()},
    "api": ("mac", "web-and-quick-api"),
    "windows": ("windows", "windows-tests"),
    "mac": ("mac", "web-dist"),
    "arm64": ("linux-arm64", "pi-payload"),
    "build": ("multi", "unsigned-build"),
    "native": ("windows-x64", "offline-runtime"),
    "integration": ("mac", "simulated-gui"),
    "update": ("linux-arm64", "synthetic-rollback"),
}


def require(condition):
    if not condition:
        raise ValueError("Invalid Home evidence")


def identity(task):
    platform, kind = KINDS[task["step"]]
    require(task["repo"] == "perecix-home")
    for field in ("run_id", "id"):
        require(re.fullmatch("[a-f0-9]{32}", task[field]))
    require(re.fullmatch("[a-f0-9]{40}", task["sha"]))
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", task["version"]))
    return {
        "schema": 1,
        "repo": task["repo"],
        "run_id": task["run_id"],
        "producer_id": task["id"],
        "step": task["step"],
        "version": task["version"],
        "sha": task["sha"],
        "platform": platform,
        "kind": kind,
    }


def seal(body):
    encoded = json.dumps(body, sort_keys=True).encode()
    # Leave room for escaped worker logs in the existing 64 KiB heartbeat.
    require(len(encoded) <= 39000)
    return dict(body, manifest_sha256=hashlib.sha256(encoded).hexdigest())


def safe_name(name):
    parts = name.split("/")
    require(
        all(
            p not in ("", ".", "..") and not re.search(r"[\\:\x00-\x1f]", p)
            for p in parts
        )
    )


def build_origin(task, files):
    payload = task["payload"]
    validate(dict(task, step="arm64", id=task["payload_id"]), payload)
    require(all(files[name] == payload["files"][name] for name in PI_OUTPUTS))
    return {
        "image_requires_packaging": files[IMAGE]["size"] >= 2**31,
        "workshop": payload["workshop"],
        "payload_id": task["payload_id"],
        "payload_manifest_sha256": payload["manifest_sha256"],
        "PERECIX_BOOT_TAG": payload["PERECIX_BOOT_TAG"],
        "packages": {
            kind: {"platform": platform, "files": list(names)}
            for kind, (platform, names) in BUILD_PARTS.items()
        },
    }


def hosted_windows(task, digest):
    require(task["step"] == "windows" and re.fullmatch("[a-f0-9]{64}", digest))
    return seal(
        dict(
            identity(task),
            kind="github-windows-tests",
            checks=SOURCE_CHECKS["windows"].copy(),
            proof_sha256=digest,
        )
    )


def trial_origin(task):
    build = task["build"]
    require(task["batch"] == task["build_id"])
    validate(dict(task, step="build", id=task["build_id"]), build)
    result = {
        "build_id": task["build_id"],
        "build_manifest_sha256": build["manifest_sha256"],
        "web_manifest_sha256": task["web"]["manifest_sha256"],
    }
    if task["step"] == "native":
        result.update(runtime=build["files"][RUNTIME], checks=[IMPORTS])
    elif task["step"] == "integration":
        windows = dict(task, step="windows", id=task["windows_id"])
        if "windows_hosted" in task:
            receipt = task["windows_hosted"]
            require("windows" not in task and not task.get("local_only"))
            digest = receipt["proof_sha256"]
            require(receipt == hosted_windows(windows, digest))
            result["windows_proof_sha256"] = digest
        else:
            validate(windows, task["windows"])
            result["windows_manifest_sha256"] = task["windows"]["manifest_sha256"]
        result.update(
            windows_id=task["windows_id"],
            checks=[
                "tests/e2e_smoke.py --headless",
                "tests/e2e_devtool.py --headless --isolated",
            ],
        )
    else:
        result.update(
            image_sha256=build["files"][IMAGE]["sha256"],
            trial_id=task["id"],
            checks=[*MIGRATIONS, "synthetic-good-crash-silent-power-cuts"],
        )
    return result


def prepare_native(home, task, env):
    trial_origin(task)
    source = directory(home, ("home-inputs", task["run_id"], task["build_id"]))
    expected = {RUNTIME: task["build"]["files"][RUNTIME]}
    require(set(inventory(source, hashes=False)) == {RUNTIME})
    require(inventory(source) == expected)
    stage = directory(Path(env["HOME"]), ("input",), True)
    copy_files(source, stage, expected)
    require(inventory(stage) == expected)
    env.update(
        HOME_RUNTIME=str(stage / RUNTIME),
        HOME_INVENTORY=task["build"]["windows_inventory"],
    )


def prepare_trial(home, task, path, env, runner):
    trial_origin(task)
    cache = verified_cache(
        home, dict(task, step="build", id=task["build_id"]), task["build"]
    )
    if task["step"] == "update":
        boot = directory(path, ("data", "boot"), True)
        files = {Path(n).name: task["build"]["files"][n] for n in (IMAGE, *PI_OUTPUTS)}
        with (boot / "trial.json").open("x") as stream:
            json.dump(files, stream, sort_keys=True)
        env.update(
            HOME_VM=runner,
            HOME_INPUTS=str(cache / "data/boot"),
            HOME_TRIAL=task["id"],
            HOME_WORKSHOP_ID=task["build"]["workshop"]["id"],
            PERECIX_BOOT_TAG=task["build"]["PERECIX_BOOT_TAG"],
        )


SOURCE_CHECKS = {
    **{k: ["python " + " ".join(args) for args in FULL] for k in PYTHONS},
    "windows": list(WINDOWS_CHECKS),
    "api": [
        "node22",
        "npm ci",
        "tsc central",
        "tsc devtool",
        "npm run build",
        "python " + " ".join(QUICK),
    ],
}


def validate(task, evidence):
    body = identity(task)
    step = task["step"]
    if step in ("integration", "update", "native"):
        body.update(trial_origin(task))
    elif step in SOURCE_CHECKS:
        if step in PYTHONS:
            from .home_linux import valid_runtime

            require(valid_runtime(step, evidence["runtime"]))
            body["runtime"] = evidence["runtime"]
        body.update(tested=task["sha"], checks=SOURCE_CHECKS[step])
    else:
        files = evidence["files"]
        require(isinstance(files, dict))
        required = {"mac": WEB_INPUTS, "arm64": PI_OUTPUTS, "build": BUILD_FILES}[step]
        require(all(name in files and files[name]["size"] > 0 for name in required))
        for name, item in files.items():
            safe_name(name)
            require(
                name in required
                or (
                    step == "mac"
                    and name.startswith(("central/dist/", "edge/frontend/dist/"))
                )
            )
            require(
                set(item) == {"size", "sha256"}
                and type(item["size"]) is int
                and item["size"] >= 0
                and re.fullmatch("[a-f0-9]{64}", item["sha256"])
            )
        body.update(files=files)
        if step == "build":
            pin = evidence["windows_inventory"]
            require(re.fullmatch("[a-f0-9]{64}", pin))
            body.update(build_origin(task, files), windows_inventory=pin)
        if step == "arm64":
            web = task["web"]
            validate(dict(task, step="mac", id=task["web_id"]), web)
            tag = evidence["PERECIX_BOOT_TAG"]
            body["workshop"] = workshop_identity(tag, evidence["workshop"]["id"])
            body.update(
                PERECIX_BOOT_TAG=tag,
                web_id=task["web_id"],
                web_manifest_sha256=web["manifest_sha256"],
            )
    require(seal(body) == evidence)


def valid_result(task, result, host=None):
    try:
        require(
            result["state"] == "success"
            and type(result["code"]) is int
            and result["code"] == 0
            and "artifact" not in result
        )
        validate(task, result["evidence"])
        if host and task["step"] in PYTHONS:
            require(result["evidence"]["runtime"]["host"] == host)
        return True
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def checked(path, directory):
    info = path.lstat()
    require(
        not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )
    require((stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode))
    if not directory:
        require(info.st_nlink == 1)
    return path


def directory(root, parts, create=False):
    for part in parts:
        root = root / part
        if create:
            root.mkdir(exist_ok=True)
        checked(root, True)
    return root


def inventory(root, *, hashes=True):
    checked(root, True)
    files = {}

    def visit(folder):
        for path in folder.iterdir():
            name = path.relative_to(root).as_posix()
            safe_name(name)
            if stat.S_ISDIR(path.lstat().st_mode):
                visit(checked(path, True))
            else:
                checked(path, False)
                files[name] = {
                    "size": path.stat().st_size,
                    "sha256": digest(path) if hashes else None,
                }

    visit(root)
    return files


def copy_files(source, destination, names):
    checked(source, True)
    checked(destination, True)
    for name in names:
        safe_name(name)
        *parts, filename = name.split("/")
        src = checked(directory(source, parts) / filename, False)
        dst = directory(destination, parts, True) / filename
        with src.open("rb") as reader, dst.open("xb") as writer:
            shutil.copyfileobj(reader, writer)


def web_names(path):
    names = [WEB_INPUTS[1]]
    for prefix in ("central/dist", "edge/frontend/dist"):
        dist = directory(path, prefix.split("/"))
        names.extend(prefix + "/" + n for n in inventory(dist, hashes=False))
    return names


def record(home, task, path, env, *, runtime=None):
    body = identity(task)
    if task["step"] in ("integration", "update", "native"):
        if task["step"] == "integration":
            verify_checkout(path, task["web"])
        return seal(dict(body, **trial_origin(task)))
    if task["step"] in PYTHONS:
        body["runtime"] = runtime
    if task["step"] in SOURCE_CHECKS:
        body.update(tested=task["sha"], checks=SOURCE_CHECKS[task["step"]].copy())
        return seal(body)
    names = PI_OUTPUTS
    if task["step"] == "mac":
        names = web_names(path)
    elif task["step"] == "build":
        names = BUILD_FILES
        verify_checkout(path, task["web"])
        verify_checkout(path, task["payload"])
        require(env["HOME_WORKSHOP_ID"] == task["payload"]["workshop"]["id"])
        require(env["PERECIX_BOOT_TAG"] == task["payload"]["PERECIX_BOOT_TAG"])
    else:
        web = task["web"]
        verify_checkout(path, web)
        body.update(
            workshop=workshop_identity(
                env["PERECIX_BOOT_TAG"], env["HOME_WORKSHOP_ID"]
            ),
            PERECIX_BOOT_TAG=env["PERECIX_BOOT_TAG"],
            web_id=task["web_id"],
            web_manifest_sha256=web["manifest_sha256"],
        )
    cache = directory(home, ("home-cache", task["run_id"]), True)
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        stage = Path(tmp) / "files"
        stage.mkdir()
        copy_files(path, stage, [name for name in names if name != IMAGE])
        if IMAGE in names:
            # Same filesystem only. Preserve holes and avoid a second raw image.
            source = checked(
                directory(path, ("data", "boot")) / Path(IMAGE).name, False
            )
            source.rename(stage / IMAGE)
        files = inventory(stage)
        if task["step"] == "build":
            dist = directory(path, ("dist", "windows-x64"))
            entries = inventory(dist)
            req = "requirements-controller.txt"
            entries[req] = dict(
                size=checked(path / req, False).stat().st_size,
                sha256=digest(path / req),
            )
            body.update(
                build_origin(task, files), windows_inventory=fingerprint(entries)
            )
        evidence = seal(dict(body, files=files))
        validate(task, evidence)
        with (cache / (task["id"] + ".sha256")).open("x") as pin:
            pin.write(evidence["manifest_sha256"])
        stage.rename(cache / task["id"])
    return evidence


def verified_cache(home, task, evidence):
    validate(task, evidence)
    require(task["step"] != "windows")
    cache = directory(home, ("home-cache", task["run_id"], task["id"]))
    pin = checked(cache.with_suffix(".sha256"), False)
    require(pin.read_text() == evidence["manifest_sha256"])
    require(inventory(cache) == evidence["files"])
    return cache


def restore(home, task, evidence, path):
    cache = verified_cache(home, task, evidence)
    copy_files(cache, path, evidence["files"])
    verify_checkout(path, evidence)


def verify_checkout(path, evidence):
    if evidence["step"] == "mac":
        require(set(web_names(path)) == set(evidence["files"]))
    for name, item in evidence["files"].items():
        *parts, filename = name.split("/")
        file = checked(directory(path, parts) / filename, False)
        require(file.stat().st_size == item["size"] and digest(file) == item["sha256"])
