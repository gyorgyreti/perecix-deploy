"""Trusted product adapters. Network requests select IDs, never commands."""

import os
import shutil
from pathlib import Path

HOSTS = ("windows", "mac")


def profile(prefix, folder=".github/scripts", mobile=False, extras=None, capture=False):
    stages = {}
    for h in HOSTS:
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


def build_root():
    return Path(os.environ.get("PERECIX_BUILD", Path.home() / ".perecix-build"))


def capabilities(host):
    root = build_root()
    win = host == "windows"
    ext = ".exe" if win else ""
    tools = ["rustup", "cargo/bin/cargo" + ext] + (["bin/jq.exe"] if win else [])
    if not all((root / f).exists() for f in tools) or not all(
        shutil.which(x) for x in ("git", "node", "npm")
    ):
        return []
    caps = ["git", "build-here", "capture", "app"]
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
