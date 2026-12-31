"""Build the offline Mac installer from tracked release files."""

import subprocess
import sys
import zipfile
from importlib.metadata import distribution
from pathlib import Path

from deploy import home_transfer as transfer


def blob(rev, name):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "show", f"{rev}:deploy/{name}"]
    )


guest = transfer.guest
package = transfer.package_bytes({k: blob(guest.REVISION, k) for k in guest.MANIFEST})
ws = distribution("websockets")
guest.check(ws.version == "15.0.1")
with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as out:

    def add(name, data):
        out.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)

    for name in sorted(
        subprocess.check_output(
            ["git", "ls-files", "deploy/*.py"], text=True
        ).splitlines()
    ):
        add(name, Path(name).read_bytes().replace(b"\r\n", b"\n"))
    add("__main__.py", Path("mac_owner.py").read_bytes().replace(b"\r\n", b"\n"))
    add("guest.json", package)
    add("LICENSE", Path("LICENSE").read_bytes())
    for item in sorted(ws.files, key=str):
        if str(item).endswith("/LICENSE"):
            add("websockets/LICENSE", item.read_binary())
        elif str(item).startswith("websockets/") and item.suffix == ".py":
            add(str(item), item.read_binary().replace(b"\r\n", b"\n"))
