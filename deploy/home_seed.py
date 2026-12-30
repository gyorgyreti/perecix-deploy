"""Render a reviewed offline Dockerfile. Never invoke Docker or fetch inputs."""

import argparse
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path

from .home_linux import INSTALL, PYTHONS, REQUIREMENTS, home_environment, source_hashes

PINS = (
    "f7b11ff015b4bbc296a51b732e3725b7aa78b6fd9cd61a8d9a1688fe7f1b9f88",
    "6d65cada81c43ce7ea413bb5f5f5a64ab4696c9118c50a611ff2ca6a4f6ee2f4",
    "100b5f99cf68d16fe97ec3f1adf99c828eccecb80d9523bdf8f5c31033c133b0",
)


def recipe(repo, sha, step, context, lock, approval):
    if hashlib.sha256(lock).hexdigest() != approval:
        raise ValueError("Unapproved lock")
    manifest = json.loads(lock)
    base, files = manifest["base"], manifest["files"]
    if not re.fullmatch("python@sha256:[a-f0-9]{64}", base):
        raise ValueError("Expected official Python digest")
    if manifest["step"] != step or not re.fullmatch("[a-f0-9]{40}", sha):
        raise ValueError("Wrong target")
    with tempfile.TemporaryDirectory() as root:
        if source_hashes(repo, sha, home_environment(Path(root))) != list(PINS):
            raise ValueError("Review updated source requirements")
    if shutil.disk_usage(context).free < 8 * 1024**3:
        raise ValueError("Insufficient staging space")
    if context.is_symlink() or set(files) != {p.name for p in context.iterdir()}:
        raise ValueError("Unexpected build context")
    if any(files.get(k) != v for k, v in zip(REQUIREMENTS, PINS)):
        raise ValueError("Wrong requirements")
    for ext in (".deb", ".whl"):
        if not any(name.endswith(ext) for name in files):
            raise ValueError("Incomplete offline inputs")
    commands = [
        f"FROM {base}",
        "WORKDIR /opt/home",
        "COPY " + " ".join(sorted(files)) + " ./",
    ]
    checks = []
    for name, digest in sorted(files.items()):
        if name not in REQUIREMENTS and not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.+~%-]*\.(deb|whl)", name
        ):
            raise ValueError("Unexpected filename")
        path = context / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected regular file")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("Input hash mismatch")
        checks.append(f"echo '{digest}  {name}' | sha256sum -c -")
    commands.append("RUN " + " && ".join(checks))
    commands.extend(
        [
            "RUN test $(uname -m) = x86_64 && python -V | grep -F 'Python "
            + PYTHONS[step]
            + ".'",
            "RUN dpkg -i ./*.deb && mkdir /wheels && mv ./*.whl /wheels/ && chmod 644 /wheels/* requirements*.txt",
            "USER 10001:10001",
            "ENV HOME=/tmp PIP_CONFIG_FILE=/dev/null",
            "RUN " + " && ".join(INSTALL.strip().splitlines()) + " && rm -rf /tmp/venv",
        ]
    )
    return "\n".join(commands) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("sha")
    parser.add_argument("step", choices=PYTHONS)
    parser.add_argument("context", type=Path)
    parser.add_argument("lock", type=Path)
    parser.add_argument("approval")
    args = parser.parse_args()
    print(
        recipe(
            args.repo,
            args.sha,
            args.step,
            args.context,
            args.lock.read_bytes(),
            args.approval,
        ),
        end="",
    )


if __name__ == "__main__":
    main()
