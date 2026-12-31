"""Trusted product adapters. Network requests select IDs, never commands."""

import os
import shutil
import tempfile
from pathlib import Path

from .home import (
    BUILD_FILES,
    BUILD_PARTS,
    PI_OUTPUTS,
    PYTHONS,
    arm_docker,
    home_environment,
    home_tools,
    trial_runner,
)

HOSTS = ("windows", "mac")


def profile(
    prefix,
    folder=".github/scripts",
    mobile=False,
    extras=None,
    capture=False,
    hosts=HOSTS,
):
    stages = {}
    for h in hosts:
        script = (
            "build-here-windows.sh"
            if h == "windows" and not capture
            else "build-here.sh"
        )
        payload = (
            (["capture-setup.exe"] if h == "windows" else ["perecix-capture"])
            if capture
            else (["*-setup.exe"] if h == "windows" else ["*.dmg", "*.app.tar.gz"])
        )
        stages[h] = dict(
            hosts=[h],
            script=folder + "/" + script,
            files=payload
            + (
                [f + (".exe" if h == "windows" else "") for f in ("drive", "record")]
                if capture
                else []
            )
            + (extras or {}).get(h, []),
            needs=[],
            outputs=[prefix + "-" + h]
            + ([prefix + "-mac-unsigned"] if capture and h == "mac" else []),
        )
    if capture:
        stages["extension"] = dict(
            hosts=["windows", "mac"],
            script=".github/scripts/extension.sh",
            files=["perecix-capture-extension-*.zip"],
            needs=[],
            outputs=[prefix + "-extension"],
        )
    if mobile:
        stages["android"] = dict(
            hosts=["mac", "windows"],
            script=None,
            files=["unsigned.apk"],
            needs=[],
            outputs=[prefix + "-android-phone"],
        )
    return dict(
        local=True,
        extra=["Perecix-Capture-extension"] if capture else [],
        version="app/package.json",
        stages=stages,
        tested=folder + "/tested.sh",
        adapter="capture" if capture else "packages",
        build="build.yml",
        publish="release.yml",
        fallback="github",
        mobile=mobile,
    )


def planned_stage(where, command, *needs):
    return dict(where=where, command=command, needs=list(needs), required=True)


PRODUCTS = {
    "perecix-capture": profile("Perecix-Capture", capture=True),
    "perecix-app": profile(
        "Perecix", folder=".github", extras={"windows": ["hub.exe"], "mac": ["hub"]}
    ),
    "perecix-notes": profile("Perecix-Notes", mobile=True),
    "perecix-safe": profile(
        "Perecix-Safe",
        mobile=True,
        extras={"mac": ["keychain-test"], "windows": ["keychain-test.exe"]},
    ),
    "perecix-scripts": profile("Perecix-Scripts"),
    "perecix-home": dict(
        version="VERSION",
        local=True,
        adapter="home",
        stages={
            **{
                key: dict(
                    hosts=["windows", "mac"],
                    script="ruff-full-" + version,
                    needs=[],
                    files=[],
                    outputs=[],
                    required=True,
                    ci=True,
                )
                for key, version in PYTHONS.items()
            },
            "api": dict(
                hosts=["mac"],
                script="web-and-quick-api",
                needs=[],
                files=[],
                outputs=[],
                required=True,
                ci=True,
                ci_only=True,
            ),
            "windows": dict(
                ci=True,
                hosts=["windows"],
                script="windows-tests",
                needs=[],
                files=[],
                outputs=[],
                required=True,
            ),
            "mac": dict(
                hosts=["mac"],
                script="web-and-dev-tool",
                needs=[],
                files=[],
                outputs=[],
                required=True,
            ),
            "arm64": {
                "hosts": ["mac"],
                "script": "docker-arm64-pi",
                "needs": ["mac"],
                "files": list(PI_OUTPUTS),
                "outputs": ["home-pi-payload"],
                "required": True,
            },
            "build": {
                "hosts": ["mac"],
                "script": "installer-runtime-update",
                "needs": ["mac", "arm64"],
                "files": list(BUILD_FILES),
                "outputs": list(BUILD_PARTS),
                "required": True,
            },
            "native": {
                "hosts": ["windows"],
                "script": "windows-runtime-smoke",
                "needs": ["build"],
                "files": [],
                "outputs": [],
                "required": True,
            },
            "integration": {
                "hosts": ["mac"],
                "script": "simulated-integration-gui",
                "needs": ["windows", "build"],
                "files": [],
                "outputs": [],
                "required": True,
            },
            "update": {
                "hosts": ["mac"],
                "script": "migration-update-rollback",
                "needs": ["build"],
                "files": [],
                "outputs": [],
                "required": True,
            },
            "sign": planned_stage(
                "local", "ed25519", "integration", "update", "native", *PYTHONS
            ),
            "publish": planned_stage("github", "github-release", "sign"),
        },
    ),
}

# Windows registration writes HKCU even with a disposable user-data directory.
PRODUCTS["perecix-safe"]["stages"]["chrome"] = {
    "hosts": ["mac"],
    "script": "app/test/chrome.sh",
    "needs": [],
    "files": [],
    "outputs": [],
    "workflow": "test-safe-chrome",
}


# Registration permits planning only. Execution and repository writes require opt-in.
DEPLOYABLE = {
    name: PRODUCTS[name]
    for name in (
        "perecix-capture",
        "perecix-app",
        "perecix-notes",
        "perecix-safe",
        "perecix-scripts",
    )
}


def build_root():
    return Path(os.environ.get("PERECIX_BUILD", Path.home() / ".perecix-build"))


def capabilities(host):
    from .home_linux import linux_capabilities

    caps = ["home"] if home_tools(host) else []
    if host == "mac" and "home" in caps:
        if chrome_path(host).is_file():
            caps.append("home-chrome")
        if trial_runner():
            caps.append("home-disposable-arm64")
        with tempfile.TemporaryDirectory() as root_dir:
            if arm_docker(home_environment(Path(root_dir))):
                caps.append("home-arm64")
    caps.extend(linux_capabilities(host))
    root = build_root()
    win = host == "windows"
    ext = ".exe" if win else ""
    tools = ["rustup", "cargo/bin/cargo" + ext] + (["bin/jq.exe"] if win else [])
    if not all((root / f).exists() for f in tools) or not all(
        shutil.which(x) for x in ("git", "node", "npm")
    ):
        return caps
    caps += ["git", "build-here", "capture", "app"]
    # Its tests run scripts with the Python they are made for.
    if win or shutil.which("python3.13"):
        caps.append("scripts")
    if chrome_path(host).is_file():
        caps.append("extension")
        if not win:
            caps.append("chrome")
    if (root / "google_client.json").is_file():
        caps += ["safe", "notes"]
        required = [
            "jdk/bin/java" + ext,
            "sdk/ndk",
            "sdk/emulator/emulator" + ext,
            "sdk/platform-tools/adb" + ext,
            "sdk/cmdline-tools/latest",
            "sdk/system-images/android-35/google_apis/"
            + ("x86_64" if win else "arm64-v8a"),
        ]
        if all((root / f).exists() for f in required):
            caps.append("android")
    return caps


def chrome_path(host):
    return (
        Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        / "Google/Chrome/Application/chrome.exe"
        if host == "windows"
        else Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    )


def capable(repo, k, w):
    caps = w.get("capabilities", [])
    if repo == "perecix-home" and k in PYTHONS:
        return k in caps
    if repo == "perecix-home" and k in ("api", "mac", "integration", "update"):
        required = "home-disposable-arm64" if k == "update" else "home-chrome"
        return "home" in caps and required in caps
    if repo == "perecix-home" and k in ("arm64", "build"):
        return "home" in caps and "home-arm64" in caps
    return repo.removeprefix("perecix-") in caps and (
        k not in ("android", "extension", "chrome") or k in caps
    )


def script(repo, k, h):
    stages = PRODUCTS[repo]["stages"]
    if h not in stages[k]["hosts"]:
        raise ValueError("Incompatible host")
    return stages[k]["script"] or stages[h]["script"]


def build_ref(r):
    b = r["steps"]["build"]
    ref = "deploy-" + b["id"]
    if PRODUCTS[r["repo"]]["adapter"] == "packages" or r.get("routing") == 2:
        flags = "".join(k[0] for k in b["needs"] if r["steps"][k].get("artifact"))
        ref += "-" + (flags or "none")
    return ref
