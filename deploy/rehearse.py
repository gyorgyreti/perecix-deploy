"""Exercise just the guest leg of a completed worker task, without any GitHub calls."""

import argparse
import json
import re
import sys
import threading

from .base import HOME
from .guest import SUITES, digest, emit
from .isolation import command, exercise, profile
from .packages import valid_manifest


def cached(repo, host, step_id, sha, manifest):
    if (
        repo not in SUITES
        or host not in SUITES[repo]
        or not re.fullmatch("[0-9a-f]{32}", step_id)
        or not re.fullmatch("[0-9a-f]{40}", sha)
        or not re.fullmatch("[0-9a-f]{64}", manifest)
    ):
        raise ValueError("Invalid trial coordinates")
    task = dict(id=step_id, step=host, repo=repo, sha=sha)
    src = HOME / "work" / step_id
    out = HOME / "work" / ("profile-" + step_id) / "packages"
    done = json.loads((HOME / "spool" / (step_id + ".done")).read_bytes())
    meta = json.loads((out / "ready.json").read_bytes())
    if (
        done.get("id") != step_id
        or done.get("state") != "success"
        or done.get("code") != 0
        or meta.get("commit") != sha
        or meta.get("platform") != host
        or digest(out / "ready.json") != manifest
        or done.get("artifact") != {**meta, "sha256": manifest}
        or not valid_manifest(repo, done["artifact"])
        or command("git", "rev-parse", "HEAD", cwd=src) != sha
        or command("git", "show", sha + ":.github/workflows/build.yml", cwd=src) == ""
        or any(
            (out / name).is_symlink() or digest(out / name) != value
            for name, value in meta["files"].items()
        )
    ):
        raise ValueError("Cached task identity mismatch")
    return task, src, out, meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", choices=SUITES)
    parser.add_argument("step_id")
    parser.add_argument("sha")
    parser.add_argument("manifest")
    parser.add_argument(
        "--guest",
        action="store_true",
        help="Run the full isolated desktop suite once. Default is read-only.",
    )
    a = parser.parse_args()
    host = {"darwin": "mac", "win32": "windows"}[sys.platform]
    args = cached(a.repo, host, a.step_id, a.sha, a.manifest)
    print("Verified", a.repo, host, a.sha, len(args[-1]["files"]), "files")
    if not a.guest:
        return
    profile(host)
    if "trial" in args[-1]:
        raise SystemExit("Already exercised in guest")
    # Exclusive even across restarts. Never reuse this diagnostic as release approval.
    dest = HOME / "rehearsals" / a.step_id
    dest.mkdir(parents=True, exist_ok=False)

    def log(message, **fields):
        print(message, flush=True)
        emit(dest / "progress.json", dict(message=message, **fields))

    proof = exercise(*args, threading.Event(), log)
    emit(
        dest / "receipt.json",
        dict(repo=a.repo, step_id=a.step_id, manifest=a.manifest, trial=proof),
    )
    print("Guest checks passed", dest / "receipt.json")


if __name__ == "__main__":
    main()
