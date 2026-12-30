import argparse
import hmac
import http.server
import ipaddress
import json
import os
import re
import ssl
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from websockets.sync.server import serve

from .base import HOME, HOSTS, PORT, clean, issue, secret, tls
from .eligibility import HomeGrant
from .engine import Engine
from .runtime_transfer import CHANNEL, Relay

OPS = {
    "list_repositories": [],
    "list_releases": ["repo"],
    "list_workers": [],
    "get_release_plan": ["repo", "commit_sha", "configuration"],
    "verify_candidate": ["repo", "branch", "commit_sha", "configuration"],
    "start_deploy": ["repo", "commit_sha", "configuration"],
    "get_deploy_status": ["run_id"],
    "wait_for_deploy": ["run_id", "timeout"],
    "get_failed_steps": ["run_id"],
    "get_error_log": ["run_id", "step_id"],
    "retry_step": ["run_id", "step_id", "manifest_sha256"],
    "cancel_deploy": ["run_id"],
}


# A branch with three nodes on the same 200-unit grid as the Perecix marks.
DEPLOY_LINE = (
    "M68 100a15 15 0 1 1-30 0a15 15 0 1 1 30 0Z"
    "M68 100H91M91 100V78Q91 62 107 62H124"
    "M91 100V122Q91 138 107 138H124"
    "M124 138a18 18 0 1 1 36 0a18 18 0 1 1-36 0Z"
    "M126 54a18 18 0 0 0 25 24"
)
FAVICON = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="-10 -10 220 220">
<rect width="200" height="200" rx="46" fill="#141414"/>
<g transform="translate(100 100) scale(1.25) translate(-99 -100)">
<path d="{DEPLOY_LINE}" fill="none" stroke="#fff" stroke-width="13" stroke-linecap="round" stroke-linejoin="round"/>
<circle cx="158" cy="47" r="13" fill="#1FA971"/></g></svg>"""


def ui_html():
    # Keep the existing inline-only script policy and serve the component offline.
    here = Path(__file__).parent
    return (
        here.joinpath("ui.html")
        .read_text(encoding="utf8")
        .replace("__DEPLOY_LINE__", DEPLOY_LINE)
        .replace(
            "/* PERECIX_COMPONENT */",
            here.joinpath("perecix-logo.js").read_text(encoding="utf8"),
        )
    )


def ui_path(path):
    path = path.partition("?")[0]
    return path == "/" or bool(
        re.fullmatch(
            r"/apps/perecix-(?:app|capture|notes|safe|home)"
            r"(?:/runs/[a-f0-9]{32})?(?:/(?:timeline|logs|history|settings|plan))?/?",
            path,
        )
    )


def peer_host(ws):
    peer = ws.socket.getpeercert(binary_form=True)
    host = next(
        (
            k
            for k in HOSTS
            if (HOME / (k + ".crt")).exists()
            and ssl.PEM_cert_to_DER_cert((HOME / (k + ".crt")).read_text()) == peer
        ),
        None,
    )
    return host


def handle_worker(ws, engine, relay):
    host = peer_host(ws)
    if ws.request.path == CHANNEL:
        if host == "mac":
            relay.offer(ws)
        elif host == "windows":
            relay.transfer(ws)
        return
    if not host:
        return
    for data in ws:
        if len(data.encode() if isinstance(data, str) else data) > 65536:
            return
        msg = json.loads(data)
        if msg["host"] != host:
            return
        reply = engine.heartbeat(host, msg)
        if (
            host == "mac"
            and relay.pending.is_set()
            and len(json.dumps(dict(reply, offer_runtime=True)).encode()) <= 65536
        ):
            reply["offer_runtime"] = True
        ws.send(json.dumps(reply))


def _home_grant(value):
    # One atomic startup option. Never derive authority from persisted state.
    match = re.fullmatch(
        r"(local|trial|release),([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}),"
        r"([0-9a-f]{40}),([1-9][0-9]{9})(,owner_approved=true)?",
        value,
    )
    if match:
        mode, version, sha, expires, approval = match.groups()
        deadline = int(expires)
        within_limit = deadline <= time.time() + 24 * 60 * 60
        if within_limit and (mode == "release") == bool(approval):
            return HomeGrant(sha, sha, version, mode, deadline, bool(approval))
    raise argparse.ArgumentTypeError("Invalid Home grant / Hibás Home engedély")


def _controller_engine(path, grant):
    from . import home_github

    if grant is None:
        return Engine(path)
    active = grant if grant.expires > time.time() else None
    if grant.mode == "local" or (active is None and grant.mode == "trial"):
        return Engine(path, home_grant=active)
    # Expired release credentials can only reconcile durable uncertain intents.
    release = grant.mode == "release"
    return Engine(
        path,
        home_grant=active,
        source_api=home_github.GitHubSource(grant),
        metadata_api=home_github.request if release else None,
        publication_api=home_github if release else None,
    )


def controller(addr, grant=None):
    if not ipaddress.ip_address(addr).is_private or addr == "0.0.0.0":
        raise ValueError("Private LAN address required")
    url = f"http://127.0.0.1:{PORT}"
    ui = secret("browser.token")
    token = secret("mcp.token")

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def valid(self):
            return (
                self.headers.get("Host") == f"127.0.0.1:{PORT}"
                and self.headers.get("Origin", url) == url
                and self.headers.get("Sec-Fetch-Site", "none")
                not in ("cross-site", "same-site")
            )

        def respond(self, mime, body):
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            if not self.valid():
                self.send_response(403)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(
                    (
                        "Perecix Deploy · 403\n\nBiztonsági okból ezt a hivatkozást nem lehet innen megnyitni. A vezérlő gépén nyiss új lapot, másold a címsorba az alábbi címet, majd nyomj Entert.\n\n"
                        + url
                        + "/\n\nFor security, open a new tab on the controller computer, paste the address above into the address bar and press Enter."
                    ).encode()
                )
                return
            if self.path == "/favicon.svg":
                return self.respond("image/svg+xml", FAVICON)
            if ui_path(self.path):
                return self.respond(
                    "text/html",
                    ui_html().replace("__AUTH__", ui),
                )
            if (
                self.path != "/events"
                or self.headers.get("Sec-Fetch-Site") != "same-origin"
            ):
                return self.send_error(403)
            self.respond("text/event-stream", "")
            try:
                while True:
                    with engine.events:
                        revision = engine.revision
                    self.wfile.write(
                        (
                            "data: "
                            + json.dumps(engine.call("snapshot", {}, True))
                            + "\n\n"
                        ).encode()
                    )
                    self.wfile.flush()
                    with engine.events:
                        engine.events.wait_for(
                            lambda seen=revision: engine.revision != seen, timeout=2
                        )
            except OSError:
                pass

        def do_POST(self):
            web = hmac.compare_digest(self.headers.get("X-Deploy", ""), ui)
            if not self.valid() or (
                not web
                and not hmac.compare_digest(
                    self.headers.get("Authorization", ""), "Bearer " + token
                )
            ):
                return self.send_error(403)
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size < 16384:
                    raise ValueError("Request size")
                a = json.loads(self.rfile.read(size))
                op = self.path.removeprefix("/api/")
                if op not in OPS and not (web and op in ("configure", "approve")):
                    raise ValueError("Unknown action")
                result = {"result": engine.call(op, a, web)}
            except Exception as e:
                result = {"error": clean(e)}
            self.respond("application/json", json.dumps(result))

    webserver = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    engine = _controller_engine(HOME / "controller.sqlite", grant)

    relay = Relay(engine)

    def handle(ws):
        handle_worker(ws, engine, relay)

    for interface in set([addr, "127.0.0.1"]):
        server = serve(
            handle, interface, PORT + 1, ssl=tls(True), max_size=65536, origins=[None]
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def dial(address):
        from websockets.sync.client import connect

        client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client.minimum_version = ssl.TLSVersion.TLSv1_3
        client.load_verify_locations(HOME / "mac.crt")
        client.load_cert_chain(HOME / "controller.crt", HOME / "controller.key")

        @contextmanager
        def reverse():
            with connect(
                "wss://" + address + ":" + str(PORT + 1) + CHANNEL,
                ssl=client,
                server_hostname="mac",
                proxy=None,
                open_timeout=6,
                max_size=65536,
                max_queue=4,
            ) as ws:
                if peer_host(ws) != "mac":
                    raise ValueError("Invalid producer")
                yield ws

        relay.reverse = reverse
        while True:
            try:
                with connect(
                    "wss://" + address + ":" + str(PORT + 1),
                    ssl=client,
                    server_hostname="mac",
                    proxy=None,
                    open_timeout=6,
                    max_size=65536,
                ) as ws:
                    handle(ws)
            except Exception as error:
                print("Mac:", type(error).__name__, flush=True)
            time.sleep(5)

    peer = os.getenv("DEPLOY_MAC")
    if peer and ipaddress.ip_address(peer).is_private:
        threading.Thread(target=dial, args=(peer,), daemon=True).start()
    for target in [webserver.serve_forever, engine.scan]:
        threading.Thread(target=target, daemon=True).start()
    print(url, flush=True)
    while True:
        engine.tick()
        time.sleep(1)


def singleton(mode):
    # A process-bound lock is released by the OS, even after an abrupt exit.
    f = (HOME / (mode + ".lock")).open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("Already running: " + mode)
    (HOME / (mode + ".pid")).write_text(str(os.getpid()))
    return f


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("command", choices=["start", "mcp", "init"])
    parser.add_argument(
        "--mode", choices=["controller", "worker"], default="controller"
    )
    parser.add_argument("--address", default="127.0.0.1")
    parser.add_argument("--listen", action="store_true")
    parser.add_argument(
        "--home-grant",
        type=_home_grant,
        action="append",
        metavar="MODE,VERSION,SHA,UNIX_EXPIRY[,owner_approved=true]",
        help="Controller only, absolute Unix expiry within 24 hours / Csak Controller, abszolút Unix-lejárat 24 órán belül",
    )
    args = parser.parse_args()
    if args.home_grant and (
        args.command != "start"
        or args.mode != "controller"
        or len(args.home_grant) != 1
    ):
        parser.error("One Controller grant only / Csak egy Controller engedély adható")
    if args.command == "start":
        _process_lock = singleton(args.mode)
    if args.command == "init":
        issue("controller", args.address)
        issue("worker")
        cert = HOME / (("windows" if os.name == "nt" else "mac") + ".crt")
        if not cert.exists():
            cert.write_bytes((HOME / "worker.crt").read_bytes())
    elif args.command == "mcp":
        from .mcp import stdio

        stdio(OPS)
    elif args.mode == "controller":
        controller(args.address, args.home_grant[0] if args.home_grant else None)
    else:
        from .worker import worker

        worker(args.address, args.listen)


if __name__ == "__main__":
    main()
