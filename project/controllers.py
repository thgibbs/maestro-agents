#!/usr/bin/env python3
"""controllers: each project's release controller on this machine, read-only (#375's controller check).

`python3 project/controllers.py [--json]` prints, for each project under ~/.maestro/projects (a folder with a
project.json), whether its release controller runs and as which pid, the commit it started on, whether it is halted
and why, and its pending update: one line each, or with --json a list of the entries controller() returns.

The service manager says which pid runs the controller: launchd where there's a launchctl (`launchctl print
gui/<uid>/com.maestro.train.NAME`), else systemd (`systemctl --user show maestro-train-NAME.service`), the units
release/train_lib's launchd.py and systemd.py write. The controller says the rest in its health.json, beside its
store: its pid, its state (halted, and why), the commit it started on and its pending update. The two agree only when
the pid the service manager runs is the pid that wrote the health file.

maestro-hook's running-code check, deploy-live and each project's watch (skills/maestro, #140) read the controllers
through this module, so they can't disagree. It only reads: files, `launchctl print`, `systemctl show` and git. Stdlib
only, Python 3.11 or later.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time

PROJECTS_DIR = "~/.maestro/projects"
STORE_FILE = "train.db"                            # the store's name in the state folder, by default
TRAIN_LABEL = "com.maestro.train."                 # release/train_lib/launchd.py's label prefix
TRAIN_UNIT = "maestro-train-"                      # release/train_lib/systemd.py's UNIT_PREFIX
SERVICE_TIMEOUT = 30
LAUNCHD_PID = re.compile(r"^\s*pid = (\d+)\s*$", re.MULTILINE)
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
UPDATE_TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
LINE_CHARS = 2000                                  # the hook contract's longest line
CONTROLLER_RUNS = ("release/train_lib/", "release/bin/")  # the code a release controller runs, as git pathspecs
# What problem() finds wrong with a controller.
DOWN, HALTED, OLD_CODE, CANT_TELL = "down", "halted", "on old code", "can't tell its state"


def project_names():
    """The projects under PROJECTS_DIR (each a folder with a project.json), sorted. Raises OSError."""
    root = os.path.expanduser(PROJECTS_DIR)
    return sorted(name for name in os.listdir(root) if os.path.isfile(os.path.join(root, name, "project.json")))


def read_json_object(path):
    """The JSON object in path, or None."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def recorded_sha(data):
    """The commit a state file says its process started on, or None. A page of a page service's (#1658) has the service's
    commit in its file too, which can be the older one: that's the one to restart for."""
    code = data.get("code") if isinstance(data, dict) else None
    if isinstance(data, dict) and "service" in data and data["service"] != code:
        code = data["service"]
    sha = code.get("sha") if isinstance(code, dict) else None
    return sha if isinstance(sha, str) and FULL_SHA.match(sha) else None


def scheduler():
    """launchd where there's a launchctl, else systemd: the service manager the controllers run under."""
    return "launchd" if shutil.which("launchctl") else "systemd"


def by_hand(name):
    """The command that restarts the project's controller by hand."""
    if scheduler() == "launchd":
        return f"launchctl kickstart -k gui/$(id -u)/{TRAIN_LABEL}{name}"
    return f"systemctl --user restart {TRAIN_UNIT}{name}.service"


# The service managers that stalled in this process (#829 review): each later call to one is None at once, so a user
# manager that takes calls and never answers costs one wait, not one per probe of the hook's deadline. A call stalls
# when it times out here, or fails after STALL_SECONDS: systemctl gives up on the bus itself (25 s) and exits non-zero
# before SERVICE_TIMEOUT. A slow answer is still an answer and is kept, as is launchctl's slow not-found (exit 113).
STALL_SECONDS = 10
STALLED = {}
LAUNCHD_NOT_FOUND = 113


def run(argv, answers=(0,)):
    """The finished process, or None when it couldn't be run, or its manager stalled. answers: the exit codes that are
    the manager's answer however long they took."""
    if STALLED.get(argv[0]):
        return None
    started = time.monotonic()
    try:
        result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=SERVICE_TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        STALLED[argv[0]] = True
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode not in answers and time.monotonic() - started >= STALL_SECONDS:
        STALLED[argv[0]] = True
        return None
    return result


def launchd_job(label):
    """(loaded, pid or None) for one of this user's LaunchAgents, from `launchctl print`; (None, None) when launchctl
    can't be run, or fails with anything but its not-found."""
    result = run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], answers=(0, LAUNCHD_NOT_FOUND))
    if result is None or result.returncode not in (0, LAUNCHD_NOT_FOUND):
        return None, None
    if result.returncode != 0:
        return False, None
    found = LAUNCHD_PID.search(result.stdout)
    return True, int(found.group(1)) if found else None


def systemd_unit(unit):
    """(loaded, pid or None) for one of this user's systemd units, from `systemctl --user show`; (None, None) when
    systemctl can't be run. A unit systemd can't find shows LoadState=not-found (masked: set aside on purpose), and
    isn't loaded; one that isn't running, MainPID=0. An installed unit systemd can't load (bad-setting, error) is
    loaded as its LoadState, a string (#829 review): there, and never running, so load_problem says why."""
    result = run(["systemctl", "--user", "show", unit, "--property=LoadState,ActiveState,MainPID"])
    if result is None or result.returncode != 0:
        return None, None
    shown = dict(line.partition("=")[::2] for line in result.stdout.splitlines() if "=" in line)
    if shown.get("LoadState") in ("not-found", "masked", None):
        return False, None
    if shown["LoadState"] != "loaded":
        return shown["LoadState"], None
    pid = int(shown["MainPID"]) if shown.get("MainPID", "").isdigit() else 0
    # activating with a MainPID: the service runs, and an ExecStartPost step hasn't finished (#829 review)
    return True, pid if pid > 0 and shown.get("ActiveState") in ("active", "activating", "reloading", "deactivating") else None


def page_service_loaded():
    """Whether the one service for every project's page (#1658) is there to run. A page's ui.json can't say: it outlives the
    service."""
    if scheduler() == "launchd":
        return launchd_job("com.maestro.pages")[0] is True
    loaded, pid = systemd_unit("maestro-pages.service")
    enabled = loaded and pid is None and run(["systemctl", "--user", "is-enabled", "maestro-pages.service"])
    return bool(loaded and (pid or enabled and enabled.returncode == 0))


def not_running_why(manager, loaded):
    """Why a loaded unit or job runs no pid: systemd couldn't load it (loaded is its LoadState), or it isn't running."""
    if isinstance(loaded, str):
        return f"systemd can't load it (LoadState={loaded})"
    return f"{manager} has it loaded, but it isn't running"


def service(name):
    """(manager, loaded, pid or None) for the project's controller; loaded is None when the manager can't be asked."""
    if scheduler() == "launchd":
        return ("launchd", *launchd_job(f"{TRAIN_LABEL}{name}"))
    return ("systemd", *systemd_unit(f"{TRAIN_UNIT}{name}.service"))


def health_file(name):
    """The project's release controller's health.json: beside its store (project.json's store, relative to the
    project's folder; else train.db in its state folder, or beside its export in a project file from before #255), or
    None when its project file can't say."""
    folder = os.path.join(os.path.expanduser(PROJECTS_DIR), name)
    data = read_json_object(os.path.join(folder, "project.json"))
    if data is None:
        return None
    store = data.get("store")
    if not isinstance(store, str) or not store:
        state, export = data.get("state"), data.get("export")
        if isinstance(state, str) and state:
            store = os.path.join(state, STORE_FILE)
        elif isinstance(export, str) and export:
            store = os.path.join(os.path.dirname(export), STORE_FILE)
        else:
            return None
    store = os.path.join(folder, os.path.expanduser(store))
    return os.path.join(os.path.dirname(os.path.abspath(store)), "health.json")


def update_record(value):
    """A health file's pending update, checked: {"asked", "busy", "since"}, or None."""
    if not isinstance(value, dict) or not isinstance(value.get("asked"), str) or not UPDATE_TIME.match(value["asked"]):
        return None
    busy = value.get("busy")
    since = value.get("since")
    return {"asked": value["asked"],
            "busy": " ".join(busy.split())[:LINE_CHARS] if isinstance(busy, str) and busy.strip() else None,
            "since": since if isinstance(since, str) and UPDATE_TIME.match(since) else None}


def controller(name):
    """The project's release controller, or None when it has none (no unit loaded, and no health file):
    {"project", "alive", "pid", "running", "halted", "update", "why", "by_hand", "unread"}. alive is whether the pid the
    service manager runs wrote the health file; running is the commit it started on, or None; why says what's wrong, or
    None; unread is whether the why is something that couldn't be read, which isn't the controller gone. Never raises."""
    entry = {"project": name, "alive": False, "pid": None, "running": None, "halted": False, "update": None,
             "why": None, "by_hand": by_hand(name), "unread": False}
    path = health_file(name)
    health = read_json_object(path) if path else None
    manager, loaded, pid = service(name)
    tool = "launchctl" if manager == "launchd" else "systemctl"
    if loaded is None:
        return dict(entry, unread=True, why=f"{tool} couldn't be run")
    if not loaded and health is None:
        return None
    if not loaded:
        return dict(entry, why=f"{manager} doesn't have it loaded")
    if pid is None:
        return dict(entry, why=not_running_why(manager, loaded))
    entry["pid"] = pid
    if health is None:
        project = os.path.join(os.path.expanduser(PROJECTS_DIR), name, "project.json")
        return dict(entry, unread=True, why=f"its health file {path} can't be read" if path
                    else f"{project} doesn't say where its health file is")
    if "pid" not in health:
        # Written by a controller from before #109, which records neither its pid nor its commit.
        return dict(entry, alive=True, why="it started before release controllers recorded their commit (#109), so it "
                    "runs older code")
    if health.get("pid") != pid:
        return dict(entry, unread=True, why=f"{manager} runs it as pid {pid}, but its health file is from pid {health.get('pid')} "
                    "(still starting, or it can't write it)")
    halted = health.get("state") == "halted"
    running = recorded_sha(health)
    why = (f"it is halted: {health.get('reason') or 'no reason given'}" if halted
           else None if running else "its health file records no commit (its .git couldn't be read)")
    return dict(entry, alive=True, running=running, halted=halted, update=update_record(health.get("update")),
                why=why, unread=not halted and running is None)


def old_code(checkout, running, update):
    """(OLD_CODE, why) when running, the commit a quiet controller started on, is older than its checkout's HEAD and the
    code controllers run (CONTROLLER_RUNS) changed between them; (CANT_TELL, why) when git can't say; else None."""
    def git(*args):
        result = run(["git", "--no-optional-locks", "-C", checkout, *args], answers=(0, 1))
        return (None, "") if result is None else (result.returncode, result.stdout.strip())

    code, head = git("rev-parse", "HEAD") if isinstance(checkout, str) and checkout else (None, "")
    if code != 0 or not FULL_SHA.match(head):
        return CANT_TELL, "the commit its checkout is at can't be read"
    if head == running:
        return None
    older, _ = git("merge-base", "--is-ancestor", running, head)
    changed, _ = git("diff", "--quiet", running, head, "--", *CONTROLLER_RUNS) if older == 0 else (0, "")
    if older not in (0, 1) or changed not in (0, 1):
        return CANT_TELL, f"git can't compare its commit {running[:7]} with live's {head[:7]}"
    if not changed:
        return None
    told = f"told to update at {update['asked']}, quiet, not restarted" if update else "not told to update"
    return OLD_CODE, f"runs {running[:7]}, live is {head[:7]}; {told}"


def problem(name):
    """What's wrong with the project's release controller now: {"state": DOWN, HALTED, OLD_CODE, CANT_TELL or None, "why",
    "since" (when a halt began, else None), "pid", "running"}. State None is nothing wrong, which a project with no
    controller is, and one waiting for its train before it updates. One read: a controller restarting for a deploy
    reads as down for a moment, so the caller says how long is too long. Never raises."""
    STALLED.clear()  # the caller lives long, and a manager that stalled once may answer now
    found = {"state": None, "why": None, "since": None, "pid": None, "running": None}
    entry = controller(name)
    path = health_file(name)
    if entry is None:
        project = os.path.join(os.path.expanduser(PROJECTS_DIR), name, "project.json")
        # A file that's there and gave nothing couldn't be read; one that isn't there is a project with no controller.
        unread = next((file for file in (path, project) if file and os.path.lexists(file)
                       and read_json_object(file) is None), None)
        return dict(found, state=CANT_TELL, why=f"{unread} can't be read") if unread else found
    found.update(pid=entry["pid"], running=entry["running"], why=entry["why"])
    if entry["unread"]:
        return dict(found, state=CANT_TELL)
    if not entry["alive"]:
        return dict(found, state=DOWN)
    health = read_json_object(path) or {}
    if entry["halted"]:
        since = health.get("since")
        return dict(found, state=HALTED, why=str(health.get("reason") or "no reason given"),
                    since=since if isinstance(since, str) else None)
    if entry["running"] is None:
        return dict(found, state=OLD_CODE)  # from before controllers recorded their commit
    if entry["update"] and entry["update"]["busy"]:
        return found
    code = health.get("code")
    state, why = old_code(code.get("checkout") if isinstance(code, dict) else None, entry["running"],
                          entry["update"]) or (None, None)
    return dict(found, state=state, why=why)


def describe(name, entry):
    """One line for a project's controller, as controller(name) found it."""
    title = f"{name}'s release controller"
    if entry is None:
        return f"{title}: none here (no unit loaded and no health file)"
    if not entry["alive"]:
        return f"{title}: not running: {entry['why']}"
    parts = [f"running as pid {entry['pid']} on {entry['running'][:7] if entry['running'] else 'an unknown commit'}"]
    parts.append("halted" if entry["halted"] else "not halted")
    update = entry["update"]
    if update:
        waiting = f", waiting since {update['since']} on {update['busy']}" if update["busy"] else ""
        parts.append(f"update asked {update['asked']}{waiting}")
    else:
        parts.append("no pending update")
    line = f"{title}: {', '.join(parts)}"
    return f"{line} ({entry['why']})" if entry["why"] else line


def main(argv):
    if argv[1:] not in ([], ["--json"]):
        print("usage: controllers.py [--json]", file=sys.stderr)
        return 2
    try:
        names = project_names()
    except OSError as error:
        print(f"controllers: the projects in {os.path.expanduser(PROJECTS_DIR)} can't be listed ({error})",
              file=sys.stderr)
        return 1
    entries = [(name, controller(name)) for name in names]
    if argv[1:] == ["--json"]:
        print(json.dumps([entry for _, entry in entries if entry is not None], indent=2))
    else:
        for name, entry in entries:
            print(describe(name, entry))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
