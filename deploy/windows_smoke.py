"""Run under isolated Windows 3.11 in the pinned Home checkout."""

import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

RUNTIME = "data/controller/windows-x64/runtime.tar.gz"
IMPORTS = "import websockets, cryptography, tinytuya, av, bleak"
REQ = "requirements-controller.txt"
PYTHON = "python.tar.gz"
MARKERS = {
    'sys_platform == "darwin" or sys_platform == "win32"',
    'sys_platform == "darwin" and platform_machine == "x86_64"',
    'sys_platform != "darwin" or platform_machine != "x86_64"',
}


def check(ok):
    if not ok:
        raise ValueError("Invalid Windows runtime")


def reserved(part):
    return re.fullmatch(
        r"CON|PRN|AUX|NUL|(?:COM|LPT)[0-9]",
        part.split(".")[0].rstrip(),
        re.IGNORECASE,
    )


def wheel(name):
    # Only a numeric version epoch may introduce an exclamation mark.
    pattern = (
        r"wheels/[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)*-[0-9]+![0-9]+(?:\.[0-9]+)*"
        r"(?:-[0-9][a-zA-Z0-9_]*)?(?:-[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)*){3}\.whl"
        if "!" in name
        else r"wheels/[a-zA-Z0-9_.+-]+\.whl"
    )
    return re.fullmatch(pattern, name) and not reserved(name.split("/")[1])


def fingerprint(entries):
    wheels = set(entries) - {REQ, PYTHON}
    check(REQ in entries and PYTHON in entries and wheels)
    check(all(wheel(name) for name in wheels))
    check(all(item["size"] > 0 for item in entries.values()))
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def members(data, inner=False):
    seen = set()
    files = {}
    total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for item in archive:
            name = item.name
            total += item.size
            check(0 <= item.size and total <= 2**30 and len(seen) < 50000)
            check(name.casefold() not in seen and not item.issparse())
            seen.add(name.casefold())
            if inner:
                for part in name.split("/"):
                    check(
                        re.fullmatch(r"[a-zA-Z0-9_+@(). -]+", part)
                        and not part.endswith((" ", "."))
                        and not reserved(part)
                    )
                check(name.startswith("python/") or name == "python" and item.isdir())
                if item.isdir():
                    continue
            else:
                check(name in (REQ, PYTHON) or wheel(name))
            check(item.type in (tarfile.REGTYPE, tarfile.AREGTYPE))
            with archive.extractfile(item) as stream:
                files[name] = {
                    "size": item.size,
                    "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                }
    if inner:
        check(files.get("python/python.exe", {}).get("size"))
    return files


def verify(folder, expected):
    actual = {}
    for path in folder.rglob("*"):
        info = path.lstat()
        check(
            not getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
        if stat.S_ISDIR(info.st_mode):
            continue
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        with path.open("rb") as stream:
            actual[path.relative_to(folder).as_posix()] = {
                "size": info.st_size,
                "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
            }
    check(actual == expected)


def smoke(package, pin, root):
    check(package.stat().st_size <= 500 * 2**20)
    data = package.read_bytes()
    entries = members(data)
    check(fingerprint(entries) == pin)
    req = Path(REQ).read_bytes()
    check(hashlib.sha256(req).hexdigest() == entries[REQ]["sha256"])
    for line in req.decode().splitlines():
        if line.strip() and not line.startswith("#"):
            pin_line, separator, marker = line.partition("; ")
            check(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*==[a-zA-Z0-9_.]+", pin_line))
            check(not separator or marker in MARKERS)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        inner = members(archive.extractfile(PYTHON).read(), True)
        # Importing updater also imports release_signature, which needs cryptography.
        wheels = root / "bootstrap-wheels"
        wheels.mkdir()
        for name in entries:
            if name.startswith("wheels/") and Path(name).name.split("-")[0] in (
                "cryptography",
                "cffi",
                "pycparser",
            ):
                (wheels / Path(name).name).write_bytes(archive.extractfile(name).read())
    check(any(wheels.glob("cryptography-*.whl")))
    deps = root / "deps"
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "pip",
            "install",
            "--no-index",
            "--only-binary=:all:",
            "--no-deps",
            "--target",
            str(deps),
            *map(str, wheels.iterdir()),
        ],
        check=True,
    )
    sys.path[:0] = [str(Path.cwd()), str(deps)]
    try:
        from controller import updater
    finally:
        del sys.path[:2]

    folder = root / "trial"
    updater.unpack(data, folder)
    verify(folder, entries)
    python = updater.venv_python(folder)
    check(python == folder / "venv/Scripts/python.exe" and updater.WINDOWS)

    completed = []

    class Offline:
        @staticmethod
        def run(args, **kwargs):
            if args[1:3] == ["-m", "venv"]:
                check(
                    args
                    == [
                        str(folder / "python/python.exe"),
                        "-m",
                        "venv",
                        str(folder / "venv"),
                    ]
                )
                verify(
                    folder, inner | {k: v for k, v in entries.items() if k != PYTHON}
                )
            elif args[1:3] == ["-m", "pip"]:
                check(
                    args
                    == [
                        str(python),
                        "-m",
                        "pip",
                        "install",
                        "--quiet",
                        "--no-index",
                        "--find-links",
                        str(folder / "wheels"),
                        "-r",
                        str(folder / REQ),
                    ]
                )
                # Even direct URLs in dependency metadata must never trigger a fetch.
                args = (
                    args
                    + ["--no-deps"]
                    + [str(p) for p in (folder / "wheels").iterdir()]
                )
            else:
                check(args == [str(python), "-c", "import websockets, cryptography"])
            kwargs.pop("check", None)
            result = subprocess.run(args, check=True, **kwargs)
            completed.append(args[2])
            return result

    original = updater.subprocess
    updater.subprocess = Offline
    try:
        updater.build_runtime(folder)
    finally:
        updater.subprocess = original
    check(completed == ["venv", "pip", "import websockets, cryptography"])
    subprocess.run([str(python), "-I", "-m", "pip", "check"], check=True, cwd=root)
    subprocess.run([str(python), "-I", "-c", IMPORTS], check=True, cwd=root)


def run_smoke(package, pin):
    # Windows releases the updater's native modules only when the child exits.
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [
                sys.executable,
                "-I",
                str(Path(__file__).resolve()),
                "--child",
                package,
                pin,
                tmp,
            ],
            check=True,
        )


if __name__ == "__main__":
    check(sys.platform == "win32" and sys.version_info[:2] == (3, 11))
    check(
        os.environ.get("PIP_NO_INDEX") == "1"
        and os.environ.get("PIP_CONFIG_FILE") == os.devnull
    )
    if len(sys.argv) == 3:
        run_smoke(*sys.argv[1:])
    else:
        check(len(sys.argv) == 5 and sys.argv[1] == "--child")
        smoke(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))
