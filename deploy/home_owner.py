"""Manual owner terminal only. Never invoked by the worker."""

import argparse
import getpass
import hashlib
import json
import os
import re
import sys
import tempfile
import warnings
from pathlib import Path

from . import home_signing
from .base import HOME
from .home_evidence import checked, directory, identity, require
from .home_handoff import outputs, present


def read_input(store, output):
    require(re.fullmatch("[0-9a-f]{64}", output))
    path = checked(directory(store, ("inputs",)) / (output + ".json"), False)
    require(path.stat().st_size <= 65536)
    raw = path.read_bytes()
    body = json.loads(raw)
    require(json.dumps(body, sort_keys=True).encode() == raw)
    require(set(body) == {"request", "binding", "controller", "machine", "manifest"})
    r = body["request"]
    require(
        set(r)
        == {
            "schema",
            "repo",
            "sha",
            "version",
            "run_id",
            "producer_id",
            "proofs",
            "manifest_sha256",
            "request_id",
        }
    )
    require(type(r["schema"]) is int and r["schema"] == 1)
    expected = identity(dict(r, step="build", id=r["producer_id"]))
    manifest = body["manifest"].copy()
    require(manifest.pop("manifest_sha256") == r["manifest_sha256"])
    require(home_signing.digest(manifest) == r["manifest_sha256"])
    require(all(manifest[k] == v for k, v in expected.items()))
    require(r["proofs"]["build"] == r["manifest_sha256"])
    for pin in r["proofs"].values():
        require(re.fullmatch("[0-9a-f]{64}", pin))
    require(
        home_signing.digest({k: v for k, v in r.items() if k != "request_id"})
        == r["request_id"]
    )
    binding = home_signing.binding(
        r,
        *(
            hashlib.sha256(body[k].encode()).hexdigest()
            for k in ("controller", "machine")
        ),
    )
    require(binding == body["binding"] and binding["output_id"] == output)
    return body


def preflight(store, body):
    from tools.release_artifacts import (
        ABOUT,
        APP,
        PAYLOAD,
        RUNTIMES,
        package,
        sig,
        updater,
    )

    r = body["request"]
    version = r["version"]
    cache = directory(store.parent, ("home-cache", r["run_id"], r["producer_id"]))
    require(
        checked(cache.with_suffix(".sha256"), False).read_text() == r["manifest_sha256"]
    )
    keys = sig.load_keys(checked(store / "approved-public.json", False))
    require(keys)

    def artifact(name, limit):
        path = Path(name)
        file = checked(directory(cache, path.parts[:-1]) / path.name, False)
        require(0 < file.stat().st_size <= limit)
        return file

    downloads = {}

    def contents(name, limit, asset):
        data = artifact(name, limit).read_bytes()
        pin = body["manifest"]["files"][name]
        require(type(pin["size"]) is int)
        require(pin == {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        downloads[asset] = pin
        return sig.package_contents(data, updater.MAX_UNPACKED_BYTES)

    app = contents(APP, updater.MAX_APP_BYTES, "app.tar.gz")
    require(sig.parse_keys(app[sig.KEYS_IN_APP].decode()) == keys)
    runtimes = {
        platform: sig.contents_hash(
            contents(
                name, updater.MAX_RUNTIME_BYTES, f"{platform}-runtime.tar.gz"
            ).items()
        )
        for platform, name in RUNTIMES.items()
    }
    controller = {
        "product": sig.PRODUCT,
        "version": version,
        "app": sig.contents_hash(app.items()),
        "runtimes": runtimes,
        "downloads": downloads,
    }
    require(json.dumps(controller, sort_keys=True) == body["controller"])
    payload = artifact(PAYLOAD, package.MAX_PAYLOAD)
    require(artifact(ABOUT, package.MAX_HEAD).read_bytes() == body["machine"].encode())
    m = json.loads(body["machine"])
    require(re.fullmatch(r"3\.[0-9]+", m["python"]))
    require(type(m["unpacked"]) is int and 0 < m["unpacked"] <= package.MAX_UNPACKED)
    require(updater.newer(version, "0.0.0"))
    require(
        package.statement(version, m["python"], payload, m["unpacked"])
        == body["machine"]
    )
    name = package.file_name(version)
    require(re.fullmatch(r"[a-zA-Z0-9.-]+\.update", name))
    return keys, payload, name


def verify(folder, body, keys, name):
    from tools.release_artifacts import package, sig

    version = body["request"]["version"]
    m = json.loads(body["machine"])
    outputs(folder, package, version, m["size"])
    release = sig.read_statement(folder)
    sig.verify(release, keys, version)
    require(release["statement"] == body["controller"])
    side = json.loads((folder / f"perecix-home-{package.MACHINE}.json").read_bytes())
    with (folder / name).open("rb") as stream:
        head = package.read_head(stream)
        require(head == side and head["statement"] == body["machine"])
        package.check(head, keys, "0.0.0", m["python"])
        require(os.fstat(stream.fileno()).st_size - stream.tell() == m["size"])
        require(hashlib.file_digest(stream, "sha256").hexdigest() == m["sha256"])


def approve():
    require(sys.stdin.isatty() and sys.stdout.isatty())
    require(input("Approve / JĂłvĂˇhagyĂˇs (SIGN): ") == "SIGN")


def signatures(body, keys):
    from tools.release_artifacts import package, sig
    from tools.release_artifacts import release_signing as signer

    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        private = signer.parse_private(
            getpass.getpass("Owner key / Tulajdonosi kulcs: ")
        )
    public = signer.public_bytes(private)
    require(keys.get(sig.key_id(public)) == public)
    return (
        signer.signature_of(body["controller"], [private]),
        signer.signature_of(body["machine"], [private], package.CONTEXT),
    )


def publish(stage, target):
    # Plain POSIX rename can replace an empty directory.
    if sys.platform == "darwin":
        import ctypes

        rename = ctypes.CDLL(None, use_errno=True).renamex_np
        require(rename(os.fsencode(stage), os.fsencode(target), 4) == 0)  # RENAME_EXCL
    else:
        require(os.name == "nt")
        stage.rename(target)


def run(output, dry):
    store = directory(checked(HOME, True), ("home-signing",))
    outbox = directory(store, ("outputs",))
    if sys.platform != "darwin" or dry:
        return process(store, outbox, output, dry)

    import fcntl

    fd = os.open(outbox, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        process(store, outbox, output, dry)
    finally:
        os.close(fd)


def process(store, outbox, output, dry):
    from tools.release_artifacts import package

    body = read_input(store, output)
    keys, payload, name = preflight(store, body)
    target = outbox / output
    r = body["request"]
    print(f"Version / VerziĂł {r['version']}  commit {r['sha']}  output_id {output}")
    if present(target):
        verify(target, body, keys, name)
        print("Already signed and verified / MĂˇr alĂˇĂ­rva Ă©s ellenĹ‘rizve")
        return
    receipt = store / (output + ".json")
    require(not present(receipt))
    if dry:
        print("Preflight passed / ElĹ‘ellenĹ‘rzĂ©s sikeres")
        return
    require(sys.platform in ("darwin", "win32"))
    with tempfile.TemporaryDirectory(dir=store) as tmp:
        stage = Path(tmp)
        require(stage.stat().st_dev == target.parent.stat().st_dev)
        approve()
        require(not present(target) and not present(receipt))
        controller, machine = signatures(body, keys)
        for file, data in (
            ("RELEASE.json", controller),
            (f"perecix-home-{package.MACHINE}.json", machine),
        ):
            (stage / file).write_bytes(json.dumps(data).encode())
        package.write(stage / name, machine, payload)
        verify(stage, body, keys, name)
        require(read_input(store, output) == body and not present(receipt))
        publish(stage, target)
    print("Signed / AlĂˇĂ­rva")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments / HibĂˇs argumentumok (--help)\n")


def main(argv=None):
    parser = Parser(
        allow_abbrev=False, description="Manual Home signing / KĂ©zi Home-alĂˇĂ­rĂˇs"
    )
    parser.add_argument(
        "output_id", help="Trusted output ID / EllenĹ‘rzĂ¶tt kimeneti azonosĂ­tĂł"
    )
    parser.add_argument(
        "--dry-run",
        "--preflight",
        action="store_true",
        help="Check only / Csak ellenĹ‘rzĂ©s",
    )
    args = parser.parse_args(argv)
    try:
        run(args.output_id, args.dry_run)
    except (Exception, KeyboardInterrupt, SystemExit):  # noqa: BLE001 - never expose signing errors
        print(
            "STOP. Check inputs and approval / EllenĹ‘rizd a bemenetet Ă©s a jĂłvĂˇhagyĂˇst",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
