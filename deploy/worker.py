"""Only fixed commands from a trusted source revision are allowed."""

import json
import os
import platform
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from functools import partial
from pathlib import Path

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from . import home_evidence, home_linux, runtime_transfer
from .base import HOME, OWNER, PORT, PRODUCTS, clean, parse_version, run, tls
from .home import execute_home, home_environment, trial_runner
from .isolation import capability
from .network import observe, transient
from .packages import execute_packages, resume_handoff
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
        failures = []

        def drain():
            private = False
            for line in proc.stdout:
                line = line.decode(errors="replace").strip()
                if "-----BEGIN" in line:
                    private = True
                if not private:
                    line = clean(line)
                    report(line)
                    if re.search(r"\bFAIL(ED)?\b", line) and len(failures) < 8:
                        failures.append(line[:200])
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
            # The log keeps only its end, so a long run would lose them.
            if failures:
                report("\n".join(["Failed lines:", *failures]))
            return dict(state="failed", code=proc.returncode)


def counted(call):
    """Tell the controller how many of the fixed commands are done."""
    done = 0

    def wrapped(command, path, env, stop, report):
        nonlocal done
        result = call(command, path, env, stop, report)
        if not result:
            done += 1
            report(f"PROGRESS commands {done}")
        return result

    return wrapped


def validate_publication(task, host):
    from . import home_stage, home_upload

    if task["step"] == "upload_asset":
        home_upload.validate(task, host)
    else:
        home_stage.validate(task, host)


def execute(task, host, stop, report):
    if task.get("step") in ("stage_publication", "upload_asset"):
        try:
            validate_publication(task, host)
            if stop.is_set():
                return {"state": "cancelled"}
            with tempfile.TemporaryDirectory() as root:
                result = checkout_job(
                    task, host, stop, report, home_environment(Path(root))
                )
                if stop.is_set():
                    return {"state": "cancelled"}
                if task["step"] == "upload_asset" or result["state"] == "success":
                    return result
        except Exception:  # noqa: BLE001 - never expose child or checkout details
            if stop.is_set():
                return {"state": "cancelled"}
        if task["step"] == "upload_asset":
            return {"state": "failed", "code": -1, "uncertain": True}
        return {"state": "failed", "code": -1, "log": "Home staging failed"}
    repo, sha = task["repo"], task["sha"]
    if not (
        repo in PRODUCTS
        and PRODUCTS[repo]["local"]
        and re.fullmatch("[a-f0-9]{40}", sha)
    ):
        raise ValueError("Invalid source")
    if repo == "perecix-home" and task["step"] == "sign":
        from . import home_sign_worker

        home_sign_worker.validate(task, host)
        try:
            if home_sign_worker.waiting(HOME, task):
                return dict(
                    state="success",
                    code=0,
                    binding=task["snapshot"]["steps"]["sign"]["binding"],
                )
            with tempfile.TemporaryDirectory() as root:
                return checkout_job(
                    task, host, stop, report, home_environment(Path(root))
                )
        except Exception:
            return dict(state="failed", code=-1, log="Home verification failed")
    stage = PRODUCTS[repo]["stages"].get(task["step"], {})
    if host not in stage.get("hosts", []) or not re.fullmatch(
        "[a-f0-9]{32}", task["id"]
    ):
        raise ValueError("Invalid assignment")
    if PRODUCTS[repo]["adapter"] == "home":
        if task.get("cache_id") or "command" in task:
            raise ValueError("Invalid Home assignment")
        home_evidence.identity(task)
        if task["step"] in ("api", "mac", "integration"):
            from .profiles import chrome_path

            if not chrome_path(host).is_file():
                return {
                    "state": "infra",
                    "not_started": True,
                    "code": -1,
                    "log": "Missing Google Chrome channel",
                }
        if task["step"] == "update" and not trial_runner():
            return {
                "state": "infra",
                "not_started": True,
                "code": -1,
                "log": "Missing disposable ARM64 kernel isolation",
            }
        with tempfile.TemporaryDirectory() as root:
            env = home_environment(Path(root))
            if task["step"] in home_linux.PYTHONS:
                try:
                    runner = home_linux.probe(host, task["step"], env)
                except home_linux.Unavailable as error:
                    return {
                        "state": "infra",
                        "not_started": True,
                        "code": -1,
                        "log": str(error),
                    }
                return checkout_job(task, host, stop, report, env, runner)
            result = None
            try:
                result = checkout_job(task, host, stop, report, env)
                return result
            finally:
                discard_home(task, env, result)
    return checkout_job(task, host, stop, report)


def discard_home(task, env, result):
    """Drop what a finished Home step leaves behind. Its outputs are in home-cache."""
    folder = HOME / "work" / task["id"]
    if os.name == "nt":
        # Git marks its objects read-only, which would stop the removal.
        for path in folder.glob(".git/objects/**/*"):
            try:
                path.chmod(0o600)
            except OSError:
                pass
    shutil.rmtree(folder, ignore_errors=True)
    tag = env.get("PERECIX_BOOT_TAG", "")
    if (
        task["step"] == "build"
        and result
        and result["state"] == "success"
        and re.fullmatch(":deploy-[a-f0-9]{32}", tag)
        and (docker := shutil.which("docker"))
    ):
        # Only the payload and the image steps of this run share this volume.
        try:
            subprocess.run(
                [docker, "volume", "rm", "perecix-boot-work" + tag.replace(":", "-")],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def checkout_job(task, host, stop, report, home_env=None, runner=None):
    repo, sha = task["repo"], task["sha"]
    git = partial(run, env=home_env) if home_env else run
    staging = task["step"] in ("stage_publication", "upload_asset")
    if staging:
        validate_publication(task, host)
        home_evidence.require(
            PRODUCTS[repo]["local"] and re.fullmatch("[a-f0-9]{40}", sha)
        )
        home_evidence.require(repo == "perecix-home" and home_env and not runner)
        if stop.is_set():
            return {"state": "cancelled"}
    if task.get("cache_id"):
        return resume_handoff(task, host, stop, report)
    path = (
        Path(home_env["HOME"])
        if staging or runner or task["step"] == "sign"
        else HOME / "work"
    ) / task["id"]
    path.mkdir(parents=True, exist_ok=False)
    report("git fetch " + sha)
    try:
        git("git", "init", "-q", cwd=path)
        git(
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
        git("git", "-c", "core.autocrlf=false", "checkout", "--detach", sha, cwd=path)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        return dict(state="infra", log=clean(e), code=-1, not_started=True)
    if (
        git("git", "rev-parse", "HEAD", cwd=path) != sha
        or parse_version(
            PRODUCTS[repo]["version"], (path / PRODUCTS[repo]["version"]).read_bytes()
        )
        != task["version"]
    ):
        raise ValueError("Source mismatch")
    if stop.is_set():
        return dict(state="cancelled")
    if repo == "perecix-home" and task["step"] == "sign":
        from . import home_sign_worker

        return home_sign_worker.check(HOME, path, task, home_env)
    if staging:
        from . import home_sign_worker

        return home_sign_worker.stage(HOME, path, task, home_env, stop)
    if runner:
        result = home_linux.execute(runner, task, path, home_env, stop, report, invoke)
        if result["state"] == "success":
            result["evidence"] = home_evidence.record(
                HOME, task, path, home_env, runtime=result.pop("runtime")
            )
        return result
    if home_env:
        if task["step"] == "native":
            home_evidence.prepare_native(HOME, task, home_env)
        if task["step"] in ("integration", "update"):
            home_evidence.prepare_trial(HOME, task, path, home_env, trial_runner())
        if task["step"] in ("arm64", "build", "integration"):
            producer = dict(task, step="mac", id=task["web_id"])
            home_evidence.restore(HOME, producer, task["web"], path)
        if task["step"] == "build":
            producer = dict(task, step="arm64", id=task["payload_id"])
            home_evidence.restore(HOME, producer, task["payload"], path)
            home_env["HOME_WORKSHOP_ID"] = task["payload"]["workshop"]["id"]
            home_env["PERECIX_BOOT_TAG"] = task["payload"]["PERECIX_BOOT_TAG"]
        update = None
        if task["step"] == "update":
            from .home_provider import Assignment

            update = Assignment(HOME, task, path, home_env, stop, report)
        result = execute_home(
            task["step"],
            host,
            path,
            home_env,
            stop,
            report,
            counted(invoke),
            update=update,
        )
        if update is not None and stop.is_set():
            return {"state": "cancelled"}
        if result["state"] == "success":
            result["evidence"] = home_evidence.record(HOME, task, path, home_env)
        return result
    bash = (
        str(Path(os.environ.get("ProgramFiles", "")) / "Git/bin/bash.exe")
        if os.name == "nt"
        else "/bin/bash"
    )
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
    return execute_packages(task, host, stop, report, bash, path, env, invoke)


def heartbeat(envelope, result):
    message = json.dumps(dict(envelope, result=result))
    if (
        result
        and "manifest" in result
        and "release" in result
        and len(message.encode()) > 65536
    ):
        failure = {
            "id": result["id"],
            "state": "failed",
            "code": -1,
            "log": "Home staging failed",
        }
        return json.dumps(dict(envelope, result=failure))
    return message


def verifies_signatures(root):
    try:
        # The isolated child uses the worker interpreter, not the build launcher.
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "import sys; sys.path.insert(0,sys.argv[1]); "
                "from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey",
                str(root),
            ],
            check=True,
            timeout=5,
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def stage_capable(host, caps):
    if host != "mac" or "home" not in caps or sys.platform != "darwin":
        return False
    # The protected Worker carries the library next to its deploy folder.
    return verifies_signatures(Path(__file__).resolve().parents[1])


def worker_capabilities(host):
    caps = capabilities(host) + [capability(host), "resume-handoff-v1"]
    if host == "mac" and "home" in caps:
        caps.append("home-sign-v1")
    if stage_capable(host, caps):
        caps.append("home-stage-v1")
        if sys.version_info >= (3, 11) and shutil.which("gh"):
            caps.append("home-upload-v1")
    return caps


def worker(address, listen=False):
    host = {"darwin": "mac", "win32": "windows"}[sys.platform]
    caps = worker_capabilities(host)
    envelope = {"host": host, "os": platform.platform(), "capabilities": caps}
    spool = HOME / "spool"
    spool.mkdir(exist_ok=True)
    stop = threading.Event()
    lock = threading.Lock()
    current = None

    offering = threading.Lock()

    def channel():
        return connect(
            "wss://" + address + runtime_transfer.CHANNEL,
            ssl=ctx,
            proxy=None,
            open_timeout=6,
            max_size=65536,
            max_queue=4,
        )

    def offer():
        try:
            with channel() as ws:
                runtime_transfer.produce(ws, HOME)
        except Exception as error:
            print("Runtime:", type(error).__name__, flush=True)
        finally:
            offering.release()

    def launch(t, p):
        data = {"id": t["id"], "state": "running", "log": ""}

        def report(line, *, guest_state=None, cache_sha=None, network_wait=None):
            with lock:
                if cache_sha:
                    data["cache_sha"] = cache_sha
                if network_wait is not None:
                    data["network_wait"] = network_wait
                if guest_state:
                    data["guest_state"] = guest_state
                data["log"] = (data["log"] + "\n" + line)[-4000:]
                persist(p, data)

        try:
            if t["repo"] == "perecix-home" and t["step"] == "native":
                if host != "windows" or listen:
                    raise ValueError("Invalid runtime target")
                for attempt in range(3):
                    try:
                        runtime_transfer.receive(channel, HOME, t, stop)
                        break
                    except (OSError, ConnectionClosed):
                        if attempt == 2 or stop.wait(2):
                            raise
                if stop.is_set():
                    raise ValueError("Transfer cancelled")
                with lock:
                    persist(p, data)
            with observe(
                lambda delay: report(
                    "GitHub API backoff: " + str(delay), network_wait=delay
                )
            ):
                result = execute(t, host, stop, report)
        except Exception as e:
            result = dict(
                state="failed",
                log=clean(e),
                code=-1,
                api_error=bool(data.get("cache_sha") and transient(e)),
            )
        with lock:
            data.pop("network_wait", None)
            if t["step"] in ("stage_publication", "upload_asset"):
                if stop.is_set():
                    result = {"state": "cancelled"}
                data["log"] = ""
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
                if result.get("receiving"):
                    p.unlink()
                    result = None
                else:
                    result.update(
                        state="failed",
                        code=-1,
                        uncertain=True,
                        log="Worker restarted. Verify previous subprocess before retry.",
                    )
            ws.send(heartbeat(envelope, result))
            reply = json.loads(ws.recv(timeout=15))
            if (
                host == "mac"
                and not listen
                and reply.get("offer_runtime")
                and offering.acquire(False)
            ):
                threading.Thread(target=offer, daemon=True).start()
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
                    initial = dict(id=t["id"], state="running", log="Starting")
                    if t["repo"] == "perecix-home" and t["step"] == "native":
                        initial["receiving"] = True
                    persist(p, initial)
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
            if ws.request.path == runtime_transfer.CHANNEL and host == "mac":
                if offering.acquire(False):
                    try:
                        runtime_transfer.produce(ws, HOME)
                    finally:
                        offering.release()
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
