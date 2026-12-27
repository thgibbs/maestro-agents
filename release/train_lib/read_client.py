"""Layer 1 cached read client for controller.sock (pure, side-effect-free at import).

Speaks PROTOCOL = 1 additive read ops (`snapshot`, `outbox-active`, `approval-offers`) against an
explicit TrainContext, with per-projection cursors in TrainViewCache and rolling-restart fallbacks
when talking to a pre-PR-3 controller (`unknown op`).

Never imports train_lib.common or any Layer 2 module.
"""

import hashlib
import itertools
import json
import os
import socket
import sqlite3
import threading
import time

from .errors import ControllerHalted, ControllerUnreachable, OutcomeUnknown
from .fold_state import (
    FoldState,
    active_wave,
    build_board_rows,
    filter_board_rows,
    moving_wave as compute_moving_wave,
)
from .owner_contract import PROTOCOL
from .project import context_repos, facts_snapshot_path

SWITCH_FILE = "controller.json"
SOCKET_FILE = "controller.sock"
DB_FILE = "train.db"
MAX_ANSWER = 64 * 1024 * 1024
CALL_TIMEOUT_SECONDS = 30
UNREACHABLE_EXIT = 3
UNKNOWN_EXIT = 4

_CORE_SNAPSHOT_KEYS = frozenset({
    "ok",
    "store_uuid",
    "last_event_id",
    "last_event_hash",
    "events_unchanged",
    "events_reset",
    "facts_rev",
    "facts_unchanged",
    "merge_only_repos",
    "board",
    "aliases",
    "moving_wave",
    "active_wave",
    "events",
    "events_delta",
    "facts",
    "items",
    "trains",
})


def controller_socket_in(state_dir):
    """Resolve controller.json in state_dir. Returns the socket path or None when the switch is off.
    A switch file that can't be read or has an invalid socket raises ControllerUnreachable."""
    path = os.path.join(state_dir, SWITCH_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ControllerUnreachable(f"the controller switch {path} can't be read ({error}). Nothing was recorded.")
    if not isinstance(data, dict):
        raise ControllerUnreachable(f"the controller switch {path} isn't a JSON object. Nothing was recorded.")
    sock = data.get("socket", os.path.join(state_dir, SOCKET_FILE))
    if not isinstance(sock, str) or not os.path.isabs(sock):
        raise ControllerUnreachable(f"the controller switch {path} names no absolute socket path. Nothing was recorded.")
    return sock


def resolve_socket(ctx):
    """Resolve the controller socket path for TrainContext, raising ControllerUnreachable when off or broken."""
    if ctx.socket_path:
        return ctx.socket_path
    if not ctx.state_dir:
        raise ControllerUnreachable("no release train state directory is configured. Nothing was recorded.")
    sock = controller_socket_in(ctx.state_dir)
    if sock is None:
        raise ControllerUnreachable(
            f"the release train controller switch {os.path.join(ctx.state_dir, SWITCH_FILE)} is off. "
            "Nothing was recorded."
        )
    return sock


def _send_all(conn, data, deadline=None):
    view = memoryview(data)
    while view:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise socket.timeout("deadline expired")
            conn.settimeout(left)
        sent = conn.send(view)
        if sent <= 0:
            raise OSError("socket connection broken")
        view = view[sent:]


def _read_line(conn, limit, deadline=None):
    chunks, size = [], 0
    while True:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise socket.timeout("deadline expired")
            conn.settimeout(left)
        chunk = conn.recv(65536)
        if not chunk:
            return None
        cut = chunk.find(b"\n")
        if cut >= 0:
            chunks.append(chunk[:cut])
            return b"".join(chunks).decode("utf-8", errors="replace")
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            return None


def _unreachable(path, why):
    return ControllerUnreachable(
        f"the release train controller isn't answering at {path} ({why}). Nothing was recorded, and train won't "
        "write the record any other way. Start the controller, or ask the user."
    )


def _unknown(path, why):
    return OutcomeUnknown(
        f"the release train controller at {path} took the request but didn't answer ({why}), so whether it was "
        "recorded is unknown. Check train board before trying again."
    )


def call_socket(path, request, timeout=CALL_TIMEOUT_SECONDS):
    """Send one non-owner request over controller.sock and return the parsed reply dict.

    Raises ControllerUnreachable when the request could not be sent whole (nothing was recorded).
    Raises OutcomeUnknown when it was sent and no valid train reply came back (it may have been recorded).
    Bounds connect, send, and fragmented recv to one absolute monotonic deadline.
    """
    if timeout is not None and timeout <= 0:
        raise _unreachable(path, "no time left to ask")
    deadline = None if timeout is None else time.monotonic() + timeout
    data = (json.dumps({"v": PROTOCOL, **request}, ensure_ascii=False) + "\n").encode("utf-8")
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        try:
            if deadline is None:
                conn.settimeout(None)
            else:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise socket.timeout("deadline expired")
                conn.settimeout(left)
            conn.connect(path)
            _send_all(conn, data, deadline=deadline)
        except FileNotFoundError:
            raise _unreachable(path, "no socket there") from None
        except ConnectionRefusedError:
            raise _unreachable(path, "the socket refused the connection") from None
        except socket.timeout:
            raise _unreachable(path, f"it didn't take the request within {timeout} s") from None
        except OSError as error:
            raise _unreachable(path, str(error)) from None
        # Sent whole: from here the controller may have acted on it.
        try:
            answer = _read_line(conn, MAX_ANSWER, deadline=deadline)
        except socket.timeout:
            raise _unknown(path, f"no answer within {timeout} s") from None
        except OSError as error:
            raise _unknown(path, str(error)) from None
    finally:
        conn.close()
    if answer is None:
        raise _unknown(path, "it closed the connection without an answer")
    try:
        reply = json.loads(answer)
    except ValueError:
        raise _unknown(path, "its answer isn't JSON") from None
    if not isinstance(reply, dict) or not isinstance(reply.get("ok"), bool):
        raise _unknown(path, "its answer isn't a train answer")
    return reply


def call(ctx, request, *, timeout=CALL_TIMEOUT_SECONDS):
    """Resolve controller.sock for TrainContext and send one non-owner request via call_socket()."""
    sock_path = resolve_socket(ctx)
    return call_socket(sock_path, request, timeout=timeout)


def _call_socket(path, request, timeout=CALL_TIMEOUT_SECONDS):
    """Send one read request over controller.sock and return the parsed reply dict.
    Raises ControllerHalted on halted replies and ControllerUnreachable on transport/framing failures."""
    if timeout is not None and timeout <= 0:
        raise _unreachable(path, "no time left to ask")
    deadline = None if timeout is None else time.monotonic() + timeout
    data = (json.dumps({"v": PROTOCOL, **request}, ensure_ascii=False) + "\n").encode("utf-8")
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        try:
            if deadline is None:
                conn.settimeout(None)
            else:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise socket.timeout("deadline expired")
                conn.settimeout(left)
            conn.connect(path)
            _send_all(conn, data, deadline=deadline)
        except FileNotFoundError:
            raise _unreachable(path, "no socket there") from None
        except ConnectionRefusedError:
            raise _unreachable(path, "the socket refused the connection") from None
        except socket.timeout:
            raise _unreachable(path, f"it didn't take the request within {timeout} s") from None
        except OSError as error:
            raise _unreachable(path, str(error)) from None
        try:
            answer = _read_line(conn, MAX_ANSWER, deadline=deadline)
        except socket.timeout:
            raise _unreachable(path, f"no answer within {timeout} s") from None
        except OSError as error:
            raise _unreachable(path, str(error)) from None
    finally:
        conn.close()
    if answer is None:
        raise _unreachable(path, "it closed the connection without an answer")
    try:
        reply = json.loads(answer)
    except ValueError:
        raise _unreachable(path, "its answer isn't JSON") from None
    if not isinstance(reply, dict) or not isinstance(reply.get("ok"), bool):
        raise _unreachable(path, "its answer isn't a train answer")
    if isinstance(reply.get("halted"), dict):
        raise ControllerHalted(
            reply.get("error") or "the release train is halted. Nothing was recorded.",
            halted=reply["halted"],
        )
    return reply


def _is_unknown_op(reply):
    return (not reply.get("ok")
            and isinstance(reply.get("error"), str)
            and reply["error"].startswith("unknown op "))


def _read_facts_from_disk(state_dir):
    """Read (facts_rev, facts_dict) directly from facts-latest.json (for the unknown-op fallback)."""
    if not state_dir:
        return None, None
    path = facts_snapshot_path(state_dir)
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return None, None
    rev = hashlib.sha256(raw).hexdigest()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        parsed = None
    return rev, parsed if isinstance(parsed, dict) else None


def _remaining(deadline, sock_path):
    """Return remaining seconds before absolute monotonic deadline, or None if unbounded.
    Raises ControllerUnreachable when the deadline has elapsed."""
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise _unreachable(sock_path, "no time left to ask")
    return left


def _merge_only_repos_for(ctx):
    if ctx.merge_only_repos is not None:
        return tuple(ctx.merge_only_repos)
    if ctx.project_file and os.path.isfile(ctx.project_file):
        try:
            repos, _owner = context_repos(ctx)
            return tuple(sorted(key for key, repo in repos.items() if not repo.get("deploys")))
        except Exception:
            pass
    return ()


def _snapshot_via_events_fallback(ctx, sock_path, *, include_events, include_facts, include_items, show_all, deadline):
    """Fallback when talking to an older controller that does not implement op 'snapshot'."""
    reply = _call_socket(sock_path, {"op": "events"}, timeout=_remaining(deadline, sock_path))
    if not reply["ok"]:
        raise _unreachable(sock_path, reply.get("error") or "it refused to list its events")
    lines = reply.get("lines")
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        raise _unreachable(sock_path, "its events aren't a list of lines")
    events = [json.loads(line) for line in lines]
    state = FoldState()
    trains = []
    for ev in events:
        if ev.get("kind") == "item":
            state.apply(ev)
        else:
            trains.append(ev)
    items, aliases = state.snapshot()
    merge_only = _merge_only_repos_for(ctx)
    board = build_board_rows(items, aliases, show_all=True, merge_only_repos=merge_only)
    facts_rev, facts_data = _read_facts_from_disk(ctx.state_dir)
    statuses = {
        row["item"]: row.get("github")
        for row in (facts_data or {}).get("items") or []
        if isinstance(row, dict) and isinstance(row.get("item"), str)
    }
    out = {
        "store_uuid": None,
        "last_event_id": len(events),
        "last_event_hash": None,
        "events_unchanged": False,
        "events_reset": True,
        "events_generation": None,
        "facts_rev": facts_rev,
        "facts_unchanged": False,
        "merge_only_repos": list(merge_only),
        "board": filter_board_rows(board, show_all=show_all, merge_only_repos=merge_only),
        "aliases": dict(aliases),
        "moving_wave": compute_moving_wave(items, aliases, trains),
        "active_wave": active_wave(items, aliases, trains, statuses=statuses, merge_only_repos=merge_only),
        "facts": facts_data if include_facts else None,
        "events": events if include_events else None,
        "event_lines": [line.encode("utf-8") for line in lines] if include_events else None,
    }
    if include_items:
        out["items"] = items
        out["trains"] = trains
    return out


_EVENTS_GEN_COUNTER = itertools.count(1)


class _CacheEntry:
    def __init__(self):
        self.io_lock = threading.Lock()
        self.store_uuid = None
        self.events_generation = next(_EVENTS_GEN_COUNTER)
        self.board_event_id = None
        self.board_event_hash = None
        self.board = []
        self.aliases = {}
        self.moving_wave = None
        self.merge_only_repos = ()
        self.events_event_id = None
        self.events_event_hash = None
        self.events = None
        self.event_lines = None
        self.items_event_id = None
        self.items_event_hash = None
        self.items = None
        self.trains = None
        self.facts_rev = None
        self.facts_loaded = False
        self.facts = None
        self.active_wave = None
        self.active_wave_facts_rev = None
        self.extra_fields = {}


class TrainViewCache:
    """In-process cache of controller snapshots keyed by (realpath(state_dir), realpath(socket_path)).

    Maintains separate validated cursors for board/moving_wave, events, items/trains, and facts/active_wave,
    always stores canonical all=True board rows (filtering all=False client-side), and preserves additive
    top-level fields (such as future multi-wave projections).
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._entries = {}

    def clear(self):
        with self._lock:
            self._entries.clear()

    def _key(self, ctx, sock_path):
        state_key = os.path.realpath(ctx.state_dir) if ctx.state_dir else ""
        return (state_key, os.path.realpath(sock_path))

    def snapshot(self, ctx, *, include_events=False, include_facts=False, include_items=False,
                 show_all=True, timeout=CALL_TIMEOUT_SECONDS):
        sock_path = resolve_socket(ctx)
        deadline = None if timeout is None else time.monotonic() + timeout
        _remaining(deadline, sock_path)
        key = self._key(ctx, sock_path)

        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = _CacheEntry()
                self._entries[key] = entry

        # Serialize request + cache update per cache key so overlapping refreshes on the same
        # project/socket cannot race on deltas or erase cached event history, respecting deadline.
        if deadline is None:
            acquired = entry.io_lock.acquire()
        else:
            acquired = entry.io_lock.acquire(timeout=_remaining(deadline, sock_path))
        if not acquired:
            raise _unreachable(sock_path, "no time left to ask")
        try:
            req_uuid = entry.store_uuid
            # Request a full reset whenever any requested projection is missing, or when
            # requested events and items have diverged cursors (preventing omitted or duplicated events).
            missing_board = entry.board_event_id is None
            missing_events = include_events and (entry.events is None or entry.events_event_id is None)
            missing_items = include_items and (entry.items is None or entry.items_event_id is None)
            if missing_board or missing_events or missing_items:
                since_id, since_hash = None, None
            elif include_events and include_items and (
                entry.events_event_id != entry.items_event_id
                or entry.events_event_hash != entry.items_event_hash
            ):
                since_id, since_hash = None, None
            elif include_events:
                since_id, since_hash = entry.events_event_id, entry.events_event_hash
            elif include_items:
                since_id, since_hash = entry.items_event_id, entry.items_event_hash
            else:
                since_id, since_hash = entry.board_event_id, entry.board_event_hash

            since_facts_rev = (entry.facts_rev if entry.facts_loaded else None) if include_facts else entry.active_wave_facts_rev

            request = {
                "op": "snapshot",
                "store_uuid": req_uuid,
                "since_event_id": since_id,
                "since_event_hash": since_hash,
                "since_facts_rev": since_facts_rev,
                "include_events": bool(include_events),
                "include_facts": bool(include_facts),
                "include_items": bool(include_items),
            }
            reply = _call_socket(sock_path, request, timeout=_remaining(deadline, sock_path))
            if _is_unknown_op(reply):
                return _snapshot_via_events_fallback(
                    ctx, sock_path,
                    include_events=include_events,
                    include_facts=include_facts,
                    include_items=include_items,
                    show_all=show_all,
                    deadline=deadline,
                )
            if not reply["ok"]:
                raise _unreachable(sock_path, reply.get("error") or "it refused to read its snapshot")

            # If a backup restore moved the store back to since_id while board_event_id was ahead
            # (e.g. events at N, board at N+1, store restored to N), events_unchanged would otherwise
            # leave the stale N+1 board in cache. Force a full reset when board cursor disagrees,
            # or when a controller restart changed merge_only_repos (which affects waits_on and active_wave).
            stale_board = (
                bool(reply.get("events_unchanged"))
                and (
                    entry.board_event_id != reply.get("last_event_id")
                    or entry.board_event_hash != reply.get("last_event_hash")
                )
            )
            reply_merge_only = (
                tuple(reply["merge_only_repos"])
                if "merge_only_repos" in reply and isinstance(reply["merge_only_repos"], list)
                else None
            )
            config_changed = (
                bool(reply.get("events_unchanged"))
                and reply_merge_only is not None
                and entry.board_event_id is not None
                and set(reply_merge_only) != set(entry.merge_only_repos)
            )
            if stale_board or config_changed:
                since_id, since_hash = None, None
                request["since_event_id"] = None
                request["since_event_hash"] = None
                reply = _call_socket(sock_path, request, timeout=_remaining(deadline, sock_path))
                if not reply["ok"]:
                    raise _unreachable(sock_path, reply.get("error") or "it refused to read its snapshot")

            store_uuid = reply.get("store_uuid")
            last_id = reply.get("last_event_id")
            last_hash = reply.get("last_event_hash")
            events_unchanged = bool(reply.get("events_unchanged"))
            events_reset = bool(reply.get("events_reset"))
            facts_rev = reply.get("facts_rev")
            facts_unchanged = bool(reply.get("facts_unchanged"))

            if "merge_only_repos" in reply and isinstance(reply["merge_only_repos"], list):
                entry.merge_only_repos = tuple(reply["merge_only_repos"])

            entry.store_uuid = store_uuid

            if events_reset:
                entry.events_generation = next(_EVENTS_GEN_COUNTER)
                entry.events = None
                entry.event_lines = None
                entry.events_event_id = None
                entry.events_event_hash = None
                entry.items = None
                entry.trains = None
                entry.items_event_id = None
                entry.items_event_hash = None
                entry.extra_fields = {}

            if not events_unchanged:
                if "board" in reply:
                    entry.board = list(reply["board"])
                if "aliases" in reply:
                    entry.aliases = dict(reply["aliases"])
                if "moving_wave" in reply:
                    entry.moving_wave = reply["moving_wave"]
                entry.board_event_id = last_id
                entry.board_event_hash = last_hash

                if include_events:
                    if events_reset and "events" in reply:
                        entry.events = list(reply["events"])
                        entry.event_lines = [json.dumps(ev, ensure_ascii=False).encode("utf-8") for ev in entry.events]
                        entry.events_event_id = last_id
                        entry.events_event_hash = last_hash
                    elif (
                        not events_reset
                        and entry.events is not None
                        and entry.events_event_id == since_id
                        and entry.events_event_hash == since_hash
                    ):
                        delta = reply.get("events_delta") or []
                        base_events = list(entry.events)
                        base_events.extend(delta)
                        entry.events = base_events
                        base_lines = list(entry.event_lines) if entry.event_lines is not None else [
                            json.dumps(ev, ensure_ascii=False).encode("utf-8") for ev in entry.events[:len(entry.events) - len(delta)]
                        ]
                        base_lines.extend(json.dumps(ev, ensure_ascii=False).encode("utf-8") for ev in delta)
                        entry.event_lines = base_lines
                        entry.events_event_id = last_id
                        entry.events_event_hash = last_hash
                    elif "events" in reply:
                        entry.events_generation = next(_EVENTS_GEN_COUNTER)
                        entry.events = list(reply["events"])
                        entry.event_lines = [json.dumps(ev, ensure_ascii=False).encode("utf-8") for ev in entry.events]
                        entry.events_event_id = last_id
                        entry.events_event_hash = last_hash
                    else:
                        entry.events = None
                        entry.event_lines = None
                        entry.events_event_id = None
                        entry.events_event_hash = None

                if include_items and "items" in reply and "trains" in reply:
                    entry.items = dict(reply["items"])
                    entry.trains = list(reply["trains"])
                    entry.items_event_id = last_id
                    entry.items_event_hash = last_hash

            if "active_wave" in reply:
                entry.active_wave = reply["active_wave"]
            entry.active_wave_facts_rev = facts_rev

            if include_facts:
                if facts_rev is None:
                    entry.facts = None
                elif not facts_unchanged:
                    entry.facts = reply.get("facts")
                entry.facts_rev = facts_rev
                entry.facts_loaded = True
            elif not facts_unchanged:
                entry.facts = None
                entry.facts_rev = facts_rev
                entry.facts_loaded = False

            # Preserve any additive top-level fields (e.g. future multi-wave next_train).
            for k, v in reply.items():
                if k not in _CORE_SNAPSHOT_KEYS:
                    entry.extra_fields[k] = v

            result = {
                "store_uuid": entry.store_uuid,
                "last_event_id": entry.board_event_id,
                "last_event_hash": entry.board_event_hash,
                "events_unchanged": events_unchanged,
                "events_reset": events_reset,
                "events_generation": entry.events_generation,
                "facts_rev": entry.facts_rev,
                "facts_unchanged": facts_unchanged,
                "merge_only_repos": list(entry.merge_only_repos),
                "board": filter_board_rows(entry.board, show_all=show_all, merge_only_repos=entry.merge_only_repos),
                "aliases": dict(entry.aliases),
                "moving_wave": dict(entry.moving_wave) if isinstance(entry.moving_wave, dict) else entry.moving_wave,
                "active_wave": dict(entry.active_wave) if isinstance(entry.active_wave, dict) else entry.active_wave,
                "facts": entry.facts if include_facts else None,
                "events": list(entry.events) if (include_events and entry.events is not None) else None,
                "event_lines": list(entry.event_lines) if (include_events and entry.event_lines is not None) else None,
            }
            if include_items:
                result["items"] = {k: dict(v) for k, v in (entry.items or {}).items()}
                result["trains"] = list(entry.trains or [])
            for k, v in entry.extra_fields.items():
                result[k] = v
            return result
        finally:
            entry.io_lock.release()


DEFAULT_CACHE = TrainViewCache()


def snapshot(ctx, *, include_events=False, include_facts=False, include_items=False,
             show_all=True, timeout=CALL_TIMEOUT_SECONDS, cache=None):
    target = DEFAULT_CACHE if cache is None else cache
    return target.snapshot(
        ctx,
        include_events=include_events,
        include_facts=include_facts,
        include_items=include_items,
        show_all=show_all,
        timeout=timeout,
    )


def _outbox_active_sqlite_fallback(db_path, item, head_oid=None):
    """Read-only sqlite3 fallback when talking to an older controller without op 'outbox-active'."""
    if not db_path or not os.path.exists(db_path):
        return False
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        head_like = f"conflict:{item}:{head_oid}:%" if head_oid else None
        row = conn.execute(
            "SELECT 1 FROM outbox WHERE audience = 'worker' AND item = ? AND notice_kind = 'skipped_conflict' "
            "AND (state IN ('pending', 'sending') OR (state = 'failed' AND next_try IS NOT NULL) "
            "OR (state = 'sent' AND (? IS NOT NULL AND dedupe LIKE ?))) LIMIT 1",
            (item, head_like, head_like),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def outbox_active(ctx, item, head_oid=None, *, timeout=CALL_TIMEOUT_SECONDS):
    """True if the controller has an active (pending/sending/retrying or sent-for-head) worker
    skipped_conflict outbox row for item. Falls back to read-only sqlite3 on 'unknown op'."""
    sock_path = resolve_socket(ctx)
    reply = _call_socket(sock_path, {"op": "outbox-active", "item": item, "head_oid": head_oid}, timeout=timeout)
    if _is_unknown_op(reply):
        db_path = ctx.db_path or (os.path.join(ctx.state_dir, DB_FILE) if ctx.state_dir else None)
        return _outbox_active_sqlite_fallback(db_path, item, head_oid)
    if not reply["ok"]:
        raise _unreachable(sock_path, reply.get("error") or "it refused to check outbox state")
    return bool(reply.get("active"))


def approval_offers(ctx, *, timeout=CALL_TIMEOUT_SECONDS):
    """Call controller.sock op 'approval-offers' for TrainContext."""
    sock_path = resolve_socket(ctx)
    reply = _call_socket(sock_path, {"op": "approval-offers"}, timeout=timeout)
    if not reply["ok"]:
        raise _unreachable(sock_path, reply.get("error") or "Approval offers unavailable")
    return reply
