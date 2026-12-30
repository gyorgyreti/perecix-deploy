"""Fixed Home checks in a disposable user profile and virtual environment."""

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path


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


def linux_python(version):
    if sys.platform != "linux" or not shutil.which("git"):
        return None
    exe = shutil.which("python" + version)
    if exe:
        try:
            actual = subprocess.check_output(
                [exe, "-I", "--version"], text=True, timeout=5
            )
            if actual.startswith("Python " + version + "."):
                return [exe], None
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def home_tools(host):
    if host not in ("windows", "mac") or not shutil.which("git"):
        return None
    win = host == "windows"
    python = shutil.which("py" if win else "python3.13")
    npm = None if win else shutil.which("npm")
    node = None if win else shutil.which("node")
    if not python or (not win and not (npm and node)):
        return None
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

        if not version([*launcher, "-I", "--version"]).startswith(
            "Python 3.11." if win else "Python 3.13."
        ):
            return None
        if not win and not version([node, "--version"]).startswith("v22."):
            return None
    except (OSError, subprocess.SubprocessError):
        return None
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
    # Only a provisioned disposable VM provider may implement this interface.
    runner = Path("/usr/local/libexec/perecix-disposable-arm64")
    if runner.is_file() and not runner.is_symlink() and os.access(runner, os.X_OK):
        info = runner.stat()
        if info.st_uid == 0 and not info.st_mode & 0o022:
            return str(runner)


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
    image = "perecix-boot/workshop" + tag
    return [
        [docker, "build", "-t", image, "boot/docker"],
        [
            docker,
            "run",
            "--rm",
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


def execute_home(step, host, path, env, stop, report, invoke):
    if step in PYTHONS and host == "linux":
        tools = linux_python(PYTHONS[step])
    elif (step, host) in (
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
        return dict(state="infra", code=-1, log="Home tools unavailable")
    launcher, npm = tools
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
        if not arm_docker(env):
            return {"state": "infra", "code": -1, "log": "Missing ARM64 Docker"}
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
                "code": -1,
                "log": "Missing Home web inputs or ARM64 Docker",
            }
    else:
        commands = check_commands(step, env, launcher, npm)
    for command in commands:
        if stop.is_set():
            return dict(state="cancelled")
        result = invoke(command, path, env, stop, report)
        if result:
            return result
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
    if step in PYTHONS:
        commands.extend([python, *args] for args in FULL)
    elif win:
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
