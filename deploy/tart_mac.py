"""Owner macOS checks, no VM / Tulajdonosi macOS-próba VM nélkül."""

import argparse
import ctypes
import json
import os
import platform
import plistlib
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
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


FILES = ("config.json", "nvram.bin", "disk.img")


def identity(info):
    return info.st_dev, info.st_ino


def stamp(info):
    return identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def check_folder(path, device, private=False):
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode)
        or info.st_dev != device
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
        or (private and stat.S_IMODE(info.st_mode) != 0o700)
    ):
        raise Blocked("storage-permissions")
    return identity(info)


def file_stamp(path, device):
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
        or not info.st_size
        or info.st_dev != device
    ):
        raise Blocked("template-file")
    return stamp(info)


def open_checked(path, expected):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(fd, "rb")
    if stamp(os.fstat(fd)) != expected:
        stream.close()
        raise Blocked("file-changed")
    return stream


def lock_config(stream):
    import fcntl

    try:
        fcntl.lockf(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as exc:
        raise Blocked("busy-or-lock-error") from exc


@contextmanager
def locked_template(home):
    vm = home / "vms" / TEMPLATE
    device = home.stat().st_dev

    def snapshot():
        folders = [check_folder(p, device) for p in (home, vm.parent, vm)]
        if set(os.listdir(vm)) != set(FILES):
            raise Blocked("layout-or-suspended")
        return folders, {name: file_stamp(vm / name, device) for name in FILES}

    before = snapshot()
    with ExitStack() as stack:
        # Closing even a second descriptor for config would drop POSIX locks.
        streams = {}
        for name, expected in before[1].items():
            stream = stack.enter_context(open_checked(vm / name, expected))
            streams[name] = stream
            if name == "config.json":
                lock_config(stream)
                if expected[1] > 1024**2:
                    raise Blocked("config-size")
                config = json.loads(stream.read(1024**2 + 1))
                if (
                    not isinstance(config, dict)
                    or config.get("os") != "linux"
                    or config.get("arch") != "arm64"
                ):
                    raise Blocked("template-platform")
        if snapshot() != before:
            raise Blocked("template-changed")
        try:
            yield streams
        finally:
            if snapshot() != before:
                raise Blocked("template-changed")


def check_template(home):
    with locked_template(home):
        pass


def clone_file(source, destination):
    # Darwin's descriptor variant never falls back to copying bytes.
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    try:
        clone = lib.fclonefileat
    except AttributeError as exc:
        raise Blocked("missing-fclonefileat") from exc
    clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
    clone.restype = ctypes.c_int
    directory = os.open(destination.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if clone(source.fileno(), directory, os.fsencode(destination.name), 0):
            raise Blocked("clone-failed") from OSError(ctypes.get_errno())
    finally:
        os.close(directory)


def verify_copy(source, destination, expected):
    size = expected[1]
    if size != os.fstat(source.fileno()).st_size:
        raise Blocked("clone-size")
    with open_checked(destination, expected) as copy:
        if destination.name == "disk.img":
            offsets = (0, size // 2, max(0, size - 65536))
        elif size <= 16 * 1024**2:
            offsets = range(0, size, 65536)
        else:
            raise Blocked("metadata-size")
        for offset in offsets:
            source.seek(offset)
            copy.seek(offset)
            data = source.read(65536)
            if len(data) != min(65536, size - offset) or data != copy.read(65536):
                raise Blocked("clone-content")


def check_space(home):
    if shutil.disk_usage(home).free < 32 * 1024**3:
        raise Blocked("free-space")


@contextmanager
def private_storage(home):
    device = home.stat().st_dev
    root = home / (".probe-" + secrets.token_hex(16))
    vm = root / "vms" / TEMPLATE
    folders = {}
    copies = {}

    def validate():
        for path, key in folders.items():
            if check_folder(path, device, private=True) != key:
                raise Blocked("private-folder-changed")
        for path, expected in copies.items():
            if file_stamp(path, device) != expected:
                raise Blocked("private-file-changed")

    try:
        with locked_template(home) as sources:
            check_space(home)
            for path in (root, vm.parent, vm):
                path.mkdir(mode=0o700)
                folders[path] = check_folder(path, device, private=True)
            originals = {identity(os.fstat(s.fileno())) for s in sources.values()}
            for name, source in sources.items():
                validate()
                path = vm / name
                clone_file(source, path)
                expected = file_stamp(path, device)
                if expected[0] in originals:
                    raise Blocked("shared-file")
                copies[path] = expected
                verify_copy(source, path, expected)
            validate()
            for path, names in (
                (root, {"vms"}),
                (vm.parent, {TEMPLATE}),
                (vm, set(FILES)),
            ):
                if set(os.listdir(path)) != names:
                    raise Blocked("private-layout")
            check_space(root)
        yield dict(ENV, TART_HOME=str(root))
    finally:
        # Never recurse or remove a name we did not create and identify.
        validate()
        for path in copies:
            path.unlink()
        for path in reversed(folders):
            path.rmdir()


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
    check_space(home)
    # Firmlinks can hide the actual data volume from a parent walk.
    lines = read_command("/bin/df", "-P", str(home)).splitlines()
    if len(lines) != 2 or not lines[1].split():
        raise Blocked("volume")
    device = lines[1].split()[0].decode()
    if not re.fullmatch(r"/dev/disk[0-9]+(?:s[0-9]+)*", device):
        raise Blocked("volume")
    disk = plistlib.loads(read_command("/usr/sbin/diskutil", "info", "-plist", device))
    if not isinstance(disk, dict) or disk.get("FilesystemType") != "apfs":
        raise Blocked("requires-apfs")
    if disk.get("DeviceNode") != device or not isinstance(disk.get("MountPoint"), str):
        raise Blocked("volume")
    if Path(disk["MountPoint"]).stat().st_dev != home.stat().st_dev:
        raise Blocked("volume")
    return home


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
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--storage-only",
        action="store_true",
        help="Private clone test only / Csak privát másolatpróba",
    )
    modes.add_argument(
        "--probe",
        action="store_true",
        help="Synthetic socket test only / Csak szintetikus foglalatpróba",
    )
    args = parser.parse_args(argv)
    try:
        home = preflight()
        print("Preflight passed / Előellenőrzés rendben")
        if args.storage_only:
            with private_storage(home):
                pass
            print("Storage passed / Tároló rendben")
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
