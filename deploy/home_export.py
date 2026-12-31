"""Offline export of a verified Home workshop. No daemon discovery or import."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
from pathlib import Path

from .home import invalid_number, unique_fields, workshop_identity
from .home_stage_paths import cleanup, remember, verify_owned

LIMIT = 16 << 30
RESERVE = 32 << 30
BLOCK = 1 << 20
BLOB = "blobs/sha256/"


def check(ok):
    if not ok:
        raise ValueError("Invalid workshop export")


def parse(data):
    return json.loads(
        data.decode("utf8"),
        object_pairs_hook=unique_fields,
        parse_constant=invalid_number,
    )


def members(stream):
    # Read plain tar headers directly. Reject extension records, links and hidden tails.
    files = {}
    directories = set()
    seen = set()
    while True:
        header = stream.read(512)
        if header == bytes(512):
            check(stream.read(512) == bytes(512))
            while chunk := stream.read(BLOCK):
                check(len(chunk) % 512 == 0 and not any(chunk))
            return files, directories
        check(len(header) == 512)
        item = tarfile.TarInfo.frombuf(header, "ascii", "strict")
        name = item.name
        check(
            name not in seen
            and len(seen) < 512
            and item.size >= 0
            and not item.linkname
        )
        seen.add(name)
        if item.isdir():
            check(item.size == 0)
            directories.add(name)
            continue
        check(item.type in (b"0", b"\0"))
        files[name] = (stream.tell(), item.size)
        check(item.size <= LIMIT)
        stream.seek((item.size + 511) // 512 * 512, 1)


def verify_archive(stream, pin):
    """Accept only tagless, single-image Docker saves with raw layers."""
    check(0 < stream.seek(0, 2) <= LIMIT)
    stream.seek(0)
    files, directories = members(stream)
    used = set()

    def read(name, metadata=True, *, expected=None):
        check(name in files)
        used.add(name)
        offset, size = files[name]
        stream.seek(offset)
        if metadata:
            check(size <= BLOCK)
            data = stream.read(size)
            check(len(data) == size)
            digest = hashlib.sha256(data)
        else:
            digest = hashlib.sha256()
            while size:
                part = stream.read(min(size, BLOCK))
                check(part)
                size -= len(part)
                digest.update(part)
        if name.startswith(BLOB):
            check(name == BLOB + digest.hexdigest())
        if expected is not None:
            check(digest.hexdigest() == expected)
        if metadata:
            return parse(data)
        return "sha256:" + digest.hexdigest()

    rows = read("manifest.json")
    check(isinstance(rows, list) and len(rows) == 1)
    row = rows[0]
    check(
        set(row) <= {"Config", "Layers", "RepoTags", "LayerSources"}
        and row.get("RepoTags") in (None, [])
        and row.get("LayerSources") in (None, {})
    )
    check(re.fullmatch("sha256:[a-f0-9]{64}", pin["id"]))
    sha = pin["id"][7:]
    config = row["Config"]
    classic = config == sha + ".json"
    check(classic or config == BLOB + sha)
    spec = read(config, expected=sha)
    check(len({key.casefold() for key in spec}) == len(spec))
    check(
        spec["os"] == "linux"
        and spec["architecture"] == "arm64"
        and spec.get("variant", "v8") in ("", "v8")
    )
    layers = row["Layers"]
    check(
        isinstance(layers, list)
        and 0 < len(layers) <= 128
        and len(set(layers)) == len(layers)
    )
    if classic:
        # Moby 20.10 uses v1 image IDs for directories, not layer digests.
        parent = ""
        ids = set()
        for name in layers:
            check(re.fullmatch("[a-f0-9]{64}/layer[.]tar", name))
            layer = name[:64]
            ids.add(layer)
            legacy = read(layer + "/json")
            check(
                isinstance(legacy, dict)
                and legacy.get("id") == layer
                and legacy.get("parent", "") == parent
            )
            version = layer + "/VERSION"
            check(version in files and files[version][1] == 3)
            stream.seek(files[version][0])
            check(stream.read(3) == b"1.0")
            used.add(version)
            parent = layer
        check(directories <= ids)
        if "repositories" in files:
            check(read("repositories") == {})
    else:
        check(directories <= {"blobs", "blobs/sha256"})
        check(all(re.fullmatch(BLOB + "[a-f0-9]{64}", name) for name in layers))
    root = spec["rootfs"]
    check(
        root["type"] == "layers"
        and root["diff_ids"] == [read(name, False) for name in layers]
    )

    def descriptor(desc):
        check(set(desc) <= {"mediaType", "digest", "size", "platform"})
        if "platform" in desc:
            platform = desc["platform"]
            check(
                platform["os"] == "linux"
                and platform["architecture"] == "arm64"
                and platform.get("variant", "v8") == "v8"
            )
        check(re.fullmatch("sha256:[a-f0-9]{64}", desc["digest"]))
        name = BLOB + desc["digest"][7:]
        check(name in files and desc["size"] == files[name][1])
        return name

    if not classic and "index.json" in files:
        check(read("oci-layout") == {"imageLayoutVersion": "1.0.0"})
        index = read("index.json")
        check(
            set(index) <= {"mediaType", "schemaVersion", "manifests"}
            and index["schemaVersion"] == 2
        )
        entries = index["manifests"]
        check(isinstance(entries, list) and len(entries) == 1)
        manifest = read(descriptor(entries[0]))
        check(
            set(manifest) <= {"mediaType", "schemaVersion", "config", "layers"}
            and manifest["schemaVersion"] == 2
        )
        check(
            descriptor(manifest["config"]) == config
            and [descriptor(d) for d in manifest["layers"]] == layers
        )
    check(used == files.keys())
    return root["diff_ids"]


def export_workshop(parent, *, docker, env, pin, owned=None, stop=None):
    """Pass the original CLI argv prefix, environment and verified build pin."""
    check(pin == workshop_identity(env["PERECIX_BOOT_TAG"], env["HOME_WORKSHOP_ID"]))
    parent = Path(parent)
    check(
        parent.is_absolute()
        and parent.resolve(strict=True) == parent
        and parent.is_dir()
    )
    if os.name == "posix":
        info = parent.stat()
        check(info.st_uid == os.getuid() and not info.st_mode & 0o022)
    check(shutil.disk_usage(parent).free >= LIMIT + RESERVE)
    raw = subprocess.check_output(
        [*docker, "image", "inspect", pin["id"]],
        env=env,
        timeout=10,
        stderr=subprocess.DEVNULL,
    )
    check(len(raw) <= BLOCK)
    rows = parse(raw)
    check(isinstance(rows, list) and len(rows) == 1)
    image = rows[0]
    tags = image["RepoTags"]
    check(
        image["Id"] == pin["id"]
        and image["Os"] == "linux"
        and image["Architecture"] == "arm64"
        and image.get("Variant", "v8") in ("", "v8")
        and isinstance(tags, list)
        and all(isinstance(tag, str) for tag in tags)
        and tags.count(pin["tag"]) == 1
    )
    standalone = owned is None
    if standalone:
        stage = Path(tempfile.mkdtemp(dir=parent, prefix=".workshop-"))
        owned = {}
        remember(stage, owned)
        check(stage.stat().st_dev == parent.stat().st_dev)
    else:
        check(next(iter(owned)) == parent)
        verify_owned(owned)
        stage = parent
    path = stage / "workshop.tar"
    try:
        digest = hashlib.sha256()
        size = 0
        with open(path, "x+b", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
            remember(path, owned, os.fstat(stream.fileno()))
            cmd = [*docker, "image", "save", pin["id"]]
            with subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            ) as proc:

                def watchdog():
                    for _ in range(2400):
                        if finished.wait(0.25):
                            return
                        if stop is not None and stop.is_set():
                            break
                    proc.kill()

                finished = threading.Event()
                timer = threading.Thread(target=watchdog)
                timer.start()
                try:
                    while part := proc.stdout.read(BLOCK):
                        size += len(part)
                        check(size <= LIMIT)
                        digest.update(part)
                        stream.write(part)
                    check(proc.wait() == 0 and (stop is None or not stop.is_set()))
                finally:
                    finished.set()
                    timer.join()
                    if proc.poll() is None:
                        proc.kill()
            verify_archive(stream, pin)
            check(shutil.disk_usage(stage).free >= RESERVE)
        verify_owned(owned)
        return path, {"workshop": dict(pin), "size": size, "sha256": digest.hexdigest()}
    except BaseException:
        if standalone:
            cleanup(owned)
        raise
