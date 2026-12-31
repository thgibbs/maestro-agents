"""maestro-ui-restart NAME [--install] [--dry-run] [-- MAESTRO-UI-ARGS...]: restart project NAME's page server (maestro-ui).

The server it stops is the one holding NAME's `ui.lock`, and the arguments it starts the new one with come from NAME's
`ui.json` (port, mode, owner, and the host and public port in its url), both in NAME's Maestro state folder, the folder
the server itself uses (`maestro_lib.state_dir()` with MAESTRO_PROJECT=NAME). Arguments after `--` replace the ones
read from ui.json, for a project whose server never ran or whose ui.json is gone. The new server is started detached,
beside this script (`bin/maestro-ui`), with its output appended to `ui.log` in that folder.

`--install` runs the server as a service instead (#375): it writes the page's LaunchAgent (com.maestro.page.NAME) or
systemd user unit (maestro-page-NAME.service) with those arguments, stops the server it replaces, and loads the unit, so
launchd or systemd starts the page again whenever it exits. Once the unit is loaded, a restart goes through it. See
../ui/docs/operations.md ("Restarting a page server" and "The page as a service").

`--all` in NAME's place is the one service for every project's page (#1658), in restart_all.py. Where that's installed,
a restart of NAME replaces only NAME's page process, and its service starts the new one."""

import argparse
import fcntl
import json
import os
import plistlib
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import maestro_lib
from server import RESERVED_PROJECT_NAMES
from train_lib.units import unit_quote

STOP_SECONDS = 10.0  # after SIGTERM, before SIGKILL
KILL_SECONDS = 5.0  # after SIGKILL, before giving up
START_SECONDS = 20.0  # for the new server to write its ui.json
SETTLE_SECONDS = 1.0  # the new server must still be running this long after its ui.json
POLL_SECONDS = 0.1
LOG_TAIL_LINES = 20
# The page's service (#375), named as the forwarder's and the controller's are (com.maestro.forward.NAME,
# com.maestro.train.NAME; maestro-forward-NAME.service, maestro-train-NAME.service).
PAGE_LABEL = "com.maestro.page."
PAGE_UNIT = "maestro-page-"
PAGE_UNIT_MARK = "Description=Maestro page server for "
# The one service for every project's page (#1658). The functions below take it as the project None.
ALL_LABEL = "com.maestro.pages"
ALL_UNIT = "maestro-pages.service"
ALL_MARK = "Maestro page service for every project"
SERVICE_SECONDS = 30.0  # one launchctl or systemctl call
RESTART_SECONDS = 10  # launchd's ThrottleInterval and systemd's RestartSec: the wait before a page that exited starts again
# fnm's per-shell folders go when the shell that made them exits, so the unit's PATH leaves them out (#441).
PER_SHELL_PATH = f"{os.sep}fnm_multishells{os.sep}"
# The state-path overrides the service carries when they're set (bin/maestro's forward_service_env's list).
STATE_OVERRIDES = ("MAESTRO_QUEUE", "MAESTRO_WATCH_STATE", "MAESTRO_SESSIONS_DIR", "MAESTRO_PROJECTS_DIR", "MAESTRO_TRAIN",
                   "MAESTRO_ATTACHMENTS", "MAESTRO_LEARNED", "MAESTRO_PROJECT_ROOT", "TRAIN_STATE",
                   "TRAIN_LEDGER")


class Refused(Exception):
    """Nothing was stopped or started: exit 2."""


class Stopped(Refused):
    """The project's page can only say it's stopped."""


class Failed(Exception):
    """A step failed after something was stopped or started: exit 1."""


def say(text):
    sys.stderr.write(f"maestro-ui-restart: {text}\n")


def read_ui_json(directory):
    try:
        with open(os.path.join(directory, "ui.json"), encoding="utf-8") as handle:
            info = json.load(handle)
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def lock_held(directory):
    """True while a maestro-ui holds this folder's ui.lock. Takes and drops the lock to find out; never creates it."""
    try:
        fd = os.open(os.path.join(directory, "ui.lock"), os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)  # closing drops the lock if it was taken
    return False


def command_of(pid):
    """The process's full command line, or None when there's no such process."""
    result = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def flag_values(words, flag):
    """Every value the words give FLAG, as `FLAG VALUE` or `FLAG=VALUE`."""
    values = []
    for index, word in enumerate(words):
        if word == flag and index + 1 < len(words):
            values.append(words[index + 1])
        elif word.startswith(flag + "="):
            values.append(word.split("=", 1)[1])
    return values


def project_of(command):
    """The --project the command line names, or None."""
    values = flag_values(command.split(), "--project")
    return values[0] if values else None


def not_kept(command):
    """What the old server's command line had that a restart from ui.json leaves out or changes."""
    words = command.split()
    lost = []
    if flag_values(words, "--maestro"):
        lost.append("--maestro")
    hosts = flag_values(words, "--host")
    if len(hosts) > 1:
        lost.append("every --host but the first")
    if any(":" in host for host in hosts[:1]):
        lost.append("the port on --host (it becomes --public-port)")
    if flag_values(words, "--train-mount"):
        lost.append("--train-mount (it becomes --project)")
    elif project_of(command) is None:
        lost.append("no --project (the new one has it, so a tailnet page moves under /NAME/)")
    return lost


def args_from_ui_json(name, info):
    """maestro-ui's arguments to start NAME's server as ui.json records it, or a Refused saying why not."""
    port = info.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
        raise Refused(f"{name}'s ui.json has no port")
    args = ["--port", str(port), "--project", name]
    mode = info.get("mode")
    if mode == "loopback":
        return args
    if mode != "tailnet":
        raise Refused(f"{name}'s ui.json has mode {json.dumps(mode)}, not tailnet or loopback")
    owner = info.get("owner")
    url = info.get("url")
    if not isinstance(owner, str) or not owner or not isinstance(url, str):
        raise Refused(f"{name}'s ui.json has no owner or url for tailnet mode")
    try:
        parts = urlsplit(url)
        scheme, host, public_port = parts.scheme, parts.hostname, parts.port or 443  # the page's url leaves out :443
    except ValueError:
        scheme = host = None
    if scheme != "https" or not host:
        raise Refused(f"{name}'s ui.json url {json.dumps(url)} isn't an https address")
    return ["--tailnet", "--owner", owner, "--host", host, "--public-port", str(public_port)] + args


def args_given(name, extra):
    """The arguments after `--`, with --project NAME added when they have neither it nor --train-mount (maestro-ui takes
    one or the other). Another project's name is refused."""
    named = project_of(" ".join(extra))
    if named is None:
        return list(extra) + ([] if flag_values(list(extra), "--train-mount") else ["--project", name])
    if named != name:
        raise Refused(f"the arguments after -- name --project {named}, not {name}")
    return list(extra)


def wait_until(done, seconds):
    deadline = time.monotonic() + seconds
    while True:
        if done():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def target(name, info):
    """The pid of NAME's running server, from ui.json, checked by `ps`: a maestro-ui, and not another project's.
    Returns (pid, its command line), or a Refused saying why it won't be signalled."""
    pid = (info or {}).get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        raise Refused(f"something holds {name}'s ui.lock but its ui.json has no pid; stop it by hand")
    command = command_of(pid)
    if command is None:
        raise Refused(f"something holds {name}'s ui.lock but ui.json's pid {pid} isn't running; stop it by hand")
    if "maestro-ui" not in command:
        raise Refused(f"ui.json's pid {pid} isn't a maestro-ui ({command}); stop {name}'s server by hand")
    if "--every-project" in command.split():
        raise Refused(f"{name}'s page belongs to a page service started by hand (pid {pid}); stop or restart that by hand")
    named = project_of(command)
    if named is not None and named != name:
        raise Refused(f"ui.json's pid {pid} is project {named}'s maestro-ui, not {name}'s; stop it by hand")
    return pid, command


def stop(name, directory, pid):
    """Stop the server holding NAME's ui.lock (pid, checked by target): SIGTERM, then SIGKILL. Returns its pid."""
    say(f"stopping {name}'s maestro-ui (pid {pid})")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    if wait_until(lambda: not lock_held(directory), STOP_SECONDS):
        return pid
    say(f"pid {pid} still holds the lock after {STOP_SECONDS:g}s; sending SIGKILL")
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if wait_until(lambda: not lock_held(directory), KILL_SECONDS):
        return pid
    raise Failed(f"{name}'s ui.lock is still held after SIGKILL to pid {pid}; nothing was started")


def log_tail(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-LOG_TAIL_LINES:])


def start(name, directory, program, args):
    """Start NAME's server detached, and wait until it has written its ui.json and is still running. Returns its
    ui.json."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    log_path = os.path.join(directory, "ui.log")
    command = [program] + args
    try:
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(f"--- {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} maestro-ui-restart: "
                      f"{' '.join(command)}\n")
            log.flush()
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True, close_fds=True,
                                     env=dict(os.environ, MAESTRO_PROJECT=name))
    except OSError as error:
        raise Failed(f"couldn't start {name}'s maestro-ui ({' '.join(command)}): {error}")
    say(f"started {name}'s maestro-ui (pid {child.pid}); its output goes to {log_path}")

    def up():
        if child.poll() is not None:
            return True
        info = read_ui_json(directory)
        return bool(info) and info.get("pid") == child.pid

    wait_until(up, START_SECONDS)
    if child.poll() is None and not up():
        raise Failed(f"{name}'s new maestro-ui (pid {child.pid}) wrote no ui.json in {START_SECONDS:g}s; "
                     f"it's still running. Its log, {log_path}:\n{log_tail(log_path)}")
    if child.poll() is None:
        time.sleep(SETTLE_SECONDS)
    if child.poll() is not None:
        raise Failed(f"{name}'s new maestro-ui exited with status {child.returncode}. Its log, {log_path}:\n"
                     f"{log_tail(log_path)}")
    return verify_page(name, read_ui_json(directory))


# ---- the page as a service (#375) ------------------------------------------------------------------------------------

def scheduler():
    """launchd where there's a launchctl, else systemd (project/controllers.py's rule)."""
    return "launchd" if shutil.which("launchctl") else "systemd"


def service_name(name, kind):
    """The label launchd knows the page by, or the unit systemd does."""
    if name is None:
        return ALL_LABEL if kind == "launchd" else ALL_UNIT
    return f"{PAGE_LABEL}{name}" if kind == "launchd" else f"{PAGE_UNIT}{name}.service"


def service_path(name, kind):
    if kind == "launchd":
        return os.path.join(maestro_lib.home(), "Library", "LaunchAgents", f"{service_name(name, kind)}.plist")
    config = os.environ.get("XDG_CONFIG_HOME")
    if not (config and os.path.isabs(config)):
        config = os.path.join(maestro_lib.home(), ".config")
    return os.path.join(config, "systemd", "user", service_name(name, kind))


def service_call(argv):
    """(exit code, stdout, stderr) of one launchctl or systemctl call, or (None, "", why) when it couldn't run."""
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=SERVICE_SECONDS, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        return None, "", str(error)
    return result.returncode, (result.stdout or "").strip(), (result.stderr or "").strip()


def domain():
    return f"gui/{os.getuid()}"


def service_loaded(name, kind):
    """Whether the page's service is in place: launchd has the job loaded, or systemd has the unit enabled."""
    if kind == "launchd":
        return service_call(["launchctl", "print", f"{domain()}/{service_name(name, kind)}"])[0] == 0
    return service_call(["systemctl", "--user", "is-enabled", service_name(name, kind)])[0] == 0


def all_installed(kind):
    """Whether this computer's pages run from the one service (#1658)."""
    return service_loaded(None, kind)


def installed_path(name, kind):
    """The service's file: where systemd has it, since whoever installed it can have had another XDG_CONFIG_HOME."""
    return systemd_settings(name)[0] if kind == "systemd" and service_loaded(name, kind) else service_path(name, kind)


def systemd_settings(name):
    """Read the loaded unit location and merged Environment= assignments, including drop-ins."""
    unit = service_name(name, "systemd")
    code, output, _ = service_call(["systemctl", "--user", "show", "--property=FragmentPath",
                                    "--property=Environment", unit])
    properties = dict(line.partition("=")[::2] for line in output.splitlines())
    path = properties.get("FragmentPath", "")
    if code != 0 or not os.path.isabs(path):
        raise Refused(f"can't locate {unit} via systemd FragmentPath")
    try:
        # Values are already expanded by systemd. Never echo the environment in an error.
        env = dict(word.split("=", 1) for word in shlex.split(properties["Environment"]))
    except (KeyError, ValueError):
        raise Refused(f"can't read systemd Environment for {unit}") from None
    return path, env


def service_env(name):
    """What the page's service runs with. launchd and systemd give a bare environment, so PATH and HOME are spelled out,
    the terminal's directory first on PATH (the page pastes through rex, or tmux under MAESTRO_TERMINAL=tmux), and the
    terminal's and the state paths' overrides this run has go too, so the service reads the folder this run did."""
    kind = os.environ.get("MAESTRO_TERMINAL") or ("rex" if sys.platform == "darwin" else "tmux")
    tool = shutil.which(kind)
    path = [part for part in (os.environ.get("PATH") or "/usr/bin:/bin").split(os.pathsep)
            if part and PER_SHELL_PATH not in part]
    if tool:
        tool_dir = os.path.dirname(os.path.abspath(tool))
        path = [tool_dir, *[part for part in path if part != tool_dir]]
    # MAESTRO_PROJECT, as a detached start sets it: a page started with --train-mount has no --project to name it.
    env = {"PATH": os.pathsep.join(path), "HOME": maestro_lib.home(), **({"MAESTRO_PROJECT": name} if name else {})}
    if os.environ.get("MAESTRO_TERMINAL"):
        env["MAESTRO_TERMINAL"] = os.environ["MAESTRO_TERMINAL"]
    for variable in ("MAESTRO_TMUX_SOCKET", *STATE_OVERRIDES):
        if os.environ.get(variable):
            env[variable] = os.path.abspath(os.path.expanduser(os.environ[variable]))
    if os.environ.get("MAESTRO_TIMINGS"):  # #776: a file, or off, for the page's runs too
        timings = os.environ["MAESTRO_TIMINGS"]
        env["MAESTRO_TIMINGS"] = timings if timings == "off" else os.path.abspath(os.path.expanduser(timings))
    return env


def unit_mark(name):
    return PAGE_UNIT_MARK + name if name else f"Description={ALL_MARK}"


def service_text(name, kind, program, args, log, env=None):
    """The page's LaunchAgent or systemd user unit, as text: the server started from program with args, started again
    RESTART_SECONDS after it exits, whatever its exit, its output appended to log. Raises Refused for what a unit
    can't carry."""
    command = [sys.executable, program, *args]
    env = env or service_env(name)
    if kind == "launchd":
        plist = {"Label": service_name(name, kind), "ProgramArguments": command, "EnvironmentVariables": env,
                 "WorkingDirectory": "/", "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": RESTART_SECONDS,
                 "ProcessType": "Standard", "StandardOutPath": log, "StandardErrorPath": log}
        return plistlib.dumps(plist, sort_keys=False).decode("utf-8")
    if any(char.isspace() or ord(char) < 32 for char in log):
        raise Refused(f"the log path {log!r} holds a space or control character, which a unit's StandardOutput can't name")
    try:
        lines = ["[Unit]", unit_mark(name), "StartLimitIntervalSec=0", "",
                 "[Service]", "Type=simple", "ExecStart=" + " ".join(unit_quote(part) for part in command),
                 "WorkingDirectory=/",
                 *(f"Environment={unit_quote(f'{key}={value}', expand_dollar=False)}" for key, value in env.items()),
                 "Restart=always", f"RestartSec={RESTART_SECONDS}",
                 f"StandardOutput=append:{log.replace('%', '%%')}", f"StandardError=append:{log.replace('%', '%%')}", "",
                 "[Install]", "WantedBy=default.target", ""]
    except ValueError as error:
        raise Refused(str(error))
    return "\n".join(lines)


def call_or_fail(argv, what):
    code, out, err = service_call(argv)
    if code != 0:
        raise Failed(f"{what} failed ({err or out or f'exit {code}'}); run `{' '.join(argv)}` yourself")


def verify_page(name, info):
    """Only the page writes the record, after the private challenge succeeded."""
    page = (info or {}).get("page_pid")
    if type(page) is not int or page <= 1 or page == info.get("pid") or info.get("project") != name:
        raise Failed(f"{name}'s new page did not report a matching watchdog")
    return info


def installed_command(name, kind, program):
    """Read our own service format. Keep existing arguments and environment in place."""
    if kind == "systemd":
        path, env = systemd_settings(name)
    else:
        path = service_path(name, kind)
    try:
        with open(path, encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("unsafe ownership or permissions")
            text = handle.read()
        if kind == "launchd":
            job = plistlib.loads(text.encode())
            if job["Label"] != service_name(name, kind):
                raise ValueError("wrong label")
            command, env = job["ProgramArguments"], job["EnvironmentVariables"]
        else:
            lines = text.splitlines()
            if unit_mark(name) not in lines:
                raise ValueError("wrong service description")
            [start] = [line.removeprefix("ExecStart=") for line in lines if line.startswith("ExecStart=")]
            command = [part.replace("%%", "%").replace("$$", "$") for part in shlex.split(start)]
        if (not env.get("HOME") or env.get("MAESTRO_PROJECT") != name or os.path.realpath(command[1]) != os.path.realpath(program)
                or any(value != name for value in flag_values(command, "--project"))
                or (name is None) != ("--every-project" in command)):
            raise ValueError("wrong project or launcher")
        return command, env
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, plistlib.InvalidFileException) as error:
        raise Refused(f"can't verify {service_name(name, kind)} in {path}: {error}") from error


def preflight(command, env):
    """Exercise the actual launcher and private handshake before disturbing the working page."""
    try:
        result = subprocess.run([*command, "--check-watchdog"], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=START_SECONDS)
    except (OSError, subprocess.SubprocessError) as error:
        raise Refused(f"page watchdog check failed: {error}") from error
    try:
        answer = json.loads(result.stdout)
        if not result.returncode and answer.get("stopped"):
            raise Stopped(f"nothing was stopped or started: {answer['stopped']}")
        if (not result.returncode and answer["project"] == env["MAESTRO_PROJECT"]
                and isinstance(answer["directory"], str) and os.path.isabs(answer["directory"])):
            return answer["directory"]
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    raise Refused("page watchdog check failed, leaving the existing page running")


def wait_for_new_server(name, directory, old_pid, log_path):
    """Wait until the service's new server holds the lock and its ui.json carries a pid other than old_pid, and still
    does a second later. Returns its ui.json."""
    def up():
        info = read_ui_json(directory)
        pid = (info or {}).get("pid")
        return isinstance(pid, int) and pid != old_pid and lock_held(directory)

    if not wait_until(up, START_SECONDS):
        raise Failed(f"{name}'s page service started no server that wrote its ui.json in {START_SECONDS:g}s. Its log, "
                     f"{log_path}:\n{log_tail(log_path)}")
    info = read_ui_json(directory)
    time.sleep(SETTLE_SECONDS)
    if not up() or read_ui_json(directory).get("pid") != info.get("pid"):
        raise Failed(f"{name}'s new maestro-ui (pid {info.get('pid')}) didn't stay up. Its log, {log_path}:\n"
                     f"{log_tail(log_path)}")
    return verify_page(name, info)


def restart_argv(service, kind):
    return (["launchctl", "kickstart", "-k", f"{domain()}/{service}"] if kind == "launchd"
            else ["systemctl", "--user", "restart", service])


def restart_service(name, kind, directory, info, dry_run):
    """Restart the page through its loaded service: launchctl kickstart -k, or systemctl --user restart."""
    service = service_name(name, kind)
    argv = restart_argv(service, kind)
    if dry_run:
        say(f"{name}'s page runs as a service ({service}): would run {' '.join(argv)}")
        return None
    old_pid = (info or {}).get("pid")
    say(f"restarting {name}'s maestro-ui through its service ({service})")
    call_or_fail(argv, f"restarting {name}'s page service")
    return wait_for_new_server(name, directory, old_pid, os.path.join(directory, "ui.log"))


def write_service(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = f"{path}.{os.getpid()}.tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(temp, 0o644)
    os.replace(temp, path)
    say(f"wrote {path}")


def load_service(name, kind, path):
    """Have launchd or systemd run the service this file describes, now and from each login on."""
    service = service_name(name, kind)
    if kind == "launchd":
        call_or_fail(["launchctl", "bootstrap", domain(), path], f"loading {service}")
    else:
        call_or_fail(["systemctl", "--user", "daemon-reload"], "systemctl --user daemon-reload")
        call_or_fail(["systemctl", "--user", "enable", service], f"enabling {service}")
        call_or_fail(["systemctl", "--user", "restart", service], f"starting {service}")


def install(name, kind, directory, program, start_args, pid, dry_run):
    """Write the page's service file, stop the server it replaces (pid, checked by target, or None when none runs), and
    load it. Returns the new server's ui.json, or None for a dry run."""
    path = service_path(name, kind)
    service = service_name(name, kind)
    log = os.path.join(directory, "ui.log")
    text = service_text(name, kind, program, start_args, log)
    try:
        with open(path, encoding="utf-8") as handle:
            before = handle.read()
    except FileNotFoundError:
        before = None
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(f"{path} can't be read ({error})")
    if before is not None and (PAGE_UNIT_MARK + name + "\n" if kind == "systemd"
                               else f"<string>{service}</string>") not in before:
        raise Refused(f"{path} is already there and isn't {name}'s page service; move it first")
    loaded = service_loaded(name, kind)
    running = pid is not None
    if dry_run:
        say(f"would {'rewrite' if before is not None else 'write'} {path}" + (" (unchanged)" if before == text else ""))
        if loaded:
            say(f"would reload {service}, which restarts {name}'s maestro-ui")
        else:
            say(f"would stop {name}'s maestro-ui (pid {pid})" if running else f"{name}'s maestro-ui isn't running")
            say(f"would load {service}")
        sys.stdout.write(text)
        return None
    if loaded and kind == "launchd":
        service_call(["launchctl", "bootout", f"{domain()}/{service}"])  # launchd rereads a plist only on a fresh load
        if not wait_until(lambda: not lock_held(directory), STOP_SECONDS + KILL_SECONDS):
            raise Failed(f"{name}'s ui.lock is still held after {service} was unloaded; nothing was loaded")
    elif running and not loaded:
        stop(name, directory, pid)
    old_pid = (read_ui_json(directory) or {}).get("pid")
    try:
        if before != text:
            if before is not None:
                backup = f"{path}.maestro-backup-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
                with open(backup, "w", encoding="utf-8") as handle:
                    handle.write(before)
                say(f"backed up {path} to {backup}")
            write_service(path, text)
        os.makedirs(directory, mode=0o700, exist_ok=True)  # the service manager opens the log before the server runs
    except OSError as error:
        raise Failed(f"couldn't write {path} ({error}); {name}'s maestro-ui is stopped: start it again with "
                     f"maestro-ui-restart {name}")
    load_service(name, kind, path)
    say(f"loaded {service}: {name}'s maestro-ui is started again whenever it exits")
    return wait_for_new_server(name, directory, old_pid, log)


def default_program():
    return os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "maestro-ui")


def main(argv=None, program=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    extra = None
    if "--" in argv:
        at = argv.index("--")
        argv, extra = argv[:at], argv[at + 1:]
    if "--all" in argv:
        import restart_all
        return restart_all.main([word for word in argv if word != "--all"], extra, program or default_program())
    parser = argparse.ArgumentParser(prog="maestro-ui-restart",
                                     description="Restart a project's Maestro page server (maestro-ui).")
    parser.add_argument("project", help="the project whose page server to restart, such as web, or --all for the one "
                                        "service that runs every project's (maestro-ui-restart --all --help)")
    parser.add_argument("--dry-run", action="store_true", help="say what would be stopped and started; do neither")
    parser.add_argument("--standalone", action="store_true",
                        help="use the arguments after -- without adding a controller or project prefix")
    parser.add_argument("--install", action="store_true",
                        help="run the page as a launchd or systemd service, which starts it again whenever it exits")
    args = parser.parse_args(argv)
    name = args.project
    if not maestro_lib.PROJECT_NAME.fullmatch(name) or name in RESERVED_PROJECT_NAMES:
        say(f"{json.dumps(name)} isn't a project name")
        return 2
    # The folder the server itself uses: maestro-ui --project NAME sets the same MAESTRO_PROJECT before reading a path.
    os.environ["MAESTRO_PROJECT"] = name
    directory = maestro_lib.state_dir()
    program = program or default_program()
    info = read_ui_json(directory)
    kind = scheduler()
    try:
        if args.standalone and (args.install or not extra or flag_values(extra, "--project")
                                or flag_values(extra, "--train-mount")):
            raise Refused("--standalone needs detached page arguments after -- without --project or --train-mount")
        if all_installed(kind):
            import restart_all
            if args.install or args.standalone or extra:
                raise Refused(f"one service runs every project's page here ({service_name(None, kind)}), {name}'s too: "
                              "change its arguments with maestro-ui-restart --all --install")
            started = restart_all.restart_one(name, kind, directory, program, args.dry_run)
            if started:
                say(f"{name}'s maestro-ui is up (pid {started.get('page_pid')}) at {started.get('url')}")
            return 0
        if not args.install and service_loaded(name, kind):
            if extra:
                raise Refused(f"{name}'s page runs as a service ({service_name(name, kind)}): give new arguments with "
                              f"--install, not to a restart")
            if not args.dry_run:
                command, env = installed_command(name, kind, program)
                # The service may use different path overrides from the controller.
                directory = preflight(command, env)
                info = read_ui_json(directory)
            started = restart_service(name, kind, directory, info, args.dry_run)
            if started is None:
                return 0
            say(f"{name}'s maestro-ui is up (pid {started.get('pid')}) at {started.get('url')}")
            return 0
        if extra:
            start_args = extra if args.standalone else args_given(name, extra)
        elif info is None:
            raise Refused(f"no readable ui.json in {directory}, so no arguments to start {name}'s server with; "
                          f"give them after --, as in ui/docs/operations.md's 'Publishing it on the tailnet'")
        else:
            start_args = args_from_ui_json(name, info)
        if not os.access(program, os.X_OK):
            raise Refused(f"{program} isn't an executable maestro-ui; run maestro-ui-restart from its own bin/")
        running = lock_held(directory)
        pid = command = None
        if running:
            pid, command = target(name, info)  # the same checks with --dry-run as without
            if not extra:
                for what in not_kept(command):
                    say(f"warning: the running server's command line has {what}, and the restart won't keep it; "
                        f"give its arguments after -- to keep them")
        if not args.dry_run:
            preflight([sys.executable, program, *start_args], service_env(name) if args.install else os.environ.copy())
        if args.install:
            started = install(name, kind, directory, program, start_args, pid, args.dry_run)
            if started is None:
                return 0
            say(f"{name}'s maestro-ui is up (pid {started.get('pid')}) at {started.get('url')}")
            return 0
        if args.dry_run:
            if running:
                say(f"would stop {name}'s maestro-ui (pid {pid})")
            else:
                say(f"{name}'s maestro-ui isn't running; nothing to stop")
            say(f"would start: {' '.join([program] + start_args)}")
            return 0
        if running:
            stop(name, directory, pid)
        else:
            say(f"{name}'s maestro-ui isn't running; starting it")
        started = start(name, directory, program, start_args)
    except Refused as why:
        say(str(why))
        return 2
    except Failed as why:
        say(str(why))
        return 1
    say(f"{name}'s maestro-ui is up (pid {started.get('pid')}) at {started.get('url')}")
    return 0
