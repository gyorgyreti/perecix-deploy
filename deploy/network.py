"""Only repeat safe GitHub reads. Never wrap a mutation in read()."""

import re
import socket
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar

_observer = ContextVar("network_observer", default=None)


def transient(exc):
    return isinstance(
        exc, (TimeoutError, subprocess.TimeoutExpired, ConnectionError, socket.gaierror)
    ) or (
        isinstance(exc, (RuntimeError, OSError))
        and bool(
            re.search(
                r"timeout|timed out|temporary failure|no such host|name resolution|lookup .*:|dial tcp|"
                r"connection (?:reset|refused|aborted|closed)|unexpected EOF|: EOF|"
                r"could not resolve|HTTP(?:/[\d.]+)?[ :]+(?:408|429|5\d\d)\b|TLS handshake timeout|"
                r"network is unreachable|host is unreachable|broken pipe|getaddrinfo failed",
                str(exc),
                re.I,
            )
        )
    )


@contextmanager
def observe(callback):
    token = _observer.set(callback)
    try:
        yield
    finally:
        _observer.reset(token)


def read(request):
    notify = _observer.get()
    for attempt in range(4):
        try:
            value = request()
        except Exception as exc:
            if not transient(exc) or attempt == 3:
                raise
            delay = 2 ** (attempt + 1)
            if notify:
                notify(delay)
            time.sleep(delay)
        else:
            if notify and attempt:
                notify(0)
            return value


def interrupted_handoff(s):
    return (
        s.get("where") in ("mac", "windows")
        and s.get("code") == -1
        and (
            s.get("cache_sha")
            or re.match(
                r'^Get "https://api\.github\.com/repos/[^/]+/[^/]+/releases\?per_page=100": ',
                s.get("log", ""),
            )
            and transient(RuntimeError(s["log"]))
        )
    )


def problem(s):
    if s.get("network_wait") and s["state"] == "running":
        return "network_wait"
    if s.get("uncertain") and s.get("intent") and not s.get("remote"):
        return "dispatch_unknown"
    if s.get("api_error") or (interrupted_handoff(s) and not s.get("cache_sha")):
        return "github_api"
    return ""
