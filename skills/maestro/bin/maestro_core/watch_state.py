"""Process-local database state for the watch and forward loops."""

import json
import sqlite3
from dataclasses import dataclass


def decode_record(data):
    """Decode an individual projected record on a watch read path."""
    return json.loads(data)


class ObservationRecords:
    """Retain decoded records only while the latest observation uses them."""

    def __init__(self, previous=None):
        self.previous = previous or {}
        self.current = {}

    def read(self, key, payload, decode=None):
        known = self.current.get(key) or self.previous.get(key)
        if known is None or known[0] != payload:
            known = payload, (decode or decode_record)(payload)
        self.current[key] = known
        return known[1]


@dataclass(frozen=True)
class LiveSnapshot:
    identity: tuple
    position: int
    floor: int
    items: dict
    ordered_items: tuple
    waits: dict
    notice_cutoff: str
    notice_source: str
    notices: dict
    relays: dict


class LiveQueue:
    batch_size = 256

    def __init__(self):
        self.snapshot = None
        self.observation = None
        self.evidence = {}
        self.token_evidence = None
        self.token_metadata = None

    def read_evidence(self, reader, snapshot, name, scope, domains, read):
        """Keep one read-only result per reader until its queue inputs change."""
        cached = self.evidence.get(name)
        key = snapshot.identity, scope
        if cached is not None and cached[0] == key and snapshot.floor <= cached[1] <= snapshot.position:
            placeholders = ",".join("?" for _ in domains)
            if cached[1] == snapshot.position or not reader.execute(
                "SELECT 1 FROM q_changes WHERE position > ? AND position <= ? "
                f"AND domain IN ({placeholders}) LIMIT 1", (cached[1], snapshot.position, *domains),
            ).fetchone():
                self.evidence[name] = key, snapshot.position, cached[2]
                return cached[2]
        value = read()
        self.evidence[name] = key, snapshot.position, value
        return value

    def refresh(self, reader, identity, high, cutoff, source):
        """Refresh live records and recent notices and relays in one SQLite read snapshot.

        The caller publishes the result after its read transaction ends.
        Identity includes the file identity and store UUID. The generation
        distinguishes projection rebuilds within the same store.
        """
        cursor = reader.execute(
            "SELECT generation, floor, last_pos FROM q_projection WHERE singleton = 1"
        ).fetchone()
        if cursor is None or cursor[2] != high or cursor[1] > high:
            raise sqlite3.DatabaseError("queue projection does not cover the queue position")
        generation, floor, _ = cursor
        key = identity, generation
        previous = self.snapshot
        if previous is None or previous.identity != key or not floor <= previous.position <= high:
            items = {}
            for item_id, data in reader.execute("SELECT id, data FROM q_items WHERE state != 'settled'"):
                items[item_id] = decode_record(data)
            waits = {name: decode_record(data) for name, data in reader.execute(
                "SELECT id, data FROM q_waits WHERE state = 'open' OR (state = 'resolved' AND accepted_at IS NULL)"
            )}
            notices = self.bootstrap_notices(reader, cutoff, source)
            relays = self.bootstrap_relays(reader, cutoff)
        elif previous.position == high and previous.notice_cutoff == cutoff and previous.notice_source == source:
            return previous
        else:
            if cutoff < previous.notice_cutoff or source != previous.notice_source:
                notices = self.bootstrap_notices(reader, cutoff, source)
            else:
                notices = previous.notices
                if cutoff != previous.notice_cutoff:
                    notices = {name: row for name, row in notices.items() if row[1] >= cutoff}
            relays = previous.relays
            if cutoff < previous.notice_cutoff:
                relays = self.bootstrap_relays(reader, cutoff)
            elif cutoff != previous.notice_cutoff:
                relays = {name: row for name, row in relays.items() if row[1] >= cutoff}
            items, waits, notices, relays = self.refresh_keys(
                reader, previous.items, previous.waits, notices, relays, previous.position, high, cutoff, source,
            )
        ordered = (previous.ordered_items if previous is not None and items is previous.items
                   else tuple(sorted(items.values(), key=lambda item: item["opened_line"])))
        return LiveSnapshot(key, high, floor, items, ordered, waits, cutoff, source, notices, relays)

    @staticmethod
    def bootstrap_notices(reader, cutoff, source):
        return {name: (pos, at, decode_record(data)) for name, pos, at, data in reader.execute(
            "SELECT n.id, n.first_pos, w.requested_at, n.data FROM q_watch_notices AS w "
            "CROSS JOIN q_notifies AS n ON n.id = w.id "
            "WHERE w.to_owner = 1 AND w.item IS NULL AND w.source = ? AND w.requested_at >= ? "
            "UNION ALL SELECT n.id, n.first_pos, w.updated_at, n.data FROM q_watch_notices AS w "
            "CROSS JOIN q_notifies AS n ON n.id = w.id "
            "WHERE w.to_owner = 0 AND w.state IN ('typed','unconfirmed','lined') AND w.updated_at >= ?",
            (source, cutoff, cutoff),
        )}

    @staticmethod
    def bootstrap_relays(reader, cutoff):
        return {name: (pos, at, decode_record(data)) for name, pos, at, data in reader.execute(
            "SELECT r.id, r.first_pos, w.observed_at, r.data FROM q_watch_relays AS w "
            "CROSS JOIN q_relays AS r ON r.id = w.id WHERE w.observed_at >= ?", (cutoff,),
        )}

    def refresh_keys(self, reader, items, waits, notices, relays, low, high, cutoff, source):
        # Empty position gaps are valid. Step within each position by the
        # remaining primary-key columns so a batch can split a position.
        seek = (low + 1, "", "")
        if low == high:
            return items, waits, notices, relays
        prior_items, prior_waits, prior_notices, prior_relays = items, waits, notices, relays
        while True:
            rows = reader.execute(
                "SELECT position, domain, entity_key FROM q_changes "
                "WHERE (position, domain, entity_key) > (?, ?, ?) AND position <= ? "
                "ORDER BY position, domain, entity_key LIMIT ?",
                (*seek, high, self.batch_size),
            ).fetchall()
            changed = dict.fromkeys(entity for _, domain, entity in rows if domain == "item")
            if changed and items is prior_items:
                items = prior_items.copy()
            for item_id in changed:
                row = reader.execute(
                    "SELECT data FROM q_items WHERE id = ? AND state != 'settled'", (item_id,)
                ).fetchone()
                if row is None:
                    items.pop(item_id, None)
                else:
                    items[item_id] = decode_record(row[0])
            changed = dict.fromkeys(entity for _, domain, entity in rows if domain == "wait")
            if changed and waits is prior_waits:
                waits = prior_waits.copy()
            for wait_id in changed:
                row = reader.execute(
                    "SELECT data FROM q_waits WHERE id = ? AND (state = 'open' OR (state = 'resolved' AND accepted_at IS NULL))",
                    (wait_id,),
                ).fetchone()
                if row is None:
                    waits.pop(wait_id, None)
                else:
                    waits[wait_id] = decode_record(row[0])
            changed = dict.fromkeys(entity for _, domain, entity in rows if domain == "notify")
            if changed and notices is prior_notices:
                notices = prior_notices.copy()
            for name in changed:
                row = reader.execute(
                    "SELECT n.first_pos, CASE w.to_owner WHEN 1 THEN w.requested_at ELSE w.updated_at END, n.data "
                    "FROM q_watch_notices AS w JOIN q_notifies AS n ON n.id = w.id "
                    "WHERE w.id = ? AND ((w.to_owner = 1 AND w.item IS NULL AND w.source = ? AND w.requested_at >= ?) "
                    "OR (w.to_owner = 0 AND w.state IN ('typed','unconfirmed','lined') AND w.updated_at >= ?))",
                    (name, source, cutoff, cutoff),
                ).fetchone()
                if row is None:
                    notices.pop(name, None)
                else:
                    pos, at, data = row
                    notices[name] = pos, at, decode_record(data)
            changed = dict.fromkeys(entity for _, domain, entity in rows if domain == "relay")
            if changed and relays is prior_relays:
                relays = prior_relays.copy()
            for name in changed:
                row = reader.execute(
                    "SELECT r.first_pos, w.observed_at, r.data FROM q_watch_relays AS w "
                    "JOIN q_relays AS r ON r.id = w.id WHERE w.id = ? AND w.observed_at >= ?", (name, cutoff),
                ).fetchone()
                if row is None:
                    relays.pop(name, None)
                else:
                    pos, at, data = row
                    relays[name] = pos, at, decode_record(data)
            if len(rows) < self.batch_size:
                return items, waits, notices, relays
            seek = rows[-1]
