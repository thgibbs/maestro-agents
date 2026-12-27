"""Where and how the page starts a Trakker when none runs (#1476): the project's checkout, the terminal Trakker last
registered in (a Rex session, or Maestro's tmux server), and one exact command, checked before any process starts.

The command is the one a Trakker runs on: `env MAESTRO_PROJECT=P MAESTRO_TERMINAL=T claude --model M --effort E
-n Orchestrator --session-id U /maestro`, in a new window. MAESTRO_PROJECT names the project, as the owner's own Trakker has
it (every `$M` call refuses without it), and MAESTRO_TERMINAL the backend it runs in. A tmux window gets the server's
environment, not the page's, so under tmux it also carries Maestro's socket and empty Rex names, as a worker's launch
does (bin/maestro's tmux_gemini_mark). The launch's id is Maestro's choice, so its session file and header can be told apart from any
other session's. TrakkerRestarter.launch runs it and confirms its model and effort from the header; the new Trakker's
own startup reports whether it registered.
"""

import fcntl
import json
import os
import re
import shutil
import subprocess

import maestro_lib
from rexio import REX_FLAGS, RexRefused, shape_matches

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")
START_LOCK = "trakker-start.lock"
LAUNCH_TIMEOUT_SECONDS = 15
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
VALUE = re.compile(r"[a-z][a-z0-9-]{0,79}")
TMUX_NEW_FORMAT = "#{pane_id}\t#{pane_pid}\t#{window_id}"


def terminal_env(backend, socket=None):
    if backend == "tmux":
        return ["MAESTRO_TERMINAL=tmux", f"MAESTRO_TMUX_SOCKET={socket}", "REX_BLOCK=", "REX_SESSION="]
    return ["MAESTRO_TERMINAL=rex"]


def role_name():
    """The name every Trakker's session runs under, whatever name the owner knows it by (bin/maestro's ROLE_NAME, #936)."""
    return maestro_lib.maestro_cli.ROLE_NAME


def program(project, model, effort, session_id, backend="rex", socket=None, name=None):
    """The one command a started Trakker runs."""
    return ["env", f"MAESTRO_PROJECT={project}", *terminal_env(backend, socket), "claude", "--model", model,
            "--effort", effort, "-n", name or role_name(), "--session-id", session_id, "/maestro"]


_CLAUDE = ("claude", "--model", None, "--effort", None, "-n", None, "--session-id", None, "/maestro")
REX_START = ("run", "-s", None, "--focus=false", "--json", "--label", None, "-c", None, *REX_FLAGS, "--",
             "env", None, "MAESTRO_TERMINAL=rex", *_CLAUDE)
TMUX_START = ("-u", "-S", None, "new-window", "-d", "-P", "-F", TMUX_NEW_FORMAT, "-t", None, "-c", None, "--",
              "env", None, "MAESTRO_TERMINAL=tmux", None, "REX_BLOCK=", "REX_SESSION=", *_CLAUDE)
# After a reboot, with no session to open a window in: a new one for the project, named after it, Trakker in its first
# window (q746).
REX_NEW = ("new", None, "--cwd", None, "--window", None, "--json", *REX_FLAGS, "--",
           "env", None, "MAESTRO_TERMINAL=rex", *_CLAUDE)
TMUX_NEW_SESSION = ("-u", "-S", None, "new-session", "-d", "-P", "-F", TMUX_NEW_FORMAT, "-s", None, "-c", None, "--",
                    "env", None, "MAESTRO_TERMINAL=tmux", None, "REX_BLOCK=", "REX_SESSION=", *_CLAUDE)


def program_problem(env, tail):
    """Why the command's values aren't a Trakker start's, or None: the shape is checked by the caller. env is the
    MAESTRO_PROJECT= argument, tail the claude command."""
    model, effort, name, session_id = tail[2], tail[4], tail[6], tail[8]
    project = env.partition("=")[2] if env.startswith("MAESTRO_PROJECT=") else ""
    if not PROJECT.fullmatch(project):
        return "the start doesn't name a project"
    if not NAME.fullmatch(name) or name != role_name():
        return "the start isn't under the coordinator's name"
    if not (VALUE.fullmatch(model) and VALUE.fullmatch(effort)):
        return "the start's model or effort isn't one"
    if not SESSION_ID.fullmatch(session_id):
        return "the start's session id isn't a UUID"
    return None


def start_argv_problem(argv):
    """Why argv isn't exactly a Trakker start in a Rex session or on Maestro's tmux server, or None."""
    argv = list(argv)
    tail = argv[-len(_CLAUDE):]
    if shape_matches(REX_START, argv):
        if not (argv[2].startswith("session:") and os.path.isabs(argv[8])):
            return "the Rex start's session or folder isn't one"
        if argv[6] != tail[6]:
            return "the Rex start's label isn't its name"
        return program_problem(argv[-len(_CLAUDE) - 2], tail)
    if shape_matches(REX_NEW, argv):
        env = argv[-len(_CLAUDE) - 2]
        if argv[1] != env.partition("=")[2] or not os.path.isabs(argv[3]):
            return "the new Rex session isn't the project's, in an absolute folder"
        if argv[5] != tail[6]:
            return "the new Rex session's window isn't its name"
        return program_problem(env, tail)
    for shape, new in ((TMUX_START, False), (TMUX_NEW_SESSION, True)):
        if not shape_matches(shape, argv):
            continue
        socket = maestro_lib.tmux_socket()
        if argv[2] != socket or argv[-len(_CLAUDE) - 3] != f"MAESTRO_TMUX_SOCKET={socket}":
            return "the tmux start isn't on Maestro's server"
        env = argv[-len(_CLAUDE) - 5]
        if new and argv[9] != env.partition("=")[2]:
            return "the new tmux session isn't named for the project"
        if (not new and not argv[9].endswith(":")) or not os.path.isabs(argv[11]):
            return "the tmux start isn't in a session, in an absolute folder"
        return program_problem(env, tail)
    return "it isn't a Trakker start"


# read_registration's words (bin/maestro) for a registration that is surely no running Trakker's: none, or its process
# gone. Any other problem (a file that can't be read, ps failing, a bad shape) can't rule one out.
REGISTRATION_ABSENT = ("hasn't registered", "isn't running any more")


def running_trakker_problem(sessions_dir, read_registration_fn, in_scope_fn=None):
    """Why a Trakker already runs, or may, for this project, or None: its live registration or one that can't be
    ruled out, or any live Claude Code session under the role's name or an earlier one (any case) in the project's scope.
    A session file that can't be read holds too."""
    reg, error = read_registration_fn()
    if reg:
        return f"Trakker is already running (pid {reg.get('pid')})"
    if not any(words in (error or "") for words in REGISTRATION_ABSENT):
        return f"Trakker's registration can't be ruled out ({error}), so a running Trakker can't be either"
    req = maestro_lib._req
    in_scope_fn = in_scope_fn or req("in_scope")
    is_coordinator_name = req("is_coordinator_name")
    found = []
    try:
        names = sorted(os.listdir(sessions_dir))
    except OSError as error:
        return f"Claude Code's sessions can't be read ({error.strerror or error}), so a running Trakker can't be ruled out"
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(sessions_dir, name), encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            continue  # it ended while the folder was read
        except (OSError, ValueError):
            return f"Claude Code's session file {name} can't be read, so a running Trakker can't be ruled out"
        if not isinstance(data, dict) or not isinstance(data.get("name"), str) or not isinstance(data.get("cwd"), str):
            continue
        pid = data.get("pid")
        if (is_coordinator_name(data["name"]) and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
                and in_scope_fn(data["cwd"])):
            found.append(data)
    if not found:
        return None
    starts = req("process_start_times")({data["pid"] for data in found})  # a session file outlives its process
    for data in found:
        alive = req("liveness")(data, starts)["alive"]
        if alive is None:
            return f"ps failed, so the Trakker session in {data['cwd']} can't be ruled out"
        if alive:
            return f"a Trakker session already runs in {data['cwd']} (pid {data['pid']})"
    return None


def start_problem(sessions_dir, read_registration_fn, *, gate_held=False):
    """Why a Start would be refused by Settings or by what's running, or None: Claude disabled in Settings, as a launch
    refuses it (provider_disabled_problem), delivery held (a managed coordinator's barrier, which outlives the page that
    set it), then running_trakker_problem. The menu and the locked launch both ask it. gate_held: the caller holds
    delivery_gate already, and its journal lock is exclusive, so it isn't taken again."""
    # Borrowed through _req, as the page borrows every bin/maestro helper: a missing one is BorrowMissing, never a crash.
    if problem := maestro_lib._req("provider_disabled_problem")("claude"):
        return f"{problem}, and Trakker runs on Claude"
    if not gate_held:
        with maestro_lib.delivery_gate() as held:
            if held:
                return held
    return running_trakker_problem(sessions_dir, read_registration_fn)


class StartLock:
    """The machine's one Trakker start for this project at a time: an flock beside the project's queue."""

    def __init__(self, folder=None):
        self.path = os.path.join(folder or maestro_lib.state_dir(), START_LOCK)
        self.fd = None

    def take(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def drop(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def raw_registration(path=None):
    """The last registration as written, whether or not its process still runs: where Trakker last ran."""
    try:
        with open(path or maestro_lib.registration_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class Launcher:
    """The project's checkout and terminal, and the start itself. Everything it runs is checked by start_argv_problem
    first."""

    def __init__(self, project, *, registration_path_fn=None, run=None):
        self.project = project
        self.registration_path_fn = registration_path_fn or maestro_lib.registration_path
        self._run = run or self._exec

    def checkout(self):
        """The project's checkout: its project file's launch_cwd, where Maestro launches its agents, in a git checkout
        or one of its folders, or else its first agent root that is a git checkout. Either must be this project's own, as a launch checks (claiming_project)."""
        cli = maestro_lib.maestro_cli
        name = cli.project_name()
        if cli.read_project_file(name)[0].get("launch_cwd") is not None:
            found = cli.project_launch_cwd()
            if not (found and cli.git_common_dir(found)):  # a launch folder may sit inside its checkout
                return None, f"the project's launch folder {found or '(not an absolute path)'} isn't a git checkout"
        else:
            roots = cli.project_agent_roots()
            found = next((root for root in roots if os.path.exists(os.path.join(root, ".git"))), None)
            if not found:
                return None, "the project has no checkout among its agent roots to start Trakker in"
        if not cli.in_scope(found):
            owner = cli.claiming_project(found)
            return None, (f"{found} isn't the {name} project's own: "
                          f"{f'the {owner} project claims it' if owner else 'its agent_roots leave it out'}")
        return found, None

    def place(self):
        """(where a start opens its window, problem): {"backend", "rex_session"} for Rex, plus tmux's "session", and
        "new" for a session the start makes. In order: the session Trakker last ran in, if it's still there; else the
        project's own (named for it); else, under tmux, the server's only session. With none of those, a new one named
        for the project, as after a reboot (q746), except on a tmux server whose several sessions are none of them:
        that holds, since which one is the owner's to say."""
        cli = maestro_lib.maestro_cli
        reg = raw_registration(self.registration_path_fn()) or {}
        kind = cli.terminal_kind()
        if kind == "tmux":
            socket = maestro_lib.tmux_socket()  # a pane id is unique only within its server
            panes, error = cli.tmux_panes()
            if error is not None and cli.CODEX_LAUNCHER.NO_TMUX_SERVER.search(error):
                panes = []  # no server: the new session starts it
            elif error is not None:
                return None, f"tmux's panes can't be read ({error})"
            sessions = sorted({pane["session"] for pane in panes})
            last = next((pane["session"] for pane in panes
                         if reg.get("rex_session") == socket and pane["pane"] == reg.get("block")), None)
            own = self.project if self.project in sessions else None
            session = last or own or (sessions[0] if len(sessions) == 1 else None)
            if session is not None:
                return {"backend": "tmux", "rex_session": socket, "session": session}, None
            if sessions:
                return None, (f"Maestro's tmux server has several sessions and none is where Trakker last ran or named "
                              f"{self.project}: start Trakker in one by hand, or name one {self.project}")
            return {"backend": "tmux", "rex_session": socket, "session": self.project, "new": True}, None
        if kind != "rex":
            return None, "Maestro's terminal backend isn't Rex or tmux"
        listed, error = cli.list_terminal_sessions()
        if error is not None:
            # The page never starts a Rex server (q748): with none to reach, the owner opens Rex first.
            return None, f"Rex isn't reachable ({error}): open Rex, then Start Trakker again"
        rex_session = reg.get("rex_session")
        if isinstance(rex_session, str) and rex_session in {entry["session"] for entry in listed}:
            return {"backend": "rex", "rex_session": rex_session}, None
        own = sorted(entry["session"] for entry in listed if entry.get("label") == self.project)
        if own:
            return {"backend": "rex", "rex_session": own[0]}, None
        return {"backend": "rex", "rex_session": None, "new": True}, None

    def argv(self, place, cwd, model, effort, session_id):
        name = role_name()
        tail = program(self.project, model, effort, session_id, place["backend"], place["rex_session"], name)
        if place["backend"] == "tmux" and place.get("new"):
            return ["-u", "-S", place["rex_session"], "new-session", "-d", "-P", "-F", TMUX_NEW_FORMAT,
                    "-s", place["session"], "-c", cwd, "--", *tail]
        if place["backend"] == "tmux":
            return ["-u", "-S", place["rex_session"], "new-window", "-d", "-P", "-F", TMUX_NEW_FORMAT,
                    "-t", f"{place['session']}:", "-c", cwd, "--", *tail]
        if place.get("new"):
            return ["new", self.project, "--cwd", cwd, "--window", name, "--json", *REX_FLAGS, "--", *tail]
        return ["run", "-s", place["rex_session"], "--focus=false", "--json", "--label", name, "-c", cwd,
                *REX_FLAGS, "--", *tail]

    def start(self, place, cwd, model, effort, session_id):
        """Open the window: (its terminal target for rexio.terminal_for, problem)."""
        argv = self.argv(place, cwd, model, effort, session_id)
        problem = start_argv_problem(argv)
        if problem:
            raise RexRefused(problem)
        out, error = self._run(place["backend"], argv)
        if error is not None:
            return None, f"the start failed: {error}"
        if place["backend"] == "tmux":
            fields = (out or "").strip().split("\t")
            if len(fields) != 3 or not fields[1].isdigit():
                return None, "tmux didn't say which pane it opened"
            return {"backend": "tmux", "rex_session": place["rex_session"], "block": fields[0],
                    "pane_pid": int(fields[1])}, None
        rex_session = place["rex_session"]
        try:
            answer = json.loads(out or "{}")
            if place.get("new"):  # {"session_id", "initial_windows": [{"block_ids": [...]}]}, as rex new prints it
                rex_session = answer.get("session_id")
                answer = (answer.get("initial_windows") or [{}])[0]
            block = (answer.get("block_ids") or [None])[0]
        except (ValueError, AttributeError, TypeError):
            block = None
        if not (isinstance(block, str) and block.startswith("block:")
                and isinstance(rex_session, str) and rex_session.startswith("session:")):
            return None, "Rex didn't say which block it opened"
        return {"rex_session": rex_session, "block": block}, None

    @staticmethod
    def _exec(backend, argv):
        binary = shutil.which(backend)
        if not binary:
            return None, f"{backend} is not on PATH"
        try:
            result = subprocess.run([binary, *argv], capture_output=True, text=True, timeout=LAUNCH_TIMEOUT_SECONDS,
                                    errors="replace", stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as error:
            return None, str(error)
        if result.returncode != 0:
            lines = (result.stderr or "").strip().splitlines()
            return None, (lines[0][:200] if lines else f"exit {result.returncode}")
        return result.stdout, None
