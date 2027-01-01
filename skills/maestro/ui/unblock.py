"""Owner snapshots and audited, single-action replies to blocked agents, and to unknown ones the owner confirms."""

from collections import deque, OrderedDict
import difflib
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
from time import sleep

import maestro_lib
from data import page_kind
from rexio import RexRefused, UNBLOCK_KEYS, control_problem, terminal_for, tmux_claude_problem
from sender import now_iso

MAX_CAPTURE = 256 * 1024
MAX_CAPTURE_ROWS = 256
SGR_PREFIX_BYTES = 64
MAX_DIFF_PAIRS = 128 * 128
NOT_BLOCKED = "The agent is no longer confirmed blocked. Nothing was sent."
_SNAPSHOT_CACHE_LIMIT = 64
_snapshot_lock = threading.Lock()
_snapshots = OrderedDict()


def _session_identity(session):
    return [session["session_id"], session["pid"], session["proc_start"], session.get("agent"), session["block"]]
CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")
ESCAPE = re.compile(CONTROL.pattern + r"|\n")
PALETTE = ("#282c34", "#ef747a", "#9cdbac", "#f3ca75", "#a7baff", "#d7a7ef", "#87dbd6", "#edf0f5",
           "#aab4c4", "#ffa5a9", "#baf4c7", "#ffe1a1", "#cbdaff", "#ebc3ff", "#b3f5ef", "#ffffff")
CLAUDE_PERMISSION = re.compile(
    r"^ *Do you want to proceed\?\n"
    r" *(?:❯ +)?1\. Yes\n"
    r"(?: *(?:❯ +)?2\. Yes, (?:don't ask again|and always allow .+(?:\n {5,}\S[^\n]*)*|and switch to auto mode.*)\n)?"
    r"(?: *(?:❯ +)?3\. Yes, and switch to auto mode.*\n)?"
    r" *(?:❯ +)?[234]\. No\n *Esc to cancel(?: · [^\n]+)?\Z", re.MULTILINE,
)


def palette(index):
    if index < 16:
        return PALETTE[index]
    if index < 232:
        red, rest = divmod(index - 16, 36)
        green, blue = divmod(rest, 6)
        return "#" + "".join(f"{(55 + c * 40) if c else 0:02x}" for c in (red, green, blue))
    return "#" + f"{8 + 10 * (index - 232):02x}" * 3


def sgr(style, params):
    items = iter(params.split(";"))
    for value in items:
        if value and not re.fullmatch(r"[0-9]{1,3}", value):
            continue
        code = int(value or "0")
        if code == 0:
            style.clear()
        elif code in (1, 2, 7):
            style[{1: "bold", 2: "dim", 7: "inverse"}[code]] = (code,)
        elif code == 22:
            style.pop("bold", None)
            style.pop("dim", None)
        elif code in (27, 39, 49):
            style.pop({27: "inverse", 39: "fg", 49: "bg"}[code], None)
        elif 30 <= code <= 37 or 90 <= code <= 97:
            style["fg"] = (code,)
        elif 40 <= code <= 47 or 100 <= code <= 107:
            style["bg"] = (code,)
        elif code in (38, 48):
            size = {"5": 1, "2": 3}.get(next(items, ""), 0)
            values = [next(items, "") for _ in range(size)]
            if size and all(re.fullmatch(r"[0-9]{1,3}", n) and int(n) <= 255 for n in values):
                style["fg" if code == 38 else "bg"] = (code, 5 if size == 1 else 2, *map(int, values))


def render_style(style):
    rendered = {}
    for key, (code, *parts) in style.items():
        if key not in ("fg", "bg"):
            rendered[key] = True
        elif not parts:
            rendered[key] = PALETTE[code % 10 + (8 if code >= 90 else 0)]
        elif parts[0] == 5:
            rendered[key] = palette(parts[1])
        else:
            rendered[key] = "#" + "".join(f"{n:02x}" for n in parts[1:])
    return rendered


def advance_style(raw, cut, style):
    reset = max(raw.rfind("\x1b[0m", 0, cut), raw.rfind("\x1b[m", 0, cut))
    start = 0
    if reset >= 0:
        style.clear()
        start = reset + (3 if raw[reset + 2] == "m" else 4)
    for match in CONTROL.finditer(raw, start):
        if match.start() >= cut:
            break
        control = match.group()
        if control.startswith("\x1b[") and control.endswith("m"):
            sgr(style, control[2:-1])
        cut = max(cut, match.end())
    return cut


def styled_tail(style, raw):
    seed = ";".join(str(code) for key in sorted(style) for code in style[key])
    return (f"\x1b[{seed}m" if seed else "") + raw


class CaptureTail:
    def __init__(self):
        self.raw = ""
        self.style = {}
        self.clipped = False
        self.line_start = True
        self.context_rows = 0
        self.viewed = ""
        self.full_digest = hashlib.sha256()

    def _drop(self, cut):
        cut = advance_style(self.raw, cut, self.style)
        self.line_start = self.raw[cut - 1] == "\n"
        self.raw = self.raw[cut:]

    def feed(self, text):
        if not text:
            return
        self.full_digest.update(text.encode("utf-8"))
        self.raw += text
        encoded = self.raw[-MAX_CAPTURE:].encode("utf-8")
        limit = MAX_CAPTURE - SGR_PREFIX_BYTES if self.clipped else MAX_CAPTURE
        if len(self.raw) > limit or len(encoded) > limit:
            tail = encoded[-(MAX_CAPTURE - SGR_PREFIX_BYTES):].decode("utf-8", errors="ignore")
            self._drop(len(self.raw) - len(tail))
            self.clipped = True

    def finish(self):
        if self.clipped and not self.line_start:
            line_end = next((m.end() for m in ESCAPE.finditer(self.raw) if m.group() == "\n"), len(self.raw))
            if line_end:
                self._drop(line_end)
        self.raw = self.raw.rstrip()
        if not self.raw:
            return ""

        overlap = maestro_lib.secret_window_lines() - 1
        starts = deque((0,), maxlen=MAX_CAPTURE_ROWS + overlap)
        for match in ESCAPE.finditer(self.raw):
            if match.group() == "\n":
                starts.append(match.end())
        # A byte cut may have lost redaction context. Use its first complete rows for redaction only.
        first = max(len(starts) - MAX_CAPTURE_ROWS, overlap if self.clipped else 0)
        if first >= len(starts):
            return ""
        context = max(0, first - overlap)
        self.context_rows = first - context
        if starts[context]:
            self._drop(starts[context])
        retained = styled_tail(self.style, self.raw)
        if self.context_rows:
            style = self.style.copy()
            cut = advance_style(self.raw, starts[first] - starts[context], style)
            self.viewed = styled_tail(style, self.raw[cut:])
        else:
            self.viewed = retained
        return retained


def screen_lines(screen):
    style, rendered, lines = {}, {}, [[]]

    def add(text):
        if text:
            lines[-1].append(dict(rendered, text=text))

    start = 0
    for match in ESCAPE.finditer(screen):
        add(screen[start:match.start()])
        raw = match.group()
        if raw == "\n":
            lines.append([])
        elif raw.startswith("\x1b[") and raw.endswith("m"):
            sgr(style, raw[2:-1])
            rendered = render_style(style)
        elif raw.startswith("\x1b[") and raw.endswith("C") and re.fullmatch(r"[0-9]{0,3}", raw[2:-1]):
            add(" " * min(int(raw[2:-1] or "1"), 300))
        start = match.end()
    add(screen[start:])
    texts = ["".join(span["text"] for span in row) for row in lines]
    while texts and not texts[-1].strip():
        texts.pop()
        lines.pop()
    cleaned = maestro_lib.clean_lines(texts)
    return [row if text == clean else [{"text": clean}] for row, text, clean in zip(lines, texts, cleaned)]


class Refused(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def capture(session, terminal, token):
    agent = page_kind(session)
    if agent is None:
        raise Refused("The page doesn't recognize this agent kind.")
    problem = maestro_lib.target_identity_problem(session)
    if problem:
        raise Refused(problem)
    tmux = terminal.screen_form == "sgr"
    if tmux:
        problem = terminal.pane_problem()
        if not problem and agent == "claude":
            problem = tmux_claude_problem(session["pid"], terminal, "The agent")
        if problem:
            raise Refused(problem)

    tail = CaptureTail()
    retained, problem = terminal.capture_vt(tail)
    if problem:
        raise Refused(problem, 503)
    if not isinstance(retained, str):
        raise Refused("The terminal returned an unreadable or oversized snapshot.", 503)

    lines = screen_lines(retained)[tail.context_rows:]
    claude_permission = False
    if agent == "claude":
        # Numbered rows alone don't establish a permission prompt. A question row can hold a draft.
        bottom = ["".join(span["text"] for span in row).rstrip() for row in lines[-16:]]
        claude_permission = bool(CLAUDE_PERMISSION.search("\n".join(line for line in bottom if line)))
    rex_state = None
    if not tmux:
        main, problem = terminal.program_status()
        if problem:
            raise Refused(problem)
        owner = main.get("owner")
        if not isinstance(owner, dict) or owner.get("pid") != session["pid"]:
            raise Refused("The Rex block now holds another process.")
        rex_state = main.get("state")
    state, box = maestro_lib.unblock_screen(
        session, tail.viewed, rex_state, claude_permission=claude_permission,
        front_clipped=tail.clipped or bool(tail.context_rows),
    )
    unsure = maestro_lib.unblock_unsure(session, state)
    truncated = box == "truncated_prompt"
    snapshot = {"at": now_iso(), "lines": lines}
    if truncated:
        window = "tmux pane" if tmux else "Rex window"
        snapshot["truncation_notice"] = f"The start of the command is cut off. Read the full command in the {window} before answering."
    version = None
    if (state == "blocked" or unsure) and (tail.viewed or not tail.clipped):
        # Changes in hidden context can change what redaction shows, so sign it along with the visible rows.
        identity = _session_identity(session)
        signed = [identity, retained]
        if truncated:
            signed.append(tail.full_digest.hexdigest())
        version = hmac.new(token.encode(), json.dumps(signed, sort_keys=True).encode(), hashlib.sha256).hexdigest()
        _remember_snapshot(session["session_id"], version, identity, lines, truncated)
    return {**snapshot, "version": version, "unsure": version is not None and unsure,
            "text_allowed": version is not None and box in ("empty", "draft")}, box


def _remember_snapshot(session_id, version, identity, lines, truncated):
    with _snapshot_lock:
        key = (session_id, version)
        _snapshots[key] = (identity, lines, truncated)
        _snapshots.move_to_end(key)
        while len(_snapshots) > _SNAPSHOT_CACHE_LIMIT:
            _snapshots.popitem(last=False)


def _diff_lines(old_lines, new_lines):
    if old_lines is None:
        return [], []
    old_texts = ["".join(span["text"] for span in row) for row in old_lines]
    new_texts = ["".join(span["text"] for span in row) for row in new_lines]
    start, old_end, new_end = 0, len(old_texts), len(new_texts)
    while start < min(old_end, new_end) and old_texts[start] == new_texts[start]:
        start += 1
    while start < min(old_end, new_end) and old_texts[old_end - 1] == new_texts[new_end - 1]:
        old_end -= 1
        new_end -= 1
    if (old_end - start) * (new_end - start) > MAX_DIFF_PAIRS:
        return [], []
    changed = set()
    removed = []
    diff = difflib.SequenceMatcher(None, old_texts[start:old_end], new_texts[start:new_end], autojunk=False)
    for tag, i1, i2, j1, j2 in diff.get_opcodes():
        i1, i2 = i1 + start, i2 + start
        j1, j2 = j1 + start, j2 + start
        if tag == "insert":
            changed.update(range(j1, j2))
        elif tag == "replace":
            changed.update(range(j1, j2))
            removed.append({"before": j1, "lines": old_texts[i1:i2]})
        elif tag == "delete":
            removed.append({"before": j1, "lines": old_texts[i1:i2]})
    if not changed and not removed and old_lines != new_lines:
        for idx, (old_row, new_row) in enumerate(zip(old_lines, new_lines)):
            if old_row != new_row:
                changed.add(idx)
    return sorted(changed), removed


def read(session, token):
    try:
        snap, _box = capture(session, terminal_for(session["block"]), token)
        return 200, snap
    except Refused as error:
        return error.status, {"error": str(error)}
    except (RexRefused, maestro_lib.BorrowMissing) as error:
        return 503, {"error": str(error)}


def audit(event, name="ui-unblock.jsonl"):
    path = os.path.join(maestro_lib.state_dir(), name)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Not a private audit file")
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(json.dumps(dict(event, at=now_iso())) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def send(session, token, body, login):
    key, text = body.get("key"), body.get("text")
    if "key" in body:
        if not isinstance(key, str) or key not in UNBLOCK_KEYS or "text" in body:
            return 400, {"error": "Choose exactly one of 1, 2, 3, 4, Enter, Esc or an arrow."}
    elif not isinstance(text, str) or not text.strip():
        return 400, {"error": "Type a reply or choose a key."}
    else:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if len(text) > 4000 or control_problem(text):
            return 400, {"error": "Replies must be at most 4,000 characters, with no control characters."}

    version = body.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{64}", version):
        return 400, {"error": "Refresh the snapshot before sending."}
    allow_screen_change = body.get("allow_screen_change", False)
    if not isinstance(allow_screen_change, bool):
        return 400, {"error": "allow_screen_change must be true or false."}
    try:
        terminal = terminal_for(session["block"])
        path = maestro_lib.target_lock_path(session["session_id"], session["block"]["block"])
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except (OSError, RexRefused, maestro_lib.BorrowMissing):
        return 503, {"error": "The terminal or its send lock isn't available."}
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 409, {"error": "Another send is in progress for this agent."}
        snap, box = capture(session, terminal, token)
        if snap["version"] is None:
            return 409, {"error": NOT_BLOCKED, "snapshot": snap}
        prev_lines = None
        if version != snap["version"]:
            with _snapshot_lock:
                cached = _snapshots.get((session["session_id"], version))
            prev_identity, prev_lines, prev_truncated = cached if cached is not None else (None, None, False)
            if prev_identity != _session_identity(session):
                return 409, {
                    "error": "The agent restarted or the snapshot expired. Refresh and check the prompt before sending again.",
                    "snapshot": snap,
                }
            require_review = prev_truncated or box == "truncated_prompt"
            if not allow_screen_change or require_review:
                changed, removed = _diff_lines(prev_lines, snap["lines"])
                snapshot_out = {**snap, "changed_lines": changed}
                if removed:
                    snapshot_out["removed_lines"] = removed
                refusal = {
                    "error": ("The screen changed. Check the marked lines before sending again." if changed or removed
                              else "The screen changed. Review the fresh snapshot before sending again."),
                    "screen_changed": True,
                    "snapshot": snapshot_out,
                }
                if require_review:
                    refusal["requires_fresh_review"] = True
                    refusal["error"] = "The screen changed. Check the new snapshot and any cut-off command in the terminal before sending again."
                return 409, refusal
        if key is None and not snap["text_allowed"]:
            return 409, {"error": "No verified reply box is open. Use the key buttons. Nothing was sent.", "snapshot": snap}
        # An unsure agent's confirmation covers its unread input box too, so it isn't asked again at every key (#1678).
        confirmation = box if box == "draft" or (box == "unknown" and not snap["unsure"]) else None
        needed = "unsure" if snap["unsure"] and body.get("confirm_unsure") is not True else confirmation
        if needed and (needed == "unsure" or body.get("confirm") != needed):
            snapshot_out = snap
            if version != snap["version"]:
                changed, removed = _diff_lines(prev_lines, snap["lines"])
                snapshot_out = {**snap, "changed_lines": changed}
                if removed:
                    snapshot_out["removed_lines"] = removed
            return 409, {"confirmation": needed, "snapshot": snapshot_out}

        argv = terminal.paste_argv(text) if key is None else None
        event = {"id": secrets.token_hex(12), "session_id": session["session_id"], "login": login or "loopback",
                 "key": key, "text": maestro_lib.clean(text) if key is None else None,
                 "confirmation": confirmation}
        if snap["unsure"]:
            event["unsure"] = True
        if allow_screen_change and version != snap["version"]:
            event["screen_changed_override"] = True
            event["expected_version"] = version
            event["actual_version"] = snap["version"]
        try:
            audit(dict(event, step="attempted"))
        except OSError:
            return 503, {"error": "Couldn't record this send. Nothing was sent."}
        error, unsure = None, snap["unsure"]
        if box == "draft" and key is None:
            _out, error = terminal.unblock_key("clear-draft")
            if not error:
                sleep(0.15)
                after_clear, checked = capture(session, terminal, token)
                unsure = unsure and after_clear["unsure"]
                if after_clear["version"] is None:
                    error = "The agent is no longer confirmed blocked. The reply wasn't sent."
                elif after_clear["unsure"] and not snap["unsure"]:
                    error = "Maestro is no longer sure the agent is waiting. The reply wasn't sent."
                elif checked != "empty":
                    error = "Couldn't verify that the draft cleared. The reply wasn't sent."
        if not error:
            _out, error = terminal.unblock_key(key) if key is not None else terminal.paste(argv)
        try:
            audit(dict(event, step="unconfirmed" if error else "sent"))
        except OSError:
            pass  # The durable attempt still records what might have gone.
        if error:
            return 503, {"error": f"{error} Refresh the snapshot before trying again."}
    except Refused as error:
        return error.status, {"error": str(error)}
    except (RexRefused, maestro_lib.BorrowMissing) as error:
        return 503, {"error": str(error)}
    finally:
        os.close(fd)

    sleep(0.35)
    try:
        snap, _box = capture(session, terminal, token)
        # unsure: every read of this send was, so the page may keep the owner's confirmation for the next one.
        return 200, {"sent": True, "snapshot": snap, "unsure": unsure and snap["unsure"]}
    except (Refused, RexRefused, maestro_lib.BorrowMissing):
        return 200, {"sent": True, "error": "Sent, but the new snapshot couldn't be read. Try Refresh."}
