"""The project's tools on the Maestro menu (#1555): project.json's `tools`, each a name and a command that looks
something up and prints Markdown.

The page sends a tool's name. The command is read from project.json at that moment and never goes through a shell. Each
run has a thread of its own, off the page's read and write pools, and the page asks for its result until it ends. Only
the last run of each tool is kept, in memory. An entry that can't be used is left out with its reason, and the others
still work: the release controller doesn't check the entries, so this is the one place that does.
"""

import codecs
import contextlib
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import maestro_lib
import unblock

FIELDS = ("name", "command", "timeout")
MAX_NAME_CHARS = 60
DEFAULT_TIMEOUT_SECONDS = 60
TIMEOUT_SECONDS = (1, 600)
MAX_OUTPUT_BYTES = 100_000  # of the output, and of the error text: past it the rest is read and dropped
LOOK_SECONDS = 0.2          # how often a quiet command is checked for its exit
DRAIN_SECONDS = 1           # for output still in the pipes once the command has exited
LOG_FILE = "ui-tools.jsonl"
# Holds the page's end of a pipe: when the page goes away, however it does, this stops the tool's process group, whose
# time limit nothing would keep any more.
GUARD = 'read -r _; kill -s KILL -- "-$1"'


def entry_problem(entry):
    """Why a `tools` entry can't be used, or None."""
    if not isinstance(entry, dict):
        return 'must be an object with a "name" and a "command"'
    name, command = entry.get("name"), entry.get("command")
    if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME_CHARS or not name.isprintable():
        return f"name must be a line of 1 to {MAX_NAME_CHARS} characters"
    if (not isinstance(command, list) or not command or not command[0]
            or any(not isinstance(word, str) or "\0" in word for word in command)):
        return 'command must be a list of words, such as ["scripts/open-bugs", "--markdown"]'
    low, high = TIMEOUT_SECONDS
    timeout = entry.get("timeout", DEFAULT_TIMEOUT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not low <= timeout <= high:
        return f"timeout must be whole seconds, {low} to {high}"
    unknown = [key for key in entry if key not in FIELDS]
    if unknown:
        return f"unknown field {', '.join(unknown)} (a tool has {', '.join(FIELDS)})"
    return None


def listed(data):
    """({name: entry} in the file's order, [why each other entry is left out]) from a project.json's object."""
    entries = data.get("tools", [])
    if not isinstance(entries, list):
        return {}, ["project.json: tools must be a list"]
    tools, problems = {}, []
    for number, entry in enumerate(entries, 1):
        problem = entry_problem(entry)
        if problem is None and entry["name"] in tools:
            problem = "another tool has this name"
        if problem is None:
            tools[entry["name"]] = entry
            continue
        name = entry.get("name") if isinstance(entry, dict) else None
        label = f" ({name[:MAX_NAME_CHARS]})" if isinstance(name, str) and name else ""
        problems.append(f"project.json: tool {number}{label}: {problem}")
    return tools, problems


def read_project():
    """(the project's project.json as it is now, why it can't be read or None)."""
    return maestro_lib.read_project_file(maestro_lib.project())


def menu():
    """What the page's menu shows: the tools' names, and why any entry is left out. Never a command."""
    data, problem = read_project()
    tools, problems = listed(data)
    return {"names": list(tools), "problems": [problem] if problem else problems}


def kill_group(child):
    with contextlib.suppress(OSError):  # gone; on macOS, EPERM when only its exited leader is left
        os.killpg(child.pid, signal.SIGKILL)


def shown_text(raw, cut):
    """Output as the page may show it: control sequences and secrets out. A cut one ends at its last whole line, so
    half a character or half a secret never shows."""
    text = codecs.getincrementaldecoder("utf-8")("replace").decode(bytes(raw), final=not cut)
    if cut and "\n" in text:
        text = text[:text.rindex("\n") + 1]
    return maestro_lib.clean(text)


def not_started(why):
    return {"state": "failed", "exit": None, "error": why, "output": "", "stderr": "", "cut": False}


def execute(command, cwd, timeout):
    """Run one command to its end or its time limit. The command leads a process group, which is killed at the limit,
    and when the command exits, so nothing it started in that group outlives it."""
    if not cwd or not os.path.isdir(cwd):
        return not_started(f"The project's main checkout {cwd or ''} isn't there: project.json's launch_cwd, or the "
                           "first of its agent_roots, names it.")
    try:
        child = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, start_new_session=True)
    except (OSError, ValueError) as error:
        return not_started(f"Couldn't start {command[0]}: {getattr(error, 'strerror', None) or error}")
    deadline = time.monotonic() + timeout
    guard, exited = None, False
    kept, cut = {child.stdout: bytearray(), child.stderr: bytearray()}, set()
    try:
        guard = subprocess.Popen(["/bin/sh", "-c", GUARD, "sh", str(child.pid)], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        with selectors.DefaultSelector() as pipes:
            for stream in kept:
                pipes.register(stream, selectors.EVENT_READ)
            while pipes.get_map() or not exited:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                for ready, _ in pipes.select(min(left, LOOK_SECONDS)):
                    stream = ready.fileobj
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        pipes.unregister(stream)
                        continue
                    room = MAX_OUTPUT_BYTES - len(kept[stream])
                    kept[stream] += chunk[:room]
                    if len(chunk) > room:
                        cut.add(stream)
                        time.sleep(0.005)  # an endless printer is drained slowly, leaving the page its processor time
                if not exited and child.poll() is not None:
                    exited = True
                    kill_group(child)
                    deadline = min(deadline, time.monotonic() + DRAIN_SECONDS)
    finally:
        if not exited:
            kill_group(child)
        child.wait()
        if guard is not None:
            guard.kill()  # before its pipe closes, which would set it off
            guard.wait()
            guard.stdin.close()
        for stream in kept:
            stream.close()
    return {"state": "timeout" if not exited else "failed" if child.returncode else "ok",
            "exit": child.returncode if exited else None, "error": None,
            "output": shown_text(kept[child.stdout], child.stdout in cut),
            "stderr": shown_text(kept[child.stderr], child.stderr in cut), "cut": bool(cut)}


class ToolRunner:
    """Each tool's last run, by name: {"state": "running" | "ok" | "failed" | "timeout", "at", "timeout"}, and once it
    has ended its "seconds" and what execute says."""

    def __init__(self):
        self.lock = threading.Lock()
        self.runs = {}

    def start(self, name, login=None):
        """POST /api/tools/run: (status, body). login is the tailnet login, which must be the project's own owner, as
        for its join wait; the page's guard has already checked it's the page's."""
        data, problem = read_project()
        if problem:
            return 409, {"error": problem}
        if login is not None and data.get("owner") != login:
            return 403, {"error": "Refused: not signed in as this project's owner. Nothing was run"}
        tool = listed(data)[0].get(name)
        if tool is None:
            return 404, {"error": "This project has no tool of that name now. Nothing was run"}
        run = {"name": name, "state": "running", "timeout": tool.get("timeout", DEFAULT_TIMEOUT_SECONDS),
               "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        with self.lock:
            going = self.runs.get(name)
            if going and going["state"] == "running":
                return 409, {"error": "This tool is already running", "run": going}
            self.runs[name] = run
        threading.Thread(target=self.finish, args=(run, list(tool["command"])), name=f"tool-{name}",
                         daemon=True).start()
        return 200, run

    def finish(self, run, command):
        began = time.monotonic()
        try:
            result = execute(command, maestro_lib.maestro_cli.project_launch_cwd(), run["timeout"])
        except Exception as error:  # whatever went wrong, the tool must not stay "running"
            result = not_started(f"The run failed: {error}")
        done = {**run, **result, "seconds": round(time.monotonic() - began, 1)}
        try:
            unblock.audit({"tool": run["name"], "started": run["at"], "seconds": done["seconds"],
                           "state": done["state"], "exit": done["exit"]}, LOG_FILE)
        except OSError as error:
            sys.stderr.write(f"maestro-ui: {LOG_FILE}: {error}\n")
        with self.lock:
            self.runs[run["name"]] = done

    def view(self, name):
        """GET /api/tools/run?name=: (status, body), the tool's last run."""
        with self.lock:
            run = self.runs.get(name)
        return (200, run) if run else (404, {"error": "The page restarted, which stops a running tool. Run it again."})
