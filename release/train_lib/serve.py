"""What the owner API shares (ReleaseServer: the owner and the facts refresh), and the reads and offers it answers
with (approve_offer and the rest). The controller serves the owner API on its owner socket only (owner_socket.py),
which the Maestro page's server calls once it has checked who is asking: the controller has no HTTP server.
`train serve --url` prints the Maestro page's address the controller recorded (docs/owner-api.md)."""

import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from contextlib import closing
from datetime import datetime, timedelta, timezone

from . import maestro_state
from .common import (
    HOOK, PROJECT, facts_error_path, facts_snapshot_path, parse_ts, pin_sidecar_path, read_json_object,
    serve_info_path,
)
from .ledger import (
    APPROVABLE_STATES, FULL_SHA, absorb_hold, fold, hold_text, is_pr_item,
    read_ledger_ids, read_train_events,
)
from .project import ProjectError, read_project_file
from .trainstate import (
    active_train, current_hold, deploy_phase, pin_deploy_now, pin_id, pin_override, wave_state, wave_states,
)
from .failures import scrub
from .pin import BATCH_WAIT_MINUTES, OVERRIDE_REPOS, batch_pending, chain_facts, join_excluded, utc_now, without_held


# ---------------------------------------------------------------------------
# What the owner API shares. Reads come from the store (through the ledger's event source) and the facts snapshot,
# and never touch GitHub.

SERVE_DEFAULT_PORT = 8787
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1")
SERVE_HOST_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")
REFRESH_MIN_SECONDS = 60
PAGE_BODY_CLIP = 20000
REVIEWS_WAIT_SECONDS = 2  # for a lock on Maestro's store: its readers don't wait on its writers (WAL)


def snapshot_failure(snapshot):
    """Why the last facts run couldn't publish, unless something as new has been since."""
    failure = read_json_object(facts_error_path())
    if not failure or not isinstance(failure.get("reason"), str):
        return None
    failed, published = parse_ts(failure.get("as_of")), parse_ts((snapshot or {}).get("as_of"))
    if published is not None and (failed is None or failed <= published):
        return None
    return failure["reason"]


def read_pin_sidecar(pin):
    """What `train pin` saved for this pin: what it ships, the hook's checks and its riders."""
    sidecar = read_json_object(pin_sidecar_path(pin))
    if sidecar and sidecar.get("pin_id") == pin and isinstance(sidecar.get("prompt"), str):
        return sidecar
    return None


def read_reviews():
    """{PR: the states of its Maestro reviews, oldest first}, or, as text, why they can't be read (#1644). One decided
    ready whose worker hasn't reported the tested commit is "waiting", not finished. They're in Maestro's own store, maestro.db beside its queue, found as bin/maestro finds it. Read only."""
    try:
        queue = os.environ.get("MAESTRO_QUEUE")
        if queue:
            folder = os.path.dirname(os.path.abspath(queue))
        else:
            where = os.path.dirname(PROJECT.path)
            folder = maestro_state.folder(os.path.basename(where), read_project_file(PROJECT.path),
                                          os.path.dirname(where), os.path.expanduser("~"))
        path = os.path.join(folder, maestro_state.STORE_FILE)
        with closing(sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro", uri=True, timeout=REVIEWS_WAIT_SECONDS)) as conn:
            rows = conn.execute("SELECT repo, pr, state, finish FROM reviews WHERE pr IS NOT NULL ORDER BY id").fetchall()
    except (ProjectError, maestro_state.StateFolderUnknown, sqlite3.Error) as error:
        return f"review records can't be read: {error}"
    reviews = {}
    for repo, number, state, finish in rows:
        if state == "finished" and maestro_state.review_waits_for_head(finish):
            state = "waiting"
        reviews.setdefault(f"{repo}#{number}", []).append(state)
    return reviews


def review_problem(record, reviews):
    """Why the item's Maestro review keeps it from being approved, or None: its newest review has finished and no other
    is open or waiting for a decision. A PR no worker opened (no session) gets no review, so having none holds it only
    for a worker's. A push after a finished review needs no other."""
    if isinstance(reviews, str):
        return reviews
    states = reviews.get(record["item"], [])
    if "open" in states or "capped" in states:
        return "review not finished"
    if not states:
        return "review not requested yet" if record.get("session") else None
    return {"finished": None, "waiting": "review decided, waiting for its worker to report the tested commit"}.get(
        states[-1], "review stopped before it finished")


def read_page_data(fold_snapshot=None):
    """One read of everything the owner API's state shows. The ledger is current; PR facts are as of the snapshot."""
    # In the controller, the record and its ids in one read (#817 review): the failed deploy's event:N is the one the
    # rest of the page describes, never a later failure's.
    if fold_snapshot is not None:
        numbered, items, aliases = fold_snapshot
        events = [event for _id, event in numbered if event.get("kind") == "item"]
        trains = [event for _id, event in numbered if event.get("kind") != "item"]
    else:
        numbered = read_ledger_ids()
        if numbered is None:
            events, trains = read_train_events()
        else:
            events = [event for _id, event in numbered if event.get("kind") == "item"]
            trains = [event for _id, event in numbered if event.get("kind") != "item"]
        items, aliases = fold(events)
    # The last push is independent of the approved head, which carries across pushes.
    pushes = {event["item"]: event for event in events
              if event.get("item") in items and "state" not in event and event.get("head")}
    state = wave_state(trains)
    failed = deploy_phase(state, "failed") if state else None
    failure_event = next((f"event:{event_id}" for event_id, event in numbered or () if event is failed), None) if failed else None
    snapshot = read_json_object(facts_snapshot_path())
    rows = {}
    for row in (snapshot or {}).get("items") or []:
        if isinstance(row, dict) and isinstance(row.get("item"), str):
            rows[row["item"]] = row
    statuses = {key: row.get("github") for key, row in rows.items()}
    return {"items": items, "aliases": aliases, "trains": trains, "pushes": pushes, "snapshot": snapshot, "rows": rows,
            "reviews": read_reviews(),
            "details": (snapshot or {}).get("release_details") or {}, "state": state, "failure_event": failure_event,
            "active": active_train(items, aliases, trains, statuses), "now": datetime.now(timezone.utc)}


def approve_offer(record, row, items, approved, reviews):
    """(head to approve, None), or (None, why not): the same test the owner API's state and its
    approve read. approved is the controller's {item: approved head} of current owner approvals:
    "already approved" reads the approvals table, not the folded ready. An approval carries
    across a push, so an item approved at an older head isn't offered again. reviews is read_reviews()."""
    key, state = record["item"], record.get("state")
    if not is_pr_item(key):
        return None, "no PR yet"
    if state not in APPROVABLE_STATES:
        return None, f"it is {state}"
    if row is None:
        return None, "not in the facts snapshot yet, so refresh"
    if row.get("github") != "open":
        return None, f"GitHub status is {row.get('github') or 'unknown'}"
    head = row.get("head_oid")
    if not isinstance(head, str) or not FULL_SHA.fullmatch(head):
        return None, "the snapshot has no head for it, so refresh"
    if key in approved:
        return None, "already approved"
    if not record.get("worktree"):
        return None, "no worktree recorded, so a merge would block it"
    hold = absorb_hold(items, key)
    if hold:
        return None, hold_text(key, hold)
    problem = review_problem(record, reviews)
    if problem:
        return None, problem
    if key.startswith("maestro#") and not os.path.isfile(os.path.expanduser("~/.cache/maestro-full-runs/" + head)):
        return None, f"full run not finished at {head[:7]}"
    if row.get("is_draft"):
        return None, "it is a draft"
    return head, None


def wave_settled(state):
    return bool(state["abandoned"] or deploy_phase(state, "closed") or deploy_phase(state, "failed"))


def override_offer(state, active):
    """(True, None) when the owner may override the hook's hold for this wave's pin: it is
    held at an override repo for its window, or its pin warned of one and that repo hasn't
    started. Otherwise (False, why not)."""
    if state is None or active is None:
        return False, "no train active"
    pin = state["pin"]
    if pin is None or not pin["clean"] or not any(repo in OVERRIDE_REPOS for repo in (pin["pins"] or {})):
        return False, HOOK.text("offer-nothing")
    if wave_settled(state):
        return False, "this wave is settled"
    if pin_override(state):
        return False, "override recorded"
    hold = current_hold(state)
    if hold and hold.get("repo") in OVERRIDE_REPOS and hold.get("window"):
        return True, None
    if any(event.get("repo") in OVERRIDE_REPOS for event in state["deploys"]):
        return False, HOOK.text("offer-started")
    sidecar = read_pin_sidecar(pin_id(pin))
    if sidecar and sidecar.get("warning"):
        return True, None
    return False, HOOK.text("offer-not-held")


def live_batch_waiting_on(state, active, page):
    """Pending items that can still join this wave right now from the current ledger snapshot
    (without waiting for the deploy loop to rewrite the hold event), or []."""
    if not state or not active or not page:
        return []
    if active.get("requested") or pin_deploy_now(state):
        return []
    if any(event.get("phase") == "started" for event in (state.get("deploys") or [])):
        return []
    merged_at = parse_ts(state.get("merged_at"))
    if merged_at is None:
        return []
    join_wait = BATCH_WAIT_MINUTES if state.get("join_wait") is None else state["join_wait"]
    now = parse_ts(os.environ.get("TRAIN_UTC_NOW")) or page.get("now") or utc_now()
    if now >= merged_at + timedelta(minutes=join_wait):
        return []
    items = page.get("items") or {}
    aliases = page.get("aliases") or {}
    trains = page.get("trains") or []
    pins = (state.get("pin") or {}).get("pins") or {}
    wave_items = list(active.get("items") or [])
    facts = read_json_object(facts_snapshot_path())
    excluded = join_excluded(items, aliases, trains, state["wave"], facts)
    return batch_pending(without_held(items, aliases, trains, facts), aliases, wave_items, set(pins), excluded, **chain_facts(facts))


def window_only_hold_offer(state, active, repo=None, page=None):
    """(hold, None) when the wave's sole hold is a hook window (no recorded or newly eligible
    join wait) and override_offer is open (optionally restricted to repo), else (None, why)."""
    offered, why = override_offer(state, active)
    if not offered:
        return None, why
    hold = current_hold(state)
    if not hold or not hold.get("window"):
        return None, HOOK.text("offer-not-held")
    if repo is not None and hold.get("repo") != repo:
        return None, f"wave {active['wave']} is held on {hold.get('repo')}, not {repo}"
    if hold.get("waiting_on"):
        return None, hold.get("reason") or "wave is also waiting for joins"
    pending = live_batch_waiting_on(state, active, page)
    if pending:
        waits = "; ".join(f"{entry['item']} ({entry['why']})" for entry in pending)
        return None, f"wave {active['wave']} is waiting for work that can still join it: {waits}"
    return hold, None


def deploy_now_offer(state, active):
    """(True, None) when the wave's deploy is waiting for joins and the owner may say
    Deploy now for its pin, or (False, why not)."""
    if state is None or active is None:
        return False, "no train active"
    pin = state["pin"]
    if pin is None or not pin["clean"] or wave_settled(state):
        return False, "nothing to deploy now"
    if pin_deploy_now(state):
        return False, "Deploy now recorded"
    hold = current_hold(state)
    if not hold or not hold.get("waiting_on"):
        return False, "not waiting for joins"
    return True, None


def publish_consent_offer(state, active):
    """Pending exact-SHA UI release publication consent for the owner page, or None."""
    if active is None or state is None or wave_settled(state):
        return None
    pin = state.get("pin")
    if pin is None or pin.get("clean"):
        return None
    sidecar = read_pin_sidecar(pin_id(pin))
    needed = (sidecar or {}).get("needs_publish_consent")
    if not isinstance(needed, dict):
        return None
    wave = needed.get("wave")
    repo = needed.get("repo")
    sha = needed.get("sha")
    if wave != active.get("wave") or not isinstance(repo, str) or not isinstance(sha, str):
        return None
    existing = state.get("publish_consent")
    if (isinstance(existing, dict) and existing.get("wave") == wave
            and existing.get("repo") == repo and existing.get("sha") == sha):
        return None
    return {"wave": wave, "repo": repo, "sha": sha}


def train_token(trains):
    """Names the train the last `merge started` began, not just its wave number, which comes
    round again: its place among the starts and a hash of the event. A write that acts on a
    train carries it, so a stale tab can't act on a newer train that reused the number."""
    states = wave_states(trains)
    if not states:
        return None
    body = json.dumps([len(states), states[-1]["started"]], sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def pr_body(page, key):
    """The PR's description as the owner API shows it, or None when it has none: secrets masked
    (failures.scrub, as for a log excerpt), then clipped at PAGE_BODY_CLIP with a line saying so."""
    detail = page["details"].get(key) if isinstance(page["details"].get(key), dict) else {}
    body = detail.get("body")
    if not isinstance(body, str) or not body.strip():
        return None
    body = scrub(body)
    clipped = len(body) > PAGE_BODY_CLIP
    return body[:PAGE_BODY_CLIP] + ("\n\n[clipped: the rest is on the PR]" if clipped else "")


def refresh_timer(seconds, callback):
    """ReleaseServer's scheduler: callback runs in seconds, on its own daemon thread, unless the handle this returns is
    cancelled first. A scheduler never runs the callback before it returns."""
    timer = threading.Timer(seconds, callback)
    timer.daemon = True
    timer.start()
    return timer


class ReleaseServer:
    """What the owner socket's threads share: the owner and the refresh's state. The controller's page
    (controller.ControllerPage) is the one there is. schedule(seconds, callback), refresh_timer unless given, holds the
    read refresh_soon puts off until the minute is up, and returns a handle with cancel()."""

    def __init__(self, owner, schedule=refresh_timer):
        self.owner = owner
        self.schedule = schedule
        self.lock = threading.Lock()
        self.approve_lock = threading.Lock()  # so a double tap reads the first one's note
        self.refresh_running = False
        self.refresh_started = None
        self.refresh_pending = False  # a stale Approve's read, waiting out the minute (refresh_soon)
        self.refresh_timer = None  # its handle from schedule, for a stop to cancel (stop_refreshes)
        self.refresh_again = False  # a change landed while a read ran: one more when it ends (refresh_soon)
        self.refresh_thread = None  # the read in the background, for a stop to wait for (join_refresh)
        self.refresh_stopped = False  # the controller is stopping: no read starts again (stop_refreshes)
        self.refresh_run_at = None
        self.refresh_error = None

    def writes_enabled(self):
        """An owner to act for: without one the owner socket refuses everything (owner_socket.answer_line)."""
        return bool(self.owner)

    def api_routes(self):
        """{route: (method, handler)}: the owner API's routes."""
        return {}

    def refresh_status(self, snapshot):
        """(running, why the last refresh failed, unless something has been published since)."""
        with self.lock:
            running, error, run_at = self.refresh_running, self.refresh_error, self.refresh_run_at
        published = parse_ts((snapshot or {}).get("as_of"))
        if error and published is not None and published >= run_at:
            error = None
        return running, error

    def refresh(self):
        """Run train facts once in the background (run_facts): it can take minutes, and all
        sessions share one GitHub budget, so at most once a minute and never two at a time."""
        wait = self.start_refresh()
        if wait is None:
            return "refused", "The controller is stopping." if self.refresh_stopped else "A refresh is already running."
        if wait > 0:
            return "refused", f"GitHub was read less than a minute ago. Try again in {int(wait) + 1} s."
        return "ok", "Reading GitHub. The facts update when that finishes."

    def refresh_soon(self, *, after_running=False):
        """Refresh now or defer one until the minute is up. A ledger or GitHub change needs a new read
        after one already running. Return False if the controller is stopping."""
        if after_running:
            with self.lock:
                if self.refresh_stopped:
                    return False
                if self.refresh_running:
                    self.refresh_again = True
                    return True
        wait = self.start_refresh()
        with self.lock:
            if self.refresh_stopped:
                return False
            if wait and not self.refresh_pending:
                self.refresh_pending = True
                self.refresh_timer = self.schedule(wait + 1, self.run_pending_refresh)
        return True

    def run_pending_refresh(self):
        with self.lock:
            self.refresh_pending = False
            self.refresh_timer = None
        self.refresh_soon()

    def start_refresh(self):
        """Start run_refresh in the background: 0 when it started, None when one is already
        running or the controller is stopping, else the seconds until the minute lets one by."""
        with self.lock:
            if self.refresh_running or self.refresh_stopped:
                return None
            since = []
            if self.refresh_started is not None:
                since.append(time.monotonic() - self.refresh_started)
            try:
                since.append(time.time() - os.path.getmtime(facts_snapshot_path()))
            except OSError:
                pass
            wait = REFRESH_MIN_SECONDS - min(since) if since else 0
            if wait > 0:
                return wait
            self.refresh_running = True
            self.refresh_started = time.monotonic()
            # Under the lock: a stop's join_refresh, past stop_refreshes, waits for this one (#431).
            self.refresh_thread = threading.Thread(target=self.run_refresh, daemon=True)
            self.refresh_thread.start()
        return 0

    def stop_refreshes(self):
        """The controller's stop: no read starts from now on. refresh_soon's timer, waiting out the minute, would
        otherwise start one after the stop, under whatever runs in this process then (#431). The stop cancels it; one
        already past its cancel still runs run_pending_refresh, which start_refresh refuses once stopped."""
        with self.lock:
            self.refresh_stopped = True
            self.refresh_pending = False
            timer, self.refresh_timer = self.refresh_timer, None
        if timer is not None:
            timer.cancel()

    def join_refresh(self, timeout):
        """Wait (at most timeout seconds) for the read in the background, so a stop doesn't cut off its gh and its
        reads of the store: a daemon thread would be left running as the store closes and the state folder goes."""
        thread = self.refresh_thread
        if thread is not None:
            thread.join(timeout)

    def run_refresh(self):
        run_at = datetime.now(timezone.utc).replace(microsecond=0)
        with self.lock:
            self.refresh_again = False  # the read below folds the ledger as it stands now
        code, stderr = self.run_facts()
        error = None if code == 0 else (stderr.strip() or f"train facts exited {code}")
        if code == 0:
            # Facts exit 0 either way, so look. A newer run's snapshot standing is a success.
            snapshot = read_json_object(facts_snapshot_path())
            published = parse_ts((snapshot or {}).get("as_of"))
            if published is None or published < run_at:
                reason = snapshot_failure(snapshot) or stderr.strip() or "it gave no reason"
                error = f"train facts ran, but nothing was published: {reason}"
        with self.lock:
            self.refresh_running = False
            self.refresh_run_at = run_at
            self.refresh_error = error
            again, self.refresh_again = self.refresh_again, False
        if again:
            self.refresh_soon()


def serve_url(hosts, public_port=443):
    """The Maestro page's address, from the first --host that isn't loopback and --public-port, or None."""
    for host in hosts:
        if host not in LOOPBACK_NAMES:
            return f"https://{host}/" if public_port == 443 else f"https://{host}:{public_port}/"
    return None


def page_address(args):
    """Fill the --host and --public-port the command left out from the project file's hosts and public_port (#441), as
    page_options fills --owner from its owner; --public-port is 443 when neither names one."""
    if args.host is None:
        args.host = list(PROJECT.hosts)
    if args.public_port is None:
        args.public_port = PROJECT.public_port or 443


def page_options(args):
    """(the --host names, lowercased, None) or (None, what's wrong with --owner, --host or
    --public-port), for train controller. With no --owner, the owner is the project file's (its
    "owner"), if it names one; so are --host and --public-port (page_address). --port is accepted and ignored: the
    controller has no HTTP server."""
    page_address(args)
    if args.owner is None:
        args.owner = PROJECT.page_owner
    if args.owner is not None and not args.owner.strip():
        return None, "--owner must not be empty"
    hosts = []
    for host in args.host or []:
        if not SERVE_HOST_NAME.fullmatch(host):
            return None, f"bad --host {host!r}: a hostname, no port"
        hosts.append(host.lower())
    if not 1 <= args.public_port <= 65535:
        return None, f"bad --public-port {args.public_port}"
    return hosts, None


def cmd_serve(args):
    """train serve --url: the URL the controller last recorded in serve.json. With no --url it
    refuses: the release page it once served is retired."""
    if not args.url:
        print("train serve: the release page is retired. The owner acts on the Maestro page, whose server calls the "
              "controller's owner socket (docs/owner-api.md); train serve --url prints the address it recorded.",
              file=sys.stderr)
        return 2
    url = (read_json_object(serve_info_path()) or {}).get("url")
    if not isinstance(url, str):
        print("train serve: no controller has recorded the page's address beside this ledger (it needs --host)",
              file=sys.stderr)
        return 2
    print(url)
    return 0
