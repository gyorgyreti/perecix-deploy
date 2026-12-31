"""Count finished sub-steps. Only numbers and short part names leave a worker log."""

import re

# Printed by the test runners: PROGRESS <part> <done> [<total>]
MARK = re.compile(r"^PROGRESS ([a-z0-9-]{1,32}) ([0-9]{1,6})(?: ([0-9]{1,6}))?$")
PARTS = 32
KEYS = ("progress", "progress_parts", "progress_base")


def known(runs, repo, name):
    """The part counts of the newest success, for runners that cannot tell a total."""
    done = [
        (s["end"], s["progress_parts"])
        for r in runs
        if r["repo"] == repo
        and (s := r["steps"].get(name))
        and s["state"] == "success"
        and s.get("progress_parts")
        and s.get("end")
    ]
    if not done:
        return {}
    return {k: max(v) for k, v in max(done, key=lambda item: item[0])[1].items()}


def figure(done, total, estimated=False):
    # A running step never claims to be complete.
    shown = {"done": done, "total": total, "percent": min(99, 100 * done // total)}
    # The total is that of the last success, not told by this run.
    return {**shown, "estimated": True} if estimated else shown


def view(parts, base):
    names = {**base, **parts}
    # A part the last success did not have, with no total of its own, could be any size.
    if base and all(k in base or v[1] for k, v in parts.items()):
        done = sum(parts.get(k, (0, 0))[0] for k in names)
        total = sum(max(base.get(k, 0), *parts.get(k, (0, 0))) for k in names)
        guess = any(not parts.get(k, (0, 0))[1] for k in names)
        return figure(done, total, guess) if total else None
    # Not known yet what is still to come, as in a first run: no percentage.
    done = sum(v[0] for v in parts.values())
    return {"done": done} if done else None


def read(step, log, runs, repo):
    """Take the marks of one log tail. Tails overlap, so counts only grow."""
    found = [m for line in log.splitlines() if (m := MARK.match(line.strip()))]
    if not found:
        return
    if "progress_parts" not in step:
        step["progress_parts"] = {}
        step["progress_base"] = known(runs, repo, step["step"])
    parts = step["progress_parts"]
    for m in found:
        name, done, total = m[1], int(m[2]), int(m[3] or 0)
        if name not in parts and len(parts) >= PARTS:
            continue
        old = parts.get(name, (0, 0))
        parts[name] = [max(old[0], done), max(old[1], total)]
    if shown := view(parts, step["progress_base"]):
        step["progress"] = shown


def from_jobs(jobs):
    """GitHub names every step of a started job. Skipped jobs and steps do not count."""
    checks = [
        c["status"]
        for j in jobs
        if j["status"] != "skipped"
        for c in j.get("checks", [])
        if c["status"] != "skipped"
    ]
    if not checks:
        return None
    waiting = ("queued", "in_progress", "pending", "waiting", None)
    return figure(sum(c not in waiting for c in checks), len(checks))


def clear(step):
    for key in KEYS:
        step.pop(key, None)
