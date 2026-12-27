"""Deploys as supervised detached runs, and the pin's journal: what the controller keeps so
that killing or restarting it never kills a deploy, never starts a second one, never loses an
outcome and never leaves a pin's resource open.

A deploy, as SupervisedDeployRun runs it (train deploy's DeployRun, with one step changed):

1. Intent first. Before anything is spawned, a deploy_runs row is committed in state
   launching, with the repo, the pin, the argv and the log path.
2. launcher.py starts the project's deploy (the hook's deploy step) in a session of its own,
   so it doesn't depend on the controller. Before exec, the deploy writes a receipt beside the
   log (LOG.receipt: pid and process start time), and its waiter writes LOG.exit when it ends.
3. The controller reads the receipt and moves the row to running, with the pid and start time.
4. While it runs, each supervision tick records the run ids the hook reads in the log (its
   progress, given the log's last lines and its path): the release run that gates the deploy,
   and the deploy run. A progress that fails records nothing, and an attention row says so once
   it keeps failing (Loop.refresh_run_ids); the run still settles from LOG.exit.
5. When LOG.exit appears, the outcome is judged with today's logic (deployed_verdict, or
   DeployRun.failed_verdict on the log) and settled with DeployRun.settle, as train deploy
   settles it.

On a restart, before anything new starts (Loop.reconcile and Loop.supervise):

- a launching row with a receipt is running; without one it's ambiguous;
- a running row whose process is alive (the pid, with the start time the receipt gave) holds;
- one that ended with LOG.exit is settled as above;
- one that's gone with no LOG.exit and a known deploy run id is a lost run, settled from GitHub
  (DeployRun.recover_lost); one with only its release run id known is settled by the hook's
  recover in its "unseen" mode (recover_release_only);
- one that's gone with no LOG.exit and no run id is ambiguous.

An ambiguous row holds its repo, and is never redispatched on a guess: an attention row says so.
Only the owner's Confirm ("nothing started, deploy this repo again": Controller.confirm_deploy_run,
state confirmed; `train confirm-deploy RUN`, which Trakker runs on the owner's word) lets the repo deploy again.
"""

import json
import os
import sys
import time

from . import plans, proc
from .common import HOOK, HookRefused, now_utc, short_sha
from .deploy import (
    VERDICT_LOG_MAX, DeployRun, deploy_runs_since, failed_outcome, file_time, iso_utc, read_run, run_facts, run_link,
    utc_now,
)
from .merge import SCRIPT
from .trainstate import WaveGone, pin_id

LAUNCHER = os.path.join(os.path.dirname(os.path.realpath(__file__)), "launcher.py")
# How long a launch waits for the launcher's receipt before the row goes ambiguous.
# TRAIN_RECEIPT_WAIT_SECONDS can shorten it (tests whose receipt never comes do), never lengthen it.
RECEIPT_WAIT_SECONDS = 10
LAUNCH_TIMEOUT_SECONDS = 30
OPEN_STATES = ("launching", "running", "ambiguous")
# The most of a deploy's log progress gets as lines: its end, so the request stays small whatever the log's length
# (#682). A hook that needs more reads the log from its path.
PROGRESS_TAIL_MAX = 64 * 1024


def receipt_wait_seconds():
    try:
        value = float(os.environ.get("TRAIN_RECEIPT_WAIT_SECONDS", RECEIPT_WAIT_SECONDS))
    except ValueError:
        return RECEIPT_WAIT_SECONDS
    return min(value, RECEIPT_WAIT_SECONDS) if value >= 0 else RECEIPT_WAIT_SECONDS


class Launched(Exception):
    """A deploy was started detached: the run stops here and is settled when it ends."""


def launcher_command():
    """The launcher to start a deploy through. TRAIN_DEPLOY_LAUNCHER names another (tests)."""
    override = os.environ.get("TRAIN_DEPLOY_LAUNCHER")
    return [override] if override else [sys.executable, "-I", LAUNCHER]


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def receipt_path(row):
    return row["log_path"] + ".receipt"


def exit_path(row):
    return row["log_path"] + ".exit"


def read_start(pid):
    """("alive", ps's start time) for a process, ("dead", None) when ps says clearly there is no
    such process (exit 1, nothing printed), or ("unknown", None) when ps couldn't say (it failed,
    timed out or printed something else)."""
    try:
        result = proc.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    except (OSError, proc.subprocess.SubprocessError):
        return "unknown", None
    text = " ".join(result.stdout.split())
    if result.returncode == 0 and text:
        return "alive", text
    if result.returncode == 1 and not text and not result.stderr.strip():
        return "dead", None
    return "unknown", None


def process_start(pid):
    """ps's start time for pid, or None when there's none or ps can't say."""
    return read_start(pid)[1]


# pid -> when ps first couldn't say whether it lives (monotonic), while it still can't. The loop
# raises an attention row for one that stays unknown (Loop.check_unknown).
UNKNOWN_SINCE = {}
CHECKED = set()  # pids asked about since the loop last looked


def process_state(pid, start):
    """alive (pid is the process that started at start; a reused pid has another start), dead, or
    unknown."""
    if not pid:
        return "dead"
    state, now = read_start(pid)
    if state == "alive" and start is not None and now != start:
        state = "dead"
    CHECKED.add(pid)
    if state == "unknown":
        UNKNOWN_SINCE.setdefault(pid, time.monotonic())
    else:
        UNKNOWN_SINCE.pop(pid, None)
    return state


def waiter_alive(row):
    """Whether the launch's waiter, the process that writes LOG.exit when the deploy ends, may
    still be running (as its receipt names it). A ps that can't say counts as alive."""
    waiter = (read_json(receipt_path(row)) or {}).get("waiter")
    return isinstance(waiter, int) and waiter > 1 and process_state(waiter, None) != "dead"


def deploy_end(row):
    """(LOG.exit's content or None, whether the deploy may still be running) for a launched deploy.
    A dead deploy whose waiter lives is still running: its exit status is about to land. LOG.exit
    is read again after the liveness checks, since the waiter writes it just before it exits, so
    an end that lands while they're read is the exit, never a deploy gone unseen. Both the
    supervisor and the halted controller read a deploy's end through this."""
    ended = read_json(exit_path(row))
    if ended is not None:
        return ended, False
    if (row.get("pid") is not None and same_process_alive(row["pid"], row.get("pid_start"))) or waiter_alive(row):
        return None, True
    return read_json(exit_path(row)), False


def same_process_alive(pid, start):
    """True unless ps says clearly that pid isn't that process: a process whose state can't be
    read counts as alive, so nothing is deleted, settled or redispatched on a failed ps."""
    return process_state(pid, start) != "dead"


def scan_log(path):
    """(release run id, deploy run id) the log names last, either None, as the hook's progress
    reads them from the log's last PROGRESS_TAIL_MAX bytes of lines or from the log at its path.
    Raises HookRefused when progress gives no answer."""
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if not size:
                return None, None
            start = max(0, size - PROGRESS_TAIL_MAX)
            handle.seek(max(0, start - 1))  # the byte before the tail says whether it starts at a whole line
            data = handle.read()
    except OSError:
        return None, None
    if start:
        cut = data.find(b"\n")
        data = data[cut + 1:] if cut >= 0 else b""
    lines = data.decode("utf-8", errors="replace").splitlines()
    found = HOOK.progress([line.strip() for line in lines if line.strip()], os.path.abspath(path))
    return found.get("release_run"), found.get("deploy_run")


def read_log(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError as error:
        return f"the deploy's log could not be read: {error}"


class SupervisedDeployRun(DeployRun):
    """train deploy's DeployRun, with its deploy call made a supervised detached launch.
    Everything else (the holds, the verdicts, settle, the events and messages) is DeployRun's."""

    def __init__(self, gh, number, pins, members, state, out, loop=None, facts=None):
        super().__init__(gh, number, pins, members, state, out, facts=facts)
        self.loop = loop
        self.store_owner = loop.controller
        self.pin_id = pin_id(state["pin"])
        out["running"] = None
        out["ambiguous"] = None

    def running_note(self, repo, sha):
        """The loop's running-code check, made as the deploy finishes (Loop.running_note)."""
        return self.loop.running_note(repo, sha)

    # --- rows -------------------------------------------------------------------------

    def pending_settlement(self, remaining):
        return [repo for repo in remaining if self.open_row(repo) is not None or repo in self.lost]

    def open_row(self, repo):
        """The newest unfinished deploy_runs row for this repo, any pin: one repo, one deploy."""
        rows = self.store_owner.store_rows("deploy_runs", "WHERE repo = ? AND state IN ('launching', 'running', "
                                           "'ambiguous')", (repo,))
        return rows[-1] if rows else None

    def deploy_repo(self, repo):
        row = self.open_row(repo)
        if row is not None:
            result = self.resume(row, repo)
            if result is not None:
                return result
        try:
            return super().deploy_repo(repo)
        except Launched:
            return "launched"
        except WaveGone as gone:
            self.loop.log(f"deploy: {gone}; nothing more is written or launched for it")
            raise

    def resume(self, row, repo):
        """What an unfinished row comes to now: running, held, deployed, failed, or None to go
        on as train deploy would (a retry, or a lost run DeployRun settles)."""
        if row["pin_id"] != self.pin_id:
            return self.hold(repo, f"deploy run {row['id']} for {repo} belongs to another pin ({row['pin_id']}), so "
                                   "nothing new starts until it is settled")
        if row["state"] == "launching":
            row = self.loop.receipt_or_ambiguous(row)
        if row["state"] == "ambiguous" and row["pid"] is not None and read_json(exit_path(row)) is not None:
            row = self.loop.unambiguous(row)  # its exit status arrived late: settle it below
        if row["state"] == "ambiguous":
            self.out["ambiguous"] = {"repo": repo, "run": row["id"]}
            return self.hold(repo, f"the controller can't tell whether deploy run {row['id']} of {repo} at "
                                   f"{short_sha(row['sha'])} started, so it won't start another. If nothing started, "
                                   f"tell Trakker to confirm it (maestro release confirm-deploy {row['id']})")
        scanned = self.loop.refresh_run_ids(row)
        row = self.store_owner.store_rows("deploy_runs", "WHERE id = ?", (row["id"],))[0]
        ended, alive = deploy_end(row)
        if alive:
            self.out["running"] = {"repo": repo, "run": row["id"], "pid": row["pid"], "log": row["log_path"]}
            return "running"
        if ended is not None:
            # The log is whole once LOG.exit is written: a run id it names last still counts.
            self.loop.refresh_run_ids(row)
            row = self.store_owner.store_rows("deploy_runs", "WHERE id = ?", (row["id"],))[0]
            code = ended.get("code")
            text = read_log(row["log_path"])
            verdict = (self.deployed_verdict(repo, row["sha"]) if code == 0
                       else self.failed_verdict(repo, row["sha"], code, text))
            # None: retry, as train deploy would
            return self.with_outcome(row, code, verdict, lambda: self.settle(repo, verdict, row["log_path"]))
        if not scanned:
            # Gone unseen, and the run ids its log names unread: what it comes to waits for progress to answer.
            return self.hold(repo, f"deploy run {row['id']} of {repo} ended with no exit status, and the hook's "
                                   "progress couldn't read the run ids its log names, so the controller waits for it "
                                   "to answer before it settles the run")
        if row["deploy_run_id"] is None and row["release_run_id"] is not None:
            return self.recover_release_only(row, repo)
        run_id = row["deploy_run_id"]
        if run_id is None:
            self.loop.make_ambiguous(row, "its process is gone, it left no exit status, and its log names no run")
            self.out["ambiguous"] = {"repo": repo, "run": row["id"]}
            return self.hold(repo, f"deploy run {row['id']} of {repo} ended unseen and its log names no run, so the "
                                   "controller can't tell whether it started. If nothing started, tell Trakker to "
                                   f"confirm it (maestro release confirm-deploy {row['id']})")
        # Gone, with no exit status: nobody saw how it ended. A lost run, settled from GitHub.
        self.with_outcome(row, None, {"kind": "lost", "run_id": run_id}, lambda: self.record(
            "lost-run", repo, run_id=run_id, run_url=self.run_url(repo, run_id), log=row["log_path"]))
        self.lost[repo] = run_id
        return None

    @staticmethod
    def run_url(repo, run_id):
        return run_link(repo, run_id)

    def with_outcome(self, row, code, verdict, record):
        """Record a run's outcome (record(), which writes its events) and move its row to finished
        in the transaction of the first of them. With no event written (a hold already recorded),
        the row moves after; if writing fails, it doesn't move at all: the row stays as it was,
        and the next pass settles it again."""
        self.store_owner.ride_with_next_commit(row["id"], code, verdict)
        try:
            result = record()
        except BaseException:
            self.store_owner.drop_run_update()
            raise
        self.store_owner.flush_run_update()
        return result

    def recover_release_only(self, row, repo):
        """A run gone unseen with only its release run known: it died before or during its
        release CI, so its deploy may never have been dispatched. This reads what GitHub says of
        its release run and of the deploy workflow's runs since the launch, the hook's recover
        ("unseen") says what that comes to, and this carries it out."""
        decision = HOOK.recover(unseen_facts(self.gh, repo, row, self.loop.log))
        kind = decision["kind"]
        if kind in ("finished", "retry", "wait"):
            raise HookRefused("recover", f"a deploy gone unseen can't come to {kind!r}")
        if kind == "ambiguous":
            return self.ambiguous_hold(row, repo, decision["why"])
        if kind == "hold":
            return self.hold(repo, decision["reason"], decision.get("wait_until"))
        if kind in ("failed", "stop"):
            verdict = failed_outcome(self.gh, repo, decision) if kind == "failed" else decision
            return self.with_outcome(row, None, verdict, lambda: self.settle(repo, verdict, row["log_path"]))
        if kind == "lost":
            deploy_id = decision["run_id"]
            self.store_owner.update_deploy_run(row["id"], deploy_run_id=deploy_id)
            self.with_outcome(row, None, {"kind": "lost", "run_id": deploy_id}, lambda: self.record(
                "lost-run", repo, run_id=deploy_id, run_url=self.run_url(repo, deploy_id), log=row["log_path"]))
            self.lost[repo] = deploy_id
            return None
        # Nothing was dispatched: the repo deploys again.
        self.store_owner.finish_deploy_run(row["id"], None, {"kind": "not-dispatched", "reason": decision["why"]})
        self.out["tell_user"].append({"text": decision["why"]})
        return None

    def ambiguous_hold(self, row, repo, why):
        self.loop.make_ambiguous(row, why)
        self.out["ambiguous"] = {"repo": repo, "run": row["id"]}
        return self.hold(repo, f"deploy run {row['id']} of {repo} ended unseen: {why}, so the controller can't tell "
                               "whether it deployed. If nothing started, tell Trakker to confirm it "
                               f"(maestro release confirm-deploy {row['id']})")

    # --- the launch -------------------------------------------------------------------

    def run_deploy_script(self, plan, repo):
        """Launch the plan detached and stop: the run is settled when it ends (resume)."""
        if self.open_row(repo) is not None:
            # deploy_repo resumed every open row before it got here, so this is a second deploy.
            raise Launched()
        log = self.log_path(repo)
        os.makedirs(os.path.dirname(log), exist_ok=True)
        argv = plan["argv"]
        # The reservation, under the lock train abandon's op holds: the wave instance is rechecked here (wave_fence),
        # so an abandon that landed during the preflight above (GitHub, the hook) reserves and launches nothing, and an
        # abandon after it sees this row and refuses.
        with self.store_owner.lock:
            # Halted, the insert below refuses as before; the damaged store isn't read here.
            if not self.store_owner.halted and self.fence:
                self.fence()
            row_id = self.store_owner.insert_deploy_run(wave=self.wave, pin_id=self.pin_id, repo=repo,
                                                        sha=self.pins[repo], argv=argv, log_path=log)
        command = [*launcher_command(), "--log", log, "--receipt", log + ".receipt", "--exit", log + ".exit",
                   "--cwd", plan["cwd"], "--", *argv]
        try:
            child = proc.popen(command, stdin=proc.subprocess.DEVNULL, stdout=proc.subprocess.DEVNULL,
                               stderr=proc.subprocess.DEVNULL, start_new_session=True, close_fds=True,
                               env=plans.step_env(plan))
        except OSError as error:
            # Nothing started: the row says so, and the run fails as the script not running would.
            self.store_owner.finish_deploy_run(row_id, None, {"kind": "stop", "reason": f"could not launch: {error}"})
            self.store_owner.update_deploy_run(row_id, state="finished")
            return None, f"{SCRIPT} could not run: {error}", log
        try:
            child.wait(LAUNCH_TIMEOUT_SECONDS)  # the launcher's first child exits at once
        except proc.subprocess.TimeoutExpired:
            pass
        deadline = time.monotonic() + receipt_wait_seconds()
        row = self.store_owner.store_rows("deploy_runs", "WHERE id = ?", (row_id,))[0]
        while time.monotonic() < deadline and read_json(receipt_path(row)) is None:
            time.sleep(0.05)
        self.loop.receipt_or_ambiguous(row)
        self.out["running"] = {"repo": repo, "run": row_id, "log": log}
        raise Launched()

    def settle(self, repo, verdict, log=None):
        """DeployRun.settle, except that a lost run is read once, never waited on here: the
        loop comes back for it, so the controller never sits in a long poll."""
        if verdict["kind"] == "lost":
            self.lost[repo] = verdict["run_id"]
            self.record("lost-run", repo, run_id=verdict["run_id"], run_url=verdict["run_url"], log=log)
            return super().settle(repo, self.recover_lost(repo, self.pins[repo], verdict["run_id"],
                                                       wait=False), log)
        return super().settle(repo, verdict, log)


def unseen_facts(gh, repo, row, log):
    """The hook's recover request for a supervised deploy gone unseen with only its release run
    known (row is its deploy_runs row): that run, the deploy workflow's runs since the launch,
    and the end of its log. log is told why those runs couldn't be read, when they couldn't."""
    text = read_log(row["log_path"])
    return {"mode": "unseen", "repo": repo, "sha": row["sha"], "wait": False, "now": iso_utc(utc_now()),
            "run": run_facts(read_run(gh, repo, row["release_run_id"])), "deploy_id": row["id"],
            "release_run_id": row["release_run_id"], "launched": row["created"],
            "workflow_runs": deploy_runs_since(gh, repo, row["created"], log), "log": text[-VERDICT_LOG_MAX:],
            "log_updated": file_time(row["log_path"])}


class PinJournal:
    """pin.PIN_JOURNAL for the controller: each pin attempt's resource (the plan's rule), before
    the call that could open it, and each step's pid as it starts."""

    def __init__(self, controller):
        self.controller = controller
        self.attempt = None

    def rule(self, wave, rule, kind="pin"):
        self.attempt = self.controller.store_insert("pin_attempts", wave=wave or 0, rule=rule, state="open",
                                                    kind=kind, created=now_utc(), updated=now_utc())

    def planner(self, repo, pid):
        self.controller.store_insert("pin_planners", attempt_id=self.attempt, repo=repo, pid=pid,
                                     pid_start=process_start(pid), started=now_utc())

    def planner_done(self, repo, pid):
        with self.controller.lock:
            if getattr(self.controller, "halted", None) or self.controller.store is None:
                return  # frozen: a stop reads the halt's snapshot, and asks ps whether it still runs
            self.controller.store.conn.execute(
                "UPDATE pin_planners SET finished = ? WHERE attempt_id = ? AND pid = ? AND finished IS NULL",
                (now_utc(), self.attempt, pid))

    def closed(self, rule, deleted, why):
        self.controller.close_pin_attempt(self.attempt, rule, deleted, why)
