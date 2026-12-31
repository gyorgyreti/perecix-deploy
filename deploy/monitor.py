"""Read-only LAN view of the controller's live dashboard."""

import argparse
import ipaddress
import json
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore

from .base import PORT, VERSION_FILES
from .cli import FAVICON, ui_html, ui_path
from .eligibility import HOME
from .profiles import DEPLOYABLE, PRODUCTS


def pick(obj, keys):
    return {k: obj[k] for k in keys.split() if k in obj}


def job(item):
    return pick(item, "name status phase start end labels") | {
        "checks": [pick(c, "name status seconds") for c in item.get("checks", [])]
    }


def snapshot(data):
    result = pick(data, "server_time max_attempts")
    result["profiles"] = PRODUCTS
    result["products"] = {
        k: pick(p, "repo version latest pending sha seen")
        | (pick(p, "guest_ready") if k == HOME else {})
        for k, p in data["products"].items()
        if k in VERSION_FILES
    }
    result["workers"] = {
        k: pick(w, "online busy capabilities seen") for k, w in data["workers"].items()
    }
    result["config"] = {
        k: pick(v, "windows mac android chrome extension")
        for k, v in data["config"].items()
        if k in DEPLOYABLE
    }
    result["runs"] = {}
    result["trial_routes"] = {}
    for key, r in data["runs"].items():
        if r["repo"] not in PRODUCTS:
            continue
        run = pick(r, "id repo version sha dry state start end mode branch local_only")
        if r["repo"] == HOME:
            run.update(pick(r, "blocker reason"))
        result["runs"][key] = run
        run["steps"] = {}
        for name, s in r["steps"].items():
            step = pick(
                s, "step where needs state attempt start end queued remote code reason progress"
            )
            if r["repo"] == HOME:
                step = pick(
                    s,
                    "step where needs state attempt start end queued blocker reason execution_host seconds wait proof_status guest_state uncertain progress",
                )
                step.update(
                    log="",
                    command="",
                    jobs=[],
                    history=[
                        pick(h, "attempt state start end where")
                        for h in s.get("history", [])
                    ],
                )
                run["steps"][name] = step
                continue
            for flag in (
                "network_wait",
                "uncertain",
                "intent",
                "api_error",
                "publish_only",
                "verifying",
            ):
                if s.get(flag):
                    step[flag] = True
            step["jobs"] = [job(j) for j in s.get("jobs", [])]
            step["history"] = [
                pick(h, "attempt state code start end") for h in s.get("history", [])
            ]
            step.update(log="", command="")
            run["steps"][name] = step
        if r["repo"] == HOME:
            result["trial_routes"][key] = {}
            continue
        result["trial_routes"][key] = {
            k: pick(t, "where provider status reason")
            | job(t)
            | {"job": job(t.get("job") or {})}
            for k, t in data.get("trial_routes", {}).get(key, {}).items()
        }
    return result


def monitor(address, port=PORT):
    interface = ipaddress.IPv4Interface(address)
    if not any(
        interface.network.subnet_of(ipaddress.ip_network(net))
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        raise ValueError("Use a private IPv4 address with its LAN prefix")
    html = (
        ui_html()
        .replace("__AUTH__", "")
        .replace('data-monitor="off"', 'data-monitor="on"')
        .encode()
    )
    streams = BoundedSemaphore(8)

    class Status(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass

        def headers_for(self, mime):
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.end_headers()

        def do_GET(self):
            if (
                self.headers.get("Host") != f"{interface.ip}:{self.server.server_port}"
                or ipaddress.ip_address(self.client_address[0]) not in interface.network
            ):
                return self.send_error(403)
            if ui_path(self.path):
                self.headers_for("text/html")
                return self.wfile.write(html)
            if self.path == "/favicon.svg":
                self.headers_for("image/svg+xml")
                return self.wfile.write(FAVICON.encode())
            if self.path != "/events":
                return self.send_error(404)
            if (
                self.headers.get("Origin", f"http://{self.headers['Host']}")
                != f"http://{self.headers['Host']}"
            ):
                return self.send_error(403)
            self.headers_for("text/event-stream")
            if not streams.acquire(False):
                return
            source = HTTPConnection("127.0.0.1", PORT, timeout=10)
            try:
                source.request(
                    "GET", "/events", headers={"Sec-Fetch-Site": "same-origin"}
                )
                with source.getresponse() as response:
                    if response.status != 200:
                        return
                    for line in response:
                        if line.startswith(b"data: "):
                            payload = json.dumps(
                                snapshot(json.loads(line[6:])), separators=(",", ":")
                            )
                            self.wfile.write(("data: " + payload + "\n\n").encode())
                            self.wfile.flush()
            except (OSError, HTTPException, ValueError):
                pass
            finally:
                source.close()
                streams.release()

    return ThreadingHTTPServer((str(interface.ip), port), Status)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("address", help="Controller LAN IPv4 address/prefix")
    with monitor(parser.parse_args().address) as server:
        server.serve_forever()
