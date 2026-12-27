"""Incremental item fold (Layer 1, pure, side-effect-free).

Maintains the exact same fold state as ledger.fold() across append-only item events:
ordinary appends are O(1), PR-note worktree absorptions are O(items).

Stdlib only, and nothing from train_lib but project.REPO_KEY.
"""

import hashlib
import json
import os
import re

from .project import REPO_KEY

FINISHED_STATES = ("deployed", "dropped")
# States that end an item. Noted under a bare name the ledger has folded into an open PR, one
# would land on the PR itself and end it (#147).
ALIAS_FINISH_STATES = ("merged", "deployed", "dropped")
BOARD_ORDER = ("ready", "pr-open", "building", "blocked", "merged", "deployed", "dropped")
# Fields an event may set; a later event overrides only the fields it carries.
EVENT_FIELDS = ("session", "worktree", "state", "after", "eta", "note", "by", "merge_sha", "deploy_sha")
# Always used with fullmatch: "$" alone would accept a trailing newline.
PR_ITEM = re.compile(rf"({REPO_KEY})#([0-9]+)")


def is_pr_item(item):
    return PR_ITEM.fullmatch(item) is not None


def repo_of(key):
    match = PR_ITEM.fullmatch(key)
    return match.group(1) if match else None


def is_finished_record(record, key, merge_only_repos=()):
    state = record.get("state")
    if state in FINISHED_STATES:
        return True
    return state == "merged" and repo_of(key) in merge_only_repos


def filter_board_rows(rows, show_all=True, merge_only_repos=()):
    """Filter canonical all=True board rows for all=False client-side without mutating cached rows."""
    if show_all:
        return [dict(row, waits_on=list(row["waits_on"])) if "waits_on" in row else dict(row) for row in rows]
    merge_only = set(merge_only_repos)
    out = []
    for row in rows:
        if is_finished_record(row, row["item"], merge_only):
            continue
        out.append(dict(row, waits_on=list(row["waits_on"])) if "waits_on" in row else dict(row))
    return out


def build_board_rows(items, aliases, show_all=True, merge_only_repos=()):
    """Pure Layer 1 board row builder matching board.board_items()."""
    merge_only = set(merge_only_repos)
    rows = []
    for record in items.values():
        if not show_all and is_finished_record(record, record["item"], merge_only):
            continue
        row = {k: (list(v) if isinstance(v, list) else v) for k, v in record.items()}
        pending = []
        after = record.get("after") or []
        if isinstance(after, list):
            for dep in after:
                dep_key = aliases.get(dep, dep)
                dep_record = items.get(dep_key)
                if dep_record is None:
                    pending.append(f"{dep}?")
                elif dep_record.get("state") != "deployed" and not (
                    dep_record.get("state") == "merged" and is_finished_record(dep_record, dep_key, merge_only)
                ):
                    pending.append(dep)
        row["waits_on"] = pending
        rows.append(row)

    def rank(row):
        state = row.get("state")
        return BOARD_ORDER.index(state) if state in BOARD_ORDER else len(BOARD_ORDER)

    rows.sort(key=lambda row: (rank(row), row["last_ts"]))
    return rows


def moving_wave(items, aliases, trains):
    """Event-only wave-in-flight projection matching maestro_cli.train_in_flight():
    returns {'wave': N, 'status': 'merging'|'merged'|'deploying'} or None.
    Returns None once a deploy fails (a failed wave waits for owner Abandon and moves nothing)."""
    wave = None
    for event in trains:
        if event.get("kind") != "train":
            continue
        name, phase = event.get("event"), event.get("phase")
        if name == "merge" and phase == "started":
            if (event.get("join") is True and wave is not None and wave["wave"] == event.get("wave")
                    and wave["merged"] and not wave["deploys"] and not wave["abandoned"] and not wave["requested"]):
                wave.update(items=list(event.get("items") or []), finished=False)
            else:
                wave = {
                    "wave": event.get("wave"),
                    "items": list(event.get("items") or []),
                    "finished": False,
                    "merged": False,
                    "requested": bool(event.get("requested")),
                    "deploys": False,
                    "closed": False,
                    "failed": False,
                    "abandoned": False,
                }
        elif wave is None:
            continue
        elif name == "merge":
            wave.update(finished=True, merged=True)
        elif event.get("wave") != wave["wave"]:
            continue
        elif name == "abandon":
            wave["abandoned"] = True
        elif name == "deploy" and phase == "closed":
            wave["closed"] = True
        elif name == "deploy" and phase == "failed":
            wave["failed"] = True
        elif name == "deploy" and phase != "held":
            wave["deploys"] = True
    if wave is None or wave["abandoned"] or wave["closed"] or wave["failed"]:
        return None
    if not wave["deploys"] and not wave["requested"]:
        still_open = []
        for item in wave["items"]:
            key = aliases.get(item, item)
            state = (items.get(key) or {}).get("state")
            if state == "merged" or (state == "ready" and not wave["finished"]):
                still_open.append(item)
        if not still_open:
            return None
    status = "deploying" if wave["deploys"] else "merged" if wave["finished"] else "merging"
    return {"wave": wave["wave"], "status": status}


def deploy_phase(state, phase):
    """The last deploy event of this phase in a wave_state, or None."""
    return next((event for event in reversed(state["deploys"]) if event.get("phase") == phase), None)


def current_hold(state):
    """The held event this wave's deploy last stopped on, while nothing has happened since."""
    last = state["last"] if state else None
    if last and last.get("event") == "deploy" and last.get("phase") == "held":
        return last
    return None


def is_window_held(state):
    """Whether this wave is currently held for a repo's quiet window (and not settled). A live-checkout update never
    counts: its whole deploy reads the local checkout, so nothing joins it."""
    if state is None or state["abandoned"] or state["started"].get("live_update"):
        return False
    if deploy_phase(state, "closed") or deploy_phase(state, "failed"):
        return False
    hold = current_hold(state)
    return bool(hold and hold.get("window"))


def resuming_window_join(state):
    """Whether this wave's last start is a window join (is_window_held) that hasn't finished merging."""
    return not state["finished"] and state["started"].get("window_join") is True


def requested_join(state):
    """What a window join's start carries of the owner's requested deploy (#1479): the request, the repos of it still to
    deploy and the commit each is pinned at. Those keep that pin (kept_pins). A repo of it that has deployed is an
    ordinary one from here, and with all of them deployed so is the wave: {}, as for any other."""
    started = state["started"]
    if not started.get("requested"):
        return {}
    done = {event.get("repo") for event in state["deploys"] if event.get("phase") == "finished"}
    repos = [repo for repo in started.get("repos") or [] if repo not in done]
    if not repos:
        return {}
    pins = (state["pin"] or {}).get("pins") or started.get("shas") or {}
    return {"requested": True, "repos": repos, "reason": started.get("reason"),
            "shas": {repo: pins[repo] for repo in repos if repo in pins}}


def kept_pins(state):
    """{repo: SHA} the wave's next pin keeps as they are: a requested deploy's, once other repos' PRs joined it. It ships
    the commit the owner asked for, wherever that repo's main has moved during its window."""
    started = state["started"]
    return dict(started.get("shas") or {}) if started.get("requested") and started.get("window_join") is True else {}


def joins(state, event):
    """Does this `merge started` add items to the wave state before it? Only one that says
    so, for the same wave, after it finished merging, and either before any repo started
    deploying or while the wave is held for a quiet window (or resuming a window join). The owner's
    requested deploy takes only the window's joins.
    A restart of the same number is never read as one: a ws-only wave leaves no train, so
    the next train's wave 1 would look like a join of it."""
    return (event.get("join") is True and state is not None and state["wave"] == event.get("wave")
            and state["merged_at"] is not None and not state["abandoned"]
            and not deploy_phase(state, "closed") and not deploy_phase(state, "failed")
            and (is_window_held(state) or resuming_window_join(state)
                 or (not state["deploys"] and not state["started"].get("requested"))))


def wave_states(trains):
    """Each `merge started` in order, with what happened until the next one. A join's
    start carries the wave on: its items join, it merges again and needs a new pin, and
    merged_at, when it first finished merging, stays where it was, and so does join_wait, the
    minutes its first start stored (#1333; None for a start from before, which waits 30)."""
    states = []
    state = None
    for event in trains:
        name = event["event"]
        if name == "merge" and event.get("phase") == "started" and joins(state, event):
            state.update(started=event, finished=False, pin=None, last=event)  # left_out stays: a join adds to the wave
        elif name == "merge" and event.get("phase") == "started":
            state = {"wave": event.get("wave"), "started": event, "finished": False, "merged_at": None, "pin": None,
                     "override": None, "deploy_now": None, "publish_consent": None, "deploys": [], "holds": [],
                     "abandoned": None, "last": event, "blocked": [], "skipped": [], "reasons": {},
                     "join_wait": event.get("join_wait_minutes")}
            states.append(state)
        elif state is None:
            continue
        elif name == "merge":
            state["finished"] = True
            state["merged_at"] = state["merged_at"] or event.get("ts")
            state["last"] = event
            # What the merge step left out of the wave (#152), from the finished event's own lists. One that merged in
            # a later finish (a join, or a rerun) is back in.
            if event.get("phase") == "finished":
                # An item the finish names in any list leaves the others: its latest word is the one that counts.
                said = {item for field in ("merged", "blocked", "skipped") for item in event.get(field) or []}
                blocked_before = set(state["blocked"])
                for field in ("blocked", "skipped"):
                    state[field] = [item for item in state[field] if item not in said] + list(event.get(field) or [])
                reasons = event.get("reasons") if isinstance(event.get("reasons"), dict) else {}
                # A dead run re-reports an item it blocked as skipped ("reads blocked here"): the block's own reason stays.
                again = {k for k in event.get("skipped") or [] if k in state["reasons"] and k not in (event.get("blocked") or [])
                         and k in blocked_before}
                state["reasons"] = {**{k: v for k, v in state["reasons"].items() if k not in said or k in again},
                                    **{k: v for k, v in reasons.items() if k not in again}}
        elif (name not in ("pin", "go", "override", "deploy-now", "publish-consent", "deploy", "abandon")
              or event.get("wave") != state["wave"]):
            continue
        elif name == "go":
            continue  # from before approval was the go: it means nothing now
        else:
            if name not in ("override", "deploy-now", "publish-consent"):
                # What the deploy last did, or what voided it. An override, deploy-now or publish-consent
                # changes neither, so a hold before one still stands until the deploy runs again.
                state["last"] = event
            if name == "pin":
                # An override and a deploy-now name their pin, so a new pin drops them.
                state["pin"] = event
            elif name == "override":
                state["override"] = event
            elif name == "deploy-now":
                state["deploy_now"] = event
            elif name == "publish-consent":
                state["publish_consent"] = event
            elif name == "deploy" and event.get("phase") == "held":
                # A wait, not a step: deploys stays what started, finished, failed or closed.
                state["holds"].append(event)
            elif name == "deploy":
                state["deploys"].append(event)
            else:
                state["abandoned"] = event
    return states


def wave_state(trains):
    """The wave `train merge` last started and what has happened to it since, or None."""
    states = wave_states(trains)
    return states[-1] if states else None


def pin_id(pin):
    """Names one recorded pin, so an override can say which it answers. The time is part
    of it: any later pin gets a new id, even for the same SHAs, as its checks may differ."""
    body = {field: pin.get(field) for field in ("ts", "wave", "pins", "members", "clean")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()[:8]


def active_wave(items, aliases, trains, statuses=None, merge_only_repos=()):
    """Canonical facts-aware active-wave projection shared by controller (trainstate.active_train)
    and Layer 1 read_client fallback."""
    statuses = statuses or {}
    merge_only = set(merge_only_repos)
    state = wave_state(trains)
    if state is None or state["abandoned"] or deploy_phase(state, "closed"):
        return None
    started = state["started"]
    requested = ({"requested": True, "repos": list(started.get("repos") or []), "reason": started.get("reason")}
                 if started.get("requested") else {})
    failed = deploy_phase(state, "failed")
    if failed:
        return {"wave": started.get("wave"), "ts": started.get("ts"), "status": "failed",
                "items": list(started.get("items", [])), "open": list(failed.get("items", [])),
                "failed_repo": failed.get("repo"), **requested}
    still_open = []
    for item in started.get("items", []):
        key = aliases.get(item, item)
        record = items.get(key, {})
        record_state = record.get("state")
        if key.partition("#")[0] in requested.get("repos", ()):
            if not is_finished_record(record, key, merge_only):
                still_open.append(key)
        elif record_state == "ready" and not state["finished"]:
            still_open.append(key)
        elif (record_state == "merged" and not is_finished_record(record, key, merge_only)
              and (state["deploys"] or statuses.get(key) != "deployed")):
            still_open.append(key)
    if not still_open and not state["deploys"] and not requested:
        return None
    status = "merging" if not state["finished"] else "deploying" if state["deploys"] else "merged"
    active = {"wave": started.get("wave"), "ts": started.get("ts"), "status": status,
              "items": list(started.get("items", [])), "open": still_open, **requested}
    if state["merged_at"]:
        active["merged_at"] = state["merged_at"]
    if state["pin"]:
        # So a captain that restarted can tell what the wave is waiting for.
        active.update(pins=state["pin"]["pins"], clean=state["pin"]["clean"])
        if not state["pin"]["clean"]:
            active["pin_id"] = pin_id(state["pin"])
    hold = current_hold(state)
    if hold:
        active["held"] = {field: hold.get(field) for field in ("repo", "reason", "wait_until", "window", "waiting_on")}
    return active


def active_train_reason(active):
    if active["status"] == "failed":
        return (f"train active: wave {active['wave']}'s deploy failed in {active.get('failed_repo')}; it holds until "
                f"`train abandon --wave {active['wave']} --reason TEXT`")
    if active.get("requested"):
        return (f"train active: wave {active['wave']}, the owner's requested deploy of "
                f"{', '.join(active['repos'])}, is not closed")
    return f"train active: wave {active['wave']} is not closed ({', '.join(active['open'])})"


def normalize_path(path):
    return os.path.normpath(os.path.abspath(path))


def find_absorbable(items, worktree):
    """Every bare-name item still in flight at this worktree, in insertion order."""
    target = normalize_path(worktree)
    matches = []
    for key, record in items.items():
        if is_pr_item(key) or record.get("state") in FINISHED_STATES:
            continue
        if "worktree" in record and normalize_path(record["worktree"]) == target:
            matches.append(key)
    return matches


def merge_records(key, parts):
    """Combine (record, positions) pairs: per field, the latest event that set it wins."""
    record = {
        "item": key,
        "first_ts": min(part[0]["first_ts"] for part in parts),
        "last_ts": max(part[0]["last_ts"] for part in parts),
    }
    positions = {}
    for part_record, part_positions in parts:
        for field, position in part_positions.items():
            if field not in positions or position > positions[field]:
                positions[field] = position
                record[field] = part_record[field]
    return record, positions


def state_since(history):
    """The ts at which the last run of equal states began, or None."""
    since, previous = None, object()
    for _, ts, state in history:
        if state != previous:
            since, previous = ts, state
    return since


def is_pr_move(event):
    return event.get("note") == "maestro pr move" and bool(event.get("session")) and is_pr_item(event["item"])


class FoldState:
    """Append-only item fold state matching ledger.fold()."""

    def __init__(self):
        self.items = {}
        self.moves = {}  # PR -> last explicit assignment, independent of who reports progress
        self.positions = {}  # item key -> {field: index of the event that last set it}
        self.aliases = {}  # absorbed bare name -> PR item that absorbed it
        # item key -> [(index, ts, state)] for each event that set state. On a
        # rename the histories interleave, and state_since is recomputed from the
        # combined history so it always belongs to the run that set the state.
        self.histories = {}
        self.next_index = 0

    def apply(self, event):
        """Apply one event to the fold. Non-item events (kind != 'item') are ignored."""
        kind = event.get("kind")
        if kind is not None and kind != "item":
            return
        index = self.next_index
        self.next_index += 1
        key = self.aliases.get(event["item"], event["item"])
        # Only an event that names the PR itself may absorb. An event under an
        # absorbed bare name still updates the PR item, but never absorbs.
        if is_pr_item(event["item"]) and "worktree" in event:
            absorbed = find_absorbable(self.items, event["worktree"])
            if absorbed:
                keys = ([key] if key in self.items else []) + absorbed
                parts = [(self.items.pop(k), self.positions.pop(k)) for k in keys]
                self.items[key], self.positions[key] = merge_records(key, parts)
                self.histories[key] = sorted(entry for k in keys for entry in self.histories.pop(k, []))
                self.items[key].pop("state_since", None)
                since = state_since(self.histories[key])
                if since is not None:
                    self.items[key]["state_since"] = since
                for bare in absorbed:
                    self.aliases[bare] = key
        record = self.items.setdefault(key, {"item": key, "first_ts": event["ts"]})
        record_positions = self.positions.setdefault(key, {})
        if "state" in event:
            self.histories.setdefault(key, []).append((index, event["ts"], event["state"]))
            if event["state"] != record.get("state"):
                # When the state last changed value; a re-note of the same
                # state leaves it alone.
                record["state_since"] = event["ts"]
            record["head"] = event.get("head") if event["state"] == "ready" else None
            record_positions["head"] = index
            # #1482: the train's own block (a failed merge of an approved PR), not a worker's: kept as head is.
            record["train_blocked"] = True if event["state"] == "blocked" and event.get("by") == "captain" else None
            record_positions["train_blocked"] = index
            if event["state"] in ALIAS_FINISH_STATES:
                record["finished_ts"] = event["ts"]  # kept if it's reopened: what stood before then is over (#505)
                record_positions["finished_ts"] = index
        if "eta" in event:
            # Same index as eta itself, so a merge always takes both from one event.
            record["eta_ts"] = event["ts"]
            record_positions["eta_ts"] = index
        # Maestro's pr move uses a guarded train note. Keep its marker in history only.
        if is_pr_move(event):
            self.moves[key] = event["session"]
            event = {k: v for k, v in event.items() if k != "note"}
        for field in EVENT_FIELDS:
            if field in event:
                value = event[field]
                record[field] = list(value) if isinstance(value, list) else value
                record_positions[field] = index
        record["last_ts"] = event["ts"]

    def apply_many(self, events):
        for event in events:
            self.apply(event)

    def snapshot(self):
        """Return a fresh (items, aliases) copy with moves applied and cleared heads removed."""
        items_out = {}
        for key, record in self.items.items():
            copied = {k: (list(v) if isinstance(v, list) else v) for k, v in record.items()}
            if copied.get("head") is None:
                copied.pop("head", None)
            if copied.get("train_blocked") is None:
                copied.pop("train_blocked", None)
            if key in self.moves:
                copied["session"] = self.moves[key]
            items_out[key] = copied
        return items_out, dict(self.aliases)
