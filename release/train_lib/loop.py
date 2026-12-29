"""The controller's loop: what the release captain session's pass did, decided in code.

It runs in the controller (Controller.tick calls Loop.tick) while the switch names this
controller's socket and the controller wasn't started with --no-loop. Each wake is one pass:

0. The production write lane (writes.py, #185), first, before anything below can return early: an approved write
   runs during a deploy wave, a pin or a hold, never after it. It expires what's past its time, settles a write
   launching or running, and launches the oldest approved one when none is. During a merge the lane runs on its own
   thread so even back-to-back pre-merge checks leave it free to act.
1. Reconcile, once after a start, before anything new: unfinished deploy_runs (supervise.py)
   and open pin attempts (the journal). A live deploy is a hold; a launching row with no
   receipt, or a dead one with no run id, is ambiguous and holds until the owner confirms it
   (train confirm-deploy); a pin step still running is waited for; a resource a crash left open is closed
   first (the hook's pin-cleanup).
2. Supervise a running deploy: record the run ids its log names, and settle it when it ends.
3. Read facts (gather_github, as `train facts` does): after the controller's own writes and
   the owner's actions, at most once a FACTS_FLOOR, and every poll (10 minutes) when idle. The
   snapshot is published for the owner API and the Maestro page. On a read, each PR the owner
   marked ship when ready (#130) that is ready now gets his approval (fire_ship_when_ready).
4. Decide the next step from the store and the facts (decide), as SKILL.md has the captain
   decide it: resume the active train by the "After a restart" table, or else the proposal
   rule. The approval the controller acts on is a current approvals row for the PR, not the
   folded ready (approval_view); it carries across a push to the PR. merge.APPROVAL_CHECK checks
   it again right before the project's merge script, as the hook plans it.
5. Run the step through today's library: run_merge, run_pin, run_deploy (with the supervised
   deploy). Merges and pins run on the loop's thread, as train merge and train pin ran in the
   captain's background; a deploy is launched and supervised, never waited on.

After each failure read (at most once a poll interval, the polling budget), the loop runs
today's `train act` on what it found (Loop.act): flaky issues filed or commented on, a first
failure rerun once, a legit failure's worker messaged, the rest told to the owner, and the
deploy-time alarm. Each action is recorded as it's done, with its message in the same
transaction, so a restart neither repeats one nor loses its message.

Every wait is a timers row (a hold's wait_until, written with its held event; a recheck), so a
restart wakes when the controller before it would have. Every message the loop would send is
an outbox row, written in the transaction of the event that causes it (Controller.commit).
The sender (sender.py) delivers the outbox.

The dry run (`train controller --dry-run`) runs the same decide on an in-memory copy of the
store, with proc's choke point refusing every process but a read: each step it would take is
printed with the commands it would run (the hook's plans, previewed), and its outcome is
simulated in the copy so the next step can be planned. Nothing reaches the store file, the
project's scripts, a pin step, a GitHub write, rex or maestro.
"""

import hashlib
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from . import pin as pin_lib, premerge, proc, running as running_lib
from .common import DEPLOY_ORDER, HOOK, OWNER, PROJECT, RECONCILED_NOTICE, REPOS_DISAGREE, SERVICE_REPOS, HookRefused, UsageError, moved, now_utc, parse_ts, short_sha
from .board import stacked_bases
from .captain import build_train_event
from .facts import (build_facts, gather_followups, gather_github, publish_facts_snapshot, read_compare,
                    reconcile_plan)
from .github import GitHub
from .ledger import (approval_mark, approval_problem, build_event, caution_words, fold, held_checks, normalize_path,
                     issue_worktree_handoff, read_train_events, worktree_fill_problem)
from .merge import (CONFLICT_SKIP, RETRIED_SKIPS, captain_item_event, conflict_dedupe, conflict_message,
                    merged_owner_notice_text, merged_worker_notice, outbox_message, owner_notice, is_same_run,
                    refuse_active_train, run_members, run_merge, settle_dead_run)
from .rerun import local_deploys, rerun_count
from .pin import close_resource, is_rerun_wave, moved_rerun_reason, read_wave, rerun_moved, run_pin, utc_now, wave_members
from .project import current_join_wait
from .deploy import DeployRun, complete_notice, deployed_shas, production_holds, run_deploy
from .trainstate import (
    current_hold, is_window_held, kept_pins, pin_id, pin_override, requested_join, resuming_window_join, wave_state,
)
from .serve import approve_offer, read_reviews, train_token
from .store import StoreError
from .sender import DROPPED, base_dedupe
from .waves import chain_lowers, chain_tops, lands_in, repo_of, spread_holds, wave_summary
from .supervise import (
    CHECKED, UNKNOWN_SINCE, SupervisedDeployRun, exit_path, read_json, receipt_path, same_process_alive, scan_log,
)

FACTS_FLOOR_SECONDS = 60
FAILURES_SECONDS = 600  # the polling budget: failure reads once a poll interval
SUPERVISE_SECONDS = 15
RECHECK_SECONDS = 600
# Waits between retries of an unfinished merge that made no progress (an item GitHub can't read).
MERGE_BACKOFF_SECONDS = (60, 120, 300, 600)
UNKNOWN_SECONDS = 600  # how long ps may fail to read a process before the owner hears of it
PROGRESS_FAILING_SECONDS = 300  # how long the hook's progress may fail on a deploy's log before the owner hears of it
DRY_RUN_MAX_STEPS = 25
ADOPTED_NOTE = "opened (found by the controller)"  # #979: an untracked open PR adopted from the facts' search
WORKTREE_FOUND_NOTE = "worktree found by the controller"  # #979: a pr-open entry the hook noted with no worktree
WORKTREE_LIST_SECONDS = 30
# Transient problems need no investigator. Every unclean pin gets the same retry timer.
RETRYABLE_PIN_PROBLEMS = ("a deploy is running", "GitHub error", "could not be read", "deploy range",
                          # the hook's words for a pin resource it couldn't open
                          *PROJECT.config.get("retryable_pin_problems", ()),
                          # pin_row's words for a member GitHub couldn't be read for (a failed lookup)
                          "GitHub says unknown")


def env_seconds(name, default):
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if value >= 0 else default


def env_backoff(name, default):
    """A comma list of seconds from the environment, or default."""
    try:
        values = tuple(float(part) for part in os.environ[name].split(","))
    except (KeyError, ValueError):
        return default
    return values if values and all(value >= 0 for value in values) else default


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def approval_view(items, approved):
    """The fold as the controller plans from it: a ready with no current owner approval reads
    pr-open (waiting for the owner's Approve), so it's in no wave and joins none."""
    view = {}
    for key, record in items.items():
        if record.get("state") == "ready" and key not in approved:
            record = dict(record, state="pr-open")
        view[key] = record
    return view


def ship_ready_problem(record, row, items, approved, reviews):
    """Why a PR marked ship when ready (#130) isn't ready for the owner's approval, or None: its ledger state is
    pr-open, the owner API would offer Approve on these facts (approve_offer: open, not a draft, its review finished, a
    head, a worktree, no bare item holding it, not already approved), GitHub says it's MERGEABLE, and its checks pass
    (a SUCCESS rollup, or none configured)."""
    if record is None:
        return "it isn't in the ledger"
    if record.get("state") != "pr-open":
        return f"it is {record.get('state')}"
    _, why = approve_offer(record, row, items, approved, reviews)
    if why:
        return why
    if row.get("mergeable") != "MERGEABLE":
        return f"GitHub says it is {row.get('mergeable') or 'not known to be mergeable'}"
    if row.get("checks") not in (None, "SUCCESS"):
        return f"its checks are {row['checks']}"
    return None


def step(kind, wave=None, why="", until=None, **fields):
    return {"kind": kind, "wave": wave, "why": why, "until": until, **fields}


def pin_reasons(problems):
    return [problem for problem in problems if not any(note in problem for note in pin_lib.PIN_LOG_NOTES)]


def pin_subject(trains, pin):
    """One alert per continuous failure, even though each attempt has a new timestamp and log."""
    first = pin
    reasons = pin_reasons(pin.get("problems") or [])
    for event in reversed(trains):
        if event["event"] == "merge":
            break
        if event["event"] != "pin":
            continue
        if (event.get("clean") or event.get("pins") != pin.get("pins")
                or pin_reasons(event.get("problems") or []) != reasons):
            break
        first = event
    return f"wave {pin['wave']}, pin {pin_id(first)}"


def pin_problems_retryable(problems):
    # A line saying where the failed check's output was kept is no reason of its own: a retryable
    # failure stays retryable with it (#118, Codex on f3c8b02).
    reasons = pin_reasons(problems)
    return bool(reasons) and all(any(mark in problem for mark in RETRYABLE_PIN_PROBLEMS) for problem in reasons)


def rerun_hint(wave, found):
    """#817: what reruns wave's failed deploy, named by its event id, as the wave-stopped line names it: the attention
    row is the notice that survives a restart between the failure and that line. Empty when the ids can't be read."""
    if found is None:
        return ""
    event_id, event = found
    repo, sha = event.get("repo"), event.get("sha")
    named = f". Its failed deploy is event:{event_id}"
    command = f"`train rerun --wave {wave} --repo {repo} --sha {short_sha(sha)} --run event:{event_id}`"
    if local_deploys():
        return f"{named}: {command} reruns it once what failed is fixed, as Abandon drops it"
    # An Actions deploy's reruns are the owner's limited ones (review round 4): the notice says which is left.
    count = rerun_count(read_train_events()[1], repo, sha)
    if count >= 2:
        return f"{named}. {repo}'s {short_sha(sha)} was rerun twice, so the next rerun is the owner's; Abandon drops it"
    allowed = "only a known-flake failure" if count == 1 else "any failure"
    return f"{named}: {command} asks for its rerun, which the owner's limit allows for {allowed}, as Abandon drops it"


def decide(facts, trains, numbered, now, recheck=RECHECK_SECONDS, written=(), retry_pin=None, pin_backoff=None,
           aliases=None, hold_examined=0, hold_checked=None, items=None):
    """The next step, from facts built on the approval view and the store's events.

    After a restart the active train resumes from its state: merging merges again;
    merged with joinable items joins; no pin pins; a clean pin deploys; deploying deploys again;
    failed waits for the owner's Abandon. A held wave waits for its wait_until, unless something
    happened since the hold that could change it: the owner's override or Deploy now, or any
    event not the captain's own (an Approve, a worker's note). One with no wait_until is checked again every
    recheck seconds. hold_examined is the last event a deploy step already ran on and stayed held (#1486, #1517,
    #1521): only a later one counts. hold_checked is when that step ended. items are the folded ones, for a hold that
    waits for joins: it's checked again once GitHub shows one can't join (#1482). With no active train, the
    proposal rule: propose and merge wave 1 when facts are proposable and the waves changed."""
    active = facts.get("active_train")
    if not active:
        if facts.get("proposable") and facts.get("proposal_changed") and facts.get("waves"):
            return step("propose", facts["waves"][0]["wave"], "approved work is ready and the plan changed")
        return step("idle", why="; ".join(facts.get("hold_reasons") or []) or "nothing to do")
    wave = active["wave"]
    status = active["status"]
    if status == "failed":
        repo = active.get("failed_repo")
        failed = next(((ident, event) for ident, event in reversed(numbered)
                       if event.get("event") == "deploy" and event.get("phase") == "failed"
                       and event.get("wave") == wave and event.get("repo") == repo), None)
        return step("idle", wave, f"wave {wave}'s deploy failed in {active.get('failed_repo')}; it waits for the "
                                  "owner's Abandon on the Maestro page", failed=True,
                    subject=f"wave {wave}, train {train_token(trains)}", failed_deploy=failed)
    if status == "merging":
        return step("merge", wave, "a merge of this wave didn't finish")
    state = wave_state(trains)
    hold = current_hold(state)
    hold_id = None
    if hold is not None:
        hold_id = next((event_id for event_id, event in reversed(numbered) if event == hold), None)
    since = [event for event_id, event in numbered if hold_id is not None and event_id > max(hold_id, hold_examined)]
    owner_go = any(event.get("by") == "owner" and event.get("event") in ("override", "deploy-now") for event in since)
    window_held = bool(hold and hold.get("window"))
    pin = state["pin"]
    unclean = pin is not None and not pin.get("clean")
    if unclean:
        cause = next((event_id for event_id, event in reversed(numbered) if event == pin), None)
        # An optional join can hold indefinitely without replacing this pin.
        if retry_pin is not None and retry_pin == cause:
            return step("pin", wave, "requested recheck of the unclean pin", pin_event_id=cause)
    if (status == "merged" or (status == "deploying" and window_held)) and active.get("joinable") and not owner_go:
        return step("merge", wave, f"{', '.join(active['joinable'])} can join wave {wave}", join=True)
    if status in ("merged", "deploying") and pin is None:
        return step("pin", wave, "merged, not pinned")
    if unclean:
        problems = pin.get("problems") or []
        # Main moved only by facts read after the pin: right after a merge the last read can still
        # hold the main from before it, which isn't a move (the pin read GitHub itself).
        fresh = (facts.get("github_as_of") or "") > pin.get("ts", "")
        kept = kept_pins(state)  # stays put wherever its main goes, so a move there is no reason to pin again
        moved = fresh and any(((facts.get("production") or {}).get(repo) or {}).get("main_sha") not in (None, sha)
                              for repo, sha in (pin.get("pins") or {}).items() if repo not in kept)
        since_pin = [event for event_id, event in numbered if cause is not None and event_id > cause]
        consent_given = any(
            event.get("by") == "owner"
            and event.get("event") == "publish-consent"
            and event.get("wave") == wave
            and (pin.get("pins") or {}).get(event.get("repo")) == event.get("sha")
            for event in since_pin
        )
        pinned = parse_ts(pin.get("ts"))
        due = pinned + timedelta(seconds=recheck) if pinned else now
        # Hook problems are prose. A matching filename is only a hint to run all checks sooner.
        matched = written and any(os.path.basename(path) in written for reason in pin_reasons(problems)
                                  for path in re.findall(r"[\w./-]+", reason))
        # A held preparation or a refusal writes no replacement pin. Its old deadline
        # (or a moved main) must not trigger another attempt on every wake.
        if pin_backoff and pin_backoff[0] == cause:
            due = pin_backoff[1]
            moved = False
        if moved or consent_given or matched or now >= due:
            why = ("owner consented to UI release publication" if consent_given
                   else "the last pin wasn't clean: " + "; ".join(problems))
            return step("pin", wave, why, pin_event_id=cause)
        return step("wait", wave, "the pin isn't clean: " + "; ".join(problems), until=due, unclean=True,
                    subject=pin_subject(trains, pin), pin_event_id=cause, transient=pin_problems_retryable(problems))
    if hold is not None and not owner_go:
        news = [event for event in since if event.get("by") != "captain"]
        until = parse_ts(hold.get("wait_until"))
        checked_at = max((moment for moment in (parse_ts(hold.get("ts")), hold_checked) if moment), default=None)
        waiting_on = hold.get("waiting_on") or []
        github_as_of = facts.get("github_as_of")
        fresh_facts = github_as_of is None or github_as_of > (hold.get("ts") or "")
        stacked = stacked_bases(facts) if fresh_facts else {}
        if stacked and waiting_on:
            resolved_aliases = aliases if aliases is not None else fold([event for _, event in numbered if event["kind"] == "item"])[1]
        else:
            resolved_aliases = {}
        # Reevaluate a recorded batch hold when facts read after the hold show any blocker
        # it waited on is now stacked (#1204). DeployRun drops the stacked PR from the hold
        # (or deploys if no eligible blocker remains) while preserving any independent quiet window.
        batch_cleared = any(resolved_aliases.get(item, item) in stacked for item in waiting_on)
        # Or shows one that can't join now, by what the deploy step itself goes by, such as a chain that conflicts
        # (#1482). Once per GitHub read, so a step that still holds isn't run again on every pass.
        if waiting_on and items is not None and fresh_facts and (
                hold_checked is None or github_as_of is None or parse_ts(github_as_of) > hold_checked):
            pending = {entry["item"] for entry in pin_lib.batch_pending(
                pin_lib.without_held(items, aliases, trains, facts), aliases, state["started"].get("items") or [], set((pin or {}).get("pins") or {}),
                pin_lib.join_excluded(items, aliases, trains, wave, facts), **pin_lib.chain_facts(facts))}
            batch_cleared = batch_cleared or any(aliases.get(item, item) not in pending for item in waiting_on)
        if not news and not batch_cleared:
            if until is not None and until > now:
                return step("wait", wave, hold.get("reason") or "held", until=until)
            if until is None and checked_at is not None and (now - checked_at).total_seconds() < recheck:
                return step("wait", wave, hold.get("reason") or "held", until=checked_at + timedelta(seconds=recheck))
    return step("deploy", wave, "the pin is clean" if status == "merged" else "the wave is deploying")


def linked_worktrees(root):
    """{branch: [path, ...]} for root's linked worktrees whose folder is there (#979). Never its main checkout, which git
    lists first: a checkout on a PR's branch there isn't a worker's worktree. {} when git can't list them."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        done = proc.run(["git", "-C", root, "worktree", "list", "--porcelain"], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=WORKTREE_LIST_SECONDS,
                        env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return {}
    if done.returncode != 0:
        return {}
    found = {}
    for block in [block for block in done.stdout.split("\n\n") if block.strip()][1:]:
        lines = block.splitlines()
        path = lines[0][len("worktree "):] if lines and lines[0].startswith("worktree ") else None
        branch = next((line[len("branch refs/heads/"):] for line in lines if line.startswith("branch refs/heads/")), None)
        if path and branch and os.path.isdir(path):
            found.setdefault(branch, []).append(path)
    return found


class Loop:
    """The loop's state between wakes, and the steps. controller is the Controller (or, in the
    dry run, a Controller on a memory copy of the store)."""

    def __init__(self, controller, dry_run=False, out=None):
        self.controller = controller
        self.dry_run = dry_run
        self.out = out or sys.stdout
        self.retry_pin = None  # requested pin event id, under controller.lock
        self.pin_backoff = None  # (pin event id, next automatic attempt)
        self.decided_through = 0  # the last event id the current decision was made on
        # The last event id a deploy step ran on that ended in a hold (#1486, #1517, #1521), and when it ended. An
        # unchanged hold isn't recorded again, so its own id and time can't say. In memory: a restart runs the step once
        # more.
        self.hold_examined = 0
        self.hold_checked = None
        self.written_files = set()
        self.write_hold_reason = None
        self.reconciled = False
        self.check_rows_opened = False  # #981: the first pass opens a failed check's row a crash lost
        self.github = None
        self.github_at = None
        self.github_as_of = None  # when the last GitHub read started, UTC
        self.facts_floor = env_seconds("TRAIN_LOOP_FACTS_FLOOR", FACTS_FLOOR_SECONDS)
        self.supervise_seconds = env_seconds("TRAIN_LOOP_SUPERVISE_SECONDS", SUPERVISE_SECONDS)
        self.recheck = env_seconds("TRAIN_LOOP_RECHECK_SECONDS", RECHECK_SECONDS)
        self.unknown_bound = env_seconds("TRAIN_LOOP_UNKNOWN_SECONDS", UNKNOWN_SECONDS)
        self.progress_failing = {}  # deploy run id -> when its progress first failed (monotonic), while it fails
        self.last_step = None
        self.steps = []  # the dry run's plan
        self.dry_statuses = {}  # item -> the GitHub status the dry run's merges and deploys would have given it
        self.dry_merged = set()  # repos with a merge the dry run only simulated, not deployed since: main hasn't moved
        self.forced = False  # the owner's Confirm (train confirm-deploy): deploy now, past a wait on its hold
        self.wave_closed = False  # a wave closed on the last pass: refresh facts before deciding what can place next
        self.merge_backoff = None  # (wave, retries without progress, monotonic time of the next try)
        self.merge_backoff_seconds = env_backoff("TRAIN_LOOP_MERGE_BACKOFF", MERGE_BACKOFF_SECONDS)
        # The failure and deploy-time reads (and the act that follows them) run at most this often:
        # the facts after every write would otherwise read every repo's runs each minute.
        self.followups_floor = env_seconds("TRAIN_LOOP_FAILURES_SECONDS", FAILURES_SECONDS)
        self.followups_at = None
        # When the running-code check (#109) is due next, UTC, or None when none is owed: at every start for a hook
        # that answers it (reports_running_code), then after each deploy and while a process waits or a problem is open.
        self.running_due = utc_now() if HOOK.reports_running_code() and not dry_run else None
        # When each process (by name) was first seen not current, since it was last current: its grace runs from then
        # as well as from the deploy, so one caught mid-restart, or not yet up after a start, isn't raised at once.
        # In memory: a restart starts each grace again.
        self.not_current_since = {}

    # --- the store ----------------------------------------------------------------------

    def numbered(self):
        with self.controller.lock:
            return self.controller.store.events()

    def approved(self):
        return self.controller.current_approvals()

    def log(self, message):
        from .controller import log
        log(message)

    # --- timers -------------------------------------------------------------------------

    def ensure_timer(self, kind, due, reason=None, wave=None):
        """A timers row for this wait, unless one is open for the same moment."""
        if due is None:
            return
        due_text = iso(due)
        with self.controller.lock:
            found = self.controller.store.conn.execute(
                "SELECT 1 FROM timers WHERE fired IS NULL AND due = ?", (due_text,)).fetchone()
            if not found:
                self.controller.store.insert("timers", kind=kind, due=due_text, reason=reason, wave=wave,
                                             created=now_utc())

    def fire_due_timers(self):
        now = iso(utc_now())
        with self.controller.lock:
            self.controller.store.conn.execute("UPDATE timers SET fired = ? WHERE fired IS NULL AND due <= ?",
                                               (now_utc(), now))

    def next_timer_seconds(self):
        """Seconds until the earliest open timer, or None."""
        with self.controller.lock:
            row = self.controller.store.conn.execute("SELECT MIN(due) FROM timers WHERE fired IS NULL").fetchone()
        due = parse_ts(row[0]) if row and row[0] else None
        if due is None:
            return None
        return max(0.0, (due - utc_now()).total_seconds())

    # --- the pass -------------------------------------------------------------------------

    def tick(self):
        CHECKED.clear()
        try:
            result = self.pass_once()
        finally:
            self.check_unknown()
        if self.running_due is not None and utc_now() >= self.running_due and not self.controller.stopping.is_set():
            self.check_running()
        return result

    def check_unknown(self):
        """An attention row for each process ps couldn't read for longer than the bound; the row
        resolves once it can. A pid not asked about in this pass is forgotten."""
        for pid in [pid for pid in UNKNOWN_SINCE if pid not in CHECKED]:
            UNKNOWN_SINCE.pop(pid, None)
        stale = {f"pid {pid}" for pid, since in UNKNOWN_SINCE.items()
                 if time.monotonic() - since >= self.unknown_bound}
        for subject in sorted(stale):
            self.attention("process-unknown", subject,
                           f"ps hasn't been able to say whether {subject} ({HOOK.text('process-kinds')}) is alive for {int(self.unknown_bound // 60) or 1} min or more. The controller treats "
                           "it as alive, so it waits: nothing is deleted, settled or started meanwhile.")
        with self.controller.lock:
            rows = self.controller.store.rows("attention", "WHERE kind = 'process-unknown' AND resolved IS NULL")
            for row in rows:
                if row["subject"] not in stale:
                    self.controller.store.update("attention", row["id"], resolved=now_utc())

    def pass_once(self):
        again = self.controller.writes.lane(self)
        if again:
            self.controller.add_timer(again, key="writes", wake=False)
        if not self.reconciled:
            self.reconcile()
            self.reconciled = True
        self.fire_due_timers()
        supervision = self.supervise()
        if supervision == "alive":
            self.controller.add_timer(self.supervise_seconds, key="supervise", wake=False)
            if self.facts_due(self.controller.poll_seconds):
                self.refresh_facts()  # the owner API still gets its facts while a deploy runs
            return None
        if not self.pin_cleanup():
            return None
        if self.controller.restart_if_quiet():
            return None  # an update is pending and nothing is in hand: restart before anything new starts
        if supervision == "settle" or self.wave_closed or self.facts_due(self.facts_floor):
            self.wave_closed = False
            read_at = self.github_at
            if not self.refresh_facts():
                return None
            if self.github_at != read_at:
                self.fire_ship_when_ready()  # on the facts just read, before the decision that would propose it
        else:
            # The floor held back the read this wake asked for (a write, a page action): read when
            # it runs out, not at the next poll, so a new head Approved meanwhile isn't left idle.
            self.controller.add_timer(self.facts_floor - (time.monotonic() - self.github_at), key="facts",
                                      wake=False)
        if self.controller.repo_problems is None or self.controller.repo_problems:
            self.check_repos()  # at the start, and until a disagreement ends
        decision = self.decide()
        if not self.dry_run:
            self.tell_conflicts(decision["facts"])
            self.tell_overlaps(decision["facts"])
        self.run_step(decision)
        return decision

    def tell_wrong_bases(self, facts):
        """#1211: the page's tracked PR facts, once per base for each audience. The watch
        pushes an informational owner row to Trakker even when no worker session remains."""
        for row in facts["items"]:
            base = row.get("base_ref")
            if row.get("github") != "open" or not base or base == "main":
                continue
            key, session = row["item"], row.get("session")
            dedupe = base_dedupe(key, base)
            subject = f"{key} targets {json.dumps(base)} instead of main."
            with self.controller.lock:
                store = self.controller.store
                told = {r[0] for r in store.conn.execute(
                    "SELECT audience FROM outbox WHERE dedupe = ? AND NOT (state = 'failed' AND error LIKE ?)",
                    (dedupe, DROPPED + "%"))}
                if "owner" in told and (not session or "worker" in told):
                    continue
                with store.transaction():
                    if "owner" not in told:
                        # base_observation reads the quoted base and timestamp even with controller --db.
                        store.add_outbox("owner", f"{subject} Observed {facts['as_of']}. Follow up if the worker is gone.",
                                         item=key, notice_kind="wrong_base", dedupe=dedupe, ts=facts["as_of"])
                    if session and "worker" not in told:
                        text = subject + " Retarget the PR to main. Keep any stacked rebase. No code changes."
                        store.add_outbox("worker", text, recipient=session, item=key,
                                         notice_kind="wrong_base", dedupe=dedupe, ts=facts["as_of"])
            self.controller.sender_wakeup.set()

    def tell_conflicts(self, facts):
        """A line for the owner about each approved PR the waves leave out because it conflicts with
        main, once a day per PR head: it stays approved, and merges once it's rebased. Its worker
        hears too, once per head and main (tell_conflict_worker)."""
        rows = {row["item"]: row for row in facts.get("items") or [] if isinstance(row, dict) and row.get("item")}
        for entry in facts.get("excluded") or []:
            if str(entry.get("reason", "")).startswith(CONFLICT_SKIP):
                key = entry["item"]
                head = (rows.get(key) or {}).get("head_oid")
                self.tell_owner(f"{key} was left out of the train: it {CONFLICT_SKIP} at "
                                f"{short_sha(head)}. It stays approved, and merges once it's rebased.", key,
                                notice_kind="skipped_conflict")  # #163: Maestro's approvals batch names it
                self.tell_conflict_worker(key, (rows.get(key) or {}).get("session"), head,
                                          (facts.get("mains") or {}).get(repo_of(key)))

    def tell_overlaps(self, facts):
        """#1482: the sessions of two approved PRs or chains that change the same files, once per pair however the
        chain grows, queued before the step that could merge them. Information: nothing waits for it."""
        rows = {row["item"]: row for row in facts.get("items") or [] if isinstance(row, dict) and row.get("item")}
        told = False
        for overlap in facts.get("overlaps") or []:
            sides, files = overlap["items"], overlap["files"]
            pairs = {"|".join(sorted((one, other))) for one in sides[0] for other in sides[1]}
            named = [side[0] if len(side) == 1 else f"the chain {', '.join(side)}" for side in sides]
            more = f" and {len(files) - 5} more" if len(files) > 5 else ""
            text = (f"{named[0]} and {named[1]} are both approved and change the same files: {', '.join(files[:5])}{more}. "
                    "Whichever merges second may conflict with main. Nothing waits for this, and you'll hear if yours "
                    "does.")
            sessions = {}
            for key in (key for side in sides for key in side):
                session = (rows.get(key) or {}).get("session")
                if session:
                    sessions.setdefault(session, key)
            with self.controller.lock:
                store = self.controller.store
                # A row's key holds every pair its session knows of, those of a chain that grew since too, so no later
                # shape of the chain is told again.
                sent = {}
                for row, recipient, dedupe in store.conn.execute(
                        "SELECT id, recipient, dedupe FROM outbox WHERE dedupe LIKE 'overlap:%'").fetchall():
                    known = set(dedupe.removeprefix("overlap:").split())
                    if known & pairs:
                        sent[recipient] = (row, known)
                with store.transaction():
                    for session, key in sessions.items():
                        if session in sent:
                            row, known = sent[session]
                            if not pairs <= known:
                                store.conn.execute("UPDATE outbox SET dedupe = ? WHERE id = ?",
                                                   ("overlap:" + " ".join(sorted(known | pairs)), row))
                        else:
                            store.add_outbox("worker", text, recipient=session, item=key, dedupe="overlap:" + " ".join(sorted(pairs)))
                            told = True
        if told:
            self.controller.sender_wakeup.set()

    def tell_conflict_worker(self, key, session, head, main):
        """#716: the worker's notice of a conflict skip, from the facts' left-out PR or a merge's skip, once per PR, head
        and main SHA (the outbox's dedupe): a retried skip that's unchanged tells nobody again, but a notice the sender
        dropped unsent (its PR moved on) doesn't count, so the PR approved again with the conflict still there is told.
        None with no session, or with its head or main unread: the owner's line has it, and the next facts read that reads
        both tells the worker once."""
        if not session or not head or not main:
            return
        dedupe = conflict_dedupe(key, head, main)
        with self.controller.lock:
            store = self.controller.store
            if store.conn.execute("SELECT 1 FROM outbox WHERE dedupe = ? AND NOT (state = 'failed' AND error LIKE ?)",
                                  (dedupe, DROPPED + "%")).fetchone():
                return
            store.add_outbox("worker", conflict_message(key, head, main), recipient=session, item=key,
                             notice_kind="skipped_conflict", dedupe=dedupe)
        self.controller.sender_wakeup.set()

    def facts_due(self, floor):
        return self.github_at is None or time.monotonic() - self.github_at >= floor

    def refresh_facts(self):
        """gather_github and the follow-up reads, and the facts snapshot. False on a failure
        that leaves no facts at all."""
        numbered, items, aliases = self.controller.fold_state_snapshot()
        trains = [event for _, event in numbered if event["kind"] == "train"]
        now = datetime.now(timezone.utc)
        followups = self.followups_at is None or time.monotonic() - self.followups_at >= self.followups_floor
        facts = None
        self.write_hold_reason = "refreshing GitHub facts"
        try:
            github = gather_github(items, aliases)
            if followups:
                gather_followups(github, items, aliases, trains, now)
            elif self.github is not None:
                # Between failure reads the snapshot keeps the last ones (the polling budget).
                for section in ("failures", "deploy_time"):
                    if section in self.github:
                        github[section] = self.github[section]
            if not self.dry_run and (self.reconcile_deployed(github) + self.adopt_untracked(github)):
                numbered, items, aliases = self.controller.fold_state_snapshot()
                trains = [event for _, event in numbered if event["kind"] == "train"]
            facts = build_facts(items, aliases, trains, github, now)
            if not self.dry_run:
                publish_facts_snapshot(facts, github)
                self.tell_wrong_bases(facts)
        except Exception:
            self.log(f"facts failed:\n{traceback.format_exc()}")
            return self.github is not None
        finally:
            self.write_hold_reason = None
        self.github, self.github_at, self.github_as_of = github, time.monotonic(), iso(now)
        if followups:
            self.followups_at = time.monotonic()
            self.act(facts)
        return True

    def reconcile_deployed(self, github, repo=None):
        """Mark unfinished PRs whose merge commit GitHub proves is in production as deployed, and those in a repo that
        never deploys that GitHub shows merged into main outside the train as merged (#816),
        reusing the facts refresh_facts just fetched (no extra GitHub calls). Recorded as the
        controller's own reconciled action (by='captain', reconciled=True, deploy_sha=prod_sha)
        with the worker's deployed message in the same transaction. repo: only that one's PRs, for a read that has little
        else (repo_release.py)."""
        if self.dry_run or not github:
            return 0
        written = 0
        with self.controller.lock:
            numbered, items, aliases = self.controller._fold_state_snapshot_locked()
            trains = [event for _, event in numbered if event["kind"] == "train"]
            planned, _ = reconcile_plan(items, aliases, trains, github, by="captain", reconciled=True, merges=True)
            for key, found in itertools.groupby(planned, key=lambda event: event["item"]):
                if repo not in (None, repo_of(key)):
                    continue
                record = items.get(key) or {}
                if moved(repo_of(key)):
                    written += self.record_landed(key, record, list(found))
                    continue
                event, = found
                if event["state"] == "merged":
                    # #816: a PR in a repo that never deploys, merged outside the train: its merged is its end
                    messages = [*merged_worker_notice(key, record),
                                *owner_notice("merged", key, f"{key} merged outside the train (reconciled)")]
                    try:
                        self.controller.commit([event], messages=messages, message_causes=[0] * len(messages))
                    except (UsageError, StoreError) as error:
                        self.log(f"reconcile merged for {key} wasn't written: {error}")
                        continue
                    self.log(f"reconciled merged {key}")
                    written += 1
                    continue
                sha = event["deploy_sha"]
                text = f"deployed {key} at {short_sha(sha)}. You can remove your worktree now."
                notice = f"{key} deployed at {short_sha(sha)} (reconciled)"
                messages = [outbox_message(record.get("session"), key, text, notice_kind="deployed"),
                            *owner_notice("deployed", key, notice)]
                # #716: the owner's rows say by their kind that no wave deployed it, so Maestro never folds them into one
                messages = [dict(message, notice_kind=RECONCILED_NOTICE) if message["session"] is None else message
                            for message in messages]
                try:
                    self.controller.commit([event], messages=messages, message_causes=[0] * len(messages))
                except (UsageError, StoreError) as error:
                    self.log(f"reconcile deployed for {key} wasn't written: {error}")
                    continue
                self.log(f"reconciled deployed {key} at {short_sha(sha)}")
                written += 1
        return written

    def record_landed(self, key, record, events):
        """What reconcile_plan found of one PR in a repo that moved off the train (#1591): its merged, its deployed or both,
        in one commit with their messages, so neither is ever there without the other. Whether it was written."""
        messages, causes = [], []
        for cause, event in enumerate(events):
            if event["state"] == "merged":
                told = [*merged_worker_notice(key, record),
                        *owner_notice("merged", key, f"{key} merged at {short_sha(event.get('merge_sha'))}")]
            else:
                sha = short_sha(event["deploy_sha"])
                told = [outbox_message(record.get("session"), key, f"deployed {key} at {sha}. You can remove your worktree "
                                                                   "now.", notice_kind="deployed"),
                        *owner_notice("deployed", key, f"{key} deployed at {sha}")]
                told = [dict(one, notice_kind=RECONCILED_NOTICE) if one["session"] is None else one for one in told]
            messages += told
            causes += [cause] * len(told)
        try:
            self.controller.commit(events, messages=messages, message_causes=causes)
        except (UsageError, StoreError) as error:
            self.log(f"{key}'s {' and '.join(event['state'] for event in events)} wasn't written: {error}")
            return 0
        self.log(f"{key}: {' and '.join(event['state'] for event in events)}")
        return 1

    def adopt_untracked(self, github):
        """#979: an open PR of the project's author that the train has never seen, its branch in the project's own repo
        and checked out in exactly one linked worktree of that repo here, is the controller's pr-open with that
        worktree, from the open-PR search refresh_facts just read (no extra GitHub call). It catches what no PR hook
        noted: another machine's agent, a command the hook can't read, a PR opened by hand from a worktree. Its worker's
        name comes later, from review request's note. A pr-open entry with no worktree (a hook note that couldn't place
        the PR) gets that worktree the same way, its worker's name kept. Returns how many it wrote."""
        if self.dry_run or not github:
            return 0
        roots = PROJECT.config.get("repo_roots") or {}
        with self.controller.lock:
            items, _ = self.controller.items()
        candidates = [(key, node) for key, node in sorted((github.get("open_prs") or {}).items())
                      if isinstance(roots.get(repo_of(key)), str) and isinstance(node, dict)
                      and (key not in items or (items[key].get("state") == "pr-open" and not items[key].get("worktree")))]
        branches = {}  # repo -> {branch: [worktree, ...]}, listed once a pass
        written = 0
        for key, node in candidates:
            owner = (node.get("headRepositoryOwner") or {}).get("login") if isinstance(node.get("headRepositoryOwner"),
                                                                                     dict) else None
            branch = node.get("headRefName")
            if not isinstance(owner, str) or owner.lower() != OWNER.lower() or not isinstance(branch, str) or not branch:
                continue
            repo = repo_of(key)
            if repo not in branches:
                branches[repo] = linked_worktrees(os.path.expanduser(roots[repo].strip()))
            found = branches[repo].get(branch) or []
            if len(found) != 1:
                continue
            seen = key in items
            event = {"ts": now_utc(), "kind": "item", "item": key, "state": "pr-open", "worktree": normalize_path(found[0]),
                     "note": WORKTREE_FOUND_NOTE if seen else ADOPTED_NOTE, "by": "captain"}
            with self.controller.lock:
                items, _ = self.controller.items()
                if worktree_fill_problem(items, event):
                    continue
                try:
                    self.controller.commit(issue_worktree_handoff(items, event))
                except (UsageError, StoreError) as error:
                    self.log(f"adopting {key} wasn't written: {error}")
                    continue
            self.log(f"{key}: added its worktree {event['worktree']} (branch {branch})" if seen
                     else f"adopted {key} pr-open at {event['worktree']} (branch {branch})")
            written += 1
        return written

    def fire_ship_when_ready(self):
        """The owner's ship when ready (#130), for each flagged item that is ready now (ship_ready_problem): the two
        writes the owner API's Approve makes, his ready and its approvals row (by owner, source trakker), with the
        same approved notice, in one transaction. The flag, the fold and approval_problem are read again under the
        controller's lock with the write, so a state noted meanwhile stops it, and a crash either side of the
        commit leaves it written once: an approval after the flag is what marks it fired."""
        if not any(not flag["fired"] for flag in self.controller.ship_when_ready_flags().values()):
            return
        rows = {row["item"]: row for row in self.view()[0].get("items") or [] if isinstance(row, dict)}
        with self.controller.lock:
            items, aliases = self.controller.items()
            approved = self.controller.current_approvals()
            cautions = self.controller.caution_flags()
            reviews = read_reviews()
            for key, flag in self.controller.ship_when_ready_flags().items():
                if flag["fired"] or ship_ready_problem(items.get(key), rows.get(key), items, approved, reviews):
                    continue
                mark = approval_mark(items, key)
                problem = approval_problem(items, aliases, {"item": key}, mark)
                if problem:
                    self.log(f"ship when ready for {key} waits: {problem}")
                    continue
                record, head, caution = items[key], rows[key]["head_oid"], cautions.get(key)
                # Over Trakker's caution (#258): recorded with it, as the owner API's Approve does. Never a hold.
                args = SimpleNamespace(item=key, state="ready", head=head, by="owner", if_record=mark,
                                       worktree=record.get("worktree"), session=record.get("session"),
                                       after=None, eta=None, note=caution_words(caution) if caution else None)
                try:
                    event = build_event(args, resolve=False)
                    self.controller.commit([event], approval={"item": key, "head": head, "mark": mark, "by": "owner",
                                                              "source": "trakker", "ts": event["ts"]},
                                           messages=[{"session": None, "item": key, "notice_kind": "approved",
                                                      "text": f"{key} approved at {short_sha(head)}: ship when ready, "
                                                              "the owner's word through Maestro"
                                                              + (f", {caution_words(caution)}" if caution else "")}])
                except (UsageError, StoreError) as error:
                    self.log(f"ship when ready for {key} wasn't written: {error}")
                    continue
                self.log(f"ship when ready: approved {key} at {short_sha(head)} for the owner")

    def act(self, facts):
        """`train act` on facts just read: file or comment on flaky issues, rerun a first failure
        once, message the worker a legit failure belongs to, tell the owner the rest, and file a
        deploy-time alarm. Each thing done is recorded as it's done, with its message in the same
        transaction (act.act_on_run), so a restart neither repeats it nor loses its message; a
        failure is left undone for the next read. Every GitHub write goes through proc: the dry
        run's choke point refuses it, and it shows in the dry run's refused list."""
        from .act import act_on_facts
        failures = facts.get("failures") if isinstance(facts.get("failures"), dict) else {}
        pending = any(isinstance(run, dict) and run.get("new") for run in failures.get("runs") or [])
        pending = pending or bool(failures.get("to_record"))
        section = facts.get("deploy_time") if isinstance(facts.get("deploy_time"), dict) else {}
        pending = pending or any(isinstance(entry, dict) and entry.get("to_record") for entry in section.values())
        if not pending:
            return None
        try:
            out = act_on_facts(GitHub(), facts)
        except Exception:
            self.log(f"failure handling failed:\n{traceback.format_exc()}")
            return None
        done = [f"{len(out[key])} {key}" for key in ("filed", "commented", "rerun", "messages", "tell_user") if out[key]]
        if done and not self.dry_run:
            self.log("failures: " + ", ".join(done))
        for entry in out["failed"]:
            self.log(f"failures: {entry.get('action')} for {entry.get('run')} not done: {entry.get('error')}")
        return out

    def _view_snapshot(self):
        """(facts on the approval view, train events, numbered events, aliases, items), aligned to one store revision."""
        numbered, items, aliases = self.controller.fold_state_snapshot()
        trains = [event for _, event in numbered if event["kind"] == "train"]
        facts = build_facts(approval_view(items, self.approved()), aliases, trains, self.github,
                            datetime.now(timezone.utc), simulated=self.dry_statuses)
        facts["github_as_of"] = self.github_as_of
        return facts, trains, numbered, aliases, items

    def view(self):
        """(facts on the approval view, train events, numbered events), from the store now and
        the last GitHub read."""
        return self._view_snapshot()[:3]

    def decide(self):
        with self.controller.lock:
            retry = self.retry_pin
        facts, trains, numbered, aliases, items = self._view_snapshot()
        decision = decide(facts, trains, numbered, utc_now(), self.recheck, self.written_files,
                          retry, self.pin_backoff, aliases=aliases, hold_examined=self.hold_examined,
                          hold_checked=self.hold_checked, items=items)
        self.decided_through = numbered[-1][0] if numbered else 0
        if retry is not None:
            # The snapshot selected this retry or its target is stale.
            with self.controller.lock:
                if self.retry_pin == retry:
                    self.retry_pin = None
        self.written_files.clear()
        backoff = self.merge_backoff
        if decision["kind"] == "merge" and backoff and backoff[0] == decision["wave"] and time.monotonic() < backoff[2]:
            # An unfinished merge whose last try made no progress waits its turn.
            decision = step("wait", decision["wave"], "a merge retry with no progress: backing off")
        if self.forced and decision["kind"] == "wait" and not decision.get("unclean"):
            # The owner's Confirm writes no event, so nothing in the ledger says the hold changed.
            decision = step("deploy", decision["wave"], "the owner confirmed a deploy that started nothing")
        self.forced = False
        if (decision["kind"] == "idle" and not facts.get("active_train") and facts.get("proposable")
                and facts.get("waves") and not facts.get("proposal_changed")
                and (self.approved_since_proposal(trains) or self.deployed_since_proposal(trains)
                     or self.hold_lifted_since_proposal(trains))):
            # Same waves as the last proposal, but approved again since (a blocked PR fixed and
            # re-approved) or a wave closed its deploy since (unblocking a waiting dep): new work,
            # so a new train, though the plan's summary hasn't changed.
            why = ("approved again since the last proposal" if self.approved_since_proposal(trains)
                   else "a deploy closed since the last proposal" if self.deployed_since_proposal(trains)
                   else "a hold was lifted since the last proposal")
            decision = step("propose", facts["waves"][0]["wave"], why)
        elif decision["kind"] == "idle" and not facts.get("active_train") and self.merge_owed(facts, trains):
            # SKILL.md: a held merge (nothing merged, nothing recorded) is run again at the next
            # wake while the facts are still proposable, though the proposal hasn't changed.
            decision = step("merge", facts["waves"][0]["wave"], "the proposed wave's merge was held")
        decision["facts"] = facts
        return decision

    def approved_since_proposal(self, trains):
        """An owner approval made after the last proposal (a fresh Approve, or a ship when ready fired)."""
        # By event order, not time: an Approve in the same second as the proposal still counts.
        with self.controller.lock:
            conn = self.controller.store.conn
            proposal = conn.execute("SELECT MAX(id) FROM events WHERE kind = 'train' AND event = 'propose'").fetchone()[0]
            if proposal is None:
                return False
            return conn.execute("SELECT 1 FROM approvals WHERE source IN ('page', 'trakker') AND event_id > ?",
                                (proposal,)).fetchone() is not None

    def deployed_since_proposal(self, trains):
        """A wave closed its deploy after the last proposal (and wasn't followed by an abandon):
        a waiting item that became placeable after a deploy-only wave still proposes even if the
        resulting waves match an earlier proposal."""
        saw_propose = False
        closed_after = False
        for event in trains:
            if event["event"] == "propose":
                saw_propose = True
                closed_after = False
            elif saw_propose:
                if event["event"] == "deploy" and event.get("phase") == "closed":
                    closed_after = True
                elif event["event"] == "abandon":
                    closed_after = False
        return closed_after

    def hold_lifted_since_proposal(self, trains):
        """A hold (#505) lifted after the last proposal. One set after that proposal kept its PR out of the merge, so
        the waves read the same again once it's gone."""
        lifted = False
        for event in trains:
            if event["event"] == "propose":
                lifted = False
            elif event["event"] == "merge-hold" and not event["hold"]:
                lifted = True
        return lifted

    def merge_owed(self, facts, trains):
        """A proposal whose merge is owed again: a merge-retry timer made after the last propose
        and after the last merge started, and now due. The loop writes one when a merge held (a
        busy checkout) or skipped an item only because GitHub couldn't read its PR."""
        if not (facts.get("proposable") and facts.get("waves")):
            return False
        proposal = next((event for event in reversed(trains) if event["event"] == "propose"), None)
        if proposal is None:
            return False
        starts = [event["ts"] for event in trains if event["event"] == "merge" and event.get("phase") == "started"]
        since = max([proposal["ts"], *starts])
        with self.controller.lock:
            return self.controller.store.conn.execute(
                "SELECT 1 FROM timers WHERE kind = 'merge-retry' AND created >= ? AND due <= ?",
                (since, iso(utc_now()))).fetchone() is not None

    def merge_with_writes(self, decision):
        """Hand the lane to one worker for the whole merge, including batch retries. Join before the next
        pass can settle a launch, and leave the main loop's wake and timers intact for that pass."""
        controller = self.controller
        done = threading.Event()

        def run_writes():
            while True:
                controller.write_wakeup.clear()
                if done.is_set() or controller.stopping.is_set() or controller.halted:
                    return
                if controller.loop_active():
                    delay = controller.writes.lane(self) or controller.poll_seconds
                else:
                    from .controller import SWITCH_CHECK_SECONDS
                    delay = SWITCH_CHECK_SECONDS
                controller.write_wakeup.wait(min(delay, controller.poll_seconds))

        worker = threading.Thread(target=run_writes, daemon=True)
        worker.start()
        try:
            return run_merge(decision["facts"], decision["wave"], False)
        finally:
            done.set()
            controller.write_wakeup.set()
            worker.join()

    def run_step(self, decision):
        kind = decision["kind"]
        described = {k: v for k, v in decision.items() if k != "facts"}
        if described != self.last_step and not self.dry_run:
            self.log(f"step: {kind}" + (f" wave {decision['wave']}" if decision["wave"] else "") + f": {decision['why']}")
        self.last_step = described
        # Keep the current failure open across the check. Its result on the next pass
        # resolves the notice only if the failure changed or cleared.
        live = {"wave-failed": decision.get("subject") if decision.get("failed") else None}
        if kind != "pin":
            unclean = decision.get("subject") if decision.get("unclean") else None
            live["pin-unclean"] = unclean if decision.get("transient") else None
            live["pin-failed"] = None if decision.get("transient") else unclean
        self.resolve_attention(live)
        self.check_rows()
        if kind == "idle":
            if decision.get("failed"):
                found = decision.get("failed_deploy")
                self.attention("wave-failed", decision["subject"],
                               lambda: decision["why"] + rerun_hint(decision["wave"], found), notice_kind="wave_failed",
                               cause_event_id=found[0] if found is not None else None)
            return
        if kind == "wait":
            self.ensure_timer("recheck", decision["until"], decision["why"], decision["wave"])
            # A pin-failed row carries its notice kind, pin_failed, as a wave-failed one carries wave_failed: Maestro
            # reads the two as Trakker's to repair, not urgent (#186). A pin-unclean row carries none.
            if decision.get("unclean") and decision.get("transient"):
                self.attention("pin-unclean", decision["subject"], decision["why"])
            elif decision.get("unclean"):
                self.attention("pin-failed", decision["subject"], decision["why"], notice_kind="pin_failed",
                               cause_event_id=decision.get("pin_event_id"))
            return
        if self.dry_run:
            return self.simulate(decision)
        # A deploy step also settles what already ran, so deploy_repo holds each repo itself, before it starts one.
        if self.check_repos() and kind != "deploy":
            self.ensure_timer("recheck", utc_now() + timedelta(seconds=self.recheck), REPOS_DISAGREE, decision["wave"])
            return
        try:
            if kind == "propose":
                self.propose(decision)
                decision = dict(decision, facts=self.view()[0])
            if kind in ("propose", "merge"):
                out = self.merge_with_writes(decision)
            elif kind == "pin":
                self.write_hold_reason = f"pin for wave {decision['wave']} is running"
                try:
                    out = run_pin(decision["wave"], False)
                finally:
                    self.write_hold_reason = None
                    # A replacement event automatically invalidates this deadline.
                    if decision.get("pin_event_id") is not None:
                        self.pin_backoff = (decision["pin_event_id"], utc_now() + timedelta(seconds=self.recheck))
            else:
                out = run_deploy(decision["wave"], False, SupervisedDeployRun,
                                 {"loop": self, "facts": decision.get("facts")})
                if out.get("held"):
                    # What was recorded while the step ran is still news to the next pass.
                    self.hold_examined = self.decided_through
                    self.hold_checked = utc_now().replace(microsecond=0)  # whole seconds, as its timer is stored
        except (UsageError, OSError) as error:
            self.tell_owner(f"train {kind} wave {decision['wave']} refused: {error}")
            self.log(f"{kind}: refused: {error}")
            self.ensure_timer("merge-retry" if kind in ("propose", "merge") else "recheck",
                              utc_now() + timedelta(seconds=self.recheck), str(error), decision["wave"])
            return
        if out.get("summary"):
            self.log(f"{kind}: {out['summary']}")
        for entry in out.get("tell_user") or []:
            if entry.get("attention"):
                self.attention(entry["attention"]["kind"], entry["attention"]["subject"], entry["text"],
                               entry.get("notice_kind"), cause_event_id=entry.get("cause_event_id"),
                               sent_for=entry.get("item") if entry["attention"].get("sent") else None)
                continue
            self.tell_owner(entry.get("text"), entry.get("item"), entry.get("notice_kind"),
                            cause_event_id=entry.get("cause_event_id"))
        for entry in out.get("conflicts") or []:
            self.tell_conflict_worker(entry["item"], entry.get("session"), entry.get("head"), entry.get("main"))
        if kind in ("propose", "merge"):
            self.note_merge_progress(decision["wave"], out)
        if out.get("held") and kind in ("propose", "merge", "pin"):
            retry = "merge-retry" if kind in ("propose", "merge") else "recheck"
            self.ensure_timer(retry, utc_now() + timedelta(seconds=self.recheck), str(out["held"]),
                              decision["wave"])
        if out.get("closed"):
            self.wave_closed = True
            self.controller.wake()
        if out.get("running"):
            self.controller.add_timer(self.supervise_seconds, key="supervise", wake=False)
        if out.get("ambiguous"):
            self.ambiguous_attention(out["ambiguous"]["run"])

    def check_repos(self):
        """Ask whether the project file and the hook agree on the repos (#1576, Project.repo_problems), and show it: an
        attention row and the page's problems, both gone once they agree. Returns what they disagree on."""
        problems = PROJECT.repo_problems()
        if not problems and self.controller.repo_problems != []:  # they agree again, or at the start
            if self.controller.repo_problems:
                self.log("the project file and the hook agree on the repos again")
            hold = current_hold(wave_state([event for _, event in self.numbered() if event["kind"] == "train"]))
            if hold is not None and not hold.get("wait_until"):
                # Checked again on this pass, not at its recheck: a disagreement can be behind it whatever its reason
                # says, as when GitHub was asked for the repo by the file's wrong name. The step checks every hold itself.
                self.forced = True
        elif problems and problems != self.controller.repo_problems:
            self.log(f"{REPOS_DISAGREE}: {'; '.join(problems)}")
        self.controller.repo_problems = problems
        text = f"{REPOS_DISAGREE}: {'; '.join(problems)}. No merge, pin or deploy starts until they agree."
        subject = f"repos {hashlib.sha256(text.encode()).hexdigest()[:12]}" if problems else None
        self.resolve_attention({"repos-disagree": subject})
        if problems:
            self.attention("repos-disagree", subject, text)
        return problems

    def note_merge_progress(self, wave, out):
        """Backoff for an unfinished merge: a try that merged, blocked or settled nothing and left
        the wave merging waits 1, 2, 5 and then 10 minutes for the next (an item GitHub can't read
        through an outage would otherwise be retried on every wake). Progress resets it."""
        state = wave_state([event for _, event in self.numbered() if event["kind"] == "train"])
        stuck = (state is not None and state["wave"] == wave and not state["finished"]
                 and not out.get("held")  # a busy checkout: its own retry timer (merge-retry)
                 and not (out.get("merged") or out.get("blocked") or out.get("settled")))
        # An item skipped only because its PR couldn't be read (a passing GitHub failure), or because
        # it moved or conflicts (merge.RETRIED_SKIPS), stays ready and approved: run_merge finished
        # the wave without it, so nothing else would try it again.
        unread = [entry["item"] for entry in out.get("skipped") or []
                  if str(entry.get("reason", "")).startswith(RETRIED_SKIPS)]
        if not stuck and not unread:
            self.merge_backoff = None
            return
        tries = self.merge_backoff[1] + 1 if self.merge_backoff and self.merge_backoff[0] == wave else 1
        backoff = self.merge_backoff_seconds
        delay = backoff[min(tries, len(backoff)) - 1]
        self.merge_backoff = (wave, tries, time.monotonic() + delay)
        self.controller.add_timer(delay, key="merge-backoff", wake=False)
        if unread and not stuck:
            # Persisted, so a restart still owes it (merge_owed): the next try in delay.
            self.ensure_timer("merge-retry", utc_now() + timedelta(seconds=delay),
                              f"retry {', '.join(unread)}: skipped, still approved", wave)
            self.log(f"merge: {', '.join(unread)} skipped and still approved; the next try in {delay} s")
            return
        self.log(f"merge: wave {wave} made no progress; the next try in {delay} s")

    def propose(self, decision):
        """Record the proposal: the approval view's waves."""
        waves = wave_summary(decision["facts"]["waves"])
        self.controller.commit([build_train_event("propose", items=[key for wave in waves for key in wave["items"]],
                                                  waves=waves, note=f"the controller: {len(waves)} wave(s), merging wave "
                                                                    f"{waves[0]['wave']} now")])

    # --- telling ------------------------------------------------------------------------

    def tell_owner(self, text, item=None, notice_kind=None, *, cause_event_id=None):
        """An owner notice in the outbox (what the captain told the user), once a day per text,
        with the notice kind its tell_user entry carries, if any."""
        if not text:
            return
        since = iso(datetime.now(timezone.utc) - timedelta(hours=24))
        with self.controller.lock:
            store = self.controller.store
            if store.conn.execute("SELECT 1 FROM outbox WHERE audience = 'owner' AND text = ? AND ts >= ?",
                                  (text, since)).fetchone():
                return
            store.add_outbox("owner", text, item=item, notice_kind=notice_kind, cause_event_id=cause_event_id)
        # The sender sleeps until a wake or its idle minute: wake it, or the notice waits up to that minute (#509).
        self.controller.sender_wakeup.set()

    def attention(self, kind, subject, text, notice_kind=None, *, cause_event_id=None, sent_for=None):
        """An attention row for the owner, once while it's unresolved. text may be a function, read only for a new row.
        sent_for: the item whose event already sent this owner message (#981): the row takes that message, not a
        second one, when it's found."""
        with self.controller.lock:
            store = self.controller.store
            if store.conn.execute("SELECT 1 FROM attention WHERE kind = ? AND subject = ? AND resolved IS NULL",
                                  (kind, subject)).fetchone():
                return
            text = text() if callable(text) else text
            sent = store.conn.execute(
                "SELECT id FROM outbox WHERE audience = 'owner' AND item = ? AND text = ? AND notice_kind IS ? "
                "ORDER BY id DESC LIMIT 1", (sent_for, text, notice_kind)).fetchone() if sent_for else None
            store.add_attention(kind, subject, text, notice_kind=notice_kind, cause_event_id=cause_event_id,
                                outbox_id=sent[0] if sent else None)
        self.controller.sender_wakeup.set()  # its owner message goes now, not at the sender's idle minute (#509)

    # --- the running code (#109) ----------------------------------------------------------

    def last_deploys(self):
        """{repo: (the SHA its last finished deploy put live, when, a datetime)} for each repo the train deploys."""
        found = {}
        for event in read_train_events()[1]:
            if (event.get("event") == "deploy" and event.get("phase") == "finished" and event.get("repo") in SERVICE_REPOS
                    and not moved(event["repo"]) and isinstance(event.get("sha"), str) and parse_ts(event.get("ts"))):
                found[event["repo"]] = (event["sha"], parse_ts(event["ts"]))
        return found

    def check_running(self, only=None):
        """Ask the hook what each process runs, against each repo's last deploy (only: {repo: (sha, deployed_at)}
        instead), and judge it (running.judge). A process behind or down is an urgent attention row (old-code, keyed by
        the process), once while it lasts; one that's current resolves its row. Sets when to check again. Returns
        {repo: [(process, verdict)]}, or {repo: why} for a repo the hook couldn't answer for."""
        now = utc_now()
        if only is None and self.controller.store_rows("deploy_runs", "WHERE state IN ('launching', 'running', "
                                                                      "'ambiguous')"):
            # A deploy is restarting what it checks: the check it ends with judges them. Look again a little later.
            self.running_due = now + running_lib.RECHECK_FLOOR
            self.controller.add_timer(running_lib.RECHECK_FLOOR.total_seconds(), key="running-code", wake=False)
            return {}
        deploys = only if only is not None else self.last_deploys()
        results, dues, answered = {}, [], set()
        for repo, (sha, deployed_at) in sorted(deploys.items()):
            if not running_lib.FULL_SHA.fullmatch(sha or ""):
                continue
            try:
                processes = HOOK.running_code(repo, sha, now)
            except UsageError as error:  # HookRefused included
                why = f"the hook's running-code check for {repo} at {short_sha(sha)} couldn't run: {error}"
                self.log(why)
                self.attention("old-code", f"the running-code check for {repo}",
                               f"{why}. Whether each Maestro page server, forwarder and release controller runs the "
                               "deployed code is unknown until it can.")
                results[repo] = why
                dues.append(now + running_lib.RECHECK)
                continue
            self.resolve_attention_subjects("old-code", [f"the running-code check for {repo}"])
            judged = []
            for process in processes:
                name = process["name"]
                since = self.not_current_since.setdefault(name, now)
                verdict = running_lib.judge(process, sha, max(deployed_at, since), now)
                if verdict["state"] in ("current", "halted"):
                    self.not_current_since.pop(name, None)
                judged.append((process, verdict))
            results[repo] = judged
            answered.update(process["name"] for process in processes)
            for process, verdict in judged:
                if verdict["state"] in ("behind", "down"):
                    self.attention("old-code", process["name"], running_lib.problem_text(process, verdict, repo, sha))
            # A halted one has its halt's own notice.
            self.resolve_attention_subjects("old-code", [process["name"] for process, verdict in judged
                                                         if verdict["state"] in ("current", "halted")])
            due = running_lib.next_check(judged, now)
            if due is not None:
                dues.append(due)
        if only is None and all(not isinstance(result, str) for result in results.values()):
            # A process no reply names any more (unloaded, its project gone) has nothing left to put right.
            with self.controller.lock:
                open_rows = self.controller.store.rows("attention", "WHERE kind = 'old-code' AND resolved IS NULL")
            self.resolve_attention_subjects("old-code", [
                row["subject"] for row in open_rows
                if row["subject"] not in answered and not row["subject"].startswith("the running-code check for ")])
        if only is not None and self.running_due is not None:
            dues.append(self.running_due)  # a check owed for another repo still stands
        self.running_due = min(dues) if dues else None
        if self.running_due is not None:
            self.controller.add_timer(max(1.0, (self.running_due - utc_now()).total_seconds()), key="running-code",
                                      wake=False)
        return results

    def running_note(self, repo, sha):
        """The deployed notice's clause on what runs repo's newly deployed sha (running.summary), from a check made
        now; or why it couldn't be made. None for a hook that doesn't answer running-code."""
        if not HOOK.reports_running_code() or self.dry_run:
            return None
        result = self.check_running({repo: (sha, utc_now())}).get(repo)
        if result is None:
            return None
        if isinstance(result, str):
            return result
        return running_lib.summary(result, sha)

    def resolve_attention_subjects(self, kind, subjects):
        """Resolve each unresolved row of kind for these subjects."""
        if not subjects:
            return
        with self.controller.lock:
            for subject in subjects:
                self.controller.store.conn.execute(
                    "UPDATE attention SET resolved = ? WHERE kind = ? AND subject = ? AND resolved IS NULL",
                    (now_utc(), kind, subject))

    def check_rows(self):
        """#981: a pre-merge-failed row while its PR is still ready and its latest check verdict is that failure.
        A pass, a newer check of a pushed head, or the PR leaving ready (merged, dropped) resolves it. The first pass
        after a start also opens the row of a live failure that has none: the merge run that failed it adds its row
        only once it ends, and a crash before then loses it. The owner's message went with the failure, so the row
        takes that one."""
        opening = not self.check_rows_opened and not self.dry_run
        rows = self.controller.store_rows("attention", "WHERE kind = 'pre-merge-failed' AND resolved IS NULL")
        if not rows and not opening:
            return
        self.check_rows_opened = True
        numbered, items, aliases = self.controller.fold_state_snapshot()
        trains = [event for _, event in numbered if event["kind"] == "train"]
        live = {f"{key} at {short_sha(head)}": key for key, head in held_checks(trains, aliases).items()
                if (items.get(key) or {}).get("state") == "ready"}
        self.resolve_attention_subjects("pre-merge-failed", [row["subject"] for row in rows
                                                             if row["subject"] not in live])
        if not opening or not live:
            return
        failed = {aliases.get(event["item"], event["item"]): event for event in trains
                  if event.get("event") == "check" and event.get("phase") == "failed"}
        known = {row["subject"] for row in self.controller.store_rows("attention", "WHERE kind = 'pre-merge-failed'")}
        for subject, key in live.items():
            if subject not in known:
                event = failed[key]
                self.attention("pre-merge-failed", subject, premerge.failure_text(key, event["head"], event),
                               "pre_merge_failed", sent_for=key)

    def resolve_attention(self, live):
        """Resolve each unresolved row of these kinds but the one still live (kind -> subject)."""
        with self.controller.lock:
            for kind, subject in live.items():
                self.controller.store.conn.execute(
                    "UPDATE attention SET resolved = ? WHERE kind = ? AND resolved IS NULL AND subject IS NOT ?",
                    (now_utc(), kind, subject))

    def ambiguous_attention(self, run_id):
        # Confirm can resolve the hold after the deploy step saw it. Keep the check and alert
        # under the same lock as Confirm so a stale result can't reopen it.
        with self.controller.lock:
            rows = self.controller.store_rows("deploy_runs", "WHERE id = ? AND state = 'ambiguous'", (run_id,))
            if not rows:
                return
            row = rows[0]
            self.attention("deploy-ambiguous", f"deploy run {run_id}",
                           f"deploy run {run_id} of {row['repo']} at {short_sha(row['sha'])} (wave {row['wave']}): the "
                           "controller can't tell whether it started, so the repo holds. If production and the repo's "
                           f"deploy runs show nothing started, tell Trakker to confirm it (maestro release confirm-deploy {run_id}) and it "
                           "deploys again.", notice_kind="ambiguous_deploy")

    # --- supervision and reconciliation ---------------------------------------------------

    def receipt_or_ambiguous(self, row):
        """A launching row moves to running when its receipt is there, or else to ambiguous."""
        receipt = read_json(receipt_path(row))
        if receipt is not None and isinstance(receipt.get("pid"), int):
            self.controller.update_deploy_run(row["id"], state="running", pid=receipt["pid"],
                                              pid_start=receipt.get("start"))
        else:
            self.make_ambiguous(row, "no receipt: the launch may never have started the deploy")
        return self.controller.store_rows("deploy_runs", "WHERE id = ?", (row["id"],))[0]

    def unambiguous(self, row):
        """An ambiguous row whose run turned out to be accounted for: back to running, its
        attention row resolved."""
        self.controller.update_deploy_run(row["id"], state="running")
        self.forced = True  # its hold wrote no event to say it changed: settle on this pass
        with self.controller.lock:
            self.controller.store.conn.execute(
                "UPDATE attention SET resolved = ? WHERE kind = 'deploy-ambiguous' AND subject = ? AND resolved IS NULL",
                (now_utc(), f"deploy run {row['id']}"))
        return self.controller.store_rows("deploy_runs", "WHERE id = ?", (row["id"],))[0]

    def make_ambiguous(self, row, why):
        # Confirm must resolve the first alert, even if it arrives as soon as the state changes.
        with self.controller.lock:
            self.controller.update_deploy_run(row["id"], state="ambiguous", outcome=json.dumps({"ambiguous": why}))
            self.ambiguous_attention(row["id"])

    def refresh_run_ids(self, row):
        """Record the run ids the deploy's log names. False when the hook's progress gave no
        answer: nothing is recorded, and once it has failed for PROGRESS_FAILING_SECONDS an
        attention row says so (#682). The run still settles from its exit status."""
        subject = f"deploy run {row['id']}"
        try:
            release, deploy = scan_log(row["log_path"])
        except HookRefused as error:
            self.log(f"supervise: {subject}'s run ids couldn't be read: {error}")
            since = self.progress_failing.setdefault(row["id"], time.monotonic())
            if time.monotonic() - since >= PROGRESS_FAILING_SECONDS:
                self.attention("deploy-progress", subject,
                               f"{subject} of {row['repo']} at {short_sha(row['sha'])} (wave {row['wave']}): the "
                               f"hook's progress has failed on its log for {int(PROGRESS_FAILING_SECONDS // 60)} min "
                               f"or more ({error}). The controller can't record the run ids the log names, so a "
                               "deploy that ends without an exit status holds until progress answers again. One that "
                               "exits still settles from its exit status.")
            return False
        self.progress_failing.pop(row["id"], None)
        self.resolve_attention_subjects("deploy-progress", [subject])  # one from before a restart too
        fields = {}
        if release and release != row["release_run_id"]:
            fields["release_run_id"] = release
        if deploy and deploy != row["deploy_run_id"]:
            fields["deploy_run_id"] = deploy
        if fields:
            self.controller.update_deploy_run(row["id"], **fields)
        return True

    def resolve_settled_progress(self, open_ids):
        """Resolve the deploy-progress rows of runs no longer open: nothing scans their logs again."""
        for run_id in [run_id for run_id in self.progress_failing if run_id not in open_ids]:
            self.progress_failing.pop(run_id)
        with self.controller.lock:
            rows = self.controller.store.rows("attention", "WHERE kind = 'deploy-progress' AND resolved IS NULL")
        self.resolve_attention_subjects("deploy-progress", [
            row["subject"] for row in rows if row["subject"] not in {f"deploy run {run_id}" for run_id in open_ids}])

    def reconcile(self):
        """After a start, before anything new: launching rows get their receipt or turn
        ambiguous. Running rows are left to supervise, which holds a live one and settles one
        that ended."""
        for row in self.controller.store_rows("deploy_runs", "WHERE state = 'launching'"):
            self.receipt_or_ambiguous(row)

    def supervise(self):
        """alive while a supervised deploy runs, settle when one has ended unsettled, or None."""
        verdict = None
        rows = self.controller.store_rows("deploy_runs", "WHERE state IN ('running', 'ambiguous')")
        self.resolve_settled_progress({row["id"] for row in rows})
        for row in rows:
            if row["state"] == "ambiguous" and row["pid"] is not None and read_json(exit_path(row)) is not None:
                row = self.unambiguous(row)  # its exit status arrived late: settle it
            if row["state"] == "ambiguous":
                # A receipt that turned up late (the launch was slow, or a restart came between):
                # the deploy did start, so it's supervised, never confirmed away. Only a row that
                # never recorded one: a run that had its receipt and then vanished unseen is
                # ambiguous with its receipt in place, and stays so until the owner confirms.
                if row["pid"] is not None:
                    continue
                receipt = read_json(receipt_path(row))
                if receipt is None and read_json(exit_path(row)) is not None:
                    # The launch exited before its receipt: the deploy execs only after writing it, so
                    # nothing ran, claim or no claim. Settled as such; the repo deploys again.
                    with self.controller.lock:
                        self.controller.store.update("deploy_runs", row["id"], state="confirmed", updated=now_utc(),
                                                     outcome=json.dumps({"confirmed": "the launch exited before "
                                                                                      "its receipt: nothing ran"}))
                        self.controller.store.conn.execute(
                            "UPDATE attention SET resolved = ? WHERE kind = 'deploy-ambiguous' AND subject = ? AND "
                            "resolved IS NULL", (now_utc(), f"deploy run {row['id']}"))
                    self.forced = True
                    verdict = verdict or "settle"
                    continue
                if receipt is None or not isinstance(receipt.get("pid"), int):
                    continue
                self.controller.update_deploy_run(row["id"], state="running", pid=receipt["pid"],
                                                  pid_start=receipt.get("start"))
                # As unambiguous(): its hold wrote no event to say it changed. Kept over the passes it runs
                # (supervise: alive), so the wave settles on the pass that finds it ended.
                self.forced = True
                with self.controller.lock:
                    self.controller.store.conn.execute(
                        "UPDATE attention SET resolved = ? WHERE kind = 'deploy-ambiguous' AND subject = ? AND "
                        "resolved IS NULL", (now_utc(), f"deploy run {row['id']}"))
                row = self.controller.store_rows("deploy_runs", "WHERE id = ?", (row["id"],))[0]
            self.refresh_run_ids(row)
            if read_json(exit_path(row)) is None and same_process_alive(row["pid"], row["pid_start"]):
                return "alive"
            verdict = "settle"
        return verdict

    def pin_cleanup(self):
        """The journal's open pin attempts, before any new step: True when none is left. A
        journaled process still running (a step, or the open itself) is waited for; then the
        resource is closed (the hook's pin-cleanup), and the attempt is marked deleted only if no
        journaled process of it is alive after the close. A close that fails is an attention row,
        and no pin starts until it's gone."""
        clear = True
        for attempt in self.controller.store_rows("pin_attempts", "WHERE state IN ('open', 'delete-failed')"):
            planners = self.controller.store_rows("pin_planners", "WHERE attempt_id = ? AND finished IS NULL",
                                                  (attempt["id"],))
            alive = [p for p in planners if same_process_alive(p["pid"], p["pid_start"])]
            if alive:
                if attempt["kind"] == "pre-merge" and not self.dry_run:
                    self.end_check(attempt, alive)
                self.controller.add_timer(self.supervise_seconds, key="supervise", wake=False)
                clear = False
                continue
            if self.dry_run:
                clear = False
                continue
            if attempt["kind"] == "pre-merge":
                self.cut_short(attempt)
                deleted, why = premerge.close(attempt["rule"])
                self.controller.close_pin_attempt(attempt["id"], attempt["rule"], deleted, why, kind="pre-merge")
                if not deleted:
                    self.ensure_timer("recheck", utc_now() + timedelta(seconds=self.recheck),
                                      f"retry removing {attempt['rule']}")
                    clear = False
                continue
            retry_at = parse_ts(attempt["updated"])
            if attempt["state"] == "delete-failed" and retry_at and (
                    datetime.now(timezone.utc) - retry_at).total_seconds() < self.recheck:
                clear = False  # tried and failed lately: again at the recheck, not every wake
                continue
            deleted, why = close_resource(attempt["rule"])
            self.controller.close_pin_attempt(attempt["id"], attempt["rule"], deleted, why)
            if not deleted:
                self.ensure_timer("recheck", utc_now() + timedelta(seconds=self.recheck),
                                  f"retry deleting {attempt['rule']}")
                clear = False
        return clear

    def end_check(self, attempt, alive):
        """A dead controller's pre-merge check, still running: SIGTERM, then SIGKILL after the grace."""
        detail = attempt.get("detail") or ""
        sent = parse_ts(detail[len(premerge.TERM_SENT):]) if detail.startswith(premerge.TERM_SENT) else None
        if sent is None:
            for process in alive:
                premerge.signal_process(process["pid"], signal.SIGTERM)
            self.controller.update_pin_attempt(attempt["id"], detail=premerge.TERM_SENT + now_utc())
            self.log(f"a dead controller's pre-merge check in {attempt['rule']} still ran: sent it SIGTERM")
        elif (datetime.now(timezone.utc) - sent).total_seconds() >= premerge.TERM_GRACE_SECONDS:
            for process in alive:
                premerge.signal_process(process["pid"], signal.SIGKILL)
            self.log(f"the pre-merge check in {attempt['rule']} outlived SIGTERM by "
                f"{premerge.TERM_GRACE_SECONDS} s: sent it SIGKILL")

    def cut_short(self, attempt):
        """The cut-short event(s) for a dead controller's check, once: every matching item whose last check event is
        a start (one item for a single-PR worktree, every started item of that repo in the wave for a batch)."""
        key = premerge.item_of(attempt["rule"])
        repo = premerge.repo_of_path(attempt["rule"])
        if key is None and repo is None:
            return
        latest = {}
        for event in read_train_events()[1]:
            if event.get("event") == "check":
                latest[event["item"]] = event
        targets = []
        if key is not None:
            last = latest.get(key)
            if last is not None and last.get("phase") == "started":
                targets.append((key, last))
        else:
            wave = attempt.get("wave")
            for item, last in latest.items():
                if (last.get("phase") == "started" and item.partition("#")[0] == repo
                        and (wave is None or last.get("wave") == wave)):
                    targets.append((item, last))
        if not targets:
            return
        events = []
        for item, last in targets:
            extra = {k: last[k] for k in ("batch", "run") if last.get(k) is not None}
            events.append(build_train_event("check", phase="cut-short", wave=last["wave"], item=item,
                                            head=last["head"], why="the controller died during the check", **extra))
        self.controller.commit(events)

    # --- the dry run --------------------------------------------------------------------

    def run_dry(self):
        """Plan every step from here, printing each, simulating each in the memory copy."""
        self.controller.writes.lane(self)  # an approved write's launch, refused and listed; nothing written
        self.reconcile_dry()
        problems = PROJECT.repo_problems()
        if problems:
            self.emit({"step": "stop", "why": f"{REPOS_DISAGREE}: {'; '.join(problems)}"})
            return 1
        if not self.refresh_facts():
            self.emit({"step": "stop", "why": "GitHub couldn't be read"})
            return 1
        for _ in range(DRY_RUN_MAX_STEPS):
            decision = self.decide()
            described = {k: v for k, v in decision.items() if k != "facts"}
            if decision["kind"] in ("idle", "wait"):
                self.emit({"step": decision["kind"], "wave": decision["wave"], "why": decision["why"],
                           "until": iso(decision["until"]) if decision["until"] else None})
                break
            before = self.controller.last_event_id()
            outbox_before = self.max_id("outbox")
            entry = self.simulate(decision)
            entry["writes"] = [line for _, line in self.controller.store.event_lines(before)]
            entry["messages"] = [{"to": row["recipient"] or "owner", "item": row["item"], "text": row["text"]}
                                 for row in self.controller.store_rows("outbox", "WHERE id > ?", (outbox_before,))]
            self.emit(entry)
            if entry.get("stop"):
                break
            self.last_step = described
        for release in self.controller.releases.values():
            release.run_dry(self.emit)
        refused = list(proc.REFUSED)
        self.emit({"step": "done", "refused": refused})
        return 0

    def reconcile_dry(self):
        for row in self.controller.store_rows("deploy_runs", "WHERE state IN ('launching', 'running', 'ambiguous')"):
            self.emit({"step": "note", "why": f"deploy run {row['id']} of {row['repo']} is {row['state']}: a real "
                                              "controller reconciles it before anything new starts"})
        for attempt in self.controller.store_rows("pin_attempts", "WHERE state IN ('open', 'delete-failed')"):
            self.emit({"step": "note", "why": f"{HOOK.text('cleanup-subject', rule=attempt['rule'])} is "
                                              f"{attempt['state']}: a real controller deletes it before any pin"})

    def max_id(self, table):
        with self.controller.lock:
            return self.controller.store.conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]

    def emit(self, entry):
        self.steps.append(entry)
        self.out.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.out.flush()

    def simulate(self, decision):
        """The step's commands, and the events a success would write, into the memory copy."""
        kind, wave, facts = decision["kind"], decision["wave"], decision["facts"]
        entry = {"step": kind, "wave": wave, "why": decision["why"], "commands": []}
        if kind == "propose":
            self.propose(decision)
            decision = dict(decision, kind="merge", facts=self.view()[0])
            kind, facts = "merge", decision["facts"]
            entry["then"] = "merge"
        if kind == "merge":
            self.simulate_merge(decision, facts, entry)
        elif kind == "pin":
            self.simulate_pin(wave, facts, entry)
        else:
            self.simulate_deploy(wave, facts, entry)
        return entry

    def simulate_merge(self, decision, facts, entry):
        wave = decision["wave"]
        listed = next((w for w in facts.get("waves") or [] if w.get("wave") == wave), {"items": []})
        is_join = bool(decision.get("join"))
        same_run, resumed, settled, skipped, retried, unresolved = False, [], [], [], [], {}
        # As run_merge: what Trakker holds, or what would land it, isn't added to the wave (#505).
        holds = spread_holds(self.controller.merge_holds(), lands_in(facts.get("items")))
        if is_join:
            keys = [key for key in (facts.get("active_train") or {}).get("joinable") or [] if key not in holds]
            # As run_merge records a join: the wave's items so far, then the new ones. The start
            # replaces the wave's (wave_states), so leaving them out would pin only the joiners.
            numbered = self.numbered()
            state = wave_state([event for _, event in numbered if event["kind"] == "train"])
            started_items = list(dict.fromkeys([*(state["started"].get("items") or []), *keys]))
            window_join = bool(is_window_held(state))
        else:
            keys = list(listed.get("items") or [])
            state = wave_state([event for _, event in self.numbered() if event["kind"] == "train"])
            active = facts.get("active_train") or {}
            window_join = False
            if active.get("status") == "merging" and state is not None and state["wave"] == wave:
                # A resumed run: its enrolled items stay in the wave, merged ones included, as
                # run_merge resumes it; only the ones still to merge are merged, and only what it would take is added.
                # One that landed before the run died is recorded, and the wave goes on.
                listed_rows = facts.get("items") or []
                resumed, joined, status, _, _ = refuse_active_train(
                    wave, {row["item"]: row.get("github") for row in listed_rows})
                keys = run_members(keys, resumed, joined, active.get("joinable") or [], status, wave,
                                   {row["item"]: row.get("head_oid") for row in listed_rows},
                                   {row["item"]: row["below"] for row in listed_rows if row.get("below")})
                keys = [key for key in keys if key not in holds or key in resumed]
                started_items = list(dict.fromkeys([*resumed, *keys]))
                join_wait = state["join_wait"]
                if state["merged_at"] is not None:
                    is_join = True
                    window_join = resuming_window_join(state)
                same_run = is_same_run(status, joined, started_items, resumed)
                read = {"dry_run": True, "settled": [], "skipped": [], "tell_user": []}
                unresolved = settle_dead_run(GitHub(), resumed, {"wave": wave, "members": keys},
                                             requested_join(state) if window_join else {}, set(), {}, read)
                settled = [item["item"] for item in read["settled"]]
                skipped = [item["item"] for item in read["skipped"]]
                retried = [item["item"] for item in read["skipped"] if item["reason"].startswith(RETRIED_SKIPS)]
                keys = [key for key in keys if repo_of(key) not in unresolved and key not in settled]
            else:
                keys = started_items = [key for key in keys if key not in holds]
                join_wait = current_join_wait(PROJECT)
        if not keys and not resumed and holds:
            entry.update(note="Trakker holds every PR it would merge", stop=True)
            return
        rows = {row["item"]: row for row in facts.get("items") or []}
        below = {key: row["below"] for key, row in rows.items() if row.get("below")}
        # The real merge skips these: a chain not read whole, and a PR Trakker holds or that would land one (#505).
        unread = [key for key in keys if (rows.get(key) or {}).get("chain_unread") or key in holds]
        keys, skipped = [key for key in keys if key not in unread], [*skipped, *unread]
        inside = chain_lowers(keys, below)  # they land with their chain's top (#1482)
        keys = [*chain_tops(keys, below), *(key for key in keys if key in inside)]
        events = [] if same_run else [
            build_train_event("merge", phase="started", wave=wave, items=started_items,
                              join=True if is_join else None,
                              window_join=True if window_join else None,
                              join_wait_minutes=None if is_join else join_wait,
                              **(requested_join(state) if window_join else {}))]
        messages = []
        for key in [*settled, *keys]:
            record = rows.get(key) or {}
            if key not in settled and key not in inside:
                entry["commands"].append(
                    HOOK.merge(key, record.get("head_oid"), record.get("worktree"), preview=True)["argv"])
            events.append(captain_item_event(key, "merged", f"merged, wave {wave}; a dry run, so no merge SHA"))
            messages += [(len(events) - 1, notice) for notice in merged_worker_notice(key, record)]
            owner_text = merged_owner_notice_text(key, record.get("head"), record.get("head_oid"), wave)
            messages += [(len(events) - 1, notice) for notice in owner_notice("merged", key, owner_text)]
        if unresolved:
            # As the real run: it stays unfinished until each can be read.
            entry["note"] = f"{', '.join(unresolved.values())} could not be read, so the wave stays unfinished"
            entry["stop"] = True
        else:
            events.append(build_train_event("merge", phase="finished", wave=wave, items=started_items,
                                            merged=[*settled, *keys], blocked=[], skipped=skipped))
        if events:
            self.controller.commit(events, messages=[m for _, m in messages], message_causes=[i for i, _ in messages])
        if retried and not unresolved:
            # As note_merge_progress leaves it, and already due: the plan goes on to that next try.
            self.ensure_timer("merge-retry", utc_now(), f"retry {', '.join(retried)}: skipped, still approved", wave)
        self.dry_merged.update(repo_of(key) for key in keys)
        self.dry_statuses.update({key: "merged" for key in keys})
        if not keys and not resumed:
            entry["stop"] = True

    def simulate_pin(self, wave, facts, entry):
        state, items, aliases = read_wave(wave)
        members = wave_members(state, items, aliases)
        kept = kept_pins(state)
        pins = {repo: kept.get(repo) or ((facts.get("production") or {}).get(repo) or {}).get("main_sha")
                for repo in members}
        moved = rerun_moved(state, [{"repo": repo, "sha": sha} for repo, sha in pins.items()])
        if moved:
            # As the real pin does (pin.drop_moved_rerun): the wave is dropped, and nothing is pinned.
            trains = [event for _, event in self.numbered() if event["kind"] == "train"]
            reason = moved_rerun_reason(moved, is_rerun=is_rerun_wave(state, trains))
            entry["note"] = f"it drops the wave, not pins it: {reason}"
            self.controller.commit([build_train_event("abandon", wave=wave, reason=f"not pinned: {reason}")])
            return
        rows = [{"repo": repo, "sha": pins[repo]} for repo in members if repo not in kept]
        _, preview = HOOK.pin(wave, rows, preview=True) if rows else (None, None)
        if preview:
            entry["commands"] += preview["commands"]
        problems = [f"{repo}: main could not be read" for repo, sha in pins.items() if not sha]
        entry["note"] = HOOK.text("dry-run-pin")
        self.controller.commit([build_train_event("pin", wave=wave, pins={r: s for r, s in pins.items() if s},
                                                  members=members, clean=not problems, problems=problems)])
        if problems:
            entry["stop"] = True

    def production_before(self, run, repo, sha):
        """(the commit production holds sha at already, why a deploy of sha would stop), either None: what deploy_repo
        settles before it asks for a hold."""
        record = self.github["production"][repo]
        other = next((moving["sha"] for moving in record["moving"] if moving["sha"] != sha), None)
        if run.live_update or (record["deploying"] and not other):
            return None, None  # its own deploy, still running, is previewed as done
        if other:
            return None, f"a deploy is running in {repo} at {short_sha(other)}"
        if repo in self.dry_merged:
            return None, None
        holds = production_holds(GitHub(), repo, sha, record)
        if holds is None:
            return None, f"can't read what production holds in {repo}, so nothing was started"
        return (record["prod_sha"], None) if holds else (None, run.earlier_failure(repo, sha, record["deployments"]))

    def simulate_deployed(self, repo, sha, members):
        """What GitHub would read once repo deployed sha: production there and nothing running, so every PR sha holds is
        deployed, whichever wave merged it. members' merges may be simulated ones, which it can't show."""
        record = self.github["production"][repo]
        record.update(prod_sha=sha, deploying=False, deploying_sha=None, moving=[], newer=[])
        read_compare(GitHub(), repo, record)
        self.dry_merged.discard(repo)
        self.dry_statuses.update({key: "deployed" for key in members})

    def simulate_hold(self, wave, entry, repo, sha, eff, until, reason):
        """The wave held at repo. The plan stops there, unless a PR can join the wave as the hold stands."""
        entry["held"] = {"repo": repo, "until": iso(until), "reason": reason}
        if eff and eff.get("note"):
            entry["note"] = eff["note"]
        self.controller.commit([build_train_event("deploy", wave=wave, phase="held", repo=repo, sha=sha, reason=reason,
                                                  wait_until=iso(until), window=eff.get("label") if eff else None,
                                                  dispatch=True if (eff and eff.get("dispatch")) else None)])
        if not (self.view()[0].get("active_train") or {}).get("joinable"):
            entry["stop"] = True

    def simulate_deploy(self, wave, facts, entry):
        state, items, aliases = read_wave(wave)
        pin = state["pin"]
        out = {"dry_run": True, "messages": [], "tell_user": [], "commands": [], "recorded": 0, "held": None,
               "repos": [], "deployed": [], "blocked": [], "retried": [], "wait_until": None}
        run = DeployRun(None, wave, pin["pins"], pin.get("members") or {}, state, out, facts=facts)
        # A repo that deployed, then took a simulated merge, deploys again, though its pin reads the same.
        repos = [name for name in DEPLOY_ORDER if name in pin["pins"]
                 and (name not in run.finished or name in self.dry_merged)]
        lost = [repo for repo in repos if repo in run.lost]
        if lost:
            repo = lost[0]
            reason = f"run {run.lost[repo]} from an earlier attempt is unresolved, and a real run would read it first"
            entry["held"] = {"repo": repo, "until": None, "reason": reason}
            entry["stop"] = True
            return
        before = {repo: self.production_before(run, repo, pin["pins"][repo]) for repo in repos}
        # Every repo's hold at the same moment: one hook call for the requested repos and one for the rest, as each
        # real deploy asks.
        held_by, now = {}, utc_now()
        for requested in (True, False):
            asked = [repo for repo in repos if (repo in run.requested_repos) == requested and before[repo] == (None, None)]
            if asked:
                held_by.update(HOOK.holds(asked, now, run.trains, override=pin_override(state), requested=requested,
                                          simulate=True))
        window_held = []
        for repo in repos:
            held_at, stopped = before[repo]
            if stopped:
                entry["held"] = {"repo": repo, "until": None, "reason": stopped}
                entry["stop"] = True
                return
            eff = None if held_at else run.effective_window(repo, held_by[repo] or {})
            window = eff["window"] if eff else None
            batch = run.batch_hold()
            if batch:
                other_remaining = any(name != repo for name in repos)
                until = (batch["until"] if (window and other_remaining)
                         else max([moment for moment in (window and window["until"], batch["until"]) if moment]))
                reason = "; ".join(filter(None, [eff and eff["reason"], run.batch_reason(batch)]))
                self.simulate_hold(wave, entry, repo, pin["pins"][repo], eff, until, reason)
                return
            if eff:
                window_held.append((repo, eff, window["until"]))
                continue
            sha = held_at or pin["pins"][repo]
            members = (pin.get("members") or {}).get(repo, [])
            events, messages, causes = [], [], []
            if not held_at:
                requested = repo in run.requested_repos
                worktrees, missing = run.worktrees(repo) if not requested else ([], None)
                if missing:
                    entry["held"] = {"repo": repo, "until": None, "reason": f"no worktree recorded for {missing}"}
                    entry["stop"] = True
                    return
                entry["commands"].append(HOOK.deploy(repo, sha, worktrees, requested=requested, preview=True)["argv"])
                events.append(build_train_event("deploy", wave=wave, phase="started", repo=repo, sha=sha))
            for key in members:
                record = items.get(aliases.get(key, key)) or {}
                if not run.unfinished(record, repo):
                    continue
                events.append(captain_item_event(key, "deployed", f"deployed at {sha}, wave {wave}", deploy_sha=sha))
                messages.append(outbox_message(record.get("session"), key,
                                               f"deployed {key} at {short_sha(sha)}. You can remove your worktree now.",
                                               notice_kind="deployed"))
                causes.append(len(events) - 1)
                for notice in owner_notice("deployed", key, f"{key} deployed at {short_sha(sha)} (wave {wave})"):
                    messages.append(notice)
                    causes.append(len(events) - 1)
            events.append(build_train_event("deploy", wave=wave, phase="finished", repo=repo, sha=pin["pins"][repo],
                                            reason="production already held it" if held_at
                                            else "a dry run: assumed deployed"))
            self.controller.commit(events, messages=messages, message_causes=causes)
            self.simulate_deployed(repo, sha, [aliases.get(key, key) for key in members])
        if window_held:
            repo, held, until = min(window_held, key=lambda item: item[2])
            self.simulate_hold(wave, entry, repo, pin["pins"][repo], held, until, held["reason"])
            return
        _, items, aliases = read_wave(wave)
        self.controller.commit([build_train_event("deploy", wave=wave, phase="closed")],
                               messages=[complete_notice(wave, {**run.prior_finished_pins, **pin["pins"]},
                                                         deployed_shas(items, aliases, pin.get("members") or {},
                                                                       pin["pins"]))])
