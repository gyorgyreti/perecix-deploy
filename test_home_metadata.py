"""Exercise the metadata contract with real staged fixture bytes."""

import base64
from unittest.mock import patch

from deploy import home_metadata as git


def check_metadata(case, run, stage, data):
    source = run["sha"]
    commit, old, new, version, release, drift = (c * 40 for c in "abcdef")
    head = source
    writes = []
    uncertain = False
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
        nonlocal head
        case.assertEqual(repo, "perecix-home")
        if method == "GET":
            if path == "git/ref/heads/main":
                return {
                    "ref": "refs/heads/main",
                    "object": {"type": "commit", "sha": head},
                }
            return objects[path.removeprefix("git/")]
        if method == "PATCH":
            case.assertEqual(path, "git/refs/heads/main")
            case.assertEqual(body["sha"], commit)
            case.assertIs(body["force"], False)
            writes.append(body)
            head = commit
            if uncertain:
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
    head = drift
    with case.assertRaises(ValueError):
        git.advance(*args, pin)
    case.assertFalse(writes)
    head = source
    uncertain = True
    with case.assertRaises(TimeoutError):
        git.advance(*args, pin)
    case.assertEqual(git.observe(*args, pin), commit)
    case.assertEqual(git.advance(*args, pin), commit)
    case.assertEqual(len(writes), 1)
    head = source
    uncertain = False
    case.assertEqual(git.advance(*args, pin), commit)
    return request, pin
