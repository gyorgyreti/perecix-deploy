"""Offline Mac owner setup, update and isolated Worker entry."""

import base64
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from deploy import cli, home, worker
from deploy import tart_mac as mac
from deploy.home_transfer import BOOTSTRAP, guest
from deploy.tart_probe import Blocked

# Use the production mount and require EROFS for a guest root write.
SHARE = """
import errno, os, subprocess, sys
from pathlib import Path
p = Path('/mnt/perecix-trial')
p.mkdir(mode=0o700)
subprocess.run(['/usr/bin/mount','-t','virtiofs','-o','ro,nodev,nosuid,noexec',
                'com.apple.virtio-fs.automount',str(p)],check=True)
try:
    d = p/'trial'
    if list(p.iterdir())!=[d] or (d/'control').read_text()!=sys.argv[1]:
        sys.exit(1)
    try:
        (d/'write').touch(exist_ok=False)
    except OSError as exc:
        if exc.errno!=errno.EROFS: raise
    else:
        sys.exit(1)
finally:
    subprocess.run(['/usr/bin/umount',str(p)],check=True)
    p.rmdir()
print(sys.argv[1])
"""


class Probe:
    def __init__(self, path, template):
        self.path, self.template = path, template
        self.token = secrets.token_hex(16)
        (path / "control").write_text(self.token, encoding="ascii")

    def check_template(self, sources):
        if snapshot(sources) != self.template:
            raise Blocked("template-changed")

    def verify(self, agent, root):
        if (
            agent(*root, "/usr/bin/python3", "-I", "-B", "-S", "-c", SHARE, self.token)
            != self.token.encode()
        ):
            raise Blocked("share")


def snapshot(sources):
    return {k: mac.stamp(os.fstat(v.fileno())) for k, v in sources.items()}


# Only system utilities run as root. No user Python, repo or guest code.
# An update names the installed release by its approved pin and keeps it whole.
INSTALL = r"""
set -eu
umask 077
cd /Library
if [ ! -e Perecix ]; then mkdir -m 755 Perecix; fi
[ ! -L Perecix ] && [ "$(stat -f '%u:%Lp' Perecix)" = 0:755 ] || exit 1
cd Perecix
old=
if [ -n "$4" ]; then
  [ ! -L worker ] && [ "$(stat -f '%u:%Lp' worker)" = 0:755 ] || exit 1
  [ "$(cat worker/approved.sha256)" = "$4" ] || exit 1
  old=worker.$(printf %.12s "$4")
  [ ! -e "$old" ] && [ ! -L "$old" ] || exit 1
else
  [ ! -e worker ] && [ ! -L worker ] || exit 1
fi
d=$(mktemp -d /Library/Perecix/.owner.XXXXXXXX)
trap 'rm -rf -- "$d"' EXIT
cat > "$d/input"
dd if="$d/input" of="$d/release.zip" bs="$1" count=1 2>/dev/null
tail -c "+$(($1+1))" "$d/input" > "$d/tart-proof.json"
cd "$d"
printf '%s  release.zip\n%s  tart-proof.json\n' "$2" "$3" | shasum -a 256 -c -
unzip -q release.zip
printf %s "$3" > approved.sha256
rm input release.zip
chmod -R u=rwX,go=rX .
chmod 444 approved.sha256 tart-proof.json
chmod 755 .
cd ..
if [ -n "$old" ]; then mv worker "$old"; fi
if ! mv "$d" worker; then
  if [ -n "$old" ]; then mv "$old" worker; fi
  exit 1
fi
trap - EXIT
"""

# Put the kept release back. The rejected one stays for inspection.
RESTORE = r"""
set -eu
cd /Library/Perecix
old=worker.$(printf %.12s "$1")
bad=rejected.$(printf %.12s "$2")
[ "$(cat "$old/approved.sha256")" = "$1" ] || exit 1
[ "$(cat worker/approved.sha256)" = "$2" ] || exit 1
[ ! -e "$bad" ] && [ ! -L "$bad" ] || exit 1
mv worker "$bad"
mv "$old" worker
"""

LABEL = "com.perecix.deploy.worker"


class Agent:
    """The owner's LaunchAgent. Stopped only while no Deploy task is kept."""

    def __init__(self):
        self.domain = f"gui/{os.getuid()}"
        self.plist = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
        if not self.plist.is_file() or not self.loaded():
            raise Blocked("launch-agent")
        self.idle()

    def call(self, *args):
        return subprocess.run(
            ["/bin/launchctl", *args], check=False, capture_output=True, text=True
        )

    def loaded(self):
        return self.call("print", f"{self.domain}/{LABEL}").returncode == 0

    def running(self):
        state = self.call("print", f"{self.domain}/{LABEL}")
        found = re.search(r"(?m)^\s*pid = ([0-9]+)$", state.stdout or "")
        return found and found[1]

    def idle(self):
        # The Worker keeps a task here until the Controller confirms its result.
        if any((cli.HOME / "spool").glob("*.json")):
            raise Blocked("worker-busy")

    def stop(self):
        self.idle()
        self.call("bootout", f"{self.domain}/{LABEL}")
        for _ in range(60):
            if not self.loaded():
                return
            time.sleep(0.5)
        raise Blocked("launch-agent-stop")

    def start(self):
        previous, stable = None, 0
        for _ in range(40):
            if not self.loaded():
                self.call("bootstrap", self.domain, str(self.plist))
            # The same process has to stay up, not only the registration.
            pid = self.running()
            stable = stable + 1 if pid and pid == previous else 0
            if stable == 10:
                return
            previous = pid
            time.sleep(1)
        raise Blocked("launch-agent-start")


def sudo_script(script, *args, data=None):
    subprocess.run(
        [
            "/usr/bin/sudo",
            "-n",
            "/usr/bin/env",
            "-i",
            "PATH=/usr/bin:/bin",
            "/bin/sh",
            "-c",
            script,
            "install",
            *args,
        ],
        input=data,
        check=True,
    )


def ready(**options):
    subprocess.run(
        [sys.executable, "-I", "-B", "-S", str(mac.ROOT), "--ready"],
        check=True,
        **options,
    )


def update(agent, raw, proof, digest, pin, old):
    try:
        ready(capture_output=True)
        restorable = True
    except subprocess.CalledProcessError:
        restorable = False  # Its proof is stale, so it could not start again.
    agent.stop()
    try:
        sudo_script(INSTALL, str(len(raw)), digest, pin, old, data=raw + proof)
        try:
            ready()
        except BaseException:
            if restorable:
                sudo_script(RESTORE, old, pin)
                print("Visszaállítva az előző Worker / Previous Worker restored")
            raise
    finally:
        agent.start()
    print("Az új Worker elindítva / New Worker started")
    print("Előző változat / Previous release", f"{mac.ROOT}.{old[:12]}")


def settings(fallback=None):
    config = cli.HOME / "services.json"
    if config.exists():
        data = json.loads(config.read_text(encoding="utf8"))
    elif fallback is not None:
        data = {"worker": fallback[0], "listen": fallback[1]}
    else:
        pid = int((cli.HOME / "worker.pid").read_text())
        args = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "command="], text=True
        ).split()
        if "worker" not in args or "--address" not in args:
            raise Blocked("worker-config")
        data = {
            "worker": args[args.index("--address") + 1],
            "listen": "--listen" in args,
        }
    if not data.get("worker"):
        raise Blocked("worker-address")
    if "build" in data:
        os.environ["PERECIX_BUILD"] = data["build"]
    paths = [
        "/opt/homebrew/opt/node@22/bin",
        "/opt/homebrew/opt/python@3.13/bin",
        data.get("path"),
        str(Path(data["build"]) / "bin") if data.get("build") else None,
        os.environ.get("PATH"),
        "/opt/homebrew/bin",
        "/usr/bin:/bin",
    ]
    os.environ["PATH"] = ":".join(filter(None, paths))
    for name in ("worker.crt", "worker.key", "controller.crt"):
        if not (cli.HOME / name).is_file():
            raise Blocked("worker-pairing")
    errors = []
    if not home.home_tools("mac", errors=errors):
        raise Blocked(errors[0])
    return [data["worker"], bool(data.get("listen"))]


def serve(start):
    proof = guest.canonical((mac.ROOT / "tart-proof.json").read_bytes())
    ok = mac.installed()
    if not ok and not start:
        raise Blocked("provider")
    address, listen = settings(proof["worker"])
    if "home-disposable-arm64" in worker.worker_capabilities("mac"):
        pin = (mac.ROOT / "approved.sha256").read_text()
        print("Kész / Ready: home-disposable-arm64", pin, flush=True)
    elif start:
        # A stale proof blocks only the VM trial, never the other products.
        print("VM-próba nélkül / Without VM trials", flush=True)
    else:
        raise Blocked("worker-capabilities")
    if start:
        sys.argv = ["deploy", "start", "--mode", "worker", "--address", address] + (
            ["--listen"] if listen else []
        )
        cli.main()


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        raise Blocked("python -I -B -S")
    if sys.argv[1:] in (["--ready"], ["--start"]):
        serve(sys.argv[1] == "--start")
        return
    archive = Path(sys.argv[0])
    raw = archive.read_bytes()
    digest = guest.digest(raw)
    with zipfile.ZipFile(archive) as z:
        bootstrap = z.read("deploy/home_bootstrap.py")
        package = z.read("guest.json")
        guest.verified(package)
        guest.check(guest.digest(bootstrap) == BOOTSTRAP and z.testzip() is None)
    if sys.argv[1:] == ["--check-package"]:
        print("ZIP OK", digest)
        return
    if sys.argv[1:] != [digest]:
        raise Blocked("ZIP SHA256")
    os.environ["PERECIX_TART_SHA256"] = mac.BINARY
    storage, tart, expected = mac.preflight(boot=True)
    if any(c in str(storage) for c in ":,\r\n"):
        raise Blocked("share-path")
    old, agent = "", None
    if mac.ROOT.exists():
        old = (mac.ROOT / "approved.sha256").read_text("ascii")
        previous = (mac.ROOT / "tart-proof.json").read_bytes()
        if guest.digest(previous) != old:
            raise Blocked("installed-proof")
        address = settings(guest.canonical(previous)["worker"])
        agent = Agent()
    else:
        address = settings()
    version = mac.read_command(tart, "--version").decode().strip()
    with mac.locked_template(storage) as sources:
        template = snapshot(sources)
    with tempfile.TemporaryDirectory(dir=storage) as folder:
        probe = Probe(Path(folder), template)
        mac._run_clone(storage, tart, expected, probe=probe)
        if (
            list(probe.path.iterdir()) != [probe.path / "control"]
            or (probe.path / "control").read_text() != probe.token
        ):
            raise Blocked("share-changed")
    with mac.locked_template(storage) as sources:
        probe.check_template(sources)
        pin_template = mac.template_pin(sources, template)
    proof = guest.encode(
        {
            "storage": str(storage),
            "template": pin_template,
            "binary": mac.BINARY,
            "version": version,
            "python": mac.interpreter_digest(),
            "worker": address,
            "release": digest,
            "bootstrap": base64.b64encode(bootstrap).decode(),
            "package": base64.b64encode(package).decode(),
            "verified": ["NetworkFD", "virtiofs-ro", "agent", "synthetic-boot"],
        }
    )
    guest.check(len(proof) <= 180000)
    pin = guest.digest(proof)
    print("VM, agent, hálózat, megosztás, takarítás rendben / Checks passed")
    print("ZIP", digest, "\nIgazolás / Proof", pin, flush=True)
    subprocess.run(["/usr/bin/sudo", "-v"], check=True)
    if agent:
        update(agent, raw, proof, digest, pin, old)
        return
    sudo_script(INSTALL, str(len(raw)), digest, pin, "", data=raw + proof)
    ready()
    print("A régi Worker tovább fut / Existing Worker unchanged")


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        Blocked,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
    ) as exc:
        sys.exit(
            "STOP " + (str(exc) if isinstance(exc, Blocked) else type(exc).__name__)
        )
