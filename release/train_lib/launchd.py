"""The controller's LaunchAgent: `train controller install-agent [--print]`.

The controller runs as a LaunchAgent in the owner's GUI session (gui/<uid>), so the sender's
`maestro notify` reaches Rex, which runs there. One agent per project, labelled
LABEL_PREFIX + the project's name, mounted at /train/<project> by tailscale serve.

agent_plist is the template: the label, the program (this Python and this checkout's
bin/train, both absolute), its arguments (the controller's own options, as given), the
environment (PATH with Rex's directory on it, HOME, the project, and the absolute gh it found),
the log, and:

- KeepAlive and RunAtLoad: launchd starts it at login and again whenever it exits. A halt
  doesn't exit (halt.py), so a damaged store doesn't crash-loop it.
- ExitTimeOut (exit_timeout): how long launchd waits after SIGTERM before SIGKILL. It is above
  the controller's own stop bounds: STOP_JOIN_SECONDS for the loop, PIN_STOP_SECONDS for an
  in-flight pin to close its resource, SENDER_STOP_SECONDS for a send in hand, plus a
  margin. A shorter one would kill the controller before the rule is deleted.

The owner API's owner is the project file's "owner": install-agent passes no --owner, and refuses
one, so the owner lives in one place and a later edit of the file reaches the agent at its next
start.

maestro finds its terminal on PATH, and launchd's is bare, so install-agent finds it here
(terminal_tool): rex (TRAIN_REX, else PATH's), or tmux when the installer runs with
MAESTRO_TERMINAL=tmux, or with it unset off macOS, where tmux is maestro's default. The agent runs
with the installer's MAESTRO_TERMINAL spelled out, beside MAESTRO_TMUX_SOCKET when it's set. Its directory goes first on the agent's PATH, and install-agent refuses without one: the
agent would run and send nothing.

--scheduler picks the service manager (windows-plan.md section 5): launchd, the default on macOS,
or systemd, the default on Linux (systemd.py, a user unit). install-agent writes
~/Library/LaunchAgents/<label>.plist and prints the launchctl commands; it never runs launchctl.
--print writes nothing and prints the plist. Cutover loads it (release/docs/configuration.md,
"Starting a new project").
"""

import os
import plistlib
import shutil
import sys

from .common import PROJECT, TRAIN_SCRIPT, state_dir

LABEL_PREFIX = "com.maestro.train."
EXIT_MARGIN_SECONDS = 30
THROTTLE_SECONDS = 30


def exit_timeout():
    from .controller import PIN_STOP_SECONDS, SENDER_STOP_SECONDS, STOP_JOIN_SECONDS
    return STOP_JOIN_SECONDS + PIN_STOP_SECONDS + SENDER_STOP_SECONDS + EXIT_MARGIN_SECONDS


def label():
    return LABEL_PREFIX + PROJECT.name


def plist_path(home=None):
    return os.path.join(home or os.path.expanduser("~"), "Library", "LaunchAgents", f"{label()}.plist")


def log_path():
    return os.path.join(state_dir(), "logs", "controller.log")


def default_scheduler():
    """launchd on macOS, systemd anywhere else (Linux, WSL2)."""
    return "launchd" if sys.platform == "darwin" else "systemd"


def terminal_kind():
    """The terminal backend the agent's maestro will use: the installer's MAESTRO_TERMINAL, else maestro's own default,
    rex on macOS and tmux anywhere else (Rex has no Linux client)."""
    return os.environ.get("MAESTRO_TERMINAL") or ("rex" if sys.platform == "darwin" else "tmux")


def terminal_tool():
    """(the backend, its program's directory, or None). rex: TRAIN_REX names it, else PATH's. tmux: PATH's. Any other
    backend name has none, so install-agent refuses it."""
    kind = terminal_kind()
    if kind == "rex":
        found = os.environ.get("TRAIN_REX") or shutil.which("rex")
    elif kind == "tmux":
        found = shutil.which("tmux")
    else:
        found = None
    return kind, (os.path.dirname(os.path.abspath(found)) if found else None)


# fnm's per-shell folders (~/.local/state/fnm_multishells/<pid>_<time>/bin) go when the shell that made them exits, so
# the agent's PATH leaves them out (#441).
PER_SHELL_PATH = f"{os.sep}fnm_multishells{os.sep}"


def agent_environment(rex_dir):
    """What the agent runs with: launchd and systemd give a bare environment, so PATH and HOME are
    spelled out, the terminal's directory first on PATH (maestro notify reaches Rex or tmux through
    it), the project named, and gh pinned to the one found now. Under tmux, MAESTRO_TERMINAL and
    MAESTRO_TMUX_SOCKET go too, so the agent's maestro reads the same server the installer's does."""
    path = [part for part in (os.environ.get("PATH") or "/usr/bin:/bin").split(os.pathsep)
            if part and PER_SHELL_PATH not in part]
    env = {"PATH": os.pathsep.join([rex_dir, *[part for part in path if part != rex_dir]]),
           "HOME": os.path.expanduser("~"), "TRAIN_PROJECT": PROJECT.name}
    env["MAESTRO_TERMINAL"] = terminal_kind()  # spelled out, so the agent reads what the installer read
    if terminal_kind() == "tmux":
        if os.environ.get("MAESTRO_TMUX_SOCKET"):
            env["MAESTRO_TMUX_SOCKET"] = os.path.abspath(os.path.expanduser(os.environ["MAESTRO_TMUX_SOCKET"]))
    gh = os.environ.get("TRAIN_GH") or shutil.which("gh")
    if gh:
        env["TRAIN_GH"] = os.path.abspath(gh)
    for variable in ("TRAIN_PROJECT_FILE", "TRAIN_STATE", "TRAIN_LEDGER", "TRAIN_DB"):
        if os.environ.get(variable):
            # launchd runs it from /: a relative path is resolved here, against the installer's cwd.
            env[variable] = os.path.abspath(os.path.expanduser(os.environ[variable]))
    return env


def project_file_problem():
    """(the project file the agent will use, why it can't, or None). The agent names its project
    (TRAIN_PROJECT), which needs the file: without it the agent would exit at every start and
    KeepAlive would restart it forever."""
    from . import project as project_lib
    path = os.path.abspath(os.path.expanduser(project_lib.project_file(PROJECT.name)))
    if not os.path.isfile(path):
        return path, (f"there is no project file at {path}, so the agent would exit at every start. Write it "
                      f"first: train project init --name {PROJECT.name} --hook PATH (and set owner and "
                      "maestro_bin in it, if Maestro isn't at its default)")
    return path, None


def controller_arguments(args):
    """The controller's options from install-agent's own, as the agent will pass them. No --port: the controller has
    no HTTP server, and ignores one. --host and --public-port left out are the project file's (serve.page_address), so
    the service names the page address install-agent --all can't be given per project (#441)."""
    from .serve import page_address
    page_address(args)
    argv = ["controller"]
    for flag, value in (("--db", args.db), ("--socket", args.socket)):
        if value:
            argv += [flag, os.path.abspath(value)]
    for host in args.host or []:
        argv += ["--host", host]
    argv += ["--public-port", str(args.public_port), "--poll", str(args.poll)]
    if args.no_loop:
        argv.append("--no-loop")
    return argv


def agent_plist(args, rex_dir):
    """The LaunchAgent for this project, as a dict plistlib writes."""
    return {
        "Label": label(),
        "ProgramArguments": [sys.executable, TRAIN_SCRIPT, *controller_arguments(args)],
        "EnvironmentVariables": agent_environment(rex_dir),
        "WorkingDirectory": "/",
        "RunAtLoad": True,
        "KeepAlive": True,
        "ExitTimeOut": exit_timeout(),
        "ThrottleInterval": THROTTLE_SECONDS,
        "ProcessType": "Standard",
        "StandardOutPath": log_path(),
        "StandardErrorPath": log_path(),
    }


def cmd_install_agent(args):
    scheduler = args.scheduler or default_scheduler()
    if args.owner:
        print("train controller install-agent: the agent takes its owner from the project file (its \"owner\"), "
              "so it takes no --owner. Set the owner there. Nothing was written.", file=sys.stderr)
        return 2
    project_file, problem = project_file_problem()
    if problem:
        print(f"train controller install-agent: {problem}", file=sys.stderr)
        return 2
    print(f"train controller install-agent: the agent uses the project file {project_file}", file=sys.stderr)
    if PROJECT.page_owner:
        print(f"train controller install-agent: the owner API's owner is {PROJECT.page_owner}, from that file",
              file=sys.stderr)
    else:
        print("train controller install-agent: that file names no owner, so the owner API will be read-only until it "
              "does", file=sys.stderr)
    kind, rex_dir = terminal_tool()
    if rex_dir is None:
        if kind == "rex":
            print("train controller install-agent: there is no rex on PATH (or TRAIN_REX), so the agent's maestro "
                  "couldn't reach Rex and nothing would be sent. Install Rex, or put it on PATH, first. Nothing was "
                  "written.", file=sys.stderr)
        else:
            print(f"train controller install-agent: MAESTRO_TERMINAL is {kind!r}, and there is no such terminal on PATH "
                  "that the agent's maestro could reach, so nothing would be sent. Nothing was written.", file=sys.stderr)
        return 2
    print(f"train controller install-agent: {'Rex' if kind == 'rex' else kind} is in {rex_dir}, first on the agent's "
          "PATH", file=sys.stderr)
    if scheduler == "systemd":
        from .systemd import install_unit
        return install_unit(args, rex_dir)
    data = plistlib.dumps(agent_plist(args, rex_dir), sort_keys=False)
    if args.print:
        sys.stdout.write(data.decode("utf-8"))
        return 0
    path = plist_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.makedirs(os.path.dirname(log_path()), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "wb") as handle:
        handle.write(data)
    os.chmod(temp, 0o644)
    os.replace(temp, path)
    uid = os.getuid()
    print(f"wrote {path}\n"
          f"load it (cutover only, with nothing else serving on its port):\n"
          f"  launchctl bootstrap gui/{uid} {path}\n"
          f"  launchctl kickstart -k gui/{uid}/{label()}    # restart on new code\n"
          f"  launchctl bootout gui/{uid}/{label()}         # stop it (train halt replay and clear need that)")
    return 0
