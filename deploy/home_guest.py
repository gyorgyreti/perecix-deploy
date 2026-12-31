"""One authenticated assignment per exclusive, disposable guest. Never run on the host."""

import hashlib
import os
import re
import subprocess
import threading
import traceback
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import UUID

from . import home_import as guest
from . import home_receive as receive
from .home_evidence import require
from .home_trial_stage import SOURCES, private

IDS = ("run_id", "id", "web_id", "payload_id", "build_id")
FIELDS = {*IDS, "repo", "step", "version", "sha", "batch", "web", "payload", "build"}
PATH = "/usr/bin:/bin"
DETAIL = 1500
PROGRESS = 60000


CONTAINER_MARKERS = (
    Path("/.dockerenv"),
    Path("/run/.containerenv"),
    Path("/run/systemd/container"),
)


def trace(exc):
    """Name the failed check by function and line. Never repeat its message."""
    code = getattr(exc, "errno", None) or getattr(exc, "returncode", None)
    places = [
        f"{Path(f.filename).stem}.{f.name}.{f.lineno}"
        for f in traceback.extract_tb(exc.__traceback__)
        if Path(f.filename).parent == Path(__file__).parent
    ]
    text = " > ".join([type(exc).__name__ + (f"-{code}" if code else ""), *places])
    errors = getattr(exc, "stderr", None)
    if type(errors) is bytes:  # Only the guest's own system tools
        text += "\n" + errors[-400:].decode("ascii", "replace")
    return text


def tail(path):
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - DETAIL))
            return stream.read(DETAIL).decode("ascii", "replace")
    except OSError:
        return ""


def follow(path, send, done):
    """Pass on each line of the trial as it is written, up to a fixed total."""
    left, rest, ended = PROGRESS, b"", False
    with path.open("rb") as stream:
        while not ended:
            ended = done.wait(1)
            while part := stream.read(1 << 16):
                *lines, rest = (rest + part).split(b"\n")
                for line in (*lines, rest) if ended else lines:
                    text = re.sub(rb"[^ -~]", b"?", line.strip())[:200]
                    left -= len(text) + 3
                    if text and left > 0:
                        send(b"+ " + text + b"\n")
                rest = b"" if ended else rest[-4096:]


@contextmanager
def progress(path, send):
    if send is None:
        yield
        return

    def run():
        # A lost line must not decide the trial.
        with suppress(OSError):
            follow(path, send, done)

    done = threading.Event()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def _preflight(boot):
    require(guest.current_boot() == boot)
    require(os.getgid() == os.getegid() == 0)
    require(not any(p.name.startswith("perecix-update-") for p in guest.ROOT.iterdir()))
    for path in (*CONTAINER_MARKERS, guest.MARKER, guest.STAGE, receive.MOUNT):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise ValueError("Unexpected guest state")
    result = subprocess.run(
        ["/usr/bin/systemd-detect-virt", "--container"],
        env={"PATH": PATH},
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )
    require(result.returncode == 1 and result.stdout == b"none\n")
    for parent in (guest.MARKER.parent, guest.ROOT, receive.MOUNT.parent):
        require(parent.resolve(strict=True) == parent)
    private(guest.MARKER.parent)
    private(receive.MOUNT.parent)
    guest.space()


def _claim(boot, task_id):
    data = f"{boot} {task_id}".encode("ascii")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(guest.MARKER, flags, 0o600)
    try:
        require(os.write(fd, data) == len(data))
    finally:
        os.close(fd)
    guest.check_marker(boot, task_id)


def run_update(*, run, task, boot, receipt, expected_seal, send=None):
    """Trusted guest agent only. Every outcome is terminal and requires clone discard."""

    detail, log = "", None
    try:
        require(type(task) is dict and task.keys() == FIELDS)
        require(type(run) is str and run == task["run_id"])
        require(type(boot) is str and str(UUID(boot, version=4)) == boot)
        require(
            type(expected_seal) is str and re.fullmatch("[0-9a-f]{64}", expected_seal)
        )
        ids = [task[key] for key in IDS]
        require(all(type(v) is str and re.fullmatch("[0-9a-f]{32}", v) for v in ids))
        require(len({*ids, boot.replace("-", "")}) == len(ids) + 1)
        _, files, _ = receive.validate(receipt, expected_seal, task, boot)
        _preflight(boot)
        _claim(boot, task["id"])
        checkout, imported = receive.receive_bundle(
            receipt, expected_seal=expected_seal, task=task, boot=boot
        )
        # The guest's image store may use an ID of its own (home_import.loaded_id).
        require(
            type(imported) is dict
            and imported.keys() == {"HOME_WORKSHOP_ID", "PERECIX_BOOT_TAG"}
            and re.fullmatch("sha256:[0-9a-f]{64}", imported["HOME_WORKSHOP_ID"])
            and imported["PERECIX_BOOT_TAG"] == task["build"]["PERECIX_BOOT_TAG"]
        )
        guest.guest(boot, task["id"])
        require(
            checkout == guest.STAGE / "checkout"
            and checkout.resolve(strict=True) == checkout
        )
        private(checkout, root=True)
        # Recheck the executable tree after import, including absence of extra modules.
        receive.inventory_checkout(checkout, files)
        for name in (*SOURCES, "data/boot/trial.json"):
            item = files[name]
            with receive.source(checkout / name, item["size"]) as stream:
                require(
                    hashlib.sha256(stream.read(item["size"] + 1)).hexdigest()
                    == item["sha256"]
                )
        guest.space()
        log = guest.STAGE / "update.log"
        with log.open("xb") as output, progress(log, send):
            result = subprocess.run(
                [
                    "python3",
                    "-m",
                    "tools.boot_env",
                    "update",
                    "--trial-id",
                    task["id"],
                    "--manifest",
                    "data/boot/trial.json",
                ],
                cwd=checkout,
                env={
                    "PATH": PATH,
                    "PYTHONNOUSERSITE": "1",
                    "PYTHONUNBUFFERED": "1",
                    **imported,
                },
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                close_fds=True,
                start_new_session=True,
                timeout=3600,
            )
        require(type(result.returncode) is int)
        status = "passed" if result.returncode == 0 else "failed"
    except subprocess.TimeoutExpired as exc:
        status, detail = "timeout", trace(exc)
    except Exception as exc:  # noqa: BLE001 - only the place of the failed check
        status, detail = "stopped", trace(exc)
    if log is not None:
        detail = tail(log) + ("\n" + detail if detail else "")
    detail = re.sub(r"[^\n -~]", "?", detail)[-DETAIL:]
    return {"status": status, "retry": False, "detail": detail}
