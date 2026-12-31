"""The whole guest path with a small synthetic Home, for the owner's Mac update.

The files, the receipt and the workshop are made here. The guest runs its real code:
mount, checks, copy, Docker import and tools.boot_env, which is a stand-in (CHECKS).
"""

import hashlib
import io
import json
import os
import re
import tarfile
from pathlib import Path
from uuid import uuid4

from . import home_evidence as evidence
from . import home_trial_stage as stage
from . import home_transfer as transfer
from . import tart_mac as mac
from .home import BUILD_FILES, IMAGE, PI_OUTPUTS, WEB_INPUTS, workshop_identity
from .tart_probe import Blocked

# What the Home trial needs from the guest besides the import: the kernel's loop and
# snapshot devices, and a privileged container. The guest's own uname runs in it.
CHECKS = b"""import os, subprocess, sys

def run(name, *command):
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=120, check=False)
    said = result.stdout.decode('ascii', 'replace').strip()[-300:]
    print(name, 'OK' if result.returncode == 0 else 'FAILED', said, flush=True)
    return result.returncode == 0

lib = '/host/usr/lib/aarch64-linux-gnu'
passed = [
    run('modules', '/usr/sbin/modprobe', '-a', 'loop', 'dm_mod', 'dm_snapshot'),
    run('container', 'docker', '--host', 'unix:///var/run/docker.sock', 'run', '--rm',
        '--pull=never', '--network', 'none', '--privileged', '--cgroupns', 'private',
        '-v', '/:/host:ro', os.environ['HOME_WORKSHOP_ID'],
        lib + '/ld-linux-aarch64.so.1', '--library-path', lib, '/host/usr/bin/uname', '-m'),
]
sys.exit(0 if all(passed) else 1)
"""

# Only for the owner's Terminal. Nothing here decides.
FACTS = """
PATH=/usr/sbin:/usr/bin:/sbin:/bin; export PATH
. /etc/os-release; echo "$PRETTY_NAME, kernel $(uname -r)"
timeout 6 docker version --format 'Docker {{.Server.Version}}'
timeout 6 docker info --format '{{.Driver}} {{json .DriverStatus}}'
echo "docker.socket $(systemctl is-active docker.socket), images $(timeout 3 docker image ls -aq | wc -l)"
df -BG --output=avail /var/tmp | tail -n 1
grep MemTotal /proc/meminfo
exit 0
"""


def encoded(value):
    return json.dumps(value, sort_keys=True).encode()


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def tar(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, data in files.items():
            item = tarfile.TarInfo(name.rstrip("/"))
            item.mode = 0o644
            if name.endswith("/"):
                item.type, item.mode = tarfile.DIRTYPE, 0o755
            item.size = len(data)
            archive.addfile(item, io.BytesIO(data))
    return out.getvalue()


def workshop():
    """A classic save, as the owner's Docker writes it."""
    layer = tar({"etc/": b"", "etc/perecix-rehearsal": b"synthetic\n"})
    created = "2026-01-01T00:00:00Z"
    config = encoded(
        {
            "architecture": "arm64",
            "config": {},
            "created": created,
            "history": [{"created": created, "created_by": "perecix rehearsal"}],
            "os": "linux",
            "rootfs": {"diff_ids": ["sha256:" + sha256(layer)], "type": "layers"},
        }
    )
    name, key = sha256(config), sha256(b"layer" + layer)
    row = {"Config": name + ".json", "Layers": [key + "/layer.tar"], "RepoTags": None}
    legacy = {
        "architecture": "arm64",
        "config": {},
        "created": created,
        "id": key,
        "os": "linux",
    }
    files = {
        key + "/": b"",
        key + "/VERSION": b"1.0",
        key + "/json": encoded(legacy),
        key + "/layer.tar": layer,
        name + ".json": config,
        "manifest.json": encoded([row]),
    }
    return "sha256:" + name, tar(files)


def assignment(image):
    fields = ("run_id", "id", "web_id", "payload_id", "build_id")
    task = {key: uuid4().hex for key in fields}
    task.update(
        repo="perecix-home",
        step="update",
        version="0.0.0",
        sha="0" * 40,
        batch=task["build_id"],
    )

    def proof(step, key, names, **extra):
        origin = evidence.identity(dict(task, step=step, id=task[key]))
        files = {name: stage.metadata(name.encode()) for name in names}
        return evidence.seal(dict(origin, files=files, **extra))

    tag = ":deploy-" + uuid4().hex
    task["web"] = proof("mac", "web_id", WEB_INPUTS)
    task["payload"] = proof(
        "arm64",
        "payload_id",
        PI_OUTPUTS,
        web_id=task["web_id"],
        web_manifest_sha256=task["web"]["manifest_sha256"],
        PERECIX_BOOT_TAG=tag,
        workshop=workshop_identity(tag, image),
    )
    files = {name: stage.metadata(name.encode()) for name in BUILD_FILES}
    task["build"] = proof(
        "build",
        "build_id",
        BUILD_FILES,
        windows_inventory="1" * 64,
        **evidence.build_origin(task, files),
    )
    return task


def bundle(root):
    """Write what home_trial_stage.stage_bundle would, and return the assignment."""
    image, archive = workshop()
    task = assignment(image)
    build = task["build"]
    contents = dict.fromkeys(stage.SOURCES, b"")
    contents["tools/boot_env.py"] = CHECKS
    contents.update({name: name.encode() for name in (IMAGE, *PI_OUTPUTS)})
    contents["data/boot/trial.json"] = encoded(
        {Path(name).name: build["files"][name] for name in (IMAGE, *PI_OUTPUTS)}
    )
    contents["workshop.tar"] = archive
    body = dict(
        evidence.identity(task),
        files={name: stage.metadata(data) for name, data in contents.items()},
        build_id=task["build_id"],
        build_manifest_sha256=build["manifest_sha256"],
        workshop=build["workshop"],
        archive=evidence.seal(
            dict(
                stage.metadata(archive),
                workshop=build["workshop"],
                run_id=task["run_id"],
                task_id=task["id"],
            )
        ),
    )
    contents["manifest.json"] = encoded(body)
    for name, data in contents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    receipt = evidence.seal(body)
    return {
        "run": task["run_id"],
        "task": task,
        "receipt": encoded(receipt),
        "expected_seal": receipt["manifest_sha256"],
    }


def printable(text):
    return re.sub(r"[^\n -~]", "?", text)


class Rehearsal:
    """The owner's probe of the template, in one disposable clone."""

    def __init__(self, path, template, bootstrap, package):
        if os.listdir(path):
            raise Blocked("rehearsal-folder")
        self.path, self.template = path, template
        self.blobs = {"bootstrap": bootstrap, "package": package}
        self.request = bundle(path)
        self.before = self.state()

    def state(self):
        return {
            os.path.join(folder, name): stage.stamp(
                os.lstat(os.path.join(folder, name))
            )
            for folder, _, names in os.walk(self.path)
            for name in names
        }

    def check_template(self, sources):
        if mac.snapshot(sources) != self.template:
            raise Blocked("template-changed")

    def facts(self, agent, root):
        said = agent(*root, "/bin/sh", "-c", FACTS)
        print(printable(said.decode("ascii", "replace")), flush=True)

    def report(self, text):
        print(text, flush=True)

    def arguments(self, boot):
        return transfer.update_args(**self.blobs, **self.request, boot=boot)

    def verify(self, result):
        if result["status"] != "passed":
            print(printable(result.get("detail", "")), flush=True)
            raise Blocked("rehearsal-" + result["status"])
        if self.state() != self.before:
            raise Blocked("share-changed")
