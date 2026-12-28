"""Double-click launcher. Configuration and process logs live outside the repo."""

import json
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from deploy.base import HOME, PORT

config = HOME / "services.json"
if not config.exists():
    raise SystemExit("Create services.json as described in README.md")
settings = json.loads(config.read_text(encoding="utf8"))
base = Path(__file__).resolve().parent
env = os.environ.copy()
if "build" in settings:
    env["PERECIX_BUILD"] = settings["build"]
    env["PATH"] = str(Path(settings["build"]) / "bin") + os.pathsep + env["PATH"]
if "path" in settings:
    env["PATH"] = settings["path"] + os.pathsep + env["PATH"]
if "mac" in settings:
    env["DEPLOY_MAC"] = settings["mac"]
for mode in ("controller", "worker"):
    if not settings.get(mode):
        continue
    cmd = [
        settings.get("python", sys.executable),
        "-m",
        "deploy.cli",
        "start",
        "--mode",
        mode,
        "--address",
        settings[mode],
    ]
    if mode == "worker" and settings.get("listen"):
        cmd.append("--listen")
    with (HOME / (mode + ".log")).open("ab") as log:
        subprocess.Popen(
            cmd,
            env=env,
            cwd=base,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
if settings.get("controller"):
    time.sleep(2)
    webbrowser.open(f"http://127.0.0.1:{PORT}/")
