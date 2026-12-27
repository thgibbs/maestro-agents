"""Status collection. Source adapters are supplied by the caller during extraction."""


def collect(sources, *, as_json, full_last, indexed_roster=False):
    upgrade_problem = sources.upgrade_store() if as_json else None  # #1006: before anything reads it
    read = {}  # #782: collect's terminal read, so mark_done finds Maestro's own Rex session in it, not in a second one
    if indexed_roster:
        read["queue_joins"] = sources.status_roster_joins
    report, ledger, facts = sources.collect(kinds=(sources.CODEX.KIND, sources.GEMINI.KIND), read=read)
    report["forwarder"] = sources.forwarder_view()
    merged = sources.merged_not_deployed(ledger, facts)
    engagements, read_state = sources.status_engagements(
        report, ledger, include_waits=as_json, indexed=indexed_roster,
    )
    done = sources.mark_done(report, ledger, terminals=read["terminals"], indexed=indexed_roster,
                             board_unreadable=read_state["board_unreadable"])
    report["seats"], report["seats_error"] = sources.seats_view(report, indexed=indexed_roster)
    report["work_marks"], report["work_marks_error"] = sources.marks_view()
    report["reviews"], report["reviews_error"] = sources.reviews_status_view()  # #737 PR 3: the PR cards' review state
    live = sources.live_status(fetch=not as_json)  # the owner asked, so fetch; the page's 30 s poll never does (r199)
    if as_json:
        groups = sources.status_groups(report)
        report = dict(report)
        report["groups"] = {name: [s["nickname"] for s in rows] for name, rows in groups.items()}
        names, names_problem = sources.load_names()
        report["names"] = names or []
        if names_problem:
            report["names_problem"] = names_problem
        pronouns = {entry["name"].lower(): entry["pronouns"] for entry in report["names"] if entry.get("pronouns")}
        report["can_shut_down"] = done
        report["needs_reading"] = [s["nickname"] for rows in groups.values() for s in rows if s["needs_reading"]]
        report["not_watched"] = [s["nickname"] for s in sources.not_watched_sessions(report)]  # #245
        report["merged_not_deployed"] = merged
        report["facts_mismatches"] = sources.facts_mismatches(facts)
        report["queue"] = sources.queue_summary(report, ledger, facts, agent_settings=True, indexed=indexed_roster)
        untriaged = report["queue"].pop("untriaged_sessions", None)
        unread = report["queue"].pop("unread_turns", None) or {}
        for session in report["sessions"]:
            nickname = session.get("nickname") or ""
            if nickname.lower() in pronouns:
                session["pronouns"] = pronouns[nickname.lower()]
            # The filter never hides a session with a finished turn nobody has triaged; unknown when the queue failed.
            session["untriaged"] = None if untriaged is None else untriaged.get(session["session_id"], 0)
            # #496: its turns still to read, every one, or None when that can't be told (the queue failed, its
            # transcript can't be read, or the walk stopped short): the page clears a push only on a list.
            session["unread_turns"] = unread.get(session["session_id"])
        report["engagements"] = engagements
        report["engagements_error"] = read_state["error"]
        if upgrade_problem:
            # An older store read as it is has no initiatives: say so, rather than show its work in no initiative.
            report["engagements_error"] = (f"the store couldn't be upgraded to version {sources.STORE_STARTUP_VERSION}, so "
                                           f"which initiative holds each engagement can't be shown: {upgrade_problem}")
        report["live"] = live
        if full_last:  # the page cuts its own preview, so Show all expands from this same read (#753)
            sources.with_full_last(report["sessions"])
        sources.status_attachments(report, indexed=True)
        sources.status_card_prs(report, ledger, indexed=indexed_roster)
        return report
    else:
        queue = sources.queue_summary(report, ledger, facts, indexed=indexed_roster)
        queue.pop("untriaged_sessions", None)
        queue.pop("unread_turns", None)
        return sources.render_status(report, merged, queue, engagements, live, read_state["unread"])
