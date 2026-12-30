"""Exercise the metadata contract with real staged fixture bytes."""

import base64
from unittest.mock import patch

from deploy import home_metadata as git


def metadata_api(case, run, contract=False):
    source = run["sha"]
    commit, old, new, version, release, drift = (c * 40 for c in "abcdef")
    control = {"head": source, "uncertain": False}
    writes = []
    version_entry = {
        "path": "VERSION",
        "mode": "100644",
        "type": "blob",
        "sha": version,
    }
    entries = [
        version_entry,
        {"path": "app", "mode": "040000", "type": "tree", "sha": drift},
    ]
    objects = {
        "commits/" + source: {"sha": source, "tree": {"sha": old}},
        "trees/" + old: {"sha": old, "truncated": False, "tree": entries},
    }

    def blob(sha, content):
        return {
            "sha": sha,
            "size": len(content),
            "encoding": "base64",
            "content": base64.encodebytes(content).decode(),
        }

    objects["blobs/" + version] = blob(version, run["version"].encode() + b"\n")

    def request(repo, path, method="GET", **body):
        case.assertEqual(repo, "perecix-home")
        if method == "GET":
            if path == "git/ref/heads/main":
                return {
                    "ref": "refs/heads/main",
                    "object": {"type": "commit", "sha": control["head"]},
                }
            return objects[path.removeprefix("git/")]
        if method == "PATCH":
            case.assertEqual(path, "git/refs/heads/main")
            case.assertEqual(body["sha"], commit)
            case.assertIs(body["force"], False)
            writes.append(body)
            control["head"] = commit
            if control["uncertain"]:
                raise TimeoutError
            return {}
        case.assertEqual(method, "POST")
        if path == "git/blobs":
            objects["blobs/" + release] = blob(
                release, base64.b64decode(body["content"])
            )
            return {"sha": release}
        if path == "git/trees":
            case.assertEqual(body["base_tree"], old)
            objects["trees/" + new] = {
                "sha": new,
                "truncated": False,
                "tree": entries + body["tree"],
            }
            return {"sha": new}
        case.assertEqual(path, "git/commits")
        objects["commits/" + commit] = {
            "sha": commit,
            "tree": {"sha": body["tree"]},
            "parents": [{"sha": s} for s in body["parents"]],
        }
        return {"sha": commit}

    if not contract:
        return request
    return request, objects, writes, blob, entries, control


def check_metadata(case, run, stage, data):
    source = run["sha"]
    commit, old, new, version, release, drift = (c * 40 for c in "abcdef")
    request, objects, writes, blob, entries, control = metadata_api(case, run, True)
    version_entry = entries[0]

    args = request, run, stage, data
    with case.assertRaises(ValueError):
        git.prepare(request, run, stage, data + b"x")
    pin = git.prepare(*args)
    tree = objects["trees/" + new]
    items = tree["tree"]
    for target, change in (
        (objects["commits/" + commit], {"parents": [{"sha": drift}]}),
        (objects["commits/" + commit], {"parents": [{"sha": source}] * 2}),
        (tree, {"truncated": True}),
        (objects["trees/" + old], {"truncated": True}),
        (tree, {"tree": items + [dict(version_entry, path="extra")]}),
        (tree, {"tree": [dict(version_entry, sha=drift), *items[1:]]}),
        (items[-1], {"mode": "120000"}),
        (objects["blobs/" + release], blob(release, data[::-1])),
        (objects["blobs/" + version], blob(version, b"0.0.0-invalid")),
    ):
        with patch.dict(target, change), case.assertRaises(ValueError):
            git.advance(*args, pin)
    control["head"] = drift
    with case.assertRaises(ValueError):
        git.advance(*args, pin)
    case.assertFalse(writes)
    control["head"] = source
    control["uncertain"] = True
    with case.assertRaises(TimeoutError):
        git.advance(*args, pin)
    case.assertEqual(git.observe(*args, pin), commit)
    case.assertEqual(git.advance(*args, pin), commit)
    case.assertEqual(len(writes), 1)
    control["head"] = source
    control["uncertain"] = False
    case.assertEqual(git.advance(*args, pin), commit)
    return request, pin
