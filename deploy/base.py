import json
import os
import re
import secrets
import ssl
import subprocess
import time
from pathlib import Path

from .network import read
from .profiles import DEPLOYABLE
from .profiles import HOSTS as HOSTS
from .profiles import PRODUCTS as PRODUCTS

HOME = Path(os.environ.get("DEPLOY_HOME", Path.home() / ".perecix-deploy")).resolve()
HOME.mkdir(mode=0o700, parents=True, exist_ok=True)

OWNER = "gyorgyreti"
VERSION_FILES = {repo: spec["version"] for repo, spec in PRODUCTS.items()}
PORT = 14640


def secret(name):
    p = HOME / name
    if not p.exists():
        with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(36))
    return p.read_text().strip()


def clean(text):
    text = re.sub(
        r"(?i)(?:[^\s]*(?:password|secret|token|key=|authorization|bearer|signature|cookie|credential)[^\n]*|gh[pousr]_\w+|github_pat_\w+|https?://\S+@\S+|-----BEGIN.*?-----END[^\n]+)",
        "[redacted]",
        str(text),
        flags=re.DOTALL,
    )
    text = re.sub(
        r"(?im)(?:^.*(?:password|secret|token|authorization|cookie|credential|api[_-]?key|private[_-]?key|bearer).*$|(?:gh[pousr]_|github_pat_)[\w-]+|-----BEGIN[^\n]*[\s\S]*?(?:-----END[^\n]*|$))",
        "[redacted]",
        text,
    )
    return text.replace(str(Path.home()), "~")[-4000:]


def run(*a, cwd=None, timeout=60, env=None):
    r = subprocess.run(
        a,
        cwd=cwd,
        timeout=timeout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf8",
        errors="replace",
        env={
            **(os.environ if env is None else env),
            "GIT_TERMINAL_PROMPT": "0",
            "GH_PROMPT_DISABLED": "1",
        },
    )
    if r.returncode:
        raise RuntimeError(clean(r.stderr or r.stdout or "command failed"))
    return r.stdout.strip()


def api(repo, path, method="GET", **fields):
    if repo not in VERSION_FILES or (repo not in DEPLOYABLE and method != "GET"):
        raise ValueError("Unknown repository")
    args = ["gh", "api", "--method", method, f"repos/{OWNER}/{repo}/{path}"]
    for k, v in fields.items():
        args += ["-f", k + "=" + str(v)]

    def request():
        return json.loads(run(*args, timeout=35) or "{}")

    return read(request) if method == "GET" else request()


def version(repo, sha):
    import base64

    path = VERSION_FILES[repo]
    data = api(repo, "contents/" + path + "?ref=" + sha)
    raw = base64.b64decode(data["content"])
    return parse_version(path, raw)


def parse_version(path, raw):
    v = raw.decode().strip() if path == "VERSION" else json.loads(raw)["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", v):
        raise ValueError("Unsupported version")
    return v


def discover(repo):
    sha = api(repo, "commits/main")["sha"]
    v = version(repo, sha)
    releases = api(repo, "releases?per_page=50")
    latest = next(
        (x["tag_name"] for x in releases if not x["draft"] and not x["prerelease"]),
        None,
    )
    return dict(
        repo=repo,
        sha=sha,
        version=v,
        latest=latest,
        pending=latest is None
        or tuple(map(int, v.split(".")))
        > tuple(map(int, latest.lstrip("v").split("."))),
        seen=time.time(),
    )


def issue(name, ip=None):
    import datetime as dt
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = HOME / (name + ".key")
    if key.exists():
        return
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.UTC)
    c = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(k.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=365))
    )
    if ip:
        c = c.add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.IPAddress(ipaddress.ip_address(a))
                    for a in set([ip, "127.0.0.1"])
                ]
            ),
            False,
        )
    with open(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(
            k.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    (HOME / (name + ".crt")).write_bytes(
        c.sign(k, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)
    )


def tls(server=False):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    name = "controller" if server else "worker"
    ctx.load_cert_chain(HOME / (name + ".crt"), HOME / (name + ".key"))
    if server:
        for host in HOSTS:
            if (HOME / (host + ".crt")).exists():
                ctx.load_verify_locations(HOME / (host + ".crt"))
    else:
        ctx.load_verify_locations(HOME / "controller.crt")
    return ctx
