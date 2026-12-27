"""What each long-lived process runs, against what the last deploy put live (#109).

A deploy restarts every process that keeps code loaded: the project's page servers, its forwarders and its release
controllers (a controller restarts itself once its train is quiet). Each records, when it starts, the git commit its
checkout was at (head_commit), in a state file of its own; the controller's is health.json. The project's hook
(`running-code`, when its config says `running_code`) reads those files and reports, per process, whether it runs,
the commit it started on, and whether that commit is ahead of the deployed SHA (`live --ff` moved the checkout on).

judge() compares: a process is current when it runs the deployed SHA exactly, or a commit ahead of it. Anything else
is behind, or down, and a problem for the owner, except while it's still allowed time:

- a page server or a forwarder, for RESTART_GRACE after the deploy (a forwarder's kickstart returns before the new one
  writes its file);
- a release controller told to update and busy (its train, a deploy run, a pin or a send in hand), for BUSY_CAP after
  it was told; told and quiet, for QUIET_GRACE after it went quiet (a quiet one restarts on its next pass); a down one,
  for DOWN_GRACE after the deploy (launchd starts it again).

A controller with no update asked of it, and behind, is a problem at once: nothing will move it. A halted controller
is reported as halted and raises nothing here: its halt has its own notice.

Stdlib only.
"""

import os
import re
from datetime import datetime, timedelta, timezone

# A page server or forwarder not yet on the deployed SHA this long after the deploy is a problem.
RESTART_GRACE = timedelta(minutes=2)
# A release controller told to update, and quiet, restarts on its next pass: quiet this long and still behind, it's stuck.
QUIET_GRACE = timedelta(minutes=15)
# A release controller told to update, and busy, waits for its train: this long after it was told, it's a problem anyway.
BUSY_CAP = timedelta(hours=12)
# A release controller that isn't running this long after the deploy is down (launchd restarts one that exited).
DOWN_GRACE = timedelta(minutes=15)
# While a process waits, or a problem is open, the check runs again at least this often.
RECHECK = timedelta(minutes=10)
# ...and never sooner than this.
RECHECK_FLOOR = timedelta(seconds=30)

FULL_SHA = re.compile(r"[0-9a-f]{40}")


def head_commit(start):
    """{"sha", "checkout"}: the commit the git checkout holding start (a file or a folder; symlinks are resolved) has
    checked out, read from its .git without running git, or None when it can't be read. A worktree's .git file and
    packed refs are followed. Never raises: a process records None and starts anyway."""
    try:
        path = os.path.realpath(start)
        top = path if os.path.isdir(path) else os.path.dirname(path)
        while not os.path.exists(os.path.join(top, ".git")):
            parent = os.path.dirname(top)
            if parent == top:
                return None
            top = parent
        gitdir = os.path.join(top, ".git")
        if os.path.isfile(gitdir):
            with open(gitdir, encoding="utf-8") as handle:
                text = handle.read().strip()
            if not text.startswith("gitdir:"):
                return None
            gitdir = os.path.join(top, text[len("gitdir:"):].strip())
        common = gitdir
        if os.path.isfile(os.path.join(gitdir, "commondir")):
            with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as handle:
                common = os.path.join(gitdir, handle.read().strip())
        with open(os.path.join(gitdir, "HEAD"), encoding="utf-8") as handle:
            head = handle.read().strip()
        sha = head
        if head.startswith("ref:"):
            ref = head[len("ref:"):].strip()
            sha = None
            for folder in (gitdir, common):
                if os.path.isfile(os.path.join(folder, ref)):
                    with open(os.path.join(folder, ref), encoding="utf-8") as handle:
                        sha = handle.read().strip()
                    break
            if sha is None and os.path.isfile(os.path.join(common, "packed-refs")):
                with open(os.path.join(common, "packed-refs"), encoding="utf-8") as handle:
                    for line in handle:
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref:
                            sha = parts[0]
                            break
        if not sha or not FULL_SHA.fullmatch(sha):
            return None
        return {"sha": sha, "checkout": top}
    except (OSError, ValueError):
        return None


def short(sha):
    return sha[:7] if isinstance(sha, str) else "?"


def judge(process, sha, deployed_at, now):
    """{"state", "until", "why"} for one process the hook reported, against the deployed sha. state is current, waiting
    (until when, a datetime), behind, down or halted. deployed_at is when that deploy finished (a datetime)."""
    running = process.get("running")
    if process.get("halted"):
        return {"state": "halted", "until": None, "why": process.get("why") or "it is halted"}
    if process.get("alive") and running and (running == sha or process.get("ahead")):
        return {"state": "current", "until": None, "why": None}
    if process.get("alive") is None:
        # Its service manager couldn't be asked, which isn't the process gone (#1055 review): after its grace it reads
        # as can't be told, never down, whether the deploy restarts it or it restarts itself.
        until = deployed_at + (DOWN_GRACE if process.get("updates_itself") else RESTART_GRACE)
        return {"state": "waiting" if now < until else "behind", "until": until if now < until else None,
                "why": process.get("why")}
    if not process.get("updates_itself"):
        until = deployed_at + RESTART_GRACE
        state = "behind" if process.get("alive") else "down"
        return {"state": "waiting" if now < until else state, "until": until if now < until else None,
                "why": process.get("why")}
    if not process.get("alive"):
        until = deployed_at + DOWN_GRACE
        return {"state": "waiting" if now < until else "down", "until": until if now < until else None,
                "why": process.get("why")}
    update = process.get("update") or {}
    asked, since = parse(update.get("asked")), parse(update.get("since"))
    if asked is None:
        return {"state": "behind", "until": None,
                "why": process.get("why") or "it wasn't told to update, so nothing will move it"}
    if update.get("busy"):
        until = asked + BUSY_CAP
        if now < until:
            return {"state": "waiting", "until": until, "why": f"it updates once quiet; now {update['busy']}"}
        return {"state": "behind", "until": None,
                "why": f"it was told to update at {update['asked']} and is still busy: {update['busy']}"}
    until = (since or asked) + QUIET_GRACE
    if now < until:
        return {"state": "waiting", "until": until, "why": "it is quiet, so it restarts on its next pass"}
    return {"state": "behind", "until": None,
            "why": f"it was told to update at {update['asked']}, has been quiet since "
                   f"{update.get('since') or update['asked']}, and hasn't restarted"}


def parse(text):
    """A health file's time (the Z form), as a datetime, or None."""
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def judge_all(processes, sha, deployed_at, now):
    """[(process, verdict)], in the hook's order."""
    return [(process, judge(process, sha, deployed_at, now)) for process in processes]


def next_check(judged, now):
    """When to check again (a datetime), or None when every process is current or halted. A process waiting is checked
    when its time runs out (at most RECHECK away); a problem still open, every RECHECK, so its row resolves once it's
    put right."""
    states = [verdict["state"] for _, verdict in judged]
    if all(state in ("current", "halted") for state in states):
        return None
    moments = [verdict["until"] for _, verdict in judged if verdict["state"] == "waiting" and verdict["until"]]
    due = min([now + RECHECK, *moments])
    return max(due, now + RECHECK_FLOOR)


def problem_text(process, verdict, repo, sha):
    """The owner's urgent line for a process behind or down. Only a down one isn't running, and it cites no pid: the
    pid of a process that's gone is no one's (#1055)."""
    why = f" ({verdict['why']})" if verdict.get("why") else ""
    deploy = f"{repo} at {short(sha)}, the last deploy"
    if verdict["state"] == "down":
        return f"{process['name']} isn't running, so it isn't on {deploy}{why}. Start it by hand: {process['by_hand']}"
    pid = f"pid {process['pid']}" if isinstance(process.get("pid"), int) else None
    running = process.get("running")
    if process.get("alive") is None:
        head = f"whether {process['name']} runs, and on which code, can't be told{why}"
    elif running:
        head = f"{process['name']} is running the previous code ({', '.join(filter(None, (short(running), pid)))}){why}"
    else:
        head = f"{process['name']} is running{f' ({pid})' if pid else ''}, but which code it runs can't be told{why}"
    return f"{head}; restart it to pick up {deploy}: {process['by_hand']}"


def summary(judged, sha):
    """One clause for the deployed notice: which processes run the deployed sha, and which don't yet."""
    groups = {}
    for process, verdict in judged:
        state = verdict["state"]
        if state == "waiting" and process.get("updates_itself") and process.get("alive"):
            state = "updating"
        if state == "behind" and not process.get("running"):
            state = "unknown"
        groups.setdefault(state, []).append(process["name"])
    words = (("current", f"running {short(sha)}"), ("updating", "updating once quiet"),
             ("waiting", "not on it yet, checked again shortly"), ("behind", "on the previous code (raised to you)"),
             ("unknown", "its code can't be told (raised to you)"), ("down", "not running (raised to you)"), ("halted", "halted"))
    parts = [f"{label}: {', '.join(groups[state])}" for state, label in words if groups.get(state)]
    return "; ".join(parts) if parts else "no process to restart was found"
