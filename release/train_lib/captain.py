"""Captain events: `train propose`, `seen` and `deploy-time`."""

import json
import sys

from .common import SERVICE_REPOS, moved, now_utc, UsageError
from .ledger import append_event, append_events, train_event_problem, waves_problem
from .waves import wave_summary


# ---------------------------------------------------------------------------
# Captain events


def build_train_event(name, by="captain", **fields):
    """A kind:train event. Never fills a worktree: no git runs for captain writes."""
    event = {"ts": now_utc(), "kind": "train", "event": name}
    event.update({key: value for key, value in fields.items() if value is not None})
    event["by"] = by
    problem = train_event_problem(event)
    if problem:
        raise UsageError(problem)
    return event


def cmd_propose(args):
    try:
        if args.file is None and args.note is None:
            raise UsageError("give --file PROPOSAL.json, --note TEXT, or both")
        note = args.note
        if args.file is not None:
            try:
                with open(args.file, encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError) as error:
                raise UsageError(f"cannot read {args.file}: {error}")
            if not isinstance(data, dict) or "waves" not in data:
                raise UsageError(f"{args.file} must be a JSON object with a waves list")
            problem = waves_problem(data["waves"])
            if problem:
                raise UsageError(f"{args.file}: {problem}")
            waves = wave_summary(data["waves"])
            if note is None and isinstance(data.get("note"), str):
                note = data["note"]
        else:
            # Without GitHub facts nothing is verified, so there is no plan.
            waves = []
        proposed = [item for wave in waves for item in wave["items"]]
        event = build_train_event("propose", items=proposed, waves=waves, note=note)
    except UsageError as error:
        print(f"train propose: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(append_event(event))
    return 0


def load_facts_file(path, command):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise UsageError(f"cannot read {path}: {error}")
    if not isinstance(data, dict):
        raise UsageError(f"{path} is not a facts object")
    return data


def record_bodies(bodies, command, messages=None):
    """Build and validate every captain event first; write all or nothing. messages go with
    them (ledger.append_events): into the outbox in the same transaction under the controller,
    dropped otherwise."""
    events = []
    for body in bodies:
        if not isinstance(body, dict) or not isinstance(body.get("event"), str):
            raise UsageError("each entry to record must be an object with an event name")
        fields = {key: value for key, value in body.items() if key not in ("event", "ts", "kind", "by")}
        events.append(build_train_event(body["event"], **fields))
    return append_events(events, messages=messages) if events else ""


def cmd_seen(args):
    """Record the seen-run and cursor events a facts file lists in failures.to_record."""
    try:
        facts = load_facts_file(args.file, "seen")
        failures = facts.get("failures") if isinstance(facts.get("failures"), dict) else {}
        bodies = failures.get("to_record") or []
        if not isinstance(bodies, list) or any(
                not isinstance(b, dict) or b.get("event") not in ("seen-run", "cursor") for b in bodies):
            raise UsageError("failures.to_record must list seen-run and cursor events")
        sys.stdout.write(record_bodies(bodies, "seen"))
    except UsageError as error:
        print(f"train seen: {error}", file=sys.stderr)
        return 2
    return 0


def cmd_deploy_time(args):
    """Record the deploy-time events a facts file lists under deploy_time.<repo>.to_record."""
    try:
        facts = load_facts_file(args.file, "deploy-time")
        section = facts.get("deploy_time") if isinstance(facts.get("deploy_time"), dict) else {}
        bodies = []
        for repo in SERVICE_REPOS:
            entry = section.get(repo)
            body = entry.get("to_record") if isinstance(entry, dict) else None
            if body is None or moved(repo):
                continue
            if not isinstance(body, dict) or body.get("event") != "deploy-time" or body.get("repo") != repo:
                raise UsageError(f"deploy_time.{repo}.to_record must be a deploy-time event for {repo}")
            bodies.append(body)
        sys.stdout.write(record_bodies(bodies, "deploy-time"))
    except UsageError as error:
        print(f"train deploy-time: {error}", file=sys.stderr)
        return 2
    return 0
