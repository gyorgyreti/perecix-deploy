"""Single-flight runtime relay on a dedicated, certificate-pinned WebSocket."""

import hashlib
import json
import re
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from .home_evidence import (
    checked,
    directory,
    identity,
    inventory,
    require,
    trial_origin,
)
from .windows_smoke import RUNTIME

CHANNEL = "/runtime-v1"
CHUNK = 32768
LIMIT = 500 * 2**20


def ticket(task):
    identity(task)
    require(task["step"] == "native")
    origin = trial_origin(task)
    require(origin["runtime"]["size"] <= LIMIT)
    return dict(
        run=task["run_id"],
        producer=task["build_id"],
        target=task["id"],
        manifest=origin["build_manifest_sha256"],
        **origin["runtime"],
    )


def lengths(size):
    for offset in range(0, size, CHUNK):
        yield min(CHUNK, size - offset)


def chunk(ws, length):
    data = ws.recv(timeout=15)
    require(type(data) is bytes and len(data) == length)
    return data


def produce(ws, home):
    pin = json.loads(ws.recv(timeout=15))
    require(set(pin) == {"run", "producer", "target", "size", "manifest", "sha256"})
    for key in ("run", "producer", "target"):
        require(re.fullmatch("[a-f0-9]{32}", pin[key]))
    require(type(pin["size"]) is int and 0 < pin["size"] <= LIMIT)
    for key in ("manifest", "sha256"):
        require(re.fullmatch("[a-f0-9]{64}", pin[key]))
    root = directory(home, ("home-cache", pin["run"], pin["producer"]))
    require(checked(root.with_suffix(".sha256"), False).read_text() == pin["manifest"])
    path = Path(RUNTIME)
    source = checked(directory(root, path.parent.parts) / path.name, False)
    require(source.stat().st_size == pin["size"])
    with source.open("rb") as stream:
        for length in lengths(pin["size"]):
            data = stream.read(length)
            require(len(data) == length)
            ws.send(data)
        require(not stream.read(1))
    ws.send("end")


def receive(channel, home, task, stop):
    pin = ticket(task)
    root = directory(home, ("home-inputs", pin["run"]), True)
    dest = root / pin["producer"]
    if dest.exists():
        require(set(inventory(dest, hashes=False)) == {RUNTIME})
        require(inventory(dest) == {RUNTIME: task["build"]["files"][RUNTIME]})
        return
    require(not stop.is_set())
    digest = hashlib.sha256()
    with channel() as ws, tempfile.TemporaryDirectory(dir=root) as tmp:
        ws.send(json.dumps(pin))
        stage = Path(tmp)
        path = Path(RUNTIME)
        file = directory(stage, path.parent.parts, True) / path.name
        with file.open("xb") as stream:
            for length in lengths(pin["size"]):
                require(not stop.is_set())
                data = chunk(ws, length)
                digest.update(data)
                stream.write(data)
                ws.send("next")
        require(digest.hexdigest() == pin["sha256"])
        require(ws.recv(timeout=15) == "commit" and not stop.is_set())
        stage.rename(dest)


class Relay:
    def __init__(self, engine):
        self.engine = engine
        self.busy = threading.Lock()
        self.pending = threading.Event()
        self.available = threading.Event()
        self.source = None
        self.reverse = None
        self.guard = threading.Lock()

    def authorize(self, pin, *, full=True):
        with self.engine.lock:
            run = self.engine.data["runs"][pin["run"]]
            require(run["repo"] == "perecix-home" and run["state"] == "running")
            build, native = (run["steps"][key] for key in ("build", "native"))
            require(build["where"] == "mac" and build["state"] == "success")
            require(native["where"] == "windows" and native["state"] == "running")
            require(build["id"] == pin["producer"] and native["id"] == pin["target"])
            require(build["evidence"]["manifest_sha256"] == pin["manifest"])
            if full:
                expected = ticket(self.engine.task(run, native))
                require(expected == pin and type(pin["size"]) is int)

    def offer(self, ws):
        done = threading.Event()
        with self.guard:
            require(self.pending.is_set() and self.source is None)
            self.source = ws, done
            self.available.set()
        done.wait()

    @contextmanager
    def producer(self):
        if self.reverse:
            with self.reverse() as ws:
                yield ws
            return
        self.pending.set()
        try:
            require(self.available.wait(9))
            yield self.source[0]
        finally:
            with self.guard:
                self.pending.clear()
                self.available.clear()
                if self.source:
                    self.source[1].set()
                    self.source = None

    def transfer(self, ws):
        pin = json.loads(ws.recv(timeout=10))
        self.authorize(pin)
        require(self.busy.acquire(False))
        try:
            with self.producer() as mac:
                self.authorize(pin)
                mac.send(json.dumps(pin))
                digest = hashlib.sha256()
                for length in lengths(pin["size"]):
                    data = chunk(mac, length)
                    self.authorize(pin, full=False)
                    digest.update(data)
                    ws.send(data)
                    require(ws.recv(timeout=15) == "next")
                require(mac.recv(timeout=15) == "end")
                require(digest.hexdigest() == pin["sha256"])
                self.authorize(pin)
                ws.send("commit")
        finally:
            self.busy.release()
