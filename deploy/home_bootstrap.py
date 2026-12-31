"""Standalone isolated guest entry. Only the pinned provider may supply this code."""

import base64
import hashlib
import json
import os
import re
import stat
import sys
import sysconfig
import tempfile
import zlib
from pathlib import Path
from uuid import UUID

REVISION = "42ddbe7b94db0211c63bcda5eb354a4bbad7cf6b"
PACKAGE = "8c429d9028a2da7a888f2db58978cf85fac04d276d5f8c14fc0d0e0705bf9bf1"
MANIFEST = {
    "__init__.py": "f0be4bfce9a67c9f84baa67661bb8c05da9a860df8dcbe1ad619beb921395318",
    "file_digest.py": "13b12fdcf81414a2ef3a6bc2f4e31e1b56a73d60607245d4f553748491806043",
    "home.py": "afd80abf49742198c3c87c1a57aa268e54ccfcdabdb3b66109259b24e1e50a35",
    "home_evidence.py": "bb0e536241158a91c39d965bf5909e14c0a777056cd94b54f054187295feb082",
    "home_export.py": "b3d597b9cfca3e606bccc51fc15f7bc96a02f401fe0fa52956fd8a8c72aaa90b",
    "home_guest.py": "d091dcee359db7d92c4f68706c402f0a14f1047cb8c258bfb8c4e4861538a680",
    "home_import.py": "8c4bbb47c1e0890429b374d6bb8e8d90736c4d36432255c65db11dcb3547d118",
    "home_linux.py": "9c8a5635db866e4549eed921416817e0acfb0b0bdecd925e6da6762bd7d15f9a",
    "home_receive.py": "f30ee980e083f438dd5aa397185485834bb95607c1901166b0d761acb84d8c64",
    "home_stage_paths.py": "436296f72b90b0b01e1ee82b112860352363164dbf79e1cea5e84fee6b90b5ac",
    "home_trial_stage.py": "5271c5b62e9378d382c2b2bcceb3f05adc87a78bc4f36a5096cb6c92b03668c7",
    "home_vm.py": "d70a6561c0f9eef7bbb9cddfe9ccca094beaf33b1e5782b974a9afac37142830",
    "windows_smoke.py": "825e12266a97a8d14e9b2f570013ed61ff244460277907d3ce0c62db0a1e3b73",
}
LIMITS = (110000, 32000, 40000)
CHUNK = 32767
REPLY = 4096
PROGRESS = 65536
STOP = {"status": "stopped", "retry": False}


def check(condition):
    if not condition:
        raise ValueError("Invalid trial transfer")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def canonical(raw):
    value = json.loads(raw.decode("ascii"))
    check(type(value) is dict and encode(value) == raw)
    return value


def verified(package):
    check(type(package) is bytes and len(package) <= LIMITS[0])
    files = canonical(package)
    check(files.keys() == MANIFEST.keys())
    for name, pin in MANIFEST.items():
        check(digest(files[name].encode()) == pin)
    check(digest(package) == PACKAGE)
    return files


def unpack(args):
    check(3 <= len(args) <= 5 and sum(map(len, args)) <= 110000)
    blocks = []
    for index, limit in enumerate(LIMITS):
        chunks = []
        while args and args[0].startswith(str(index)):
            part = args.pop(0)[1:]
            check(0 < len(part) <= CHUNK and (not chunks or len(chunks[-1]) == CHUNK))
            chunks.append(part)
        data = "".join(chunks)
        compressed = base64.b64decode(data, validate=True)
        check(base64.b64encode(compressed).decode() == data)
        stream = zlib.decompressobj()
        block = stream.decompress(compressed, limit + 1)
        check(len(block) <= limit and stream.eof and not stream.unused_data)
        blocks.append(block)
    check(not args)
    return blocks


def assignment(raw):
    request = canonical(raw)
    check(set(request) == {"run", "task", "boot", "expected_seal"})
    task = request["task"]
    check(task["repo"] == "perecix-home" and task["batch"] == task["build_id"])
    check(re.fullmatch("[0-9a-f]{40}", task["sha"]))
    ids = ("run_id", "id", "web_id", "payload_id", "build_id")
    check(
        type(task) is dict
        and set(task)
        == {*ids, "repo", "step", "version", "sha", "batch", "web", "payload", "build"}
    )
    check(task["step"] == "update" and request["run"] == task["run_id"])
    check(all(re.fullmatch("[a-f0-9]{32}", task[k]) for k in ids))
    check(re.fullmatch("[a-f0-9]{64}", request["expected_seal"]))
    boot = request["boot"]
    check(str(UUID(boot, version=4)) == boot)
    check(len({boot.replace("-", ""), *(task[k] for k in ids)}) == 6)
    return request


def preflight(boot):
    check(sys.flags.isolated and sys.flags.dont_write_bytecode)
    check(os.uname().sysname == "Linux" and os.uname().machine == "aarch64")
    check(os.getuid() == os.geteuid() == os.getgid() == os.getegid() == 0)
    check(Path("/proc/sys/kernel/random/boot_id").read_text().strip() == boot)
    parent = Path("/run")
    info = parent.lstat()
    check(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)
    return parent


def private(info, mode):
    check(info.st_uid == 0 and info.st_mode == mode)


def install(parent, files):
    root = Path(tempfile.mkdtemp(dir=parent, prefix="trial-helper-"))
    private(root.lstat(), stat.S_IFDIR | 0o700)
    folder = root / "deploy"
    folder.mkdir(mode=0o700)
    private(folder.lstat(), stat.S_IFDIR | 0o700)
    for name, pin in MANIFEST.items():
        path = folder / name
        data = files[name].encode()
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as target:
            check(target.write(data) == len(data))
            original = os.fstat(fd)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
            info = os.fstat(source.fileno())
            private(info, stat.S_IFREG | 0o600)
            check(info.st_nlink == 1 and os.path.samestat(info, original))
            check(digest(source.read(len(data) + 1)) == pin)
    check(set(os.listdir(folder)) == MANIFEST.keys() and os.listdir(root) == ["deploy"])
    return root


def invoke(root, request, receipt, send=None):
    lib = Path(sysconfig.get_path("stdlib"))
    check(
        lib.is_absolute()
        and not any(k == "deploy" or k.startswith("deploy.") for k in sys.modules)
    )
    sys.path[:] = [str(root), str(lib), str(lib / "lib-dynload")]
    from deploy.home_guest import run_update

    return run_update(receipt=receipt, send=send, **request)


def result(value):
    check(
        type(value) is dict
        and set(value) in ({"status", "retry"}, {"status", "retry", "detail"})
        and value["retry"] is False
    )
    detail = value.get("detail", "")
    check(type(detail) is str and re.fullmatch(r"[\n -~]{0,1500}", detail))
    check(value["status"] in ("passed", "failed", "timeout", "stopped"))
    return encode(value)


def line(raw):
    """One line of the running trial. The answer itself never holds a line end."""
    check(re.fullmatch(rb"\+ [ -~]{1,200}", raw))
    return raw[2:].decode("ascii")


def receive(args, send=None):
    try:
        package, raw, receipt = unpack(args)
        request = assignment(raw)
        record = json.loads(receipt.decode("ascii"))
        check(json.dumps(record, sort_keys=True, allow_nan=False).encode() == receipt)
        check(record["manifest_sha256"] == request["expected_seal"])
        files = verified(package)
        parent = preflight(request["boot"])
        return result(invoke(install(parent, files), request, receipt, send))
    except Exception as exc:  # noqa: BLE001 - only the place of the failed check
        places, step = [], exc.__traceback__
        while step:
            places.append(f"{step.tb_frame.f_code.co_name}.{step.tb_lineno}")
            step = step.tb_next
        name = "bootstrap " + " > ".join([type(exc).__name__, *places[-8:]])
        return encode(dict(STOP, detail=re.sub(r"[^ -~]", "?", name)[:400]))


if __name__ == "__main__":
    os.environ.clear()
    os.environ["PATH"] = "/usr/bin:/bin"
    os.chdir("/")
    os.umask(0o077)
    os.closerange(3, 1 << 20)
    output = os.dup(1)
    with open(os.devnull, "r+b") as null:
        for channel in range(3):
            os.dup2(null.fileno(), channel)
    os.write(output, receive(sys.argv[1:], lambda raw: os.write(output, raw)))
    os.close(output)
