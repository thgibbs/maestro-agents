"""The page's Update on a computer where no Maestro project owns the checkout (#1650): it runs `maestro update`, and shows
how that went. The update restarts this page partway, so this file, run as a program, runs the command in a process of its
own, and what the page shows comes from files in ~/.maestro, never from memory:

- page-update.json: the last press, {"at"}, and "code", the command's exit, once it ends;
- page-update.log: what the command printed;
- page-update.lock: held for as long as it runs. `maestro update` has its own lock, and refuses while another runs."""

import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

import maestro_lib

START_SECONDS = 30  # from the press until the runner holds its lock
LOCK_TRIES = 5
TEXT_BYTES = 8000  # the end of the log, as the page shows it
ENDINGS = {0: "done", 2: "refused", 4: "attention"}  # the command's exits; any other one stopped partway
RUNNING = "An update is already running"


def path(kind):
    return os.path.join(maestro_lib.home(), ".maestro", f"page-update.{kind}")


def open_lock():
    os.makedirs(os.path.dirname(path("lock")), mode=0o700, exist_ok=True)
    return open(path("lock"), "a", encoding="utf-8")


def take_lock(tries=1):
    """The lock, or None while an update holds it. A write tries more than once: a view holds it for a moment too."""
    lock = open_lock()
    for tries_left in reversed(range(tries)):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except OSError:
            if tries_left:
                time.sleep(0.1)
    lock.close()
    return None


def read_record():
    try:
        with open(path("json"), encoding="utf-8") as handle:
            record = json.load(handle)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def write_record(record):
    temp = path("json.new")
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    os.replace(temp, path("json"))


def starting(record):
    """Whether this press is so new that its runner may not hold the lock yet."""
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(record["at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return False
    return "code" not in record and 0 <= age < START_SECONDS


def log_text():
    try:
        with open(path("log"), "rb") as handle:
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - TEXT_BYTES))
            lines = handle.read().decode("utf-8", "replace").splitlines()
        return "\n".join(maestro_lib.clean(line) for line in lines).strip()
    except (OSError, maestro_lib.BorrowMissing):
        return ""


def view():
    """The page's last update, {"state", "text"}, or None."""
    lock = take_lock()
    if lock:
        lock.close()
    record = read_record()  # after the lock: the runner writes the exit before it lets go
    if record is None:
        return None
    running = lock is None or starting(record)
    return {"state": "running" if running else ENDINGS.get(record.get("code"), "stopped"), "text": log_text()}


def own_cgroups():
    try:
        with open("/proc/self/cgroup", encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def command():
    """This file as the runner. Stopping a systemd service ends every process in its cgroup, a detached one too, so a page
    that is one gives the runner a scope of its own. launchd ends only the page's process group, which start_new_session
    leaves."""
    argv = [sys.executable, os.path.abspath(__file__)]
    if any(line.endswith(".service") for line in own_cgroups().splitlines()):
        return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", *argv]
    return argv


def start():
    """Start it. Returns (HTTP status, why not or None)."""
    lock = take_lock(LOCK_TRIES)
    if lock is None:
        return 409, RUNNING
    with lock:
        if starting(read_record() or {}):
            return 409, RUNNING
        try:
            with open(path("log"), "w", encoding="utf-8") as log:
                write_record({"at": datetime.now(timezone.utc).isoformat()})
                subprocess.Popen(command(), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                 start_new_session=True, cwd="/")
        except OSError as error:
            forget()
            return 500, f"The update couldn't be started: {error}"
    return 200, None


def forget():
    try:
        os.unlink(path("json"))
    except FileNotFoundError:
        pass


def dismiss():
    """Take the last result off the page. Returns why not, or None."""
    lock = take_lock(LOCK_TRIES)
    if lock is None:
        return RUNNING
    with lock:
        if starting(read_record() or {}):
            return RUNNING
        forget()
    return None


def main():
    """The runner: `maestro update`, its output already going to the log, then its exit for the page."""
    with open_lock() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        code = subprocess.run([sys.executable, os.path.join(maestro_lib.BIN_DIR, "maestro"), "update"],
                              stdin=subprocess.DEVNULL, env={**os.environ, "PYTHONUNBUFFERED": "1"}).returncode
        write_record({**(read_record() or {}), "code": code})
    return code


if __name__ == "__main__":
    sys.exit(main())
