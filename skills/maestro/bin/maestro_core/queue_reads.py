"""Shared queue, item, and board read operations for CLI and page adapters."""
from concurrent.futures import ThreadPoolExecutor


def queue_view_data(sources, *, memo=True):
    """Build the active queue shared by the CLI and page."""
    def render(queue, joins):
        report, ledger, facts = sources.collect(kinds=(sources.CODEX.KIND,), read={"queue": queue, "queue_joins": joins})
        view = sources.queue_view(report, ledger, facts, queue)
        view.pop("untriaged_sessions", None)
        view.pop("unread_turns", None)
        return view
    with sources.scoped_recent_turns():
        return sources.read_queue_view(render, memo=memo)


def open_items_data(sources):
    """The open and parked items as the page shows them (#1511), from one database snapshot. Nothing here looks at
    agents, PRs, the ledger or the facts: `maestro queue` and `maestro check` do, for what moved since an item opened."""
    queue = sources.read_open_items()
    ordered = []
    for item, group in sources.ordered_open(queue["items"]):
        public = dict(sources.safe_public(item), group=group)
        if "broken" not in public:
            # The turns the store has, as its projection matches them: with no first turn given, a transcript is read.
            item = dict(item, opening_turn_first=item.get("opening_turn_first") or item.get("opening_turn"))
            public["attachments"] = [
                sources.attachment_public(row, queue, present=sources.view_attachment_present(row["id"]))
                for row in sources.open_item_attachment_rows(item, queue)]
        ordered.append(public)
    return {"queue": ordered,
            "parked": [sources.safe_public(item) for item in queue["items"].values() if item["state"] == "parked"],
            "queue_file": sources.queue_file_report(queue)}


def item_view_data(sources, item_id, *, memo=True, queue=None):
    """Build `item <id> --json` payload using shared validation and evidence."""
    def render(queue, joins):
        if queue["error"]:
            raise sources.QueueRefused(queue["error"])
        item = sources.live_item(queue, item_id)
        if item["state"] == "settled":
            public = sources.safe_public(item)
        else:
            report, ledger, facts = sources.collect(kinds=(sources.CODEX.KIND,),
                                                    read={"queue": queue, "queue_joins": joins})
            public = sources.safe_public(item, sources.queue_evidence(queue, report, ledger, facts)[item_id])
        return {"item": public, "queue_file": sources.queue_file_report(queue), "github_calls": 0}
    with sources.scoped_recent_turns():
        if queue is not None:
            return render(queue, None)
        return sources.read_queue_view(render, memo=memo, item_id=item_id)


def read_settled_item_snapshot(sources, item_id, *, live_queue_box=None):
    """Return settled item payload if item is settled (immutable in DB), else None.

    When live_queue_box is provided and the item is still live, appends the loaded queue
    snapshot so the caller can reuse it without folding the queue again.
    """
    def render(queue, joins):
        if queue["error"]:
            raise sources.QueueRefused(queue["error"])
        item = sources.live_item(queue, item_id)
        if item["state"] != "settled":
            if joins is None and live_queue_box is not None:
                live_queue_box.append(queue)
            return None
        return sources.clean_tree({
            "item": sources.safe_public(item),
            "queue_file": sources.queue_file_report(queue),
            "github_calls": 0,
        })
    return sources.read_queue_view(render, item_id=item_id, point_only=True)


def board_view_data(sources, *, only=None, everything=False):
    """Build `board [--all | <eN>] --json` view shared by CLI and page."""
    from .operations import remaining

    if only is not None and not sources.ENGAGEMENT_ID.fullmatch(only):
        raise sources.QueueRefused(f"{only} isn't an engagement id such as e1")

    def read_board():
        if everything and only is None:
            engagements = []
            view = sources.read_indexed_board_history(engagements.extend)
            if view is not None:
                return dict(view, engagements=engagements)
        preload_ledger = only is None or sources.store_has_engagement(only)
        ledger_pool = ThreadPoolExecutor(max_workers=1) if preload_ledger else None
        parent_timing = getattr(sources.TIMING, "run", None)
        ledger_fut, ledger_steps = None, None
        try:
            if ledger_pool is not None:
                ledger_fut, ledger_steps = sources._submit_timed_ledger(
                    ledger_pool, list(parent_timing["stack"]) if parent_timing is not None else []
                )
            indexed = sources.read_indexed_board(only) if only is not None or not everything else None
            if indexed is not None:
                queue, joins, finish = indexed
            else:
                queue = sources.load_board_queue(only) if only is not None else sources.load_queue(memo=True)
                joins = None
            if only is not None and not queue["error"] and only not in queue["engagements"]:
                raise sources.QueueRefused(f"{only} isn't an engagement", status=1)
            selected = (
                [queue["engagements"][only]]
                if only is not None and only in queue["engagements"]
                else [r for r in queue["engagements"].values() if everything or not sources.engagement_folded(r)]
            )
            keyed = selected + (
                sources.dependency_records(selected, queue["engagements"], sources.dependents_index(queue["engagements"]))
                if only is not None and not queue["error"]
                else []
            )
            agent_keys = (
                sources.board_agent_keys(keyed, queue["launches"], queue.get("escalations"), queue.get("reports"))
                if not queue["error"]
                else (set(), set())
            )
            read = {
                "queue": queue,
                "queue_joins": joins,
                "extra_pids": agent_keys[1],
                "ledger_future": ledger_fut,
                "session_filter": agent_keys if only is not None and not queue["error"] else None,
            }
            report, ledger, _facts = sources.collect(
                kinds=(sources.CODEX.KIND, sources.GEMINI.KIND), terminals=False, read=read
            )
        finally:
            if ledger_pool is not None:
                ledger_pool.shutdown(wait=True)
            sources._merge_recorded_steps(parent_timing, ledger_steps)
        for session in report["sessions"]:
            if session["liveness"]["alive"] is True and session["state"] not in sources.SESSION_UNREAD:
                session["state"] = sources.AGENT_LIVE
        cache = (
            {"starts": read["starts"], "starts_pids": set(read["starts_pids"])}
            if "starts" in read
            else None
        )
        if indexed is not None:
            queue = finish(report, ledger)
        view = sources.board_view(queue, report, ledger, everything=everything, only=only, cache=cache)
        return view

    with sources.scoped_recent_turns():
        for _ in range(2):
            remaining()
            try:
                return read_board()
            except sources.QueueViewChanged:
                continue
        raise sources.QueueRefused("The queue changed during the board read. Try again.")


def open_items_source_data(sources, target, *, memo=True):
    """Shared `open-items source <qN> --json` read."""
    def render(queue, _joins):
        if queue["error"]:
            raise sources.QueueRefused(queue["error"])
        return sources.board_source(sources.live_item(queue, target))
    return sources.read_queue_view(render, memo=memo, item_id=target or "", point_only=True, include_waits=False)


def open_items_history_data(sources, offset, *, memo=True):
    """Shared `open-items history <offset> --json` read."""
    def render(queue, read_page):
        if queue["error"]:
            raise sources.QueueRefused(queue["error"])
        raw = str(offset if offset is not None else "0")
        if not sources.re.fullmatch(r"[0-9]{1,8}", raw):
            raise sources.QueueRefused("Bad page offset")
        start = int(raw)
        return read_page(start) if read_page else sources.board_history(queue, start)
    return sources.read_queue_view(render, memo=memo, history=True)
