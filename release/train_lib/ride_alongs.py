"""Quiet owner receipts. These rows never enter the controller's notification outbox."""

import hashlib
import json
from datetime import timedelta

from .common import parse_ts


HOURS = {"write_approved": 1, "write_rejected": 24}


def record(store, kind, at, *, write_id=None, event_id=None, details=None):
    expires = parse_ts(at) + timedelta(hours=HOURS.get(kind, 4))
    cutoff = expires.strftime("%Y-%m-%dT%H:%M:%SZ")
    store.conn.execute("DELETE FROM ride_alongs WHERE expires <= ?", (at,))
    return store.insert("ride_alongs", ts=at, expires=cutoff, kind=kind,
                        write_id=write_id, event_id=event_id, details=json.dumps(details or {}, sort_keys=True))


def pending(store, at):
    """A bounded snapshot. Reading it neither spends a row nor sends a notification."""
    from .sender import write_proposal_token

    cursor = store.conn.execute("""
        SELECT r.id, r.ts, r.expires, r.kind, r.event_id, r.write_id, r.details, w.state, w.proposed_at, w.hash
        FROM ride_alongs r LEFT JOIN writes w ON w.id = r.write_id
        WHERE r.expires > ? AND (
            r.write_id IS NULL
            OR (r.kind = 'write_approved' AND w.state IN ('approved', 'launching'))
            OR (r.kind = 'write_rejected' AND w.state = 'rejected')
            OR (r.kind = 'write_started' AND w.state IN ('running', 'succeeded', 'failed', 'unknown')))
        ORDER BY r.ts, r.id LIMIT 250
    """, (at,))
    receipts = [{"id": f"{store.uuid}:{ident}", "at": ts, "expires": expiry, "kind": kind,
             "event_id": event, "write_id": write, "details": json.loads(details), "write_state": state,
             "write_token": write_proposal_token(proposed_at, write_hash)}
                for ident, ts, expiry, kind, event, write, details, state, proposed_at, write_hash in cursor]
    return deploy_history(store, receipts)


def deploy_history(store, receipts):
    ids = [row["event_id"] for row in receipts if row["event_id"] is not None]
    if not ids:
        return receipts
    first = min(ids)
    anchor = store.conn.execute("""
        SELECT max(id) FROM events
        WHERE id < ? AND event = 'merge' AND json_extract(body, '$.phase') = 'started'
          AND coalesce(json_extract(body, '$.join'), 0) = 0
    """, (first,)).fetchone()[0]
    start = anchor or first
    offset = store.conn.execute("SELECT count(*) FROM events WHERE id < ?", (start,)).fetchone()[0]
    rows = store.conn.execute("SELECT id, kind, state, body FROM events WHERE id >= ? ORDER BY id", (start,))
    events, notices = [], {}
    for index, (ident, kind, state, body) in enumerate(rows, offset):
        if kind != "train" and (kind, state) != ("item", "deployed"):
            continue
        event = json.loads(body)
        events.append((ident, event))
        item_deployed = kind == "item" and event.get("by") == "captain" and not event.get("reconciled")
        deploy_failed = (kind == "train" and event.get("event") == "deploy" and event.get("phase") == "failed"
                         and event.get("by", "captain") == "captain")
        if item_deployed or deploy_failed:
            # The watch reads the same ordered raw lines via train events, without their database IDs.
            ref = f"ledger:{index}:{hashlib.sha256(body.encode('utf-8')).hexdigest()}"
            notices[ident] = [("deployed" if item_deployed else "ledger_failed", ref)]
    for cause, kind, delivery in store.conn.execute("""
        SELECT cause_event_id, notice_kind, delivery_id FROM outbox
        WHERE audience = 'owner' AND cause_event_id >= ? AND state = 'sent' AND delivery_id IS NOT NULL
          AND notice_kind IN ('deployed', 'train_complete', 'wave_failed', 'pin_failed')
    """, (first,)):
        notices.setdefault(cause, []).append((kind, delivery))
    return bind_deploy_receipts(receipts, events, notices)


def member_finished(event, pin, repo, later):
    pinned_sha = (pin.get("pins") or {}).get(repo)
    if (not pinned_sha or event.get("by") != "captain" or event.get("reconciled")
            or event.get("item") not in (pin.get("members") or {}).get(repo, ())):
        return False
    # The runner records the item at the actual production SHA before finishing the repo at its pin.
    for _, step, step_pin in later:
        if step_pin is not pin or step.get("event") == "abandon":
            break
        if step.get("event") == "deploy" and step.get("repo") == repo and step.get("phase") in ("started", "finished", "failed"):
            return step["phase"] == "finished" and step.get("sha") == pinned_sha
    return False


def bind_deploy_receipts(receipts, events, notices):
    """Match by the ledger's train instance and pin, never by a reused wave number alone."""
    from .trainstate import pin_id

    by_event, by_train = {}, {}
    train, wave, pin = None, None, None
    for ident, event in events:
        kind, phase = event.get("event"), event.get("phase")
        if kind == "merge" and phase == "started":
            if not event.get("join") or wave != event.get("wave"):
                train, wave = ident, event.get("wave")
            pin = None
        if train is None:
            continue
        if event.get("wave") not in (None, wave):
            continue
        if kind == "pin":
            pin = event
        by_event[ident] = train
        by_train.setdefault(train, []).append((ident, event, pin))

    kept = []
    for row in receipts:
        since = row["event_id"]
        if since is None or since not in by_event:
            kept.append(row)
            continue
        kind, details = row["kind"], row["details"]
        wanted_pin, wanted_shas = details.get("pin"), details.get("shas", {})
        repos = details.get("repos", ())
        whole, partial, stale = [], {}, False
        train_events = by_train[by_event[since]]
        for position, (ident, event, pin) in enumerate(train_events):
            if ident <= since:
                continue
            if kind != "wave_abandoned":
                if event.get("event") == "abandon" or (wanted_pin and pin and pin_id(pin) != wanted_pin):
                    stale = True
                    break
            if pin is None or any((pin.get("pins") or {}).get(repo) != sha for repo, sha in wanted_shas.items()):
                continue
            for notice, delivery in notices.get(ident, ()):
                failed_pin = notice == "pin_failed" and event.get("event") == "pin" and event.get("clean") is False
                failed_deploy = (notice == "ledger_failed" and event.get("sha")
                                 and event["sha"] == (pin.get("pins") or {}).get(event.get("repo")))
                if kind != "wave_abandoned" and (notice in ("train_complete", "wave_failed") or failed_pin or failed_deploy):
                    whole.append(delivery)
                elif notice == "deployed":
                    repo = event.get("repo") or (event.get("item") or "").partition("#")[0]
                    if repo in repos and (
                            (event.get("sha") or event.get("deploy_sha")) == (pin.get("pins") or {}).get(repo)
                            or member_finished(event, pin, repo, train_events[position + 1:])):
                        partial.setdefault(repo, []).append(delivery)
        if not stale:
            kept.append(dict(row, outcome_notices=whole, repo_outcomes=partial))
    return kept
