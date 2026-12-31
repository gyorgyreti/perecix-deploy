"""Receive a single authenticated bundle in an exclusive disposable Linux guest."""

import errno
import json
import os
import re
import shutil
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path

from . import home_import as guest
from .home import IMAGE, PI_OUTPUTS
from .home_evidence import identity, require, seal, trial_origin
from .home_export import RESERVE, parse
from .home_stage_paths import remember, verify_owned
from .home_trial_stage import SOURCES, metadata, open_input, private, stamp, write

MOUNT = Path("/mnt/perecix-trial")
TAG = "com.apple.virtio-fs.automount"
FLAGS = "ro,nodev,nosuid,noexec"


def encoded(value):
    return json.dumps(value, sort_keys=True).encode()


def validate(receipt, expected_seal, task, boot):
    require(type(receipt) is bytes and len(receipt) <= 40000)
    record = parse(receipt)
    require(task["step"] == "update")
    require(re.fullmatch("[a-f0-9]{32}", task["build_id"]))
    trial_origin(task)
    build = task["build"]
    archive = record["archive"]
    require(archive["workshop"] == build["workshop"])
    guest.validate_archive_record(
        encoded(archive),
        expected_seal=archive["manifest_sha256"],
        run=task["run_id"],
        task=task["id"],
        boot=boot,
    )
    require(
        set(record["files"])
        == {*SOURCES, IMAGE, *PI_OUTPUTS, "data/boot/trial.json", "workshop.tar"}
    )
    files = {}
    for name in SOURCES:
        item = record["files"][name]
        require(type(item["size"]) is int and 0 <= item["size"] <= 1 << 20)
        require(re.fullmatch("[a-f0-9]{64}", item["sha256"]))
        files[name] = {"size": item["size"], "sha256": item["sha256"]}
    inputs = {}
    for name in (IMAGE, *PI_OUTPUTS):
        item = build["files"][name]
        require(type(item["size"]) is int and item["size"] > 0)
        files[name] = inputs[Path(name).name] = item
    require(files[IMAGE]["size"] <= 7 << 30)
    files["data/boot/trial.json"] = metadata(json.dumps(inputs, sort_keys=True).encode("ascii"))
    files["workshop.tar"] = {key: archive[key] for key in ("size", "sha256")}
    body = dict(
        identity(task),
        files=files,
        build_id=task["build_id"],
        build_manifest_sha256=build["manifest_sha256"],
        workshop=build["workshop"],
        archive=archive,
    )
    sealed = seal(body)
    require(receipt == encoded(sealed) and expected_seal == sealed["manifest_sha256"])
    return encoded(body), files, archive


def check_mount(lines):
    found = []
    for line in lines:
        left, right = line.split(" - ", 1)
        fields = left.split()
        kind, source, _ = right.split()
        point = fields[4]
        require(not point.startswith(str(MOUNT) + "/"))
        if kind == "virtiofs" or point == str(MOUNT):
            require(
                (point, fields[3], kind, source) == (str(MOUNT), "/", "virtiofs", TAG)
            )
            options = set(fields[5].split(","))
            require(set(FLAGS.split(",")) <= options and "rw" not in options)
            found.append(point)
    require(len(found) == 1)


def probe(directory):
    fd = os.open(
        directory / ".write-control",
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
        0o600,
    )
    os.close(fd)


@contextmanager
def mounted():
    require(MOUNT.parent.resolve(strict=True) == MOUNT.parent)
    private(MOUNT.parent)
    MOUNT.mkdir(mode=0o700)
    env = {"PATH": "/usr/bin:/bin"}
    subprocess.run(
        ["/usr/bin/mount", "-t", "virtiofs", "-o", FLAGS, TAG, str(MOUNT)],
        check=True,
        timeout=15,
        env=env,
    )
    try:
        check_mount(Path("/proc/self/mountinfo").read_text().splitlines())
        require(os.statvfs(MOUNT).f_flag & os.ST_RDONLY)
        require(entries(MOUNT) == ["trial"])
        share = MOUNT / "trial"
        require(stat.S_ISDIR(share.lstat().st_mode))
        probe(guest.STAGE)
        (guest.STAGE / ".write-control").unlink()
        try:
            probe(share)
        except OSError as exc:
            require(exc.errno == errno.EROFS)
        else:
            raise ValueError("Writable trial share")
        yield share
    finally:
        subprocess.run(["/usr/bin/umount", str(MOUNT)], check=True, timeout=15, env=env)
        MOUNT.rmdir()


def entries(path):
    fd = open_input(path, folder=True)
    try:
        return os.listdir(fd)
    finally:
        os.close(fd)


def inventory(root, files):
    _inventory(root, (*files, "manifest.json"))


def inventory_checkout(root, files):
    _inventory(root, files.keys() - {"workshop.tar"})


def _inventory(root, names):
    tree = {}
    for name in names:
        branch = tree
        for part in name.split("/"):
            branch = branch.setdefault(part, {})
    device = root.lstat().st_dev

    def visit(path, branch):
        info = path.lstat()
        require(info.st_dev == device)
        if branch:
            require(stat.S_ISDIR(info.st_mode))
            require(set(entries(path)) == branch.keys())
            for part, children in branch.items():
                visit(path / part, children)
        else:
            stamp(info)

    visit(root, tree)


@contextmanager
def source(path, size):
    before = stamp(path.lstat())
    require(before[2] == size)
    with os.fdopen(open_input(path), "rb") as stream:
        require(stamp(os.fstat(stream.fileno())) == before)
        yield stream
        require(stamp(os.fstat(stream.fileno())) == before == stamp(path.lstat()))


def receive_bundle(receipt, *, expected_seal, task, boot):
    """Trusted caller authenticates clone, assignment, receipt and seal separately.
    Discard the guest on any failure. No candidate code is imported or run.
    """
    raw, files, archive = validate(receipt, expected_seal, task, boot)
    guest.check_marker(boot, task["id"])
    require(guest.ROOT.resolve(strict=True) == guest.ROOT)
    guest.STAGE.mkdir(mode=0o700)
    guest.guest(boot, task["id"])
    checkout = guest.STAGE / "checkout"
    owned = {}
    remember(guest.STAGE, owned)
    with mounted() as root:
        inventory(root, files)
        with source(root / "manifest.json", len(raw)) as stream:
            require(stream.read(len(raw) + 1) == raw)
        require(
            shutil.disk_usage(guest.STAGE).free
            >= RESERVE + sum(x["size"] for x in files.values())
        )
        for name, item in files.items():
            dest = guest.STAGE if name == "workshop.tar" else checkout
            with source(root / name, item["size"]) as stream:
                write(dest / name, stream, item, owned)
        inventory(root, files)
        verify_owned(owned)
        guest.space()
    result = guest.import_workshop(
        encoded(archive),
        expected_seal=archive["manifest_sha256"],
        run=task["run_id"],
        task=task["id"],
        boot=boot,
    )
    return checkout, result
