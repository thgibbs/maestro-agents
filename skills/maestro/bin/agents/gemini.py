"""Gemini, run by the Antigravity CLI (`agy`), as a Maestro agent (skills/maestro/agy-plan.md): who an agy session is,
where its transcript is, and what its transcript says (PR 2), how its screen reads (PR 4), and what a launch runs (PR 5).
Nothing here starts a process: maestro_cli runs what this builds.

bin/maestro_cli.py loads this file by its path (load_agent), as it loads the Claude and Codex adapters, so it never
imports maestro_cli and runs no process. Maestro's own rules (who a typed message is from, which refs count) come in as
arguments. bin/gemini_hook.py, the hook agy runs before every model call, loads it the same way, so what this file
imports is what the hook pays for at each call: sqlite3 is imported only where a name is read.

Three names, one agent (plan decision 11): Maestro's kind is `gemini`, the program is `agy`, and Rex names the app
`antigravity`. What agy gives Maestro, and Maestro reads only here (docs/antigravity-reference.md, agy 1.5.16):

- Rex names an agy block's app `antigravity`, and its owner pid is the `agy` process. One process per block.
- agy writes no session file Maestro can use. Maestro's own hook (`maestro gemini-hook`, installed by `maestro setup` in
  each project's worktree folder, `.agents/hooks.json`) writes ~/.maestro/agents/gemini/<pid>.json on SessionStart,
  PreInvocation and Stop: the pid, its start, the conversation id, the transcript's path, the cwd, the model and the Rex
  block. SessionStart fires only on a new conversation, so PreInvocation, before every model call, keeps it right after
  a resume or a /clear. A process that has had no prompt has no record.
- A conversation's name is its `title` in <home>/conversation_summaries.db (SQLite, WAL mode).
- A conversation's transcript is <home>/brain/<id>/.system_generated/logs/transcript_full.jsonl, one step per line.
"""

import json
import os
import re

KIND = "gemini"
REX_APP = "antigravity"
PROGRAM = "agy"
SKIPPED_ROW_PREFIX = b""  # a transcript's rows are all small enough to parse; none is skipped
SAFE_ID = re.compile(r"[A-Za-z0-9-]{1,128}")
SAFE_BLOCK = re.compile(r"block:[A-Za-z0-9-]{1,128}")
SAFE_PANE = re.compile(r"%[0-9]{1,9}")
# Set to Maestro's tmux socket in a pane Maestro opens for agy (tmux_run), in that pane alone: an agy the owner starts by
# hand, in Maestro's tmux server or any other, has none, so it writes no record (#863).
TMUX_MARK = "MAESTRO_GEMINI_TMUX"
# agy's model ids name the family and the effort at once (gemini-4-neon-medium). agents.toml keeps them apart, as for the
# other kinds: a family is a Gemini one (decision 6: never a Claude or GPT model through agy), the file's model catalog
# says which, and the effort is one of these. agy itself also takes `max`, which no Gemini model has here.
EFFORTS = ("low", "medium", "high", "xhigh")
FAMILY_BODY = r"gemini-(?:[0-9]+(?:\.[0-9]+)?-)?[a-z]+"
FAMILY_FORM = re.compile(FAMILY_BODY)
MODEL_ID = re.compile(rf"({FAMILY_BODY})-(low|medium|high|xhigh|max)")
# Effort safeguards stay in code. The reviewed agents file decides model membership.
OWNER_ONLY_EFFORTS_FLOOR = ("xhigh",)
TRANSCRIPT_PARTS = (".system_generated", "logs", "transcript_full.jsonl")  # under brain/<id>/; 1.5.16 hands hooks this one


def agy_home():
    """agy's own folder: AGY_HOME, Maestro's override for the tests, else ~/.gemini/antigravity-cli. agy shows it to the
    commands it runs as ANTIGRAVITY_APP_DATA_DIR, which Maestro doesn't read: a worker's shell has it, and it must not
    move where a status run looks."""
    return os.environ.get("AGY_HOME") or os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli")


def train_lines_dir():
    """Where the release train's lines for a model wait, in agy's own folder, out of a worker's reach: gemini-hook gives
    each to the model at its next call (its TRAIN_LINES). The train PR hook leaves its lines there, and since #716
    `maestro notify` leaves a conflict skip there when agy's screen holds its paste."""
    return os.path.join(agy_home(), "maestro-train-lines")


def skills_dir():
    """Where agy finds a user's skills, each a folder: its home's skills folder (seen live, agy 1.5.16)."""
    return os.path.join(agy_home(), "skills")


def summaries_path():
    return os.path.join(agy_home(), "conversation_summaries.db")


def color_scheme():
    """The colour scheme agy's settings name, None for agy's own default. False when they can't be read."""
    try:
        with open(settings_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        return False
    return data.get("colorScheme") if isinstance(data, dict) else False


def settings_path():
    """agy's settings.json, whose trustedWorkspaces setup reads (and never writes) to say whether a worktree folder is
    trusted, and whose permissions.allow launch_settings reads for the owner's command() rules."""
    return os.path.join(agy_home(), "settings.json")


def workspace_hooks_path(folder):
    """A workspace's hooks file, where setup adds its named hook (decision 12 (b)). agy runs it with no trust step, from
    the next turn, in any session started in that folder."""
    return os.path.join(folder, ".agents", "hooks.json")


def records_dir():
    """Where Maestro's agy hook writes its records. One folder for the machine, as Codex's: the hook fires in every agy
    session started in a worktree folder and can't know which project's it is, so each Maestro reads them all and keeps
    the ones in its own scope."""
    return os.environ.get("MAESTRO_GEMINI_RECORDS_DIR") or os.path.join(os.path.expanduser("~"), ".maestro", "agents", "gemini")


def older_records_dirs():
    """The other folders to read records from: bin/maestro_cli.py puts its older_agent_records here. The hook, which only
    writes, has none."""
    return []


def records_dirs():
    """Every folder to read records from: records_dir, where every one is written, then those they were in before #1576."""
    return [records_dir(), *(() if os.environ.get("MAESTRO_GEMINI_RECORDS_DIR") else older_records_dirs())]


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


STOP_KEYS = ("fullyIdle", "turnEndedAt")  # what only the Stop hook says, kept across the calls between two Stops
# What the hook keeps about the rules (agy-plan.md PR 3), per process and conversation: whether Maestro controls it
# (controlled: True, False, or None before the hook's slow path has asked), what it injected the rules for (injectedFor:
# the conversation and the newest CHECKPOINT step before that injection, or -1), how far it has scanned the transcript for
# CHECKPOINT rows (scanned: offset, inode, newest checkpoint step, whether a model call is in it), and the conversation's
# title (title), copied from agy's database outside the sandbox, where a worker can't read it. None of it outlives a new
# process or a new conversation: a /clear or a resume asks again.
KEPT_KEYS = ("controlled", "injectedFor", "scanned", "title", "prior")
# prior is the conversation this same process ran before this one, and whether Maestro controlled it: {"sessionId",
# "controlled"}. A /clear keeps the process and starts a new conversation, and agy fires SessionStart before the new
# one's first model call, so the record may already name the new conversation when the rules' verdict is asked; prior is
# what still says it was a clear of a controlled session (a clears row, and the clear lead), whichever hook came first.


def hook_place(environ):
    """(block, session) as the record keeps them: Rex's block and session; under tmux (#863), the pane's id and Maestro's
    socket, only when TMUX_MARK names the very server $TMUX does. (None, None) when neither: nothing to record."""
    block = environ.get("REX_BLOCK") or ""
    if block:
        return (block, environ.get("REX_SESSION") or None) if SAFE_BLOCK.fullmatch(block) else (None, None)
    socket, pane = environ.get(TMUX_MARK) or "", environ.get("TMUX_PANE") or ""
    if not (os.path.isabs(socket) and SAFE_PANE.fullmatch(pane) and (environ.get("TMUX") or "").split(",")[0] == socket):
        return None, None
    return pane, socket


def record_block_ok(data):
    """A record's block: a Rex block id, or a tmux pane id beside the socket it's on."""
    if SAFE_BLOCK.fullmatch(data["rexBlock"]):
        return True
    return bool(SAFE_PANE.fullmatch(data["rexBlock"])) and isinstance(data.get("rexSession"), str) and os.path.isabs(
        data["rexSession"])


def record_from_hook(payload, environ, pid, proc_start, written_at, previous=None):
    """The record the hook writes, or None when it has nothing to say: no Rex block and no pane Maestro opened
    (hook_place: the owner's own sessions in a worktree folder run this hook too), or a payload without a usable conversation. The keys
    are a Claude session file's own (sessionId, procStart, cwd), so the cli reads an agy session as it reads the others;
    the rest are agy's.

    Stop adds fullyIdle (false while a background task runs, true once none does: seen live) and the turn's end time. The
    calls between two Stops keep the last Stop's, from previous, while it's the same process and conversation: a /clear
    (a new conversation) or a resume (a new process) starts without them."""
    payload = payload if isinstance(payload, dict) else {}
    block, place = hook_place(environ)
    session_id = payload.get("conversationId")
    if block is None or not isinstance(session_id, str) or not SAFE_ID.fullmatch(session_id):
        return None
    if environ.get("ANTIGRAVITY_CONVERSATION_ID") != session_id:
        # agy gives its hooks the conversation's id in their environment too (live, always). A payload without it, or
        # naming another, such as one a tool's shell fed the hook by hand, isn't this agy's: its record is left as it is.
        return None

    def text(key):
        value = payload.get(key)
        return value if isinstance(value, str) and value else None

    record = {
        "agent": KIND, "pid": pid, "procStart": proc_start, "sessionId": session_id, "cwd": text("cwd"),
        "transcriptPath": text("transcriptPath"), "model": text("modelName"),
        "rexBlock": block, "rexSession": place, "updatedAt": written_at,
        "fullyIdle": None, "turnEndedAt": None, **{key: None for key in KEPT_KEYS},
    }
    same = (isinstance(previous, dict) and previous.get("sessionId") == session_id and previous.get("pid") == pid
            and previous.get("procStart") == proc_start)
    if same:
        for key in KEPT_KEYS:
            record[key] = previous.get(key)
    elif (isinstance(previous, dict) and previous.get("pid") == pid and previous.get("procStart") == proc_start
          and isinstance(previous.get("sessionId"), str)):
        # The same process in a new conversation: a /clear. What the last one was is kept as prior.
        record["prior"] = {"sessionId": previous["sessionId"], "controlled": previous.get("controlled") is True}
    if payload.get("hookEventName") == "Stop":
        idle = payload.get("fullyIdle")
        record.update(fullyIdle=idle if isinstance(idle, bool) else None, turnEndedAt=written_at)
    elif same:
        for key in STOP_KEYS:
            record[key] = previous.get(key)
    return record


def transcript_path(session_id):
    """Where a conversation's transcript is (find_transcript's path), whether it's there yet or not."""
    if not isinstance(session_id, str) or not SAFE_ID.fullmatch(session_id):
        return None
    return os.path.join(agy_home(), "brain", session_id, *TRANSCRIPT_PARTS)


def same_record(one, other):
    """Whether two records say the same thing, their write time aside: the hook rewrites the file only when not."""
    if not (isinstance(one, dict) and isinstance(other, dict)):
        return False
    return {k: v for k, v in one.items() if k != "updatedAt"} == {k: v for k, v in other.items() if k != "updatedAt"}


def record_valid(data, max_pid, name=None):
    """Whether a record has the shape the hook writes (and, given its file's name, is that pid's)."""
    return (isinstance(data, dict) and data.get("agent") == KIND and isinstance(data.get("pid"), int)
            and not isinstance(data.get("pid"), bool) and 0 < data["pid"] <= max_pid
            and (name is None or name == f"{data['pid']}.json")
            and isinstance(data.get("sessionId"), str) and SAFE_ID.fullmatch(data["sessionId"]) is not None
            and isinstance(data.get("rexBlock"), str) and record_block_ok(data)
            and isinstance(data.get("procStart"), str) and bool(data["procStart"]) and isinstance(data.get("cwd"), str)
            and data.get("fullyIdle") in (None, True, False) and data.get("controlled") in (None, True, False)
            and (data.get("title") is None or isinstance(data.get("title"), str)))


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
        if record_valid(data, max_pid, os.path.basename(path)):
            found.append(data)
    return newest_records(found)


def record_file_pids(max_pid, *, strict=False):
    """The pids of every record file the hook may have written, read or not: a file that doesn't parse still says a
    process may hold a name."""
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


def conversation_titles(conversation_ids):
    """({conversation id: its title}, None), or (None, why) when the database can't be read: then every name is unknown,
    never "unnamed". A conversation with no row, or an empty title, has no name yet. Read with SQLite's read-only URI,
    which read the WAL database every time in the probe (the sqlite3 tool sometimes didn't)."""
    wanted = sorted({cid for cid in conversation_ids if isinstance(cid, str) and SAFE_ID.fullmatch(cid)})
    if not wanted:
        return {}, None
    path = summaries_path()
    try:
        os.stat(path)
    except FileNotFoundError:
        return {}, None  # agy has named nothing yet: no conversation has a title
    except OSError as error:
        return None, f"{path} can't be read ({error})"
    import sqlite3  # here, not at the top: the hook loads this file before every model call and reads no name
    try:
        uri = "file:" + path.replace("?", "%3f").replace("#", "%23") + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            rows = connection.execute(
                "SELECT conversation_id, title FROM conversation_summaries WHERE conversation_id IN (%s)"
                % ",".join("?" * len(wanted)), wanted).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError) as error:
        return None, f"{path} can't be read ({type(error).__name__}: {error})"
    titles = {}
    for conversation_id, title in rows:
        if isinstance(conversation_id, str) and isinstance(title, str) and title.strip():
            titles[conversation_id] = title.strip()
    return titles, None


def find_transcript(session_id):
    """A conversation's transcript, worked out from its id under agy's home, or None when it isn't there. The record's
    transcriptPath says the same for every hook payload seen; it isn't followed, so no record can point a read anywhere
    else."""
    path = transcript_path(session_id)
    return path if path and os.path.isfile(path) else None


def split_model(model_id):
    """(family, effort) from agy's model id: gemini-4-neon-medium is (gemini-4-neon, medium). An id of another shape is
    (it, None), so a model Maestro doesn't know still shows as agy wrote it."""
    if not isinstance(model_id, str) or not model_id:
        return None, None
    found = MODEL_ID.fullmatch(model_id)
    return (found.group(1), found.group(2)) if found else (model_id, None)


def model_id(family, effort):
    """agy's one --model value for a family and an effort (PR 5's launch joins them so)."""
    return f"{family}-{effort}"


# ---------------------------------------------------------------------------
# Launch (PR 5): what a launch runs, built from parts maestro_cli has checked. `agy --model ID --settings JSON -i PROMPT`
# in a Rex block whose cwd is the project's worktree folder (docs/antigravity-reference.md, "Launch").

MODEL_FLAG, SETTINGS_FLAG, PROMPT_FLAG = "--model", "--settings", "-i"
# The worker's sandbox (plan decision 3 (a)): auto mode, pinned so a mode he saved never carries over, and these hosts
# readable (read_url opens the network to them, live).
AGENT_MODE = "auto"
URL_HOSTS = ("github.com", "api.github.com")
# A path can't go into an allow rule with any of these: agy takes no globs (a rule with one breaks every command, live),
# and a parenthesis or a newline would end the rule early.
RULE_UNSAFE = re.compile(r"[*?\[\]{}()\x00-\x1f\x7f]")
# Owner command(<prefix>) rules carried from agy's settings.json permissions.allow: printable ASCII tokens separated by
# single spaces, with no wildcards, parentheses, quotes, shell metacharacters, or control characters.
COMMAND_TOKEN = r"[A-Za-z0-9_./:~=,+@%-]"
COMMAND_RULE = re.compile(rf"command\(([A-Za-z0-9_./~]{COMMAND_TOKEN}*(?: {COMMAND_TOKEN}+)*)\)")
COMMAND_RULE_MAX_CHARS = 200
# Rex's word for the folder trust prompt (screens/01-trust.txt, live): blocked, kind permission, this msg.
TRUST_MSG = "Trust this folder?"


def rule_path(path, folder):
    """A path as an allow rule names it: a folder with a trailing slash, a file without, as the probe's kit had them
    (fixtures/agy/kit/settings-y.json). A main checkout's .git is named bare, as there."""
    return path.rstrip("/") + "/" if folder else path


def is_safe_command_rule(rule):
    """Whether rule is a well-formed, wildcard-free command(<prefix>) allow entry from agy's settings.json."""
    if not isinstance(rule, str) or len(rule) > COMMAND_RULE_MAX_CHARS:
        return False
    found = COMMAND_RULE.fullmatch(rule)
    if not found:
        return False
    head = found.group(1).split(" ", 1)[0]
    if head.endswith("/"):
        return False
    base = head.rsplit("/", 1)[-1]
    return bool(base) and base not in (".", "..", "~") and not base.startswith("-")


def owner_command_rules(path=None):
    """Well-formed command(<prefix>) allow rules from agy's settings.json, preserving order. Missing, unreadable,
    malformed or non-command entries are skipped so Maestro's sandbox rules stay untouched."""
    target = settings_path() if path is None else path
    try:
        with open(target, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(data, dict):
        return []
    permissions = data.get("permissions")
    if not isinstance(permissions, dict):
        return []
    allow = permissions.get("allow")
    if not isinstance(allow, list):
        return []
    rules, seen = [], set()
    for entry in allow:
        if is_safe_command_rule(entry) and entry not in seen:
            seen.add(entry)
            rules.append(entry)
    return rules


def launch_settings(writes, reads):
    """The --settings JSON of a launch, as one word: agentMode pinned and the allow list, write_file for each of writes
    and read_file for each of reads (each (path, is a folder)), GitHub's hosts, and any well-formed command() rules from
    the owner's agy settings. Raises ValueError on a path no rule can hold."""
    allow = []
    for verb, paths in (("write_file", writes), ("read_file", reads)):
        for path, folder in paths:
            if not isinstance(path, str) or not os.path.isabs(path) or RULE_UNSAFE.search(path):
                raise ValueError(f"{path!r} can't go in an agy allow rule")
            allow.append(f"{verb}({rule_path(path, folder)})")
    allow += [f"read_url({host})" for host in URL_HOSTS]
    allow += owner_command_rules()
    return json.dumps({"agentMode": AGENT_MODE, "permissions": {"allow": allow},
                       "queuedMessages": "send-immediately"})


def launch_argv(model, settings, prompt):
    """What a launch runs: agy on agy's model id, with the session's settings, and the prompt as its first turn."""
    return [PROGRAM, MODEL_FLAG, model, SETTINGS_FLAG, settings, PROMPT_FLAG, prompt]


def resume_argv(conversation, model, settings, prompt):
    """What an escalation's resume runs (PR 6, live): the conversation on agy's model id with the session's settings,
    and the prompt as its first turn. -i, --model and --settings all apply on a resume."""
    return [PROGRAM, "--conversation", conversation, MODEL_FLAG, model, SETTINGS_FLAG, settings, PROMPT_FLAG, prompt]


def listed_models(stdout):
    """The model ids `agy models` lists: each `ID<TAB>Display name` line's id (live, 1.5.16: "Fetching available
    models..." first, then one line per model, all of it on stderr). Lines without a tab are skipped."""
    found = set()
    for line in (stdout or "").splitlines():
        if "\t" in line:
            model = line.split("\t", 1)[0].strip()
            if model and SAFE_ID.fullmatch(model):
                found.add(model)
    return found


def reply_row(row):
    return isinstance(row, dict) and row.get("type") == "PLANNER_RESPONSE"


# ---------------------------------------------------------------------------
# What an agy worker wrote (PR 6, live captures 2026-11-25): write_file {Path, Content, Overwrite} and edit_file {Path,
# Target, Replacement}, each a PLANNER_RESPONSE tool call whose result is the next GENERIC row, in call order. A write
# counts only when its result's status is DONE: a denied one is ERROR, though the screen still says "Edited 1 file".

WRITE_TOOLS = ("write_file", "edit_file")
# The read-only tools in the binary (live, PR 6 round 1): reading a file is no write, and nearly every worker does it.
READ_TOOLS = ("read_file", "view_file", "view_file_outline", "list_dir", "list_directory", "grep_search", "glob", "search_web")
WRITE_MARKER = b'"tool_calls"'
# Other tools that may write (the binary also has delete_file and write_to_file): one whose args carry a path makes the
# list incomplete, never dropped.
PATH_ARG = re.compile(r"path|file", re.I)  # Path, AbsolutePath, FilePath, TargetFile, …


def names_a_path(args):
    """Whether a tool's args name a path: a key that says so, or any value that's an absolute path."""
    return any(PATH_ARG.search(str(key)) or (isinstance(value, str) and value.startswith("/"))
               for key, value in args.items())


def written_paths(rows):
    """(every absolute path agy's write tools wrote, why the list may be incomplete or None), over a transcript's rows.
    Calls are paired with their results in order. A write whose result never came (a killed agy, a turn cut short) may or
    may not have written: incomplete. So is a tool Maestro doesn't know that names a path."""
    found, problem, pending = set(), None, []
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        if kind == "PLANNER_RESPONSE":
            if pending and any(call is not None for call in pending):
                problem = problem or "a write's result never came, so whether it wrote can't be told"
            pending = []
            for call in row.get("tool_calls") or []:
                call = call if isinstance(call, dict) else {}
                name, args = call.get("name"), call.get("args") if isinstance(call.get("args"), dict) else {}
                if name in WRITE_TOOLS:
                    path = args.get("Path")
                    pending.append(path if isinstance(path, str) and path else "")
                elif name not in ("run_command", *READ_TOOLS) and names_a_path(args):
                    problem = problem or f"it called {name!r}, a tool Maestro doesn't read, with a path"
                    pending.append(None)
                else:
                    pending.append(None)
        elif kind == "GENERIC" and pending:
            path = pending.pop(0)
            if path is None:
                continue
            if row.get("status") == "DONE":
                if not path:
                    problem = problem or "a write names no path"
                else:
                    found.add(path)
            elif row.get("status") not in ("ERROR",):
                problem = problem or f"a write's result is {row.get('status')!r}, so whether it wrote can't be told"
    if any(call is not None for call in pending):
        problem = problem or "a write's result never came, so whether it wrote can't be told"
    return found, problem


# A turn Escape cut short (live, PR 6, screens/26): this line under the newest turn's prompt, and Rex idle. Rex's idle
# alone means nothing (it follows any keypress, PR 4), so only this line says the turn was interrupted.
INTERRUPTED = re.compile(r"^\s*⎿\s+Interrupted · What should Antigravity CLI do instead\?\s*$")


def turn_interrupted(vt):
    """Whether the screen shows the Interrupted line under the newest turn's prompt (`> TEXT` in palette colour 4), before
    the input box. An Interrupted line under an older turn says nothing of the newest."""
    lines = vt_lines(vt)
    newest = None
    for index, cells in enumerate(lines):
        if cells and cells[0] == (PROMPT_MARK, TURN_PROMPT):
            newest = index
    if newest is None:
        return False
    return any(INTERRUPTED.match(line_text(cells)) for cells in lines[newest + 1:])


def interruption_shown(vt):
    """turn_interrupted, or an Interrupted line (cut short by a narrow pane too) on a screen whose newest prompt has scrolled
    away, so whose turn it ended can't be told: a reason never to call that turn an API error (#863)."""
    lines = vt_lines(vt)
    newest = max((index for index, cells in enumerate(lines) if cells and cells[0] == (PROMPT_MARK, TURN_PROMPT)), default=-1)
    return any(re.match(r"\s*⎿\s+Interrupted\b", line_text(cells)) for cells in lines[newest + 1:])


def tail_enough(rows):
    """A tail is enough to read an agy session's state when it holds a model call: agy writes one per call, with the model
    and the token counts on it, and a turn ends on one."""
    return any(reply_row(row) for row in rows)


REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.S)
SKILL_BLOCK = re.compile(r"<SKILL>The user has explicitly invoked the \(([^)\n]{1,128})\) skill")
SLASH_COMMAND = re.compile(r"/[A-Za-z][\w:-]*")  # a bare slash command, as agy writes /compact: a prompt with words after one is typed
# agy 1.5.25 expands whitespace-delimited commands even inside a bracketed paste (#919).
BARE_COMMAND = re.compile(r"(?<!\S)" + SLASH_COMMAND.pattern + r"(?!\S)")
BACKGROUND_STARTED = re.compile(r"Tool is running as a background task with task id: ([A-Za-z0-9-]{1,128}/task-[0-9]{1,9})")
BACKGROUND_SENDER = re.compile(r"^\[Message\] [^\n]*\bsender=([A-Za-z0-9-]{1,128}/task-[0-9]{1,9})\b", re.M)
BACKGROUND_CANCELLED = re.compile(r'Task "([A-Za-z0-9-]{1,128}/task-[0-9]{1,9})" cancelled')
# What a resume says (live, fixtures/agy/transcripts/a-turns-compact.jsonl): agy's own notice, from sender system. The same
# words in a task's message or a command's output are someone else's, and stop nothing.
# The body itself must be the notice, from its first character: never a line of it found further in (a task's output).
BACKGROUND_STOPPED = re.compile(r"\[Message\] timestamp=\S+ sender=system priority=\S+ content=\[Notice\] All your "
                                r"subagents and background tasks have been stopped due to server restart\b")
CONTEXT_AFTER_COMPACTION = "it was compacted since its last model call, so its context isn't known until the next one"
INJECTED = "was injected by a PreInvocation hook"


def user_request(content):
    """The prompt's own text: what's inside <USER_REQUEST>, without agy's <ADDITIONAL_METADATA>. A row without one is
    taken whole."""
    if not isinstance(content, str):
        return ""
    found = REQUEST.search(content)
    return found.group(1) if found else content


def system_body(content):
    """A SYSTEM_MESSAGE's own text, inside agy's <SYSTEM_MESSAGE> wrapper (its preamble names the tag too, so the last
    opening one is the wrapper's)."""
    text = content if isinstance(content, str) else ""
    start, end = text.rfind("<SYSTEM_MESSAGE>"), text.rfind("</SYSTEM_MESSAGE>")
    return text[start + len("<SYSTEM_MESSAGE>"):end].strip() if 0 <= start < end else text.strip()


def count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def new_digest():
    """The digest's keys, as maestro_cli's digest_rows has them for Claude, plus the model and effort agy records on every
    model call. What agy has no rows for (a branch, pull request links, background agents) stays empty."""
    return {
        "title": None, "branch": None, "cwds": [], "pr_links": [], "compacted_at": None, "last_row_at": None,
        "last_assistant": None, "last_user": None, "last_human": None, "turn_ended": False,
        "turn_ended_at": None, "pending_agents": None, "pending_tool": None, "open_jobs": [],
        "failed_jobs": [], "pending_queue": [], "refs": [], "entries": [], "bad_rows": 0, "pending_tools": [],
        "last_turn_id": None, "last_turn_at": None, "turns": [], "api_error": None, "api_error_unclosed": None,
        "first_row_at": None, "model": None, "effort": None, "model_id": None, "rules_rows": 0,
        "turn_open": False, "input_since_reply": False, "terminals": [], "background_tasks": [],
        "context_tokens": None, "context_problem": "no model call of its own shows a context size",
        "open_errors": None, "open_turn": None, "open_command": None,
    }


def digest_rows(rows, typed_source, item_refs, max_refs):
    """One pass over a transcript's tail, into the facts maestro_cli's digest_rows gives for a Claude transcript
    (docs/antigravity-reference.md, "Transcripts").

    - USER_INPUT is a prompt: its <USER_REQUEST>, attributed by typed_source (Maestro's rule for who typed it). One whose
      text is a slash command (/compact writes one) is a command, never typed text, and opens no turn of anyone's. A
      <SKILL> block in its metadata is a skill's text, a rules file, listed as an event.
    - PLANNER_RESPONSE is a model call: its reply, its tool calls, its model id (family and effort in one) and tokens.
      There's no turn-end row: a call with no tool calls ends the turn.
    - GENERIC is a tool's result; one that says it went to the background is a task that keeps running past the turn.
    - SYSTEM_MESSAGE from SYSTEM_SDK is a hook's injection (a rules file); from SYSTEM it's agy's own, and only a
      background task's end is read from it.
    - CHECKPOINT is /compact's summary: the session was compacted.

    A turn's id is the step index of the row that opened it, never a place in the tail, so it holds as the tail moves.
    typed_source(text) is Maestro's rule for who typed a prompt; item_refs(text) the refs it names, oldest first."""
    digest = new_digest()
    state = {"open": None, "user_since": False, "pending": [], "command": None, "woken": False, "closed": False,
             "error_streak": []}  # the error-only turns before the newest, newest last (PR 6's api_error)

    def settle_errors():
        """The open turn's end as far as errors go: one with only ERROR_MESSAGE rows after its prompt joins the streak,
        one with any model row of its own clears it."""
        turn = state["open"]
        if turn is None or "other" not in turn:
            return
        if turn["other"]:
            state["error_streak"] = []
        else:
            state["error_streak"].append(turn["id"])
    started, ended = {}, set()  # background tasks: task id -> when its result said it went to the background; those that ended

    def note_refs(text):
        for ref in item_refs(text or ""):
            if ref in digest["refs"]:
                digest["refs"].remove(ref)
            digest["refs"].append(ref)

    def close_turn(source, sender):
        if digest["turns"]:
            turn = digest["turns"][-1]
            turn["over"] = True
            if sender == "owner" and source in ("typed", "queued"):
                turn["seen_by_owner"] = True

    def take(row):
        kind, source = row.get("type"), row.get("source")
        step = row.get("step_index")
        step = step if isinstance(step, int) and not isinstance(step, bool) else None
        at = row.get("created_at") if isinstance(row.get("created_at"), str) else None
        if at:
            digest["last_row_at"] = at
            digest["first_row_at"] = digest["first_row_at"] or at
        content = row.get("content") if isinstance(row.get("content"), str) else ""
        if kind == "USER_INPUT":
            text = user_request(content).strip()
            skill = SKILL_BLOCK.search(content)
            if skill:
                digest["rules_rows"] += 1
                digest["entries"].append({"role": "event", "source": "rules file", "at": at,
                                          "text": f"rules file: the {skill.group(1)} skill's text"})
            if not text:
                return
            if SLASH_COMMAND.fullmatch(text) and not skill:
                # A slash command agy ran (/compact): the owner's, and nobody's prompt. It runs as a turn of its own with no
                # reply; its CHECKPOINT ends it.
                digest["entries"].append({"role": "user", "source": "command", "sender": "owner", "at": at, "text": text})
                digest["last_user"] = {"source": "command", "sender": "owner", "at": at, "text": text}
                digest["last_human"] = {"source": "command", "at": at, "text": text}
                state["command"] = text
                digest["turn_open"] = True
                return
            who, sender, text = typed_source(text)
            digest["entries"].append({"role": "user", "source": who, "sender": sender, "at": at, "text": text})
            close_turn(who, sender)
            note_refs(text)
            settle_errors()
            state["user_since"], state["command"], state["woken"] = True, None, False
            state["open"] = {"id": f"step-{step}" if step is not None else None, "other": False, "errors": [], "at": at}
            state["pending"] = []
            digest["turn_ended"], digest["turn_open"] = False, True
            digest["last_user"] = {"source": who, "sender": sender, "at": at, "text": text}
            if sender == "owner":
                digest["last_human"] = {"source": who, "at": at, "text": text}
        elif kind == "PLANNER_RESPONSE":
            if state["open"] is not None:
                state["open"]["other"] = True
            if isinstance(row.get("model"), str) and row["model"]:
                digest["model_id"] = row["model"]
                digest["model"], digest["effort"] = split_model(row["model"])
            tokens = (count(row.get("input_tokens")), count(row.get("cache_read_tokens")))
            if tokens[0] is not None:
                digest["context_tokens"], digest["context_problem"] = tokens[0] + (tokens[1] or 0), None
            else:
                digest["context_tokens"], digest["context_problem"] = None, "its last model call's usage isn't a count of tokens"
            if state["open"] is None and state["woken"]:
                # A turn nobody typed: agy starts the model again on its own when a background task ends, and the task's
                # message is in the rows read. It's a turn of its own, and its start is marked (turn_start), so `read`
                # and triage slice turns as the digest does.
                state["open"] = {"id": f"step-{step}" if step is not None else None}
                state["woken"] = False
                close_turn("wake", "system")
                digest["entries"].append({"role": "event", "source": "wake", "turn_start": True, "at": at,
                                          "text": "agy started a turn on its own"})
            elif state["open"] is None:
                # No start in the rows read: the tail began inside a turn (a big tool result before its reply, say). The
                # reply goes on that unseen turn, marked partial, as triage marks a turn whose start wasn't read.
                state["open"] = {"id": f"step-{step}" if step is not None else None, "partial": True}
            turn_id = state["open"]["id"]
            calls = row.get("tool_calls") or []
            if not isinstance(calls, list):
                raise TypeError("tool_calls isn't a list")
            text = content.strip()
            if text:
                digest["last_assistant"] = {"text": text, "at": at, "stop_reason": None,
                                            "id": f"step-{step}" if step is not None else None}
                digest["last_turn_id"], digest["last_turn_at"] = turn_id, at
                state["user_since"] = False
                note_refs(text)
                turns = digest["turns"]
                new_turn = not turns or turns[-1]["over"] or turns[-1]["id"] != turn_id
                if new_turn:
                    turns.append({"id": turn_id, "at": at, "text": "", "ended": False, "over": False, "seen_by_owner": False,
                                  "asks": {}, "api_error": None, "ok": True,
                                  **({"partial": True} if state["open"].get("partial") else {})})
                turn = turns[-1]
                turn.update(at=at, text="\n\n".join(part for part in (turn["text"], text) if part))
                entries = digest["entries"]
                if entries and entries[-1]["role"] == "assistant" and entries[-1].get("turn_id") == turn_id and not new_turn:
                    entries[-1]["text"] = "\n\n".join(part for part in (entries[-1]["text"], text) if part)
                    entries[-1]["at"] = at or entries[-1]["at"]
                else:
                    entries.append({"role": "assistant", "at": at, "text": text, "tools": [], "turn_id": turn_id})
            if calls:
                state["pending"] = []
                for index, call in enumerate(calls):
                    call = call if isinstance(call, dict) else {}
                    args = call.get("args") if isinstance(call.get("args"), dict) else {}
                    summary = args.get("toolSummary") or args.get("CommandLine") or json.dumps(args, sort_keys=True)[:160]
                    state["pending"].append({"id": f"step-{step}-{index}", "name": str(call.get("name") or "tool"),
                                             "summary": " ".join(str(summary).split())[:160], "ci": False, "since": at,
                                             "exact": None})
                digest["turn_ended"], digest["turn_open"] = False, True
            else:
                # The turn's last call: a reply with no tool calls ends it (no turn-end row; the Stop hook fires here).
                digest["turn_ended"], digest["turn_open"] = True, False
                digest["turn_ended_at"] = at
                if digest["turns"] and digest["turns"][-1]["id"] == turn_id:
                    digest["turns"][-1].update(ended=True)
                state["open"], state["pending"], state["command"], state["closed"] = None, [], None, True
                state["error_streak"] = []
        elif kind == "ERROR_MESSAGE":
            # A failed model call (live, PR 6: "API error (attempt N): …", one row per retry, status DONE, empty content).
            # It never ends the turn: agy retries, and gives up with Rex reading error.
            if state["open"] is not None:
                error = row.get("error") if isinstance(row.get("error"), str) else ""
                state["open"]["errors"].append({"text": " ".join(error.split())[:300], "at": at})
        elif kind == "GENERIC":
            if state["open"] is not None:
                state["open"]["other"] = True
            if state["pending"]:
                state["pending"].pop(0)
            found = BACKGROUND_STARTED.search(content)
            if found:
                started.setdefault(found.group(1), at)
            cancelled = BACKGROUND_CANCELLED.search(content)
            if cancelled:
                ended.add(cancelled.group(1))
        elif kind == "SYSTEM_MESSAGE":
            body = system_body(content)
            if source == "SYSTEM_SDK":
                # A hook's systemMessage (Maestro's rules, from PR 3): a rules file, never anyone's word.
                digest["rules_rows"] += 1
                first = next((line for line in body.splitlines() if line.strip() and INJECTED not in line), "")
                digest["entries"].append({"role": "event", "source": "rules file", "at": at,
                                          "text": "rules file: a hook's message" + (f": {first[:120]}" if first else "")})
            elif source == "SYSTEM" and BACKGROUND_STOPPED.match(body):
                ended.update(started)  # a resume stopped every one
            else:
                finished = BACKGROUND_SENDER.findall(body)
                for task in finished:
                    ended.add(task)
                if finished and state["open"] is None and state["closed"] and source == "SYSTEM":
                    # A background task's end, which agy answers with a turn of its own: only after a turn the rows read
                    # show closing. Before any, the message is inside a turn whose start wasn't read, and the reply
                    # goes on it.
                    state["woken"] = True
        elif kind == "CHECKPOINT":
            digest["compacted_at"] = at
            digest["entries"].append({"role": "event", "at": at, "text": "the session was compacted"})
            digest["context_tokens"], digest["context_problem"] = None, CONTEXT_AFTER_COMPACTION
            if state["command"] is not None:  # the /compact that asked for it is over, and had no reply
                state["command"] = None
                digest["turn_open"] = state["open"] is not None

    for row in rows:
        try:
            if isinstance(row, dict):
                take(row)
            else:
                digest["bad_rows"] += 1
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            digest["bad_rows"] += 1

    if state["user_since"]:
        digest["turn_ended"] = False
    turn = state["open"]
    digest["open_turn"] = turn["id"] if turn is not None and digest["turn_open"] else None
    digest["open_command"] = state["command"] if turn is None and digest["turn_open"] else None
    if turn is not None and "other" in turn and not turn["other"]:
        # The newest turn has nothing of the model's after its prompt: none, or only failed calls. With Rex reading error,
        # maestro_cli reads that as an API error (PR 6); while agy retries, Rex reads working and it stays working.
        last = turn["errors"][-1] if turn["errors"] else None
        digest["open_errors"] = {"turn": turn["id"], "attempts": len(turn["errors"]), "text": last["text"] if last else None,
                                 "at": (last or {}).get("at") or turn["at"], "streak": list(reversed(state["error_streak"]))}
    digest["input_since_reply"] = state["user_since"]
    digest["background_tasks"] = [{"task": task, "since": since} for task, since in started.items() if task not in ended]
    if state["pending"]:
        digest["pending_tools"] = list(state["pending"])
        digest["pending_tool"] = digest["pending_tools"][-1]
    digest["refs"] = digest["refs"][-max_refs:]
    return digest


def context_size(rows):
    """(tokens, window, problem): how full the context is after the newest model call, its input_tokens plus its
    cache_read_tokens. agy writes no window size, so window is None. A compaction since makes it stale, as Codex's is."""
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        if row.get("type") == "CHECKPOINT":
            return None, None, CONTEXT_AFTER_COMPACTION
        if reply_row(row):
            tokens, cached = count(row.get("input_tokens")), count(row.get("cache_read_tokens"))
            if tokens is None:
                return None, None, "its last model call's usage isn't a count of tokens"
            return tokens + (cached or 0), None, None
    return None, None, "no model call of its own shows a context size"


# ---------------------------------------------------------------------------
# The screen (agy-plan.md, "Typing into agy fails closed"; PR 4). maestro_cli captures an agy block with
# `rex capture --format=vt` and reads it here. Seen in the captures in tests/fixtures/agy/screens (agy 1.5.16, 80 columns):
#
# - The input box sits at the bottom between two full-width rules of `─` in palette colour 8 (gray), and a single footer
#   line comes under it: `? for shortcuts` (or nothing, or `esc to cancel` mid-turn) on the left, `MODE · MODEL · EFFORT`
#   on the right (omitted on a narrow block where both parts don't fit, e.g. 38 columns in screens/29). The box's first
#   line starts with `>` in palette colour 12 (blue).
# - Empty is `> ` and nothing, `>` alone, or `> ` and the gray placeholder (`Auto mode: edits & safe commands
#   auto-approved (shift+tab to cycle)`). Gray alone isn't empty: a draft taller than the box shows `> ↑ N more lines`
#   in the same gray. A draft is typed text in the default colour; a folded paste shows `[Pasted text #1 +41 lines]` or
#   `[Pasted text #1 2500 chars]`, appended to whatever draft was there.
# - A slash popup's rows come under the bottom rule, before the footer. A queued message shows `▸ … (alt+m to send
#   immediately)` right above the top rule, with the footer `Press up to edit queued messages`. One ctrl+c turns the
#   footer into `press ctrl+c again to exit`. The trust, approval and evaluator prompts replace the box.
#
# Anything that isn't exactly an empty box is held, a screen this reader has never seen included: ctrl+u deletes one line
# of a draft and Escape doesn't clear one (live), so Maestro never tries to clear a box.

VT_CSI = re.compile(r"\x1b\[([0-9;:?]*)([ -/]*[@-~])")
VT_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
VT_MAX_SKIP = 1000  # a cursor move wider than any screen is read as this many spaces
GRAY, BLUE = "5;8", "5;12"
RULE_CHAR = "─"
MIN_RULE = 20
PROMPT_MARK = ">"
PLACEHOLDER_TEXT = re.compile(r"[A-Z][A-Za-z -]{0,30} mode: [^\n]{1,120}\(shift\+tab to cycle\)")
FOOTER_LEFT_EMPTY = ("", "? for shortcuts", "esc to cancel")  # what an empty box's footer shows on the left
# Read only where the terminal draws a footer, never from arbitrary text above the composer.
MODEL_FOOTER = re.compile(r"(?:(?:auto|plan|accept-edits|default) [·•] )?([^·•]+?)"
                          r"\s*[·•]\s*([a-z]+)(?: [·•] [1-9][0-9]{0,2} task\(s\) [·•] /tasks)?", re.IGNORECASE)
ENTER_CONTROL = re.compile(r"^\s*press enter to (?:continue|confirm|approve)\b", re.IGNORECASE)
# Background tasks sit in a separate strip, marked by a bullet and timestamp.
TASK_LINE = re.compile(r"\s*● \[[0-9]{2}:[0-9]{2}:[0-9]{2}\] \S.*")
QUEUED_LINE = re.compile(r"^\s*▸ (.*?)\s*\(alt\+m to send immediately\)\s*$")
# agy omits "(alt+m to send immediately)" on narrow blocks (e.g. 38 cols) and on earlier items when multiple messages
# are queued (only the bottom-most queued line carries the hint, live in screens/32-midturn-two-queued.vt).
QUEUED_NARROW_LINE = re.compile(r"^\s*▸ (.+?)\s*$")
SENDING_LINE = re.compile(r"\s*⎿\s+Sending to agent(?:\.{3}|…)")
MIN_QUEUED_PREFIX = 12
FOLDED_PASTE = re.compile(r"^\[Pasted text #1 (?:\+([0-9]+) lines|([0-9]+) chars)\]$")
OVERFLOW_HEADER = re.compile(r"^↑ [0-9]+ more lines$")
# The startup banner's name line, in blue: a fresh box, or a /clear's. Wide panes draw the ASCII logo to its left (#892).
BANNER = re.compile(r"^[ \t▄▀█▌▐]*Antigravity CLI [0-9]+(?:\.[0-9]+)*\s*$")
TURN_PROMPT = "5;4"  # an earlier prompt, redrawn above the box as `> TEXT` in palette colour 4 (screens 03, 18, 19, live)
OVERLAY_REACH = 40
OVERLAYS = (
    ("trust", re.compile(r"^\s*Do you trust the contents of this project\?")),
    ("approval", re.compile(r"^\s*(?:Requesting permission for:|Run this command\?)")),
    ("exit", re.compile(r"press ctrl\+c again to exit")),
    ("queued", re.compile(r"\(alt\+m to send immediately\)|Press up to edit queued messages")),
    ("survey", re.compile(r"How's the CLI experience so far\?|\[1\] Good\s+\[2\] Fine\s+\[3\] Bad\s+\[0\] Skip")),
)
# #958 item 3: stricter match for auto-dismissing agy's feedback survey with `0`. The active overlay section (after
# stripping at most one normal footer line) must end with agy's exact survey heading + option bar (allowing narrow-pane
# line wraps, v65 f2), with no active approval/trust/question controls in the overlay section.
SURVEY_EXACT_TAIL = re.compile(
    r"How's the CLI experience so far\?(?:\s+Help us improve:)?\s+\[1\] Good\s+\[2\] Fine\s+\[3\] Bad\s+\[0\] Skip$"
)
SURVEY_CONTROL_CUE = re.compile(
    r"^\s*(?:Requesting permission for:|Run this command\?|Do you trust the contents of this project\?|"
    r"Accessing workspace:|(?:>\s+|  )1\.\s+(?:Yes|Allow|Approve)\b|↑/↓ Navigate|AskUserQuestion\b)",
    re.IGNORECASE,
)
OVERLAY_WORDS = {
    "trust": "the folder trust prompt",
    "approval": "an approval prompt, asking whether to run a command (Enter would approve it)",
    "exit": "its exit hint (one more ctrl+c ends agy)",
    "queued": "a queued message waiting to be sent, which the next Enter would join",
    "survey": "its feedback survey, where a typed digit answers it",
    "popup": "a slash popup under its input box, which Enter would pick from",
    "unknown": "a screen Maestro doesn't know",
}


def sgr(state, params):
    """One SGR sequence into state: fg is the foreground as text ("5;8" for a palette colour, "rgb", "3x" for the eight),
    None for the default. Anything else is ignored."""
    numbers = [int(part) if part.isdigit() else 0 for part in params.replace(":", ";").split(";")] or [0]
    index = 0
    while index < len(numbers):
        code = numbers[index]
        if code in (0, 39):
            state["fg"] = None
        elif 30 <= code <= 37 or 90 <= code <= 97:
            state["fg"] = str(code)
        elif code in (38, 48) and index + 1 < len(numbers):
            step = 2 if numbers[index + 1] == 5 else 4 if numbers[index + 1] == 2 else 0
            if code == 38:
                state["fg"] = f"5;{numbers[index + 2]}" if step == 2 and index + 2 < len(numbers) else "rgb"
            index += step
        index += 1


# agy under tmux (#863). Its saved colorScheme decides its colours: the default draws the palette Rex captures show, and
# the colour-blind set was captured live in each of the states below (tests/fixtures/agy/tmux, agy 1.5.22). A screen in any
# other shows no box Maestro knows, so it holds, and a launch is refused before it starts.
TMUX_COLOR_SCHEMES = (None, "terminal", "colorblind-friendly dark")
# agy's colorblind-friendly dark set in both forms tmux capture-pane -e emits: 256-colour palette and 24-bit RGB
# (truecolor, #885). Rules, gray text, blue, and the popup's and thought's text.
COLORBLIND = {
    "238": "8", "109": "8", "111": "12", "146": "7",
    "2;60;64;67": "8", "2;154;160;166": "8", "2;138;180;248": "12", "2;189;193;198": "7",
}
COLORBLIND_RULES = ("238", "2;60;64;67")
COLORBLIND_BLUES = ("111", "2;138;180;248")
TMUX_TOKEN = re.compile(r"\x1b\[([0-9;:]*)m|\x1b\[[0-9;:?]*[ -/]*[@-~]|\n|[^\x1b\n]+|\x1b")


def tmux_vt(text, colorblind=None):
    """A tmux pane's `capture-pane -e` in the colours a Rex VT capture has: 30-37 and 90-97 as palette colours, and the
    colour-blind set's (256-colour or 24-bit RGB, #885) mapped to the default's when the screen's rules are drawn in it.
    Its earlier prompts are the blue of the box's own `>`, told apart only by their bold (live). `colorblind` forces
    which mapping to apply (used when reading tmux scrollback, where tool output may hold a rule in another colour)."""
    tokens = [(found.group(0), found.group(1)) for found in TMUX_TOKEN.finditer(text if isinstance(text, str) else "")]

    def walk(use_colorblind):
        fg, bold, start, rules = None, False, True, set()
        for whole, params in tokens:
            if params is not None:
                parts, index = params.replace(":", ";").split(";"), 0
                while index < len(parts):
                    code = int(parts[index]) if parts[index].isdigit() else 0
                    if code == 0:
                        fg, bold = None, False
                    elif code in (1, 22):
                        bold = code == 1
                    elif code == 39:
                        fg = None
                    elif 30 <= code <= 37 or 90 <= code <= 97:
                        fg = str(code - 30 if code < 40 else code - 82)
                    elif code in (38, 48) and index + 1 < len(parts):
                        step = 2 if parts[index + 1] == "5" else 4 if parts[index + 1] == "2" else 0
                        if code == 38:
                            if step == 2 and index + 2 < len(parts):
                                fg = parts[index + 2]
                            elif step == 4 and index + 4 < len(parts) and all(
                                    part.isdigit() for part in parts[index + 2:index + 5]):
                                fg = f"2;{parts[index + 2]};{parts[index + 3]};{parts[index + 4]}"
                            else:
                                fg = "rgb"
                        index += step
                    index += 1
            elif whole == "\n":
                start = True
                yield "\n"
            elif whole[0] != "\x1b":
                if len(whole.strip()) >= MIN_RULE and set(whole.strip()) == {RULE_CHAR}:
                    rules.add(fg)
                color = fg
                if use_colorblind:
                    color = ("4" if start and bold and fg in COLORBLIND_BLUES and whole[0] == PROMPT_MARK
                             else COLORBLIND.get(fg, fg))
                if color is None:
                    yield "\x1b[0m"
                elif color == "rgb" or color.startswith("2;"):
                    yield "\x1b[38;2;0;0;0m"
                else:
                    yield f"\x1b[38;5;{color}m"
                yield whole
                start = False
        yield rules

    if colorblind is not None:
        return "".join(list(walk(bool(colorblind)))[:-1])
    *plain_text, rules = walk(False)
    # The box's rules are drawn in one colour. Both sets' on one screen (an agent's output can hold a rule of its own) is
    # no set Maestro can name: read in the default's, where the colour-blind box isn't one, so it holds.
    colorblind_rules = rules & set(COLORBLIND_RULES)
    return "".join(list(walk(True))[:-1] if len(colorblind_rules) == 1 and "8" not in rules else plain_text)


def screen_state(found):
    """agy's state from its screen, for a tmux pane, where no program_status says it (#863): blocked under the trust or
    approval prompt, survey under a verified dismissible feedback survey (#958), working under `esc to cancel` or a
    queued message, idle under `? for shortcuts`, "typed" for a box whose typed text, spaces (#892), or popup hides
    which, and None for anything else, which no guard passes."""
    overlay, box = found.get("overlay"), found.get("box")
    if overlay in ("trust", "approval"):
        return "blocked"
    if box is None and found.get("dismissible_survey"):
        return "survey"
    if box is None or overlay not in (None, "queued", "popup"):
        return None
    if overlay == "queued":
        return "working"
    if overlay == "popup":
        return "typed"
    left = footer_left(box["below"])
    if left == "esc to cancel":
        return "working"
    if left == "? for shortcuts":
        return "idle"
    return "typed" if box["draft"] or box["empty"] else None


def vt_lines(vt):
    """rex capture --format=vt into a list of lines, each a list of (char, fg) cells. A cursor move right is spaces in the
    current colour; any other control is dropped."""
    text = VT_OSC.sub("", vt if isinstance(vt, str) else "")
    state = {"fg": None}
    lines, cells, index = [], [], 0
    while index < len(text):
        char = text[index]
        if char == "\x1b":
            found = VT_CSI.match(text, index)
            if found is None:
                index += 2
                continue
            params, final = found.group(1), found.group(2)
            if final == "m":
                sgr(state, params)
            elif final == "C":
                count = int(params) if params.isdigit() else 1
                cells.extend((" ", state["fg"]) for _ in range(min(max(count, 1), VT_MAX_SKIP)))
            index = found.end()
            continue
        if char == "\n":
            lines.append(cells)
            cells = []
        elif char >= " " and char != "\x7f":
            cells.append((char, state["fg"]))
        index += 1
    lines.append(cells)
    return lines


def line_text(cells):
    return "".join(char for char, _fg in cells)


def is_rule(cells):
    text = line_text(cells).rstrip()
    return len(text) >= MIN_RULE and set(text) == {RULE_CHAR} and all(fg == GRAY for char, fg in cells if char == RULE_CHAR)


def is_gray_line(cells):
    visible = [fg for char, fg in cells if char.strip()]
    return bool(visible) and all(fg == GRAY for fg in visible)


APPROVAL_REQUEST = re.compile(r"^Requesting permission for:\s*$")
APPROVAL_QUESTION = re.compile(r"^Run this command\?\s*$")
APPROVAL_OPTION_1 = re.compile(r"^(?:>\s+|  )1\.\s+(?:Yes|Allow)\b")
APPROVAL_CONTROLS = re.compile(r"^(?:\s*↑/↓ Navigate|esc to cancel\b)")
APPROVAL_REASON = re.compile(r"^Reason:\s*")
TRUST_WORKSPACE = re.compile(r"^\s*Accessing workspace:\s*$")
TRUST_QUESTION = re.compile(r"^\s*Do you trust the contents of this project\?\s*$")


def plain_rule(text):
    stripped = text.rstrip()
    return len(stripped) >= MIN_RULE and set(stripped) == {RULE_CHAR}


def overlay_section(texts, end, bottom):
    """The screen lines belonging to an overlay: everything after its header rule, or the last OVERLAY_REACH lines."""
    if bottom is not None:
        return texts[bottom + 1:end]
    rule = next((i for i in range(end - 1, -1, -1) if plain_rule(texts[i])), None)
    if rule is not None:
        return texts[rule + 1:end]
    return texts[max(0, end - OVERLAY_REACH):end]


def approval_end(section, req):
    """Index in section where agy's approval controls start below req, searched from the bottom so command content
    (such as numbered heredoc lines) cannot truncate the command. None if no approval controls are visible."""
    opt1 = next((i for i in range(len(section) - 1, req, -1) if APPROVAL_OPTION_1.match(section[i])), None)
    if opt1 is not None:
        prev = next((i for i in range(opt1 - 1, req, -1) if section[i].strip()), None)
        return prev if prev is not None and APPROVAL_QUESTION.match(section[prev]) else opt1
    question = next((i for i in range(len(section) - 1, req, -1) if APPROVAL_QUESTION.match(section[i])), None)
    if question is not None:
        return question
    return next((i for i in range(len(section) - 1, req, -1) if APPROVAL_CONTROLS.match(section[i])), None)


def blocked_prompt_groups(overlay, section):
    """Line groups for a recognised blocked overlay as (raw_lines, joiner) pairs: joiner None keeps each line separate,
    else joins the lines after cross-line redaction. Empty list when unrecognised."""
    if overlay == "approval":
        req = next((i for i, line in enumerate(section) if APPROVAL_REQUEST.match(line)), None)
        if req is None:
            return []
        end = approval_end(section, req)
        if end is None:
            return []
        command = [line.strip() for line in section[req + 1:end] if line.strip()]
        if not command:
            return []
        reason_at = next((i for i, line in enumerate(section[:req]) if APPROVAL_REASON.match(line)), None)
        reason_parts = []
        if reason_at is not None:
            for line in section[reason_at:req]:
                if not line.strip():
                    if reason_parts:
                        break
                    continue
                reason_parts.append(line.strip())
        groups = [(command, None)]
        if reason_parts:
            groups.append((reason_parts, " "))
        return groups
    if overlay == "trust":
        ask = next((i for i, line in enumerate(section) if TRUST_QUESTION.match(line)), None)
        if ask is None:
            return []
        ws_at = next((i for i, line in enumerate(section[:ask]) if TRUST_WORKSPACE.match(line)), None)
        ws_lines = [line.strip() for line in section[ws_at + 1:ask] if line.strip()] if ws_at is not None else []
        groups = [([section[ask].strip()], None)]
        if ws_lines:
            groups.append((ws_lines, ""))
        return groups
    return []


def join_prompt_groups(groups):
    show = []
    for lines, joiner in groups:
        if joiner is None:
            show.extend(lines)
        elif lines:
            show.append(joiner.join(lines))
    return show


def footer_left(below):
    return below[-1].strip().partition("  ")[0] if below else ""


def read_screen(vt, *, known_model=None):
    """{"box": the input box or None, "overlay": None or what holds it, "reason", "prompt": show lines for a blocked
    overlay, "prompt_groups": raw line groups before joining}. The box, when there's one, is
    {"agent", "empty", "draft", "content", "shown", "columns", "rows", "above", "below"}: empty when it's exactly an
    empty box (box_before_typing), draft the words for what's in it otherwise. Exactly one of box and overlay is set,
    except for a box under a queued message or the exit hint, where both are (the box is there, and the write holds)."""
    lines = vt_lines(vt)
    texts = [line_text(cells).rstrip() for cells in lines]
    end = len(lines)
    while end and not texts[end - 1].strip():
        end -= 1
    tail = [text for text in texts[:end] if text.strip()][-OVERLAY_REACH:]
    bottom = next((i for i in range(end - 1, -1, -1) if is_rule(lines[i])), None)
    top = next((i for i in range(bottom - 1, -1, -1) if is_rule(lines[i])), None) if bottom is not None else None
    tasks = []
    if top is not None and top + 1 < bottom and all(TASK_LINE.fullmatch(texts[i]) for i in range(top + 1, bottom)):
        # The task strip: the box is between the two rules above it, and the footer stays the one under it.
        tasks = texts[top + 1:bottom]
        footer_rule, bottom = bottom, top
        top = next((i for i in range(bottom - 1, -1, -1) if is_rule(lines[i])), None)
        if top is not None and len(texts[footer_rule]) != len(texts[bottom]):
            top = None
    else:
        footer_rule = bottom
    if bottom is None or top is None or len(texts[top]) != len(texts[bottom]):
        overlay = named_overlay(tail)
        section = overlay_section(texts, end, bottom)
        groups = blocked_prompt_groups(overlay, section)
        return {"box": None, "overlay": overlay, "reason": "no input box between two rules",
                "prompt": join_prompt_groups(groups), "prompt_groups": groups,
                "dismissible_survey": is_dismissible_survey(section, overlay, known_model)}
    below = [text for text in texts[footer_rule + 1:end] if text.strip()]
    box_lines = lines[top + 1:bottom]
    first = box_lines[0] if box_lines else []
    if not first or first[0] != (PROMPT_MARK, BLUE) or (len(first) > 1 and first[1][0] != " "):
        overlay = named_overlay(tail)
        section = overlay_section(texts, end, bottom)
        groups = blocked_prompt_groups(overlay, section)
        return {"box": None, "overlay": overlay, "reason": "the line under the rule isn't agy's `>` prompt",
                "prompt": join_prompt_groups(groups), "prompt_groups": groups,
                "dismissible_survey": is_dismissible_survey(section, overlay, known_model)}
    colored = []  # (char, fg) after `> `, its lines joined with a "\n" cell and trailing spaces dropped
    for offset, cells in enumerate(box_lines):
        cells = list(cells[2:])
        while cells and cells[-1][0] == " ":
            cells.pop()
        if offset:
            colored.append(("\n", None))
        colored.extend(cells)
    above_start = max(0, top - OVERLAY_REACH)
    above_lines = lines[above_start:top]
    above = [text for text in texts[above_start:top]]
    # content is the (char, styled, dim) cells maestro_cli reads every adapter's box by, gray as dim; fg keeps the colours.
    box = {"agent": KIND, "content": [(char, fg is not None, fg == GRAY) for char, fg in colored],
           "fg": [fg for _char, fg in colored], "shown": [line_text(cells).rstrip() for cells in box_lines],
           "columns": len(texts[top]), "rows": len(texts), "above": above, "below": below, "tasks": tasks,
           "queued": []}
    box["draft"] = draft_words(box_lines, colored)
    box["history"] = screen_history(lines[:top])
    overlay, reason = None, None
    if len(below) > 1 and any(char == "/" and fg != GRAY for char, fg in colored):
        overlay, reason = "popup", "a slash popup is open under the input box"
    elif any(OVERLAYS[2][1].search(line) for line in below):
        overlay, reason = "exit", "the footer says one more ctrl+c ends agy"
    elif any(OVERLAYS[3][1].search(line) for line in below):
        overlay, reason = "queued", "the footer says a queued message is waiting"
    elif any(ENTER_CONTROL.match(line) for line in below):
        overlay, reason = "unknown", "an Enter confirmation is shown below the input box"
    if overlay is None and above and QUEUED_LINE.match(above[-1]):
        overlay, reason = "queued", "a queued message waits right above the input box"
    if (overlay in (None, "queued") and len(above) >= 2 and SENDING_LINE.fullmatch(above[-1])
            and QUEUED_NARROW_LINE.fullmatch(above[-2]) and is_gray_line(above_lines[-2])):
        overlay, reason = "queued", "a queued message is being sent to the agent"
        above, above_lines = above[:-1], above_lines[:-1]
    queued = []
    for text, cells in zip(reversed(above), reversed(above_lines)):
        if QUEUED_LINE.match(text) or (overlay == "queued" and QUEUED_NARROW_LINE.match(text) and is_gray_line(cells)):
            queued.append(text)
        else:
            break
    queued.reverse()
    box["queued"] = queued
    box["empty"] = overlay is None and box["draft"] is None
    left_footer = footer_left(below)
    box["foreground_idle"] = overlay is None and left_footer == "? for shortcuts"
    box["foreground_inconclusive"] = (
        overlay == "popup"
        or (overlay is None and box["draft"] is not None
            and left_footer not in ("? for shortcuts", "esc to cancel"))
    )
    box["idle_prompt"] = (box["empty"] and not tasks and left_footer != "esc to cancel"
                          and not (below and below[-1].endswith(" · /tasks")))
    box["slash_result"] = slash_result(above_lines) if box["idle_prompt"] else None
    return {"box": box, "overlay": overlay, "reason": reason or box["draft"], "prompt": [], "prompt_groups": [],
            "dismissible_survey": False}


def slash_echo(cells):
    if cells and cells[0] == (">", TURN_PROMPT):
        return SLASH_COMMAND.fullmatch(line_text(cells)[1:].strip())
    return None


def slash_result(lines):
    visible = [cells for cells in lines if line_text(cells).strip()]
    if len(visible) < 2 or not (echo := slash_echo(visible[-2])):
        return None
    result = visible[-1]
    marker = next((i for i, (char, _fg) in enumerate(result) if not char.isspace()), None)
    if marker is None or result[marker] != ("⎿", TURN_PROMPT):
        return None
    body = result[marker + 1:]
    text = line_text(body).strip()
    if text == f"Exited {echo[0]} command" and all(fg == "5;7" for char, fg in body if char.strip()):
        return "exit"
    return "result" if text else None


def screen_history(lines):
    """What the screen shows above the box, for telling a /clear (live, PR 4): "turns" when a turn is drawn there after
    agy's banner, or with no banner left on screen (an earlier prompt in colour 4, or a turn's rule); "cleared" when the
    banner is there with no turn between it and the box, as after /clear (screens/20) or at a fresh start; "unknown" when
    the screen shows neither. A resumed process redraws its turns below the banner (screens/19), so it reads "turns"."""
    banner = None
    for index, cells in enumerate(lines):
        text = line_text(cells)
        if BANNER.match(text):
            start = text.index("Antigravity CLI")
            if all(fg == "5;12" for char, fg in cells[start:] if char.strip()):
                banner = index
    after = lines[banner + 1:] if banner is not None else lines
    turns = any((cells and cells[0] == (">", TURN_PROMPT) and not slash_echo(cells)) or is_rule(cells) for cells in after)
    if turns:
        return "turns"
    return "cleared" if banner is not None else "unknown"


def draft_words(box_lines, content):
    """Why the box isn't empty, or None: a second line, typed text, a folded paste, an overflowing draft, or gray text
    that isn't agy's placeholder."""
    if len(box_lines) != 1:
        return "the input box holds more than one line, perhaps the owner's draft"
    gray = "".join(char for char, fg in content if fg == GRAY).strip()
    typed = "".join(char for char, fg in content if fg != GRAY).strip()
    if "[Pasted text #" in typed:
        return "the input box holds a folded paste agy shows only as [Pasted text #N …], perhaps the owner's draft"
    if typed:
        return "the input box holds typed text, perhaps the owner's half-typed draft"
    if gray and not PLACEHOLDER_TEXT.fullmatch(gray):
        return f"the input box shows gray text that isn't agy's placeholder ({gray[:40]!r}), such as a draft's overflow"
    return None


def named_overlay(tail):
    for kind, pattern in OVERLAYS:
        if any(pattern.search(text) for text in tail):
            return kind
    return "unknown"


def model_footer(line):
    """(display name, effort) from a full footer, or None when no model pair is drawn."""
    left, _gap, right = line.strip().partition("  ")
    match = MODEL_FOOTER.fullmatch(right.strip() if right else left)
    return (match[1].strip(), match[2].lower()) if match else None


def is_dismissible_survey(section, overlay, known_model):
    """Match the exact survey with at most one ordinary footer underneath."""
    if overlay != "survey":
        return False
    visible = [text for text in section if text.strip()]
    if not visible or any(SURVEY_CONTROL_CUE.search(text) for text in visible):
        return False
    footer = visible[-1].strip()
    left, _gap, right = footer.partition("  ")
    pair = model_footer(footer)
    normal_footer = footer in FOOTER_LEFT_EMPTY or (
        (not right or left in FOOTER_LEFT_EMPTY) and pair and pair[1] in EFFORTS
        and known_model and known_model(pair[0]))
    body = visible[:-1] if normal_footer else visible
    if not body:
        return False
    joined = " ".join(line.strip() for line in body[-4:])
    return bool(SURVEY_EXACT_TAIL.search(joined))


def overlay_problem(overlay, reason=None):
    """A hold's words for a screen that isn't an empty box."""
    words = OVERLAY_WORDS.get(overlay, OVERLAY_WORDS["unknown"])
    return f"agy shows {words}" + (f" ({reason})" if reason and overlay == "unknown" else "")


def box_before_typing(box):
    """None for exactly an empty box with nothing over it (read_screen's empty), else why the write holds."""
    if box.get("overlay"):
        return overlay_problem(box["overlay"], box.get("reason"))
    return None if box.get("empty") else (box.get("draft") or "the input box isn't empty")


def queued_matches(found, text, allow_truncated=True, min_prefix=None):
    """The queued line above agy's box that matches text, or None. Only when read_screen saw agy's box with the queued
    overlay; matches the whole flattened text, or (when allow_truncated is true) the first line or an ellipsis-truncated
    prefix of at least min_prefix chars (defaulting to min(MIN_QUEUED_PREFIX, len(first))), with or without "(alt+m to
    send immediately)" (omitted on narrow screens and on earlier items in a multi-item queue)."""
    box = (found or {}).get("box")
    if not box or found.get("overlay") != "queued" or not isinstance(text, str) or not text.strip():
        return None
    flat = " ".join(text.split())
    first = " ".join((text.splitlines() or [""])[0].split())
    need = min(MIN_QUEUED_PREFIX, len(first)) if min_prefix is None else min_prefix
    for line in box.get("queued") or ():
        match = QUEUED_LINE.match(line) or QUEUED_NARROW_LINE.match(line)
        if not match:
            continue
        shown = " ".join(match.group(1).split())
        if not shown:
            continue
        if shown == flat:
            return line
        if not allow_truncated:
            continue
        if shown == first and len(shown) >= need:
            return line
        for ellipsis in ("...", "…"):
            if shown.endswith(ellipsis):
                head = shown[:-len(ellipsis)].rstrip()
                if len(head) >= need and len(head) < len(flat) and flat.startswith(head):
                    return line
    return None


def box_has_text(found, text, allow_folded=True):
    """Whether agy's input box holds text as an unsent draft: exact match ignoring soft-wrap whitespace, an overflowed
    box whose visible bottom lines match text's tail, or (when allow_folded is true, under the target lock right after
    a guarded paste) a folded paste (#1) whose line or char count fits text."""
    box = (found or {}).get("box")
    if not box or not isinstance(text, str) or not text.strip():
        return False
    overlay = found.get("overlay")
    if overlay is not None:
        return False
    typed = "".join(char for char, _styled, dim in box["content"] if not dim)
    gray = "".join(char for char, _styled, dim in box["content"] if dim).strip()
    compact_box = "".join(typed.split())
    compact_text = "".join(text.split())
    if not compact_box or not compact_text:
        return False
    if compact_box == compact_text:
        return True
    if OVERFLOW_HEADER.fullmatch(gray) and len(compact_box) >= min(MIN_QUEUED_PREFIX, len(compact_text)):
        if compact_text.endswith(compact_box):
            return True
    if not allow_folded:
        return False
    folded = FOLDED_PASTE.fullmatch(typed.strip())
    if folded:
        lines, chars = folded.group(1), folded.group(2)
        if lines is not None and len(text.splitlines()) > 1 and abs(int(lines) - len(text.splitlines())) <= 1:
            return True
        if chars is not None and int(chars) == len(text):
            return True
    return False


def plain(box):
    return "".join(cell[0] for cell in box["content"])


RENAME_COMMAND = "/rename "


def name_box_problem(box, text):
    """After typing /rename NAME: the box holds exactly that line, the /rename token in agy's blue and the name in the
    default colour, one line, and nothing over it (seen live, screens/03-rename-typed.vt: no popup once the name
    follows)."""
    if box.get("overlay"):
        return overlay_problem(box["overlay"], box.get("reason"))
    if "\n" in plain(box) or plain(box) != text:
        return "the input box doesn't show exactly the /rename line. A draft may have joined it"
    command = RENAME_COMMAND.rstrip()
    cells = list(zip(plain(box), box.get("fg") or []))
    if len(cells) != len(plain(box)) or any(fg != BLUE for char, fg in cells[:len(command)]) or any(
            fg is not None for char, fg in cells[len(command):] if char != " "):
        return "the /rename line in the input box isn't drawn as agy draws one typed, so something else is there"
    return None


# Tidy (PR 6): /compact and /clear each typed, then Enter on agy's slash popup, whose highlighted row is `> /COMMAND  …`
# in blue (screens/04, live), and the one line after Maestro's /clear, typed into an empty box with no popup.
POPUP_HELP = re.compile(r"^\s*↑/↓ Navigate")


def menu_block(box):
    """What sits under the box: the popup's rows, its help line and the footer, as read."""
    return list(box.get("below") or [])


def tidy_box_problem(box, command):
    """Why Enter can't go now, or None. A slash command: the box holds exactly it, the popup is open under it with its
    first row, the highlighted one, naming exactly that command, and no other row highlighted. The line after a clear:
    the box holds exactly it, with nothing over it and no popup."""
    text = plain(box)
    if not command.startswith("/"):
        # The line after a clear: exactly it, or the same words wrapped across the box's rows on a narrow block.
        if text != command and " ".join(text.split()) != " ".join(command.split()):
            return f"the input box doesn't show exactly {command!r}"
        return overlay_problem(box["overlay"], box.get("reason")) if box.get("overlay") else None
    if "\n" in text or text != command:
        return f"the input box doesn't show exactly {command!r}"
    if box.get("overlay") != "popup":
        return f"agy's slash popup isn't open under {command}, so Enter wouldn't pick it"
    rows = []
    for line in menu_block(box):
        if POPUP_HELP.match(line):
            break
        rows.append(line)
    if not rows or not re.match(rf"^> {re.escape(command)}(?:\s{{2}}|$)", rows[0]):
        return f"the popup's highlighted row isn't {command}"
    if any(row.lstrip().startswith(">") for row in rows[1:]):
        return "more than one popup row reads as highlighted"
    return None


def footer_shells(box):
    """Whether the screen shows a background task running: the task strip under the box (screens/21 and 22, live)."""
    return bool(box.get("tasks"))


# ---------------------------------------------------------------------------
# Delivery (PR 4): what maestro_cli's relay and notify read back from the transcript after a paste. Seen live: a paste
# and its Enter into an idle session is a USER_INPUT row whose <USER_REQUEST> body is exactly the pasted text (a 41-line,
# 2,861-byte one included, folded on screen); into a working session, agy queues it and writes its row when it runs, as
# a turn of its own.

def prompt_row(row):
    """(text, step id, at) for a prompt agy took as typed: a USER_INPUT row's <USER_REQUEST> body, or None."""
    if not isinstance(row, dict) or row.get("type") != "USER_INPUT":
        return None
    content = row.get("content")
    if not isinstance(content, str) or "<USER_REQUEST>" not in content:
        return None
    step = row.get("step_index")
    return (user_request(content), f"step-{step}" if isinstance(step, int) and not isinstance(step, bool) else None,
            row.get("created_at") if isinstance(row.get("created_at"), str) else None)


def response_of(row):
    """(words, tool) for the agent's first doing after a prompt: a model call's reply, or the tool it called. None for any
    other row."""
    if not reply_row(row):
        return None
    text = row.get("content").strip() if isinstance(row.get("content"), str) else ""
    if text:
        return text, None
    calls = row.get("tool_calls") if isinstance(row.get("tool_calls"), list) else []
    names = [call.get("name") for call in calls if isinstance(call, dict) and isinstance(call.get("name"), str)]
    return (None, names[0]) if names else None


# ---------------------------------------------------------------------------
# Token usage extraction (#614): PLANNER_RESPONSE rows carry disjoint input_tokens and cache_read_tokens plus
# output_tokens, keyed by step_index. agy emits no cache_write_tokens or separate reasoning_tokens (both None).

COMPACT_TRANSCRIPT_PARTS = (".system_generated", "logs", "transcript.jsonl")


def token_transcript(session_id):
    """Prefer the smaller compact transcript.jsonl (identical PLANNER_RESPONSE token fields), else transcript_full.jsonl."""
    if not isinstance(session_id, str) or not SAFE_ID.fullmatch(session_id):
        return None
    compact = os.path.join(agy_home(), "brain", session_id, *COMPACT_TRANSCRIPT_PARTS)
    if os.path.isfile(compact):
        return compact
    return find_transcript(session_id)


def parse_token_rows(lines, state=None):
    """(records, next_state) for agy/Gemini JSONL lines."""
    prev_state = state if isinstance(state, dict) else {}
    max_step = count(prev_state.get("max_step"))

    records = []
    for raw in lines:
        if isinstance(raw, bytes):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
        if not isinstance(raw, str) or "PLANNER_RESPONSE" not in raw:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("type") != "PLANNER_RESPONSE":
            continue
        step = count(row.get("step_index"))
        if step is not None and max_step is not None and step <= max_step:
            continue
        in_tok = count(row.get("input_tokens"))
        out_tok = count(row.get("output_tokens"))
        if in_tok is None or out_tok is None:
            continue
        cr_raw = row.get("cache_read_tokens")
        cr_tok = 0 if cr_raw is None else count(cr_raw)
        if cr_tok is None:
            continue
        if step is not None:
            max_step = step if max_step is None else max(max_step, step)
        model = row.get("model") if isinstance(row.get("model"), str) and row["model"].strip() else "gemini"
        at = row.get("created_at") if isinstance(row.get("created_at"), str) and row["created_at"].strip() else None
        records.append({
            "at": at, "model": model, "calls": 1,
            "input_tokens": in_tok, "cache_write_tokens": None,
            "cache_read_tokens": cr_tok, "output_tokens": out_tok, "reasoning_tokens": None,
        })

    return records, {"max_step": max_step}
