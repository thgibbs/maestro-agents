"""The pin: the hook's checks run under the journal, and `train pin`, `override`, `deploy-now`, `abandon` and
`request`."""

import argparse
import json
import os
import secrets
import select
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, closing
from datetime import datetime, timezone

from . import plans, proc, ui_publish
from .common import (
    DEPLOY_ORDER, MERGE_ONLY_REPOS, HOOK, OWNER, PROJECT, REPO_NAMES, SERVICE_REPOS, UI_RELEASE_REPOS, HookRefused,
    state_dir, parse_ts, take_lock, moved, pin_sidecar_path, MAESTRO_PAGE, short_sha, UsageError, write_json_atomic,
)
from .ledger import (
    FULL_SHA, RERUN_BY, append_event, append_events, batch_excluded_items, fold, held_checks, is_finished, is_pr_item,
    merge_holds,
    override_reason_problem, read_train_events, retrying_checks,
)
from .waves import CONFLICT_SKIP, dep_satisfied, item_sort_key, lands_in, repo_of, spread_holds
from .trainstate import (
    WaveGone, active_train, active_train_reason, deploy_phase, kept_pins, pin_deploy_now, pin_id, pin_override,
    wave_fence, wave_states,
)
from .failures import safe_line
from .facts import build_facts, deploy_range_problem, derive_status, gather_github, undeployed_work
from .github import GitHub, resumable_record
from .captain import build_train_event
from .project import DEFAULT_JOIN_WAIT_MINUTES
from .client import UNKNOWN_EXIT, UNREACHABLE_EXIT, ControllerUnreachable, OutcomeUnknown, call, controller_socket


# ---------------------------------------------------------------------------
# The pin and the deploy. Deploying belongs to the project's scripts, as its hook plans them;
# this only decides what to hand them and what came back.

# How long after a wave first finishes merging its deploy may wait for more of the
# owner's work in its repos to join it. Anchored to that moment, so nothing extends it. A wave
# waits what its first start stored (project.json's join_wait_minutes, #1333), and one from
# before that stored none waits this.
BATCH_WAIT_MINUTES = DEFAULT_JOIN_WAIT_MINUTES
# The repos a deploy hold of the owner's may be overridden for (the hook's override_repos).
OVERRIDE_REPOS = tuple(PROJECT.config["override_repos"])
# The field train pin's output reports the pin's resource under (the hook's pin_key).
PIN_KEY = PROJECT.config["pin_key"]
# A failed check's output kept beside the deploy logs (#118): the last this many characters of its
# stderr and of its stdout, since the pin's resource (a worktree, say) goes with its cleanup.
PIN_LOG_TAIL = 64 * 1024


def utc_now():
    """The clock the holds are judged by. TRAIN_UTC_NOW fixes it for tests."""
    fixed = parse_ts(os.environ.get("TRAIN_UTC_NOW"))
    return fixed or datetime.now(timezone.utc)


def batch_pending(items, aliases, wave_items, repos, failed=(), stacked=(), below=None, conflicting=()):
    """[{item, state, why}] for each item in these repos that could still join a wave of
    wave_items: approved and not merged, waiting for the owner's Approve, or building,
    with an ETA or without (#1536). Not one whose after names an item of the wave, directly or through
    other items: it can't merge until the wave deploys, so waiting for it would wait for
    itself. Not an approved one in failed either, whose last pre-merge check failed (#981): it
    joins only after a push, which the wave needn't wait for. Not a stacked PR in stacked
    either (#1204): it targets a non-main branch and can't merge into main to join the wave. Nor one whose chain can't
    join whole (#1482): below maps a PR to the open ones its branch contains, and conflicting has the
    approved chain tops that conflict with main."""
    below = below or {}
    landed = ("merged", "deployed")
    contained = {key: [lower for lower in lowers if (items.get(lower) or {}).get("state") not in landed]
                 for key, lowers in below.items()}
    in_wave = {aliases.get(item, item) for item in wave_items}
    stacked_keys = {aliases.get(item, item) for item in stacked}

    def needs_wave(key, seen):
        # A dep stops the wait only if it needs the wave deployed: a ws dep is done once
        # merged (dep_satisfied), so it ends its chain. The ledger's state stands in for
        # GitHub's here; the merge itself still asks GitHub. seen ends a cycle.
        for dep in (aliases.get(dep, dep) for dep in (items.get(key) or {}).get("after") or []):
            if dep in seen:
                continue
            seen.add(dep)
            if dep_satisfied(dep, {dep: items.get(dep, {}).get("state")}):
                continue
            if dep in in_wave or needs_wave(dep, seen):
                return True
        return any(lower not in seen and needs_wave(lower, {*seen, lower}) for lower in contained.get(key, ()))

    # A worktree a PR item has noted: a bare item still there is the same work, not more.
    pr_worktrees = {record.get("worktree") for key, record in items.items() if is_pr_item(key)} - {None}
    pending = []
    for key in sorted(items, key=item_sort_key):
        record = items[key]
        state = record.get("state")
        repo = repo_of(key)
        if repo is None and state == "building" and record.get("worktree") not in pr_worktrees:
            # Before its PR, work is a bare `<repo>-<worktree>` item, and it can be building.
            repo = key.split("-", 1)[0]
        if repo not in repos or moved(repo) or needs_wave(key, {key}) or key in stacked_keys:
            continue
        if state == "ready" and (key in failed or key in conflicting):
            continue
        if state == "ready":
            why = "approved, not merged yet"
        elif state == "pr-open":
            why = "waiting for your Approve"
        elif state == "building":
            eta = record.get("eta")
            why = f"building, ETA {eta}" if isinstance(eta, str) and eta.strip() else "building, no ETA"
        else:
            continue
        pending.append({"item": key, "state": state, "why": why})
    # An approved PR above one holds it, as in waves.approved_above.
    above = {}
    for top, lowers in contained.items():
        record = items.get(top) or {}
        if (record.get("state") == "ready" or record.get("train_blocked")) and not needs_wave(top, {top}):
            for lower in lowers:
                above.setdefault(lower, []).append(top)
    while True:
        can = {entry["item"] for entry in pending}
        kept = [entry for entry in pending if can.issuperset(contained.get(entry["item"], ()))
                and (entry["item"] not in above or can.intersection(above[entry["item"]]))]
        if len(kept) == len(pending):
            return pending
        pending = kept


def without_held(items, aliases, trains, facts):
    """items for batch_pending, with each PR Trakker holds (#505), and each PR whose merge would land it, reading
    blocked: a merged wave doesn't wait for them, and does for the ones below."""
    holds = spread_holds(merge_holds(trains, items, aliases), lands_in((facts or {}).get("items")))
    return {**items, **{key: dict(items[key], state="blocked", train_blocked=False)
                        for key in holds if key in items}}


def join_excluded(items, aliases, trains, wave, facts):
    """batch_pending's failed: {PR: head} for those that can't join merged wave: its check failed (#981) or couldn't run
    (#988) at the head facts read, or it was approved after a combined check began (#1040). A push since the check frees
    it, as the planner has it; with no head read, the check counts."""
    heads = {row["item"]: row.get("head_oid") for row in (facts or {}).get("items") or []}
    checked = {**held_checks(trains, aliases), **retrying_checks(trains, aliases)}
    return {**{key: head for key, head in checked.items() if (heads.get(key) or head) == head},
            **batch_excluded_items(items, aliases, trains, wave)}


def chain_facts(facts):
    """batch_pending's below and conflicting, from facts (#1482)."""
    below = {row["item"]: row["below"] for row in (facts or {}).get("items") or [] if row.get("below")}
    return {"below": below, "conflicting": {entry["item"] for entry in (facts or {}).get("excluded") or []
                                            if entry["item"] in below and entry["reason"].startswith(CONFLICT_SKIP)}}


def hhmm_utc(moment):
    return moment.strftime("%H:%M UTC")


def iso_utc(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def wave_members(state, items, aliases):
    """Service repo -> the wave's items merged and waiting to deploy, in deploy order. The
    owner's requested deploy has every repo it named, with or without items, and its items
    are the ones not yet deployed or dropped, a failed wave's blocked ones included. A PR of another
    repo that joined it during a window hold (#1479) is a wave's item like any other."""
    started = state["started"]
    named = (started.get("repos") or []) if started.get("requested") else []
    members = {repo: [] for repo in named}
    for item in dict.fromkeys(started.get("items", [])):
        key = aliases.get(item, item)
        record_state = items.get(key, {}).get("state")
        if repo_of(key) in named:
            if not is_finished(items.get(key, {}), key):
                members[repo_of(key)].append(key)
        elif repo_of(key) in SERVICE_REPOS and record_state == "merged":
            members.setdefault(repo_of(key), []).append(key)
    return {repo: sorted(members[repo], key=item_sort_key) for repo in DEPLOY_ORDER if repo in members}


def read_wave(number):
    """(wave state, items, aliases) when number is the wave last merged. Raises UsageError. The state carries
    instance, which wave the ledger started it as (its place in wave_states), for wave_fence."""
    events, trains = read_train_events()
    items, aliases = fold(events)
    states = wave_states(trains)
    state = states[-1] if states else None
    if state is None or state["wave"] != number:
        raise UsageError(f"wave {number} is not the wave last merged")
    return dict(state, instance=len(states)), items, aliases


def refuse_settled_wave(state, number):
    """A wave that was abandoned, failed or closed goes no further. Raises UsageError."""
    if state["abandoned"]:
        raise UsageError(f"wave {number} was abandoned: {state['abandoned'].get('reason')}")
    if deploy_phase(state, "closed"):
        raise UsageError(f"wave {number} is already closed")
    failed = deploy_phase(state, "failed")
    if failed:
        raise UsageError(f"wave {number}'s deploy failed in {failed.get('repo')}: {failed.get('reason')}. "
                         f"It holds until `train abandon --wave {number} --reason TEXT`")


# --- The pin's plan -------------------------------------------------------------
#
# The hook plans the pin's checks (its pin command): a resource opened first (the "open" step),
# a step per repo, and the cleanup that closes the resource again. They run here, so the
# controller's journal sees each before it can leave anything behind. What each outcome means
# is the hook's pin-result, asked once every step has run.

# The gate a journaled child waits behind: it reads one line from stdin (a pipe from the
# controller) and runs its command only if that line is "go". The controller writes it after the
# child's pid and start time are committed. A controller that dies first closes the pipe, so the
# child reads end of file and exits 125 without running anything: no resource opened, no step,
# that the journal doesn't know about.
GATE_SCRIPT = 'IFS= read -r go || exit 125; [ "$go" = go ] || exit 125; exec "$@" </dev/null'
GATE_REFUSED = 125


def gated_popen(argv, journal, label, **kwargs):
    """argv, started behind GATE_SCRIPT and journaled before it may run: (the child, or None with
    why it couldn't start). The pid journaled is the gate's, which exec keeps for argv."""
    try:
        child = proc.popen(["/bin/sh", "-c", GATE_SCRIPT, "sh", *argv], stdin=subprocess.PIPE, **kwargs)
    except OSError as error:
        return None, str(error)
    try:
        journal.planner(label, child.pid)
    except BaseException:
        child.kill()  # never opened: kill and reap it, gate shut
        child.wait()
        raise
    try:
        child.stdin.write("go\n")
        child.stdin.close()
    except OSError:
        pass
    child.stdin = None  # communicate must not touch it again
    return child, None


def run_guarded(step, journal=None):
    """(worked, why not) for a step that opens or closes the pin's resource. With the
    controller's journal, the call's pid is journaled as it starts, as a planner's is: an open
    that outlives a killed controller would otherwise open it again after the restart's cleanup
    closed it."""
    env = dict(os.environ, **(step.get("env") or {}))
    label = step["label"]
    try:
        if journal is None:
            result = proc.run(step["argv"], cwd=step.get("cwd"), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=env, stdin=subprocess.DEVNULL, timeout=step["timeout"])
            code, stderr = result.returncode, result.stderr
        else:
            child, why = gated_popen(step["argv"], journal, label, cwd=step.get("cwd"), stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env)
            if child is None:
                return False, why
            try:
                _, stderr = child.communicate(timeout=step["timeout"])
            except BaseException:
                child.kill()
                child.wait()
                raise
            finally:
                if child.returncode is not None:
                    journal.planner_done(label, child.pid)
            code = child.returncode
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)
    if code != 0:
        return False, safe_line((stderr.strip().splitlines() or [f"exited {code}"])[-1])
    return True, None


def die_on_signal(signum, _frame):
    # Becomes SystemExit, so the finally that closes the pin's resource runs.
    sys.exit(128 + signum)


# The controller's pin journal, or None. When set it's told, before each external call, what
# the call may leave behind: journal.rule(wave, rule) before the resource is opened,
# journal.planner(label, pid) as each step starts, journal.planner_done(label, pid) when it
# ends, and journal.closed(rule, deleted, why) after the cleanup. A restart reads it to wait for
# a step still running and close a resource a crash left open, which the finally here can't
# do for a process that was killed. With it, run_pin_plan installs no signal handlers: the
# controller runs it off its main thread, where Python can't, and owns its signals itself.
PIN_JOURNAL = None


def run_pin_plan(plan, rows, out, wave=None):
    """Run the hook's pin plan: {repo: outcome} for each planned step, for the hook's
    pin-result. The resource is closed whatever happens here: a failed step, an exception or a
    signal."""
    outcomes = {}
    if plan is None:
        return outcomes
    rule = plan["resource"]
    out["commands"].extend(plan["commands"])
    out[PIN_KEY] = {"rule": rule, "opened": False, "deleted": False}
    if out["dry_run"]:
        for step in plan["steps"]:
            outcomes[step["repo"]] = {"dry_run": True}
        return outcomes
    journal = PIN_JOURNAL
    if journal is not None:
        journal.rule(wave, rule)  # before anything that could open it
        previous = {}
    else:
        previous = {number: signal.signal(number, die_on_signal) for number in (signal.SIGTERM, signal.SIGHUP)}
    try:
        opened, why = run_guarded(plan["open"], journal)
        out[PIN_KEY]["opened"] = opened
        for step in plan["steps"]:
            if not opened:
                outcomes[step["repo"]] = {"opened": False, "why": why or "it could not be opened"}
                continue
            outcomes[step["repo"]] = run_planner(step, journal)
    finally:
        # Tried even after a failed open, which may have got as far as making the
        # resource exist. Nothing may interrupt this: it is what closes it again.
        if journal is None:
            for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                signal.signal(number, signal.SIG_IGN)
        deleted, why = run_guarded(plan["cleanup"])
        out[PIN_KEY]["deleted"] = deleted
        if journal is not None:
            journal.closed(rule, deleted, why)
        if not deleted:
            out["tell_user"].append({"text": plan["left_open"].format(why=why)})
        if journal is None:
            signal.signal(signal.SIGINT, signal.default_int_handler)
            for number, handler in previous.items():
                signal.signal(number, handler)
    return outcomes


def close_resource(resource):
    """(closed, why not) for a resource a pin attempt left open, from its journaled name: the
    hook's pin-cleanup step, run guarded. A hook that won't say how leaves it open, said why."""
    try:
        step = HOOK.pin_cleanup(resource)
    except HookRefused as error:
        return False, str(error)
    return run_guarded(step)


# How long a timed-out pin's pipes are drained: a child can keep them open after the pin is killed.
DRAIN_SECONDS = 30


def run_planner(step, journal=None):
    """Run a step, journaling the PID before it may start. A pre-merge check owns a session and its output files:
    its leader's exit ends the check even if one of its descendants still has stdout or stderr open."""
    with ExitStack() as stack:
        grouped = bool(step.get("new_session"))
        stdout = stderr = subprocess.PIPE
        if grouped:
            try:
                stdout, stderr = (stack.enter_context(
                    tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace")) for _ in range(2))
            except OSError as error:
                return {"capture_error": f"could not open check output files: {error}"}
        options = dict(cwd=step.get("cwd"), stdout=stdout, stderr=stderr, text=True, encoding="utf-8",
                       errors="replace", env=dict(os.environ, **(step.get("env") or {})), start_new_session=grouped)
        if journal is not None:
            child, why = gated_popen(step["argv"], journal, step["label"], **options)
            if child is None:
                return {"code": None, "stdout": "", "stderr": why}
        else:
            try:
                child = proc.popen(step["argv"], stdin=subprocess.DEVNULL, **options)
            except OSError as error:
                return {"code": None, "stdout": "", "stderr": str(error)}
        try:
            if grouped:
                return finish_check(child, step, stdout, stderr)
            try:
                out, err = child.communicate(timeout=step["timeout"])
            except subprocess.TimeoutExpired:
                child.kill()
                try:
                    child.communicate(timeout=DRAIN_SECONDS)
                except subprocess.TimeoutExpired:
                    child.stdout.close()
                    child.stderr.close()
                    child.wait()
                return {"code": None, "stdout": "", "stderr": f"no result after {step['timeout']} seconds"}
            except BaseException:
                child.kill()
                child.wait()
                raise
            return {"code": child.returncode, "stdout": out, "stderr": err}
        finally:
            if journal is not None and child.returncode is not None:
                journal.planner_done(step["label"], child.pid)


def wait_for_check_exit(pid, timeout):
    """Wait for the direct child to exit, leaving its PID reserved until the group has been signaled."""
    waitid = getattr(os, "waitid", None)
    if waitid is None:  # older macOS Python builds
        event = select.kevent(pid, filter=select.KQ_FILTER_PROC,
                              flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)
        with closing(select.kqueue()) as queue:
            try:
                return bool(queue.control([event], 1, timeout))
            except ProcessLookupError:  # the child exited before registration
                return True
    deadline = time.monotonic() + timeout
    while not waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))
    return True


def check_group_running(pgid, timeout):
    """Whether the group still has live processes. An unreadable sample does not end the grace early."""
    try:
        result = proc.run(["ps", "-axo", "pgid=,stat="], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return True
    if result.returncode != 0:
        return True
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == str(pgid) and not fields[1].startswith("Z"):
            return True
    return False


def finish_check(child, step, stdout, stderr):
    def signal_group(signum):
        try:
            os.killpg(child.pid, signum)
        except (ProcessLookupError, PermissionError):
            # macOS can return EPERM when only the unreaped group leader remains.
            pass

    try:
        cut = step.get("cut")
        deadline = time.monotonic() + step["timeout"]
        done = False
        while cut is None or not cut.is_set():
            remaining = max(0, deadline - time.monotonic())
            # A graceful controller stop can interrupt this wait even if the check ignores SIGTERM.
            interval = min(remaining, 0.25) if cut is not None else remaining
            done = wait_for_check_exit(child.pid, interval)
            if done or interval == remaining:
                break
        stopped = cut is not None and cut.is_set()
        grace = step.get("term_grace", 0)
        if grace and (stopped or not done):
            signal_group(signal.SIGTERM)
            deadline = time.monotonic() + grace
            while (remaining := deadline - time.monotonic()) > 0:
                if not check_group_running(child.pid, remaining):
                    break
                time.sleep(max(0, min(0.1, deadline - time.monotonic())))
    finally:
        # Do this on every exit, while the unreaped leader still owns the group ID.
        signal_group(signal.SIGKILL)
        child.wait()
    try:
        stdout.seek(0)
        stderr.seek(0)
        out, err = stdout.read(), stderr.read()
    except OSError as error:
        return {"capture_error": f"could not read check output files: {error}"}
    if not done and not stopped:
        return {"code": None, "stdout": out, "stderr": f"{err}\nno result after {step['timeout']} seconds"}
    return {"code": child.returncode, "stdout": out, "stderr": err}


def pin_log_path(wave, repo):
    name = f"pin-wave{wave}-{repo}-{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}-{secrets.token_hex(2)}.log"
    return os.path.join(state_dir(), "logs", name)


# keep_failed_output's lines only say where a failed check's output went. They're never a reason the
# pin failed, so the loop's retry rule leaves them out (loop.pin_problems_retryable).
PIN_LOG_NOTES = ("the check's output is kept in", "the check's output couldn't be kept")


def keep_failed_output(wave, outcomes):
    """Writes the tail of each check that ran to a non-zero exit (PIN_LOG_TAIL of its stderr, then
    of its stdout) under logs/ beside the ledger, so the owner, the worker and Maestro can read
    which test failed once the cleanup removed the resource. Returns a problem line naming each
    file, or why it couldn't be written. A check that never opened or didn't finish keeps
    nothing: its own problem says so."""
    problems = []
    for repo, outcome in outcomes.items():
        code = outcome.get("code")
        if not isinstance(code, int) or code == 0:
            continue
        path = pin_log_path(wave, repo)
        parts = [f"wave {wave}'s check of {repo} exited {code}"]
        for stream in ("stderr", "stdout"):
            text = outcome.get(stream) or ""
            cut = len(text) > PIN_LOG_TAIL
            parts.append(f"--- {stream}" + (f" (its last {PIN_LOG_TAIL} characters)" if cut else "") + " ---")
            parts.append(text[-PIN_LOG_TAIL:].rstrip("\n"))
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(parts) + "\n")
        except OSError as error:
            problems.append(f"{repo}: {PIN_LOG_NOTES[1]}: {error}")
            continue
        problems.append(f"{repo}: {PIN_LOG_NOTES[0]} {path}")
    return problems


# --- The pin ---------------------------------------------------------------------

def landed_open(key, record, prod):
    """Whether a member GitHub still calls open is in main anyway (#193): the controller recorded it merged under a
    GitHub server error, and its merge commit or head is among the commits main has that production lacks. GitHub can
    show such a PR open for a while (maestro#192)."""
    record = record or {}
    commits = {c.get("sha") for c in ((prod or {}).get("compare") or {}).get("commits") or [] if isinstance(c, dict)}
    return (record.get("state") == "merged"
            and any(sha in commits for sha in (record.get("merge_sha"), record.get("head")) if isinstance(sha, str)))


def resuming(github, repos):
    """github, with each of repos whose only moving Deployment is a statusless record of main's SHA read as not
    deploying (#837): the request or pin of that SHA is what deploy-live finishes it with. Only here: facts and the
    proposals that would move main past it keep the hold (#837 review)."""
    production = dict(github["production"])
    for repo in repos:
        prod = production.get(repo)
        if prod and prod.get("deploying") and resumable_record(prod, repo, prod.get("main_sha")):
            production[repo] = {**prod, "deploying": False, "resumable_sha": prod["main_sha"]}
    return {**github, "production": production}


def checked_repos(rows, events, gh=None):
    """#981: the pinned repos whose main tree, read from GitHub, is the tree the pre-merge check of the repo's last
    recorded merge passed (that merged event's checked_tree). Anything else, an unread tree included, isn't."""
    last = {}
    for event in events:
        if event.get("state") == "merged" and is_pr_item(event.get("item", "")):
            last[repo_of(event["item"])] = event.get("checked_tree")
    wanted = [row for row in rows if row.get("sha") and last.get(row["repo"])]
    if not wanted:
        return []
    gh = gh or GitHub()
    checked = []
    for row in wanted:
        repo = row["repo"]
        commit = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/git/commits/{row['sha']}", f"tree of {repo} main",
                         ("repo", repo))
        tree = ((commit or {}).get("tree") or {}).get("sha")
        if tree == last[repo]:
            if repo in UI_RELEASE_REPOS and ui_publish.read_tested_digest(state_dir(), tree) is None:
                continue
            checked.append(repo)
    return checked


def pin_row(repo, members, facts, github, items=None):
    """One repo of the pin and what stands in the way of deploying it."""
    entry = facts["production"].get(repo) or {}
    prod = github["production"].get(repo) or {}
    problems = []
    sha = entry.get("main_sha")
    if not sha:
        problems.append(f"{repo}: main could not be read")
    if prod.get("deploying"):
        problems.append(f"{repo}: a deploy is running at {short_sha(prod.get('deploying_sha'))}, "
                        "so what would ship can't be known yet")
    range_problem = deploy_range_problem(prod)
    if range_problem:
        problems.append(f"{repo}: deploy range {range_problem}")
    for text, scope in zip(github["errors"], github.get("error_scopes") or []):
        if scope is None or scope == ("repo", repo) or scope[0] == "authors":
            problems.append(f"{repo}: GitHub error: {text}")
    for key in members:
        status = derive_status(key, github["ledger_prs"].get(key), github["production"])
        if status == "open" and landed_open(key, (items or {}).get(key), prod):
            continue
        if status not in ("merged-undeployed", "deployed") and not prod.get("deploying"):
            problems.append(f"{key}: GitHub says {status}, so it can't be shown to be in {short_sha(sha)}")
    mine = entry.get("mine") or []
    row = {
        "repo": repo,
        "repo_name": REPO_NAMES[repo],
        "sha": sha,
        "production_sha": entry.get("prod_sha"),
        "in_sync": bool(entry.get("in_sync")),
        "my_prs": [{"item": key,
                    "title": next((m.get("title") for m in mine if m["item"] == key), None)} for key in members],
        "my_other_prs": [m for m in mine if m["item"] not in members],
        "riders": entry.get("riders") or [],
        "unattributed": entry.get("unattributed") or [],
    }
    return row, problems


def pin_text(number, rows, problems, warning, dry_run=False, pin=None, lines_by_repo=None, kept=None):
    if dry_run:
        first = HOOK.text("pin-dry-run", wave=number)
    else:
        first = (f"Wave {number}: pinned (pin {pin}); it deploys when clear." if not problems
                 else f"Wave {number}: NOT CLEAN, so it won't deploy.")
    lines = [first]
    for problem in problems:
        lines.append(f"  - {problem}")
    for row in rows:
        production = "production unknown" if not row["production_sha"] else (
            "already in production" if row["in_sync"] else f"production {short_sha(row['production_sha'])}")
        lines.append(f"{row['repo']} {short_sha(row['sha'])} ({production})")
        for label, entries in (("your PR", row["my_prs"]), ("also yours", row["my_other_prs"])):
            lines += [f"  {label}: {entry['item']} {entry.get('title') or ''}".rstrip() for entry in entries]
        lines += [f"  rider: {entry['item']} by {entry.get('author') or 'unknown'}: {entry.get('title') or ''}".rstrip()
                  for entry in row["riders"]]
        lines += [f"  unattributed: {short_sha(entry['sha'])} by {entry.get('author') or 'unknown'}: "
                  f"{entry.get('message') or ''}".rstrip() for entry in row["unattributed"]]
        lines += (lines_by_repo or {}).get(row["repo"]) or []
    lines += [f"{repo} {short_sha(sha)} (as requested; it waits for its window)" for repo, sha in (kept or {}).items()]
    if warning:
        lines.append(f"WARNING: {warning}")
    if not dry_run:
        lines.append("The deploy ships exactly these SHAs." if not problems
                     else "It won't deploy. Fix these and pin again.")
    return "\n".join(lines)


def cmd_pin(args):
    """Pin each wave repo's main, run the hook's checks and print what the deploy will ship."""
    try:
        out = run_pin(args.wave, args.dry_run)
    except (UsageError, OSError) as error:
        print(f"train pin: {error}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def run_pin(wave, dry_run):
    """train pin's work: its output, or UsageError (or OSError) when it refuses with nothing done."""
    args = argparse.Namespace(wave=wave, dry_run=dry_run)
    out = {"dry_run": args.dry_run, "wave": args.wave, "held": None, "nothing_to_deploy": False, "clean": False,
           "pin_id": None, "pins": {}, "repos": [], "problems": [], "warning": None, "prompt": "", PIN_KEY: None, "checkout": None,
           "messages": [], "tell_user": [], "commands": [], "recorded": 0, "github_calls": 0, "errors": [],
           "summary": ""}
    lock = None
    try:
        if not args.dry_run:
            lock = take_lock()
        state, items, aliases = read_wave(args.wave)
        if not state["finished"]:
            raise UsageError(f"wave {args.wave} is still merging: run train merge to the end first")
        refuse_settled_wave(state, args.wave)
        if state["deploys"] and not (
            state["started"].get("window_join") is True
            and (state["pin"] is None or not state["pin"].get("clean"))
        ):
            raise UsageError(f"wave {args.wave} has started deploying, so its pins stand: `train deploy --wave "
                             f"{args.wave}` resumes it")
    except BaseException:
        if lock:
            lock.close()
        raise
    try:
        return pin_locked(args, out, state, items, aliases)
    except WaveGone as gone:
        # Abandoned (or replaced) while the checks ran: its pin isn't written, so it can't attach to another wave.
        out.update(clean=False, pin_id=None, recorded=0, summary=f"wave {args.wave}: nothing pinned: {gone}")
        return out
    finally:
        if lock:
            lock.close()


def pin_locked(args, out, state, items, aliases):
    members = wave_members(state, items, aliases)
    if not members:
        out["nothing_to_deploy"] = True
        out["summary"] = f"wave {args.wave}: nothing to deploy, so nothing pinned"
        return out

    held = plans.drive(HOOK.prepare("pin", out))
    if held:
        out["held"] = held
        out["tell_user"].append({"text": held, "notice_kind": "held_problem"})
        out["summary"] = f"wave {args.wave}: held: {held}"
        return out

    events, trains = read_train_events()
    items, aliases = fold(events)
    now = utc_now()
    github = resuming(gather_github(items, aliases), members)
    facts = build_facts(items, aliases, trains, github, datetime.now(timezone.utc))
    kept = kept_pins(state)  # a requested deploy's, pinned and checked before other repos' PRs joined its wave (#1479)
    rows, problems = [], []
    for repo, keys in members.items():
        if repo in kept:
            continue
        row, row_problems = pin_row(repo, keys, facts, github, items)
        rows.append(row)
        problems += row_problems
    problems = list(dict.fromkeys(problems))
    recovered_pub = {}
    if UI_RELEASE_REPOS and not out["dry_run"]:
        repo_roots = PROJECT.config.get("repo_roots") or {}
        def _gh_factory(r):
            return ui_publish.GitHubPublisher(OWNER, REPO_NAMES[r])
        for row in rows:
            repo = row["repo"]
            if repo in UI_RELEASE_REPOS and repo in repo_roots:
                recovered_pub.update(
                    ui_publish.reconcile_moved_main(
                        state_dir(), repo_roots[repo], state, [row], github_factory=_gh_factory,
                    )
                )
    recovery_holds = {repo: res for repo, res in recovered_pub.items() if not res.get("ok")}
    moved = {repo: pair for repo, pair in rerun_moved(state, rows).items() if repo not in recovered_pub}
    if moved and not recovery_holds:
        return drop_moved_rerun(args, out, moved, github, state, trains)
    if recovery_holds:
        for repo, res in recovery_holds.items():
            if res.get("retryable"):
                problems.append(f"{repo}: UI release publication transient GitHub error: {res.get('reason')}")
            else:
                problems.append(f"{repo}: UI release publication held: {res.get('reason')}")
        judged = {"problems": [], "warning": None, "lines": {}}
    elif not rows:
        judged = {"problems": [], "warning": None, "lines": {}}  # only merge-only PRs joined: nothing new to check
    else:
        checked = checked_repos(rows, events)
        for repo, res in recovered_pub.items():
            if res.get("ok") and repo not in checked:
                checked.append(repo)
        if checked:
            out["checked"] = checked
        fields, plan = HOOK.pin(args.wave, rows, dry_run=out["dry_run"], checked=checked)
        for row in rows:
            row.update(fields.get(row["repo"]) or {})
        outcomes = run_pin_plan(plan, rows, out, args.wave)
        judged = HOOK.pin_result(args.wave, rows, outcomes, now, trains, dry_run=out["dry_run"])
        problems += judged["problems"]
        if judged["problems"] and not out["dry_run"]:
            # Only for a pin the hook already judged unclean, so the line never makes one unclean.
            problems += keep_failed_output(args.wave, outcomes)

    if UI_RELEASE_REPOS and not out["dry_run"] and not problems:
        repo_roots = PROJECT.config.get("repo_roots") or {}
        for row in rows:
            repo = row["repo"]
            if repo not in UI_RELEASE_REPOS or not row.get("sha"):
                continue
            if repo in recovered_pub:
                res = recovered_pub[repo]
            else:
                checkout = repo_roots.get(repo)
                if not checkout:
                    problems.append(f"{repo}: UI release publication held: no repo_roots entry configured")
                    continue
                gh_pub = ui_publish.GitHubPublisher(OWNER, REPO_NAMES[repo])
                res = ui_publish.publish_repo(
                    state_root=state_dir(),
                    checkout=checkout,
                    repo=repo,
                    wave_state=state,
                    source_sha=row["sha"],
                    github=gh_pub,
                    check_active=wave_fence(args.wave, state["instance"]),
                )
            if not res.get("ok"):
                if res.get("retryable"):
                    problems.append(f"{repo}: UI release publication transient GitHub error: {res.get('reason')}")
                else:
                    problems.append(f"{repo}: UI release publication held: {res.get('reason')}")
                if res.get("needs_publish_consent"):
                    out["needs_publish_consent"] = res["needs_publish_consent"]
            else:
                row["sha"] = res["pin_sha"]
                row["ui_release"] = {
                    k: res[k] for k in ("mode", "source_sha", "release_sha", "pr_number", "branch",
                                        "inputs_tree", "bundle_sha256", "smoke_log")
                    if k in res
                }

    out["repos"] = rows
    out["pins"] = {**kept, **{row["repo"]: row["sha"] for row in rows if row["sha"]}}
    out["problems"] = problems
    out["clean"] = not problems and not args.dry_run
    out["warning"] = judged["warning"]
    if not args.dry_run:
        # An unclean pin is recorded too: it replaces the one before, so nothing deploys.
        event = build_train_event("pin", wave=args.wave, pins=out["pins"], members=members,
                                  clean=out["clean"], problems=problems)
        append_events([event], check=wave_fence(args.wave, state["instance"]))
        out["recorded"] += 1
        out["pin_id"] = pin_id(event)
    out["prompt"] = pin_text(args.wave, rows, problems, out["warning"], args.dry_run, out["pin_id"], judged["lines"], kept)
    if not args.dry_run:
        # The pin event has no riders or checks, and no warning: the override offer reads the warning here.
        try:
            write_json_atomic(pin_sidecar_path(out["pin_id"]), {
                "pin_id": out["pin_id"], "wave": args.wave, "prompt": out["prompt"], "repos": rows,
                "problems": problems, "warning": out["warning"],
                "needs_publish_consent": out.get("needs_publish_consent")})
        except OSError as error:
            out["tell_user"].append({"text": f"wave {args.wave}'s pin could not be saved beside the ledger, so the "
                                             f"Maestro page can't offer the override for a window it warned of: {error}. "
                                             "Run train pin again."})
    out["github_calls"] = github["calls"]
    out["errors"] = list(github["errors"])
    out["summary"] = (f"wave {args.wave}: " + (f"pinned {pins_label(out['pins'])}; deploys when clear" if out["clean"]
                      else "would pin " + pins_label(out["pins"]) if args.dry_run
                      else f"not clean, so it won't deploy: {len(problems)} problem(s)"))
    return out


def is_rerun_wave(state, trains=None):
    """Whether a SHA-pinned requested wave came from `train rerun` rather than a SHA-pinned
    Request deploy from the Maestro page."""
    started = state["started"]
    if trains is not None:
        previous = None
        for event in trains:
            if event is started or event == started:
                if previous is not None and previous.get("event") == "abandon":
                    return isinstance(previous.get("rerun"), dict)
                break
            previous = event
    return str(started.get("reason") or "").startswith("rerun ")


def rerun_moved(state, rows):
    """{repo: (the sha a requested wave carries, main now)} for each repo whose main has moved off
    the commit asked for (a `train rerun` or a SHA-pinned Request deploy), or {}. A main that
    couldn't be read is the pin's own (retryable) problem, not a move."""
    carried = state["started"].get("shas") or {}
    return {row["repo"]: (carried[row["repo"]], row["sha"]) for row in rows
            if row["repo"] in carried and row["sha"] and row["sha"] != carried[row["repo"]]}


def moved_rerun_reason(moved, is_rerun=True):
    """Why a SHA-pinned requested wave whose main moved is dropped: rerun_moved's
    {repo: (sha, main now)}."""
    if is_rerun:
        return ("; ".join(f"{repo}'s main moved to {short_sha(now)} since the rerun of {short_sha(sha)} was asked for"
                          for repo, (sha, now) in moved.items())
                + ". A rerun ships only the commit that failed, so this wave won't deploy. Request deploy on "
                + f"{MAESTRO_PAGE} ships main.")
    return ("; ".join(f"{repo}'s main moved to {short_sha(now)} since {short_sha(sha)} was requested"
                      for repo, (sha, now) in moved.items())
            + ". This deploy was pinned to the commits you approved, so this wave won't deploy. Refresh "
            + f"{MAESTRO_PAGE} to review the new main and deploy again.")


def drop_moved_rerun(args, out, moved, github, state, trains=None):
    """A SHA-pinned requested wave whose main moved is dropped, not pinned: it ships only the
    commits asked for, and an unclean pin would hold the train with no Abandon offered (the owner
    API abandons only a failed wave). One abandon event, before the hook's pin opens anything; the
    owner is told."""
    reason = moved_rerun_reason(moved, is_rerun=is_rerun_wave(state, trains))
    out["problems"] = [reason]
    out["abandoned"] = reason
    out["github_calls"] = github["calls"]
    out["errors"] = list(github["errors"])
    if args.dry_run:
        out["summary"] = f"wave {args.wave}: would drop it, not pin it: {reason}"
        return out
    append_events([build_train_event("abandon", wave=args.wave, reason=f"not pinned: {reason}")], check=wave_fence(args.wave, state["instance"]))
    out["recorded"] += 1
    out["tell_user"].append({"text": f"wave {args.wave} was dropped, not pinned: {reason}"})
    out["summary"] = f"wave {args.wave}: dropped, not pinned: {reason}"
    return out


def pins_label(pins):
    return ", ".join(f"{repo} {short_sha(sha)}" for repo, sha in pins.items()) or "nothing"


def plan_override(wave, pin_given, reason, by):
    """The override event for the pin the owner saw, and whether it's already recorded:
    (event, current pin id, already). Reads the ledger; raises UsageError, naming why."""
    if by != "owner":
        raise UsageError(HOOK.text("override-not-owner", page=MAESTRO_PAGE))
    reason = (reason or "").strip()
    problem = override_reason_problem(reason)
    if problem:
        raise UsageError(f"{problem}. Nothing was recorded.")
    state, _, _ = read_wave(wave)
    refuse_settled_wave(state, wave)
    pin = state["pin"]
    if pin is None:
        raise UsageError(f"wave {wave} has no pinned SHAs: run train pin first")
    current = pin_id(pin)
    if pin_given != current:
        raise UsageError(f"pin {pin_given} is not wave {wave}'s current pin: that is {current}, for "
                         f"{pins_label(pin['pins'])}. Nothing was recorded.")
    if not pin["clean"] or not pin["pins"]:
        raise UsageError(f"wave {wave}'s pin is not clean, so it won't deploy and there is nothing to override")
    if not any(repo in OVERRIDE_REPOS for repo in pin["pins"]):
        raise UsageError(HOOK.text("override-nothing", wave=wave))
    existing = pin_override(state)
    already = existing is not None and existing.get("reason") == reason
    return build_train_event("override", by=by, wave=wave, pin_id=current, reason=reason), current, already


def cmd_override(args):
    """Record the owner's override of the hook's hold for the pin they saw. `train deploy`
    then hands the reason to the hook's deploy, which passes it on. The lock is held
    from reading the pin to appending, so it lands on the pin it names or not at all."""
    lock = None
    try:
        if args.by != "owner":
            plan_override(args.wave, args.pin, args.reason, args.by)  # refuses before the lock
        if not args.dry_run:
            lock = take_lock()
        event, current, already = plan_override(args.wave, args.pin, args.reason, args.by)
        reason = event["reason"]
        if not args.dry_run and not already:
            append_event(event)
    except (UsageError, OSError) as error:
        print(f"train override: {error}", file=sys.stderr)
        return 2
    if lock:
        lock.close()
    print(json.dumps({"dry_run": args.dry_run, "wave": args.wave, "pin_id": current, "reason": reason,
                      "already": already,
                      "recorded": 0 if args.dry_run or already else 1}, indent=2, ensure_ascii=False))
    return 0


def plan_publish_consent(wave, repo, sha, by):
    """Explicit owner consent to publish a UI release for exact (wave, repo, full sha)."""
    if by != "owner":
        raise UsageError(f"Publish release consent is the owner's, from {MAESTRO_PAGE}. Nothing was recorded.")
    if repo not in SERVICE_REPOS:
        raise UsageError(f"{repo!r} is not a service repo")
    if not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
        raise UsageError("publish consent requires a full 40-hex commit SHA")
    state, _, _ = read_wave(wave)
    refuse_settled_wave(state, wave)
    existing = state.get("publish_consent")
    already = (isinstance(existing, dict) and existing.get("wave") == wave
               and existing.get("repo") == repo and existing.get("sha") == sha)
    return build_train_event("publish-consent", by=by, wave=wave, repo=repo, sha=sha), already


def plan_deploy_now(wave, pin_given, by):
    """The deploy-now event for the pin the owner saw: (event, current pin id, already).
    Reads the ledger; raises UsageError, naming why."""
    if by != "owner":
        raise UsageError(f"Deploy now is the owner's, and it comes from {MAESTRO_PAGE}. Nothing was recorded.")
    state, _, _ = read_wave(wave)
    refuse_settled_wave(state, wave)
    pin = state["pin"]
    if pin is None:
        raise UsageError(f"wave {wave} has no pinned SHAs: run train pin first")
    current = pin_id(pin)
    if pin_given != current:
        raise UsageError(f"pin {pin_given} is not wave {wave}'s current pin: that is {current}, for "
                         f"{pins_label(pin['pins'])}. Nothing was recorded.")
    if not pin["clean"] or not pin["pins"]:
        raise UsageError(f"wave {wave}'s pin is not clean, so it won't deploy, Deploy now or not")
    already = pin_deploy_now(state) is not None
    return build_train_event("deploy-now", by=by, wave=wave, pin_id=current), current, already


def cmd_deploy_now(args):
    """Record the owner's Deploy now for the pin they saw: `train deploy` then stops waiting
    for joins on that pin. It passes neither the hook's hold nor an unclean pin. The lock is
    held from reading the pin to appending, as for an override."""
    lock = None
    try:
        if args.by != "owner":
            plan_deploy_now(args.wave, args.pin, args.by)  # refuses before the lock
        if not args.dry_run:
            lock = take_lock()
        event, current, already = plan_deploy_now(args.wave, args.pin, args.by)
        if not args.dry_run and not already:
            append_event(event)
    except (UsageError, OSError) as error:
        print(f"train deploy-now: {error}", file=sys.stderr)
        return 2
    if lock:
        lock.close()
    print(json.dumps({"dry_run": args.dry_run, "wave": args.wave, "pin_id": current, "already": already,
                      "recorded": 0 if args.dry_run or already else 1}, indent=2, ensure_ascii=False))
    return 0


def plan_abandon(wave, reason, by):
    """The abandon event for the wave holding the train, by who dropped it: (event, the active train).
    Reads the ledger (the controller's store, in the controller); raises UsageError, naming why."""
    reason = (reason or "").strip()
    if not reason:
        raise UsageError("--reason must not be empty")
    events, trains = read_train_events()
    items, aliases = fold(events)
    active = active_train(items, aliases, trains, {})
    if active is None or active["wave"] != wave:
        raise UsageError(f"wave {wave} is not holding the train, so there is nothing to abandon")
    return build_train_event("abandon", by=by, wave=wave, reason=reason), active


ABANDON_FIELDS = ("wave", "reason", "by", "dry_run")


def abandon_request(fields):
    """The controller's abandon op's fields, checked: (wave, reason, by, dry_run), or UsageError."""
    if not isinstance(fields, dict):
        raise UsageError("an abandon needs its fields")
    unknown = sorted(set(fields) - set(ABANDON_FIELDS))
    if unknown:
        raise UsageError(f"an abandon has no field {unknown[0]!r}")
    wave = fields.get("wave")
    if not isinstance(wave, int) or isinstance(wave, bool) or wave < 1:
        raise UsageError("--wave must be a positive wave number")
    reason = fields.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise UsageError("--reason must not be empty")
    by = fields.get("by") or "owner"
    if by not in RERUN_BY:
        raise UsageError(f"--by must be one of {', '.join(RERUN_BY)}")
    dry_run = fields.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise UsageError("dry_run must be true or false")
    return wave, reason, by, dry_run


def abandon_line(wave, reason, dry_run):
    """The one line the owner reads."""
    return f"{'Would abandon' if dry_run else 'Abandoned'} wave {wave}: {reason}. The train is free for the next wave."


def cmd_abandon(args):
    """Drop a wave that holds the train. An event and nothing else: what shipped
    stays shipped, and blocked items stay blocked. With the controller's switch on it goes to the
    controller as its abandon op, checked and written under its lock; with it off, to the ledger."""
    try:
        sock = controller_socket()
    except ControllerUnreachable as error:
        print(f"train abandon: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    if sock is not None:
        fields = {"wave": args.wave, "reason": args.reason, "by": args.by, "dry_run": args.dry_run}
        try:
            reply = call(sock, {"op": "abandon", "fields": fields})
        except ControllerUnreachable as error:
            print(f"train abandon: {error}", file=sys.stderr)
            return UNREACHABLE_EXIT
        except OutcomeUnknown as error:
            print(f"train abandon: {error}", file=sys.stderr)
            return UNKNOWN_EXIT
        if not reply["ok"]:
            print(f"train abandon: {reply.get('error')}", file=sys.stderr)
            return reply.get("exit") if isinstance(reply.get("exit"), int) else 2
        print(json.dumps({key: value for key, value in reply.items() if key != "ok"}, indent=2, ensure_ascii=False))
        return 0
    lock = None
    try:
        if not args.reason.strip():
            raise UsageError("--reason must not be empty")
        if not args.dry_run:
            lock = take_lock()
        event, active = plan_abandon(args.wave, args.reason, args.by)
        reason = event["reason"]
        if not args.dry_run:
            append_event(event)
    except (UsageError, OSError) as error:
        print(f"train abandon: {error}", file=sys.stderr)
        return 2
    if lock:
        lock.close()
    print(json.dumps({"dry_run": args.dry_run, "wave": args.wave, "reason": reason, "by": args.by,
                      "open": active["open"], "recorded": 0 if args.dry_run else 1}, indent=2, ensure_ascii=False))
    return 0


REQUESTED_WAVE = 1   # a requested deploy starts a train, and wave numbers belong to a train


class StaleRequest(UsageError):
    """A SHA-pinned Request deploy found GitHub had moved past what the owner saw on the page."""


def request_refusal(active):
    """Why the owner's requested deploy can't start while this train is active, and what
    would let it."""
    wave = active["wave"]
    if active["status"] == "failed":
        return (f"wave {wave}'s deploy failed in {active.get('failed_repo')}, and it holds the train. When the owner "
                f"says to drop it, `train abandon --wave {wave} --reason TEXT`, then ask again")
    held = active.get("held") or {}
    ways = []
    if held.get("waiting_on"):
        ways.append(f"it waits for {', '.join(held['waiting_on'])} to join it, and the owner's Deploy now on "
                    f"{MAESTRO_PAGE} ships it without them")
    if held.get("window"):
        ways.append(HOOK.text("override-way", window=held["window"], page=MAESTRO_PAGE))
    if ways:
        return f"wave {wave} is held: " + "; ".join(ways) + ". Ask again once it has closed"
    return (f"{active_train_reason(active)}: it deploys through train pin and train deploy. Ask again once it has "
            "closed")


def request_repos(repos_text, reason):
    """(the service repos named, in deploy order, the reason stripped), or UsageError."""
    reason = (reason or "").strip()
    if not reason:
        raise UsageError("--reason must not be empty: it carries the owner's words")
    repos = list(dict.fromkeys(name.strip() for name in repos_text.split(",") if name.strip()))
    if not repos:
        raise UsageError("--repos must name a service repo: " + ", ".join(SERVICE_REPOS))
    for repo in repos:
        if repo in MERGE_ONLY_REPOS:
            raise UsageError(f"{repo} has no deploy: it merges and never ships")
        if repo not in SERVICE_REPOS:
            raise UsageError(f"{repo!r} is not a service repo: " + ", ".join(SERVICE_REPOS))
        if moved(repo):
            raise UsageError(f"{repo} releases with its own command, not the train")
    repos.sort(key=DEPLOY_ORDER.index)
    return repos, reason


def plan_request(repos, reason, out, abandoning=None, shas=None):
    """The two merge events of the owner's requested deploy of repos, from the ledger and
    one GitHub read: (started, finished). Fills out's members, production, github_calls and
    errors as it goes. Raises UsageError, naming why nothing can be recorded.

    `train rerun` passes abandoning, the failed wave its caller abandons in the same
    transaction, which may hold the train meanwhile, and shas, {repo: the commit it redeploys}:
    each repo's main must still be there, and the start carries them for the pin to hold to."""
    events, trains = read_train_events()
    items, aliases = fold(events)
    github = resuming(gather_github(items, aliases), repos)
    facts = build_facts(items, aliases, trains, github, datetime.now(timezone.utc))
    out["github_calls"] = github["calls"]
    out["errors"] = list(github["errors"])
    active = facts["active_train"]
    if active and not (abandoning is not None and active["wave"] == abandoning and active["status"] == "failed"):
        raise UsageError(request_refusal(active))
    # The members are frozen in the request, so what the deploy ships of the owner's must be
    # known now: the same read of the range undeployed_work makes, rebase merges
    # included, and nothing recorded while a repo's range or GitHub can't be trusted.
    rows = {row["item"]: row for row in facts["items"]}
    undeployed, unknown = undeployed_work({"snapshot": facts, "rows": rows})
    unknown = {text.split(":", 1)[0]: text for text in unknown}

    def may_be_member(item, repo):
        """A ledger PR of this repo that a deploy of it could ship: any record, stateless
        included, that isn't deployed or dropped. One test for who is a member and whose
        failed read makes membership unknowable, so the two can't drift apart."""
        key = aliases.get(item, item)
        return repo_of(key) == repo and key in items and not is_finished(items[key], key)

    for repo in repos:
        entry = facts["production"].get(repo) or {}
        if not entry.get("prod_sha") or not entry.get("main_sha"):
            raise UsageError(f"what production or main holds in {repo} can't be read, so it can't be known "
                             "whether there is anything to deploy")
        if shas and repo in shas and entry["main_sha"] != shas[repo]:
            if abandoning is not None:
                raise UsageError(f"{repo}'s main moved to {short_sha(entry['main_sha'])} since {short_sha(shas[repo])} "
                                 "failed, and a rerun ships only the commit that failed")
            raise StaleRequest(f"{repo}'s main moved: the page showed {short_sha(shas[repo])}, main is at "
                               f"{short_sha(entry['main_sha'])}")
        if entry["in_sync"]:
            message = (f"production already holds main in {repo} ({short_sha(entry['main_sha'])}), so "
                       "there is nothing to deploy")
            if shas and abandoning is None:
                raise StaleRequest(message)
            raise UsageError(message)
        errors = [text for text, scope in zip(github["errors"], github.get("error_scopes") or [])
                  if scope is None or scope == ("repo", repo) or scope[0] == "authors"
                  # An unread ledger PR of this repo may be a member: a rebase merge's commits name no PR.
                  or (scope[0] == "item" and may_be_member(scope[1], repo))]
        if repo in unknown or errors:
            why = unknown.get(repo) or f"{repo}: GitHub error: {errors[0]}"
            raise UsageError(f"what a deploy of {repo} would ship of yours can't be known ({why}), so nothing "
                             "was recorded")
        mine = [m["item"] for m in undeployed if may_be_member(m["item"], repo)]
        out["members"][repo] = sorted(dict.fromkeys(mine), key=item_sort_key)
        out["production"][repo] = {"prod_sha": entry["prod_sha"], "main_sha": entry["main_sha"],
                                   "ahead_by": entry.get("ahead_by")}
    wave_items = [key for repo in repos for key in out["members"][repo]]
    pinned_shas = {repo: shas[repo] for repo in repos if repo in shas} if shas else None
    started = build_train_event("merge", phase="started", wave=REQUESTED_WAVE, items=wave_items, requested=True,
                                repos=repos, reason=reason, **({"shas": pinned_shas} if pinned_shas else {}))
    finished = build_train_event("merge", phase="finished", wave=REQUESTED_WAVE, items=wave_items, merged=[],
                                 blocked=[], skipped=[])
    return started, finished


def request_summary(out, dry_run):
    listed = "; ".join(f"{repo}: {', '.join(out['members'][repo]) or 'nothing of yours'}"
                       for repo in out["repos"])
    return (f"wave {REQUESTED_WAVE}: {'would request' if dry_run else 'requested'} a deploy of "
            f"{', '.join(out['repos'])} ({listed}); train pin --wave {REQUESTED_WAVE} next")


def cmd_request(args):
    """Start a wave at the owner's request, typed in the captain's own session: a deploy of
    the service repos they named at main, with no merge and no approved PR. Its items are
    the owner's ledger PRs merged and not deployed in those repos. `train pin` and `train
    deploy` then take it like any wave, with no wait for joins, and it takes none unless a
    quiet window holds it: then other repos' PRs join and deploy meanwhile (#1479)."""
    out = {"dry_run": args.dry_run, "wave": REQUESTED_WAVE, "repos": [], "reason": None, "members": {},
           "production": {}, "recorded": 0, "github_calls": 0, "errors": [], "summary": ""}
    lock = None
    try:
        repos, reason = request_repos(args.repos, args.reason)
        if not args.dry_run:
            lock = take_lock()
        started, finished = plan_request(repos, reason, out)
        if not args.dry_run:
            # Both or neither: a requested wave has nothing to merge, so it is finished as it starts.
            append_events([started, finished])
            out["recorded"] = 2
    except (UsageError, OSError) as error:
        print(f"train request: {error}", file=sys.stderr)
        return 2
    if lock:
        lock.close()
    out["repos"], out["reason"] = repos, reason
    out["summary"] = request_summary(out, args.dry_run)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0
