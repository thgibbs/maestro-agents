"""`train import`: the one-time, strict import of the JSONL ledger into the store.

Today's reader skips a bad line with a warning and folds the rest. The import refuses
instead: any line that reader would skip, and any wave history that contradicts itself,
refuses the whole file, naming each line and why. Nothing is written. A person fixes the
file and imports again.

On success every event goes into the store in file order, in one transaction. It makes no
approvals row: only an Approve through the owner API after cutover approves anything (the
owner's decision on the controller's design issue), since a ready line can't tell the owner's approval from
a session's `--by owner`. An imported ready is offered for Approve on the Maestro page, and merges only
after that tap. Before that transaction commits, the
events are read back from the store and folded with today's fold, and every dimension is
compared with today's fold of the file (fold_dimensions). Any difference rolls it all back.
"""

import contextlib
import fcntl
import json
import os
import sqlite3
import sys

from .ledger import FULL_SHA, fold
from .waves import repo_of
from .trainstate import active_train, joins, wave_state, wave_states
from .failures import failure_bookkeeping, rerun_events
from .deploy_time import recorded_deploy_times
from .facts import last_proposal
from .store import Store, StoreError, stored_event_problem

WAVE_EVENTS = ("pin", "override", "deploy-now", "deploy", "abandon")
# The train events wave_states reads. It passes over every other one (ask, propose, seen-run,
# cursor, deploy-time, rerun, and go, which means nothing now) whatever the state.
WAVE_STATE_EVENTS = ("merge",) + WAVE_EVENTS


class ImportRefused(Exception):
    """The ledger can't be imported. refusals is [(line number or None, why)]."""

    def __init__(self, refusals):
        super().__init__(f"{len(refusals)} problem(s)")
        self.refusals = refusals


def parse_lines(data):
    """[(line number, event, problem)] for every line of the ledger's bytes, in file order.
    problem is None for a line today's reader folds, else why the import refuses it. A last
    line with no newline is read, as today's reader reads it."""
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()  # the file ended with a newline
    parsed = []
    for lineno, raw in enumerate(lines, start=1):
        event, problem = None, None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            problem = "not UTF-8 (today's reader would read it with replacement characters)"
        else:
            if not text.strip():
                problem = "a blank line (today's reader skips it; the train never writes one)"
            else:
                try:
                    event = json.loads(text)
                except (ValueError, RecursionError):
                    problem = "not JSON (today's reader skips it as unparseable)"
                else:
                    if not isinstance(event, dict) or not isinstance(event.get("kind"), str):
                        problem = "not an event object with a string kind"
                    elif event["kind"] not in ("item", "train"):
                        problem = f"unknown kind {event['kind']!r} (today's reader ignores it)"
                    else:
                        found = stored_event_problem(event)
                        if found:
                            problem = f"{event['kind']} event: {found}"
        parsed.append((lineno, event, problem))
    return parsed


def wave_open(state):
    """Is this wave still open, from its train events alone? Once it started deploying, only
    a closed deploy or an abandon ends it, and the owner's requested deploy holds the same
    way from its start (active_train). A wave that never deployed ends by GitHub's word or
    by having nothing left to ship, which the ledger alone can't say, so it isn't open here."""
    if state is None or state["abandoned"] or any(event.get("phase") == "closed" for event in state["deploys"]):
        return False
    return bool(state["deploys"]) or bool(state["started"].get("requested"))


class WaveTracker:
    """wave_state(trains) as trains grows, without re-reading the whole history each time.
    wave_state stays the oracle: the last wave's state depends only on the events from its own
    `merge started` on (one that doesn't join, by joins), and only on the events wave_states
    reads (WAVE_STATE_EVENTS). So only those are kept and read again, and only after one was
    added: a long run of bookkeeping events costs nothing."""

    def __init__(self):
        self.trains = []
        self.start = 0  # index of the merge started the last wave began with
        self._state = None
        self._fresh = True

    @property
    def state(self):
        if not self._fresh:
            self._state = wave_state(self.trains[self.start:])
            self._fresh = True
        return self._state

    def append(self, event):
        if event["event"] not in WAVE_STATE_EVENTS:
            return  # wave_states passes over it whatever the state, so the state can't change
        if event["event"] == "merge" and event.get("phase") == "started" and not joins(self.state, event):
            self.start = len(self.trains)
        self.trains.append(event)
        self._fresh = False


def contradictions(numbered):
    """[(line number, why)] for wave history that contradicts itself, over [(line number,
    event)] in file order: a wave event (pin, override, deploy-now, deploy, abandon) with no
    `merge started` for its wave since the last one, which the fold would silently drop; a
    deploy, or a captain's deployed item event, with no current pin for its repo; and a new
    wave started while the one before is still open."""
    found = []
    waves = WaveTracker()
    started_at = {}  # id of a merge started event -> its line
    for lineno, event in numbered:
        if event["kind"] == "item":
            if event.get("state") == "deployed" and event.get("by") == "captain":
                if event.get("reconciled") is True:
                    # A controller reconciliation of a deploy that landed outside a wave needs
                    # a full production SHA rather than a covering wave pin (#603).
                    sha = event.get("deploy_sha")
                    if not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
                        found.append((lineno, f"the captain's reconciled deployed for {event['item']} has no full deploy_sha"))
                    continue
                state = waves.state
                pin = state["pin"] if state else None
                repo = repo_of(event["item"])
                if pin is None or repo not in pin.get("pins", {}):
                    wave = f"wave {state['wave']}'s" if state else "no wave's"
                    found.append((lineno, f"the captain's deployed for {event['item']} has no pin covering it "
                                          f"({wave} current pin doesn't name {repo or 'its repo'})"))
            continue
        name = event["event"]
        state = waves.state
        if name == "merge" and event.get("phase") == "started" and not joins(state, event):
            if wave_open(state):
                found.append((lineno, f"wave {event.get('wave')} starts while wave {state['wave']} (started at "
                                      f"line {started_at[id(state['started'])]}) is still open: it started "
                                      f"deploying, or was requested, and has no closed deploy or abandon"))
        elif name in WAVE_EVENTS:
            if state is None or state["wave"] != event.get("wave"):
                last = (f"the last merge started is wave {state['wave']}'s, at line "
                        f"{started_at[id(state['started'])]}" if state else "no merge has started")
                found.append((lineno, f"a {name} for wave {event.get('wave')} with no merge started for that wave "
                                      f"since the last one ({last})"))
            elif name == "deploy" and event.get("phase") != "closed":
                pin = state["pin"]
                if pin is None or event.get("repo") not in pin.get("pins", {}):
                    found.append((lineno, f"a deploy {event.get('phase')} of {event.get('repo')} in wave "
                                          f"{state['wave']} with no current pin for that repo"))
        if name == "merge" and event.get("phase") == "started":
            started_at[id(event)] = lineno
        waves.append(event)
    return found


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=repr)


def fold_dimensions(item_events, train_events):
    """What today's code folds from a ledger, by name, as canonical JSON: the item records,
    the active train, the train history and the bookkeeping."""
    items, aliases = fold(item_events)
    cursor, seen = failure_bookkeeping(train_events)
    states = wave_states(train_events)
    dimensions = {
        "items": items,
        "aliases": aliases,
        # Ledger-only: GitHub's word on what is deployed isn't part of the record.
        "active train": active_train(items, aliases, train_events, {}),
        "waves": [{"wave": state["wave"], "started": state["started"], "finished": state["finished"],
                   "merged_at": state["merged_at"]} for state in states],
        "pins": [state["pin"] for state in states],
        "deploys": [state["deploys"] for state in states],
        "holds": [state["holds"] for state in states],
        "overrides": [state["override"] for state in states],
        "deploy-nows": [state["deploy_now"] for state in states],
        "abandons": [state["abandoned"] for state in states],
        "last wave events": [state["last"] for state in states],
        "proposal": last_proposal(train_events),
        "seen runs": sorted([list(key), event] for key, event in seen.items()),
        "cursor": cursor,
        "reruns": sorted(list(key) for key in rerun_events(train_events)),
        "deploy-time state": recorded_deploy_times(train_events),
    }
    return {name: canonical(value) for name, value in dimensions.items()}


def store_dimensions(store):
    events = [event for _, event in store.events()]
    return fold_dimensions([e for e in events if e["kind"] == "item"], [e for e in events if e["kind"] == "train"])



def import_ledger(source, db, dry_run=False):
    """Import the ledger at source into a new store at db. Returns a summary dict. Raises
    ImportRefused, writing nothing, when the file or the result isn't right. With dry_run
    the whole import, its check included, runs in a store in memory that is then dropped.

    Two imports to one store take turns, on a lock file beside it. Each claims the store's
    file by creating it exclusively, and a refusal removes only a store this run created."""
    if not os.path.isfile(source):
        raise ImportRefused([(None, f"{source} is not a file")])
    with contextlib.ExitStack() as stack:
        created = False
        if not dry_run:
            stack.enter_context(import_lock(db))
            created = claim_store_file(db)
        committed = False
        try:
            summary = import_into(source, db, dry_run)
            committed = not dry_run
        finally:
            if created and not committed:
                remove_store_if_empty(db)
    return summary


@contextlib.contextmanager
def import_lock(db):
    """Hold an exclusive lock on DB.import-lock for the whole import. The file stays: removing
    a lock file another run is waiting on would let a third run take a different one."""
    directory = os.path.dirname(os.path.abspath(db))
    os.makedirs(directory, exist_ok=True)
    with open(db + ".import-lock", "a") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Says so before it waits, so whoever runs it (a test, say) sees the wait begin.
            print(f"train import: waiting for the import lock ({db}.import-lock): another import holds it",
                  file=sys.stderr, flush=True)
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def claim_store_file(db):
    """Create the store's file if it isn't there, atomically. True when this run created it."""
    try:
        fd = os.open(db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def import_into(source, db, dry_run):
    # Nothing appends to the file any more (the store is the record), so it's read without a lock.
    with open(source, "rb") as handle:
        data = handle.read()
        parsed = parse_lines(data)
        refusals = [(lineno, problem) for lineno, _, problem in parsed if problem]
        if refusals:
            raise ImportRefused(refusals)
        numbered = [(lineno, event) for lineno, event, _ in parsed]
        refusals = contradictions(numbered)
        if refusals:
            raise ImportRefused(refusals)
        # The fold of the file's events, as parsed: the store's has to match it.
        expected = fold_dimensions([event for _, event in numbered if event["kind"] == "item"],
                                   [event for _, event in numbered if event["kind"] == "train"])
        try:
            with Store(":memory:" if dry_run else db) as store:
                try:
                    with store.transaction():
                        # Inside the write transaction, so no other writer can land between
                        # this check and the inserts.
                        count = store.event_count()
                        if count:
                            raise ImportRefused([(None, f"{db} already holds {count} events: the import is "
                                                        "one-time, into a new store")])
                        ids = store.append(event for _, event in numbered)
                        last_id = ids[-1] if ids else 0
                        differ = [name for name, value in store_dimensions(store).items() if value != expected[name]]
                        if differ:
                            raise ImportRefused([(None, "the store folds differently from the file in "
                                                        + ", ".join(differ) + ", so nothing was imported")])
                        if dry_run:
                            raise _DryRun()
                except _DryRun:
                    pass
        except StoreError as error:
            raise ImportRefused([(None, str(error))]) from error
    return {"dry_run": dry_run, "from": source, "db": db, "events": len(ids),
            "items": sum(1 for _, event in numbered if event["kind"] == "item"),
            "trains": sum(1 for _, event in numbered if event["kind"] == "train"),
            "last_id": last_id, "size": len(data)}


class _DryRun(Exception):
    """Rolls back a dry run's transaction once its check has passed."""


def remove_store_if_empty(db):
    """Remove a store this import created and didn't finish, so a refusal leaves no file, but
    only while it holds nothing. Another writer may have committed to it since this run made
    it: then it stays. The check and the removal happen under one exclusive SQLite lock, so no
    write lands between them, and a writer that had the store open before the removal finds
    its file gone when it next writes and refuses (Store.transaction). True when removed."""
    try:
        conn = sqlite3.connect(db, isolation_level=None, timeout=30)
    except sqlite3.Error:
        return False
    try:
        conn.execute("BEGIN EXCLUSIVE")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in ("events", "approvals"):
            if table in tables and conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                return False
        for suffix in ("", "-wal", "-shm", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(db + suffix)
        return True
    except sqlite3.Error:
        return False
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        conn.close()


def cmd_import(args):
    try:
        summary = import_ledger(args.source, args.db, dry_run=args.dry_run)
    except ImportRefused as refused:
        for lineno, why in refused.refusals:
            where = f"{args.source}:{lineno}" if lineno is not None else args.source
            print(f"train import: {where}: {why}", file=sys.stderr)
        print(f"train import: refused, {len(refused.refusals)} problem(s). Nothing was written.", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"train import: {error}. Nothing was written.", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0
