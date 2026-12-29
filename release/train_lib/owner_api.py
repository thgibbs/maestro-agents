"""The owner API: the JSON routes the Maestro page calls on the controller, over its owner socket
(owner_socket.py), the only way in. docs/owner-api.md is the contract.

The Maestro page's server checks who is asking (the owner's login, the Host and Origin) and sends each
request on with the owner key; the owner socket checks the key and that the controller has an owner,
then calls in here.

`state` is built from the page's own read (ControllerPage.page_data) with the page's own
offers (approve_offer and the rest), and each write calls the page's own action
(ControllerPage.approve and the rest), which checks the same offer under the controller's
lock before it writes. So what state offers is what the write accepts, and a write state
doesn't offer is refused with the reason state gave.
"""


import json
import re
from datetime import datetime, timezone

from .board import board_items
from .common import DEPLOY_ORDER, MERGE_ONLY_REPOS, OWNER, PROJECT, REPO_NAMES, parse_ts, train_deploys, UsageError
from .facts import undeployed_work
from .failures import scrub
from .ledger import (
    APPROVAL_MARK, FULL_SHA, PIN_ID, approval_mark, caution_reason_problem, is_finished, is_pr_item, override_reason_problem, running_check,
    validate_item,
)
from .serve import approve_offer, deploy_now_offer, override_offer, pr_body, publish_consent_offer, train_token
from .trainstate import current_hold, deploy_phase, member_unfinished, pin_id, wave_members
from .waves import item_sort_key, repo_of

VERSION = 1
# What GitHub reads a PR as once there is no merge left to warn of or hold.
GITHUB_CLOSED = ("closed-unmerged", "merged", "merged-undeployed", "deployed")
ANSWER_MAX = 8 * 1024 * 1024  # the most the page reads of one answer: owner_forward.MAX_ANSWER
ANSWER_SLACK = 64 * 1024  # the socket's {"status", "body"} around it, and writes_unlisted's digits
WRITE_HASH = re.compile(r"[0-9a-f]{64}")
WAVE_MAX = 999999999  # controller.WAVE_NUMBER: nine digits
TRAIN_TOKEN_LENGTH = 16
REJECT_REASON_MAX = 300
# #1290 (the owner): every Reason box on the page is optional. The train's records still name one, so a blank
# reason from the page is recorded as this. The CLI's own commands still need a reason from the agent.
NO_REASON = "no reason given"
# A write's kind (what ControllerPage's actions return) to its HTTP status. "stale": GitHub contradicts
# the facts the page drew its offer from, so the controller is reading them again (ControllerPage.approve).
STATUS = {"ok": 200, "already": 200, "refused": 409, "stale": 409, "bad": 400, "unavailable": 503}
TRAIN_STATES = ("approved", "merging", "merged", "deploying", "deployed", "failed", "held", "none")


def github_closed(row):
    """What GitHub reads a facts row's PR as once it's merged or closed, else None. A merged one whose deploy can't be
    told yet (production is deploying, say) reads unknown there, and still has its merge time."""
    row = row or {}
    return row["github"] if row.get("github") in GITHUB_CLOSED else "merged" if row.get("merged_at") else None


def answer(kind, text):
    """(status, body) for a page action's (kind, text)."""
    if kind in ("ok", "already"):
        return STATUS[kind], {"ok": True, "already": kind == "already", "message": text}
    if kind == "stale":
        return STATUS[kind], {"ok": False, "error": text, "stale": True}
    return STATUS.get(kind, 409), {"ok": False, "error": text}


def bad(text):
    return STATUS["bad"], {"ok": False, "error": f"{text}. Nothing was recorded."}


def read_fields(payload, spec, optional=None):
    """(values, None) for a body with spec's required fields (and any optional ones), each of
    its kind, or (None, why not). Kinds: "text" a string, "wave" a wave number (a JSON integer),
    "repos" a list of strings, "id" a write's number,
    "count" a non-negative integer, "shas" a dict of strings."""
    optional = optional or {}
    allowed = set(spec) | set(optional)
    unknown = sorted(set(payload) - allowed)
    if unknown:
        return None, f"there is no field {unknown[0]!r} in this request"
    values = {}
    for name, kind in list(spec.items()) + list(optional.items()):
        if name not in payload:
            if name in optional:
                values[name] = None
                continue
            return None, f"{name} is missing"
        value = payload[name]
        if kind == "text" and not isinstance(value, str):
            return None, f"{name} must be a string"
        if kind == "bool" and not isinstance(value, bool):
            return None, f"{name} must be a boolean"
        if kind == "wave" and (not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= WAVE_MAX):
            return None, f"{name} must be a wave number"
        if kind == "repos" and (not isinstance(value, list) or not all(isinstance(v, str) for v in value)):
            return None, f"{name} must be a list of repos"
        if kind == "count" and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
            return None, f"{name} must be a non-negative integer"
        if kind == "id" and (not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= WAVE_MAX):
            return None, f"{name} must be a write's number"
        if kind == "shas" and (not isinstance(value, dict)
                               or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())):
            return None, f"{name} must be an object of repo to commit SHA"
        values[name] = value
    return values, None


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def item_train_state(key, record, page):
    """(train_state, hold_reason) for one item: where it stands with the train. Approved means a
    current owner approval of the PR, at the head state shows or one before it (it carries across
    a push), so train_state and can_approve never disagree about it."""
    active, state = page["active"], page["state"]
    record_state = record.get("state")
    in_wave = active is not None and key in {page["aliases"].get(item, item) for item in active["items"]}
    if in_wave and state is not None and active["status"] == "failed" and key in sum(
            wave_members(state, page["items"], page["aliases"])[1:], []):
        in_wave = False  # the merge step left it out: the strip lists it apart, and its row says what its record says
    if in_wave:
        if active["status"] == "failed":
            return "failed", None
        if record_state == "deployed":
            return "deployed", None
        # A member still owed its deploy, as DeployRun counts it: merged, or for a requested
        # deploy anything not deployed or dropped (a retried failed wave's blocked items).
        owed = member_unfinished(record, repo_of(key) in (active.get("repos") or ()))
        hold = current_hold(state)
        if hold and owed:
            return "held", hold.get("reason")
        if active["status"] == "merging":
            return ("merging", None) if record_state == "ready" else ("merged", None) if record_state == "merged" \
                else ("none", None)
        if active["status"] == "deploying" and owed:
            return "deploying", None
        if owed:
            return "merged", None
    if record_state == "ready" and key in page["approved"]:
        # A repo that releases with its own command says where a PR it was sent stands (#1591). One held here stays
        # "approved": the hold is beside it.
        sent = next((pr for row in page.get("releases") or () if row["repo"] == repo_of(key)
                     for pr in row["prs"] if key == f"{row['repo']}#{pr['pr']}" and pr["state"] != "merged"), None)
        if sent and key not in page.get("holds", {}):
            return sent["state"], sent.get("reason")
        return "approved", None
    if record_state in ("merged", "deployed"):
        return record_state, None
    row = page["rows"].get(key)
    if record_state == "blocked" and not is_finished(record, key) and (row or {}).get("github") == "merged-undeployed":
        return "merged", None
    return "none", None


def state_items(page):
    """items[]: every PR item the board shows, and the active wave's members (deployed ones
    included, until the wave closes)."""
    keys = [record["item"] for record in board_items(page["items"], page["aliases"], False) if is_pr_item(record["item"])]
    for item in (page["active"] or {}).get("items", []):
        key = page["aliases"].get(item, item)
        if key in page["items"] and is_pr_item(key) and key not in keys:
            keys.append(key)
    failed = latest_checks(page, ("passed", "failed"))
    out = []
    for key in keys:
        record = page["items"][key]
        row = page["rows"].get(key)
        head, why = approve_offer(record, row, page["items"], page["approved"], page["reviews"])
        known = (row or {}).get("head_oid")
        if head is None:
            head = known if isinstance(known, str) and FULL_SHA.fullmatch(known) else record.get("head")
        train_state, hold_reason = item_train_state(key, record, page)
        # A push since the owner's Approve: the approval carries, and the page says from which head.
        approved = page["approved"].get(key)
        carried = approved if approved and isinstance(known, str) and FULL_SHA.fullmatch(known) and known != approved \
            else None
        # The owner's ship when ready (#130): waiting for the PR to be ready, or fired, while the approval it wrote stands.
        flag = page.get("ship_when_ready", {}).get(key)
        ship = {"at": flag["at"], "fired": flag["fired"]} if flag else None
        # Trakker's caution on its merge (#258), advice beside Approve: never part of the offer above. Gone once GitHub
        # reads the PR as closed or merged, as it is once the ledger does.
        caution = page.get("caution", {}).get(key)
        if caution and github_closed(row):
            caution = None
        # Trakker's hold on its merge (#505), which the owner may lift. The approval stands beside it.
        hold = page.get("holds", {}).get(key)
        if hold and github_closed(row):
            hold = None
        out.append({"item": key, "head": head, "mark": approval_mark(page["items"], key),
                    "can_approve": why is None, "reason": why, "title": (row or {}).get("title"),
                    "url": (row or {}).get("url"), "body": pr_body(page, key), "state": record.get("state"),
                    "train_state": train_state, "hold_reason": hold_reason, "approval_carried_from": carried,
                    "ship_when_ready": ship, "caution": caution, "hold": hold,
                    "check_failed": check_failed(failed.get(key), head)})
    return out


def latest_checks(page, phases):
    """{item: its latest check event of phases} (#981, #1040). Combined batch failures and run-1 flaky retries never
    blame an individual PR, so they are skipped here."""
    latest = {}
    for event in page["trains"]:
        if event.get("event") != "check" or event.get("phase") not in phases:
            continue
        if event.get("phase") == "failed" and (event.get("batch") or event.get("retrying")):
            continue
        latest[page["aliases"].get(event["item"], event["item"])] = event
    return latest


def check_failed(event, head):
    """check_failed (#981): the item's failed pre-merge check while its head is the one that failed and its repo has a
    pre_merge command, else None."""
    if (event is None or event.get("phase") != "failed" or event.get("head") != head
            or event["item"].partition("#")[0] not in PROJECT.pre_merge):
        return None
    return {"head": event["head"], "tests": list(event.get("tests") or []), "log": event.get("log"),
            "why": event.get("why")}





def train_status(state, active):
    """The train's state: merging, merged (no pin yet), unclean (its pin won't deploy),
    pinned (about to deploy), held, deploying or failed."""
    if active["status"] == "failed":
        return "failed"
    if active["status"] == "merging" or state is None:
        return "merging"
    pin = state["pin"]
    if pin is None:
        return "merged"
    if not pin["clean"]:
        return "unclean"
    if current_hold(state):
        return "held"
    return "deploying" if state["deploys"] else "pinned"


FAILURE_REASON_MAX = 300


def failure_run_url(repo, run_url):
    """The failing run's GitHub URL, https://github.com/<github_owner>/<repo>/actions/runs/<id>,
    when the failure names a run of that repo (by that URL, or a page under it); else None."""
    if not isinstance(run_url, str) or repo not in REPO_NAMES:
        return None
    found = re.fullmatch(rf"https://github\.com/{re.escape(OWNER)}/{re.escape(REPO_NAMES[repo])}/actions/runs/"
                         r"([1-9][0-9]{0,19})(?:[/?#].*)?", run_url.strip(), re.IGNORECASE)
    return f"https://github.com/{OWNER}/{REPO_NAMES[repo]}/actions/runs/{found.group(1)}" if found else None


def failure_fields(state, active):
    """(failure_reason, failure_url) for a failed train, else (None, None): the reason the failed
    deploy event recorded (the hook's verdict), secrets masked, on one line and clipped, and its
    run's GitHub URL when it names one."""
    if active is None or active["status"] != "failed" or state is None:
        return None, None
    failed = deploy_phase(state, "failed") or {}
    reason = " ".join(scrub(failed.get("reason")).split()) or None
    if reason and len(reason) > FAILURE_REASON_MAX:
        reason = reason[:FAILURE_REASON_MAX - 1] + "\u2026"
    return reason, failure_run_url(failed.get("repo"), failed.get("run_url"))


def left_out_reason(state, key, word):
    """Why the merge step left an item out of its wave (#152): the reason its finished event recorded, secrets masked,
    on one line and clipped. An event from before reasons were recorded says only that it was left out."""
    note = " ".join(scrub((state.get("reasons") or {}).get(key)).split())
    if len(note) > FAILURE_REASON_MAX:
        note = note[:FAILURE_REASON_MAX - 1] + "\u2026"
    return note or f"{word} at the merge step"


def state_train(page):
    """train: null, or the active train and what the owner may do to it now."""
    state, active = page["state"], page["active"]
    if active is None:
        return None
    pin = state["pin"] if state else None
    hold = current_hold(state)
    holds = [{"repo": hold.get("repo"), "reason": hold.get("reason"), "until": hold.get("wait_until"),
              "window": hold.get("window"), "waiting_on": hold.get("waiting_on") or []}] if hold else []
    can_now, now_why = deploy_now_offer(state, active)
    can_override, override_why = override_offer(state, active)
    status = train_status(state, active)
    failed = active["status"] == "failed"
    failure_reason, failure_url = failure_fields(state, active)
    # After the merge step the wave holds what merged; a blocked or skipped item is listed apart, with its reason (#152).
    deploying, blocked, skipped = (wave_members(state, page["items"], page["aliases"]) if state is not None
                                   else ([page["aliases"].get(i, i) for i in active["items"]], [], []))
    return {"wave": active["wave"], "pin": pin_id(pin) if pin else None, "token": train_token(page["trains"]),
            "state": status, "items": deploying,
            "blocked": [{"item": key, "reason": left_out_reason(state, key, "blocked")} for key in blocked],
            "skipped": [{"item": key, "reason": left_out_reason(state, key, "skipped")} for key in skipped],
            "requested": bool(active.get("requested")), "failed_repo": active.get("failed_repo"),
            "failure_reason": failure_reason, "failure_url": failure_url,
            # #817: the failed deploy's own id, which train rerun and maestro rerun take (a local deploy names no run)
            "failure_event": page.get("failure_event") if failed else None,
            "holds": holds,
            "can_retry_pin": page.get("pin_retry_enabled", False) and status == "unclean",
            "can_deploy_now": can_now, "deploy_now_reason": now_why,
            "can_override": can_override, "override_reason": override_why,
            "publish_consent": publish_consent_offer(state, active),
            "can_abandon": failed,
            "abandon_reason": None if failed else f"wave {active['wave']} hasn't failed: it is {active['status']}",
            "checking": running_check(page["trains"], page["aliases"], active["wave"])}


def state_last_abandon(page):
    """last_abandon (#213): null, or the abandon that dropped the last wave while no train is active, with who dropped
    it: by owner, maestro (Trakker), or captain or none (the release controller). It clears once a new wave
    starts."""
    state = page["state"]
    if page["active"] is not None or state is None or not state["abandoned"]:
        return None
    event = state["abandoned"]
    reason = " ".join(scrub(event.get("reason")).split())
    if len(reason) > FAILURE_REASON_MAX:
        reason = reason[:FAILURE_REASON_MAX - 1] + "\u2026"
    return {"wave": event.get("wave"), "by": event.get("by"), "reason": reason, "ts": event.get("ts")}


def stranded_ledger_items(items, rows):
    """{repo: [keys]} of unfinished ledger PRs in deploying repos that read merged in the ledger
    or merged (and not yet deployed) on GitHub: the rows that make an undeployed repo or an
    unreadable deploy range matter for stranded deploy."""
    by_repo = {}
    for key, record in items.items():
        if not is_pr_item(key) or is_finished(record, key):
            continue
        repo = repo_of(key)
        if repo not in train_deploys():
            continue
        row = rows.get(key) or {}
        github = row.get("github")
        if (record.get("state") == "merged" or github == "merged-undeployed"
                or ((row.get("merge_commit") is not None or record.get("merge_sha") is not None)
                    and github != "deployed")):
            by_repo.setdefault(repo, []).append(key)
    return {repo: sorted(keys, key=item_sort_key) for repo, keys in by_repo.items()}


def waiting_on_stranded(items, aliases, approved, rows, stranded_keys):
    """Approved ready PRs whose after dependencies reach any item in stranded_keys through
    unsatisfied deps."""
    if not stranded_keys:
        return []

    def waits(start):
        stack = [start]
        seen = {start}
        while stack:
            node = stack.pop()
            for dep in (items.get(node) or {}).get("after") or []:
                dep = aliases.get(dep, dep)
                if dep in stranded_keys:
                    return True
                if dep in seen or dep not in items:
                    continue
                dep_status = (rows.get(dep) or {}).get("github")
                if dep_status == "deployed" or (repo_of(dep) in MERGE_ONLY_REPOS and dep_status == "merged"):
                    continue
                if dep_status is None and is_finished(items[dep], dep):
                    continue
                seen.add(dep)
                stack.append(dep)
        return False

    return sorted(
        (key for key, record in items.items()
         if is_pr_item(key) and record.get("state") == "ready" and key in approved
         and (rows.get(key) or {}).get("github") in (None, "open") and waits(key)),
        key=item_sort_key,
    )


def state_stranded(page):
    """stranded (#594): null while a train is active, without a facts snapshot, or when no
    deploying repo has stranded merged-undeployed ledger PRs. Otherwise the deployable stranded
    repos (in deploy order, with SHAs, items, riders and unattributed count), flat stranded items,
    approved waiting items, any range/deploy problems that keep a stranded repo from deploying,
    and whether the page may offer a deploy-only wave."""
    if page["active"] is not None or page["snapshot"] is None:
        return None
    snapshot = page["snapshot"]
    production = snapshot.get("production") if isinstance(snapshot.get("production"), dict) else {}
    items, aliases, rows = page["items"], page["aliases"], page["rows"]
    undeployed, unknown = undeployed_work(page)
    unknown_by_repo = {text.split(":", 1)[0]: text for text in unknown}
    known_stranded = stranded_ledger_items(items, rows)

    def may_be_member(item, repo):
        key = aliases.get(item, item)
        return repo_of(key) == repo and key in items and not is_finished(items[key], key)

    repos_out = []
    problems = []
    stranded_keys = set()
    for repo in train_deploys():
        entry = production.get(repo)
        if repo in unknown_by_repo:
            if known_stranded.get(repo):
                problems.append(unknown_by_repo[repo])
                stranded_keys.update(known_stranded[repo])
            continue
        if not isinstance(entry, dict) or entry.get("in_sync"):
            continue
        main_sha = entry.get("main_sha")
        if not isinstance(main_sha, str) or not FULL_SHA.fullmatch(main_sha):
            if known_stranded.get(repo):
                problems.append(f"{repo}: main SHA can't be read")
                stranded_keys.update(known_stranded[repo])
            continue
        repo_items = sorted(
            dict.fromkeys(aliases.get(m["item"], m["item"]) for m in undeployed if may_be_member(m["item"], repo)),
            key=item_sort_key,
        )
        known = known_stranded.get(repo, [])
        if not repo_items and not known:
            continue
        # Match plan_request's unread-member guard: any unfinished ledger PR of this repo whose
        # GitHub lookup failed makes membership unknowable (a rebase merge's commit names no PR).
        unread = sorted(
            (key for key, record in items.items()
             if is_pr_item(key) and repo_of(key) == repo and not is_finished(record, key)
             and (rows.get(key) or {}).get("github") == "unknown"),
            key=item_sort_key,
        )
        if unread:
            problems.append(f"{repo}: GitHub status of {', '.join(unread)} is unknown")
            stranded_keys.update(repo_items)
            stranded_keys.update(known)
            continue
        if not repo_items:
            continue
        riders = [
            {"item": r["item"], "author": r.get("author"), "title": r.get("title")}
            for r in (entry.get("riders") or [])
            if isinstance(r, dict) and isinstance(r.get("item"), str)
        ]
        repos_out.append({
            "repo": repo,
            "prod_sha": entry.get("prod_sha"),
            "main_sha": main_sha,
            "ahead_by": entry.get("ahead_by"),
            "items": repo_items,
            "riders": riders,
            "unattributed": len(entry.get("unattributed") or []),
        })
        stranded_keys.update(repo_items)

    if not repos_out and not problems:
        return None
    can_deploy = bool(repos_out)
    return {
        "can_deploy": can_deploy,
        "reason": None if can_deploy else problems[0],
        "repos": repos_out,
        "items": sorted(stranded_keys, key=item_sort_key),
        "waiting": waiting_on_stranded(items, aliases, page["approved"], rows, stranded_keys),
        "problems": problems,
    }


def not_deployed(repo):
    """The answer to a request to deploy a repo the train doesn't."""
    deploys = train_deploys()
    return bad(f"{repo!r} isn't a repo that deploys" + (f": {', '.join(deploys)}" if deploys else ""))


def request_offer(active):
    """(can_request, why not): state offers Request deploy only with no train active."""
    if active is None:
        return True, None
    if active["status"] == "failed":
        return False, f"wave {active['wave']} failed and holds the train until you abandon it"
    return False, f"wave {active['wave']} holds the train until it closes"


class OwnerApi:
    """The routes, over the controller's page (controller.ControllerPage)."""

    def __init__(self, page):
        self.page = page

    def routes(self):
        return {"state": ("GET", self.state), "ride-alongs": ("GET", self.ride_alongs), "approve": ("POST", self.approve),
                "lift-hold": ("POST", self.lift_hold), "hold": ("POST", self.hold),
                "try-again": ("POST", self.try_again), "release-deploy": ("POST", self.release_deploy),
                "hold-deploys": ("POST", self.hold_deploys),
                "retry-pin": ("POST", self.retry_pin), "deploy-now": ("POST", self.deploy_now),
                "override": ("POST", self.override), "publish-consent": ("POST", self.publish_consent),
                "request": ("POST", self.request), "abandon": ("POST", self.abandon),
                "write-approve": ("POST", self.write_approve), "write-reject": ("POST", self.write_reject),
                "write-show": ("GET", self.write_show), "live-update": ("POST", self.live_update)}

    def ride_alongs(self, payload=None):
        return 200, {"events": self.page.ride_alongs()}

    def state(self, payload=None):
        status, body = self.state_body()
        # The writes go in last, with all the room the rest leaves under the page's limit (#1107).
        budget = ANSWER_MAX - ANSWER_SLACK - len(json.dumps(body))
        if hasattr(self.page, "writes_state"):
            body["writes"], body["writes_unlisted"] = self.page.writes_state(budget)
        return status, body

    def state_body(self):
        """state with no writes yet: state fills them in, in the room this leaves."""
        halted = self.page.halted_state() if hasattr(self.page, "halted_state") else None
        if halted:
            # Halted (halt.py): nothing of the train is read (the store isn't trusted, and there's no other copy), so
            # the answer is the halt and the problems, with every list empty and nothing offered. The keys stay, so a
            # page reads it as a state with nothing in it.
            why = self.page.problems()[0]
            return 200, {"ok": True, "version": VERSION, "ts": iso(datetime.now(timezone.utc)), "facts_age_s": None, "items": [],
                         "train": None, "last_abandon": None, "stranded": None, "releases": [],
                         "live_update": self.page.live_update_state(None, why) if hasattr(self.page, "live_update_state") else None,
                         "request": {"can_request": False, "reason": why, "repos": train_deploys(),
                                     "deploys": bool(DEPLOY_ORDER)},
                         "problems": self.page.problems(), "halted": halted, "writes": [], "writes_unlisted": 0}
        page = self.page.page_data()
        snapshot = page["snapshot"]
        as_of = parse_ts((snapshot or {}).get("as_of"))
        can_request, request_why = request_offer(page["active"])
        body = {
            "ok": True, "version": VERSION, "ts": iso(page["now"]),
            "facts_age_s": max(0, int((page["now"] - as_of).total_seconds())) if as_of else None,
            "items": state_items(page), "train": state_train(page), "last_abandon": state_last_abandon(page),
            "stranded": state_stranded(page), "releases": page.get("releases") or [],
            "live_update": self.page.live_update_state(page["active"], state=page["state"], page=page) if hasattr(self.page, "live_update_state") else None,
            "request": {"can_request": can_request, "reason": request_why, "repos": train_deploys(),
                        "deploys": bool(DEPLOY_ORDER)},
            "problems": self.page.problems(),
            # Halted (halt.py): {"reason", "record", "since"}, and every write answers 409.
            "halted": self.page.halted_state() if hasattr(self.page, "halted_state") else None,
            # The production write runner (#185): the open writes, then the newest ended ones, each a summary, as
            # many as fit, and how many open ones didn't (#1107): write-show gives one in full. Filled in by state.
            "writes": [], "writes_unlisted": 0}
        if body["halted"]:
            # Nothing is offered while halted: each offer says why, as the write would refuse.
            why = self.page.problems()[0]
            for item in body["items"]:
                item.update(can_approve=False, reason=why)
            if body["train"]:
                body["train"].update(can_retry_pin=False, can_deploy_now=False, deploy_now_reason=why, can_override=False,
                                     override_reason=why, publish_consent=None,
                                     can_abandon=False, abandon_reason=why)
            body["stranded"], body["releases"] = None, []
            if body["live_update"]:
                body["live_update"].update(can_update=False, reason=why, hold_override=None)
            body["request"].update(can_request=False, reason=why)
        return 200, body

    def approve(self, payload):
        values, why = read_fields(payload, {"item": "text", "head": "text", "mark": "text"})
        if why:
            return bad(why)
        try:
            validate_item(values["item"])
        except UsageError as error:
            return bad(str(error))
        if not is_pr_item(values["item"]):
            return bad(f"{values['item']} has no PR, so there is nothing to approve")
        if not FULL_SHA.fullmatch(values["head"]):
            return bad("head must be a full head SHA")
        if not APPROVAL_MARK.fullmatch(values["mark"]):
            return bad("mark must be the mark state gave")
        return answer(*self.page.approve(values["item"], values["head"], values["mark"]))

    def lift_hold(self, payload):
        """The owner's Merge anyway (#505), of the hold the page showed: hold is its id in state."""
        values, why = read_fields(payload, {"item": "text", "hold": "count"})
        if why:
            return bad(why)
        try:
            validate_item(values["item"])
        except UsageError as error:
            return bad(str(error))
        return answer(*self.page.lift_hold(values["item"], values["hold"]))

    def hold(self, payload):
        """The owner's Hold on an approved PR (#1591)."""
        values, why = read_fields(payload, {"item": "text", "reason": "text"})
        if why:
            return bad(why)
        reason = values["reason"].strip() or NO_REASON
        try:
            validate_item(values["item"])
        except UsageError as error:
            return bad(str(error))
        problem = caution_reason_problem(reason, "hold")
        return bad(problem) if problem else answer(*self.page.hold(values["item"], reason))

    def try_again(self, payload):
        """The owner's Try again in a repo that releases with its own command (#1591): of a PR, or of the latest deploy."""
        values, why = read_fields(payload, {"repo": "text"}, {"pr": "id", "sha": "text"})
        if why:
            return bad(why)
        if (values["pr"] is None) == (values["sha"] is None):
            return bad("a try again names a pr, or the sha of a deploy")
        return answer(*self.page.try_again(values["repo"], values["pr"], values["sha"]))

    def release_deploy(self, payload):
        values, why = read_fields(payload, {"repo": "text", "sha": "text"})
        if why:
            return bad(why)
        if not FULL_SHA.fullmatch(values["sha"]):
            return bad("sha must be a full 40-hex commit SHA")
        return answer(*self.page.release_deploy(values["repo"], values["sha"]))

    def hold_deploys(self, payload):
        values, why = read_fields(payload, {"repo": "text", "on": "bool"})
        return bad(why) if why else answer(*self.page.hold_deploys(values["repo"], values["on"]))

    def retry_pin(self, payload):
        values, why = read_fields(payload, {"wave": "wave", "pin": "text"})
        if why:
            return bad(why)
        return answer(*self.page.controller.retry_pin(str(values["wave"]), values["pin"]))

    def deploy_now(self, payload):
        values, why = read_fields(payload, {"wave": "wave", "pin": "text"})
        if why:
            return bad(why)
        if not PIN_ID.fullmatch(values["pin"]):
            return bad("pin must be the pin id state gave")
        return answer(*self.page.deploy_now(str(values["wave"]), values["pin"]))

    def publish_consent(self, payload):
        values, why = read_fields(payload, {"wave": "wave", "repo": "text", "sha": "text"})
        if why:
            return bad(why)
        if values["repo"] not in DEPLOY_ORDER:
            return bad(f"{values['repo']!r} isn't a repo that deploys")
        if not FULL_SHA.fullmatch(values["sha"]):
            return bad("sha must be a full 40-hex commit SHA")
        return answer(*self.page.publish_consent(str(values["wave"]), values["repo"], values["sha"]))

    def override(self, payload):
        values, why = read_fields(
            payload,
            {"wave": "wave", "pin": "text", "reason": "text"},
            optional={"window_only": "bool"},
        )
        if why:
            return bad(why)
        if not PIN_ID.fullmatch(values["pin"]):
            return bad("pin must be the pin id state gave")
        reason = values["reason"].strip() or NO_REASON
        problem = override_reason_problem(reason)
        if problem:
            return bad(problem)
        if values["window_only"]:
            return answer(*self.page.override(str(values["wave"]), values["pin"], reason, window_only=True))
        return answer(*self.page.override(str(values["wave"]), values["pin"], reason))

    def request(self, payload):
        values, why = read_fields(payload, {"repos": "repos", "reason": "text"}, optional={"shas": "shas"})
        if why:
            return bad(why)
        if not values["repos"]:
            return bad("pick at least one repo to deploy")
        unknown = [repo for repo in values["repos"] if repo not in train_deploys()]
        if unknown:
            return not_deployed(unknown[0])
        shas = values["shas"]
        if shas is not None:
            requested_set = set(values["repos"])
            extra = sorted(set(shas) - requested_set)
            if extra:
                return bad(f"shas names {extra[0]!r}, which isn't in repos")
            missing = [repo for repo in values["repos"] if repo not in shas]
            if missing:
                return bad(f"shas is missing {missing[0]!r}")
            for repo, sha in shas.items():
                if not FULL_SHA.fullmatch(sha):
                    return bad(f"shas[{repo!r}] must be a full head SHA")
        return answer(*self.page.request(values["repos"], values["reason"].strip() or NO_REASON, shas=shas))

    def write_approve(self, payload):
        """The owner's Approve of a production write: the id, hash and number of series files shown."""
        values, why = read_fields(payload, {"id": "id", "hash": "text"}, {"series_seen": "count"})
        if why:
            return bad(why)
        if not WRITE_HASH.fullmatch(values["hash"]):
            return bad("hash must be the hash state gave")
        return answer(*self.page.write_approve(values["id"], values["hash"], values["series_seen"]))

    def write_show(self, payload=None):
        """One production write in full, for the page to show when the owner opens it (#1107): its command, its files'
        and bound files' text, its output, and state's offers for it. Its hash is the one write-approve checks."""
        values, why = (read_fields(payload, {"id": "id"}, {"file": "id"}) if isinstance(payload, dict)
                       else (None, "id is missing"))
        if why:
            return STATUS["bad"], {"ok": False, "error": why}
        if hasattr(self.page, "halted_state") and self.page.halted_state():
            # Halted, the store isn't read, so state lists no writes: say why, not that there is no such write.
            return 409, {"ok": False, "error": self.page.problems()[0]}
        if values["file"] is not None:
            # One file of a series, by its place in it (#1104): a series' files are viewed one at a time.
            if not hasattr(self.page, "write_series_file") or self.page.write_show(values["id"]) is None:
                return 404, {"ok": False, "error": f"there is no write {values['id']}"}
            return self.page.write_series_file(values["id"], values["file"])
        entry = self.page.write_show(values["id"]) if hasattr(self.page, "write_show") else None
        if entry is None:
            return 404, {"ok": False, "error": f"there is no write {values['id']}"}
        return 200, {"ok": True, "write": entry}

    def write_reject(self, payload):
        values, why = read_fields(payload, {"id": "id", "reason": "text"})
        if why:
            return bad(why)
        reason = values["reason"].strip() or NO_REASON
        if len(reason) > REJECT_REASON_MAX:
            return bad(f"a reason is at most {REJECT_REASON_MAX} characters")
        return answer(*self.page.write_reject(values["id"], reason))

    def abandon(self, payload):
        values, why = read_fields(payload, {"wave": "wave", "train": "text", "reason": "text"})
        if why:
            return bad(why)
        token = values["train"]
        if len(token) != TRAIN_TOKEN_LENGTH or any(c not in "0123456789abcdef" for c in token):
            return bad("train must be the token state gave")
        return answer(*self.page.abandon(str(values["wave"]), values["reason"].strip() or NO_REASON, token))

    def live_update(self, payload):
        values, why = read_fields(payload, {"repo": "text", "sha": "text"})
        if why:
            return bad(why)
        if values["repo"] not in train_deploys():
            return not_deployed(values["repo"])
        if not FULL_SHA.fullmatch(values["sha"]):
            return bad("sha must be a full head SHA")
        return answer(*self.page.live_update(values["repo"], values["sha"]))
