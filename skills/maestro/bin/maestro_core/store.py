"""Per-project SQLite generation observer and bounded generation-keyed cache."""
from collections import OrderedDict
import contextlib
import json
import os
import queue
import sqlite3
import threading
import time
import urllib.parse

DEFAULT_MAX_ENTRIES = 64
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
OBSERVER_WAIT_SECONDS = 5.0


def _remaining(deadline, limit=None):
    if deadline is None:
        return limit
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("store deadline")
    return left if limit is None else min(left, limit)


class StoreObserver:
    """Dedicated read-only SQLite observer on one owning thread per project.

    Compares PRAGMA data_version only on that same connection, outside any long
    read transaction, and checks (dev, ino), store UUID, schema version and
    oldest_reader floor. Missing, unreadable or incompatible stores return None
    so they never produce a positive cache hit.
    """

    def __init__(self, project, *, track=None):
        self.project = project
        self._track = track
        self._gen_lock = threading.Lock()
        self._generation = 0
        self._requests = queue.Queue()
        self._thread = None
        self._closed = False
        self._conn = None
        self._path = None
        self._file_id = None
        self._last_state = None

    def _ensure_started(self):
        with self._gen_lock:
            if self._closed:
                raise RuntimeError("store observer closed")
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name=f"store-observer-{self.project}", daemon=True
                )
                self._thread.start()

    def _bump(self):
        with self._gen_lock:
            self._generation += 1
            return self._generation

    def current_generation(self):
        with self._gen_lock:
            return self._generation

    def invalidate(self):
        """Local commit or explicit invalidation: bump generation monotonically."""
        return self._bump()

    def sample(self, store_path, queue_path, *, store_version, deadline=None):
        """Return current monotonic generation, or None if store is missing/unreadable/incompatible."""
        _remaining(deadline)
        self._ensure_started()
        done = threading.Event()
        result = []
        self._requests.put(("sample", (store_path, queue_path, store_version, deadline), done, result))
        wait = _remaining(deadline)
        if not done.wait(timeout=wait):
            raise TimeoutError("store observer deadline")
        value, error = result[0]
        if error is not None:
            raise error
        return value

    def close(self):
        with self._gen_lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        if thread is not None:
            done = threading.Event()
            self._requests.put(("close", None, done, []))
            done.wait(timeout=2.0)
            thread.join(timeout=2.0)

    def _close_conn(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None
        self._path = None
        self._file_id = None
        self._last_state = None

    def _run(self):
        while True:
            op, args, done, result = self._requests.get()
            if op == "close":
                self._close_conn()
                done.set()
                return
            deadline = args[3]
            tracker = self._track(deadline) if (self._track is not None and deadline is not None) else contextlib.nullcontext()
            try:
                with tracker:
                    gen = self._sample_on_owner(*args)
                result.append((gen, None))
            except Exception as error:
                result.append((None, error))
            finally:
                done.set()

    def _sample_on_owner(self, store_path, queue_path, store_version, deadline):
        _remaining(deadline)
        try:
            st = os.stat(store_path)
            file_id = (st.st_dev, st.st_ino)
        except OSError:
            if self._conn is not None or self.current_generation() == 0:
                self._close_conn()
                self._bump()
            return None

        reopened = False
        if self._conn is None or store_path != self._path or file_id != self._file_id:
            self._close_conn()
            wait = _remaining(deadline, OBSERVER_WAIT_SECONDS)
            try:
                self._conn = sqlite3.connect(
                    f"file:{urllib.parse.quote(store_path)}?mode=ro",
                    uri=True,
                    isolation_level=None,
                    timeout=wait,
                )
            except sqlite3.Error:
                self._bump()
                return None
            self._path = store_path
            self._file_id = file_id
            self._last_state = None
            self._bump()
            reopened = True

        conn = self._conn
        try:
            wait = _remaining(deadline, OBSERVER_WAIT_SECONDS)
            conn.execute(f"PRAGMA busy_timeout={int(wait * 1000)}")
            if deadline is not None:
                conn.set_progress_handler(lambda: time.monotonic() >= deadline, 10000)
            else:
                conn.set_progress_handler(None, 0)
            conn.execute("BEGIN")
            try:
                has_meta = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
                ).fetchone()
                if has_meta is None:
                    raise sqlite3.DatabaseError("no meta table")
                meta = {k: v for k, v in conn.execute("SELECT key, value FROM meta")}
                version = int(meta["version"])
                oldest_reader = int(meta["oldest_reader"])
                int(meta["oldest_writer"])
                if oldest_reader > store_version:
                    self._close_conn()
                    self._bump()
                    return None
                if meta.get("queue") != "store" and queue_path and os.path.lexists(queue_path):
                    return None
                data_version = conn.execute("PRAGMA data_version").fetchone()[0]
                schema_version = conn.execute("PRAGMA schema_version").fetchone()[0]
                state = (meta.get("uuid"), version, data_version, schema_version)
            finally:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                try:
                    conn.set_progress_handler(None, 0)
                except sqlite3.Error:
                    pass
        except TimeoutError:
            raise
        except (sqlite3.Error, KeyError, TypeError, ValueError):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("store observer deadline")
            self._close_conn()
            self._bump()
            return None

        if reopened or self._last_state is None:
            self._last_state = state
        elif state != self._last_state:
            self._last_state = state
            self._bump()
        return self.current_generation()


class _Flight:
    __slots__ = ("done", "status", "value", "error")

    def __init__(self):
        self.done = threading.Event()
        self.status = None
        self.value = None
        self.error = None


class GenerationCache:
    """Bounded LRU cache keyed by (project, generation, op, args, config, scope).

    Coalesces concurrent identical misses per generation, discards superseded
    in-flight fills, never caches negative/failed results, and tracks clean
    counters without personal labels.
    """

    def __init__(self, project, *, max_entries=DEFAULT_MAX_ENTRIES, max_bytes=DEFAULT_MAX_BYTES, track=None):
        self.project = project
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._observer = StoreObserver(project, track=track)
        self._lock = threading.Lock()
        self._entries = OrderedDict()
        self._inflight = {}
        self._bytes = 0
        self._last_gen = None
        self._hits = 0
        self._misses = 0
        self._coalesced = 0
        self._invalidations = 0
        self._evictions = 0

    def invalidate(self):
        gen = self._observer.invalidate()
        with self._lock:
            self._invalidations += 1
            self._entries.clear()
            self._bytes = 0
            self._last_gen = gen
        return gen

    def close(self):
        self._observer.close()

    def metrics(self):
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "coalesced": self._coalesced,
                "invalidations": self._invalidations,
                "evictions": self._evictions,
                "bytes": self._bytes,
                "entries": len(self._entries),
            }

    def get_or_load(
        self,
        store_path,
        queue_path,
        operation,
        normalized_args,
        config_key,
        visibility_scope,
        loader,
        *,
        store_version=37,
        deadline=None,
        submit=None,
        flight_scope=None,
        max_retries=3,
    ):
        for _ in range(max_retries):
            _remaining(deadline)
            gen = self._observer.sample(store_path, queue_path, store_version=store_version, deadline=deadline)
            if gen is None:
                with self._lock:
                    self._entries.clear()
                    self._bytes = 0
                    self._last_gen = None
                return submit(loader, deadline) if submit else loader()

            key = (self.project, gen, operation, normalized_args, config_key, visibility_scope)
            flight_key = (key, flight_scope)
            with self._lock:
                if self._last_gen != gen:
                    self._entries.clear()
                    self._bytes = 0
                    self._last_gen = gen
                cached = self._entries.get(key)
                if cached is not None:
                    self._entries.move_to_end(key)
                    self._hits += 1
                    return cached[0]
                flight = self._inflight.get(flight_key)
                if flight is not None:
                    self._coalesced += 1
                    is_leader = False
                else:
                    self._misses += 1
                    flight = _Flight()
                    self._inflight[flight_key] = flight
                    is_leader = True

            if not is_leader:
                wait = _remaining(deadline)
                if not flight.done.wait(timeout=wait):
                    raise TimeoutError("cache waiter deadline")
                if flight.status == "ok":
                    gen_now = self._observer.sample(
                        store_path, queue_path, store_version=store_version, deadline=deadline
                    )
                    if gen_now == gen and self._observer.current_generation() == gen:
                        return flight.value
                    continue
                if flight.status == "superseded":
                    continue
                raise flight.error

            val, err = None, None
            try:
                val = submit(loader, deadline) if submit else loader()
            except BaseException as exc:
                err = exc

            gen_after = None
            if not isinstance(err, TimeoutError):
                try:
                    gen_after = self._observer.sample(
                        store_path, queue_path, store_version=store_version, deadline=deadline
                    )
                except TimeoutError as exc:
                    err = err or exc

            with self._lock:
                self._inflight.pop(flight_key, None)
                current = self._observer.current_generation()
                unchanged = gen_after == gen and current == gen and self._last_gen == gen
                if not unchanged:
                    flight.status = "superseded"
                    flight.done.set()
                    if isinstance(err, TimeoutError):
                        raise err
                    continue
                if err is not None:
                    flight.status = "error"
                    flight.error = err
                    flight.done.set()
                    raise err
                if val is not None:
                    size = len(json.dumps(val, separators=(",", ":"), default=str).encode("utf-8"))
                    if size <= self.max_bytes:
                        prev = self._entries.get(key)
                        if prev is not None:
                            self._bytes -= prev[1]
                        self._entries[key] = (val, size)
                        self._entries.move_to_end(key)
                        self._bytes += size
                        while len(self._entries) > self.max_entries or self._bytes > self.max_bytes:
                            _, (_, dropped) = self._entries.popitem(last=False)
                            self._bytes -= dropped
                            self._evictions += 1
                flight.status = "ok"
                flight.value = val
                flight.done.set()
                return val

        raise TimeoutError("cache generation changed during read")
