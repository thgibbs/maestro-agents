"""`maestro gemini-hook`: the hook agy runs on SessionStart, PreInvocation and Stop (skills/maestro/agy-plan.md, PR 2), from
the named hook `maestro` that `maestro setup` puts in each project's worktree folder (`.agents/hooks.json`).

It keeps Maestro's identity record for the agy process it runs under, ~/.maestro/agents/gemini/<pid>.json
(agents/gemini.py, record_from_hook), and says nothing to agy: it prints `{}` on stdout and nothing else, and exits 0,
whatever happens, except in a session Maestro controls: there, at the first model call of each conversation (a launch,
any /clear, a resume) and the first after each compaction, it prints the worker rules as an injected system message
(agy-plan.md PR 3, decision 4), {"injectSteps":[{"systemMessage":{"systemMessage":TEXT}}]}, and nothing else. At any
model call there it also hands on the release train's line about a gh pr create the worker ran (train_line, PR 7).

Why a file of its own: PreInvocation runs before every model call and blocks agy's loop, so the hook has a budget
(under 100 ms; agy-plan.md, "The hook's cost"). Importing maestro_cli costs about 140 ms on this machine, so bin/maestro
runs `gemini-hook` from here before it imports anything else, and maestro_cli's own `gemini-hook` command (which the
tests run in-process) calls the same run(). It needs only the standard library and the Gemini adapter, loaded by its path.

What it costs per call. The steady case, a PreInvocation in a conversation whose record already says it all: Python's
start, a read of stdin and of the parent's record, and nothing else (subprocess isn't even imported). Anything else (the
first call, a Stop, a new conversation or model, a resume in a new process) runs one `ps` for the parent's program and
start (hooks run outside agy's sandbox, where ps works: seen live), and writes the record only when it changed.

The steady case trusts the parent's record without asking ps when the payload and the environment match it exactly:
the same pid, Rex block and conversation. A new process at that pid would have to be agy resuming the same conversation
in the same block; were it so, status reads the record's start as an earlier process's and says unknown, which is safe.
"""

import importlib.machinery
import importlib.util
import json
import os
import re
import sys
import time

STDIN_BYTES = 4 * 1024 * 1024  # as maestro_cli's HOOK_STDIN_BYTES
ANCESTORS = 4  # how far up from the hook agy is looked for: `sh -c` may not exec the command
PS_TIMEOUT_SECONDS = 2  # well under the hook's own timeout (10 s), so agy never kills it before it answers
MAX_PID = 99999999  # as maestro_cli's
ANSWER = b"{}\n"  # what agy reads as "nothing to add", as the probe's `echo '{}'` printed it
# ps's lstart, under LC_ALL=C: "Wed Nov  4 21:06:59 2026", then the program's path.
PS_ROW = re.compile(r"\s*([0-9]+)\s+([A-Z][a-z]{2}) ([A-Z][a-z]{2})\s+([0-9]{1,2}) ([0-9]{2}:[0-9]{2}:[0-9]{2}) ([0-9]{4})\s+(.*\S)\s*")


def load_adapter():
    """agents/gemini.py, beside this file, loaded by its path as maestro_cli's load_agent loads it."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agents", "gemini.py")
    loader = importlib.machinery.SourceFileLoader("maestro_agent_gemini_hook", path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def read_payload(stream):
    """The hook's JSON from stdin, or {}: a hand run from a terminal reads nothing, so it never waits on a keyboard."""
    try:
        if stream is None or stream.isatty() is True:
            return {}
        data = json.loads(stream.buffer.read(STDIN_BYTES).decode("utf-8", "replace") or "{}")
    except (OSError, ValueError, RecursionError, AttributeError):
        return {}
    return data if isinstance(data, dict) else {}


def ps_row(pid):
    """(parent pid, start, program path) of a process, from one ps, or None. The start is ps's lstart under TZ=UTC, the
    form a Claude session file's procStart has on macOS and maestro_cli's liveness compares."""
    import subprocess  # here, not at the top: the steady case runs no process
    try:
        result = subprocess.run(["ps", "-o", "ppid=,lstart=,comm=", "-p", str(pid)], capture_output=True, text=True,
                                timeout=PS_TIMEOUT_SECONDS, env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    except (OSError, subprocess.SubprocessError):
        return None
    found = PS_ROW.fullmatch(result.stdout or "") if result.returncode == 0 else None
    if not found:
        return None
    parent, day, month, date, clock, year, program = found.groups()
    return int(parent), f"{day} {month} {int(date):2d} {clock} {year}", program


def proc_ticks(pid):
    """pid's start in clock ticks since boot, from /proc/<pid>/stat, as maestro_cli's proc_ticks reads it: a Linux
    procStart. None on macOS, or when it can't be read."""
    try:
        with open(os.path.join(os.environ.get("MAESTRO_PROC_DIR") or "/proc", str(int(pid)), "stat"), "rb") as handle:
            text = handle.read(4096).decode("ascii", "replace")
    except (OSError, ValueError, TypeError):
        return None
    fields = text.rpartition(")")[2].split()
    return fields[19] if len(fields) > 19 and fields[19].isdigit() else None


def hook_process(program):
    """(pid, start) of the agy process this hook runs under: the nearest ancestor whose program is agy, from the parent up
    (agy runs a hook as `sh -c COMMAND`, which may leave the shell in between). None when there's none close by: then
    the hook writes nothing, rather than a record naming the wrong pid."""
    pid = os.getppid()
    for _ in range(ANCESTORS):
        if pid <= 1:
            return None
        row = ps_row(pid)
        if row is None:
            return None
        parent, start, path = row
        if os.path.basename(path) == program:
            return pid, proc_ticks(pid) or start
        pid = parent
    return None


def leads_session(pid):
    """Under tmux (#863): whether agy is the program its pane was opened with, which leads its own session. One run from a
    worker's shell inherits the pane's marks and doesn't lead one, so it writes no record."""
    try:
        return os.getsid(pid) == pid
    except OSError:
        return False


def read_record(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def last_record(adapter, pid):
    """The pid's record, or None."""
    return read_record(adapter.record_path(pid))


def prune(adapter, keep):
    """Take out the records of agy processes that have ended, so the folder holds about one per live process."""
    directory = adapter.records_dir()
    try:
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries if re.fullmatch(r"[1-9][0-9]{0,9}\.json", entry.name)]
    except OSError:
        return
    for name in names:
        pid = int(name[:-5])
        if pid == keep:
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                os.unlink(os.path.join(directory, name))
            except OSError:
                pass
        except (OSError, ValueError, OverflowError):
            pass  # alive under another user, or a name no pid has: left alone


def write_record(adapter, pid, record):
    """The record, whole, by rename: a reader sees the old one or the new one, never part of one. The temporary name is
    this hook process's own, made with O_EXCL (tempfile would cost the hook its import)."""
    directory = adapter.records_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    temporary = os.path.join(directory, f".{pid}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(temporary, os.path.join(directory, f"{pid}.json"))
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


SCAN_LIMIT = 64 * 1024 * 1024  # the most of a transcript one call scans for CHECKPOINT rows; the rest waits for the next
SCAN_PERSIST = 256 * 1024  # a fast path that scanned this much new transcript keeps its place in the record
CHECKPOINT_MARK = b'"CHECKPOINT"'
REPLY_MARK = b'"PLANNER_RESPONSE"'


def scan_transcript(path, scanned):
    """{"offset", "inode", "checkpoint", "reply"}: scanned carried on to the transcript's end now, by its new whole lines.
    checkpoint is the newest CHECKPOINT row's step index seen (-1 for none), reply whether any model call is in it. A
    transcript that's another file now (a new inode) or shorter than the offset is scanned again from the start. One that
    isn't there yet is nothing new."""
    scanned = scanned if isinstance(scanned, dict) else {}
    state = {"offset": scanned.get("offset") if isinstance(scanned.get("offset"), int) else 0,
             "inode": scanned.get("inode"), "checkpoint": scanned.get("checkpoint") if isinstance(scanned.get("checkpoint"), int) else -1,
             "reply": scanned.get("reply") is True}
    if not path:
        return state
    try:
        handle = open(path, "rb")
    except OSError:
        return state
    with handle:
        info = os.fstat(handle.fileno())
        if info.st_ino != state["inode"] or info.st_size < state["offset"]:
            state = {"offset": 0, "inode": info.st_ino, "checkpoint": -1, "reply": False}
        handle.seek(state["offset"])
        chunk = handle.read(min(info.st_size - state["offset"], SCAN_LIMIT))
    end = chunk.rfind(b"\n") + 1  # whole lines only: a row agy is still writing waits for the next call
    if end <= 0:
        return state
    chunk = chunk[:end]
    state["offset"] += end
    if REPLY_MARK in chunk:
        state["reply"] = True
    if CHECKPOINT_MARK in chunk:
        for line in chunk.split(b"\n"):
            if CHECKPOINT_MARK not in line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            step = row.get("step_index") if isinstance(row, dict) else None
            if row.get("type") == "CHECKPOINT" and isinstance(step, int) and not isinstance(step, bool):
                state["checkpoint"] = max(state["checkpoint"], step)
    return state


TRAIN_LINES = "maestro-train-lines"  # in agy's folder, out of a worker's reach: the train PR hook's (release/bin/train_hook_pr_create.py)
TRAIN_WAIT_SECONDS = 7  # the most a model call waits on a pending line: under the hook's 10 s, so agy never kills it
TRAIN_PENDING_SECONDS = 60  # a pending mark older than this is a child that died, and isn't waited on
TRAIN_LINE_BYTES = 64 * 1024


def train_line(adapter, conversation):
    """The release train's line for this conversation, taken (agy-plan.md PR 7, Option A), or None. agy's PostToolUse
    can't hand the model a line, so each project's train PR hook leaves <conversation>.<step>.<tag>.pending in
    maestro-train-lines, in agy's own folder, before its detached child reads the command's result, and the child leaves <conversation>.<step>.<tag>.line,
    then takes its mark away. While any fresh mark is there it's waited on, for up to TRAIN_WAIT_SECONDS; each line is
    read, removed, and given in step order.
    The steady case is one listing of a folder, or none when there's no folder."""
    if not (isinstance(conversation, str) and adapter.SAFE_ID.fullmatch(conversation)):
        return None
    folder, prefix = os.path.join(adapter.agy_home(), TRAIN_LINES), conversation + "."
    deadline = time.monotonic() + TRAIN_WAIT_SECONDS
    while True:
        try:
            mine = [name for name in os.listdir(folder) if name.startswith(prefix)]
        except OSError:
            return None
        waiting = []
        for name in mine:
            if name.endswith(".pending"):
                try:
                    if time.time() - os.lstat(os.path.join(folder, name)).st_mtime < TRAIN_PENDING_SECONDS:
                        waiting.append(name)
                except OSError:
                    pass
        if not waiting or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    try:  # listed again: a child leaves its line before it takes its mark away, so a mark gone since is a line here now
        mine = [name for name in os.listdir(folder) if name.startswith(prefix)]
    except OSError:
        return None
    texts = []
    def order(name):
        step = name[len(prefix):].split(".", 1)[0]
        return (int(step) if step.isdigit() else -1, name)

    for name in sorted((name for name in mine if name.endswith(".line")), key=order):
        path = os.path.join(folder, name)
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as handle:
                text = handle.read(TRAIN_LINE_BYTES).decode("utf-8", "replace").strip()
            os.unlink(path)
        except OSError:
            continue
        if text:
            texts.append(text)
    return "\n\n".join(texts) or None


def injection_due(record):
    """Why the rules are due now in a controlled session, or None: a conversation they weren't given in yet (new
    conversation reasons: "launch", "clear" or "resume", told apart by the caller), or a CHECKPOINT after the one they
    were last given after ("compact"). Keyed on the CHECKPOINT row itself, so a compaction agy starts on its own counts,
    and once: the compaction's own model call comes before its row."""
    marker = record.get("injectedFor") if isinstance(record.get("injectedFor"), dict) else {}
    if marker.get("conversation") != record.get("sessionId"):
        return "new"
    scanned = record.get("scanned") or {}
    if isinstance(scanned.get("checkpoint"), int) and scanned["checkpoint"] > (marker.get("checkpoint") if isinstance(marker.get("checkpoint"), int) else -1):
        return "compact"
    return None


def run(adapter, payload, environ, written_at, rules=None):
    """The record for this hook's agy process, written when it says something its last one didn't, and the rules to
    inject now, if any (agy-plan.md PR 3): (what it did, text or None). Only a PreInvocation in a session Maestro controls
    gets text, and only when it's due (injection_due). rules is the slow path (maestro_cli's gemini_verdict and
    gemini_rules_text), asked only when the record can't answer: a new process or conversation, a verdict not made yet,
    or rules due. Raises on a failure to read or decide; main() answers {} whatever happens."""
    if not (isinstance(payload, dict) and payload.get("conversationId") and adapter.hook_place(environ)[0]):
        return "no block Maestro knows or no conversation", None
    event = payload.get("hookEventName")
    parent = os.getppid()
    if 0 < parent <= MAX_PID and event != "Stop":
        known = last_record(adapter, parent)
        if isinstance(known, dict) and isinstance(known.get("procStart"), str):
            again = adapter.record_from_hook(payload, environ, parent, known["procStart"], written_at, known)
            if again is not None and adapter.same_record(again, known):
                if event != "PreInvocation" or known.get("controlled") is False:
                    return "unchanged", None  # the steady case (the module's doc): no ps, no write
                if known.get("controlled") is True:
                    scanned = scan_transcript(adapter.transcript_path(known["sessionId"]), known.get("scanned"))
                    if injection_due(dict(known, scanned=scanned)) is None:
                        if scanned["offset"] - ((known.get("scanned") or {}).get("offset") or 0) >= SCAN_PERSIST:
                            try:
                                write_record(adapter, parent, dict(known, scanned=scanned))
                            except OSError:
                                pass
                        return "unchanged", train_line(adapter, known["sessionId"])
    process = hook_process(adapter.PROGRAM)
    if process is None:
        return "no agy process above the hook", None
    pid, start = process
    if not (0 < pid <= MAX_PID):
        return "no agy process above the hook", None
    if not environ.get("REX_BLOCK") and not leads_session(pid):
        return "not its pane's own program", None
    previous = last_record(adapter, pid)
    record = adapter.record_from_hook(payload, environ, pid, start, written_at, previous)
    if record is None:
        return "nothing to record", None
    if event == "Stop":
        titles, _problem = adapter.conversation_titles([record["sessionId"]])  # outside the sandbox: a worker can't read it
        if titles is not None:
            record["title"] = titles.get(record["sessionId"])
    text = None
    if event == "PreInvocation" and rules is not None:
        record["scanned"] = scan_transcript(adapter.transcript_path(record["sessionId"]), record.get("scanned"))
        if record["controlled"] is None:
            record["controlled"] = rules.gemini_verdict(record, previous)  # raises: asked again at the next call
            titles, _problem = adapter.conversation_titles([record["sessionId"]])
            if titles is not None:
                record["title"] = titles.get(record["sessionId"])
        due = injection_due(record) if record["controlled"] else None
        if due:
            if due == "new":
                # A /clear: this process ran a controlled conversation before this one (the record's prior, which a
                # SessionStart written first keeps, so the event order never matters).
                prior = record.get("prior") if isinstance(record.get("prior"), dict) else {}
                cleared = prior.get("controlled") is True and prior.get("sessionId") != record["sessionId"]
                due = "clear" if cleared else ("resume" if record["scanned"]["reply"] else "launch")
            text = rules.gemini_rules_text(record, due)
            if text:
                # The marker is written first, by rename, then the rules are printed (the owner's design, PR 3): a print
                # that fails leaves the marker saying they went, so they don't repeat. A marker write that fails still
                # injects (below): rules over context, since a worker without its rules is worse than the text twice.
                record["injectedFor"] = {"conversation": record["sessionId"], "checkpoint": record["scanned"]["checkpoint"]}
        if record["controlled"]:
            text = "\n\n".join(part for part in (text, train_line(adapter, record["sessionId"])) if part) or None
    if adapter.same_record(record, previous):
        return "unchanged", text
    try:
        write_record(adapter, pid, record)
    except OSError:
        if text is None:
            raise
        return "marker not written", text
    prune(adapter, pid)
    return "written", text


class SlowPath:
    """The rules' slow path for bin/maestro's fast entry: maestro_cli, imported only when it's asked (about 140 ms), from
    beside this file, so its bytecode is cached as bin/maestro's import of it is."""

    def __init__(self):
        self.cli = None

    def __getattr__(self, name):
        if self.cli is None:
            here = os.path.dirname(os.path.realpath(__file__))
            if here not in sys.path:
                sys.path.insert(0, here)
            import maestro_cli  # noqa: E402 - the slow path's own import
            self.cli = maestro_cli
        return getattr(self.cli, name)


def answer_bytes(text):
    """What the hook prints: the injection for a controlled session's PreInvocation, else {} (and a newline either way)."""
    if not text:
        return ANSWER
    return (json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]}) + "\n").encode("utf-8")


def now_text(environ):
    """Now, as maestro_cli's iso(now_utc()) writes it: MAESTRO_NOW when the tests fix it, else the clock."""
    fixed = environ.get("MAESTRO_NOW")
    if fixed:
        try:
            from datetime import datetime, timezone
            moment = datetime.fromisoformat(fixed.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def answer(stdout_fd=1, data=ANSWER):
    """{} on stdout, whole, and nothing else: agy reads it as nothing to add. Or, given, the injection's bytes."""
    view = memoryview(data)
    while view:
        try:
            written = os.write(stdout_fd, view)
        except InterruptedError:
            continue
        except OSError:
            return
        if written <= 0:
            return
        view = view[written:]


def main():
    """bin/maestro's fast path. Any failure still answers {} and exits 0, so a broken hook costs only its record (which
    reads as unknown) and never says anything to agy."""
    stdout, sys.stdout = sys.stdout, sys.stderr  # nothing the work prints can reach agy
    data = ANSWER
    try:
        _what, text = run(load_adapter(), read_payload(sys.stdin), os.environ, now_text(os.environ), SlowPath())
        data = answer_bytes(text)
    except BaseException:  # noqa: B036 - the hook answers whatever happened, a KeyboardInterrupt included
        data = ANSWER
    finally:
        sys.stdout = stdout
    answer(data=data)
    return 0
