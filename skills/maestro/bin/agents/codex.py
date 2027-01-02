"""Codex as a Maestro agent (skills/maestro/codex-plan.md): who a Codex session is, where its rollout is, and what its
rollout says (PR 2); and for the writers that type into one (PR 4: relay, notify, name and takeover), what its screen
shows and what its rollout shows of a paste. Nothing here types: maestro_cli's guards ask these readers before each write.
And the sandbox a worker runs in (PR 4b): its flags, and whether a turn_context shows it. And how a launch starts one
(PR 5): the program, its argv, and the models and efforts it takes.

bin/maestro_cli.py loads this file by its path (load_agent), as it loads the Claude adapter, so it never imports
maestro_cli and runs no process. Maestro's own rules (who a typed message is from, which refs count) come in as
arguments.

What Codex gives Maestro, and Maestro reads only here (skills/maestro/codex-probe.md):

- Rex names a Codex block's program `codex` in its program_status records, and its owner pid is the native Codex binary.
- Codex writes no session file. Maestro's own SessionStart hook (`maestro codex-hook`, installed by `maestro setup`)
  writes ~/.maestro/agents/codex/<pid>.json: the pid, its start time, the thread id, the rollout's path, the cwd
  and the Rex block. The hook fires on a thread's first prompt and again after /compact, /clear and resume, so a Codex
  process that has had no prompt has no record.
- A thread's name is its last row in ~/.codex/session_index.jsonl.
- A thread's rollout is ~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl, one row per line.
- Codex runs a thread in its own process only with --no-daemon. Without it the thread may run in a shared background
  server, and Rex's pid, the hook's parent and the shell's ancestors no longer agree (codex-plan.md, "Taking over a
  hand-started Codex session"). Only the process's own argv tells the two apart.
"""

import glob
import hashlib
import json
import os
import re
import shlex

KIND = "codex"
REX_APP = "codex"
SKIPPED_ROW_PREFIX = b""  # a rollout's rows are all small enough to parse; none is skipped
NO_DAEMON_FLAG = "--no-daemon"
SAFE_ID = re.compile(r"[A-Za-z0-9-]{1,128}")
SAFE_BLOCK = re.compile(r"block:[A-Za-z0-9-]{1,128}")
SAFE_PANE = re.compile(r"%[0-9]{1,9}")  # a tmux pane id: an app-server record's block (docs/codex-app-server.md)
APP_SERVER_KEY = re.compile(r"[0-9a-f]{16}")  # a launch's random key, which names its socket and launcher record
RULES_FILE_HEADS = ("# AGENTS.md instructions", "<skill>")  # the user-role rows Codex adds itself, seen in the probe


def codex_home():
    """Codex's own folder: CODEX_HOME, as Codex reads it, else ~/.codex."""
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def hooks_path():
    """Codex's hooks file, where setup adds its SessionStart entry. Its shape is Claude's settings hooks: an event's list
    of matcher groups, each with a hooks list (codex-rs/protocol/src/hooks.rs, and his file as it is)."""
    return os.path.join(codex_home(), "hooks.json")


def skills_dir():
    """Where Codex finds a user's skills, each a folder or a link to one: it follows a linked folder in this root
    (codex-rs/ext/skills/src/loader/host.rs, DirectorySymlinkPolicy::Follow for the user scope)."""
    return os.path.join(codex_home(), "skills")


def config_path():
    """Codex's config.toml. Codex keeps a hook's trust there, never in hooks.json; setup only reads it."""
    return os.path.join(codex_home(), "config.toml")


def hook_trust_key(group, handler, event="session_start"):
    """The key Codex keeps a hooks.json entry's trust under, in config.toml's [hooks.state]: the file's path, the event's
    snake-case name, the group's index in that event's list and the entry's in the group's (codex-rs/hooks/src/engine/
    discovery.rs, hook_key). It goes by position, so an entry moved in the list is untrusted again."""
    return f"{hooks_path()}:{event}:{group}:{handler}"


def hook_trust_hash(handler, event="session_start", matcher=None):
    """The hash Codex compares with the trusted_hash it stored, for one command entry (discovery.rs, hook_hash, and
    codex-rs/config/src/fingerprint.rs, version_for_toml): sha256 over the sorted, compact JSON of the event's name and
    the group as TOML holds it, a field left unset dropped and async false written out. Checked against the hash Codex
    stored for his own SessionStart hook."""
    entry = {"type": "command", "command": handler["command"], "async": bool(handler.get("async", False))}
    for key in ("commandWindows", "timeout", "statusMessage", "onFailure", "additionalContextLimit"):
        if handler.get(key) is not None:
            entry[key] = handler[key]
    identity = {"event_name": event, "hooks": [entry]}
    if matcher is not None:
        identity["matcher"] = matcher
    text = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def records_dir():
    """Where Maestro's Codex hook writes its records. One folder for the machine, as ~/.claude/sessions is: the hook
    fires in every Codex session and can't know which project's it is, so each Maestro reads them all and keeps the ones
    in its own scope, as it does Claude's session files."""
    return os.environ.get("MAESTRO_CODEX_RECORDS_DIR") or os.path.join(os.path.expanduser("~"), ".maestro", "agents", "codex")


def older_records_dirs():
    """The other folders to read records from: bin/maestro_cli.py puts its older_agent_records here. The hook, which only
    writes, has none."""
    return []


def records_dirs():
    """Every folder to read records from: records_dir, where every one is written, then those they were in before #1576."""
    return [records_dir(), *(() if os.environ.get("MAESTRO_CODEX_RECORDS_DIR") else older_records_dirs())]


def newest_records(records):
    """One record a pid, the last written: a pid can have an older one in another folder."""
    newest = {}
    for record in records:
        kept = newest.get(record["pid"])
        if kept is None or str(record.get("updatedAt") or "") > str(kept.get("updatedAt") or ""):
            newest[record["pid"]] = record
    return [newest[pid] for pid in sorted(newest)]


def record_path(pid):
    return os.path.join(records_dir(), f"{pid}.json")


def app_server_dir():
    """Where a launcher keeps its socket, its log and its record (docs/codex-app-server.md, "Launch"): one folder for the
    machine, ~/.maestro/codex, or MAESTRO_CODEX_DIR in a test."""
    return os.environ.get("MAESTRO_CODEX_DIR") or os.path.join(os.path.expanduser("~"), ".maestro", "codex")


def app_server_socket_ok(path):
    """Whether path is a socket a Maestro launcher makes: <app_server_dir>/<key>.sock, exactly."""
    if not isinstance(path, str) or os.path.dirname(path) != app_server_dir():
        return False
    name = os.path.basename(path)
    return name.endswith(".sock") and bool(APP_SERVER_KEY.fullmatch(name[:-5]))


def record_from_hook(payload, environ, pid, proc_start, written_at):
    """The record the SessionStart hook writes, or None when it has nothing to say: no Rex block (Maestro sees only a
    Codex in Rex, and the ChatGPT app's Codex threads run this hook too), or a payload without a usable thread. The keys
    are a Claude session file's own (sessionId, procStart, cwd), so the cli reads a Codex session as it reads a Claude
    one; transcriptPath and rexBlock are Codex's additions.

    Under tmux the hook runs in the app-server a Maestro launcher started (docs/codex-app-server.md, "Identity"): no
    REX_BLOCK, the pane's TMUX_PANE, and MAESTRO_CODEX_SOCKET, which only the launcher sets. The pane id stands for the
    block, and appServer is the socket. A Codex the owner started by hand in tmux has no socket, so no record."""
    block = environ.get("REX_BLOCK") or ""
    socket = None
    if not block:
        socket, pane = environ.get("MAESTRO_CODEX_SOCKET") or "", environ.get("TMUX_PANE") or ""
        if not (app_server_socket_ok(socket) and SAFE_PANE.fullmatch(pane)):
            return None
        block = pane
    session_id = payload.get("session_id") if isinstance(payload, dict) else None
    if not (SAFE_BLOCK.fullmatch(block) or socket) or not isinstance(session_id, str) or not SAFE_ID.fullmatch(session_id):
        return None
    cwd = payload.get("cwd")
    transcript = payload.get("transcript_path")
    return {
        "agent": KIND, "pid": pid, "procStart": proc_start, "sessionId": session_id,
        "cwd": cwd if isinstance(cwd, str) else None,
        "transcriptPath": transcript if isinstance(transcript, str) else None,
        "source": payload.get("source") if isinstance(payload.get("source"), str) else None,
        "rexBlock": block, "rexSession": environ.get("REX_SESSION") or None, "updatedAt": written_at,
        **({"appServer": socket} if socket else {}),
    }


def read_records(max_pid):
    """Every record the hook wrote that has the shape it writes. A malformed one is left out, as a malformed Claude
    session file is: it must not cost the rest."""
    paths = []
    for directory in records_dirs():
        try:
            with os.scandir(directory) as entries:
                paths += sorted(entry.path for entry in entries if entry.name.endswith(".json"))
        except OSError:
            continue
    found = []
    for path in paths:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError, RecursionError):
            continue
        if (isinstance(data, dict) and data.get("agent") == KIND and isinstance(data.get("pid"), int)
                and not isinstance(data.get("pid"), bool) and 0 < data["pid"] <= max_pid
                and os.path.basename(path) == f"{data['pid']}.json"
                and isinstance(data.get("sessionId"), str) and SAFE_ID.fullmatch(data["sessionId"])
                and isinstance(data.get("rexBlock"), str) and record_block_ok(data)
                and isinstance(data.get("procStart"), str) and data["procStart"] and isinstance(data.get("cwd"), str)):
            found.append(data)
    return newest_records(found)


def record_block_ok(data):
    """A record's block: a Rex block id, or for an app-server record a pane id beside a launcher's socket."""
    if "appServer" in data:
        return bool(SAFE_PANE.fullmatch(data["rexBlock"])) and app_server_socket_ok(data["appServer"])
    return bool(SAFE_BLOCK.fullmatch(data["rexBlock"]))


def record_file_pids(max_pid, *, strict=False):
    """The pids of every record file the hook may have written, read or not: a file that doesn't parse still says a
    process may hold a name (names_in_use refuses while a live one can't be read)."""
    names = []
    for directory in records_dirs():
        try:
            with os.scandir(directory) as entries:
                names += [entry.name for entry in entries]
        except FileNotFoundError:
            continue  # this kind may never have run
        except OSError:
            if strict:
                return None
    return {int(name[:-5]) for name in names if re.fullmatch(r"[1-9][0-9]{0,9}\.json", name) and int(name[:-5]) <= max_pid}


def index_problem():
    """Why ~/.codex/session_index.jsonl, there, can't be read, or None. With no file there are no names, but a file that
    can't be read hides every thread's name."""
    path = os.path.join(codex_home(), "session_index.jsonl")
    try:
        with open(path, "rb"):
            return None
    except FileNotFoundError:
        return None
    except OSError as error:
        return f"{path} can't be read ({error})"


def thread_names(thread_ids):
    """{thread id: its name}: the last row for each in ~/.codex/session_index.jsonl, which /rename and Codex's own
    naming append to. A thread with no row has no name yet."""
    wanted, names = set(thread_ids), {}
    if not wanted:
        return names
    try:
        with open(os.path.join(codex_home(), "session_index.jsonl"), "rb") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if (isinstance(row, dict) and row.get("id") in wanted and isinstance(row.get("thread_name"), str)
                        and row["thread_name"].strip()):
                    names[row["id"]] = row["thread_name"].strip()
    except OSError:
        pass
    return names


def find_transcript(session_id):
    """A thread's rollout: the newest file under Codex's sessions folder named for the thread, or None."""
    if not isinstance(session_id, str) or not SAFE_ID.fullmatch(session_id):
        return None
    sessions = os.path.join(codex_home(), "sessions")
    hits = glob.glob(os.path.join(glob.escape(sessions), "*", "*", "*", f"rollout-*-{session_id}.jsonl"))
    newest, newest_time = None, None
    for path in hits:
        try:
            when = os.path.getmtime(path)
        except OSError:
            continue
        if newest_time is None or when > newest_time:
            newest, newest_time = path, when
    return newest


def runs_in_process(command):
    """Whether a Codex process's argv (ps's command column) shows --no-daemon, so its thread runs in that process and the
    hook's record names it. Anything else, an argv ps couldn't give or one that isn't Codex's included, is False."""
    try:
        words = shlex.split(command or "")
    except ValueError:
        words = (command or "").split()
    return bool(words) and os.path.basename(words[0]) == "codex" and NO_DAEMON_FLAG in words[1:]


def runs_app_server(command, socket):
    """Whether a process's argv is `codex app-server --listen unix://<socket>` for this socket, one a launcher made."""
    try:
        words = shlex.split(command or "")
    except ValueError:
        words = (command or "").split()
    return app_server_argv(words, socket)


def app_server_argv(words, socket):
    """runs_app_server for an argv already in words, or None for one that couldn't be read."""
    return (bool(words) and len(words) >= 4 and os.path.basename(words[0]) == "codex" and words[1] == "app-server"
            and words[2] == "--listen" and words[3] == f"unix://{socket}" and app_server_socket_ok(socket))


def runs_record(record, command):
    """The process proof for a hook record: today's --no-daemon for a Rex record; for an app-server record, its pid runs
    the server on the record's own socket (docs/codex-app-server.md, "Identity"). A server Maestro didn't start (the
    ChatGPT app's daemon, the owner's own) never matches."""
    if "appServer" in record:
        return runs_app_server(command, record["appServer"])
    return runs_in_process(command)


def reply_row(row):
    """A row of the agent's own words: an assistant message."""
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    return row.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "assistant"


HEAD_BYTES = 1024 * 1024  # a rollout's first row, session_meta, carries Codex's base instructions: tens of KiB


def head_rows(path):
    """The rollout's first row when it's the session_meta, which alone holds the thread's branch: [row], or []."""
    try:
        with open(path, "rb") as handle:
            line = handle.readline(HEAD_BYTES)
        row = json.loads(line)
    except (OSError, ValueError, RecursionError):
        return []
    return [row] if isinstance(row, dict) and row.get("type") == "session_meta" else []


def tail_enough(rows):
    """A tail is enough to read a Codex session's state when it holds a reply and a turn_context. Codex writes one at
    each turn's start, so a tail holding any holds the newest, with the model and effort its last turn ran on."""
    return any(reply_row(row) for row in rows) and any(row.get("type") == "turn_context" for row in rows)


def text_parts(content, kinds):
    if not isinstance(content, list):
        return ""
    parts = [block.get("text") for block in content if isinstance(block, dict) and block.get("type") in kinds]
    return "\n".join(part for part in parts if isinstance(part, str) and part)


def new_digest():
    """The digest's keys, as maestro_cli's digest_rows has them for Claude, plus the model and effort Codex records on
    every turn. What Codex has no rows for (pull request links, background agents and jobs) stays empty. A failed
    turn's API error is on its turn; maestro_cli decides from the turns, and input_since_reply, whether the newest turn
    ended on one."""
    return {
        "title": None, "branch": None, "cwds": [], "pr_links": [], "compacted_at": None, "last_row_at": None,
        "last_assistant": None, "last_user": None, "last_human": None, "turn_ended": False,
        "turn_ended_at": None, "pending_agents": None, "pending_tool": None, "open_jobs": [],
        "failed_jobs": [], "pending_queue": [], "refs": [], "entries": [], "bad_rows": 0, "pending_tools": [],
        "last_turn_id": None, "last_turn_at": None, "turns": [], "api_error": None, "api_error_unclosed": None,
        "first_row_at": None, "model": None, "effort": None, "model_at": None,
        "rules_rows": 0, "turn_open": False,
        "input_since_reply": False, "terminals": [],
    }


# Background terminals (codex-plan.md PR 6b), seen live on codex-cli 0.171.0 (fixtures/codex/rollouts/p6b-*). A command
# still running when exec_command yields leaves its process running past the turn: the tool's output names it, as
# `"session_id":N` in an exec script's JSON or "Process running with session ID N" in a direct call's text, and Codex
# draws "1 background terminal running" above the box. When it ends, by itself or on /stop, Codex writes an item_completed
# CommandExecution for that process_id, after the turn's own rows. A command that ends inside the turn writes its
# CommandExecution too, and its output has an exit_code and no session_id. Closing the block while one runs orphans it.
TERMINAL_RUNNING = re.compile(r'"session_id":\s*([0-9]{1,12})\b|\bProcess running with session ID ([0-9]{1,12})\b')


def running_terminals(payload):
    """The process ids a tool's output says are still running."""
    output = payload.get("output")
    if isinstance(output, list):
        output = "\n".join(part.get("text") for part in output if isinstance(part, dict) and isinstance(part.get("text"), str))
    if not isinstance(output, str):
        return []
    return [first or second for first, second in TERMINAL_RUNNING.findall(output)]


def written_paths(row):
    """The paths an apply_patch wrote, from its item_completed FileChange (seen live on 0.171.0, called directly or
    through exec): each key of changes is an absolute path added, updated or deleted, and a move's move_path is written
    too. A patch that failed writes no FileChange. [] for any other row."""
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    if row.get("type") != "event_msg" or payload.get("type") != "item_completed" or item.get("type") != "FileChange":
        return []
    changes = item.get("changes") if isinstance(item.get("changes"), dict) else {}
    found = []
    for path, change in changes.items():
        found.append(path)
        move = change.get("move_path") if isinstance(change, dict) else None
        if isinstance(move, str) and move:
            found.append(move)
    return [path for path in found if isinstance(path, str) and path]


WRITE_MARKER = b'"FileChange"'  # a rollout line that might hold written_paths' row


def context_size(rows):
    """(tokens, window, problem): how full the context is after its newest turn, from the newest token_count row's
    last_token_usage.total_tokens, the size Codex's own context meter reads, against its model_context_window (475,000
    and 258,400 seen, by model). A compaction since the newest reply makes it stale: Codex writes a token_count after its
    `compacted` row that's the summary's size, so a compaction is found first, walking back, and read as a problem, as
    Claude's is. Seen live on 0.171.0 (fixtures/codex/rollouts/p6b-*)."""
    found = None
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        if row.get("type") == "compacted":
            return None, None, "it was compacted after its last turn, so its context is small now"
        if found is None and row.get("type") == "event_msg" and payload.get("type") == "token_count":
            found = payload.get("info") if isinstance(payload.get("info"), dict) else None
        if reply_row(row) and found is not None:
            break
    if found is None:
        return None, None, "no turn of its own shows a context size"
    last = found.get("last_token_usage") if isinstance(found.get("last_token_usage"), dict) else {}
    tokens, window = last.get("total_tokens"), found.get("model_context_window")
    if not (isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0):
        return None, None, "its last turn's usage isn't a count of tokens"
    window = window if isinstance(window, int) and not isinstance(window, bool) and window > 0 else None
    return tokens, window, None


# #1295: Codex's usage against its plan's limits, on each token_count row as rate_limits: primary and secondary, each
# {used_percent, window_minutes, resets_at (epoch seconds)}, or null. Seen on codex-cli 0.177.1 with the weekly window
# (10080 minutes) as primary and secondary null; another plan can put a five-hour window first, so a window is named by
# its length, never by its place. Any other length isn't one the page shows.
RATE_LIMIT_WINDOWS = {10080: "seven_day", 300: "five_hour"}


def limit_windows(limits, minutes_key, used_key, resets_key):
    """{window: {used, resets_at}} of a limits block's primary and secondary, whose keys a rollout and the app server
    spell differently."""
    found = {}
    for place in ("primary", "secondary"):
        one = limits.get(place) if isinstance(limits.get(place), dict) else {}
        name = RATE_LIMIT_WINDOWS.get(one.get(minutes_key))
        used, resets = one.get(used_key), one.get(resets_key)
        if (name and isinstance(used, (int, float)) and not isinstance(used, bool) and 0 <= used <= 1000
                and isinstance(resets, int) and not isinstance(resets, bool) and resets > 0):
            found[name] = {"used": float(used), "resets_at": resets}
    return found


# #1688: what the app server is asked for the account's limits now: the read alone. The same protocol has a request that
# spends a rate-limit reset credit, which Maestro never sends. Plugins are off for the run: the server otherwise starts
# updating them, and leaves half a download behind when it's closed.
LIMITS_ARGS = ("app-server", "--disable", "plugins")
LIMITS_REQUESTS = ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "maestro", "version": "1"}}},
                   {"method": "initialized"}, {"id": 2, "method": "account/rateLimits/read"})


def live_limits(message):
    """{window: {used, resets_at}} from the app server's answer to the read, or None for any other message. ValueError,
    with Codex's text, when it refused."""
    if message.get("id") not in (1, 2) or "method" in message:
        return None
    if "error" in message:
        error = message["error"]
        raise ValueError(str(error.get("message") or "") if isinstance(error, dict) else "")
    if message["id"] == 1:
        return None
    result = message.get("result")
    limits = result.get("rateLimits") if isinstance(result, dict) else None
    return limit_windows(limits if isinstance(limits, dict) else {}, "windowDurationMins", "usedPercent", "resetsAt")


def rate_limits(rows):
    """({window: {used, resets_at}}, the row's timestamp) from the newest token_count row carrying rate_limits, or
    ({}, None) when none does."""
    for row in reversed(rows):
        payload = row.get("payload") if isinstance(row, dict) and isinstance(row.get("payload"), dict) else {}
        limits = payload.get("rate_limits") if payload.get("type") == "token_count" else None
        if row.get("type") != "event_msg" or not isinstance(limits, dict):
            continue
        found = limit_windows(limits, "window_minutes", "used_percent", "resets_at")
        if found:
            return found, row.get("timestamp") if isinstance(row.get("timestamp"), str) else None
    return {}, None


def newest_rollouts(count):
    """The count newest rollouts under Codex's sessions folder, by when each was last written, newest first. A resumed
    thread writes to its first day's folder, so it's every day's files, never only the newest folder."""
    sessions = os.path.join(codex_home(), "sessions")
    found = []
    for path in glob.glob(os.path.join(glob.escape(sessions), "*", "*", "*", "rollout-*.jsonl")):
        try:
            found.append((os.path.getmtime(path), path))
        except OSError:
            continue
    return [path for _when, path in sorted(found, reverse=True)[:count]]


# A failed turn (codex-plan.md PR 6a). Codex ends it with its task_complete row, which carries
# error: {message, codex_error_info} and no last_agent_message. codex_error_info is a name, or a one-key object whose
# value may hold the HTTP status: seen in his history (server_overloaded, usage_limit_exceeded, and other for a 400 or a
# 401), and live on codex-cli 0.171.0 (model_not_found, internal_server_error, and
# {"http_connection_failed": {"http_status_code": 401}}); fixtures/codex/rollouts/p6-*. The other names are the
# enum's, from the binary. The message is never a push's words: one seen held part of an API key.
API_ERROR_STUCK = {  # a resume can't fix these: the owner's
    "usage_limit_exceeded": "the usage limit", "session_budget_exceeded": "the session's budget",
    "unauthorized": "not logged in", "bad_request": "the API refused the request",
    "invalid_prompt": "the API refused the prompt", "model_not_found": "the model isn't available to this account",
    "context_window_exceeded": "the context window is full", "cyber_policy": "a usage policy refused it",
    "bio_policy": "a usage policy refused it", "misalignment_policy_violation": "a usage policy refused it",
    "inference_hook_denied": "a hook refused the request", "too_many_denials": "too many requests were denied",
    "sandbox_error": "the sandbox failed",
}
API_ERROR_STATUS_STUCK = {400: "the API refused the request", 401: "not logged in", 403: "the API refused access",
                          404: "the API refused the request"}
API_ERROR_WORDS = {  # resumed once, as every name not listed above is
    "server_overloaded": "overloaded", "internal_server_error": "a server error",
    "http_connection_failed": "can't reach the API", "response_stream_connection_failed": "can't reach the API",
    "response_stream_disconnected": "the connection was lost",
    "response_too_many_failed_attempts": "the API kept failing", "rate_limit_exceeded": "rate limited",
    "flex_unavailable": "flex processing is unavailable", "policy_capacity_unavailable": "no capacity",
}
MESSAGE_STATUS = re.compile(r"\bunexpected status ([1-5][0-9]{2})\b|\"status\":\s*([1-5][0-9]{2})\b")


def turn_error(payload, at):
    """A task_complete row's API error, as maestro_cli's api_error_of gives Claude's: {turn, error (the name),
    api_error (the HTTP status, as text), text, at}, or None for a turn that didn't fail. The status is the error's own,
    else one its message names (a 400 or a 401 comes as `other`)."""
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    info, status = error.get("codex_error_info"), None
    if isinstance(info, dict) and len(info) == 1:
        (info, detail), = info.items()
        status = detail.get("http_status_code") if isinstance(detail, dict) else None
    message = error.get("message") if isinstance(error.get("message"), str) else ""
    if not (isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599):
        found = MESSAGE_STATUS.search(message)
        status = int(found.group(1) or found.group(2)) if found else None
    turn = payload.get("turn_id")
    return {"turn": turn if isinstance(turn, str) else None, "error": info if isinstance(info, str) else None,
            "api_error": str(status) if status else None, "text": " ".join(message.split())[:300], "at": at}


def api_error_words(error):
    """A few words for why a turn failed: the name first, then the status. Never the message."""
    status = int(error["api_error"]) if (error.get("api_error") or "").isdigit() else None
    if error.get("error") in API_ERROR_STUCK:
        return API_ERROR_STUCK[error["error"]]
    if status in API_ERROR_STATUS_STUCK:
        return API_ERROR_STATUS_STUCK[status]
    if error.get("error") in API_ERROR_WORDS:
        return API_ERROR_WORDS[error["error"]]
    if status == 429:
        return "rate limited"
    if status and status >= 500:
        return "a server error"
    return "an API error"


def api_error_resumable(error):
    """Whether a resume can fix it: anything but what needs the owner (a login, the usage limit, a request the API
    refuses as it stands)."""
    status = int(error["api_error"]) if (error.get("api_error") or "").isdigit() else None
    return error.get("error") not in API_ERROR_STUCK and status not in API_ERROR_STATUS_STUCK


def digest_rows(rows, typed_source, item_refs, max_refs):
    """One pass over a rollout's tail, into the facts maestro_cli's digest_rows gives for a Claude transcript.

    Input is only what Codex confirms as the user's: an item_completed event whose item is a UserMessage. Every
    real prompt in the probe had one, and nothing else did. The user-role rows Codex adds itself (AGENTS.md, a skill's
    text) and the developer rows (its instructions, a hook's context) are rules files, never anyone's word: they are
    counted, listed in `read` as events, and never open a turn. typed_source(text) is Maestro's rule for who typed a
    prompt; item_refs(text) the refs it names, oldest first."""
    digest = new_digest()
    pending, open_turn, user_since_assistant = {}, None, False
    started, ended = {}, set()  # background terminals: process id -> when its output said it runs; those that ended
    before_turn = {}  # what a turn's first reply replaced, for a compaction's summary to put back

    def note_refs(text):
        for ref in item_refs(text or ""):
            if ref in digest["refs"]:
                digest["refs"].remove(ref)
            digest["refs"].append(ref)

    def note_cwd(cwd):
        if isinstance(cwd, str) and cwd:
            if cwd in digest["cwds"]:
                digest["cwds"].remove(cwd)
            digest["cwds"].append(cwd)

    def close_turn(source, sender):
        if digest["turns"]:
            turn = digest["turns"][-1]
            turn["over"] = True
            if sender == "owner" and source in ("typed", "queued"):
                turn["seen_by_owner"] = True

    def take(row):
        nonlocal open_turn, user_since_assistant
        kind = row.get("type")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        sub = payload.get("type")
        at = row.get("timestamp") if isinstance(row.get("timestamp"), str) else None
        if at:
            digest["last_row_at"] = at
            digest["first_row_at"] = digest["first_row_at"] or at
        if kind == "session_meta":
            note_cwd(payload.get("cwd"))
            git = payload.get("git") if isinstance(payload.get("git"), dict) else {}
            if isinstance(git.get("branch"), str) and git["branch"]:
                digest["branch"] = git["branch"]
        elif kind == "turn_context":
            cwd = payload.get("cwd")
            note_cwd(cwd)
            if open_turn and open_turn["id"] == payload.get("turn_id") and isinstance(cwd, str) and cwd:
                open_turn["cwd"] = cwd
            if isinstance(payload.get("model"), str):
                digest["model"] = payload["model"]
                digest["model_at"] = at
            if isinstance(payload.get("effort"), str):
                digest["effort"] = payload["effort"]
        elif kind == "event_msg" and sub == "thread_settings_applied":
            # A resume on another model and effort writes this at once, before any turn_context (seen live, PR 6c), so the
            # pair shows from the moment an escalation's resume starts. reasoning_effort here, effort in a turn_context.
            settings = payload.get("thread_settings") if isinstance(payload.get("thread_settings"), dict) else {}
            if isinstance(settings.get("model"), str):
                digest["model"] = settings["model"]
                digest["model_at"] = at
            if isinstance(settings.get("reasoning_effort"), str):
                digest["effort"] = settings["reasoning_effort"]
        elif kind == "compacted":
            digest["compacted_at"] = at
            # A /compact runs as its own turn (no turn_attribution), and the summary it asked for lands as an assistant
            # message before this row, which repeats it after its preamble (seen live, 0.171.0). The summary is nobody's
            # reply: its turn comes off, with what it replaced.
            summary = payload.get("message") if isinstance(payload.get("message"), str) else ""
            turns = digest["turns"]
            if (turns and open_turn and turns[-1]["id"] == open_turn["id"] and turns[-1]["text"]
                    and summary.endswith(turns[-1]["text"])):
                turns.pop()
                if digest["entries"] and digest["entries"][-1].get("turn_id") == open_turn["id"]:
                    digest["entries"].pop()
                for key in ("last_assistant", "last_turn_id", "last_turn_at"):
                    digest[key] = before_turn.get(key)
                user_since_assistant = before_turn.get("user_since_assistant", False)
            digest["entries"].append({"role": "event", "at": at, "text": "the session was compacted"})
        elif kind == "event_msg" and sub == "task_started":
            attribution = payload.get("turn_attribution") if isinstance(payload.get("turn_attribution"), dict) else {}
            open_turn = {"id": payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None,
                         "trigger": attribution.get("turn_trigger")}
            digest["turn_ended"], digest["turn_open"] = False, True
        elif kind == "event_msg" and sub in ("task_complete", "turn_aborted"):
            # turn_aborted ends a turn the owner interrupted (Esc), with no task_complete (seen live on 0.171.0).
            digest["turn_ended"], digest["turn_open"] = True, False
            digest["turn_ended_at"] = at
            error = turn_error(payload, at) if sub == "task_complete" else None
            turns = digest["turns"]
            if turns and turns[-1]["id"] == payload.get("turn_id"):
                turns[-1].update(ended=True, over=True)
            elif error:  # a failed turn often has no reply of its own, so nothing opened its turn
                turns.append({"id": error["turn"], "at": at, "text": "", "ended": True, "over": True,
                              "seen_by_owner": False, "asks": {}, "api_error": None, "ok": False})
            if error:
                turns[-1]["api_error"] = error
                user_since_assistant = False  # the error answered the prompt: input after it is new
            open_turn = None
            pending.clear()
        elif kind == "event_msg" and sub == "item_completed":
            item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
            if item.get("type") == "CommandExecution" and isinstance(item.get("process_id"), str):
                ended.add(item["process_id"])
                return
            if item.get("type") != "UserMessage":
                return
            text = text_parts(item.get("content"), ("text",))
            if not text.strip():
                return
            source, sender, text = typed_source(text)
            if source == "typed" and (open_turn or {}).get("trigger") == "queue":
                source = "queued"  # typed earlier and queued for after the turn: still the owner's
            digest["entries"].append({"role": "user", "source": source, "sender": sender, "at": at, "text": text})
            close_turn(source, sender)
            note_refs(text)
            user_since_assistant = True
            digest["turn_ended"] = False
            digest["last_user"] = {"source": source, "sender": sender, "at": at, "text": text}
            if sender == "owner":
                digest["last_human"] = {"source": source, "at": at, "text": text}
        elif kind == "response_item" and sub == "message" and payload.get("role") in ("user", "developer"):
            # Never input (the docstring). Codex writes a prompt here too, but its item_completed is what counts.
            text = text_parts(payload.get("content"), ("input_text",)).lstrip()
            if payload.get("role") == "user" and text.startswith(RULES_FILE_HEADS):
                digest["rules_rows"] += 1
                digest["entries"].append({"role": "event", "source": "rules file", "at": at,
                                          "text": "rules file: " + text.splitlines()[0][:120]})
        elif kind == "response_item" and sub in ("function_call", "custom_tool_call", "local_shell_call"):
            call_id = payload.get("call_id")
            if isinstance(call_id, str):
                detail = payload.get("arguments") if sub == "function_call" else payload.get("input")
                summary = " ".join(str(detail or "").split())[:160]
                pending[call_id] = {"id": call_id, "name": str(payload.get("name") or sub), "summary": summary,
                                    "ci": False, "since": at, "exact": None}
        elif kind == "response_item" and sub in ("function_call_output", "custom_tool_call_output"):
            pending.pop(payload.get("call_id"), None)
            for process in running_terminals(payload):
                started.setdefault(process, at)
        elif reply_row(row):
            text = text_parts(payload.get("content"), ("output_text",)).strip()
            if not text:
                return
            metadata = payload.get("internal_chat_message_metadata_passthrough")
            turn_id = (metadata or {}).get("turn_id") if isinstance(metadata, dict) else None
            turn_id = turn_id if isinstance(turn_id, str) else (open_turn or {}).get("id") or payload.get("id")
            previous = {"last_assistant": digest["last_assistant"], "last_turn_id": digest["last_turn_id"],
                        "last_turn_at": digest["last_turn_at"], "user_since_assistant": user_since_assistant}
            digest["last_assistant"] = {"text": text, "at": at, "stop_reason": None,
                                        "id": payload.get("id") if isinstance(payload.get("id"), str) else None}
            digest["last_turn_id"], digest["last_turn_at"] = turn_id, at
            user_since_assistant = False
            note_refs(text)
            turns = digest["turns"]
            new_turn = not turns or turns[-1]["over"] or turns[-1]["id"] != turn_id
            if new_turn:
                before_turn.clear()
                before_turn.update(previous)
                turns.append({"id": turn_id, "at": at, "text": "", "ended": False, "over": False, "seen_by_owner": False,
                              "asks": {}, "api_error": None, "ok": True})
            turn = turns[-1]
            turn.update(at=at, text="\n\n".join(part for part in (turn["text"], text) if part))
            if open_turn and open_turn["id"] == turn_id and open_turn.get("cwd"):
                turn["cwd"] = open_turn["cwd"]
            entries = digest["entries"]
            if entries and entries[-1]["role"] == "assistant" and not new_turn:
                entries[-1]["text"] = "\n\n".join(part for part in (entries[-1]["text"], text) if part)
                entries[-1]["at"] = at or entries[-1]["at"]
            else:
                entries.append({"role": "assistant", "at": at, "text": text, "tools": [], "turn_id": turn_id})

    for row in rows:
        try:
            take(row)
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            digest["bad_rows"] += 1

    if user_since_assistant:
        digest["turn_ended"] = False
    digest["input_since_reply"] = user_since_assistant
    digest["terminals"] = [{"process": process, "since": since} for process, since in started.items() if process not in ended]
    if pending:
        digest["pending_tools"] = list(pending.values())
        digest["pending_tool"] = digest["pending_tools"][-1]
    digest["refs"] = digest["refs"][-max_refs:]
    return digest


# ---------------------------------------------------------------------------
# The screen (codex-plan.md, "Typing into Codex fails closed"; PR 4). maestro_cli captures a Codex block with
# `rex capture --format=vt` and reads it here. Only the VT capture keeps what tells Codex's placeholder from typed text:
# the placeholder is dim (SGR 2), and the input box is drawn on its own background. Seen in the captures in
# tests/fixtures/codex/screens (codex-cli 0.169.0):
#
# - The input box is the last run of lines drawn on a background: a blank padding line, `› ` and the text (a long one
#   wraps onto lines indented two spaces), and a blank padding line. The unshaded footer follows.
# - A popup (slash commands, skills) is drawn right above the box, with no blank line between: its rows start `› ` as
#   an earlier prompt in the history does, so what tells them apart is that line touching the box.
# - An approval, a question, the trust prompt and the update prompt each replace the box: no box, so nothing is typed.
#   Each is named by its words, for the reason a hold gives. One with no words Maestro knows is "unknown", and holds
#   the same.
# - Codex shades its box only when the terminal answers its background-colour query (OSC 11) at start-up (#552, seen
#   live on 0.171.0: a pty that answers gets the box shaded, one that doesn't gets none; Terminal.app answers). A Rex
#   block the app doesn't answer for gets the box with no background, though prompts in the history stay shaded. That
#   box reads only when empty: unshaded padding, `› ` and dim text alone, padding, and the footer (screens/p552-*).
#   Typed text in it can't be read back before Enter, so a writer that types and then presses Enter holds before it
#   types (typing_problem).
#
# The composer shape is exact. Text around it matters only when it shows an active control.

VT_CSI = re.compile(r"\x1b\[([0-9;:?]*)([ -/]*[@-~])")
VT_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")  # a hyperlink or a title: no text on the screen
VT_MAX_SKIP = 1000  # a cursor move wider than any screen is read as this many spaces, never as a memory bomb
COMPOSER_MARK = "›"
PLACEHOLDER = re.compile(r"\[Pasted Content [0-9]+ chars\]")  # a long paste, which the box never shows back
OVERLAY_REACH = 40  # the screen's last lines, where an overlay that replaced the box is drawn
OVERLAYS = (
    ("approval", re.compile(r"^\s*Would you like to\b")),  # "Would you like to run the following command?"
    ("question", re.compile(r"^\s*Question [0-9]+/[0-9]+\b")),  # request_user_input, "Question 1/1 (1 unanswered)"
    ("trust", re.compile(r"^\s*Trust this folder\?")),
    ("update", re.compile(r"^\s*(?:\S+\s+)?Update available\b")),
)
OVERLAY_WORDS = {
    "approval": "an approval overlay, asking whether to run a command",
    "question": "a question overlay, asking the owner to pick an answer",
    "trust": "the folder trust prompt",
    "update": "the update prompt",
    "unknown": "an overlay or screen Maestro doesn't know",
}
# Menus select an option with the composer mark. Unselected options can also appear below a stale composer.
FOOTER_CHOICE = re.compile(r"^\s*(?:›\s*)?[0-9]+\.\s")
FOOTER_ENTER = re.compile(r"^\s*(?:press enter to (?:confirm|continue|approve)\b|enter insert\s*·\s*esc\b)", re.IGNORECASE)
# The footer's right-aligned notice, alone on the last line once a draft hides the shortcuts line (Phase 0, with his
# config's warnings: screens/08-rename-typed.txt): "                    ⚠ 2 warnings · f2 to view".
FOOTER_NOTICE = re.compile(r"^ {2,}⚠ [0-9]+ warnings? · f2 to view$")
# Mid-turn with text in the box, this hint takes the shortcuts line's place under the status line (seen live, PR 5),
# with his warnings notice right-aligned beside it when his session has one (as beside the shortcuts line, PR 4).
FOOTER_HINT = re.compile(r"^ {2}tab to queue message(?: {2,}⚠ [0-9]+ warnings? · f2 to view)?$")
# Selected slash and numbered choices, and the skill picker's Enter hint.
POPUP_CONTROL = re.compile(r"^\s*›\s+(?:/\S+|[0-9]+\.)(?:\s|$)|^\s*enter insert\b", re.IGNORECASE)
SKILL_CHOICE = re.compile(r"^\s*›\s+\S.*?\s{2,}\[Skill\](?:\s|$)")
SLASH_CHOICE = re.compile(r"^ {2,}/\S+\s{2,}\S")


def vt_lines(vt):
    """rex capture --format=vt (or tmux capture-pane -p -e) into a list of lines, each {"cells": [(char, styled, dim)],
    "shaded": bool}. styled is any attribute set but the background: a colour, bold, italic, underline, reverse or dim.
    dim is SGR 2, Codex's placeholder. shaded is whether anything on the line was drawn on a background colour, as the
    input box is — including a line that ends with a background colour active, since tmux trims trailing spaces on
    shaded blank padding lines and carries SGR 48 across newlines (#907). A cursor move right is spaces in the current
    attributes; an erase on a background shades its line; any other control is dropped."""
    text = VT_OSC.sub("", vt if isinstance(vt, str) else "")
    style = {"bold": False, "dim": False, "italic": False, "underline": False, "reverse": False, "fg": False, "bg": False}
    lines, cells, shaded = [], [], False

    def cell(char):
        nonlocal shaded
        styled = any(style[key] for key in ("bold", "dim", "italic", "underline", "reverse", "fg"))
        cells.append((char, styled, style["dim"]))
        shaded = shaded or style["bg"]

    index = 0
    while index < len(text):
        char = text[index]
        if char == "\x1b":
            found = VT_CSI.match(text, index)
            if found is None:
                index += 2  # an escape Maestro doesn't read, and the byte that names it
                continue
            params, final = found.group(1), found.group(2)
            if final == "m":
                sgr(style, params)
            elif final in ("C", "X"):
                count = int(params) if params.isdigit() else 1
                if final == "C":
                    for _ in range(min(max(count, 1), VT_MAX_SKIP)):
                        cell(" ")
                elif style["bg"]:
                    shaded = True
            index = found.end()
            continue
        if char == "\n":
            lines.append({"cells": cells, "shaded": shaded or style["bg"]})
            cells, shaded = [], False
        elif char >= " " and char != "\x7f":
            cell(char)
        index += 1
    lines.append({"cells": cells, "shaded": shaded or (style["bg"] and not text.endswith("\n"))})
    return lines


def sgr(style, params):
    """One SGR sequence's parameters into style, as a terminal reads them: 0 or none resets, 38 and 48 take a palette or
    an RGB colour. Anything else is ignored."""
    parts = [part for part in params.replace(":", ";").split(";")]
    numbers = [int(part) if part.isdigit() else 0 for part in parts] or [0]
    index = 0
    while index < len(numbers):
        code = numbers[index]
        if code == 0:
            for key in style:
                style[key] = False
        elif code in (1, 2, 3, 4, 7):
            style[{1: "bold", 2: "dim", 3: "italic", 4: "underline", 7: "reverse"}[code]] = True
        elif code == 22:
            style["bold"] = style["dim"] = False
        elif code in (23, 24, 27):
            style[{23: "italic", 24: "underline", 27: "reverse"}[code]] = False
        elif 30 <= code <= 37 or 90 <= code <= 97:
            style["fg"] = True
        elif code == 39:
            style["fg"] = False
        elif 40 <= code <= 47 or 100 <= code <= 107:
            style["bg"] = True
        elif code == 49:
            style["bg"] = False
        elif code in (38, 48):
            style["fg" if code == 38 else "bg"] = True
            mode = numbers[index + 1] if index + 1 < len(numbers) else None
            index += {5: 2, 2: 4}.get(mode, 0)
        index += 1


def line_text(line):
    return "".join(char for char, _styled, _dim in line["cells"])


def read_screen(vt):
    """{"box": the input box or None, "overlay": None, or what replaced the box (OVERLAYS' kinds, or "unknown")}. Exactly
    one of the two is set. The box is {"agent", "content", "columns", "rows", "shown", "above", "below", "popup"}, as
    Claude's adapter gives maestro_cli its box: content is the text's (char, styled, dim) cells after `› `, its lines
    joined with a "\\n" cell and trailing spaces dropped; above, the lines over the box; below, the footer's; popup,
    whether a popup touches the box's top."""
    lines = vt_lines(vt)
    texts = [line_text(line) for line in lines]
    end = len(lines)
    while end and not texts[end - 1].strip() and not lines[end - 1]["shaded"]:
        end -= 1
    box = ruled_composer(lines[:end], texts[:end]) or composer(lines[:end], texts[:end]) or bare_composer(lines[:end], texts[:end])
    if box is not None:
        return {"box": box, "overlay": None}
    tail = [text for text in texts[:end] if text.strip()][-OVERLAY_REACH:]
    for kind, pattern in OVERLAYS:
        if any(pattern.match(text) for text in tail):
            return {"box": None, "overlay": kind}
    return {"box": None, "overlay": "unknown"}


def composer(lines, texts):
    """The bottom shaded run containing a padded `› ` composer. Unshaded rows below it may contain footer text."""
    footer = len(lines)
    while footer and not lines[footer - 1]["shaded"]:
        footer -= 1
    below = [text.rstrip() for text in texts[footer:]]
    if not footer_lines(below, lines[footer:]):
        return None
    run = footer
    while run and lines[run - 1]["shaded"]:
        run -= 1
    # Up from the bottom padding: the text's wrapped lines, then its `› ` line, then the top padding.
    if footer - run < 3 or texts[footer - 1].strip():
        return None
    first = footer - 2
    while first > run and texts[first].startswith("  "):
        first -= 1
    if not (texts[first].startswith(COMPOSER_MARK + " ") or texts[first].rstrip() == COMPOSER_MARK):
        return None
    top = first - 1
    if top < run or texts[top].strip():
        return None
    if any(pattern.match(text) for _, pattern in OVERLAYS for text in texts[run:top]):
        return None
    block = texts[top:footer]
    content = []
    for offset, line in enumerate(lines[top + 1:footer - 1]):
        cells = list(line["cells"][2:])
        while cells and cells[-1][0] == " ":
            cells.pop()
        if offset:
            content.append(("\n", False, False))
        content.extend(cells)
    above = [text.rstrip() for text in texts[max(0, top - OVERLAY_REACH):top]]
    return {"agent": KIND, "content": content, "columns": len(block[0]) or max((len(text) for text in texts), default=0),
            "rows": len(texts),
            "shown": [text.rstrip() for text in block[1:-1]], "above": above, "below": [text for text in below if text],
            "popup": popup_over(above, content)}


def popup_over(above, content):
    """Look for popup controls in the rows touching the composer."""
    has_slash = any(char == "/" and not dim for char, _styled, dim in content)
    has_skill = any(char == "$" and not dim for char, _styled, dim in content)
    for index in range(len(above) - 1, -1, -1):
        line = above[index]
        if not line.strip():
            # The skill picker leaves a blank row between its selected skill and the key hint.
            return has_skill and index > 0 and SKILL_CHOICE.match(above[index - 1]) is not None
        if POPUP_CONTROL.match(line) or (has_slash and SLASH_CHOICE.match(line)):
            return True
        if has_skill and SKILL_CHOICE.match(line):
            return True
    return False


def footer_lines(below, lines):
    """Footer text is free-form. Choice rows and key legends drawn with dim instructions are controls."""
    for text, line in zip(below, lines):
        if text == COMPOSER_MARK or text.startswith(COMPOSER_MARK + " ") or FOOTER_CHOICE.match(text):
            return False
        if FOOTER_ENTER.match(text):
            # A wrapped title can begin with the same words. Codex draws key legends with dim instructions
            # and undimmed keys, while status text uses one intensity.
            intensities = {dim for char, _styled, dim in line["cells"] if not char.isspace()}
            if len(intensities) > 1:
                return False
    return True


RULE_CHAR = "─"
MIN_RULE = 20


def is_rule(line, text):
    """One of the styled horizontal rules framing Codex's unshaded composer (codex-cli 0.174+, #895)."""
    stripped = text.rstrip()
    return (not line["shaded"] and len(stripped) >= MIN_RULE and set(stripped) == {RULE_CHAR}
            and all(styled for char, styled, _dim in line["cells"] if char != " "))


def ruled_composer(lines, texts):
    """The input box framed by two styled horizontal rules (codex-cli 0.174+ under tmux, #895), or None: the footer
    below the bottom rule, `› ` and any wrapped continuation lines between two matching-width styled rules, and nothing
    shaded inside."""
    footer = len(lines)
    while footer and not lines[footer - 1]["shaded"] and not is_rule(lines[footer - 1], texts[footer - 1]):
        footer -= 1
    below = [text.rstrip() for text in texts[footer:]]
    bottom = footer - 1
    if bottom < 2 or not footer_lines(below, lines[footer:]) or not is_rule(lines[bottom], texts[bottom]):
        return None
    first = bottom - 1
    while first > 0 and texts[first].startswith("  ") and not lines[first]["shaded"]:
        first -= 1
    if lines[first]["shaded"] or not (texts[first].startswith(COMPOSER_MARK + " ") or texts[first].rstrip() == COMPOSER_MARK):
        return None
    top = first - 1
    if top < 0 or not is_rule(lines[top], texts[top]) or len(texts[top].rstrip()) != len(texts[bottom].rstrip()):
        return None
    content = []
    for offset, line in enumerate(lines[top + 1:bottom]):
        cells = list(line["cells"][2:])
        while cells and cells[-1][0] == " ":
            cells.pop()
        if offset:
            content.append(("\n", False, False))
        content.extend(cells)
    above = [text.rstrip() for text in texts[max(0, top - OVERLAY_REACH):top]]
    return {"agent": KIND, "content": content, "columns": len(texts[top].rstrip()), "rows": len(texts),
            "shown": [text.rstrip() for text in texts[top + 1:bottom]], "above": above,
            "below": [text for text in below if text], "popup": popup_over(above, content)}


def bare_composer(lines, texts):
    """The empty box Codex draws with no background (#552), or None. From the bottom: the footer (unshaded lines, none
    blank), an unshaded blank padding line, `› ` and dim text alone (the placeholder), an unshaded blank padding line.
    Typed text, a second line or a popup is no box, so it holds; nothing typed means no popup is open."""
    footer = len(lines)
    while footer and texts[footer - 1].strip() and not lines[footer - 1]["shaded"]:
        footer -= 1
    below = [text.rstrip() for text in texts[footer:]]
    top, mark = footer - 3, footer - 2
    if top < 0 or not footer_lines(below, lines[footer:]) or any(lines[index]["shaded"] for index in range(top, footer)):
        return None
    if texts[top].strip() or texts[footer - 1].strip() or not texts[mark].startswith(COMPOSER_MARK + " "):
        return None
    content = list(lines[mark]["cells"][2:])
    while content and content[-1][0] == " ":
        content.pop()
    if not content or not all(dim for char, _styled, dim in content if char != " "):
        return None
    above = [text.rstrip() for text in texts[max(0, top - OVERLAY_REACH):top]]
    return {"agent": KIND, "content": content, "columns": max(len(text) for text in texts), "rows": len(texts),
            "shown": [texts[mark].rstrip()], "above": above, "below": below, "popup": False, "bare": True}


def typing_problem(box):
    """Why Maestro can't type into this box and read it back before Enter, or None: Codex's box with no background reads
    only empty (#552), so a /rename or a tidy command typed there could never be checked."""
    if box.get("agent") == KIND and box.get("bare"):
        return "Codex drew its input box without a background, so typed text can't be read back before Enter"
    return None


SCREEN_EXCERPT_LINES = 4
SCREEN_EXCERPT_CHARS = 160


def screen_lines(vt):
    """Stripped plain-text lines of a VT/SGR capture, preserving line boundaries for redaction before excerpting (#907).
    Leading indentation is removed so wrapped continuation lines still rejoin across line breaks during redaction."""
    return [line_text(line).strip() for line in vt_lines(vt)]


def screen_excerpt(lines):
    """Compact one-line summary of the screen's last non-blank lines for an unknown-overlay hold reason."""
    parts = [" ".join(line.split()) for line in (lines or ()) if isinstance(line, str) and line.strip()]
    if not parts:
        return None
    joined = " | ".join(parts[-SCREEN_EXCERPT_LINES:])
    return joined if len(joined) <= SCREEN_EXCERPT_CHARS else joined[:SCREEN_EXCERPT_CHARS - 1] + "…"


def overlay_problem(overlay, seen=None):
    """A hold's words for a screen with no box. When overlay is "unknown" and seen is given (already-redacted screen
    lines), includes a compact excerpt of what the screen showed so triage can tell why it held (#907)."""
    base = f"Codex shows {OVERLAY_WORDS.get(overlay, OVERLAY_WORDS['unknown'])}, not its input box"
    if overlay != "unknown" or seen is None:
        return base
    excerpt = screen_excerpt(seen)
    return f"{base} (saw: {excerpt!r})" if excerpt else f"{base} (screen is blank)"


def plain(box):
    return "".join(char for char, _styled, _dim in box["content"])


def box_before_typing(box):
    """Nothing typed in the box and no popup over it. The dim placeholder is empty: a paste replaces it, seen live. Any
    other character holds, styled or not, and so does a second line: a paste joins whatever is there."""
    if box.get("popup"):
        return "a popup is open over Codex's input box, and Enter would pick from it"
    typed = "".join(char for char, _styled, dim in box["content"] if not dim and char != "\n").strip()
    if PLACEHOLDER.search(typed):
        return "the input box holds a long paste Codex shows only as [Pasted Content N chars], perhaps the owner's draft"
    if typed:
        return "the input box holds typed text, perhaps the owner's half-typed draft"
    if any(char == "\n" for char, _styled, _dim in box["content"]):
        return "the input box holds more than one line, so a draft may be there"
    return None


def name_box_problem(box, text):
    """After typing: the box holds exactly /rename NAME, nothing dim, the name plain, and no popup. Seen live: the
    /rename token is drawn in a colour and the name plain, with no popup once the name follows."""
    if plain(box) != text:
        return "the input box doesn't show exactly the /rename line. A draft may have joined it"
    if any(dim for _char, _styled, dim in box["content"]):
        return "the input box shows dim text beside the /rename line"
    start = len(text) - len(text.split(" ", 1)[-1])
    if any(styled and char != " " for char, styled, _dim in box["content"][start:]):
        return "the name in the input box is drawn styled, so something other than typed text is there"
    if box.get("popup"):
        return "a popup is open over the input box, and Enter would pick from it"
    return None


SLASH_ROW = "{mark} {command}  "  # a slash popup's highlighted row: the mark, the command, two spaces, its description


def tidy_box_problem(box, command):
    """After typing: the box holds exactly what was typed. For WORKER_TYPED, the skill's name, plain, and no popup. Seen
    live: typed alone, `$maestro-worker` opens the skill picker, whose Enter inserts the skill and sends nothing; the space
    after it closes the picker, and Enter then sends the line, which loads the skill as the picker's would. A coloured
    mention is the picker's insert, not what Maestro typed. For /clear and /compact (PR 6b), the slash popup touches the
    box with that command's row highlighted, its only row (`› /compact  summarize conversation…`, seen live on 0.171.0),
    so Enter runs it, as Claude's highlighted menu row does."""
    if command.startswith("/"):
        if plain(box) != command:
            return f"the input box doesn't show exactly {command}. A draft may have joined it"
        if any(dim for _char, _styled, dim in box["content"]):
            return f"the input box shows dim text beside {command}"
        menu = menu_block(box)
        if not box.get("popup") or not menu or not menu[-1].startswith(SLASH_ROW.format(mark=COMPOSER_MARK, command=command)):
            return f"Codex's slash popup doesn't show {command} highlighted right above the box, so Enter may not run it"
        return None
    if plain(box) != command:
        return f"the input box doesn't show exactly {command}. A draft may have joined it"
    if any(styled for _char, styled, _dim in box["content"]):
        return f"the input box shows {command} styled, as the skill picker inserts it, not as Maestro typed it"
    if box.get("popup"):
        return "a popup is open over the input box, and Enter would pick from it"
    return None


def menu_block(box):
    """The lines touching the box's top: the popup, when one is open."""
    found = []
    for line in reversed(box.get("above") or []):
        if not line.strip():
            break
        found.append(line)
    return list(reversed(found))


# ---------------------------------------------------------------------------
# Delivery (PR 4): what maestro_cli's relay and notify read back from the rollout after a paste. Seen live: a paste and its
# Enter into an idle session is a new turn whose first row is an item_completed UserMessage with exactly the pasted text
# (a 4,000-character one included); into a working session, Codex takes it into the running turn, as a second
# UserMessage under that turn's id.

def prompt_row(row):
    """(text, turn id, at) for a prompt Codex took as the user's (an item_completed UserMessage), or None."""
    payload = row.get("payload") if isinstance(row, dict) and isinstance(row.get("payload"), dict) else {}
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    if row.get("type") != "event_msg" or payload.get("type") != "item_completed" or item.get("type") != "UserMessage":
        return None
    turn = payload.get("turn_id")
    return (text_parts(item.get("content"), ("text",)), turn if isinstance(turn, str) else None,
            row.get("timestamp") if isinstance(row.get("timestamp"), str) else None)


def response_of(row):
    """(words, tool) for the agent's first doing after a prompt: its reply's text, or the tool it called. None for any
    other row."""
    payload = row.get("payload") if isinstance(row, dict) and isinstance(row.get("payload"), dict) else {}
    if reply_row(row):
        text = text_parts(payload.get("content"), ("output_text",)).strip()
        return (text, None) if text else None
    if row.get("type") == "response_item" and payload.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
        return None, str(payload.get("name") or payload.get("type"))
    return None


def skill_loaded(row, skill):
    """Whether this row is Codex loading the named skill for a prompt: the UserMessage's skill item, or the <skill> row
    with its name, both seen live for `$maestro-worker` typed and sent."""
    payload = row.get("payload") if isinstance(row, dict) and isinstance(row.get("payload"), dict) else {}
    if prompt_row(row) is not None:
        content = payload["item"].get("content")
        return isinstance(content, list) and any(isinstance(part, dict) and part.get("type") == "skill"
                                                 and part.get("name") == skill for part in content)
    if row.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
        return text_parts(payload.get("content"), ("input_text",)).lstrip().startswith(f"<skill>\n<name>{skill}</name>")
    return False


# ---------------------------------------------------------------------------
# The sandbox a worker runs in (codex-plan.md decision 1, as revised in PR 4b): Codex's workspace-write sandbox with the
# network on, the repo's main .git and Maestro's state folder as writable roots, approvals on-request, and the requests
# the sandbox blocks sent to Codex's automatic reviewer. Seen live (PR 4b): commit, push, gh and the train's socket all
# run inside it with no approval; a write outside the roots goes to the reviewer; ps can't run at all.

SANDBOX_ENV = "CODEX_SANDBOX"  # set on every command Codex runs in its sandbox, "seatbelt" on macOS (seen live, PR 4b)
SANDBOX_MODE = "workspace-write"
APPROVAL_POLICY = "on-request"
APPROVALS_REVIEWER = "auto_review"


def sandbox_argv(writable_roots):
    """The flags that start (or resume) a thread in a worker's sandbox, with these writable roots. Codex makes the
    session's own folder writable itself, and keeps a .git, .codex, .agents or .aws directly under any writable root
    read-only, which is why a repo's main .git is a root of its own (seen in the live turn_context, PR 4b)."""
    return ["-s", SANDBOX_MODE, "-a", APPROVAL_POLICY, "-c", f'approvals_reviewer="{APPROVALS_REVIEWER}"',
            "-c", "sandbox_workspace_write.network_access=true",
            "-c", "sandbox_workspace_write.writable_roots=[" + ", ".join(toml_string(root) for root in writable_roots) + "]"]


def toml_string(text):
    """text as a TOML basic string, which Codex parses a -c value as: a backslash, a quote and every control character
    escaped, everything else as it is. JSON's escapes aren't TOML's for a character beyond the BMP (a surrogate pair) or
    for DEL (left raw)."""
    out = []
    for char in text:
        if char in ('"', "\\"):
            out.append("\\" + char)
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append(f"\\u{ord(char):04X}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


# ---------------------------------------------------------------------------
# Launch (PR 5): the program, the argv a launch runs, and the values it takes. The checks on each value stay in
# maestro_cli; these put checked values in Codex's order, as the Claude adapter's launch_argv does.

PROGRAM = "codex"
# The levels `-c model_reasoning_effort` takes (codex-plan.md, "The agents file").
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
# Codex model ID syntax. The agents file and Codex's cache determine which models may run.
MODEL_FORM = re.compile(r"gpt-[0-9]+(?:\.[0-9]+)*-[a-z][a-z0-9]*")
UPDATE_CHECK_OFF = "check_for_update_on_startup=false"  # the update prompt never comes (Phase 0)
MODEL_FLAG = "-m"
CD_FLAG = "-C"
EFFORT_KEY = "model_reasoning_effort"


def models_cache_path():
    return os.path.join(codex_home(), "models_cache.json")


def cached_models():
    """(the model slugs in Codex's own model cache, None), or (None, why it can't be read)."""
    try:
        with open(models_cache_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None, f"Codex's model cache ({models_cache_path()}) isn't there"
    except (OSError, ValueError, RecursionError) as error:
        return None, f"Codex's model cache ({models_cache_path()}) can't be read: {error}"
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return None, f"Codex's model cache ({models_cache_path()}) lists no models"
    return {model["slug"] for model in models if isinstance(model, dict) and isinstance(model.get("slug"), str)}, None


def effort_setting(effort):
    """The -c value that sets the effort, the level a TOML string as Codex parses it."""
    return f'{EFFORT_KEY}="{effort}"'


def coordinator_argv(resume=None):
    """Rex scratch supervisor only. Never derive these settings from a worker command."""
    if resume is not None and not SAFE_ID.fullmatch(resume):
        raise ValueError("invalid thread")
    start = [PROGRAM] if resume is None else [PROGRAM, "resume", resume]
    return [*start, NO_DAEMON_FLAG, "-s", "read-only", "-a", "never", "-c", UPDATE_CHECK_OFF,
            "-c", "mcp_servers={}", "-c", "features.apps=false", "-c", 'web_search="disabled"',
            MODEL_FLAG, "gpt-6.3-astra", "-c", effort_setting("medium"),
            "$maestro" if resume is None else "$maestro Reload policy before acting."]


def coordinator_context_ok(payload, cwd):
    """Positive evidence for the restricted profile on every turn, including the first."""
    if not isinstance(payload, dict):
        return False
    profile = payload.get("permission_profile")
    fs = profile.get("file_system") if isinstance(profile, dict) else None
    entries = fs.get("entries") if isinstance(fs, dict) else None
    return (payload.get("cwd") == cwd and payload.get("model") == "gpt-6.3-astra"
            and payload.get("effort") == "medium" and payload.get("approval_policy") == "never"
            and isinstance(profile, dict) and profile.get("type") == "managed" and profile.get("network") == "restricted"
            and isinstance(fs, dict) and fs.get("type") == "restricted"
            and isinstance(entries, list) and bool(entries)
            and all(isinstance(entry, dict) and entry.get("access") in ("read", "none") for entry in entries))


def launch_argv(model, effort, roots, prompt):
    """What a launch runs: codex in its own process, in a worker's sandbox with these writable roots, the update check
    off, the model and the effort, and the prompt as one word."""
    return [PROGRAM, NO_DAEMON_FLAG, *sandbox_argv(roots), "-c", UPDATE_CHECK_OFF, MODEL_FLAG, model,
            "-c", effort_setting(effort), prompt]


def server_settings(roots):
    """The app-server's settings, each NAME=VALUE for a -c (docs/codex-app-server.md, "Launch"): a worker's sandbox, with
    these writable roots, and the update check off. Codex refuses writable roots on a TUI attached with --remote, so the
    server holds them."""
    return [f'sandbox_mode="{SANDBOX_MODE}"', f'approval_policy="{APPROVAL_POLICY}"',
            f'approvals_reviewer="{APPROVALS_REVIEWER}"', "sandbox_workspace_write.network_access=true",
            "sandbox_workspace_write.writable_roots=[" + ", ".join(toml_string(root) for root in roots) + "]",
            UPDATE_CHECK_OFF]


def remote_tui_argv(model, effort, prompt):
    """What follows `codex --remote unix://<socket>` in a launcher's pane: the model and the effort, the update check
    off, and the prompt as one word. No --no-daemon, which Codex refuses with --remote."""
    return [MODEL_FLAG, model, "-c", effort_setting(effort), "-c", UPDATE_CHECK_OFF, prompt]


def remote_resume_tui_argv(thread, cwd, model=None, effort=None):
    """What follows `codex --remote unix://<socket>` when attaching a new screen to a thread after `/clear` (#1463)."""
    if not isinstance(thread, str) or not SAFE_ID.fullmatch(thread):
        raise ValueError(f"invalid thread {thread!r}")
    if cwd is not None and (not isinstance(cwd, str) or "\0" in cwd):
        raise ValueError(f"invalid cwd {cwd!r}")
    if model is not None and not (isinstance(model, str) and MODEL_FORM.fullmatch(model)):
        raise ValueError(f"invalid model {model!r}")
    if effort is not None and effort not in EFFORTS:
        raise ValueError(f"invalid effort {effort!r}")
    args = ["resume", thread]
    if cwd:
        args.extend([CD_FLAG, cwd])
    if model:
        args.extend([MODEL_FLAG, model])
    if effort:
        args.extend(["-c", effort_setting(effort)])
    args.extend(["-c", UPDATE_CHECK_OFF])
    return args


def resume_argv(thread, model, effort, roots, prompt, folder=None):
    """What an escalation's resume runs (codex-plan.md PR 6c): the thread in its own process, in a worker's sandbox with
    these writable roots, the update check off, on the new model and effort, and the prompt as one word. The prompt gives
    the resumed thread its first turn, so the hook records the new process and that turn's turn_context shows the pair:
    with none, Codex writes neither until someone types (seen live, 0.171.0). folder, a restart's (#725): -C, since in a
    folder other than the thread's own Codex first asks which to use (live, 0.171.0)."""
    return [PROGRAM, "resume", thread, NO_DAEMON_FLAG, *sandbox_argv(roots), "-c", UPDATE_CHECK_OFF, MODEL_FLAG, model,
            "-c", effort_setting(effort), *((CD_FLAG, folder) if folder is not None else ()), prompt]


def newest_turn_context(rows):
    """The newest turn_context's payload in rows, or None when there's none to read."""
    for row in reversed(rows):
        if isinstance(row, dict) and row.get("type") == "turn_context" and isinstance(row.get("payload"), dict):
            return row["payload"]
    return None


def path_access(profile, path):
    """The access a managed permission_profile gives this path: "write", "read" or another of Codex's words, or None
    when no entry covers it. Its file_system entries each name a path and an access, and the most specific entry at or
    above the path decides, as Codex keeps <root>/.git read-only under a writable root. The special root entry covers
    every path; another special one (the temp folder) is left out, since its path isn't written down."""
    entries = ((profile.get("file_system") or {}).get("entries") if isinstance(profile, dict) else None) or []
    wanted = os.path.realpath(path)
    best, best_length = None, -1
    for entry in entries if isinstance(entries, list) else []:
        where = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(where, dict) or not isinstance(entry.get("access"), str):
            continue
        if where.get("type") == "special" and where.get("value") == {"kind": "root"}:
            covered, length = os.sep, 0
        elif where.get("type") == "path" and isinstance(where.get("path"), str) and os.path.isabs(where["path"]):
            covered = os.path.realpath(where["path"])
            length = len(covered)
        else:
            continue
        if (wanted == covered or wanted.startswith(covered.rstrip(os.sep) + os.sep)) and length >= best_length:
            best, best_length = entry["access"], length
    return best


def sandbox_problem(payload, needed):
    """Why a turn_context isn't a worker's sandbox, or None. needed is [(path, what it's for)], each of which it must be
    able to write. What it refuses: no sandbox at all (the bypass flag, which decision 1 no longer uses), a sandbox of
    another kind, the network off, approvals other than on-request, approvals that go to the owner rather than the
    reviewer, and any needed path it can't write."""
    profile = payload.get("permission_profile")
    profile = profile if isinstance(profile, dict) else {}
    if profile.get("type") == "disabled":
        return ("it runs with no sandbox at all (started with --dangerously-bypass-approvals-and-sandbox), and Maestro's "
                "Codex workers run in Codex's sandbox")
    if profile.get("type") != "managed" or (profile.get("file_system") or {}).get("type") != "restricted":
        return f"its sandbox isn't the workspace-write one Maestro's workers run in ({profile.get('type') or 'none read'})"
    if profile.get("network") != "enabled":
        return "its sandbox has the network off, so gh and the release train can't be reached"
    if payload.get("approval_policy") != APPROVAL_POLICY:
        return (f"its approvals are {payload.get('approval_policy')!r}, not {APPROVAL_POLICY!r}, so a command the sandbox "
                "blocks never reaches Codex's reviewer")
    if payload.get("approvals_reviewer") != APPROVALS_REVIEWER:
        return (f"its approvals go to {payload.get('approvals_reviewer')!r}, not {APPROVALS_REVIEWER!r}, so a command the "
                "sandbox blocks would wait on a dialog no one answers")
    for path, what in needed:
        if path_access(profile, path) != "write":
            return f"its sandbox can't write {path} ({what})"
    return None


# A narrow pane may clip the separator and /ps hint after the complete status.
BACKGROUND_LINE = re.compile(
    r"^\s*(?:• Working \([^)]*\) · )?[1-9][0-9]{0,3} background terminals? running(?:$| · /ps\b|[ ·/p]*…$)"
)


def footer_shells(box):
    """Whether a background terminal runs, by the screen: Codex draws `1 background terminal running · /ps to view · /stop
    to close` as the last line above an idle box, and on its working line while a turn runs, never in the footer (seen
    live on 0.171.0, fixtures/codex/screens/p6b-*). Notices can follow it. Match the status row itself so text quoting
    the words in a reply doesn't count."""
    for line in reversed(box.get("above") or []):
        if BACKGROUND_LINE.match(line):
            return True
        if line.startswith("› "):
            break
    return False


def model_footer(box):
    """(label, effort, evidence) from the Codex status field below its composer."""
    status = []
    for row in (box or {}).get("below") or ():
        line = row.strip()
        if line.startswith("←") or FOOTER_NOTICE.match(row) or FOOTER_HINT.match(row):
            break
        status.append(line)
        if "·" in line:
            break
    field, delimiter, _rest = " ".join(status).partition("·")
    field = field.strip()
    name, _space, effort = field.rpartition(" ")
    effort = effort.lower()
    if name and (effort in EFFORTS or effort == "default" or (delimiter and effort.isalpha())):
        return name, effort, field
    return None


def footer_nameless(box):
    """Why the footer isn't a new thread's, or None. After /clear, Codex keeps its process and starts a thread with no
    name, and its footer's status line ends with the folder: the model and the folder, one ` · ` between them (seen live,
    screens/15-after-clear.txt and p6b-*). The hook's record still names the old thread until the next prompt, so this is
    what says Maestro's own clear took, before it types the worker skill into the new thread."""
    status = []
    for line in box.get("below") or []:
        if line.strip().startswith("←") or FOOTER_NOTICE.match(line) or FOOTER_HINT.match(line):
            break
        status.append("".join(line.split()))
    if not status or "".join(status).count("·") != 1:
        return "Codex's footer still shows a thread's name, so its /clear hasn't started a new thread"
    return None


def footer_problem(box, name):
    """Why the box's footer doesn't show this thread's name, or None. The footer's first line ends with the thread's name
    (`GPT-6.2-Sol low · ~/src/… · probe-b-renamed`), and after a /clear, which keeps the process and starts a new thread,
    it shows none (screens/15-after-clear.txt), while the hook's record still names the old thread until the next
    prompt. So the footer is what says, before a write, that the thread on the screen is still the one the record names.
    A wrapped footer loses the space where it breaks, so the name is matched with every space set aside."""
    if not (isinstance(name, str) and name.strip()):
        return "its thread has no name yet, so the screen can't show it's still that thread"
    # The status line alone, however it wrapped: the footer's lines up to the shortcuts line (`← for agents`). Its last
    # field is the thread's name, so the name must end it, never merely appear in it, as in the folder (Codex review
    # round 4).
    status = []
    for line in box.get("below") or []:
        if line.strip().startswith("←") or FOOTER_NOTICE.match(line) or FOOTER_HINT.match(line):
            break
        status.append("".join(line.split()))
    if not "".join(status).endswith("·" + "".join(name.split())):
        return (f"Codex's footer doesn't show its thread's name, {name}: a /clear may have started a new thread since "
                "Maestro's hook last wrote its record")
    return None


# ---------------------------------------------------------------------------
# Token usage extraction (#614): prefers token_usage_record (deduped by response_id), falling back to positive deltas
# of event_msg token_count total_token_usage on older rollouts. In Codex, cached_input_tokens is a subset of
# input_tokens and reasoning_output_tokens is a subset of output_tokens.

TOKEN_SEEN_CAP = 64


def _token_nonneg(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _codex_usage_parts(usage):
    if not isinstance(usage, dict):
        return None
    raw_in = _token_nonneg(usage.get("input_tokens"))
    out_tok = _token_nonneg(usage.get("output_tokens"))
    if raw_in is None or out_tok is None:
        return None
    cached_raw = usage.get("cached_input_tokens")
    cw_raw = usage.get("cache_write_input_tokens")
    cached = 0 if cached_raw is None else _token_nonneg(cached_raw)
    cw = 0 if cw_raw is None else _token_nonneg(cw_raw)
    if cached is None or cw is None:
        return None
    reas_raw = usage.get("reasoning_output_tokens")
    reas = _token_nonneg(reas_raw) if reas_raw is not None else None
    fresh_in = max(0, raw_in - cached - cw)
    return fresh_in, cw, cached, out_tok, reas


def parse_token_rows(lines, state=None):
    """(records, next_state) for Codex rollout JSONL lines."""
    prev_state = state if isinstance(state, dict) else {}
    model = prev_state.get("model") if isinstance(prev_state.get("model"), str) and prev_state["model"] else None
    mode = prev_state.get("mode") if prev_state.get("mode") in ("record", "count") else None
    raw_seen = prev_state.get("seen")
    seen = [s for s in raw_seen if isinstance(s, str)] if isinstance(raw_seen, list) else []
    seen_set = set(seen)
    last_tot = prev_state.get("last_total") if isinstance(prev_state.get("last_total"), dict) else None

    records = []
    for raw in lines:
        if isinstance(raw, bytes):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
        if not isinstance(raw, str) or not raw.strip():
            continue
        if ("token_usage_record" not in raw and "token_count" not in raw
                and "turn_context" not in raw and "session_meta" not in raw):
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        rtype = row.get("type")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        if rtype == "session_meta":
            prov = payload.get("provenance") if isinstance(payload.get("provenance"), dict) else {}
            found_model = prov.get("model") or payload.get("model")
            if isinstance(found_model, str) and found_model.strip():
                model = found_model.strip()
            continue
        if rtype == "turn_context":
            found_model = payload.get("model")
            if isinstance(found_model, str) and found_model.strip():
                model = found_model.strip()
            continue
        at = row.get("timestamp") if isinstance(row.get("timestamp"), str) and row["timestamp"].strip() else None
        if rtype == "token_usage_record":
            mode = "record"
            resp_id = payload.get("response_id") if isinstance(payload.get("response_id"), str) and payload["response_id"] else None
            if resp_id is not None and resp_id in seen_set:
                continue
            parts = _codex_usage_parts(payload.get("usage"))
            if parts is None:
                continue
            if resp_id is not None:
                seen.append(resp_id)
                seen_set.add(resp_id)
                while len(seen) > TOKEN_SEEN_CAP:
                    seen_set.discard(seen.pop(0))
            fresh_in, cw, cached, out_tok, reas = parts
            records.append({
                "at": at, "model": model or "codex", "calls": 1,
                "input_tokens": fresh_in, "cache_write_tokens": cw if cw > 0 else None,
                "cache_read_tokens": cached, "output_tokens": out_tok, "reasoning_tokens": reas,
            })
        elif rtype == "event_msg" and payload.get("type") == "token_count" and mode != "record":
            info = payload.get("info") if isinstance(payload.get("info"), dict) else None
            if not info:
                continue
            tot = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else None
            if not tot:
                continue
            raw_in = _token_nonneg(tot.get("input_tokens"))
            out_tok = _token_nonneg(tot.get("output_tokens"))
            if raw_in is None or out_tok is None:
                continue
            cached = _token_nonneg(tot.get("cached_input_tokens")) or 0
            cw = _token_nonneg(tot.get("cache_write_input_tokens")) or 0
            reas = _token_nonneg(tot.get("reasoning_output_tokens"))
            cur = {"raw_in": raw_in, "cached": cached, "cw": cw, "out": out_tok, "reas": reas}
            mode = "count"
            if last_tot is None:
                d_raw_in, d_cached, d_cw, d_out = raw_in, cached, cw, out_tok
                d_reas = reas
            else:
                d_raw_in = max(0, raw_in - (last_tot.get("raw_in") or 0))
                d_cached = max(0, cached - (last_tot.get("cached") or 0))
                d_cw = max(0, cw - (last_tot.get("cw") or 0))
                d_out = max(0, out_tok - (last_tot.get("out") or 0))
                if reas is None:
                    d_reas = None
                else:
                    d_reas = max(0, reas - (last_tot.get("reas") or 0))
            last_tot = cur
            if d_raw_in == 0 and d_out == 0 and d_cached == 0 and d_cw == 0:
                continue
            d_fresh_in = max(0, d_raw_in - d_cached - d_cw)
            records.append({
                "at": at, "model": model or "codex", "calls": 1,
                "input_tokens": d_fresh_in, "cache_write_tokens": d_cw if d_cw > 0 else None,
                "cache_read_tokens": d_cached, "output_tokens": d_out, "reasoning_tokens": d_reas,
            })

    return records, {"model": model, "mode": mode, "seen": seen, "last_total": last_tot}


# ---------------------------------------------------------------------------
# Codex's own control server, `codex app-server` (docs/codex-app-server.md). codex_rpc.py asks it; this maps what it
# says.

# Whether a compaction's thread check reloads the record's thread when the server has none loaded (step 3), or holds.
# Seen live on 0.172.0 (2026-12-01): a thread with its TUI attached stays loaded (read after 75 s and 11 minutes idle),
# and the one a /clear left unloaded within two minutes. So an empty list means the TUI is on no loaded thread, and it
# holds. Shutdown still reloads (app_server_shutdown_problem).
EMPTY_LIST_RESUMES = False

SERVER_FLAG_REASONS = {
    "waitingOnApproval": "its Codex server says it's waiting on an approval",
    "waitingOnUserInput": "its Codex server says it's waiting on an answer",
}


def server_state(status):
    """A thread's status from the server (the schema's ThreadStatus) as (state, reason), state one of idle, working,
    blocked, unloaded and unknown ("State"). notLoaded is an idle thread the server has let go of after about 60 s with
    no client on it: compaction and shutdown reload it, and every other guard reads it unknown."""
    kind = status.get("type") if isinstance(status, dict) else None
    if kind == "idle":
        return "idle", None
    if kind == "active":
        flags = status.get("activeFlags") if isinstance(status.get("activeFlags"), list) else []
        waiting = [SERVER_FLAG_REASONS.get(flag, f"its Codex server says it's waiting ({flag})") for flag in flags]
        return ("blocked", "; ".join(waiting)) if waiting else ("working", "working")
    if kind == "systemError":
        return "blocked", "its Codex server reports a system error"  # the pinned schema carries no detail with it
    if kind == "notLoaded":
        return "unloaded", "its Codex server has no such conversation loaded"
    return "unknown", f"its Codex server gave a thread status Maestro doesn't know ({kind or 'none'})"
