"""Single-use in-process adapter for the authenticated Worker. No file handoff."""

import json
import re
from copy import deepcopy
from pathlib import Path

from . import home_evidence as evidence
from . import home_trial_stage as stage
from . import home_vm, tart_mac
from .base import clean
from .home import IMAGE, PI_OUTPUTS


class Assignment:
    def __init__(self, home, task, path, env, stop, report=lambda text: None):
        self.home, self.path, self.env, self.stop = home, path, env, stop
        self.report = report
        fields = (
            "repo",
            "step",
            "version",
            "sha",
            "batch",
            "id",
            "run_id",
            "web_id",
            "payload_id",
            "build_id",
            "web",
            "payload",
            "build",
        )
        self.pending = [deepcopy({key: task[key] for key in fields})]

    def __call__(self, command, docker):
        evidence.require(bool(self.pending))
        task = self.pending.pop()
        if self.stop.is_set():
            return {"state": "cancelled"}
        evidence.require(tart_mac.installed())
        home_vm.validate_request(
            command,
            self.path,
            home=self.home,
            task=task,
            checkout_sha=stage.head(self.path),
        )

        def bind(receipt):
            # Only the fresh export record comes from the in-memory staging receipt.
            evidence.require(type(receipt) is bytes and len(receipt) <= 40000)
            archive = json.loads(receipt)["archive"]
            build = task["build"]
            files = {
                k: stage.metadata(v)
                for k, v in stage.sources(self.path, task["sha"]).items()
            }
            inputs = {}
            for name in (IMAGE, *PI_OUTPUTS):
                files[name] = inputs[Path(name).name] = build["files"][name]
            files["data/boot/trial.json"] = stage.metadata(
                json.dumps(inputs, sort_keys=True).encode()
            )
            files["workshop.tar"] = {k: archive[k] for k in ("size", "sha256")}
            sealed = evidence.seal(
                dict(
                    evidence.identity(task),
                    files=files,
                    build_id=task["build_id"],
                    build_manifest_sha256=build["manifest_sha256"],
                    workshop=build["workshop"],
                    archive=archive,
                )
            )
            # The agent contract checks the archive against the actual boot ID later.
            evidence.require(receipt == json.dumps(sealed, sort_keys=True).encode())
            return sealed["manifest_sha256"]

        result = tart_mac.run_update(
            parent=self.home,
            argv=command,
            cwd=self.path,
            home=self.home,
            task=task,
            run=task["run_id"],
            docker=[docker],
            env=self.env,
            expected_seal=bind,
            stop=self.stop,
            report=lambda text: self.report(clean(text)),
        )
        if self.stop.is_set():
            return {"state": "cancelled"}
        failed = {"state": "failed", "code": 1}
        reason = str(result.get("reason", "")) if type(result) is dict else "reply"
        if not reason:
            # The guest answered and its clone is confirmed gone, so the outcome is
            # certain: a manual retry takes a new task and a new clone.
            try:
                tart_mac.transfer.guest.result(result)
            except (KeyError, TypeError, ValueError):
                reason = "reply"
            else:
                if result["status"] == "passed":
                    return None
                detail = clean(result.get("detail", ""))
                log = f"{detail}\nHome update STOP: guest-{result['status']}"
                return dict(failed, log=log)
        if not re.fullmatch("[A-Za-z0-9=_.-]{1,120}", reason):
            reason = "unnamed"
        return dict(failed, log=f"Home update STOP: {reason}", uncertain=True)
