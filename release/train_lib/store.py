"""The controller's SQLite store: the train's one record, its events and the owner's approvals.

`train project init` creates it empty, and the controller is its one writer. events is
append-only and keeps each event as its ledger line (event_line), which `train events` prints
byte for byte. Its item, state, wave and event columns are copies of the event's fields, for
lookups. export_state, the retired JSONL export's cursor, stays in the schema unused until a
later version drops it: a rollback to code from before #255 must still find the version it
knows. Later tables come with the phases
that use them, each with a schema version bump and an upgrade of the version before.

Version 2 (Phase 1c, the loop) adds the controller's own bookkeeping, none of it events:

- timers: every wait the loop is in (a hold's end, a hook window's end, a recheck), so a
  restart wakes when the controller before it would have.
- outbox: every message the loop would send, written in the same transaction as the event
  that causes it (cause_event_id). Phase 1d's sender adds delivery state beside it; the
  rows here are the queue. recipient is a session name for a worker, or NULL with audience
  "owner" for the owner.
- deploy_runs: one supervised deploy each (see supervise.py): launching before the spawn,
  running once the launcher's receipt is read, then finished, or ambiguous when a restart
  can't tell whether it started.
- pin_attempts and pin_planners: the pin's journal. The resource's name (the plan's rule)
  before any call that could open it, each step's pid as it starts, and whether it was closed.
- attention: what the owner must hear about (a pin resource that wouldn't close, a deploy
  whose start can't be known). Each row is an owner message too.

Version 3 (R3) adds each outbox row's delivery (state, attempts, Maestro's delivery id and
typed_at, error, the next try), the owner message each attention row became, and meta, which
holds the store's uuid (SCHEMA_V3). The uuid is made once, when the store is created or
upgraded, and never changes: it namespaces the sender's keys to Maestro (sender.outbox_key), so
two stores' row 1 are two messages. meta also keeps which open PR was built on which (#1607, Store.stacks).

Version 4 adds each outbox row's notice kind (notice_kind): what the controller knew the notice
was about when it wrote the row (held_planned, held_problem, wave_failed, pin_failed, merged,
deployed, train_complete, approved, skipped_conflict, deploy_notice, deployed_reconciled), which the sender passes to `maestro notify --to-owner --kind`. NULL for a row
with none, every row from before version 4 included: that row is sent without --kind.

Version 6 (#716) adds each outbox row's dedupe key (dedupe): the facts a notice is about, for a notice that must go once
per those facts. A conflict skip's worker notice is keyed by its PR, head and main SHA (conflict_dedupe), so a retried
skip that's unchanged never tells the worker again. NULL for every other row, and every row from before version 6.

Version 10 (#1105) adds a production write's outbox row's writes: the ids of the writes it tells of, a JSON list. One row
tells of a group, the writes one proposer proposed for one ref that reached one state close together (writes.tell).

Version 12 (#713) adds why_jobs: what `train why` read of each failed job of a run it judged (evidence.py).

Version 13 (#1591) adds what a repo that releases with its own command needs (repo_release.py): repo_requests and repo_state.
"""

import contextlib
import hashlib
import json
import os
import sqlite3
import uuid
from pathlib import Path

# The ledger's validators and line form are imported where they're used, not here: ledger loads the project at import,
# and `train project init` creates a store before any project exists.

SCHEMA_VERSION = 13
KNOWN_VERSIONS = tuple(range(1, SCHEMA_VERSION + 1))
EVENT_KINDS = ("item", "train")

SCHEMA = (
    "CREATE TABLE schema_version (version INTEGER NOT NULL)",
    """CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('item', 'train')),
        item TEXT,
        state TEXT,
        wave INTEGER,
        event TEXT,
        body TEXT NOT NULL
    )""",
    "CREATE INDEX events_item ON events (item)",
    "CREATE INDEX events_state ON events (state)",
    "CREATE INDEX events_wave ON events (wave)",
    "CREATE INDEX events_event ON events (event)",
    """CREATE TRIGGER events_no_update BEFORE UPDATE ON events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END""",
    """CREATE TRIGGER events_no_delete BEFORE DELETE ON events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END""",
    # One row per owner approval of a PR, with the head the owner saw (the approval carries across a
    # push: controller.current_approvals). mark is what the owner API's state showed
    # (approval_mark); an approval imported from the ledger has none, as a ready line never
    # carried it. event_id is the ready event the approval came with, when there is one.
    """CREATE TABLE approvals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item TEXT NOT NULL,
        head TEXT NOT NULL,
        mark TEXT,
        "by" TEXT NOT NULL CHECK ("by" = 'owner'),
        source TEXT NOT NULL,
        ts TEXT NOT NULL,
        event_id INTEGER REFERENCES events (id)
    )""",
    "CREATE INDEX approvals_item_head ON approvals (item, head)",
    # The retired JSONL export's cursor (#255): unused, kept until a schema version drops it, so a
    # rollback to code that still exports finds the version it knows.
    """CREATE TABLE export_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        last_id INTEGER NOT NULL,
        path TEXT,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        device INTEGER,
        inode INTEGER
    )""",
    "INSERT INTO export_state (id, last_id, path, size, sha256, device, inode) VALUES "
    "(1, 0, NULL, 0, 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855', NULL, NULL)",
)

# What version 2 adds to version 1. A new store gets both; a version 1 store is upgraded.
SCHEMA_V2 = (
    """CREATE TABLE timers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        due TEXT NOT NULL,
        reason TEXT,
        wave INTEGER,
        cause_event_id INTEGER REFERENCES events (id),
        created TEXT NOT NULL,
        fired TEXT
    )""",
    "CREATE INDEX timers_open ON timers (fired, due)",
    """CREATE TABLE outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        audience TEXT NOT NULL CHECK (audience IN ('worker', 'owner')),
        recipient TEXT,
        item TEXT,
        text TEXT NOT NULL,
        cause_event_id INTEGER REFERENCES events (id),
        CHECK ((audience = 'worker') = (recipient IS NOT NULL))
    )""",
    """CREATE TABLE deploy_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        wave INTEGER NOT NULL,
        pin_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        sha TEXT NOT NULL,
        argv TEXT NOT NULL,
        log_path TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('launching', 'running', 'finished', 'ambiguous', 'confirmed')),
        pid INTEGER,
        pid_start TEXT,
        release_run_id INTEGER,
        deploy_run_id INTEGER,
        exit_code INTEGER,
        outcome TEXT,
        created TEXT NOT NULL,
        updated TEXT NOT NULL
    )""",
    "CREATE INDEX deploy_runs_state ON deploy_runs (state)",
    """CREATE TABLE pin_attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        wave INTEGER NOT NULL,
        rule TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('open', 'deleted', 'delete-failed')),
        detail TEXT,
        created TEXT NOT NULL,
        updated TEXT NOT NULL
    )""",
    """CREATE TABLE pin_planners (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        attempt_id INTEGER NOT NULL REFERENCES pin_attempts (id),
        repo TEXT NOT NULL,
        pid INTEGER NOT NULL,
        pid_start TEXT,
        started TEXT NOT NULL,
        finished TEXT
    )""",
    """CREATE TABLE attention (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        kind TEXT NOT NULL,
        subject TEXT NOT NULL,
        text TEXT NOT NULL,
        resolved TEXT
    )""",
)


# What version 3 (R3: the sender) adds to version 2: each outbox row's delivery, and the owner
# message each attention row became.
#
# outbox.state is pending (not tried, or waiting for its next try: a hold or an unconfirmed
# delivery waits here, not counted as an attempt), sending (an attempt is out; a restart puts
# it back to pending, and the retry's key is the row's id), sent (delivery_id is Maestro's notify
# id, nN, or its owner queue item, qN, and typed_at when it typed), or failed (the last attempt failed: error says why,
# attempts how many; it's tried again at next_try, or never when next_try is NULL).
#
# Version 3 hasn't shipped, so it was edited in place when `maestro notify` replaced the
# claude -p sender: msg_id became delivery_id, typed_at was added, and send_session, send_pid and
# send_pid_start (the claude child's session and process) went, meta (the store's uuid) came, and
# resent_from: the row a worker row that couldn't be delivered (its session gone) became, a
# re-send to the item's current session or an owner row (sender.Sender.follow_up).
SCHEMA_V3 = (
    "ALTER TABLE outbox ADD COLUMN state TEXT NOT NULL DEFAULT 'pending' "
    "CHECK (state IN ('pending', 'sending', 'sent', 'failed'))",
    "ALTER TABLE outbox ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE outbox ADD COLUMN delivery_id TEXT",
    "ALTER TABLE outbox ADD COLUMN typed_at TEXT",
    "ALTER TABLE outbox ADD COLUMN error TEXT",
    "ALTER TABLE outbox ADD COLUMN next_try TEXT",
    "ALTER TABLE outbox ADD COLUMN sent_at TEXT",
    "ALTER TABLE outbox ADD COLUMN updated TEXT",
    "CREATE INDEX outbox_state ON outbox (state)",
    "ALTER TABLE attention ADD COLUMN outbox_id INTEGER REFERENCES outbox (id)",
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "ALTER TABLE outbox ADD COLUMN resent_from INTEGER REFERENCES outbox (id)",
)
# What version 4 adds to version 3: each outbox row's notice kind (the module's docstring).
SCHEMA_V4 = (
    "ALTER TABLE outbox ADD COLUMN notice_kind TEXT",
)
# What version 5 adds to version 4 (#185): the production write runner's proposals and runs (writes.py has the
# lifecycle). A write is never an event: the events table takes item and train events alone, and `train events`,
# which Maestro reads, stays as it is. The command, the files' contents and the output stay here.
#
# files and bound are JSON lists of {"name", "sha256", "text"}: the sealed files (copied, run from the copy) and the
# bound ones (used in place, checked again before the launch). hash covers command, cwd and both lists' checksums.
# log_path is the launch's log; its receipt, exit status and claim sit beside it, as a deploy's do.
WRITE_STATES = ("proposed", "approved", "launching", "running", "succeeded", "failed", "unknown", "rejected", "expired",
                "withdrawn", "superseded")
SCHEMA_V5 = (
    """CREATE TABLE writes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        state TEXT NOT NULL CHECK (state IN ('proposed', 'approved', 'launching', 'running', 'succeeded', 'failed',
                                             'unknown', 'rejected', 'expired', 'withdrawn', 'superseded')),
        command TEXT NOT NULL,
        cwd TEXT NOT NULL,
        files TEXT NOT NULL,
        bound TEXT NOT NULL,
        why TEXT NOT NULL,
        ref TEXT,
        proposer TEXT NOT NULL,
        proposer_name TEXT,
        hash TEXT NOT NULL,
        replaces INTEGER REFERENCES writes (id),
        proposed_at TEXT NOT NULL,
        approved_at TEXT,
        started_at TEXT,
        ended_at TEXT,
        log_path TEXT,
        pid INTEGER,
        pid_start TEXT,
        exit_code INTEGER,
        output TEXT,
        reason TEXT,
        updated TEXT NOT NULL
    )""",
    "CREATE INDEX writes_state ON writes (state)",
)
# What version 6 adds to version 5 (#716): each outbox row's dedupe key (the module's docstring).
SCHEMA_V6 = (
    "ALTER TABLE outbox ADD COLUMN dedupe TEXT",
    "CREATE INDEX outbox_dedupe ON outbox (dedupe)",
)
SCHEMA_V7 = (
    """CREATE TABLE ride_alongs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        expires TEXT NOT NULL,
        kind TEXT NOT NULL,
        event_id INTEGER UNIQUE REFERENCES events (id),
        write_id INTEGER REFERENCES writes (id),
        details TEXT NOT NULL,
        UNIQUE (write_id, kind),
        CHECK ((event_id IS NULL) <> (write_id IS NULL))
    )""",
    "CREATE INDEX ride_alongs_expires ON ride_alongs (expires)",
)
# What version 8 adds to version 7 (#949): a write's window, UTC times or NULL. It doesn't launch before start_at, and
# expires if it hasn't started by end_at.
SCHEMA_V8 = (
    "ALTER TABLE writes ADD COLUMN start_at TEXT",
    "ALTER TABLE writes ADD COLUMN end_at TEXT",
)
# A pin attempt's kind (#981): the pin's resource, or a pre-merge check's scratch worktree.
SCHEMA_V9 = (
    "ALTER TABLE pin_attempts ADD COLUMN kind TEXT NOT NULL DEFAULT 'pin' CHECK (kind IN ('pin', 'pre-merge'))",
)
# A production write's outbox row names its writes (#1105): a JSON list of write ids, the writes one proposer proposed
# for one ref close together whose notice it is. NULL for every other row, and every row from before version 10.
SCHEMA_V10 = (
    "ALTER TABLE outbox ADD COLUMN writes TEXT",
)
# A production write's series (#1104): a JSON list of {"name", "sha256", "size"}, in the order they run, one command run
# once for each sealed copy. Their text stays in the sealed copies. NULL for a write that runs its command once.
SCHEMA_V11 = (
    "ALTER TABLE writes ADD COLUMN series TEXT",
)
# What `train why` read of each failed job of a run it judged (#713, evidence.py). evidence is JSON, NULL when the log
# wasn't read (problem says why): an unread log is never an empty list of failures.
SCHEMA_V12 = (
    """CREATE TABLE why_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        run_id TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        job_id INTEGER NOT NULL,
        job TEXT NOT NULL,
        conclusion TEXT NOT NULL,
        workflow TEXT,
        started_at TEXT,
        judged_at TEXT NOT NULL,
        log TEXT NOT NULL CHECK (log IN ('read', 'unread')),
        problem TEXT,
        evidence TEXT,
        UNIQUE (repo, run_id, attempt, job_id),
        CHECK ((log = 'read') = (evidence IS NOT NULL))
    )""",
)
# A repo that releases with its own command (#1591, repo_release.py).
#
# repo_requests is each merge and deploy Maestro means to send, saved before it goes. sha is the PR's head, or the commit
# to deploy. request is a deploy's own id. "by" is who asked: captain (the controller, for an approval), maestro (Trakker)
# or owner. seen is the failure or deploy the repo's status showed when it was asked, so an old one isn't taken for its
# result. state: new (not sent), sending (sent, no answer yet), sent (accepted), refused, stopping (stop is being sent),
# stopped, done, or dropped (never to be sent). Rows stay: the limit on Trakker's retries counts them.
#
# repo_state is one row a repo: its last good status answer and when it came, the deploy hold Maestro wants (NULL: it takes
# the repo's own), and when someone pressed Hold or Release, until the repo confirms it.
SCHEMA_V13 = (
    """CREATE TABLE repo_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        command TEXT NOT NULL CHECK (command IN ('merge', 'deploy')),
        pr INTEGER,
        sha TEXT NOT NULL,
        request TEXT,
        retry INTEGER NOT NULL DEFAULT 0,
        "by" TEXT NOT NULL CHECK ("by" IN ('captain', 'maestro', 'owner')),
        seen TEXT,
        state TEXT NOT NULL CHECK (state IN ('new', 'sending', 'sent', 'refused', 'stopping', 'stopped', 'done',
                                             'dropped')),
        reason TEXT,
        created TEXT NOT NULL,
        updated TEXT NOT NULL,
        CHECK ((command = 'merge') = (pr IS NOT NULL)),
        CHECK ((command = 'deploy') = (request IS NOT NULL))
    )""",
    "CREATE INDEX repo_requests_repo ON repo_requests (repo, command, pr)",
    """CREATE TABLE repo_state (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL UNIQUE,
        answer TEXT,
        answered_at TEXT,
        hold INTEGER,
        hold_pressed TEXT
    )""",
)
STORE_UUID = "store_uuid"
STACK_KEY = "stack:"  # and a PR: what it was built on (Store.stacks)
STEPS = (SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V8, SCHEMA_V9, SCHEMA_V10, SCHEMA_V11,
         SCHEMA_V12, SCHEMA_V13)
# {version: what a store of that version lacks}
UPGRADES = {version: sum(STEPS[version - 1:], ()) for version in range(1, SCHEMA_VERSION)}


class StoreError(Exception):
    """The store can't be used, or refused a write. Nothing was written."""


def stored_event_problem(event):
    """Why an event can't go into the store, or None: today's ledger validators, and only
    the kinds today's reader folds."""
    if not isinstance(event, dict):
        return "an event must be an object"
    kind = event.get("kind")
    if kind not in EVENT_KINDS:
        return f"kind must be one of {', '.join(EVENT_KINDS)}"
    from .ledger import event_problem, train_event_problem
    return event_problem(event) if kind == "item" else train_event_problem(event)


def event_columns(event):
    """The indexed copies of an event's fields: (item, state, wave, event name)."""
    item = event.get("item") if isinstance(event.get("item"), str) else None
    state = event.get("state") if event["kind"] == "item" else None
    wave = event.get("wave") if event["kind"] == "train" and isinstance(event.get("wave"), int) else None
    name = event.get("event") if event["kind"] == "train" else None
    return item, state, wave, name


def file_identity(path):
    """(device, inode) of the file at path, or None when there's none."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


class Store:
    """One connection to the store. Writes go through append, inside a transaction."""

    def __init__(self, path, check_same_thread=True):
        """check_same_thread=False lets one connection serve several threads; the caller then
        serializes every use of it, as the controller does under its lock."""
        self.path = path
        if path != ":memory:":
            directory = os.path.dirname(os.path.abspath(path))
            os.makedirs(directory, exist_ok=True)
        try:
            # Autocommit: every transaction here is an explicit BEGIN IMMEDIATE ... COMMIT.
            self.conn = sqlite3.connect(path, isolation_level=None, timeout=30,
                                        check_same_thread=check_same_thread)
        except sqlite3.Error as error:
            raise StoreError(f"can't open {path}: {error}") from error
        # The file this connection writes to, so a write can tell it was removed or replaced.
        self.file_id = None if path == ":memory:" else file_identity(path)
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=FULL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self._check_schema()
        except (sqlite3.Error, StoreError) as error:
            self.conn.close()
            if isinstance(error, StoreError):
                raise
            raise StoreError(f"can't open {path}: {error}") from error

    def _tables(self):
        tables = {row[0] for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        tables.discard("sqlite_sequence")
        return tables

    def _check_schema(self):
        with self.transaction():
            # Read inside the write transaction, so two connections opening a new file don't
            # both create the schema.
            tables = self._tables()
            if not tables:
                for statement in SCHEMA + UPGRADES[1]:
                    self.conn.execute(statement)
                self.conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
                self._keep_uuid()
                return
            if "schema_version" not in tables:
                raise StoreError(f"{self.path} is not a train store: it has no schema_version table")
            versions = [row[0] for row in self.conn.execute("SELECT version FROM schema_version")]
            if len(versions) != 1 or versions[0] not in KNOWN_VERSIONS:
                raise StoreError(f"{self.path} has schema version {versions}, and this train knows only "
                                 f"{list(KNOWN_VERSIONS)}")
            if versions[0] in UPGRADES:
                # Phase 1a's store, as train import made it, or 1c's: add what the loop and the
                # sender keep.
                for statement in UPGRADES[versions[0]]:
                    self.conn.execute(statement)
                self.conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
            self._keep_uuid()

    def _keep_uuid(self):
        """The store's uuid (self.uuid), made here the first time and kept in meta from then on."""
        self.conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (STORE_UUID, str(uuid.uuid4())))
        self.uuid = self.conn.execute("SELECT value FROM meta WHERE key = ?", (STORE_UUID,)).fetchone()[0]

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @contextlib.contextmanager
    def transaction(self):
        """One write transaction. It commits when the block ends and rolls back on any
        exception. Inside another, it joins it: the outer one decides."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        if self.file_id is not None and file_identity(self.path) != self.file_id:
            # Removed (a refused import cleaning up the store it made) or replaced since this
            # connection opened it: a write now would go to a file no one will read.
            self.conn.execute("ROLLBACK")
            raise StoreError(f"{self.path} was removed or replaced after it was opened; nothing was written")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def append(self, events):
        """Validate every event with today's validators, then insert them in order, in one
        transaction. Returns their ids. Refuses with StoreError, writing none, when any is bad."""
        from .ledger import event_line
        events = list(events)
        for position, event in enumerate(events):
            problem = stored_event_problem(event)
            if problem:
                raise StoreError(f"event {position + 1} of {len(events)}: {problem}")
        ids = []
        with self.transaction():
            for event in events:
                item, state, wave, name = event_columns(event)
                cursor = self.conn.execute(
                    "INSERT INTO events (ts, kind, item, state, wave, event, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (event["ts"], event["kind"], item, state, wave, name, event_line(event)))
                ids.append(cursor.lastrowid)
        return ids

    def stacks(self):
        """{PR: {a lower PR: its last head seen in the PR's branch}} (#1607), one meta row for each PR."""
        rows = self.conn.execute("SELECT key, value FROM meta WHERE key LIKE ?", (STACK_KEY + "%",))
        return {key[len(STACK_KEY):]: json.loads(value) for key, value in rows}

    def save_stack(self, key, lowers):
        """Replace key's row, or remove it when lowers is empty."""
        with self.transaction():
            self.conn.execute("DELETE FROM meta WHERE key = ?", (STACK_KEY + key,))
            if lowers:
                self.conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (STACK_KEY + key, json.dumps(lowers)))

    def last_event_id(self):
        """The newest event's id, or 0 with none."""
        return self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]

    def event_hash(self, event_id):
        """SHA-256 hex digest of event_id's stored body, or None when absent."""
        if not event_id:
            return None
        row = self.conn.execute("SELECT body FROM events WHERE id = ?", (event_id,)).fetchone()
        return hashlib.sha256(row[0].encode("utf-8")).hexdigest() if row is not None else None

    def event_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    def event_lines(self, after=0):
        """[(id, ledger line)] for every event with an id over after, in id order."""
        return list(self.conn.execute("SELECT id, body FROM events WHERE id > ? ORDER BY id", (after,)))

    def committed_lines(self):
        """One WAL snapshot for a socket reader, independent of the writer's connection and transaction."""
        uri = Path(self.path).absolute().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as reader:
            if file_identity(self.path) != self.file_id:
                raise StoreError(f"{self.path} was removed or replaced after it was opened")
            # One result row avoids reacquiring the GIL for every event while
            # holding events_lock. Aggregate the stored text, preserving its bytes.
            lines, = reader.execute("""
                SELECT json_group_array(body) FROM (SELECT body FROM events WHERE id > 0 ORDER BY id)
            """).fetchone()
            return json.loads(lines)

    def events(self, after=0):
        """[(id, event)] for every event with an id over after, in id order."""
        return [(event_id, json.loads(body)) for event_id, body in self.event_lines(after)]

    def add_approval(self, item, head, by, source, ts, mark=None, event_id=None):
        with self.transaction():
            cursor = self.conn.execute(
                'INSERT INTO approvals (item, head, mark, "by", source, ts, event_id) VALUES (?, ?, ?, ?, ?, ?, ?)',
                (item, head, mark, by, source, ts, event_id))
        return cursor.lastrowid

    def approvals(self):
        rows = self.conn.execute('SELECT id, item, head, mark, "by", source, ts, event_id FROM approvals ORDER BY id')
        names = ("id", "item", "head", "mark", "by", "source", "ts", "event_id")
        return [dict(zip(names, row)) for row in rows]

    @classmethod
    def memory_copy(cls, path):
        """A store in memory holding a copy of the one at path, opened read-only: the dry run's.
        Nothing written to the copy reaches the file, and a version 1 file is upgraded in the
        copy only."""
        if not os.path.isfile(path):
            raise StoreError(f"{path} is not a store")
        try:
            source = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True, timeout=30)
        except sqlite3.Error as error:
            raise StoreError(f"can't open {path}: {error}") from error
        store = cls.__new__(cls)
        store.path = ":memory:"
        store.file_id = None
        try:
            store.conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            source.backup(store.conn)
            store.conn.execute("PRAGMA foreign_keys=ON")
            store._check_schema()
        except sqlite3.Error as error:
            raise StoreError(f"can't copy {path}: {error}") from error
        finally:
            source.close()
        return store

    def backup_to(self, path):
        """Copy the store to path with SQLite's online backup API, check the copy with PRAGMA
        integrity_check, and make it durable. Raises StoreError, leaving nothing at path."""
        try:
            target = sqlite3.connect(path)
            try:
                self.conn.backup(target)
                rows = [row[0] for row in target.execute("PRAGMA integrity_check").fetchall()]
            finally:
                target.close()
            if rows != ["ok"]:
                raise StoreError(f"the backup failed PRAGMA integrity_check: {'; '.join(map(str, rows[:3]))}")
            os.chmod(path, 0o600)
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except (sqlite3.Error, OSError, StoreError) as error:
            try:
                os.unlink(path)
            except OSError:
                pass
            if isinstance(error, StoreError):
                raise
            raise StoreError(f"can't back up to {path}: {error}") from error

    def rows(self, table, where="", params=(), limit=-1):
        """Every row of one of the loop's tables, or the first limit, as dicts, in id order."""
        cursor = self.conn.execute(f"SELECT * FROM {table} {where} ORDER BY id LIMIT ?", (*params, limit))
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor]

    def insert(self, table, **fields):
        """One row into one of the loop's tables. Returns its id. Joins an open transaction."""
        names = ", ".join(f'"{name}"' for name in fields)
        marks = ", ".join("?" for _ in fields)
        with self.transaction():
            cursor = self.conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(fields.values()))
        return cursor.lastrowid

    def update(self, table, row_id, **fields):
        sets = ", ".join(f'"{name}" = ?' for name in fields)
        with self.transaction():
            self.conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*fields.values(), row_id))

    def add_outbox(self, audience, text, recipient=None, item=None, cause_event_id=None, ts=None, resent_from=None,
                   notice_kind=None, dedupe=None, writes=None, next_try=None):
        """writes: a production write's row's write ids (#1105); next_try: when it first goes, if not now."""
        from .common import now_utc
        return self.insert("outbox", ts=ts or now_utc(), audience=audience, recipient=recipient, item=item,
                           text=text, cause_event_id=cause_event_id, updated=ts or now_utc(), resent_from=resent_from,
                           notice_kind=notice_kind, dedupe=dedupe, next_try=next_try,
                           writes=None if writes is None else json.dumps(list(writes)))

    def add_attention(self, kind, subject, text, ts=None, notice_kind=None, *, cause_event_id=None, outbox_id=None):
        """An attention row and the owner message it becomes (Maestro's queue, through the
        sender), in one transaction. Returns the attention row's id. The text carries no header:
        Maestro adds its own. notice_kind is the message's notice kind, when it has one. outbox_id: the
        owner message already sent with the event that caused it (#981), so no second one."""
        from .common import now_utc
        ts = ts or now_utc()
        with self.transaction():
            if outbox_id is None:
                outbox_id = self.add_outbox("owner", text, ts=ts, notice_kind=notice_kind,
                                            cause_event_id=cause_event_id)
            return self.insert("attention", ts=ts, kind=kind, subject=subject, text=text, outbox_id=outbox_id)

    def save_why(self, record, ts=None):
        """Keep one judged attempt (why.why_record's shape, checked by evidence.record_problem), a row a job, in one
        transaction. A job kept before is replaced, never doubled, and an unread log never replaces one that was read:
        GitHub drops a log long before anyone stops asking about its run."""
        from .common import now_utc
        with self.transaction():
            for job in record["jobs"]:
                evidence = None if job["evidence"] is None else json.dumps(job["evidence"], ensure_ascii=False)
                self.conn.execute(
                    """INSERT INTO why_jobs (repo, run_id, attempt, job_id, job, conclusion, workflow, started_at,
                                             judged_at, log, problem, evidence)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT (repo, run_id, attempt, job_id) DO UPDATE SET
                           job = excluded.job, conclusion = excluded.conclusion, workflow = excluded.workflow,
                           started_at = excluded.started_at, judged_at = excluded.judged_at, log = excluded.log,
                           problem = excluded.problem, evidence = excluded.evidence
                       WHERE excluded.log = 'read' OR why_jobs.log = 'unread'""",
                    (record["repo"], record["run"], record["attempt"], job["id"], job["name"], job["conclusion"],
                     record["workflow"], record["started_at"], ts or now_utc(), job["log"], job["problem"], evidence))
