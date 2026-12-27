"""The checkout recorded for each worktree path on a decision item."""

import os


VERSION = 58
EVENT_KINDS = ("opened", "updated", "raised")


def paths(record):
    worktrees = record.get("worktrees")
    if not isinstance(worktrees, (list, tuple)):
        worktrees = ()
    refs = record.get("refs")
    references = (base.get("worktree") for base in refs.values() if isinstance(base, dict)) if isinstance(refs, dict) else ()
    return {path for path in (*worktrees, *references) if isinstance(path, str)}


def event_problem(event):
    checkouts = event["record_checkouts"]
    if event["kind"] not in EVENT_KINDS or not isinstance(checkouts, dict):
        return "bad record checkouts"
    raw_paths = paths(event)
    for raw, pair in checkouts.items():
        if raw not in raw_paths:
            return "bad record checkout"
        if pair is None:
            continue
        if (not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str)
                or not os.path.isabs(pair[0]) or "\0" in pair[0] or os.path.normpath(pair[0]) != pair[0]
                or pair[1] != os.path.basename(pair[0])):
            return "bad record checkout"
    return None


def resolve_checkout(raw, worktree_root, *, include_missing=False):
    """Return the physical spelling, the checkout, and whether the path escaped it.

    Only lookup accepts recognizable checkout roots after removal. Recording requires a directory.
    """
    resolved = os.path.realpath(raw)
    for candidate in dict.fromkeys((os.path.normpath(raw), resolved)):
        root = worktree_root(candidate)
        if root and (os.path.isdir(root) or (include_missing and not os.path.lexists(root))):
            checkout = os.path.realpath(root)
            if os.path.commonpath((resolved, checkout)) == checkout:
                return resolved, checkout, False
            return resolved, None, True
    return resolved, None, False


def record_event(event, worktree_root):
    if event["kind"] not in EVENT_KINDS or "record_checkouts" in event:
        return event
    checkouts = {}
    for raw in sorted(paths(event)):
        if not os.path.isabs(raw) or "\0" in raw:
            continue
        _, checkout, rejected = resolve_checkout(raw, worktree_root)
        if rejected:
            checkouts[raw] = None
        elif checkout is not None:
            checkouts[raw] = [checkout, os.path.basename(checkout)]
    return dict(event, record_checkouts=checkouts) if checkouts else event


# Only the event that first adds a path can supply its checkout. Existing writers still populate the
# table, leaving those checkouts NULL. An explicit JSON null becomes an empty checkout key so a
# rejected path never enters the legacy fallback. PR references still support exact PR-key lookup.
_REFS = "json_each({data}, '$.refs')"


def track_paths(item, data, event):
    return f"""INSERT INTO q_record_checkouts
    SELECT {item}, 'path', paths.value,
           CASE WHEN evidence.type = 'null' THEN '' ELSE json_extract(evidence.value, '$[0]') END,
           json_extract(evidence.value, '$[1]')
    FROM (SELECT value FROM json_each({data}, '$.worktrees') WHERE type = 'text'
          UNION SELECT json_extract(value, '$.worktree') FROM {_REFS.format(data=data)}
                WHERE type = 'object' AND json_type(value, '$.worktree') = 'text') AS paths
    LEFT JOIN json_each({event}, '$.record_checkouts') AS evidence ON evidence.key = paths.value
    WHERE true ON CONFLICT DO NOTHING"""


def track_refs(item, data):
    return (f"INSERT INTO q_record_checkouts SELECT {item}, 'ref', key, NULL, NULL "
            f"FROM {_REFS.format(data=data)} WHERE true ON CONFLICT DO NOTHING")


_TRACK = track_paths("NEW.id", "NEW.data", "(SELECT body FROM queue_events WHERE id = NEW.last_pos)") + ";"
_TRACK += track_refs("NEW.id", "NEW.data") + ";"


def project(conn, item, data, event):
    """Use the canonical event already being projected, preserving the first checkout for each path."""
    params = {"item": item, "data": data, "event": event}
    conn.execute(track_paths(":item", ":data", ":event"), params)
    conn.execute(track_refs(":item", ":data"), params)


_NICKNAME = "coalesce(json_extract(data, '$.nickname'), '')"
_ASCII_NICKNAME = f"replace({_NICKNAME}, 'K', 'k')"
# SQLite lower() is ASCII-only. Keep other keys in an exceptional bucket for Python's lower().
_NICKNAME_KEY = (
    f"CASE WHEN length(CAST({_ASCII_NICKNAME} AS BLOB)) = length({_ASCII_NICKNAME}) "
    f"THEN lower({_ASCII_NICKNAME}) END"
)

SCHEMA = (
    """CREATE TABLE q_record_checkouts (
           item TEXT NOT NULL REFERENCES q_items(id) ON DELETE CASCADE,
           kind TEXT NOT NULL, key TEXT NOT NULL, checkout TEXT, basename TEXT, PRIMARY KEY (item, kind, key)
       ) WITHOUT ROWID""",
    "CREATE INDEX q_record_checkout ON q_record_checkouts (checkout, item) WHERE checkout IS NOT NULL",
    "CREATE INDEX q_record_checkout_basename ON q_record_checkouts (basename, item) WHERE basename IS NOT NULL",
    "CREATE INDEX q_record_checkout_legacy ON q_record_checkouts (key, item) WHERE kind = 'path' AND checkout IS NULL",
    "CREATE INDEX q_record_ref ON q_record_checkouts (key, item) WHERE kind = 'ref'",
    f"CREATE INDEX q_record_item_nickname ON q_items ({_NICKNAME_KEY}) WHERE state = 'settled'",
    f"CREATE INDEX q_record_relay_nickname ON q_relays ({_NICKNAME_KEY})",
    f"CREATE TRIGGER q_record_paths_added AFTER INSERT ON q_items BEGIN {_TRACK} END",
    f"""CREATE TRIGGER q_record_paths_changed AFTER UPDATE OF data ON q_items
        WHEN json_extract(NEW.data, '$.refs') IS NOT json_extract(OLD.data, '$.refs')
        BEGIN {_TRACK} END""",
)


def backfill(conn):
    """Before this schema every path used the current checkout, so leave its checkout NULL."""
    conn.execute(
        "INSERT OR IGNORE INTO q_record_checkouts "
        "SELECT item.id, 'path', path.value, NULL, NULL FROM q_items AS item, json_each(item.data, '$.worktrees') AS path "
        "WHERE path.type = 'text'"
    )
    conn.execute(
        "INSERT OR IGNORE INTO q_record_checkouts "
        f"SELECT item.id, 'path', json_extract(ref.value, '$.worktree'), NULL, NULL "
        f"FROM q_items AS item, {_REFS.format(data='item.data')} AS ref "
        "WHERE ref.type = 'object' AND json_type(ref.value, '$.worktree') = 'text'"
    )
    conn.execute(
        "INSERT OR IGNORE INTO q_record_checkouts "
        f"SELECT item.id, 'ref', ref.key, NULL, NULL FROM q_items AS item, {_REFS.format(data='item.data')} AS ref"
    )


def matching_items(conn, roots, raw_paths, ref, worktree_root):
    matches = set()
    if ref is not None:
        matches.update(item for item, in conn.execute(
            "SELECT item FROM q_record_checkouts WHERE kind = 'ref' AND key = ?", (ref,),
        ))
    indexed_roots = set()
    for path in raw_paths - {None, ""}:
        if not os.path.isabs(path) or "\0" in path:
            indexed_roots.add(path)
            continue
        resolved, checkout, rejected = resolve_checkout(path, worktree_root, include_missing=True)
        if not rejected:
            indexed_roots.update((path, resolved))
            if checkout is not None:
                indexed_roots.add(checkout)
    for root in sorted(indexed_roots):
        matches.update(item for item, in conn.execute(
            "SELECT item FROM q_record_checkouts WHERE checkout = ? "
            "UNION SELECT item FROM q_record_checkouts WHERE basename = ?", (root, root),
        ))
    for raw, in conn.execute("SELECT DISTINCT key FROM q_record_checkouts WHERE kind = 'path' AND checkout IS NULL"):
        current = worktree_root(raw) or raw
        if current in roots or os.path.basename(current) in roots:
            matches.update(item for item, in conn.execute(
                "SELECT item FROM q_record_checkouts WHERE kind = 'path' AND checkout IS NULL AND key = ?", (raw,),
            ))
    return matches

def matching_names(conn, kind, sessions, nickname):
    table = {"item": "q_items", "relay": "q_relays"}[kind]
    condition = "state = 'settled' AND " if kind == "item" else ""
    matches = {name for session in sessions for name, in conn.execute(
        f"SELECT id FROM {table} WHERE {condition}session_id = ?", (session,),
    )}
    if nickname.isascii() and "\x00" not in nickname:
        matches.update(name for name, in conn.execute(
            f"SELECT id FROM {table} WHERE {condition}{_NICKNAME_KEY} = ?", (nickname,),
        ))
    else:
        matches.update(name for name, value in conn.execute(
            f"SELECT id, {_NICKNAME} FROM {table} WHERE {condition}{_NICKNAME_KEY} IS NULL",
        ) if isinstance(value, str) and value.lower() == nickname)
    return matches
