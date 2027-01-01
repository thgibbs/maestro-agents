"""The UI's terminal calls, constrained to the roster target's Rex block or tmux pane.

UI_REX_READS and UI_REX_WRITES are the whole allowlist, matched against the full argv. Rex.check refuses any other
shape, and any -s/-b that isn't the block this runner was made for, before a process starts. The one write is the
relay's own paste path (bin/maestro REX_WRITE_PATTERNS): `rex block call ... write ARG`, ARG exactly the bytes
bin/maestro's paste_arg builds, a bracketed paste of the text and one Enter. paste_payload_problem checks ARG byte for
byte before the process starts. A test pins both tuples and the bytes.

Under tmux (docs/windows-plan.md step 8) the same three, Tmux's: UI_TMUX_READS and UI_TMUX_WRITES, on Maestro's own
socket and pane alone. The state read lists the panes, so the pane must still hold the pid the roster saw (a new server
can reuse an id), and takes the state from Maestro's session file, which the guard has already read: tmux has none. The
screen is `capture-pane -p -e`, whose SGR the borrowed sgr_input_box reads, dim and all. The write is bin/maestro's
run_tmux_paste: the same checked bytes loaded into a buffer of the paste's own and pasted raw (`paste-buffer -r -d`),
the paste and its Enter together. Unblock adds a VT capture and single keys, checked separately from chat Send.
"""

import codecs
import io
import json
import os
import re
import secrets
import selectors
import shutil
import subprocess
import time
import unicodedata

import maestro_lib

REX_TIMEOUT_SECONDS = 10
REX_FLAGS = ("--autostart=false", f"--timeout={REX_TIMEOUT_SECONDS}s")  # never start a Rex server

UI_REX_READS = (
    ("block", "call", "-s", None, "-b", None, "program_status", *REX_FLAGS),
    ("capture", "-s", None, "-b", None, "--format=html", *REX_FLAGS),
)
UI_REX_WRITES = (
    ("block", "call", "-s", None, "-b", None, *REX_FLAGS, "write", None),
)
_KEY_BYTES = {"1": "1", "2": "2", "3": "3", "4": "4", "Enter": "\r", "Esc": "\x1b", "clear-draft": "\x15"}
# An arrow's bytes depend on the program's arrow-key mode, so it goes as a key press and Rex picks them (#1675).
_REX_ARROWS = {"Up": "up", "Down": "down", "Left": "left", "Right": "right"}
UNBLOCK_KEYS = (_KEY_BYTES.keys() | _REX_ARROWS.keys()) - {"clear-draft"}
_REX_KEY_ARGS = {json.dumps({"data": value}) for value in _KEY_BYTES.values()}
_REX_ARROW_PRESSES = tuple(("send-key", "-s", None, "-b", None, *REX_FLAGS, key) for key in _REX_ARROWS.values())
_REX_VT_CAPTURE = ("capture", "-s", None, "-b", None, "--format=vt", *REX_FLAGS)
# #1476: the keys the Trakker restart presses in Claude Code's /model and /effort pickers, as bytes in the one write
# shape: arrows, s (this session only) and Esc. Never Enter, which would save the owner's default for new sessions.
PICKER_KEYS = {"up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D", "s": "s", "escape": "\x1b"}
_REX_PICKER_ARGS = {json.dumps({"data": value}) for value in PICKER_KEYS.values()}

BAD_CATEGORIES = ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn")


class RexRefused(Exception):
    pass


class PasteNotAttempted(str):
    """An error message that also proves no paste command was run."""


def shape_matches(pattern, argv):
    return len(pattern) == len(argv) and all(want is None or want == got for want, got in zip(pattern, argv))


def run_vt_capture(argv, tail, timeout):
    """Drain Rex's VT and stderr without buffering either pipe to EOF."""
    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")("replace"), True)
    error_head = bytearray()
    deadline = time.monotonic() + timeout
    try:
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                with selectors.DefaultSelector() as pipes:
                    pipes.register(child.stdout, selectors.EVENT_READ)
                    pipes.register(child.stderr, selectors.EVENT_READ)
                    while pipes.get_map():
                        remaining = deadline - time.monotonic()
                        ready = pipes.select(remaining) if remaining > 0 else []
                        if not ready:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        for key, _events in ready:
                            chunk = os.read(key.fd, 64 * 1024)
                            if not chunk:
                                pipes.unregister(key.fd)
                            elif key.fileobj is child.stdout:
                                tail.feed(decoder.decode(chunk))
                            else:
                                error_head.extend(chunk[:1024 - len(error_head)])
                code = child.wait(timeout=max(0, deadline - time.monotonic()))
            except BaseException:
                child.kill()
                raise
    except (OSError, subprocess.SubprocessError) as error:
        return None, str(error)
    if code:
        lines = error_head.decode("utf-8", errors="replace").strip().splitlines()
        return None, (lines[0][:200] if lines else f"exit {code}")
    tail.feed(decoder.decode(b"", final=True))
    return tail.finish(), None


def allowed(argv):
    """'read', 'write' or None, from the whole argv."""
    if any(shape_matches(p, argv) for p in UI_REX_READS):
        return "read"
    if any(shape_matches(p, argv) for p in UI_REX_WRITES):
        return "write"
    return None


def control_problem(text):
    for char in text:
        if char != "\n" and unicodedata.category(char) in BAD_CATEGORIES:
            return f"the text holds a control character (U+{ord(char):04X})"
    return None


def paste_payload_problem(arg):
    """Why the write's ARG isn't exactly one message pasted and sent, or None.

    bin/maestro's paste_problem, less its one relay rule (the text starts with the relay header): the owner types
    without one. ARG is one JSON object, {"data": ...}, written as json.dumps writes it; data is ESC[200~, the text,
    ESC[201~ and one CR, nothing else; the text holds no control byte but a new line, so no second Enter, no escape and
    no end-of-paste can ride along. Last, ARG must be byte for byte what the relay's paste_arg builds from that text.
    Raises maestro_lib.BorrowMissing when bin/maestro lost a name this needs."""
    start, end = maestro_lib.paste_frame()
    if not isinstance(arg, str):
        return "the write's argument isn't text"
    try:
        payload = json.loads(arg)
    except (ValueError, RecursionError):
        return "the write's argument isn't JSON"
    if not isinstance(payload, dict) or set(payload) != {"data"} or not isinstance(payload["data"], str):
        return "the write's argument is one object with data alone"
    if json.dumps(payload) != arg:
        return "the write's argument isn't written as the relay writes it"
    data = payload["data"]
    if len(data) < len(start) + len(end) + 1 or not (data.startswith(start) and data.endswith(end + "\r")):
        return "the write is a bracketed paste and one Enter"
    body = data[len(start):-len(end) - 1]
    if not body.strip():
        return "the write pastes nothing"
    problem = control_problem(body)
    if problem:
        return problem
    try:
        built = maestro_lib.paste_arg(body)
    except maestro_lib.BorrowMissing:
        raise
    except Exception as error:  # bin/maestro's own RexRefused: its builder refuses this text
        return f"the relay's paste builder refuses this text: {error}"
    if built != arg:
        return "the write isn't the bytes the relay's paste builder makes"
    return None


TERMINAL_BACKENDS = ("rex", "tmux")  # bin/maestro's PASTE_BACKENDS (docs/windows-plan.md steps 2, 4 and 8)


def terminal_for(target, factory=None, tmux_factory=None):
    """The runner for a roster target ({"rex_session", "block"}, maybe with "backend", and a tmux pane's "pane_pid"),
    made by its backend's factory. A target with no backend field is Rex's; one naming any other backend is refused
    before anything is made, so the UI never aims one backend's calls at another's handle."""
    target = target if isinstance(target, dict) else {}
    backend = target.get("backend", "rex")
    if backend not in TERMINAL_BACKENDS:
        raise RexRefused(f"Maestro's terminal backend {str(backend)[:40]!r} isn't one the page has")
    if backend == "tmux":
        return (tmux_factory or Tmux)(target.get("rex_session"), target.get("block"), target.get("pane_pid"))
    return (factory or Rex)(target.get("rex_session"), target.get("block"))


class Rex:
    """Rex calls aimed at the one block named by the roster."""

    screen_form = "html"

    def __init__(self, rex_session, block):
        if not (isinstance(rex_session, str) and rex_session.startswith("session:")):
            raise RexRefused("Maestro's Rex session isn't known")
        if not (isinstance(block, str) and block.startswith("block:")):
            raise RexRefused("Maestro's Rex block isn't known")
        self.rex_session = rex_session
        self.block = block

    def check(self, argv, *, unblock=False, picker=False):
        """The argv as a list, or RexRefused: off the allowlist, aimed at another block, or a write whose payload isn't
        one clean paste and Enter (or, for unblock or picker, one of their own keys). Starts no process."""
        argv = list(argv)
        kind = allowed(argv)
        if kind is None and not (unblock and any(shape_matches(p, argv) for p in (_REX_VT_CAPTURE, *_REX_ARROW_PRESSES))):
            raise RexRefused("rex " + " ".join(argv) + " is not on the UI's allowlist")
        if argv[argv.index("-s") + 1] != self.rex_session or argv[argv.index("-b") + 1] != self.block:
            raise RexRefused("the UI only ever calls Rex on Maestro's own block")
        if kind == "write" and not (unblock and argv[-1] in _REX_KEY_ARGS) and not (picker and argv[-1] in _REX_PICKER_ARGS):
            problem = paste_payload_problem(argv[-1])
            if problem:
                raise RexRefused(problem)
        return argv

    def run(self, argv, *, unblock=False, picker=False):
        """Returns (stdout, error). Raises RexRefused for anything check refuses, before a process starts."""
        argv = self.check(argv, unblock=unblock, picker=picker)
        binary = shutil.which("rex")
        if not binary:
            return None, PasteNotAttempted("rex is not on PATH")
        try:
            result = subprocess.run([binary, *argv], capture_output=True, text=True,
                                    timeout=REX_TIMEOUT_SECONDS + 2, errors="replace")
        except OSError as error:
            # An executable lookup/exec failure proves no Rex write. A pipe error does not.
            if isinstance(error, (FileNotFoundError, PermissionError)) or error.filename == binary:
                return None, PasteNotAttempted(str(error))
            return None, str(error)
        except subprocess.SubprocessError as error:
            return None, str(error)
        if result.returncode != 0:
            lines = (result.stderr or "").strip().splitlines()
            return None, (lines[0][:200] if lines else f"exit {result.returncode}")
        return result.stdout, None

    def _where(self):
        return ["-s", self.rex_session, "-b", self.block]

    def program_status(self):
        """(main record, error). The main record is the one with no id."""
        out, error = self.run(["block", "call", *self._where(), "program_status", *REX_FLAGS])
        if error is not None:
            return None, f"can't read Maestro's block state: {error}"
        try:
            data = json.loads(out)
        except ValueError:
            return None, "Rex gave bad JSON for the block state"
        records = [r for r in (data.get("records") or []) if isinstance(r, dict)] if isinstance(data, dict) else []
        main = next((r for r in records if not r.get("id")), None)
        if main is None:
            return None, "Maestro's block reports no program"
        return main, None

    def capture_html(self):
        out, error = self.run(["capture", *self._where(), "--format=html", *REX_FLAGS])
        if error is not None:
            return None, f"can't capture Maestro's screen: {error}"
        return out, None

    def capture_vt(self, tail):
        argv = self.check(["capture", *self._where(), "--format=vt", *REX_FLAGS], unblock=True)
        binary = shutil.which("rex")
        if not binary:
            return None, "rex is not on PATH"
        return run_vt_capture([binary, *argv], tail, REX_TIMEOUT_SECONDS + 2)

    def unblock_key(self, key):
        if key in _REX_ARROWS:
            return self.run(["send-key", *self._where(), *REX_FLAGS, _REX_ARROWS[key]], unblock=True)
        return self.run(["block", "call", *self._where(), *REX_FLAGS, "write", json.dumps({"data": _KEY_BYTES[key]})],
                        unblock=True)

    def capture_text(self):
        """The screen as plain lines, columns kept: the html capture read by bin/maestro's parser (#1476)."""
        screen, error = self.capture_html()
        return (None, error) if error is not None else (maestro_lib.html_text(screen), None)

    def picker_key(self, key):
        """One key in an open /model or /effort picker (PICKER_KEYS)."""
        return self.run(["block", "call", *self._where(), *REX_FLAGS, "write", json.dumps({"data": PICKER_KEYS[key]})],
                        picker=True)

    def paste_argv(self, text):
        """The one write's argv for this text, checked (RexRefused) but not run. Built before the guard's reads, so
        nothing but the claim stands between the last read and the write. Any control byte in the text is refused
        here, an end-of-paste sequence included: the relay's builder would strip that one, and the UI never sends
        other words than the ones it shows."""
        problem = control_problem(text) if isinstance(text, str) else "the text isn't text"
        if problem:
            raise RexRefused(problem)
        try:
            arg = maestro_lib.paste_arg(text)
        except maestro_lib.BorrowMissing:
            raise
        except Exception as error:  # bin/maestro's RexRefused for a control byte prepare_text should have refused
            raise RexRefused(f"the relay's paste builder refuses this text: {error}")
        return self.check(["block", "call", *self._where(), *REX_FLAGS, "write", arg])

    def paste(self, argv):
        """The one write: argv from paste_argv, a bracketed paste of the message and its Enter, in one Rex call."""
        return self.run(argv)


# ---- tmux (docs/windows-plan.md step 8)

TMUX_TIMEOUT_SECONDS = 10
TMUX_PANE_FORMAT = "#{pane_id}\t#{pane_pid}"
UI_TMUX_READS = (
    ("-u", "-S", None, "list-panes", "-a", "-F", TMUX_PANE_FORMAT),
    ("-u", "-S", None, "capture-pane", "-p", "-e", "-t", None),
)
UI_TMUX_WRITES = (
    ("-u", "-S", None, "load-buffer", "-b", None, "-"),
    ("-u", "-S", None, "paste-buffer", "-r", "-d", "-b", None, "-t", None),
)
_TMUX_KEYS = {"1": "1", "2": "2", "3": "3", "4": "4", "Enter": "Enter", "Esc": "Escape", "clear-draft": "C-u",
              "Up": "Up", "Down": "Down", "Left": "Left", "Right": "Right"}
_TMUX_UNBLOCK_WRITES = tuple(("-u", "-S", None, "send-keys", "-t", None, key) for key in _TMUX_KEYS.values())
# #1476: the picker's keys under tmux, as `set` presses them there (bin/maestro's TMUX_KEYS), and s typed literally.
_TMUX_PICKER_KEYS = {"up": "Up", "down": "Down", "right": "Right", "left": "Left", "escape": "Escape"}
_TMUX_PICKER_WRITES = (*(("-u", "-S", None, "send-keys", "-t", None, key) for key in _TMUX_PICKER_KEYS.values()),
                       ("-u", "-S", None, "send-keys", "-t", None, "-l", "s"))
# The session file's status, as the state the guard knows: waiting is a prompt (blocked), busy a turn (working).
TMUX_FILE_STATES = {"idle": "idle", "shell": "idle", "busy": "working", "waiting": "blocked"}
PANE_ID = re.compile(r"%[0-9]{1,9}")
BUFFER_NAME = re.compile(r"maestro-ui-[0-9a-f]{16}")


class Tmux:
    """tmux calls aimed at one pane on Maestro's own server. Made afresh for each send attempt from the
    roster's `block`, whose pane_pid is the pane's process when the roster read it. The guard reads the session file
    before program_status, and passes its pid and status in (needs_file_status): tmux has no program state."""

    screen_form = "sgr"
    needs_file_status = True

    def __init__(self, socket, pane, pane_pid):
        if not (isinstance(socket, str) and socket == maestro_lib.tmux_socket()):
            raise RexRefused("Maestro's pane isn't on Maestro's tmux server")
        if not (isinstance(pane, str) and PANE_ID.fullmatch(pane)):
            raise RexRefused("Maestro's tmux pane isn't known")
        if not (isinstance(pane_pid, int) and not isinstance(pane_pid, bool) and pane_pid > 1):
            raise RexRefused("Maestro's tmux pane doesn't carry its pid, so a reused pane couldn't be told apart")
        self.socket, self.pane, self.pane_pid = socket, pane, pane_pid

    def check(self, argv, *, unblock=False, picker=False):
        """The argv as a list, or RexRefused: off the allowlist, aimed at another server or pane, or a buffer that
        isn't the page's own. Starts no process."""
        argv = list(argv)
        if any(shape_matches(p, argv) for p in UI_TMUX_READS):
            kind = "read"
        elif any(shape_matches(p, argv) for p in UI_TMUX_WRITES):
            kind = "write"
        elif unblock and any(shape_matches(p, argv) for p in _TMUX_UNBLOCK_WRITES):
            kind = "key"
        elif picker and any(shape_matches(p, argv) for p in _TMUX_PICKER_WRITES):
            kind = "key"
        else:
            raise RexRefused("tmux " + " ".join(argv) + " is not on the UI's allowlist")
        if argv[2] != self.socket or ("-t" in argv and argv[argv.index("-t") + 1] != self.pane):
            raise RexRefused("the UI only ever calls tmux on Maestro's own pane")
        if kind == "write" and not BUFFER_NAME.fullmatch(argv[argv.index("-b") + 1]):
            raise RexRefused("the UI pastes only from a buffer of its own")
        return argv

    def run(self, argv, stdin=None, *, unblock=False, picker=False):
        """Returns (stdout, error). Raises RexRefused for anything check refuses, before a process starts."""
        argv = self.check(argv, unblock=unblock, picker=picker)
        binary = shutil.which("tmux")
        if not binary:
            return None, "tmux is not on PATH"
        try:
            result = subprocess.run([binary, *argv], capture_output=True, text=True, timeout=TMUX_TIMEOUT_SECONDS + 2,
                                    errors="replace", **({"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}))
        except (OSError, subprocess.SubprocessError) as error:
            return None, str(error)
        if result.returncode != 0:
            lines = (result.stderr or "").strip().splitlines()
            return None, (lines[0][:200] if lines else f"exit {result.returncode}")
        return result.stdout, None

    def program_status(self, pid, file_status):
        """(main record, error), in Rex's shape: Claude Code on pid, its state the session file's. The pane is listed
        first and must still hold pane_pid: a pane gone, or an id a new server reused, is an error."""
        error = self.pane_problem()
        if error:
            return None, error
        state = TMUX_FILE_STATES.get(file_status)
        if state is None:
            return None, f"Maestro's session file reads {str(file_status)[:40]!r}, a state the page doesn't send into"
        return {"app": "claude-code", "owner": {"pid": pid}, "state": state, "kind": "session file"}, None

    def pane_problem(self):
        out, error = self.run(["-u", "-S", self.socket, "list-panes", "-a", "-F", TMUX_PANE_FORMAT])
        if error is not None:
            return f"can't list Maestro's tmux panes: {error}"
        panes = dict(line.split("\t", 1) for line in out.splitlines() if "\t" in line)
        if self.pane not in panes:
            return "Maestro's tmux pane isn't there any more"
        if panes[self.pane].strip() != str(self.pane_pid):
            return "Maestro's tmux pane now holds another process"

    def capture_sgr(self):
        out, error = self.run(["-u", "-S", self.socket, "capture-pane", "-p", "-e", "-t", self.pane])
        if error is not None:
            return None, f"can't capture Maestro's screen: {error}"
        return out, None

    def capture_vt(self, tail):
        out, error = self.capture_sgr()
        if error or not isinstance(out, str):
            return out, error
        tail.feed(out)
        return tail.finish(), None

    def unblock_key(self, key):
        return self.run(["-u", "-S", self.socket, "send-keys", "-t", self.pane, _TMUX_KEYS[key]], unblock=True)

    def capture_text(self):
        """The pane as plain lines, columns kept (#1476)."""
        screen, error = self.capture_sgr()
        return (None, error) if error is not None else (maestro_lib.sgr_text(screen), None)

    def picker_key(self, key):
        """One key in an open /model or /effort picker, as `set` presses it under tmux."""
        if key == "s":
            return self.run(["-u", "-S", self.socket, "send-keys", "-t", self.pane, "-l", "s"], picker=True)
        return self.run(["-u", "-S", self.socket, "send-keys", "-t", self.pane, _TMUX_PICKER_KEYS[key]], picker=True)

    def paste_argv(self, text):
        """The write's two argvs and its bytes, checked (RexRefused) but not run: (load, paste, data). The bytes are
        the relay's paste_arg's, checked by paste_payload_problem as Rex's are."""
        problem = control_problem(text) if isinstance(text, str) else "the text isn't text"
        if problem:
            raise RexRefused(problem)
        try:
            arg = maestro_lib.paste_arg(text)
        except maestro_lib.BorrowMissing:
            raise
        except Exception as error:
            raise RexRefused(f"the relay's paste builder refuses this text: {error}")
        problem = paste_payload_problem(arg)
        if problem:
            raise RexRefused(problem)
        buffer = "maestro-ui-" + secrets.token_hex(8)
        load = self.check(["-u", "-S", self.socket, "load-buffer", "-b", buffer, "-"])
        paste = self.check(["-u", "-S", self.socket, "paste-buffer", "-r", "-d", "-b", buffer, "-t", self.pane])
        return (load, paste, json.loads(arg)["data"])

    def paste(self, argv):
        """The write: the bytes loaded into the page's own buffer, then pasted raw into Maestro's pane with its Enter. A
        failed load pastes nothing; a failed paste may or may not have, as a failed Rex write may."""
        load, paste, data = argv
        _out, error = self.run(load, stdin=data)
        if error is not None:
            return None, PasteNotAttempted(f"the text couldn't be loaded into tmux ({error}), so nothing was pasted")
        return self.run(paste)


def tmux_claude_problem(pid, rex, who="Trakker"):
    """Why pid can't be confirmed as the one Claude in rex's tmux pane, or None; nothing to check for Rex, whose
    program_status reads the block's owner. tmux's program_status takes the session file's pid on trust, and a session
    file can outlive a Claude that exited under a shell the pane still runs, or another Claude can run beside a
    suspended one: as bin/maestro's tmux_program finds a pane's program, exactly one Claude session's process must
    descend from the pane's, and it must be pid."""
    if not getattr(rex, "needs_file_status", False):
        return None
    try:
        parents, error = maestro_lib._req("process_parents")()
        sessions = maestro_lib._req("read_session_files")() if error is None else []
    except maestro_lib.BorrowMissing as missing:
        return f"{who}'s process can't be confirmed: {missing}"
    if error is not None:
        return f"{who}'s process can't be confirmed: {error}"

    def in_pane(hop):
        seen = 0
        while hop and hop != rex.pane_pid and seen < 64:
            hop, seen = parents.get(hop), seen + 1
        return hop == rex.pane_pid
    found = {data.get("pid") for data in sessions if isinstance(data, dict) and in_pane(data.get("pid"))}
    if len(found) > 1:
        return f"{who}'s pane runs {len(found)} Claude Code sessions, so which one a send reaches can't be told"
    return None if found == {pid} else f"{who}'s Claude process isn't running in its pane any more"
