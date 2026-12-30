"""Optional LAN status page. No controller API or worker credentials."""

import argparse
import ipaddress
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .base import HOME, PORT

APPS = {f"perecix-{name.lower()}": name for name in ("App", "Capture", "Notes", "Safe")}
STEPS = {
    "build": ("Fordítás", "Build"),
    "windows": ("Windows",) * 2,
    "mac": ("Mac",) * 2,
    "android": ("Android",) * 2,
    "chrome": ("Chrome",) * 2,
    "extension": ("Bővítmény", "Extension"),
    "publish": ("Közzététel", "Publish"),
}
LABELS = {
    "success": ("Sikeres", "Successful"),
    "failed": ("Hiba", "Failed"),
    "running": ("Folyamatban", "Running"),
    "waiting": ("Várakozik", "Waiting"),
    "queued": ("Sorban", "Queued"),
    "approval": ("Jóváhagyásra vár", "Awaiting approval"),
    "starting": ("Indul", "Starting"),
    "cancelled": ("Megszakítva", "Cancelled"),
    "hosted": ("GitHub",) * 2,
    "fallback": ("Tartalék útvonal", "Fallback"),
    "trial": ("Próba", "Trial"),
    "release": ("Kiadás", "Release"),
    "unknown": ("Ismeretlen", "Unknown"),
}


def page(runs, en):
    def badge(key):
        key = key if key in LABELS else "unknown"
        return f'<b class="{key}">{LABELS[key][en]}</b>'

    cards = []
    seen = set()
    for run in sorted(runs, key=lambda r: r["start"], reverse=True):
        repo = run["repo"]
        if repo not in APPS or repo in seen:
            continue
        seen.add(repo)
        version = str(run["version"])
        if not re.fullmatch(r"[0-9]{1,6}(?:[.][0-9]{1,6}){2}", version):
            version = ""
        start = datetime.fromtimestamp(run["start"]).strftime("%m.%d. %H:%M")
        mode = LABELS["trial" if run["dry"] else "release"][en]
        rows = "".join(
            f"<li>{name[en]} {badge(run['steps'][key]['state'])}</li>"
            for key, name in STEPS.items()
            if key in run["steps"] and run["steps"][key]["state"] != "skipped"
        )
        cards.append(f"""<article><small>{mode} · {start}</small>
        <h2>{APPS[repo]} {version} {badge(run["state"])}</h2>
        <ul>{rows}</ul></article>""")
    title = ("Legutóbbi futások", "Latest runs")[en]
    updated = ("Frissítve", "Updated")[en]
    empty = ("Még nincs futás.", "No runs yet.")[en]
    return f"""<!doctype html><html lang="{("hu", "en")[en]}"><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Perecix Deploy</title>
<style>
:root{{--bg:#edf3ee;--card:white;--ink:#203b33;--ok:#20704d;--err:#ad3535;--line:#829d9038}}
@media(prefers-color-scheme:dark){{:root{{--bg:#101c19;--card:#1d302a;--ink:#e0eee7;--ok:#93d9ad;--err:#ff9898}}}}
body{{margin:24px auto;padding:0 16px;max-width:760px;font:16px system-ui;background:var(--bg);color:var(--ink)}}
a{{float:right;color:inherit}}h1{{font-size:25px;margin:6px 0}}small{{opacity:.78}}
main{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));gap:14px;margin-top:20px}}
article{{background:var(--card);border-radius:18px;padding:18px;border:1px solid var(--line)}}
h2,li{{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}}
h2{{font-size:19px;margin:6px 0 14px}}ul{{margin:0;padding:0}}li{{border-top:1px solid var(--line);padding:7px 0;font-size:14px}}
b{{font-size:14px}}.success{{color:var(--ok)}}.failed{{color:var(--err)}}.running,.approval{{background:var(--line);padding:4px 8px;border-radius:8px}}
</style><body><a href="{("/en", "/")[en]}">{("English", "Magyar")[en]}</a>Perecix Deploy
<h1>{title}</h1><small>{updated} · {datetime.now():%H:%M:%S}</small>
<main>{"".join(cards) or empty}</main></body></html>"""


def render(db, en):
    with closing(
        sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as conn:
        body = conn.execute("SELECT body FROM state WHERE id=1").fetchone()
    return page(json.loads(body[0])["runs"].values() if body else [], en)


def monitor(address, db):
    interface = ipaddress.IPv4Interface(address)
    if not any(
        interface.network.subnet_of(ipaddress.ip_network(net))
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        raise ValueError("Use a private IPv4 address with its LAN prefix")

    class Status(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def do_GET(self):
            if (
                self.headers.get("Host") != f"{interface.ip}:{PORT}"
                or ipaddress.ip_address(self.client_address[0]) not in interface.network
            ):
                return self.send_error(403)
            if self.path not in ("/", "/en"):
                return self.send_error(404)
            try:
                content = render(db, self.path == "/en").encode()
                self.send_response(200)
            except (sqlite3.Error, ValueError, KeyError, TypeError):
                content = "Deploy unavailable / A Deploy nem elérhető".encode()
                self.send_response(503)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Refresh", "5")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            )
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    return ThreadingHTTPServer((str(interface.ip), PORT), Status)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("address", help="Controller LAN IPv4 address/prefix")
    with monitor(parser.parse_args().address, HOME / "controller.sqlite") as server:
        server.serve_forever()
