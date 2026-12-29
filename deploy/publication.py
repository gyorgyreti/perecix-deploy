"""Publish verified signing output using the Releases API, without a publish runner."""

import base64
import hashlib
import json
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import unquote

from .base import OWNER, api, run


def unpack(archive, root, digest, version, repo):
    if digest != "sha256:" + hashlib.file_digest(archive, "sha256").hexdigest():
        raise ValueError("Signing archive digest mismatch")
    files = {}
    with zipfile.ZipFile(archive) as z:
        for entry in z.infolist():
            name = entry.filename
            if (
                not re.fullmatch(r"[a-zA-Z0-9_+.()-]+", name)
                or name in (".", "..")
                or name.lower() in files
                or not entry.file_size
                or entry.file_size > 1024**3
            ):
                raise ValueError("Unexpected signing output")
            data = z.read(entry)
            with (root / name).open("xb") as f:
                f.write(data)
            files[name.lower()] = (name, "sha256:" + hashlib.sha256(data).hexdigest())
    manifest = json.loads((root / "latest.json").read_bytes())
    if manifest["version"].removeprefix("v") != version:
        raise ValueError("Incorrect update version")
    prefix = f"https://github.com/{OWNER}/{repo}/releases/download/v{version}/"
    expected = ["-setup.exe", ".app.tar.gz", ".dmg"]
    if repo.endswith(("notes", "safe")):
        expected += [".apk"]
    if repo.endswith("capture"):
        expected += [".zip"]
    if not all(any(n.endswith(end) for n in files) for end in expected):
        raise ValueError("Incomplete signing output")
    urls = set()
    for entry in manifest["platforms"].values():
        url = entry["url"]
        if not url.startswith(prefix) or not entry["signature"]:
            raise ValueError("Invalid updater entry")
        name = unquote(url[len(prefix) :])
        if name.lower() not in files:
            raise ValueError("Missing update file")
        urls.add(name)
    if not all(any(n.endswith(end) for n in urls) for end in expected[:2]):
        raise ValueError("Missing desktop platform")
    return dict(files.values())


def publish(engine, r, s):
    repo, sha, version = r["repo"], r["sha"], r["version"]
    tag = "v" + version

    def guard():
        if (
            r["dry"]
            or not r.get("approved")
            or r["state"] != "running"
            or r["branch"] != "main"
            or api(repo, "commits/main")["sha"] != sha
            or api(repo, "git/ref/tags/" + tag)["object"]["sha"] != sha
        ):
            raise ValueError("Release no longer authorized")

    guard()
    if not s.get("signed"):
        assets = api(repo, f"actions/runs/{s['remote']}/artifacts")["artifacts"]
        (asset,) = [
            x
            for x in assets
            if x["name"] == "signed-release"
            and not x["expired"]
            and x["workflow_run"]["head_sha"] == sha
        ]
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as archive:
            root = Path(tmp)
            subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{OWNER}/{repo}/actions/artifacts/{asset['id']}/zip",
                ],
                stdout=archive,
                check=True,
                timeout=600,
            )
            archive.seek(0)
            expected = unpack(archive, root, asset["digest"], version, repo)
            if s.get("uploading"):
                raise ValueError("Check prior draft before retrying")
            notes = ""
            if repo != "perecix-app":
                notes = base64.b64decode(
                    api(repo, "contents/.github/release-notes.md?ref=" + sha)["content"]
                ).decode()
            guard()
            with engine.lock:
                s.update(uploading=True, log="Uploading signed release draft")
                engine.save()
            title = "Perecix" + (
                "" if repo == "perecix-app" else " " + repo.split("-")[1].title()
            )
            run(
                "gh",
                "release",
                "create",
                tag,
                "--repo",
                OWNER + "/" + repo,
                "--verify-tag",
                "--draft",
                "--title",
                title + " " + version,
                "--notes",
                notes,
                *expected,
                cwd=root,
                timeout=900,
            )
            with engine.lock:
                s.update(signed=expected)
                engine.save()
    (rel,) = [x for x in api(repo, "releases?per_page=100") if x["tag_name"] == tag]

    def verify(rel):
        if (
            rel["tag_name"] != tag
            or {
                x["name"]: x.get("digest")
                for x in rel["assets"]
                if x["state"] == "uploaded"
            }
            != s["signed"]
        ):
            raise ValueError("Release asset digest mismatch")

    verify(rel)
    if rel["draft"]:
        guard()
        if s.get("patching"):
            raise ValueError("Check release API status")
        with engine.lock:
            s.update(patching=True)
            engine.save()
        rel = json.loads(
            run(
                "gh",
                "api",
                "--method",
                "PATCH",
                f"repos/{OWNER}/{repo}/releases/{rel['id']}",
                "-F",
                "draft=false",
                "-f",
                "make_latest=true",
            )
        )
    if rel["draft"]:
        raise ValueError("Draft was not published")
    verify(rel)
    return rel["html_url"]
