"""Offline preflight against an independently verified Worker assignment."""

import json
import re
from pathlib import Path

from .file_digest import digest
from .home import IMAGE, PI_OUTPUTS
from .home_evidence import (
    checked,
    directory,
    identity,
    require,
    trial_origin,
)

RUNNER = "/usr/local/libexec/perecix-disposable-arm64"


def request_layout(argv, cwd, *, home, task, checkout_sha):
    """Check a snapshot only. Never execute argv or export the working tree."""
    require(task["step"] == "update")
    identity(task)
    require(checkout_sha == task["sha"])
    build = task["build_id"]
    require(re.fullmatch("[0-9a-f]{32}", build))
    trial_origin(task)
    tag = task["build"]["PERECIX_BOOT_TAG"]
    require(re.fullmatch(":deploy-[0-9a-f]{32}", tag))
    require(home.is_absolute() and home.resolve(strict=True) == home)
    checked(home, True)
    source = directory(home, ("work", task["id"]))
    require(str(cwd) == str(source))
    inputs = directory(home, ("home-cache", task["run_id"], build, "data", "boot"))
    require(
        argv
        == [
            RUNNER,
            "--inputs",
            str(inputs),
            "--workshop",
            tag,
            "--",
            "python3",
            "-m",
            "tools.boot_env",
            "update",
            "--trial-id",
            task["id"],
            "--manifest",
            "data/boot/trial.json",
        ]
    )
    boot = directory(source, ("data", "boot"))
    manifest = checked(boot / "trial.json", False)
    require([p.name for p in boot.iterdir()] == ["trial.json"])
    files = {}
    for name in (IMAGE, *PI_OUTPUTS):
        item = task["build"]["files"][name]
        require(set(item) == {"size", "sha256"})
        require(type(item["size"]) is int and item["size"] > 0)
        require(re.fullmatch("[0-9a-f]{64}", item["sha256"]))
        files[Path(name).name] = item
    require(files[Path(IMAGE).name]["size"] <= 7 << 30)
    # Match prepare_trial's exact encoding, including duplicate-key rejection.
    expected = json.dumps(files, sort_keys=True).encode("ascii")
    require({p.name for p in inputs.iterdir()} == set(files))
    return inputs, manifest, expected, files


def validate_request(argv, cwd, *, home, task, checkout_sha):
    inputs, manifest, expected, files = request_layout(
        argv, cwd, home=home, task=task, checkout_sha=checkout_sha
    )
    with manifest.open("rb") as stream:
        require(stream.read(len(expected) + 1) == expected)
    for name, item in files.items():
        path = checked(inputs / name, False)
        require(path.stat().st_size == item["size"])
        require(digest(path) == item["sha256"])
