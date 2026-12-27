"""Transactional queue projections. The event log remains the production reader's source."""

import json

VERSION = 39
ITEM_EVENTS = ("board", "opened", "updated", "raised", "parked", "settled")
RUN_KINDS = ("naming", "launch", "shutdown", "tidy", "escalation", "goal")
WORKER_FACTS = ("cleanup", "idle", "setting", "review_round")
ENGAGEMENT_EVENTS = ("engagement", "engagement_issue", "task_dependency")
OTHER_EVENTS = ("relay", "notify", "triaged", "wait", "attachment", "report", "engagement_note", "unmatched_send")
KINDS = frozenset((*ITEM_EVENTS, *RUN_KINDS, *WORKER_FACTS, *ENGAGEMENT_EVENTS, *OTHER_EVENTS))

SCHEMA = (
    "CREATE TABLE q_changes (position INTEGER NOT NULL, domain TEXT NOT NULL, entity_key TEXT NOT NULL, "
    "PRIMARY KEY (position, domain, entity_key)) WITHOUT ROWID",
    "CREATE TABLE q_projection (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
    "generation TEXT NOT NULL, floor INTEGER NOT NULL, last_pos INTEGER NOT NULL, "
    "previous_pos INTEGER, previous_assignment TEXT)",
    "CREATE TABLE q_projection_warnings (pos INTEGER NOT NULL, family TEXT NOT NULL, ordinal INTEGER NOT NULL, "
    "reason TEXT NOT NULL, PRIMARY KEY (pos, family, ordinal)) WITHOUT ROWID",
    "CREATE TABLE q_items (id TEXT PRIMARY KEY, num INTEGER NOT NULL, state TEXT NOT NULL, kind TEXT NOT NULL, "
    "session_id TEXT, proposer TEXT, origin TEXT, notify TEXT, wait TEXT, opened_at TEXT NOT NULL, "
    "updated_at TEXT NOT NULL, opened_pos INTEGER NOT NULL, last_pos INTEGER NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX q_items_active ON q_items (num) WHERE state != 'settled'",
    "CREATE INDEX q_items_session ON q_items (session_id, state, num)",
    "CREATE INDEX q_items_proposer ON q_items (proposer, num) WHERE proposer IS NOT NULL",
    "CREATE INDEX q_items_origin ON q_items (origin, num)",
    "CREATE INDEX q_items_wait ON q_items (wait)",
    "CREATE TABLE q_triaged (session_id TEXT NOT NULL, turn TEXT NOT NULL, at TEXT, last_pos INTEGER NOT NULL, "
    "data TEXT NOT NULL, PRIMARY KEY (session_id, turn)) WITHOUT ROWID",
    "CREATE TABLE q_notifies (id TEXT PRIMARY KEY, num INTEGER NOT NULL, source TEXT NOT NULL, key TEXT NOT NULL, "
    "state TEXT NOT NULL, to_owner INTEGER NOT NULL, item TEXT, session_id TEXT, notice_kind TEXT, ref TEXT, "
    "write_id TEXT, write_token TEXT, requested_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
    "first_pos INTEGER NOT NULL, last_pos INTEGER NOT NULL, data TEXT NOT NULL, UNIQUE (source, key))",
    "CREATE INDEX q_notifies_watch_worker ON q_notifies (updated_at, num) "
    "WHERE to_owner = 0 AND state IN ('requested','typed','unconfirmed','lined')",
    "CREATE INDEX q_notifies_watch_owner ON q_notifies (requested_at, num) WHERE to_owner = 1 AND item IS NULL",
    "CREATE INDEX q_notifies_unresolved ON q_notifies (source, num) WHERE state IN ('typed','unconfirmed')",
    "CREATE INDEX q_notifies_owner_num ON q_notifies (source, num DESC) WHERE to_owner = 1",
    "CREATE INDEX q_notifies_notice ON q_notifies (notice_kind, requested_at DESC, num DESC)",
    "CREATE INDEX q_notifies_session ON q_notifies (session_id, state)",
    "CREATE TABLE q_notify_writes (write_id TEXT NOT NULL, write_token TEXT, notify_id TEXT NOT NULL REFERENCES q_notifies(id), "
    "notice_kind TEXT, PRIMARY KEY (write_id, notify_id)) WITHOUT ROWID",
    "CREATE INDEX q_notify_writes_token ON q_notify_writes (write_token, write_id)",
    "CREATE TABLE q_relays (id TEXT PRIMARY KEY, num INTEGER NOT NULL, state TEXT NOT NULL, session_id TEXT, item TEXT, "
    "issue TEXT, worktree TEXT, via TEXT, sender_pid INTEGER, error_turn TEXT, fyi INTEGER NOT NULL, "
    "has_response INTEGER NOT NULL, requested_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
    "first_pos INTEGER NOT NULL, last_pos INTEGER NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX q_relays_updated ON q_relays (updated_at, num)",
    "CREATE INDEX q_relays_state ON q_relays (state, has_response, num)",
    "CREATE INDEX q_relays_session ON q_relays (session_id, state, num)",
    "CREATE INDEX q_relays_worktree ON q_relays (session_id, num) WHERE worktree IS NOT NULL",
    "CREATE INDEX q_relays_item ON q_relays (item, num)",
    "CREATE INDEX q_relays_error ON q_relays (error_turn) WHERE error_turn IS NOT NULL",
    "CREATE INDEX q_relays_sender ON q_relays (sender_pid) WHERE via = 'message' AND sender_pid IS NOT NULL",
    "CREATE TABLE q_attachment_mentions (id TEXT PRIMARY KEY) WITHOUT ROWID",
    "CREATE TABLE q_waits (id TEXT PRIMARY KEY, num INTEGER NOT NULL, state TEXT NOT NULL, accepted_at TEXT, "
    "kind TEXT NOT NULL, session_id TEXT NOT NULL, task TEXT, item TEXT, review TEXT, due TEXT, deadline TEXT, "
    "added_pos INTEGER NOT NULL, ended_pos INTEGER, last_pos INTEGER NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX q_waits_active ON q_waits (added_pos) WHERE state = 'open' OR (state = 'resolved' AND accepted_at IS NULL)",
    "CREATE INDEX q_waits_review ON q_waits (review, added_pos) WHERE review IS NOT NULL",
    "CREATE INDEX q_waits_item ON q_waits (item, added_pos)",
    "CREATE INDEX q_waits_task ON q_waits (task, added_pos)",
    "CREATE INDEX q_waits_session ON q_waits (session_id, added_pos)",
    "CREATE TABLE worker_events (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, run_id TEXT, step TEXT, "
    "active INTEGER NOT NULL, name TEXT, launch_id TEXT, session_id TEXT, new_session_id TEXT, pid INTEGER, proc_start TEXT, "
    "new_pid INTEGER, new_proc_start TEXT, dedupe_key TEXT, at TEXT NOT NULL, body TEXT NOT NULL, data TEXT)",
    "CREATE INDEX worker_events_run ON worker_events (kind, run_id, id) WHERE run_id IS NOT NULL",
    "CREATE UNIQUE INDEX worker_events_current ON worker_events (kind, run_id) "
    "WHERE run_id IS NOT NULL AND data IS NOT NULL",
    "CREATE INDEX worker_events_active ON worker_events (kind, run_id, id) WHERE active = 1",
    "CREATE INDEX worker_events_name ON worker_events (kind, name, id) WHERE name IS NOT NULL",
    "CREATE INDEX worker_events_session ON worker_events (session_id, id)",
    "CREATE INDEX worker_events_new_session ON worker_events (new_session_id, id) WHERE new_session_id IS NOT NULL",
    "CREATE INDEX worker_events_process ON worker_events (pid, proc_start, id) WHERE pid IS NOT NULL",
    "CREATE INDEX worker_events_new_process ON worker_events (new_pid, new_proc_start, id) WHERE new_pid IS NOT NULL",
    "CREATE INDEX worker_events_at ON worker_events (kind, at, id)",
    "CREATE INDEX worker_events_key ON worker_events (kind, dedupe_key, id) WHERE dedupe_key IS NOT NULL",
    "CREATE UNIQUE INDEX worker_events_round ON worker_events (dedupe_key) WHERE kind = 'review_round' AND data IS NOT NULL",
    "CREATE TABLE q_unmatched_sends (pos INTEGER PRIMARY KEY, data TEXT NOT NULL)",
    "CREATE TABLE q_attachments (pos INTEGER PRIMARY KEY, id TEXT NOT NULL, session_id TEXT, from_session TEXT, "
    "agent_id TEXT, pid INTEGER, proc_start TEXT, nickname TEXT, item TEXT, under TEXT, task TEXT, bytes INTEGER NOT NULL, at TEXT NOT NULL, "
    "pin_only INTEGER NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX q_attachments_id ON q_attachments (id, pos)",
    "CREATE INDEX q_attachments_session ON q_attachments (session_id, pos DESC)",
    "CREATE INDEX q_attachments_from_session ON q_attachments (from_session, pos DESC)",
    "CREATE INDEX q_attachments_agent ON q_attachments (agent_id, pos DESC)",
    "CREATE INDEX q_attachments_process ON q_attachments (pid, proc_start, pos DESC) WHERE pid IS NOT NULL",
    "CREATE INDEX q_attachments_item ON q_attachments (item, pos DESC) WHERE item IS NOT NULL",
    "CREATE INDEX q_attachments_under ON q_attachments (under, pos DESC) WHERE pin_only = 0",
    "CREATE TABLE q_attachment_links (attachment_id TEXT NOT NULL, item TEXT NOT NULL, pos INTEGER NOT NULL, "
    "PRIMARY KEY (attachment_id, item)) WITHOUT ROWID",
    "CREATE INDEX q_attachment_links_item ON q_attachment_links (item, pos)",
    "CREATE TABLE q_attachment_pins (scope_kind TEXT NOT NULL, slug TEXT NOT NULL, attachment_id TEXT NOT NULL, "
    "pinned INTEGER NOT NULL, pos INTEGER NOT NULL, at TEXT NOT NULL, data TEXT NOT NULL, "
    "PRIMARY KEY (scope_kind, slug, attachment_id)) WITHOUT ROWID",
    "CREATE INDEX q_attachment_pins_active ON q_attachment_pins (scope_kind, slug, pos DESC) WHERE pinned = 1",
    "CREATE TABLE q_attachment_pin_events (pos INTEGER PRIMARY KEY, scope_kind TEXT NOT NULL, slug TEXT NOT NULL, "
    "attachment_id TEXT NOT NULL, pinned INTEGER NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX q_attachment_pin_events_scope ON q_attachment_pin_events (scope_kind, slug, pos)",
    "CREATE TABLE q_engagement_attachment_events (engagement TEXT NOT NULL, attachment_id TEXT NOT NULL, step TEXT NOT NULL, "
    "report TEXT, pos INTEGER NOT NULL, at TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (engagement, attachment_id, pos)) WITHOUT ROWID",
    "CREATE INDEX q_engagement_attachment_id ON q_engagement_attachment_events (attachment_id, pos)",
    "CREATE TABLE q_attachment_ended (agent_id TEXT NOT NULL, pos INTEGER NOT NULL, at TEXT NOT NULL, "
    "PRIMARY KEY (agent_id, pos)) WITHOUT ROWID",
    "CREATE TABLE q_engagements (id TEXT PRIMARY KEY, num INTEGER NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL, "
    "state_at TEXT NOT NULL, updated_at TEXT NOT NULL, standalone_waits INTEGER NOT NULL, closed_unasked INTEGER NOT NULL, "
    "last_pos INTEGER NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX q_engagements_state ON q_engagements (state, state_at DESC, num DESC)",
    "CREATE TABLE q_tasks (id TEXT PRIMARY KEY, engagement TEXT NOT NULL REFERENCES q_engagements(id), num INTEGER NOT NULL, "
    "state TEXT NOT NULL, wait_only INTEGER NOT NULL, created_at TEXT NOT NULL, state_at TEXT NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX q_tasks_parent ON q_tasks (engagement, num)",
    "CREATE INDEX q_tasks_state ON q_tasks (engagement, state)",
    "CREATE TABLE q_task_agents (engagement TEXT NOT NULL, task TEXT NOT NULL REFERENCES q_tasks(id), agent_id TEXT NOT NULL, "
    "assigned_pos INTEGER NOT NULL, session_id TEXT NOT NULL, pid INTEGER, proc_start TEXT, launch TEXT, active INTEGER NOT NULL, "
    "ended_at TEXT, relay_id TEXT, data TEXT NOT NULL, PRIMARY KEY (task, agent_id, assigned_pos)) WITHOUT ROWID",
    "CREATE INDEX q_task_agents_agent ON q_task_agents (agent_id, active, assigned_pos DESC)",
    "CREATE INDEX q_task_agents_session ON q_task_agents (session_id, active, assigned_pos DESC)",
    "CREATE INDEX q_task_agents_process ON q_task_agents (pid, proc_start, assigned_pos DESC)",
    "CREATE INDEX q_task_agents_launch ON q_task_agents (launch, active, assigned_pos DESC) WHERE launch IS NOT NULL",
    "CREATE TABLE q_engagement_links (engagement TEXT NOT NULL REFERENCES q_engagements(id), task TEXT, "
    "link_kind TEXT NOT NULL, ref_id TEXT NOT NULL, ref_num INTEGER, pos INTEGER NOT NULL, data TEXT NOT NULL, "
    "PRIMARY KEY (engagement, pos, link_kind, ref_id)) WITHOUT ROWID",
    "CREATE INDEX q_engagement_links_ref ON q_engagement_links (link_kind, ref_id, engagement)",
    "CREATE INDEX q_engagement_links_num ON q_engagement_links (link_kind, ref_num, engagement) WHERE ref_num IS NOT NULL",
    "CREATE TABLE q_task_deps (task TEXT NOT NULL REFERENCES q_tasks(id), depends_on TEXT NOT NULL REFERENCES q_tasks(id), "
    "PRIMARY KEY (task, depends_on)) WITHOUT ROWID",
    "CREATE INDEX q_task_deps_reverse ON q_task_deps (depends_on, task)",
    "CREATE TABLE q_reports (id TEXT PRIMARY KEY, engagement TEXT NOT NULL, task TEXT, num INTEGER NOT NULL, at TEXT NOT NULL, "
    "pos INTEGER NOT NULL, last_pos INTEGER NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX q_reports_engagement ON q_reports (engagement, pos)",
    "CREATE INDEX q_reports_task ON q_reports (task, pos)",
    "CREATE TABLE q_engagement_notes (id TEXT PRIMARY KEY, engagement TEXT NOT NULL, num INTEGER NOT NULL, re TEXT, "
    "at TEXT NOT NULL, pos INTEGER NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX q_engagement_notes_parent ON q_engagement_notes (engagement, pos)",
)
TABLES = tuple(statement.split()[2] for statement in SCHEMA if statement.startswith("CREATE TABLE "))

ITEM_FIELDS = ("state", "kind", "session_id", "proposer", "origin", "notify", "wait", "opened_at", "updated_at")
WAIT_FIELDS = ("state", "kind", "session_id", "task", "item", "review", "due", "deadline")
NOTIFY_FIELDS = ("state", "to_owner", "item", "session_id", "notice_kind", "ref", "write_id", "write_token",
                 "requested_at", "updated_at")
RELAY_FIELDS = ("state", "session_id", "item", "issue", "worktree", "via", "sender_pid", "error_turn", "fyi",
                "requested_at", "updated_at")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def records(conn, table, key):
    row = conn.execute(f"SELECT data FROM {table} WHERE id = ?", (key,)).fetchone()
    return {key: json.loads(row[0])} if row else {}


def upsert(conn, table, fields, key=("id",), keep=()):
    columns = ", ".join(fields)
    params = ", ".join("?" for _ in fields)
    updates = ", ".join(f"{col} = excluded.{col}" for col in fields if col not in (*key, *keep))
    conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({params}) "
                 f"ON CONFLICT ({', '.join(key)}) DO UPDATE SET {updates}", tuple(fields.values()))


def columns(record, names):
    return {name: record.get(name) for name in names}


def change(conn, pos, domain, key):
    # A bootstrap at the backfill floor already sees every historical change.
    conn.execute("INSERT OR IGNORE INTO q_changes SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM q_projection)",
                 (pos, domain, key))


def warnings(conn, pos, family, messages):
    conn.executemany("INSERT INTO q_projection_warnings (pos, family, ordinal, reason) VALUES (?, ?, ?, ?)",
                     ((pos, family, i, text) for i, text in enumerate(messages)))


def item(conn, pos, event, fold_row, *, project_checkouts=None):
    if event["kind"] == "triaged":
        key = event["session_id"], event["turn"]
        row = conn.execute("SELECT data FROM q_triaged WHERE session_id = ? AND turn = ?", key).fetchone()
        found = {key: json.loads(row[0])} if row else {}
        fold_row(pos, event, {}, found, [])
        upsert(conn, "q_triaged", dict(session_id=key[0], turn=key[1], at=found[key]["at"], last_pos=pos,
                                      data=encode(found[key])), key=("session_id", "turn"))
        change(conn, pos, "triaged", encode(key))
        return
    key = event["item"]
    found = records(conn, "q_items", key)
    before = encode(found)
    prior_refs = encode(found[key]["refs"]) if key in found and project_checkouts is not None else None
    notes = []
    try:
        fold_row(pos, event, found, {}, notes)
    except (AttributeError, KeyError, TypeError, ValueError, IndexError) as error:
        notes.append(f"line {pos}: {type(error).__name__}: {error}")
    warnings(conn, pos, "item", notes)
    if key in found and encode(found) != before:
        r = found[key]
        data = encode(r)
        upsert(conn, "q_items", dict(id=key, num=int(key[1:]), opened_pos=r["opened_line"], last_pos=pos,
                                    **columns(r, ITEM_FIELDS), data=data))
        if project_checkouts is not None and prior_refs != encode(r["refs"]):
            project_checkouts(conn, key, data, encode(event))
        change(conn, pos, "item", key)


def relay(conn, pos, event, fold):
    key = event["relay"]
    found = records(conn, "q_relays", key)
    before = encode(found)
    found, notes = fold(((pos, event),), found)
    warnings(conn, pos, "relay", notes)
    if key in found and encode(found) != before:
        r = found[key]
        upsert(conn, "q_relays", dict(id=key, num=int(key[1:]), first_pos=pos, last_pos=pos,
                                     has_response=bool(r["response"]), **columns(r, RELAY_FIELDS), data=encode(r)),
               keep=("first_pos",))
        change(conn, pos, "relay", key)
        return r
    return None


def notify(conn, pos, event, fold, notice_writes):
    key = event["notify"]
    found = records(conn, "q_notifies", key)
    fresh = not found
    before = encode(found)
    pair = ((event["origin"], event["notify_key"]) if event["kind"] == "opened"
            else (event.get("from"), event["key"]))
    clash = conn.execute("SELECT id FROM q_notifies WHERE source = ? AND key = ?", pair).fetchone()
    found, notes = fold(((pos, event),), found, {pair: clash[0]} if clash else {})
    warnings(conn, pos, "notify", notes)
    if key in found and encode(found) != before:
        r = found[key]
        upsert(conn, "q_notifies", dict(id=key, num=int(key[1:]), source=r["from"], key=r["key"], first_pos=pos,
                                       last_pos=pos, **columns(r, NOTIFY_FIELDS), data=encode(r)), keep=("first_pos",))
        if fresh:
            conn.executemany("INSERT INTO q_notify_writes VALUES (?, ?, ?, ?)",
                             ((str(write), token, key, r["notice_kind"]) for write, token in notice_writes(r)))
        change(conn, pos, "notify", key)
        if r.get("item"):
            change(conn, pos, "item", r["item"])
        return r
    return None


def wait(conn, pos, event, fold):
    key = event["wait"]
    found = records(conn, "q_waits", key)
    before = encode(found)
    previous_task = found.get(key, {}).get("task")
    found, notes = fold(((pos, event),), found)
    warnings(conn, pos, "wait", notes)
    if key in found and encode(found) != before:
        r = found[key]
        upsert(conn, "q_waits", dict(id=key, num=int(key[1:]), accepted_at=(r["accepted"] or {}).get("at"),
                                    added_pos=r["added_line"], ended_pos=r.get("ended_line"), last_pos=pos,
                                    **columns(r, WAIT_FIELDS), data=encode(r)))
        change(conn, pos, "wait", key)
        if r.get("item"):
            change(conn, pos, "item", r["item"])
        for task in {previous_task, r.get("task")} - {None}:
            change(conn, pos, "task", task)


def worker(conn, pos, event, fold, is_active, process_key, indexed_at):
    kind = event["kind"]
    run = event.get(kind) if kind in RUN_KINDS else None
    row = (conn.execute("SELECT id, data FROM worker_events WHERE kind = ? AND run_id = ? AND data IS NOT NULL",
                        (kind, run)).fetchone()
           if run else None)
    previous = {run: json.loads(row[1])} if row else {}
    notes, current, data = [], None, None
    dedupe = event.get("key")
    if run:
        folded, notes = fold(((pos, event),), previous)
        current = folded.get(run)
        warnings(conn, pos, kind, notes)
        if current is not None:
            if row:
                conn.execute("UPDATE worker_events SET data = NULL WHERE id = ?", (row[0],))
            data = current
            conn.execute("UPDATE worker_events SET active = ? WHERE kind = ? AND run_id = ? AND active != ?",
                         (bool(is_active(current)), kind, run, bool(is_active(current))))
    else:
        if kind == "review_round":
            dedupe = encode((event["session_id"], event["turn"], event.get("block", 0)))
            exists = conn.execute("SELECT 1 FROM worker_events WHERE kind = 'review_round' AND dedupe_key = ? "
                                  "AND data IS NOT NULL", (dedupe,)).fetchone()
            if not exists:
                data = fold(((pos, event),))[0]
        else:
            data = fold(((pos, event),))[0]
    evidence = event.get("evidence") or {}
    values = current or event
    name = values.get("name")
    # A launch confirmation supplies the thread ID for Codex and Gemini. The
    # current snapshot must still point to that ID if a later row was skipped.
    session = values.get("session_id") if kind == "launch" else event.get("session_id", values.get("session_id"))
    here = process_key(event.get("pid", values.get("pid")), event.get("proc_start", values.get("proc_start")))
    there = process_key(event.get("new_pid", evidence.get("pid")), event.get("new_proc_start", evidence.get("proc_start")))
    conn.execute("INSERT INTO worker_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (pos, kind, run, event.get("step"), bool(current and is_active(current)),
                  name.lower() if isinstance(name, str) else None,
                  values.get("launch") if kind == "escalation" else None,
                  session, event.get("new_session_id", evidence.get("session_id")),
                  *(here or (None, None)), *(there or (None, None)),
                  dedupe, indexed_at, encode(event), encode(data) if data is not None else None))
    change(conn, pos, kind, run or str(pos))
    return current


def attachment(conn, pos, event, fold, process_key):
    aid, step = event.get("id"), event["step"]
    existing = None if step in ("added", "ended") else conn.execute(
        "SELECT pos, data FROM q_attachments WHERE id = ? ORDER BY pos LIMIT 1", (aid,)).fetchone()
    rows = [(pos, event)]
    if existing:
        first, body = existing
        rows.insert(0, (first, json.loads(body)))
    folded, notes = fold(rows)
    warnings(conn, pos, "attachment", notes)
    if notes:
        return
    if step == "ended":
        conn.execute("INSERT INTO q_attachment_ended VALUES (?, ?, ?)", (event["agent_id"], pos, event["ts"]))
        change(conn, pos, "attachment_agent", event["agent_id"])
        return
    if step == "added":
        row = folded["rows"][0]
        process = row["agent"].get("process") or {}
        pid, proc_start = process_key(process.get("pid"), process.get("proc_start")) or (None, None)
        conn.execute("INSERT INTO q_attachments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (pos, aid, row["session_id"], row["from_session"], row["agent"]["id"], pid, proc_start,
                      row["nickname"], row["item"], row.get("under"), row.get("task"), row["bytes"], row["ts"],
                      bool(row.get("pin_only")), encode(row)))
        # Readers use the uploader key for claims derived from assignment spells.
        change(conn, pos, "attachment_agent", row["agent"]["id"])
        for domain, key in (("item", row["item"]), ("engagement", row.get("under")), ("task", row.get("task"))):
            if key is not None:
                change(conn, pos, domain, key)
    elif step in ("kept", "unkept"):
        conn.execute("INSERT INTO q_engagement_attachment_events VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (event["under"], aid, step, event.get("report"), pos, event["ts"], encode(folded[step][0])))
        change(conn, pos, "engagement", event["under"])
    elif step in ("ws_pinned", "ws_unpinned", "init_pinned", "init_unpinned"):
        scope = "workstream" if step.startswith("ws_") else "initiative"
        key = dict(scope_kind=scope, slug=event["slug"], attachment_id=aid)
        pinned, data = step.endswith("_pinned"), encode(folded[step][0])
        upsert(conn, "q_attachment_pins", dict(**key, pinned=pinned, pos=pos, at=event["ts"], data=data), key=tuple(key))
        conn.execute("INSERT INTO q_attachment_pin_events VALUES (?, ?, ?, ?, ?, ?)",
                     (pos, scope, event["slug"], aid, pinned, data))
        change(conn, pos, scope, event["slug"])
    else:
        conn.execute("INSERT OR IGNORE INTO q_attachment_links VALUES (?, ?, ?)", (aid, event["item"], pos))
        change(conn, pos, "item", event["item"])
    change(conn, pos, "attachment", aid)


def engagement_context(conn, eid, event):
    found = records(conn, "q_engagements", eid)
    if eid in found:
        record = found[eid]
        task = event.get("task")
        record["tasks"] = records(conn, "q_tasks", task) if task else {}
    if event["kind"] != "task_dependency" or event["step"] == "dropped":
        return found
    # The fold's cycle check can leave this engagement. Hydrate only the
    # dependency closure and the two endpoint tasks.
    todo = [event["on"]]
    seen = set()
    while todo:
        tid = todo.pop()
        if tid in seen:
            continue
        seen.add(tid)
        parent = tid.partition(".")[0]
        parent_record = found.get(parent)
        if parent_record is None:
            roots = records(conn, "q_engagements", parent)
            if not roots:
                continue
            parent_record = found.setdefault(parent, roots[parent])
            parent_record["tasks"] = {}
        if tid not in parent_record["tasks"]:
            parent_record["tasks"].update(records(conn, "q_tasks", tid))
        if tid in parent_record["tasks"]:
            todo.extend(parent_record["tasks"][tid]["depends_on"])
    return found


def engagement(conn, pos, event, fold, previous, last_assigned):
    tid = event.get("task")
    eid = event.get("engagement") or event.get("under") or tid.partition(".")[0]
    found = engagement_context(conn, eid, event)
    before = encode(found.get(eid))
    task_before = encode((found.get(eid) or {}).get("tasks", {}).get(tid))
    found, notes = fold(((pos, event),), found, previous, last_assigned)
    warnings(conn, pos, "engagement", notes)
    record = found.get(eid)
    if record is None:
        return None
    step = event["step"]
    changed = encode(record) != before
    if changed:
        tasks = record.pop("tasks")
        upsert(conn, "q_engagements", dict(id=eid, num=int(eid[1:]), last_pos=pos,
                                          closed_unasked=bool(record.get("closed_unasked")),
                                          **columns(record, ("state", "created_at", "state_at", "updated_at", "standalone_waits")),
                                          data=encode(record)))
        change(conn, pos, "engagement", eid)
        if tid in tasks and encode(tasks[tid]) != task_before:
            task = tasks[tid]
            upsert(conn, "q_tasks", dict(id=tid, engagement=eid, num=int(tid.rpartition(".t")[2]),
                                         **columns(task, ("state", "wait_only", "created_at", "state_at")), data=encode(task)))
            change(conn, pos, "task", tid)
            if step in ("assigned", "unassigned") or ("relay" in event and step == "linked"):
                task_spells(conn, eid, tid, task)
        if event["kind"] == "task_dependency":
            on = event["on"]
            if step == "added":
                conn.execute("INSERT OR IGNORE INTO q_task_deps VALUES (?, ?)", (tid, on))
            else:
                conn.execute("DELETE FROM q_task_deps WHERE task = ? AND depends_on = ?", (tid, on))
            change(conn, pos, "task", on)
        if not notes:
            engagement_links(conn, pos, event, eid, tid, (task_before, tasks.get(tid)))
    if event["kind"] == "engagement" and step == "assigned" and not notes:
        return pos, tid
    return None


def task_spells(conn, eid, tid, task):
    relays = {line: relay for relay, line in task["relay_spells"].items()}
    for spell in task["spells"]:
        # The permanent id can be the launch itself if the session arrives at
        # confirmation. Later sessions resolve through process and launch lineage.
        aid = spell["agent"]
        pid, proc = spell["process"] or (None, None)
        upsert(conn, "q_task_agents", dict(task=tid, agent_id=aid, assigned_pos=spell["line"], engagement=eid,
                                           session_id=aid, pid=pid, proc_start=proc, launch=spell["launch"],
                                           active=spell["off"] is None, ended_at=spell["off"], relay_id=relays.get(spell["line"]),
                                           data=encode(spell)),
               key=("task", "agent_id", "assigned_pos"))


def engagement_links(conn, pos, event, eid, tid, task_state):
    kind, step = event["kind"], event["step"]
    links = []
    if kind == "engagement_issue" and step == "removed":
        conn.execute("DELETE FROM q_engagement_links WHERE engagement = ? AND link_kind = 'issue' AND ref_id = ?",
                     (eid, event["issue"]))
    elif kind == "engagement_issue":
        links.append(("issue", event["issue"], event))
    elif kind == "engagement" and step == "opened":
        links.extend(("issue", ref, event) for ref in dict.fromkeys(event.get("issues", ())))
    elif kind == "engagement" and step == "linked":
        before, task = task_state
        if tid and len(task["links"]) == len((json.loads(before) or {}).get("links", ())):
            return  # refiling a relay updates its spell and keeps the original visible link
        field = next(key for key in ("item", "relay", "launch", "pr") if key in event)
        links.append((field, event[field], event))
    for field, ref, body in links:
        number = ref.rpartition("#")[2] if field in ("pr", "issue") else ""
        conn.execute("INSERT INTO q_engagement_links VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (eid, tid, field, ref, int(number) if number.isdecimal() and len(number) <= 18 else None,
                      pos, encode(body)))


def report(conn, pos, event, fold, target_engagement):
    rid = event["report"]
    found = records(conn, "q_reports", rid)
    before = encode(found)
    _, notes = fold(((pos, event),), by_id=found)
    warnings(conn, pos, "report", notes)
    if rid in found and encode(found) != before:
        r = found[rid]
        eid = target_engagement(r["target"])
        upsert(conn, "q_reports", dict(id=rid, engagement=eid, task=r["target"] if r["target"] != eid else None,
                                      num=int(rid.rpartition(".r")[2]), at=r["at"], pos=r["line"],
                                      last_pos=r["latest_line"], data=encode(r)))
        change(conn, pos, "report", rid)
        change(conn, pos, "engagement", eid)


def note(conn, pos, event, fold):
    nid, eid = event["note"], event["under"]
    already = conn.execute("SELECT 1 FROM q_engagement_notes WHERE id = ?", (nid,)).fetchone()
    parent = conn.execute("SELECT data FROM q_engagement_notes WHERE id = ? AND engagement = ?",
                          (event.get("re"), eid)).fetchone()
    older = [json.loads(parent[0])] if parent else []
    found, notes = fold(((pos, event),), {eid: older}, {nid} if already else set())
    warnings(conn, pos, "note", notes)
    if not already:
        r = found[eid][-1]
        conn.execute("INSERT INTO q_engagement_notes VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (nid, eid, int(nid.rpartition(".n")[2]), r["re"], r["at"], pos, encode(r)))
        change(conn, pos, "note", nid)
        change(conn, pos, "engagement", eid)
