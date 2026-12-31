"""Build the offline Mac installer from tracked release files and pinned wheels."""

import re
import subprocess
import sys
import zipfile
from importlib.metadata import distribution
from pathlib import Path

from deploy import home_transfer as transfer

guest = transfer.guest
# The protected Worker checks Home signatures with these, only on Apple Silicon.
WHEELS = {
    "cffi-2.1.1-cp313-cp313-macosx_11_0_arm64.whl": (
        "19ee6127ee34de7d83ce3d371ebc5ed91addbdcc39f9ab15ce4eb35a4e534971"
    ),
    "cryptography-50.0.2-cp311-abi3-macosx_11_0_arm64.whl": (
        "fa8f5efb344d6908a1ce62f4a24e2e5780f825d6f53f5f50ec5ffacac72936cb"
    ),
    "pycparser-3.12-py3-none-any.whl": (
        "a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e"
    ),
}
TOP = re.compile(
    r"(cffi|cryptography|pycparser)(-[0-9.]+\.dist-info)?/"
    r"|_cffi_backend\.cpython-313-darwin\.so$"
)


def blob(rev, name):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "show", f"{rev}:deploy/{name}"]
    )


def wheel_files(path, pin):
    guest.check(guest.digest(path.read_bytes()) == pin)
    with zipfile.ZipFile(path) as wheel:
        for item in wheel.infolist():
            name = item.filename
            if not item.is_dir():
                guest.check(TOP.match(name) and ".." not in name.split("/"))
                yield name, wheel.read(item)


def build(target, wheels):
    package = transfer.package_bytes(
        {k: blob(guest.REVISION, k) for k in guest.MANIFEST}
    )
    ws = distribution("websockets")
    guest.check(ws.version == "15.0.1")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as out:

        def add(name, data):
            out.writestr(
                zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED
            )

        names = subprocess.check_output(["git", "ls-files", "deploy/*.py"], text=True)
        for name in sorted(names.splitlines()):
            add(name, Path(name).read_bytes().replace(b"\r\n", b"\n"))
        add("__main__.py", Path("mac_owner.py").read_bytes().replace(b"\r\n", b"\n"))
        add("guest.json", package)
        add("LICENSE", Path("LICENSE").read_bytes())
        for item in sorted(ws.files, key=str):
            if str(item).endswith("/LICENSE"):
                add("websockets/LICENSE", item.read_binary())
            elif str(item).startswith("websockets/") and item.suffix == ".py":
                add(str(item), item.read_binary().replace(b"\r\n", b"\n"))
        for name, pin in WHEELS.items():
            for item in wheel_files(wheels / name, pin):
                add(*item)


if __name__ == "__main__":
    build(sys.argv[1], Path(sys.argv[2]))
