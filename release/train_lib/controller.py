"""`train controller`: the store's one writer, its socket API and the owner API, in one
foreground process.

It opens the SQLite store, the train's one record, refuses to start while another controller
holds it, and serves two things:

- the socket API (client.py has the protocol) on a Unix socket created mode 0600, for
  `train note` (op note), `train rerun` (op rerun), `train confirm-deploy` and `train refresh`
  (ops confirm-deploy and refresh), `train ship-when-ready` (op ship-when-ready), `train caution` (op caution),
  `train hold` (op hold),
  `train controller update`
  (op update), `train why` and `train why-saved` (ops why-save and why-saved: the evidence it keeps, evidence.py),
  `train write` (ops write-propose, write-withdraw and writes: the production write runner, writes.py),
  the PR-create hook and the read commands (ops events and ping);
- the owner API (owner_api.py) on the owner socket (owner_socket.py, o.sock beside it, also 0600),
  which the Maestro page's server calls with the owner key once it has checked who is asking. Its
  writes are calls into this process, through the store. There is no HTTP server: the release page
  it once served is retired.

Every write commits in one store transaction under the controller's lock. While the controller
runs, every read of the ledger in this process reads the store (ledger.set_event_source), so the
owner API and the planners it shares with the CLI read the record.

The loop (loop.py, Phase 1c) runs on run_loop's thread: it wakes on the controller's own
writes, on the owner's actions, on the timers it keeps in the store and on a poll interval. It acts
only while the switch names this controller's socket, and not at all with --no-loop. Every
library write (train merge, pin and deploy's events) reaches the store through the ledger's
event sink (ledger.set_event_sink), with the messages it causes, in one transaction.
`train controller --dry-run` runs the loop's decisions on a memory copy of the store instead,
prints each step, and exits.

SIGTERM and SIGINT stop it cleanly: it stops accepting, finishes the requests in hand,
removes its socket and lets go of the store.

An update (op update, which a deploy of new release/ code sends) restarts it on that code: it records the update
pending, and once it is quiet (Controller.busy_reason: no active train, no unfinished deploy run, no pin in
progress, no send in hand, and asked between the loop's passes, so no step in flight) it takes the same stop and
exits 0, for launchd's KeepAlive to start it again from the checkout.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import selectors
import signal
import socket
import socketserver
import sqlite3
import stat
import sys
import threading
import time
import traceback
import types
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from signal import Signals

from . import ledger as ledger_module
from . import ride_alongs
from .common import (
    HOOK, MERGE_ONLY_REPOS, PROJECT, UI_RELEASE_REPOS, HookRefused, facts_snapshot_path, moved, now_utc, parse_ts, read_json_object, state_dir, serve_info_path, short_sha,
    UsageError, write_json_atomic,
)
from .board import board_items
from .fold_state import FoldState, moving_wave as compute_moving_wave
from .trainstate import active_train, active_train_reason, current_hold, pin_id, wave_state
from .waves import repo_of
from . import ui_publish
from .ledger import (
    ALIAS_FINISH_STATES, NO_DOWNGRADE_STATES, absent_problem, held_absorb_problem, APPROVABLE_STATES, CAUTION_BY, FULL_SHA, PIN_ID, SHIP_WHEN_READY_BY, absorb_hold, caution_reason_problem, caution_words, HOLD_BY, merge_holds, alias_finish_problem, approval_mark, approval_problem, hold_text, build_event, event_line, is_finished, is_pr_item, normalize_path,
    read_train_events, ready_refusal, validate_item,
)
from .client import (
    HALTED_EXIT, MAX_REQUEST, PING_CALL_SECONDS, PROTOCOL, ControllerUnreachable, controller_socket, default_socket_path,
)
from .store import Store, StoreError
from . import merge as merge_module, owner_ops, pin as pin_module, proc, rerun as rerun_lib
from .captain import build_train_event
from .facts import build_facts, gather_followups, gather_github, publish_facts_snapshot
from .merge import read_pr
from .github import GitHub
from .pin import (
    REQUESTED_WAVE, StaleRequest, plan_abandon, plan_deploy_now, plan_override, plan_publish_consent,
    plan_request, request_repos, request_summary,
)
from .live_checkout import (check_refusal, checkout_holds, count_range, current_live_status, local_checkout,
                            local_pin_refusal, on_origin_main, read_live_status)
from .serve import (
    SERVE_DEFAULT_PORT, ReleaseServer, approve_offer, deploy_now_offer, override_offer, page_options,
    read_page_data, read_reviews, refresh_timer, review_problem, serve_url, snapshot_failure, train_token,
    window_only_hold_offer,
)
from .owner_api import OwnerApi, github_closed, iso
from .owner_key import OwnerKeyError, ensure_key
from .owner_socket import SOCKET_FILE as OWNER_SOCKET_FILE, make_owner_handler
from . import halt as halt_lib
from . import evidence as evidence_lib
from . import memory as memory_lib
from . import running as running_lib
from . import sender as sender_lib
from . import systemd as systemd_lib
from . import facts as facts_lib
from . import writes as writes_lib
from .repo_release import RepoRelease, Stale
from .sender import IDLE_SECONDS as SENDER_IDLE_SECONDS, Sender, send_direct

DB_FILE = "train.db"
LOCK_SUFFIX = ".controller-lock"
POLL_SECONDS = 600
SOCKET_REQUEST_TIMEOUT = 10
EVENTS_SEND_BUFFER = 512 * 1024
# The daily backup (backup_if_due): backups/train-<UTC day>.db beside the store, the newest BACKUP_KEEP kept.
BACKUP_DIR = "backups"
BACKUP_NAME = re.compile(r"train-\d{4}-\d{2}-\d{2}\.db")
BACKUP_KEEP = 14
BACKUP_RETRY_SECONDS = 3600
# How long a stop waits for the loop to finish its pass. TRAIN_STOP_JOIN_SECONDS can shorten it (tests do),
# never lengthen it: launchd's ExitTimeOut is sized from this constant.
STOP_JOIN_SECONDS = 30
PING_WAIT_SECONDS = 10.0  # train controller ping keeps asking this long: a just-started controller binds late
# The longest a `passes` op waits for the next pass before it answers with what it has (the asker asks again).
PASSES_WAIT_SECONDS = 5
SWITCH_CHECK_SECONDS = 5
# How long a stop waits for a pin's steps before closing its resource anyway. launchd's
# ExitTimeOut for the controller (launchd.exit_timeout) exceeds STOP_JOIN_SECONDS plus this, plus
# SENDER_STOP_SECONDS.
PIN_STOP_SECONDS = 300
# How long a stop waits for a facts read the page started in the background (ReleaseServer.join_refresh).
REFRESH_STOP_SECONDS = 10
# How long a stop waits for a send in hand. A send still running after it carries on in its own
# process group; its row stays sending, and the next start tries it again with the same key, which
# Maestro types at most once.
SENDER_STOP_SECONDS = 20
# How long a stop waits for all the calls to release commands (repo_release.py). One still out carries on, and the next
# start asks for its repo's status before it sends anything again.
RELEASE_STOP_SECONDS = 5
# Approve's one GitHub read (the PR's state, draft and head), well under 1 s normally, in place of GH_TIMEOUT.
APPROVE_GH_TIMEOUT = 15
HEALTH_SUPERVISE_SECONDS = 15
# With an update pending and the controller busy, how often it looks again for a quiet moment, besides every wake.
UPDATE_RECHECK_SECONDS = 15


def env_seconds(name, default):
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if value >= 0 else default
# The longest socket path macOS takes (sun_path is 104 bytes, with its NUL).
MAX_SOCKET_PATH = 103
NOTE_FIELDS = ("item", "state", "session", "worktree", "after", "eta", "note", "by", "head", "if_record")
# The PR-create hook's note (op note, if_absent) never lowers a NO_DOWNGRADE_STATES item (ledger.py) by absorbing its bare
# item, and a worker's note never lowers one to a LOWERING_STATES state (#136): the record keeps its state, and the note its other fields.
LOWERING_STATES = ("building", "pr-open")


def whose_hold(hold):
    return "the owner's own hold" if hold.get("by") == "owner" else "Trakker's hold"


class ControllerError(Exception):
    """The controller can't start, or can't go on."""


class HaltedRead(ControllerUnreachable):
    """A read of the record while the controller is halted: there's nothing to read it from. A
    command that meets it exits as with no controller (UNREACHABLE_EXIT)."""


def default_db_path():
    """TRAIN_DB; else the project's store, unless TRAIN_STATE (or TRAIN_LEDGER) moves the state; else train.db
    in the state folder."""
    if os.environ.get("TRAIN_DB"):
        return os.environ["TRAIN_DB"]
    if PROJECT.store_path() and not os.environ.get("TRAIN_STATE") and not os.environ.get("TRAIN_LEDGER"):
        return PROJECT.store_path()
    return os.path.join(state_dir(), DB_FILE)


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # A full or broken log must not interrupt the controller, including its stop.
    with suppress(OSError):
        for line in str(message).splitlines() or [""]:
            sys.stderr.write(f"{stamp} train controller: {line}\n")
        sys.stderr.flush()


# What this controller's ops can do beyond protocol 1, for a client to ask about with ping before
# relying on it. A controller on older code lists none, and keeps it until it restarts (#138).
# note's if_state (#157); the passes op; note's absorb_building_only (#979)
FEATURES = ["note_if_state", "pr_move", "passes", "note_absorb_building_only", "snapshot", "outbox-active"]


def refusal(error, code=2):
    return {"ok": False, "error": error, "exit": code}


# The approvals rows that approve: the owner API's Approve (page), and the controller's write of the owner's
# ship when ready once his PR is ready (trakker, #130). The import makes none.
APPROVAL_SOURCES = ("page", "trakker")


def current_approval_rows(numbered, approvals, aliases):
    """{item: its approvals row} for each item with a current owner approval (current_approvals)."""
    last_state = {}
    for event_id, event in numbered:
        if event.get("kind") == "item" and "state" in event:
            last_state[aliases.get(event["item"], event["item"])] = event_id
    current = {}
    for row in approvals:
        key = aliases.get(row["item"], row["item"])
        if row["source"] not in APPROVAL_SOURCES:
            continue  # only the owner's own approvals, after cutover, approve (the import makes none)
        if row["event_id"] is not None and last_state.get(key) == row["event_id"]:
            current[key] = row
    return current


def current_approvals(numbered, approvals, aliases):
    """{item: the head the owner approved} for each item with a current owner approval.

    An approvals row is current when the ready event it came with (event_id) is still the
    newest event that set its item's state, counting events under bare names the item has
    absorbed. Any later state change voids it, as the fold voids a ready's head. A push to the
    PR doesn't: the approval is of the PR, whatever its head is now, and the head is only what
    the owner saw (the page says when the PR has moved past it). Only a row the owner API's Approve
    made (source page) or ship when ready wrote for the owner (source trakker) counts: the import
    makes none, so no ready from before cutover, a worker's or the owner's, is ever current."""
    return {key: row["head"] for key, row in current_approval_rows(numbered, approvals, aliases).items()}


def ship_when_ready_flags(numbered, approvals, aliases):
    """{item: {"at", "event_id", "fired"}} for each item the owner's ship when ready (#130) stands on now.

    An item's flag is its newest ship_when_ready event, under its own name or a bare name it has absorbed, when
    that event set it. It waits (fired false) until an owner approval of the item is written after it: once
    the controller writes it (source trakker) the flag has fired, and stands as fired while that approval is
    current, so --cancel can void it. An approval the owner made himself meanwhile (page) uses the flag up."""
    latest = {}
    for event_id, event in numbered:
        if event.get("kind") == "train" and event.get("event") == "ship_when_ready":
            latest[aliases.get(event["item"], event["item"])] = (event_id, event)
    current = current_approval_rows(numbered, approvals, aliases)
    flags = {}
    for key, (event_id, event) in latest.items():
        if event.get("set") is not True:
            continue
        since = [row for row in approvals if aliases.get(row["item"], row["item"]) == key
                 and row["event_id"] is not None and row["event_id"] > event_id]
        if not since:
            flags[key] = {"at": event["ts"], "event_id": event_id, "fired": False}
        elif since[0]["source"] == "trakker" and (current.get(key) or {}).get("id") == since[0]["id"]:
            flags[key] = {"at": event["ts"], "event_id": event_id, "fired": True}
    return flags


def caution_flags(numbered, items, aliases):
    """{item: {"reason", "at"}} for each PR merge Trakker has cautioned (#258), now. An item's caution is its newest
    caution event, under its own name or a bare name it has absorbed, while that event set a reason. It's gone once
    Trakker clears it or the item is merged, deployed or dropped; a push keeps it (the owner API also leaves it off a PR
    GitHub reads as closed). Advice only: nothing that offers, checks or merges an approval reads it."""
    latest = {}
    for _, event in numbered:
        if event.get("kind") == "train" and event.get("event") == "caution":
            latest[aliases.get(event["item"], event["item"])] = event
    return {key: {"reason": event["reason"], "at": event["ts"]} for key, event in latest.items()
            if event.get("reason") is not None and (items.get(key) or {}).get("state") not in ALIAS_FINISH_STATES}


def kept_state_text(items, aliases, event):
    """Why a worker's note keeps the item's state rather than lower it, or None (#136). A worker answering an
    ETA ask (gone since #1536) after the owner approved, or after the merge, wrote pr-open over ready or merged, and the item
    left its wave. Its blocked or dropped still goes through, as does every other writer's note."""
    if event.get("by") != "worker" or event.get("state") not in LOWERING_STATES:
        return None
    record = items.get(aliases.get(event["item"], event["item"])) or {}
    state = record.get("state")
    if state not in NO_DOWNGRADE_STATES:
        return None
    if state == "ready":
        at = f" at {short_sha(record['head'])}" if record.get("head") else ""
        return (f"{event['item']} stays ready: the owner approved it{at}, and a worker's note doesn't take that back. "
                "The note's other fields were recorded.")
    return (f"{event['item']} stays {state}: a worker's note doesn't move it back to {event['state']}. The note's other "
            "fields were recorded.")


def already_text(key, approved_head):
    """The answer to an Approve of an item already approved: at the head the owner approved, which a
    push since doesn't change (the approval carries)."""
    return f"{key} is already approved at {short_sha(approved_head)}. Nothing was written."


def unsettled_run_refusal(wave, row):
    """Why train abandon won't drop a wave while one of its deploy runs (a deploy_runs row) is live or
    unsettled: the loop settles it, or, ambiguous, the owner's confirm-deploy does."""
    run = f"deploy run {row['id']} of {row['repo']} at {short_sha(row['sha'])}"
    if row["state"] == "ambiguous":
        return (f"wave {wave}'s {run} is ambiguous: the controller can't tell whether it started. Confirming it is "
                f"the owner's step (train confirm-deploy {row['id']}); abandon the wave once it's settled.")
    return (f"wave {wave}'s {run} is {row['state']}: the controller settles it when it ends. Abandon the wave once "
            "it's settled.")


def merging_ui_publish_refusal(wave, journal):
    """Why train abandon won't drop a wave while a UI release PR merge is in flight or ambiguous."""
    repo = journal.get("repo") or "unknown"
    pr = f" (PR #{journal['pr_number']})" if journal.get("pr_number") else ""
    return (f"wave {wave}'s UI release publication for {repo}{pr} is merging: wait for the merge to settle "
            "before abandoning the wave.")


class Controller:
    """The store, its lock and the controller's lock file, and the wake-ups a loop runs on."""

    def __init__(self, db, poll_seconds=POLL_SECONDS, socket_path=None, loop=True):
        self.db = db
        self.poll_seconds = poll_seconds
        self.socket_path = socket_path
        self.loop_enabled = loop
        self.loop = None  # loop.Loop, made in open
        self.page = None  # the owner API's ControllerPage, which op_refresh runs its refresh on (cmd_controller)
        self.switch_problem = None
        self.dry_run = False
        # A deploy_runs update the next commit makes in its own transaction: (row id, fields).
        # A settled run's row moves to finished with the first event its outcome writes, so a
        # crash can't leave the row finished and the outcome unrecorded (ride_with_next_commit).
        self.pending_run_update = None
        self.lock = threading.RLock()  # every use of the store's one connection holds it
        self.events_lock = threading.Lock()  # serialize socket reads with a halt, independently of the writer
        self.store = None
        self._fold_state = None
        self._fold_numbered = None
        self._fold_last_id = 0
        self._fold_last_hash = None
        self._fold_store_uuid = None
        self._facts_cache_stat = None
        self._facts_cache_rev = None
        self._facts_cache_data = None
        self.lock_fd = None
        self.wakeup = threading.Event()
        self.write_wakeup = threading.Event()
        self.stopping = threading.Event()
        from . import premerge
        premerge.CUT.clear()  # a controller run earlier in this process may have set it at its stop
        self.timers = {}  # key -> monotonic time to wake at (the loop's own; the store keeps its waits)
        self.passes = 0  # loop passes since start, for ping
        self.wakes = 0  # run_loop wakes since start, for ping
        self.ticks = 0  # run_loop wakes whose pass has ended, acting or not: for ping and the passes op
        self.in_tick = False  # a pass is running now (for the stop's line before it waits for one)
        self.pass_condition = threading.Condition()  # notified as each pass ends and at each wake (a stop's too)
        self.loop_hooks = []  # 1c's loop: each is called with the controller on every wake
        self.sender = None  # sender.Sender, made in open
        self.sender_wakeup = threading.Event()
        # Halted (halt.py): {"reason", "record", "since"} while the store is frozen, else None.
        self.halted = None
        self.halt_runs = {}  # deploy run id -> the row as the halt found it, and what's been journaled
        # write id -> the production write a halt found launching or running (#185): watched until it ends. Its exit
        # file is its record, which the first start after the halt settles it from.
        self.halt_writes = {}
        self.writes = writes_lib.Writes(self)
        # pin attempt id -> the attempt a halt found open, with its unfinished steps' processes: a
        # stop while halted still closes its resource (stop_pin_cleanup), journaled to the halt journal
        self.halt_pins = {}
        self.notice_thread = None  # the halt's message to Maestro (halt_notice), while it's being sent
        self.halt_uuid = None  # the store's uuid while halted, for the notice's key (halt_notice)
        self.journal = None
        self.integrity_at = None  # monotonic time of the last integrity check
        self.backup_day = None  # the UTC day of the last daily backup this process took or found
        self.backup_retry_at = 0.0  # monotonic time before which a failed backup isn't tried again
        self.checked_id = None  # the last event id the row and wave checks have covered
        self.health = None  # what health.json says now, so it's written only when that changes
        self.started = None
        # An update asked for (op update): restart on the checkout's code once quiet (restart_if_quiet). In memory:
        # any restart lands on the new code anyway.
        self.update_pending = False
        self.update_waiting = None  # what the pending update last waited on, so each wait is logged once
        # The pending update as health.json publishes it, for the hook's running-code check (#109): when it was asked
        # for, what it waits on now (None: quiet), and since when that has held.
        self.update_asked = None
        self.update_since = None
        # The commit this process started on (running.head_commit of its own code), in health.json: a deploy's check
        # compares it with the SHA deployed. None when .git can't be read; it starts anyway.
        self.code = running_lib.head_commit(os.path.dirname(os.path.abspath(__file__)))
        # Live-checkout behind-main polling for local-deploy projects (#853): git fetch + local diff only.
        self.live_poll_seconds = env_seconds("TRAIN_LIVE_POLL_SECONDS", 300)
        self.live_state = None
        # What the project file and the hook disagree on about the repos (Loop.check_repos). None: not asked yet.
        self.repo_problems = None
        self.live_checked_at = 0.0
        self.releases = {}  # repo -> its repo_release.RepoRelease, for each that releases with its own command (#1591)
        self.page_read_at = None  # monotonic time the page last read the state

    # --- the store ---------------------------------------------------------------

    def open(self):
        if not os.path.isfile(self.db):
            raise ControllerError(f"{self.db} is not a store. Create it with train project init first.")
        fd = os.open(self.db + LOCK_SUFFIX, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise ControllerError(f"another controller holds {self.db} (its lock {self.db + LOCK_SUFFIX} is taken)")
        self.lock_fd = fd
        from .common import now_utc
        self.started = now_utc()
        self.sender = Sender(self)
        if UI_RELEASE_REPOS and not self.dry_run:
            ui_publish.preload_project_modules()
        with self.lock:
            self._invalidate_fold_locked()
        try:
            self.store = Store(self.db, check_same_thread=False)
        except StoreError as error:
            # A store that won't open (an unknown schema version, a damaged file) halts: it shows the
            # halt and watches what was running, but never exits on it.
            self.attach()
            self.halt(str(error), self.db)
            return
        self.attach()
        with self.lock:
            problem = halt_lib.check_store(self.store)
        self.integrity_at = time.monotonic()
        if problem:
            self.halt(*problem)
            return
        health = halt_lib.read_health(self.db)
        if health and health.get("state") == "halted":
            # Sticky: only train halt clear ends a halt, even once the store checks out again.
            self.halt(str(health.get("reason")), str(health.get("record")), since=health.get("since"))
            return
        # The next integrity check's wake, as check_store schedules each one after: without it the first is due with
        # nothing in timers to say so, and comes only with whatever wakes the loop next.
        self.add_timer(env_seconds("TRAIN_INTEGRITY_SECONDS", halt_lib.INTEGRITY_SECONDS), key="integrity", wake=False)
        self.checked_id = self.store.last_event_id()
        self.write_health()

    def open_dry(self):
        """The dry run's controller: a memory copy of the store, no lock, and proc's
        choke point refusing everything but reads."""
        try:
            self.store = Store.memory_copy(self.db)
        except StoreError as error:
            raise ControllerError(str(error))
        with self.lock:
            self._invalidate_fold_locked()
        self.dry_run = True
        proc.set_dry_run(True)
        self.attach()

    def attach(self):
        """Point the library at this controller: reads and writes of the ledger go to the
        store, the merge checks the approvals table, and a pin journals its rule and planners."""
        from .loop import Loop
        from .supervise import PinJournal
        ledger_module.set_event_source(self.event_source)
        ledger_module.set_event_id_source(self.event_id_source)
        ledger_module.set_event_sink(self.sink)
        merge_module.APPROVAL_CHECK = lambda key: key in self.current_approvals()
        merge_module.MERGE_LOCK = self.lock
        pin_module.PIN_JOURNAL = PinJournal(self)
        self.loop = Loop(self, dry_run=self.dry_run)
        facts_lib.LIVE_SOURCE = self.lives
        facts_lib.STACKS = self.stacks
        self.releases = {repo: RepoRelease(self, repo) for repo in PROJECT.release}

    def close(self):
        ledger_module.set_event_source(None)
        ledger_module.set_event_id_source(None)
        ledger_module.set_event_sink(None)
        merge_module.APPROVAL_CHECK = None
        facts_lib.LIVE_SOURCE = None
        facts_lib.STACKS = None
        pin_module.PIN_JOURNAL = None
        if self.store is not None:
            try:
                self.store.close()
            except Exception:
                pass
            self.store = None
        with self.lock:
            self._invalidate_fold_locked()
        if self.lock_fd is not None:
            os.close(self.lock_fd)  # closing drops the lock
            self.lock_fd = None

    def event_source(self):
        """[(kind, event)] for every event in the store, in id order: the ledger, as this
        process reads it."""
        with self.lock:
            return [(event["kind"], event) for _, event in self.store.events()]

    def event_id_source(self):
        """[(id, event)] for every event in the store, in id order: the ids a failed deploy is named by (#817)."""
        with self.lock:
            return list(self.store.events())

    def commit(self, events, approval=None, messages=(), message_causes=None, ride_along=None):
        """Append events, and with them in one transaction what they cause: the approval row
        that comes with the first, the outbox rows of messages (each caused by the event at the
        same place in message_causes, or else the last), and a timers row for each held deploy
        event with a wait_until. Then run the halt checks due (check_store) and wake the loop.
        Raises StoreError, writing nothing, on a bad event.

        A message is {"session", "item", "text"}: to a worker's session, or with session None
        to the owner, and its "notice_kind" when it has one (the outbox row's). Halted, it refuses
        everything (StoreError naming the record)."""
        with self.lock:
            if self.halted:
                raise StoreError(halt_lib.refusal(self.halted))
            with self.store.transaction():
                ids = self.store.append(events)
                if approval is not None:
                    self.store.add_approval(event_id=ids[0], **approval)
                if ride_along is not None:
                    kind, details = ride_along
                    ride_alongs.record(self.store, kind, events[0]["ts"], event_id=ids[0], details=details)
                for position, message in enumerate(messages or ()):
                    cause = ids[message_causes[position]] if message_causes else (ids[-1] if ids else None)
                    session = message.get("session")
                    self.store.add_outbox("worker" if session else "owner", message["text"], recipient=session or None,
                                          item=message.get("item"), cause_event_id=cause,
                                          notice_kind=message.get("notice_kind"))
                if (self.pending_run_update is not None and ids
                        and self.pending_run_update[2] == threading.get_ident()):
                    # Only the settling thread's own event: a note landing meanwhile isn't it.
                    row_id, fields, _ = self.pending_run_update
                    self.store.update("deploy_runs", row_id, **fields)
                    self.pending_run_update = None
                for event_id, event in zip(ids, events):
                    if (event.get("kind") == "train" and event.get("event") == "deploy"
                            and event.get("phase") == "held" and event.get("wait_until")):
                        self.store.insert("timers", kind="hold", due=event["wait_until"], reason=event.get("reason"),
                                          wave=event.get("wave"), cause_event_id=event_id, created=event["ts"])
            # Only when these events directly follow the cache: one another writer added just before them
            # would be skipped for good. Otherwise the next read catches up from the store (#1339).
            if (ids and self._fold_state is not None and self._fold_store_uuid == getattr(self.store, "uuid", None)
                    and ids[0] == self._fold_last_id + 1):
                try:
                    for event_id, event in zip(ids, events):
                        copied = {k: (list(v) if isinstance(v, list) else v) for k, v in event.items()}
                        self._fold_state.apply(copied)
                        self._fold_numbered.append((event_id, copied))
                    self._fold_last_id = ids[-1]
                    self._fold_last_hash = self.store.event_hash(ids[-1])
                except Exception as error:
                    log(f"fold cache update failed after commit, invalidating: {error}")
                    self._invalidate_fold_locked()
            # Each write checks the store at once, not only on the loop's next pass: a row damaged behind the
            # controller's back halts it at the next write, even while the loop is busy in a pin.
            if not self.dry_run:
                self.check_store()
        self.wake()
        if any(event.get("kind") == "item" or event.get("event") == "merge-hold" for event in events):
            for release in self.releases.values():
                release.wake()
        self.refresh_for_unseen(events)
        return ids

    def refresh_for_unseen(self, events):
        """A PR the ledger just got, or a new head for one, that the facts snapshot hasn't seen: read GitHub's facts
        (the page's refresh_soon, which coalesces and keeps its minute), so the page can offer it without anyone
        running refresh (#365). Only a pr-open or ready note, or a push's head (op_pushed): those are what the page offers an
        Approve for, and a PR the ledger has finished isn't in the snapshot at all."""
        if self.page is None or self.dry_run:
            return
        wanted = [event for event in events if event.get("kind") == "item" and is_pr_item(event.get("item", ""))
                  and (event.get("state") in ("pr-open", "ready") or ("state" not in event and "head" in event))]
        if not wanted:
            return
        rows = (read_json_object(facts_snapshot_path()) or {}).get("items")
        heads = {row.get("item"): row.get("head_oid") for row in rows if isinstance(row, dict)} \
            if isinstance(rows, list) else {}
        if any(event["item"] not in heads or (event.get("head") and event["head"] != heads[event["item"]])
               for event in wanted):
            self.page.refresh_soon(after_running=True)

    def sink(self, events, check, messages):
        """ledger.append_events for the ledger path while this controller runs: the library's
        events and the messages they cause, in one transaction, check run under the lock first.
        Returns the lines, as append_events does. A refused event raises OSError, which the
        library treats as a ledger it can't use."""
        with self.lock:
            if self.halted:
                raise OSError(halt_lib.refusal(self.halted))
            if check:
                check()
            try:
                self.commit(events, messages=messages)
            except StoreError as error:
                raise OSError(f"the store refused the write: {error}") from error
        return "".join(event_line(event) + "\n" for event in events)

    # --- the loop's tables ----------------------------------------------------------

    def store_rows(self, table, where="", params=()):
        """Rows of one of the loop's tables; none while halted (the store isn't read then)."""
        with self.lock:
            if self.halted or self.store is None:
                return []
            return self.store.rows(table, where, params)

    def writable_store(self):
        """The store, to write; StoreError naming the record while halted."""
        if self.halted or self.store is None:
            raise StoreError(halt_lib.refusal(self.halted) if self.halted else "the store isn't open")
        return self.store

    def store_insert(self, table, **fields):
        with self.lock:
            return self.writable_store().insert(table, **fields)

    def insert_deploy_run(self, wave, pin_id, repo, sha, argv, log_path):
        """The intent, committed before anything is spawned."""
        from .common import now_utc
        with self.lock:
            return self.writable_store().insert("deploy_runs", wave=wave, pin_id=pin_id, repo=repo, sha=sha,
                                     argv=json.dumps(argv), log_path=log_path, state="launching",
                                     created=now_utc(), updated=now_utc())

    def update_deploy_run(self, row_id, **fields):
        """The loop's own bookkeeping: it doesn't wake the loop, which is the one writing it."""
        from .common import now_utc
        with self.lock:
            self.writable_store().update("deploy_runs", row_id, updated=now_utc(), **fields)

    def finish_deploy_run(self, row_id, code, verdict):
        self.update_deploy_run(row_id, state="finished", exit_code=code, outcome=json.dumps(verdict, default=str))

    def ride_with_next_commit(self, row_id, code, verdict):
        """Move a deploy run to finished in the transaction of the next event committed (the
        first its outcome writes). flush_run_update applies it if no event came."""
        from .common import now_utc
        with self.lock:
            self.pending_run_update = (row_id, {"state": "finished", "exit_code": code, "updated": now_utc(),
                                                "outcome": json.dumps(verdict, default=str)},
                                       threading.get_ident())

    def drop_run_update(self):
        """Forget an update that didn't ride: its outcome wasn't recorded, so the row stays as it
        was, for the next pass to settle again."""
        with self.lock:
            self.pending_run_update = None

    def flush_run_update(self):
        with self.lock:
            pending, self.pending_run_update = self.pending_run_update, None
            if pending is not None:
                self.store.update("deploy_runs", pending[0], **pending[1])

    def confirm_deploy_run(self, row_id):
        """The owner's Confirm: nothing started, so the repo may deploy again. Only an
        ambiguous row can be confirmed. Returns why not, or None."""
        from .common import now_utc
        with self.lock:
            if self.halted:
                return halt_lib.refusal(self.halted)
            rows = self.store.rows("deploy_runs", "WHERE id = ?", (row_id,))
            if not rows:
                return f"there is no deploy run {row_id}"
            if rows[0]["state"] != "ambiguous":
                return f"deploy run {row_id} is {rows[0]['state']}, not one the controller can't account for"
            from .supervise import read_json, receipt_path
            receipt = read_json(receipt_path(rows[0]))
            started = (f"deploy run {row_id} turned out to have started, so it can't be confirmed as nothing "
                       "started. Read train board again")
            if rows[0]["pid"] is None and receipt is not None and isinstance(receipt.get("pid"), int):
                # A slow launch: its receipt came after the row turned ambiguous, so it did start.
                # Supervision takes it back to running on the loop's next pass.
                self.wake()
                return started
            from .supervise import exit_path
            launch_over = receipt is None and read_json(exit_path(rows[0])) is not None
            if rows[0]["pid"] is not None and read_json(exit_path(rows[0])) is not None:
                self.wake()
                return (f"deploy run {row_id} turned out to have ended (its exit status has arrived), so the "
                        "controller settles it from that. Read train board again")
            if rows[0]["pid"] is None and not launch_over:
                # A launch that may still be getting ready: take its one claim, so it can't start
                # once this says nothing did. If it took the claim first, it's starting. (One that
                # exited before its receipt never ran its deploy, claim or not.)
                try:
                    os.close(os.open(rows[0]["log_path"] + ".claim", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                except FileExistsError:
                    self.wake()
                    return started
                except OSError as error:
                    return f"the launch's claim file couldn't be made ({error}), so nothing was confirmed"
            with self.store.transaction():
                self.store.update("deploy_runs", row_id, state="confirmed", updated=now_utc(),
                                  outcome=json.dumps({"confirmed": "the owner confirmed nothing started"}))
                self.store.conn.execute("UPDATE attention SET resolved = ? WHERE kind = 'deploy-ambiguous' AND "
                                        "subject = ? AND resolved IS NULL", (now_utc(), f"deploy run {row_id}"))
            if self.loop is not None:
                self.loop.forced = True
        self.wake()
        return None

    def update_pin_attempt(self, attempt_id, **fields):
        from .common import now_utc
        with self.lock:
            if not self.halted and self.store is not None:
                self.store.update("pin_attempts", attempt_id, updated=now_utc(), **fields)

    def close_pin_attempt(self, attempt_id, rule, deleted, why, keep_open=False, kind="pin"):
        """Record a delete of the attempt's rule. keep_open: a journaled process of it is still
        alive (a stop past its bound), so the attempt stays open, for the next start to wait for
        it and delete again. Halted, the store is frozen: the close goes to the halt journal, and
        the attempt the halt found open is marked there (halt_pins)."""
        from .common import now_utc
        with self.lock:
            if self.halted:
                attempt = self.halt_pins.get(attempt_id)
                if attempt is not None:
                    attempt["state"] = "open" if keep_open else "deleted" if deleted else "delete-failed"
                try:
                    self.journal.write("pin-closed", attempt=attempt_id, rule=rule, deleted=deleted, why=why,
                                       still_running=keep_open)
                except OSError as error:
                    log(f"halted: the halt journal couldn't be written for the {rule} close ({error})")
                return
            with self.store.transaction():
                state = "open" if keep_open else "deleted" if deleted else "delete-failed"
                self.store.update("pin_attempts", attempt_id, state=state,
                                  detail=None if deleted and not keep_open else why or "a process of it still ran",
                                  updated=now_utc())
                if kind == "pre-merge":
                    kind, subject = "pre-merge-worktree", f"the pre-merge check's worktree {rule}"
                    text = (f"{subject} may still be there ({why}). The controller retries removing it and starts "
                            "nothing new until it's gone.")
                else:
                    kind, subject = HOOK.text("cleanup-kind"), HOOK.text("cleanup-subject", rule=rule)
                    text = HOOK.text("cleanup-attention", rule=rule, why=why)
                if not deleted:
                    if not self.store.conn.execute("SELECT 1 FROM attention WHERE kind = ? AND "
                                                   "subject = ? AND resolved IS NULL", (kind, subject)).fetchone():
                        self.store.add_attention(kind=kind, subject=subject, text=text)
                else:
                    self.store.conn.execute("UPDATE attention SET resolved = ? WHERE kind = ? AND "
                                            "subject = ? AND resolved IS NULL", (now_utc(), kind, subject))
            if not deleted:
                self.sender_wakeup.set()  # once committed: its owner message goes now, not at the idle minute (#509)

    def cut_checks(self):
        """At a stop: cut pre-merge short. The live runner owns its group and its SIGTERM grace."""
        from . import premerge
        from .supervise import same_process_alive
        premerge.CUT.set()  # set first: a check between its steps stops at the next one
        journal = pin_module.PIN_JOURNAL
        for attempt in self.open_pin_attempts():
            if (attempt.get("kind") or "pin") != "pre-merge":
                continue
            with self.lock:
                planners = attempt["planners"] if self.halted else self.store.rows(
                    "pin_planners", "WHERE attempt_id = ? AND finished IS NULL", (attempt["id"],))
            current = journal is not None and journal.attempt == attempt["id"]
            for process in planners:
                if current and process.get("repo") in (premerge.CHECK_LABEL, premerge.CHECK_RETRY_LABEL):
                    continue  # the live check's runner sends SIGTERM and owns the grace for its group
                if same_process_alive(process["pid"], process["pid_start"]):
                    premerge.signal_process(process["pid"], signal.SIGTERM)
            log(f"stopping: the pre-merge check in {attempt['rule']} is cut short; it runs again after the start")

    def open_pin_attempts(self):
        """The pin attempts whose resource may be open: from the store, or while halted, those the
        halt found open and nothing has closed since."""
        with self.lock:
            if self.halted:
                return [dict(attempt) for attempt in self.halt_pins.values()
                        if attempt["state"] in ("open", "delete-failed")]
            if self.store is None:
                return []
            return self.store.rows("pin_attempts", "WHERE state IN ('open', 'delete-failed')")

    def stop_pin_cleanup(self):
        """At a stop: close each open attempt's resource and journal it, even with a step or the
        open still running past the bound (then the attention row and the log say so)."""
        from . import premerge
        from .pin import close_resource
        from .supervise import same_process_alive
        for attempt in self.open_pin_attempts():
            with self.lock:
                planners = attempt["planners"] if self.halted else self.store.rows(
                    "pin_planners", "WHERE attempt_id = ? AND finished IS NULL", (attempt["id"],))
            alive = [p for p in planners if same_process_alive(p["pid"], p["pid_start"])]
            kind = attempt.get("kind") or "pin"
            if kind == "pre-merge":
                # It had SIGTERM at the stop's start (cut_checks) and the bound since: no worktree is removed under it.
                for process in alive:
                    premerge.signal_process(process["pid"], signal.SIGKILL)
                deleted, why = premerge.close(attempt["rule"])
                subject = f"pre-merge check's worktree {attempt['rule']}"
            else:
                deleted, why = close_resource(attempt["rule"])
                subject = HOOK.text("cleanup-subject", rule=attempt["rule"])
            self.close_pin_attempt(attempt["id"], attempt["rule"], deleted, why, keep_open=bool(alive), kind=kind)
            log(f"at the stop, the {subject} was " + ("deleted" if deleted else
                f"NOT deleted ({why})") + (f", with {len(alive)} of its processes still running" if alive else ""))
            if alive and not self.halted:  # halted, the journal's still_running and the log say it
                with self.lock:
                    self.store.add_attention(
                        kind="pin-stopped", subject=f"rule {attempt['rule']}",
                        text=f"the controller stopped while a pin's process still ran (pids "
                             f"{', '.join(str(p['pid']) for p in alive)}); it deleted the {subject} anyway"
                             + ("" if deleted else f", and the delete failed: {why}")
                             + ". The attempt stays open: the next start waits for those processes and deletes the "
                               "rule again.")

    def loop_active(self):
        """Whether the loop acts now: enabled, and the switch names this controller's socket.
        Before the switch flips (the cutover's step 4) the controller only serves."""
        if not self.loop_enabled or self.loop is None or self.halted:
            return False
        if self.dry_run:
            return True
        try:
            named = controller_socket()
        except ControllerUnreachable as error:
            problem = str(error)
        else:
            problem = None if named and self.socket_path and os.path.realpath(named) == os.path.realpath(
                self.socket_path) else f"the switch names {named or 'no socket'}, not {self.socket_path}"
        if problem != self.switch_problem:
            log(f"the loop is idle: {problem}" if problem else "the switch names this controller: the loop acts")
            self.switch_problem = problem
        return problem is None

    def _invalidate_fold_locked(self):
        self._fold_state = None
        self._fold_numbered = None
        self._fold_last_id = 0
        self._fold_last_hash = None
        self._fold_store_uuid = None
        self._facts_cache_stat = None
        self._facts_cache_rev = None
        self._facts_cache_data = None

    def _ensure_fold_locked(self):
        if self.halted:
            raise HaltedRead(halt_lib.refusal(self.halted))
        if self.store is None:
            raise StoreError("the store is closed")
        store_uuid = getattr(self.store, "uuid", None)
        last_id = self.store.last_event_id()
        last_hash = self.store.event_hash(last_id)
        if (self._fold_state is not None
                and self._fold_store_uuid == store_uuid
                and self._fold_last_id == last_id
                and self._fold_last_hash == last_hash):
            return
        if (self._fold_state is not None
                and self._fold_store_uuid == store_uuid
                and last_id > self._fold_last_id
                and (self._fold_last_id == 0 or self.store.event_hash(self._fold_last_id) == self._fold_last_hash)):
            try:
                delta = self.store.events(after=self._fold_last_id)
                for event_id, event in delta:
                    self._fold_state.apply(event)
                    self._fold_numbered.append((event_id, event))
                self._fold_last_id = last_id
                self._fold_last_hash = last_hash
                return
            except Exception as error:
                log(f"fold cache catch-up failed, rebuilding: {error}")
                self._invalidate_fold_locked()
        numbered = self.store.events()
        state = FoldState()
        for _, event in numbered:
            state.apply(event)
        self._fold_state = state
        self._fold_numbered = numbered
        self._fold_last_id = last_id
        self._fold_last_hash = last_hash
        self._fold_store_uuid = store_uuid

    def _fold_state_snapshot_locked(self):
        self._ensure_fold_locked()
        items, aliases = self._fold_state.snapshot()
        return list(self._fold_numbered), items, aliases

    def fold_state_snapshot(self):
        """Consistent (numbered, items, aliases) aligned to the same last_event_id under self.lock."""
        with self.lock:
            return self._fold_state_snapshot_locked()

    def fold_snapshot(self):
        """Cached (items, aliases) aligned to the store's current last_event_id under self.lock."""
        with self.lock:
            self._ensure_fold_locked()
            return self._fold_state.snapshot()

    def items(self):
        """The item fold of the store: (items, aliases)."""
        return self.fold_snapshot()

    def current_approvals(self):
        with self.lock:
            if self.halted:
                return {}  # nothing merges while halted, and the store isn't read
            numbered, _, aliases = self._fold_state_snapshot_locked()
            approvals = self.store.approvals()
        return current_approvals(numbered, approvals, aliases)

    def ship_when_ready_flags(self):
        """ship_when_ready_flags over the store now; none while halted."""
        with self.lock:
            if self.halted:
                return {}
            numbered, _, aliases = self._fold_state_snapshot_locked()
            approvals = self.store.approvals()
        return ship_when_ready_flags(numbered, approvals, aliases)

    def caution_flags(self):
        """caution_flags over the store now; none while halted."""
        with self.lock:
            if self.halted:
                return {}
            numbered, items, aliases = self._fold_state_snapshot_locked()
        return caution_flags(numbered, items, aliases)

    def merge_holds(self):
        """ledger.merge_holds over the store now; none while halted, when nothing merges."""
        with self.lock:
            if self.halted:
                return {}
            numbered, items, aliases = self._fold_state_snapshot_locked()
        return merge_holds([{**event, "id": event_id} for event_id, event in numbered if event.get("kind") == "train"],
                           items, aliases)

    def lives(self):
        """{repo: the live commit in its last good status} for each repo that releases with its own command (#1591)."""
        found = {}
        for row in self.store_rows("repo_state", "WHERE answer IS NOT NULL"):
            live = json.loads(row["answer"]).get("live")
            if live and row["repo"] in self.releases:
                found[row["repo"]] = live
        return found

    def stacks(self, key=None, lowers=None):
        """What facts.STACKS says (#1607), from the store's meta. Nothing is read or saved while halted."""
        with self.lock:
            if self.halted or self.store is None:
                return {}
            if key is not None:
                self.store.save_stack(key, lowers)
            return self.store.stacks()

    def release_loop(self, release):
        """A repo's own thread (repo_release.RepoRelease.run)."""
        release.run()

    def last_event_id(self):
        with self.lock:
            if self.halted:
                return None
            return self.store.last_event_id()

    # --- waking -----------------------------------------------------------------

    def wake(self):
        self.wakeup.set()
        self.write_wakeup.set()
        self.sender_wakeup.set()
        if self.stopping.is_set():
            for release in self.releases.values():
                release.wakeup.set()
        with self.pass_condition:  # a passes op waiting sees a stop, which always wakes
            self.pass_condition.notify_all()

    def log(self, message):
        log(message)

    def add_timer(self, seconds, key=None, wake=True):
        """Wake the loop seconds from now, as well as on writes and the poll. One timer a key:
        a later one for the same key replaces it. The loop schedules its own (supervision,
        planner waits) with wake=False: it reads them when it next waits, and waking itself
        now would only spin it."""
        with self.lock:
            self.timers[key if key is not None else object()] = time.monotonic() + seconds
        if wake:
            self.wake()

    def next_wake(self):
        """Seconds until the poll or the earliest timer, in memory or in the store, whichever
        comes first."""
        now = time.monotonic()
        with self.lock:
            # A timer already past (a pass that outlasted it) means a pass now, not its loss: it's
            # dropped only once a wake has come for it (run_loop).
            soonest = min(self.timers.values(), default=now + self.poll_seconds)
        wait = max(0.0, min(self.poll_seconds, soonest - now))
        if self.loop_enabled and self.switch_problem is not None:
            wait = min(wait, SWITCH_CHECK_SECONDS)  # so the switch's flip is seen within seconds
        # The store's timers count only while the loop acts: one that's overdue with the loop off
        # (the switch off, unreadable, or naming another socket) would wake it every 50 ms and
        # never be used up. They're kept, and fire once the switch names this controller again.
        if (self.loop is not None and self.store is not None and self.loop_enabled and self.switch_problem is None
                and not self.halted):
            try:
                stored = self.loop.next_timer_seconds()
            except Exception:
                stored = None
            if stored is not None:
                wait = min(wait, stored + 0.05)
        return wait

    def run_loop(self):
        while not self.stopping.is_set():
            self.wakeup.wait(self.next_wake())
            self.wakeup.clear()
            self.wakes += 1
            with self.lock:
                now = time.monotonic()
                self.timers = {key: at for key, at in self.timers.items() if at > now}
            if self.stopping.is_set():
                break
            self.in_tick = True
            try:
                self.tick()
            except Exception:
                log(f"a wake failed:\n{traceback.format_exc()}")
            finally:
                self.in_tick = False
                with self.pass_condition:
                    self.ticks += 1
                    self.pass_condition.notify_all()

    def tick(self):
        if self.halted:
            self.halt_supervise()
            if not self.restart_if_quiet():
                self.write_health()  # the pending update's wait, for the running-code check
            return
        # Damage first: a bad row halts before anything reads or copies it.
        if self.check_store():
            return
        self.backup_if_due()  # after the checks passed, so a bad row never reaches a backup
        for hook in list(self.loop_hooks):
            hook(self)
        if self.check_store():
            return
        if self.restart_if_quiet():
            return
        if self.loop_active():
            self.passes += 1
            try:
                self.loop.tick()
            except sqlite3.DatabaseError as error:
                self.halt("the store failed a read or write", f"{type(error).__name__}: {error}")
                return
            if self.check_store():
                return
            self.poll_live_if_due(force=bool(self.loop.wave_closed))
        else:
            self.poll_live_if_due()
        self.write_health()

    def poll_live_if_due(self, force=False):
        """Refresh live-checkout behind-main status on a timer for local-deploy projects (#853)."""
        repo, checkout = local_checkout()
        if not repo or not checkout:
            return
        now = time.monotonic()
        if not force and self.live_checked_at > 0 and now - self.live_checked_at < self.live_poll_seconds:
            return
        with self.lock:
            running = bool(self.store_rows("deploy_runs", "WHERE state IN ('launching', 'running', 'ambiguous')"))
        if running:
            self.add_timer(self.live_poll_seconds, key="live-poll", wake=False)
            return
        status = read_live_status(repo, checkout, fetch=not self.dry_run)
        with self.lock:
            self.live_state = status
            self.live_checked_at = time.monotonic()
        self.add_timer(self.live_poll_seconds, key="live-poll", wake=False)

    # --- updating onto new code ------------------------------------------------------------

    def busy_reason(self):
        """Why a restart now would cut into work in hand, or None when the controller is quiet. Asked on the loop's
        thread between passes (restart_if_quiet), so no merge, pin or deploy launch of the loop is in flight then.
        Halted, nothing runs but the watch on the deploys the halt found and its notice to the owner, and the halt
        is stored, so only those count."""
        if self.halted:
            watched = [watch for watch in self.halt_runs.values() if not watch["done"]]
            if watched:
                return f"halted, and deploy run {watched[0]['id']} of {watched[0]['repo']} is still watched"
            if self.notice_thread is not None and self.notice_thread.is_alive():
                return "halted, and its notice to the owner is still being sent"
            live = [watch for watch in self.halt_writes.values() if not watch["done"]]
            if live:
                return f"halted, and production write {live[0]['id']} is still watched"
            return None
        write = self.writes.busy_reason()
        if write:
            return write
        runs = self.store_rows("deploy_runs", "WHERE state IN ('launching', 'running', 'ambiguous')")
        if runs:
            return f"deploy run {runs[0]['id']} of {runs[0]['repo']} is {runs[0]['state']}"
        if self.open_pin_attempts():
            return "a pin is in progress"
        if self.store_rows("outbox", "WHERE state = 'sending'"):
            return "a message is being sent"
        for release in self.releases.values():  # a call, never the release it's part of: that goes on without Maestro
            if release.calling:
                return f"{release.repo}'s release command is answering {release.calling}"
        numbered, items, aliases = self.fold_state_snapshot()
        trains = [event for _, event in numbered if event["kind"] == "train"]
        active = active_train(items, aliases, trains, {})
        return active_train_reason(active) if active else None

    def restart_if_quiet(self):
        """With an update pending and the controller quiet, stop as SIGTERM stops it (the same waits and cleanup),
        to exit 0 for launchd to start it on the new code. True when it is stopping for that. Busy, it looks again
        on the next wake, and at the latest in UPDATE_RECHECK_SECONDS."""
        if not self.update_pending or self.dry_run or self.stopping.is_set():
            return False
        why = self.busy_reason()
        if why != self.update_waiting:
            self.update_since = now_utc()
        if why:
            if why != self.update_waiting:
                log(f"an update is pending: the controller restarts on the new code once quiet; now {why}")
                self.update_waiting = why
            self.add_timer(UPDATE_RECHECK_SECONDS, key="update", wake=False)
            return False
        self.update_waiting = None
        self.write_health()  # quiet now: a check before the exit sees the update and the quiet, not the old wait
        log("restarting on the new code: an update was asked for, and the controller is quiet (no active train, no "
            "deploy run, pin or send in hand)" + (", halted (its halt is stored)" if self.halted else ""))
        self.stopping.set()
        self.wake()
        return True

    # --- the daily backup -----------------------------------------------------------------

    def backup_if_due(self, day=None):
        """Once a UTC day, copy the store to backups/train-<day>.db beside it with SQLite's online
        backup API (Store.backup_to), and keep the newest BACKUP_KEEP. Called only once the halt
        checks have passed. A failure is logged and tried again an hour later; the backups
        already taken are left alone. Returns the path written, or None."""
        if self.dry_run or self.halted or self.store is None:
            return None
        day = day or now_utc()[:10]
        if day == self.backup_day or time.monotonic() < self.backup_retry_at:
            return None
        directory = os.path.join(os.path.dirname(os.path.abspath(self.db)), BACKUP_DIR)
        path = os.path.join(directory, f"train-{day}.db")
        if os.path.exists(path):
            self.backup_day = day
            return None
        partial = path + ".partial"
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            with self.lock:
                self.store.backup_to(partial)
            os.replace(partial, path)
            halt_lib.fsync_dir(directory)
        except (StoreError, OSError) as error:
            log(f"the daily backup to {path} failed: {error}. The backups before it are kept; trying again in an hour")
            self.backup_retry_at = time.monotonic() + BACKUP_RETRY_SECONDS
            return None
        self.backup_day = day
        for old in sorted(name for name in os.listdir(directory) if BACKUP_NAME.fullmatch(name))[:-BACKUP_KEEP]:
            try:
                os.unlink(os.path.join(directory, old))
            except OSError as error:
                log(f"couldn't remove the old backup {old}: {error}")
        return path

    # --- halting (halt.py) --------------------------------------------------------------

    def check_store(self):
        """The halt checks due now: PRAGMA integrity_check every INTEGRITY_SECONDS, and the
        schema version, the rows and the wave history whenever events were added since the last
        look. True when they halted the controller."""
        if self.dry_run or self.store is None or self.halted:
            return bool(self.halted)
        every = env_seconds("TRAIN_INTEGRITY_SECONDS", halt_lib.INTEGRITY_SECONDS)
        integrity = self.integrity_at is None or time.monotonic() - self.integrity_at >= every
        with self.lock:
            try:
                last = self.store.last_event_id()
                if not integrity and last == self.checked_id:
                    return False
                problem = halt_lib.check_store(self.store, integrity=integrity)
            except sqlite3.DatabaseError as error:
                problem = ("the store failed a read", f"{type(error).__name__}: {error}")
                last = None
        if integrity:
            self.integrity_at = time.monotonic()
            self.add_timer(every, key="integrity", wake=False)
        if problem:
            self.halt(*problem)
            return True
        self.checked_id = last
        return False

    def halt(self, reason, record, since=None):
        """Freeze release state (halt.py has what halted means). Idempotent."""
        from .common import now_utc
        with self.lock, self.events_lock:
            if self.halted:
                return
            runs, pins, writes = [], {}, []
            known_uuid = getattr(self.store, "uuid", None)
            if self.store is not None:
                try:
                    runs = self.store.rows("deploy_runs", halt_lib.watched_runs_where())
                except Exception:
                    runs = []
                try:
                    # A pin in flight, or one an earlier crash left open: what a stop needs to close
                    # its resource, read before the store closes, since nothing reads it while halted.
                    pins = halt_lib.open_pins(self.store.conn)
                except Exception:
                    pins = {}
                try:
                    writes = halt_lib.open_writes(self.store.conn)
                except Exception:
                    writes = []
                try:
                    self.store.close()
                except Exception:
                    pass
                self.store = None
            else:
                runs = halt_lib.open_runs_readonly(self.db)
                pins = halt_lib.open_pins_readonly(self.db)
                writes = halt_lib.open_writes_readonly(self.db)
            self._invalidate_fold_locked()
            previous = halt_lib.read_health(self.db) or {}
            if previous.get("state") == "halted":
                # A restart into the same halt (the store still damaged) is that halt, not a new one:
                # same since, so no second journal entry and no second message to Maestro.
                since = since or previous.get("since")
                if not runs:
                    runs = [row for row in previous.get("runs") or [] if isinstance(row, dict)]
                if not pins:
                    # The pins it saved, as they stood (one closed since stays closed).
                    pins = {pin["id"]: pin for pin in previous.get("pins") or []
                            if isinstance(pin, dict) and pin.get("id") is not None and isinstance(pin.get("rule"), str)}
                # The production writes it watched (#185), as they stood: one that ended since stays done.
                saved = {watch["id"]: watch for watch in previous.get("writes") or []
                         if isinstance(watch, dict) and isinstance(watch.get("id"), int)
                         and isinstance(watch.get("log_path"), str)}
                writes = [dict(saved.get(row["id"], {}), **{k: v for k, v in row.items() if v is not None})
                          for row in writes] + [watch for wid, watch in saved.items()
                                                if wid not in {row["id"] for row in writes}]
            self.halt_writes = {row["id"]: {"id": row["id"], "log_path": row["log_path"], "pid": row.get("pid"),
                                            "pid_start": row.get("pid_start"), "done": bool(row.get("done"))}
                                for row in writes}
            self.halted = {"reason": reason, "record": record, "since": since or now_utc()}
            # The halt notice's key names the store: from the store as it closed, the file, or the
            # health.json before (halt_store_uuid), and health.json keeps it for a restart.
            self.halt_uuid = halt_lib.halt_store_uuid(self.db, known_uuid, previous)
            # Nothing is read and nothing is written: the store isn't trusted, and there's no
            # other copy. Each read and write refuses with the halt.
            ledger_module.set_event_source(self.halted_source)
            ledger_module.set_event_id_source(None)
            ledger_module.set_event_sink(self.halted_sink)
            merge_module.APPROVAL_CHECK = lambda key: False
            self.journal = halt_lib.Journal(self.db)
            journaled = self.journal.entries()
            again = any(entry.get("kind") == "halted" and entry.get("since") == self.halted["since"]
                        for _, entry in journaled)
            if not again:
                try:
                    self.journal.write("halted", **self.halted)
                except OSError as error:
                    log(f"halted: the halt journal couldn't be written ({error}); health.json still says it")
            self.halt_pins = pins
            self.halt_runs = {}
            for row in runs:
                watch = {key: row.get(key) for key in ("id", "wave", "pin_id", "repo", "sha", "log_path", "state",
                                                       "pid", "pid_start", "release_run_id", "deploy_run_id")}
                done = False
                for _, entry in journaled:
                    if entry.get("run") == watch["id"]:
                        for field in ("pid", "pid_start", "release_run_id", "deploy_run_id"):
                            if entry.get(field) is not None:
                                watch[field] = entry[field]
                        done = done or entry.get("kind") in ("exit", "gone")
                watch["done"] = done
                self.halt_runs[watch["id"]] = watch
                if not any(entry.get("run") == watch["id"] for _, entry in journaled):
                    try:
                        self.journal_run("watching", watch)
                    except OSError as error:
                        log(f"halted: the halt journal couldn't be written for deploy run {watch['id']} ({error})")
            self.health = None
            self.write_health()
        log(f"HALTED: {reason} (the record: {record}). Release writes are refused; see {halt_lib.health_path(self.db)}")
        self.notice_thread = threading.Thread(target=self.halt_notice, args=(dict(self.halted),), daemon=True)
        self.notice_thread.start()
        self.wake()

    def halted_source(self):
        raise HaltedRead(halt_lib.refusal(self.halted))

    def halted_sink(self, events, check, messages):
        raise OSError(halt_lib.refusal(self.halted))

    def journal_run(self, kind, watch, **fields):
        self.journal.write(kind, run=watch["id"], repo=watch["repo"], sha=watch["sha"], wave=watch.get("wave"),
                           pin_id=watch.get("pin_id"), log_path=watch["log_path"], pid=watch.get("pid"),
                           pid_start=watch.get("pid_start"), release_run_id=watch.get("release_run_id"),
                           deploy_run_id=watch.get("deploy_run_id"), **fields)

    def halt_supervise(self):
        """Supervision outside the database: each deploy that was running when the halt came is
        watched, and its receipt, run ids, exit status or disappearance go to the halt journal.
        What's watched moves on only once its journal write succeeded: a write that fails (a full
        disk, say) is logged and tried again on the next pass."""
        from .supervise import deploy_end, read_json, receipt_path, scan_log
        watching = False
        for watch in self.halt_runs.values():
            if watch["done"]:
                continue
            watching = True
            try:
                if watch.get("pid") is None:
                    receipt = read_json(receipt_path(watch))
                    if receipt and isinstance(receipt.get("pid"), int):
                        seen = dict(watch, pid=receipt["pid"], pid_start=receipt.get("start"))
                        self.journal_run("watching", seen)
                        watch.update(pid=seen["pid"], pid_start=seen["pid_start"])
                self.halt_run_ids(watch, scan_log)
                ended, alive = deploy_end(watch)
                # Gone only with no exit status, the deploy and its waiter dead, and a pid known
                # (with none yet, its receipt may still come).
                gone = ended is None and not alive and watch.get("pid") is not None
                if ended is not None:
                    # The log is whole once LOG.exit is written: a run id it names last still counts.
                    self.halt_run_ids(watch, scan_log)
                    self.journal_run("exit", watch, code=ended.get("code"))
                    watch["done"] = True
                    log(f"halted: deploy run {watch['id']} of {watch['repo']} exited {ended.get('code')}; journaled")
                elif gone:
                    self.journal_run("gone", watch)
                    watch["done"] = True
                    log(f"halted: deploy run {watch['id']} of {watch['repo']} is gone with no exit status; journaled")
            except OSError as error:
                log(f"halted: the halt journal couldn't be written for deploy run {watch['id']} ({error}); "
                    "trying again on the next pass")
        for watch in self.halt_writes.values():
            if watch["done"]:
                continue
            watching = True
            said = writes_lib.halted_watch(watch)
            if said:
                watch["done"] = True
                log(f"halted: production write {watch['id']} {said}; the first start after the halt records it from "
                    "its exit file")
        if (any(not watch["done"] for watch in (*self.halt_runs.values(), *self.halt_writes.values()))
                and watching):
            self.add_timer(env_seconds("TRAIN_LOOP_SUPERVISE_SECONDS", HEALTH_SUPERVISE_SECONDS), key="halt-supervise",
                           wake=False)
        self.write_health()

    def join_notice(self, timeout):
        """Wait (at most timeout seconds) for the halt's notice thread, which a stop ends between
        tries. True once none is running: nothing more of it writes the halt journal."""
        thread = self.notice_thread
        if thread is not None:
            thread.join(timeout)
        return thread is None or not thread.is_alive()

    def halt_run_ids(self, watch, scan_log):
        """Journal the run ids the deploy's log names, when they're new. A progress that gives no
        answer journals nothing, and the next pass asks again (#682)."""
        try:
            release, deploy = scan_log(watch["log_path"])
        except HookRefused as error:
            log(f"halted: deploy run {watch['id']}'s run ids couldn't be read: {error}")
            return
        if ((release and release != watch.get("release_run_id"))
                or (deploy and deploy != watch.get("deploy_run_id"))):
            seen = dict(watch, release_run_id=release or watch.get("release_run_id"),
                        deploy_run_id=deploy or watch.get("deploy_run_id"))
            self.journal_run("run-ids", seen)
            watch.update(release_run_id=seen["release_run_id"], deploy_run_id=seen["deploy_run_id"])

    def halt_notice(self, halted):
        """The owner's one notice of this halt, from the halt alone, through send_direct (maestro
        notify --to-owner --attention, no store). Its key names the halt, so Maestro queues it
        once; journaled once queued, so a restart doesn't ask again. Retried with backoff, but
        never after a refusal."""
        if any(entry.get("kind") == "notice" and entry.get("since") == halted["since"]
               for _, entry in self.journal.entries()):
            return
        text = halt_lib.notice_text(halted, self.journal.dir)
        key = sender_lib.halt_key(PROJECT.name, self.halt_uuid, halted["since"])
        for delay in (*halt_lib.NOTICE_BACKOFF_SECONDS, None):
            if self.stopping.is_set() or self.halted is None or self.halted["since"] != halted["since"]:
                return
            try:
                result = send_direct(text, key)
            except Exception as error:  # never the end of the notice: it's tried again after the backoff
                result = {"state": "failed", "reason": f"the send raised {type(error).__name__}: {error}"}
            if result["state"] == "delivered":
                self.journal.write("notice", since=halted["since"], key=key, delivery=result.get("delivery"))
                log(f"halted: the owner was told through Maestro (queue item {result.get('delivery')})")
                return
            if result["state"] == "refused":
                log(f"halted: Maestro refused the notice, so it isn't sent again: {result.get('reason')}; "
                    "health.json says it")
                return
            log(f"halted: telling the owner failed ({result['state']}): {result.get('reason')}")
            if delay is None or self.stopping.wait(delay):
                return

    def update_view(self):
        """The pending update for health.json, or None: {"asked", "busy" (what it waits on; None when quiet),
        "since" (when that began)}."""
        if not self.update_pending:
            return None
        return {"asked": self.update_asked, "busy": self.update_waiting, "since": self.update_since}

    def write_health(self):
        """health.json beside the store: the state, and while halted the reason, the record, since
        when and the runs watched; otherwise the attention lines and the sender's problem. Both
        carry the store's uuid, for a halt notice's key when the store can't be read, and this
        process's pid, the commit it started on (code) and its pending update (update_view), for
        a deploy's running-code check. Written only when it changes."""
        if self.dry_run:
            return
        if self.halted:
            data = {"state": "halted", **self.halted,
                    "runs": [{key: value for key, value in watch.items()} for watch in self.halt_runs.values()],
                    "pins": [dict(attempt) for attempt in self.halt_pins.values()],
                    "writes": [dict(watch) for watch in self.halt_writes.values()],
                    "journal": halt_lib.halt_dir(self.db), "store_uuid": self.halt_uuid}
        else:
            attention = [row["text"] for row in self.store_rows("attention", "WHERE resolved IS NULL")]
            data = {"state": "ok", "since": self.started, "attention": attention,
                    "sender": self.sender.problem if self.sender else None,
                    "store_uuid": getattr(self.store, "uuid", None)}
        data.update(pid=os.getpid(), code=self.code, update=self.update_view())
        if data == self.health:
            return
        try:
            halt_lib.write_health(self.db, data)
            self.health = data
        except OSError as error:
            log(f"could not write {halt_lib.health_path(self.db)}: {error}")

    # --- the sender (sender.py) ---------------------------------------------------------

    def sender_loop(self):
        """The sender's thread: delivers the outbox while the loop acts, never on the loop's thread."""
        while not self.stopping.is_set():
            wait = SENDER_IDLE_SECONDS
            try:
                # The loop off, or sending blocked: wait out the idle time or the cooldown, not an
                # overdue row (which would wake it at once, over and over). A write still wakes it.
                if (self.sender is not None and not self.halted and self.store is not None
                        and self.loop_active()):
                    blocked = self.sender.blocked_seconds(time.monotonic())
                    if blocked is not None:
                        wait = blocked
                    else:
                        due = self.sender.next_due_seconds()
                        if due is not None:
                            wait = min(wait, due + 0.05)
            except Exception:
                pass
            self.sender_wakeup.wait(wait)
            self.sender_wakeup.clear()
            if self.stopping.is_set():
                break
            if self.halted or self.sender is None or not self.loop_active():
                continue
            try:
                self.sender.pass_once(time.monotonic())
            except Exception:
                log(f"the sender failed:\n{traceback.format_exc()}")

    # --- the socket API ---------------------------------------------------------

    def answer(self, raw):
        """The answer to one request line, as a dict. Never raises."""
        try:
            request = json.loads(raw)
        except ValueError:
            return refusal("that request isn't JSON")
        if not isinstance(request, dict):
            return refusal("a request must be a JSON object")
        if request.get("v") != PROTOCOL:
            return refusal(f"this controller speaks protocol {PROTOCOL}, and the request says {request.get('v')!r}")
        op = {"approval-offers": self.op_approval_offers, "note": self.op_note, "events": self.op_events,
              "snapshot": self.op_snapshot, "outbox-active": self.op_outbox_active,
              "ping": self.op_ping, "passes": self.op_passes,
              "rerun": self.op_rerun, "abandon": self.op_abandon, "confirm-deploy": self.op_confirm_deploy,
              "refresh": self.op_refresh, "update": self.op_update,
              "ship-when-ready": self.op_ship_when_ready, "caution": self.op_caution, "hold": self.op_hold, "try-again": self.op_try_again, "pushed": self.op_pushed, "write-propose": self.op_write_propose,
              "write-withdraw": self.op_write_withdraw, "writes": self.op_writes,
              "why-save": self.op_why_save, "why-saved": self.op_why_saved}.get(request.get("op"))
        if op is None:
            return refusal(f"unknown op {request.get('op')!r}")
        try:
            return op(request)
        except Exception as error:
            log(f"op {request.get('op')} failed:\n{traceback.format_exc()}")
            return refusal(f"the controller failed on this request ({type(error).__name__}). Check train board to see "
                           "whether it was recorded. The details are in the controller's log.", 1)

    def op_ping(self, request):
        return {"ok": True, "protocol": PROTOCOL, "last_id": self.last_event_id(),
                "loop_passes": self.passes, "loop_wakes": self.wakes, "loop_ticks": self.ticks, "halted": self.halted,
                "features": FEATURES}

    def op_passes(self, request):
        """Report only: answers once a pass of the loop ends after the first `after` (fields.after, a count of ended
        passes as this answer's loop_ticks gives it), or the controller is stopping, or PASSES_WAIT_SECONDS go by,
        with ping's counters. It holds no controller lock while it waits and changes nothing: whoever asks (a test,
        say) learns of the loop's next pass without asking over and over."""
        after = (request.get("fields") or {}).get("after", -1)
        if isinstance(after, bool) or not isinstance(after, int):
            return refusal("passes takes fields.after, a whole number of ended passes")
        deadline = time.monotonic() + PASSES_WAIT_SECONDS
        with self.pass_condition:
            while self.ticks <= after and not self.stopping.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.pass_condition.wait(left)
            ticks = self.ticks
        return {"ok": True, "loop_ticks": ticks, "loop_passes": self.passes, "loop_wakes": self.wakes,
                "stopping": self.stopping.is_set()}

    def op_approval_offers(self, request):
        """A read-only projection for initiatives. No marks, owner key, PR bodies or per-PR GitHub reads."""
        with self.lock:
            if self.halted:
                return dict(refusal(halt_lib.refusal(self.halted), HALTED_EXIT), halted=self.halted)
            page = read_page_data(fold_snapshot=self._fold_state_snapshot_locked())
            approved = self.current_approvals()
        snapshot = page["snapshot"]
        at = parse_ts((snapshot or {}).get("as_of"))
        if snapshot_failure(snapshot):
            at = None
        items = {}
        for key, record in page["items"].items():
            if not is_pr_item(key):
                continue
            row = page["rows"].get(key) or {}
            if record.get("state") == "merged" or is_finished(record, key) or parse_ts(row.get("merged_at")):
                # Approval is settled even while deployment status is unknown.
                items[key] = {"finished": True, "can_approve": False}
                continue
            head = row.get("head_oid")
            if (not isinstance(head, str) or not FULL_SHA.fullmatch(head)
                    or row.get("github") not in ("open", "closed-unmerged", "merged", "merged-undeployed", "deployed")
                    or (row["github"] == "open" and not isinstance(row.get("is_draft"), bool))):
                continue
            push = page["pushes"].get(key)
            if push and push["head"] != head:
                pushed_at = parse_ts(push.get("ts"))
                if not at or not pushed_at or pushed_at >= at:
                    continue
            last = parse_ts(record.get("last_ts"))
            if at and last and last > at and record.get("head") and record["head"] != head:
                continue
            offer, why = approve_offer(record, row, page["items"], approved, page["reviews"])
            items[key] = {"head": head, "can_approve": why is None and offer == head}
        return {"ok": True, "halted": None, "ts": iso(page["now"]), "items": items,
                "facts_age_s": max(0, int((page["now"] - at).total_seconds())) if at else None,
                "expires_at": iso(at + timedelta(seconds=2 * self.poll_seconds)) if at else None}

    def op_events(self, request):
        with self.events_lock:
            if self.halted:
                # Nothing to read: the damaged store isn't read, and there's no other copy. halted
                # tells the client this is the halt (train events exits HALTED_EXIT), not "no events".
                return dict(refusal(halt_lib.refusal(self.halted), HALTED_EXIT), halted=self.halted)
            return {"ok": True, "lines": self.store.committed_lines()}

    def _read_facts_snapshot_locked(self):
        """Return (facts_rev, facts_data) from facts-latest.json on disk, caching SHA-256 and parsed JSON
        against (inode, mtime_ns, size) so independent publishers (loop, run_facts, train facts --json)
        and controller restarts share one collision-free freshness token."""
        path = facts_snapshot_path()
        try:
            st = os.stat(path)
        except OSError:
            self._facts_cache_stat = None
            self._facts_cache_rev = None
            self._facts_cache_data = None
            return None, None
        stat_key = (st.st_ino, st.st_mtime_ns, st.st_size)
        if stat_key == self._facts_cache_stat and self._facts_cache_rev is not None:
            return self._facts_cache_rev, self._facts_cache_data
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError:
            self._facts_cache_stat = None
            self._facts_cache_rev = None
            self._facts_cache_data = None
            return None, None
        rev = hashlib.sha256(raw).hexdigest()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = None
        if not isinstance(parsed, dict):
            parsed = None
        self._facts_cache_stat = stat_key
        self._facts_cache_rev = rev
        self._facts_cache_data = parsed
        return rev, parsed

    def op_snapshot(self, request):
        """Unified cached read op: board (canonical all=True), optional events delta/reset, optional
        items/trains, disk-derived facts_rev/facts, and distinct moving_wave / active_wave projections."""
        req_uuid = request.get("store_uuid")
        since_id = request.get("since_event_id")
        since_hash = request.get("since_event_hash")
        since_facts_rev = request.get("since_facts_rev")
        include_events = bool(request.get("include_events", False))
        include_facts = bool(request.get("include_facts", False))
        include_items = bool(request.get("include_items", False))

        if req_uuid is not None and not isinstance(req_uuid, str):
            return refusal("snapshot store_uuid must be a string or null")
        if since_id is not None and (isinstance(since_id, bool) or not isinstance(since_id, int) or since_id < 0):
            return refusal("snapshot since_event_id must be a non-negative integer or null")
        if since_hash is not None and not isinstance(since_hash, str):
            return refusal("snapshot since_event_hash must be a string or null")
        if since_facts_rev is not None and not isinstance(since_facts_rev, str):
            return refusal("snapshot since_facts_rev must be a string or null")

        with self.lock:
            if self.halted:
                return dict(refusal(halt_lib.refusal(self.halted), HALTED_EXIT), halted=self.halted)
            self._ensure_fold_locked()
            store_uuid = self._fold_store_uuid
            last_id = self._fold_last_id
            last_hash = self._fold_last_hash
            # Snapshot the event list under self.lock so a concurrent commit cannot append beyond last_id.
            numbered = list(self._fold_numbered)
            items, aliases = self._fold_state.snapshot()
            facts_rev, facts_data = self._read_facts_snapshot_locked()

            cursor_valid = False
            if req_uuid == store_uuid and since_id is not None:
                if since_id == 0:
                    cursor_valid = not since_hash
                elif since_id <= last_id:
                    expected_hash = last_hash if since_id == last_id else self.store.event_hash(since_id)
                    cursor_valid = expected_hash is not None and since_hash == expected_hash

            events_unchanged = cursor_valid and (since_id == last_id)
            approvals_rows = self.store.approvals() if not events_unchanged else None

        events_reset = not cursor_valid
        facts_unchanged = (since_facts_rev == facts_rev)

        reply = {
            "ok": True,
            "store_uuid": store_uuid,
            "last_event_id": last_id,
            "last_event_hash": last_hash,
            "events_unchanged": events_unchanged,
            "events_reset": events_reset,
            "facts_rev": facts_rev,
            "facts_unchanged": facts_unchanged,
            "merge_only_repos": sorted(MERGE_ONLY_REPOS),
            "live": self.lives(),
        }

        trains = None
        if not events_unchanged:
            trains = [event for _id, event in numbered if event.get("kind") != "item"]
            reply["board"] = board_items(items, aliases, True)
            reply["aliases"] = aliases
            reply["moving_wave"] = compute_moving_wave(items, aliases, trains)
            reply["approvals"] = current_approvals(numbered, approvals_rows, aliases)
            if include_items:
                reply["items"] = items
                reply["trains"] = trains
            if include_events:
                if events_reset:
                    reply["events"] = [event for _id, event in numbered]
                else:
                    reply["events_delta"] = [event for event_id, event in numbered if event_id > since_id]

        if not events_unchanged or not facts_unchanged:
            if trains is None:
                trains = [event for _id, event in numbered if event.get("kind") != "item"]
            statuses = {
                row["item"]: row.get("github")
                for row in (facts_data or {}).get("items") or []
                if isinstance(row, dict) and isinstance(row.get("item"), str)
            }
            reply["active_wave"] = active_train(items, aliases, trains, statuses)

        if include_facts and not facts_unchanged:
            reply["facts"] = facts_data

        return reply

    def op_outbox_active(self, request):
        """Read-only check for an active worker-facing skipped_conflict outbox row, replacing direct
        sqlite3 mode=ro queries against train.db."""
        item = request.get("item")
        head_oid = request.get("head_oid")
        if not isinstance(item, str) or not item:
            return refusal("outbox-active needs a non-empty item")
        if head_oid is not None and not isinstance(head_oid, str):
            return refusal("outbox-active head_oid must be a string or null")
        with self.lock:
            if self.halted:
                return dict(refusal(halt_lib.refusal(self.halted), HALTED_EXIT), halted=self.halted)
            head_like = f"conflict:{item}:{head_oid}:%" if head_oid else None
            row = self.store.conn.execute(
                "SELECT 1 FROM outbox WHERE audience = 'worker' AND item = ? AND notice_kind = 'skipped_conflict' "
                "AND (state IN ('pending', 'sending') OR (state = 'failed' AND next_try IS NOT NULL) "
                "OR (state = 'sent' AND (? IS NOT NULL AND dedupe LIKE ?))) LIMIT 1",
                (item, head_like, head_like),
            ).fetchone()
            return {"ok": True, "active": row is not None}

    def op_note(self, request):
        """train note, as it writes the ledger today, through the store. With if_absent (the
        PR-create hook) it writes only when the ledger has never seen the item and the note
        wouldn't absorb a bare item past pr-open, in the same transaction as the check. With
        if_state (train reconcile) it writes only while the item is still in the state reconcile
        read it in, the same way: a drop or a deployed since reconcile read the ledger stands.
        if_merged, from a client on older code, is if_state merged."""
        fields = request.get("fields")
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        if not isinstance(fields, dict):
            return refusal("a note needs its fields")
        unknown = sorted(set(fields) - set(NOTE_FIELDS))
        if unknown:
            return refusal(f"a note has no field {unknown[0]!r}")
        for name in NOTE_FIELDS:
            value = fields.get(name)
            if name == "after":
                if value is not None and (not isinstance(value, list) or not all(isinstance(v, str) for v in value)):
                    return refusal("after must be a list of items")
            elif value is not None and not isinstance(value, str):
                return refusal(f"{name} must be a string")
        if not isinstance(fields.get("item"), str) or not isinstance(fields.get("state"), str):
            return refusal("a note needs an item and a state")
        if fields.get("worktree") is not None and fields["worktree"].strip() and not os.path.isabs(fields["worktree"]):
            # The client resolves it in its own cwd; resolved here it would name the controller's.
            return refusal("worktree must be an absolute path")
        args = types.SimpleNamespace(**{name: fields.get(name) for name in NOTE_FIELDS})
        if args.by is None:
            args.by = "worker"
        try:
            event = build_event(args, resolve=False)
        except UsageError as error:
            return refusal(str(error))
        if event["state"] == "ready":
            # The owner's approval comes from the owner API, which writes it with its approvals
            # row. A ready over the socket would be a ready with no approval: never.
            return refusal(ready_refusal())
        if_absent = request.get("if_absent") is True
        building_only = request.get("absorb_building_only") is True
        # if_state (train reconcile, #157): write only while the item is still in the state reconcile
        # read it in. if_merged is the same check for merged, from a client on older code.
        if_state = request.get("if_state")
        if if_state is not None and not (isinstance(if_state, str) and if_state):
            return refusal("if_state must be a state")
        if if_state is None and request.get("if_merged") is True:
            if_state = "merged"
        with self.lock:
            if if_state is not None:
                items, aliases = self.items()
                state = (items.get(aliases.get(event["item"], event["item"])) or {}).get("state")
                if state != if_state:
                    return {"ok": True, "written": False,
                            "why": f"{event['item']} is {state or 'not in the ledger'} now, not {if_state}; wrote nothing"}
            items_now, aliases_now = self.items()
            problem = alias_finish_problem(items_now, aliases_now, event)
            if problem:
                return refusal(problem)
            if if_absent:
                why = absent_problem(items_now, event, aliases_now)
                if why:
                    return {"ok": True, "written": False, "why": why}
            if building_only:
                why = held_absorb_problem(items_now, event)
                if why:
                    return {"ok": True, "written": False, "why": why}
            kept = kept_state_text(items_now, aliases_now, event)
            if kept:
                event = {key: value for key, value in event.items() if key != "state"}
            try:
                ids = self.commit(ledger_module.issue_worktree_handoff(items_now, event))
            except StoreError as error:
                return refusal(str(error))
        reply = {"ok": True, "written": True, "id": ids[-1], "line": event_line(event) + "\n"}
        return dict(reply, kept=kept) if kept else reply

    def op_pushed(self, request):
        """The push hook's note of a worker's new head (#371): a row for the one open PR item at the worktree, with no
        state and only the pushed head. The fold reads neither, so the item's state, its approved head and its
        approval stay as they are (current_approval_rows follows the last event that set state); #369's trigger sees
        the head differ from the facts snapshot's and reads GitHub. No open PR item there, or two, writes nothing."""
        fields = request.get("fields")
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        if not isinstance(fields, dict) or not isinstance(fields.get("worktree"), str) \
                or not os.path.isabs(fields["worktree"]) or not FULL_SHA.fullmatch(str(fields.get("head"))):
            return refusal("a push needs its worktree (an absolute path) and its head (a full SHA)")
        with self.lock:
            items, _ = self.items()
            target = normalize_path(fields["worktree"])
            keys = [key for key, record in items.items()
                    if is_pr_item(key) and record.get("state") not in ("merged", "deployed", "dropped")
                    and record.get("worktree") and normalize_path(record["worktree"]) == target]
            if len(keys) != 1:
                return {"ok": True, "written": False,
                        "why": f"{len(keys)} open PR items at {fields['worktree']}; wrote nothing"}
            try:
                ids = self.commit([{"ts": now_utc(), "kind": "item", "item": keys[0], "head": fields["head"],
                                    "by": "worker"}])
            except StoreError as error:
                return refusal(str(error))
        return {"ok": True, "written": True, "id": ids[0], "item": keys[0]}

    def op_rerun(self, request):
        """train rerun (rerun.py): drop the failed wave that holds the train and request a deploy of
        the repo it failed in, carrying the commit that failed, as one transaction. The ledger's
        checks run under the lock; GitHub (main's head, and train why on a second rerun) is read
        outside it, as the owner API's Request deploy reads it, and the write goes ahead only if no
        event landed meanwhile. It writes nothing else but what train why read (save_why, #713), kept even
        when the rerun is then refused: no approval, no pin, no deploy."""
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        try:
            req = rerun_lib.rerun_request(request.get("fields"))
        except UsageError as error:
            return refusal(f"{error}. No rerun was recorded.")
        verdicts = {}
        for _ in range(rerun_lib.RERUN_TRIES):
            try:
                with self.lock:
                    before = self.last_event_id()
                    plan = rerun_lib.plan_rerun(req)
                if plan["needs"] == "flake":
                    rerun_lib.judge_flake(plan, verdicts, None if req.dry_run else self.save_why)
                out = {"members": {}, "production": {}, "github_calls": 0, "errors": []}
                if plan.get("live_update"):
                    _, checkout = local_checkout(req.repo)
                    if not checkout:
                        raise UsageError(f"{req.repo} has no local live checkout configured")
                    why = check_refusal(checkout, target_sha=plan["sha"])
                    if why:
                        raise UsageError(why)
                    if not on_origin_main(checkout, plan["sha"]):
                        raise UsageError(f"{short_sha(plan['sha'])} is not on origin/main in {checkout}")
                    out["members"] = {req.repo: []}
                    started = build_train_event("merge", wave=1, phase="started", items=[], requested=True,
                                                repos=[req.repo], reason=plan["reason"],
                                                shas={req.repo: plan["sha"]}, live_update=True)
                    finished = build_train_event("merge", wave=1, phase="finished", items=[], merged=[], skipped=[], blocked=[])
                    pin_event = build_train_event("pin", wave=1, clean=True, pins={req.repo: plan["sha"]},
                                                  members={req.repo: []}, problems=[])
                    new_events = [started, finished, pin_event]
                else:
                    started, finished = pin_module.plan_request([req.repo], plan["reason"], out, abandoning=req.wave,
                                                                shas={req.repo: plan["sha"]})
                    new_events = [started, finished]
                abandon = build_train_event("abandon", wave=req.wave, reason=plan["reason"],
                                            rerun={"repo": req.repo, "sha": plan["sha"], "run": plan["run"],
                                                   "count": plan["count"] + 1, "by": req.by})
            except UsageError as error:
                return refusal(f"{error}. No rerun was recorded.")
            reply = {"ok": True, "dry_run": req.dry_run, "wave": req.wave, "repo": req.repo, "sha": plan["sha"],
                     "run": plan["run"], "count": plan["count"] + 1, "members": out["members"],
                     "left": plan["left"], "line": rerun_lib.rerun_line(plan, out, req.dry_run)}
            with self.lock:
                if self.last_event_id() != before:
                    continue  # read it all again: what the checks and the members rest on may have moved
                try:
                    # Again under the lock that writes: nothing moved, so this is the plan read above.
                    if rerun_lib.plan_rerun(req) != plan:
                        continue
                except UsageError as error:
                    return refusal(f"{error}. No rerun was recorded.")
                if req.dry_run:
                    return dict(reply, written=False)
                if self.stopping.is_set():
                    return refusal("the controller is stopping. No rerun was recorded.")
                try:
                    # The abandon first: the requested wave starts once the failed one is closed.
                    ids = self.commit([abandon, *new_events])
                except StoreError as error:
                    return refusal(f"{error}. No rerun was recorded.")
            return dict(reply, written=True, ids=ids)
        return refusal("the ledger kept changing while GitHub was read, so the rerun wasn't recorded. Try again.")

    def op_abandon(self, request):
        """train abandon (pin.cmd_abandon) with the switch on: drop the wave that holds the train, whatever
        its status, by who asked (owner, or maestro for Trakker's train repair, #213), but never while one of
        its deploy runs is launching, running or ambiguous (unsettled_run_refusal): nothing would settle it
        once the wave is gone, and it would hold its repo. One event, checked and written under the lock, as
        train abandon writes it with the switch off. The page's Abandon is its own route
        (ControllerPage.abandon), which drops only a failed wave."""
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        try:
            wave, reason, by, dry_run = pin_module.abandon_request(request.get("fields"))
        except UsageError as error:
            return refusal(f"{error}. Nothing was recorded.")
        with self.lock:
            try:
                event, active = plan_abandon(wave, reason, by)
            except UsageError as error:
                return refusal(f"{error}. Nothing was recorded.")
            unsettled = self.store_rows("deploy_runs", "WHERE wave = ? AND state IN ('launching', 'running', "
                                                       "'ambiguous')", (wave,))
            if unsettled:
                return refusal(f"{unsettled_run_refusal(wave, unsettled[-1])} Nothing was recorded.")
            current = wave_state(read_train_events()[1])
            if current and current["wave"] == wave:
                merging = ui_publish.merging_journals(state_dir(), wave, current.get("instance", 1))
                if merging:
                    return refusal(f"{merging_ui_publish_refusal(wave, merging[-1])} Nothing was recorded.")
            reply = {"ok": True, "dry_run": dry_run, "wave": wave, "reason": event["reason"], "by": by,
                     "open": active["open"], "line": pin_module.abandon_line(wave, event["reason"], dry_run)}
            if dry_run:
                return dict(reply, written=False, recorded=0)
            if self.stopping.is_set():
                return refusal("the controller is stopping. Nothing was recorded.")
            try:
                ids = self.commit([event])
            except StoreError as error:
                return refusal(f"{error}. Nothing was recorded.")
        return dict(reply, written=True, recorded=1, id=ids[0])

    def op_confirm_deploy(self, request):
        """train confirm-deploy (owner_ops.py): the owner's Confirm that an ambiguous deploy run started
        nothing, through confirm_deploy_run, which holds every check under the controller's lock."""
        fields = request.get("fields")
        if not isinstance(fields, dict) or sorted(set(fields) - {"run", "by"}):
            return refusal("a confirm-deploy takes run and by, nothing else. Nothing was recorded.")
        run, by = fields.get("run"), fields.get("by") or "owner"
        if not isinstance(run, int) or isinstance(run, bool) or not owner_ops.RUN_ID.fullmatch(str(run)):
            return refusal("run must be a deploy run number. Nothing was recorded.")
        problem = owner_ops.by_problem(by)
        if problem:
            return refusal(f"{problem}. Nothing was recorded.")
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        rows = self.store_rows("deploy_runs", "WHERE id = ?", (run,))
        problem = self.confirm_deploy_run(run)
        if problem:
            return refusal(f"{problem}. Nothing was recorded.")
        repo = rows[0]["repo"]
        log(f"deploy run {run} of {repo} confirmed as nothing started (by {by})")
        return {"ok": True, "run": run, "repo": repo, "by": by,
                "line": f"Confirmed: deploy run {run} of {repo} started nothing. The controller deploys {repo} again."}

    def pin_retry_enabled(self):
        return not self.stopping.is_set() and not self.dry_run and self.loop_active()

    def retry_pin(self, wave, pin):
        """Queue a fresh check for this unclean pin only. The loop owns the actual attempt."""
        if (not isinstance(wave, str) or not re.fullmatch(WAVE_NUMBER, wave)
                or not isinstance(pin, str) or not PIN_ID.fullmatch(pin)):
            return "bad", "Give the wave number and current pin id."
        with self.lock:
            if not self.pin_retry_enabled():
                return "refused", "The release loop is not active."
            numbered, items, aliases = self._fold_state_snapshot_locked()
            trains = [event for _, event in numbered if event["kind"] == "train"]
            active = active_train(items, aliases, trains, {})
            if (not active or active["wave"] != int(wave) or active.get("pin_id") != pin
                    or active["status"] not in ("merged", "deploying")):
                return "refused", "That unclean pin is no longer current. Read the wave again."
            event_id = self.store.conn.execute(
                "SELECT MAX(id) FROM events WHERE kind = 'train' AND event = 'pin'").fetchone()[0]
            if self.loop.retry_pin == event_id:
                return "already", f"Retry already queued for wave {wave}, pin {pin}."
            self.loop.retry_pin = event_id
            self.wake()
        return "ok", f"Retry queued for wave {wave}, pin {pin}. All normal checks still apply."

    def op_refresh(self, request):
        """Refresh GitHub facts, or explicitly request a check of one unclean pin."""
        fields = request.get("fields")
        if not isinstance(fields, dict) or set(fields) - {"by", "soon", "retry_pin"}:
            return refusal("a refresh takes by and either soon or retry_pin.")
        by = fields.get("by") or "owner"
        soon = fields.get("soon", False)
        if not isinstance(soon, bool):
            return refusal("refresh soon must be true or false.")
        problem = owner_ops.by_problem(by)
        if problem:
            return refusal(f"{problem}.")
        if "retry_pin" in fields:
            target = fields["retry_pin"]
            if soon or not isinstance(target, list) or len(target) != 2:
                return refusal("A pin retry takes a wave and pin without --soon.")
            kind, text = self.retry_pin(*target)
            if kind not in ("ok", "already"):
                return refusal(text)
            return {"ok": True, "by": by, "line": text}
        if self.page is None:
            return refusal("this controller serves no owner API, so it has no refresh.")
        if soon:
            if not self.page.refresh_soon(after_running=True):
                return refusal("The controller is stopping.")
            return {"ok": True, "by": by, "line": "GitHub facts refresh requested. It runs when the rate limit allows."}
        kind, text = self.page.refresh()
        if kind != "ok":
            return refusal(text)
        return {"ok": True, "by": by, "line": "Reading GitHub's facts now. The snapshot updates when that finishes."}

    def op_ship_when_ready(self, request):
        """train ship-when-ready (#130): the owner's ship when ready, on his word through Maestro. It writes one
        ship_when_ready event, and nothing else: the loop writes his approval once the PR is ready
        (Loop.fire_ship_when_ready). A --cancel after that also writes a pr-open by the owner, which voids the
        approval as any later state does. Never a merge, a deploy or anything past the controller's own steps."""
        fields = request.get("fields")
        if not isinstance(fields, dict) or sorted(set(fields) - {"item", "cancel", "by"}):
            return refusal("a ship-when-ready takes item, cancel and by, nothing else. Nothing was recorded.")
        item, cancel = fields.get("item"), fields.get("cancel", False)
        if fields.get("by") != "maestro":
            return refusal("by must be maestro: ship when ready is the owner's word through Maestro. Nothing was recorded.")
        if not isinstance(cancel, bool):
            return refusal("cancel must be true or false. Nothing was recorded.")
        if not isinstance(item, str):
            return refusal("a ship-when-ready needs an item. Nothing was recorded.")
        try:
            validate_item(item)
        except UsageError as error:
            return refusal(f"{error}. Nothing was recorded.")
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        with self.lock:
            items, aliases = self.items()
            key = aliases.get(item, item)
            record = items.get(key)
            if record is None:
                return refusal(f"{item} isn't in the ledger, so there is nothing to ship. Nothing was recorded.")
            state = record.get("state")
            if state in ALIAS_FINISH_STATES:
                return refusal(f"{key} is {state} already, so ship when ready has nothing to "
                               f"{'cancel' if cancel else 'do'}. Nothing was recorded.")
            flag = self.ship_when_ready_flags().get(key)
            events = [build_train_event("ship_when_ready", by=SHIP_WHEN_READY_BY, item=key, set=not cancel)]
            if not cancel:
                if flag is not None and not flag["fired"]:
                    return {"ok": True, "written": False, "item": key, "set": True,
                            "line": f"{key} is already marked ship when ready, since {flag['at']}. Nothing was written."}
                if key in self.current_approvals():
                    return refusal(f"{key} is already approved, so there is nothing to wait for. Nothing was recorded.")
                line = f"{key} ships when ready: the controller approves it for the owner once it's open, mergeable and passing."
            elif flag is None:
                return refusal(f"{key} isn't marked ship when ready, so there is nothing to cancel. Nothing was recorded.")
            elif flag["fired"]:
                # Its approval is written: a pr-open by the owner voids it, as any later state does.
                args = types.SimpleNamespace(item=key, state="pr-open", by="owner", note="ship when ready cancelled",
                                             worktree=None, session=None, head=None, if_record=None, after=None, eta=None)
                events.append(build_event(args, resolve=False))
                line = f"Cancelled ship when ready for {key}: its approval is void and it's back to pr-open."
            else:
                line = f"Cancelled ship when ready for {key}. It waits for the owner's Approve."
            if self.stopping.is_set():
                return refusal("the controller is stopping. Nothing was recorded.")
            try:
                ids = self.commit(events)
            except StoreError as error:
                return refusal(f"{error}. Nothing was recorded.")
        log(f"ship when ready {'cancelled' if cancel else 'set'} for {key}"
            + (" (its approval voided)" if cancel and flag["fired"] else ""))
        return {"ok": True, "written": True, "ids": ids, "item": key, "set": not cancel,
                "voided": bool(cancel and flag["fired"]), "line": line}

    def op_caution(self, request):
        """train caution (#258): Trakker's caution on a PR's merge, on its own judgment, shown beside the PR's Approve
        on the Maestro page. A reason sets it, a null reason clears it: one caution event, and nothing else. Advice
        only: it never approves, holds, merges or blocks anything, and the owner can still approve."""
        fields = request.get("fields")
        if not isinstance(fields, dict) or sorted(set(fields) - {"item", "reason", "by"}) or "reason" not in fields:
            return refusal("a caution takes item, reason (null to clear) and by, nothing else. Nothing was recorded.")
        item, reason = fields.get("item"), fields["reason"]
        if fields.get("by") != CAUTION_BY:
            return refusal(f"by must be {CAUTION_BY}: a caution is Trakker's advice. Nothing was recorded.")
        if not isinstance(item, str):
            return refusal("a caution needs an item. Nothing was recorded.")
        try:
            validate_item(item)
        except UsageError as error:
            return refusal(f"{error}. Nothing was recorded.")
        if reason is not None:
            problem = caution_reason_problem(reason)
            if problem:
                return refusal(f"{problem}. Nothing was recorded.")
            reason = " ".join(reason.split())
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        with self.lock:
            items, aliases = self.items()
            key = aliases.get(item, item)
            record = items.get(key)
            if record is None:
                return refusal(f"{item} isn't in the ledger, so there is no merge to caution. Nothing was recorded.")
            state = record.get("state")
            if state in ALIAS_FINISH_STATES:
                return refusal(f"{key} is {state} already, so a caution has nothing to warn about. Nothing was recorded.")
            flag = self.caution_flags().get(key)
            if reason is None and flag is None:
                return refusal(f"{key} has no caution, so there is nothing to clear. Nothing was recorded.")
            if reason is not None and flag is not None and flag["reason"] == reason:
                return {"ok": True, "written": False, "item": key, "reason": reason,
                        "line": f"{key} already carries that caution, since {flag['at']}. Nothing was written."}
            if self.stopping.is_set():
                return refusal("the controller is stopping. Nothing was recorded.")
            try:
                ids = self.commit([build_train_event("caution", by=CAUTION_BY, item=key, reason=reason)])
            except StoreError as error:
                return refusal(f"{error}. Nothing was recorded.")
        log(f"caution {'cleared' if reason is None else 'set'} for {key}")
        line = (f"Cleared the caution on {key}." if reason is None else
                f"Cautioned {key}: the page shows \"{reason}\" beside its Approve. The owner can still approve it.")
        return {"ok": True, "written": True, "ids": ids, "item": key, "reason": reason, "line": line}

    def op_hold(self, request):
        """train hold (#505): Trakker's hold on an approved PR's merge, or its lift, on its own judgment: one merge-hold
        event, and nothing else. It only ever stops a merge. The approval stays, so a lift lets the PR go on."""
        fields = request.get("fields")
        if not isinstance(fields, dict) or set(fields) != {"item", "hold", "reason", "by"}:
            return refusal("a hold takes item, hold (true, or false to lift), reason and by, nothing else. Nothing was recorded.")
        item, hold, reason = fields["item"], fields["hold"], fields["reason"]
        if fields["by"] != HOLD_BY:
            return refusal(f"by must be {HOLD_BY}: a hold is Trakker's. Nothing was recorded.")
        if not isinstance(item, str) or not isinstance(hold, bool):
            return refusal("a hold needs an item, and hold true or false. Nothing was recorded.")
        problem = caution_reason_problem(reason, "hold" if hold else "lift")
        try:
            validate_item(item)
        except UsageError as error:
            problem = str(error)
        if problem:
            return refusal(f"{problem}. Nothing was recorded.")
        reason = " ".join(reason.split())
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        return self.merge_hold(item, hold, reason, HOLD_BY)

    def merge_hold(self, item, hold, reason, by):
        """Record a hold on a PR's merge, or its lift, by Trakker (HOLD_BY) or the owner. Each lifts and replaces its own;
        the owner's stands until the owner lifts it."""
        messages = []
        with self.lock:  # start_merge's too, so a merge has either started, and is refused here, or will see this hold
            items, aliases = self.items()
            key = aliases.get(item, item)
            state = (items.get(key) or {}).get("state")
            standing = self.merge_holds().get(key)
            if not hold and standing is None:
                return refusal(f"{key} has no hold, so there is nothing to lift. Nothing was recorded.")
            if standing is not None and standing["by"] == "owner" and by != "owner":
                return refusal(f"{key} is held by the owner ({standing['reason']}), so only they can lift or replace that. "
                               "Nothing was recorded.")
            if hold:
                if state in ALIAS_FINISH_STATES:
                    return refusal(f"{key} is {state} already, so it's too late to hold its merge. Nothing was recorded.")
                rows = (self._read_facts_snapshot_locked()[1] or {}).get("items") or []
                status = github_closed(next((row for row in rows if row.get("item") == key), None))
                if status:  # merged or closed by hand, which the ledger doesn't show
                    return refusal(f"GitHub reads {key} as {status} already, so it's too late to hold its merge. "
                                   "Nothing was recorded.")
                if key in merge_module.MERGING:
                    return refusal(f"{key}'s merge has already started, so it's too late to hold it. Nothing was recorded.")
                if standing is not None and standing["reason"] == reason and standing["by"] == by:
                    return {"ok": True, "written": False, "item": key, "hold": True, "reason": reason,
                            "line": f"{key} is already held for that, since {standing['at']}. Nothing was written."}
                if key not in self.current_approvals():
                    return refusal(f"{key} has no current owner approval, so there is no merge to hold: caution it "
                                   "instead. Nothing was recorded.")
            if self.stopping.is_set():
                return refusal("the controller is stopping. Nothing was recorded.")
            event = build_train_event("merge-hold", by=by, item=key, hold=hold, reason=reason)
            if by == "owner":
                was = f", in place of {whose_hold(standing)}: {standing['reason']}" if standing else ""
                messages = [{"session": None, "item": key, "text": f"{key}: the owner held its merge: {reason}{was}"}]
            if hold and event["ts"] <= items[key].get("finished_ts", ""):
                return refusal(f"{key} was reopened only just now: run this again. Nothing was recorded.")  # merge_holds
            try:
                ids = self.commit([event], messages=messages)
            except StoreError as error:
                return refusal(f"{error}. Nothing was recorded.")
        log(f"merge hold {'set' if hold else 'lifted'} for {key}")
        line = (f"Held {key}: it stays approved, and won't merge until you lift the hold or the owner taps Merge anyway. "
                f"The page shows \"{reason}\"." if hold else f"Lifted the hold on {key}. If it's still approved, it goes on.")
        return {"ok": True, "written": True, "ids": ids, "item": key, "hold": hold, "reason": reason, "line": line}

    def op_try_again(self, request):
        """Trakker's Try again (#1591), in a repo that releases with its own command: of the PR that failed to merge
        ({repo, pr}), or of the latest deploy ({repo, sha}). It's Trakker's whoever sends it: the owner's is on the page."""
        fields = request.get("fields")
        if (not isinstance(fields, dict) or set(fields) not in ({"repo", "pr"}, {"repo", "sha"})
                or not isinstance(fields["repo"], str) or type(fields.get("pr", 1)) is not int
                or not isinstance(fields.get("sha", ""), str)):
            return refusal("a try again takes a repo, and its pr or the sha of its deploy. Nothing was recorded.")
        kind, text = self.try_again(fields["repo"], fields.get("pr"), fields.get("sha"), CAUTION_BY)
        return {"ok": True, "line": text} if kind == "ok" else refusal(text)

    def try_again(self, repo, pr, sha, by):
        return self.ask_release(repo, lambda release: release.retry_merge(pr, by) if sha is None
                                else release.retry_deploy(sha, by))

    def ask_release(self, repo, ask):
        """(kind, text) of what a person asked of a repo's release command. Saved here, and sent by the repo's thread."""
        release = self.releases.get(repo)
        if release is None:
            return "bad", f"{repo!r} doesn't release with its own command. Nothing was recorded."
        if self.stopping.is_set():
            return "refused", "the controller is stopping. Nothing was recorded."
        try:
            return "ok", ask(release)
        except (UsageError, StoreError) as error:
            return "stale" if isinstance(error, Stale) else "refused", f"{error}. Nothing was recorded."

    def op_write_propose(self, request):
        """train write propose (writes.py): a worker's proposal of a production write, through `maestro propose-write`.
        Its files are read and sealed here; the owner approves it on the page, and only there."""
        fields = request.get("fields")
        if not isinstance(fields, dict):
            return refusal("a write proposal takes its fields. Nothing was recorded.")
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        try:
            answer = self.writes.propose(fields)
        except writes_lib.ProposalRefused as error:
            return refusal(f"{error}. Nothing was recorded.")
        except StoreError as error:
            return refusal(f"{error}. Nothing was recorded.")
        if not answer["already"]:
            log(f"production write {answer['id']} proposed by {fields.get('proposer_name') or fields.get('proposer')}")
        line = (f"Write {answer['id']} is already proposed, with the same command and files: it waits for the owner's "
                "Approve on the Maestro page." if answer["already"] else
                f"Proposed write {answer['id']}. The owner reads the exact command on the Maestro page and approves or "
                "rejects it there; you'll hear how it ends.")
        if not answer["already"] and answer.get("series"):
            line += f" It runs its command once for each of its {answer['series']} files, in order."
        if not answer["already"] and answer.get("start_at"):
            until = f", and expires if it hasn't started by {answer['end_at']}" if answer.get("end_at") else ""
            line += f" Approved early, it waits until {answer['start_at']}{until}."
        return {"ok": True, **answer, "line": line}

    def op_write_withdraw(self, request):
        """train write withdraw: the proposer takes back its own write, before it runs."""
        fields = request.get("fields")
        if not isinstance(fields, dict) or sorted(set(fields) - {"id", "proposer"}):
            return refusal("a write withdraw takes id and proposer, nothing else. Nothing was recorded.")
        write_id, proposer = fields.get("id"), fields.get("proposer")
        if not isinstance(write_id, int) or isinstance(write_id, bool) or not isinstance(proposer, str) or not proposer:
            return refusal("a write withdraw needs the write's number and its proposer. Nothing was recorded.")
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        try:
            problem, row = self.writes.withdraw(write_id, proposer)
        except StoreError as error:
            return refusal(f"{error}. Nothing was recorded.")
        if problem:
            return refusal(f"{problem}. Nothing was recorded.")
        return {"ok": True, "id": write_id, "state": row["state"], "line": f"Withdrew write {write_id}. Nothing ran."}

    def op_writes(self, request):
        """train write list|show: the writes, or one in full."""
        fields = request.get("fields")
        if not isinstance(fields, dict) or sorted(set(fields) - {"id"}):
            return refusal("writes takes an id, or nothing.")
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        write_id = fields.get("id")
        if write_id is not None:
            if not isinstance(write_id, int) or isinstance(write_id, bool):
                return refusal("id must be a write's number.")
            row = self.writes.row(write_id)
            if row is None:
                return refusal(f"there is no write {write_id}")
            return {"ok": True, "write": self.writes.view(row)}
        return {"ok": True, "writes": [self.writes.view(row, full=False) for row in self.writes.rows()]}

    def save_why(self, record):
        """Keep what train why read of a judged run (#713): the one write of it, the why-save op's and op_rerun's own.
        Raises StoreError."""
        with self.lock:
            self.store.save_why(record)

    def op_why_save(self, request):
        """train why, once its verdict is out: what it read of each failed job. No event, and nothing the loop acts on."""
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        problem = evidence_lib.record_problem(request.get("fields"))
        if problem:
            return refusal(f"{problem}. Nothing was recorded.")
        try:
            self.save_why(request["fields"])
        except (StoreError, sqlite3.Error) as error:  # rolled back either way
            return refusal(f"{error}. Nothing was recorded.")
        return {"ok": True}

    def op_why_saved(self, request):
        """train why-saved: the kept jobs of a run, a repo or the whole train, a page at a time. after in the answer is
        the row to go on from, or None at the end."""
        if self.halted:
            return refusal(halt_lib.refusal(self.halted))
        try:
            repo, run, attempt, after = evidence_lib.saved_request(request.get("fields"))
        except UsageError as error:
            return refusal(str(error))
        wanted = [(name, value) for name, value in (("repo", repo), ("run_id", run), ("attempt", attempt))
                  if value is not None]
        where = "".join(f" AND {name} = ?" for name, _ in wanted)
        with self.lock:
            rows = self.store.rows("why_jobs", f"WHERE id > ?{where}", (after, *(value for _, value in wanted)),
                                   limit=evidence_lib.SAVED_PAGE + 1)
        page = rows[:evidence_lib.SAVED_PAGE]
        return {"ok": True, "jobs": [evidence_lib.saved_view(row) for row in page],
                "after": page[-1]["id"] if len(rows) > len(page) else None}

    def op_update(self, request):
        """train controller update: restart on the checkout's code once quiet (restart_if_quiet). It records the
        update pending and answers at once; the restart comes on the loop's thread. Taken while halted too: a
        halted controller may restart, as its halt is stored."""
        first = not self.update_pending
        self.update_pending = True  # recorded before anything that could fail
        if first:
            self.update_asked = self.update_since = now_utc()
        try:
            why = self.busy_reason()
        except Exception as error:  # the loop says what it waits on, on its next pass
            why = None
            log(f"an update was asked for; what it waits on can't be read now ({error})")
        if first:
            log("an update was asked for: the controller restarts on the new code once quiet" + (f"; now {why}" if why else ""))
            self.update_waiting = why
        self.wake()
        return {"ok": True, "pending": True,
                "line": "The controller restarts on the new code once quiet" + (f": now {why}." if why else ", now.")}


# --- the socket ----------------------------------------------------------------

class SocketServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The two controller sockets' server. Its serve loop waits on the socket and on a wake pipe that shutdown writes,
    so a stop ends it at once instead of at its next poll."""
    daemon_threads = False
    block_on_close = True  # server_close waits for the requests in hand

    def __init__(self, *args, **kwargs):
        self._wake_read, self._wake_write = os.pipe()
        os.set_blocking(self._wake_read, False)
        self._stop_asked = False
        self._served = threading.Event()
        self._served.set()  # not serving: a shutdown before serve_forever returns at once
        self._serve_lock = threading.Lock()  # a shutdown and the serve loop's start, one at a time
        super().__init__(*args, **kwargs)

    def serve_forever(self, poll_interval=None):
        """Accepts and answers until shutdown. poll_interval is ignored: nothing here polls. After a shutdown that
        came first, it returns at once, touching nothing server_close may already have closed."""
        with self._serve_lock:
            if self._stop_asked:
                return
            self._served.clear()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self, selectors.EVENT_READ)
                selector.register(self._wake_read, selectors.EVENT_READ)
                while not self._stop_asked:
                    ready = selector.select()
                    if self._stop_asked:
                        break
                    for key, _ in ready:
                        if key.fileobj is self:
                            self._handle_request_noblock()
                        else:
                            try:
                                os.read(self._wake_read, 4096)
                            except BlockingIOError:
                                pass
                    self.service_actions()
        finally:
            self._served.set()

    def shutdown(self):
        """Ends serve_forever, and returns once it has: it wakes the loop through the pipe. A serve_forever that hasn't
        started yet won't."""
        with self._serve_lock:
            self._stop_asked = True
            try:
                os.write(self._wake_write, b"x")
            except OSError:
                pass
        self._served.wait()

    def server_close(self):
        super().server_close()
        for fd in (self._wake_read, self._wake_write):
            try:
                os.close(fd)
            except OSError:
                pass

    def take_queued(self):
        """After shutdown(): a client that connected before the stop is a request in hand too, even
        when serve_forever hadn't accepted it yet. Each one still queued is accepted and answered, so
        server_close waits for it instead of dropping it. Once the queue is empty it returns."""
        self.socket.setblocking(False)
        while True:
            try:
                request, address = self.get_request()
            except OSError:  # BlockingIOError: nothing left queued
                return
            request.setblocking(True)  # the handler sets its own timeout
            self.process_request(request, address)


def make_socket_handler(controller):
    class Handler(socketserver.StreamRequestHandler):
        timeout = SOCKET_REQUEST_TIMEOUT

        def handle(self):
            try:
                raw = self.rfile.readline(MAX_REQUEST + 1)
            except OSError:  # a timeout included
                return
            if not raw:
                return
            if len(raw) > MAX_REQUEST:
                reply = refusal(f"a request must be at most {MAX_REQUEST} bytes")
            elif not raw.endswith(b"\n"):
                reply = refusal("a request is one line, ending in a newline")
            else:
                reply = controller.answer(raw.decode("utf-8", errors="replace"))
            try:
                data = (json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8")
                if ("lines" in reply or "events" in reply or "board" in reply) and len(data) > 65536:
                    # On macOS an 8 KiB Unix socket buffer makes sendall poll and
                    # reacquire the GIL hundreds of times for a busy train's history.
                    try:
                        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, EVENTS_SEND_BUFFER)
                    except OSError:
                        pass  # A smaller system limit still permits the reply.
                self.wfile.write(data)
                self.wfile.flush()
            except OSError:
                pass

    return Handler


def socket_answers(path):
    """True when something accepts connections at path."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1)
    try:
        probe.connect(path)
        return True
    except OSError:
        return False
    finally:
        probe.close()


def bind_socket(path, handler):
    """A SocketServer on a new socket at path, mode 0600 from the moment it exists: it's
    bound under umask 0177, so there's no window where it's wider. A dead socket left at
    path by a controller that didn't stop cleanly is removed first; anything else there is
    refused. Call it before starting threads, as the umask is the process's."""
    if len(path.encode("utf-8")) > MAX_SOCKET_PATH:
        raise ControllerError(f"the socket path {path} is longer than the {MAX_SOCKET_PATH} bytes a Unix socket takes")
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    if os.path.lexists(path):
        if not stat.S_ISSOCK(os.lstat(path).st_mode):
            raise ControllerError(f"{path} exists and isn't a socket, so the controller won't replace it")
        if socket_answers(path):
            raise ControllerError(f"another controller answers at {path}")
        os.unlink(path)
    old = os.umask(0o177)
    try:
        server = SocketServer(path, handler)
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    info = os.lstat(path)
    server.identity = (info.st_dev, info.st_ino)
    return server


def remove_socket(path, identity):
    """Remove the socket at path when it's still the one this controller bound."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if (info.st_dev, info.st_ino) == identity:
        os.unlink(path)


# --- the owner API's actions ---------------------------------------------------

WAVE_NUMBER = r"[1-9][0-9]{0,8}"


class ControllerPage(ReleaseServer):
    """What the owner API (owner_api.OwnerApi) reads and does, in the controller. Reads come from
    the store, and so do the "already approved" checks (the approvals table). Writes are calls into
    the controller."""

    def __init__(self, controller, owner, schedule=refresh_timer):
        super().__init__(owner, schedule)
        self.controller = controller
        self.api = OwnerApi(self)

    def api_routes(self):
        """The owner API's routes; while halted every write answers 409 naming the record."""
        routes = self.api.routes()
        if not self.controller.halted:
            return routes
        refused = lambda payload=None: (409, {"ok": False, "error": halt_lib.refusal(self.controller.halted)})  # noqa: E731
        return {name: (method, refused if method == "POST" else handler) for name, (method, handler) in routes.items()}

    def halted_state(self):
        return dict(self.controller.halted) if self.controller.halted else None

    def page_data(self):
        self.controller.page_read_at = time.monotonic()
        with self.controller.lock:  # the fold and the approvals from one moment
            page = read_page_data(fold_snapshot=self.controller._fold_state_snapshot_locked())
            page["pin_retry_enabled"] = self.controller.pin_retry_enabled()
            page["approved"] = self.controller.current_approvals()
            page["ship_when_ready"] = self.controller.ship_when_ready_flags()
            page["caution"] = self.controller.caution_flags()
            page["holds"] = self.controller.merge_holds()
            page["releases"] = [release.shown(page["items"], page["approved"]) for release in self.controller.releases.values()]
        return page

    def problems(self):
        halted = self.controller.halted
        if halted:
            return [f"HALTED since {halted['since']}: {halted['reason']} (the record: {halted['record']}). Every release "
                    "read and write is refused, and nothing of the train is shown until it's repaired. A running deploy is "
                    f"still watched, into {halt_lib.halt_dir(self.controller.db)}. Nothing repairs itself: repair or "
                    "restore the store, stop the controller, run train halt replay, then train halt clear."]
        problems = [f"No merge, pin or deploy starts: {problem}" for problem in self.controller.repo_problems or ()]
        sender = self.controller.sender
        if sender is not None and sender.problem:
            problems.append(f"Messages aren't going out: {sender.problem}")
        # A row dropped unsent because its PR moved past it (sender.DROPPED) isn't undeliverable.
        stuck = self.controller.store_rows("outbox", "WHERE state = 'failed' AND next_try IS NULL AND "
                                                     "substr(coalesce(error, ''), 1, ?) != ?",
                                           (len(sender_lib.DROPPED), sender_lib.DROPPED))
        for row in stuck[-5:]:
            problems.append(f"Undeliverable after {row['attempts']} attempts, to "
                            f"{row['recipient'] or 'the owner'}: {row['text'][:200]} ({row['error']})")
        return problems

    def approve(self, item, head, seen):
        """Write the owner's ready and its approvals row together. The checks before the
        GitHub read spare it; the ones that count run again under the controller's lock."""
        try:
            validate_item(item)
        except UsageError as error:
            return "bad", str(error)
        if not is_pr_item(item):
            return "bad", f"{item} has no PR, so there is nothing to approve"
        if not FULL_SHA.fullmatch(head):
            return "bad", "that isn't a full head SHA"
        with self.approve_lock:
            answer = self.approval_refusal(item, head, seen)
            if answer:
                return answer
            # A short timeout: this read is under approve_lock, so a slow GitHub holds up every other Approve.
            gh = GitHub(timeout=APPROVE_GH_TIMEOUT)
            key = self.controller.items()[1].get(item, item)
            pr = read_pr(gh, key, "state,isDraft,headRefOid")
            if pr is None:
                return "unavailable", f"could not read {key} on GitHub, so nothing was written: " + "; ".join(gh.errors)
            # GitHub contradicting the facts the page drew its offer from is stale, not a refusal of the
            # owner's choice: read the facts again (refresh_soon) and write nothing. The page sends the same
            # approval again once they're read, and these checks are its guard then too (#183).
            stale = None
            if pr.get("state") != "OPEN":
                stale = f"{key} reads {pr.get('state')} on GitHub, not open."
            elif pr.get("isDraft"):
                stale = f"{key} is a draft on GitHub."
            elif pr.get("headRefOid") != head:
                stale = (f"{key} moved: the page showed {short_sha(head)}, the PR is at "
                         f"{short_sha(pr.get('headRefOid'))}.")
            if stale:
                self.refresh_soon()
                return "stale", f"{stale} Nothing was recorded. Reading GitHub's facts again."
            with self.controller.lock:
                # train note's check under the ledger lock (approval_problem), under the controller's.
                items, aliases = self.controller.items()
                key = aliases.get(item, item)
                approved = self.controller.current_approvals()
                if key in approved:
                    return "already", already_text(key, approved[key])
                problem = approval_problem(items, aliases, {"item": key}, seen)
                if problem:
                    return "refused", problem
                record = items[key]
                problem = review_problem(record, read_reviews())  # one may have been requested during the GitHub read
                if problem:
                    return "refused", f"{key} can't be approved now: {problem}. Nothing was recorded."
                # An approval over Trakker's caution (#258) is recorded with it: its ready's note and its notice.
                caution = self.controller.caution_flags().get(key)
                args = types.SimpleNamespace(item=key, state="ready", head=head, by="owner", if_record=seen,
                                             worktree=record.get("worktree"), session=record.get("session"),
                                             after=None, eta=None, note=caution_words(caution) if caution else None)
                try:
                    event = build_event(args, resolve=False)
                except UsageError as error:
                    return "refused", str(error)
                try:
                    # Maestro hears of it (#159): one owner notice labelled approved, naming the PR and its head, in
                    # the approval's own transaction, so a crash can neither lose it nor send it twice. Every project
                    # sends it: it's the owner's own act, so owner_notices doesn't gate it.
                    self.controller.commit([event], approval={"item": key, "head": head, "mark": seen, "by": "owner",
                                                              "source": "page", "ts": event["ts"]},
                                           messages=[{"session": None, "item": key, "notice_kind": "approved",
                                                      "text": f"{key} approved at {short_sha(head)}"
                                                              + (f", {caution_words(caution)}" if caution else "")}])
                except StoreError as error:
                    return "refused", f"{error}. Nothing was recorded."
        if moved(repo_of(key)):
            return "ok", f"Approved {key} at {short_sha(head)}. Its repo's own release command takes it from here."
        return "ok", (f"Approved {key} at {short_sha(head)}. The captain merges and deploys it, in its next train or "
                      "in a wave of its repo still waiting to deploy.")

    def lift_hold(self, item, hold_id):
        """The owner's Merge anyway (#505): lift that hold, by its event's id. It approves nothing: the approval already
        there lets the PR go on. Trakker hears of it."""
        with self.controller.lock:
            key = self.controller.items()[1].get(item, item)
            hold = self.controller.merge_holds().get(key)
            if hold is None:
                return "already", f"{key} has no hold now."
            if hold["id"] != hold_id:
                return "refused", f"{key}'s hold changed since the page showed it. It now says: {hold['reason']}. Nothing was recorded."
            try:
                self.controller.commit(
                    [build_train_event("merge-hold", by="owner", item=key, hold=False, reason="merge anyway, on the Maestro page")],
                    messages=[{"session": None, "item": key, "notice_kind": "hold_lifted",
                               "text": f"{key}: the owner lifted {whose_hold(hold)} (merge anyway). It was: {hold['reason']}"}])
            except StoreError as error:
                return "refused", f"{error}. Nothing was recorded."
            approved = key in self.controller.current_approvals()
        return "ok", f"Lifted the hold on {key}. " + ("It's approved, so it goes on to merge." if approved else
                                                      "It has no current approval, so it still waits for yours.")

    def hold(self, item, reason):
        """The owner's Hold on a PR (#1591)."""
        if self.controller.halted:
            return "refused", halt_lib.refusal(self.controller.halted)
        reply = self.controller.merge_hold(item, True, " ".join(reason.split()), "owner")
        if not reply["ok"]:
            return "refused", reply["error"]
        return "ok" if reply["written"] else "already", f"{reply['item']} is held. It stays approved, and won't merge until you lift the hold."

    def try_again(self, repo, pr, sha):
        return self.controller.try_again(repo, pr, sha, "owner")

    def release_deploy(self, repo, sha):
        """The owner's Request deploy in a repo that releases with its own command, of main as the page showed it."""
        answer = self.controller.ask_release(repo, lambda release: release.request_deploy(sha))
        if answer[0] == "stale":
            self.refresh_soon()
        return answer

    def hold_deploys(self, repo, on):
        return self.controller.ask_release(repo, lambda release: release.set_hold(on))

    def approval_refusal(self, item, head, seen):
        """The checks before an approval, read from the store, with "already
        approved" read from the approvals table. (kind, text) to answer with, or None."""
        with self.controller.lock:
            fold_snapshot = self.controller._fold_state_snapshot_locked()
            _numbered, items, aliases = fold_snapshot
            approved = self.controller.current_approvals()
        key = aliases.get(item, item)
        record = items.get(key)
        if record is None:
            return "refused", f"{key} isn't in the ledger, so a worker has to note it first"
        state = record.get("state")
        if key in approved:
            return "already", already_text(key, approved[key])
        if state not in APPROVABLE_STATES:
            return "refused", f"{key} is {state} in the ledger, so it can't be approved. Refresh the page."
        if not record.get("worktree"):
            return "refused", f"{key} has no worktree recorded, so a merge would block it. Its worker has to note one."
        if seen != approval_mark(items, key):
            return "refused", (f"{key} changed since the page showed it. Nothing was recorded. Refresh the page and "
                               "read it again.")
        hold = absorb_hold(items, key)
        if hold:
            return "refused", f"{hold_text(key, hold)}. Nothing was recorded."
        # The page's own offer, from the facts snapshot it draws Approve from: what isn't
        # offered (a draft, closed, not in the snapshot yet) isn't approved behind its back.
        page = read_page_data(fold_snapshot=fold_snapshot)
        offered, why = approve_offer(record, page["rows"].get(key), items, approved, page["reviews"])
        if offered is None:
            return "refused", f"{key} can't be approved now: {why}. Nothing was recorded."
        if offered != head:
            return "refused", (f"{key} moved: the page showed {short_sha(head)}, the facts say {short_sha(offered)}. "
                               "Nothing was recorded. Refresh the page and read it again.")
        return None

    def _local_wave_pins(self, state):
        """[(repo, pin_sha), ...] for local-deploy repos in this wave's pin (prioritising the held repo)."""
        pin = (state or {}).get("pin")
        pins = (pin or {}).get("pins") or {}
        if not isinstance(pins, dict):
            return []
        hold = current_hold(state)
        repos = [hold["repo"]] if hold and hold.get("repo") in pins else list(pins)
        out = []
        for repo in repos:
            pin_sha = pins.get(repo)
            if isinstance(pin_sha, str) and FULL_SHA.fullmatch(pin_sha) and local_checkout(repo)[1]:
                out.append((repo, pin_sha))
        return out

    def _check_local_pins(self, local_pins):
        """Run local_pin_refusal outside the controller lock; refresh live_state and return the first refusal."""
        for repo, pin_sha in local_pins:
            refusal = local_pin_refusal(repo, target_sha=pin_sha)
            if refusal:
                if hasattr(self.controller, "poll_live_if_due"):
                    self.controller.poll_live_if_due(force=True)
                return refusal
        return None

    def override(self, wave, pin, reason, *, window_only=False):
        """The owner's override of the hook's hold, checked and written under the controller's lock:
        train override's checks, then the page's own offer (override_offer, or window_only_hold_offer
        when confirmed from the live-update banner), so it records only what the page and the owner
        API's state offer."""
        if not re.fullmatch(WAVE_NUMBER, wave):
            return "bad", "that isn't a wave number"
        if not PIN_ID.fullmatch(pin):
            return "bad", "that isn't a pin id"
        local_pins = []
        try:
            with self.controller.lock:
                before = self.controller.last_event_id()
                event, _, already = plan_override(int(wave), pin, reason, "owner")
                if not already:
                    page = read_page_data(fold_snapshot=self.controller._fold_state_snapshot_locked())
                    if window_only:
                        offered, why = window_only_hold_offer(page["state"], page["active"], page=page)
                        if not offered:
                            return "refused", f"wave {wave} can't Deploy now: {why}. Nothing was recorded."
                    else:
                        offered, why = override_offer(page["state"], page["active"])
                        if not offered:
                            return "refused", f"wave {wave} can't be overridden now: {why}. Nothing was recorded."
                    train_tok = train_token(page["trains"])
                    local_pins = self._local_wave_pins(page["state"])
                    if not local_pins:
                        self.controller.commit([event], ride_along=("deploy_overridden", {
                            "wave": int(wave), "pin": pin, "train": train_tok,
                        }))
            if not already and local_pins:
                refusal = self._check_local_pins(local_pins)
                if refusal:
                    return "refused", f"{refusal}. Nothing was recorded."
                with self.controller.lock:
                    if self.controller.last_event_id() != before:
                        return "refused", "The ledger changed while checking the checkout, so nothing was recorded. Try again."
                    self.controller.commit([event], ride_along=("deploy_overridden", {
                        "wave": int(wave), "pin": pin, "train": train_tok,
                    }))
        except (UsageError, StoreError) as error:
            return "refused", str(error)
        if already:
            return "already", f"The override for wave {wave}, pin {pin}, was already recorded. Nothing was written."
        return "ok", HOOK.text("override-recorded", wave=wave, pin=pin)

    def deploy_now(self, wave, pin):
        """Deploy now: train deploy-now's checks, then the page's own offer (deploy_now_offer),
        under the controller's lock."""
        if not re.fullmatch(WAVE_NUMBER, wave):
            return "bad", "that isn't a wave number"
        if not PIN_ID.fullmatch(pin):
            return "bad", "that isn't a pin id"
        local_pins = []
        try:
            with self.controller.lock:
                before = self.controller.last_event_id()
                event, _, already = plan_deploy_now(int(wave), pin, "owner")
                if not already:
                    page = read_page_data(fold_snapshot=self.controller._fold_state_snapshot_locked())
                    offered, why = deploy_now_offer(page["state"], page["active"])
                    if not offered:
                        return "refused", f"wave {wave} can't Deploy now: {why}. Nothing was recorded."
                    train_tok = train_token(page["trains"])
                    local_pins = self._local_wave_pins(page["state"])
                    if not local_pins:
                        self.controller.commit([event], ride_along=("deploy_now", {
                            "wave": int(wave), "pin": pin, "train": train_tok,
                        }))
            if not already and local_pins:
                refusal = self._check_local_pins(local_pins)
                if refusal:
                    return "refused", f"{refusal}. Nothing was recorded."
                with self.controller.lock:
                    if self.controller.last_event_id() != before:
                        return "refused", "The ledger changed while checking the checkout, so nothing was recorded. Try again."
                    self.controller.commit([event], ride_along=("deploy_now", {
                        "wave": int(wave), "pin": pin, "train": train_tok,
                    }))
        except (UsageError, StoreError) as error:
            return "refused", str(error)
        if already:
            return "already", f"Deploy now for wave {wave}, pin {pin}, was already recorded. Nothing was written."
        return "ok", HOOK.text("deploy-now-recorded", wave=wave, pin=pin)

    def publish_consent(self, wave, repo, sha):
        """Record explicit owner consent to publish a UI release for exact (wave, repo, full sha)."""
        if not re.fullmatch(WAVE_NUMBER, wave):
            return "bad", "that isn't a wave number"
        try:
            with self.controller.lock:
                event, already = plan_publish_consent(int(wave), repo, sha, "owner")
                if not already:
                    self.controller.commit([event])
        except (UsageError, StoreError) as error:
            return "refused", str(error)
        if already:
            return "already", f"Publish release consent for wave {wave} ({repo} {short_sha(sha)}) was already recorded."
        return "ok", f"Publish release consent recorded for wave {wave} ({repo} {short_sha(sha)})."

    def abandon(self, wave, reason, token):
        """Abandon: train abandon's event for the failed wave that holds the train, and only
        the train the page showed (token, train_token): wave numbers come round again."""
        if not re.fullmatch(WAVE_NUMBER, wave):
            return "bad", "that isn't a wave number"
        if not reason.strip():
            return "bad", "Abandon needs a reason. Nothing was recorded."
        try:
            with self.controller.lock:
                if token != train_token(read_train_events()[1]):
                    return "refused", (f"The page was out of date: wave {wave} isn't the train it showed any more. "
                                       "Nothing was recorded. Reload the page and read it again.")
                event, active = plan_abandon(int(wave), reason, "owner")
                if active["status"] != "failed":
                    return "refused", (f"wave {wave} hasn't failed: it is {active['status']}. The page abandons only "
                                       "a failed wave. Nothing was recorded.")
                self.controller.commit([event], ride_along=("wave_abandoned", {
                    "wave": int(wave), "train": token,
                }))
        except (UsageError, StoreError) as error:
            return "refused", f"{error}. Nothing was recorded."
        return "ok", f"Abandoned wave {wave}: {event['reason']}. The train is free for the next wave."

    def request(self, picked, reason, shas=None):
        """Request deploy: train request's two events for the repos picked. GitHub is read
        outside the lock; the write goes ahead only if no event landed meanwhile. With shas
        ({repo: 40-hex}), main moving past the SHA the owner saw (or production already holding
        main) answers stale and starts refresh_soon."""
        if not picked:
            return "bad", "Pick at least one repo to deploy. Nothing was recorded."
        out = {"dry_run": False, "wave": None, "repos": [], "reason": None, "members": {}, "production": {},
               "recorded": 0, "github_calls": 0, "errors": [], "summary": ""}
        try:
            repos, reason = request_repos(",".join(picked), reason)
        except UsageError as error:
            return "bad", f"{error}. Nothing was recorded."
        try:
            with self.controller.lock:
                before = self.controller.last_event_id()
            started, finished = plan_request(repos, reason, out, shas=shas)
            with self.controller.lock:
                if self.controller.last_event_id() != before:
                    return "refused", ("The ledger changed while GitHub was read, so the request wasn't recorded. "
                                       "Try again.")
                self.controller.commit([started, finished], ride_along=("deploy_requested", {
                    "repos": repos, "shas": shas or {},
                }))
        except StaleRequest as error:
            self.refresh_soon()
            return "stale", f"{error}. Nothing was recorded. Reading GitHub's facts again."
        except (UsageError, StoreError) as error:
            return "refused", f"{error}"
        out["repos"] = repos
        return "ok", f"Requested: {request_summary(out, False)}."

    def live_update_state(self, active, halted_why=None, state=None, page=None):
        """The owner API's live_update view when the live checkout is behind origin/main (#853), or None."""
        with self.controller.lock:
            live = self.controller.live_state
        if live:
            live = current_live_status(live)
        elif active is not None and state is not None:
            hold = current_hold(state)
            if hold and hold.get("repo"):
                repo, checkout = local_checkout(hold["repo"])
                if checkout:
                    live = read_live_status(repo, checkout, fetch=False)
        if not live:
            return None
        _, checkout = local_checkout(live["repo"])
        refusal = check_refusal(checkout, target_sha=live["target"]) if checkout else live.get("refusal")
        hold_override = None
        if halted_why:
            can_update, reason = False, halted_why
        elif refusal:
            can_update, reason = False, refusal
        elif active is not None:
            can_update, reason = False, active_train_reason(active)
            hold = current_hold(state) if state is not None else None
            if hold and hold.get("repo") == live["repo"]:
                if hold.get("waiting_on"):
                    reason = hold.get("reason") or reason
                else:
                    offered_hold, hold_why = window_only_hold_offer(state, active, repo=live["repo"], page=page)
                    if not offered_hold:
                        if hold.get("window") and hold_why:
                            reason = hold_why
                    else:
                        pin = state["pin"]
                        pin_sha = (pin.get("pins") or {}).get(live["repo"])
                        if isinstance(pin_sha, str) and FULL_SHA.fullmatch(pin_sha):
                            pin_refusal = (
                                local_pin_refusal(live["repo"], target_sha=pin_sha)
                                if pin_sha != live["target"]
                                else None
                            )
                            if pin_refusal:
                                reason = pin_refusal
                            else:
                                if pin_sha == live["target"]:
                                    pin_behind, newer_behind = live["behind"], 0
                                elif checkout:
                                    pin_behind = count_range(checkout, live["head"], pin_sha)
                                    newer_behind = count_range(checkout, pin_sha, live["target"])
                                else:
                                    pin_behind, newer_behind = None, None
                                hold_override = {
                                    "wave": active["wave"],
                                    "pin": pin_id(pin),
                                    "sha": pin_sha,
                                    "window": offered_hold["window"],
                                    "reason": offered_hold.get("reason") or reason,
                                    "wait_until": offered_hold.get("wait_until"),
                                    "behind": pin_behind,
                                    "newer_behind": newer_behind,
                                }
        else:
            can_update, reason = True, None
        return {
            "repo": live["repo"],
            "head": live["head"],
            "target": live["target"],
            "behind": live["behind"],
            "ahead": live["ahead"],
            "commits": list(live["commits"]),
            "can_update": can_update,
            "reason": reason,
            "hold_override": hold_override,
        }

    def live_update(self, repo, sha):
        """Start a live-checkout update wave pinned to the exact SHA the owner approved (#853)."""
        found_repo, checkout = local_checkout(repo)
        if not found_repo or not checkout:
            return "refused", f"{repo} has no local live checkout to update. Nothing was recorded."
        with self.controller.lock:
            before = self.controller.last_event_id()
            numbered, items, aliases = self.controller._fold_state_snapshot_locked()
            trains = [event for _, event in numbered if event["kind"] == "train"]
            active = active_train(items, aliases, trains, {})
        if active is not None:
            return "refused", f"{active_train_reason(active)}. Nothing was recorded."
        if checkout_holds(checkout, sha) is True:
            self.controller.poll_live_if_due(force=True)
            return "stale", f"{checkout} is already at {short_sha(sha)}. Nothing was recorded."
        refusal = check_refusal(checkout, target_sha=sha)
        if refusal:
            self.controller.poll_live_if_due(force=True)
            return "refused", f"{refusal}. Nothing was recorded."
        on_main = on_origin_main(checkout, sha)
        if not on_main:
            why = (f"{short_sha(sha)} is not on origin/main in {checkout}" if on_main is False
                   else f"cannot tell whether {short_sha(sha)} is on origin/main in {checkout}")
            return "refused", f"{why}. Nothing was recorded."
        started = build_train_event(
            "merge", phase="started", wave=REQUESTED_WAVE, items=[], requested=True,
            repos=[repo], reason=f"update live checkout to {short_sha(sha)}", shas={repo: sha}, live_update=True,
        )
        finished = build_train_event(
            "merge", phase="finished", wave=REQUESTED_WAVE, items=[], merged=[], blocked=[], skipped=[],
        )
        pin_event = build_train_event(
            "pin", wave=REQUESTED_WAVE, clean=True, pins={repo: sha}, members={repo: []}, problems=[],
        )
        try:
            with self.controller.lock:
                if self.controller.last_event_id() != before:
                    return "refused", "The ledger changed while checking the checkout, so nothing was recorded. Try again."
                self.controller.commit([started, finished, pin_event], ride_along=("live_update", {
                    "repos": [repo], "shas": {repo: sha},
                }))
        except StoreError as error:
            return "refused", f"{error}. Nothing was recorded."
        return "ok", f"Updating {repo} live checkout to {short_sha(sha)}."

    def ride_alongs(self):
        with self.controller.lock:
            if self.controller.halted or self.controller.store is None:
                return []
            return ride_alongs.pending(self.controller.store, now_utc())

    def write_approve(self, write_id, given_hash, series_seen=None):
        """The owner's Approve of a production write (#185): its hash must be the one state showed."""
        try:
            return self.controller.writes.approve(write_id, given_hash, series_seen)
        except StoreError as error:
            return "refused", f"{error}. Nothing was recorded."

    def write_reject(self, write_id, reason):
        try:
            return self.controller.writes.reject(write_id, reason)
        except StoreError as error:
            return "refused", f"{error}. Nothing was recorded."

    def writes_state(self, budget):
        why = halt_lib.refusal(self.controller.halted) if self.controller.halted else None
        return self.controller.writes.state_view(budget, why)

    def write_show(self, write_id):
        why = halt_lib.refusal(self.controller.halted) if self.controller.halted else None
        return self.controller.writes.show_view(write_id, why)

    def write_series_file(self, write_id, index):
        return self.controller.writes.series_file(write_id, index)

    def run_facts(self):
        """train facts --json, in this process, reading the store."""
        try:
            numbered, items, aliases = self.controller.fold_state_snapshot()
            trains = [event for _, event in numbered if event["kind"] == "train"]
            now = datetime.now(timezone.utc)
            github = gather_github(items, aliases)
            gather_followups(github, items, aliases, trains, now)
            publish_facts_snapshot(build_facts(items, aliases, trains, github, now), github)
        except Exception as error:
            log(f"facts failed:\n{traceback.format_exc()}")
            return 1, f"{type(error).__name__}: {error}"
        return 0, ""


# --- the command ---------------------------------------------------------------

def add_controller_arguments(parser):
    parser.add_argument("action", nargs="?", choices=("install-agent", "update", "ping"),
                        help="install-agent: write this project's service (a LaunchAgent, or a systemd user unit: --scheduler) "
                             "with these options, instead of running; "
                             "update: tell the running controller to restart on the checkout's code once quiet; "
                             "ping: exit 0 once the running controller answers (asked for up to --wait seconds)")
    parser.add_argument("--wait", type=float, default=PING_WAIT_SECONDS, metavar="SECONDS",
                        help=f"with ping: how long to keep asking (default {PING_WAIT_SECONDS:g})")
    parser.add_argument("--print", action="store_true",
                        help="with install-agent: print the service and write nothing")
    parser.add_argument("--scheduler", choices=("launchd", "systemd"),
                        help="with install-agent: the service manager (default launchd on macOS, systemd elsewhere)")
    parser.add_argument("--db", help="the SQLite store (default TRAIN_DB, else the project's store, else train.db in the state folder)")
    parser.add_argument("--socket", help="the Unix socket to serve (default controller.sock beside the ledger)")
    # Accepted and ignored: the controller has no HTTP server, and units written before it still pass one.
    parser.add_argument("--port", type=int, default=SERVE_DEFAULT_PORT, help=argparse.SUPPRESS)
    parser.add_argument("--owner", help="an owner for the owner API (default: the project file's owner); only whether "
                                        "there is one counts here, since the Maestro page's server checks the project "
                                        "file's owner. With none the owner socket refuses everything")
    parser.add_argument("--host", action="append", metavar="NAME",
                        help="the name the Maestro page is reached by, for the address train serve --url prints; "
                             "repeat for more (the first that isn't loopback is used). Default: the project file's "
                             "hosts")
    parser.add_argument("--public-port", type=int, metavar="N",
                        help="the HTTPS port tailscale serve publishes the Maestro page on, for its address (default: "
                             "the project file's public_port, else 443)")
    parser.add_argument("--poll", type=float, default=POLL_SECONDS, metavar="SECONDS",
                        help=f"wake the loop at least this often (default {POLL_SECONDS})")
    parser.add_argument("--no-loop", action="store_true",
                        help="serve the two sockets only: the loop never acts, switch or not")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        help="plan the loop's steps on a memory copy of the store, print each, start nothing, "
                             "write nothing (GitHub reads only), and exit")


def cmd_ping(args):
    """`train controller ping`: 0 once the controller answers its socket, a halted one included (it runs, and says
    so), else 3 (UNREACHABLE_EXIT) after --wait seconds. Asked again each second, since a controller launchd has just
    started takes a moment to bind. For a service's running check (maestro after-restart): launchctl print only says
    the job is loaded, and a controller that refuses to start is loaded too."""
    from .client import UNREACHABLE_EXIT, OutcomeUnknown, call
    try:
        sock = args.socket or controller_socket() or default_socket_path()
    except ControllerUnreachable as error:
        print(f"train controller ping: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    deadline = time.monotonic() + max(0.0, args.wait)
    while True:
        try:
            reply = call(sock, {"op": "ping"}, timeout=PING_CALL_SECONDS)
        except (ControllerUnreachable, OutcomeUnknown) as error:
            problem = str(error)
        else:
            if reply.get("ok"):
                halted = reply.get("halted")
                print(f"the controller at {sock} answers" + (f", HALTED: {halted.get('reason')}"
                                                              if isinstance(halted, dict) else ""))
                return 0
            problem = reply.get("error") or "it refused the ping"
        if time.monotonic() >= deadline:
            print(f"train controller ping: no answer from {sock}: {problem}", file=sys.stderr)
            return UNREACHABLE_EXIT
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def cmd_controller(args):
    if args.action == "install-agent":
        from .launchd import cmd_install_agent
        return cmd_install_agent(args)
    if args.action == "update":
        return owner_ops.cmd_controller_update(args)
    if args.action == "ping":
        return cmd_ping(args)
    hosts, problem = page_options(args)
    if problem is None and not args.poll > 0:
        problem = f"bad --poll {args.poll}"
    if problem:
        print(f"train controller: {problem}", file=sys.stderr)
        return 2
    db = os.path.abspath(args.db or default_db_path())
    # Anything this process runs (the hook, a deploy) finds the same state folder. TRAIN_LEDGER, read
    # for one release as the folder it names, would only say it again.
    os.environ["TRAIN_STATE"] = state_dir()
    os.environ.pop("TRAIN_LEDGER", None)
    ledger_module.WARNED = set()
    sock_path = os.path.abspath(args.socket or default_socket_path())
    if args.dry_run:
        return dry_run(db)
    controller = Controller(db, args.poll, socket_path=sock_path, loop=not args.no_loop)
    try:
        controller.open()
    except (ControllerError, OSError) as error:
        print(f"train controller: {error}", file=sys.stderr)
        return 2
    sock_server = owner_server = None
    owner_path = os.path.join(os.path.dirname(sock_path), OWNER_SOCKET_FILE)
    try:
        sock_server = bind_socket(sock_path, make_socket_handler(controller))
        page = controller.page = ControllerPage(controller, args.owner)
        try:
            ensure_key()
        except OwnerKeyError as error:
            log(f"{error}: the owner socket will refuse every request")  # fails closed
        owner_server = bind_socket(owner_path, make_owner_handler(page, SOCKET_REQUEST_TIMEOUT, log))
    except (ControllerError, OSError) as error:
        print(f"train controller: {error}", file=sys.stderr)
        if owner_server is not None:
            owner_server.server_close()
            remove_socket(owner_path, owner_server.identity)
        if sock_server is not None:
            sock_server.server_close()
            remove_socket(sock_path, sock_server.identity)
        controller.close()
        return 2
    try:
        write_json_atomic(serve_info_path(), {"url": serve_url(hosts, args.public_port), "hosts": hosts,
                                              "socket": sock_path, "owner_socket": owner_path})
    except OSError as error:
        log(f"could not write {serve_info_path()}: {error}")

    # A stop signal reaches the controller through a pipe, never through a Python handler that takes a lock: such a
    # handler runs in the main thread between any two of its steps, and setting stopping there deadlocks if the main
    # thread was inside stopping's own wait, holding its lock (#530). Python writes each signal's number to the wakeup
    # fd from its C handler, and a thread reading it stops the controller; the main thread waits on stopping alone.
    signal_read, signal_write = os.pipe()
    os.set_blocking(signal_write, False)  # set_wakeup_fd's own condition

    def stop_on_signal():
        while True:
            got = os.read(signal_read, 1)  # b"" once the write end closes at the stop
            if not got:
                return
            if got[0] in (signal.SIGTERM, signal.SIGINT):  # the fd takes every signal with a Python handler
                log(f"received {Signals(got[0]).name}")
                controller.stopping.set()
                controller.wake()
                return

    signal_thread = threading.Thread(target=stop_on_signal, daemon=True)
    signal_thread.start()
    previous_wakeup = signal.set_wakeup_fd(signal_write)
    previous = {signum: signal.signal(signum, lambda signum, frame: None) for signum in (signal.SIGTERM, signal.SIGINT)}
    loop_thread = threading.Thread(target=controller.run_loop, daemon=True)
    sender_thread = threading.Thread(target=controller.sender_loop, daemon=True)
    # Its own thread: the loop's waits out a pre-merge check, the programs this is to see (#1106).
    memory_thread = threading.Thread(target=memory_lib.Watch().run, daemon=True, kwargs={
        "stopping": controller.stopping, "log": log, "sample": lambda: memory_lib.sample_now(systemd_lib.unit_name()),
        "sample_seconds": memory_lib.env_interval("TRAIN_MEMORY_SAMPLE_SECONDS", memory_lib.SAMPLE_SECONDS),
        "log_seconds": memory_lib.env_interval("TRAIN_MEMORY_LOG_SECONDS", memory_lib.LOG_SECONDS)})
    release_threads = [threading.Thread(target=controller.release_loop, args=(release,), daemon=True)
                       for release in controller.releases.values()]
    threads = [*release_threads, threading.Thread(target=sock_server.serve_forever, daemon=True),
               loop_thread, sender_thread, memory_thread,
               threading.Thread(target=owner_server.serve_forever, daemon=True)]
    for thread in threads:
        thread.start()
    controller.wake()  # a first pass now: a restart reconciles before anything new starts
    if args.port != SERVE_DEFAULT_PORT:
        log(f"--port {args.port} is ignored: the controller has no HTTP server (the Maestro page calls {owner_path})")
    if not page.writes_enabled():
        log("the owner socket refuses everything: it needs an owner (--owner, or the project file's)")
    log(f"listening on {sock_path} and {owner_path}")
    try:
        controller.stopping.wait()
    finally:
        log("stopping")
        page.stop_refreshes()  # none starts after the stop begins, a read waiting out the minute included (#431)
        sock_server.shutdown()  # no new requests
        sock_server.take_queued()  # but those already queued are answered
        owner_server.shutdown()
        owner_server.take_queued()
        sock_server.server_close()  # waits for the requests in hand
        owner_server.server_close()
        remove_socket(sock_path, sock_server.identity)
        remove_socket(owner_path, owner_server.identity)
        controller.wake()
        controller.cut_checks()
        join = min(env_seconds("TRAIN_STOP_JOIN_SECONDS", STOP_JOIN_SECONDS), STOP_JOIN_SECONDS)
        if controller.in_tick:
            log(f"stopping: the loop's pass is still running; waiting for it to end (at most {int(join)} s)")
        loop_thread.join(join)
        if loop_thread.is_alive() and (attempts := controller.open_pin_attempts()):
            # A pin in flight: its steps may outlast the stop. Its own finally closes the resource
            # when the steps end, so wait for that, bounded; then close it here.
            bound = env_seconds("TRAIN_PIN_STOP_SECONDS", PIN_STOP_SECONDS)
            journal = pin_module.PIN_JOURNAL
            if journal is not None and any(attempt["kind"] == "pre-merge" and attempt["id"] == journal.attempt
                                           for attempt in attempts):
                from .premerge import TERM_GRACE_SECONDS
                # The check may observe CUT on its next poll. Even a shortened stop bound must allow its grace.
                bound = max(bound, TERM_GRACE_SECONDS + 1 - join)
            log(HOOK.text("stop-wait", seconds=int(bound)))
            loop_thread.join(bound)
            controller.stop_pin_cleanup()
        elif controller.halted and controller.open_pin_attempts():
            # Halted with a pin's resource still open (one an earlier crash left, say): no start's
            # cleanup runs while halted, and the idle loop is already gone, so close it here; the
            # close goes to the halt journal.
            controller.stop_pin_cleanup()
        sender_thread.join(SENDER_STOP_SECONDS)
        if sender_thread.is_alive():
            log("a send is still running at the stop; its row stays sending, and the next start settles it")
        released_by = time.monotonic() + RELEASE_STOP_SECONDS
        for thread in release_threads:
            thread.join(max(0, released_by - time.monotonic()))
        page.join_refresh(REFRESH_STOP_SECONDS)  # a read a PR note or an Approve started: before the store closes
        with controller.lock:
            controller.close()
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        signal.set_wakeup_fd(previous_wakeup)
        os.close(signal_write)
        signal_thread.join()
        os.close(signal_read)
        memory_thread.join()  # its line at the stop: one read of /proc, or ps under its 30 s timeout
    log("stopped (exit status 0)")
    return 0


def dry_run(db):
    """train controller --dry-run: the loop's plan from the store at db, on a copy in memory.
    Each step prints as one JSON line; nothing is written and nothing but a read is started."""
    controller = Controller(db)
    try:
        controller.open_dry()
    except ControllerError as error:
        print(f"train controller: {error}", file=sys.stderr)
        return 2
    try:
        return controller.loop.run_dry()
    finally:
        controller.close()
        proc.set_dry_run(False)
