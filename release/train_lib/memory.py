"""The controller's memory line in its log (#1106): its own memory, its programs' and the file cache, apart.

systemd's peak for the controller's unit counts every program the controller starts (pre-merge checks, pins, deploys,
production writes) and the file cache their disk work fills, which the kernel can take back. The line splits them:

- the controller: its own anonymous memory (RssAnon); file-backed and shared pages are the cgroup's;
- its programs: the same, summed over every other process in the unit's cgroup, a detached deploy included; outside
  its unit (a controller in a terminal or a container), over its descendants;
- file cache and shared memory: the unit cgroup's memory.stat file less shmem, and shmem, each counted once however
  many processes map it; only under the unit, and only where its memory controller is on;
- the service: memory.current and memory.peak, the figures systemd reports, only under the unit.

macOS has no /proc and no cgroup: ps's rss for the controller and its descendants, with no cache figure.

A thread samples every SAMPLE_SECONDS, since the loop thread waits out a pre-merge check, and logs every LOG_SECONDS
and at the stop, with each part's highest sample since the start beside systemd's peak. A figure it can't read is
"not available", never 0.
"""

import os
import subprocess
import time
from collections import namedtuple

from . import proc

SAMPLE_SECONDS = 30
LOG_SECONDS = 600
MB = 1024 * 1024


# Bytes, and how many programs; cache, shared, service and service_peak are None where they can't be read.
Sample = namedtuple("Sample", "own programs program_count cache shared service service_peak")


def env_interval(name, default):
    """A positive, finite number of seconds from the environment, else default: 0 would sample without a pause."""
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if 0 < value < float("inf") else default


def read_text(path):
    # errors="replace": the kernel cuts a task's Name at 15 bytes, inside a character if it falls there.
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def status_fields(proc_root, pid):
    """/proc/<pid>/status as {field: value}, or None once the process has ended or when it may not be read (another
    user's, on a /proc mounted hidepid=1)."""
    try:
        text = read_text(os.path.join(proc_root, str(pid), "status"))
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    fields = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        fields[name] = value.strip()
    return fields


def kib(fields, name):
    value = fields.get(name, "0 kB").split()
    return int(value[0]) * 1024 if value and value[0].isdigit() else 0


def resident(fields):
    return kib(fields, "RssAnon")


def unit_cgroup(proc_root, pid, unit):
    """The cgroup v2 path of pid when it is unit's own, else None."""
    try:
        text = read_text(os.path.join(proc_root, str(pid), "cgroup"))
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("0::"):
            path = line[3:]
            return path if unit and path.rstrip("/").endswith("/" + unit) else None
    return None


def cgroup_number(path):
    try:
        return int(read_text(path).split()[0])
    except (OSError, ValueError, IndexError):
        return None


def descendants(pid, parents):
    """Every pid whose parent chain reaches pid, from {pid: ppid}."""
    children = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    found, todo = [], list(children.get(pid, ()))
    while todo:
        child = todo.pop()
        found.append(child)
        todo.extend(children.get(child, ()))
    return found


def read_linux(pid, unit, proc_root="/proc", cgroup_root="/sys/fs/cgroup"):
    own = status_fields(proc_root, pid)
    if own is None:
        raise OSError(f"{proc_root}/{pid}/status can't be read")
    cgroup = unit_cgroup(proc_root, pid, unit)
    cache = shared = service = peak = None
    if cgroup is not None:
        base = cgroup_root + cgroup
        members = [int(line) for line in read_text(os.path.join(base, "cgroup.procs")).split() if line.isdigit()]
        try:
            stat = dict(line.split()[:2] for line in read_text(os.path.join(base, "memory.stat")).splitlines()
                        if len(line.split()) >= 2)
        except OSError:
            stat = {}
        if stat.get("file", "").isdigit() and stat.get("shmem", "").isdigit():
            shared = int(stat["shmem"])
            cache = int(stat["file"]) - shared
        service = cgroup_number(os.path.join(base, "memory.current"))
        peak = cgroup_number(os.path.join(base, "memory.peak"))
    else:
        parents = {}
        for name in os.listdir(proc_root):
            fields = status_fields(proc_root, name) if name.isdigit() else None
            if fields and fields.get("PPid", "").isdigit():
                parents[int(name)] = int(fields["PPid"])
        members = descendants(pid, parents)
    total = count = 0
    for member in members:
        fields = None if member == pid else status_fields(proc_root, member)
        if fields is not None:
            total += resident(fields)
            count += 1
    return Sample(resident(own), total, count, cache, shared, service, peak)


def ps_table(text):
    """ps -A -o pid=,ppid=,rss= as {pid: (ppid, bytes)}; a line that isn't three numbers is skipped."""
    table = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3 and all(part.isdigit() for part in parts):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]) * 1024)
    return table


def from_table(pid, table):
    found = descendants(pid, {child: parent for child, (parent, _) in table.items()})
    return Sample(table[pid][1], sum(table[child][1] for child in found), len(found), None, None, None, None)


def sample_now(unit):
    pid = os.getpid()
    if os.path.isdir("/proc/self"):
        return read_linux(pid, unit)
    child = proc.popen(["ps", "-A", "-o", "pid=,ppid=,rss="], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True)
    try:
        out, err = child.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        raise
    table = ps_table(out)
    table.pop(child.pid, None)  # ps itself isn't one of the controller's programs
    if pid not in table:
        raise OSError(f"ps didn't list the controller ({child.returncode}: {err.strip()})")
    return from_table(pid, table)


def size(value):
    if value is None:
        return "not available"
    if value >= 1024 * MB:
        return f"{value / (1024 * MB):.1f} GB"
    return f"{round(value / MB)} MB"


class Watch:
    def __init__(self):
        self.last = None
        self.high = {}
        self.failed = False  # the latest read failed: last isn't now

    def observe(self, sample):
        self.last = sample
        self.failed = False
        for name in ("own", "programs", "cache"):
            value = getattr(sample, name)
            if value is not None:
                self.high[name] = max(value, self.high.get(name, value))

    def part(self, name):
        value = getattr(self.last, name)
        return "not available" if value is None else f"{size(value)} (highest {size(self.high[name])})"

    def line(self):
        if self.failed:
            return ("memory: not read now (the last read failed); the highest since the start: the controller "
                    f"{size(self.high.get('own'))}, its programs {size(self.high.get('programs'))}, file cache "
                    f"{size(self.high.get('cache'))}")
        sample = self.last
        count = sample.program_count
        text = (f"memory: the controller {self.part('own')}; its programs {size(sample.programs)} in {count} "
                f"process{'' if count == 1 else 'es'} (highest {size(self.high['programs'])}); file cache "
                f"{self.part('cache')}")
        if sample.shared is not None:
            text += f"; shared memory {size(sample.shared)}"
        if sample.service is not None:
            text += f"; the service {size(sample.service)} in all (peak {size(sample.service_peak)})"
        return text

    def run(self, stopping, log, sample, sample_seconds=SAMPLE_SECONDS, log_seconds=LOG_SECONDS):
        """Sample until stopping is set, logging every log_seconds and once more at the stop. A failed read is
        logged (once until a read works again) and the watch goes on."""
        logged_at = time.monotonic()
        failed = None
        while True:
            stop = stopping.is_set()
            try:
                self.observe(sample())
                failed = None
            except Exception as error:
                self.failed = True
                problem = f"memory: couldn't be read: {type(error).__name__}: {error}"
                if problem != failed:
                    log(problem)
                failed = problem
            if self.last is not None and (stop or time.monotonic() - logged_at >= log_seconds):
                log(self.line())
                logged_at = time.monotonic()
            if stop:
                return
            stopping.wait(sample_seconds)
