"""Owner-triggered Trakker restart sequences from the Maestro page (#1376)."""

from datetime import datetime, timezone
import hashlib
import json
import os
import stat
import threading
import time
import uuid

import maestro_lib
import sender
from rexio import Rex, RexRefused, terminal_for, tmux_claude_problem
import trakker_start

VALID_MODES = ("checkpoint", "restart", "finish")
FINISH_FROM = ("model", "effort", "maestro")
PICKER_FOOTER = "s to use this session only"  # the /model and /effort pickers' last line, and no other screen's  # a restart stopped at one of these, after /clear, can be finished (q746)
ALLOWED_COMMANDS = frozenset(("/checkpoint", "/clear", "/model", "/effort", "/maestro"))
# #1476: the keys a session-only pick presses in /model and /effort. Never Enter, which saves the owner's default.
PICKER_KEYS = ("up", "down", "left", "right", "s", "escape")
CHECKPOINT_FILE = "checkpoint.md"
CHECKPOINT_HEADER = "# Trakker checkpoint"
CHECKPOINT_READ_BYTES = 1024 * 1024
DEFAULT_POLL_SECONDS = 1.0
DEFAULT_READY_TIMEOUT = 120.0
DEFAULT_CHECKPOINT_TIMEOUT = 180.0
DEFAULT_CLEAR_TIMEOUT = 60.0


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def checkpoint_path():
    return os.path.join(maestro_lib.maestro_project_root(), maestro_lib.project(), CHECKPOINT_FILE)


def read_checkpoint(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        with os.fdopen(os.dup(fd), "rb") as handle:
            raw = handle.read(CHECKPOINT_READ_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if not raw or len(raw) > CHECKPOINT_READ_BYTES:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    head, sep, rest = text.partition("\n\n")
    meta_block, sep2, body = rest.partition("\n\n") if sep and head.strip() == CHECKPOINT_HEADER else ("", "", "")
    if not sep2:
        return None
    fields = dict(line.split(": ", 1) for line in meta_block.splitlines() if ": " in line)
    return {
        "inode": info.st_ino, "mtime_ns": info.st_mtime_ns, "sha256": hashlib.sha256(raw).hexdigest(),
        "saved": fields.get("saved"), "saved_dt": _parse_iso(fields.get("saved")),
        "session": fields.get("session"), "project": fields.get("project"), "has_body": bool(body.strip()),
    }


def checkpoint_confirmed(current, baseline, started_dt, expected_session_id, expected_project):
    if not current or not current["has_body"] or current["saved_dt"] is None:
        return False
    if current["saved_dt"] < started_dt.replace(microsecond=0):
        return False
    if baseline and all(current[k] == baseline[k] for k in ("inode", "mtime_ns", "sha256")):
        return False
    if expected_project and current.get("project") != expected_project:
        return False
    return not (expected_session_id and current.get("session") != expected_session_id)


def read_session_file(pid, sessions_dir=None):
    try:
        with open(os.path.join(sessions_dir or maestro_lib.sessions_dir(), f"{int(pid)}.json"), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None, "Trakker's session file can't be read"
    return (data, None) if isinstance(data, dict) else (None, "Trakker's session file is unreadable")


def picker_owner_problem(pid, session_id, rex, sessions_dir=None):
    """Why a picker key mustn't go into the block now, or None: the restart_guard_problem checks that say the block
    still runs Trakker's process on session_id. A picker hides the input box, so its own checks can't be."""
    data, error = read_session_file(pid, sessions_dir=sessions_dir)
    if error:
        return error
    if data.get("sessionId") != session_id:
        return "Trakker's session changed while its picker was open"
    needs_file = getattr(rex, "needs_file_status", False)
    main, error = rex.program_status(pid, data.get("status")) if needs_file else rex.program_status()
    if error:
        return error
    if not main or main.get("app") != "claude-code":
        return "Trakker's block is not running Claude Code"
    if (main.get("owner") if isinstance(main.get("owner"), dict) else {}).get("pid") != pid:
        return "Trakker's block now holds another process"
    return tmux_claude_problem(pid, rex)


def target_matches_registration(target, reg):
    if not isinstance(target, dict) or not isinstance(reg, dict):
        return False
    block = target.get("block") if isinstance(target.get("block"), dict) else {}
    return (
        bool(target.get("pid")) and target.get("pid") == reg.get("pid")
        and bool(block.get("rex_session")) and block.get("rex_session") == reg.get("rex_session")
        and bool(block.get("block")) and block.get("block") == reg.get("block")
        and (not reg.get("session_id") or target.get("session_id") == reg.get("session_id"))
    )


def restart_guard_problem(pid, expected_session_id, rex, sessions_dir=None):
    data, error = read_session_file(pid, sessions_dir=sessions_dir)
    if error:
        return error, False
    if data.get("sessionId") != expected_session_id:
        return "Trakker's process now holds another session", True
    file_status = data.get("status")
    main, error = rex.program_status(pid, file_status) if getattr(rex, "needs_file_status", False) else rex.program_status()
    if error:
        return error, False
    if not main or main.get("app") != "claude-code":
        return "Trakker's block is not running Claude Code", True
    if (main.get("owner") if isinstance(main.get("owner"), dict) else {}).get("pid") != pid:
        return "Trakker's block now holds another process", True
    if problem := tmux_claude_problem(pid, rex):
        return problem, True
    state = main.get("state")
    if state == "working" or file_status == "busy":
        return "Trakker is mid-turn; waiting for the turn to finish", False
    if state in sender.PROMPT_STATES or file_status in sender.FILE_PROMPT_STATUSES:
        return f"Trakker is blocked ({sender.rex_seen(main)}); waiting until it is clear", False
    if state not in ("idle", "done"):
        return f"{sender.rex_seen(main)}; waiting until Trakker is ready", False
    sgr = getattr(rex, "screen_form", "html") == "sgr"
    screen, error = rex.capture_sgr() if sgr else rex.capture_html()
    if error:
        return error, False
    box = maestro_lib.sgr_input_box(screen) if sgr else maestro_lib.input_box(screen)
    problem = sender.screen_problem(screen, box, lines=sender.sgr_lines(screen) if sgr else None)
    return (f"{problem}. {sender.rex_seen(main)}", False) if problem else (None, False)


class TrakkerRestarter:
    def __init__(
        self, maestro, *, sender_lock=None, rex_factory=Rex, tmux_factory=None, sessions_dir=None,
        checkpoint_path_fn=checkpoint_path, read_registration_fn=None,
        on_change=None, poll_interval=DEFAULT_POLL_SECONDS, ready_timeout=DEFAULT_READY_TIMEOUT,
        checkpoint_timeout=DEFAULT_CHECKPOINT_TIMEOUT, clear_timeout=DEFAULT_CLEAR_TIMEOUT,
        managed_delivery=False, session_pair_fn=None,
        launcher=None, live_fn=None, start_lock_folder=None,
    ):
        self.maestro, self.sender_lock = maestro, sender_lock
        self.rex_factory, self.tmux_factory = rex_factory, tmux_factory
        self.sessions_dir, self.checkpoint_path_fn = sessions_dir, checkpoint_path_fn
        self.read_registration_fn = read_registration_fn or maestro_lib.read_registration
        self.on_change, self.poll_interval = on_change, poll_interval
        self.ready_timeout, self.checkpoint_timeout = ready_timeout, checkpoint_timeout
        self.clear_timeout = clear_timeout
        self.managed_delivery = managed_delivery
        self.session_pair_fn = session_pair_fn  # #1476: () -> ({"model", "effort"}, problem), the page's setting
        # #1476's Start: where and how a Trakker starts (trakker_start.Launcher), and the page's own word on whether
        # one shows (live_fn: () -> problem or None).
        self.launcher, self.live_fn, self.start_lock_folder = launcher, live_fn, start_lock_folder
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._seq, self._state, self._thread = 0, None, None
        self._cleared = None  # q746: the session the last restart's /clear left, while it can be finished

    def stop(self):
        self._stop.set()

    def view(self):
        with self._lock:
            if self._state is None:
                return None
            return {**self._state, "steps": [dict(s) for s in self._state["steps"]], "can_finish": self._can_finish()}

    def _can_finish(self):
        """With self._lock held: whether the last restart stopped after /clear, where the page can finish it."""
        state = self._state or {}
        return bool(self._cleared and state.get("mode") in VALID_MODES and state.get("state") == "failed"
                    and state.get("stopped_at") in FINISH_FROM)

    def _finish_target(self):
        """(the cleared session's {pid, sid, block, rex_session, mode}, problem): still the registered Trakker's process,
        still on the session /clear left."""
        with self._lock:
            cleared = dict(self._cleared) if self._can_finish() else None
        if cleared is None:
            return None, "there's no restart stopped after /clear to finish"
        reg, reg_err = self.read_registration_fn()
        if reg_err or not reg or reg.get("pid") != cleared["pid"]:
            return None, f"Trakker's registration isn't the cleared process's any more: {reg_err or 'another pid'}"
        data, _ = read_session_file(cleared["pid"], self.sessions_dir)
        if (data or {}).get("sessionId") != cleared["sid"]:
            return None, "Trakker's session changed since the restart stopped; finish it by hand"
        return cleared, None

    def dismiss(self):
        with self._lock:
            if self._state is None:
                return None
            if self._state["state"] == "running":
                return "a Trakker restart is still running"
            self._state = None
        self._notify()
        return None

    def _pair(self):
        """(the page's frozen, checked {"model", "effort"}, problem)."""
        if self.session_pair_fn is None:
            return None, None
        pair, problem = self.session_pair_fn()
        problem = problem or maestro_lib.trakker_session_problem(pair)
        if problem:
            return None, f"Trakker's model and effort can't be applied: {problem}"
        return {"model": pair["model"], "effort": pair["effort"]}, None

    def launch(self):
        """#1476: start a Trakker when none runs, on the page's model and effort. Refused while one runs or shows, while
        another start or a restart runs, or when its checkout or terminal can't be found. (snapshot, code, error)."""
        if self.managed_delivery:
            return None, 400, "Starting Trakker is only supported for Claude Code sessions"
        if self.launcher is None or self.session_pair_fn is None:
            return None, 400, "Starting Trakker isn't available on this page"
        if unavailable := maestro_lib.send_unavailable():
            return None, 400, unavailable
        pair, problem = self._pair()
        if problem:
            return None, 409, problem
        # The lock first: every look for a running Trakker below is made while no other start can launch one.
        lock = trakker_start.StartLock(self.start_lock_folder)
        if not lock.take():
            return None, 409, "another Trakker start is already running"
        try:
            checkout, place, problem = self._start_checks()
        except BaseException:
            lock.drop()
            raise
        if problem:
            lock.drop()
            return None, 409, problem
        started_iso = _now_iso()
        steps = [{"name": "launch", "label": "Start", "status": "pending", "detail": None},
                 {"name": "header", "label": f"{pair['model']}/{pair['effort']}", "status": "pending", "detail": None}]
        with self._lock:
            if self._state and self._state["state"] == "running":
                lock.drop()
                return None, 409, "a Trakker restart is already in progress"
            self._seq += 1
            self._cleared = None
            self._state = {
                "id": f"r{self._seq}", "mode": "start", "state": "running", "step": "launch", "steps": steps,
                "started_at": started_iso, "updated_at": started_iso, "finished_at": None,
                "summary": "Starting Trakker…", "hold": None, "error": None, "stopped_at": None,
            }
            snapshot = {**self._state, "steps": [dict(s) for s in steps]}
            self._thread = threading.Thread(target=self._run_start, args=(pair, checkout, place, lock), daemon=True,
                                            name=f"trakker-start-r{self._seq}")
        self._notify()
        self._thread.start()
        return snapshot, 200, None

    def start_problem(self, *, gate_held=False):
        """Why a Start would be refused now by what's running, or None: the page's own look, a registration or a live
        coordinator session. The page asks it in the background, to offer Start only when it would go (#1476)."""
        if self.live_fn is not None and (problem := self.live_fn()):
            return problem
        return trakker_start.start_problem(self.sessions_dir or maestro_lib.sessions_dir(), self.read_registration_fn,
                                           gate_held=gate_held)

    def _start_checks(self):
        """(checkout, place, problem) for a start, with the start lock held."""
        try:
            return self._start_checks_borrowed()
        except maestro_lib.BorrowMissing as missing:
            return None, None, f"Send unavailable: {missing}"

    def _start_checks_borrowed(self):
        if problem := self.start_problem():
            return None, None, problem
        checkout, problem = self.launcher.checkout()
        if problem:
            return None, None, problem
        place, problem = self.launcher.place()
        if problem:
            return None, None, problem
        return checkout, place, None

    def _run_start(self, pair, checkout, place, lock):
        try:
            sid = str(uuid.uuid4())
            self._update(step="launch", step_status="running", step_detail=f"Opening a window in {checkout}…",
                         summary="Starting Trakker…")
            try:
                # Finding the terminal can take seconds, in which a Trakker started by hand can register: look again
                # right before the launch, with delivery's gate held through it, so a managed coordinator can't take
                # delivery between the look and the launch either.
                with maestro_lib.delivery_gate() as held:
                    if problem := held or self.start_problem(gate_held=True):
                        return self._fail("launch", f"Trakker didn't start: {problem}")
                    handle, err = self.launcher.start(place, checkout, pair["model"], pair["effort"], sid)
            except RexRefused as error:
                handle, err = None, f"refused before anything ran: {error}"
            except maestro_lib.BorrowMissing as missing:
                return self._fail("launch", f"Trakker didn't start: Send unavailable: {missing}")
            if err:
                return self._fail("launch", f"Trakker didn't start: {err}")
            sessions_dir = self.sessions_dir or maestro_lib.sessions_dir()

            def session_file():
                for name in os.listdir(sessions_dir) if os.path.isdir(sessions_dir) else ():
                    try:
                        with open(os.path.join(sessions_dir, name), encoding="utf-8") as handle_file:
                            data = json.load(handle_file)
                    except (OSError, ValueError):
                        continue
                    if isinstance(data, dict) and data.get("sessionId") == sid:
                        return data, None
                return None, None
            found, err = self._poll(self.ready_timeout, session_file, "Trakker's session never appeared")
            if not found:
                return self._fail("launch", f"Started a window, but {err}. Look at it before starting again")
            self._update(step="launch", step_status="done", step_detail=f"Session {sid} (pid {found.get('pid')})",
                         summary="Started · Checking its model…")
            try:
                rex = terminal_for({**handle, "pane_pid": handle.get("pane_pid")}, self.rex_factory, self.tmux_factory)
            except RexRefused as error:
                return self._fail("header", f"Its terminal can't be read: {error}")
            want = (pair["model"], pair["effort"])
            last = {}

            def header():
                text, error = self._read_text(rex)
                if error is None:
                    last["pair"] = maestro_lib.claude_screen_pair(text)
                    if last["pair"][:2] == want:
                        return True, None
                return None, None
            self._update(step="header", step_status="running", step_detail="Reading its header…",
                         summary="Started · Checking its model…")
            ok, _err = self._poll(self.clear_timeout, header, "")
            if not ok:
                line = (last.get("pair") or (None, None, None))[2]
                return self._fail("header", f"Trakker started, but its header reads {line or 'nothing'}, not "
                                            f"{pair['model']}/{pair['effort']}")
            # /maestro went in with the launch; the new Trakker's own startup reports whether it registered.
            self._update(step="header", step_status="done", step_detail=f"{pair['model']}/{pair['effort']}",
                         summary="Trakker started", hold=None, state="done", error=None, finished=True)
        finally:
            lock.drop()

    def start(self, mode):
        if mode not in VALID_MODES:
            return None, 400, f"unknown restart mode {mode!r}; expected 'checkpoint', 'restart' or 'finish'"
        if self.managed_delivery:
            return None, 400, "Trakker restart is only supported for Claude Code sessions"
        if unavailable := maestro_lib.send_unavailable():
            return None, 400, unavailable
        pair, problem = self._pair()
        if problem:
            return None, 409, problem
        if mode == "finish":
            return self._start_finish(pair)
        target = self.maestro() if self.maestro else None
        if not target or not target.get("pid") or not target.get("session_id") or not target.get("block"):
            return None, 409, "Trakker's session or terminal isn't known yet"
        reg, reg_err = self.read_registration_fn()
        if reg_err or not reg:
            return None, 409, f"Trakker isn't registered: {reg_err or 'no live registration'}"
        if not target_matches_registration(target, reg):
            return None, 409, "the page's current target is not the project's registered Trakker"
        try:
            rex = terminal_for(target["block"], self.rex_factory, self.tmux_factory)
        except RexRefused as error:
            return None, 400, str(error)
        started_dt = datetime.now(timezone.utc)
        started_iso = started_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        names = (*(("checkpoint",) if mode == "checkpoint" else ()), "clear", *(("model", "effort") if pair else ()),
                 "maestro")
        steps = [{"name": n, "label": f"/{n}", "status": "pending", "detail": None} for n in names]
        with self._lock:
            if self._state and self._state["state"] == "running":
                return None, 409, "a Trakker restart is already in progress"
            self._seq += 1
            self._cleared = None
            self._state = {
                "id": f"r{self._seq}", "mode": mode, "state": "running", "step": names[0], "steps": steps,
                "started_at": started_iso, "updated_at": started_iso, "finished_at": None,
                "summary": "Saving checkpoint…" if mode == "checkpoint" else "Clearing Trakker…",
                "hold": None, "error": None, "stopped_at": None,
            }
            snapshot = {**self._state, "steps": [dict(s) for s in steps]}
            self._thread = threading.Thread(target=self._run, args=(mode, target, rex, started_dt, pair),
                                            daemon=True, name=f"trakker-restart-r{self._seq}")
        self._notify()
        self._thread.start()
        return snapshot, 200, None

    def _start_finish(self, pair):
        """q746: finish a restart that stopped after /clear: pick the model and effort again, confirm them from the header
        and type /maestro, in the session /clear left, as the restart would have."""
        cleared, problem = self._finish_target()
        if problem:
            return None, 409, problem
        try:
            rex = terminal_for(cleared["block"], self.rex_factory, self.tmux_factory)
        except RexRefused as error:
            return None, 400, str(error)
        started_iso = _now_iso()
        names = (*(("model", "effort") if pair else ()), "maestro")
        steps = [{"name": n, "label": f"/{n}", "status": "pending", "detail": None} for n in names]
        with self._lock:
            if self._state and self._state["state"] == "running":
                return None, 409, "a Trakker restart is already in progress"
            if not self._can_finish():
                return None, 409, "there's no restart stopped after /clear to finish"
            self._seq += 1
            self._state = {
                "id": f"r{self._seq}", "mode": "finish", "state": "running", "step": names[0], "steps": steps,
                "started_at": started_iso, "updated_at": started_iso, "finished_at": None,
                "summary": "Finishing Trakker's restart…", "hold": None, "error": None, "stopped_at": None,
            }
            snapshot = {**self._state, "steps": [dict(s) for s in steps]}
            self._thread = threading.Thread(target=self._finish, args=(cleared, rex, pair), daemon=True,
                                            name=f"trakker-restart-r{self._seq}")
        self._notify()
        self._thread.start()
        return snapshot, 200, None

    def _notify(self):
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    def _update(self, *, step=None, step_status=None, step_detail=None, summary=None, hold=None,
                state=None, error=None, stopped_at=None, finished=False):
        now = _now_iso()
        with self._lock:
            if self._state is None:
                return
            if step is not None:
                self._state["step"] = step
                for item in self._state["steps"]:
                    if item["name"] == step:
                        if step_status is not None:
                            item["status"] = step_status
                        if step_detail is not None:
                            item["detail"] = step_detail
                        break
            if summary is not None:
                self._state["summary"] = summary
            self._state["hold"] = hold
            for key, val in (("state", state), ("error", error), ("stopped_at", stopped_at)):
                if val is not None:
                    self._state[key] = val
            self._state["updated_at"] = now
            if finished:
                self._state["finished_at"] = now
        self._notify()

    def _fail(self, step_name, message):
        self._update(step=step_name, step_status="failed", step_detail=message, summary=message,
                     hold=None, state="failed", error=message, stopped_at=step_name, finished=True)

    def _type_guarded(self, step_name, command, pid, expected_session_id, block_id, rex, waiting_summary,
                      last_check=None):
        """Type command once the box is free. last_check, if given, runs with every lock held right before the paste:
        a problem it returns stops the step and nothing is typed."""
        if command not in ALLOWED_COMMANDS:
            return False, f"refused unexpected command {command!r}"
        try:
            argv = rex.paste_argv(command)
        except (RexRefused, maestro_lib.BorrowMissing) as error:
            return False, str(error)
        deadline, last_hold = time.monotonic() + self.ready_timeout, None
        while not self._stop.is_set():
            if self.sender_lock is not None:
                self.sender_lock.acquire()
            try:
                with maestro_lib.delivery_gate() as held:
                    if held:
                        problem, fatal = held, False
                    else:
                        target_fd, target_busy = maestro_lib.take_target_lock(expected_session_id, block_id)
                        if target_busy:
                            problem, fatal = "another writer is typing into Trakker's box", False
                        else:
                            try:
                                problem, fatal = restart_guard_problem(pid, expected_session_id, rex, self.sessions_dir)
                                if not problem and last_check is not None and (stop := last_check()):
                                    return False, stop
                                if not problem:
                                    try:
                                        _out, error = rex.paste(argv)
                                    except Exception as exc:
                                        error = str(exc) or type(exc).__name__
                                    return (False, f"failed to type {command}: {error}") if error else (True, None)
                            finally:
                                maestro_lib.drop_relay_lock(target_fd)
            except maestro_lib.BorrowMissing as missing:
                problem, fatal = f"Send unavailable: {missing}", True
            finally:
                if self.sender_lock is not None:
                    self.sender_lock.release()
            if fatal:
                return False, problem
            if problem != last_hold:
                last_hold = problem
                self._update(step=step_name, step_status="waiting", step_detail=problem,
                             summary=waiting_summary, hold=problem)
            if time.monotonic() >= deadline:
                return False, last_hold or f"timed out waiting to type {command}"
            self._stop.wait(self.poll_interval)
        return False, "server is stopping"

    def _poll(self, timeout, check, timeout_msg):
        deadline = time.monotonic() + timeout
        while not self._stop.is_set():
            result, err = check()
            if result is not None or err is not None:
                return result, err
            if time.monotonic() >= deadline:
                return None, timeout_msg
            self._stop.wait(self.poll_interval)
        return None, "server is stopping"

    def _held(self, expected_session_id, block_id):
        """Run fn with the page's sender lock, the delivery gate and Trakker's target lock held: (problem or None)."""
        class Hold:
            def __enter__(inner):
                inner.stack = []
                if self.sender_lock is not None:
                    self.sender_lock.acquire()
                    inner.stack.append(self.sender_lock.release)
                gate = maestro_lib.delivery_gate()
                held = gate.__enter__()
                inner.stack.append(lambda: gate.__exit__(None, None, None))
                if held:
                    return held
                fd, busy = maestro_lib.take_target_lock(expected_session_id, block_id)
                if busy:
                    return "another writer is typing into Trakker's box"
                inner.stack.append(lambda: maestro_lib.drop_relay_lock(fd))
                return None

            def __exit__(inner, *_exc):
                for undo in reversed(inner.stack):
                    undo()
                return False
        return Hold()

    def _read_text(self, rex):
        screen, error = rex.capture_text()
        return (screen or "", None) if error is None else (None, error)

    def _pick(self, what, value, pid, sid, block_id, rex, summary):
        """Pick value session-only in Claude Code's /model or /effort picker and confirm it from the header: (ok, why).
        A pair the header already shows types nothing. Any picker left open is escaped."""
        command, index = ("/model", 0) if what == "model" else ("/effort", 1)
        parse = maestro_lib.claude_model_picker if what == "model" else maestro_lib.claude_effort_picker
        forward, back = ("down", "up") if what == "model" else ("right", "left")
        screen, error = self._read_text(rex)
        if error:
            return False, error
        if maestro_lib.claude_screen_pair(screen)[index] == value:
            return True, f"Already {value}"
        ok, err = self._type_guarded(what, command, pid, sid, block_id, rex, summary)
        if not ok:
            return False, err

        def cancel(why):
            """With the locks held: Escape the picker, only while the block still runs this process on this session."""
            if picker_owner_problem(pid, sid, rex, self.sessions_dir) is None:
                rex.picker_key("escape")
            return False, why

        def escape(why):
            with self._held(sid, block_id) as problem:
                if problem:
                    return False, f"{why}; its picker may still be open ({problem})"
                return cancel(why)

        def opened():
            text, err = self._read_text(rex)
            return (parse(text, value), None) if err is None and parse(text, value) else (None, None)
        picker, _err = self._poll(self.clear_timeout, opened, "")
        if not picker:
            return escape(f"Claude's {command} picker didn't show {value}")
        with self._held(sid, block_id) as problem:
            if problem:
                return False, f"{problem}; its {command} picker may still be open"
            for _step in range(len(picker.get("items") or picker.get("levels") or ()) + 2):
                if owner := picker_owner_problem(pid, sid, rex, self.sessions_dir):
                    return False, owner  # no key: the block may not be Trakker's any more
                if self._stop.is_set():
                    return cancel("the server is stopping")
                if picker["current"] == picker["target"]:
                    break
                _out, error = rex.picker_key(forward if picker["target"] > picker["current"] else back)
                if error:
                    return cancel(f"a key in {command} failed: {error}")
                self._stop.wait(self.poll_interval)
                text, error = self._read_text(rex)
                picker = parse(text, value) if error is None else None
                if not picker:
                    return cancel(f"Claude's {command} picker changed under the keys")
            else:
                return cancel(f"Claude's {command} picker never reached {value}")
            _out, error = rex.picker_key("s")
            if error:
                return cancel(f"pressing s in {command} failed: {error}")
        last = {}

        def confirmed():
            text, err = self._read_text(rex)
            if err is None:
                last["pair"] = maestro_lib.claude_screen_pair(text)
                if last["pair"][index] == value:
                    return True, None
            return None, None
        ok, _err = self._poll(self.clear_timeout, confirmed, "")
        if not ok:
            line = (last.get("pair") or (None, None, None))[2]
            return False, f"Trakker's header reads {line or 'nothing'}, not {value}"
        return True, f"Now {value}"

    def _pair_problem(self, rex, pair):
        text, error = self._read_text(rex)
        if error is not None:
            return f"Trakker's header can't be read before /maestro: {error}"
        found = maestro_lib.claude_screen_pair(text)
        if found[:2] != (pair["model"], pair["effort"]):
            return f"Trakker's header reads {found[2] or 'nothing'}, not {pair['model']}/{pair['effort']}"
        return None

    def _run(self, mode, target, rex, started_dt, pair=None):
        pid, old_sid, block_id = target["pid"], target["session_id"], target["block"]["block"]
        if mode == "checkpoint":
            cp_path, project = self.checkpoint_path_fn(), maestro_lib.project()
            baseline = read_checkpoint(cp_path)
            self._update(step="checkpoint", step_status="running", step_detail="Typing /checkpoint…", summary="Saving checkpoint…")
            ok, err = self._type_guarded("checkpoint", "/checkpoint", pid, old_sid, block_id, rex, "Saving checkpoint…")
            if not ok:
                return self._fail("checkpoint", f"Stopped before /clear: {err}")
            self._update(step="checkpoint", step_status="running", step_detail="Waiting for checkpoint.md…",
                         summary="Waiting for checkpoint save…")
            def check_cp():
                cur = read_checkpoint(cp_path)
                if checkpoint_confirmed(cur, baseline, started_dt, old_sid, project):
                    return cur, None
                data, _ = read_session_file(pid, self.sessions_dir)
                if data is not None and data.get("sessionId") != old_sid:
                    return None, "Trakker's session changed before checkpoint save was confirmed"
                return None, None
            saved, err = self._poll(self.checkpoint_timeout, check_cp,
                                    f"checkpoint save was not confirmed within {int(self.checkpoint_timeout)}s")
            if not saved:
                return self._fail("checkpoint", f"Stopped before /clear: {err}")
            self._update(step="checkpoint", step_status="done",
                         step_detail=f"Saved ({saved['saved']})" if saved.get("saved") else "Saved",
                         summary="Saved checkpoint · Clearing session…")

        clear_summary = "Saved checkpoint · Clearing session…" if mode == "checkpoint" else "Clearing session…"
        self._update(step="clear", step_status="running", step_detail="Typing /clear…", summary=clear_summary)
        ok, err = self._type_guarded("clear", "/clear", pid, old_sid, block_id, rex, clear_summary)
        if not ok:
            return self._fail("clear", f"Stopped at /clear: {err}")
        self._update(step="clear", step_status="running", step_detail="Waiting for fresh session…", summary="Waiting for /clear…")
        def check_clear():
            data, _ = read_session_file(pid, self.sessions_dir)
            sid = data.get("sessionId") if isinstance(data, dict) else None
            return (sid, None) if isinstance(sid, str) and sid and sid != old_sid else (None, None)
        new_sid, err = self._poll(self.clear_timeout, check_clear, f"session did not clear within {int(self.clear_timeout)}s")
        if not new_sid:
            return self._fail("clear", f"Stopped after /clear: {err}")
        self._update(step="clear", step_status="done", step_detail="Cleared", summary="Cleared · Starting /maestro…")
        with self._lock:
            self._cleared = {"pid": pid, "sid": new_sid, "block": target["block"], "mode": mode}
        self._finish(self._cleared, rex, pair)

    def _close_picker(self, pid, sid, block_id, rex):
        """Why a /model or /effort picker an earlier step left open (another writer held the box) can't be closed, or
        None once none shows. Escape goes in only with the box held and the session still sid's."""
        def showing():
            text, error = self._read_text(rex)
            return error is None and PICKER_FOOTER in text
        if not showing():
            return None
        with self._held(sid, block_id) as problem:
            if problem:
                return f"{problem}; a picker is still open"
            if owner := picker_owner_problem(pid, sid, rex, self.sessions_dir):
                return owner
            rex.picker_key("escape")
        closed, _err = self._poll(self.clear_timeout, lambda: (None, None) if showing() else (True, None), "")
        return None if closed else "an open picker didn't close on Escape"

    def _finish(self, cleared, rex, pair):
        """After /clear: the model and effort, confirmed from the header, then /maestro typed. A restart's last steps, and
        all of a finish."""
        pid, new_sid, block_id, mode = cleared["pid"], cleared["sid"], cleared["block"]["block"], cleared["mode"]
        # Only a picker step leaves a picker open; nothing shows after a fresh /clear.
        if pair and (problem := self._close_picker(pid, new_sid, block_id, rex)):
            return self._fail("model", f"Stopped before /maestro: {problem}")
        for what in (("model", "effort") if pair else ()):
            summary = f"Cleared · Setting {what} to {pair[what]}…"
            self._update(step=what, step_status="running", step_detail=f"Picking {pair[what]}…", summary=summary)
            ok, detail = self._pick(what, pair[what], pid, new_sid, block_id, rex, summary)
            if not ok:
                return self._fail(what, f"Stopped before /maestro: {detail}")
            self._update(step=what, step_status="done", step_detail=detail, summary=summary)
        if pair:
            # Both at once, from one fresh header: each pick confirmed only its own half. And again right before
            # /maestro, with the box held, after any wait for it (_pair_problem).
            last = {}

            def both():
                text, error = self._read_text(rex)
                if error is None:
                    last["pair"] = maestro_lib.claude_screen_pair(text)
                    if last["pair"][:2] == (pair["model"], pair["effort"]):
                        return True, None
                return None, None
            ok, _err = self._poll(self.clear_timeout, both, "")
            if not ok:
                line = (last.get("pair") or (None, None, None))[2]
                return self._fail("effort", f"Stopped before /maestro: Trakker's header reads {line or 'nothing'}, "
                                            f"not {pair['model']}/{pair['effort']}")

        self._update(step="maestro", step_status="running", step_detail="Typing /maestro…", summary="Cleared · Starting /maestro…")
        def last_check():
            """With the box held, right before the paste: the pair, confirmed again."""
            return self._pair_problem(rex, pair) if pair else None
        ok, err = self._type_guarded("maestro", "/maestro", pid, new_sid, block_id, rex, "Cleared · Starting /maestro…",
                                     last_check=last_check)
        if not ok:
            return self._fail("maestro", f"Stopped at /maestro: {err}")
        # The page stops here: the new Trakker's own startup reports whether it registered.
        done_summary = "Trakker checkpointed and restarted" if mode == "checkpoint" else "Trakker restarted"
        with self._lock:
            self._cleared = None
        self._update(step="maestro", step_status="done", step_detail="Typed", summary=done_summary,
                     hold=None, state="done", error=None, finished=True)
