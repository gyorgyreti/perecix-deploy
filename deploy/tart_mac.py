"""Owner macOS checks / Tulajdonosi macOS-próba."""

import argparse
import base64
import ctypes
import errno
import hashlib
import json
import os
import platform
import plistlib
import re
import secrets
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import home_transfer as transfer
from . import home_trial_stage as stage
from .home import IMAGE, PI_OUTPUTS
from .tart_probe import TEMPLATE, Blocked, record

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


def control_stamp(path, device):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_dev != device
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise Blocked("private-control-type")
    return stamp(info)


def discard_control(path, device, expected):
    if expected is None or control_stamp(path, device) != expected:
        raise Blocked("private-control-changed")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as check:
        check.settimeout(1)
        if check.connect_ex(str(path)) != errno.ECONNREFUSED:
            raise Blocked("private-control-active")
    owners = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-t", str(path)],
        check=False,
        cwd="/",
        env=ENV,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5,
    )
    if owners.returncode != 1 or owners.stdout or owners.stderr:
        raise Blocked("private-control-owner")
    if control_stamp(path, device) != expected:
        raise Blocked("private-control-changed")
    path.unlink()


@contextmanager
def private_storage(home, session=None):
    device = home.stat().st_dev
    root = home / (".probe-" + secrets.token_hex(8 if session else 16))
    name = TEMPLATE if session is None else session.name
    vm = root / "vms" / name
    mutable = False
    pins = ExitStack()
    folders = {}
    copies = {}

    def validate():
        for path, key in folders.items():
            if check_folder(path, device, private=True) != key:
                raise Blocked("private-folder-changed")
        for path, expected in copies.items():
            actual = file_stamp(path, device)
            if actual[0] != expected[0] or (not mutable and actual != expected):
                raise Blocked("private-file-changed")

    try:
        with locked_template(home) as sources:
            if session and session.update:
                session.update.proof.check_template(sources)
            if session and getattr(session, "probe", None):
                session.probe.check_template(sources)
            check_space(home)
            layout = [root, vm.parent, vm]
            if session:
                layout.extend([root / "tmp", root / "cache"])
                record(session.log, root=root.name, name=name)
            for path in layout:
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
                (root, {"vms", "tmp", "cache"} if session else {"vms"}),
                (vm.parent, {vm.name}),
                (vm, set(FILES)),
            ):
                if set(os.listdir(path)) != names:
                    raise Blocked("private-layout")
            check_space(root)
        if session:
            for path, expected in copies.items():
                pinned = pins.enter_context(open_checked(path, expected))
                if path.name == "config.json":
                    config = pinned
            record(
                session.log,
                folders=[(str(p.relative_to(root)), k) for p, k in folders.items()],
                files={p.name: v[0] for p, v in copies.items()},
            )
            validate()
            session.validate = validate
            mutable = True
        yield dict(ENV, TART_HOME=str(root))
        validate()
    finally:
        with pins:
            if session and not (session.stopped and session.exec_stopped):
                raise Blocked("stop-unconfirmed")
            # Never recurse or remove a name we did not create and identify.
            validate()
            if mutable:
                lock_config(config)
                entries = set(os.listdir(vm))
                if (
                    set(os.listdir(root)) != {"vms", "tmp", "cache"}
                    or set(os.listdir(vm.parent)) != {vm.name}
                    or os.listdir(root / "tmp")
                    or os.listdir(root / "cache")
                    or entries - set(FILES) - {"control.sock"}
                ):
                    raise Blocked("private-layout")
                if "control.sock" in entries:
                    discard_control(vm / "control.sock", device, session.control)
            if os.name == "nt":  # Fixture files cannot be removed while open.
                pins.close()
            validate()
            for path in copies:
                path.unlink()
            for path in reversed(folders):
                path.rmdir()
            if session:
                session.cleaned = True


def verified_tart(path, pin=None):
    binary = Path(path).resolve(strict=True)
    info = binary.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid not in (0, os.geteuid())
        or info.st_mode & 0o6022
    ):
        raise Blocked("binary-permissions")
    with open_checked(binary, stamp(info)) as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != (os.environ.get("PERECIX_TART_SHA256") if pin is None else pin):
        raise Blocked("binary-pin")
    return str(binary), stamp(info)


def preflight(*, boot=False, proof=None):
    if sys.platform != "darwin" or platform.machine() != "arm64" or os.geteuid() == 0:
        raise Blocked("requires-unprivileged-apple-silicon")
    home = Path(os.environ.get("TART_HOME", Path.home() / ".tart"))
    if proof is not None:
        home = proof.storage
    if not home.is_absolute():
        raise Blocked("absolute-storage-required")
    tart = shutil.which("tart", path="/opt/homebrew/bin:/usr/local/bin")
    if not tart:
        raise Blocked("missing-tart")
    # Homebrew installs a shell launcher. Pin and run the actual executable.
    launcher = Path(tart).resolve()
    if launcher.parent.name == "bin" and launcher.parent.parent.parent.name == "tart":
        tart = str(launcher.parents[1] / "libexec/tart.app/Contents/MacOS/tart")
    if boot:
        tart, expected = (
            verified_tart(tart) if proof is None else verified_tart(tart, proof.binary)
        )
    version = read_command(tart, "--version").decode().strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .()+_-]{0,79}", version):
        raise Blocked("version")
    if proof is not None and version != proof.version:
        raise Blocked("version-pin")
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
    return (home, tart, expected) if boot else home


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
            # Keep our duplicate open so Darwin cannot reset the peer
            # while the sender is exiting or mask a queued extra frame.
            peer.settimeout(max(0.001, deadline - time.monotonic()))
            try:
                frame = peer.recv(65536)
            except TimeoutError:
                if child.poll() not in (None, 0):
                    raise Blocked("child") from None
                raise Blocked("timeout") from None
            if frame != b"synthetic":
                raise Blocked("datagram-content")
            try:
                status = child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise Blocked("timeout") from None
            if status != 0:
                raise Blocked("child")
            peer.setblocking(False)
            try:
                peer.recv(65536)
            except (BlockingIOError, ConnectionResetError):
                return 1
            raise Blocked("datagram-count")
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


class Session:
    def __init__(self, log):
        self.log = log
        self.name = "p-" + secrets.token_hex(8)
        self.stopped = True
        self.exec_stopped = True
        self.control = None
        self.cleaned = False
        self.update = None


class Sink:
    def __init__(self):
        self.done = threading.Event()
        self.stopped = threading.Event()
        self.source = None
        self.requests = 0
        self.failed = False

    def drain(self, peer):
        try:
            peer.settimeout(0.05)
            while not self.done.is_set():
                try:
                    frame = peer.recv(65536)
                except ConnectionResetError:
                    if not self.stopped.is_set():
                        self.failed = True
                    return
                except TimeoutError:
                    continue
                if len(frame) < 14:
                    self.failed = True
                    return
                if self.source is None:
                    self.source = frame[6:12]
                elif self.source != frame[6:12]:
                    self.failed = True
                    return
                if (
                    len(frame) >= 42
                    and frame[12:22] == bytes.fromhex("08060001080006040001")
                    and frame[:6] == bytes([255]) * 6
                    and frame[22:38] == self.source + bytes(10)
                    and frame[38:42] == bytes([192, 0, 2, 1])
                ):
                    self.requests += 1
        except OSError:
            self.failed = True


def stop_child(child, *, vm=False):
    if child.poll() is None:
        if vm:
            child.send_signal(signal.SIGINT)
        else:
            child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=3)
    if child.poll() is None:
        raise Blocked("stop-unconfirmed")


# Prints one word. "changed" and "error-*" prove nothing, so only they may be
# measured again. A received frame is final.
ARP_CONTROL = """
import socket, sys
from pathlib import Path

name, address, index, bridge = sys.argv[1:]
net = Path("/sys/class/net")
mac = bytes.fromhex(address.replace(":", ""))
target = bytes([192, 0, 2, 1])
frame = bytes([255])*6 + mac + bytes.fromhex("08060001080006040001") + mac + bytes(10) + target

def measure():
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0) as sock:
        sock.bind((name, 0x0806))
        if (socket.if_nametoindex(name) != int(index) or sock.getsockname()[4] != mac
                or (net/name/"master").is_symlink()
                or {p.name for p in net.iterdir()} != {"lo", name} | ({bridge} if bridge != "-" else set())
                or (bridge != "-" and any((net/bridge/"brif").iterdir()))):
            return "changed"
        if sock.send(frame) != len(frame):
            return "error-send"
        sock.settimeout(2)
        try:
            sock.recv(65536)
        except TimeoutError:
            return "quiet"
        return "reply"

try:
    print(measure())
except OSError as exc:
    print("error-" + str(exc.errno))
"""


SETTLE = 2  # Seconds between two measurements of a changing guest network


class Unsettled(Blocked):
    """The guest network was still changing, so nothing was measured."""


ROOT = Path("/Library/Perecix/worker")
BINARY = "e507f4c21a5711ec1164c9117f05bdc9558d7bb1e7cda08d0f99ca803baee402"


def interpreter_digest():
    with open(sys.executable, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def installed():
    """Only the isolated, system-installed Worker may advertise this provider."""
    if sys.platform != "darwin":
        return False
    try:
        root = ROOT
        if (
            os.getuid() == 0
            or os.getuid() != os.geteuid()
            or platform.machine() != "arm64"
            or not sys.flags.isolated
            or not sys.flags.dont_write_bytecode
            or not sys.flags.no_site
            or Path(__file__) != root / "deploy/tart_mac.py"
        ):
            return False
        pending = [root]
        paths = list(root.parents)
        while paths or pending:
            descend = not paths
            path = pending.pop() if descend else paths.pop()
            info = path.lstat()
            if (
                info.st_uid
                or info.st_mode & 0o022
                or not (
                    stat.S_ISDIR(info.st_mode)
                    or stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1
                )
            ):
                return False
            if descend and stat.S_ISDIR(info.st_mode):
                pending.extend(path.iterdir())
        for name, module in tuple(sys.modules.items()):
            if (name == "deploy" or name.startswith("deploy.")) and not Path(
                module.__file__
            ).resolve(strict=True).is_relative_to(root / "deploy"):
                return False
        proof = _host_proof()
        preflight(boot=True, proof=proof)
        with locked_template(proof.storage) as sources:
            proof.check_template(sources)
        return True
    except Exception:  # noqa: BLE001 - incomplete installations cannot advertise
        return False


def snapshot(sources):
    return {k: stamp(os.fstat(v.fileno())) for k, v in sources.items()}


def template_pin(sources, snapshot):
    # Tart may touch config ctime during a status query. Reuse the locked fd.
    config = sources["config.json"]
    config.seek(0)
    digest = hashlib.sha256(config.read(1024**2 + 1)).hexdigest()
    return {
        **snapshot,
        "config.json": {"stamp": snapshot["config.json"][:3], "sha256": digest},
    }


@dataclass(frozen=True)
class _HostProof:
    storage: Path
    binary: str
    version: str
    template: bytes
    bootstrap: bytes
    package: bytes

    def check_template(self, sources):
        current = snapshot(sources)
        if transfer.guest.encode(current) == self.template:
            return  # Legacy proofs require exact stamps, including ctime.
        if transfer.guest.encode(template_pin(sources, current)) != self.template:
            raise Blocked("template-pin")


def _host_proof():
    if sys.platform != "darwin":
        raise Blocked("host-proof")
    path = ROOT / "tart-proof.json"
    pin = ROOT / "approved.sha256"
    info = pin.lstat()
    if (
        info.st_uid
        or info.st_mode & 0o222
        or not stat.S_ISREG(info.st_mode)
        or info.st_size != 64
    ):
        raise Blocked("owner-pin")
    for parent in path.parents:
        info = parent.lstat()
        if info.st_uid or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode):
            raise Blocked("proof-directory")
    info = path.lstat()
    if (
        info.st_uid
        or info.st_mode & 0o222
        or info.st_nlink != 1
        or not stat.S_ISREG(info.st_mode)
        or info.st_size > 180000
    ):
        raise Blocked("proof-file")
    with open_checked(path, stamp(info)) as stream:
        raw = stream.read(180001)
    if hashlib.sha256(raw).hexdigest() != pin.read_text("ascii"):
        raise Blocked("host-pin")
    data = transfer.guest.canonical(raw)
    if (
        data["verified"]
        != [
            "NetworkFD",
            "virtiofs-ro",
            "agent",
            "synthetic-boot",
        ]
        or data["binary"] != BINARY
        or data["python"] != interpreter_digest()
    ):
        raise Blocked("host-proof")
    bootstrap, package = (
        base64.b64decode(data[k], validate=True) for k in ("bootstrap", "package")
    )
    transfer.guest.verified(package)
    if transfer.guest.digest(bootstrap) != transfer.BOOTSTRAP:
        raise Blocked("bootstrap-pin")
    return _HostProof(
        Path(data["storage"]),
        data["binary"],
        data["version"],
        transfer.guest.encode(data["template"]),
        bootstrap,
        package,
    )


@dataclass(frozen=True)
class _Update:
    proof: _HostProof
    root: Path
    owned: dict
    receipt: bytes
    expected_seal: str
    task: dict
    run: str
    snapshot: dict
    stop: object = None
    report: object = lambda text: None

    def verify(self):
        if self.stop is not None and self.stop.is_set():
            raise Blocked("cancelled")
        stage.verify_owned(self.owned)
        if any(stamp(p.lstat()) != key for p, key in self.snapshot.items()):
            raise Blocked("stage-changed")

    def arguments(self, boot):
        return transfer.update_args(
            bootstrap=self.proof.bootstrap,
            package=self.proof.package,
            receipt=self.receipt,
            expected_seal=self.expected_seal,
            task=self.task,
            run=self.run,
            boot=boot,
        )


def stop_reason(exc):
    """Name the failed check for the log. Never repeat a message or a path."""
    if isinstance(exc, Blocked) and re.fullmatch("[A-Za-z0-9=_.-]{1,60}", str(exc)):
        return str(exc)
    place = "unknown"
    for frame in traceback.extract_tb(exc.__traceback__):
        if Path(frame.filename).parent == Path(__file__).parent:
            place = f"{Path(frame.filename).stem}.{frame.name}.{frame.lineno}"
    code = f"-{exc.errno}" if isinstance(exc, OSError) and exc.errno else ""
    return f"{type(exc).__name__}{code}-{place}"


def check_stage_space(parent, task):
    # The same bound as the staging and the export, but with the numbers named.
    files = task["build"]["files"]
    size = sum(files[name]["size"] for name in (IMAGE, *PI_OUTPUTS))
    need = stage.RESERVE + stage.LIMIT + size
    free = shutil.disk_usage(parent).free
    if free < need:
        raise Blocked(f"free-space-{free >> 30}GB-of-{(need >> 30) + 1}GB")


def run_update(
    *,
    parent,
    argv,
    cwd,
    home,
    task,
    run,
    docker,
    env,
    expected_seal,
    stop=None,
    report=lambda text: None,
):
    """Internal entry for an authenticated assignment and independently supplied seal."""
    try:
        proof = _host_proof()
        if (
            type(proof) is not _HostProof
            or run != task["run_id"]
            or task["step"] != "update"
        ):
            raise Blocked("assignment")
        storage, tart, expected = preflight(boot=True, proof=proof)
        check_stage_space(parent, task)
        if stop is not None and stop.is_set():
            raise Blocked("cancelled")
        root, receipt, seal, owned = stage.stage_bundle(
            parent, argv, cwd, home=home, task=task, docker=docker, env=env, stop=stop
        )
        try:
            if callable(expected_seal):
                expected_seal = expected_seal(receipt)
            if seal != expected_seal or any(
                c in str(root.relative_to(root.anchor)) for c in ":,\r\n"
            ):
                raise Blocked("stage")
            update = _Update(
                proof,
                root,
                owned,
                receipt,
                expected_seal,
                task,
                run,
                {p: stamp(p.lstat()) for p in owned},
                stop,
                report,
            )
            update.verify()
        except BaseException:
            stage.cleanup(owned)
            raise
        return _run_clone(storage, tart, expected, update)
    except Exception as exc:  # noqa: BLE001 - never retry an uncertain update
        return dict(transfer.guest.STOP, reason=stop_reason(exc))


def _execute_update(tart, session, args, options, watch, report):
    session.exec_stopped = False
    process = subprocess.Popen(
        [tart, "exec", session.name, *args],
        stdout=subprocess.PIPE,
        bufsize=0,
        **options,
    )
    try:
        data = bytearray()
        guest = transfer.guest
        left = guest.PROGRESS + guest.REPLY
        with process.stdout as stream:
            while True:
                if not select.select([stream], [], [], min(0.25, watch()))[0]:
                    continue
                chunk = os.read(stream.fileno(), guest.REPLY)
                if not chunk:
                    break
                left -= len(chunk)
                *lines, data = (data + chunk).split(b"\n")
                # Every canonical response is shorter than the hard read cap.
                if left <= 0 or len(data) >= guest.REPLY:
                    raise Blocked("output-limit")
                for line in lines:
                    report(guest.line(bytes(line)))
            while process.poll() is None:
                time.sleep(min(0.1, watch()))
            watch()
            if process.returncode:
                raise Blocked("update-exec")
            return transfer.read_result(bytes(data))
    finally:
        stop_child(process)
        session.exec_stopped = True


def boot(session, env, tart, expected):
    if session.update and session.update.proof != _host_proof():
        raise Blocked("host-proof")
    deadline = time.monotonic() + 300
    sink = Sink()
    peer, endpoint = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    options = {
        "cwd": "/",
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise Blocked("vm-timeout")
        if sink.failed or not thread.is_alive():
            raise Blocked("discard-failed")
        if session.update:
            session.validate()
            session.update.verify()
        if stamp(os.stat(tart)) != expected:
            raise Blocked("binary-changed")
        return left

    def agent(*args, retry=False):
        next_status = 0
        while True:
            if child.poll() is not None:
                raise Blocked("early-exit")
            limit = min(5 if retry else 20, remaining())
            try:
                result = subprocess.run(
                    [tart, "exec", session.name, *args],
                    stdout=subprocess.PIPE,
                    timeout=limit,
                    check=False,
                    **options,
                )
            except subprocess.TimeoutExpired:
                failure = "timeout"
                if not retry:
                    raise Blocked(f"agent-{phase}-timeout") from None
            else:
                remaining()
                if child.poll() is not None:
                    raise Blocked("early-exit")
                if result.returncode == 0:
                    return result.stdout.strip()
                failure = f"exit={result.returncode}"
                if not retry:
                    raise Blocked(f"agent-{phase}-{failure}")
            left = remaining()
            elapsed = int(300 - left)
            if elapsed >= next_status:
                print(
                    f"Agent várakozás / Waiting for agent {elapsed}/300s ({failure})",
                    flush=True,
                )
                next_status = elapsed + 15
            time.sleep(min(0.5, remaining()))

    with peer, endpoint:
        thread = threading.Thread(target=sink.drain, args=(peer,), daemon=True)
        thread.start()
        try:
            fd = endpoint.fileno()
            remaining()
            share = []
            if session.update:
                share = [f"--dir=trial:{session.update.root}:ro"]
            elif session.probe:
                share = [f"--dir=trial:{session.probe.path}:ro"]
            session.stopped = False
            child = subprocess.Popen(
                [tart, "run", session.name, "--no-graphics", f"--net-fd={fd}", *share],
                pass_fds=(fd,),
                stdout=subprocess.DEVNULL,
                **options,
            )
            try:
                # Retain the duplicate through stop_child and drain join.
                # A reset during active monitoring must still fail closed.
                record(session.log, pid=child.pid)
                phase = "uname"
                print("VM indítása / Starting VM (300s)", flush=True)
                if agent("/usr/bin/uname", "-m", retry=True) != b"aarch64":
                    raise Blocked("guest-arch")
                phase = "boot-id"
                print("Agent elérhető / Agent ready", flush=True)
                read_id = ("/usr/bin/cat", "/proc/sys/kernel/random/boot_id")
                token = agent(*read_id)
                if not re.fullmatch(
                    rb"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", token
                ):
                    raise Blocked("boot-id")
                record(session.log, boot=token.decode())
                root = ("/usr/bin/sudo", "-n", "--")
                phase = "root"
                if agent(*root, "/usr/bin/id", "-u") != b"0":
                    raise Blocked("guest-root")
                ip = (*root, "/usr/sbin/ip", "-j")

                def network(previous=None):
                    links = json.loads(agent(*ip, "-d", "link", "show"))
                    if (
                        not isinstance(links, list)
                        or len(links) not in (2, 3)
                        or not all(
                            isinstance(x, dict) and "master" not in x for x in links
                        )
                    ):
                        raise Blocked("adapters")
                    if (
                        len(
                            [
                                x
                                for x in links
                                if x.get("ifname") == "lo"
                                and x.get("link_type") == "loopback"
                            ]
                        )
                        != 1
                    ):
                        raise Blocked("loopback")
                    devices = [x for x in links if x.get("ifname") != "lo"]
                    bridge = "-"
                    if len(devices) == 2:
                        docker = next(
                            (x for x in devices if x.get("ifname") == "docker0"), {}
                        )
                        info = docker.get("linkinfo")
                        if (
                            not isinstance(info, dict)
                            or info.get("info_kind") != "bridge"
                            or docker.get("link_type") != "ether"
                            or docker.get("operstate") != "DOWN"
                        ):
                            raise Unsettled("bridge")
                        devices.remove(docker)
                        bridge = "docker0"
                    nic = devices[0]
                    name = nic.get("ifname")
                    if (
                        nic.get("link_type") != "ether"
                        or "linkinfo" in nic
                        or "link_index" in nic
                        or type(nic.get("ifindex")) is not int
                        or not isinstance(name, str)
                        or not re.fullmatch("en[a-z0-9]+|eth[0-9]+", name)
                    ):
                        raise Blocked("ethernet")
                    counts = []
                    for family in ("-4", "-6"):
                        routes = json.loads(
                            agent(*ip, family, "route", "show", "table", "all")
                        )
                        if not isinstance(routes, list) or any(
                            not isinstance(r, dict)
                            or r.get("dev")
                            not in (
                                ("lo", name, bridge) if bridge != "-" else ("lo", name)
                            )
                            or "via" in r
                            or "nhid" in r
                            or (
                                r.get("dev") == "docker0"
                                and r.get("protocol") != "kernel"
                            )
                            or "gateway" in r
                            or r.get("dst") in (None, "default", "0.0.0.0/0", "::/0")
                            or "nexthops" in r
                            for r in routes
                        ):
                            raise Blocked("routes")
                        counts.append(len(routes))
                    record(session.log, ethernet=1, routes=counts)
                    if previous and nic.get("address") != previous[1]:
                        raise Blocked("guest-changed-mac")
                    if not sink.source or nic.get("address") != sink.source.hex(":"):
                        raise Blocked("adapter-control")
                    return name, nic["address"], str(nic["ifindex"]), bridge

                print("Hálózat és ARP / Network and ARP", flush=True)

                def isolated():
                    nonlocal phase
                    phase = "network"
                    adapter = network()
                    phase = "arp"
                    before = sink.requests
                    report = agent(
                        *root,
                        "/usr/bin/python3",
                        "-I",
                        "-B",
                        "-S",
                        "-c",
                        ARP_CONTROL,
                        *adapter,
                    ).decode("ascii", "replace")
                    if re.fullmatch("changed|error-[a-z0-9]{1,8}", report):
                        raise Unsettled(f"arp-{report}")
                    if report != "quiet" or sink.requests != before + 1:
                        raise Blocked("arp-control")
                    phase = "network-recheck"
                    current = network(adapter)
                    # Both snapshots validate the optional idle docker0 independently.
                    for i, field in enumerate(("name", "mac", "ifindex")):
                        if current[i] != adapter[i]:
                            raise Blocked(f"guest-changed-{field}")

                # Docker may still be creating its idle bridge during boot.
                # Success always takes one complete, undisturbed measurement.
                for left in reversed(range(15)):
                    try:
                        isolated()
                        break
                    except Unsettled as exc:
                        if not left:
                            raise
                        print(f"Újramérés / Measuring again ({exc})", flush=True)
                        time.sleep(min(SETTLE, remaining()))
                phase = "boot-id-recheck"
                if agent(*read_id) != token:
                    raise Blocked("guest-changed-boot-id")
                remaining()
                if session.probe:
                    phase = "facts"
                    session.probe.facts(agent, root)
                assigned = session.update or session.probe
                if assigned:
                    args = assigned.arguments(token.decode())
                    remaining()
                    deadline = time.monotonic() + (3900 if session.update else 600)

                    def watch():
                        left = remaining()
                        if child.poll() is not None:
                            raise Blocked("early-exit")
                        return left

                    watch()
                    return _execute_update(
                        tart, session, args, options, watch, assigned.report
                    )
            finally:
                try:
                    session.validate()
                    root = Path(env["TART_HOME"])
                    control = root / "vms" / session.name / "control.sock"
                    if child.poll() is None:
                        session.control = control_stamp(control, root.stat().st_dev)
                finally:
                    stop_child(child, vm=True)
                    session.stopped = True
                    sink.stopped.set()
                if child.poll() != 0:
                    raise Blocked("vm-stop-failed")
        finally:
            sink.done.set()
            thread.join(1)
            if thread.is_alive() or sink.failed:
                raise Blocked("discard-failed")


def _run_clone(home, tart, expected, update=None, *, probe=None):
    journal = home / ".vm-probe.lock"
    try:
        fd = os.open(journal, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        if update:
            stage.cleanup(update.owned)
        raise
    key = identity(os.fstat(fd))
    session = Session(os.fdopen(fd, "w", encoding="ascii"))
    try:
        session.update = update
        session.probe = probe
        with session.log, private_storage(home, session) as env:
            result = boot(session, env, tart, expected)
        if not (session.cleaned and session.stopped and session.exec_stopped):
            raise Blocked("cleanup-unconfirmed")
        return result
    finally:
        if session.cleaned:
            if identity(journal.lstat()) != key:
                raise Blocked("journal-changed")
            if update:
                stage.cleanup(update.owned)
            journal.unlink()


def vm_probe(home, tart, expected):
    _run_clone(home, tart, expected)
    print(
        "One Ethernet adapter, no default route, ARP discarded / Egy Ethernet-adapter, nincs alapútvonal, ARP eldobva"
    )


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
    modes.add_argument(
        "--vm-probe",
        action="store_true",
        help="Synthetic VM only / Csak szintetikus VM",
    )
    args = parser.parse_args(argv)
    try:
        if args.vm_probe:
            vm_probe(*preflight(boot=True))
            print(
                "Synthetic boot and agent passed / Szintetikus indulás és agent rendben"
            )
            return 0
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
