"""The Codex launcher under tmux (#806, docs/codex-app-server-plan.md, "Launch", "Close and the leftover server" and
"Failures"): `maestro codex-pane`, which starts Codex's app-server and then becomes the TUI attached to it, the record
it leaves for cleanup, and the watch's pass that stops a server whose pane is gone.

bin/maestro_cli.py loads this file by its path, as it loads the agent adapters, so it never imports maestro_cli. It uses
the standard library only.

A launch's pane runs

    maestro codex-pane --socket ~/.maestro/codex/<key>.sock [-c NAME=VALUE]... -- /path/to/codex --remote unix://<socket> [TUI]...

The codex there is the one the launch found on PATH, by its absolute path, and runs both the server and the TUI:
the pane's PATH is tmux's, which can name another.

The key is a random 16-hex token made when the launch is planned. The launcher creates <key>.json in the same folder
before it starts anything, so two launches never share a key, then starts `codex app-server` as its child, waits for its
socket to answer, and execs the TUI in its own pid. tmux makes a pane's process the leader of its own session and process
group (checked with tmux 3.6), so the server is in the group whose id is the pane's pid, and the TUI keeps that pid.

When the pane's process dies, the kernel sends SIGHUP to that group, which ends a child that doesn't ignore it. A server
that outlives its pane anyway (it handles SIGHUP, or the TUI quit and left it) is the watch's to stop: cleanup_once reads
every record, and stops a server only on positive evidence that its pane is gone.
"""

import datetime
import importlib.util
import json
import os
import re
import secrets
import select
import signal
import socket
import subprocess
import sys
import time
import tomllib

KEY = re.compile(r"[0-9a-f]{16}")
SETTING = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*=.*", re.DOTALL)
SUBCOMMAND = "codex-pane"
SERVER_WAIT_SECONDS = 10
STOP_WAIT_SECONDS = 2
LOG_TAIL_BYTES = 2000
# tmux's answers when no server runs on a socket: a socket file with nothing behind it, and no socket file at all
# (both seen with tmux 3.6).
NO_TMUX_SERVER = re.compile(r"no server running on |error connecting to .*\(No such file or directory\)")


def new_key():
    """A launch's key: 16 lowercase hex characters from the secrets module."""
    return secrets.token_hex(8)


def codex_dir():
    """The launcher's folder: ~/.maestro/codex, or MAESTRO_CODEX_DIR when a test sets it."""
    return os.environ.get("MAESTRO_CODEX_DIR") or os.path.join(os.path.expanduser("~"), ".maestro", "codex")


def socket_path(key):
    """The app-server's Unix socket for a key."""
    return os.path.join(codex_dir(), key + ".sock")


def record_path(key):
    """The launcher's record for a key."""
    return os.path.join(codex_dir(), key + ".json")


def log_path(key):
    """Where the app-server's stderr goes."""
    return socket_path(key) + ".log"


def control_path(key):
    """The supervising launcher's local control socket for screen swaps (#1463)."""
    return os.path.join(codex_dir(), key + ".ctl")


def key_from_socket(sock):
    """The 16-hex launcher key for a socket under codex_dir(), or None."""
    if not isinstance(sock, str) or os.path.dirname(sock) != codex_dir():
        return None
    name = os.path.basename(sock)
    key = name[:-len(".sock")] if name.endswith(".sock") else ""
    return key if KEY.fullmatch(key) else None


PRE_SWAP_REASON = "this Codex pane was launched before app-server screen swap support; relaunch it to clear"
CONTROL_MAX_BYTES = 64 * 1024
UNIX_PATH_MAX = 100  # below macOS (104) and Linux (108) sun_path limits


def short_control_dir():
    """Private per-user folder under /tmp for short control socket targets when codex_dir() exceeds UNIX_PATH_MAX."""
    return os.path.join("/tmp", f"maestro-codex-{os.getuid()}")


def ensure_short_control_dir():
    """Create/verify the private short control socket directory: real directory owned by the current uid, mode 0700."""
    folder = short_control_dir()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    st = os.lstat(folder)
    if not os.path.isdir(folder) or os.path.islink(folder) or st.st_uid != os.getuid():
        raise OSError(f"{folder} is not a private directory owned by uid {os.getuid()}")
    os.chmod(folder, 0o700)
    return folder


def remove_control_socket(path):
    """Remove a launcher control socket, and when it is a symlink into our private short folder, remove that target too."""
    if os.path.islink(path):
        target = os.path.realpath(path)
        short_root = os.path.realpath(short_control_dir())
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        if os.path.dirname(target) == short_root and os.path.lexists(target) and not os.path.isdir(target):
            try:
                os.unlink(target)
            except FileNotFoundError:
                pass
    elif os.path.lexists(path):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def control_request(key, payload, timeout=5.0):
    """Send one newline-delimited JSON request to a supervising launcher's control socket and read its JSON reply."""
    ctl = control_path(key)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(os.path.realpath(ctl))
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > CONTROL_MAX_BYTES:
                raise ValueError("control reply too large")
        line = buf.split(b"\n", 1)[0]
        if not line:
            raise ValueError("empty control reply")
        reply = json.loads(line.decode("utf-8"))
        if not isinstance(reply, dict):
            raise ValueError("non-object control reply")
        return reply
    finally:
        sock.close()


def launcher_status_problem(record, key, timeout=5.0, *, require_tui=True, relaunch_hint=False):
    """Read-only health check against a supervising launcher's control socket (#1463)."""
    suffix = ". Relaunch the pane" if relaunch_hint else ""
    if PROCS.available and not pane_alive(record):
        return f"its pane is no longer the launcher's process{suffix}"
    try:
        reply = control_request(key, {"op": "status"}, timeout=timeout)
    except (OSError, ValueError) as error:
        return f"its Codex launcher isn't answering ({error}){suffix}"
    if not reply.get("ok"):
        return f"its Codex launcher refused status ({reply.get('error') or 'unknown error'}){suffix}"
    if reply.get("pane_pid") != record.get("pane_pid") or not reply.get("server_alive"):
        return f"its Codex launcher reports the pane or server changed{suffix}"
    if require_tui and (reply.get("awaiting_attach") or not reply.get("tui_alive")
                        or reply.get("attach_state") not in (None, "attached")):
        return f"its Codex pane currently has no attached screen{suffix}"
    return None


def attached_screen_problem(sock, timeout=2.0):
    """Read-only launcher readiness guard for ordinary app-server writers (relay, notify, set, compact) and watch
    checks (#1463 round 4 f2). Holds supervising panes while their TUI is absent or attaching, telling the caller to
    relaunch. Pre-change panes (no control_socket, or sockets without a launcher record) are unaffected."""
    key = key_from_socket(sock) if sock else None
    if not key:
        return None
    record, err = read_record(key)
    if err:
        return f"its launcher record can't be read ({err})"
    if record is None:
        return None
    ctl = record.get("control_socket")
    if not isinstance(ctl, str) or not ctl:
        return None
    if ctl != control_path(key) or not os.path.lexists(ctl):
        return "its Codex launcher control socket is missing. Relaunch the pane"
    return launcher_status_problem(record, key, timeout=timeout, require_tui=True, relaunch_hint=True)


def screen_swap_problem(sock, timeout=5.0, *, require_tui=True):
    """Why this Codex app-server socket's pane cannot swap screens in place, or None when its supervising launcher
    answers healthy on its control socket. Pre-change panes (no control_socket) hold and tell the caller to relaunch."""
    key = key_from_socket(sock)
    if not key:
        return "this Codex socket isn't under Maestro's launcher folder"
    record, err = read_record(key)
    if err:
        return f"its launcher record can't be read ({err})"
    if record is None:
        return PRE_SWAP_REASON
    ctl = record.get("control_socket")
    if not isinstance(ctl, str) or ctl != control_path(key) or not os.path.lexists(ctl):
        return PRE_SWAP_REASON
    return launcher_status_problem(record, key, timeout=timeout, require_tui=require_tui, relaunch_hint=True)


def launcher_argv(key, server_settings, tui_argv, *, maestro, program):
    """The pane's argv: maestro's own program, then codex-pane with the socket and the server's -c settings, then the TUI's
    argv after `--`. server_settings are NAME=VALUE strings; tui_argv is what follows `--remote unix://<socket>`; program is
    codex's absolute path."""
    sock = socket_path(key)
    settings = [word for setting in server_settings for word in ("-c", setting)]
    return [maestro, SUBCOMMAND, "--socket", sock, *settings, "--", program, "--remote", "unix://" + sock, *tui_argv]


def parse_launcher_argv(argv):
    """(key, server_settings, tui_argv, program) from a pane's argv as launcher_argv builds it, or None for any other argv. The
    first word (maestro's program) isn't checked. The socket must be exactly codex_dir()/<key>.sock, and the TUI must be
    `--remote` on that same socket, run by a program named codex at an absolute path."""
    if not isinstance(argv, list) or not all(isinstance(word, str) for word in argv) or len(argv) < 4:
        return None
    if argv[1:3] != [SUBCOMMAND, "--socket"]:
        return None
    sock = argv[3]
    name = os.path.basename(sock)
    key = name[:-len(".sock")] if name.endswith(".sock") else ""
    if not KEY.fullmatch(key) or sock != socket_path(key):
        return None
    settings, at = [], 4
    while at < len(argv) and argv[at] == "-c":
        if at + 1 >= len(argv) or not SETTING.fullmatch(argv[at + 1]):
            return None
        settings.append(argv[at + 1])
        at += 2
    if len(argv) < at + 4 or argv[at] != "--" or argv[at + 2:at + 4] != ["--remote", "unix://" + sock]:
        return None
    program = argv[at + 1]
    if not os.path.isabs(program) or os.path.basename(program) != "codex":
        return None
    return key, settings, argv[at + 4:], program


# Process identity for pane recovery and cleanup.

class Procs:
    """The process reads cleanup needs, from /proc. A test passes its own object with the same methods."""

    available = sys.platform.startswith("linux") and os.path.isdir("/proc")

    def stat(self, pid):
        """/proc/<pid>/stat's fields after the name (state first), or None once the pid is gone or a zombie."""
        if not self.available:
            return None
        try:
            with open(f"/proc/{int(pid)}/stat", encoding="utf-8", errors="replace") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
        except (OSError, IndexError, ValueError):
            return None
        if len(fields) < 20 or fields[0] in ("Z", "X"):
            return None
        return fields

    def start(self, pid):
        """A live process's start time in clock ticks since boot (stat field 22), or None."""
        fields = self.stat(pid)
        return int(fields[19]) if fields and fields[19].isdigit() else None

    def pgid(self, pid):
        """A live process's process group id, or None."""
        fields = self.stat(pid)
        return int(fields[2]) if fields and fields[2].isdigit() else None

    def argv(self, pid):
        """A live process's argv, or None."""
        if not self.available:
            return None
        try:
            with open(f"/proc/{int(pid)}/cmdline", "rb") as handle:
                raw = handle.read()
        except (OSError, ValueError):
            return None
        return [word.decode("utf-8", "surrogateescape") for word in raw.split(b"\0")[:-1]] if raw else None

    def pids(self):
        """Every pid in /proc."""
        if not self.available:
            return []
        try:
            return [int(name) for name in os.listdir("/proc") if name.isdigit()]
        except OSError:
            return []


class DarwinProcs:
    """Use the kernel's microsecond start time across exec and retain argument boundaries, including spaces in paths."""

    available = True

    def __init__(self):
        import ctypes
        self.lib = ctypes.CDLL(None)

    def start(self, pid):
        import ctypes
        import struct
        # sys/proc_info.h: PROC_PIDTBSDINFO, struct proc_bsdinfo ends with timeval seconds and microseconds.
        info = struct.Struct("=12I48x6I2Q")
        buf = ctypes.create_string_buffer(info.size)
        if self.lib.proc_pidinfo(pid, 3, ctypes.c_uint64(0), buf, info.size) != info.size:
            return None
        fields = info.unpack(buf.raw)
        if fields[3] != pid or fields[1] == 5:  # SZOMB
            return None
        return fields[-2] * 1_000_000 + fields[-1]

    def pgid(self, pid):
        try:
            return os.getpgid(pid)
        except OSError:
            return None

    def argv(self, pid):
        import ctypes
        # CTL_KERN, KERN_PROCARGS2: argc, executable path, NUL padding, argv, environment.
        mib = (ctypes.c_int * 3)(1, 49, pid)
        buf = ctypes.create_string_buffer(os.sysconf("SC_ARG_MAX"))
        size = ctypes.c_size_t(len(buf))
        if self.lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0):
            return None
        argc = ctypes.c_int.from_buffer(buf).value
        raw = buf.raw[ctypes.sizeof(ctypes.c_int):size.value]
        args = raw.partition(b"\0")[2].lstrip(b"\0").split(b"\0", argc)
        return [os.fsdecode(arg) for arg in args[:argc]] if argc > 0 and len(args) > argc else None

    def pids(self):
        import ctypes
        capacity = self.lib.proc_listallpids(None, 0) + 128
        buf = (ctypes.c_int * capacity)()
        count = self.lib.proc_listallpids(buf, ctypes.sizeof(buf))
        if not 0 < count < capacity:
            raise OSError("couldn't read the process list")
        return buf[:count]


PROCS = DarwinProcs() if sys.platform == "darwin" else Procs()


def now_text():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# The launcher

def create_record(key, record):
    """Write a key's first record, refusing with FileExistsError if one is there. It's written whole to a temporary file
    and linked into place, so a reader never sees half of it and the link fails if the name is taken, as O_EXCL would."""
    path = record_path(key)
    temp = f"{path}.{os.getpid()}.new"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
        os.link(temp, path)
    finally:
        os.unlink(temp)


def rewrite_record(key, record):
    """Replace a key's record whole: written to a temporary file and renamed over it."""
    path = record_path(key)
    temp = f"{path}.{os.getpid()}.new"
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
        json.dump(record, handle, sort_keys=True)
    os.replace(temp, path)


def spawn_server(argv, sock, environ):
    """Start the app-server as the launcher's child, in its process group, with MAESTRO_CODEX_SOCKET set and its stderr
    to the socket's log. Its stdin and stdout are kept off the pane, which is the TUI's."""
    with open(os.open(sock + ".log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as log:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                env={**environ, "MAESTRO_CODEX_SOCKET": sock})


def spawn_tui(argv, environ):
    """Start the attached `codex --remote` TUI as the supervising launcher's foreground child in the pane's process group."""
    return subprocess.Popen(argv, env=dict(environ))


def wait_for_socket(sock, server, timeout):
    """None once the socket accepts a connection, or why it didn't within timeout seconds."""
    deadline = time.monotonic() + timeout
    while True:
        code = server.poll()
        if code is not None:
            return f"the server exited ({code}) before its socket accepted a connection"
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(os.path.realpath(sock))  # the short path Codex links it to
            return None
        except OSError:
            pass
        finally:
            probe.close()
        if time.monotonic() >= deadline:
            return f"the server didn't accept a connection on {sock} within {timeout:g} s"
        time.sleep(0.05)


def stop_child(server):
    """SIGTERM the launcher's own child and give it a moment to go. Returns whether the child was positively reaped."""
    if server.poll() is not None:
        return True
    try:
        server.send_signal(signal.SIGTERM)
        server.wait(STOP_WAIT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return server.poll() is not None


def clear_pane_terminal(stream=None):
    """Reset and clear the pane's terminal after stopping the previous TUI so an old composer frame cannot remain
    visible during replacement bootstrap (#1463 round 4 f1). No-op when stdout is not a tty."""
    target = sys.stdout if stream is None else stream
    try:
        if not target.isatty():
            return
        target.write("\x1b[?1049l\x1b[0m\x1b[2J\x1b[3J\x1b[H")
        target.flush()
    except (OSError, ValueError):
        pass


def stop_tui(tui):
    """Stop the launcher's TUI child, escalating to SIGKILL if it ignores SIGTERM, and reap it."""
    if tui is None:
        return
    if not stop_child(tui):
        try:
            tui.kill()
            tui.wait(STOP_WAIT_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            pass


def bind_control_socket(ctl):
    """Create and listen on the launcher's local control socket with mode 0600. When ctl exceeds UNIX_PATH_MAX,
    binds a short target in the private per-user folder under /tmp and symlinks ctl to it (#1463)."""
    use_short = len(ctl.encode("utf-8")) > UNIX_PATH_MAX
    if use_short:
        folder = ensure_short_control_dir()
        bind_target = os.path.join(folder, os.path.basename(ctl))
        if os.path.lexists(bind_target):
            raise OSError(f"{bind_target} already exists")
    else:
        bind_target = ctl
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o177)
    try:
        listener.bind(bind_target)
    except OSError:
        listener.close()
        raise
    finally:
        os.umask(old_umask)
    try:
        os.chmod(bind_target, 0o600)
        if use_short:
            os.symlink(bind_target, ctl)
        listener.listen(4)
        listener.setblocking(False)
    except OSError:
        listener.close()
        remove_control_socket(ctl)
        if os.path.lexists(bind_target):
            try:
                os.unlink(bind_target)
            except FileNotFoundError:
                pass
        raise
    return listener


def refresh_attach_state(state):
    """Reap a TUI child if it exited. Replacement TUIs stay in 'attaching' until explicitly promoted via
    confirm_attach (never by elapsed time, #1463 round 3 f3): an exit while attaching transitions back to
    awaiting_attach with attach_error so the failure can be reported; an exit while attached records
    state['exit_code'] so every caller (including handle_control) causes the launcher to exit (#1463 v358 f4)."""
    if state.get("exit_code") is not None:
        return state["exit_code"]
    tui = state["tui"]
    if tui is not None:
        code = tui.poll()
        if code is not None:
            state["tui"] = None
            state["attached_thread"] = None
            if state["attach_state"] == "attaching":
                state["attach_state"] = "awaiting_attach"
                state["awaiting_attach"] = True
                state["pending_thread"] = None
                state["attach_error"] = f"replacement TUI exited during bootstrap (code {code})"
                return None
            if not state["awaiting_attach"]:
                exit_code = code if code >= 0 else 128 - code
                state["attach_state"] = "exiting"
                state["exit_code"] = exit_code
                return exit_code
    return None


def handle_control(client, *, pid, server, sock, tui_prog, environ, state):
    """Serve one control socket request (status, close_screen, attach_screen, confirm_attach) and send one JSON line
    reply. Returns any recorded unplanned TUI exit code so run_launcher exits immediately (#1463 v358 f4)."""
    client.settimeout(2.0)
    try:
        buf = b""
        while b"\n" not in buf and len(buf) <= CONTROL_MAX_BYTES:
            chunk = client.recv(4096)
            if not chunk:
                break
            buf += chunk
        req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        refresh_attach_state(state)
        if not isinstance(req, dict):
            reply = {"ok": False, "error": "request must be a JSON object"}
        else:
            op = req.get("op")
            if op == "status":
                tui = state["tui"]
                alive = bool(tui is not None and tui.poll() is None)
                attached = state.get("attached_thread") if (alive and state["attach_state"] == "attached") else None
                reply = {"ok": True, "pane_pid": pid, "server_pid": server.pid,
                         "server_alive": server.poll() is None,
                         "tui_pid": tui.pid if tui is not None else None,
                         "tui_alive": alive,
                         "awaiting_attach": state["awaiting_attach"] or state["attach_state"] != "attached",
                         "attach_state": state["attach_state"],
                         "attached_thread": attached,
                         "pending_thread": state.get("pending_thread"),
                         "attach_error": state.get("attach_error")}
            elif state.get("exit_code") is not None and op in ("close_screen", "attach_screen", "confirm_attach"):
                reply = {"ok": False, "error": "the Codex TUI exited and the pane is closing"}
            elif op == "close_screen":
                state["awaiting_attach"] = True
                state["attach_state"] = "awaiting_attach"
                state["attached_thread"] = None
                state["pending_thread"] = None
                state["attach_error"] = None
                stop_tui(state["tui"])
                state["tui"] = None
                clear_pane_terminal()
                reply = {"ok": True, "pane_pid": pid, "server_pid": server.pid,
                         "server_alive": server.poll() is None}
            elif op == "attach_screen":
                tui_args = req.get("tui_argv")
                if not (isinstance(tui_args, list) and len(tui_args) >= 2 and tui_args[0] == "resume"
                        and all(isinstance(w, str) and w and "\0" not in w for w in tui_args)):
                    reply = {"ok": False, "error": "tui_argv must be a resume argument list"}
                elif server.poll() is not None:
                    reply = {"ok": False, "error": "the Codex app-server has exited"}
                elif state["tui"] is not None and state["tui"].poll() is None:
                    # Reject attach_screen while a live TUI is already running so repair/attach can never
                    # silently kill a live screen holding an owner draft (#1463 round 2 f1).
                    reply = {"ok": False, "error": "a TUI screen is already attached; close it first"}
                else:
                    state["tui"] = None
                    state["attached_thread"] = None
                    state["attach_error"] = None
                    full_argv = [tui_prog, "--remote", "unix://" + sock, *tui_args]
                    try:
                        state["tui"] = spawn_tui(full_argv, environ)
                        state["attach_state"] = "attaching"
                        state["awaiting_attach"] = True
                        state["attached_thread"] = None
                        state["pending_thread"] = tui_args[1]
                        reply = {"ok": True, "pane_pid": pid, "server_pid": server.pid,
                                 "tui_pid": state["tui"].pid, "attach_state": state["attach_state"],
                                 "attached_thread": None, "pending_thread": tui_args[1]}
                    except OSError as error:
                        state["attach_state"] = "awaiting_attach"
                        state["awaiting_attach"] = True
                        state["attach_error"] = f"the TUI didn't start: {error}"
                        reply = {"ok": False, "error": state["attach_error"]}
            elif op == "confirm_attach":
                thread_id = req.get("thread_id")
                tui_pid = req.get("tui_pid")
                tui = state["tui"]
                if not isinstance(thread_id, str) or not thread_id:
                    reply = {"ok": False, "error": "confirm_attach requires thread_id"}
                elif server.poll() is not None:
                    reply = {"ok": False, "error": "the Codex app-server has exited"}
                elif tui is None or tui.poll() is not None:
                    reply = {"ok": False, "error": state.get("attach_error") or "the replacement TUI is not running"}
                elif tui_pid is not None and tui.pid != tui_pid:
                    reply = {"ok": False, "error": "the running TUI pid does not match confirm_attach"}
                elif state["attach_state"] == "attached" and state.get("attached_thread") == thread_id:
                    reply = {"ok": True, "pane_pid": pid, "server_pid": server.pid, "tui_pid": tui.pid,
                             "attach_state": "attached", "attached_thread": thread_id}
                elif state["attach_state"] != "attaching" or state.get("pending_thread") != thread_id:
                    reply = {"ok": False, "error": f"launcher is not attaching {thread_id}"}
                else:
                    state["attach_state"] = "attached"
                    state["awaiting_attach"] = False
                    state["attached_thread"] = thread_id
                    state["pending_thread"] = None
                    state["attach_error"] = None
                    reply = {"ok": True, "pane_pid": pid, "server_pid": server.pid, "tui_pid": tui.pid,
                             "attach_state": "attached", "attached_thread": thread_id}
            else:
                reply = {"ok": False, "error": f"unknown op {op!r}"}
    except (OSError, ValueError) as error:
        reply = {"ok": False, "error": str(error)}
    try:
        client.sendall((json.dumps(reply) + "\n").encode("utf-8"))
    except OSError:
        pass
    finally:
        client.close()
    return state.get("exit_code")


def log_tail(key):
    try:
        with open(log_path(key), "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - LOG_TAIL_BYTES))
            return handle.read().decode("utf-8", "replace").strip()
    except OSError:
        return ""


def prepare_restart(sock, settings, tui):
    """Load the saved thread before the remote TUI attaches. Codex 0.177.1's remote resume omits permissions,
    so a server started with worker defaults alone can restore the previous turn's profile instead."""
    spec = importlib.util.spec_from_file_location("maestro_codex_rpc", os.path.join(os.path.dirname(__file__), "codex_rpc.py"))
    rpc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rpc)
    try:
        # The launcher's settings and resume arguments are the ones checked by rex_restart_allowed.
        _, thread, cd, cwd, model_flag, model, config_flag, effort, *_ = tui
        if (cd, model_flag, config_flag) != ("-C", "-m", "-c"):
            return "invalid Codex restart arguments"
        config = tomllib.loads("\n".join([*settings, effort]))
        workspace = config["sandbox_workspace_write"]
        params = dict(threadId=thread, excludeTurns=True, cwd=cwd, model=model, sandbox=config["sandbox_mode"],
                      approvalPolicy=config["approval_policy"], approvalsReviewer=config["approvals_reviewer"],
                      config=dict(sandbox_workspace_write=workspace, model_reasoning_effort=config["model_reasoning_effort"]))
        with rpc.Connection(sock, timeout=SERVER_WAIT_SECONDS) as connection:
            result = connection.request("thread/resume", params)
        policy = result["sandbox"]
        expected = {os.path.realpath(root) for root in workspace["writable_roots"]}
        actual = {os.path.realpath(root) for root in policy["writableRoots"]}
        if (result["thread"]["id"] != thread or os.path.realpath(result["cwd"]) != os.path.realpath(cwd)
                or result["approvalPolicy"] != params["approvalPolicy"] or result["approvalsReviewer"] != params["approvalsReviewer"]
                or policy["type"] != "workspaceWrite" or policy["networkAccess"] is not True
                or actual | {os.path.realpath(cwd)} != expected):
            return "the resumed thread, folder or worker sandbox differs from the restart"
    except (rpc.RpcProblem, OSError, ValueError, KeyError, TypeError) as error:
        return f"can't verify the resumed worker's sandbox: {error}"
    return None


def run_launcher(argv, environ, *, wait_seconds=SERVER_WAIT_SECONDS, err=None):
    """The body of `maestro codex-pane`, given its whole argv and environment. Stays resident as the pane's process
    supervising both `codex app-server` and `codex --remote`, listening on `<key>.ctl` for screen swaps (#1463).
    An unplanned TUI exit (e.g. /quit) exits the launcher so the pane closes; SIGTERM/SIGHUP stops both TUI and server.
    MAESTRO_CODEX_PROGRAM and MAESTRO_CODEX_TUI_PROGRAM name the server's and the TUI's program in place of the argv's
    codex, for tests."""
    err = err or sys.stderr
    parsed = parse_launcher_argv(list(argv))
    if parsed is None:
        print("maestro codex-pane: this isn't the argv Maestro builds for a Codex pane", file=err)
        return 2
    key, settings, tui, program = parsed
    sock, path, ctl = socket_path(key), record_path(key), control_path(key)
    folder = codex_dir()
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
    except OSError as error:
        print(f"maestro codex-pane: can't make {folder}: {error}", file=err)
        return 1
    if os.path.lexists(sock):
        print(f"maestro codex-pane: {sock} already exists, so this key can't be used", file=err)
        return 1
    if os.path.lexists(ctl):
        print(f"maestro codex-pane: {ctl} already exists, so this key can't be used", file=err)
        return 1
    tmux = environ.get("TMUX") or None
    pid = os.getpid()
    record = {"key": key, "socket": sock, "log": log_path(key), "control_socket": ctl, "tmux": tmux,
              "tmux_socket": tmux.split(",", 1)[0] if tmux else None, "pane": environ.get("TMUX_PANE") or None,
              "pane_pid": pid, "pane_start": PROCS.start(pid),
              "project": environ.get("MAESTRO_LAUNCH_PROJECT") or None,
              "launch_id": environ.get("MAESTRO_LAUNCH_ID") or None, "written_at": now_text(),
              "server_pid": None, "server_start": None, "server_argv": None}
    try:
        create_record(key, record)
    except FileExistsError:
        print(f"maestro codex-pane: {path} already exists, so this key can't be used", file=err)
        return 1
    except OSError as error:
        print(f"maestro codex-pane: can't write {path}: {error}", file=err)
        return 1
    server_argv = [environ.get("MAESTRO_CODEX_PROGRAM") or program, "app-server", "--listen", "unix://" + sock,
                   *[word for setting in settings for word in ("-c", setting)]]
    try:
        server = spawn_server(server_argv, sock, environ)
    except OSError as error:
        return fail(key, record, f"the server didn't start: {error}", err)
    record.update(server_pid=server.pid, server_start=PROCS.start(server.pid), server_argv=server_argv)
    try:
        rewrite_record(key, record)
    except OSError as error:
        return fail(key, record, f"can't write {path}: {error}", err, server_exited=stop_child(server))
    why = wait_for_socket(sock, server, wait_seconds)
    if why is None and tui[:1] == ["resume"]:
        why = prepare_restart(sock, settings, tui)
    if why is not None:
        return fail(key, record, why, err, server_exited=stop_child(server))
    try:
        ctl_sock = bind_control_socket(ctl)
    except OSError as error:
        return fail(key, record, f"can't bind control socket {ctl}: {error}", err, server_exited=stop_child(server))
    tui_prog = environ.get("MAESTRO_CODEX_TUI_PROGRAM") or program
    tui_argv = [tui_prog, "--remote", "unix://" + sock, *tui]
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    shutdown_sig = [0]

    def wake():
        try:
            os.write(wake_w, b"\x01")
        except OSError:
            pass

    def on_sigchld(_signum, _frame):
        wake()

    def on_shutdown(signum, _frame):
        shutdown_sig[0] = signum
        wake()

    old_chld = signal.signal(signal.SIGCHLD, on_sigchld)
    old_term = signal.signal(signal.SIGTERM, on_shutdown)
    old_hup = signal.getsignal(signal.SIGHUP)
    if old_hup != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, on_shutdown)
    initial_thread = tui[1] if len(tui) >= 2 and tui[0] == "resume" else None
    state = {"tui": None, "awaiting_attach": False, "attach_state": "attached",
             "attached_thread": initial_thread, "pending_thread": None, "attach_error": None, "exit_code": None}
    try:
        try:
            state["tui"] = spawn_tui(tui_argv, environ)
        except OSError as error:
            return fail(key, record, f"the TUI didn't start: {error}", err, server_exited=stop_child(server))
        while True:
            if shutdown_sig[0]:
                stop_tui(state["tui"])
                stop_child(server)
                return 128 + shutdown_sig[0]
            exit_code = refresh_attach_state(state)
            if exit_code is not None:
                return exit_code
            try:
                ready, _, _ = select.select([ctl_sock, wake_r], [], [], 0.2)
            except InterruptedError:
                continue
            if wake_r in ready:
                try:
                    while os.read(wake_r, 1024):
                        pass
                except BlockingIOError:
                    pass
            if ctl_sock in ready:
                try:
                    client, _ = ctl_sock.accept()
                except BlockingIOError:
                    continue
                except OSError:
                    continue
                exit_code = handle_control(client, pid=pid, server=server, sock=sock, tui_prog=tui_prog,
                                           environ=environ, state=state)
                if exit_code is not None:
                    return exit_code
    finally:
        signal.signal(signal.SIGCHLD, old_chld)
        signal.signal(signal.SIGTERM, old_term)
        if old_hup != signal.SIG_IGN:
            signal.signal(signal.SIGHUP, old_hup)
        for fd in (wake_r, wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            ctl_sock.close()
        except OSError:
            pass
        remove_control_socket(ctl)


def fail(key, record, why, err, *, server_exited=False):
    """Say why the launch failed, with the server's log tail, and keep it in the record for the watch, which retires the
    record once its server and socket are gone."""
    tail = log_tail(key)
    reason = f"{why}; its log ends: {tail[-500:]}" if tail else why
    print(f"maestro codex-pane: {why}", file=err)
    if tail:
        print(tail, file=err)
    record["failed"] = reason
    if server_exited:
        record["server_exited"] = True
    try:
        rewrite_record(key, record)
    except OSError:
        pass
    return 1


# Records

def read_record(key):
    """(record, error) for a key: (None, None) when there's none, (None, why) when it can't be read."""
    if not isinstance(key, str) or not KEY.fullmatch(key):
        return None, f"{key!r} isn't a launcher key"
    path = record_path(key)
    try:
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as error:
        return None, f"{path} can't be read: {error}"
    if not (isinstance(record, dict) and record.get("key") == key and isinstance(record.get("pane_pid"), int)
            and record.get("socket") == socket_path(key)):
        return None, f"{path} can't be read: it isn't a launcher record for {key}"
    return record, None


def all_records():
    """[(key, record, error)] for every <key>.json in the launcher's folder, as read_record reads each."""
    try:
        names = sorted(os.listdir(codex_dir()))
    except OSError:
        return []
    keys = [name[:-len(".json")] for name in names if name.endswith(".json") and KEY.fullmatch(name[:-len(".json")])]
    return [(key, *read_record(key)) for key in keys]


# Cleanup's decisions

def pane_gone(record, pane_alive, listing):
    """Whether a record's pane is gone, on positive evidence only: True, False, or None when it can't be told.

    pane_alive says whether the recorded pane pid still runs at its recorded start time. listing is tmux_panes's
    (panes, error) for the record's tmux socket, each pane {"pane", "pid"}, or None for a record with no tmux. Gone: the
    pid is dead or another process's; tmux says no server runs on the socket; or a good listing has no pane with that id
    and that pid (a pane id tmux reused for another pid counts). Not gone: the id is listed with the pid. Any other
    failed listing is unknown."""
    if not pane_alive:
        return True
    if listing is None:
        return False
    panes, error = listing
    if error is not None:
        return True if NO_TMUX_SERVER.search(error) else None
    return not any(pane.get("pane") == record.get("pane") and pane.get("pid") == record.get("pane_pid")
                   for pane in panes)


def leftover_actions(record, gone, server_running, group, socket_state, unproved=None):
    """What one cleanup pass does for a record, as a list of actions in order:

    ("stop", pid) to SIGTERM a process; ("remove_socket", path); ("delete_record", key); ("hold", why).

    gone is pane_gone's answer; nothing is done unless it's True. server_running says whether the recorded server pid
    runs at its recorded start time with its recorded argv. group is, for a record with no server pid (the launcher died
    before it wrote one), the live members of the launcher's process group started since the launcher, each
    (pid, whether launchers_own proves it this launch's): a proved one is stopped, any other is left running and said,
    and the record kept until a pass finds the group empty. unproved is the recorded server's pid when a process runs
    there at the recorded start time with another argv: it's left running too. socket_state is socket_state()'s answer for the
    record's socket: a refused one is removed, one something still answers on holds. The record goes last, once the
    server is gone and the socket with it."""
    if gone is not True:
        return []
    if record.get("server_pid"):
        if server_running:
            return [("stop", record["server_pid"])]
        if unproved:
            return [("hold", f"process {unproved} has its server's pid but not its command, so it was left running")]
    elif group:
        return [("stop", pid) if own else
                ("hold", f"process {pid} is in its launcher's group but can't be proved its own, so it was left running")
                for pid, own in group]
    if socket_state == "answers":
        return [("hold", f"something still answers on {record['socket']}")]
    if socket_state == "unknown":
        return [("hold", f"{record['socket']} can't be checked")]
    actions = [("remove_socket", record["socket"])] if socket_state == "refused" else []
    return actions + [("delete_record", record["key"])]


def same_program(recorded, live):
    """Whether a live argv is the recorded one: the same words, or the recorded program run through an interpreter (a
    script's #! line puts the interpreter and the script's path in front)."""
    if not recorded or not live or len(live) < len(recorded):
        return False
    if live == recorded:
        return True
    tail = live[len(live) - len(recorded):]
    return tail[1:] == recorded[1:] and os.path.basename(tail[0]) == os.path.basename(recorded[0])


def pane_alive(record, procs=PROCS):
    start = procs.start(record["pane_pid"])
    return start is not None and start == record.get("pane_start")


def server_running(record, procs=PROCS):
    """Whether the recorded server pid runs at its recorded start time with its recorded argv."""
    pid = record.get("server_pid")
    if not isinstance(pid, int) or procs.start(pid) is None or procs.start(pid) != record.get("server_start"):
        return False
    return same_program(record.get("server_argv"), procs.argv(pid))


def unproved_server(record, procs=PROCS):
    """The recorded server's pid when a process runs there at its recorded start time but not with its argv, else None."""
    pid, start = record.get("server_pid"), record.get("server_start")
    if not isinstance(pid, int) or start is None or procs.start(pid) != start or server_running(record, procs):
        return None
    return pid


def launchers_own(record, pid, procs=PROCS):
    """Whether a live process's argv names this launch's socket as its launcher's or its server's does. The socket has the
    launch's random key, so a process that took a reused group id doesn't have it."""
    argv = procs.argv(pid) or []
    sock = record["socket"]
    return any(pair in (("--socket", sock), ("--listen", "unix://" + sock)) for pair in zip(argv, argv[1:]))


def checked_start(record, role, procs):
    """For cleanup, a missing start time alone never proves a process has exited."""
    pid = record[role + "_pid"]
    start = procs.start(pid)
    if (start is None or record.get(role + "_start") is None) and pid in procs.pids():
        raise OSError(f"cannot verify {role} process {pid}")
    return start


def all_ended(record, procs=PROCS):
    """Whether the launch's pane process and its server (or, with no server recorded, the launcher's group) are positively
    ended. False when processes can't be read."""
    try:
        if not (procs.available and isinstance(record.get("pane_start"), int) and procs.pids()
                and checked_start(record, "pane", procs) != record["pane_start"]):
            return False
        if record.get("server_exited") is True:
            return True
        if record.get("server_pid"):
            return checked_start(record, "server", procs) != record.get("server_start")
        return not launcher_group(record, procs)
    except OSError:
        return False


def launcher_group(record, procs=PROCS):
    """The live members of the launcher's process group (its id is the pane's pid) started since the launcher. Only while
    the pane's pid is dead: a pid can't be reused while a group of that id has a member, so a live process with that pid
    and another start time means the group is empty, and one at the same start time is the pane itself."""
    leader, since = record["pane_pid"], record.get("pane_start")
    if not isinstance(since, int) or procs.start(leader) is not None:
        return []
    return sorted(pid for pid in procs.pids()
                  if procs.pgid(pid) == leader and (procs.start(pid) or -1) >= since)


def socket_state(path):
    """"absent", "refused" (nothing listens, so it's stale), "answers", or "unknown" for a Unix socket's path."""
    if not os.path.lexists(path):
        return "absent"
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1)
    try:
        probe.connect(os.path.realpath(path))
        return "answers"
    except ConnectionRefusedError:
        return "refused"
    except FileNotFoundError:
        return "absent" if not os.path.lexists(path) else "refused"
    except OSError:
        return "unknown"
    finally:
        probe.close()


def remove_socket(path):
    """Remove a stale socket, and the socket a link there points to (Codex may keep the real one under
    /tmp/codex-daemon-$UID)."""
    if os.path.islink(path):
        target = os.path.realpath(path)
        try:
            os.unlink(path)
        finally:
            if os.path.lexists(target) and not os.path.isdir(target):
                os.unlink(target)
    elif os.path.lexists(path):
        os.unlink(path)


def delete_record(key):
    remove_control_socket(control_path(key))
    for path in (log_path(key), record_path(key)):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def describe(record):
    what = [f"key {record['key']}"]
    if record.get("project") or record.get("launch_id"):
        what.insert(0, f"launch {record.get('launch_id') or '?'} of {record.get('project') or '?'}")
    return "Codex " + ", ".join(what)


def cleanup_once(tmux_panes, *, owns, procs=PROCS, kill=os.kill, keep=lambda key: False):
    """One pass over the launcher records owns(key) says are the caller's own; the folder is every project's, so any other
    is left alone. Stop a server (or, with no server pid recorded, the launcher's group) whose
    pane is gone, remove its socket once stale, and delete the record once both are gone. tmux_panes(socket) gives
    (panes, error) for a tmux socket, each pane {"pane", "pid"}. keep(key) says a record is still some launch's only
    evidence, so it stays. Returns what it did, a plain-English line each."""
    if not procs.available:
        return []
    events = []
    for key, record, _error in all_records():
        if not owns(key):
            continue
        if record is None:  # a record that can't be read is left alone: nothing in it can be trusted to stop
            continue
        try:
            events.extend(clean_record(record, tmux_panes, procs, kill, keep))
        except OSError as failure:
            events.append(f"{describe(record)}: cleanup failed: {failure}")
    return events


def clean_record(record, tmux_panes, procs, kill, keep=lambda key: False):
    listing = tmux_panes(record["tmux_socket"]) if record.get("tmux_socket") else None
    start = checked_start(record, "pane", procs)
    gone = pane_gone(record, start is not None and start == record.get("pane_start"), listing)
    if gone is not True:
        return []
    if record.get("server_pid") and not record.get("server_exited"):
        checked_start(record, "server", procs)
    running = server_running(record, procs)
    unproved = unproved_server(record, procs)
    group = [] if record.get("server_pid") else [(pid, launchers_own(record, pid, procs))
                                                 for pid in launcher_group(record, procs)]
    state = socket_state(record["socket"]) if not (running or group or unproved) else "absent"
    events = []
    where = f"its pane {record.get('pane') or record['pane_pid']} is gone"
    for action in leftover_actions(record, gone, running, group, state, unproved):
        kind = action[0]
        if kind == "stop":
            try:
                kill(action[1], signal.SIGTERM)
            except ProcessLookupError:
                continue
            role = "server" if record.get("server_pid") else "launcher's child"
            events.append(f"{describe(record)}: stopped its {role} {action[1]} with SIGTERM, since {where}")
        elif kind == "remove_socket":
            remove_socket(action[1])
            events.append(f"{describe(record)}: removed its stale socket {action[1]}")
        elif kind == "delete_record":
            if keep(record["key"]):
                continue
            delete_record(record["key"])
            failed = f" (its launch failed: {record['failed']})" if record.get("failed") else ""
            events.append(f"{describe(record)}: retired its launcher record, its server gone{failed}")
        elif kind == "hold":
            events.append(f"{describe(record)}: kept its launcher record, since {action[1]}")
    return events


def tmux_listing(tmux_socket, timeout=10):
    """(panes, error) for a tmux socket, each live pane {"pane", "pid"}: a stand-in for maestro_cli's tmux_panes where a
    caller has none. Runs only list-panes, which never starts a server."""
    try:
        result = subprocess.run(["tmux", "-S", tmux_socket, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid} #{pane_dead}"],
                                capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"tmux failed: {error}"
    if result.returncode != 0:
        return None, result.stderr.strip() or f"tmux failed: exit {result.returncode}"
    panes = []
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3 or not re.fullmatch(r"%\d+", parts[0]) or not parts[1].isdigit():
            return None, f"tmux listed a pane that can't be read: {line[:80]!r}"
        if parts[2] == "0":
            panes.append({"pane": parts[0], "pid": int(parts[1])})
    return panes, None
