"""Offline source and input staging for an authenticated update assignment."""

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from .home_evidence import checked, identity, require, seal
from .home_export import LIMIT, RESERVE, export_workshop
from .home_stage_paths import cleanup, remember, verify_owned
from .home_vm import request_layout

# Review imports and shell references again whenever a dependency changes.
SOURCES = (
    "boot/sample/rules.py",
    "boot/sample/trial_controllers.sh",
    "boot/sample/update.sh",
    "boot/sample/update_clean.sh",
    "boot/sample/update_cuts.sh",
    "boot/sample/update_scope.sh",
    "boot/sample/updates.py",
    "boot/update/__init__.py",
    "boot/update/package.py",
    "controller/__init__.py",
    "controller/release_signature.py",
    "controller/updater.py",
    "server/__init__.py",
    "server/controller_companion.py",
    "server/updates.py",
    "tools/__init__.py",
    "tools/boot_env.py",
    "tools/release_signing.py",
    "tools/update_trial.py",
    "tools/workshop.py",
)


def git(repo, *args):
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_REPLACE_OBJECTS="1",
    )
    return subprocess.check_output(
        ["git", "--no-pager", "--git-dir", str(repo / ".git"), *args],
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=10,
    )


def head(repo):
    checked(repo / ".git", True)
    return git(repo, "rev-parse", "--verify", "HEAD").decode("ascii").strip()


def metadata(data):
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def sources(repo, sha):
    require(head(repo) == sha and git(repo, "cat-file", "-t", sha) == b"commit\n")
    records = git(repo, "ls-tree", "-z", "-r", sha, "--", *SOURCES).split(b"\0")
    require(records.pop() == b"" and len(records) == len(SOURCES))
    result = {}
    for record in records:
        header, name = record.decode("ascii").split("\t")
        mode, kind, oid = header.split()
        require(
            name in SOURCES
            and name not in result
            and (mode, kind) == ("100644", "blob")
        )
        require(len(oid) == 40 and all(c in "0123456789abcdef" for c in oid))
        size = int(git(repo, "cat-file", "-s", oid))
        require(0 <= size <= 1 << 20 and git(repo, "cat-file", "-t", oid) == b"blob\n")
        data = git(repo, "cat-file", "blob", oid)
        require(len(data) == size)
        header = f"blob {size}\0".encode("ascii")
        require(hashlib.sha1(header + data, usedforsecurity=False).hexdigest() == oid)
        result[name] = data
    return result


def stamp(info):
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def write(target, stream, expected, owned):
    missing = []
    for parent in target.parents:
        if parent in owned:
            break
        missing.append(parent)
    else:
        raise ValueError("Outside staging directory")
    for parent in reversed(missing):
        parent.mkdir(mode=0o700)
        remember(parent, owned)
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
    with os.fdopen(os.open(target, flags, 0o600), "w+b") as out:
        remember(target, owned, os.fstat(out.fileno()))
        left = expected["size"]
        digest = hashlib.sha256()
        while left:
            chunk = stream.read(min(left, 1 << 20))
            require(chunk and out.write(chunk) == len(chunk))
            digest.update(chunk)
            left -= len(chunk)
        require(not stream.read(1) and digest.hexdigest() == expected["sha256"])
        out.flush()
        info = os.fstat(out.fileno())
        require(
            info.st_size == expected["size"] and stat.S_IMODE(info.st_mode) == 0o600
        )

    with os.fdopen(
        os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as saved:
        final = stamp(os.fstat(saved.fileno()))
        require(final[:3] == stamp(info)[:3])
        require(hashlib.file_digest(saved, "sha256").hexdigest() == expected["sha256"])
        require(final == stamp(target.lstat()))


def open_input(path, *, folder=False):
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        if folder:
            return os.open(path.name, flags, dir_fd=directory)
        return os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    finally:
        os.close(directory)


def copy_input(path, target, expected, owned):
    before = stamp(path.lstat())
    require(before[2] == expected["size"])
    with os.fdopen(open_input(path), "rb") as stream:
        require(stamp(os.fstat(stream.fileno())) == before)
        write(target, stream, expected, owned)
        require(stamp(os.fstat(stream.fileno())) == before == stamp(path.lstat()))
    return before


def private(path, root=False):
    info = checked(path, True).stat()
    require(info.st_uid == os.getuid() and not info.st_mode & 0o022)
    if root:
        require(stat.S_IMODE(info.st_mode) == 0o700)


def stage_trial(parent, argv, cwd, *, home, task):
    return _stage(parent, argv, cwd, home, task, None)


def stage_bundle(parent, argv, cwd, *, home, task, docker, env, stop=None):
    """Share only the returned root read-only. Authenticate receipt and seal separately.

    Keep exclusive control through unmount. Call cleanup with the host-only
    ownership map afterwards. Never retry an uncertain export automatically.
    """
    return _stage(parent, argv, cwd, home, task, (docker, env, stop))


def _stage(parent, argv, cwd, home, task, export):
    """Caller owns the private parent and exclusive checkout/cache until return."""
    require(parent.is_absolute() and parent.resolve(strict=True) == parent)
    private(parent)
    inputs, trial, raw, files = request_layout(
        argv, cwd, home=home, task=task, checkout_sha=task["sha"]
    )
    require(
        len({task["run_id"], task["id"], task["build"]["PERECIX_BOOT_TAG"][-32:]}) == 3
    )
    repo = Path(cwd)
    data = sources(repo, task["sha"])
    pending = {inputs / name: item for name, item in files.items()}
    pending[trial] = metadata(raw)
    require(
        shutil.disk_usage(parent).free
        >= RESERVE
        + (LIMIT + 39000 if export else 0)
        + sum(x["size"] for x in pending.values())
        + sum(map(len, data.values()))
    )
    root = Path(tempfile.mkdtemp(prefix=".trial-", dir=parent))
    private(root, True)
    owned = {}
    remember(root, owned)
    try:
        require(root.stat().st_dev == parent.stat().st_dev)
        inventory = {}
        for name, blob in data.items():
            inventory[name] = metadata(blob)
            write(root / name, io.BytesIO(blob), inventory[name], owned)
        stamps = {}
        for path, item in pending.items():
            name = "data/boot/" + path.name
            stamps[path] = copy_input(path, root / name, item, owned)
            inventory[name] = dict(item)
        require(head(repo) == task["sha"])
        require(all(stamp(p.lstat()) == s for p, s in stamps.items()))
        verify_owned(owned)
        body = dict(
            identity(task),
            files=inventory,
            build_id=task["build_id"],
            build_manifest_sha256=task["build"]["manifest_sha256"],
            workshop=task["build"]["workshop"],
        )
        if export is None:
            return root, seal(body)

        docker, env, stop = export
        require(stop is None or not stop.is_set())
        path, record = export_workshop(
            root, docker=docker, env=env, pin=body["workshop"], owned=owned, stop=stop
        )
        require(
            path == root / "workshop.tar" and record["workshop"] == body["workshop"]
        )
        inventory[path.name] = {k: record[k] for k in ("size", "sha256")}
        body["archive"] = seal(dict(record, run_id=task["run_id"], task_id=task["id"]))
        receipt = seal(body)
        raw = json.dumps(body, sort_keys=True).encode()
        write(root / "manifest.json", io.BytesIO(raw), metadata(raw), owned)
        verify_owned(owned)
        expected = dict(inventory, **{"manifest.json": metadata(raw)})
        require(
            {p.relative_to(root).as_posix() for p in owned if p.is_file()}
            == expected.keys()
        )
        for name, item in expected.items():
            require(stop is None or not stop.is_set())
            target = root / name
            with os.fdopen(open_input(target), "rb") as stream:
                before = stamp(os.fstat(stream.fileno()))
                require(before[2] == item["size"])
                require(
                    hashlib.file_digest(stream, "sha256").hexdigest() == item["sha256"]
                )
                require(before == stamp(target.lstat()))
        require(head(repo) == task["sha"] and shutil.disk_usage(root).free >= RESERVE)
        verify_owned(owned)
        return (
            root,
            json.dumps(receipt, sort_keys=True).encode(),
            receipt["manifest_sha256"],
            owned,
        )
    except BaseException:
        private(root, True)
        cleanup(owned)
        raise
