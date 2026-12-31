"""Prepare arguments for a single existing Tart agent exec. No transport here."""

import base64
import zlib

from . import home_bootstrap as guest
from .home_receive import validate

BOOTSTRAP = "14ed97deb813fd06352454fc8aa112f532b748b78e3577232a72f004c78ef681"
COMMAND = ("/usr/bin/sudo", "-n", "--", "/usr/bin/python3", "-I", "-B", "-c")


def package_bytes(blobs):
    """Serialize only exact, previously reviewed blobs from the provider release."""
    guest.check(type(blobs) is dict and blobs.keys() == guest.MANIFEST.keys())
    for name, pin in guest.MANIFEST.items():
        data = blobs[name]
        guest.check(type(data) is bytes and len(data) <= guest.LIMITS[0])
        guest.check(guest.digest(data) == pin)
    package = guest.encode({name: data.decode("utf-8") for name, data in blobs.items()})
    guest.verified(package)
    return package


def chunks(index, data):
    guest.check(type(data) is bytes and 0 < len(data) <= guest.LIMITS[index])
    encoded = base64.b64encode(zlib.compress(data, 9)).decode("ascii")
    for start in range(0, len(encoded), guest.CHUNK):
        yield str(index) + encoded[start : start + guest.CHUNK]


def update_args(*, bootstrap, package, receipt, run, task, boot, expected_seal):
    """Require independent root-owned provider pins and authenticated assignment."""
    guest.check(
        type(bootstrap) is bytes
        and len(bootstrap) <= 16000
        and guest.digest(bootstrap) == BOOTSTRAP
    )
    guest.verified(package)
    raw = guest.encode(
        {"run": run, "task": task, "boot": boot, "expected_seal": expected_seal}
    )
    guest.check(len(raw) <= guest.LIMITS[1])
    request = guest.assignment(raw)
    validate(receipt, expected_seal, request["task"], boot)
    data = tuple(
        part
        for i, block in enumerate((package, raw, receipt))
        for part in chunks(i, block)
    )
    guest.check(len(data) <= 5 and sum(map(len, data)) <= 110000)
    return (*COMMAND, bootstrap.decode("ascii"), *data)


def read_result(raw):
    guest.check(type(raw) is bytes and len(raw) < guest.REPLY)
    value = guest.canonical(raw)
    guest.result(value)
    return value
