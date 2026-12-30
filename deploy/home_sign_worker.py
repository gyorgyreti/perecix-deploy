"""Fixed Mac-only verification job. Never starts an owner signer."""

import json
import re
import subprocess
import sys
from pathlib import Path

from . import home_evidence as ev
from . import home_signing
from .engine import Engine, plan_specs


def validate(task, host):
    ev.require(
        host == "mac"
        and set(task) == {"repo", "sha", "version", "id", "step", "snapshot"}
    )
    ev.require(re.fullmatch("[a-f0-9]{32}", task["id"]))
    run = task["snapshot"]
    ev.require(home_signing.authorized(run))
    ev.require(all(task[k] == run[k] for k in ("repo", "sha", "version")))
    steps = run["steps"]
    specs = plan_specs(run["repo"], False)
    ev.require(steps.keys() == specs.keys())
    for name, stage in steps.items():
        ev.require(stage["step"] == name)
        ev.require(re.fullmatch("[a-f0-9]{32}", stage["id"]))
        if name in ("sign", "publish"):
            ev.require(
                stage["state"] == "waiting" and stage["where"] == specs[name]["where"]
            )
        else:
            ev.require(stage["state"] == "success")
            ev.require(
                stage["where"] in specs[name]["hosts"]
                or (name in ev.SOURCE_CHECKS and stage["where"] == "github")
            )
    ev.require("request" in steps["sign"])
    home_signing.reconcile(run)
    for pin in steps["sign"]["request"]["proofs"].values():
        ev.require(re.fullmatch("[a-f0-9]{64}", pin))
    for name in ("mac", "build"):
        ev.validate(Engine.task(run, steps[name]), steps[name]["evidence"])


def waiting(home, task):
    """An existing public inbox can only defer work, never establish success."""
    from .home_handoff import present

    sign = task["snapshot"]["steps"]["sign"]
    if "binding" not in sign:
        return False
    output = sign["binding"]["output_id"]
    store = ev.directory(home, ("home-signing",))
    folder = ev.directory(store, ("outputs",), True) / output
    if present(folder) or present(store / (output + ".json")):
        return False
    inbox = ev.directory(store, ("inputs",), True) / (output + ".json")
    if not present(inbox):
        return False
    from .home_owner import read_input

    body = read_input(store, output)
    run = task["snapshot"]
    ev.require(
        home_signing.digest(body["request"])
        == home_signing.digest(home_signing.request(run))
    )
    ev.require(
        body["request"] == sign["request"] and body["binding"] == sign["binding"]
    )
    ev.require(
        home_signing.digest(body["manifest"])
        == home_signing.digest(run["steps"]["build"]["evidence"])
    )
    return True


def check(home, root, task, env):
    run = task["snapshot"]
    web = run["steps"]["mac"]
    ev.restore(home, Engine.task(run, web), web["evidence"], root)
    bootstrap = (
        "import sys; sys.path.insert(0,sys.argv[1]); "
        "from deploy.home_handoff import child; child()"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            bootstrap,
            str(Path(__file__).resolve().parents[1]),
            str(home.resolve()),
            str(root.resolve()),
        ],
        cwd=root,
        env=env,
        input=json.dumps(run).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=1800,
        check=False,
    )
    ev.require(proc.returncode == 0 and len(proc.stdout) <= 4096)
    data = json.loads(proc.stdout)
    ev.require(set(data) in ({"binding"}, {"binding", "evidence"}))
    result = dict(state="success", code=0, **data)
    home_signing.accept(run, result)
    return result
