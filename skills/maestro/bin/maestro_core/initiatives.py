"""Initiative show and detail projection shared by CLI and page adapters."""

from . import initiative_members


def _validate_queue(sources, queue):
    if queue["error"]:
        raise sources.QueueRefused(f"can't read the queue file: {queue['error']}")
    if queue.get("engagement_skips"):
        raise sources.QueueRefused(f"{queue['engagement_skips']} damaged engagement rows in the queue could hide work")


def _validate_store_for_initiatives(sources, conn):
    if conn is not None and sources.store_versions(sources.store_meta(conn), sources.store_path())[0] < sources.INITIATIVES_VERSION:
        # Earlier schemas use different table and column names.
        raise sources.QueueRefused(
            f"the store isn't upgraded to version {sources.STORE_VERSION} yet, so its initiatives can't be shown. "
            "Upgrade separately if below version 29, then run status --json; then try again"
        )


def _earlier_engagements(sources, engagements, state, engagement_ids, now):
    return [
        {
            "id": eid,
            "title": record["title"],
            "state": record["state"],
            "ended_at": record["state_at"],
        }
        for eid in engagement_ids
        if (record := engagements.get(eid))
        and not sources.shown_under_initiatives(record, now=now)
        and not record.get("standalone_waits")
    ]


def _initiative_attachments(sources, queue, slug, engagement_ids, present):
    """Combine initiative-pinned files with engagement-kept files, newest first."""
    pinned = sources.initiative_attachments_map(queue).get(slug) or []
    by_id = {}
    for entry in pinned:
        by_id[entry["row"]["id"]] = sources.initiative_attachment_entry_view(entry, present)
    files = sources.initiative_kept_files(sources.kept_attachments(queue), engagement_ids)
    for row in files.values():
        if row["id"] not in by_id:
            view = sources.attachment_entry_view(row, present)
            view["pinned"] = False
            by_id[row["id"]] = view
    return sorted(by_id.values(), key=lambda r: r.get("at") or "", reverse=True)


def build_initiatives_view(sources, conn, queue, report, ledger, slug, *, overview=None, detail_links=None, members=None):
    """One project initiative (full CLI view)."""
    pr_refs = sources.ledger_pr_refs(ledger) if sources.ledger_whole(ledger) else None
    train_whole = sources.ledger_whole(ledger) and pr_refs is not None
    ledger_rows = (
        {row["item"]: row for row in ledger.get("items") or [] if isinstance(row, dict) and row.get("item")}
        if train_whole
        else {}
    )
    board = sources.board_view(queue, report, ledger)
    board_tasks = {t["id"]: t for eng in board.get("engagements") or [] for t in eng.get("tasks") or []}
    state, evidence = overview if overview is not None else (sources.store_state(conn), queue)
    links = sources.task_pr_links(detail_links if detail_links is not None else state["work_links"])
    record = sources.known_initiative(conn, slug)
    section = sources.initiative_projection(
        state, evidence, sources.status_open_waits(evidence, report),
        sessions=report["sessions"],
    )
    initiative = next(row for row in section["rows"] if row["slug"] == slug)
    initiative.update({k: record[k] for k in ("plan", "status", "status_at")})
    # Use every current filing, including older engagements outside the visible window, plus pinned files.
    present = sources.present_ids(sources.store_dir())
    initiative["attachments"] = _initiative_attachments(sources, queue, slug, initiative["engagement_ids"], present)

    def task_view(tid, task):
        in_initiative = slug in state["filing_initiatives"].get(tid.partition(".")[0], [])
        board_task = board_tasks.get(tid) or {}
        return {
            "id": tid,
            "title": task["title"],
            "state": board_task.get("state", task["state"]),
            "prs": sources.task_prs(links.get(tid, []), in_initiative, board_task, ledger_rows, train_whole, pr_refs),
        }

    by_initiative, _ = sources.engagements_by_initiative(queue, state, [slug], task_view)
    recent = by_initiative[slug]
    earlier = _earlier_engagements(
        sources, queue["engagements"] if members is None else members, state, initiative["engagement_ids"],
        sources.parse_time(section["as_of"]),
    )
    return {
        **{key: value for key, value in section.items() if key != "rows"},
        "initiatives": [
            {
                **initiative,
                "engagements": recent,
                "earlier": earlier,
                "log": sources.initiative_history(conn, slug),
                "notes": sources.initiative_notes(conn, slug),
            }
        ],
        "train_whole": train_whole,
        "queue_file": sources.queue_file_report(queue),
        "store": sources.store_path(),
    }


def show(sources, target):
    """Full CLI `initiative show` using shared validation and projection."""
    slug = sources.parse_initiative_ref(target)

    def verify(conn):
        indexed = sources.indexed_initiative_show_available(conn)
        if not indexed:
            _validate_queue(sources, sources.load_queue(conn))
        _validate_store_for_initiatives(sources, conn)
        sources.known_initiative(conn, slug)
        return indexed

    indexed = sources.store_read(verify)
    read = {"queue_joins": sources.status_roster_joins} if indexed else None
    report, ledger, _facts = sources.collect(kinds=(sources.CODEX.KIND, sources.GEMINI.KIND), terminals=False, read=read)

    def build_consistent(conn):
        if indexed and sources.indexed_initiative_show_available(conn):
            queue, overview, links, members = sources.read_indexed_initiative_show(conn, slug, report, ledger)
            _validate_queue(sources, queue)
            return build_initiatives_view(sources, conn, queue, report, ledger, slug, overview=overview, detail_links=links,
                                          members=members)
        fresh_queue = sources.load_queue(conn)
        _validate_queue(sources, fresh_queue)
        return build_initiatives_view(sources, conn, fresh_queue, report, ledger, slug)

    return sources.store_read(build_consistent)


def read_detail_snapshot(sources, slug):
    """Database-only portion of initiative detail for the page cache.

    Shares every store, schema, queue, membership, attachment and redaction
    rule with CLI `initiative show` without running terminal/train collection
    or per-task PR views. Strips local source_path before caching.
    """
    slug = sources.parse_initiative_ref(slug)

    def read(conn):
        meta = sources.store_meta(conn) if conn is not None else {}
        problem = sources.queue_store_problem(conn, meta)
        if problem:
            raise sources.QueueRefused(f"can't read the queue file: {problem}")
        _validate_store_for_initiatives(sources, conn)
        if conn is not None and int(meta["version"]) >= initiative_members.VERSION:
            sources.queue_projection_cursor(conn, sources.queue_next_id(conn, meta))
            damaged = conn.execute("SELECT count FROM q_watch_damage WHERE kind = 'join_skips'").fetchone()
            _validate_queue(sources, {"error": None, "engagement_skips": damaged[0] if damaged else 0})
            record = sources.known_initiative(conn, slug)
            queue, engagement_ids, engagements_raw = indexed_detail_inputs(sources, conn, slug)
        else:
            queue = sources.load_queue(conn, memo=False) if conn is not None else sources.load_queue(memo=False)
            _validate_queue(sources, queue)
            record = sources.known_initiative(conn, slug)
            state = sources.store_state(conn)
            engagement_ids = sorted(eid for eid, slugs in state["filing_initiatives"].items() if slug in slugs)
            engagements_raw = {}
            for eid in engagement_ids:
                eng = queue["engagements"].get(eid)
                if eng is not None:
                    tasks = eng.get("tasks") or {}
                    engagements_raw[eid] = detail_engagement(
                        sources, eid, eng["title"], eng["state"], eng["state_at"],
                        eng.get("standalone_waits"), tasks and all(t.get("wait_only") for t in tasks.values()),
                    )
        attachments = _initiative_attachments(sources, queue, slug, engagement_ids, set())
        snapshot = {
            "slug": record["slug"],
            "plan": record["plan"],
            "status": record["status"],
            "status_at": record["status_at"],
            "notes": sources.initiative_notes(conn, slug),
            "log": sources.initiative_history(conn, slug),
            "attachments": attachments,
            "engagement_ids": engagement_ids,
            "engagements_raw": engagements_raw,
        }
        return sources.clean_tree(snapshot)

    return sources.store_read(read)


def detail_engagement(sources, eid, title, state, at, standalone, wait_only):
    return {"id": eid, "title": title, "state": state, "state_at": at,
            "ended_at": at if state in sources.ENGAGEMENT_ENDED else None,
            "standalone_waits": bool(standalone), "wait_only_all": bool(wait_only)}


def indexed_detail_inputs(sources, conn, slug):
    ids, records = indexed_detail_members(sources, conn, slug)
    pins = sources.read_scoped_attachment_pins(conn, "initiative", slug)
    queue = {
        "attachments": {"init_pinned": [pin for pin, _ in pins], "rows": [upload for _, upload in pins]},
        "_indexed_kept": {eid: sources.read_kept_attachment_claims(conn, eid) for eid in ids},
    }
    return queue, ids, records


def indexed_detail_members(sources, conn, slug):
    rows = conn.execute(
        "SELECT m.engagement, json_extract(e.data, '$.title'), e.state, e.state_at, e.standalone_waits, "
        "EXISTS(SELECT 1 FROM q_tasks WHERE engagement = e.id) AND "
        "NOT EXISTS(SELECT 1 FROM q_tasks WHERE engagement = e.id AND wait_only = 0) "
        "FROM q_initiative_members AS m "
        "LEFT JOIN q_engagements AS e ON e.id = m.engagement WHERE m.slug = ? ORDER BY m.engagement", (slug,),
    )
    ids, records = [], {}
    for eid, title, state, at, standalone, wait_only in rows:
        ids.append(eid)
        if state is not None:
            records[eid] = detail_engagement(sources, eid, title, state, at, standalone, wait_only)
    return ids, records


def project_initiative_detail(sources, snapshot, *, now=None, present=None):
    """Response-time projection of a cached initiative detail snapshot.

    Rechecks recent/earlier time boundaries and on-disk attachment presence on
    every call so cache hits never serve stale cutoffs or file presence.
    """
    now = now or sources.now_utc()
    present = sources.present_ids(sources.store_dir()) if present is None else present
    raw = snapshot["engagements_raw"]
    recent = []
    for eid in sorted(raw, key=lambda item: int(item[1:])):
        rec = raw[eid]
        if rec["standalone_waits"] or not sources.shown_under_initiatives(rec, now) or rec["wait_only_all"]:
            continue
        recent.append({
            "id": rec["id"],
            "title": rec["title"],
            "state": rec["state"],
            "ended_at": rec["ended_at"],
        })
    earlier = [
        {
            "id": eid,
            "title": rec["title"],
            "state": rec["state"],
            "ended_at": rec["state_at"],
        }
        for eid in snapshot["engagement_ids"]
        if (rec := raw.get(eid)) and not sources.shown_under_initiatives(rec, now) and not rec["standalone_waits"]
    ]
    attachments = [dict(row, present=row["id"] in present) for row in snapshot["attachments"]]
    notes = [{k: note.get(k) for k in ("id", "text", "by", "at", "re")} for note in snapshot["notes"]]
    log = [{k: entry.get(k) for k in ("revision", "at", "by", "changed")} for entry in snapshot.get("log") or []]
    return {
        "initiatives": [
            {
                "slug": snapshot["slug"],
                "plan": snapshot["plan"],
                "status": snapshot["status"],
                "status_at": snapshot["status_at"],
                "notes": notes,
                "log": log,
                "attachments": attachments,
                "engagements": recent,
                "earlier": earlier,
            }
        ]
    }
