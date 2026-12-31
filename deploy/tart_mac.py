"""Owner macOS checks, no VM / Tulajdonosi macOS-próba VM nélkül."""

import argparse
import json
import os
import platform
import plistlib
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

from .tart_probe import TEMPLATE, Blocked

# Even a CLI that unexpectedly initializes storage must fail before creating it.
ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/dev/null",
    "TART_HOME": "/dev/null/tart",
    "TART_NO_AUTO_PRUNE": "1",
}


def read_command(*args):
    return subprocess.run(
        args,
        cwd="/",
        env=ENV,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=True,
    ).stdout


def check_template(home):
    import fcntl

    vm = home / "vms" / TEMPLATE
    if vm.resolve(strict=True) != vm or not vm.is_dir():
        raise Blocked("storage")
    for folder in (home, vm.parent, vm):
        if folder.stat().st_uid != os.geteuid() or folder.stat().st_mode & 0o022:
            raise Blocked("storage-permissions")
    if {p.name for p in vm.iterdir()} != {"disk.img", "nvram.bin", "config.json"}:
        raise Blocked("layout-or-suspended")
    for item in vm.iterdir():
        info = item.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or not info.st_size
            or info.st_dev != home.stat().st_dev
        ):
            raise Blocked("template-file")
    with (vm / "config.json").open("rb") as stream:
        # Tart PIDLock holds a whole-file fcntl write lock while running.
        try:
            fcntl.lockf(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            raise Blocked("busy-or-lock-error") from exc
        config = json.load(stream)
        if (
            not isinstance(config, dict)
            or config.get("os") != "linux"
            or config.get("arch") != "arm64"
        ):
            raise Blocked("template-platform")


def preflight():
    if sys.platform != "darwin" or platform.machine() != "arm64" or os.geteuid() == 0:
        raise Blocked("requires-unprivileged-apple-silicon")
    home = Path(os.environ.get("TART_HOME", Path.home() / ".tart"))
    if not home.is_absolute():
        raise Blocked("absolute-storage-required")
    tart = shutil.which("tart", path="/opt/homebrew/bin:/usr/local/bin")
    if not tart:
        raise Blocked("missing-tart")
    version = read_command(tart, "--version").decode().strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .()+_-]{0,79}", version):
        raise Blocked("version")
    print("Tart", version)
    help_text = read_command(tart, "run", "--help").decode()
    for flag in ("--net-fd", "--no-graphics"):
        if not re.search(r"(?m)^\s*" + flag + r"(?=\s|$)", help_text):
            raise Blocked("missing" + flag)
    check_template(home)
    if shutil.disk_usage(home).free < 32 * 1024**3:
        raise Blocked("free-space")
    mount = home
    while not mount.is_mount():
        mount = mount.parent
    disk = plistlib.loads(
        read_command("/usr/sbin/diskutil", "info", "-plist", str(mount))
    )
    if not isinstance(disk, dict) or disk.get("FilesystemType") != "apfs":
        raise Blocked("requires-apfs")


def discard_child(command, timeout=5):
    """Transport only. The caller supplies a trusted, foreground child."""
    deadline = time.monotonic() + timeout
    peer, endpoint = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with peer, endpoint:
        fd = endpoint.fileno()
        child = subprocess.Popen(
            [*command, "--no-graphics", f"--net-fd={fd}"],
            pass_fds=(fd,),
            env=ENV,
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            endpoint.close()
            count = 0
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise Blocked("timeout")
                peer.settimeout(min(left, 0.05))
                try:
                    if not peer.recv(65536):
                        raise Blocked("empty-datagram")
                    count += 1
                except TimeoutError:
                    if child.poll() is not None:
                        if child.returncode:
                            raise Blocked("child")
                        return count
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=2)


# A fixed synthetic sender, never a VM. Require silence from the discard end.
SENDER = """
import socket, sys
assert sys.argv[1] == "--no-graphics"
s = socket.socket(fileno=int(sys.argv[2].split("=")[1]))
assert s.family == socket.AF_UNIX and s.type == socket.SOCK_DGRAM
s.send(b"synthetic")
s.settimeout(0.2)
try:
    s.recv(1)
except TimeoutError:
    sys.exit(0)
sys.exit(1)
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--probe",
        action="store_true",
        help="Synthetic socket test only / Csak szintetikus foglalatpróba",
    )
    args = parser.parse_args(argv)
    try:
        preflight()
        print("Preflight passed / Előellenőrzés rendben")
        if args.probe:
            if discard_child([sys.executable, "-I", "-B", "-c", SENDER]) != 1:
                raise Blocked("datagram-count")
            print("Socket passed / Foglalat rendben")
        print("VM untested / VM nem tesztelt")
        return 0
    except (
        Blocked,
        OSError,
        ValueError,
        subprocess.SubprocessError,
        plistlib.InvalidFileException,
    ) as exc:
        print(
            "STOP",
            str(exc) if isinstance(exc, Blocked) else type(exc).__name__,
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
