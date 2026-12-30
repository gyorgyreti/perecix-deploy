"""Fixed Home checks in a disposable user profile and virtual environment."""

import os
import shutil
import subprocess
import tempfile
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


def execute_home(host, path, env, stop, report, invoke):
    tools = home_tools(host)
    if not tools:
        return dict(state="infra", code=-1, log="Home tools unavailable")
    launcher, npm = tools
    win = host == "windows"
    venv = Path(env["HOME"]) / "venv"
    python = str(venv / ("Scripts/python.exe" if win else "bin/python"))
    env.update(
        VIRTUAL_ENV=str(venv), PATH=str(Path(python).parent) + os.pathsep + env["PATH"]
    )
    commands = [
        [*launcher, "-I", "-m", "venv", str(venv)],
        [python, "-m", "pip", "install", "-r", "requirements-dev.txt"],
    ]
    if win:
        commands.append(
            [
                python,
                "-m",
                "unittest",
                "tests.test_pairing",
                "tests.test_updates",
                "tests.test_release_signature",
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
                [python, "-m", "playwright", "install", "chromium"],
                [
                    python,
                    "tests/e2e_smoke.py",
                    "--quick",
                    "--headless",
                    "--models",
                    "API",
                ],
            ]
        )
    for command in commands:
        if stop.is_set():
            return dict(state="cancelled")
        result = invoke(command, path, env, stop, report)
        if result:
            return result
    return dict(state="success", code=0)
