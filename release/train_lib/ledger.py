"""The ledger: building, appending, reading and validating events, and the item fold.

The record is the controller's SQLite store (store.py), each event kept as its ledger line (event_line). This module
reads and writes it through an event source and sink the process sets: the store itself in the controller, the
controller's socket in a client (cli.main). With neither, it refuses (NoRecord): nothing reads or writes a file.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime

from . import proc
from .fold_state import (
    ALIAS_FINISH_STATES as ALIAS_FINISH_STATES,
    EVENT_FIELDS as EVENT_FIELDS,
    FINISHED_STATES as FINISHED_STATES,
    FoldState as FoldState,
    PR_ITEM as PR_ITEM,
    find_absorbable as find_absorbable,
    is_pr_item as is_pr_item,
    is_pr_move as is_pr_move,
    merge_records as merge_records,
    normalize_path as normalize_path,
    state_since as state_since,
)
from .client import ControllerUnreachable
from .common import MERGE_ONLY_REPOS, PROJECT, REPOS, SERVICE_REPOS, now_utc, state_dir, MAESTRO_PAGE, UsageError
from .project import join_wait_problem


STATES = ("building", "pr-open", "ready", "blocked", "merged", "deployed", "dropped")
BOARD_ORDER = ("ready", "pr-open", "building", "blocked", "merged", "deployed", "dropped")
AUTHORS = ("worker", "captain", "owner")
# Captain bookkeeping. seen-run, cursor and deploy-time are written by
# `train seen` and `train deploy-time` from a facts file (see README). ask is no longer written (#1536): old ones still
# load, and mean nothing.
TRAIN_EVENTS = ("ask", "propose", "seen-run", "cursor", "deploy-time", "rerun", "merge", "pin", "go", "override",
                "deploy-now", "publish-consent", "deploy", "abandon", "ship_when_ready", "caution", "check",
                "merge-hold")
# Who sets or cancels ship when ready (#130): the owner, on his word, through Maestro (train ship-when-ready).
SHIP_WHEN_READY_BY = "owner-via-trakker"
# Who sets or clears a caution on a PR's merge (#258): Trakker, on its own judgment (train caution). Advice only.
CAUTION_BY = "maestro"
CAUTION_REASON_MAX = 200
# Who holds an approved PR's merge (#505): Trakker (train hold). The owner only lifts one, on the Maestro page.
HOLD_BY = "maestro"
MERGE_PHASES = ("started", "finished")
# A pre-merge check of one PR (#981): started, then passed or failed; skipped when it came to no verdict (a conflict,
# a moved head, a git error), or cut short by a restart.
CHECK_PHASES = ("started", "passed", "failed", "skipped", "cut-short")
# held is a deploy that waited, written for the record: nothing started, settled or failed.
TRAIN_DEPLOY_PHASES = ("started", "lost-run", "retry", "finished", "failed", "closed", "held")
CLASSIFICATIONS = ("flaky", "legit", "unclassified")
PIN_ID = re.compile(r"[0-9a-f]{8}")
OVERRIDE_REASON_MAX = 300

# Always used with fullmatch: "$" alone would accept a trailing newline.
FULL_SHA = re.compile(r"[0-9a-f]{40}")
PR_NUMBER = re.compile(r"[1-9][0-9]{0,8}")
BARE_ITEM = re.compile(r"[A-Za-z0-9._-]+")
APPROVAL_MARK = re.compile(r"[0-9a-f]{16}")
APPROVABLE_STATES = ("pr-open", "ready")
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")

BOARD_WIDTH = 140
MAX_COLUMN = {"ITEM": 28, "SESSION": 14, "WAITS ON": 24, "ETA": 16}
MIN_NOTE = 10


def is_finished(record, key):
    """Does this item's record owe nothing more? Deployed or dropped; or merged, for a PR in a
    repo that merges and never deploys, as nothing will ever write its deployed. Every reader
    that asks whether a PR is still in flight (facts, the board, pins, the train fold, the
    owner API) asks this, so they agree. A bare item has no repo, so merged isn't the end of it."""
    state = record.get("state")
    if state in FINISHED_STATES:
        return True
    match = PR_ITEM.fullmatch(key) if isinstance(key, str) else None
    return state == "merged" and match is not None and match.group(1) in MERGE_ONLY_REPOS


def validate_item(item):
    """Return the item unchanged, or raise UsageError naming what is wrong."""
    if "#" in item:
        match = PR_ITEM.fullmatch(item)
        if not match:
            raise UsageError(f"bad item {item!r}: expected <repo>#<number>")
        repo, number = match.group(1), match.group(2)
        if repo not in REPOS:
            raise UsageError(f"bad item {item!r}: unknown repo {repo!r} (known: {', '.join(REPOS)})")
        if not PR_NUMBER.fullmatch(number):
            raise UsageError(f"bad item {item!r}: PR number must be a positive integer of at most 9 digits")
        return item
    if not BARE_ITEM.fullmatch(item):
        raise UsageError(f"bad item {item!r}: a worktree name may use only letters, digits, '.', '_' and '-'")
    return item


def default_worktree():
    """The git toplevel of the cwd, or None outside a checkout."""
    try:
        result = proc.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    top = result.stdout.strip()
    if result.returncode != 0 or not top:
        return None
    return top


def worktree_head(worktree):
    """The worktree's HEAD SHA, or None when it can't be read."""
    if worktree is None:
        return None
    try:
        result = proc.run(["git", "-C", worktree, "rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    head = result.stdout.strip()
    return head if result.returncode == 0 and FULL_SHA.fullmatch(head) else None


def ready_refusal():
    """What a ready note that isn't the owner's approval is told."""
    return (f"--state ready is the owner's approval, and it comes from {MAESTRO_PAGE}. Nothing was "
            "recorded. Tell the user to approve the PR there.")


def build_event(args, resolve=True):
    """Validate the note arguments and return the event dict. Raises UsageError.

    resolve fills a missing worktree from the cwd's checkout and a ready's head from that
    worktree, with git. The controller builds a client's note with resolve off: the client
    resolved both in its own cwd, and the controller's cwd is nobody's checkout."""
    if args.state not in STATES:
        raise UsageError(f"bad state {args.state!r} (valid: {', '.join(STATES)})")
    if args.by not in AUTHORS:
        raise UsageError(f"bad --by {args.by!r} (valid: {', '.join(AUTHORS)})")
    event = {"ts": now_utc(), "kind": "item", "item": validate_item(args.item)}
    if args.state == "ready" and args.by != "owner":
        raise UsageError(ready_refusal())
    if args.if_record is not None:
        if args.state != "ready":
            raise UsageError("--if-record goes only with --state ready")
        if not APPROVAL_MARK.fullmatch(args.if_record):
            raise UsageError(f"bad --if-record {args.if_record!r}")
    if args.session is not None:
        if not args.session.strip():
            raise UsageError("--session must not be empty")
        event["session"] = args.session
    worktree = args.worktree if args.worktree is not None or not resolve else default_worktree()
    if worktree is not None:
        if not worktree.strip():
            raise UsageError("--worktree must not be empty")
        event["worktree"] = normalize_path(worktree)
    event["state"] = args.state
    if args.head is not None and args.state != "ready":
        raise UsageError("--head goes only with --state ready")
    if args.state == "ready":
        # What the user approved. A push after this note isn't approved.
        if args.head is not None and not FULL_SHA.fullmatch(args.head):
            raise UsageError(f"bad --head {args.head!r}: expected a full 40-hex SHA")
        head = args.head or (worktree_head(event.get("worktree")) if resolve else None)
        if head is None:
            raise UsageError("--state ready needs a head: pass --head SHA, or a --worktree in a git checkout")
        event["head"] = head
    if args.after is not None:
        if "none" in args.after:
            if len(args.after) > 1:
                raise UsageError("--after none clears the list and cannot be combined with other items")
            event["after"] = []
        else:
            event["after"] = [validate_item(dep) for dep in args.after]
    if args.eta is not None:
        event["eta"] = args.eta
    if args.note is not None:
        event["note"] = args.note
    event["by"] = args.by
    return event


class NoRecord(ControllerUnreachable):
    """Nothing in this process can read or write the record: no controller's store (the event source and sink a
    controller sets) and no controller's socket (the switch, which a command sets them from). The store is the train's
    only record, so a command refuses, exiting UNREACHABLE_EXIT, rather than read or write anything else."""


def no_record():
    return NoRecord(f"no release train controller answers for this project (its switch, "
                    f"{os.path.join(state_dir(), 'controller.json')}, is off), and its store is the train's only "
                    "record, so nothing was read or recorded. Start the controller, or ask the user.")


def append_event(event, messages=None):
    """Append one event to the record (append_events)."""
    return append_events([event], messages=messages)


def event_line(event):
    """One event as its ledger line, without the newline: the form the store keeps it in and `train events` prints."""
    return json.dumps(event, ensure_ascii=False)


def append_events(events, check=None, messages=None):
    """Append events to the record through the event sink: the controller's store, in the controller (or a refusing
    sink while it's halted). Returns their lines. check runs under the sink's lock, so no writer can land between it
    and the write; it refuses by raising.

    messages are what the events cause someone to be told: [{"session", "item", "text"}] for a worker, or session None
    for the owner. The sink writes the events and the messages in one transaction: a crash can't keep one and lose the
    other. With no sink set it refuses (NoRecord): a client writes through the controller's socket instead."""
    sink = EVENT_SINK
    if sink is None:
        raise no_record()
    return sink(list(events), check, list(messages or []))


WARNED = None  # train controller sets this: it reads the ledger on every poll, so each warning once


def warn(message):
    if WARNED is not None:
        if message in WARNED:
            return
        WARNED.add(message)
    print(f"train: warning: {message}", file=sys.stderr)


# A callable returning [(kind, event)], the record as this process reads it: the controller's store in the controller
# (or one that refuses with the halt while it's halted), or the controller's socket in a client whose switch is on
# (client.socket_events). With none, a read refuses (NoRecord).
EVENT_SOURCE = None


def set_event_source(source):
    """Read the record from source() from now on; None leaves nothing to read it from."""
    global EVENT_SOURCE
    EVENT_SOURCE = source


# A callable returning [(id, event)] for every event of the record, with the id the record gave it: the controller's
# store, in the controller (#817: a failed deploy is named by its event's id, event:N). None elsewhere: no ids to read.
EVENT_ID_SOURCE = None


def set_event_id_source(source):
    global EVENT_ID_SOURCE
    EVENT_ID_SOURCE = source


def read_ledger_ids():
    """[(id, event)] for the whole record in one read, where ids can be read (the controller), else None."""
    source = EVENT_ID_SOURCE
    return None if source is None else source()


def failed_deploy(wave, repo=None):
    """(id, event) of wave's last failed deploy event (in repo, when it's given), or None (no ids to read here, or none
    failed)."""
    source = EVENT_ID_SOURCE
    if source is None:
        return None
    found = [(event_id, event) for event_id, event in source() if event.get("event") == "deploy"
             and event.get("phase") == "failed" and event.get("wave") == wave and repo in (None, event.get("repo"))]
    return found[-1] if found else None


def failed_deploy_event(wave, repo):
    """event:N, the id of wave's last failed deploy event in repo, or None (no ids to read here, or none failed)."""
    found = failed_deploy(wave, repo)
    return f"event:{found[0]}" if found else None


# A callable sink(events, check, messages) returning the lines written, while the controller's store is the record in
# this process: the library commands (merge, pin, deploy) write what they write through it, into the store.
EVENT_SINK = None


def set_event_sink(sink):
    """Write appends through sink from now on; None leaves nothing to write them to."""
    global EVENT_SINK
    EVENT_SINK = sink


def read_ledger():
    """[(kind, event)] for every item and train event of the record, in order, from the event source. Its events were
    validated on the way into the store. With no source set it refuses (NoRecord)."""
    source = EVENT_SOURCE
    if source is None:
        raise no_record()
    yield from source()


def read_events():
    """Yield the record's item events in order.

    Lazy, so a caller can stop part way (the hook checks a deadline per event).
    """
    for kind, event in read_ledger():
        if kind == "item":
            yield event


def read_train_events():
    """Read the whole record once. Returns (item events, train events)."""
    items, trains = [], []
    for kind, event in read_ledger():
        (items if kind == "item" else trains).append(event)
    return items, trains


def ts_problem(ts):
    if not isinstance(ts, str) or not TIMESTAMP.fullmatch(ts):
        return "ts must be YYYY-MM-DDTHH:MM:SSZ"
    try:
        datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return f"ts {ts!r} is not a real UTC time"
    return None


def item_list_problem(value, name):
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        return f"{name} must be a list of item strings"
    for entry in value:
        try:
            validate_item(entry)
        except UsageError as error:
            return f"{name}: {error}"
    return None


def train_event_problem(event):
    """Why a captain (kind train) event is unusable, or None if it is fine."""
    problem = ts_problem(event.get("ts"))
    if problem:
        return problem
    if event.get("event") not in TRAIN_EVENTS:
        return f"event must be one of {', '.join(TRAIN_EVENTS)}"
    # The Maestro page writes an override and a deploy-now as the owner. Every other train
    # event is the captain's, and those two never are. A go is no longer written: approval
    # is the go. Old go lines, by captain or owner, still read as valid and mean nothing. Ship when
    # ready is the owner's word through Maestro, and only that. An abandon says who dropped the wave
    # (#213): the owner (his tap, or train abandon), maestro (Trakker's train abandon --by maestro), or
    # captain, the controller's own and every abandon written before it said.
    allowed = {"go": ("captain", "owner"), "override": ("owner",), "deploy-now": ("owner",),
               "publish-consent": ("owner",),
               "ship_when_ready": (SHIP_WHEN_READY_BY,), "abandon": ("captain",) + RERUN_BY,
               "caution": (CAUTION_BY,),
               "merge-hold": (HOLD_BY, "owner")}.get(event["event"], ("captain",))
    if event.get("by", "captain") not in allowed:
        return ("by must be captain, or owner on a go, owner on an override or a deploy-now, owner on a "
                f"publish-consent, owner or maestro on an abandon, {SHIP_WHEN_READY_BY} on a ship_when_ready, "
                f"{CAUTION_BY} on a caution, and {HOLD_BY} or owner on a merge-hold")
    for field in ("session", "note"):
        if field in event and not isinstance(event[field], str):
            return f"{field} must be a string"
    if event["event"] in ("seen-run", "cursor", "deploy-time", "rerun"):
        return bookkeeping_problem(event)
    if event["event"] == "merge":
        return merge_event_problem(event)
    if event["event"] == "check":
        return check_event_problem(event)
    if event["event"] in ("pin", "go", "override", "deploy-now", "publish-consent", "deploy", "abandon"):
        return go_event_problem(event)
    if event["event"] == "ship_when_ready" and not isinstance(event.get("set"), bool):
        return "ship_when_ready set must be true or false"
    if event["event"] == "caution" and event.get("reason") is not None:  # no reason: the caution is cleared
        problem = caution_reason_problem(event.get("reason"))
        if problem:
            return problem
    if event["event"] == "merge-hold":
        if not isinstance(event.get("hold"), bool):
            return "merge-hold hold must be true or false"
        problem = caution_reason_problem(event.get("reason"), "hold" if event["hold"] else "lift")
        if problem:
            return problem
    if event["event"] in ("ask", "ship_when_ready", "caution", "merge-hold"):
        item = event.get("item")
        if not isinstance(item, str):
            return f"{event['event']} needs an item string"
        try:
            validate_item(item)
        except UsageError as error:
            return str(error)
        return None
    if "items" in event:
        problem = item_list_problem(event["items"], "items")
        if problem:
            return problem
    if "waves" in event:
        return waves_problem(event["waves"])
    return None


def check_event_problem(event):
    if event.get("phase") not in CHECK_PHASES:
        return f"check phase must be one of {', '.join(CHECK_PHASES)}"
    if not is_count(event.get("wave"), 1):
        return "check wave must be a positive integer"
    if not isinstance(event.get("item"), str) or not is_pr_item(event["item"]):
        return "check needs a PR item"
    for field in ("head", "main", "tree"):
        if field in event and not (isinstance(event[field], str) and FULL_SHA.fullmatch(event[field])):
            return f"check {field} must be a full 40-hex SHA"
    if not isinstance(event.get("head"), str):
        return "check needs the head it checked"
    for field in ("log", "why"):
        if field in event and not isinstance(event[field], str):
            return f"check {field} must be a string"
    if "retry" in event and (event["retry"] is not True or event.get("phase") != "skipped"):
        return "check retry must be true, on a skipped check"
    if "retrying" in event and (event["retrying"] is not True or event.get("phase") != "failed"):
        return "check retrying must be true, on a failed check"
    if "batch" in event and (not isinstance(event["batch"], str) or not event["batch"]):
        return "check batch must be a non-empty string"
    if "run" in event and not is_count(event["run"], 1):
        return "check run must be a positive integer"
    for field in ("tests", "flaky_tests"):
        if field in event and (not isinstance(event[field], list)
                               or not all(isinstance(name, str) for name in event[field])):
            return f"check {field} must be a list of strings"
    return None


def is_holding_failure(event):
    """True when a failed check event blames this individual PR (not a combined batch or a retrying run 1)."""
    return event.get("phase") == "failed" and not event.get("batch") and not event.get("retrying")


def running_check(trains, aliases, wave):
    """{item, items, since} while a pre-merge check of wave runs (#981, #1040): every item whose latest check event is
    a start in wave, in start order."""
    latest = {}
    order = {}
    for index, event in enumerate(trains):
        if event.get("event") == "check":
            key = aliases.get(event["item"], event["item"])
            latest[key] = event
            if event.get("phase") == "started" and event.get("wave") == wave:
                order[key] = index
    started = [(key, event) for key, event in latest.items()
               if event.get("phase") == "started" and event.get("wave") == wave]
    if not started:
        return None
    started.sort(key=lambda pair: (pair[1].get("ts") or "", order.get(pair[0], 0)))
    items = [key for key, _ in started]
    since = started[0][1].get("ts")
    return {"item": items[0], "items": items, "since": since}


def failed_checks(trains, aliases=None):
    """{item: the head its latest finished pre-merge check failed at}, for items whose latest one failed (#981). A
    pass, or a check of another head since, clears it: only a new head is checked again. A retry (#988) counts as
    a check of its head here: one of a pushed head ends the old head's failure. Combined batch failures and run-1
    flaky retries (#1040) never hold individual PRs."""
    aliases = aliases or {}
    latest = {}
    for event in trains:
        if event.get("event") != "check":
            continue
        if (event.get("phase") == "passed" or is_holding_failure(event)
                or (event.get("phase") == "skipped" and event.get("retry") is True)):
            latest[aliases.get(event["item"], event["item"])] = event
    return {key: event["head"] for key, event in latest.items() if is_holding_failure(event)}


def retrying_checks(trains, aliases=None):
    """{item: the head its latest pre-merge check verdict was a retry at} (#988): the command couldn't check it."""
    aliases = aliases or {}
    latest = {}
    for event in trains:
        if event.get("event") == "check" and event.get("phase") in ("passed", "failed", "skipped"):
            latest[aliases.get(event["item"], event["item"])] = event
    return {key: event["head"] for key, event in latest.items() if event.get("retry") is True}


def run_start(trains, wave):
    """The index of the train event this wave's instance began at. A start that lists every item of one that hasn't
    finished carries that dead run on, so it begins nothing."""
    start_index, unfinished = 0, None
    for index, event in enumerate(trains):
        if event.get("wave") != wave:
            continue
        if event.get("event") == "merge" and event.get("phase") == "started":
            started = set(event.get("items") or ())
            resumes = unfinished is not None and unfinished <= started
            if not (resumes or event.get("join") or event.get("window_join")):
                start_index = index
            unfinished = started
        elif event.get("event") == "merge" and event.get("phase") == "finished":
            unfinished = None
        elif event.get("event") == "abandon":
            start_index, unfinished = index + 1, None
    return start_index


def failed_groups(trains, aliases, wave):
    """#1480: [{item: head}] for each combined check that failed in the current wave instance, oldest first. A group whose
    rerun passed, as an older controller ran, didn't fail."""
    groups = {}
    for event in trains[run_start(trains, wave):]:
        if event.get("event") != "check" or event.get("wave") != wave or not event.get("batch"):
            continue
        if event.get("phase") == "failed":
            groups.setdefault(event["batch"], {})[aliases.get(event["item"], event["item"])] = event["head"]
        elif event.get("phase") == "passed":
            groups.pop(event["batch"], None)
    return list(groups.values())


def retry_spent(trains, aliases, wave, key, head):
    """#1480: whether key's own check failed once at head in the current wave instance, with no verdict since: a controller
    that died before or during the retry leaves it so, and the next check is that retry."""
    spent = False
    for event in trains[run_start(trains, wave):]:
        if event.get("event") != "check" or aliases.get(event["item"], event["item"]) != aliases.get(key, key):
            continue
        if event.get("phase") == "passed" or (event.get("phase") in ("failed", "skipped") and not event.get("batch")):
            spent = event.get("retrying") is True and event["head"] == head
    return spent


def deferred_checks(items, aliases, trains, heads):
    """retrying_checks at the head each PR has now (heads, or else its record's): they join no wave that has merged, and a
    later one checks them again. A new head is checked as any other."""
    return {key: head for key, head in retrying_checks(trains, aliases).items()
            if head == (heads.get(key) or (items.get(key) or {}).get("head"))}


def batch_excluded_items(items, aliases, trains, wave):
    """#1040: {item: head} for ready PRs approved after a combined pre-merge check in the current wave instance began
    (so they wait for the next train rather than joining wave or holding wave's deploy batch wait)."""
    cutoff, enrolled = None, set()
    for event in trains[run_start(trains, wave):]:
        if event.get("wave") != wave:
            continue
        if event.get("event") == "merge" and event.get("phase") == "started":
            for item in event.get("items") or ():
                enrolled.add(aliases.get(item, item))
        elif event.get("event") == "check" and event.get("phase") == "started" and event.get("batch"):
            enrolled.add(aliases.get(event["item"], event["item"]))
            ev_ts = event.get("ts") or ""
            if ev_ts and (cutoff is None or ev_ts < cutoff):
                cutoff = ev_ts
    if not cutoff:
        return {}
    excluded = {}
    for key, record in items.items():
        if record.get("state") != "ready" or key in enrolled:
            continue
        ready_ts = record.get("state_since") or ""
        if not ready_ts or ready_ts >= cutoff:
            excluded[key] = record.get("head")
    return excluded


def held_checks(trains, aliases=None):
    """failed_checks for the repos with a pre_merge command now: a repo without one merges as before (#981)."""
    return {key: head for key, head in failed_checks(trains, aliases).items()
            if key.partition("#")[0] in PROJECT.pre_merge}


def merge_holds(trains, items, aliases):
    """{item: {"id", "reason", "at", "by"}} for each PR whose merge Trakker (maestro) or the owner holds now (#505, #1591): its newest merge-hold event, under its
    own name or a bare name it has absorbed, holds. It ends when that's lifted, or the item is merged, deployed or
    dropped, for good: reopening it brings no old hold back. A push or a new approval keeps it. It only ever stops a
    merge: the approval stands beside it. id is the event's in the store, where trains carry one (Controller.merge_holds)."""
    latest = {}
    for event in trains:
        if event["event"] == "merge-hold":
            latest[aliases.get(event["item"], event["item"])] = event
    return {key: {"id": event.get("id"), "reason": event["reason"], "at": event["ts"], "by": event.get("by")}
            for key, event in latest.items()
            if event["hold"] and (items.get(key) or {}).get("state") not in ALIAS_FINISH_STATES
            and event["ts"] > (items.get(key) or {}).get("finished_ts", "")}


def merge_event_problem(event):
    if event.get("phase") not in MERGE_PHASES:
        return f"merge phase must be one of {', '.join(MERGE_PHASES)}"
    if not is_count(event.get("wave"), 1):
        return "merge wave must be a positive integer"
    if "items" not in event:
        return "merge needs items"
    if "join" in event and not isinstance(event["join"], bool):
        return "merge join must be true or false"
    if "requested" in event:
        # The owner's requested deploy: a wave with no merge, of the repos they named.
        if event["requested"] is not True:
            return "merge requested must be true"
        repos = event.get("repos")
        if not isinstance(repos, list) or not repos or any(repo not in SERVICE_REPOS for repo in repos):
            return "a requested merge needs repos, a list of service repos"
        if not isinstance(event.get("reason"), str) or not event["reason"].strip():
            return "a requested merge needs a reason"
    if "shas" in event:
        # A rerun's requested wave (train rerun) carries the commit it redeploys: its pin refuses
        # any other.
        if event.get("requested") is not True or event.get("phase") != "started":
            return "only a requested merge started carries shas"
        shas = event["shas"]
        if not isinstance(shas, dict) or not shas or any(repo not in event["repos"] for repo in shas):
            return "a requested merge's shas must be an object of repos it requests to SHA"
        if not all(isinstance(sha, str) and FULL_SHA.fullmatch(sha) for sha in shas.values()):
            return "a requested merge's shas must be full 40-hex SHAs"
    if "live_update" in event:
        if event["live_update"] is not True or event.get("requested") is not True or event.get("phase") != "started":
            return "only a requested merge started carries live_update"
    if "join_wait_minutes" in event:
        # The join wait a new train stored on its first start (#1333): a join keeps it, so it carries none.
        if event.get("phase") != "started" or event.get("join") is True:
            return "only a train's first merge started carries join_wait_minutes"
        problem = join_wait_problem(event["join_wait_minutes"])
        if problem:
            return problem
    for field in ("items", "merged", "blocked", "skipped"):
        if field in event:
            problem = item_list_problem(event[field], field)
            if problem:
                return problem
    if "reasons" in event:
        # Why a finished merge left items out (#152): item -> a line of text.
        reasons = event["reasons"]
        if event.get("phase") != "finished" or not isinstance(reasons, dict):
            return "only a finished merge carries reasons, an object of item to text"
        for item, why in reasons.items():
            problem = item_list_problem([item], "reasons")
            if problem or not isinstance(why, str):
                return problem or "reasons must map each item to text"
    return None


def pins_problem(pins):
    if not isinstance(pins, dict):
        return "pins must be an object of repo to SHA"
    for repo, sha in pins.items():
        if repo not in SERVICE_REPOS:
            return f"pins names {repo!r}, which isn't a service repo"
        if not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
            return f"the pin for {repo} must be a full 40-hex SHA"
    return None


def override_reason_problem(reason):
    """Why an override's reason can't go to the hook's deploy as its override's value, or None:
    one line, not starting with a dash or a space, at most OVERRIDE_REASON_MAX characters."""
    if not isinstance(reason, str) or not reason.strip():
        return "an override needs a reason"
    if reason != reason.strip() or reason.startswith("-"):
        return "an override's reason must not start with a dash or a space"
    if any(ord(char) < 32 or ord(char) == 127 for char in reason):
        return "an override's reason must be one line"
    if len(reason) > OVERRIDE_REASON_MAX:
        return f"an override's reason must be at most {OVERRIDE_REASON_MAX} characters"
    return None


def caution_reason_problem(reason, what="caution"):
    """Why a caution's reason (#258), or a merge hold's or lift's (#505), can't show beside the PR, or None: one line of
    text, at most CAUTION_REASON_MAX characters."""
    if not isinstance(reason, str) or not reason.strip():
        return f"a {what} needs a reason"
    if any(ord(char) < 32 or ord(char) == 127 for char in reason):
        return f"a {what}'s reason must be one line"
    if len(reason) > CAUTION_REASON_MAX:
        return f"a {what}'s reason must be at most {CAUTION_REASON_MAX} characters"
    return None


def caution_words(flag):
    """How an approval given over a caution records it (#258): its ready's note and its approved notice."""
    return f"over Trakker's caution: {flag['reason']}"


def go_event_problem(event):
    """Why a pin, go, override, deploy-now, deploy or abandon event is unusable, or None."""
    name = event["event"]
    if not is_count(event.get("wave"), 1):
        return f"{name} wave must be a positive integer"
    if name == "deploy-now":
        if not isinstance(event.get("pin_id"), str) or not PIN_ID.fullmatch(event["pin_id"]):
            return "a deploy-now needs the pin_id it answers"
        return None
    if name == "publish-consent":
        if event.get("repo") not in SERVICE_REPOS:
            return "publish-consent needs a service repo"
        if not isinstance(event.get("sha"), str) or not FULL_SHA.fullmatch(event["sha"]):
            return "publish-consent needs a full 40-hex sha"
        return None
    if name == "override":
        if not isinstance(event.get("pin_id"), str) or not PIN_ID.fullmatch(event["pin_id"]):
            return "an override needs the pin_id it answers"
        return override_reason_problem(event.get("reason"))
    if name == "abandon":
        if not isinstance(event.get("reason"), str) or not event["reason"].strip():
            return "abandon needs a reason"
        if "rerun" in event:
            return rerun_field_problem(event["rerun"])
        return None
    if name in ("pin", "go"):
        problem = pins_problem(event.get("pins"))
        if problem:
            return problem
        if "pin_id" in event and not isinstance(event["pin_id"], str):
            return "pin_id must be a string"
    if name == "pin":
        if not isinstance(event.get("clean"), bool):
            return "pin clean must be true or false"
        members = event.get("members")
        if not isinstance(members, dict) or any(repo not in SERVICE_REPOS for repo in members):
            return "pin members must be an object of service repo to items"
        for items in members.values():
            problem = item_list_problem(items, "members")
            if problem:
                return problem
        return string_list_problem(event, "problems")
    if name == "deploy":
        if event.get("phase") not in TRAIN_DEPLOY_PHASES:
            return f"deploy phase must be one of {', '.join(TRAIN_DEPLOY_PHASES)}"
        if event["phase"] != "closed":
            if event.get("repo") not in SERVICE_REPOS:
                return "deploy needs a service repo"
            if not isinstance(event.get("sha"), str) or not FULL_SHA.fullmatch(event["sha"]):
                return "deploy needs a full 40-hex sha"
        if event["phase"] == "lost-run" and not is_count(event.get("run_id"), 1):
            return "a lost-run needs a positive integer run_id"
        if "wait_until" in event and ts_problem(event["wait_until"]):
            return "wait_until must be YYYY-MM-DDTHH:MM:SSZ"
        for field in ("reason", "run_url", "log", "signature", "window"):
            if field in event and not isinstance(event[field], str):
                return f"{field} must be a string"
        if "waiting_on" in event:
            problem = item_list_problem(event["waiting_on"], "waiting_on")
            if problem:
                return problem
        if "items" in event:
            return item_list_problem(event["items"], "items")
    return None


RERUN_FIELDS = ("repo", "sha", "run", "count", "by")
RERUN_BY = ("owner", "maestro")


def rerun_field_problem(rerun):
    """Why an abandon's rerun field (train rerun: the wave dropped to redeploy one repo at the commit
    that failed) is unusable, or None."""
    if not isinstance(rerun, dict) or set(rerun) != set(RERUN_FIELDS):
        return f"an abandon's rerun must be an object of {', '.join(RERUN_FIELDS)}"
    if rerun["repo"] not in SERVICE_REPOS:
        return "an abandon's rerun needs a service repo"
    if not isinstance(rerun["sha"], str) or not FULL_SHA.fullmatch(rerun["sha"]):
        return "an abandon's rerun needs a full 40-hex sha"
    if not isinstance(rerun["run"], str) or not rerun["run"].strip():
        return "an abandon's rerun needs the run it cites"
    if not is_count(rerun["count"], 1):
        return "an abandon's rerun count must be a positive integer"
    if rerun["by"] not in RERUN_BY:
        return f"an abandon's rerun by must be one of {', '.join(RERUN_BY)}"
    return None


def is_count(value, minimum=0):
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def string_list_problem(event, field):
    if field in event and (not isinstance(event[field], list)
                           or not all(isinstance(entry, str) for entry in event[field])):
        return f"{field} must be a list of strings"
    return None


def notice_state_problem(notice):
    if (not isinstance(notice, dict) or not is_count(notice.get("revision"))
            or not is_count(notice.get("attempt"), 1)
            or ("headed" in notice and not isinstance(notice["headed"], bool))
            or ("headed_at" in notice and not is_count(notice["headed_at"]))
            or ("result_update" in notice and not isinstance(notice["result_update"], str))):
        return "seen-run has invalid notice state"
    peer = notice.get("peer")
    if "peer" in notice and (not isinstance(peer, list) or len(peer) != 3 or not isinstance(peer[0], str)
                             or not is_count(peer[1], 1) or not is_count(peer[2], 1)):
        return "seen-run has invalid notice peer"
    return None


def bookkeeping_problem(event):
    """Why a seen-run, cursor, rerun or deploy-time event is unusable, or None."""
    name = event["event"]
    if name == "rerun":
        if event.get("repo") not in REPOS:
            return "rerun needs a known repo"
        if not is_count(event.get("run_id"), 1) or not is_count(event.get("attempt"), 1):
            return "rerun needs positive integer run_id and attempt"
        return None
    if name == "cursor":
        return ts_problem(event.get("since")) and "cursor needs since in YYYY-MM-DDTHH:MM:SSZ form"
    if name == "seen-run":
        if event.get("repo") not in REPOS:
            return "seen-run needs a known repo"
        if not is_count(event.get("run_id"), 1) or not is_count(event.get("attempt"), 1):
            return "seen-run needs positive integer run_id and attempt"
        if event.get("classification") not in CLASSIFICATIONS:
            return f"classification must be one of {', '.join(CLASSIFICATIONS)}"
        for field in ("workflow", "sha", "action_key", "signature", "log_error", "url", "mode", "reason",
                      "started_at"):
            if field in event and not isinstance(event[field], str):
                return f"{field} must be a string"
        for field in ("errors", "excerpt"):
            problem = string_list_problem(event, field)
            if problem:
                return problem
        for field in ("lookups_complete", "incomplete"):
            if field in event and not isinstance(event[field], bool):
                return f"{field} must be true or false"
        if "notice" in event:
            problem = notice_state_problem(event["notice"])
            if problem:
                return problem
        for field in ("tests", "planned"):
            if field in event and (not isinstance(event[field], list)
                                   or not all(isinstance(entry, dict) for entry in event[field])):
                return f"{field} must be a list of objects"
        return None
    # deploy-time
    if event.get("repo") not in SERVICE_REPOS:
        return "deploy-time needs a service repo"
    if not isinstance(event.get("prod_sha"), str) or not event["prod_sha"]:
        return "deploy-time needs prod_sha"
    if not is_count(event.get("count")):
        return "count must be a non-negative integer"
    if event.get("deployment_id") is not None and not is_count(event.get("deployment_id"), 1):
        return "deployment_id must be a positive integer"
    for field in ("last5_median", "prior20_median"):
        value = event.get(field)
        if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool)):
            return f"{field} must be a number or null"
    for field in ("armed", "fired"):
        if not isinstance(event.get(field), bool):
            return f"{field} must be true or false"
    if "state" in event and not isinstance(event["state"], str):
        return "state must be a string"
    problem = string_list_problem(event, "reasons")
    if problem:
        return problem
    for field in ("phases", "planned"):
        if field in event and event[field] is not None and not isinstance(event[field], (dict, list)):
            return f"{field} must be an object or list"
    return None


def waves_problem(waves):
    """Why a wave summary is malformed, or None. Shared by propose and its reader."""
    if not isinstance(waves, list):
        return "waves must be a list"
    for wave in waves:
        if not isinstance(wave, dict):
            return "each wave must be an object"
        if "wave" in wave and (not isinstance(wave["wave"], int) or isinstance(wave["wave"], bool)):
            return "wave number must be an integer"
        problem = item_list_problem(wave.get("items"), "wave items")
        if problem:
            return problem
        if "merge_only" in wave:
            problem = item_list_problem(wave["merge_only"], "wave merge_only")
            if problem:
                return problem
        repos = wave.get("repos", [])
        if not isinstance(repos, list) or not all(repo in REPOS for repo in repos):
            return "wave repos must be a list of known repos"
    return None


def event_problem(event):
    """Why an item event read from the ledger is unusable, or None if it is fine."""
    problem = ts_problem(event.get("ts"))
    if problem:
        return problem
    item = event.get("item")
    if not isinstance(item, str):
        return "item must be a string"
    try:
        validate_item(item)
    except UsageError as error:
        return str(error)
    for field in ("session", "worktree", "eta", "note", "head", "merge_sha", "deploy_sha"):
        if field in event and not isinstance(event[field], str):
            return f"{field} must be a string"
    if "worktree" in event and not os.path.isabs(event["worktree"]):
        return "worktree must be an absolute path"
    if "state" in event and event["state"] not in STATES:
        return f"bad state {event['state']!r}"
    if "by" in event and event["by"] not in AUTHORS:
        return f"bad by {event['by']!r}"
    if "reconciled" in event:
        if not isinstance(event["reconciled"], bool):
            return "reconciled must be a boolean"
        if event["reconciled"]:
            if event.get("state") != "deployed" or event.get("by") != "captain":
                return "reconciled is only for a captain's deployed event"
            if not isinstance(event.get("deploy_sha"), str) or not FULL_SHA.fullmatch(event["deploy_sha"]):
                return "reconciled deployed needs a full 40-char deploy_sha"
    if "after" in event:
        return item_list_problem(event["after"], "after")
    return None


def approval_mark(items, key):
    """Names what the owner saw of an item: its whole folded record, and the record of each
    bare item this approval would absorb. Any note on those changes it, and a note on another
    item doesn't."""
    record = items.get(key)
    absorbable = find_absorbable(items, record["worktree"]) if record and record.get("worktree") else []
    body = json.dumps({"record": record, "absorbable": {bare: items[bare] for bare in absorbable}}, sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def absorb_hold(items, key):
    """The bare item at this item's worktree that an approval must not override, or None.
    Its ready event would absorb the bare item and replace its state, so what a PR item
    can't be approved from, a bare item there can't be approved over."""
    record = items.get(key)
    for bare in find_absorbable(items, record["worktree"]) if record and record.get("worktree") else []:
        if items[bare].get("state") not in APPROVABLE_STATES:
            return items[bare]
    return None


def hold_text(key, hold):
    return (f"{hold['item']} at its worktree is {hold.get('state')}, so approving would override it. Its worker clears "
            f"that by noting {key} pr-open at that worktree")




def alias_finish_problem(items, aliases, event):
    """Why this note can't go, or None: it notes a finished state under a bare name the
    ledger has folded into a PR that is still open. The fold applies an event under an
    absorbed name to the PR, so it would end the PR, not the old name."""
    if event.get("state") not in ALIAS_FINISH_STATES or is_pr_item(event["item"]):
        return None
    pr = aliases.get(event["item"])
    record = items.get(pr) if pr else None
    if not record or record.get("state") in ALIAS_FINISH_STATES:
        return None
    return (f"{event['item']} is folded into {pr} (it shares its worktree), so a {event['state']} noted "
            f"under it would land on {pr}, which is {record.get('state') or 'still open'}. Nothing was recorded. "
            f"The PR's own entry already stands for this worktree: note {pr} itself if that's meant, "
            f"or leave the old name alone.")


def check_alias_finish(event):
    """alias_finish_problem over the ledger as it is now, raised. Called under the sink's lock."""
    items, aliases = fold(read_events())
    problem = alias_finish_problem(items, aliases, event)
    if problem:
        raise UsageError(problem)


def check_approval(event, mark):
    """Refuse an approval when the item is no longer what the owner saw. Called under the sink's
    lock: read before it, a worker's blocked could land in between."""
    items, aliases = fold(read_events())
    problem = approval_problem(items, aliases, event, mark)
    if problem:
        raise UsageError(problem)


def approval_problem(items, aliases, event, mark):
    """Why an approval can't be written over this fold, or None: the item is no longer what
    the owner saw (mark), or a bare item at its worktree holds it."""
    key = aliases.get(event["item"], event["item"])
    record = items.get(key)
    state = record.get("state") if record else None
    if state not in APPROVABLE_STATES or approval_mark(items, key) != mark:
        said = f": {record['note']}" if record and record.get("note") else ""
        return (f"{key} changed since the page showed it, and the ledger now says "
                f"{state or 'nothing about it'}{said}. Nothing was recorded. Refresh the page and read it again.")
    hold = absorb_hold(items, key)
    if hold:
        return f"{hold_text(key, hold)}. Nothing was recorded."
    return None


# A worker's pr-open never lowers these, and an if_absent note never absorbs a bare item in one.
NO_DOWNGRADE_STATES = ("ready", "merged", "deployed")


def absent_problem(items, event, aliases=None):
    """Why a note written only for an item the ledger has never seen (the PR hook's if_absent, the controller's adoption of
    an untracked PR) writes nothing, or None: the item is there already, under its name or as a branch name its PR
    absorbed (aliases), or the note would absorb a bare item past pr-open."""
    if event["item"] in items or event["item"] in (aliases or {}):
        return f"{event['item']} is in the ledger already"
    return absorb_problem(items, event)


def issue_worktree_handoff(items, event):
    """Align a building issue entry's path with the PR's verified checkout before folding the PR note.
    Record the alignment with the PR so replay needs neither the checkout nor any symlinks to exist."""
    path = event.get("worktree")
    if not path or event.get("state") != "pr-open" or not is_pr_item(event["item"]):
        return [event]
    repo = event["item"].split("#", 1)[0]
    issue_key = re.compile(rf"{re.escape(repo)}-issue[1-9][0-9]*-.+")
    alignments = []
    for key, issue in items.items():
        old_path = issue.get("worktree")
        if issue.get("state") != "building" or not old_path or old_path == path or not issue_key.fullmatch(key):
            continue
        try:
            if os.path.samefile(path, old_path):
                alignments.append({"ts": event["ts"], "kind": "item", "item": key, "worktree": path})
        except OSError:
            continue
    return [*alignments, event]


def worktree_fill_problem(items, event):
    """Why the controller's note of a PR's one worktree (#979) writes nothing, or None: written only for an item the
    ledger has never seen (absent_problem), or one that is pr-open with no worktree (a hook note that couldn't place the
    PR), and never to absorb a bare item that isn't building."""
    record = items.get(event["item"])
    if record is not None and (record.get("state") != "pr-open" or record.get("worktree")):
        return f"{event['item']} is {record.get('state')} with worktree {record.get('worktree') or '-'}; wrote nothing"
    return held_absorb_problem(items, event) or (None if record is not None else absent_problem(items, event))


def held_absorb_problem(items, event):
    """Why an automatic note of a PR (the controller's adoption, review's note: train note --absorb-building-only) writes
    nothing, or None: it would absorb a branch-named entry at its worktree that isn't building. Only a building entry
    moves to the PR unasked; a worker's hold (blocked) stays until the worker clears it (v81 r4 f1)."""
    for bare in find_absorbable(items, event["worktree"]) if "worktree" in event else []:
        if items[bare].get("state") != "building":
            return f"{event['item']} would absorb {bare} ({items[bare].get('state')}); wrote nothing"
    return None


def absorb_problem(items, event):
    for bare in find_absorbable(items, event["worktree"]) if "worktree" in event else []:
        if items[bare].get("state") in NO_DOWNGRADE_STATES:
            return f"{event['item']} would absorb {bare} ({items[bare]['state']}); wrote nothing"
    return None


def fold(events):
    """Fold events into current state. Returns (items, aliases).

    items maps item key -> record; aliases maps an absorbed bare name -> the PR
    item that absorbed it. Besides the event fields, a record carries first_ts,
    last_ts, eta_ts (when eta was last set), state_since (when state last
    changed value) and head (what a ready note approved). head isn't an ordinary
    field: every event that sets state sets it too, from itself, so an approval
    lives and dies with its ready note and a rename can't split the two.
    """
    state = FoldState()
    state.apply_many(events)
    return state.snapshot()
