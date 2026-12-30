"""Local publication preparation for an already validated Home release run."""

import gzip
import hashlib
import json
import os
import zlib
from copy import deepcopy
from pathlib import Path

from . import home_evidence as ev
from . import home_signing
from .home import IMAGE
from .home_handoff import _verify, present


def asset_size(size):
    ev.require(type(size) is int and 0 < size < 2**31)


def publication_inputs(home, root, run, host, trusted_keys):
    """Return seven verified originals and a pending image, never upload authority."""
    steps = run["steps"]
    ev.require(len(f"perecix-home-{run['version']}-linux-arm64.update") <= 255)
    sign = steps["sign"]
    ev.require(steps["publish"]["state"] == "waiting")
    ev.require(all(s["state"] == "success" for k, s in steps.items() if k != "publish"))
    ev.require(
        "request" in sign and home_signing.reconcile(run) == "awaiting_publication"
    )
    downloads = _verify(home, root, run, host, trusted_keys, publication=True)
    originals = sign["evidence"]["files"]
    home_signing.companion(
        run, {"RELEASE.json": originals["RELEASE.json"], **downloads}
    )
    return expected_inputs(run)


def expected_inputs(run):
    from .home import RUNTIMES

    steps = run["steps"]
    sign = steps["sign"]
    files = steps["build"]["evidence"]["files"]
    assets = {
        **sign["evidence"]["files"],
        "app.tar.gz": files["data/controller/app.tar.gz"],
        **{
            f"{p}-runtime.tar.gz": files[f"data/controller/{p}/runtime.tar.gz"]
            for p in RUNTIMES
        },
    }
    ev.require(len(assets) == 7)
    for receipt in assets.values():
        asset_size(receipt["size"])
    build = steps["build"]["evidence"]
    return ev.seal(
        deepcopy(
            {
                "schema": 1,
                "source": home_signing.request(run),
                "output_id": sign["binding"]["output_id"],
                "signed_manifest_sha256": sign["evidence"]["manifest_sha256"],
                "assets": assets,
                "pending_image": {
                    "name": f"perecix-home-{run['version']}-linux-arm64.img.gz",
                    "raw": build["files"][IMAGE],
                },
            }
        )
    )


CHUNK = 1024 * 1024
LIMIT = 2**31


def _protected(home, path, directory=False):
    current = home
    parts = path.relative_to(home).parts
    for i, part in enumerate(("", *parts)):
        current = ev.checked(current / part, directory or i < len(parts))
        if os.name == "posix":
            info = current.lstat()
            ev.require(info.st_uid == os.getuid() and not info.st_mode & 0o022)
    return current


class _Writer:
    def __init__(self, stream):
        self.stream = stream
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data):
        self.size += len(data)
        ev.require(self.size < LIMIT)
        ev.require(self.stream.write(data) == len(data))
        self.digest.update(data)
        return len(data)


def _compress(raw, target, pin):
    ev.require(LIMIT > 10)
    digest = hashlib.sha256()
    size = 0
    with raw.open("rb") as source, target.open("xb") as stream:
        writer = _Writer(stream)
        with gzip.GzipFile(
            filename="", mode="wb", fileobj=writer, mtime=0, compresslevel=9
        ) as output:
            while data := source.read(CHUNK):
                size += len(data)
                ev.require(size <= pin["size"])
                digest.update(data)
                output.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    ev.require(0 < size == pin["size"] and digest.hexdigest() == pin["sha256"])
    return {"size": writer.size, "sha256": writer.digest.hexdigest()}


def _image_receipt(path, pin):
    size = path.stat().st_size
    asset_size(size)
    decoder = zlib.decompressobj(31)
    compressed, raw = hashlib.sha256(), hashlib.sha256()
    count = total = 0
    with path.open("rb") as stream:
        while data := stream.read(CHUNK):
            total += len(data)
            ev.require(total <= size)
            compressed.update(data)
            while data:
                block = decoder.decompress(data, CHUNK)
                count += len(block)
                ev.require(count <= pin["size"] and not decoder.unused_data)
                raw.update(block)
                data = decoder.unconsumed_tail
    ev.require(total == size and decoder.eof and 0 < count == pin["size"])
    ev.require(raw.hexdigest() == pin["sha256"])
    return {"size": size, "sha256": compressed.hexdigest()}


def _sources(inputs):
    from .home import RUNTIMES

    source = inputs["source"]
    cache = Path("home-cache", source["run_id"], source["producer_id"])
    signed = Path("home-signing", "outputs", inputs["output_id"])
    downloads = {
        "app.tar.gz": "data/controller/app.tar.gz",
        **{
            f"{p}-runtime.tar.gz": f"data/controller/{p}/runtime.tar.gz"
            for p in RUNTIMES
        },
    }
    paths = {
        name: cache / downloads[name] if name in downloads else signed / name
        for name in inputs["assets"]
    }
    return cache / IMAGE, paths


def _check_file(home, relative, pin):
    path = _protected(home, home / relative)
    ev.require(path.stat().st_size == pin["size"] and ev.digest(path) == pin["sha256"])
    return path


def stage_publication(home, root, run, host, trusted_keys, *, existing=False):
    """Call again immediately before use. Paths are relative to the private worker home."""
    inputs = publication_inputs(home, root, run, host, trusted_keys)
    raw, paths = _sources(inputs)
    pending = inputs["pending_image"]
    name, pin = pending["name"], pending["raw"]
    store = home / "home-publication"
    _protected(home, home, True)
    if not existing:
        store.mkdir(mode=0o700, exist_ok=True)
    _protected(home, store, True)
    final = store / inputs["output_id"]
    for path in paths.values():
        _protected(home, home / path)
    creating = not present(final)
    ev.require(not existing or not creating)
    folder = final.with_suffix(".pending") if creating else final
    if creating:
        folder.mkdir(mode=0o700)
        owned = folder.lstat()
    try:
        _protected(home, folder, True)
        image = folder / name
        expected = (
            _compress(_protected(home, home / raw), image, pin) if creating else None
        )
        receipt = _image_receipt(_protected(home, image), pin)
        ev.require(expected is None or expected == receipt)
        manifest = ev.seal(
            {
                "schema": 1,
                "inputs": inputs,
                "assets": {**inputs["assets"], name: receipt},
                "paths": {k: v.as_posix() for k, v in paths.items()}
                | {name: (final / name).relative_to(home).as_posix()},
            }
        )
        encoded = json.dumps(manifest, sort_keys=True).encode()
        record = folder / "manifest.json"
        if creating:
            with record.open("xb") as stream:
                ev.require(stream.write(encoded) == len(encoded))
                stream.flush()
                os.fsync(stream.fileno())
        _check_file(home, raw, pin)
        for key, path in paths.items():
            _check_file(home, path, inputs["assets"][key])
        ev.require({p.name for p in folder.iterdir()} == {name, record.name})
        ev.require(_protected(home, record).stat().st_size == len(encoded))
        ev.require(record.read_bytes() == encoded)
        _check_file(home, image.relative_to(home), receipt)
        if creating:
            ev.require(not present(final))
            folder.rename(final)
        return manifest
    except BaseException:
        if creating and present(folder) and os.path.samestat(owned, folder.lstat()):
            for child in folder.iterdir():
                if child.name in (name, "manifest.json"):
                    child.unlink()
            folder.rmdir()
        raise
