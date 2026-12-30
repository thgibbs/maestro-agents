"""Claude Code as a Maestro agent: who a session is and where its transcript is (skills/maestro/codex-plan.md, PR 1a),
what its screen shows and which commands Maestro types into it (PR 1b), and how Maestro starts it and where setup
installs into it (PR 1c).

bin/maestro_cli.py loads this file by its path, into a module of that load's own (load_agent), so it never imports
maestro_cli and runs no process: what it knows is Claude Code's files, names and screen. maestro_cli keeps every function
of the same name, which calls in here, so its callers and the tests that patch it are unchanged.

What Claude Code gives Maestro, and Maestro reads only here:

- Rex names a Claude Code block's program `claude-code` in its program_status records.
- Each live process writes ~/.claude/sessions/<pid>.json: its pid, cwd, sessionId, procStart, status and name.
- Each conversation's transcript is ~/.claude/projects/<the start cwd, as a folder name>/<sessionId>.jsonl.
- api-request rows are the bulk of a transcript and hold nothing Maestro reads.
- Its input box, between two rules, the slash menu above it, the footer under it, and the model header at the top.
- The commands Maestro types: /rename, /clear and /compact. Each is also in its writer's allowlist in maestro_cli, which
  stays there.
- The program, `claude`, and its argv: a launch's and a resume's, and the models and effort levels it takes. The launch
  allowlist in maestro_cli is built from these and stays there.
- ~/.claude/settings.json, where setup adds its hook and its allow rule, and ~/.claude/skills, where it links the skills.
"""

import glob
import json
import os
import re

KIND = "claude"
REX_APP = "claude-code"
SKIPPED_ROW_PREFIX = b'{"type":"api-request'


def sessions_dir():
    return os.environ.get("MAESTRO_SESSIONS_DIR") or os.path.join(os.path.expanduser("~"), ".claude", "sessions")


def projects_dir():
    return os.environ.get("MAESTRO_PROJECTS_DIR") or os.path.join(os.path.expanduser("~"), ".claude", "projects")


def session_file_path(pid):
    return os.path.join(sessions_dir(), f"{pid}.json")


def session_file_paths():
    """(the session files' paths, whether the directory could be listed). glob hides a failed scan as an empty one, so
    this lists with scandir: a missing or unlistable directory is a failed listing, an empty one a good one."""
    try:
        with os.scandir(sessions_dir()) as entries:
            return sorted(entry.path for entry in entries if entry.name.endswith(".json")), True
    except OSError:
        return [], False


def session_file_pid(path):
    """The pid a session file's name gives, or None."""
    name = os.path.basename(path)[:-len(".json")]
    return int(name) if name.isdigit() else None


def read_session_files(max_pid):
    """Each ~/.claude/sessions/<pid>.json. Re-read on every call: it's the authority on the current sessionId."""
    found = []
    for path in session_file_paths()[0]:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError, RecursionError):
            continue
        # One malformed file must not stop the rest, and a bad pid would fail `ps` for every session.
        if (isinstance(data, dict) and isinstance(data.get("pid"), int) and not isinstance(data.get("pid"), bool)
                and 0 < data["pid"] <= max_pid and isinstance(data.get("cwd"), str)):
            found.append(data)
    return found


def read_session_files_strict(max_pid):
    """Every session file, or None when one can't be read or isn't a session file: a live agent could be behind it.
    A file gone between the listing and the read is a session that ended."""
    paths, listed = session_file_paths()
    if not listed:
        return None
    found = []
    for path in paths:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            return None
        if not (isinstance(data, dict) and isinstance(data.get("pid"), int) and not isinstance(data.get("pid"), bool)
                and 0 < data["pid"] <= max_pid):
            return None
        found.append(data)
    return found


def find_transcript(session_id):
    """Search every project dir. The dir is named for the start cwd, and the id is unique."""
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9-]+", session_id):
        return None
    hits = glob.glob(os.path.join(glob.escape(projects_dir()), "*", session_id + ".jsonl"))
    newest, newest_time = hits[0] if hits else None, None
    for path in hits:
        try:
            when = os.path.getmtime(path)
        except OSError:
            continue  # removed since the glob. read_transcript reports it if none are left
        if newest_time is None or when > newest_time:
            newest, newest_time = path, when
    return newest


# ---------------------------------------------------------------------------
# Commands: what Maestro types into a Claude Code session. Each one is a literal in maestro_cli's allowlist for its writer
# too (REX_TIDY_PATTERNS, and the naming runner's check), and test_agent_seam holds the two to the same text.

RENAME_COMMAND = "/rename "
CLEAR_COMMAND = "/clear"
COMPACT_COMMAND = "/compact"


# ---------------------------------------------------------------------------
# The screen. Rex's capture is parsed into lines of (character, styled, dim) by maestro_cli (ScreenParser): that's the
# terminal's. What the lines mean is Claude Code's, and is read here.

SOLID_RULE = re.compile(r"^\s*─{10,}\s*$")
# A named session's box: Claude Code draws its name in the rule above the box ("──── Milo ─"), seen live after /rename.
LABELLED_RULE = re.compile(r"^\s*─{10,} [^─\n]{1,80} ─\s*$")
# A slash-command menu, or any selection cursor, above the box. Seen live: the highlighted row is "  ❯ /rename   Rename
# the current conversation" and the others "    /dataviz   ...". Earlier prompts in the scrollback start at column 0
# ("❯ /clear"), so they don't match. A false match only holds.
MENU_LINE = re.compile(r"^\s+❯\s|^\s{3,}/[A-Za-z][\w:.-]*\s{2,}\S")
MENU_REACH = 15  # lines above the box's top rule that are checked for a menu
# The highlighted row of the slash menu: "  ❯ /clear      Start a new session...". Its command token, alone.
MENU_HIGHLIGHT = re.compile(r"^\s+❯\s+(/\S+)(?:\s{2,}\S.*)?\s*$")
# Background shells in Claude Code's footer under the box, as "· 1 shell ·" (live, after a /clear with a sleep running).
FOOTER_SHELLS = re.compile(r"(?:^|[\s·])[1-9][0-9]* shells?(?:$|[\s·])")
HEADER_LINES = 12  # how far down a fresh screen the model header is looked for
# The header Claude Code draws at the top of its screen, after the logo: "Sonnet 5.5 with high effort · Claude Ultra" (seen
# live for sonnet/high, opus/low and opus/medium).
HEADER_LOGO = re.compile(r"^[\s\u2580-\u259f]*")
HEADER_TITLE = re.compile(r"Claude Code v[0-9][\w.+-]*")
HEADER_PRODUCT = re.compile(r"\s+· Claude(?: [^·]+)?$")
HEADER_MODEL = re.compile(r"([A-Za-z0-9][^·]*?)(?: with ([a-z]+) effort)?")


def input_box(lines):
    """The input box: the lines between the last two rules on the screen, the first one starting with ❯. lines are the
    capture's, each a list of (character, styled, dim).

    Returns None when the screen doesn't show one, as with a dialog open. columns is the rule's width. Whatever Claude Code
    shows under the box doesn't matter, however many lines (#59, the owner's call): its footer, a background shell, a list of
    running agents. A prompt or a dialog replaces the box, so the ❯ line between two rules is what tells them apart.
    shown is the box's lines as drawn, for maestro_cli to clean before it shows them."""
    texts = ["".join(char for char, _styled, _dim in line) for line in lines]
    # The bottom rule is solid. The top one is solid, or carries the session's name once it has one (seen live).
    rules = [index for index, text in enumerate(texts) if SOLID_RULE.match(text)]
    if not rules:
        return None
    bottom = rules[-1]
    tops = [index for index, text in enumerate(texts[:bottom]) if SOLID_RULE.match(text) or LABELLED_RULE.match(text)]
    if not tops:
        return None
    top = tops[-1]
    inner = lines[top + 1:bottom]
    if not inner or not texts[top + 1].startswith(("❯\xa0", "❯ ")) and texts[top + 1].rstrip() != "❯":
        return None
    content = []
    for index, line in enumerate(inner):
        if index and line and not texts[top + 1 + index].startswith("  "):
            return None
        if index:
            content.append(("\n", False, False))
        content.extend(line[2:])
    return {"content": content, "columns": len(texts[bottom].strip()), "rows": len(texts),
            "shown": [text.rstrip() for text in texts[top + 1:bottom]],
            "above": [text.rstrip() for text in texts[max(0, top - MENU_REACH):top]],
            "below": [text.rstrip() for text in texts[bottom + 1:] if text.strip()]}


def box_before_typing(box):
    """Nothing typed in the box. A dim suggestion counts as empty: typing or a paste replaces it, seen live. A typed
    character holds, and so does a second line, a blank one included, or styling that isn't dim. A paste joins onto
    whatever is there, so this is what keeps a draft out of a relay.

    Spaces alone can't be seen: live, the ❯ line read "❯ " or "❯" whether no space, one or two had been typed. A draft of
    spaces rides in front of a paste. That's harmless: the header still leads once whitespace is set aside, which is how
    every reader tells a relay, and delivery trims the ends before its exact match."""
    if any(not styled and not char.isspace() for char, styled, _dim in box["content"]):
        return "the input box holds typed text, perhaps the owner's half-typed draft"
    if any(char == "\n" for char, _styled, _dim in box["content"]):
        return "the input box holds more than one line, so a draft may be there"
    if any(styled and not dim and not char.isspace() for char, styled, dim in box["content"]):
        return "the input box shows styled text that isn't a dim suggestion"
    return None


def name_box_problem(box, text):
    """After typing: the box holds exactly /rename NAME and no menu shows. Seen live: once the name follows, the
    /rename token is drawn in a colour and the name plain, and no menu shows. So styling is allowed only on the command
    token, never dim, and every character of the name is plain."""
    chars = box["content"]
    plain = "".join(char for char, _styled, _dim in chars)
    if plain != text:
        return "the input box doesn't show exactly the /rename line. A draft or a space may have joined it"
    if any(dim for _char, _styled, dim in chars):
        return "the input box shows dim text, a suggestion or a hint, beside the /rename line"
    if any(styled and not char.isspace() for index, (char, styled, _dim) in enumerate(chars) if index >= len(RENAME_COMMAND)):
        return "the name in the input box is drawn styled, so something other than typed text is there"
    menu = [line for line in box.get("above") or [] if MENU_LINE.match(line)]
    if menu:
        return "a menu shows above the input box, and Enter could pick its highlighted choice"
    return None


def menu_block(box):
    """The lines drawn right above the box's top rule, up to the first blank one: where the slash menu sits."""
    found = []
    for line in reversed(box.get("above") or []):
        if not line.strip():
            break
        found.append(line)
    return list(reversed(found))


NO_MENU = "no menu shows {command} highlighted, so Enter can't be shown to run it"


def tidy_box_problem(box, command):
    """After typing: the box holds exactly the command and nothing dim, and the slash menu right above it has one
    highlighted row, that command exactly. Seen live: the typed command is drawn in a colour, and Enter takes the highlighted
    row, so a prefix match such as /compact over /compact-x, or no menu at all, holds."""
    chars = box["content"]
    if "".join(char for char, _styled, _dim in chars) != command:
        return f"the input box doesn't show exactly {command}. A draft or a space may have joined it"
    if any(dim for _char, _styled, dim in chars):
        return f"the input box shows dim text, a suggestion or a hint, beside {command}"
    rows = [MENU_HIGHLIGHT.match(line) for line in menu_block(box) if re.match(r"^\s+❯\s", line)]
    if not rows:
        return NO_MENU.format(command=command)
    if len(rows) > 1 or not rows[0] or rows[0].group(1) != command:
        return f"the menu's highlighted row isn't {command} alone, and Enter would take that row"
    return None


def menu_missing(box, command):
    """Whether the box holds exactly the command and only its menu isn't there (#1642)."""
    return tidy_box_problem(box, command) == NO_MENU.format(command=command)


def footer_shells(box):
    """Whether Claude Code's footer under the box counts a background shell, as "· 1 shell ·"."""
    return any(FOOTER_SHELLS.search(line) for line in box.get("below") or [])


def header_model_effort(screen):
    """(model, optional effort, drawn line) from Claude's banner near the top of the screen, or None."""
    follows_title = False
    for line in screen.splitlines()[:HEADER_LINES]:
        text = HEADER_LOGO.sub("", line).rstrip()
        model_line, product = HEADER_PRODUCT.subn("", text)
        if (product or follows_title) and (found := HEADER_MODEL.fullmatch(model_line)):
            name, effort = found.groups()
            if product or effort:
                return name, effort, line.strip()
        follows_title = HEADER_TITLE.fullmatch(text) is not None
    return None


# ---------------------------------------------------------------------------
# Launch and resume (PR 1c): the program Maestro starts, the argv it gives it, and the values those take. The checks on
# each value stay in maestro_cli: these only put checked values in Claude Code's order.

PROGRAM = "claude"
# The levels `claude --effort` takes (claude --help, v2.1.319). ultracode, which the docs also list, is left out: it
# turns on another feature as well as setting effort. A model without a level runs the highest one it has below it.
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def model_effort_argv(model, effort):
    """--model and --effort, each only when given, model first."""
    return [*(("--model", model) if model is not None else ()), *(("--effort", effort) if effort is not None else ())]


def launch_argv(model, effort, name, session_id, prompt):
    """What a launch runs: claude, --model and --effort when given, -n the name, --session-id the UUID Maestro chose, and
    the prompt as one word."""
    return [PROGRAM, *model_effort_argv(model, effort), "-n", name, "--session-id", session_id, prompt]


def resume_argv(session_id, model=None, effort=None):
    """claude --resume ID, with --model and --effort when given: what an escalation runs, and what tidy's clear names for
    the transcript it leaves."""
    return [PROGRAM, "--resume", session_id, *model_effort_argv(model, effort)]


# ---------------------------------------------------------------------------
# Hooks and setup (PR 1c): where Claude Code reads the settings setup merges into and the skills it links, and the
# shapes of what it adds there that are Claude Code's own. The hook entries' shape, their marker and prime's payload stay
# in maestro_cli: Codex's SessionStart payload and output use the same fields (tests/fixtures/codex/hooks).

# The maestro skill's launcher as a hook command runs it. $HOME stays for the shell to expand when the hook runs.
SETUP_BIN = "$HOME/.claude/skills/maestro/bin/maestro"


def settings_path():
    return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")


def skills_dir():
    """Where Claude Code finds a user's skills, each a folder or a link to one."""
    return os.path.join(os.path.expanduser("~"), ".claude", "skills")


def allow_rule(prefix, command):
    """The permission rule that lets a session run `maestro COMMAND …` with no prompt. Claude Code matches a Bash rule on
    the command as typed, so it's written the way the worker skill writes the command, with PREFIX for the home folder."""
    return f"Bash({prefix}/.claude/skills/maestro/bin/maestro {command}:*)"


def allow_prefix_rule(prefix, start):
    """The rule that lets a session run `maestro START…` with no prompt, START matched as plain text with no space after it
    (#558): `:*` is a space and then anything, so `--cite rule:*` would never match `--cite rule:1`, and `rule*` does."""
    return f"Bash({prefix}/.claude/skills/maestro/bin/maestro {start}*)"


# ---------------------------------------------------------------------------
# Token usage extraction (#614): pure row parsing, deduplicating streaming assistant blocks by message.id.

TOKEN_MSG_CAP = 32


def _nonneg_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def subagent_transcripts(transcript_path, session_id):
    """Sorted paths of <dir>/<session_id>/subagents/*.jsonl beside a Claude Code transcript."""
    if not isinstance(transcript_path, str) or not transcript_path or not isinstance(session_id, str):
        return []
    if not re.fullmatch(r"[A-Za-z0-9-]+", session_id):
        return []
    folder = os.path.join(glob.escape(os.path.dirname(transcript_path)), glob.escape(session_id), "subagents", "*.jsonl")
    return sorted(glob.glob(folder))


def parse_token_rows(lines, state=None):
    """(records, next_state) for Claude Code JSONL lines.

    Claude Code emits one assistant row per content block (thinking, text, tool_use) sharing message.id and repeating
    usage. Deduplicating by message.id and emitting only positive deltas across incremental reads prevents double
    counting while still capturing updated output_tokens if a later streaming chunk lands in the next read.
    """
    prev_state = state if isinstance(state, dict) else {}
    raw_msgs = prev_state.get("msgs")
    msgs = {k: list(v) for k, v in raw_msgs.items()
            if isinstance(k, str) and isinstance(v, list) and len(v) == 5} if isinstance(raw_msgs, dict) else {}
    raw_order = prev_state.get("order")
    order = [k for k in raw_order if isinstance(k, str) and k in msgs] if isinstance(raw_order, list) else list(msgs)
    for k in msgs:
        if k not in order:
            order.append(k)

    records = []
    for raw in lines:
        if isinstance(raw, bytes):
            if raw.startswith(SKIPPED_ROW_PREFIX):
                continue
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
        elif isinstance(raw, str) and raw.startswith('{"type":"api-request'):
            continue
        if not isinstance(raw, str) or '"usage"' not in raw:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("type") != "assistant" or row.get("isApiErrorMessage") is True:
            continue
        message = row.get("message")
        if not isinstance(message, dict) or message.get("model") == "<synthetic>":
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        in_tok = _nonneg_int(usage.get("input_tokens"))
        out_tok = _nonneg_int(usage.get("output_tokens"))
        if in_tok is None or out_tok is None:
            continue
        cw_raw = usage.get("cache_creation_input_tokens")
        cr_raw = usage.get("cache_read_input_tokens")
        cw_tok = 0 if cw_raw is None else _nonneg_int(cw_raw)
        cr_tok = 0 if cr_raw is None else _nonneg_int(cr_raw)
        if cw_tok is None or cr_tok is None:
            continue
        details = usage.get("output_tokens_details")
        reas_raw = details.get("thinking_tokens") if isinstance(details, dict) else None
        reas_tok = _nonneg_int(reas_raw) if reas_raw is not None else None
        model = message.get("model") if isinstance(message.get("model"), str) and message["model"].strip() else "claude"
        at = row.get("timestamp") if isinstance(row.get("timestamp"), str) and row["timestamp"].strip() else None
        msg_id = message.get("id") if isinstance(message.get("id"), str) and message["id"].strip() else None

        if msg_id is not None and msg_id in msgs:
            prev = msgs[msg_id]
            new_in = max(prev[0], in_tok)
            new_cw = max(prev[1], cw_tok)
            new_cr = max(prev[2], cr_tok)
            new_out = max(prev[3], out_tok)
            prev_r = prev[4]
            if reas_tok is None:
                new_r = prev_r
                d_reas = None
            else:
                new_r = max(prev_r or 0, reas_tok)
                d_reas = new_r - (prev_r or 0) if new_r > (prev_r or 0) else 0
            d_in, d_cw, d_cr, d_out = new_in - prev[0], new_cw - prev[1], new_cr - prev[2], new_out - prev[3]
            msgs[msg_id] = [new_in, new_cw, new_cr, new_out, new_r]
            if d_in or d_cw or d_cr or d_out or (d_reas is not None and d_reas > 0):
                records.append({
                    "at": at, "model": model, "calls": 0,
                    "input_tokens": d_in, "cache_write_tokens": d_cw, "cache_read_tokens": d_cr,
                    "output_tokens": d_out, "reasoning_tokens": d_reas,
                })
        else:
            if msg_id is not None:
                msgs[msg_id] = [in_tok, cw_tok, cr_tok, out_tok, reas_tok]
                order.append(msg_id)
                while len(order) > TOKEN_MSG_CAP:
                    evicted = order.pop(0)
                    msgs.pop(evicted, None)
            records.append({
                "at": at, "model": model, "calls": 1,
                "input_tokens": in_tok, "cache_write_tokens": cw_tok, "cache_read_tokens": cr_tok,
                "output_tokens": out_tok, "reasoning_tokens": reas_tok,
            })

    return records, {"msgs": msgs, "order": order}
