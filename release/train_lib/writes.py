"""The production write runner (#185): a worker proposes a command, the owner approves that exact command on the
Maestro page, and the controller runs it verbatim, once, so he never types it.

Maestro knows nothing about what a command does. Checks such as row counts, the transaction and network access live in
the project's own command. The runner guards against accidents (a wrong or stale command, the wrong file, a changed
script, a write run twice), not attacks: the owner's call of 2026-11-15.

A proposal (`maestro propose-write`, which sends `train write propose`, op write-propose):

- command: the exact text, run later as `/bin/sh -c COMMAND` from cwd, the directory it was proposed from.
- files (`--file NAME`): sealed. Each is copied at proposal time into <store dir>/writes/<id>/sealed/NAME (the folder
  0700, the copy 0400), and the command reaches the copy through $MAESTRO_SEALED. The command must name each as
  $MAESTRO_SEALED/NAME.
- bound (`--bind NAME`, and the command's first word when it's a relative path to a file under cwd): used in place,
  checked again right before the launch. A bound file that changed or went stops the launch: the write ends failed,
  never started.
- start, end (`--start`, `--end`, #949): optional, each an ISO-8601 time with its UTC offset, stored as UTC. An approved
  write never launches before its start, so the owner can approve it early; one that hasn't started by its end expires.
  --end needs --start.
- hash: SHA-256 of canonical JSON {"command", "cwd", "files": [[name, sha256]...], "bound": [[name, sha256]...],
  "start", "end"}, each list sorted by name. The owner's Approve carries it back, and one that doesn't match is stale.

Every file is a regular file under cwd, named by a normalised relative path (no absolute path, no `..`), UTF-8 text, and
read once: what is hashed, stored and sealed is the same bytes. The command and the files' text together fit
DISPLAY_MAX, the most the page shows in full. The proposal is read outside the controller's lock, so a slow disk never
holds it, and a file is opened without blocking, so a FIFO named by mistake can't hang the controller.

The lifecycle: proposed, approved, launching, running, then succeeded, failed or unknown. A proposal can also end
rejected (the owner), withdrawn (its proposer), superseded (its proposer's --replaces) or expired.

- Expiry is one predicate (expiry_problem, from deadline), asked by the Approve, by the launch under the lock, and by
  the lane's sweep: a proposal not approved within PROPOSAL_SECONDS, an approval not launched within APPROVAL_SECONDS of
  the later of the approval and the start; with an end time, a write not started by then, whatever it waited on.
- One write runs at a time per project. An approved write waits while another is launching or running. It never waits
  for a deploy wave: the lane runs first in every loop pass, before the deploy's supervision and everything else.
- The launch goes through launcher.py, as a deploy's does: a waiter detached from the controller, a receipt with the
  pid and its start time, an exit file, and a claim. The row is launching (which consumes the approval) before the
  launcher is started, and running once the launcher releases its claim lock without expiring.
- The exit file decides: 0 is succeeded; a signal, or an exit over 128 (a shell's way of saying its command was
  killed), is unknown; anything else is failed. A restarted controller reads the exit file, so a write that ends across
  a restart records its real result.
- unknown otherwise only when nobody saw how it ended: its process gone (pid and start time) with no exit file, or a
  launch that took its claim and never said it started. Maestro doesn't guess or retry: the proposer settles it by
  reading the target.
- A launching row with no receipt: the controller takes the claim itself (a file with CONTROLLER_CLAIM in it, made whole
  with link, so it is never mistaken for the launcher's empty one). Took it: nothing ran, and nothing can, so the write
  ends failed, never started. The launcher's claim and no receipt past LAUNCH_STUCK_SECONDS: unknown.

Every state change and the messages it causes (an owner row, notice kind write_<state>, and a row to the proposer's
session) commit in one transaction. The text never carries the command: the page shows it, byte for byte.

A batch is one notice (#1105). A write's messages wait NOTICE_WINDOW_SECONDS before they go, and a write from the same
proposer for the same ref reaching the same state in that time joins them: one owner row and one proposer row name the
whole group (the outbox's writes), and each join starts the wait again. A failed or unknown write is told at once, alone.
"""

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import sys
import time
from datetime import datetime, timedelta, timezone

from . import proc
from . import ride_alongs
from .common import parse_ts
from .store import StoreError

PROPOSAL_SECONDS = 24 * 3600
APPROVAL_SECONDS = 3600
DISPLAY_MAX = 64 * 1024  # bytes of command and file text the page shows in full
OUTPUT_MAX = 64 * 1024  # the most of a run's output the store keeps (its end)
WHY_MAX = 2000
REASON_MAX = 300
FILES_MAX = 20
SERIES_MAX = 1000  # files in one series (#1104)
SERIES_BYTES_MAX = 64 * 1024 * 1024  # all of a series' files together; each is at most DISPLAY_MAX
SERIES_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "series.py")
LAUNCH_STUCK_SECONDS = 120
CONTROLLER_CLAIM = "controller: nothing started\n"
OPEN_STATES = ("proposed", "approved", "launching", "running")
LIVE_STATES = ("launching", "running")
END_STATES = ("succeeded", "failed", "unknown", "rejected", "expired", "withdrawn", "superseded")
SHOWN_ENDED = 5  # ended writes state shows, newest ended first: what the page shows, and no more each poll
# How long a write's messages wait for the rest of their group before they go (#1105). TRAIN_WRITE_NOTICE_SECONDS sets it.
NOTICE_WINDOW_SECONDS = 60
TOLD_AT_ONCE = ("failed", "unknown")  # each needs the owner's eyes on that write: told alone, without the wait
SESSION_ID_CHARS = 200
REF_CHARS = 200


class ProposalRefused(Exception):
    """A proposal that can't be recorded. Nothing was."""


def now():
    from .pin import utc_now
    return utc_now()


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp():
    """Now, as the store writes times: on the clock expiry is judged by."""
    return iso(now())


def writes_dir(db):
    """Where each write's sealed files and launch files live: writes/ beside the store."""
    return os.path.join(os.path.dirname(os.path.abspath(db)), "writes")


# --- the proposal ----------------------------------------------------------------------------------------------

def name_problem(name):
    """Why name can't name a file under cwd, or None: a normalised relative path, no `..`, nothing odd in it."""
    if not isinstance(name, str) or not name:
        return "a file name is empty"
    if any(ord(c) < 32 or c == "\x7f" for c in name):
        return f"{name!r} has a control character in it"
    if os.path.isabs(name):
        return f"{name} is an absolute path: name a file under the directory you propose from"
    if os.path.normpath(name) != name or name.split("/")[0] == ".." or name == ".":
        return f"{name} isn't a plain relative path under the directory you propose from (no .., no ./, no //)"
    return None


def read_file(cwd, name, limit, too_big=None):
    """The bytes of the regular file cwd/name, at most limit of them, read once. Raises ProposalRefused, with too_big
    when it's over limit."""
    path = os.path.join(cwd, name)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as error:
        raise ProposalRefused(f"{name} can't be read: {error.strerror or error}")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ProposalRefused(f"{name} isn't a regular file")
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError as error:
        raise ProposalRefused(f"{name} can't be read: {error.strerror or error}")
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > limit:
        if too_big:
            raise ProposalRefused(too_big)
        raise ProposalRefused(f"the command and its files are over {DISPLAY_MAX // 1024} KB, the most the page can show "
                              "in full")
    return data


def as_text(name, data):
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ProposalRefused(f"{name} isn't UTF-8 text, so the page couldn't show it")


def leading_file(command, cwd):
    """The command's first word, when it's a relative path (the project's wrapper, say), named as name_problem wants;
    else None. It's bound whether or not it exists yet, so a missing one refuses the proposal when it's read, and is
    never left unbound to be made later. One that leaves cwd (`../x`) refuses at once (ProposalRefused): it couldn't be
    bound. Assignments before it (NAME=value) are skipped. A word with a $ in it, and a command shlex can't split,
    name none."""
    try:
        # Operators (; & | < > ( )) split apart, so `tools/run.sh; echo done` still names tools/run.sh.
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return None
    while words and "=" in words[0] and words[0].split("=", 1)[0].isidentifier():
        words.pop(0)
    if not words or "/" not in words[0] or os.path.isabs(words[0]) or "$" in words[0]:
        return None
    if ".." in words[0].split("/"):
        # Checked before it's normalised: through a symlinked folder, link/../run.sh isn't run.sh.
        raise ProposalRefused(f"the command runs {words[0]}, which can't be bound: name it without ..")
    name = os.path.normpath(words[0])
    problem = name_problem(name)
    if problem:
        raise ProposalRefused(f"the command runs {words[0]}, which can't be bound: {problem}")
    return name


def proposal_hash(command, cwd, files, bound, start=None, end=None, series=None):
    body = {"command": command, "cwd": cwd,
            "files": sorted([entry["name"], entry["sha256"]] for entry in files),
            "bound": sorted([entry["name"], entry["sha256"]] for entry in bound), "start": start, "end": end}
    if series:
        body["series"] = [[entry["name"], entry["sha256"]] for entry in series]  # in order: the order runs
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                          .encode("utf-8")).hexdigest()


def text_field(fields, name, limit, required=True):
    value = fields.get(name)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ProposalRefused(f"{name} is required" if value is None else f"{name} must be text")
    if len(value) > limit:
        raise ProposalRefused(f"{name} is over {limit} characters")
    return value


def window_time(fields, name):
    """fields[name], an ISO-8601 time with its UTC offset, as the store's UTC text, or None when it's absent. Raises
    ProposalRefused: a time with no offset could be read in the wrong zone."""
    value = fields.get(name)
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        moment = None
    if moment is None:
        raise ProposalRefused(f"--{name} {value!r} isn't a time: give it as, say, 2026-12-07T19:00-06:00")
    if moment.tzinfo is None:
        raise ProposalRefused(f"--{name} {value} needs its UTC offset, such as -06:00, or Z for UTC")
    return iso(moment.astimezone(timezone.utc))


def read_proposal(fields):
    """A proposal request's fields, checked, with every file read: the row to insert, less its id. Raises
    ProposalRefused. Reads the disk: call it outside the controller's lock."""
    allowed = {"command", "cwd", "files", "bind", "series", "why", "ref", "proposer", "proposer_name", "replaces", "start",
               "end"}
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise ProposalRefused(f"a proposal has no field {unknown[0]!r}")
    command = fields.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ProposalRefused("the command is empty")
    if "\x00" in command:
        raise ProposalRefused("the command has a NUL in it")
    cwd = fields.get("cwd")
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or os.path.normpath(cwd) != cwd:
        raise ProposalRefused("cwd must be the absolute directory it was proposed from")
    if not os.path.isdir(cwd):
        raise ProposalRefused(f"{cwd} isn't a directory")
    why = text_field(fields, "why", WHY_MAX)
    ref = text_field(fields, "ref", REF_CHARS, required=False)
    proposer = text_field(fields, "proposer", SESSION_ID_CHARS)
    proposer_name = text_field(fields, "proposer_name", SESSION_ID_CHARS, required=False)
    start, end = window_time(fields, "start"), window_time(fields, "end")
    if end is not None:
        if start is None:
            raise ProposalRefused("--end needs --start")
        if end <= start:
            raise ProposalRefused(f"--end ({end}) must come after its start ({start})")
        if parse_ts(end) <= now():
            raise ProposalRefused(f"--end ({end}) has already passed")
    replaces = fields.get("replaces")
    if replaces is not None and (not isinstance(replaces, int) or isinstance(replaces, bool) or replaces < 1):
        raise ProposalRefused("replaces must be a write's number")
    names = {}
    for key in ("files", "bind", "series"):
        value = fields.get(key) or []
        if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
            raise ProposalRefused(f"{key} must be a list of file names")
        for name in value:
            problem = name_problem(name)
            if problem:
                raise ProposalRefused(problem)
        if key == "series" and len(set(value)) != len(value):
            twice = next(name for name in value if value.count(name) > 1)
            raise ProposalRefused(f"{twice} is named twice in the series: each file runs once")
        names[key] = list(dict.fromkeys(value))
    series_names = names["series"]
    if series_names:
        if "$MAESTRO_FILE" not in command and "${MAESTRO_FILE}" not in command:
            raise ProposalRefused("a series' command doesn't name $MAESTRO_FILE, so it would run the same way for "
                                  "every file")
        if len(series_names) > SERIES_MAX:
            raise ProposalRefused(f"a series has at most {SERIES_MAX} files")
        overlap = set(series_names) & (set(names["files"]) | set(names["bind"]))
        if overlap:
            raise ProposalRefused(f"{sorted(overlap)[0]} is both sealed and in the series: name it once")
    for name in names["files"]:
        if f"$MAESTRO_SEALED/{name}" not in command and f"${{MAESTRO_SEALED}}/{name}" not in command:
            raise ProposalRefused(f"--file {name}: the command doesn't name it as $MAESTRO_SEALED/{name}, so it would "
                                  "never read the sealed copy")
    both = set(names["files"]) & set(names["bind"])
    if both:
        raise ProposalRefused(f"{sorted(both)[0]} is both sealed and bound: name it once")
    leading = leading_file(command, cwd)
    if leading and leading not in names["bind"]:
        # What runs is the file in place, so it's bound even when a sealed copy of it is named too.
        names["bind"].insert(0, leading)
    if len(names["files"]) + len(names["bind"]) > FILES_MAX:
        raise ProposalRefused(f"a proposal names at most {FILES_MAX} files")
    left = DISPLAY_MAX - len(command.encode("utf-8"))
    if left < 0:
        raise ProposalRefused(f"the command is over {DISPLAY_MAX // 1024} KB, the most the page can show in full")
    read = {}
    for key in ("files", "bind"):
        read[key] = []
        for name in names[key]:
            data = read_file(cwd, name, left)
            left -= len(data)
            read[key].append({"name": name, "sha256": hashlib.sha256(data).hexdigest(), "text": as_text(name, data),
                              "data": data})
    files = [{k: v for k, v in entry.items() if k != "data"} for entry in read["files"]]
    bound = [{k: v for k, v in entry.items() if k != "data"} for entry in read["bind"]]
    # A series' files are each at most what the page shows in full, viewed one at a time, and their text stays in the
    # sealed copies, out of the store's row (#1104).
    series, total, sealed = [], 0, [(entry["name"], entry["data"]) for entry in read["files"]]
    for name in series_names:
        data = read_file(cwd, name, DISPLAY_MAX, f"{name} is over {DISPLAY_MAX // 1024} KB, the most the page shows of "
                                                 "one file")
        as_text(name, data)
        total += len(data)
        if total > SERIES_BYTES_MAX:
            raise ProposalRefused(f"the series' files are over {SERIES_BYTES_MAX // (1024 * 1024)} MB together")
        series.append({"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
        sealed.append((name, data))
    return {"command": command, "cwd": cwd, "files": files, "bound": bound, "series": series or None, "why": why,
            "ref": ref, "proposer": proposer, "proposer_name": proposer_name, "replaces": replaces, "start_at": start,
            "end_at": end, "hash": proposal_hash(command, cwd, files, bound, start, end, series), "sealed": sealed}


def seal(folder, sealed):
    """Copy each sealed file's bytes into folder/sealed/NAME: the folders 0700, each copy 0400."""
    root = os.path.join(folder, "sealed")
    os.makedirs(root, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    os.chmod(root, 0o700)
    for name, data in sealed:
        path = os.path.join(root, name)
        parent = os.path.dirname(path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)


# --- the checks --------------------------------------------------------------------------------------------------

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def deadline(row):
    """(when, why) a proposed or approved row expires, or None for any other: a proposal PROPOSAL_SECONDS after the later
    of its proposal and its start; an approval APPROVAL_SECONDS after the later of the approval and its
    start. A row with an end time expires at its end alone: the proposer named the window."""
    end = parse_ts(row["end_at"])
    missed = (end, f"its end time, {row['end_at']}, passed before it started") if end else None
    if row["state"] in ("proposed", "approved") and missed:
        return missed
    if row["state"] == "proposed":
        since, start = parse_ts(row["proposed_at"]), parse_ts(row["start_at"])
        if since and start and start > since:
            return start + timedelta(seconds=PROPOSAL_SECONDS), (f"it wasn't approved within {PROPOSAL_SECONDS // 3600} "
                                                                 "hours of its start time")
        return ((since or EPOCH) + timedelta(seconds=PROPOSAL_SECONDS),
                f"it wasn't approved within {PROPOSAL_SECONDS // 3600} hours of its proposal")
    if row["state"] == "approved":
        since, start = parse_ts(row["approved_at"]), parse_ts(row["start_at"])
        if since and start and start > since:
            return start + timedelta(seconds=APPROVAL_SECONDS), (f"it didn't start within {APPROVAL_SECONDS // 60} "
                                                                 "minutes of its start time")
        return ((since or EPOCH) + timedelta(seconds=APPROVAL_SECONDS),
                f"it didn't start within {APPROVAL_SECONDS // 60} minutes of its approval")
    return None


def expiry_problem(row, moment):
    """Why row has expired at moment, or None: past its deadline. The one predicate the Approve, the launch and the sweep
    all ask."""
    due = deadline(row)
    return due[1] if due and moment >= due[0] else None


def started_by(row, moment):
    """Whether row's start time, if it has one, has come by moment: before it, an approved write waits."""
    start = parse_ts(row["start_at"])
    return start is None or start <= moment


def changed_files(row, folder):
    """The first sealed or bound file whose bytes no longer match the proposal, with why, or None. A sealed file is
    read from its sealed copy, a bound one from cwd."""
    for entry in json.loads(row["files"]):
        path = os.path.join(folder, "sealed", entry["name"])
        if file_sha(path) != entry["sha256"]:
            return f"the sealed copy of {entry['name']} is missing or changed"
    for entry in json.loads(row["series"] or "[]"):
        if file_sha(os.path.join(folder, "sealed", entry["name"])) != entry["sha256"]:
            return f"the sealed copy of {entry['name']} is missing or changed"
    for entry in json.loads(row["bound"]):
        if file_sha(os.path.join(row["cwd"], entry["name"])) != entry["sha256"]:
            return f"{entry['name']} changed since it was proposed"
    return None


def series_progress(log_path):
    """The series runner's progress file beside the log (series.py), or None."""
    try:
        with open(log_path + ".series", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def series_progress_text(progress):
    """How far a series got, for a result nobody saw the end of."""
    if not progress or not isinstance(progress.get("total"), int):
        return "its progress can't be read"
    text = f"{progress.get('done', 0)} of {progress['total']} files had succeeded"
    return text + (f", and {progress['current']} was running" if progress.get("current") else "")


def series_result(code, progress, total):
    """(state, reason) for a series that exited code, from its progress (series.run's)."""
    state, reason = exit_state(code)
    done = progress.get("done") if progress else None
    failed = progress.get("failed") if progress else None
    if code == 0 and done == total:
        return "succeeded", f"all {total} files ran, in order"
    if isinstance(failed, dict) and isinstance(done, int) and code != 0:
        after = total - failed.get("index", done + 1)
        what = reason[3:] if reason.startswith("it ") else reason
        return state, (f"file {failed.get('index')} of {total}, {failed.get('name')}, {what}: {done} before it "
                       f"succeeded, and {after} after it didn't run")
    if progress and progress.get("stopped") == "window" and isinstance(done, int):
        return "failed", (f"its window closed after file {done} of {total}: {done} succeeded, and {total - done} didn't "
                          f"run, from {progress.get('next')} on")
    return "unknown", f"{reason}, but {series_progress_text(progress)}"


def file_sha(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)


def exit_state(code):
    """(state, reason) for the exit status the launcher's waiter recorded."""
    if not isinstance(code, int):
        return "unknown", "its exit status can't be read"
    if code == 0:
        return "succeeded", "it exited 0"
    if code < 0:
        return "unknown", f"it was killed by signal {-code}"
    if code > 128:
        return "unknown", f"it exited {code}, as a shell does when its command is killed by signal {code - 128}"
    return "failed", f"it exited {code}"


def read_output(path):
    """The end of the run's log, at most OUTPUT_MAX bytes, as text."""
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            handle.seek(max(0, size - OUTPUT_MAX))
            data = handle.read(OUTPUT_MAX)  # bounded even while the log grows
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    return ("(the start is cut: only the last 64 KB is kept)\n" + text) if size > OUTPUT_MAX else text


def take_claim(log_path):
    """The controller's claim on a launch, so it can never start: True when taken, False when the launch holds it.
    Made whole (a file written, then linked into place), so it is never the launcher's empty one."""
    claim = log_path + ".claim"
    temp = f"{claim}.controller-{os.getpid()}"
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(CONTROLLER_CLAIM)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.link(temp, claim)
        return True
    except FileExistsError:
        return False
    finally:
        os.unlink(temp)


def claim_holder(log_path):
    """controller, launch, or None: who holds the launch's claim."""
    try:
        with open(log_path + ".claim", encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    except OSError:
        return "launch"
    return "controller" if text == CONTROLLER_CLAIM else "launch"


def halted_watch(watch):
    """One look at a write a halt found launching or running ({"id", "log_path", "pid", "pid_start"}): how it ended, or
    None while it may still run. A launch with no receipt yet may still start its command, so it's watched until its
    receipt names a pid (taken into watch) or its claim says nothing started; gone only with that pid known, as a
    halted deploy's watch is."""
    from .supervise import deploy_end, read_json
    if watch.get("pid") is None:
        receipt = read_json(watch["log_path"] + ".receipt")
        if receipt is not None and isinstance(receipt.get("pid"), int):
            watch.update(pid=receipt["pid"], pid_start=receipt.get("start"))
        elif claim_holder(watch["log_path"]) == "controller":
            return "never started: the controller holds its claim"
    ended, alive = deploy_end(watch)
    if ended is not None:
        return f"exited {ended.get('code')}"
    if not alive and watch.get("pid") is not None:
        return "is gone with no exit status"
    return None


# --- what the owner and the proposer hear ------------------------------------------------------------------------

def who(row):
    return row["proposer_name"] or row["proposer"]


def owner_text(row, state, reason=None):
    head = f"Production write {row['id']} by {who(row)}"
    why = f" ({reason})" if reason else ""
    window = ""
    if row.get("start_at"):
        until = f" until {row['end_at']}" if row.get("end_at") else ""
        window = f" It runs from {row['start_at']}{until}; approved early, it waits until then."
    count = len(json.loads(row["series"])) if row.get("series") else 0
    if count:
        window += f" It runs one command once for each of its {count} files, in order, and stops at the first that fails."
    return {"proposed": f"{head} waits for you: {row['why']}.{window} Read the exact command with View on its entry in "
                        f"{who(row)}'s screen on the Maestro page (Other open items when that agent isn't listed), and "
                        "approve or reject it there.",
            "approved": f"{head} was approved.",
            "succeeded": f"{head} succeeded{why}. Its output is on the Maestro page.",
            "failed": f"{head} failed{why}. What that means (rolled back or not) is in its output on the Maestro page.",
            "unknown": f"{head} ended unknown{why}: nobody saw how it ended. {who(row)} settles it by reading the "
                       "target; Maestro doesn't guess or retry. Its output is on the Maestro page.",
            "rejected": f"{head} was rejected{why}. Nothing ran.",
            "expired": f"{head} expired{why}. Nothing ran.",
            "withdrawn": f"{head} was withdrawn by {who(row)}. Nothing ran.",
            "superseded": f"{head} was replaced by {who(row)}'s new proposal. Nothing ran."}.get(state)


OWNER_HEAD = re.compile(r"Production write ([1-9][0-9]{0,8}) by ")  # owner_text's fixed start


def owner_text_write_id(text):
    """#241: the write id an owner text of owner_text's starts with, or None. The sender passes it as `notify --write`.
    Anchored at the start: a gone proposer's follow-up ("For <session> (that session is gone): Your production write
    N ...") is read by worker_text_write_id instead (#244)."""
    found = OWNER_HEAD.match(text or "")
    return int(found.group(1)) if found else None


WORKER_HEAD = re.compile(r"Your production write ([1-9][0-9]{0,8}) ")  # worker_text's fixed start


def worker_text_write_id(text):
    """#244: the write id a worker text of worker_text's starts with, or None."""
    found = WORKER_HEAD.match(text or "")
    return int(found.group(1)) if found else None


def worker_text(row, state, reason=None):
    why = f" ({reason})" if reason else ""
    base = f"Your production write {row['id']}"
    return {"succeeded": f"{base} succeeded{why}. Its output is on the Maestro page (train write show {row['id']}).",
            "failed": f"{base} failed{why}. Read its output with train write show {row['id']}."
                      + (" To go on from there, propose the rest as a new series." if row.get("series") else ""),
            "unknown": f"{base} ended unknown{why}: nobody saw how it ended. Settle it by reading the target, and say "
                       f"what you find. Its output: train write show {row['id']}.",
            "rejected": f"{base} was rejected by the owner{why}. Nothing ran.",
            "expired": f"{base} expired{why}. Nothing ran. Propose it again if it's still needed."}.get(state)


def id_ranges(ids):
    """The ids as ranges, "1-3, 7" for [1, 2, 3, 7]: a batch's ids fit a notice's text."""
    spans = []
    for write_id in sorted(ids):
        if spans and write_id == spans[-1][1] + 1:
            spans[-1][1] = write_id
        else:
            spans.append([write_id, write_id])
    return ", ".join(str(first) if first == last else f"{first}-{last}" for first, last in spans)


def group_reasons(rows):
    """The group's reasons: "wrong tenant" when they share one, "1-2: wrong tenant; 3: stop" when they differ, or None.
    A rejection's reason is what its proposer fixes before proposing again."""
    by_reason = {}
    for row in rows:
        if row.get("reason"):
            by_reason.setdefault(row["reason"], []).append(row["id"])
    if not by_reason:
        return None
    if len(by_reason) == 1 and len(next(iter(by_reason.values()))) == len(rows):
        return next(iter(by_reason))
    return "; ".join(f"{id_ranges(ids)}: {reason}" for reason, ids in by_reason.items())


GROUP_WHY_EXCERPT = 300  # each why a group's proposal notice quotes; its page has the whole why


def excerpt(text, limit=GROUP_WHY_EXCERPT):
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def group_owner_text(rows, state):
    """owner_text for a group of writes (#1105), rows its writes in id order, all one proposer's for one ref."""
    first, last = rows[0], rows[-1]
    name = who(first)
    head = f"{len(rows)} production writes by {name}"
    span = f"writes {id_ranges([row['id'] for row in rows])}" + (f", for {first['ref']}" if first.get("ref") else "")
    what = (excerpt(first["why"]) if first["why"] == last["why"]
            else f"{excerpt(first['why'])} through {excerpt(last['why'])}")
    window = (" Some run only in their window; approved early, they wait until then."
              if any(row.get("start_at") for row in rows) else "")
    why = f"; {group_reasons(rows)}" if group_reasons(rows) else ""
    return {"proposed": f"{head} wait for you: {what} ({span}).{window} Read each exact command with View on its entry "
                        f"in {name}'s screen on the Maestro page (Other open items when that agent isn't listed), and "
                        "approve or reject them there.",
            "approved": f"{head} were approved ({span}).",
            "succeeded": f"{head} succeeded ({span}). Their output is on the Maestro page.",
            "rejected": f"{head} were rejected ({span}{why}). Nothing ran.",
            "expired": f"{head} expired ({span}{why}). Nothing ran.",
            "withdrawn": f"{head} were withdrawn by {name} ({span}). Nothing ran.",
            "superseded": f"{head} were replaced by {name}'s new proposals ({span}). Nothing ran."}.get(state)


def group_worker_text(rows, state):
    """worker_text for a group of writes (#1105)."""
    base = f"Your production writes {id_ranges([row['id'] for row in rows])}"
    why = f" ({group_reasons(rows)})" if group_reasons(rows) else ""
    return {"succeeded": f"{base} succeeded. Their output is on the Maestro page (train write show N, for each).",
            "rejected": f"{base} were rejected by the owner{why}. Nothing ran.",
            "expired": f"{base} expired{why}. Nothing ran. Propose them again if they're still needed."}.get(state)


def notice_window():
    try:
        value = float(os.environ.get("TRAIN_WRITE_NOTICE_SECONDS", NOTICE_WINDOW_SECONDS))
    except ValueError:
        return NOTICE_WINDOW_SECONDS
    return value if value >= 0 else NOTICE_WINDOW_SECONDS


def open_group(store, audience, recipient, kind, row, moment):
    """The outbox row of row's group still waiting out its window, or None. Only a row never tried: once tried, Maestro
    may have its key, so its words can't change."""
    for group in reversed(store.rows("outbox", "WHERE audience = ? AND recipient IS ? AND notice_kind = ? AND writes IS "
                                     "NOT NULL AND state = 'pending' AND attempts = 0 AND error IS NULL AND next_try > ?",
                                     (audience, recipient, kind, moment))):
        first = store.conn.execute("SELECT proposer, ref FROM writes WHERE id = ?",
                                   (json.loads(group["writes"])[0],)).fetchone()
        if first is not None and tuple(first) == (row["proposer"], row.get("ref")):
            return group
    return None


def tell_state(store, row, state, reason=None):
    """Queue the messages write row reaching state sends, in the caller's transaction (#1105). Failed and unknown go at
    once, alone. Any other joins its group's row still waiting out its window, which waits again from now, or starts
    one that waits the window."""
    messages = messages_for(row, state, reason)
    if state in TOLD_AT_ONCE:
        for audience, recipient, text, kind in messages:
            store.add_outbox(audience, text, recipient=recipient, notice_kind=kind)
        return
    moment = now()
    until = iso(moment + timedelta(seconds=notice_window()))
    for audience, recipient, text, kind in messages:
        group = open_group(store, audience, recipient, kind, row, iso(moment))
        if group is None:
            store.add_outbox(audience, text, recipient=recipient, notice_kind=kind, writes=[row["id"]], next_try=until)
            continue
        ids = json.loads(group["writes"]) + [row["id"]]
        cursor = store.conn.execute("SELECT id, proposer, proposer_name, why, ref, start_at, reason FROM writes WHERE id IN "
                                    "(SELECT value FROM json_each(?)) ORDER BY id", (json.dumps(ids),))
        names = [column[0] for column in cursor.description]
        rows = [dict(zip(names, found)) for found in cursor.fetchall()]
        joined = (group_owner_text if audience == "owner" else group_worker_text)(rows, state)
        from .sender import TEXT_LIMIT, plain_text  # here, since sender imports this module
        # The sender would cut it, losing reasons: this write starts the next group.
        if len(plain_text(joined)) > TEXT_LIMIT:
            store.add_outbox(audience, text, recipient=recipient, notice_kind=kind, writes=[row["id"]], next_try=until)
            continue
        store.update("outbox", group["id"], text=joined, writes=json.dumps(ids), next_try=until, updated=stamp())


def messages_for(row, state, reason=None):
    """The outbox rows a write reaching state sends: (audience, recipient, text, notice_kind) each."""
    out = []
    text = owner_text(row, state, reason)
    if text:
        out.append(("owner", None, text, f"write_{state}"))
    text = worker_text(row, state, reason)
    if text:
        out.append(("worker", row["proposer"], text, f"write_{state}"))
    return out


# --- the runner ------------------------------------------------------------------------------------------------

class Writes:
    """The write lane and the owner's and the proposer's actions, over a controller.Controller."""

    def __init__(self, controller):
        self.controller = controller

    # --- the store ---

    def rows(self, where="", params=()):
        return self.controller.store_rows("writes", where, params)

    def row(self, write_id):
        found = self.rows("WHERE id = ?", (write_id,))
        return found[0] if found else None

    def folder(self, write_id):
        return os.path.join(writes_dir(self.controller.db), str(write_id))

    def move(self, row, state, reason=None, tell=True, **fields):
        """row to state, with the messages it causes, in one transaction. Under the controller's lock."""
        store = self.controller.writable_store()
        moment = stamp()
        if state in END_STATES:
            fields.setdefault("ended_at", moment)
        with store.transaction():
            store.update("writes", row["id"], state=state, updated=moment,
                         **({"reason": reason} if reason is not None else {}), **fields)
            if state == "rejected":
                ride_alongs.record(store, "write_rejected", moment, write_id=row["id"])
            if tell:
                tell_state(store, row, state, reason)
        self.controller.sender_wakeup.set()

    def settle_approval(self, row):
        """Under the controller lock, apply an overdue expiry before acting on a stored approval."""
        if row["state"] == "approved":
            problem = expiry_problem(row, now())
            if problem:
                self.move(row, "expired", problem)
                return self.row(row["id"])
        return row

    # --- the proposer's ---

    def propose(self, fields):
        """op write-propose: the reply dict."""
        proposal = read_proposal(fields)  # the disk, outside the lock
        sealed = proposal.pop("sealed")
        moment = stamp()
        with self.controller.lock:
            store = self.controller.writable_store()
            # Open, or approved and not yet ended: the same write proposed again while it runs is still that write.
            open_rows = store.rows("writes", "WHERE state IN ('proposed', 'approved', 'launching', 'running') AND hash = ?",
                                   (proposal["hash"],))
            open_rows = [row for row in open_rows if self.settle_approval(row)["state"] != "expired"]
            old = None
            if proposal["replaces"] is not None:
                found = store.rows("writes", "WHERE id = ?", (proposal["replaces"],))
                old = found[0] if found else None
                if old is None:
                    raise ProposalRefused(f"there is no write {proposal['replaces']} to replace")
                if old["proposer"] != proposal["proposer"]:
                    raise ProposalRefused(f"write {old['id']} is another session's, so this one can't replace it")
                old = self.settle_approval(old)
                if old["state"] not in ("proposed", "approved"):
                    raise ProposalRefused(f"write {old['id']} is {old['state']}, so it can't be replaced")
            if open_rows:
                # The same command and files are already open: that write stands, and a replacement asked for still
                # ends the old one, so it can never run.
                same = open_rows[0]
                if old is not None and old["id"] != same["id"]:
                    with store.transaction():
                        self.supersede(store, old, same["id"], moment)
                    self.controller.sender_wakeup.set()
                return {"id": same["id"], "already": True, "state": same["state"], "hash": proposal["hash"]}
            row_fields = {key: proposal[key] for key in ("command", "cwd", "why", "ref", "proposer", "proposer_name",
                                                           "hash", "replaces", "start_at", "end_at")}
            with store.transaction():
                series = json.dumps(proposal["series"]) if proposal["series"] else None
                write_id = store.insert("writes", state="proposed", files=json.dumps(proposal["files"]),
                                        bound=json.dumps(proposal["bound"]), series=series, proposed_at=moment,
                                        updated=moment, **row_fields)
                folder = self.folder(write_id)
                try:
                    if os.path.lexists(folder):
                        # Only a proposal rolled back before this one can have left it: an id is never reused once
                        # committed.
                        shutil.rmtree(folder)
                    seal(folder, sealed)
                except OSError as error:
                    raise StoreError(f"the files couldn't be sealed ({error}), so nothing was recorded")
                tell_state(store, dict(row_fields, id=write_id, series=series), "proposed")
                if old is not None:
                    self.supersede(store, old, write_id, moment)
        self.controller.sender_wakeup.set()
        self.controller.wake()
        return {"id": write_id, "already": False, "state": "proposed", "hash": proposal["hash"],
                "start_at": proposal["start_at"], "end_at": proposal["end_at"],
                "bound": [entry["name"] for entry in proposal["bound"]],
                "files": [entry["name"] for entry in proposal["files"]], "series": len(proposal["series"] or [])}

    def supersede(self, store, old, by_id, moment):
        """old ends superseded by write by_id, with its messages, in the caller's transaction."""
        store.update("writes", old["id"], state="superseded", ended_at=moment, updated=moment,
                     reason=f"replaced by write {by_id}")
        tell_state(store, old, "superseded")

    def withdraw(self, write_id, proposer):
        """op write-withdraw: (problem or None, row)."""
        with self.controller.lock:
            row = self.row(write_id)
            if row is None:
                return f"there is no write {write_id}", None
            if row["proposer"] != proposer:
                return f"write {write_id} is another session's, so this one can't withdraw it", row
            row = self.settle_approval(row)
            if row["state"] == "withdrawn":
                return None, row
            if row["state"] not in ("proposed", "approved"):
                return f"write {write_id} is {row['state']}, so it can't be withdrawn", row
            self.move(row, "withdrawn", "its proposer took it back")
        return None, self.row(write_id)

    # --- the owner's ---

    def approve(self, write_id, given_hash, series_seen=None):
        """The owner's Approve, from the page: (kind, text) as ControllerPage's actions answer."""
        with self.controller.lock:
            row = self.row(write_id)
            if row is None:
                return "refused", f"there is no write {write_id}. Nothing was recorded."
            if given_hash != row["hash"]:
                return "stale", (f"write {write_id} isn't the one the page showed (its hash differs). Nothing was "
                                 "recorded. Read it again.")
            if row["series"] and series_seen != len(json.loads(row["series"])):
                return "refused", f"Reload the page to see all files in write {write_id} before approving it."
            row = self.settle_approval(row)
            if row["state"] == "approved":
                return "already", f"Write {write_id} was already approved. Nothing was written."
            if row["state"] != "proposed":
                return "refused", f"write {write_id} is {row['state']}, so it can't be approved. Nothing was recorded."
            problem = expiry_problem(row, now())
            if problem:
                self.move(row, "expired", problem)
                return "refused", f"write {write_id} expired: {problem}. Nothing was approved."
            store = self.controller.writable_store()
            at = stamp()
            with store.transaction():
                store.update("writes", row["id"], state="approved", approved_at=at, updated=at)
                ride_alongs.record(store, "write_approved", at, write_id=row["id"])
                # The owner's call on review v152 f1 (#1105): approval is what the write's proposal needs from him.
                tell_state(store, row, "approved")
        self.controller.sender_wakeup.set()
        self.controller.wake()
        by = (f"before its end time, {row['end_at']}" if row["end_at"] else
              f"within {APPROVAL_SECONDS // 60} minutes")
        if not started_by(row, now()):
            return "ok", (f"Approved write {write_id}. It waits until {row['start_at']}, then runs as soon as no other "
                          f"write is running, {by}, or it expires.")
        return "ok", f"Approved write {write_id}. It runs as soon as no other write is running, {by}, or it expires."

    def reject(self, write_id, reason):
        with self.controller.lock:
            row = self.row(write_id)
            if row is None:
                return "refused", f"there is no write {write_id}. Nothing was recorded."
            row = self.settle_approval(row)
            if row["state"] == "rejected":
                return "already", f"Write {write_id} was already rejected. Nothing was written."
            if row["state"] not in ("proposed", "approved"):
                return "refused", f"write {write_id} is {row['state']}, so it can't be rejected. Nothing was recorded."
            self.move(row, "rejected", reason.strip())
        return "ok", f"Rejected write {write_id}. Its proposer is told."

    # --- the lane ---

    def busy_reason(self):
        live = self.rows("WHERE state IN ('launching', 'running')")
        return f"production write {live[0]['id']} is {live[0]['state']}" if live else None

    def lane(self, loop):
        """One pass of the write lane: expire, settle what's launching or running, then launch the oldest approved write
        when none is. Returns the seconds until it wants to look again, or None. Never raises into the loop: a
        failure is logged and the next pass tries again."""
        try:
            if loop.dry_run:
                return self.dry_lane(loop)
            return self.pass_once(loop)
        except Exception:
            import traceback
            loop.log(f"the write lane failed:\n{traceback.format_exc()}")
            return loop.supervise_seconds or 15

    def pass_once(self, loop):
        if self.controller.halted:
            return None
        moment = now()
        for row in self.rows("WHERE state IN ('proposed', 'approved')"):
            with self.controller.lock:
                fresh = self.row(row["id"])
                problem = expiry_problem(fresh, moment) if fresh and fresh["state"] in ("proposed", "approved") else None
                if problem:
                    self.move(fresh, "expired", problem)
        again = None
        for row in self.rows("WHERE state = 'launching'"):
            again = self.settle_launching(row, loop) or again
        for row in self.rows("WHERE state = 'running'"):
            again = self.supervise(row, loop) or again
        if self.rows("WHERE state IN ('launching', 'running')"):
            again = again or loop.supervise_seconds
        else:
            moment = now()
            approved = self.rows("WHERE state = 'approved'")
            due = min((row for row in approved if started_by(row, moment)),
                      key=lambda row: (row["approved_at"] or "", row["id"]), default=None)
            if due:
                self.launch(due, loop)
                again = loop.supervise_seconds
        # Even behind a running write, an approval can expire before the next supervision pass.
        return min([seconds for seconds in (again, self.next_look(moment)) if seconds], default=None)

    def next_look(self, moment):
        """Seconds until the soonest start or deadline of a write that waits, or None: so the lane looks again then,
        not at the next poll."""
        times = []
        for row in self.rows("WHERE state IN ('proposed', 'approved')"):
            due = deadline(row)
            times.append(due[0])
            if row["state"] == "approved" and not started_by(row, moment):
                times.append(parse_ts(row["start_at"]))
        # A start still ahead at the launch decision may already have passed during the read.
        return max(0.1, (min(times) - now()).total_seconds()) if times else None

    def settle_launching(self, row, loop):
        from .supervise import read_json
        log = row["log_path"]
        receipt = read_json(log + ".receipt") if log else None
        if receipt is not None and isinstance(receipt.get("pid"), int):
            # The launcher holds this lock from before publishing its pid until exec or exit.
            # A receipt alone cannot tell us whether it skipped the command at the deadline.
            with open(log + ".claim", "rb") as claim:
                try:
                    fcntl.flock(claim, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return loop.supervise_seconds
            if read_json(log + ".expired") == {"pid": receipt["pid"]}:
                with self.controller.lock:
                    self.move(row, "expired", deadline(dict(row, state="approved"))[1], started_at=None)
                return None
            with self.controller.lock:
                current = self.row(row["id"])
                if current is not None and current["state"] == "launching":
                    store = self.controller.writable_store()
                    at = stamp()
                    with store.transaction():
                        store.update("writes", row["id"], state="running", pid=receipt["pid"],
                                     pid_start=receipt.get("start"), updated=at,
                                     started_at=current["started_at"] or current["updated"])
                        ride_alongs.record(store, "write_started", at, write_id=row["id"])
            return loop.supervise_seconds
        holder = claim_holder(log) if log else None
        if log is None or holder == "controller":
            with self.controller.lock:
                self.move(row, "failed", "never started: the controller took its launch back before it ran")
            return None
        if holder is None:
            if take_claim(log):
                with self.controller.lock:
                    self.move(row, "failed", "never started: its launch never began, and the controller took its claim, "
                                             "so it never can")
                return None
            return loop.supervise_seconds  # the launch took it just now: its receipt follows
        if read_json(log + ".exit") is not None:
            with self.controller.lock:
                self.move(row, "failed", "never started: its launch exited before it ran the command",
                          output=read_output(log))
            return None
        started = parse_ts(row["started_at"] or row["updated"])
        if started is not None and (now() - started).total_seconds() >= LAUNCH_STUCK_SECONDS:
            with self.controller.lock:
                self.move(row, "unknown", "its launch took its claim and never said it started", output=read_output(log))
            return None
        return loop.supervise_seconds

    def supervise(self, row, loop):
        from .supervise import deploy_end
        ended, alive = deploy_end({"log_path": row["log_path"], "pid": row["pid"], "pid_start": row["pid_start"]})
        if alive:
            return loop.supervise_seconds
        if ended is not None:
            code = ended.get("code")
            state, reason = exit_state(code)
            if row["series"]:
                state, reason = series_result(code, series_progress(row["log_path"]), len(json.loads(row["series"])))
            with self.controller.lock:
                self.move(row, state, reason, exit_code=code if isinstance(code, int) else None,
                          output=read_output(row["log_path"]))
            if state == "succeeded":
                # The loop decides after this lane. Consume the hint once, even if the
                # new pin still fails or the write and pin landed in the same second.
                for field in ("files", "bound", "series"):
                    for entry in json.loads(row[field] or "[]"):
                        loop.written_files.add(os.path.basename(entry["name"]))
                loop.written_files.update(word for word in re.findall(r"[\w.-]+", row["command"])
                                          if "." in word.strip("."))
            return None
        gone = "its process is gone and it left no exit status"
        if row["series"]:
            gone += f": {series_progress_text(series_progress(row['log_path']))}"
        with self.controller.lock:
            self.move(row, "unknown", gone, output=read_output(row["log_path"]))
        return None

    def launch_argv(self, row, log):
        from .supervise import launcher_command
        argv = [*launcher_command(), "--log", log, "--receipt", log + ".receipt", "--exit", log + ".exit",
                "--cwd", row["cwd"], "--deadline", str(deadline(row)[0].timestamp()), "--"]
        if not row["series"]:
            return [*argv, "/bin/sh", "-c", row["command"]]
        end = parse_ts(row["end_at"])
        return [*argv, sys.executable, SERIES_SCRIPT, "--sealed", os.path.join(self.folder(row["id"]), "sealed"),
                "--progress", log + ".series", *(["--end", str(end.timestamp())] if end else []), "--",
                row["command"], *(entry["name"] for entry in json.loads(row["series"]))]

    def launch(self, row, loop):
        """Start the oldest approved write. The checks first (expiry under the lock, the files, cwd); then launching is
        committed, consuming the approval, before the launcher starts."""
        folder = self.folder(row["id"])
        changed = changed_files(row, folder)
        gone = None if os.path.isdir(row["cwd"]) else f"{row['cwd']} is gone"
        os.makedirs(folder, mode=0o700, exist_ok=True)
        log = os.path.join(folder, "output.log")
        with self.controller.lock:
            fresh = self.row(row["id"])
            if (fresh is None or fresh["state"] != "approved" or self.controller.stopping.is_set()
                    or not self.controller.loop_active() or self.busy_reason()):
                return
            # Keep the dispatch time in updated. Publish it as started_at only after the launcher checks expiry.
            moment = now()
            problem = expiry_problem(fresh, moment)
            if problem:
                self.move(fresh, "expired", problem)
                return
            if not started_by(fresh, moment):
                return
            if changed or gone:
                self.move(fresh, "failed", f"never started: {changed or gone}")
                return
            self.controller.writable_store().update("writes", row["id"], state="launching", log_path=log,
                                                    updated=iso(moment))
        env = dict(os.environ, MAESTRO_WRITE_ID=str(row["id"]), MAESTRO_WRITE_HASH=row["hash"],
                   MAESTRO_SEALED=os.path.join(folder, "sealed"))
        try:
            child = proc.popen(self.launch_argv(row, log), stdin=proc.subprocess.DEVNULL, stdout=proc.subprocess.DEVNULL,
                               stderr=proc.subprocess.DEVNULL, start_new_session=True, close_fds=True, env=env)
        except OSError as error:
            # Nothing started, and its claim makes sure nothing will.
            took = take_claim(log)
            with self.controller.lock:
                fresh = self.row(row["id"])
                if took and fresh and fresh["state"] == "launching":
                    self.move(fresh, "failed", f"never started: it couldn't be launched ({error})")
            return
        try:
            child.wait(30)  # the launcher's first child exits at once
        except proc.subprocess.TimeoutExpired:
            pass
        from .supervise import read_json, receipt_wait_seconds
        deadline = time.monotonic() + receipt_wait_seconds()
        while time.monotonic() < deadline and read_json(log + ".receipt") is None and read_json(log + ".exit") is None:
            time.sleep(0.05)
        fresh = self.row(row["id"])
        if fresh and fresh["state"] == "launching" and read_json(log + ".receipt") is not None:
            self.settle_launching(fresh, loop)  # the next pass settles any pending deadline check
        loop.log(f"production write {row['id']} dispatched to launcher")

    def dry_lane(self, loop):
        """The dry run: the launch the next pass would make, refused at proc's choke point and listed. Nothing is
        written, sealed or claimed."""
        if self.rows("WHERE state IN ('launching', 'running')"):
            return None
        moment = now()
        for row in sorted(self.rows("WHERE state = 'approved'"), key=lambda row: (row["approved_at"] or "", row["id"])):
            if expiry_problem(row, moment) or not started_by(row, moment):
                continue
            log = os.path.join(self.folder(row["id"]), "output.log")
            try:
                proc.check(self.launch_argv(row, log))
            except proc.ExternalRefused:
                loop.emit({"step": "write", "id": row["id"], "why": "the approved write would launch now",
                           "refused": True})
            return None
        return None

    # --- reads ---

    def view(self, row, moment=None, full=True):
        """One write as state and train write show give it."""
        moment = moment or now()
        proposed = parse_ts(row["proposed_at"])
        due = deadline(row)
        expires = iso(due[0]) if due else None
        out = {"id": row["id"], "state": row["state"], "command": row["command"], "cwd": row["cwd"],
               "files": json.loads(row["files"]), "bound": json.loads(row["bound"]), "why": row["why"],
               "ref": row["ref"], "proposer": who(row), "proposer_session": row["proposer"], "hash": row["hash"],
               "replaces": row["replaces"], "proposed_at": row["proposed_at"], "approved_at": row["approved_at"],
               "started_at": row["started_at"], "ended_at": row["ended_at"], "expires_at": expires,
               "start_at": row["start_at"], "end_at": row["end_at"],
               "waiting": row["state"] in ("proposed", "approved") and not started_by(row, moment),
               "age_s": max(0, int((moment - proposed).total_seconds())) if proposed else None,
               "exit_code": row["exit_code"], "reason": row["reason"], "pid": row["pid"],
               "series_count": len(json.loads(row["series"])) if row["series"] else 0}
        if row["series"] and full:
            out["series"] = [{"index": index, **entry} for index, entry in enumerate(json.loads(row["series"]), 1)]
        if row["series"] and row["state"] == "running" and row["log_path"]:
            out["progress"] = series_progress(row["log_path"])
        if row["state"] == "approved":
            expired = expiry_problem(row, moment)
            if expired:
                out.update(state="expired", reason=expired, waiting=False)
            else:
                if out["waiting"]:
                    why = f"scheduled for {row['start_at']}"
                elif not self.controller.loop_enabled:
                    why = "the controller loop is disabled"
                else:
                    hold = self.controller.loop.write_hold_reason if self.controller.loop else None
                    why = self.controller.switch_problem or self.busy_reason() or hold or "queued for launch"
                out["reason"] = f"waiting: {why}"
        if not full:
            # A summary (train write list): names and checksums, never the files' text.
            out["files"] = [{"name": f["name"], "sha256": f["sha256"]} for f in out["files"]]
            out["bound"] = [{"name": f["name"], "sha256": f["sha256"]} for f in out["bound"]]
        if full:
            out["output"] = row["output"] if row["output"] is not None else (
                read_output(row["log_path"]) if row["state"] == "running" and row["log_path"] else None)
        return out

    def offers(self, row, moment, halted_why):
        """What the owner may do to the write now: Approve and Reject, each with why not."""
        expired = expiry_problem(row, moment)
        can_approve = row["state"] == "proposed" and not expired and not halted_why
        can_reject = (row["state"] == "proposed" or (row["state"] == "approved" and not expired)) and not halted_why
        return {"can_approve": can_approve,
                "approve_reason": None if can_approve else (halted_why or (f"it expired: {expired}" if expired else
                                                                          f"it is {row['state']}")),
                "can_reject": can_reject,
                "reject_reason": None if can_reject else (halted_why or expired or f"it is {row['state']}")}

    def state_view(self, budget, halted_why=None):
        """(writes[], unlisted) for the owner API's state: the open writes, oldest first, then the newest ended ones,
        each a summary with what the owner may do to it now. The ended ones are measured first, so an outcome always
        shows, and the open ones fill the rest of budget, the bytes the page can still read; unlisted counts the open
        writes that didn't fit, and handling a listed one makes room. A summary (#1107) has no command, no file text
        and no output: the page reads one in full with show_view."""
        moment = now()
        open_rows = self.rows("WHERE state IN ('proposed', 'approved', 'launching', 'running')")
        # Pick just the ids in SQLite before loading file contents and output. Store.rows
        # returns those five in id order, so restore newest-ended first for the page.
        ended_rows = self.rows(
            "WHERE id IN (SELECT id FROM writes WHERE state NOT IN ('proposed', 'approved', 'launching', 'running') "
            "ORDER BY COALESCE(ended_at, '') DESC, id DESC LIMIT ?)", (SHOWN_ENDED,))
        ended_rows.sort(key=lambda row: (row["ended_at"] or "", row["id"]), reverse=True)

        def summary(row):
            entry = self.view(row, moment, full=False)
            del entry["command"]  # up to DISPLAY_MAX, so it's read in full too
            entry.update(self.offers(row, moment, halted_why))
            return entry, len(json.dumps(entry)) + 2  # escaped, so never under what the socket or the page sends

        ended = [summary(row) for row in ended_rows]
        used = sum(size for _, size in ended)
        listed = []
        for index, row in enumerate(open_rows):
            entry, size = summary(row)
            used += size
            if used > budget:
                return listed + [entry for entry, _ in ended], len(open_rows) - index
            listed.append(entry)
        return listed + [entry for entry, _ in ended], 0

    def series_file(self, write_id, index):
        """(status, answer) for the owner API's write-show of one series file: its text from the sealed copy, checked
        against the hash the proposal recorded (#1104)."""
        row = self.row(write_id)
        entries = json.loads(row["series"]) if row and row["series"] else []
        if not 1 <= index <= len(entries):
            return 404, {"ok": False, "error": f"write {write_id} has no series file {index}"}
        entry = entries[index - 1]
        path = os.path.join(self.folder(write_id), "sealed", entry["name"])
        try:
            data = read_file(os.path.dirname(path), os.path.basename(path), DISPLAY_MAX)
        except ProposalRefused:
            data = None
        if data is None or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            return 409, {"ok": False, "error": f"the sealed copy of {entry['name']} is missing or changed"}
        return 200, {"ok": True, "file": {"index": index, "name": entry["name"], "sha256": entry["sha256"],
                                          "text": data.decode("utf-8", errors="replace")}}

    def show_view(self, write_id, halted_why=None):
        """The owner API's write-show: one write in full, with state's offers for it, or None when there is none."""
        row = self.row(write_id)
        if row is None:
            return None
        moment = now()
        entry = self.view(row, moment)
        entry.update(self.offers(row, moment, halted_why))
        if row["series"]:
            entry["series_seen_required"] = True
        return entry


def cmd_write(args):
    """train write propose|withdraw|list|show: the write runner's ops over the controller's socket."""
    from .owner_ops import ask
    if args.write_command == "propose":
        try:
            fields = json.loads(sys.stdin.read())
        except ValueError:
            print("train write propose: the proposal on stdin isn't JSON. Nothing was recorded.", file=sys.stderr)
            return 2
        if not isinstance(fields, dict):
            print("train write propose: the proposal on stdin must be a JSON object. Nothing was recorded.",
                  file=sys.stderr)
            return 2
        return ask("write propose", {"op": "write-propose", "fields": fields})
    if args.write_command == "withdraw":
        return ask("write withdraw", {"op": "write-withdraw", "fields": {"id": args.id, "proposer": args.proposer}})
    if args.write_command == "show":
        return ask("write show", {"op": "writes", "fields": {"id": args.id}})
    return ask("write list", {"op": "writes", "fields": {}})
