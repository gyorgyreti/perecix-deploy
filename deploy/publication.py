"""Publish verified signing output using the Releases API, without a publish runner."""

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import unquote

from .base import OWNER, PRODUCTS, api, run
from .network import transient as transient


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
    desktop = [
        end
        for host, end in (("windows", "-setup.exe"), ("mac", ".app.tar.gz"))
        if host in PRODUCTS[repo]["stages"]
    ]
    expected = desktop + ([".dmg"] if "mac" in PRODUCTS[repo]["stages"] else [])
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
    if not all(any(n.endswith(end) for n in urls) for end in desktop):
        raise ValueError("Missing desktop platform")
    return dict(files.values())


def resume_blocker(data, r):
    s = r["steps"]["publish"]
    b = r["steps"]["build"]
    if r["state"] != "failed" or s["state"] != "failed":
        return "not_failed"
    if any(
        x["repo"] == r["repo"]
        and (
            x["state"] in ("running", "approval")
            or any(y["state"] == "running" for y in x["steps"].values())
        )
        for x in data["runs"].values()
    ):
        return "busy"
    if s.get("verifying"):
        return ""
    if (
        r["dry"]
        or not r.get("approved")
        or r.get("branch") != "main"
        or r.get("mode") != "release"
    ):
        return "approval"
    if data["products"].get(r["repo"], {}).get("sha") != r["sha"]:
        return "main"
    if b["state"] != "success" or not b.get("remote") or not b.get("artifacts"):
        return "build"
    if (
        (s.get("uncertain") and not s.get("remote") or s.get("api_error") and s.get("remote"))
        and s.get("intent") == "v" + r["version"]
        and not s.get("publish_only")
    ):
        if s.get("publication_blocked"):
            return "evidence"
        if s["attempt"] >= int(os.getenv("DEPLOY_ATTEMPTS", "3")):
            return "attempts"
        return ""
    if (
        s.get("uncertain")
        or not s.get("remote")
        or s.get("intent") != "v" + r["version"]
        or not any(j["status"] == "success" for j in s.get("jobs", []))
        or any(j["status"] not in ("success", "skipped") for j in s["jobs"])
    ):
        return "signing"
    if s["attempt"] >= int(os.getenv("DEPLOY_ATTEMPTS", "3")):
        return "attempts"
    if s.get("publication_blocked"):
        return "evidence"
    return ""


def validate_source(engine, r, s):
    from .base import version
    from .github import verified_build

    repo, sha = r["repo"], r["sha"]
    source = engine.data["runs"][r["reused"]] if r.get("reused") else r
    if source["steps"]["build"]["state"] != "success" or any(
        r["steps"][k]["state"] not in ("success", "fallback", "hosted")
        for k in r["steps"]["build"]["needs"]
    ):
        raise ValueError("Incomplete prerequisite steps")
    if (
        source["repo"] != repo
        or source["steps"]["build"]["remote"] != r["steps"]["build"]["remote"]
    ):
        raise ValueError("Build run identity mismatch")
    if source["sha"] != sha:

        def tree(rev):
            return api(repo, "git/commits/" + rev)["tree"]["sha"]

        if not r.get("reused") or tree(source["sha"]) != tree(sha):
            raise ValueError("Build source changed")
    if version(repo, sha) != r["version"] or not verified_build(repo, source):
        raise ValueError("Build run, version or tested package evidence changed")
    path = f"actions/runs/{s['remote']}"
    meta = api(repo, path)
    if not (
        meta["id"] == s["remote"]
        and meta["status"] == "completed"
        and meta["conclusion"] == "success"
        and meta["head_sha"] == sha
        and meta["event"] == "workflow_dispatch"
        and meta["path"] == ".github/workflows/release.yml"
        and meta["head_repository"]["full_name"] == OWNER + "/" + repo
        and meta["head_branch"] == "v" + r["version"]
    ):
        raise ValueError("Signing run identity or conclusion mismatch")
    assets = api(repo, path + "/artifacts?per_page=100")["artifacts"]
    signed = [
        a
        for a in assets
        if a["name"] == "signed-release"
        and not a["expired"]
        and a["workflow_run"]["head_sha"] == sha
        and a["workflow_run"]["id"] == s["remote"]
        and re.fullmatch(r"sha256:[0-9a-f]{64}", a.get("digest") or "")
    ]
    if len(signed) != 1:
        raise ValueError(
            "Expected exactly one unexpired signed-release archive for this commit"
        )
    return {k: signed[0][k] for k in ("id", "digest")}


def find_release(repo, tag):
    matches = []
    for page in range(1, 101):
        rows = api(repo, f"releases?per_page=100&page={page}")
        matches.extend(x for x in rows if x["tag_name"] == tag)
        if len(rows) < 100:
            break
    else:
        raise ValueError("Incomplete release listing")
    if len(matches) > 1:
        raise ValueError("Multiple releases for this tag")
    return matches[0] if matches else None


def missing_assets(rel, tag, expected):
    if rel["tag_name"] != tag or rel["prerelease"]:
        raise ValueError("Unexpected release tag or prerelease")
    missing = dict(expected)
    for a in rel["assets"]:
        if (
            a["state"] != "uploaded"
            or a["name"] not in missing
            or a.get("digest") != missing.pop(a["name"])
        ):
            raise ValueError("Unexpected or mismatched release asset: " + a["name"])
    if missing and not rel["draft"]:
        raise ValueError("Published release is incomplete")
    return missing


def download(repo, asset, root, version):
    with tempfile.TemporaryFile() as archive:
        proc = subprocess.run(
            ["gh", "api", f"repos/{OWNER}/{repo}/actions/artifacts/{asset['id']}/zip"],
            stdout=archive,
            stderr=subprocess.PIPE,
            timeout=600,
        )
        if proc.returncode:
            raise RuntimeError(proc.stderr.decode(errors="replace"))
        archive.seek(0)
        return unpack(archive, root, asset["digest"], version, repo)


def publish(engine, r, s):
    repo, sha, version = r["repo"], r["sha"], r["version"]
    tag = "v" + version

    def guard():
        if (
            r["dry"]
            or not r.get("approved")
            or r["state"] != "running"
            or r.get("branch") != "main"
            or s.get("intent") != tag
            or r["steps"]["build"]["state"] != "success"
        ):
            raise ValueError("Release no longer authorized")
        if api(repo, "commits/main")["sha"] != sha:
            raise ValueError("Main SHA changed")
        ref = api(repo, "git/ref/tags/" + tag)["object"]
        if ref["type"] != "commit" or ref["sha"] != sha:
            raise ValueError("Release tag does not point to the approved commit")

    def record(**fields):
        with engine.lock:
            s.update(fields)
            engine.save()

    guard()
    asset = validate_source(engine, r, s)
    if s.get("archive", asset) != asset:
        raise ValueError("Signing archive identity changed")
    rel = find_release(repo, tag)
    if s.get("release_id") and (not rel or rel["id"] != s["release_id"]):
        raise ValueError("Release ID changed or disappeared")
    if (
        rel
        and s.get("uploading")
        and not s.get("release_id")
        and rel["draft"]
        and rel.get("target_commitish") not in (sha, "main")
    ):
        raise ValueError("Draft targets a different commit")
    if not rel and (s.get("uploading") or s.get("patching") or s.get("signed")):
        raise ValueError(
            "Previous draft creation uncertain; refusing duplicate creation"
        )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        expected = download(repo, asset, root, version)
        if s.get("signed", expected) != expected:
            raise ValueError("Signed package digests changed")
        if not rel:
            notes = (
                ""
                if repo == "perecix-app"
                else base64.b64decode(
                    api(repo, "contents/.github/release-notes.md?ref=" + sha)["content"]
                ).decode()
            )
            guard()
            title = "Perecix" + (
                "" if repo == "perecix-app" else " " + repo.split("-")[1].title()
            )
            record(uploading=True, archive=asset, signed=expected)
            rel = json.loads(
                run(
                    "gh",
                    "api",
                    "--method",
                    "POST",
                    f"repos/{OWNER}/{repo}/releases",
                    "-f",
                    "tag_name=" + tag,
                    "-f",
                    "target_commitish=" + sha,
                    "-F",
                    "draft=true",
                    "-f",
                    "name=" + title + " " + version,
                    "-f",
                    "body=" + notes,
                )
            )
        missing = missing_assets(rel, tag, expected)
        if rel["draft"] and not s.get("uploading") and not s.get("signed"):
            raise ValueError("Unrecognized draft for this tag")
        if missing and (s.get("patching") or not s.get("uploading")):
            raise ValueError("Incomplete draft without a matching upload record")
        record(release_id=rel["id"], archive=asset, signed=expected)
        path = f"releases/{rel['id']}"
        if missing:
            guard()
            run(
                "gh",
                "release",
                "upload",
                tag,
                "--repo",
                OWNER + "/" + repo,
                *("./" + name for name in missing),
                cwd=root,
                timeout=900,
            )
        rel = api(repo, path)
        if rel["id"] != s["release_id"] or missing_assets(rel, tag, expected):
            raise ValueError("Incomplete or replaced release draft")
        if rel["draft"]:
            guard()
            record(patching=True)
            rel = json.loads(
                run(
                    "gh",
                    "api",
                    "--method",
                    "PATCH",
                    f"repos/{OWNER}/{repo}/{path}",
                    "-F",
                    "draft=false",
                    "-f",
                    "make_latest=true",
                )
            )
        if (
            rel["draft"]
            or rel["id"] != s["release_id"]
            or missing_assets(rel, tag, expected)
        ):
            raise ValueError("Public release could not be verified")
        return rel["html_url"]
