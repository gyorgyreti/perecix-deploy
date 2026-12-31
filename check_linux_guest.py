"""Run the guest path of a Home update on a disposable ARM64 Ubuntu, as root.

Only the VirtioFS share and the free space are replaced. The rest is the real code
with the real systemd and Docker. Never run it on a machine you want to keep.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import namedtuple
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import mac_owner
from deploy import home_guest, home_import, home_receive, home_rehearsal
from deploy import home_transfer as transfer
from deploy import tart_mac as mac

guest = transfer.guest


def blob(name):
    return subprocess.check_output(["git", "show", f"{guest.REVISION}:deploy/{name}"])


def clean():
    home_import.MARKER.unlink(missing_ok=True)
    shutil.rmtree(home_import.STAGE, ignore_errors=True)


def main():
    if os.getenv("PERECIX_DISPOSABLE_LINUX") != "yes" or os.getuid():
        sys.exit("A disposable Linux machine and root required")
    subprocess.run(["/bin/sh", "-c", home_rehearsal.FACTS], check=True)
    storage = Path(tempfile.mkdtemp(dir="/root")).resolve()
    archive = storage / "release.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("cryptography/__init__.py", "")
    package = transfer.package_bytes({name: blob(name) for name in guest.MANIFEST})
    # The owner's own steps, only the Mac's tools are replaced.
    with (
        patch.object(mac_owner.worker, "verifies_signatures", return_value=True),
        patch.object(mac, "locked_template", return_value=nullcontext({})),
        patch.object(mac, "snapshot", return_value={}),
        patch.object(mac, "template_pin", return_value="pin"),
        patch.object(mac, "_run_clone", side_effect=run_guest) as clone,
    ):
        bootstrap = Path(guest.__file__).read_bytes()
        pin = mac_owner.rehearse(archive, storage, "", {}, bootstrap, package)
    guest.check(pin == "pin" and clone.call_count == 1)


def run_guest(storage, tart, expected, probe):
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    # The exact command of the Mac host. Without VirtioFS it has to stop at the mount.
    command = probe.arguments(boot)
    raw = subprocess.run(command[3:], stdout=subprocess.PIPE, check=True).stdout
    result = transfer.read_result(raw)
    print("bootstrap:", result)
    place = "home_receive.mounted" if "space" not in result["detail"] else ".space."
    guest.check(result["status"] == "stopped" and place in result["detail"])
    clean()
    home_receive.MOUNT.exists() and home_receive.MOUNT.rmdir()
    usage = namedtuple("usage", "total used free")
    with (
        patch.object(shutil, "disk_usage", return_value=usage(0, 0, 64 << 30)),
        patch.object(home_receive, "mounted", return_value=nullcontext(probe.path)),
    ):
        lines = []
        result = home_guest.run_update(boot=boot, send=lines.append, **probe.request)
    print("guest:", result, *lines, sep="\n")
    guest.check([guest.line(raw[:-1])[:12] for raw in lines][-1] == "container OK")
    clean()
    return result


if __name__ == "__main__":
    main()
