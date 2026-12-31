"""Maestro's conversation, from its own transcript, plus the forwarder's pushes from its inbox.

Entries, in transcript order:
  owner  - a user row from a human hand (origin.kind human): typed, pasted, queued or a taken suggestion. A paste's
           <pasted_content id="X"> wrapper is set aside (bin/maestro's unwrap_paste). Also a human
           `queued_command` attachment, which is how a message that arrived mid-turn is recorded when it was
           absorbed into that turn. Nothing is merged: an absorbed message is a queue-operation remove plus this
           attachment (linked by deliveryId), a queued message that became its own turn is an enqueue plus a user
           row, and no field links an attachment to a user row. Command rows and local command output are hidden.
           A `!` command shows as an owner entry, "!" and the command, from its <bash-input> row (how "shell").
  shell  - a `!` command's output, from its <bash-stdout>/<bash-stderr> row: unescaped, through clean, cut at
           SHELL_OUTPUT_CHARS.
  reply  - assistant `text` blocks. Rows of one turn join until the next user row that isn't a tool result, or the
           next shown entry. No tool calls, no thinking. A turn ending in just "Posted" shows none, unless the owner
           wrote during it (#1665).
  push   - a "Maestro pushes" Monitor event, from a task-notification user row or a queued_command attachment, its
           <event> JSON parsed (one push per line). The same push seen both ways shows once. An event that isn't JSON,
           such as "[Monitor expired ...]", and every other task notification, is hidden. So is a line push whose kinds are
           only routine release-train information (#397, routine_train).
Everything is text: the page never renders HTML from here.
"""

import hashlib
import html
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid

import maestro_lib
import photos

TAIL_BYTES = 4 * 1024 * 1024
TAIL_MESSAGES = 100  # the chat reads further back than TAIL_BYTES until it has this many (#1613)...
TAIL_CAP_BYTES = 32 * 1024 * 1024  # ...and never further than this
DETECT_SCAN_CAP = 1024 * 1024 * 1024
PUSH_SUMMARY = '<summary>Monitor event: "Maestro pushes"</summary>'
EVENT_RE = re.compile(r"<event>(.*?)</event>", re.S)
SHELL_OUTPUT_CHARS = 2000
BASH_INPUT_RE = re.compile(r"<bash-input>([\s\S]*)</bash-input>")
BASH_OUTPUT_RE = re.compile(r"<bash-stdout>([\s\S]*?)</bash-stdout>\s*<bash-stderr>([\s\S]*?)</bash-stderr>")
# The forwarder's nudge (#32): a line the script pastes into Maestro's box. Its pushes show from the inbox instead.
WATCH_HEADER = "[Maestro watch: information]"
# #1665: how Trakker ends a turn whose news all went to the Status tab: the reply's last line is just "Posted".
POSTED_RE = re.compile(r"(?:^|\n)[ \t]*Posted\.?\s*\Z")
HIDDEN_PREFIXES = (WATCH_HEADER, "<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>", "<bash-input>",
                   "<bash-stdout>", "<bash-stderr>", "<command-message>", "<command-name>")


def _dict(value):
    return value if isinstance(value, dict) else {}


def content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, dict) and block.get("type") == "image":
                parts.append("[image]")
        return "\n".join(parts)
    return ""


def has_tool_result(content):
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


# ---- Which session is Maestro

def row_is_maestro(row):
    """A real /maestro command row, or the session calling the maestro skill. Quoting either isn't (as row_runs_skill)."""
    if not isinstance(row, dict) or row.get("isSidechain") or row.get("isMeta") or "toolUseResult" in row:
        return False
    content = _dict(row.get("message")).get("content")
    if row.get("type") == "user":
        if _dict(row.get("origin")).get("kind") not in (None, "human") or not isinstance(content, str):
            return False
        return maestro_lib.command_of(content.strip()) == "/maestro"
    if row.get("type") == "assistant" and isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Skill"
                   and _dict(b.get("input")).get("skill") == "maestro" for b in content)
    return False


class DiscoveryPending(Exception):
    """Resume from the last complete line on the next refresh."""


class MaestroFinder:
    """Scans each live session's transcript for a Maestro row. Transcripts only grow, so a file is scanned from where
    the last scan stopped, and a hit is kept."""

    def __init__(self):
        self.scans = {}  # path -> {"inode", "offset", "hit"}
        self.pending = False

    def transcript_has_maestro(self, path, deadline=None):
        try:
            info = os.stat(path)
        except OSError:
            return None
        scan = self.scans.get(path)
        if scan is None or scan["inode"] != info.st_ino or info.st_size < scan["offset"]:
            scan = {"inode": info.st_ino, "offset": 0, "hit": False}
            self.scans[path] = scan
        if scan["hit"]:
            return True
        try:
            with open(path, "rb") as handle:
                handle.seek(scan["offset"])
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise DiscoveryPending
                    line = handle.readline()
                    if not line or not line.endswith(b"\n"):
                        break  # stop before a line still being written
                    if b"maestro" in line:
                        try:
                            # A BorrowMissing here leaves the offset before this line, so it's read again once
                            # bin/maestro is whole: a lost command_of must not lose the /maestro row.
                            if row_is_maestro(json.loads(line)):
                                scan["offset"] += len(line)
                                scan["hit"] = True
                                return True
                        except (ValueError, RecursionError):
                            pass
                    scan["offset"] += len(line)
                    if scan["offset"] > DETECT_SCAN_CAP:
                        return None
        except OSError:
            return None
        return False

    def find(self, sessions, override=None, *, deadline=None):
        """The Maestro session row from a roster: the override (a session id or prefix of 8+, or a nickname) when
        given, else the newest live session whose transcript has a Maestro row. (session, how) or (None, why)."""
        self.pending = False
        sessions = [s for s in sessions or [] if isinstance(s, dict)]
        # Maestro's own session is always Claude Code's: no row of another kind is ever a candidate (agy-plan.md PR 1).
        claude = [s for s in sessions if claude_row(s)]
        if override:
            wanted = override.strip()

            def matches(s):
                return (s.get("session_id") == wanted or (len(wanted) >= 8 and str(s.get("session_id", "")).startswith(wanted))
                        or str(s.get("nickname", "")).lower() == wanted.lower())
            hits = [s for s in claude if matches(s)]
            if len(hits) == 1:
                return hits[0], "override"
            others = [s for s in sessions if not claude_row(s) and matches(s)]
            if not hits and others:
                kinds = ", ".join(sorted({repr(s.get("agent")) for s in others}))
                return None, f"--maestro {override} is a {kinds} session, and Maestro's own is Claude Code's"
            return None, f"--maestro {override} matches {len(hits)} sessions"
        live = [s for s in claude if _dict(s.get("liveness")).get("alive") is True]
        try:
            found = [s for s in live if _dict(s.get("transcript")).get("path")
                     and self.transcript_has_maestro(s["transcript"]["path"], deadline)]
        except DiscoveryPending:
            # A partial scan might miss the newest coordinator. Never send to a provisional match.
            self.pending = True
            return None, "Maestro discovery in progress"
        if not found:
            return None, "no live session has run /maestro"
        found.sort(key=lambda s: (s.get("started_at") or "", s.get("session_id") or ""))
        return found[-1], "detected"


def claude_row(session):
    """A roster row of Claude Code's: its agent field claude, or none at all, as every status before Codex wrote it."""
    return session.get("agent") in (None, "claude")


def maestro_target(session):
    """What the sender needs from Maestro's roster row. A tmux pane's keeps its backend and pane_pid (docs/windows-plan.md
    step 8): without them the sender would take it for a Rex block, and couldn't tell the pane from a reused id."""
    if not session:
        return None
    block = _dict(session.get("block"))
    target = {"rex_session": block.get("rex_session"), "block": block.get("block")} if block else None
    if target is not None and block.get("backend") is not None:
        target.update(backend=block.get("backend"), pane_pid=block.get("pane_pid"))
    return {"session_id": session.get("session_id"), "pid": session.get("pid"), "block": target,
            "transcript_path": _dict(session.get("transcript")).get("path")}


# ---- Reading the transcript

def whole_lines(raw, base, drop_first):
    """(rows, end): (offset, row) for each whole line in `raw`, the bytes from file offset `base`, and the offset just
    past the last whole line (`base` when there's none). The first line is dropped when `drop_first` (a read that starts
    mid-file cut it), a last unterminated line always: it's still being written. Blank lines, lines that aren't JSON and
    rows that aren't objects are left out."""
    cut = raw.rfind(b"\n") + 1
    rows = []
    offset = base
    for index, line in enumerate(raw[:cut].split(b"\n")[:-1]):
        here, offset = offset, offset + len(line) + 1
        if (drop_first and index == 0) or not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            rows.append((here, row))
    return rows, base + cut


def read_tail(path, limit=TAIL_BYTES):
    """(rows, whole, mark). Rows from the last `limit` bytes, the first partial line dropped, a last unterminated line
    too. `mark` is how far the rows go: the file (path, inode, device) and the offset just past the last whole line read,
    from this read's own fstat. A row that starts below that offset is among the rows; one at or past it isn't."""
    with open(path, "rb") as handle:
        info = os.fstat(handle.fileno())
        size = info.st_size
        start = max(0, size - limit)
        handle.seek(start)
        raw = handle.read(size - start)
    rows, end = whole_lines(raw, start, start > 0)
    mark = {"path": path, "inode": info.st_ino, "device": info.st_dev, "offset": end}
    return [row for _offset, row in rows], start == 0, mark


def tail_front(lines, size):
    """The offset the chat's tail of a transcript of `size` bytes starts from, given `lines` as read_transcript has them:
    TAIL_BYTES back, or as much further as the newest TAIL_MESSAGES message rows need, but never past TAIL_CAP_BYTES. So
    pictures and other big rows with no chat text can't push the conversation out (#1613). Nor can a turn that ends in just
    "Posted", which fold_steps hides (#1665): none of its text counts, even where the owner wrote in it and it shows."""
    cap = max(0, size - TAIL_CAP_BYTES)
    left = TAIL_MESSAGES
    posted = None  # whether the turn being read, last row first, ends in "Posted": None until its last text
    for offset, _when, steps in reversed(lines):
        for step in reversed(steps):
            if step[0] == "end":
                posted = None
            elif step[0] == "text" and posted is None:
                posted = bool(POSTED_RE.search(step[3]))
            left -= step[0] == "entry" or step[0] == "text" and not posted
        if left <= 0:
            return max(cap, min(size - TAIL_BYTES, offset - 1))
    return cap


def parse_pushes(text):
    """Each JSON push in a "Maestro pushes" notification. Anything else in it is left out."""
    if PUSH_SUMMARY not in text:
        return []
    pushes = []
    for body in EVENT_RE.findall(text):
        for line in body.strip().split("\n"):
            try:
                push = json.loads(line)
            except ValueError:
                continue
            if isinstance(push, dict) and isinstance(push.get("text"), str):
                pushes.append({"push": push.get("push") if push.get("push") in ("urgent", "line") else "line",
                               "text": push["text"], "at": push.get("at") if isinstance(push.get("at"), str) else None,
                               "kinds": [k for k in push.get("kinds") or [] if isinstance(k, str)],
                               "turns": push_turns(push), "routine": routine_train(push)})
    return pushes


def is_hidden_owner_text(text):
    stripped = text.strip()
    if not stripped:
        return True
    if stripped.startswith(HIDDEN_PREFIXES):
        return True
    if maestro_lib.command_of(stripped) or re.fullmatch(r"/[\w:.-]+(\s.*)?", stripped, re.S):
        return True  # a slash command, tagged or as typed
    return False


def is_watch_paste(text):
    """#263: a forwarder batch that arrives while the session is mid-turn is queued, and lands as one bare
    <pasted_content id="X"> block with no new lines around it (owner() asks before it unwraps). Hidden when
    bin/maestro's unwrap_paste (one whole block, matching ids, nothing outside it but whitespace) gives text that starts
    with the watch header. Any other paste, the header anywhere else in it included, still shows."""
    try:
        inner = maestro_lib.unwrap_paste(text)
    except maestro_lib.BorrowMissing:
        return False
    return inner != text and inner.strip().startswith(WATCH_HEADER)


def _seconds(iso):
    from datetime import datetime
    if not isinstance(iso, str):
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def paste_clean(text):
    """bin/maestro's paste_clean, the form the forwarder pastes a push's text in: each @ as (at), and every other
    character outside printable ASCII, but a new line, as ?. A copy, not a borrowed name, so the echo strip never gates the
    conversation; test_chat pins the two together."""
    return "".join(char if char == "\n" or " " <= char <= "~" else "?" for char in text.replace("@", "(at)"))


def strip_push_echo(text, entries):
    """SKILL.md has Maestro print each push's text in its block before anything else. The push already shows as its
    own line, so a reply's leading lines that repeat the pushes just before it are dropped from the reply."""
    pushes = set()
    for entry in reversed(entries):
        if entry["kind"] != "push":
            break
        pushes.add(entry["text"].strip())
        pushes.add(paste_clean(entry["text"]).strip())  # the forwarder's paste: Maestro saw, and prints, this form
    lines = text.split("\n")
    while lines and (lines[0].strip() in pushes or not lines[0].strip()):
        lines.pop(0)
    return "\n".join(lines).strip()


def parse_rows(rows, finished=None):
    """Chat entries from transcript rows, in order. Each has id, kind, at, text, and push/how where they apply. `finished`,
    a dict, gets each reply whose turn has ended, id -> when (epoch seconds of the row that ended it, None without a
    time): a turn_duration row or a later user row that isn't a tool result follows it. A turn that ended with neither,
    as an API error can, ends at the next user row."""
    return fold_steps([step for row in rows for step in row_steps(row)], finished)


def transcript_steps(row, offset, codex, scan):
    """Only the host selects a rollout. Use completed user events and assistant response items,
    never injected user-role instructions, reasoning, tool output or duplicate event text."""
    if not codex:
        return row_steps(row)
    payload = _dict(row.get("payload"))
    kind = payload.get("type")
    at = row.get("timestamp")
    if row.get("type") == "event_msg":
        turn = payload.get("turn_id")
        if kind in ("task_complete", "turn_aborted", "task_started"):
            scan["prompted"] = set()
            if kind == "task_started" and isinstance(turn, str):
                scan["prompted"].add(("started", turn))
            return [("end", _seconds(at))]
        prompt = maestro_lib.codex_prompt_of_fn()
        if not prompt:
            raise maestro_lib.BorrowMissing("codex_prompt_of")
        event = prompt(row, scan.setdefault("prompted", set()))
        if not event or event[1] == "$maestro":
            return []
        source, text, _ = event
        message = {"type": "user", "origin": {"kind": "human"}, "message": {"content": text},
                   "promptSource": "queued" if source == "queued" else "typed"}
    elif row.get("type") == "response_item" and kind == "message" and payload.get("role") == "assistant":
        parts = payload.get("content")
        if not isinstance(parts, list):
            return []
        message = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": part.get("text")} for part in parts if _dict(part).get("type") == "output_text"]}}
    else:
        return []
    # Response items can lack ids. The byte address identifies that message in the retained rollout.
    identity = json.dumps([codex, "codex", offset])
    steps = row_steps(dict(message, timestamp=at, uuid=str(uuid.uuid5(uuid.NAMESPACE_URL, identity))))
    # Keep each Codex response independent. A cold tail can start between commentary
    # and the answer, so the answer must never inherit the commentary's id.
    if message["type"] == "assistant" and steps:
        return [("break",), *steps]
    return [step for step in steps if step[0] != "end"]  # task events own turn boundaries


def row_steps(row):
    """What one row does to the conversation, worked out from the row alone: the costly part of a parse (clean, paste
    unwrapping, push JSON), so ChatLog keeps it per row and works it out only for rows new since its last read. Steps:
    ("end", when) ends the open turn; ("break",) ends the reply rows are joining; ("entry", entry) adds an owner or shell
    entry; ("watch", pushes) records delivered watch text for echo stripping without displaying it;
    ("push", key, entry) adds a push unless one with that key was seen; ("text", id, at, text) is an assistant
    row's text, joined to the open reply or starting one. fold_steps plays them in order."""
    clean = maestro_lib.clean
    at = row.get("timestamp")

    def owner(text, how, queued=False):
        """Every owner message shows. A queued_command attachment and a user row are never merged: no transcript field
        ties them together (ui/docs/state-and-rendering.md, "The conversation"), and a dropped instruction costs more than a rare double."""
        # A paste over 3 lines or 800 characters (the Send box's own messages among them) lands wrapped in
        # <pasted_content id="X">: show the owner's words, not the wrapper.
        if is_watch_paste(text):
            text = maestro_lib.unwrap_paste(text)
        if text.lstrip().startswith(WATCH_HEADER):
            delivered = []
            for line in text.lstrip().splitlines()[1:]:
                try:
                    push = _dict(json.loads(line))
                except (ValueError, RecursionError):
                    continue
                if isinstance(push.get("text"), str):
                    delivered.append({"kind": "push", "text": clean(push["text"])})
            return [("watch", delivered)]
        text = maestro_lib.unwrap_paste_or_same(text, queued)
        if is_hidden_owner_text(text):
            return [("break",)]
        text, attached = photos.split(text)
        return [("break",), ("entry", {"id": "o-" + str(row.get("uuid") or at), "kind": "owner", "at": at,
                                       "text": clean(text), "how": how,
                                       **({"photos": attached} if attached else {})})]

    def pushes(text):
        steps = [("break",)]
        for push in parse_pushes(text):
            digest = hashlib.sha256(push["text"].encode("utf-8", "replace")).hexdigest()[:10]
            steps.append(("push", (push["at"], push["text"]),
                          {"id": "p-" + (push["at"] or str(row.get("uuid"))) + "-" + digest, "kind": "push",
                           "at": push["at"] or at, "push": push["push"], "kinds": push["kinds"], "text": clean(push["text"]),
                           **({"turns": push["turns"]} if push["turns"] else {}),
                           **({"routine": True} if push["routine"] else {})}))
        return steps

    def shell(text):
        """A `!` command's rows, which Claude Code writes with no origin (seen live): the command as the owner's, its
        output as a shell entry. None when the row isn't one of them."""
        command = BASH_INPUT_RE.fullmatch(text)
        if command:
            return [("break",), ("entry", {"id": "o-" + str(row.get("uuid") or at), "kind": "owner", "at": at,
                                           "text": clean("!" + command.group(1)), "how": "shell"})]
        output = BASH_OUTPUT_RE.fullmatch(text)
        if output:
            parts = [html.unescape(part).strip("\n") for part in output.groups()]
            shown = clean("\n".join(part for part in parts if part.strip())) or "(no output)"
            if len(shown) > SHELL_OUTPUT_CHARS:
                shown = shown[:SHELL_OUTPUT_CHARS] + f"\n... ({len(shown) - SHELL_OUTPUT_CHARS} more characters)"
            return [("break",), ("entry", {"id": "s-" + str(row.get("uuid") or at), "kind": "shell", "at": at, "text": shown})]
        return None

    if row.get("isSidechain"):
        return []
    kind = row.get("type")
    if kind == "user":
        message = _dict(row.get("message"))
        content = message.get("content")
        if row.get("isMeta") or row.get("isCompactSummary") or row.get("isVisibleInTranscriptOnly") \
                or "toolUseResult" in row or has_tool_result(content):
            return []  # tool results and meta rows don't end the turn's reply
        end = [("end", _seconds(at))]
        text = content_text(content)
        origin = _dict(row.get("origin")).get("kind")
        if origin is None and isinstance(content, str):
            steps = shell(content)
            if steps is not None:
                return end + steps
        if origin == "task-notification" or text.lstrip().startswith("<task-notification>"):
            return end + pushes(text)
        if origin == "human":
            source = row.get("promptSource") or "typed"
            return end + owner(text, source, queued=source == "queued")
        return end + [("break",)]
    if kind == "system" and row.get("subtype") == "turn_duration":
        return [("end", _seconds(at))]
    if kind == "attachment":
        attachment = _dict(row.get("attachment"))
        if attachment.get("type") != "queued_command":
            return []
        prompt = attachment.get("prompt") if isinstance(attachment.get("prompt"), str) else ""
        a_origin = _dict(attachment.get("origin")).get("kind")
        if a_origin == "task-notification" or prompt.lstrip().startswith("<task-notification>"):
            return pushes(prompt)
        if a_origin == "human":
            return owner(prompt, "queued", queued=True)
        return []
    if kind == "assistant":
        content = _dict(row.get("message")).get("content")
        if not isinstance(content, list):
            return []
        texts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text"
                 and isinstance(b.get("text"), str) and b["text"].strip()]
        if not texts:
            return []
        return [("text", "r-" + str(row.get("uuid") or at), at, clean("\n\n".join(t.strip() for t in texts)))]
    return []


def owner_words(steps, original):
    if original is None:
        return steps
    text, attached = photos.split(original)
    cleaned = maestro_lib.clean(text)
    return [("entry", {**step[1], "text": cleaned, **({"photos": attached} if attached else {})})
            if step[0] == "entry" and step[1]["kind"] == "owner" else step
            for step in steps]


def fold_steps(steps, finished=None):
    """Entries from row_steps' steps, played in order from the first: rows of one turn join into one reply, the same
    push seen twice shows once, and a reply's leading echo of the pushes just before it is dropped. Cheap, and builds
    fresh entries each time, so it runs over every row in the tail on each refresh. `finished` as parse_rows'.
    A turn whose text ends in just "Posted" shows none of its replies, unless the owner wrote during it (#1665)."""
    entries = []
    posted = set()  # the replies of such turns
    owner_wrote = False  # in the open turn
    reply = None  # the reply entry rows of this turn are joining
    turn = []  # the replies of the open turn
    seen_pushes = set()
    delivered = []

    def hide_posted():
        if turn and not owner_wrote and POSTED_RE.search(turn[-1]["text"]):
            posted.update(entry["id"] for entry in turn)

    for step in steps:
        op = step[0]
        if op == "end":
            if finished is not None:
                finished.update((entry["id"], step[1]) for entry in turn)
            hide_posted()
            turn.clear()
            owner_wrote = False
            delivered.clear()
            reply = None  # the next turn's text is a reply of its own, never joined to this one's
        elif op == "break":
            reply = None
        elif op == "watch":
            reply = None
            delivered.extend(step[1])
        elif op == "entry":
            delivered.clear()
            owner_wrote = owner_wrote or step[1]["kind"] == "owner"
            entries.append(dict(step[1]))
        elif op == "push":
            if step[1] in seen_pushes:
                continue
            seen_pushes.add(step[1])
            entries.append(dict(step[2]))
        else:
            _op, reply_id, at, text = step
            if reply is None and delivered:
                text = strip_push_echo(text, delivered)
                if not text:
                    continue
                delivered.clear()
            if reply is None and entries and entries[-1]["kind"] == "push":
                text = strip_push_echo(text, entries)
                if not text:
                    continue
            if reply is not None:
                reply["text"] += "\n\n" + text
                reply["at"] = at or reply["at"]
            else:
                reply = {"id": reply_id, "kind": "reply", "started_at": at, "at": at, "text": text}
                entries.append(reply)
                turn.append(reply)
    hide_posted()  # the open turn's
    return [entry for entry in entries if entry["id"] not in posted]


def owner_in_turn(steps):
    """Whether the owner wrote in the newest turn, given every step newest first: Trakker is answering them (#1665)."""
    for step in steps:
        if step[0] == "end":
            return False
        if step[0] == "entry" and step[1]["kind"] == "owner":
            return True
    return False


# ---- The forwarder's pushes, from its inbox

INBOX_STORE_ROWS = 5000  # the newest store rows a whole-transcript read takes


def inbox_store_chunks(path, since=None):
    """The inbox's lines from maestro.db, read only, when its meta says the inbox is there and the inbox's path (the
    snapshot's folder) is the store's; else none. Since: only lines at or after that time."""
    store = maestro_lib.store_path()
    if os.path.dirname(os.path.realpath(path)) != os.path.dirname(os.path.realpath(store)) or not os.path.exists(store):
        return []
    try:
        conn = sqlite3.connect(f"file:{urllib.parse.quote(store)}?mode=ro", uri=True, timeout=1)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'inbox'").fetchone()
            if not row or row[0] != "store":
                return []
            if since is not None:
                from datetime import datetime, timezone
                at = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                found = conn.execute("SELECT body FROM inbox WHERE at >= ? ORDER BY seq", (at,)).fetchall()
            else:
                found = conn.execute("SELECT body FROM (SELECT seq, body FROM inbox ORDER BY seq DESC LIMIT ?) "
                                     "ORDER BY seq", (INBOX_STORE_ROWS,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None  # distinguish a failed read from an empty inbox
    return [body.encode("utf-8", "replace") for (body,) in found]


def inbox_markers(path, since=None):
    """The forwarder's pushes (#32), from its inbox in maestro.db, as push entries. Monitor's pushes come from the
    transcript; under the forwarder they come from here. Return None on a store read error so chat can retry."""
    chunks = inbox_store_chunks(path, since)
    return push_markers(chunks, since) if chunks is not None else None


def push_markers(chunks, since=None):
    markers = []
    for chunk in chunks:
        try:
            push = json.loads(chunk.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(push, dict) or not isinstance(push.get("text"), str) or not isinstance(push.get("at"), str):
            continue
        if since is not None and (_seconds(push["at"]) or 0) < since:
            continue
        text = maestro_lib.clean(push["text"])
        digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:10]
        markers.append({"id": "p-" + push["at"] + "-" + digest, "kind": "push", "at": push["at"],
                        "push": push.get("push") if push.get("push") in ("urgent", "line") else "line",
                        "kinds": [k for k in push.get("kinds") or [] if isinstance(k, str)], "text": text,
                        **({"turns": push_turns(push)} if push_turns(push) else {}),
                        **({"outage": push["outage"]} if isinstance(push.get("outage"), str) else {}),
                        **({"routine": True} if routine_train(push) else {})})
    return markers


def strip_merged_echoes(entries):
    """After the inbox's pushes are merged in: a reply's leading lines that repeat the pushes just before it are dropped,
    as strip_push_echo does for Monitor's pushes, which are in the transcript already when the rows are parsed."""
    out = []
    for entry in entries:
        if entry.get("kind") == "reply" and out and out[-1].get("kind") == "push":
            text = strip_push_echo(entry["text"], out)
            entry = dict(entry, text=text) if text != entry["text"] else entry
            if not text:
                continue
        out.append(entry)
    return out


# #397: the release train's routine information. Trakker reads it and says what matters; the chat leaves out a push whose
# kinds are only these, unless it's urgent. A failure, a hold, a block or any other kind beside them still shows.
ROUTINE_TRAIN_KINDS = frozenset(("release_notice", "deployed", "release_batch", "release_wave"))  # release_wave: #716


def routine_train(push):
    """Whether a push, as the watch wrote it, is only routine release-train information (#397), so the chat leaves it
    out. On any doubt it shows: a batch line that skipped or blocked a PR, or doesn't say, and a deploy "not verified"
    (verified_fields' words: the controller's facts contradict it). Quiet-wake lines (#958 item 2) aren't left
    out here. The page itself then shows only urgent pushes (#1665, shownInChat)."""
    if push.get("quiet_wake"):
        return False
    kinds = push.get("kinds")
    if push.get("push") == "urgent" or not isinstance(kinds, list) or not kinds or not set(kinds) <= ROUTINE_TRAIN_KINDS:
        return False
    if "release_batch" in kinds and not (push.get("skipped") == [] and push.get("blocked") == []):
        return False
    return not ("deployed" in kinds and "not verified" in push.get("text", ""))


# #496: the kinds of a "finished a turn, needs reading" push (bin/maestro's READ_PUSH_KINDS). A line of only these shows
# as handled once Trakker has dealt with its turns; any other kind beside them keeps it as it is.
READ_PUSH_KINDS = frozenset(("turn", "turn_question", "review_finished"))


def push_turns(push):
    """The turns a push names, as the watch wrote them ([{session_id, turn}], #496), or [] when it names none or any
    one is malformed: then the push clears only by a reply."""
    turns = push.get("turns")
    if not isinstance(turns, list) or not all(
            isinstance(t, dict) and isinstance(t.get("session_id"), str) and isinstance(t.get("turn"), str) for t in turns):
        return []
    return [{"session_id": t["session_id"], "turn": t["turn"]} for t in turns]


FORWARDER_STUCK = ["forwarder_stuck"]


def mark_handled(entries, unread, forwarder=None):
    """Each "needs reading" push Trakker has dealt with, with `handled` (#496). `unread` is (when the status read began,
    {session id: [turns still to read]}) for each session status could list whole, or None with no status.

    A push that names its turns is handled once every one is off its session's list in a status read that began after
    the push: Trakker marked it, or the owner replied after it. A session status can't list whole (unreadable, cut
    short, gone) keeps it. One from before the watch named turns is handled once a reply of Trakker's starts after it.
    An urgent push, or one with any other kind in it, is never handled, but for the forwarder's outage line (#1095).
    `forwarder` is data.forwarder_outage's. The line stays urgent only while status says the forwarder is parked in
    the outage it names; any other is a record, a handled line. With no word from status, it's as it came."""
    began, lists = unread if unread else (None, None)
    out = []
    for index, entry in enumerate(entries):
        if entry.get("kind") == "push" and entry.get("kinds") == FORWARDER_STUCK and forwarder:
            current = not forwarder["reading"] and forwarder["outage"] is not None \
                and entry.get("outage") == forwarder["outage"]
            stale = forwarder["reading"] or (forwarder["outage"] is not None and not current)
            out.append(dict(entry, push="line", handled=True) if stale else entry)
            continue
        if (entry.get("kind") != "push" or entry.get("push") != "line" or not entry.get("kinds")
                or not set(entry["kinds"]) <= READ_PUSH_KINDS):
            out.append(entry)
            continue
        at = _seconds(entry.get("at"))
        if entry.get("turns"):
            handled = (at is not None and began is not None and began > at and isinstance(lists, dict)
                       and all(isinstance(lists.get(t["session_id"]), list) and t["turn"] not in lists[t["session_id"]]
                               for t in entry["turns"]))
        else:
            handled = at is not None and any(
                later.get("kind") == "reply" and (_seconds(later.get("started_at") or later.get("at")) or 0) > at
                for later in entries[index + 1:])
        out.append(dict(entry, handled=True) if handled else entry)
    return out


def merge(entries, markers):
    """Markers placed by time among transcript entries, which keep their own order."""
    out = list(entries)
    known = {entry["id"] for entry in entries}
    for marker in sorted(markers, key=lambda m: _seconds(m["at"]) or 0):
        if marker["id"] in known:
            continue  # a push both Monitor and the inbox carry shows once
        moment = _seconds(marker["at"]) or 0
        index = len(out)
        while index > 0 and (_seconds(out[index - 1].get("started_at") or out[index - 1]["at"]) or 0) > moment:
            index -= 1
        out.insert(index, marker)
    return out


def store_revision():
    """The main database and WAL together identify the store seen by this refresh."""
    path = maestro_lib.store_path()
    revision = []
    for filename in (path, path + "-wal"):
        try:
            info = os.stat(filename)
            revision.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        except OSError:
            revision.append(None)
    return tuple(revision)


class ChatLog:
    """The conversation, re-read when Maestro's transcript or the forwarder's inbox changes. Each entry gets a seq when it's new or
    changes, so the page asks only for what's changed since its last seq.

    A refresh builds the whole next state aside and publishes it as one immutable snapshot (one attribute bound in one
    step), so a poll sees the old snapshot or the new one, never a new seq beside old entries. Refreshes are serialized.
    The snapshot carries its mark, as read_tail gives it: how far into the transcript its entries go. The outbox is shown against
    it (Sender.view, #89).

    The transcript's tail is kept between refreshes, each row as its row_steps (read_transcript): a transcript that grew
    in place is read, decoded and worked out only from where the last read stopped, and one that didn't change isn't
    read at all. The fold replays every kept row on each refresh, so the entries are what a full read gives."""

    def __init__(self):
        self.snapshot = (0, (), {}, None, None, False)  # (seq, entries, id -> (seq, json), mark, session_id, loaded)
        self.refreshing = threading.Lock()
        self.key = None
        self.error = None
        self.path = None
        self.tail = None  # the last read_transcript
        self.base = []  # the last refresh's entries before mark_handled, and the `unread` it was given (#496)
        self.unread = None
        self.forwarder = None
        self.finished = frozenset()  # reply ids whose turn has ended, as of the last refresh
        self.answering = False  # the newest turn holds something the owner wrote, as of the last refresh

    @property
    def seq(self):
        return self.snapshot[0]

    @property
    def entries(self):
        return list(self.snapshot[1])

    @property
    def loaded(self):
        return self.snapshot[5]

    def refresh(self, transcript_path, inbox_file=None, unread=None, session_id=None,
                ride_along_words=None, forwarder=None, codex=None):
        with self.refreshing:
            try:
                t_stat = os.stat(transcript_path) if transcript_path else None
            except OSError as error:
                self.error = f"can't read Maestro's transcript: {error}"
                return
            store_key = store_revision()
            transcript_key = ((t_stat.st_dev, t_stat.st_ino, t_stat.st_size, t_stat.st_mtime_ns) if t_stat else None)
            key = (codex, session_id, transcript_path, transcript_key, store_key)
            if key == self.key:
                if (unread, forwarder) != (self.unread, self.forwarder):
                    # only a push's handled mark moves (#496, #1095): nothing is read again
                    self.unread, self.forwarder = unread, forwarder
                    self.apply(mark_handled(self.base, unread, forwarder), self.snapshot[3], session_id)
                return
            try:
                tail = self.read_transcript(transcript_path, t_stat, codex) if transcript_path else None
            except maestro_lib.BorrowMissing as missing:
                # No row is shown without clean: the snapshot stays as it was (every entry in it was cleaned), the
                # page shows "conversation unavailable", and the next refresh tries again. The kept tail stays as it
                # was too, so those rows are read again.
                self.error = f"conversation unavailable: {missing}"
                return
            lines = tail["lines"] if tail else []
            whole = tail is None or tail["start"] == 0
            mark = {"path": tail["path"], "inode": tail["inode"], "device": tail["device"], "offset": tail["end"]} \
                if tail else None
            finished = {}
            words = ride_along_words(mark) if mark and ride_along_words is not None else {}
            entries = fold_steps((step for offset, _when, steps in lines
                                  for step in owner_words(steps, words.get(offset))), finished)
            if tail:
                self.tail = tail
            first = None
            if not whole:
                times = [when for _offset, when, _steps in lines if when]
                first = min(times) if times else None
            markers = inbox_markers(inbox_file, since=first) if inbox_file else []
            # Routine train pushes go after the echo strip, so Trakker's echo of one still leaves its reply.
            merged = [entry for entry in strip_merged_echoes(merge(entries, markers or [])) if not entry.get("routine")]
            self.finished = frozenset(finished)
            self.answering = owner_in_turn(step for _offset, _when, steps in reversed(lines) for step in reversed(steps))
            self.base = merged
            self.unread, self.forwarder = unread, forwarder
            self.apply(mark_handled(self.base, unread, forwarder), mark, session_id)
            self.key = key if markers is not None else None
            self.path = transcript_path
            self.error = None

    def read_transcript(self, path, info, codex=None):
        """The transcript's tail, from tail_front on: {path, inode, device, size, mtime, start, end, lines}, each line
        (offset, when, row_steps) for a row starting past `start` (the cut first line dropped), `end` just past the last
        whole line. Built from the last read (self.tail) where that's safe: unchanged (`info`, the refresh's stat, matches
        it), nothing is read; grown in place (same file, larger, and the byte before the last read's end still a new
        line), only the bytes from that end are read and worked out, and rows the tail's front has passed are dropped.
        Anything else (a shrink, another inode or path, the same size with a new mtime, an append of TAIL_CAP_BYTES or
        more) is read whole: the last TAIL_BYTES, then twice as far back each time until the read covers tail_front. Kept
        by refresh only once its rows are worked out: a BorrowMissing leaves the last read in place."""
        tail = self.tail
        if tail and tail.get("codex") != codex:
            tail = None
        if tail is not None and (tail["path"], tail["inode"], tail["device"], tail["size"], tail["mtime"]) \
                == (path, info.st_ino, info.st_dev, info.st_size, info.st_mtime_ns):
            return tail

        def worked_out(rows, scan):
            return [(offset, _seconds(row.get("timestamp")), transcript_steps(row, offset, codex, scan))
                    for offset, row in rows]

        with open(path, "rb") as handle:
            info = os.fstat(handle.fileno())
            size = info.st_size
            lines = None
            if tail is not None and (tail["path"], tail["inode"], tail["device"]) == (path, info.st_ino, info.st_dev) \
                    and size > tail["size"] and tail["end"] > max(0, size - TAIL_CAP_BYTES):
                handle.seek(tail["end"] - 1)
                raw = handle.read(size - tail["end"] + 1)
                if raw[:1] == b"\n":
                    new, end = whole_lines(raw[1:], tail["end"], False)
                    scan = dict(tail["scan"])
                    if "prompted" in scan:
                        scan["prompted"] = scan["prompted"].copy()
                    lines = tail["lines"] + worked_out(new, scan)
                    start = tail_front(lines, size)
                    if start < tail["start"]:
                        lines = None  # a "Posted" hid messages that had counted: older ones, already dropped, show again
            window = TAIL_BYTES
            while lines is None:
                read_from = max(0, size - window)
                handle.seek(read_from)
                new, end = whole_lines(handle.read(size - read_from), read_from, read_from > 0)
                scan = {}
                found = worked_out(new, scan)
                start = tail_front(found, size)
                if start >= read_from:
                    lines = found
                window = min(window * 2, TAIL_CAP_BYTES)
        if start > 0:
            drop = 0
            while drop < len(lines) and lines[drop][0] <= start:
                drop += 1
            lines = lines[drop:]
        return {"path": path, "inode": info.st_ino, "device": info.st_dev, "size": size, "mtime": info.st_mtime_ns,
                "start": start, "end": end, "lines": lines, "codex": codex, "scan": scan}

    def apply(self, entries, mark=None, session_id=None):
        seq, _old_entries, old_seqs, _old_mark, old_session, _old_loaded = self.snapshot
        if session_id != old_session:
            old_seqs = {}
        seqs = {}
        for entry in entries:
            blob = json.dumps(entry, sort_keys=True)
            old = old_seqs.get(entry["id"])
            if old is None or old[1] != blob:
                seq += 1
                seqs[entry["id"]] = (seq, blob)
            else:
                seqs[entry["id"]] = old
        self.snapshot = (seq, tuple(entries), seqs, mark, session_id, True)  # the one publish

    def read_snapshot(self, after):
        """(view, mark, entries) from one immutable snapshot: rows, readiness, and transcript mark together."""
        seq, entries, seqs, mark, session_id, loaded = self.snapshot  # one read: a consistent snapshot
        changed = [dict(e, seq=seqs[e["id"]][0]) for e in entries if seqs[e["id"]][0] > after]
        view = {"seq": seq, "order": [e["id"] for e in entries], "entries": changed,
                "session_id": session_id, "loading": not loaded and seq == 0}
        return view, mark, list(entries)

    def read(self, after):
        """(view, mark) from one snapshot: the entries changed since `after`, and how far into the transcript they go."""
        view, mark, _entries = self.read_snapshot(after)
        return view, mark

    def since(self, after):
        return self.read(after)[0]
