"""Local Mac handoff. Run with the candidate Home modules in a clean checkout.

The caller supplies a validated Controller snapshot and separately approved public
keys. Persist the returned binding before requesting inputs. Only the owner may
use signature_of on each exact string with the existing Home signer. Write the
controller result as RELEASE.json and the machine result as the JSON sidecar,
then package.write the update from that same result and the original payload.
Stage all three outside outputs and rename the complete directory to output_id.
Never serialize the local payload path to the Controller.
"""

import hashlib
import json

from . import home_evidence as ev
from . import home_signing
from .engine import Engine


def present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def outputs(folder, package, version, payload_size):
    ev.checked(folder, True)
    update = package.file_name(version)
    names = {"RELEASE.json", f"perecix-home-{package.MACHINE}.json", update}
    ev.require({p.name for p in folder.iterdir()} == names)
    for name in names:
        size = ev.checked(folder / name, False).stat().st_size
        limit = package.MAX_HEAD
        if name == update:
            limit += len(package.MAGIC) + 7 + payload_size
        ev.require(0 < size <= limit)
    return ev.inventory(folder)


def handoff(home, root, run, host, trusted_keys):
    return _verify(home, root, run, host, trusted_keys, publication=False)


def _verify(home, root, run, host, trusted_keys, *, publication):
    steps = run["steps"]
    build, sign = steps["build"], steps["sign"]
    ev.require(host == build["where"] == "mac")
    ev.require(run["mode"] == "release" and run["dry"] is False)
    ev.require(
        sign["state"] == ("success" if publication else "waiting")
        and steps["publish"]["state"] == "waiting"
    )
    request = home_signing.request(run)
    ev.require(sign["request"] == request)
    task = Engine.task(run, build)
    manifest = build["evidence"]
    ev.checked(home, True)
    ev.checked(root, True)
    cache = ev.verified_cache(home, task, manifest)
    ev.verified_cache(home, Engine.task(run, steps["mac"]), task["web"])
    ev.verify_checkout(root, task["web"])

    from tools import release_artifacts as contract

    sig, package = contract.sig, contract.package
    keys = ev.directory(root, ("controller",)) / sig.KEYS_FILE
    ev.require(trusted_keys and sig.load_keys(ev.checked(keys, False)) == trusted_keys)
    pins = {
        k: request[k]
        for k in ("sha", "version", "run_id", "producer_id", "manifest_sha256")
    }
    controller, machine = contract.statements(cache, manifest, root=root, **pins)
    binding = home_signing.binding(
        request,
        *(hashlib.sha256(text.encode()).hexdigest() for text in (controller, machine)),
    )
    if "binding" not in sign:
        return {"binding": binding}
    ev.require(sign["binding"] == binding)
    output_id = binding["output_id"]
    store = ev.directory(home, ("home-signing",), not publication)
    folder = ev.directory(store, ("outputs",), not publication) / output_id
    receipt = store / (output_id + ".json")
    if publication:
        ev.require(present(folder) and present(receipt))
    payload = cache / contract.PAYLOAD
    if not present(folder):
        ev.require(not present(receipt) and "evidence" not in sign)
        return {
            "binding": binding,
            "controller": controller,
            "machine": machine,
            "payload": payload,
        }

    args = (
        folder,
        package,
        request["version"],
        manifest["files"][contract.PAYLOAD]["size"],
    )
    files = outputs(*args)
    evidence = ev.seal(dict(schema=1, **binding, files=files))
    ev.require(sign.get("evidence", evidence) == evidence)
    raw = json.dumps(evidence, sort_keys=True).encode()
    if present(receipt):
        ev.require(ev.checked(receipt, False).read_bytes() == raw)
    contract.verify_outputs(folder, trusted_keys, cache, manifest, root=root, **pins)
    ev.require(outputs(*args) == files)
    ev.verify_checkout(root, task["web"])
    if publication:
        ev.require(ev.checked(receipt, False).read_bytes() == raw)
        return json.loads(controller)["downloads"]
    if not present(receipt):
        with receipt.open("xb") as file:
            file.write(raw)
    ev.require(ev.checked(receipt, False).read_bytes() == raw)
    return {"binding": binding, "evidence": evidence}


def local_exchange(home, root, run):
    """Only public statements and their pinned build manifest go into the owner's local inbox."""
    from tools import release_artifacts as contract

    store = ev.directory(home, ("home-signing",))
    trust = ev.checked(store / "approved-public.json", False)
    keys = contract.sig.load_keys(trust)
    result = handoff(home, root, run, "mac", keys)
    if "payload" in result:
        inbox = ev.directory(store, ("inputs",), True)
        output = result["binding"]["output_id"]
        target = inbox / (output + ".json")
        body = {
            "request": run["steps"]["sign"]["request"],
            "binding": result["binding"],
            "manifest": run["steps"]["build"]["evidence"],
            "controller": result["controller"],
            "machine": result["machine"],
        }
        raw = json.dumps(body, sort_keys=True).encode()
        if not present(target):
            with target.open("xb") as stream:
                stream.write(raw)
        ev.require(ev.checked(target, False).read_bytes() == raw)
        return {"binding": result["binding"]}
    return result


def child(exchange=local_exchange):
    import sys
    from pathlib import Path

    home, root = map(Path, sys.argv[2:4])
    run = json.load(sys.stdin)
    sys.path.insert(0, str(root))
    # The Mac kernel releases the lock even if verification is interrupted.
    store = ev.directory(ev.checked(home, True), ("home-signing",))
    if sys.platform == "darwin":
        import fcntl
        import os

        descriptor = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = exchange(home, root, run)
        finally:
            os.close(descriptor)
    else:
        result = exchange(home, root, run)
    print(json.dumps(result))
