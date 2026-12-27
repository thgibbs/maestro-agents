"""The deploy launcher: starts one deploy (the hook's deploy step) so that it
doesn't depend on the controller that asked for it.

    python3 -I launcher.py --log LOG --receipt RECEIPT --exit EXIT --cwd DIR [--deadline EPOCH] -- ARGV...

It forks twice. The first child exits at once, so the controller (its parent) reaps it and is
nobody's parent after that. The second, in a session and process group of its own (setsid),
is the waiter: it forks the deploy, waits for it, and writes the deploy's exit status to EXIT.
The deploy itself, before it execs ARGV, writes RECEIPT: its pid, its process start time as ps
prints it, and the waiter's pid. Both files are written whole (a temporary file, fsync,
rename), so a reader sees all of one or none.

Killing or restarting the controller touches neither the waiter nor the deploy: they aren't
its children, aren't in its process group, and their output goes to LOG, not a pipe. A
controller that comes back reads RECEIPT and EXIT (supervise.py). With no EXIT and the deploy
gone, nobody saw how it ended, and the controller settles it from GitHub.

LOG.claim is the one claim on the launch: the deploy creates it (O_CREAT|O_EXCL) right before
its receipt, and the owner's Confirm that nothing started creates the same file. Whoever is
first goes on; a deploy that finds it made already exits 126 without running anything.

Stdlib only, run with -I: it must not import anything from beside it.
"""

import fcntl
import json
import os
import subprocess
import sys
import time

CLAIMED_EXIT = 126


def write_whole(path, data):
    temp = f"{path}.tmp-{os.getpid()}"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    directory = os.open(os.path.dirname(os.path.abspath(path)) or ".", os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def start_time(pid):
    """The process start time ps prints (lstart), or None. With the pid it names one process:
    a pid reused later has another start time."""
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    text = " ".join(result.stdout.split())
    return text or None


def parse(argv):
    options = {}
    index = 0
    while index < len(argv) and argv[index] != "--":
        name = argv[index]
        if name not in ("--log", "--receipt", "--exit", "--cwd", "--deadline") or index + 1 >= len(argv):
            raise SystemExit(f"launcher: bad argument {name!r}")
        options[name[2:]] = argv[index + 1]
        index += 2
    command = argv[index + 1:]
    if not command or set(options) - {"deadline"} != {"log", "receipt", "exit", "cwd"}:
        raise SystemExit("launcher: needs --log, --receipt, --exit, --cwd and -- ARGV")
    return options, command


def main(argv):
    options, command = parse(argv)
    deadline = float(options["deadline"]) if "deadline" in options else None
    if os.fork():
        os._exit(0)  # the controller reaps this one at once
    os.setsid()
    deploy = os.fork()
    if deploy == 0:
        try:
            log = os.open(options["log"], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            null = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null, 0)
            os.dup2(log, 1)
            os.dup2(log, 2)
            os.chdir(options["cwd"])
            start = start_time(os.getpid())
            # The one claim on this launch, raced for with the owner's Confirm (which makes the
            # same file): whoever creates it first goes on. Here, losing means Confirm already
            # said nothing started, so nothing may: exit without running the deploy.
            try:
                claim = os.open(options["log"] + ".claim", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                os.write(2, b"launcher: the owner confirmed this launch started nothing; not running it\n")
                os._exit(CLAIMED_EXIT)
            if deadline is None:
                os.close(claim)
            else:
                # Publish identity while holding the claim. os.open descriptors close on exec:
                # the controller can distinguish a pending deadline check from a command that ran.
                fcntl.flock(claim, fcntl.LOCK_EX)
            write_whole(options["receipt"], {"pid": os.getpid(), "start": start,
                                             "waiter": os.getppid(), "argv": command})
            # Receipt sync can outlast the approval. A command can itself exit 125, so leave
            # independent evidence that we skipped exec, also readable after a controller restart.
            if deadline is not None and time.time() >= deadline:
                write_whole(options["log"] + ".expired", {"pid": os.getpid()})
                os._exit(125)
            os.execvp(command[0], command)
        except BaseException as error:  # exec failed: say so in the log, and the waiter records 127
            try:
                os.write(2, f"launcher: could not start {command[0]}: {error}\n".encode("utf-8", "replace"))
            finally:
                os._exit(127)
    while True:
        try:
            _, status = os.waitpid(deploy, 0)
            break
        except InterruptedError:
            continue
    code = os.waitstatus_to_exitcode(status)
    write_whole(options["exit"], {"pid": deploy, "code": code})
    os._exit(0)


if __name__ == "__main__":
    main(sys.argv[1:])
