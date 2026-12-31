"""The service's original launcher stays resident and owns exactly one page process group.

No service file, public health route or PID file grants authority to kill a process. The
private pipe pair belongs to this launch only. Keep the child unreaped until group cleanup
so its PID cannot be reused, even after a native crash.
"""
import contextlib
import os
import secrets
import select
import signal
import struct
import subprocess
import sys
import threading
import time

INTERVAL = 5
GRACE = 15
CHANNEL = "_MAESTRO_PAGE_PIPES"
PULSE = struct.Struct("!ddd")  # serving loop, last publication, oldest outstanding deadline


def handshake(project):
    """Require the parent to echo a fresh challenge for this project and instance."""
    report, reply = map(int, os.environ.pop(CHANNEL).split(","))
    os.set_inheritable(report, False)
    os.set_inheritable(reply, False)
    challenge = secrets.token_bytes(32)
    expected = identity(project, os.getppid(), os.getpid(), challenge)
    try:
        os.write(report, challenge)
        if not select.select([reply], [], [], INTERVAL)[0] or os.read(reply, 4096) != expected:
            raise ValueError("wrong page watchdog")
        os.set_blocking(report, False)
        return report
    except BaseException:
        os.close(report)
        raise
    finally:
        os.close(reply)


class Jobs:
    """Keep reporting a timed-out call until its worker actually returns."""
    def __init__(self):
        self.lock = threading.Lock()
        self.deadlines = {}

    @contextlib.contextmanager
    def running(self, deadline):
        key = object()
        with self.lock:
            self.deadlines[key] = deadline
        try:
            yield
        finally:
            with self.lock:
                del self.deadlines[key]

    def oldest(self):
        with self.lock:
            return min(self.deadlines.values(), default=0.0)


def identity(project, parent, child, challenge):
    return f"{parent}/{child}/{project}\n".encode() + challenge


def pulse(report, app):
    """Called by serve_forever itself, never an independent health thread."""
    now = time.monotonic()
    if now - app.last_pulse < INTERVAL:
        return
    app.last_pulse = now
    packet = PULSE.pack(now, app.published_at, app.jobs.oldest())
    if os.write(report, packet) != len(packet):
        raise OSError("page watchdog disconnected")


def monitor(reader, writer, child, project, stopping):
    until = time.monotonic() + GRACE
    while not select.select([reader], [], [], .25)[0]:
        if stopping or time.monotonic() >= until:
            return False
    challenge = os.read(reader, 32)
    if len(challenge) != 32:
        return False
    os.write(writer, identity(project, os.getpid(), child.pid, challenge))
    last = time.monotonic()
    while not stopping:
        if select.select([reader], [], [], .25)[0]:
            packet = os.read(reader, PULSE.size)
            if len(packet) != PULSE.size:
                break
            served, published, deadline = PULSE.unpack(packet)
            last = min(served, published)
            if deadline and served > deadline + GRACE:
                break
        if time.monotonic() - last > GRACE:
            break
    return True


def stop(child):
    try:
        os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # gone; on macOS, EPERM when only its exited leader is left
        pass
    return child.wait()


def on_signals(shutdown):
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda _signum, _frame: shutdown())


def run_page(command, env, project, stopping, *, check=False, pass_fds=(), after_start=None, output=None):
    """One launch of a project's page, watched until it ends, hangs or stopping is set. Returns (its exit, whether it
    ever answered the handshake)."""
    with contextlib.ExitStack() as stack:
        reader, report = os.pipe()
        stack.callback(os.close, reader)
        reply, writer = os.pipe()
        stack.callback(os.close, writer)
        try:
            child = subprocess.Popen(command, pass_fds=(report, reply, *pass_fds), env=dict(env, **{CHANNEL: f"{report},{reply}"}),
                                     process_group=0, stdout=output, stderr=output)
        finally:
            os.close(report)
            os.close(reply)
        started = False
        try:
            if after_start:
                after_start()
            started = monitor(reader, writer, child, project, stopping)
        except OSError:
            pass
        finally:
            try:
                code = child.wait(timeout=1) if check else stop(child)
            except subprocess.TimeoutExpired:
                code = stop(child)
    return code, started


def supervise(program, project, *, check):
    stopping = []
    on_signals(lambda: stopping.append(True))
    failures = []
    while not stopping:
        code, started = run_page([sys.executable, program, *sys.argv[1:]], os.environ, project, stopping, check=check)
        if stopping:
            return 0
        if not started:
            print("maestro-ui: watchdog handshake failed", file=sys.stderr)
            return code or 2
        if check or code == 2:
            return code
        now = time.monotonic()
        failures = [t for t in failures if now - t < 60]
        failures.append(now)
        if len(failures) > 3:
            print("maestro-ui: repeated page failure, backing off", file=sys.stderr)
            return 1
        print(f"maestro-ui: {project} page exited or stalled, restarting", file=sys.stderr)
