"""Offline Home CI on a locally approved Linux x86-64 image."""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from .home import FULL, PYTHONS, home_environment


class Unavailable(Exception):
    pass


REQUIREMENTS = (
    "requirements-dev.txt",
    "requirements.txt",
    "requirements-controller.txt",
)


def source_hashes(path, sha, env):
    return [
        hashlib.sha256(
            subprocess.check_output(
                ["git", "--no-replace-objects", "show", f"{sha}:{name}"],
                cwd=path,
                env=env,
                timeout=10,
                stderr=subprocess.DEVNULL,
            )
        ).hexdigest()
        for name in REQUIREMENTS
    ]


CHECK = f"""
test "$(id -u)" = 10001
grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
grep -Eq '^[^ ]+ / [^ ]+ ro(,| )' /proc/mounts
test "$(ls /sys/class/net)" = lo
test ! -e /var/run/docker.sock
test -x /usr/bin/timeout
test "$(uname -s)" = Linux
test "$(uname -m)" = x86_64
test -n "$(ls /wheels/*.whl)"
git --version >/dev/null
node --version >/dev/null
pwsh -NoProfile -NonInteractive -Command 'exit 0'
command -v cmp >/dev/null
cd /opt/home
hashes=$(sha256sum {" ".join(REQUIREMENTS)})
python -I -c 'import ensurepip, platform, venv, sys; print("HOME-CI", platform.release(), platform.python_version(), *sys.argv[1::2])' $hashes
cd /tmp
"""
INSTALL = """
python -I -m venv /tmp/venv
export PATH=/tmp/venv/bin:$PATH
python -m pip install --no-index --only-binary=:all: --find-links=/wheels -r requirements-dev.txt
python -m pip check
python -c 'import av, tinytuya'
"""
JOB = (
    CHECK
    + """
test "$(git -c safe.directory=/input --git-dir=/input rev-parse HEAD)" = "$1"
mkdir /tmp/src
cd /tmp/src
export GIT_INDEX_FILE=/tmp/ci-index
git -c safe.directory=/input --git-dir=/input read-tree "$1"
git -c safe.directory=/input -c core.symlinks=true --git-dir=/input --work-tree=. checkout-index -a
unset GIT_INDEX_FILE
for file in requirements-dev.txt requirements.txt requirements-controller.txt; do
    test ! -L "$file"
    cmp "/opt/home/$file" "$file"
done
"""
    + INSTALL
    + """
echo HOME-CHECKS
"""
    + "\n".join("python " + " ".join(args) for args in FULL)
    + "\necho HOME-PASSED"
)


def valid_runtime(step, data):
    return (
        isinstance(data, dict)
        and set(data) == {"host", "kernel", "python", "arch", "image"}
        and data["host"] in ("windows", "mac")
        and data["arch"] == "x86_64"
        and re.fullmatch(r"[0-9][\w.+-]{1,127}", data["kernel"])
        and re.fullmatch(re.escape(PYTHONS[step]) + r"\.\d+", data["python"])
        and re.fullmatch(r"sha256:[0-9a-f]{64}", data["image"])
    )


def inspect_output(command, env):
    return subprocess.check_output(
        command, env=env, stderr=subprocess.DEVNULL, timeout=15, text=True
    ).strip()


def probe(host, step, env):
    image = os.environ.get("PERECIX_HOME_" + step.upper() + "_IMAGE", "")
    if host not in ("windows", "mac") or not shutil.which("git"):
        raise Unavailable("Home CI requires a desktop Worker with Git")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise Unavailable("No approved local image for " + step)
    docker = shutil.which("docker")
    if not docker:
        raise Unavailable("Docker CLI unavailable")
    try:
        free = shutil.disk_usage(env["HOME"]).free
    except OSError as error:
        raise Unavailable("Cannot check workspace") from error
    if free < 4 * 1024**3:
        raise Unavailable("Insufficient local workspace")
    if host == "mac":
        socket = Path.home() / ".docker/run/docker.sock"
        if socket.is_socket():
            env["DOCKER_HOST"] = "unix://" + str(socket)
    env["DOCKER_CONFIG"] = str(Path(env["HOME"]) / "docker")
    try:
        server = inspect_output(
            [docker, "info", "--format", "{{.OSType}}/{{.Architecture}}"], env
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise Unavailable("Local Docker daemon unavailable") from error
    if server not in ("linux/amd64", "linux/x86_64"):
        raise Unavailable("Home CI requires Linux x86-64 Docker")
    base = [
        docker,
        "run",
        "--rm",
        "--pull=never",
        "--platform=linux/amd64",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=10001:10001",
        "--tmpfs=/tmp:rw,exec,nosuid,nodev,size=4g,mode=1777",
        "--workdir=/tmp",
        "--env=HOME=/tmp",
        "--env=PYTHONIOENCODING=utf-8",
        "--env=PIP_CONFIG_FILE=/dev/null",
        "--entrypoint=/usr/bin/timeout",
    ]
    try:
        output = inspect_output([*base, image, "12", "/bin/sh", "-ec", CHECK], env)
    except (OSError, subprocess.SubprocessError) as error:
        raise Unavailable(
            "Local image or offline CI tools unavailable: " + step
        ) from error
    parts = output.split()
    if (
        len(parts) != 6
        or parts[0] != "HOME-CI"
        or not all(re.fullmatch("[0-9a-f]{64}", digest) for digest in parts[3:])
    ):
        raise Unavailable("Invalid Linux CI probe")
    runtime = {
        "host": host,
        "kernel": parts[1],
        "python": parts[2],
        "arch": "x86_64",
        "image": image,
    }
    if not valid_runtime(step, runtime):
        raise Unavailable("Incompatible Linux Python for " + step)
    return base, runtime, parts[3:]


def linux_capabilities(host):
    with tempfile.TemporaryDirectory() as root:
        for step in PYTHONS:
            try:
                probe(host, step, home_environment(Path(root)))
            except Unavailable:
                continue
            yield step


def execute(runner, task, path, env, stop, report, invoke):
    base, runtime, expected = runner
    try:
        actual = source_hashes(path, task["sha"], env)
    except (OSError, subprocess.SubprocessError):
        actual = None
    if actual != expected:
        return {
            "state": "infra",
            "code": -1,
            "not_started": True,
            "log": "Offline requirements mismatch",
        }
    name = "home-ci-" + uuid.uuid4().hex
    source = path.resolve() / ".git"
    if "," in str(source):
        return {
            "state": "infra",
            "code": -1,
            "not_started": True,
            "log": "Unsupported Docker mount path",
        }
    command = [
        *base,
        "--name",
        name,
        "--mount",
        f"type=bind,src={source},dst=/input,readonly",
        runtime["image"],
        "900",
        "/bin/sh",
        "-ec",
        JOB,
        "home-ci",
        task["sha"],
    ]
    observed = checks = passed = False

    def capture(line):
        nonlocal observed, checks, passed
        if line.startswith("run --rm "):
            return report("Linux Docker CI " + task["step"])
        if line.split() == ["HOME-CI", runtime["kernel"], runtime["python"], *expected]:
            observed = True
        if line == "HOME-CHECKS" and observed:
            checks = True
        if line == "HOME-PASSED" and checks:
            passed = True
        report(line)

    try:
        result = invoke(command, path.parent, env, stop, capture)
    except (OSError, subprocess.SubprocessError):
        return {
            "state": "infra",
            "code": -1,
            "uncertain": True,
            "log": "Docker invocation failed",
        }
    finally:
        if stop.is_set():
            try:
                inspect_output([base[0], "rm", "-f", name], env)
            except (OSError, subprocess.SubprocessError):
                pass
    if result and result["state"] == "cancelled":
        return result
    if not checks:
        return {
            "state": "infra",
            "code": -1,
            "log": "Linux CI environment or offline dependencies unavailable",
        }
    if result:
        return result
    if not passed:
        return {"state": "failed", "code": -1, "log": "Missing Linux CI completion"}
    return {"state": "success", "code": 0, "runtime": runtime}
