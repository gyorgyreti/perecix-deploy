"""Fixed Home checks in a disposable user profile and virtual environment."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from subprocess import check_output as inspect_output


def home_environment(root):
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG")
        if k in os.environ
    }
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
    ):
        env[key] = str(root)
    return dict(
        env,
        PYTHON_MANAGER_AUTOMATIC_INSTALL="false",
        PYTHONNOUSERSITE="1",
        PYTHONIOENCODING="utf-8",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        PIP_CONFIG_FILE=os.devnull,
        PIP_KEYRING_PROVIDER="disabled",
        PLAYWRIGHT_BROWSERS_PATH=str(root / "browsers"),
        npm_config_cache=str(root / "npm-cache"),
        npm_config_userconfig=str(root / "npmrc"),
    )


PYTHONS = {"python311": "3.11", "python313": "3.13"}
FULL = (("-m", "ruff", "check", "."), ("tests/full.py",))
QUICK = ("tests/e2e_smoke.py", "--quick", "--headless", "--models", "API")


def home_tools(host, *, errors=None):
    def fail(tool, reason):
        if errors is not None:
            errors.append(f"{tool}: {reason}")

    if host not in ("windows", "mac") or not shutil.which("git"):
        return fail("git", "hiányzik / missing")
    win = host == "windows"
    python = shutil.which("py" if win else "python3.13")
    npm = None if win else shutil.which("npm")
    node = None if win else shutil.which("node")
    tool = "py" if win else "python3.13"
    if not python:
        return fail(tool, "hiányzik / missing")
    if not win and not (npm and node):
        return fail("npm" if node else "node", "hiányzik / missing")
    launcher = [python, "-3.11"] if win else [python]
    try:

        def version(args):
            with tempfile.TemporaryDirectory() as root:
                return subprocess.check_output(
                    args,
                    timeout=5,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    env=home_environment(Path(root)),
                ).strip()

        checks = [
            (
                tool,
                [*launcher, "-I", "--version"],
                "Python 3.11." if win else "Python 3.13.",
            )
        ]
        if not win:
            checks.append(("node", [node, "--version"], "v22."))
        for tool, args, expected in checks:
            actual = version(args)
            if not actual.startswith(expected):
                if not re.fullmatch(r"(?:Python |v)?[0-9.]{1,32}", actual):
                    actual = "ismeretlen / unknown"
                return fail(tool, f"{actual} (elvárt / expected {expected}x)")
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return fail(tool, type(exc).__name__)
    return launcher, npm


WINDOWS_CHECKS = (
    "tests.test_pairing",
    "tests.test_updates",
    "tests.test_release_signature",
)
WEB_INPUTS = (
    "central/dist/index.html",
    "boot/wifi/page/dist/index.html",
    "edge/frontend/dist/index.html",
)
IMAGE = "data/boot/perecix-home.img"
MIGRATIONS = ("tests.test_migration", "tests.test_boot_migration")


def trial_runner():
    from . import tart_mac
    from .home_vm import RUNNER

    if tart_mac.installed():
        return RUNNER


def trial_commands(step, python, env, npm):
    if step == "integration":
        return [
            [npm, "ci"],
            [python, "tests/e2e_smoke.py", "--headless"],
            [python, "tests/e2e_devtool.py", "--headless", "--isolated"],
        ]
    env["PYTHONPATH"] = "tests"
    return [
        [python, "-m", "unittest", *MIGRATIONS],
        [
            env["HOME_VM"],
            "--inputs",
            env["HOME_INPUTS"],
            "--workshop",
            env["PERECIX_BOOT_TAG"],
            "--",
            "python3",
            "-m",
            "tools.boot_env",
            "update",
            "--trial-id",
            env["HOME_TRIAL"],
            "--manifest",
            "data/boot/trial.json",
        ],
    ]


PI_OUTPUTS = ("data/boot/payload.tar.gz", "data/boot/payload.json")


RUNTIMES = ("macos-arm64", "macos-x64", "windows-x64")
BUILD_PARTS = {
    "controller-app": ("portable", ["data/controller/app.tar.gz"]),
    **{
        "controller-runtime-" + target: (
            target,
            [f"data/controller/{target}/runtime.tar.gz"],
        )
        for target in RUNTIMES
    },
    "pi-image": ("linux-arm64", [IMAGE]),
    "pi-update-inputs": ("linux-arm64", list(PI_OUTPUTS)),
}
BUILD_FILES = tuple(name for _, files in BUILD_PARTS.values() for name in files)


def arm_docker(env):
    # Use the same local daemon for discovery, the workshop and boot_env.
    docker = shutil.which("docker")
    if not docker:
        return None
    socket = Path.home() / ".docker/run/docker.sock"
    if socket.is_socket():
        env["DOCKER_HOST"] = "unix://" + str(socket)
    try:
        server = subprocess.check_output(
            [
                docker,
                "info",
                "--format",
                '{{.OSType}}/{{.Architecture}} {{join .Plugins.Volume " "}}',
            ],
            env=env,
            text=True,
            timeout=5,
            stderr=subprocess.DEVNULL,
        ).split()
    except (OSError, subprocess.SubprocessError):
        return None
    if (
        server
        and server[0] in ("linux/arm64", "linux/aarch64")
        and "local" in server[1:]
    ):
        return docker
    return None


WORKSHOP = "perecix-boot/workshop"


def workshop_identity(tag, image_id):
    if not re.fullmatch(":deploy-[a-f0-9]{32}", tag) or not re.fullmatch(
        "sha256:[a-f0-9]{64}", image_id
    ):
        raise ValueError("Invalid workshop identity")
    return {
        "id": image_id,
        "tag": WORKSHOP + tag,
        "os": "linux",
        "architecture": "arm64",
    }


def invalid_number(value):
    raise ValueError("Invalid Docker number")


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate Docker field")
    return result


def matches_workshop(docker, env, image_id):
    try:
        pin = workshop_identity(env["PERECIX_BOOT_TAG"], image_id)
        raw = inspect_output(
            [docker, "image", "inspect", pin["tag"]],
            env=env,
            timeout=10,
            stderr=subprocess.DEVNULL,
        )
        if len(raw) > 1024 * 1024:
            return False
        rows = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_fields,
            parse_constant=invalid_number,
        )
        if not isinstance(rows, list) or len(rows) != 1:
            return False
        item = rows[0]
        tags = item["RepoTags"]
        return (
            item["Id"] == pin["id"]
            and item["Os"] == pin["os"]
            and item["Architecture"] == pin["architecture"]
            and isinstance(tags, list)
            and all(isinstance(t, str) for t in tags)
            and tags.count(pin["tag"]) == 1
        )
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
    ):
        return False


def pi_commands(path, env, launcher):
    # The verified web handoff must populate this fresh checkout first.
    if not all(
        (path / name).is_file() and (path / name).stat().st_size for name in WEB_INPUTS
    ):
        return None
    docker = arm_docker(env)
    if not docker:
        return None
    tag = ":deploy-" + uuid.uuid4().hex
    env["PERECIX_BOOT_TAG"] = tag
    image = WORKSHOP + tag
    return [
        [
            docker,
            "build",
            "-t",
            image,
            "--iidfile",
            str(Path(env["HOME"]) / "workshop.iid"),
            "boot/docker",
        ],
        [
            docker,
            "run",
            "--rm",
            "--pull=never",
            "--network",
            "none",
            "--read-only",
            image,
            "sh",
            "-ec",
            'test "$(uname -m)" = aarch64 && python3 -m pip --version',
        ],
        [*launcher, "-m", "tools.boot_env", "payload"],
    ]


def execute_home(step, host, path, env, stop, report, invoke, *, update=None):
    if (step, host) in (
        ("api", "mac"),
        ("windows", "windows"),
        ("native", "windows"),
        ("mac", "mac"),
        ("arm64", "mac"),
        ("build", "mac"),
        ("integration", "mac"),
        ("update", "mac"),
    ):
        tools = home_tools(host)
    else:
        raise ValueError("Invalid Home stage")
    if not tools:
        return dict(
            state="infra", not_started=True, code=-1, log="Home tools unavailable"
        )
    launcher, npm = tools
    failure = {"state": "failed", "code": 1, "log": "Invalid Home workshop"}
    if step in ("build", "update"):
        docker = arm_docker(env)
        if not docker or not matches_workshop(docker, env, env.get("HOME_WORKSHOP_ID")):
            return failure
    if step == "native":
        env.update(
            PIP_NO_INDEX="1",
            PIP_ONLY_BINARY=":all:",
            PIP_NO_CACHE_DIR="1",
            PIP_DISABLE_PIP_VERSION_CHECK="1",
        )
        commands = [
            [
                *launcher,
                "-I",
                str(Path(__file__).with_name("windows_smoke.py").resolve()),
                env["HOME_RUNTIME"],
                env["HOME_INVENTORY"],
            ]
        ]
    elif step in ("integration", "update"):
        commands, python = prepare(False, env, launcher)
        commands.extend(trial_commands(step, python, env, npm))
    elif step == "build":
        commands, python = prepare(False, env, launcher)
        commands.extend(
            [python, "devtool/python/build_runtime.py", "--platform", target]
            for target in RUNTIMES
        )
        commands.extend(
            [
                [python, "-m", "tools.controller_packages"],
                [python, "-m", "tools.boot_env", "image", "--reuse-payload"],
            ]
        )
    elif step == "arm64":
        commands = pi_commands(path, env, launcher)
        if not commands:
            return {
                "state": "infra",
                "not_started": True,
                "code": -1,
                "log": "Missing Home web inputs or ARM64 Docker",
            }
    else:
        commands = check_commands(step, env, launcher, npm)
    for number, command in enumerate(commands):
        report(f"PROGRESS commands {number} {len(commands)}")
        if stop.is_set():
            return dict(state="cancelled")
        if (
            step in ("arm64", "build", "update")
            and command is commands[-1]
            and not matches_workshop(docker, env, env["HOME_WORKSHOP_ID"])
        ):
            return failure
        if step == "update" and command is commands[-1]:
            if update is None:
                return failure
            result = update(command, docker)
        else:
            result = invoke(command, path, env, stop, report)
        if result:
            return result
        if step == "arm64" and command is commands[0]:
            docker = command[0]
            try:
                with (Path(env["HOME"]) / "workshop.iid").open("rb") as stream:
                    image_id = stream.read(73).decode("ascii").removesuffix("\n")
            except (OSError, UnicodeError):
                return failure
            if not matches_workshop(docker, env, image_id):
                return failure
            env["HOME_WORKSHOP_ID"] = image_id
            # Probe the immutable image even if the tag moves before docker run.
            probe = commands[1]
            probe[probe.index(WORKSHOP + env["PERECIX_BOOT_TAG"])] = image_id
    if step in ("arm64", "build", "update") and not matches_workshop(
        docker, env, env["HOME_WORKSHOP_ID"]
    ):
        return failure
    if step == "arm64" and not all(
        (path / name).is_file() and (path / name).stat().st_size for name in PI_OUTPUTS
    ):
        return {"state": "failed", "code": 1, "log": "Missing Home payload"}
    return dict(state="success", code=0)


def prepare(win, env, launcher):
    venv = Path(env["HOME"]) / "venv"
    python = str(venv / ("Scripts/python.exe" if win else "bin/python"))
    env.update(
        VIRTUAL_ENV=str(venv), PATH=str(Path(python).parent) + os.pathsep + env["PATH"]
    )
    commands = [
        [*launcher, "-I", "-m", "venv", str(venv)],
        [python, "-m", "pip", "install", "-r", "requirements-dev.txt"],
    ]
    return commands, python


def check_commands(step, env, launcher, npm):
    win = step == "windows"
    commands, python = prepare(win, env, launcher)
    if win:
        commands.append(
            [
                python,
                "-m",
                "unittest",
                *WINDOWS_CHECKS,
            ]
        )
    else:
        commands.extend(
            [
                [npm, "ci"],
                *[
                    [npm, "exec", "--offline", "--", "tsc", "--noEmit", "-p", app]
                    for app in ("central", "devtool")
                ],
                [npm, "run", "build"],
            ]
        )
        if step == "api":
            commands.append([python, *QUICK])
    return commands
