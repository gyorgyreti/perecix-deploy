"""Read-only publication inputs for an already validated Home release run."""

from copy import deepcopy

from . import home_evidence as ev
from . import home_signing
from .home import IMAGE
from .home_handoff import _verify


def asset_size(size):
    ev.require(type(size) is int and 0 < size < 2**31)


def publication_inputs(home, root, run, host, trusted_keys):
    """Return seven verified originals and a pending image, never upload authority."""
    steps = run["steps"]
    ev.require(len(f"perecix-home-{run['version']}-linux-arm64.update") <= 255)
    sign = steps["sign"]
    ev.require(steps["publish"]["state"] == "waiting")
    ev.require(all(s["state"] == "success" for k, s in steps.items() if k != "publish"))
    ev.require(
        "request" in sign and home_signing.reconcile(run) == "awaiting_publication"
    )
    downloads = _verify(home, root, run, host, trusted_keys, publication=True)
    originals = sign["evidence"]["files"]
    home_signing.companion(
        run, {"RELEASE.json": originals["RELEASE.json"], **downloads}
    )
    assets = {**originals, **downloads}
    ev.require(len(downloads) == 4 and len(assets) == 7)
    for receipt in assets.values():
        asset_size(receipt["size"])
    build = steps["build"]["evidence"]
    return ev.seal(
        deepcopy(
            {
                "schema": 1,
                "source": home_signing.request(run),
                "output_id": sign["binding"]["output_id"],
                "signed_manifest_sha256": sign["evidence"]["manifest_sha256"],
                "assets": assets,
                "pending_image": {
                    "name": f"perecix-home-{run['version']}-linux-arm64.img.gz",
                    "raw": build["files"][IMAGE],
                },
            }
        )
    )
