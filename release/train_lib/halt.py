"""Halt on a damaged record (the controller design's "Stops loudly on a damaged record").

The controller halts when it finds any of these (check_store):

- `PRAGMA integrity_check` fails (at the start, and every INTEGRITY_SECONDS);
- the store's schema version isn't the one this train knows (or the store won't open at all);
- a row fails validation: an events row whose body isn't a valid event, or whose columns don't
  match its body;
- wave events contradict each other (importer.contradictions: a wave event with no `merge
  started` for its wave, a deploy or a captain's deployed with no pin, two open waves).

Halted means (Controller.halt):

- Release state is frozen. The store is closed and nothing writes it: every merge, pin, deploy,
  approve, request, abandon, override, Deploy now, Confirm and worker note is refused, naming
  the record (refusal). The owner API's writes answer 409 with it.
- Nothing is read either: the damaged store isn't trusted, and there's no other copy. Every
  read of the record refuses with the halt (`train events` exits HALTED_EXIT, `train board`
  and `train facts` exit as with no controller), and the owner API's state is the halt and its
  problems, with no items and no wave.
- Supervision goes on outside the database. A deploy that was running is still watched (its
  run ids, its exit status, the log), and what it does is written to the halt journal: one
  fsynced JSON file per event in <store dir>/halt/ (Journal).
- health.json beside the store says it (state, reason, record, since, the runs watched), and
  the owner gets one notice through the sender's send_direct (maestro notify --to-owner
  --attention, keyed by the project, the store's uuid and the halt's time: sender.halt_key),
  its text built from the halt alone (notice_text): nothing reads the damaged store to say it.
  The uuid is the one health.json saved for this halt, if it's a restart into it; else it comes
  from the store before it closes, else read-only from the file, else from health.json, else
  from the store's path (halt_store_uuid), and health.json keeps it.
- Nothing repairs itself, and it doesn't exit. The halt is sticky: health.json carries it over
  a restart, even once the store checks out again. A person repairs or restores the store,
  stops the controller, runs `train halt replay` (the journal into the store, each deploy entry
  checked against GitHub) and then `train halt clear`.
- A pin in flight is still closed at a stop, and its close is journaled (pin-closed). The
  replay settles the store's attempt from it (replay_pin_closed): deleted only when the delete
  succeeded with nothing of it still running; otherwise it stays open, for the next start to
  wait and delete again.
"""

import fcntl
import hashlib
import json
import os
import sqlite3
import sys
import time

from .common import PROJECT, now_utc, write_json_atomic
from .store import SCHEMA_VERSION, STORE_UUID, Store, StoreError, event_columns, stored_event_problem
from .supervise import OPEN_STATES

HEALTH_FILE = "health.json"
HALT_DIR = "halt"
REPLAYED_DIR = "replayed"
INTEGRITY_SECONDS = 3600
NOTICE_BACKOFF_SECONDS = (30, 120, 600, 1800, 3600)
DEPLOY_KINDS = ("watching", "run-ids", "exit", "gone")
PIN_KINDS = ("pin-closed",)


def health_path(db):
    return os.path.join(os.path.dirname(os.path.abspath(db)), HEALTH_FILE)


def halt_dir(db):
    return os.path.join(os.path.dirname(os.path.abspath(db)), HALT_DIR)


def read_health(db):
    try:
        with open(health_path(db), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_health(db, data):
    write_json_atomic(health_path(db), data)
    fsync_dir(os.path.dirname(health_path(db)))


def fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def refusal(halted):
    return (f"the release train is halted: {halted['reason']} (the record: {halted['record']}), since "
            f"{halted['since']}. Nothing is recorded until a person repairs the store, then runs train halt "
            "replay and train halt clear.")


def notice_text(halted, journal_dir):
    """The owner's notice, from the halt alone. No header: Maestro adds its own."""
    return (f"The {PROJECT.name} release controller HALTED at {halted['since']}: "
            f"{halted['reason']}. The record: {halted['record']}. Every release write is refused (merge, pin, deploy, "
            f"approve, request, abandon). A running deploy is still watched, into {journal_dir}. Nothing repairs "
            "itself: repair or restore the store, stop the controller, run train halt replay, then train halt clear.")


# --- the checks --------------------------------------------------------------------------

def integrity_problem(conn):
    """(reason, record) when PRAGMA integrity_check fails, else None."""
    try:
        rows = [row[0] for row in conn.execute("PRAGMA integrity_check").fetchall()]
    except sqlite3.DatabaseError as error:
        return "PRAGMA integrity_check couldn't run", str(error)
    if rows != ["ok"]:
        return "the store failed PRAGMA integrity_check", "; ".join(str(row) for row in rows[:3])
    return None


def schema_problem(conn):
    try:
        versions = [row[0] for row in conn.execute("SELECT version FROM schema_version")]
    except sqlite3.DatabaseError as error:
        return "the store's schema version can't be read", str(error)
    if versions != [SCHEMA_VERSION]:
        return f"the store's schema version is {versions}, and this train knows only {SCHEMA_VERSION}", "schema_version"
    return None


def row_problem(conn):
    """The first events row that fails validation, as (reason, record), or None; and the events."""
    numbered = []
    try:
        rows = conn.execute("SELECT id, ts, kind, item, state, wave, event, body FROM events ORDER BY id").fetchall()
    except sqlite3.DatabaseError as error:
        return ("the store's events can't be read", str(error)), None
    for row_id, ts, kind, item, state, wave, name, body in rows:
        record = f"events row {row_id}"
        try:
            event = json.loads(body)
        except (TypeError, ValueError):
            return ("an events row's body isn't JSON", record), None
        if not isinstance(event, dict) or event.get("kind") != kind or event.get("ts") != ts:
            return ("an events row's kind or time doesn't match its body", record), None
        problem = stored_event_problem(event)
        if problem:
            return (f"an events row fails validation: {problem}", record), None
        if event_columns(event) != (item, state, wave, name):
            return ("an events row's columns don't match its body", record), None
        numbered.append((row_id, event))
    return None, numbered


def check_store(store, integrity=True):
    """(reason, record) for the first damage found in an open store, or None."""
    from .importer import contradictions
    conn = store.conn
    if integrity:
        found = integrity_problem(conn)
        if found:
            return found
    found = schema_problem(conn)
    if found:
        return found
    found, numbered = row_problem(conn)
    if found:
        return found
    clashes = contradictions(numbered)
    if clashes:
        row_id, why = clashes[0]
        return f"wave events contradict each other: {why}", f"events row {row_id}"
    return None


def open_pins(conn):
    """{attempt id: attempt} for each pin attempt whose resource may still be open, with its
    unfinished steps' labels and processes ({"repo", "pid", "pid_start"}): what a stop while halted closes. Read from
    an sqlite3 connection, the store's own or a read-only one."""
    def rows(statement, params=()):
        cursor = conn.execute(statement, params)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor]
    pins = {}
    for attempt in rows("SELECT * FROM pin_attempts WHERE state IN ('open', 'delete-failed') ORDER BY id"):
        planners = rows("SELECT repo, pid, pid_start FROM pin_planners WHERE attempt_id = ? AND finished IS NULL"
                        " ORDER BY id", (attempt["id"],))
        pins[attempt["id"]] = {"id": attempt["id"], "wave": attempt["wave"], "rule": attempt["rule"],
                               "state": attempt["state"], "kind": attempt.get("kind") or "pin",
                               "planners": planners}
    return pins


def open_pins_readonly(db):
    """open_pins from the store read-only, or {} when it can't be read."""
    try:
        conn = sqlite3.connect(f"file:{os.path.abspath(db)}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return {}
    try:
        return open_pins(conn)
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def store_uuid_readonly(db):
    """The store's uuid (store.STORE_UUID in meta), read-only, or None when it can't be read."""
    try:
        conn = sqlite3.connect(f"file:{os.path.abspath(db)}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (STORE_UUID,)).fetchone()
        return row[0] if row and isinstance(row[0], str) and row[0] else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def halt_store_uuid(db, known=None, previous=None):
    """The store's uuid for a halt's notice key. A halt health.json already records (a restart
    into the same halt) keeps the uuid it saved, ahead of anything else: a store restored since
    has its own uuid, and a new key would let Maestro queue the notice twice. Else the open
    store's, else the file's read-only, else the last health.json's, else one derived from the
    store's real path."""
    saved = previous.get("store_uuid") if isinstance(previous, dict) else None
    saved = saved if isinstance(saved, str) and saved else None
    if saved and previous.get("state") == "halted":
        return saved
    found = known or store_uuid_readonly(db) or saved
    if not found:
        found = "path-" + hashlib.sha256(os.path.realpath(db).encode("utf-8")).hexdigest()[:32]
    return found


def open_runs_readonly(db):
    """The deploy_runs rows a halted controller still watches, read from the store read-only, or
    [] when it can't be read."""
    try:
        conn = sqlite3.connect(f"file:{os.path.abspath(db)}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return []
    try:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(f"SELECT * FROM deploy_runs {watched_runs_where()} ORDER BY id")]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def open_writes(conn):
    """The production writes (#185) a halt watches: each launching or running, with its launch's log, as
    [{"id", "log_path", "pid", "pid_start"}]. A store from before the writes table has none."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'writes'").fetchone():
        return []
    rows = conn.execute("SELECT id, log_path, pid, pid_start FROM writes WHERE state IN ('launching', 'running') "
                        "AND log_path IS NOT NULL ORDER BY id").fetchall()
    return [{"id": row[0], "log_path": row[1], "pid": row[2], "pid_start": row[3]} for row in rows]


def open_writes_readonly(db):
    """open_writes from the store read-only, or [] when it can't be read."""
    try:
        conn = sqlite3.connect(f"file:{os.path.abspath(db)}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return []
    try:
        return open_writes(conn)
    except sqlite3.Error:
        return []
    finally:
        conn.close()


# The deploy_runs a halt keeps watching: every open one (supervise.OPEN_STATES). An ambiguous one
# is among them, since a slow launch can turn ambiguous before its receipt lands, and its
# receipt, run ids and exit status must still reach the journal.
WATCHED_STATES = OPEN_STATES


def watched_runs_where():
    return "WHERE state IN (" + ", ".join(f"'{state}'" for state in WATCHED_STATES) + ")"


# --- the journal -------------------------------------------------------------------------

class Journal:
    """<store dir>/halt/: one JSON file per event, written and fsynced (the file and the
    directory) before it counts."""

    def __init__(self, db):
        self.dir = halt_dir(db)
        self.sequence = len(self.entries())

    def write(self, kind, **fields):
        os.makedirs(self.dir, exist_ok=True)
        self.sequence += 1
        entry = {"kind": kind, "ts": now_utc(), **fields}
        name = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{self.sequence:06d}-{kind}.json"
        path = os.path.join(self.dir, name)
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(path + ".tmp", path)
        fsync_dir(self.dir)
        return path

    def entries(self):
        """[(path, entry)] not yet replayed, in the order written."""
        try:
            names = sorted(name for name in os.listdir(self.dir) if name.endswith(".json"))
        except OSError:
            return []
        found = []
        for name in names:
            path = os.path.join(self.dir, name)
            try:
                with open(path, encoding="utf-8") as handle:
                    found.append((path, json.load(handle)))
            except (OSError, ValueError):
                found.append((path, {"kind": "unreadable"}))
        return found


# --- train halt replay / clear -------------------------------------------------------------

def take_controller_lock(db):
    """The controller's lock, so nothing else writes the store meanwhile. Raises StoreError."""
    from .controller import LOCK_SUFFIX
    fd = os.open(db + LOCK_SUFFIX, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise StoreError(f"a controller holds {db}: stop it first (launchctl bootout, or systemctl --user stop), then run this again")
    return fd


def open_checked(db):
    """The store, opened and checked: a person has repaired or restored it. Raises StoreError."""
    if not os.path.isfile(db):
        raise StoreError(f"{db} is not a store")
    store = Store(db)
    problem = check_store(store)
    if problem:
        store.close()
        raise StoreError(f"the store is still damaged: {problem[0]} (the record: {problem[1]})")
    return store


def github_check(gh, entry):
    """Why GitHub contradicts or can't confirm one journal entry, or None."""
    from .deploy import read_production, read_run
    repo = entry.get("repo")
    for field in ("release_run_id", "deploy_run_id"):
        run_id = entry.get(field)
        if run_id is None:
            continue
        run = read_run(gh, repo, run_id)
        if run is None:
            return f"GitHub has no run {run_id} in {repo} (or it couldn't be read)"
        if str(run.get("id")) != str(run_id):
            return f"GitHub answered run {run.get('id')} for {run_id}"
    if entry["kind"] == "exit" and entry.get("code") == 0:
        prod = read_production(gh, repo)
        if prod is None:
            return f"{repo}'s production couldn't be read"
        if prod.get("prod_sha") != entry.get("sha") and prod.get("deploying_sha") != entry.get("sha"):
            return (f"the deploy exited 0, but {repo}'s production is at {prod.get('prod_sha')}, not "
                    f"{entry.get('sha')}")
    return None


def replay_pin_closed(store, entry):
    """(what it did, None) or (None, why refused) for one pin-closed entry. The attempt is marked
    deleted only for a delete that succeeded with nothing of the pin still running; a failed
    delete, or a step still alive, leaves it open, so the next start waits for that process and
    deletes the resource again (never trusting a second delete of something already gone)."""
    from .common import HOOK
    rows = store.rows("pin_attempts", "WHERE id = ?", (entry.get("attempt"),))
    row = rows[0] if rows else None
    if row is None or row["rule"] != entry.get("rule"):
        return None, (f"the store has no pin attempt {entry.get('attempt')} for {entry.get('rule')}: it predates "
                      "this pin. Restore a newer copy, or settle it by hand")
    if row["state"] not in ("open", "delete-failed"):
        return "the store already had it", None
    if not entry.get("deleted"):
        return f"left open: the delete failed ({entry.get('why')}), so the next start deletes it again", None
    if entry.get("still_running"):
        return "left open: a process of it still ran, so the next start waits for it and deletes it again", None
    with store.transaction():
        store.update("pin_attempts", row["id"], state="deleted", detail=None, updated=now_utc())
        store.conn.execute("UPDATE attention SET resolved = ? WHERE kind = ? AND subject = ? AND resolved IS NULL",
                           (now_utc(), HOOK.text("cleanup-kind"), HOOK.text("cleanup-subject", rule=row["rule"])))
    return "state=deleted", None


def replay(db, out=sys.stdout):
    """Replay the halt journal into a repaired or restored store. Returns an exit code."""
    from .github import GitHub
    try:
        lock = take_controller_lock(db)
    except StoreError as error:
        print(f"train halt replay: {error}", file=sys.stderr)
        return 2
    try:
        try:
            store = open_checked(db)
        except StoreError as error:
            print(f"train halt replay: {error}", file=sys.stderr)
            return 2
        journal = Journal(db)
        entries = journal.entries()
        gh = GitHub()
        applied, refused = [], []
        try:
            for path, entry in entries:
                kind = entry.get("kind")
                if kind == "unreadable":
                    refused.append({"entry": path, "why": "the file isn't JSON"})
                    continue
                if kind in PIN_KINDS:
                    did, why = replay_pin_closed(store, entry)
                    if why:
                        refused.append({"entry": path, "why": why})
                    else:
                        applied.append({"entry": path, "kind": kind, "attempt": entry.get("attempt"), "did": did})
                    continue
                if kind not in DEPLOY_KINDS:
                    applied.append({"entry": path, "kind": kind, "did": "nothing to replay"})
                    continue
                rows = store.rows("deploy_runs", "WHERE id = ?", (entry.get("run"),))
                row = rows[0] if rows else None
                if row is None or (row["repo"], row["sha"], row["log_path"]) != (
                        entry.get("repo"), entry.get("sha"), entry.get("log_path")):
                    refused.append({"entry": path, "why": f"the store has no deploy run {entry.get('run')} of "
                                                          f"{entry.get('repo')} at {entry.get('sha')}: it predates "
                                                          "this deploy. Restore a newer copy, or settle it by hand"})
                    continue
                why = github_check(gh, entry)
                if why:
                    refused.append({"entry": path, "why": why})
                    continue
                fields = {}
                for field in ("release_run_id", "deploy_run_id"):
                    if entry.get(field) is not None and row[field] is None:
                        fields[field] = entry[field]
                if row["state"] == "launching" and entry.get("pid"):
                    fields.update(state="running", pid=entry["pid"], pid_start=entry.get("pid_start"))
                # An ambiguous row gets its run ids and exit status too; the next start's
                # supervision takes it back from its receipt, as after a slow launch.
                if fields and row["state"] in WATCHED_STATES:
                    store.update("deploy_runs", row["id"], updated=now_utc(), **fields)
                did = [f"{name}={value}" for name, value in fields.items()]
                if kind == "exit" and row["state"] in WATCHED_STATES:
                    exit_file = entry["log_path"] + ".exit"
                    if not os.path.exists(exit_file):
                        write_json_atomic(exit_file, {"code": entry.get("code")})
                        did.append(f"wrote {exit_file}")
                applied.append({"entry": path, "kind": kind, "run": row["id"],
                                "did": ", ".join(did) or "the store already had it"})
            for item in applied:
                moved = os.path.join(journal.dir, REPLAYED_DIR)
                os.makedirs(moved, exist_ok=True)
                os.replace(item["entry"], os.path.join(moved, os.path.basename(item["entry"])))
            fsync_dir(journal.dir)
        finally:
            store.close()
        out.write(json.dumps({"applied": applied, "refused": refused, "github_calls": gh.calls}, indent=2) + "\n")
        if refused:
            print("train halt replay: some entries weren't replayed (above). Decide each, then run it again; "
                  "train halt clear refuses while any is left.", file=sys.stderr)
            return 1
        return 0
    finally:
        os.close(lock)


def clear(db, out=sys.stdout):
    """Clear a halt once a person has decided: the store checks out and the journal is replayed."""
    try:
        lock = take_controller_lock(db)
    except StoreError as error:
        print(f"train halt clear: {error}", file=sys.stderr)
        return 2
    try:
        health = read_health(db)
        if not health or health.get("state") != "halted":
            print(f"train halt clear: {health_path(db)} doesn't say halted; nothing to clear", file=sys.stderr)
            return 2
        try:
            open_checked(db).close()
        except StoreError as error:
            print(f"train halt clear: {error}", file=sys.stderr)
            return 2
        left = [path for path, entry in Journal(db).entries() if entry.get("kind") in DEPLOY_KINDS + PIN_KINDS + ("unreadable",)]
        if left:
            print(f"train halt clear: the halt journal has {len(left)} entr{'y' if len(left) == 1 else 'ies'} not "
                  f"replayed, the first {left[0]}. Run train halt replay first.", file=sys.stderr)
            return 2
        cleared = now_utc()
        directory = halt_dir(db)
        if os.path.isdir(directory):
            os.replace(directory, f"{directory}.cleared-{cleared.replace(':', '')}")
        write_health(db, {"state": "ok", "since": cleared, "cleared": {"at": cleared, "halt": health}})
        out.write(json.dumps({"cleared": cleared, "halt": health}, indent=2) + "\n")
        return 0
    finally:
        os.close(lock)


def cmd_halt(args):
    from .controller import default_db_path
    db = os.path.abspath(args.db or default_db_path())
    if args.halt_command == "replay":
        return replay(db)
    return clear(db)
