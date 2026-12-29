"""Only fixed commands from a trusted source revision are allowed."""

import hashlib
import json
import os
import platform
import re
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

from websockets.sync.client import connect

from .base import HOME, OWNER, PORT, PRODUCTS, api, clean, run, tls
from .packages import execute_packages
from .profiles import capabilities


def persist(p, data):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf8")
    tmp.replace(p)


def invoke(command, path, env, stop, report):
    report(" ".join(command[1:]))
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=path,
        env=env,
        start_new_session=os.name != "nt",
    ) as proc:

        def drain():
            private = False
            for line in proc.stdout:
                line = line.decode(errors="replace").strip()
                if "-----BEGIN" in line:
                    private = True
                if not private:
                    report(clean(line))
                if "-----END" in line:
                    private = False

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        while proc.poll() is None:
            if stop.wait(0.5):
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                    )
                else:
                    os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=20)
                return dict(state="cancelled")
        reader.join(4)
        if proc.returncode:
            return dict(state="failed", code=proc.returncode)


def execute(task, host, stop, report):
    repo, sha = task["repo"], task["sha"]
    if not (
        repo in PRODUCTS
        and PRODUCTS[repo]["local"]
        and re.fullmatch("[a-f0-9]{40}", sha)
    ):
        raise ValueError("Invalid source")
    if host not in PRODUCTS[repo]["stages"][task["step"]]["hosts"] or not re.fullmatch(
        "[a-f0-9]{32}", task["id"]
    ):
        raise ValueError("Invalid assignment")
    path = HOME / "work" / task["id"]
    path.mkdir(parents=True, exist_ok=False)
    report("git fetch " + sha)
    try:
        run("git", "init", "-q", cwd=path)
        run(
            "git",
            "-c",
            "core.autocrlf=false",
            "fetch",
            "--no-tags",
            f"https://github.com/{OWNER}/{repo}.git",
            sha,
            cwd=path,
            timeout=240,
        )
        run("git", "-c", "core.autocrlf=false", "checkout", "--detach", sha, cwd=path)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        return dict(state="infra", log=clean(e), code=-1)
    if (
        run("git", "rev-parse", "HEAD", cwd=path) != sha
        or json.loads((path / PRODUCTS[repo]["version"]).read_bytes())["version"]
        != task["version"]
    ):
        raise ValueError("Source mismatch")
    if stop.is_set():
        return dict(state="cancelled")
    bash = (
        str(Path(os.environ.get("ProgramFiles", "")) / "Git/bin/bash.exe")
        if os.name == "nt"
        else "/bin/bash"
    )
    command = [
        bash,
        ".github/scripts/build-here.sh",
        "--no-hand" if task.get("local_only") else "--hand",
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            (
                "GH_",
                "GITHUB_",
                "MAC_CERT",
                "APPLE_",
                "TAURI_SIGN",
                "CAPTURE_",
                "DEPLOY_",
            )
        )
    }
    if PRODUCTS[repo]["adapter"] == "packages":
        return execute_packages(task, host, stop, report, bash, path, env, invoke)
    env["CAPTURE_RUN"] = task["id"]
    root = (
        Path(env.get("PERECIX_BUILD", Path.home() / ".perecix-build"))
        / repo
        / ("parallel-" + host)
    )
    # A previous interrupted handoff may have finished uploading. Reuse it only
    # when the local manifest, exact revision and every uploaded digest match.
    key = run(bash, ".github/scripts/tested.sh", "key", cwd=path)
    name = "capture-setup.exe" if host == "windows" else "perecix-capture"
    tag = f"local-capture-{host}-{key}"

    def staged():
        return [
            x
            for x in api(repo, "releases?per_page=100")
            if x["draft"] and x["tag_name"] == tag
        ]

    def verified(manifest, drafts):
        info = json.loads(manifest.read_bytes())
        if info.get("commit") != sha:
            return None
        payload = manifest.parent / name
        if not payload.exists():
            return None
        digest = hashlib.sha256(payload.read_bytes()).hexdigest()
        if info != {
            "key": key,
            "commit": sha,
            "platform": host,
            "file": name,
            "sha256": digest,
        }:
            return None
        if drafts is not None:
            if len(drafts) != 1:
                return None
            checks = manifest.parent / "checks.json"
            files = [name, "ready.json"]
            if (path / ".github/scripts/local-tests.py").exists():
                if not checks.exists():
                    return None
                check = json.loads(checks.read_bytes())
                if (check["commit"], check["key"], check["platform"]) != (
                    sha,
                    key,
                    host,
                ):
                    return None
                files += ["checks.json"] + [
                    f + (".exe" if host == "windows" else "")
                    for f in ("drive", "record")
                ]
            expected = {
                f: "sha256:"
                + hashlib.sha256((manifest.parent / f).read_bytes()).hexdigest()
                for f in files
            }
            got = {
                a["name"]: a.get("digest")
                for a in drafts[0]["assets"]
                if a["state"] == "uploaded"
            }
            if got != expected:
                return None
        return info

    before = set(root.glob("run.*/ready.json"))
    if command[-1] == "--hand":
        drafts = staged()
        if drafts:
            for manifest in before:
                if info := verified(manifest, drafts):
                    report("Verified staged input for " + sha)
                    return dict(state="success", code=0, artifact=info)
            raise ValueError(
                "Existing draft is incomplete or inconsistent. Inspect it before retry."
            )
    failure = invoke(command, path, env, stop, report)
    if failure:
        return failure
    drafts = staged() if command[-1] == "--hand" else None
    for manifest in set(root.glob("run.*/ready.json")) - before:
        if info := verified(manifest, drafts):
            return dict(state="success", code=0, artifact=info)
    raise ValueError("Missing or inconsistent artifact manifest")


def worker(address, listen=False):
    host = {"darwin": "mac", "win32": "windows"}[sys.platform]
    caps = capabilities(host)
    spool = HOME / "spool"
    spool.mkdir(exist_ok=True)
    stop = threading.Event()
    lock = threading.Lock()
    current = None

    def launch(t, p):
        data = {"id": t["id"], "state": "running", "log": ""}

        def report(line):
            with lock:
                data["log"] = (data["log"] + "\n" + line)[-4000:]
                persist(p, data)

        try:
            result = execute(t, host, stop, report)
        except Exception as e:
            result = dict(state="failed", log=clean(e), code=-1)
        with lock:
            data.update(result)
            persist(p, data)

    def pending():
        return next(spool.glob("*.json"), None)

    def talk(ws):
        nonlocal current
        while True:
            p = pending()
            with lock:
                result = json.loads(p.read_bytes()) if p else None
            if (
                result
                and result["state"] == "running"
                and (not current or not current.is_alive())
            ):
                result.update(
                    state="failed",
                    code=-1,
                    log="Worker restarted. Verify previous subprocess before retry.",
                )
            ws.send(
                json.dumps(
                    dict(
                        host=host,
                        os=platform.platform(),
                        result=result,
                        capabilities=caps,
                    )
                )
            )
            reply = json.loads(ws.recv(timeout=15))
            if result and reply.get("ack") == result["id"]:
                p.replace(p.with_suffix(".done"))
            if result and reply.get("cancel") == result["id"]:
                stop.set()
            if not result and (t := reply.get("task")):
                if not re.fullmatch("[a-f0-9]{32}", t["id"]):
                    raise ValueError()
                p = spool / (t["id"] + ".json")
                if p.with_suffix(".done").exists():
                    shutil.copyfile(p.with_suffix(".done"), p)
                else:
                    stop.clear()
                    persist(p, dict(id=t["id"], state="running", log="Starting"))
                    current = threading.Thread(target=launch, args=(t, p), daemon=True)
                    current.start()
            time.sleep(2)

    if listen:
        import ipaddress

        from websockets.sync.server import serve

        if not ipaddress.ip_address(address).is_private or address == "0.0.0.0":
            raise ValueError("LAN only")
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.minimum_version = ssl.TLSVersion.TLSv1_3
        server.verify_mode = ssl.CERT_REQUIRED
        server.load_cert_chain(HOME / "worker.crt", HOME / "worker.key")
        server.load_verify_locations(HOME / "controller.crt")
        active = threading.Lock()

        def accept(ws):
            if ws.socket.getpeercert(binary_form=True) != ssl.PEM_cert_to_DER_cert(
                (HOME / "controller.crt").read_text()
            ):
                return
            if not active.acquire(False):
                return
            try:
                talk(ws)
            finally:
                active.release()

        serve(
            accept, address, PORT + 1, ssl=server, origins=[None], max_size=65536
        ).serve_forever()
        return
    address += ":" + str(PORT + 1)
    ctx = tls()
    while True:
        try:
            with connect("wss://" + address, ssl=ctx, proxy=None, open_timeout=8) as ws:
                talk(ws)
        except Exception as e:
            print("Reconnect:", type(e).__name__, flush=True)
            time.sleep(4)
