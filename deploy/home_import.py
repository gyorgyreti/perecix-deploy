"""Import one sealed workshop in an exclusively owned disposable guest."""

import hashlib
import os
import platform
import re
import shutil
import socket
import stat
import struct
import subprocess
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from .home import WORKSHOP, workshop_identity
from .home_evidence import seal
from .home_export import BLOCK, LIMIT, RESERVE, parse, verify_archive

ROOT = Path("/var/tmp")
STAGE = ROOT / "perecix-workshop"
MARKER = Path("/run/perecix-disposable")
SOCKET = Path("/run/docker.sock")
CLI = ("/usr/bin/docker", "--host", "unix:///run/docker.sock")


def require(ok):
    if not ok:
        raise ValueError("Invalid guest workshop import")


def private(info, mode):
    require(info.st_uid == info.st_gid == 0 and info.st_mode == mode)


@contextmanager
def open_private(path):
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", buffering=0, opener=opener) as stream:
        info = os.fstat(stream.fileno())
        private(info, stat.S_IFREG | 0o600)
        require(info.st_nlink == 1)
        yield stream


def current_boot():
    require(platform.system() == "Linux" and platform.machine() == "aarch64")
    require(os.getuid() == os.geteuid() == 0 and not Path("/.dockerenv").exists())
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def check_marker(boot, task):
    require(str(UUID(boot)) == boot and UUID(boot).version == 4)
    require(current_boot() == boot)
    with open_private(MARKER) as marker:
        require(marker.read(128) == f"{boot} {task}".encode())


def guest(boot, task):
    check_marker(boot, task)
    require(STAGE.resolve(strict=True) == STAGE)
    private(STAGE.lstat(), stat.S_IFDIR | 0o700)


def executable(pid):
    return os.readlink(f"/proc/{pid}/exe")


def activated_daemon():
    """Ubuntu's docker.socket lets systemd listen, so systemd is the socket's peer."""
    env = {"PATH": "/usr/bin:/bin"}
    unit = "docker.service"
    subprocess.run(
        ["/usr/bin/systemctl", "start", unit],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=120,
        check=True,
    )
    pid = subprocess.check_output(
        ["/usr/bin/systemctl", "show", "--property=MainPID", "--value", unit],
        env=env,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=20,
    )
    require(re.fullmatch(rb"[1-9][0-9]*\n", pid))
    return int(pid)


def local_daemon():
    info = SOCKET.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == 0 and not info.st_mode & 2)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(str(SOCKET))
        peer = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        pid, uid, _ = struct.unpack("iII", peer)
    require(uid == 0)
    if pid == 1:
        require(executable(pid) in ("/usr/lib/systemd/systemd", "/lib/systemd/systemd"))
        pid = activated_daemon()
    require(executable(pid) == "/usr/bin/dockerd")


def docker(*args, stream=None):
    local_daemon()
    result = subprocess.run(
        [*CLI, *args],
        env={"PATH": "/usr/bin:/bin", "DOCKER_CONFIG": "/dev/null"},
        stdin=stream if stream is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE if stream is None else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=600 if stream is not None else 60,
        check=True,
    )
    if stream is None:
        require(len(result.stdout) <= BLOCK)
        return result.stdout.strip()


def inspect(ref, iid, tags, layers):
    rows = parse(docker("image", "inspect", ref))
    require(isinstance(rows, list) and len(rows) == 1)
    image = rows[0]
    require(
        image["Id"] == iid
        and image["Architecture"] == "arm64"
        and image["Os"] == "linux"
        and image.get("Variant", "v8") in ("", "v8")
        and image["RepoTags"] in tags
        and image["RootFS"]["Layers"] == layers
    )


def loaded_id(images, iid):
    """The containerd store of Docker 29 names an image by its manifest instead.

    The archive with the pinned config was the only input of an empty daemon, and
    the caller compares the layers too.
    """
    found = images.decode("ascii")
    require(re.fullmatch("sha256:[a-f0-9]{64}", found))
    if found != iid:
        status = parse(docker("info", "--format", "{{json .DriverStatus}}"))
        require(["driver-type", "io.containerd.snapshotter.v1"] in status)
    return found


def space():
    require(shutil.disk_usage(ROOT).free >= RESERVE)


def validate_archive_record(receipt, *, expected_seal, run, task, boot):
    require(type(receipt) is bytes and len(receipt) <= BLOCK)
    record = parse(receipt)
    pin = record["workshop"]
    iid, tag = pin["id"], pin["tag"]
    require(pin == workshop_identity(tag.removeprefix(WORKSHOP), iid))
    require(all(re.fullmatch("[a-f0-9]{32}", key) for key in (run, task)))
    require(len({run, task, tag[-32:], boot.replace("-", "")}) == 4)
    size, digest = record["size"], record["sha256"]
    require(type(size) is int and 0 < size <= LIMIT)
    require(re.fullmatch("[a-f0-9]{64}", digest))
    require(
        record
        == seal(
            {
                "run_id": run,
                "task_id": task,
                "workshop": pin,
                "size": size,
                "sha256": digest,
            }
        )
    )
    require(record["manifest_sha256"] == expected_seal)
    return pin, iid, tag, size, digest


def import_workshop(receipt, *, expected_seal, run, task, boot):
    """Caller authenticates the seal and clone independently and holds exclusive access."""
    pin, iid, tag, size, digest = validate_archive_record(
        receipt, expected_seal=expected_seal, run=run, task=task, boot=boot
    )
    guest(boot, task)
    with open_private(STAGE / "workshop.tar") as stream:
        before = os.fstat(stream.fileno())
        require(before.st_size == size)
        hashed = hashlib.sha256()
        remaining = size
        while remaining:
            part = stream.read(min(BLOCK, remaining))
            require(part)
            hashed.update(part)
            remaining -= len(part)
        require(hashed.hexdigest() == digest)
        layers = verify_archive(stream, pin)
        space()
        require(not docker("container", "ls", "--all", "--quiet"))
        inventory = ("image", "ls", "--all", "--quiet", "--no-trunc")
        require(not docker(*inventory))
        after = os.fstat(stream.fileno())
        require((before.st_ctime_ns, size) == (after.st_ctime_ns, after.st_size))
        stream.seek(0)
        docker("image", "load", stream=stream)
    local = loaded_id(docker(*inventory), iid)
    inspect(local, local, (None, []), layers)
    require(not docker(*inventory, tag))
    docker("image", "tag", local, tag)
    inspect(tag, local, ([tag],), layers)
    space()
    return {"HOME_WORKSHOP_ID": local, "PERECIX_BOOT_TAG": tag.removeprefix(WORKSHOP)}
