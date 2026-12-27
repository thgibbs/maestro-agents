"""The one write: the owner's message pasted into Maestro's Rex block, with its Enter, as the owner, under a guard.

The outbox (maestro.db's outbox_events) is append-only, under its own flock (`ui-outbox.jsonl.lock`). Each row is one
step of one message. The fold allows each step only from the states listed in ALLOWED_FROM, checked under the lock
before the row is written, so `written` can follow only `requested`: an entry is written to Rex at most once, ever. A
row is committed in one transaction and read back before anything relies on it. A `written` row with nothing
after it is a crash or an unknown result after the claim: "written, unconfirmed". Delivery decides; nothing writes it
again, and the owner can dismiss it.

The write is the relay's paste path (bin/maestro README, "The paste path (R11)"): one `rex block call ... write`, a
bracketed paste of the text and one Enter, its bytes built by bin/maestro's paste_arg. There is no step between the
paste and its Enter, so nothing is left typed and unsent.

The guard, every read fresh and all of them immediately before the claim and the write (#51):
  1. Still Maestro: the session file for its pid holds its session id, and Rex `program_status` is Claude Code owned by
     that pid in a state the guard knows (idle, done, working, blocked). A working Maestro takes the message: Claude Code
     queues a paste made mid-turn and runs it when the turn ends (seen live), as the relay's own pastes do.
  2. The screen decides, on positive evidence: an input box that reads empty by bin/maestro's box_before_typing (a dim
     suggestion counts as empty), and no prompt marker below it. A permission prompt, a question and the folder-trust
     dialog each replace the box (seen live, Claude Code 2.1.322), so no box holds. A prompt marker in the scrollback
     above an empty box is old output, such as Maestro quoting another session's prompt, and doesn't hold.
     When Rex reads blocked or the session file reads waiting while the box is there and empty, the screen is read
     once more after PROMPT_RECHECK_SECONDS, since Rex can lead the prompt it reports by a moment.
  3. The claim (`written`, read back), then the one write. `sent` when it returns, `failed` when it errors.
Any miss holds the message in the outbox, and the reason says what was read and when: Rex's state with its kind,
message and time, the session file's status, and the screen line that held it. Delivery is the pasted row (its
<pasted_content> wrapper set aside), a queued command in Maestro's transcript, or for a ! command its <bash-input> row.

A ! command (#42) runs in Maestro's shell, so it's taken only from the owner's tailnet login, which tailscale serve
vouches for: the server passes that login with the request, it's recorded on the `requested` row, and the attempt
checks it again against the owner before the write. Loopback mode has a token and no login, so it refuses one.
"""

import fcntl
import glob
import hashlib
import json
import os
import re
import sqlite3
import secrets
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from html.parser import HTMLParser

import maestro_lib
import photos
import ride_footer
from rexio import PasteNotAttempted, Rex, RexRefused, control_problem, terminal_for, tmux_claude_problem

# Rex states the guard knows. Each goes on to the screen, which decides: `done` is a finished turn, `idle` never
# prompted, `working` a turn running (a paste queues), `blocked` a prompt Rex reports, which the screen must show.
KNOWN_STATES = ("idle", "done", "working", "blocked")
# Signs a prompt may be opening: Rex `blocked`, or the session file's `waiting` (both read live with a question open).
PROMPT_STATES = ("blocked",)
FILE_PROMPT_STATUSES = ("waiting",)
PROMPT_RECHECK_SECONDS = 1.0
SEEN_CHARS = 160  # how much of a screen line or Rex message a hold reason quotes
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# What a permission prompt or a question dialog draws. With no box on screen, the line that matches is what a hold
# quotes; under an empty box (the footer), any of them holds.
DIALOG_MARKERS = (re.compile(r"Do you want to proceed\?"), re.compile(r"Enter to select"), re.compile(r"Esc to cancel"),
                  re.compile(r"Tab to amend"), re.compile(r"Enter to confirm"), re.compile(r"^\s*\u276f\s*\d+\.\s"))
DIALOG_REACH = 30  # lines from the bottom of the screen that are checked
RULE_RE = re.compile(r"^\s*\u2500{10,}")
DELIVERY_READ_CAP = 8 * 1024 * 1024
LOCK_TIMEOUT_SECONDS = 10

ALLOWED_FROM = {
    "requested": (None,),
    "written": ("requested",),
    "sent": ("written", "typed"),
    "failed": ("written", "typed"),
    "delivered": ("written", "sent", "failed", "typed", "stuck"),
    "cancelled": ("requested",),
    "refused": ("requested",),
    "dismissed": ("written", "sent", "failed", "refused", "typed", "stuck"),
    # From the type-then-Enter path this replaced: read so an old outbox folds as it was, never written again. A `typed`
    # entry still blocks `written` (only `requested` may become it), so an old entry is never sent by the new path.
    "typed": ("requested",),
    "stuck": ("typed",),
}
LEGACY_STEPS = ("typed", "stuck")
# Steps after which the text may have reached Maestro: delivery watches them, and nothing writes them again.
WRITTEN_STATES = ("written", "sent", "failed", "typed", "stuck")
# A sent message its transcript hasn't shown for this long reads "not seen" on the page (#74), not "waiting" forever.
# Delivery still watches it, so a late row (a ! queued behind a long turn runs when the turn ends) still clears it, and
# the owner can dismiss it. Nothing is sent again.
NOT_SEEN_SECONDS = 120


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- What can be typed

# #396: a message over the relay's limit goes to Maestro as a file, up to this many characters, its @path in a short message.
PASTE_FILE_CHARS = 100_000
PASTE_STORE = "chat-pastes"
PASTE_KEEP_SECONDS = 30 * 86400
PASTE_NAME_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.txt$")
PASTE_FIRST_LINE = 200


def prune_pastes(directory, now=None):
    """Paste files older than PASTE_KEEP_SECONDS, by mtime. Only names paste_file makes are touched."""
    now = time.time() if now is None else now
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        path = os.path.join(directory, name)
        try:
            if PASTE_NAME_RE.match(name) and now - os.lstat(path).st_mtime > PASTE_KEEP_SECONDS:
                os.unlink(path)
        except OSError:
            pass


def paste_file(words, text):
    """(message, problem) for a message over the limit (#396): `words`, the owner's text as sent, saved whole to a file of
    its own (0600, in a 0700 folder beside the outbox, named by the time so the files sort), and a two-line message that
    names it: `text`'s first line (the prepared text, so it obeys every paste rule), then the file as an @path. Claude Code
    attaches a file named by an @ before its absolute path, pasted or typed (#72), and the message says to Read it if not.
    Two lines, so it lands unwrapped, as typed."""
    directory = os.path.join(maestro_lib.state_dir(), PASTE_STORE)
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)
        real = os.path.realpath(directory)
        if re.search(r"\s", real):
            return None, f"the paste folder's path holds a space, so it can't be named in a message: {real}"
        prune_pastes(real)
        name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(4) + ".txt"
        path = os.path.join(real, name)
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(words)
    except OSError as error:
        return None, f"the message is over {maestro_lib.max_chars()} characters and couldn't be saved as a file: {error}"
    first = text.split("\n", 1)[0]
    first = first[:PASTE_FIRST_LINE] + "…" if len(first) > PASTE_FIRST_LINE else first
    return f"{first}\nSent as a file, {len(words):,} characters: @{path}{photos.LINE_TAIL}", None


def prepare_text(raw, allow_bang=False, limit=None):
    """(text, problem). The text as it will be pasted. The relay's paste rules, less its header (this is the owner
    typing): CR and CRLF become LF (a CR in a paste would send early); a tab becomes a space (Tab drives completion);
    runs of spaces collapse and each line is trimmed, as compose_relay does. Refused: any control or format character (ESC
    among them, so no escape sequence and no end-of-paste can ride in the text), a leading / (Claude Code runs it as a
    command), a <pasted_content> or </pasted_content> tag (delivery unwraps that shape), and more than bin/maestro's
    MAX_RELAY_CHARS. An @ before a real path attaches that file to Maestro's turn.

    A leading ! is a shell command run in Maestro's session (#42), allowed only when `allow_bang` (the owner's
    authenticated login sent it). It must be one line with a command after the !, and its inner spaces are kept as
    typed, since the shell reads them. Raises maestro_lib.BorrowMissing when the limit is gone. `limit` replaces
    MAX_RELAY_CHARS: Sender.request passes PASTE_FILE_CHARS and sends a longer text as a file (#396)."""
    if not isinstance(raw, str):
        return None, "the message must be text"
    limit = maestro_lib.max_chars() if limit is None else limit
    if len(raw) > 4 * limit:
        return None, f"the message is over {limit} characters"
    text = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    problem = control_problem(text)
    if problem:
        return None, problem
    bang = text.strip().startswith("!")
    if bang:
        if not allow_bang:
            return None, ("a ! command runs in Maestro's shell, so it's taken only from the tailnet page signed in as "
                          "the owner. This page has no signed-in login")
        text = text.strip()
        if "\n" in text:
            return None, "a ! command is one line: Enter would run the first line alone"
        if not text[1:].strip():
            return None, "a ! command needs a command after the !"
    else:
        lines = [re.sub(r" {2,}", " ", line).strip() for line in text.split("\n")]
        while lines and not lines[0]:
            lines.pop(0)
        while lines and not lines[-1]:
            lines.pop()
        text = "\n".join(lines)
    if not text:
        return None, "the message is empty"
    if text[0] == "/":
        return None, "a message can't start with /: Claude Code would run it as a command"
    if re.search(r"</?pasted_content", text, re.I):
        return None, ("the message holds a <pasted_content> tag, which is how Claude Code marks a long paste, so its "
                      "delivery couldn't be told apart. Leave the tag out")
    if len(text) > limit:
        return None, f"the message is over {limit} characters"
    return text, None


def is_bang(text):
    return isinstance(text, str) and text.startswith("!")


def paste_text(text):
    """End a trailing @ token before Enter can go to Claude Code's completion menu (#899)."""
    if not is_bang(text) and re.search(r"(?:^|\s)@\S+\Z", text):
        return text + " "
    return text


WHITESPACE = re.compile(r"\s+")


def shell_key(text):
    """A ! command with every whitespace character removed: what its <bash-input> row is matched on."""
    return WHITESPACE.sub("", text[1:] if is_bang(text) else text)


def shell_matches(content, text):
    """Whether a <bash-input> row's content is this ! command: the same characters once all whitespace is set aside.
    Claude Code writes `<bash-input>`, the command after the ! unescaped, and `</bash-input>`, as its box held the
    command. So the row can keep a space after the ! or not, and a long command can carry the box's line breaks, `\n`
    and an indent, even mid-word, or a space where one was (all seen in Maestro's transcript, Claude Code 2.1.322, #74).
    None of those stops the match."""
    if not (isinstance(content, str) and content.startswith("<bash-input>") and content.endswith("</bash-input>")):
        return False
    inner = content[len("<bash-input>"):-len("</bash-input>")]
    return bool(shell_key(text)) and WHITESPACE.sub("", inner) == shell_key(text)


# ---- The guard's decisions, pure so tests can drive them

def status_problem(main, pid):
    """Rex `program_status` for Maestro's block: still Claude Code, still Maestro's pid, in a state the guard knows.
    `working` and `blocked` don't hold here: the screen decides (#51)."""
    if main is None:
        return "Maestro's block reports no program"
    if main.get("app") != "claude-code":
        return f"Maestro's block runs {main.get('app') or 'something'}, not Claude Code"
    owner = main.get("owner") if isinstance(main.get("owner"), dict) else {}
    if owner.get("pid") != pid:
        return "Maestro's block now holds another process"
    if main.get("state") not in KNOWN_STATES:
        return f"{rex_seen(main)}, a state the page doesn't send into"
    return None


def seconds_since(value):
    """Seconds from an ISO time carrying its offset to now, or None when it can't be read."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return (datetime.now(timezone.utc) - moment).total_seconds()


def utc_clock(value):
    """HH:MM:SSZ for an ISO time carrying its offset, or None."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc).strftime("%H:%M:%SZ")


def quote(text):
    """A screen line or Rex message as a hold reason quotes it: through bin/maestro's clean (secrets redacted), on one
    line, cut at SEEN_CHARS."""
    text = " ".join(maestro_lib.clean(str(text)).split())
    return text if len(text) <= SEEN_CHARS else text[:SEEN_CHARS - 3] + "..."


def rex_seen(main):
    """What Rex said, for a hold reason: "Rex read blocked (question: answer: Which color?) as of 02:08:06Z"."""
    words = f"Rex read {main.get('state')!r}"
    detail = [quote(part) for part in (main.get("kind"), main.get("msg")) if isinstance(part, str) and part.strip()]
    if detail:
        words += " (" + ": ".join(detail) + ")"
    clock = utc_clock(main.get("updated_at"))
    if clock:
        words += f" as of {clock}"
    return words


def box_problem_before(box):
    """None when Maestro's input box reads empty by the relay's own rule (box_before_typing: a dim suggestion counts as
    empty; a typed character, a second line or styling that isn't dim holds). No box at all holds too."""
    if box is None:
        return "Maestro's screen shows no input box, so a dialog may be open"
    problem = maestro_lib.box_before_typing(box)
    if problem:
        return f"Maestro's box isn't empty: {problem}"
    return None


def box_lines(box):
    if box is None:
        return None
    return "".join(char for char, _s, _d in box["content"]).split("\n")


class _Text(HTMLParser):
    """A capture's text. Each top-level white-space: pre container starts a new line, as bin/maestro's ScreenParser
    reads it (#88): Rex puts no newline between them."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("div", "span"):
            container = tag == "div" and "white-space: pre" in (dict(attrs).get("style") or "")
            if container and not self.depth and self.parts and not self.parts[-1].endswith("\n"):
                self.parts.append("\n")
            self.depth += 1

    def handle_endtag(self, tag):
        if tag in ("div", "span") and self.depth:
            self.depth -= 1

    def handle_data(self, data):
        self.parts.append(data)


def screen_lines(screen):
    parser = _Text()
    try:
        parser.feed(screen or "")
        parser.close()
    except Exception:
        return None
    return "".join(parser.parts).split("\n")


def marker_line(lines):
    """The last line that's a prompt's own words (DIALOG_MARKERS), or None."""
    for line in reversed(lines):
        if any(marker.search(line) for marker in DIALOG_MARKERS):
            return line
    return None


# An escape sequence in a tmux capture: CSI (colours and the rest) and OSC (a hyperlink), read out of its text.
SGR_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")


def sgr_lines(screen):
    """A tmux capture-pane -e's lines, as screen_lines gives Rex's html's: its text, escapes taken out."""
    return SGR_ESCAPE.sub("", screen or "").split("\n")


def screen_problem(screen, box, lines=None):
    """None when Maestro's screen shows its input box, empty, with no prompt marker under it. Otherwise what was seen,
    in its own words. No box holds: a permission prompt, a question and the trust dialog each replace it (seen live).
    A marker in the scrollback above an empty box doesn't: it's old output, such as Maestro quoting a prompt, or a
    queued message that starts "1." drawn as "❯ 1." above the box."""
    lines = screen_lines(screen) if lines is None else lines
    if lines is None:
        return "Maestro's screen can't be read"
    if box is None:
        shown = [line for line in lines if line.strip()][-DIALOG_REACH:]
        marker = marker_line(shown)
        if marker is not None:
            return f"Maestro's screen shows a prompt, which Enter would answer: {quote(marker)!r}"
        last = quote(shown[-1]) if shown else ""
        return f"Maestro's screen shows no input box, so a dialog may be open. Its last line reads {last!r}"
    problem = box_problem_before(box)
    if problem:
        typed = quote(" / ".join(box.get("shown") or []))
        return f"{problem} (it reads {typed!r})" if typed else problem
    marker = marker_line(box.get("below") or [])
    if marker is not None:
        return f"Maestro's screen shows a prompt under its input box, which Enter would answer: {quote(marker)!r}"
    return None


def file_status_problem(data, session_id):
    """The session file for Maestro's pid still holds Maestro's session. Its `status` doesn't hold: busy is a turn
    running, where a paste queues, and waiting is a prompt the screen must show (#51)."""
    if not isinstance(data, dict) or data.get("sessionId") != session_id:
        return "Maestro's process now holds another session (/clear or a restart)"
    return None


# ---- The outbox

class Outbox:
    """The outbox: maestro.db's outbox_events, written here with the store's rules (BEGIN IMMEDIATE, WAL, synchronous
    FULL) under the outbox's own flock (ui-outbox.jsonl.lock beside the store). The CLI owns the table: it made it. With
    no maestro.db yet there are no entries, and writes wait for the store. A store that can't be read, or that doesn't
    hold the outbox though ui-outbox.jsonl.archive-* says it was moved in (one put back from before the move), reads as
    no entries and refuses every write, never a fresh outbox whose ids would start again."""

    def __init__(self, path=None, store=None):
        self.path = path or os.path.join(maestro_lib.state_dir(), "ui-outbox.jsonl")  # names the lock and the archives
        self.lock_path = self.path + ".lock"
        self.store = store or os.path.join(os.path.dirname(os.path.abspath(self.path)), "maestro.db")
        self.cache = None  # (key, fold) of the last entries() read
        self.problem = None  # why the last read couldn't be trusted, or None

    def _ensure_dir(self):
        directory = os.path.dirname(self.path)
        if not os.path.isdir(directory):
            os.makedirs(directory, mode=0o700, exist_ok=True)

    def moved(self):
        return bool(glob.glob(glob.escape(self.path) + ".archive-*"))

    def form(self):
        """("store", None); ("none", None) with no maestro.db yet; or (None, why the store can't be trusted)."""
        if not os.path.exists(self.store):
            if self.moved():
                return None, ("the outbox's store, maestro.db, isn't there, and ui-outbox.jsonl.archive-* says the "
                              "outbox was moved into it")
            return "none", None
        meta = {}
        try:
            conn = sqlite3.connect(f"file:{urllib.parse.quote(self.store)}?mode=ro", uri=True, timeout=10)
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if "meta" in tables:
                    meta = dict(conn.execute("SELECT key, value FROM meta"))
            finally:
                conn.close()
        except sqlite3.Error as error:
            return None, f"the outbox's store can't be read: {error}"
        if meta.get("outbox") != "store" and self.moved():
            return None, ("the outbox was moved into maestro.db (ui-outbox.jsonl.archive-* says so), but the store "
                          "doesn't hold it: a store from before the move")
        return "store", None

    def read_rows(self, stat=None):
        """The outbox's rows. `stat`, a list, gets the read's own change key (the store's newest row), or None with no
        store. self.problem says why the last read can't be trusted (for the page);
        a writer uses _read's own answer, never that shared attribute."""
        rows, problem = self._read(stat)
        self.problem = problem
        return rows

    def _read(self, stat=None):
        """(rows, problem)."""
        form, problem = self.form()
        if form is None:
            if stat is not None:
                stat.append(("problem", problem))
            return [], problem
        if form == "store":
            try:
                conn = sqlite3.connect(f"file:{urllib.parse.quote(self.store)}?mode=ro", uri=True, timeout=10)
                try:
                    conn.execute("BEGIN")
                    found = conn.execute("SELECT id, body FROM outbox_events ORDER BY id").fetchall()
                finally:
                    conn.close()
            except sqlite3.Error as error:
                problem = f"the outbox's store can't be read: {error}"
                if stat is not None:
                    stat.append(("problem", problem))
                return [], problem
            if stat is not None:
                stat.append(("store", found[-1][0] if found else 0))
            return self._rows(body for _id, body in found), None
        if stat is not None:
            stat.append(None)
        return [], None

    @staticmethod
    def _rows(lines):
        rows = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row.get("step") in ALLOWED_FROM:
                rows.append(row)
        return rows

    @staticmethod
    def fold(rows):
        """id -> entry. A row whose step isn't allowed from the entry's state is skipped, as the writer would have."""
        entries = {}
        for row in rows:
            entry = entries.get(row["id"])
            state = entry["state"] if entry else None
            if state not in ALLOWED_FROM[row["step"]]:
                continue
            if entry is None:
                if not isinstance(row.get("text"), str):
                    continue
                entry = {"id": row["id"], "text": row["text"], "created_at": row.get("ts"), "steps": []}
                entries[row["id"]] = entry
            entry["state"] = row["step"]
            entry["updated_at"] = row.get("ts")
            entry["steps"].append({k: v for k, v in row.items() if k not in ("id", "text")})
            for key in ("cursor", "reason", "how", "box", "key", "row", "login", "words", "from_page",
                        "sent_text", "ride_ids", "generation", "draft_thread"):
                if key in row:
                    entry[key] = row[key]
        return entries

    def change_key(self):
        """What changes whenever a row is written: the store's newest row, or None with no store."""
        form, problem = self.form()
        if form is None:
            return ("problem", problem)
        if form == "store":
            try:
                conn = sqlite3.connect(f"file:{urllib.parse.quote(self.store)}?mode=ro", uri=True, timeout=10)
                try:
                    return ("store", conn.execute("SELECT max(id) FROM outbox_events").fetchone()[0] or 0)
                finally:
                    conn.close()
            except sqlite3.Error as error:
                return ("problem", str(error))
        return None

    def entries(self):
        """The fold, read again only when a row was written: every chat read and publish asks. Callers only read it.
        The key is the read's own, so a row written after it changes the next key."""
        key = self.change_key()
        cached = self.cache
        if cached is not None and cached[0] == key and not (isinstance(key, tuple) and key and key[0] == "problem"):
            return cached[1]
        stat = []
        entries = self.fold(self.read_rows(stat))
        self.cache = (stat[0], entries)
        return entries

    def append(self, entry_id, step, **fields):
        """Append one step under the lock, after checking it against the fold. Returns (row, problem)."""
        if step in LEGACY_STEPS:
            return None, f"{step} is a step only an older outbox holds, and nothing writes it now"
        self._ensure_dir()
        lock_fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        return None, "the outbox is locked by another writer"
                    time.sleep(0.05)
            form, problem = self.form()
            if form is None:
                return None, problem
            if form == "none":
                return None, ("maestro.db isn't there yet: the forwarder makes it on its first pass, and any queue "
                              "write does")
            rows, problem = self._read()  # fresh under the lock, never the cache: other writers append too
            if problem:
                return None, problem
            entries = self.fold(rows)
            if step == "requested":
                key = fields.get("key")
                if key is not None:
                    same = [e for e in entries.values() if e.get("key") == key]
                    if same:
                        return {"id": same[0]["id"], "step": "requested", "duplicate": True}, None
                numbers = [int(i[1:]) for i in entries if re.fullmatch(r"m\d+", i)]
                entry_id = f"m{max(numbers, default=0) + 1}"
            if step == "written" and set(fields.get("ride_ids") or ()) & reserved_receipts(entries):
                return None, "another send used a ride-along receipt"
            state = entries[entry_id]["state"] if entry_id in entries else None
            if state not in ALLOWED_FROM[step]:
                return None, f"{entry_id} is {state or 'unknown'}, so it can't become {step}"
            row = {"ts": now_iso(), "id": entry_id, "step": step, **fields}
            problem = self._insert(row)
            return (None, problem) if problem else (row, None)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    def _insert(self, row):
        """One row into outbox_events, in one transaction, then read back. None, or why it wasn't written."""
        body = json.dumps(row, ensure_ascii=False).encode("utf-8", "replace").decode("utf-8")
        try:
            conn = sqlite3.connect(self.store, isolation_level=None, timeout=LOCK_TIMEOUT_SECONDS)
        except sqlite3.Error as error:
            return f"the outbox's store can't be opened: {error}"
        try:
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                meta = dict(conn.execute("SELECT key, value FROM meta"))
                if meta.get("outbox") != "store":  # the store's first outbox row: marked, so one put back from before it is told
                    conn.execute("INSERT INTO meta (key, value) VALUES ('outbox', 'store') ON CONFLICT (key) DO UPDATE "
                                 "SET value = excluded.value")
                row_id = (conn.execute("SELECT max(id) FROM outbox_events").fetchone()[0] or 0) + 1
                conn.execute("INSERT INTO outbox_events (id, entry, step, ts, key, body) VALUES (?, ?, ?, ?, ?, ?)",
                             (row_id, row["id"], row["step"], row["ts"],
                              row.get("key") if isinstance(row.get("key"), str) else None, body))
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            stored = conn.execute("SELECT body FROM outbox_events WHERE id = ?", (row_id,)).fetchone()
            if not stored or stored[0] != body:
                return "the outbox row didn't read back whole"
            return None
        except sqlite3.Error as error:
            return f"the outbox write failed: {error}"
        finally:
            conn.close()


# ---- Delivery

def transcript_cursor(path):
    if not path:
        return None
    try:
        with open(path, "rb") as handle:
            info = os.fstat(handle.fileno())
    except OSError:
        return None
    return {"path": path, "offset": info.st_size, "inode": info.st_ino, "device": info.st_dev}


def _row_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") for b in content
                         if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


# Shared with maestro_lib.unwrap_live_paste so delivery matching and chat rendering accept the same outer box spaces.
BOX_SPACES = maestro_lib.BOX_SPACES


def delivery_rows(cursor, text, end=None):
    """[(offset, how)] for each transcript row after the cursor, in the same file, that is this exact text from a human
    hand: a user row ('turn', or 'queued' for promptSource queued) or a human queued_command attachment ('queued').
    Outer horizontal spaces (`BOX_SPACES`) are trimmed before unwrapping: `box_before_typing` treats a space-only draft
    as empty, so a stray space in Claude Code's box can ride outside a paste (#884). A paste over 3 lines or 800
    characters lands wrapped, "\\n\\n<pasted_content id=\"X\">\\n" + text + "\\n</pasted_content id=\"X\">\\n" (seen
    live), so bin/maestro's unwrap_paste sets the wrapper aside first. The text must equal the prepared text or the
    exact paste with its trailing @-completion space. No other whitespace inside a wrapper is ignored. Only
    a row of exactly that live shape is unwrapped (maestro_lib.unwrap_live_paste), and a queued_command attachment of
    the same wrapper with nothing around it, the shape a paste sent mid-turn lands in (#534), or a promptSource queued
    user row in that shape, as it lands once it becomes its own turn (#1038); a typed user row holding a bare
    `<pasted_content ...>` text is matched as it stands. A ! command is confirmed by its own row instead: a user row whose string content is a <bash-input>
    row of this command, all whitespace aside (shell_matches, #74), with no origin, as Claude Code writes it (seen
    live): owner text typed as that tag is a human row and confirms nothing. `end`, an offset, reads only the rows
    that end before it. Raises maestro_lib.BorrowMissing when unwrap_paste is gone."""
    maestro_lib._req("unwrap_paste")
    unwrap = maestro_lib.unwrap_live_paste
    if not cursor or cursor.get("inode") is None:
        return []
    try:
        with open(cursor["path"], "rb") as handle:
            info = os.fstat(handle.fileno())
            if info.st_ino != cursor["inode"] or info.st_size < cursor["offset"]:  # not the device: a reboot renumbers it
                return []
            if cursor.get("codex"):
                if hashlib.sha256(handle.read(cursor["offset"])).hexdigest() != cursor.get("prefix"):
                    return []
            handle.seek(cursor["offset"])
            want = DELIVERY_READ_CAP if end is None else max(0, min(DELIVERY_READ_CAP, end - cursor["offset"]))
            raw = handle.read(want)
    except OSError:
        return []
    if cursor.get("codex"):
        receipt = maestro_lib.codex_turn_receipt_fn()
        at = receipt(raw, text) if receipt else None
        return [(cursor["offset"] + at, "turn")] if at is not None else []
    found = []
    offset = cursor["offset"]
    shell = is_bang(text)
    expected = (text, paste_text(text))
    for line in raw.split(b"\n"):
        here = offset
        offset += len(line) + 1
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):  # this read runs inside a page poll too: one bad row mustn't fail it
            continue
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        origin = row.get("origin") if isinstance(row.get("origin"), dict) else {}
        if shell:
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            if (row.get("type") == "user" and not row.get("isMeta") and row.get("origin") is None
                    and shell_matches(message.get("content"), text)):
                found.append((here, "shell"))
            continue
        if row.get("type") == "user" and origin.get("kind") == "human":
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            queued = row.get("promptSource") == "queued"
            if unwrap(_row_text(message.get("content")).strip(BOX_SPACES), queued=queued) in expected:
                found.append((here, "queued" if queued else "turn"))
        elif row.get("type") == "attachment":
            attachment = row.get("attachment") if isinstance(row.get("attachment"), dict) else {}
            a_origin = attachment.get("origin") if isinstance(attachment.get("origin"), dict) else {}
            if (attachment.get("type") == "queued_command" and a_origin.get("kind") == "human"
                    and isinstance(attachment.get("prompt"), str)
                    and unwrap(attachment["prompt"].strip(BOX_SPACES), queued=True) in expected):
                found.append((here, "queued"))
    return found


def sent_text(entry):
    return entry.get("sent_text", entry["text"])


def reserved_receipts(entries):
    return {ident for entry in entries.values() for ident in entry.get("ride_ids", ())}


def assign_deliveries(entries, consumed=(), mark=None):
    """{entry id: (row offset, how)} for the entries the transcript proves delivered. Each transcript row confirms at most one entry.

    Entries with the same text in the same file are taken oldest first (by their cursor). A matching row that lies
    before the next such entry's cursor can only be the older entry's. A row after it could be either's, so it's
    used only when there are rows enough for every entry from that one on; otherwise those entries stay unresolved
    until more rows arrive. An entry marked `ghost` (typed once, then dismissed) still takes part: its cursor counts and
    it takes a row in its turn, so it keeps a same-text row from resolving to anyone else, but it's never returned as
    delivered. `consumed` holds (path, inode, offset) of rows that already
    confirmed an earlier entry: they confirm nothing else.

    `mark` (chat.read_tail's) asks which entries have their row among the chat's rows, for the page (#89): only rows in
    that file and below its offset count. Same-text entries that could take one row between them then don't wait: the
    row is one of theirs, and the oldest shows it. With a dismissed entry among them they still wait, since the row may
    be the dismissed one's, and a live send is never shown received on a row that may not be its own."""
    groups = {}
    for entry in entries:
        cursor = entry.get("cursor") or {}
        # ! commands that differ only in whitespace match the same rows, so they're one group, taken oldest first.
        outgoing = sent_text(entry)
        text = "!" + shell_key(outgoing) if is_bang(outgoing) else outgoing
        key = (cursor.get("path"), cursor.get("inode"), text, cursor.get("offset") if cursor.get("codex") else None)
        groups.setdefault(key, []).append(entry)
    delivered = {}
    for group in groups.values():
        group = [e for e in group if (e.get("cursor") or {}).get("offset") is not None]
        if not any(not e.get("ghost") for e in group):
            continue  # only ghosts: nothing to resolve, and no read
        group.sort(key=lambda e: (e["cursor"]["offset"], int(e["id"][1:])))
        if not group:
            continue
        first = group[0]["cursor"]
        if mark is not None and (first.get("path"), first.get("inode")) != (mark.get("path"), mark.get("inode")):
            continue  # none of the chat's rows are in this file
        rows = delivery_rows(first, sent_text(group[0]), None if mark is None else mark["offset"])
        wait = mark is None or any(e.get("ghost") for e in group)
        used = {offset for path, inode, offset in consumed if (path, inode) == (first["path"], first["inode"])}
        for index, entry in enumerate(group):
            start = entry["cursor"]["offset"]
            mine = [r for r in rows if r[0] >= start and r[0] not in used]
            if not mine:
                break  # later entries can't be resolved past an unresolved older one
            following = group[index + 1:]
            if wait and following and mine[0][0] >= following[0]["cursor"]["offset"]:
                # The row is past the next entry's cursor: it could be that entry's. Only rows enough for all of them
                # settle it; otherwise leave them all for now.
                if len(mine) < len(following) + 1:
                    break
            used.add(mine[0][0])
            if not entry.get("ghost"):
                delivered[entry["id"]] = mine[0]
    return delivered


def candidates(entries, skip=None):
    """(pending, consumed) for assign_deliveries from a folded outbox: every entry that may have reached Maestro and
    isn't delivered (but `skip`, the one being written), each one dismissed after it was written marked `ghost`; and
    the rows delivered entries already took."""
    pending = [e for e in entries.values() if e["state"] in WRITTEN_STATES and e["id"] != skip]
    # Written once, then dismissed: still a candidate, so its row can't be handed to a same-text entry.
    pending += [dict(e, ghost=True) for e in entries.values()
                if e["state"] == "dismissed" and any(step.get("step") in ("written", "typed") for step in e["steps"])]
    consumed = {((e.get("cursor") or {}).get("path"), (e.get("cursor") or {}).get("inode"), e.get("row"))
                for e in entries.values() if e["state"] == "delivered" and e.get("row") is not None}
    return pending, consumed


def past(entry, mark):
    """Whether a delivered entry's row is in the chat snapshot's file, at or past its mark: delivered, not yet shown."""
    cursor = entry.get("cursor") or {}
    return (bool(mark) and entry.get("row") is not None
            and (cursor.get("path"), cursor.get("inode")) == (mark["path"], mark["inode"])
            and entry["row"] >= mark["offset"])


# ---- The sender

class Sender:
    """Works the outbox: one entry at a time, oldest first. `maestro` is a callable returning Maestro's target:
    {session_id, pid, block: {rex_session, block, maybe backend and pane_pid}, transcript_path}, or None when it isn't
    known. `owner` is the tailnet
    login a ! command must come from; None (loopback mode) takes none."""

    def __init__(self, outbox, maestro, rex_factory=Rex, sessions_dir=None, interval=2.0, owner=None, tmux_factory=None,
                 ride_alongs=None):
        self.delivery = None
        self.ride_alongs = ride_alongs
        self.outbox = outbox
        self.owner = owner
        self.maestro = maestro
        self.rex_factory = rex_factory
        self.tmux_factory = tmux_factory  # None: rexio.Tmux, for Maestro in a tmux pane (docs/windows-plan.md step 8)
        self.sessions_dir = sessions_dir
        self.interval = interval
        self.holds = {}  # id -> {"reason", "at"}: the latest reason a waiting entry wasn't written
        self.active = None  # the id being written now, so a `written` row reads "sending", not "written, unconfirmed"
        self.lock = threading.Lock()  # one attempt at a time in this process
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.last_error = None
        self.received_cache = None  # (key, result) of the last received() read

    # -- requests from the page

    def bang_allowed(self, login):
        return isinstance(self.owner, str) and bool(self.owner) and login == self.owner

    def request(self, raw, key=None, login=None, from_page=False):
        """Queue a message. `key` is the page's idempotency key: a second request with the same key, a retry or a
        double press, returns the first entry's id and queues nothing. Refused, with nothing queued, when Send can't
        work because bin/maestro lost a name it borrows. `login` is the request's authenticated tailnet login, which
        the server has already checked is the owner's; only with it may the text be a ! command, and it's recorded
        on that entry's `requested` row."""
        if key is not None and not (isinstance(key, str) and KEY_RE.match(key)):
            return None, "bad idempotency key"
        unavailable = maestro_lib.send_unavailable()
        if unavailable:
            return None, unavailable
        try:
            limit = maestro_lib.max_chars()
            text, problem = prepare_text(raw, allow_bang=self.bang_allowed(login), limit=PASTE_FILE_CHARS)
            long = not problem and len(text) > limit
            if self.delivery and not problem and (long or is_bang(text) or "@" in text):
                return None, "Codex accepts plain text only, without commands or file references"
            if long:
                text, problem = self.as_file(raw, text, limit)
        except maestro_lib.BorrowMissing as missing:
            return None, f"Send unavailable: {missing}"
        if problem:
            return None, problem
        fields = {"text": text}
        if self.delivery:
            target = self.maestro()
            if not target:
                return None, "managed coordinator unavailable"
            fields["generation"] = target["generation"]
        elif self.maestro and (target := self.maestro()) and target.get("session_id"):
            fields["draft_thread"] = target["session_id"]
        if from_page and not is_bang(text):
            fields["from_page"] = True
        if key is not None:
            fields["key"] = key
        if is_bang(text):
            fields["login"] = login
        row, problem = self.outbox.append(None, "requested", **fields)
        if problem:
            return None, problem
        self.wake.set()
        return row["id"], None

    def as_file(self, raw, text, limit):
        """(text, problem) for a prepared text over `limit` (#396): the owner's words go to a file and the message names
        it, its photo lines kept after it, as it was. A ! command isn't a message, so it's still refused."""
        if is_bang(text):
            return None, f"the message is over {limit} characters"
        words, ids = photos.split(raw)
        message, problem = paste_file(words.strip(), text)
        if problem:
            return None, problem
        message, problem = photos.message(message, ids)
        if problem:
            return None, problem
        return prepare_text(message)

    def cancel(self, entry_id):
        """Cancel a waiting message, or dismiss one written and unconfirmed, sent and not seen, failed, refused, or typed
        and not sent by the old path. The outbox lock decides a race with the sender's claim; a dismissal waits for any attempt in
        flight, so it never lands mid-write. Dismissing never sends anything."""
        entry = self.outbox.entries().get(entry_id)
        if entry is None:
            return "no such message"
        if entry["state"] == "requested":
            _row, problem = self.outbox.append(entry_id, "cancelled")
            if problem is None:
                self.holds.pop(entry_id, None)
            return problem
        with self.lock:
            _row, problem = self.outbox.append(entry_id, "dismissed")
            return problem

    def view(self, mark=None):
        """Entries the page shows: everything not delivered, cancelled or dismissed. With `mark`, the chat snapshot's
        (chat.read_tail), the outbox is shown against that snapshot so a send shows once (#89): an entry whose row is
        below the mark is the snapshot's owner bubble now, so it isn't pending too, delivered yet or not; and a delivered
        entry whose row is past the mark stays pending, as sent, until the snapshot shows its row. Without a mark, as
        before: delivered entries are gone and the rest pending."""
        entries = self.outbox.entries()
        received = self.received(entries, mark) if mark else {}
        shown = []
        for entry in entries.values():
            state = entry["state"]
            if state in ("cancelled", "dismissed") or entry["id"] in received:
                continue
            if state == "delivered":
                if past(entry, mark):  # in the transcript, not yet in what the page was given
                    shown.append({"id": entry["id"], "text": entry["text"], "state": "sent", "at": entry["created_at"],
                                  "updated_at": entry["updated_at"], "reason": None})
                continue
            if state == "written":
                state = "sending" if self.active == entry["id"] else "written_unconfirmed"
            elif state in LEGACY_STEPS:
                state = "typed_not_sent"  # from the old type-then-Enter path, shown as it was
            elif state == "requested":
                state = "waiting"
            elif state == "sent" and seconds_since(entry["updated_at"]) is not None \
                    and seconds_since(entry["updated_at"]) >= NOT_SEEN_SECONDS:
                state = "not_seen"
            hold = self.holds.get(entry["id"]) if state == "waiting" else None
            shown.append({"id": entry["id"], "text": entry["text"], "state": state, "at": entry["created_at"],
                          "updated_at": entry["updated_at"], "reason": (hold or {}).get("reason") or entry.get("reason")})
        shown.sort(key=lambda e: int(e["id"][1:]))
        return shown

    def received(self, entries, mark):
        """{entry id: (row, how)} for the entries not yet delivered whose row the sender's own match finds below the
        mark: the chat snapshot shows them. Read only: only the tick writes `delivered`. Not under self.lock, which an
        attempt holds through its Rex reads. Cached per mark and outbox, so polls between refreshes read nothing."""
        pending, consumed = candidates(entries)
        key = json.dumps([mark, sorted(consumed, key=str),
                          [[e["id"], sent_text(e), e.get("cursor"), bool(e.get("ghost"))] for e in pending]],
                         sort_keys=True, default=str)
        cached = self.received_cache
        if cached and cached[0] == key:
            return cached[1]
        try:
            found = assign_deliveries(pending, consumed, mark=mark)
        except maestro_lib.BorrowMissing:
            return {}  # delivery can't be read without unwrap_paste: shown as pending, as the tick leaves them. Not kept
        self.received_cache = (key, found)
        return found

    def ride_along_words(self, mark):
        entries = self.outbox.entries()
        if not any("sent_text" in entry for entry in entries.values()):
            return {}
        received = self.received(entries, mark)
        words = {}
        for entry_id, entry in entries.items():
            cursor = entry.get("cursor") or {}
            if ("sent_text" not in entry
                    or (cursor.get("path"), cursor.get("inode")) != (mark["path"], mark["inode"])):
                continue
            row = entry.get("row") if entry["state"] == "delivered" else received.get(entry_id, (None,))[0]
            if isinstance(row, int) and row < mark["offset"]:
                words[row] = entry["text"]
        return words

    # -- the loop

    def run(self):
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception as error:  # the loop must outlive one bad read
                self.last_error = str(error)
            self.wake.wait(self.interval)
            self.wake.clear()

    def tick(self):
        with self.lock:
            unavailable = maestro_lib.send_unavailable()
            if unavailable:
                # Fail closed: no delivery read, no write. Waiting messages show why and stay waiting.
                self.last_error = unavailable
                for entry in self.outbox.entries().values():
                    if entry["state"] == "requested":
                        self._hold(entry, unavailable)
                return
            if self.last_error and self.last_error.startswith("Send unavailable"):
                self.last_error = None
            if self.delivery:
                try:
                    if (self.delivery.pending() or {}).get("kind") == "page":
                        self.delivery.settle()
                except (self.delivery.Refused, OSError, ValueError) as error:
                    self.last_error = str(error)
                    return
            entries = self.outbox.entries()
            pending, consumed = candidates(entries, skip=self.active)
            for entry_id, (row, how) in sorted(assign_deliveries(pending, consumed).items(),
                                               key=lambda kv: int(kv[0][1:])):
                self.outbox.append(entry_id, "delivered", how=how, row=row)
            waiting = sorted((e for e in entries.values() if e["state"] == "requested"), key=lambda e: int(e["id"][1:]))
            # Keep stale drafts visible without blocking FIFO delivery to the current
            # coordinator. Selection is advisory. The attempt checks its target again.
            if len(waiting) == 1:
                self.attempt(waiting[0])
            elif waiting:
                target = self.maestro() if self.maestro else None
                for entry in waiting:
                    if self.stale_draft(entry, target):
                        self._hold(entry, "coordinator changed, cancel and reconfirm on the new thread")
                        continue
                    self.attempt(entry)
                    break

    def stale_draft(self, entry, target):
        if self.delivery:
            return not target or entry.get("generation") != target["generation"]
        if entry.get("generation"):
            return True
        return bool(target and entry.get("draft_thread") and entry["draft_thread"] != target.get("session_id"))

    def _hold(self, entry, reason):
        self.holds[entry["id"]] = {"reason": reason, "at": now_iso()}
        return "held", reason

    def session_file(self, target):
        """(data, problem): the session file for Maestro's pid, which must still hold Maestro's session id."""
        directory = self.sessions_dir or maestro_lib.sessions_dir()
        try:
            with open(os.path.join(directory, f"{int(target['pid'])}.json"), encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError, TypeError):
            return None, "Maestro's session file can't be read"
        return data, file_status_problem(data, target["session_id"])

    def guard_problem(self, target, rex):
        """Every read the write needs, fresh, in this order: the session file (still Maestro's session), Rex
        `program_status` (still Claude Code on Maestro's pid, in a known state), under tmux the process table (that pid
        still runs in the pane, #1492), then the screen last, which decides: an empty input box and no prompt under it.
        When Rex reads blocked or the file reads waiting and the screen is clear, both are read once more after
        PROMPT_RECHECK_SECONDS. Returns (problem, evidence)."""
        data, problem = self.session_file(target)
        if problem:
            return problem, None
        file_status = data.get("status")
        if getattr(rex, "needs_file_status", False):  # tmux: no program state, the session file's (rexio.Tmux)
            main, error = rex.program_status(target["pid"], file_status)
        else:
            main, error = rex.program_status()
        problem = error or status_problem(main, target["pid"])
        if problem:
            return problem, None
        signal = main.get("state") in PROMPT_STATES or file_status in FILE_PROMPT_STATUSES
        reads = 2 if signal else 1
        for read in range(reads):
            if read:
                time.sleep(PROMPT_RECHECK_SECONDS)
            problem = tmux_claude_problem(target["pid"], rex)
            if problem:
                return problem, None
            sgr = getattr(rex, "screen_form", "html") == "sgr"
            screen, error = rex.capture_sgr() if sgr else rex.capture_html()
            if error:
                return error, None
            seen_at = now_iso()[11:]
            box = maestro_lib.sgr_input_box(screen) if sgr else maestro_lib.input_box(screen)
            problem = screen_problem(screen, box, lines=sgr_lines(screen) if sgr else None)
            if problem:
                return (f"{problem}. Seen {seen_at}; {rex_seen(main)}; the session file reads "
                        f"{quote(file_status)!r}"), None
        rex_facts = {key: main.get(key) for key in ("state", "kind", "msg", "updated_at") if main.get(key) is not None}
        return None, {"status": main.get("state"), "rex": rex_facts, "file_status": file_status,
                      "rechecked": signal, "box": box_lines(box)}

    def bang_problem(self, entry):
        """A ! command goes only when its `requested` row carries the owner's login, checked again here: the outbox
        file stands between the request and the write."""
        if not is_bang(entry["text"]):
            return None
        if not self.bang_allowed(entry.get("login")):
            return ("a ! command goes only from the owner's tailnet login, and this one's request doesn't carry it"
                    if self.owner else "a ! command goes only from the tailnet page, and this page runs on loopback")
        return None

    def attempt(self, entry):
        """One try at one waiting entry. Returns (outcome, reason): held, refused, failed or sent."""
        try:
            if self.delivery:
                return self.managed_attempt(entry)
            if entry.get("generation"):
                return self._hold(entry, "Codex draft, cancel and reconfirm on the new thread")
            with maestro_lib.delivery_gate() as held:
                return self._hold(entry, held) if held else self._attempt(entry)
        except maestro_lib.BorrowMissing as missing:
            # Raised before the claim (every borrowed name is used before it), so nothing was written. The write's own
            # check reads PASTE_START/PASTE_END again after the claim; a name lost there is caught in _attempt as
            # `failed` before any process starts, and never retried.
            return self._hold(entry, f"Send unavailable: {missing}")

    def managed_attempt(self, entry):
        delivery = self.delivery
        if not maestro_lib.codex_prompt_of_fn() or not maestro_lib.codex_turn_receipt_fn():
            return self._hold(entry, "Codex rollout reader unavailable")
        target = self.maestro()
        if self.stale_draft(entry, target):
            return self._hold(entry, "coordinator unavailable or changed, cancel and reconfirm on the new thread")
        outgoing, ids = entry["text"], ()
        if entry.get("from_page") and self.ride_alongs:
            outgoing, ids = ride_footer.attach(outgoing, self.ride_alongs(), reserved_receipts(self.outbox.entries()),
                                              maestro_lib.max_chars())
            # A deploy receipt can name a commit as @sha. Never trigger Codex file completion.
            outgoing = outgoing.replace("@", "")

        claimed = False

        def claim(cursor):
            nonlocal claimed
            _, problem = self.outbox.append(entry["id"], "written", cursor=cursor, session_id=target["session_id"],
                                            pid=target["pid"], block=target["block"],
                                            **({"sent_text": outgoing, "ride_ids": ids} if ids else {}))
            claimed = not problem
            return problem

        try:
            rex = terminal_for(target["block"], self.rex_factory)
            argv = rex.paste_argv(outgoing)
            return delivery.send(target["generation"], "page", lambda block, text: self.write(entry, rex, argv, ids, {}),
                                 text=outgoing, page_claim=claim)
        except (delivery.Refused, RexRefused, OSError, ValueError) as error:
            if claimed and isinstance(error, delivery.Refused):
                self.outbox.append(entry["id"], "failed", reason=f"nothing was sent: {error}", cursor=None, ride_ids=[])
                return "failed", str(error)
            return self._hold(entry, str(error))

    def _attempt(self, entry):
        unavailable = maestro_lib.send_unavailable()
        if unavailable:
            return self._hold(entry, unavailable)
        problem = self.bang_problem(entry)
        if problem:
            self.outbox.append(entry["id"], "refused", reason=f"nothing was sent: {problem}")
            self.holds.pop(entry["id"], None)
            return "refused", problem
        target = self.maestro()
        if self.stale_draft(entry, target):
            return self._hold(entry, "coordinator changed, cancel and reconfirm on the new thread")
        if not target or not target.get("block") or not target.get("pid"):
            return self._hold(entry, "Maestro's session or its terminal isn't known yet")
        try:
            rex = terminal_for(target["block"], self.rex_factory, self.tmux_factory)
        except RexRefused as error:
            return self._hold(entry, str(error))
        outgoing = entry["text"]
        receipt_ids = ()
        if entry.get("from_page") and not is_bang(outgoing) and self.ride_alongs is not None:
            outgoing, receipt_ids = ride_footer.attach(outgoing, self.ride_alongs(),
                                                        reserved_receipts(self.outbox.entries()),
                                                        maestro_lib.max_chars())
        try:
            argv = rex.paste_argv(paste_text(outgoing))
        except RexRefused as error:
            self.outbox.append(entry["id"], "refused", reason=f"nothing was sent: {error}")
            self.holds.pop(entry["id"], None)
            return "refused", str(error)
        cursor = transcript_cursor(target.get("transcript_path"))
        if cursor is None:
            return self._hold(entry, "Maestro's transcript can't be found, so delivery couldn't be confirmed")
        problem, evidence = self.guard_problem(target, rex)
        if problem:
            return self._hold(entry, problem)
        # The claim: under the outbox lock, only from `requested`, written whole and read back. A second claim of the
        # same entry, or a claim the file doesn't hold, stops here, before the write. From here on the entry is never
        # written again, whatever happens: a crash or an unknown result leaves it "written, unconfirmed".
        _row, problem = self.outbox.append(entry["id"], "written", cursor=cursor, session_id=target["session_id"],
                                           pid=target["pid"], block=target["block"],
                                           **({"sent_text": outgoing, "ride_ids": receipt_ids} if receipt_ids else {}),
                                           **evidence)
        if problem:
            return self._hold(entry, problem)
        return self.write(entry, rex, argv, receipt_ids, evidence)

    def write(self, entry, rex, argv, receipt_ids, evidence):
        self.holds.pop(entry["id"], None)
        self.active = entry["id"]
        write_refused = False
        try:
            # The one write: the paste and its Enter together. What's left between the last read and this is the
            # claim's write and one `rex` process start (README, "The window that's left").
            try:
                _out, error = rex.paste(argv)
                write_refused = isinstance(error, PasteNotAttempted)
            except Exception as refusal:
                write_refused = isinstance(refusal, (RexRefused, FileNotFoundError, maestro_lib.BorrowMissing))
                error = str(refusal) or type(refusal).__name__
                if write_refused:
                    error = f"refused before running ({error}), so nothing should have gone"
            if write_refused and self.delivery:
                raise self.delivery.NotAttempted(error)
            if error:
                reason = str(error) if write_refused else f"the paste and its Enter may or may not have gone: {error}"
                self.outbox.append(entry["id"], "failed", reason=reason,
                                   **({"ride_ids": []} if write_refused and receipt_ids else {}))
                return "failed", error
            self.outbox.append(entry["id"], "sent", status=evidence.get("status"))
            return "sent", None
        finally:
            self.active = None
