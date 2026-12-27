"""Shared session and initiative attachment list operations for CLI and page adapters."""
import os


def read_session_attachments_snapshot(sources, *, session=None, turn=None, item=None, memo=False):
    """Read immutable DB rows for `attachments [SESSION] [--turn T] [--item qN] --json`."""
    projected = sources.read_indexed_attachments(session, item, turn)
    if projected is None:
        queue = sources.load_queue(memo=memo)
        if queue["error"]:
            raise sources.QueueRefused(f"can't read the queue file: {queue['error']}")
        if turn is not None:
            sources.key_part(turn, "turn")
        if item is not None and not sources.ITEM_ID.fullmatch(item):
            raise sources.QueueRefused(f"{item} isn't a queue item id such as q3")
        rows = sources.rows_for_session(session, queue) if session else list(queue["attachments"]["rows"])
        if item is not None:
            rows = [
                row for row in rows
                if row["item"] == item or item in queue["attachments"]["links"].get(row["id"], [])
            ]
    else:
        queue, rows = projected
    shown = []
    for row in reversed(rows):  # newest first
        if turn is not None and turn != row["turn"]:
            continue
        shown.append(sources.attachment_public(row, queue, present=False))
    return {
        "attachments": shown,
        "store": os.path.abspath(sources.attachments_dir()),
        "queue_file": sources.queue_file_report(queue),
        "github_calls": 0,
    }


def read_initiative_attachments_snapshot(sources, slug, *, memo=False):
    """Read immutable DB rows for `attachments --initiative SLUG --json` (#1394)."""
    problem = sources.initiative_slug_problem(slug)
    if problem:
        raise sources.QueueRefused(problem)
    projected = sources.read_initiative_attachment_pins(slug)
    if projected is None:
        state, store_problem = sources.read_store_state()
        if store_problem:
            raise sources.QueueRefused(f"can't read initiatives: {store_problem}")
        if not state.get("initiatives_known"):
            raise sources.QueueRefused("initiatives aren't available in this store")
        if not any(i["slug"] == slug for i in state["initiatives"]):
            raise sources.QueueRefused(f"{slug} isn't an initiative. See initiative list", status=1)
        queue = sources.load_queue(memo=memo)
        if queue["error"]:
            raise sources.QueueRefused(f"can't read the queue file: {queue['error']}")
        entries = sources.initiative_attachments_map(queue).get(slug) or []
    else:
        queue, entries = projected
    shown = [sources.initiative_attachment_public(entry, queue, present=False) for entry in entries]
    return {
        "initiative": slug,
        "attachments": shown,
        "store": os.path.abspath(sources.attachments_dir()),
        "queue_file": sources.queue_file_report(queue),
        "github_calls": 0,
    }


def apply_present_ids(snapshot, present):
    """Return a copy of an attachment snapshot with live on-disk `present` flags applied."""
    rows = [dict(row, present=(row.get("id") in present)) for row in snapshot["attachments"]]
    return dict(snapshot, attachments=rows)


def read_present_ids(sources):
    """Read on-disk attachment IDs, returning empty set on AttachRefused."""
    try:
        return sources.present_ids(sources.store_dir())
    except sources.AttachRefused:
        return set()


def session_attachments_data(sources, *, session=None, turn=None, item=None, memo=False):
    """Full `attachments [SESSION] [--turn T] [--item qN] --json` payload with live `present` flags."""
    snapshot = read_session_attachments_snapshot(sources, session=session, turn=turn, item=item, memo=memo)
    present = scoped_present_ids(sources, snapshot) if session or item is not None or turn is not None else read_present_ids(sources)
    return apply_present_ids(snapshot, present)


def scoped_present_ids(sources, snapshot):
    return {row["id"] for row in snapshot["attachments"] if sources.view_attachment_present(row["id"])}


def initiative_attachments_data(sources, slug, *, memo=False):
    """Full `attachments --initiative SLUG --json` payload with live `present` flags."""
    snapshot = read_initiative_attachments_snapshot(sources, slug, memo=memo)
    return apply_present_ids(snapshot, scoped_present_ids(sources, snapshot))
