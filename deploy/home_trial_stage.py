"""Offline source and input staging for an authenticated update assignment."""

import hashlib
import io
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from .home_evidence import checked, identity, require, seal
from .home_vm import request_layout

# Review imports and shell references again whenever a dependency changes.
SOURCES = {
    "boot/sample/rules.py": "58a264a09f544ed16299ae7fc8eafa967355e192bccce46535f06fb5487c21b4",
    "boot/sample/trial_controllers.sh": "cc5e8a493944bc4cb668d50d3c80415575fcc2390e3442d2e5547fdc9bf03690",
    "boot/sample/update.sh": "9068dcf71fc942597bdccc9b10de3c6793eb2265e0d2d9cdada1b3d32f0daec2",
    "boot/sample/update_clean.sh": "b03fb510ae621ba9ef8f20f16ca7513fa57a845b3d8f9e06ba7c4ad3151631b6",
    "boot/sample/update_cuts.sh": "f6151964de3738ea306829fa4bca18485f5c5c931576b669bf780e54e12dde3a",
    "boot/sample/update_scope.sh": "11de17a7aa5245bc098b1481cff2a2b26a7802447e302bdd5b9fe452c2e2a01e",
    "boot/sample/updates.py": "33379478f4c5e5cd28c291dc706dd9dd1f082852e8c212336f9a5c8697a82247",
    "boot/update/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "boot/update/package.py": "559c03f767a698f3f244f137ff340166f655f8c456f77363c2f1be88e97a42bb",
    "controller/__init__.py": "780bdafd968852e2e3b85211a971fa2d44b2a5919af00b5ef70982768341a366",
    "controller/release_signature.py": "83c4209c45301bcbc994a0d1240fad3af5a733c59126ed1e8a24e690219073bd",
    "controller/updater.py": "fc0228a02c92d3f6ce7dd16395ae52699be273380cc9ce61ca01c93dcbc280c9",
    "server/__init__.py": "10450c94174d4a41fa1c8677b1248766d429fb57bc55350f35e5332fd9065f42",
    "server/controller_companion.py": "b2452a0b77d524a76107721041a342afe40a325dd2e8ec501cc687cbffb478ec",
    "server/updates.py": "be6db95c4dd5a4a926c0f53ed6fc83302e0d251abe33d2bde35814c8e80eac65",
    "tools/__init__.py": "83d1df1acd7c12729f74dd421101fdf21c064c61282ab20af878e02a6f4456f8",
    "tools/boot_env.py": "c0453fe710333ead4e32b4e707ae6016a3a7ce9f5dfa73271569c9acc64eefc8",
    "tools/release_signing.py": "edb19ccac022f9512f4bb7ba0904b1cbd334ff2ba684347bcd6ee9701289a981",
    "tools/update_trial.py": "deda3df0f07f68657d8f5b658103c7b76f6e152deaa3c69efdac642f7aed20fe",
    "tools/workshop.py": "6222be8b4265e74689ecd6d75ff02ff95eebf823d3adf68b8a2d30cc4c534ac3",
}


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
        require(0 <= int(git(repo, "cat-file", "-s", oid)) <= 1 << 20)
        data = git(repo, "cat-file", "blob", oid)
        require(metadata(data)["sha256"] == SOURCES[name])
        result[name] = data
    return result


def stamp(info):
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def write(target, stream, expected):
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
    with os.fdopen(os.open(target, flags, 0o600), "w+b") as out:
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


def open_input(path):
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    finally:
        os.close(directory)


def copy_input(path, target, expected):
    before = stamp(path.lstat())
    require(before[2] == expected["size"])
    with os.fdopen(open_input(path), "rb") as stream:
        require(stamp(os.fstat(stream.fileno())) == before)
        write(target, stream, expected)
        require(stamp(os.fstat(stream.fileno())) == before == stamp(path.lstat()))
    return before


def private(path, root=False):
    info = checked(path, True).stat()
    require(info.st_uid == os.getuid() and not info.st_mode & 0o022)
    if root:
        require(stat.S_IMODE(info.st_mode) == 0o700)


def stage_trial(parent, argv, cwd, *, home, task):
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
        >= (32 << 30)
        + sum(x["size"] for x in pending.values())
        + sum(map(len, data.values()))
    )
    root = Path(tempfile.mkdtemp(prefix=".trial-", dir=parent))
    try:
        private(root, True)
        inventory = {}
        for name, blob in data.items():
            inventory[name] = metadata(blob)
            write(root / name, io.BytesIO(blob), inventory[name])
        stamps = {}
        for path, item in pending.items():
            name = "data/boot/" + path.name
            stamps[path] = copy_input(path, root / name, item)
            inventory[name] = dict(item)
        require(head(repo) == task["sha"])
        require(all(stamp(p.lstat()) == s for p, s in stamps.items()))
        return root, seal(
            dict(
                identity(task),
                files=inventory,
                build_id=task["build_id"],
                build_manifest_sha256=task["build"]["manifest_sha256"],
                workshop=task["build"]["workshop"],
            )
        )
    except BaseException:
        shutil.rmtree(root)
        raise
