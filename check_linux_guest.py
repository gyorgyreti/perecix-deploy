"""Run the guest path of a Home update on a disposable ARM64 Ubuntu, as root.

Only the VirtioFS share and the free space are replaced. The rest is the real code
with the real systemd and Docker. Never run it on a machine you want to keep.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from collections import namedtuple
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from deploy import home_guest, home_import, home_receive, home_rehearsal
from deploy import home_transfer as transfer

guest = transfer.guest


def blob(name):
    return subprocess.check_output(["git", "show", f"{guest.REVISION}:deploy/{name}"])


def clean():
    home_import.MARKER.unlink(missing_ok=True)
    shutil.rmtree(home_import.STAGE, ignore_errors=True)


def main():
    if os.getenv("PERECIX_DISPOSABLE_LINUX") != "yes" or os.getuid():
        sys.exit("A disposable Linux machine and root required")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    subprocess.run(["/bin/sh", "-c", home_rehearsal.FACTS], check=True)
    root = Path(tempfile.mkdtemp(dir="/root")).resolve()
    probe = home_rehearsal.Rehearsal(
        root,
        {},
        Path(guest.__file__).read_bytes(),
        transfer.package_bytes({name: blob(name) for name in guest.MANIFEST}),
    )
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
        patch.object(home_receive, "mounted", return_value=nullcontext(root)),
    ):
        lines = []
        result = home_guest.run_update(boot=boot, send=lines.append, **probe.request)
    print("guest:", result, *lines, sep="\n")
    probe.verify(result)
    guest.check([guest.line(raw[:-1])[:12] for raw in lines][-1] == "container OK")
    clean()


if __name__ == "__main__":
    main()
