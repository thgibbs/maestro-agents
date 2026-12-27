"""The hook runner: how the release controller asks a project's hook a question.

A project names one executable, its hook (project.json's "hook"). Maestro runs it as

    HOOK <command>

with one JSON object on stdin and reads one JSON object back from stdout. The contract, every
command and every field, is docs/hook-contract.md; the schema both sides check is
hook_schema.json beside this file.

What the runner enforces, on every call:

- a timeout per command (the schema's, or project.json's hook_timeouts): a hook still running
  then is killed, with its whole process group, and the step is refused;
- a cap on what it prints (MAX_REPLY_BYTES): past it, the hook is killed and refused;
- exit 0, one JSON object, carrying this contract_version, and matching the schema's reply for
  the command. Anything else raises HookRefused (a UsageError): the step is refused, never
  guessed at.

The hook is a read-only helper. It answers questions and never acts: everything it returns
that runs (a merge, a pin's steps, a deploy) runs here, through proc, the journal and its gate,
the dry run and the launcher. So the hook itself starts through proc as a read (proc.allow_read):
the controller's dry run still asks it, and it must only read.

Stdlib only, and nothing from train_lib but errors, proc and schema: project.py runs the hook's
config while common is still importing.
"""

import json
import os
import select
import signal
import string
import subprocess
import time

from . import proc, schema
from .errors import HookRefused

CONTRACT_VERSION = 1
SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_schema.json")
MAX_REPLY_BYTES = 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
KILL_GRACE_SECONDS = 2
# How long the runner waits before writing again to a hook's stdin that select called writable but took no write
# (#630), so it waits rather than spins on it: WRITE_BACKOFF_FIRST_SECONDS after a write that went in, doubling with
# each that finds no room up to WRITE_BACKOFF_SECONDS. A Mac short of pipe memory takes about 512 bytes a write and
# its select calls it writable again before the hook has read them; the hook reads them in well under the first wait,
# so a large request still goes in within seconds (#682), where a wait of WRITE_BACKOFF_SECONDS each took minutes.
WRITE_BACKOFF_FIRST_SECONDS = 0.001
WRITE_BACKOFF_SECONDS = 0.05

# The words release/ asks the hook for (config's texts), and the fields each may use. A
# template names only these fields, by name ({wave}): no attribute, index, conversion or
# format spec, so formatting one can only ever put a field's value in its place.
TEXTS = {
    "override-not-owner": ("page",),
    "override-nothing": ("wave",),
    "override-way": ("window", "page"),
    "override-recorded": ("wave", "pin"),
    "deploy-now-recorded": ("wave", "pin"),
    "offer-nothing": (),
    "offer-started": (),
    "offer-not-held": (),
    "override-warning": (),
    "override-reason": (),
    "overridden": ("reason",),
    "held-window": ("window",),
    "deploy-now-caveat": (),
    "override-label": (),
    "override-confirm": ("wave", "pin"),
    "cleanup-kind": (),
    "cleanup-subject": ("rule",),
    "cleanup-attention": ("rule", "why"),
    "stop-wait": ("seconds",),
    "dry-run-pin": (),
    "pin-dry-run": ("wave",),
    "process-kinds": (),
}


def load_schema():
    with open(SCHEMA_PATH, encoding="utf-8") as handle:
        data = json.load(handle)
    if data.get("contract_version") != CONTRACT_VERSION:
        raise schema.SchemaError(f"{SCHEMA_PATH} is for contract {data.get('contract_version')}, "
                                 f"not {CONTRACT_VERSION}")
    return data


SCHEMA = load_schema()
COMMANDS = tuple(SCHEMA["commands"])


def template_problem(name, template):
    """Why a text template can't be used, or None."""
    allowed = TEXTS[name]
    try:
        parts = list(string.Formatter().parse(template))
    except ValueError as error:
        return f"texts.{name} is not a template: {error}"
    for _, field, spec, conversion in parts:
        if field is None:
            continue
        if field not in allowed or spec or conversion:
            return (f"texts.{name} uses {{{field}{'!' + conversion if conversion else ''}{':' + spec if spec else ''}}}"
                    f"; it may use only {', '.join('{' + item + '}' for item in allowed) or 'no fields'}")
    return None


def texts_problem(texts):
    missing = [name for name in TEXTS if name not in texts]
    if missing:
        return f"texts lacks {', '.join(missing)}"
    unknown = [name for name in texts if name not in TEXTS]
    if unknown:
        return f"texts has {', '.join(unknown)}, which the contract doesn't define"
    for name, template in texts.items():
        problem = template_problem(name, template)
        if problem:
            return problem
    return None


class HookRunner:
    """Runs one project's hook. path is the executable; timeouts overrides the schema's
    per-command seconds (project.json's hook_timeouts). release.ReleaseCommand runs a repo's release
    command the same way, with its own schema, argv and refusal."""

    schema = SCHEMA
    refused = HookRefused

    def __init__(self, path, project, timeouts=None, deadline=None):
        self.path = path
        self.argv = [path]
        self.cwd = os.path.dirname(path) or None
        self.project = project
        self.timeouts = dict(timeouts or {})
        # A time.monotonic() no call may run past, whatever its own timeout: for a caller with a
        # budget of its own (the PR-create hook). None: each command's timeout alone.
        self.deadline = deadline
        self.calls = 0
        proc.allow_read(path)

    def timeout(self, command):
        """The seconds command may take: its own timeout, cut to what's left before the deadline."""
        seconds = self.timeouts.get(command, self.schema["commands"][command]["timeout"])
        if self.deadline is not None:
            seconds = min(seconds, self.deadline - time.monotonic())
        return seconds

    def call(self, command, fields=None, dry_run=False):
        """The hook's reply to command, checked. Raises HookRefused."""
        if command not in self.schema["commands"]:
            raise self.refused(command, "no such command in the contract")
        fields = dict(fields or {})
        problem = schema.validate(fields, self.schema["commands"][command]["request"], self.schema, "request")
        if problem:
            # The controller's own bug: still a refusal, so nothing acts on a bad question.
            raise self.refused(command, f"the controller's request breaks the contract: {problem}")
        message = {**self.envelope(command, dry_run), **fields}
        data = json.dumps(message, ensure_ascii=False).encode("utf-8")
        self.calls += 1
        code, stdout, stderr = self.run(command, data)
        if code != 0:
            tail = [line.strip() for line in stderr.decode("utf-8", "replace").splitlines() if line.strip()]
            raise self.refused(command, f"it exited {code}" + (f": {tail[-1][:300]}" if tail else ""))
        return self.read_reply(command, stdout)

    def envelope(self, command, dry_run):
        """What every request carries beside the command's own fields."""
        return {"contract_version": self.schema["contract_version"], "command": command, "project": self.project,
                "dry_run": bool(dry_run)}

    def reply_schema(self, command):
        return self.schema["commands"][command]["reply"]

    def read_reply(self, command, stdout):
        """The reply in what the hook printed, checked. Raises HookRefused."""
        try:
            reply = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise self.refused(command, f"its reply is not JSON: {error}")
        if not isinstance(reply, dict):
            raise self.refused(command, f"its reply is a {schema.type_name(reply)}, not an object")
        version, ours = reply.get("contract_version"), self.schema["contract_version"]
        if not schema.same_value(version, ours):
            raise self.refused(command, f"it speaks contract_version {version!r}; this controller speaks {ours}")
        problem = schema.validate(reply, self.reply_schema(command), self.schema, "reply")
        if problem:
            raise self.refused(command, f"its reply breaks the contract: {problem}")
        return reply

    def run(self, command, data):
        """(exit code, stdout, stderr) of HOOK command fed data, within its timeout and the cap.
        Raises HookRefused for one that can't start, runs late or prints too much."""
        if not self.argv:
            raise self.refused(command, "no command is configured")
        timeout = self.timeout(command)
        if timeout <= 0:
            raise self.refused(command, "no time was left to ask it")
        try:
            child = proc.popen([*self.argv, command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, cwd=self.cwd,
                               start_new_session=True, close_fds=True)
        except OSError as error:
            raise self.refused(command, f"it could not start: {error}")
        try:
            return self.exchange(child, command, data, timeout)
        finally:
            if child.poll() is None:
                self.kill(child)
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

    def exchange(self, child, command, data, timeout):
        """Feed the hook its request and read its reply, never blocking: every pipe is
        non-blocking, so a hook that stops reading (or writing) only ever costs the wait until
        the deadline, where it is killed. select() says only that some room or some bytes are
        there; a write takes what fits and the rest waits for the next pass. A write that finds no room though select
        said there was (macOS's select does, once the machine is short of pipe memory) waits before the next try,
        reading meanwhile: WRITE_BACKOFF_FIRST_SECONDS, doubled after each such write up to WRITE_BACKOFF_SECONDS."""
        deadline = time.monotonic() + timeout
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        blocked = False
        backoff = WRITE_BACKOFF_FIRST_SECONDS
        out, err = bytearray(), bytearray()
        pending = memoryview(data)
        for stream in (child.stdin, child.stdout, child.stderr):
            os.set_blocking(stream.fileno(), False)
        writing = [child.stdin] if pending else []
        if not pending:
            child.stdin.close()
        reading = [child.stdout, child.stderr]
        while reading or writing:
            left = deadline - time.monotonic()
            if left <= 0:
                self.kill(child)
                raise self.refused(command, f"no reply within {timeout:g} seconds; it was stopped")
            if blocked:
                readable, writable, _ = select.select(reading, [], [], min(left, backoff))
                backoff = min(backoff * 2, WRITE_BACKOFF_SECONDS)
            else:
                readable, writable, _ = select.select(reading, writing, [], min(left, 1.0))
            blocked = False
            for stream in writable:
                try:
                    sent = os.write(stream.fileno(), pending[:65536])
                except BlockingIOError:
                    sent, blocked = 0, True  # no room after all: back to the deadline check, then a wait
                except OSError:
                    sent = len(pending)  # it closed its stdin; its exit status says why
                else:
                    backoff = WRITE_BACKOFF_FIRST_SECONDS
                pending = pending[sent:]
                if not pending:
                    stream.close()
                    writing = []
            for stream in readable:
                try:
                    chunk = os.read(stream.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    reading.remove(stream)
                    continue
                if stream is child.stdout:
                    out += chunk
                    if len(out) > MAX_REPLY_BYTES:
                        self.kill(child)
                        raise self.refused(command, f"its reply is over {MAX_REPLY_BYTES} bytes; it was stopped")
                else:
                    err += chunk
                    del err[:-MAX_STDERR_BYTES]
        left = max(0.0, deadline - time.monotonic())
        try:
            code = child.wait(timeout=left)
        except subprocess.TimeoutExpired:
            self.kill(child)
            raise self.refused(command, f"it did not exit within {timeout:g} seconds; it was stopped")
        return code, bytes(out), bytes(err)

    def kill(self, child):
        """The hook and anything it started: its own process group, which it leads (it was
        started in a session of its own), so nothing of anyone else's is touched."""
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        grace = KILL_GRACE_SECONDS
        if self.deadline is not None:
            grace = min(grace, max(0, self.deadline - time.monotonic()))
        try:
            child.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass


# --- the client: what release/ calls -------------------------------------------------------

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
MAX_PREPARE_ROUNDS = 16
PREPARE_STEP_TIMEOUT = 600


def iso(moment):
    return moment.strftime(TIME_FORMAT) if moment is not None else None


def parse_time(text):
    from datetime import datetime, timezone
    return datetime.strptime(text, TIME_FORMAT).replace(tzinfo=timezone.utc) if text else None


def deploy_minutes(trains):
    """Per repo, the last recorded deploy-time event's last-5 median in minutes: all a hook's
    holds and pin warning need of the ledger's history."""
    minutes = {}
    for event in trains or ():
        if event.get("event") == "deploy-time" and isinstance(event.get("repo"), str):
            value = event.get("last5_median")
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            minutes[event["repo"]] = value if ok else None
    return minutes


class ProjectHook:
    """The project's hook as release/ asks it: one method a question, each a hook command (or,
    for the words and the merge's reason line, config data read here). Every reply has passed
    the runner's checks; the checks here are the ones a schema can't state (every repo asked
    about is answered, a real step has a timeout)."""

    def __init__(self, runner, config):
        self.runner = runner
        self.config = config
        self.known_flakes = tuple(config["known_flakes"])
        self._owners = {}

    def call(self, command, fields=None, dry_run=False):
        """The hook's reply. dry_run tells the hook the step is a rehearsal (train's -n); the
        controller's dry run (proc's) always says so."""
        return self.runner.call(command, fields, bool(dry_run) or proc.DRY_RUN)

    @staticmethod
    def refuse(command, why):
        raise HookRefused(command, why)

    # --- words --------------------------------------------------------------------------

    def text(self, name, **fields):
        """config's texts[name], with its fields filled in."""
        return self.config["texts"][name].format(**{key: fields[key] for key in TEXTS[name]})

    def reason(self, code, stdout, stderr):
        """The one line that says why a merge (or a deploy's rehearsal) stopped: the last line
        that starts with one of config's refusal_prefixes, else the last stderr line, else the
        last stdout line."""
        from .failures import safe_line
        errors = [line.strip() for line in stderr.splitlines() if line.strip()]
        refusals = [line for line in errors if line.startswith(tuple(self.config["refusal_prefixes"]))]
        output = [line.strip() for line in stdout.splitlines() if line.strip()]
        line = (refusals or errors or output or [f"{self.config['script_name']} exited {code} with no output"])[-1]
        return safe_line(line)

    # --- the merge ----------------------------------------------------------------------

    def prepare(self, step, out, requested=False):
        """A staged plan for plans.drive: each step the hook asks for is yielded, run by the
        caller, and its result goes back to the hook with the ones before it. Its result is why
        the step must wait, or None."""
        results = []
        for _ in range(MAX_PREPARE_ROUNDS + 1):
            reply = self.call("prepare", {"step": step, "requested": bool(requested), "results": results},
                              dry_run=out.get("dry_run"))
            planned = reply["next"]
            if planned["kind"] == "done":
                out["commands"].extend(planned["commands"])
                if planned["checkout"] is not None:
                    out["checkout"] = planned["checkout"]
                return planned["held"]
            if len(results) >= MAX_PREPARE_ROUNDS:
                break
            run = dict(planned["step"])
            run.setdefault("timeout", PREPARE_STEP_TIMEOUT)
            code, stdout, stderr = yield run
            results.append({"code": code, "stdout": stdout, "stderr": stderr})
        self.refuse("prepare", f"it asked for more than {MAX_PREPARE_ROUNDS} steps")

    def merge(self, item, head, worktree, dry_run=False, preview=False):
        step = self.call("merge", {"item": item, "head": head, "worktree": worktree, "preview": bool(preview)},
                         dry_run=dry_run)["step"]
        if not preview and "timeout" not in step:
            self.refuse("merge", "the merge step has no timeout")
        return step

    # --- the pin ------------------------------------------------------------------------

    def pin(self, wave, rows, dry_run=False, preview=False, checked=()):
        """(fields per repo, the plan or None). The fields are what each row starts with. checked: the repos whose
        pinned tree is the one a pre-merge check passed (#981), sent only when there are some."""
        asked = [{"repo": row["repo"], "sha": row.get("sha")} for row in rows]
        request = {"wave": wave, "rows": asked, "preview": bool(preview)}
        if checked:
            request["checked"] = sorted(checked)
        reply = self.call("pin", request, dry_run=dry_run)
        fields, plan = reply["fields"], reply["plan"]
        missing = [row["repo"] for row in rows if row["repo"] not in fields]
        if missing and not preview:
            self.refuse("pin", f"no fields for {', '.join(missing)}")
        if plan is not None and not preview:
            if "resource" not in plan:
                self.refuse("pin", "a real pin's plan needs its resource, open, steps and cleanup")
            planned = {row["repo"] for row in rows if row.get("sha")}
            stray = [step["repo"] for step in plan["steps"] if step["repo"] not in planned]
            if stray or len({step["repo"] for step in plan["steps"]}) != len(plan["steps"]):
                self.refuse("pin", "its steps must name each pinned repo at most once")
        return fields, plan

    def pin_result(self, wave, rows, outcomes, now, trains, dry_run=False):
        """Every planned row's outcome, judged at once: each row gets the hook's fields, and the
        pin's problems, each row's lines and the pin's warning come back."""
        reply = self.call("pin-result", {"wave": wave, "rows": rows, "outcomes": outcomes, "now": iso(now),
                                         "deploy_minutes": deploy_minutes(trains)}, dry_run=dry_run)
        for row in rows:
            row.update(reply["rows"].get(row["repo"]) or {})
        return {"problems": reply["problems"], "lines": reply["lines"], "warning": reply["warning"]}

    def pin_cleanup(self, resource):
        """The step that closes a resource a pin attempt left open (after a crash, at a restart or
        at a stop), from its journaled name alone."""
        return self.call("pin-cleanup", {"resource": resource})["step"]

    # --- the deploy ---------------------------------------------------------------------

    def holds(self, repos, now, trains, override=None, requested=False, simulate=False, dry_run=False):
        """{repo: hold or None} for every repo asked about; a hold's window has datetimes."""
        reply = self.call("holds", {"repos": list(repos), "now": iso(now), "deploy_minutes": deploy_minutes(trains),
                                    "override": {"reason": str(override.get("reason") or "")} if override else None,
                                    "requested": bool(requested), "simulate": bool(simulate)}, dry_run=dry_run)
        held = {}
        for repo in repos:
            if repo not in reply["holds"]:
                self.refuse("holds", f"no answer for {repo}")
            hold = reply["holds"][repo]
            if hold and hold["window"]:
                hold = dict(hold, window=dict(hold["window"], until=parse_time(hold["window"]["until"]),
                                              start=parse_time(hold["window"]["start"])))
            held[repo] = hold
        return held

    def deploy(self, repo, sha, worktrees, requested=False, dry_run=False, during=None, preview=False,
               release_run_id=None):
        fields = {"repo": repo, "sha": sha, "worktrees": list(worktrees),
                  "requested": bool(requested), "during": during, "preview": bool(preview)}
        if release_run_id is not None and self.config.get("supports_release_run_id"):
            fields["release_run_id"] = release_run_id
        reply = self.call("deploy", fields, dry_run=dry_run)
        plan = dict(reply["step"], rehearsal=reply["rehearsal"], notice=reply["notice"])
        if not preview and "cwd" not in plan:
            self.refuse("deploy", "the deploy step has no cwd")
        return plan

    def progress(self, lines, log_path):
        """The run ids a running deploy's log names, the last of each: {"release_run",
        "deploy_run", "request"}, each only when the log names one. lines are the log's last
        lines (none when the tail is one unfinished line); log_path is the log, for a hook that reads
        more of it."""
        return self.call("progress", {"lines": list(lines), "log_path": log_path})["found"]

    def verdict(self, repo, sha, code, text, now):
        """What a deploy that exited non-zero says, as the hook reads its log: hold, stop, lost or
        failed (deploy.judge_failed carries out the last)."""
        verdict = self.call("verdict", {"repo": repo, "sha": sha, "exit_code": code, "log": text,
                                        "now": iso(now)})["verdict"]
        return with_times(verdict)

    def recover(self, fields):
        """What a run whose end nobody saw comes to, from the facts the controller read."""
        return with_times(self.call("recover", fields)["verdict"])

    # --- failures -----------------------------------------------------------------------

    @staticmethod
    def test_key(test):
        return {field: (test.get(field) if isinstance(test.get(field), str) else None)
                for field in ("test", "name", "file", "kind", "rootdir", "job")}

    def classify(self, tests, run_repo):
        """Ask the hook who owns each failing test not asked about before, all at once."""
        keys, asked = [], []
        for test in tests:
            key = self.test_key(test)
            if key["test"] is None:
                key["test"] = ""
            memo = (run_repo, json.dumps(key, sort_keys=True))
            if memo not in self._owners and memo not in [entry[0] for entry in keys]:
                keys.append((memo, key))
        if keys:
            asked = self.call("classify", {"run_repo": run_repo, "tests": [key for _, key in keys]})["tests"]
            if len(asked) != len(keys):
                self.refuse("classify", f"{len(asked)} answers for {len(keys)} tests")
            for (memo, _), answer in zip(keys, asked):
                self._owners[memo] = (answer["owner"], answer["prefix"])

    def test_answer(self, test, run_repo):
        key = self.test_key(test)
        if key["test"] is None:
            key["test"] = ""
        memo = (run_repo, json.dumps(key, sort_keys=True))
        if memo not in self._owners:
            self.classify([test], run_repo)
        return self._owners[memo]

    def test_owner(self, test, run_repo):
        return self.test_answer(test, run_repo)[0]

    def test_prefix(self, test, run_repo):
        return self.test_answer(test, run_repo)[1]

    def deploy_times(self, recorded, production, now):
        reply = self.call("deploy-times", {"now": iso(now), "production": production, "recorded": recorded})
        return reply["deploy_time"]

    # --- the running code (#109) ----------------------------------------------------------

    def reports_running_code(self):
        """Whether the hook answers running-code: its config's optional running_code. A hook without it is never asked."""
        return bool(self.config.get("running_code"))

    def running_code(self, repo, sha, now):
        """The processes that should run repo's deployed sha, as the hook reads each one's state: what it runs, whether
        it's alive, its pending update. running.judge compares them."""
        return self.call("running-code", {"repo": repo, "sha": sha, "now": iso(now)})["processes"]


def with_times(verdict):
    if verdict.get("wait_until"):
        verdict = dict(verdict, wait_until=parse_time(verdict["wait_until"]))
    return verdict
