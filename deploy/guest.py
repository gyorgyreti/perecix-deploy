"""Single-use console-session agent. Install only in a dedicated clean guest."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path

# Only these named trial steps are run, directly from the pinned Build workflow.
APP = ["Trial of " + name for name in ("Perecix", "Safe", "Notes", "Capture")]
SCREEN = [
    "The app, with the machine's own screen",
    "A video of the machine's own screen",
]
SUITES = {
    "perecix-app": {"windows": [*APP, "Trial of Scripts"], "mac": APP},
    "perecix-notes": {
        "windows": ["Moving over from the old Post-it program, use, uninstall"],
        "mac": ["Moving over from the old Post-it program and trial start"],
    },
    "perecix-safe": {
        "windows": [
            "Isolated credential store and settings",
            "Trial install, start, update, uninstall, upgrade from George Safe 0.6.7",
        ],
        "mac": [
            "Keychain entries with a new name",
            "Trial start, upgrade from George Safe 0.6.7",
        ],
    },
    "perecix-capture": {
        "windows": [
            "Use local NSIS installer",
            "Install, start, uninstall",
            "Use verified test programs",
            *SCREEN,
        ],
        "mac": [
            "Use verified test programs",
            "A picture file starts the app",
            *SCREEN,
        ],
    },
    "perecix-scripts": {
        "windows": ["Install, approve and run a script, update, uninstall"],
        "mac": ["Start, approve and run a script, update"],
    },
}


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def commands(jobs, repo, host):
    job = "windows" if host == "windows" else "macos"
    if repo != "perecix-capture":
        job += "-trial"
    for name in SUITES[repo][host]:
        (step,) = [s for s in jobs[job]["steps"] if s.get("name") == name]
        shell = step.get("shell", "pwsh" if host == "windows" else "bash")
        if shell not in ("pwsh", "bash") or "$" + "{{" in step["run"]:
            raise ValueError("Unsupported guest command: " + name)
        yield name, shell, step["run"], step.get("timeout-minutes", 10) * 60


def extract(archive, dest):
    with zipfile.ZipFile(archive) as z:
        for i in z.infolist():
            if (i.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Unexpected symlink")
            if not (dest / i.filename).resolve().is_relative_to(dest.resolve()):
                raise ValueError("Path outside guest")
            p = Path(z.extract(i, dest))
            if i.external_attr >> 16 & 0o111:
                p.chmod(0o755)


def stage(root, req, host):
    import yaml

    archive = root / "source.zip"
    meta = req["input"]
    if digest(archive) != req["source"] or meta["platform"] != host:
        raise ValueError("Source or platform mismatch")
    with zipfile.ZipFile(archive) as z:
        if z.comment.decode() != meta["commit"]:
            raise ValueError("Wrong source SHA")
    src = root / "src"
    extract(archive, src)
    repo = req["repo"]
    capture = repo == "perecix-capture"
    package = src / ("incoming" if capture else "package")
    package.mkdir()
    tests = src / "tests"
    tests.mkdir(exist_ok=True)
    for name, sha in meta["files"].items():
        f = root / name
        if f.parent != root or digest(f) != sha:
            raise ValueError("Guest package digest mismatch")
        dest = (
            tests
            if name in ("keychain-test", "keychain-test.exe", "hub", "hub.exe")
            else package
        )
        f.rename(dest / name)
    jobs = yaml.safe_load(
        (src / ".github/workflows/build.yml").read_text(encoding="utf8")
    )["jobs"]
    return src, tests, list(commands(jobs, repo, host))


def trial(root, req, host, results):
    if host != guest_host():
        raise ValueError("Wrong platform")
    repo = req["repo"]
    capture = repo == "perecix-capture"
    src, tests, steps = stage(root, req, host)
    win = host == "windows"
    tmp = root / "temp"
    tmp.mkdir()
    env = dict(
        os.environ,
        CI="true",
        PERECIX_GUEST="1",
        RUNNER_TEMP=str(tmp),
        RUNNER_OS="Windows" if win else "macOS",
        LOCAL_TESTS="yes",
    )
    if repo == "perecix-app":
        env["HUB"] = str(tests / ("hub.exe" if win else "hub"))
    if capture and not win:
        subprocess.run(["npm", "ci"], cwd=src / "app", env=env, check=True, timeout=300)
    for name, shell, cmd, timeout in steps:
        start = time.monotonic()
        result = dict(name=name, status="failed")
        results.append(result)
        args = (
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$ErrorActionPreference='Stop';\n"
                + cmd
                + "\nif (Test-Path variable:LASTEXITCODE) { exit $LASTEXITCODE }",
            ]
            if shell == "pwsh"
            else ["bash", "-eo", "pipefail", "-c", cmd]
        )
        try:
            subprocess.run(args, cwd=src, env=env, check=True, timeout=timeout)
            result["status"] = "passed"
        finally:
            result["seconds"] = round(time.monotonic() - start, 2)


def emit(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value), encoding="utf8")
    tmp.replace(path)


def guest_host():
    host = {"darwin": "mac", "win32": "windows"}[sys.platform]
    win = host == "windows"
    marker = Path(
        "C:/ProgramData/perecix-disposable" if win else "/etc/perecix-disposable"
    )
    if (
        not marker.is_file()
        or Path.home().name.lower() != "perecixtrial"
        or os.getenv("SSH_CONNECTION")
    ):
        raise SystemExit("Dedicated guest console required")
    return host


def main():
    import tkinter

    import yaml

    host = guest_host()
    win = host == "windows"
    marker = Path(
        "C:/ProgramData/perecix-disposable" if win else "/etc/perecix-disposable"
    )
    root = Path.home() / "PerecixInbox"
    root.mkdir(exist_ok=False)
    nonce = uuid.uuid4().hex
    tools = (
        ["python", "node", "bash", "pwsh", "pythonw"]
        if win
        else [
            "python3",
            "python",
            "bash",
            "node",
            "npm",
            "jq",
            "hdiutil",
            "lipo",
            "codesign",
        ]
    )
    ok = all(shutil.which(x) for x in tools) and yaml.__version__ == "6.0.3"
    # The console must be interactive, not a headless remote shell.
    display = tkinter.Tk()
    display.withdraw()
    ok = (
        ok
        and display.winfo_screenwidth() >= 1280
        and display.winfo_screenheight() >= 800
    )
    display.destroy()
    if not win:
        ok = (
            ok
            and subprocess.run(
                ["arch", "-x86_64", "/usr/bin/true"], check=False
            ).returncode
            == 0
        )
    emit(
        root / "ready.json",
        dict(
            host=host,
            agent=digest(Path(__file__)),
            boot=nonce,
            tools=ok,
            arch=platform.machine(),
            image=marker.read_text().strip(),
        ),
    )
    for _ in range(1200):
        if (root / "start").exists():
            break
        time.sleep(1)
    else:
        return
    results = []
    response = dict(boot=nonce, status="failed", checks=results)
    try:
        if digest(root / "request.zip") != (root / "checksum").read_text().strip():
            raise ValueError("Request mismatch")
        extract(root / "request.zip", root)
        req = json.loads((root / "request.json").read_bytes())
        response.update(
            id=req["id"], sha=req["input"]["commit"], files=req["input"]["files"]
        )
        if req["boot"] != nonce or not ok:
            raise ValueError("Wrong guest")
        trial(root, req, host, results)
        response["status"] = "passed"
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
        yaml.YAMLError,
    ) as exc:
        response["error"] = type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError):
            response["exit"] = exc.returncode
    finally:
        emit(root / "result.json", response)


if __name__ == "__main__":
    main()
