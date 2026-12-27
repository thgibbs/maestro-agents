"""A production write's series (#1104): one command run once for each of its sealed files, in order.

The launcher runs this in place of `/bin/sh -c COMMAND`, so the write keeps its one launch, receipt, exit file and
claim. For each file, in the order proposed, it runs `/bin/sh -c COMMAND` with $MAESTRO_FILE naming that file's sealed
copy and $MAESTRO_SERIES_INDEX and $MAESTRO_SERIES_TOTAL saying where it is. Each run has its own transaction, check and
rollback in the project's command; this only orders them.

- A file whose run fails stops the series: the rest never run, and this exits with that run's status (128 + n for one
  killed by signal n, as a shell says it).
- Before each file it reads the clock: once the write's window has closed (--end), it stops and exits WINDOW_EXIT, so a
  series still running at its end stops after its current file.
- The progress file beside the log (replaced whole each time) says how far it got: {"total", "done"}, with "current"
  while a file runs, "failed" ({"index", "name", "code"}) or "stopped" and "next". The controller reads it for the
  result's words (writes.series_result).

Run as a script by path, with no import of the package: `python3 series.py --sealed DIR --progress FILE [--end EPOCH]
-- COMMAND NAME...`.
"""

import json
import os
import subprocess
import sys
import time

WINDOW_EXIT = 75  # sysexits' EX_TEMPFAIL: the window closed, and the rest is for a new proposal


def run(names, run_one, progress, end=None, now=time.time):
    """Run run_one(index, name) for each name in order, index from 1, until one returns non-zero or end (an epoch time)
    has come. A None result means the window closed before the shell started.
    progress(dict) is told before each file and at the end. Returns the exit status."""
    total = len(names)
    for done, name in enumerate(names):
        if end is not None and now() >= end:
            break
        progress({"total": total, "done": done, "current": name})
        if end is not None and now() >= end:
            break
        code = run_one(done + 1, name)
        if code is None:
            break
        if code != 0:
            code = 128 - code if code < 0 else code
            progress({"total": total, "done": done, "failed": {"index": done + 1, "name": name, "code": code}})
            return code
    else:
        progress({"total": total, "done": total})
        return 0
    progress({"total": total, "done": done, "stopped": "window", "next": name})
    return WINDOW_EXIT


def progress_file(path):
    """A progress callable that replaces path whole, through a temporary file and a rename."""
    def write(state):
        temp = f"{path}.{os.getpid()}.tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    return write


def main(argv):
    args = {"--end": None}
    while argv and argv[0] != "--":
        if len(argv) < 2 or argv[0] not in ("--sealed", "--progress", "--end"):
            print(f"series: bad arguments {argv!r}", file=sys.stderr)
            return 2
        args[argv[0]] = argv[1]
        argv = argv[2:]
    if not argv or len(argv) < 3 or "--sealed" not in args or "--progress" not in args:
        print("series: usage: --sealed DIR --progress FILE [--end EPOCH] -- COMMAND NAME...", file=sys.stderr)
        return 2
    command, names = argv[1], argv[2:]
    end = float(args["--end"]) if args["--end"] else None

    def run_one(index, name):
        print(f"== maestro: file {index} of {len(names)}: {name}", flush=True)
        env = dict(os.environ, MAESTRO_FILE=os.path.join(args["--sealed"], name), MAESTRO_SERIES_INDEX=str(index),
                   MAESTRO_SERIES_TOTAL=str(len(names)))
        if end is not None and time.time() >= end:
            return None
        return subprocess.run(["/bin/sh", "-c", command], env=env).returncode

    code = run(names, run_one, progress_file(args["--progress"]), end=end)
    if code == WINDOW_EXIT:
        print("== maestro: the write's window closed, so the rest didn't run", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
