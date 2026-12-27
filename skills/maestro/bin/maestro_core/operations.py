"""Bounded page entry points. The status lane exclusively owns its legacy sources.

The page's other readers use maestro_lib's separate module. No shared cache is
cleared under those readers, and no CLI parser or process-wide timing shim runs.
"""
from contextlib import nullcontext
from contextvars import ContextVar, copy_context
import json
import os
import sys
import threading
import time

from . import attachment_reads, initiatives, queue_reads, ref_body_reads, stats_reads, status, writes

_lane = threading.Lock()
deadline_at = ContextVar("page_status_deadline", default=None)
answer_metrics = ContextVar("open_items_answer_metrics", default=None)


def submit(pool, function, *args, **kwargs):
    """Each job needs a separate context, including work queued by another worker."""
    return pool.submit(copy_context().run, function, *args, **kwargs)


def remaining(limit=None):
    deadline = deadline_at.get()
    if deadline is None:
        return limit
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("status deadline")
    return left if limit is None else min(left, limit)


def page_status(sources, project, deadline):
    if not _lane.acquire(blocking=False):
        raise RuntimeError("status already running")
    token = deadline_at.set(deadline)
    reset = getattr(sources, "reset_status_caches", sources.reset_caches)
    scoped_fold = getattr(sources, "scoped_queue_fold", nullcontext)
    try:
        remaining()
        reset()
        with sources.kept_store_readers(), scoped_fold(), sources.status_read_scope(), sources.timing_run("ui:status") as run:
            if sources.check_project(expected=project) is not None:
                raise ValueError("status refused")
            try:
                result = status.collect(sources.status_sources(sources.live_status), as_json=True, full_last=True,
                                        indexed_roster=True)
                exit_code = 0
            except (sources.QueueRefused, sources.RelayRefused) as refusal:
                result = {"error": str(refusal), **refusal.details}
                exit_code, run["error"] = 1, str(refusal)
            result = sources.clean_tree(result)
            remaining()
            run["exit"] = exit_code
            return result
    finally:
        try:
            reset()
        finally:
            deadline_at.reset(token)
            _lane.release()


def _run_bounded(submit, fn, deadline, *, key=None):
    if submit is None:
        return fn()
    if key is not None:
        return submit(fn, deadline, key=key)
    return submit(fn, deadline)


def _check_access(sources, project, deadline, submit):
    def check_access():
        remaining()
        if sources.check_project(expected=project) is not None:
            return None
        owner = sources.owner_record()
        return (owner.get("name"), owner.get("coordinator"), owner.get("pronouns"))

    return _run_bounded(submit, check_access, deadline, key=("check_project", project))


def _run_timed_page_op(sources, timing_path, deadline, record_timing, body_fn, *, steps_box=None):
    token = deadline_at.set(deadline)
    started_wall = time.time()
    started_perf = time.perf_counter()
    exit_box = [None]  # its exit code, then, for a refused read, why
    try:
        remaining()
        if record_timing is None:
            with sources.timing_run(timing_path) as run:
                result, error = body_fn(exit_box)
                if exit_box[0] is not None:
                    run["exit"] = exit_box[0]
                if exit_box[1:]:
                    run["error"] = exit_box[1]
                return result, error
        try:
            return body_fn(exit_box)
        finally:
            ms = (time.perf_counter() - started_perf) * 1000
            steps = steps_box() if callable(steps_box) else (dict(steps_box) if steps_box else {})
            line = json.dumps(
                {
                    "t": round(started_wall, 3),
                    "path": timing_path,
                    "ms": round(ms, 1),
                    "exit": exit_box[0],
                    "pid": os.getpid(),
                    "steps": steps,
                    **({"error": exit_box[1]} if exit_box[1:] else {}),
                },
                separators=(",", ":"),
            ) + "\n"
            record_timing(lambda: sources.timing_write(line), deadline)
    finally:
        deadline_at.reset(token)


def page_initiative_detail(sources, project, slug, cache, deadline, *, submit=None, flight_scope=None, record_timing=None):
    """Guarded, generation-cached initiative detail read for the page."""
    def run_body(exit_box):
        owner_config = _check_access(sources, project, deadline, submit)
        if owner_config is None:
            return None, "initiative refused"
        try:
            checked_slug = sources.parse_initiative_ref(slug)
            store_path = sources.store_path()
            queue_path = sources.queue_path()

            def load_snapshot():
                remaining()
                with sources.kept_store_readers():
                    return initiatives.read_detail_snapshot(sources, checked_slug)

            snapshot = cache.get_or_load(
                store_path,
                queue_path,
                "initiative.detail",
                (checked_slug,),
                (store_path, owner_config),
                "page",
                load_snapshot,
                store_version=sources.STORE_VERSION,
                deadline=deadline,
                submit=submit,
                flight_scope=flight_scope,
            )
            remaining()

            attachment_ids = tuple(row["id"] for row in snapshot["attachments"])

            def load_present():
                remaining()
                return {aid for aid in attachment_ids if sources.view_attachment_present(aid)}

            present = _run_bounded(submit, load_present, deadline,
                                   key=("initiative_present", project, checked_slug, attachment_ids))
            remaining()
            result = initiatives.project_initiative_detail(sources, snapshot, present=present)
        except (sources.QueueRefused, sources.RelayRefused) as refusal:
            result = sources.clean_tree({"error": str(refusal), **refusal.details})
        remaining()
        exit_box[0] = 0
        return result, None

    return _run_timed_page_op(sources, "ui:initiative", deadline, record_timing, run_body)


def page_queue(sources, project, deadline, *, record_timing=None):
    """Guarded read of the open and parked items for the page (#1511)."""
    def run_body(exit_box):
        if sources.check_project(expected=project) is not None:
            return None, "queue refused"
        try:
            with sources.kept_store_readers():
                result = queue_reads.open_items_data(sources)
            problem = result["queue_file"]["error"]  # a store it couldn't read: a failed read, though it answers
            ended = [1, problem] if problem else [0]
        except (sources.QueueRefused, sources.RelayRefused) as refusal:
            result = {"error": str(refusal), **refusal.details}
            ended = [1, str(refusal)]
        result = sources.clean_tree(result)
        remaining()
        exit_box[:] = ended
        return result, None

    return _run_timed_page_op(sources, "ui:queue", deadline, record_timing, run_body)


def page_item(sources, project, item_id, cache, deadline, *, submit=None, flight_scope=None, record_timing=None):
    """Guarded `item <id> --json` read for refresh briefings and id cards."""
    def run_body(exit_box):
        owner_config = _check_access(sources, project, deadline, submit)
        if owner_config is None:
            return None, "item refused"
        store_path = sources.store_path()
        queue_path = sources.queue_path()
        try:
            live_queue_box = []

            def load_settled():
                remaining()
                live_queue_box.clear()
                with sources.kept_store_readers():
                    return queue_reads.read_settled_item_snapshot(sources, item_id, live_queue_box=live_queue_box)

            # Settled items are immutable per store generation; live items need fresh evidence.
            cached = cache.get_or_load(
                store_path,
                queue_path,
                "item.settled",
                (item_id,),
                (store_path, owner_config),
                "page",
                load_settled,
                store_version=sources.STORE_VERSION,
                deadline=deadline,
                submit=submit,
                flight_scope=flight_scope,
            )
            if cached is not None:
                result = cached
            else:
                reused_queue = live_queue_box[0] if live_queue_box else None

                def load_live():
                    remaining()
                    with sources.kept_store_readers():
                        return queue_reads.item_view_data(sources, item_id, memo=False, queue=reused_queue)

                result = sources.clean_tree(_run_bounded(submit, load_live, deadline))
        except (sources.QueueRefused, sources.RelayRefused) as refusal:
            result = sources.clean_tree({"error": str(refusal), **refusal.details})
        remaining()
        exit_box[0] = 0
        return result, None

    return _run_timed_page_op(sources, "ui:item", deadline, record_timing, run_body)


def page_board(sources, project, only, everything, deadline, *, submit=None, record_timing=None):
    """Guarded `board [--all | <eN>] --json` read for id cards and engagement views."""
    def run_body(exit_box):
        owner_config = _check_access(sources, project, deadline, submit)
        if owner_config is None:
            return None, "board refused"
        try:
            def load_board():
                remaining()
                with sources.kept_store_readers():
                    return queue_reads.board_view_data(sources, only=only, everything=everything)

            result = sources.clean_tree(_run_bounded(submit, load_board, deadline))
        except (sources.QueueRefused, sources.RelayRefused) as refusal:
            result = sources.clean_tree({"error": str(refusal), **refusal.details})
        remaining()
        exit_box[0] = 0
        return result, None

    return _run_timed_page_op(sources, "ui:board", deadline, record_timing, run_body)


def page_session_attachments(
    sources, project, session_id, cache, deadline, *, submit=None, flight_scope=None, record_timing=None
):
    """Guarded, generation-cached `attachments <sid> --json` with live on-disk `present` recheck."""
    def run_body(exit_box):
        owner_config = _check_access(sources, project, deadline, submit)
        if owner_config is None:
            return None, "attachments refused"
        store_path = sources.store_path()
        queue_path = sources.queue_path()
        try:
            def load_snapshot():
                remaining()
                with sources.kept_store_readers():
                    return attachment_reads.read_session_attachments_snapshot(sources, session=session_id, memo=False)

            snapshot = cache.get_or_load(
                store_path,
                queue_path,
                "attachments.session",
                (session_id,),
                (store_path, owner_config),
                "page",
                load_snapshot,
                store_version=sources.STORE_VERSION,
                deadline=deadline,
                submit=submit,
                flight_scope=flight_scope,
            )
            remaining()

            def check_present():
                remaining()
                return attachment_reads.read_present_ids(sources)

            present = _run_bounded(submit, check_present, deadline)
            remaining()
            result = sources.clean_tree(attachment_reads.apply_present_ids(snapshot, present))
        except (sources.QueueRefused, sources.RelayRefused) as refusal:
            result = sources.clean_tree({"error": str(refusal), **refusal.details})
        remaining()
        exit_box[0] = 0
        return result, None

    return _run_timed_page_op(sources, "ui:attachments", deadline, record_timing, run_body)


def page_ref_body(sources, project, ref, deadline, *, submit=None, record_timing=None):
    """Guarded `ref-body <ref> --json` lookup via `gh`, bounded by remaining deadline."""
    def run_body(exit_box):
        def load_ref():
            remaining()
            if sources.check_project(expected=project) is not None:
                return None, "ref-body refused"
            rem = remaining()
            view, problem = ref_body_reads.github_body_data(
                sources, ref, issue_or_pr=True, allow_not_found=True, timeout=rem
            )
            if problem is not None:
                return sources.clean_tree({"ref": ref, "error": problem}), None
            return sources.clean_tree(view), None

        result, error = _run_bounded(submit, load_ref, deadline)
        if error is not None:
            return None, error
        remaining()
        exit_box[0] = 0
        return result, None

    return _run_timed_page_op(sources, "ui:ref-body", deadline, record_timing, run_body)


def page_stats(
    sources,
    project,
    *,
    days=7,
    since=None,
    until=None,
    all_time=False,
    runtime_filter="all",
    role_filter="all",
    provider_filter="all",
    model_filter="all",
    deadline=None,
    submit=None,
    record_timing=None,
):
    """Guarded `stats --json` report on dedicated bulk capacity."""
    def run_body(exit_box):
        owner_config = _check_access(sources, project, deadline, submit)
        if owner_config is None:
            return None, "stats refused"
        try:
            def load_stats():
                remaining()
                with sources.kept_store_readers():
                    return stats_reads.stats_report_data(
                        sources,
                        days=days,
                        since=since,
                        until=until,
                        all_time=all_time,
                        runtime_filter=runtime_filter,
                        role_filter=role_filter,
                        provider_filter=provider_filter,
                        model_filter=model_filter,
                        memo=False,
                        check_deadline=remaining,
                    )

            result = sources.clean_tree(_run_bounded(submit, load_stats, deadline))
        except (sources.QueueRefused, sources.RelayRefused) as refusal:
            result = sources.clean_tree({"error": str(refusal), **refusal.details})
        remaining()
        exit_box[0] = 0
        return result, None

    return _run_timed_page_op(sources, "ui:stats", deadline, record_timing, run_body)


def _run_page_write(sources, project, timing_path, deadline, submit, record_timing, write_fn):
    """Run one guarded page write on the bounded mutation pool.

    Returns (result_dict, None) on commit, or (None, refusal_text) on domain refusal.
    TimeoutError and PoolSaturated propagate to the server adapter.
    """
    def run_body(exit_box):
        def do_write():
            rem = remaining()
            if sources.check_project(expected=project) is not None:
                return None, "write refused: project check failed", 2
            try:
                with sources.kept_store_readers():
                    result = write_fn(rem)
                return sources.clean_tree(result), None, 0
            except (sources.QueueRefused, sources.RelayRefused) as refusal:
                return None, sources.clean(str(refusal))[:300], getattr(refusal, "status", 2)

        result, refusal_error, code = _run_bounded(submit, do_write, deadline)
        exit_box[0] = code
        return result, refusal_error

    return _run_timed_page_op(sources, timing_path, deadline, record_timing, run_body)


def page_initiative_note(
    sources, project, slug, text, *, reply=None, owner_key=None, deadline=None, submit=None, record_timing=None
):
    """Guarded in-process `initiative note SLUG --note - --by-owner --json`."""
    return _run_page_write(
        sources,
        project,
        "ui:initiative-note",
        deadline,
        submit,
        record_timing,
        lambda rem: writes.initiative_note_data(
            sources,
            slug,
            text,
            reply=reply,
            by_owner=True,
            owner_key=owner_key,
            touch=False,
            wait=rem,
        ),
    )


def page_engagement_note(
    sources, project, eid, text, *, reply=None, owner_key=None, deadline=None, submit=None, record_timing=None
):
    """Guarded in-process `engage eN --note - --by-owner --json`."""
    return _run_page_write(
        sources,
        project,
        "ui:engagement-note",
        deadline,
        submit,
        record_timing,
        lambda rem: writes.engagement_note_data(
            sources,
            eid,
            text,
            reply=reply,
            by_owner=True,
            owner_key=owner_key,
            touch=False,
            wait=rem,
        ),
    )


def page_initiative_attachment_pin(
    sources,
    project,
    path,
    slug,
    *,
    caption=None,
    title=None,
    filename=None,
    owner_key=None,
    deadline=None,
    submit=None,
    record_timing=None,
):
    """Guarded in-process `attach FILE --initiative SLUG --by-owner --json` (#1394)."""
    return _run_page_write(
        sources,
        project,
        "ui:initiative-attachment-pin",
        deadline,
        submit,
        record_timing,
        lambda rem: writes.initiative_attachment_pin_data(
            sources,
            path,
            slug,
            caption=caption,
            title=title,
            filename=filename,
            owner_key=owner_key,
            touch=False,
            wait=rem,
            memo=False,
        ),
    )


def page_initiative_attachment_remove(
    sources, project, att_id, slug, *, owner_key=None, deadline=None, submit=None, record_timing=None
):
    """Guarded in-process `attachments --remove ID --initiative SLUG --by-owner --json` (#1394)."""
    return _run_page_write(
        sources,
        project,
        "ui:initiative-attachment-remove",
        deadline,
        submit,
        record_timing,
        lambda rem: writes.initiative_attachment_remove_data(
            sources,
            att_id,
            slug,
            by_owner=True,
            owner_key=owner_key,
            touch=False,
            wait=rem,
            memo=False,
        ),
    )


def page_open_items_source(sources, project, target, deadline, *, submit=None, record_timing=None):
    """Guarded in-process `open-items source <qN> --json` read."""
    def run_body(exit_box):
        owner_config = _check_access(sources, project, deadline, submit)
        if owner_config is None:
            return None, "open-items source refused"
        try:
            def load_source():
                remaining()
                with sources.kept_store_readers():
                    return queue_reads.open_items_source_data(sources, target, memo=False)

            result = sources.clean_tree(
                _run_bounded(submit, load_source, deadline, key=("open_items_source", project, target))
            )
        except (sources.QueueRefused, sources.RelayRefused) as refusal:
            return None, sources.clean(str(refusal))[:300]
        remaining()
        exit_box[0] = 0
        return result, None

    return _run_timed_page_op(sources, "ui:open-items-source", deadline, record_timing, run_body)


def page_open_items_history(sources, project, offset, deadline, *, submit=None, record_timing=None):
    """Guarded in-process `open-items history <offset> --json` read."""
    def run_body(exit_box):
        owner_config = _check_access(sources, project, deadline, submit)
        if owner_config is None:
            return None, "open-items history refused"
        try:
            def load_history():
                remaining()
                with sources.kept_store_readers():
                    return queue_reads.open_items_history_data(sources, offset, memo=False)

            result = sources.clean_tree(_run_bounded(submit, load_history, deadline))
        except (sources.QueueRefused, sources.RelayRefused) as refusal:
            return None, sources.clean(str(refusal))[:300]
        remaining()
        exit_box[0] = 0
        return result, None

    return _run_timed_page_op(sources, "ui:open-items-history", deadline, record_timing, run_body)


def _snapshot_answer_steps(live_timings):
    steps = {}
    if "pool_wait_ms" in live_timings:
        steps["queue wait"] = [1, live_timings["pool_wait_ms"]]
    lock_started = live_timings.get("lock_wait_started")
    if lock_started is not None:
        steps["lock wait"] = [1, round((time.perf_counter() - lock_started) * 1000, 1)]
    elif "lock_wait_ms" in live_timings:
        steps["lock wait"] = [1, live_timings["lock_wait_ms"]]
    return steps


def summarize_open_items_answer_outcome(is_batch, count, parsed, error):
    """Compute (outcome, saved, changed, refused) consistently for HTTP and late-complete logs."""
    if error or parsed is None:
        if isinstance(error, dict):
            if error.get("code") == "busy":
                return "busy", 0, 0, 0
            if error.get("code") == "decision_changed":
                return "changed", 0, count, 0
        return "refused", 0, 0, count
    if is_batch and isinstance(parsed, dict) and isinstance(parsed.get("results"), list):
        results = parsed["results"]
        saved = sum(1 for r in results if isinstance(r, dict) and r.get("status") == "saved")
        changed = sum(1 for r in results if isinstance(r, dict) and r.get("status") == "changed")
        refused = len(results) - saved - changed
        outcome = (
            "saved" if saved == len(results)
            else "partial" if saved > 0
            else "changed" if changed > 0 and refused == 0
            else "refused"
        )
        return outcome, saved, changed, refused
    return "saved", 1, 0, 0


def page_open_items_answer(
    sources, project, payload, *, owner_key=None, deadline=None, submit=None, record_timing=None
):
    """Guarded in-process `open-items answer --by-owner --json` write preserving refusal `code` and live timings."""
    shared = answer_metrics.get()
    live_timings = shared if shared is not None else {}
    started_wall = time.time()
    started_perf = time.perf_counter()
    http_timed_out = threading.Event()
    is_batch = isinstance(payload, dict) and "answers" in payload
    count = len(payload["answers"]) if is_batch and isinstance(payload.get("answers"), list) else 1

    def run_body(exit_box):
        queued_at = time.perf_counter()

        def do_write():
            pool_wait_ms = round((time.perf_counter() - queued_at) * 1000, 1)
            live_timings["pool_wait_ms"] = pool_wait_ms
            worker_exit = [None]
            worker_result = [None]
            worker_error = [None]
            worker_completed = [False]
            try:
                rem = remaining()
                lock_wait = getattr(sources, "LOCK_WAIT_SECONDS", 10)
                wait = lock_wait if rem is None else min(rem, lock_wait)
                if sources.check_project(expected=project) is not None:
                    worker_exit[0] = 2
                    worker_error[0] = {"error": "write refused: project check failed"}
                    worker_completed[0] = True
                    return None, worker_error[0], 2
                try:
                    with sources.kept_store_readers():
                        result = writes.open_items_answer_data(
                            sources, payload, owner_key=owner_key, touch=False, wait=wait, timings=live_timings
                        )
                    cleaned = sources.clean_tree(result)
                    worker_exit[0] = 0
                    worker_result[0] = cleaned
                    worker_completed[0] = True
                    return cleaned, None, 0
                except (sources.QueueRefused, sources.RelayRefused) as refusal:
                    err = {"error": sources.clean(str(refusal))[:300]}
                    if getattr(refusal, "busy", False):
                        err["code"] = "busy"
                    else:
                        code = getattr(refusal, "details", {}).get("code")
                        if code in ("decision_changed", "evidence_unavailable"):
                            err["code"] = code
                    status = getattr(refusal, "status", 2)
                    worker_exit[0] = status
                    worker_error[0] = err
                    worker_completed[0] = True
                    return None, err, status
            finally:
                if http_timed_out.is_set():
                    final_ms = round((time.perf_counter() - started_perf) * 1000, 1)
                    final_steps = _snapshot_answer_steps(live_timings)
                    lock_val = live_timings.get("lock_wait_ms")
                    lock_field = f"lock_wait_ms={lock_val}" if lock_val is not None else "lock_wait_ms=none"
                    if worker_completed[0]:
                        outcome, saved, changed, refused = summarize_open_items_answer_outcome(
                            is_batch, count, worker_result[0], worker_error[0]
                        )
                    else:
                        outcome, saved, changed, refused = "error", 0, 0, 0
                    sys.stderr.write(
                        f"maestro-ui: open-items answer late-complete exit={worker_exit[0]} "
                        f"outcome={outcome} count={count} saved={saved} changed={changed} refused={refused} "
                        f"{lock_field} total_ms={final_ms}\n"
                    )
                    line = json.dumps(
                        {
                            "t": round(started_wall, 3),
                            "path": "ui:open-items-answer:late",
                            "ms": final_ms,
                            "exit": worker_exit[0],
                            "outcome": outcome,
                            "count": count,
                            "saved": saved,
                            "changed": changed,
                            "refused": refused,
                            "pid": os.getpid(),
                            "steps": final_steps,
                        },
                        separators=(",", ":"),
                    ) + "\n"
                    if record_timing is not None:
                        record_timing(lambda: sources.timing_write(line), None)
                    else:
                        sources.timing_write(line)

        try:
            result, refusal_obj, code = _run_bounded(submit, do_write, deadline)
        except TimeoutError:
            http_timed_out.set()
            raise
        exit_box[0] = code
        return result, refusal_obj

    return _run_timed_page_op(
        sources,
        "ui:open-items-answer",
        deadline,
        record_timing,
        run_body,
        steps_box=lambda: _snapshot_answer_steps(live_timings),
    )


def page_settings(sources, project, deadline, *, submit=None, record_timing=None):
    """Guarded in-process `settings --json` read for the page."""
    def run_body(exit_box):
        def load_settings():
            remaining()
            if sources.check_project(expected=project) is not None:
                return None, "settings refused", 2
            try:
                view = sources.settings_view()
                view["join_wait"] = writes.join_wait_view(sources, project)
                view["trakker_session"] = writes.trakker_session_view(sources, project, settings=True)
                view["trakker_name"] = writes.trakker_name_view(sources, project)
                return sources.clean_tree(view), None, 0
            except (sources.OwnerProblem, sources.QueueRefused, sources.RelayRefused) as refusal:
                return None, sources.clean(str(refusal))[:300], getattr(refusal, "status", 2)

        result, error, code = _run_bounded(submit, load_settings, deadline)
        exit_box[0] = code
        return result, error

    return _run_timed_page_op(sources, "ui:settings", deadline, record_timing, run_body)


def page_save_settings(sources, project, payload, *, owner_key=None, login=None, deadline=None, submit=None,
                       record_timing=None, running=None):
    """Guarded in-process owner-only save of machine or project settings. running: the running agents' names, for Trakker's."""
    def save(_rem):
        if "join_wait_minutes" in payload:
            return writes.save_join_wait(sources, project, payload, owner_key=owner_key, login=login)
        if "trakker_session" in payload:
            return writes.save_trakker_session(sources, project, payload, owner_key=owner_key, login=login)
        if "trakker_name" in payload:
            return writes.save_trakker_name(sources, project, payload, running, owner_key=owner_key, login=login)
        view = writes.save_settings_data(sources, payload, owner_key=owner_key)
        view["join_wait"] = writes.join_wait_view(sources, project)
        view["trakker_session"] = writes.trakker_session_view(sources, project, settings=True)
        view["trakker_name"] = writes.trakker_name_view(sources, project)
        return view

    return _run_page_write(
        sources,
        project,
        "ui:settings-save",
        deadline,
        submit,
        record_timing,
        save,
    )
