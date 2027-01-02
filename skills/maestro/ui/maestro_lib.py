"""Shared helpers imported directly from maestro_cli, and the paths the UI shares with it (#1200 PR 6).

One coherent version of maestro_cli is imported normally per server lifetime. Required helpers fail closed
(raising BorrowMissing) if missing so Send and chat redaction never degrade to raw text. Optional helpers
(attachments, Codex receipts, timing, ride outcomes) return None/False when absent without gating startup or Send.
"""

import contextlib
import json
import os
import re
import stat
import sys

UI_DIR = os.path.dirname(os.path.realpath(__file__))
SKILL_DIR = os.path.dirname(UI_DIR)
BIN_DIR = os.path.join(SKILL_DIR, "bin")
RELEASE_DIR = os.path.normpath(os.path.join(UI_DIR, "..", "..", "..", "release"))
for _dir in (RELEASE_DIR, BIN_DIR):
    if _dir in sys.path:
        sys.path.remove(_dir)
    sys.path.insert(0, _dir)

import maestro_cli  # noqa: E402
from train_lib import maestro_state, project as train_project, running as train_running  # noqa: E402

_REQUIRED_SEND = (
    "input_box", "box_before_typing", "unwrap_paste", "paste_arg", "PASTE_START", "PASTE_END",
    "MAX_RELAY_CHARS", "clean", "command_of", "sgr_input_box", "delivery_gate",
)
_REQUIRED_CHAT = ("clean", "command_of")
_OPTIONAL_ATTACHMENTS = ("attachment_path", "detect_type")

# The exact shape a Rex paste lands in, seen live (Claude Code 2.1.319): two new lines, the opening tag, the text, the
# closing tag with the same id, one new line. Only a row of exactly this shape (or QUEUED_PASTE, below) is unwrapped;
# anything else is its own text.
LIVE_PASTE = re.compile(r'\n\n<pasted_content id="([^"<>\n]{1,64})">\n([\s\S]*)\n</pasted_content id="\1">\n')
# #534: a paste that arrives mid-turn lands as a queued_command attachment with the same wrapper and nothing around it,
# seen live (Claude Code 2.1.332), or, once it becomes its own turn, as a user row with promptSource queued in that
# shape (2.1.340, #1038). Unwrapped for those only; a typed user row in this shape is its own text.
QUEUED_PASTE = re.compile(r'<pasted_content id="([^"<>\n]{1,64})">\n([\s\S]*)\n</pasted_content id="\1">')
# #884: horizontal spaces that can sit unseen in Claude Code's input box (CLAUDE.box_before_typing) and ride outside a paste.
BOX_SPACES = " \t\xa0"


class BorrowMissing(Exception):
    """A required shared helper is missing from maestro_cli. Send and chat redaction fail closed on it."""

    def __init__(self, name, detail=None):
        self.name = name
        super().__init__(f"bin/maestro changed: {name}" + (f" ({detail})" if detail else ""))


def _req(name):
    value = getattr(maestro_cli, name, None)
    if value is None:
        raise BorrowMissing(name)
    return value


def _opt(name):
    value = getattr(maestro_cli, name, None)
    return value if callable(value) else None


def timing_run(path):
    """maestro_cli's timing_run for path, or a block that times nothing (path None, or no such name). Its value is the
    run, a dict either way: set its "exit" to say how it ended."""
    fn = _opt("timing_run") if path else None
    if fn is None:
        return contextlib.nullcontext({})
    try:
        found = fn(path)
    except Exception:
        return contextlib.nullcontext({})
    return found if found is not None else contextlib.nullcontext({})


def timing_step(name):
    """maestro_cli's timing_step: a step of the run open on this thread, or a block that times nothing."""
    fn = _opt("timing_step")
    if fn is None:
        return contextlib.nullcontext()
    try:
        found = fn(name)
    except Exception:
        return contextlib.nullcontext()
    return found if found is not None else contextlib.nullcontext()


def attachments_available():
    """True when maestro_cli has the attachment helpers the UI needs."""
    return all(_opt(name) is not None for name in _OPTIONAL_ATTACHMENTS)


def attachment_path(attachment_id):
    """maestro_cli's attachment_path: the absolute store path for an id an index row holds, else None."""
    found = _opt("attachment_path")
    return found(attachment_id) if found else None


def detect_type(head):
    """maestro_cli's detect_type: the extension a file's first bytes say, or None."""
    found = _opt("detect_type")
    return found(head) if found else None


def _first_missing(names):
    for name in names:
        try:
            _req(name)
        except BorrowMissing as missing:
            return missing
    return None


def delivery_gate():
    return _req("delivery_gate")()


def take_target_lock(session_id, block_id):
    return _req("take_target_lock")(session_id, block_id)


def drop_relay_lock(fd):
    return _req("drop_relay_lock")(fd)


def registration_path():
    return _req("registration_path")()


def read_registration():
    return _req("read_registration")()


def html_text(screen):
    """A Rex html capture as plain lines, columns kept (bin/maestro's ScreenParser), for the picker readers (#1476)."""
    parser = _req("ScreenParser")()
    parser.feed(screen or "")
    parser.close()
    return "\n".join("".join(char for char, _styled, _dim in line) for line in parser.lines)


def sgr_text(screen):
    """A tmux SGR capture as plain lines, columns kept."""
    codex = _req("CODEX")
    return "\n".join(codex.line_text(line) for line in codex.vt_lines(screen or ""))


def claude_model_picker(screen, model):
    """bin/maestro's reader of Claude Code's /model picker: {"items", "current", "target"} or None (#1476)."""
    return _req("claude_model_picker")(screen, model)


def claude_effort_picker(screen, effort):
    """bin/maestro's reader of Claude Code's /effort slider: {"levels", "current", "target"} or None."""
    return _req("claude_effort_picker")(screen, effort)


def claude_screen_pair(screen):
    """(model, effort, header line) from Claude Code's header, as `set` reads it to confirm a pick."""
    return _req("claude_screen_pair")(screen)


def trakker_session_problem(pair):
    """Why pair can't be Trakker's model and effort (#1476), or None: the page's setting's own check."""
    from maestro_core import writes
    return writes.trakker_session_problem(maestro_cli, pair)


def trakker_session(project_name):
    """(the project's Trakker {"model", "effort"}, problem), its saved pair or the default (#1476)."""
    from maestro_core import writes
    view = writes.trakker_session_view(maestro_cli, project_name)
    if view is None:
        return None, "the project's project.json can't be read, so Trakker's model and effort aren't known"
    return {"model": view["model"], "effort": view["effort"]}, None


def trakker_shown():
    """How the page shows this project's Trakker (#936): the name the owner knows it by and, when that's one they chose, its
    emoji, picture and pronouns from the pack, or the car. Trakker when the settings can't be read, so the page still draws."""
    try:
        name = maestro_cli.chosen_name()
        if not name:
            return {"name": maestro_cli.coordinator_name()}
        entry = maestro_cli.name_entry(pack_profiles(names_source()), name) or {}
        return {"name": name, "emoji": entry.get("emoji") or maestro_cli.COORDINATOR_EMOJI, "image": entry.get("image"),
                "pronouns": entry.get("pronouns")}
    except Exception:  # a damaged settings.json, or a bin/maestro without a name used here
        return {"name": "Trakker"}


def is_trakker_name(name):
    """Whether a session or record under this name is Trakker's, whatever name the owner chose."""
    try:
        return maestro_cli.is_coordinator_name(name)
    except Exception:  # as trakker_shown
        return name == "Trakker"


def send_unavailable():
    """None when every required helper is present, else the line the page shows. Nothing is queued or written then."""
    missing = _first_missing(_REQUIRED_SEND)
    return f"Send unavailable: {missing}" if missing else None


def chat_unavailable():
    """None when the conversation can be shown, else the line the page shows instead of it. Without clean, a row's
    secrets wouldn't be redacted, so no row is shown at all."""
    missing = _first_missing(_REQUIRED_CHAT)
    return f"conversation unavailable: {missing}" if missing else None


def input_box(screen):
    """The input box parsed from `rex capture --format=html`: content as (char, styled, dim), columns. None: no box."""
    return _req("input_box")(screen)


def sgr_input_box(screen):
    """The input box parsed from a tmux pane's `capture-pane -p -e` (SGR styling, dim as SGR 2), as input_box parses
    Rex's html. None: no box."""
    return _req("sgr_input_box")(screen)


def box_before_typing(box):
    """None when the box reads empty (a dim suggestion counts as empty), else why not. The box must not be None."""
    return _req("box_before_typing")(box)


def unwrap_paste(text):
    """A paste's transcript text without its <pasted_content id="X"> wrapper, or the text as it was."""
    return _req("unwrap_paste")(text)


def unwrap_live_paste(text, queued=False):
    """The text inside a paste's wrapper when the row has exactly the shape a Rex paste lands in (LIVE_PASTE, or with
    `queued`, for a queued_command attachment or a promptSource queued user row, QUEUED_PASTE too), with any outer horizontal spaces a space-only draft
    in Claude Code's input box left around it (#884), through bin/maestro's unwrap_paste; otherwise the text as it is.
    Owner text that merely holds the tags is never unwrapped."""
    if isinstance(text, str):
        trimmed = text.strip(BOX_SPACES)
        shape = LIVE_PASTE.fullmatch(trimmed) or (QUEUED_PASTE.fullmatch(trimmed) if queued else None)
        if shape and unwrap_paste(text) == shape.group(2):
            return shape.group(2)
    return text


def unwrap_paste_or_same(text, queued=False):
    """For the chat log only: unwrap_live_paste, or the text as it was when bin/maestro lost unwrap_paste. Showing the
    wrapper beats losing the page (the text still goes through clean)."""
    try:
        return unwrap_live_paste(text, queued)
    except BorrowMissing:
        return text


def paste_arg(text):
    """The relay's own bytes for the one write: json.dumps({"data": ESC[200~ + text + ESC[201~ + CR})."""
    return _req("paste_arg")(text)


def paste_frame():
    """(start, end) of a bracketed paste, as the relay writes them."""
    return _req("PASTE_START"), _req("PASTE_END")


def max_chars():
    return _req("MAX_RELAY_CHARS")


def clean(text):
    """ANSI and invisible characters out, secrets redacted."""
    return _req("clean")(text)


def command_of(text):
    """The slash command if this text is a command row and nothing else, else None."""
    return _req("command_of")(text)


def unblock_screen(*args, **kwargs):
    return _req("unblock_screen")(*args, **kwargs)


def unblock_unsure(session, state):
    return _req("unblock_unsure")(session, state)


def target_identity_problem(session):
    return _req("target_identity_problem")(session)


def target_lock_path(session_id, block):
    return _req("target_lock_path")(session_id, block)


def clean_lines(texts):
    return _req("clean_lines")(texts)


def secret_window_lines():
    return _req("SECRET_WINDOW_LINES")


def read_project_file(name):
    """bin/maestro's read_project_file: (project.json's object, why it can't be used or None)."""
    found = _opt("read_project_file")
    return found(name) if found else ({}, "Tools unavailable: bin/maestro changed: read_project_file")


def codex_prompt_of_fn():
    return _opt("codex_prompt_of")


def codex_turn_receipt_fn():
    return _opt("codex_turn_receipt")


def live_checkout_resolved_fn():
    return _opt("live_checkout_resolved")


def self_update_checkout():
    """The live checkout when no Maestro project owns it, so `maestro update` is what moves it (#1650), else None. None too
    when that can't be told: the page loses this button, not everything."""
    try:
        path = _req("live_checkout_resolved")()
        return path if path and _req("claiming_project")(path) is None else None
    except Exception:
        return None


def fetch_if_older(path, seconds):
    """Fetch origin's main into the checkout unless the last try is newer than that, whether it worked or not."""
    last = _req("parse_time")(_req("recorded_fetch")().get("attempt_at"))
    if last is None or not 0 <= (_req("now_utc")() - last).total_seconds() < seconds:
        _req("live_fetch")(path)


def passed_ride_outcomes_fn():
    return _opt("passed_ride_outcomes")


# ---- Paths, the same environment variables bin/maestro reads

# Mirrors of bin/maestro's project paths (project_name, project_root, state_dir, train_state_path): the UI finds its
# own lock and outbox from them, so they don't depend on bin/maestro loading. tests/test_borrowed.py pins each to
# bin/maestro's answer.
PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")  # bin/maestro's and release's project names
MAX_PROJECT_FILE_CHARS = 1024 * 1024  # bin/maestro's LEARNED_READ_BYTES: the characters read_in reads of a project file


# The commit a process started on (#109): the page server records it in ui.json, for the release controller's
# running-code check.
HEAD_SHA = train_running.FULL_SHA
head_commit = train_running.head_commit


def home():
    return os.path.expanduser("~")


def tmux_socket():
    """Maestro's tmux server (bin/maestro's tmux_socket): MAESTRO_TMUX_SOCKET, else ~/.maestro/tmux.sock, absolute."""
    return os.path.abspath(os.path.expanduser(os.environ.get("MAESTRO_TMUX_SOCKET")
                                              or os.path.join(home(), ".maestro", "tmux.sock")))


def project():
    """The project whose Maestro this is: MAESTRO_PROJECT, as bin/maestro reads it (maestro-ui --project sets it, and
    refuses to start with neither)."""
    return os.environ.get("MAESTRO_PROJECT") or maestro_state.NO_PROJECT


def maestro_project_root():
    """bin/maestro's project_root: the folder of each project's Maestro files, MAESTRO_PROJECT_ROOT when it's set."""
    return os.environ.get("MAESTRO_PROJECT_ROOT") or os.path.join(home(), ".maestro", "projects")


def maestro_dir():
    """The project's Maestro state folder, as bin/maestro's state_dir picks it (maestro_state.folder), settled once a
    process as it is there. The environment overrides below still win over it. With settings that can't be read, the
    folder with none: main has already stopped the page (stop_problem) before anything opens it."""
    name = project()
    key = (name, maestro_project_root(), home())
    if key not in _MAESTRO_DIRS:
        data, why = read_project_file(name)
        try:
            folder = maestro_state.folder(name, data, *key[1:])
        except maestro_state.StateFolderUnknown as error:
            folder, why = maestro_state.folder(name, {}, *key[1:]), str(error)
        if why:
            return folder
        _MAESTRO_DIRS[key] = folder
    return _MAESTRO_DIRS[key]


_MAESTRO_DIRS = {}


def stop_problem():
    """Why the page can only say its project is stopped, or None: bin/maestro's page_stop_problem, read afresh."""
    _MAESTRO_DIRS.clear()
    fn = _opt("page_stop_problem")
    return fn() if fn is not None else None


def queue_path():
    return os.environ.get("MAESTRO_QUEUE") or os.path.join(maestro_dir(), "queue.jsonl")


def state_dir():
    """The queue path's folder (MAESTRO_QUEUE moves it): maestro.db, ui.json and the UI's lock live here."""
    return os.path.dirname(os.path.abspath(queue_path()))


def store_path():
    """maestro.db, the project's store (bin/maestro's store_path). The page stats it to know when to read status again,
    and the chat reads its inbox. Its one table the page writes itself is the outbox's
    (sender.Outbox); the CLI makes it."""
    return os.path.join(state_dir(), "maestro.db")


def watch_path():
    return os.environ.get("MAESTRO_WATCH_STATE") or os.path.join(state_dir(), "watch.json")


def inbox_path():
    """Where the forwarder's inbox (#32) was a file, beside the snapshot (bin/maestro's inbox_path): the chat reads the
    store's inbox only when this folder is the store's."""
    return os.path.join(os.path.dirname(os.path.realpath(watch_path())), "pushes.jsonl")


def names_source():
    resolve = _opt("names_source")
    if resolve is not None:
        return resolve()
    return None, "the names resolver is unavailable"


def pack_profiles(source):
    load = _opt("load_names")
    return (load(source)[0] or []) if load is not None else []


def names_path():
    return names_source()[0]


def sessions_dir():
    return os.environ.get("MAESTRO_SESSIONS_DIR") or os.path.join(home(), ".claude", "sessions")


def projects_dir():
    return os.environ.get("MAESTRO_PROJECTS_DIR") or os.path.join(home(), ".claude", "projects")


def train_projects_dir():
    """Where the release code keeps its projects (release/train_lib/project.py, projects_dir): under the home folder,
    with no environment override. Not MAESTRO_PROJECTS_DIR, which is Claude Code's transcript folders."""
    return train_project.projects_dir()


def train_project_file(name):
    """A release project's file, where the release code keeps it."""
    return train_project.project_file_for(name)


def attachments_dir():
    """The attachments store, as bin/maestro's attachments_dir reads it. Read only: the UI never writes or prunes it."""
    return os.environ.get("MAESTRO_ATTACHMENTS") or os.path.join(maestro_dir(), "attachments")


def maestro_project_file(name):
    """bin/maestro's read_project_file, its object only: the project's project.json under maestro_project_root, or {}
    when it's missing or can't be used. Reached as bin/maestro reaches it: from the home folder one component at a
    time and never through a symlink, a plain file with one link, its first MAX_PROJECT_FILE_CHARS characters a JSON object."""
    folder = os.path.abspath(os.path.join(maestro_project_root(), name))
    base = os.path.abspath(home())
    walked = folder[len(base) + 1:].split(os.sep) if folder.startswith(base + os.sep) else []
    try:
        for depth in range(1, len(walked) + 1):
            if os.path.islink(os.path.join(base, *walked[:depth])):
                return {}
        fd = os.open(os.path.join(folder, "project.json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return {}
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return {}
        with os.fdopen(os.dup(fd), encoding="utf-8") as handle:
            found = json.loads(handle.read(MAX_PROJECT_FILE_CHARS))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    finally:
        os.close(fd)
    return found if isinstance(found, dict) else {}


def train_state_path():
    """The project's train state folder, as bin/maestro's train_state_path reads it: TRAIN_STATE when it's set, else the
    folder of TRAIN_LEDGER, else the project file's `state`, else the folder of its `export` (~ expanded, a relative one
    from the file's folder). With neither, it's the project's folder."""
    if os.environ.get("TRAIN_STATE"):
        return os.path.expanduser(os.environ["TRAIN_STATE"])
    if os.environ.get("TRAIN_LEDGER"):
        return os.path.dirname(os.environ["TRAIN_LEDGER"])
    name = project()
    data = maestro_project_file(name)
    found = train_project.state_dir_from_data(data,
                                              train_project.project_file_for(name, maestro_project_root()))
    if found:
        return found
    return os.path.join(maestro_project_root(), name)


def release_project(name):
    """(state folder, owner login) of the release project of this name, or None for no project or no folder: its project file under train_projects_dir (where
    the release code reads it, whatever MAESTRO_PROJECT_ROOT says), `state`, else the folder of `export`, a relative
    one from the file's folder (release/train_lib/project.py's state_path)."""
    path = train_project_file(name)
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read(1024 * 1024).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    owner = data.get("owner") if isinstance(data.get("owner"), str) else None
    found = train_project.state_dir_from_data(data, path)
    return (os.path.normpath(found), owner) if found else None


def train_facts_path():
    """The release controller's cached facts, where bin/train writes them (`facts_snapshot_path`): in the project's train
    state folder (train_state_path). Read only, for PR titles and descriptions."""
    return train_project.facts_snapshot_path(train_state_path())


def upgrade_store():
    """#1006: the page server's one store write at its start, which upgrades an older store. Why it couldn't, or None."""
    fn = _opt("upgrade_store")
    if fn is None:
        return "maestro_cli has no upgrade_store"
    return fn()


def page_state_read():
    """Read page_urgent_seen and page_dismissed_writes from maestro.db (read-only)."""
    fn = _opt("page_state_read")
    if fn is None:
        return {"urgent_seen": {}, "dismissed_writes": {}}
    return fn(store_path())


def page_limits_read():
    """#1295: each tool's usage limits (read-only), or None."""
    fn = _opt("page_limits_read")
    return fn(store_path()) if fn is not None else None


def refresh_limits(tool):
    """#1688: ask one tool for its usage now and save it: None, or why it couldn't."""
    fn = _opt("refresh_limits")
    if fn is None:
        raise BorrowMissing("refresh_limits")
    return fn(tool)


def page_urgent_seen_save(entries):
    """Persist seen urgent alert marks in maestro.db."""
    fn = _opt("page_urgent_seen_save")
    if fn is None:
        raise BorrowMissing("page_urgent_seen_save")
    return fn(entries, store_path())


def page_status_read(after):
    """#1665: status updates after id `after`, and how far each tab has been seen (read-only)."""
    fn = _opt("page_status_read")
    return fn(after, store_path()) if fn is not None else {"posts": [], "tab_seen": {}}


def page_tab_seen_save(tab, mark):
    """Persist how far the owner has seen one of the chat's tabs in maestro.db."""
    fn = _opt("page_tab_seen_save")
    if fn is None:
        raise BorrowMissing("page_tab_seen_save")
    return fn(tab, mark, store_path())


def page_dismissed_writes_save(mount, ids):
    """Persist dismissed production write ids for one train mount in maestro.db."""
    fn = _opt("page_dismissed_writes_save")
    if fn is None:
        raise BorrowMissing("page_dismissed_writes_save")
    return fn(mount, ids, store_path())
