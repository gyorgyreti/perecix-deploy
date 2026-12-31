"""Synthetic Tart rehearsal only. No subprocess, guest payload or Worker entry."""

import json
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass

TEMPLATE = "perecix-arm64-clean"
TARGETS = ("ipv4", "ipv6", "link-local", "gateway", "host", "dns", "lan", "internet")


class Blocked(RuntimeError):
    pass


@dataclass(frozen=True)
class Intent:
    run: str
    task: str
    nonce: str

    @property
    def name(self):
        return "probe-" + self.nonce


@dataclass(frozen=True)
class Plan:
    source: str = TEMPLATE
    network: str = "unix-dgram-socketpair"
    inherited_endpoints: int = 1
    peer: str = "discard-only"
    control: str = "guest-agent-vsock-8080"
    targets: tuple = TARGETS


@dataclass(frozen=True)
class Observation:
    clone: str
    process: str
    boot: str
    guest_denied: tuple
    adapters: tuple
    forwarded_frames: int
    full_capture: bool


def record(stream, **event):
    stream.write(json.dumps(event) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def run_probe(journal, run, task, *, model, enabled=False, clock=time.monotonic):
    """Use one fixed private journal path per host. Never replay an uncertain action.

    The injected simulator must implement atomic create-if-absent and compare-and-act
    operations. Process tokens identify a specific launch, never just a PID.
    """
    if enabled is not True or not all(
        re.fullmatch("[0-9a-f]{32}", value) for value in (run, task)
    ):
        raise Blocked("disabled-or-invalid")
    plan = Plan()
    intent = Intent(run, task, secrets.token_hex(16))
    with journal.open("x", encoding="ascii") as stream:
        record(stream, intent=asdict(intent), name=intent.name)
        source = model.stopped_source(plan.source)
        if (
            type(source) is not str
            or not source
            or model.absent(intent.name) is not True
        ):
            raise Blocked("source-or-collision")
        if model.supports(plan) is not True:
            raise Blocked("unsupported")
        clone = model.clone_exclusive(intent, source)
        if (
            type(clone) is not str
            or not clone
            or clone in (source, TEMPLATE, intent.name)
        ):
            raise Blocked("unknown-clone")
        record(stream, clone=clone)
        deadline = clock() + 120
        # A lost launch reply leaves ownership of the process unresolved.
        process = model.start_owned(intent, clone, plan, deadline)
        if type(process) is not str or not process:
            raise Blocked("unknown-process")
        try:
            record(stream, process=process)
            if clock() >= deadline:
                raise Blocked("timeout")
            boot = model.agent_boot(intent, clone, process, deadline)
            if type(boot) is not str or not boot or clock() >= deadline:
                raise Blocked("timeout")
            record(stream, boot=boot)
            model.synthetic_checks(intent, clone, process, boot, plan.targets)
        finally:
            if model.running_identity(intent) != (clone, process):
                raise Blocked("unknown-owner")
            if model.stop_owned(intent, clone, process) is not True:
                raise Blocked("unknown-stop")
            if model.stopped_identity(intent) != clone:
                raise Blocked("unknown-clone")
            if model.delete_stopped_owned(intent, clone) is not True:
                raise Blocked("unknown-delete")
            record(stream, removed=clone)
            stream.close()
            journal.unlink()
    # Only a complete simulated trace can match. Never issue a Home capability.
    observed = model.trace(intent)
    expected = Observation(clone, process, boot, TARGETS, (plan.network,), 0, True)
    if (
        type(observed) is not Observation
        or observed.full_capture is not True
        or type(observed.forwarded_frames) is not int
        or observed != expected
    ):
        raise Blocked("incomplete-trace")
