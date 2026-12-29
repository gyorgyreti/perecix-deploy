import argparse
import hmac
import http.server
import ipaddress
import json
import os
import ssl
import threading
import time
from pathlib import Path

from websockets.sync.server import serve

from .base import HOME, HOSTS, PORT, clean, issue, secret, tls
from .engine import Engine

OPS = {
    "list_repositories": [],
    "list_releases": ["repo"],
    "list_workers": [],
    "get_release_plan": ["repo", "commit_sha"],
    "verify_candidate": ["repo", "branch", "commit_sha", "configuration"],
    "start_deploy": ["repo", "commit_sha", "configuration"],
    "get_deploy_status": ["run_id"],
    "wait_for_deploy": ["run_id", "timeout"],
    "get_failed_steps": ["run_id"],
    "get_error_log": ["run_id", "step_id"],
    "retry_step": ["run_id", "step_id"],
    "cancel_deploy": ["run_id"],
}


def controller(addr):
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
            if self.path == "/":
                return self.respond(
                    "text/html",
                    Path(__file__)
                    .with_name("ui.html")
                    .read_text(encoding="utf8")
                    .replace("__AUTH__", ui),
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
    engine = Engine(HOME / "controller.sqlite")

    def handle(ws):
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
        if not host:
            return
        for data in ws:
            msg = json.loads(data)
            if msg["host"] != host:
                return
            ws.send(json.dumps(engine.heartbeat(host, msg)))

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
        while True:
            try:
                with connect(
                    "wss://" + address + ":" + str(PORT + 1),
                    ssl=client,
                    server_hostname="mac",
                    proxy=None,
                    open_timeout=6,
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
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["start", "mcp", "init"])
    parser.add_argument(
        "--mode", choices=["controller", "worker"], default="controller"
    )
    parser.add_argument("--address", default="127.0.0.1")
    parser.add_argument("--listen", action="store_true")
    args = parser.parse_args()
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
        controller(args.address)
    else:
        from .worker import worker

        worker(args.address, args.listen)


if __name__ == "__main__":
    main()
