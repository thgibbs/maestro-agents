"""Merging a wave through the project's merge script, as its hook plans it, and `train merge`."""

import argparse
import json
import os
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timezone

from . import plans, premerge
from .common import (
    MERGE_ONLY_REPOS, OWNER, HOOK, PROJECT, REPO_NAMES, REPOS_DISAGREE, age_seconds, take_lock, now_utc, short_sha, UsageError,
)
from .ledger import (
    FULL_SHA, append_event, append_events, batch_excluded_items, deferred_checks, failed_groups, fold, held_checks, is_pr_item,
    merge_holds, read_train_events, retry_spent, run_start,
)
from .waves import CHAIN_UNREAD, CHECK_FAILED_SKIP, CONFLICT_SKIP, chain_tops, held_text, item_sort_key, lands_in, repo_of, split_chains, spread_holds
from .github import GitHub
from .failures import scrub
from .trainstate import (
    WaveGone, active_train, active_train_reason, is_window_held, requested_join, resuming_window_join, wave_fence,
    wave_repos, wave_state, wave_states, window_join_repos,
)
from .captain import build_train_event, load_facts_file
from .act import ACT_MAX_AGE_SECONDS
from .facts import head_contains
from .project import current_join_wait


# ---------------------------------------------------------------------------
# Merging a wave. Merging and fast-forwarding belong to the project's merge script (the hook's merge
# command plans the call). This decides what to hand it and records what came back.

# The workflow a push to main starts, where one does: the hook's push_workflows.
PACED_WORKFLOWS = dict(PROJECT.config["push_workflows"])
PACE_POLL_SECONDS = 60
PACE_MAX_SECONDS = 10 * 60
PACE_APPEAR_POLLS = 2
# What the hook calls the script its merge and deploy run, in what the owner reads.
SCRIPT = PROJECT.config["script_name"]


def read_pr(gh, key, fields):
    """Fields of one PR, read now, or None."""
    repo, number = key.split("#")
    data, code, detail = gh.run(["pr", "view", number, "-R", f"{OWNER}/{REPO_NAMES[repo]}", "--json", fields],
                                f"pr view {key}", ("item", key))
    if code is None:
        return None  # gh.run has noted why
    if code != 0 or not isinstance(data, dict):
        gh.add(f"pr view {key}: {detail}", ("item", key))
        return None
    return data


def wait_for_run(gh, repo, sha):
    """Wait for the run a push to main started, if it started one.

    A merge touching none of a workflow's watched paths starts nothing, so a run
    that hasn't appeared by the second poll isn't coming. The wait is bounded, and
    failed reads spend the bound rather than proving there is no run.
    """
    workflow = PACED_WORKFLOWS[repo]
    path = (f"repos/{OWNER}/{REPO_NAMES[repo]}/actions/workflows/{workflow}/runs"
            f"?head_sha={sha}&event=push&per_page=20")
    pause = float(os.environ.get("TRAIN_PACE_POLL_SECONDS", PACE_POLL_SECONDS))
    waited = 0
    empty_polls = 0
    while True:
        data = gh.rest(path, f"runs for {short_sha(sha)}", ("repo", repo))
        runs = data.get("workflow_runs") if isinstance(data, dict) else None
        if runs:
            if all(isinstance(run, dict) and run.get("status") == "completed" for run in runs):
                return {"sha": sha, "result": "finished", "waited_seconds": waited}
        elif runs is not None:
            empty_polls += 1
            if empty_polls >= PACE_APPEAR_POLLS:
                return {"sha": sha, "result": "no-run", "waited_seconds": waited}
        if waited >= PACE_MAX_SECONDS:
            return {"sha": sha, "result": "timed-out", "waited_seconds": waited}
        time.sleep(pause)
        waited += PACE_POLL_SECONDS


def captain_item_event(key, state, note, **fields):
    event = {"ts": now_utc(), "kind": "item", "item": key, "state": state, "note": note}
    event.update({name: value for name, value in fields.items() if value is not None})
    event["by"] = "captain"
    return event


def list_message(out, session, key, text):
    """What only the captain can send. With no session to send it to, the user hears."""
    if session:
        out["messages"].append({"session": session, "item": key, "text": text})
    else:
        out["tell_user"].append({"text": f"{key} has no session to tell: {text}", "item": key})


def outbox_message(session, key, text, notice_kind=None):
    """list_message's message as append_events carries it to the controller's outbox, in the
    same transaction as the event that causes it: to the worker's session, or with none to the
    owner, worded as list_message words it for the user. notice_kind is the event's notice kind
    (merged or deployed), kept on the row so an owner row made of it, now or as a follow-up, carries it."""
    kind = {"notice_kind": notice_kind} if notice_kind else {}
    if session:
        return {"session": session, "item": key, "text": text, **kind}
    return {"session": None, "item": key, "text": f"{key} has no session to tell: {text}", **kind}


def owner_notice(state, key, text):
    """The owner's own line about a captain item event, as a message for the same transaction, when the project file's
    owner_notices names the state (merged or deployed): [] otherwise, which is every project's default. It goes to
    the owner whether or not the item has a session, and with no attention row, so it's information. It carries
    its state as its notice kind (merged or deployed)."""
    if state not in PROJECT.owner_notices:
        return []
    return [{"session": None, "item": key, "text": text, "notice_kind": state}]


# The controller's check of the owner's approval where it's used: a callable (item) -> True when
# a current approvals row approves that PR now, whatever its head (controller.current_approvals).
# None outside the controller, where the folded ready is the approval, as it always was.
APPROVAL_CHECK = None

# Trakker's hold on a merge (#505) has to win the race with the merge script. start_merge reads the holds and marks what
# the script is about to merge in MERGING under one lock, the controller's, which op_hold also holds to record one. So a
# hold is recorded before the script starts and stops it, or it's refused because the merge has started.
MERGE_LOCK = threading.RLock()
MERGING = set()

# The reasons a merge skips an item that stays ready and approved, for the loop to try it again
# (Loop.note_merge_progress): its PR couldn't be read, it moved, or it conflicts with main. A push or
# a rebase leaves its approval current, so it merges at its new head once that's mergeable.
# A GitHub server error (5xx) or a network failure on the merge says nothing about the PR (#193): the merge may even have
# landed (maestro#192's did, under a 502). Matched in what the merge script printed.
SERVER_ERROR = re.compile(r"(?:status(?: code)?|HTTP(?:/[\d.]+)?)[: ]+5\d\d\b|\b5\d\d (?:Bad Gateway|Service Unavailable|"
                          r"Gateway Time-?out|Internal Server Error)|\b(?:Bad Gateway|Service Unavailable|Gateway Time-?out)\b"
                          r"|connection (?:reset|refused)|i/o timeout|TLS handshake timeout|unexpected EOF"
                          r"|could not resolve host", re.I)
# The waits between merge tries after a server error, in seconds: a few tries over a few minutes, never a loop. Each try
# first asks GitHub whether the last one landed. TRAIN_MERGE_RETRY_SECONDS (a comma list) shortens them for tests.
MERGE_RETRY_SECONDS = (20, 60, 120)
UNREAD_SKIP = "could not read the PR's head"
MOVED_SKIP = "head moved"
# A pre-merge check that came to no verdict (#981): git or the checkout wouldn't do it. Tried again, as a read is.
CHECK_ERROR_SKIP = "its pre-merge check could not run"
DEPENDENCIES_SKIP = "its dependencies changed during the pre-merge check"
BATCH_CONFLICT_SKIP = "conflicts in the scratch batch"
# #1482: a PR its branch contains stopped being mergeable since the facts read. Merging it would land that one too.
CHAIN_SKIP = "its chain changed"
RETRIED_SKIPS = (REPOS_DISAGREE, UNREAD_SKIP, MOVED_SKIP, CONFLICT_SKIP, BATCH_CONFLICT_SKIP, CHECK_ERROR_SKIP, DEPENDENCIES_SKIP,
                 CHAIN_SKIP)


def merged_message(key):
    return f"merged {key}, nothing to deploy. You can remove your worktree now."


def block_item(key, record, reason, out):
    """One blocked event and one message. It's no longer ready, so nothing retries it."""
    out["blocked"].append({"item": key, "reason": reason})
    if out["dry_run"]:
        return
    text = (f"blocked {key}: {reason}. This won't be retried. Fix it, then note pr-open, and the user approves it "
            "again on the Maestro page.")
    append_event(captain_item_event(key, "blocked", reason), messages=[outbox_message(record.get("session"), key, text)])
    out["recorded"] += 1
    list_message(out, record.get("session"), key, text)


def merged_worker_notice(key, record):
    """The worker's merged message, only in a repo that never deploys: elsewhere "deployed" soon follows, so it would
    only wake the worker for nothing (#715)."""
    if repo_of(key) not in MERGE_ONLY_REPOS:
        return []
    return [outbox_message(record.get("session"), key, merged_message(key), notice_kind="merged")]


def merged_owner_notice_text(key, approved_head, merged_head, wave):
    if (isinstance(approved_head, str) and approved_head
            and isinstance(merged_head, str) and merged_head
            and approved_head != merged_head):
        return f"{key} merged at {short_sha(merged_head)} (approved at {short_sha(approved_head)}, wave {wave})"
    return f"{key} merged (wave {wave})"


def record_merged(key, record, wave, sha, out, head=None):
    """The merged event, with the merge commit and the PR head it merged (head), when read, and the tree its pre-merge
    check passed (checked_tree, #981), which the pin's skip of the tests goes by."""
    note = f"merged at {sha}, wave {wave}" if sha else f"merged, wave {wave}; merge SHA not read"
    worker = merged_worker_notice(key, record)
    checked = (out.get("checked_trees") or {}).get(key)
    owner_text = merged_owner_notice_text(key, record.get("head"), head, wave)
    append_event(captain_item_event(key, "merged", note, merge_sha=sha, head=head, checked_tree=checked),
                 messages=[*worker, *owner_notice("merged", key, owner_text)])
    out["recorded"] += 1
    out["merged"].append({"item": key, "merge_sha": sha})
    if worker:
        list_message(out, record.get("session"), key, merged_message(key))


def dep_problem(gh, key, record, aliases, plan, merged_now):
    """Why this item's after list stops it now, or None. `after` means deployed
    before this merges, so a dep counts only as GitHub verifies it: facts did that
    for a dep outside this file's waves. One merged by this run proves nothing about
    a service, which isn't deployed yet. A ws dep is done when it's merged, and
    GitHub is asked: the ledger alone never counts (see dep_satisfied). A real plan
    has neither case, so this catches a note since the facts or an earlier wave's
    failure."""
    known = {aliases.get(dep, dep) for dep in plan["after"].get(key, [])}
    for dep in (aliases.get(dep, dep) for dep in record.get("after") or []):
        in_this_file = dep in plan["members"] or dep in plan["earlier"]
        if dep in known and not in_this_file:
            continue
        if repo_of(dep) in MERGE_ONLY_REPOS:
            if dep in merged_now or (read_pr(gh, dep, "state") or {}).get("state") == "MERGED":
                continue
            return f"after {dep}, which has not merged"
        if in_this_file:
            return f"after {dep}, which is not deployed yet"
        return f"after {dep}, added since the facts file"
    return None


def chain_problem(gh, key, plan, merged_now):
    """Why key's chain can't merge now, or None (#1482). Merging key lands every open PR its branch contains, so each must
    still be open into main at the head the facts read, ready, approved by the owner and with no failed check or unmet
    `after`. One that merged meanwhile must show that same head in main. GitHub is read first, key itself last, then the
    ledger and the approvals: the reads take a while."""
    if key in plan.get("chain_unread", ()):
        return CHAIN_UNREAD
    if not plan.get("below", {}).get(key):
        return None
    # The ones another arm of a fork landed are done. key itself is still read.
    lowers = [lower for lower in plan["below"][key] if lower not in merged_now]
    landed = set()
    for member in (*lowers, key):
        pr = read_pr(gh, member, "headRefOid,state,baseRefName")
        if pr is None:
            return f"{member} could not be read"
        if pr.get("baseRefName") != "main":
            return f"{member} targets {pr.get('baseRefName') or 'an unread branch'}, not main"
        if pr.get("headRefOid") != plan["heads"].get(member):
            return f"{member}'s head moved to {short_sha(pr.get('headRefOid'))}"
        if member != key and pr.get("state") == "MERGED" and head_landed(gh, member, plan["heads"][member])[0]:
            landed.add(member)
        elif pr.get("state") != "OPEN":
            return f"{member} reads {pr.get('state') or 'unknown'} now"
    events, trains = read_train_events()
    items, aliases = fold(events)
    failed = held_checks(trains, aliases)
    for member in (*lowers, key):
        if member in landed:
            continue
        record = items.get(aliases.get(member, member)) or {}
        if record.get("state") in ("merged", "deployed"):
            continue
        if member != key and member not in plan["members"]:
            return f"{member} isn't in this wave"
        problem = dep_problem(gh, member, record, aliases, plan, merged_now)
        if problem:
            return f"{member} waits: {problem}"
        problem = member_problem(member, record, aliases, failed, plan)
        if problem:
            return problem
    return None


def member_problem(member, record, aliases, failed, plan):
    """Why a PR to merge can't be now, by the ledger and the approvals alone, or None."""
    if record.get("state") != "ready":
        return f"the ledger says {member} is {record.get('state')} now"
    if failed.get(aliases.get(member, member)) == plan["heads"].get(member):
        return f"{member}'s pre-merge check failed at {short_sha(plan['heads'].get(member))}"
    if APPROVAL_CHECK is not None and not APPROVAL_CHECK(member):
        return f"{member} has no current owner approval from the Maestro page"
    return None


def hold_problem(gh, key, plan, merged_now, starting=False):
    """Why a hold of Trakker's (#505) stops key's merge now, or None: one on key, or on an open PR the merge would land
    too, by the facts or by that PR's head as GitHub reads it now: a push during a long check can put it in key's branch.
    starting marks key and what it lands in MERGING when nothing does."""
    asked = set()
    while True:
        with MERGE_LOCK:
            events, trains = read_train_events()
            items, aliases = fold(events)
            holds = merge_holds(trains, items, aliases)
            members = [aliases.get(member, member) for member in
                       (key, *(landed for landed in plan.get("lands", {}).get(key, ()) if landed not in merged_now))]
            for member in members:
                if member in holds:
                    return held_reason(member, holds, members[0])
            unasked = [held for held in holds if repo_of(held) == repo_of(key) and held not in asked]
            if not unasked:
                if asked:  # what the reads below took time for may have changed for any PR this lands
                    failed = held_checks(trains, aliases)
                    for member in (key, *(lower for lower in plan["below"].get(key, ()) if lower not in merged_now)):
                        record = items.get(aliases.get(member, member)) or {}
                        if record.get("state") in ("merged", "deployed"):
                            continue
                        problem = member_problem(member, record, aliases, failed, plan)
                        if problem is None and not dependencies(record, aliases) <= dependencies(
                                {"after": plan["after"].get(member)}, aliases):
                            problem = f"{member}'s dependencies changed"
                        if problem:
                            return f"{CHAIN_SKIP}: {problem}"
                if starting:
                    MERGING.update(members)
                return None
        for held in unasked:  # outside the lock: GitHub can be slow. A hold set meanwhile is asked about too.
            asked.add(held)
            pr = read_pr(gh, held, "headRefOid,state")
            if pr is None:
                return f"{UNREAD_SKIP} of {held}, whose merge is held: this may land it"
            if pr.get("state") == "OPEN":
                inside = head_contains(gh, key, pr.get("headRefOid"), plan["heads"][key])
                if inside is None:
                    return f"{UNREAD_SKIP} against {held}, whose merge is held: this may land it"
                if inside:
                    return held_reason(held, holds, key)
        if plan.get("fence"):
            plan["fence"]()  # WaveGone: the wave may have been abandoned during those reads


def leave_held_out(plan, unfinished, out):
    """Take what Trakker holds now (#505) out of the PRs this run is about to add to its wave: one held since the facts,
    or during the prepare step. unfinished: the members of a dead run carried on. They're in the wave already, so they
    stay, and merge_item skips them. One that a finished run skipped joins again as a new one does, so it's left out."""
    events, trains = read_train_events()
    holds = spread_holds(merge_holds(trains, *fold(events)), plan["lands"])
    left_out = [key for key in plan["members"] if key in holds and key not in unfinished]
    plan["members"] = [key for key in plan["members"] if key not in left_out]
    out["skipped"] += [{"item": key, "reason": held_text(holds[key])} for key in left_out]


def held_reason(held, holds, key):
    text = held_text(holds[held])
    return text if held == key else f"{CHAIN_SKIP}: it would land {held}, which is {text}"


def held_back(gh, key, plan, merged_now, out, starting=False):
    """Whether a hold stops key's merge now: key is then skipped, and stays approved. One stopped by another PR's hold, or
    by a failed read, is tried again: a push to either PR can free it."""
    # The repos first, asked again for each PR: a wave's checks can take hours (#1576).
    disagree = PROJECT.repo_problems() if starting and not out["dry_run"] else []
    problem = (f"{REPOS_DISAGREE}: {'; '.join(disagree)}" if disagree
               else hold_problem(gh, key, plan, merged_now, starting))
    if problem and problem.startswith(RETRIED_SKIPS):
        skip_retried(key, problem, out)
    elif problem:
        out["skipped"].append({"item": key, "reason": problem})
    return problem is not None


def chain_changed(gh, key, record, plan, merged_now, landed, out):
    """Whether key's chain can't be merged now: key is then skipped, and stays approved. One that landed meanwhile is
    recorded, and never merged again."""
    problem = chain_problem(gh, key, plan, merged_now)
    if problem:
        merged, sha, head = (False, None, None) if out["dry_run"] else landing(gh, key, None, plan["heads"][key])
        if merged:
            record_landed(key, record, plan, sha, head, merged_now, landed, out, "it merged meanwhile")
            return True
        skip_retried(key, f"{CHAIN_SKIP}: {problem}", out)
    return problem is not None


def settle_chain(gh, key, plan, merged_now, landed, out, unresolved):
    """Record each PR key's merge landed with it (#1482), or say why the chain didn't merge. GitHub marks them merged a
    moment after key, so one it still reads open counts once its head is in main. One that can't be shown there leaves the
    wave unfinished (unresolved), so the next run settles it."""
    lowers = [lower for lower in plan["below"].get(key, ()) if lower in plan["members"] and lower not in merged_now]
    if key not in merged_now:
        return
    if out["dry_run"]:
        for lower in lowers:
            merged_now.add(lower)
            out["would_merge"].append({"item": lower, "head": plan["heads"].get(lower), "output": [f"lands with {key}"]})
        return
    top, top_sha = landed.get(repo_of(key)) or (None, None)
    for lower in lowers:
        events, _ = read_train_events()
        items, aliases = fold(events)
        record = items.get(aliases.get(lower, lower)) or {}
        if record.get("state") in ("merged", "deployed"):
            merged_now.add(lower)
            continue
        head = plan["heads"].get(lower)
        pr = read_pr(gh, lower, "state,mergeCommit,headRefOid,baseRefName") or {}
        merged, sha, head = landing(gh, lower, pr, head)
        if not merged:
            unresolved[repo_of(key)] = lower
            reason = f"{key}, the top of its chain, merged, but GitHub doesn't show this one in main yet"
            out["skipped"].append({"item": lower, "reason": reason})
            out["tell_user"].append({"text": f"{lower}: {reason}. The wave stays unfinished and tries again.",
                                     "item": lower})
            continue
        if key in (out.get("checked_trees") or {}):
            out["checked_trees"][lower] = out["checked_trees"][key]
        record_merged(lower, record, plan["wave"], sha or (top_sha if top == key else None), out, head=head)
        merged_now.add(lower)


def conflict_message(key, head, main):
    """#716: the worker's notice of a conflict skip. Worded as the relay's rebase_conflict checks want: no merge or deploy
    word but "merge conflicts", and no PR but its own."""
    at = f" at {short_sha(main)}" if main else ""
    return (f"skipped {key}: it conflicts with main{at} (PR head {short_sha(head)}). Bring in origin/main, resolve the "
            "merge conflicts and push. It stays approved, and a later train takes it.")


def conflict_dedupe(key, head, main):
    """#716: a conflict skip's worker notice goes once per PR, head and main SHA (the outbox's dedupe)."""
    return f"conflict:{key}:{head or ''}:{main or ''}"


def main_head(gh, key):
    """The PR's repo's main head now, or None when it can't be read. One call."""
    data = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo_of(key)]}/git/ref/heads/main", "main's head", ("item", key))
    sha = ((data or {}).get("object") or {}).get("sha") if isinstance(data, dict) else None
    return sha if isinstance(sha, str) and FULL_SHA.fullmatch(sha) else None


def skip_retried(key, reason, out, notice_kind=None):
    """Skip an item that stays ready and approved: no event, no message to its worker, and a line
    for the owner, with notice_kind when it has one (a conflict's, #163). The loop tries it again
    (RETRIED_SKIPS)."""
    out["skipped"].append({"item": key, "reason": reason})
    out["tell_user"].append({"text": f"{key} was not merged: {reason}. It stays approved, and a later train "
                                     "merges it.", "item": key, **({"notice_kind": notice_kind} if notice_kind else {})})


def skip_conflict(key, head, session, main, out):
    skip_retried(key, f"{CONFLICT_SKIP} at {short_sha(head)}", out, notice_kind="skipped_conflict")
    out.setdefault("conflicts", []).append({"item": key, "session": session, "head": head, "main": main})


def report_batch_conflict(gh, key, head, main, out):
    """The surviving checks and merges may have taken hours. Recheck approval even for a scratch-only skip."""
    pr = read_pr(gh, key, "headRefOid,state,baseRefName") if main else None
    items, aliases = fold(read_train_events()[0])
    record = items.get(aliases.get(key, key)) or {}
    if record.get("state") != "ready":
        reason = f"it is no longer ready (ledger state: {record.get('state')})"
    elif APPROVAL_CHECK is not None and not APPROVAL_CHECK(key):
        reason = "no current owner approval from the Maestro page"
    else:
        if (pr and pr.get("state") == "OPEN" and pr.get("baseRefName") == "main"
                and pr.get("headRefOid") == head):
            skip_conflict(key, head, record.get("session"), main, out)
        else:
            skip_retried(key, f"{BATCH_CONFLICT_SKIP} at {short_sha(head)}", out)
        return
    out["skipped"].append({"item": key, "reason": reason})
    out["tell_user"].append({"text": f"{key} was not merged: {reason}.", "item": key})


def merge_retry_waits():
    text = os.environ.get("TRAIN_MERGE_RETRY_SECONDS")
    if text is None:
        return MERGE_RETRY_SECONDS
    try:
        return tuple(max(0.0, float(part)) for part in text.split(",") if part.strip())
    except ValueError:
        return MERGE_RETRY_SECONDS


def server_error(*texts):
    return any(SERVER_ERROR.search(text or "") for text in texts)


def merge_commit_of(head, compare):
    """The commit on main itself whose merge brought head in, directly or inside its chain's top (#1482), from a compare
    of head...main. None when the commits don't show it: a chain's own commits hold head too, and are no merge of it."""
    commits = [commit for commit in compare.get("commits") or [] if isinstance(commit, dict)]
    parents = {commit.get("sha"): [parent.get("sha") for parent in commit.get("parents") or [] if isinstance(parent, dict)]
               for commit in commits}
    if not commits or compare.get("total_commits", len(commits)) != len(commits):
        return None  # a cut list doesn't end at main
    holds, found = {head}, True
    while found:
        found = {sha for sha in parents if sha not in holds and holds.intersection(parents[sha])}
        holds |= found
    # Main's own commits are its first parents. The oldest one that holds head merged it.
    merge, sha = None, commits[-1].get("sha")
    while sha in parents and sha in holds:
        merge, sha = sha, next(iter(parents[sha]), None)
    if sha == head or len(parents.get(merge, ())) < 2:
        return None
    return merge if isinstance(merge, str) and FULL_SHA.fullmatch(merge) else None


def head_landed(gh, key, head):
    """(True, the merge commit or None) when GitHub shows head in the PR's repo's main: the merge landed, whatever the PR
    reads. (False, None) when it doesn't, and (None, None) when the compare can't be read. One call."""
    repo = repo_of(key)
    data = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/compare/{head}...main", f"compare {short_sha(head)}...main",
                   ("item", key))
    if not isinstance(data, dict) or not data.get("status"):
        return None, None
    if data["status"] not in ("ahead", "identical"):
        return False, None
    return True, merge_commit_of(head, data)


def landing(gh, key, pr, head):
    """Whether main has key's PR, as read_pr read it (with its baseRefName): what every path goes by before it records a
    merge (#1482). (True, the merge commit or None, the head merged), (False, None, head), or (None, None, head) when
    GitHub can't say. A PR that reads merged isn't enough: retargeted, it merged into another branch. Then, and while it
    reads open or can't be read, its head has to be in main."""
    pr = pr or {}
    if pr.get("state") == "MERGED" and FULL_SHA.fullmatch(str(pr.get("headRefOid"))):
        head = pr["headRefOid"]
        if pr.get("baseRefName") == "main":
            return True, (pr.get("mergeCommit") or {}).get("oid"), head
    if not FULL_SHA.fullmatch(str(head)):
        return None, None, head
    return (*head_landed(gh, key, head), head)


def skip_merged_elsewhere(key, pr, out):
    """The PR reads merged and main doesn't have it: never recorded merged."""
    reason = f"it merged into {pr.get('baseRefName') or 'an unread branch'}, and main doesn't have it"
    out["skipped"].append({"item": key, "reason": reason})
    out["tell_user"].append({"text": f"{key} was not recorded merged: {reason}.", "item": key})


def record_landed(key, record, plan, sha, head, merged_now, landed, out, why=None):
    """A merge landing shows in main, though the PR may still read open: recorded merged, never merged again. why: what
    to tell the owner, when it's news."""
    if not out["dry_run"]:
        record_merged(key, record, plan["wave"], sha, out, head=head)
    merged_now.add(key)
    landed[repo_of(key)] = (key, sha)
    if why is None:
        return
    out["tell_user"].append({"text": f"{key}: {why}, and GitHub shows its head {short_sha(head)} in main, so it is "
                                     "recorded merged and not merged again.", "item": key})


def dependencies(record, aliases):
    return {aliases.get(dep, dep) for dep in record.get("after") or []}


def dependencies_changed(key, checked, fresh, aliases, out):
    if dependencies(fresh, aliases) == checked:
        return False
    skip_retried(key, DEPENDENCIES_SKIP, out)
    return True


def checked_pr_current(pr, key, head, out):
    """A main fetch may have taken minutes. Confirm the checked PR again before dispatch."""
    if pr is None:
        skip_retried(key, f"{UNREAD_SKIP} after its pre-merge check", out)
    elif pr.get("state") != "OPEN":
        skip_retried(key, f"it reads {pr.get('state') or 'unknown'} now, after its pre-merge check", out)
    elif pr.get("headRefOid") != head:
        skip_retried(key, f"{MOVED_SKIP} during its pre-merge check: {short_sha(head)} then, "
                          f"{short_sha(pr.get('headRefOid'))} now", out)
    elif pr.get("baseRefName") != "main":
        reason = (f"it targets {pr.get('baseRefName') or 'an unread branch'}, not main, since its pre-merge check "
                  "began")
        out["skipped"].append({"item": key, "reason": reason})
        out["tell_user"].append({"text": f"{key} was not merged: {reason}.", "item": key})
    else:
        return True
    return False


def merge_item(gh, key, plan, merged_now, landed, out, *, batch_passed=None, batch_expected_main=None,
               unresolved=None):
    """Hand one item to the hook's merge and record what happened. Everything is read
    again here: a worker may have noted something since the facts file. The head merged is
    the one the facts file read, and only while GitHub still reads it: the approval is of the
    PR, so a push since the owner's Approve doesn't stop it, but nobody's facts have seen a head
    that moved since that read."""
    events, _ = read_train_events()
    items, aliases = fold(events)
    record = items.get(aliases.get(key, key)) or {}
    if record.get("state") != "ready":
        out["skipped"].append({"item": key, "reason": f"the ledger says {record.get('state')} now"})
        return
    problem = dep_problem(gh, key, record, aliases, plan, merged_now)
    if problem:
        # Not a failure, so no event and no message: it waits for a later wave.
        out["skipped"].append({"item": key, "reason": problem})
        out["tell_user"].append({"text": f"{key} was not merged: {problem}. It stays ready for a later wave.",
                                 "item": key})
        return
    if not record.get("worktree"):
        block_item(key, record, "no worktree recorded", out)
        return
    approved = record.get("head")
    if not isinstance(approved, str) or not FULL_SHA.fullmatch(approved):
        block_item(key, record, "head moved since ready: no approved head recorded", out)
        return
    head = plan["heads"].get(key)
    unresolved = {} if unresolved is None else unresolved
    pr = read_pr(gh, key, "headRefOid,state,mergeCommit,baseRefName")
    if pr is None and key in plan.get("resumed", ()):
        leave_unresolved(key, unresolved, out)
        return
    if pr is None or not isinstance(head, str) or not FULL_SHA.fullmatch(head):
        reason = f"{UNREAD_SKIP}, so it was not merged"
        out["skipped"].append({"item": key, "reason": reason})
        out["tell_user"].append({"text": f"{key}: {reason}. A later train can pick it up.", "item": key})
        return
    if pr.get("state") == "MERGED":
        # Already merged, so the merge script is never handed it again (#154): a dead run's
        # merge, still running when the facts were read, that finished before this read.
        # With the head GitHub says it merged (#142's approval carries across a push), as every other path records.
        merged, sha, merged_head = landing(gh, key, pr, head)
        if merged and sha:
            record_landed(key, record, plan, sha, merged_head, merged_now, landed, out)
            out["settled"].append({"item": key, "merge_sha": sha})
            return
        if merged is False:
            skip_merged_elsewhere(key, pr, out)
            return
        if key in plan.get("resumed", ()):
            leave_unresolved(key, unresolved, out)
            return
        reason = "it reads merged, and its merge commit could not be read, so it was not merged again"
        out["skipped"].append({"item": key, "reason": reason})
        out["tell_user"].append({"text": f"{key}: {reason}. A later train can pick it up.", "item": key})
        return
    if pr.get("headRefOid") != head:
        skip_retried(key, f"{MOVED_SKIP} since the facts read it: {short_sha(head)} then, "
                          f"{short_sha(pr.get('headRefOid'))} now", out)
        return
    if held_checks(read_train_events()[1], aliases).get(aliases.get(key, key)) == head:
        # Whatever facts file started this merge: only a new head is checked again (#981). Its line went at the failure.
        out["skipped"].append({"item": key, "reason": f"{CHECK_FAILED_SKIP} {short_sha(head)}: a push to the PR "
                                                      "clears it"})
        return
    if APPROVAL_CHECK is not None and not APPROVAL_CHECK(key):
        # Checked last, right before the merge script: a ready with no current owner approval (a
        # worker's, an imported one, one a session wrote) is never merged. Nothing is recorded:
        # the Maestro page offers Approve, and an Approve then lets a later train take it.
        reason = "no current owner approval from the Maestro page"
        out["skipped"].append({"item": key, "reason": reason})
        out["tell_user"].append({"text": f"{key} was not merged: {reason}.", "item": key})
        return
    if held_back(gh, key, plan, merged_now, out):
        return  # before a check that can take hours; asked again right before the merge
    if not out["dry_run"]:
        # A merge that landed under a GitHub error (#193), before a restart or a retry: recorded, never merged twice.
        merged, sha, _ = landing(gh, key, pr, head)
        if merged:
            record_landed(key, record, plan, sha, head, merged_now, landed, out, "it reads open")
            return
        if merged is None and key in plan.get("resumed", ()):
            leave_unresolved(key, unresolved, out)
            return
        if APPROVAL_CHECK is not None and not APPROVAL_CHECK(key):
            # Asked again: the compare can take a while, and an approval cancelled meanwhile never merges.
            reason = "no current owner approval from the Maestro page"
            out["skipped"].append({"item": key, "reason": reason})
            out["tell_user"].append({"text": f"{key} was not merged: {reason}.", "item": key})
            return

    if chain_changed(gh, key, record, plan, merged_now, landed, out):
        return

    checked_main = None

    def current():
        return checked_pr_current(read_pr(gh, key, "headRefOid,state,baseRefName"), key, head, out)

    def check_one(validate=current):
        nonlocal checked_main
        checked_main = pre_merge(gh, key, head, record, plan, merged_now, out, validate)
        return checked_main

    if premerge.configured(key):
        if batch_passed and key in batch_passed:
            if not out["dry_run"]:
                # #1040: re-read head, state and baseRefName right before a batch-authorized merge.
                if not current():
                    return
                # #1040: check expected main after the initial PR and compare reads.
                batch_ok = True
                if batch_expected_main is not None:
                    repo_name = repo_of(key)
                    exp = batch_expected_main.get(repo_name)
                    batch_ok = False
                    if exp is not None:
                        exp_sha, exp_tree = exp
                        try:
                            cur_sha, cur_tree = premerge.main_state(repo_name)
                            batch_ok = (cur_sha == exp_sha and (exp_tree is None or cur_tree == exp_tree))
                        except premerge.CheckError:
                            batch_ok = False
                    if not batch_ok:
                        for member in list(batch_passed):
                            if repo_of(member) == repo_name:
                                batch_passed.pop(member, None)
                        batch_expected_main.pop(repo_name, None)
                        if not check_one():
                            return
                if batch_ok:
                    if not current():
                        return
                    events_now, _ = read_train_events()
                    items_now, aliases_now = fold(events_now)
                    fresh = items_now.get(aliases_now.get(key, key)) or {}
                    if dependencies_changed(key, dependencies(record, aliases), fresh, aliases_now, out):
                        return
                    if fresh.get("state") != "ready":
                        out["skipped"].append({"item": key, "reason": f"the ledger says {fresh.get('state')} now, after its "
                                                                      "pre-merge check"})
                        return
                    if APPROVAL_CHECK is not None and not APPROVAL_CHECK(key):
                        reason = "no current owner approval from the Maestro page: it went while the pre-merge check ran"
                        out["skipped"].append({"item": key, "reason": reason})
                        out["tell_user"].append({"text": f"{key} was not merged: {reason}.", "item": key})
                        return
                    out.setdefault("checked_trees", {})[key] = batch_passed[key]
            else:
                out.setdefault("checked_trees", {})[key] = batch_passed[key]
        elif not check_one():
            return
    if not out["dry_run"] and chain_changed(gh, key, record, plan, merged_now, landed, out):
        return
    if plan.get("fence"):
        # WaveGone: the wave was abandoned or replaced since the run read it, maybe during an earlier member's check,
        # which can take hours (#981). No merge, and no later member.
        plan["fence"]()
    if held_back(gh, key, plan, merged_now, out, starting=True):
        return

    step = HOOK.merge(key, head, record["worktree"], dry_run=out["dry_run"])
    out["commands"].append(step["argv"])
    code, stdout, stderr = plans.run_script(step)
    message = HOOK.reason(code, stdout, stderr)
    if out["dry_run"]:
        if code == 0:
            merged_now.add(key)
            out["would_merge"].append({"item": key, "head": head, "output": stdout.splitlines()})
        else:
            block_item(key, record, message, out)
        return

    # What GitHub says decides, not the exit code: the script can fail after the merge landed.
    pr = read_pr(gh, key, "state,mergeCommit,mergeable,headRefOid,baseRefName")
    state = pr.get("state") if pr else None
    tries = 1
    waits = merge_retry_waits()

    def settled_merge(pr):
        """True when what GitHub read after the merge script settles the item: main has it, whatever the PR reads, or it
        merged somewhere else, or it merged and GitHub can't say where. Else landing's own answer, False or None."""
        merged, sha, merged_head = landing(gh, key, pr, head)
        reads_merged = (pr or {}).get("state") == "MERGED"
        if not merged:
            if reads_merged and merged is None:
                leave_unresolved(key, unresolved, out, "it reads merged, and GitHub could not show whether main has it")
            elif reads_merged:
                skip_merged_elsewhere(key, pr, out)
            return reads_merged or merged
        record_landed(key, record, plan, sha, merged_head, merged_now, landed, out,
                      None if reads_merged else f"{SCRIPT} got a GitHub server error ({message})")
        if reads_merged and code != 0:
            out["tell_user"].append({"text": f"{key} merged at {short_sha(sha)}, but {SCRIPT} then failed: {message}. "
                                             "Check its main checkout.", "item": key})
        return True

    def retry_current(*, settling=False):
        # A 502 can land while git fetches main or a replacement check runs.
        latest = read_pr(gh, key, "headRefOid,state,baseRefName,mergeCommit")
        if settling or (latest or {}).get("state") in (None, "MERGED"):
            if not settled_merge(latest):
                unresolved[repo_of(key)] = key
                if settling:  # The replacement check already recorded its skip.
                    out["tell_user"].append({"item": key, "text": f"{key}: the earlier merge is unconfirmed after "
                                                               "a GitHub server error, so the wave stays unfinished."})
                else:
                    skip_retried(key, f"{UNREAD_SKIP} after a GitHub server error, so the wave stays unfinished", out)
            return False
        return checked_pr_current(latest, key, head, out)

    def settled_between_tries():
        """True when the item was settled (recorded, or skipped still approved) without another try: its head moved,
        the merge landed, or its approval or ready went. Asked after each server error, before blocking and before
        each retry."""
        # Landed first: a merge that landed and then saw a push is still this approval's merge.
        if settled_merge(pr):
            return True
        if state == "OPEN" and FULL_SHA.fullmatch(str(pr.get("headRefOid"))) and pr["headRefOid"] != head:
            skip_retried(key, f"{MOVED_SKIP} between merge tries: {short_sha(head)} then, "
                              f"{short_sha(pr.get('headRefOid'))} now", out)
            return True
        if state == "OPEN" and pr.get("baseRefName") and pr.get("baseRefName") != "main":
            reason = f"it targets {pr.get('baseRefName')}, not main, between merge tries"
            out["skipped"].append({"item": key, "reason": reason})
            out["tell_user"].append({"text": f"{key} was not merged: {reason}.", "item": key})
            return True
        return False

    while code != 0 and state != "MERGED" and server_error(stdout, stderr):
        # A GitHub server error (#193). Did it land, or did the head move? Else try again, the same approved head only.
        if settled_between_tries():
            return
        if tries > len(waits):
            block_item(key, record, f"GitHub answered with a server error on all {tries} tries ({message}), and "
                                    "nothing shows it merged. Once GitHub is back, re-approving it on the Maestro page "
                                    "is the fix", out)
            return
        MERGING.clear()  # nothing runs while it waits, so a hold is taken again
        time.sleep(waits[tries - 1])
        pr = read_pr(gh, key, "state,mergeCommit,mergeable,headRefOid,baseRefName")
        state = pr.get("state") if pr else None
        if state == "MERGED":
            break
        if settled_between_tries():
            return
        # The approval may have gone during the wait (a cancelled ship when ready, a worker's note): never merged then.
        events, _ = read_train_events()
        items_now, aliases_now = fold(events)
        fresh = items_now.get(aliases_now.get(key, key)) or {}
        if fresh.get("state") != "ready" or (APPROVAL_CHECK is not None and not APPROVAL_CHECK(key)):
            reason = "its approval or ready went while it waited to retry after a GitHub server error"
            out["skipped"].append({"item": key, "reason": reason})
            out["tell_user"].append({"text": f"{key} was not merged: {reason}.", "item": key})
            return
        problem = dep_problem(gh, key, fresh, aliases_now, plan, merged_now)
        if problem:
            # An `after` noted (and approved again) during the wait still holds it, as before the first try.
            out["skipped"].append({"item": key, "reason": problem})
            out["tell_user"].append({"text": f"{key} was not merged: {problem}. It stays ready for a later wave.",
                                     "item": key})
            return
        if checked_main or (batch_passed and key in batch_passed and batch_expected_main is not None):
            repo_name = repo_of(key)
            exp = (checked_main, None) if checked_main else batch_expected_main.get(repo_name)
            main_ok = False
            if exp is not None:
                exp_sha, exp_tree = exp
                try:
                    cur_sha, cur_tree = premerge.main_state(repo_name)
                    main_ok = (cur_sha == exp_sha and (exp_tree is None or cur_tree == exp_tree))
                except premerge.CheckError:
                    main_ok = False
            if not retry_current():
                return
            if not main_ok:
                if not checked_main:
                    for member in list(batch_passed):
                        if repo_of(member) == repo_name:
                            batch_passed.pop(member, None)
                    batch_expected_main.pop(repo_name, None)
                skipped, told = len(out["skipped"]), len(out["tell_user"])
                if not check_one(retry_current):
                    # A failed replacement check can return before validation. The 502
                    # is still outstanding even if GitHub continues to read OPEN.
                    if key not in merged_now and repo_name not in (unresolved or {}):
                        check_end = len(out["tell_user"])
                        retry_current(settling=True)
                        if key in merged_now:
                            # Keep the check history, but don't report a landed PR as skipped.
                            del out["skipped"][skipped:]
                            del out["tell_user"][told:check_end]
                    return
            else:
                checked_deps = dependencies(fresh, aliases_now)
                # Re-check ready and owner approval after the retry's main fetch, right before fence and merge.
                events_now, _ = read_train_events()
                items_now, aliases_now = fold(events_now)
                fresh = items_now.get(aliases_now.get(key, key)) or {}
                if dependencies_changed(key, checked_deps, fresh, aliases_now, out):
                    return
                if fresh.get("state") != "ready" or (APPROVAL_CHECK is not None and not APPROVAL_CHECK(key)):
                    reason = "its approval or ready went while it waited to retry after a GitHub server error"
                    out["skipped"].append({"item": key, "reason": reason})
                    out["tell_user"].append({"text": f"{key} was not merged: {reason}.", "item": key})
                    return
        if chain_changed(gh, key, record, plan, merged_now, landed, out):
            return
        if plan.get("fence"):
            plan["fence"]()  # WaveGone: an Abandon during the wait means no retry, as before the first try (#981)
        if held_back(gh, key, plan, merged_now, out, starting=True):
            return
        tries += 1
        step = HOOK.merge(key, head, record["worktree"], dry_run=False)
        out["commands"].append(step["argv"])
        code, stdout, stderr = plans.run_script(step)
        message = HOOK.reason(code, stdout, stderr)
        pr = read_pr(gh, key, "state,mergeCommit,mergeable,headRefOid,baseRefName")
        state = pr.get("state") if pr else None
    # Whatever the exit: a merge that landed while GitHub still reads the PR open (#192's lag), or that a retry
    # refused for another reason after it landed, is recorded merged, never blocked.
    settled = settled_merge(pr)
    if settled:
        return
    if code == 0 and pr is None and settled is False:
        leave_unresolved(key, unresolved, out, f"{SCRIPT} finished, but the PR could not be read and main doesn't have it")
    elif code == 0 and pr is None:
        record_merged(key, record, plan["wave"], None, out, head=head)
        merged_now.add(key)
        landed[repo_of(key)] = (key, None)
        out["tell_user"].append({"text": f"{key}: {SCRIPT} finished but the PR could not be read, so its merge SHA "
                                         "is not recorded.", "item": key})
    elif code == 0:
        block_item(key, record, f"{SCRIPT} finished but the PR reads {state}", out)
        out["tell_user"].append({"text": f"{key}: {SCRIPT} finished but the PR reads {state}.", "item": key})
    elif pr is None:
        block_item(key, record, f"{message} (and the PR state could not be read)", out)
        out["tell_user"].append({"text": f"{key}: {SCRIPT} failed and the PR state could not be read, so it may have "
                                         f"merged: {message}", "item": key})
    elif state == "OPEN" and FULL_SHA.fullmatch(str(pr.get("headRefOid"))) and pr["headRefOid"] != head:
        # A push landed between the read and the merge (a hook that matches the head refused it): not the PR's fault.
        skip_retried(key, f"{MOVED_SKIP} during the merge: {short_sha(head)} then, "
                          f"{short_sha(pr.get('headRefOid'))} now", out)
    elif state == "OPEN" and pr.get("mergeable") == "CONFLICTING":
        skip_conflict(key, head, record.get("session"), main_head(gh, key), out)
    else:
        block_item(key, record, message, out)


def check_event(phase, key, head, wave, **fields):
    return build_train_event("check", phase=phase, wave=wave, item=key, head=head, **fields)


def retries_in_a_row(key, head):
    """How many of key's latest pre-merge checks, all at head, ended in a row with the retry code (#988)."""
    events, trains = read_train_events()
    _, aliases = fold(events)
    key = aliases.get(key, key)
    count = 0
    for event in reversed(trains):
        if event.get("event") != "check" or aliases.get(event["item"], event["item"]) != key:
            continue
        if event.get("phase") in ("started", "cut-short"):
            continue
        if event.get("phase") != "skipped" or event.get("retry") is not True or event.get("head") != head:
            break
        count += 1
    return count


def _batch_eligible(gh, repo, members, plan, merged_now):
    """Eligible [(key, head, record), ...] in repo for a combined pre-merge check (#1040). Ineligible items are left
    untouched here so merge_item records their exact skip/block/settle outcome."""
    events, trains = read_train_events()
    items, aliases = fold(events)
    failed = held_checks(trains, aliases)
    eligible = []
    eligible_keys = set()
    for key in members:
        if repo_of(key) != repo:
            continue
        canon = aliases.get(key, key)
        record = items.get(canon)
        if not record or record.get("state") != "ready":
            continue
        if not record.get("worktree"):
            continue
        approved = record.get("head")
        if not isinstance(approved, str) or not FULL_SHA.fullmatch(approved):
            continue
        head = plan["heads"].get(key)
        if not isinstance(head, str) or not FULL_SHA.fullmatch(head):
            continue
        if failed.get(canon) == head:
            continue
        if APPROVAL_CHECK is not None and not APPROVAL_CHECK(key):
            continue
        if dep_problem(gh, key, record, aliases, plan, merged_now | eligible_keys):
            continue
        pr = read_pr(gh, key, "headRefOid,state,mergeCommit")
        if pr is None or pr.get("state") == "MERGED" or pr.get("headRefOid") != head:
            continue
        if chain_problem(gh, key, plan, merged_now) or hold_problem(gh, key, plan, merged_now):
            continue
        eligible.append((key, head, record))
        eligible_keys.add(key)
    return eligible


def _verify_batch_after_pass(gh, repo, eligible, main_checked, plan, merged_now):
    """True when main, every PR's head/base/state/approval/deps, and the wave fence still match what was checked."""
    if plan.get("fence"):
        plan["fence"]()
    try:
        if premerge.current_main(repo) != main_checked:
            return False
    except premerge.CheckError:
        return False
    eligible_keys = {key for key, _head, _record in eligible}
    for key, head, _record in eligible:
        pr = read_pr(gh, key, "headRefOid,state,baseRefName")
        if (pr is None or pr.get("state") in ("MERGED", "CLOSED")
                or pr.get("headRefOid") != head or pr.get("baseRefName") != "main"):
            return False
    events, _ = read_train_events()
    items_now, aliases_now = fold(events)
    for key, _head, _record in eligible:
        fresh = items_now.get(aliases_now.get(key, key)) or {}
        if fresh.get("state") != "ready":
            return False
        if dep_problem(gh, key, fresh, aliases_now, plan, merged_now | eligible_keys):
            return False
        if APPROVAL_CHECK is not None and not APPROVAL_CHECK(key):
            return False
    return True


def prior_merges(repo, plan, merged_now):
    """Keep both the landed commit and the merged head (fold drops the head after ready)."""
    keys = {key for key in merged_now.union(plan.get("resumed", ())) if repo_of(key) == repo}
    if not keys:
        return []
    events, _ = read_train_events()
    latest = {e["item"]: e for e in events if e["item"] in keys and e.get("state")}
    return [e for e in latest.values() if e["state"] == "merged"]


def halve(keys):
    middle = (len(keys) + 1) // 2
    return [keys[:middle], keys[middle:]]


def split_known_failures(entries, wave):
    """#1480: the parts to check entries, [(key, head)] of one repo, in: one, unless a combined check of this wave already
    failed, as before a controller's restart. Then each failed group is halved as the run that saw it fail would have. A
    failure counts while every PR of its group still to merge is here at the head it had: once the bad one is held,
    pushed or gone, the rest may well pass together."""
    events, trains = read_train_events()
    items, aliases = fold(events)
    heads, parts = dict(entries), [[key for key, _head in entries]]
    for group in failed_groups(trains, aliases, wave):
        left = {key for key in group if (items.get(key) or {}).get("state") not in ("merged", "deployed")}
        if not left or any(heads.get(key) != group[key] for key in left):
            continue
        first, second = halve(list(group))
        parts = [piece for part in parts
                 for piece in ([key for key in part if key in first], [key for key in part if key in second],
                               [key for key in part if key not in group]) if piece]
    return parts


def pre_merge_batch(gh, repo, eligible, plan, merged_now, out, pending_conflicts):
    """Return passed trees, skipped keys, checked main and step trees. Skips (conflicts or EX_TEMPFAIL)
    can coexist with a pass or a per-PR fallback for the remaining heads. The trees are None when the check failed: the
    group is never run again whole (#1480), so the caller halves it."""
    entries = [(key, head) for key, head, _record in eligible]
    if out["dry_run"]:
        out["commands"].extend(premerge.preview_batch(repo, entries))
        return {key: None for key, _head in entries}, set(), None, {}
    wave = plan["wave"]
    batch_id = f"w{wave}-{repo}-{secrets.token_hex(4)}"
    append_events([check_event("started", key, head, wave, batch=batch_id, run=1) for key, head in entries])
    out["recorded"] += len(entries)

    skipped = set()
    while True:
        check = premerge.run_batch(repo, entries, wave, allow_retry=False, prior=prior_merges(repo, plan, merged_now))
        if check["result"] != "conflict":
            break
        # No command ran. Keep the other starts open under this batch ID while run_batch
        # fetches main again and builds a fresh scratch tree in the original order.
        key = check["at"]
        head = next(h for k, h in entries if k == key)
        eligible = [row for row in eligible if row[0] != key]
        entries = [(k, h) for k, h, _ in eligible]
        events = [check_event("skipped", key, head, wave, batch=batch_id, run=1,
                              why="conflict", main=check["main"])]
        if len(entries) == 1:
            events.append(check_event("skipped", *entries[0], wave, batch=batch_id, run=1,
                                      why=f"conflict merging {key}", main=check["main"]))
        append_events(events, check=plan.get("fence"))
        out["recorded"] += len(events)
        pending_conflicts.setdefault(repo, []).append((key, head))
        skipped.add(key)
        if len(entries) == 1:
            return {}, skipped, None, {}

    result = check["result"]
    run_num = check.get("run", 1)
    main = check.get("main")
    if result == "cut-short":
        append_events([check_event("cut-short", key, head, wave, batch=batch_id, run=run_num,
                                   why="the controller stopped") for key, head in entries])
        out["recorded"] += len(entries)
        raise premerge.CheckCut(f"{repo} combined pre-merge check was cut short by the controller's stop")
    if result == "failed":
        fields = {name: check[name] for name in ("main", "tree", "log", "tests") if check.get(name)}
        append_events([check_event("failed", key, head, wave, batch=batch_id, run=run_num,
                                   why=check.get("why"), **fields) for key, head in entries], check=plan.get("fence"))
        out["recorded"] += len(entries)
        return None, skipped, None, {}
    if result == "retry":
        reason = f"{CHECK_ERROR_SKIP}: {check['why']}"
        evts = []
        messages = []
        for key, head, _record in eligible:
            times = retries_in_a_row(key, head) + 1
            if times == premerge.RETRY_TELL_AFTER:
                messages.append({"session": None, "item": key,
                                 "text": f"{key} was not merged: {reason} ({times} times in a row at {short_sha(head)}). "
                                         "It stays approved, and a later train checks it again."})
            evts.append(check_event("skipped", key, head, wave, batch=batch_id, run=run_num,
                                    why=check["why"], retry=True, **({"main": main} if main else {})))
            out["skipped"].append({"item": key, "reason": reason})
        append_events(evts, messages=messages)
        out["recorded"] += len(entries)
        return {}, skipped | {key for key, _head in entries}, None, {}
    if result != "passed":
        why = check.get("why") or result
        append_events([check_event("skipped", key, head, wave, batch=batch_id, run=run_num, why=why,
                                   **({"main": main} if main else {})) for key, head in entries])
        out["recorded"] += len(entries)
        return {}, skipped, None, {}

    extra = {"flaky_tests": check["flaky_tests"]} if check.get("flaky_tests") else {}
    append_events([check_event("passed", key, head, wave, batch=batch_id, run=run_num,
                               main=main, tree=check["tree"], **extra) for key, head in entries])
    out["recorded"] += len(entries)
    if not _verify_batch_after_pass(gh, repo, eligible, main, plan, merged_now):
        return {}, skipped, None, {}
    return {key: check["tree"] for key, _head in entries}, skipped, main, dict(check.get("step_trees") or {})


def pre_merge(gh, key, head, record, plan, merged_now, out, validate, *, refresh=True):
    """#981, #1040: check a PR before its merge, on main as the wave's earlier merges left it. A failure gets one retry,
    which a restart between the two runs doesn't renew (#1480). Returns the checked main SHA on success. Otherwise out says why it wasn't merged. A rehearsal only lists what it would run."""
    if out["dry_run"]:
        out["commands"].extend(premerge.preview(key, head))
        return True
    wave = plan["wave"]
    session = record.get("session")
    events, trains = read_train_events()
    allow_retry = not retry_spent(trains, fold(events)[1], wave, key, head)
    append_events([check_event("started", key, head, wave, run=1)])
    out["recorded"] += 1

    def on_run1_fail(first):
        fields = {name: first[name] for name in ("main", "tree", "log", "tests") if first.get(name)}
        append_events([check_event("failed", key, head, wave, run=1, retrying=True, why=first.get("why"), **fields)])
        out["recorded"] += 1
        if plan.get("fence"):
            plan["fence"]()
        append_events([check_event("started", key, head, wave, run=2)])
        out["recorded"] += 1

    check = premerge.run(key, head, wave, allow_retry=allow_retry, on_run1_fail=on_run1_fail if allow_retry else None,
                          prior=prior_merges(repo_of(key), plan, merged_now))
    result = check["result"]
    run_num = check.get("run", 1)
    main = check.get("main")
    if result == "cut-short":
        append_events([check_event("cut-short", key, head, wave, run=run_num, why="the controller stopped")])
        out["recorded"] += 1
        raise premerge.CheckCut(f"{key}'s pre-merge check was cut short by the controller's stop")
    if result == "failed":
        text = premerge.failure_text(key, head, check)
        fields = {name: check[name] for name in ("main", "tree", "log", "tests") if check.get(name)}
        # The owner's message goes with the failure, not when the run ends: a later check can take hours (#981).
        append_events([check_event("failed", key, head, wave, run=run_num, why=check.get("why"), **fields)],
                      check=plan.get("fence"),
                      messages=[outbox_message(session, key, text, notice_kind="pre_merge_failed"),
                                {"session": None, "item": key, "text": text, "notice_kind": "pre_merge_failed"}])
        out["recorded"] += 1
        # The command's summary first: the merge's finished event keeps 300 characters of a reason.
        names = "; ".join(part for part in (check.get("why"), ", ".join(check.get("tests") or [])) if part)
        log = f"; log {check['log']}" if check.get("log") else ""
        out["skipped"].append({"item": key, "reason": f"pre-merge check failed: {names}{log}"})
        # The controller's loop makes it an attention row, once a head, that takes the message already sent.
        out["tell_user"].append({"text": text, "item": key, "notice_kind": "pre_merge_failed",
                                 "attention": {"kind": "pre-merge-failed", "subject": f"{key} at {short_sha(head)}",
                                               "sent": True}})
        list_message(out, session, key, text)
        return False
    if result == "retry":
        # #988: the command couldn't check. No hold and no worker line; the loop runs it again (CHECK_ERROR_SKIP).
        reason = f"{CHECK_ERROR_SKIP}: {check['why']}"
        times = retries_in_a_row(key, head) + 1
        # The owner's line goes with the event that makes it due, as a failure's does: a later check can take hours.
        told = ([{"session": None, "item": key,
                  "text": f"{key} was not merged: {reason} ({times} times in a row at {short_sha(head)}). It stays "
                          "approved, and a later train checks it again."}]
                if times == premerge.RETRY_TELL_AFTER else [])
        append_events([check_event("skipped", key, head, wave, run=run_num, why=check["why"], retry=True,
                                   **({"main": main} if main else {}))], messages=told)
        out["recorded"] += 1
        out["skipped"].append({"item": key, "reason": reason})
        return False
    if result != "passed":
        append_events([check_event("skipped", key, head, wave, run=run_num, why=check.get("why") or result,
                                   **({"main": main} if main else {}))])
        out["recorded"] += 1
        if result == "conflict":
            skip_conflict(key, head, session, main, out)
        elif result == "moved":
            skip_retried(key, f"{MOVED_SKIP} since the facts read it: {short_sha(head)} then, "
                              f"{short_sha(check.get('now'))} now", out)
        else:
            skip_retried(key, f"{CHECK_ERROR_SKIP}: {check.get('why')}", out)
        return False
    extra = {"flaky_tests": check["flaky_tests"]} if check.get("flaky_tests") else {}
    append_events([check_event("passed", key, head, wave, run=run_num, main=main, tree=check["tree"], **extra)])
    out["recorded"] += 1
    # The check may have taken hours: everything that lets it merge is asked again (#981). GitHub first, as its
    # reads take a while, then the ledger and the owner's approval, right before the merge.
    if not validate():
        return False
    events, _ = read_train_events()
    items_now, aliases_now = fold(events)
    checked = items_now.get(aliases_now.get(key, key)) or {}
    checked_deps = dependencies(checked, aliases_now)
    problem = dep_problem(gh, key, checked, aliases_now, plan, merged_now)
    if problem:
        out["skipped"].append({"item": key, "reason": problem})
        out["tell_user"].append({"text": f"{key} was not merged: {problem}. It stays ready for a later wave.",
                                 "item": key})
        return False
    try:
        current = premerge.current_main(repo_of(key))
    except premerge.CheckError as error:
        skip_retried(key, f"{CHECK_ERROR_SKIP}: {error}", out)
        return False
    if current != main:
        if refresh:
            if plan.get("fence"):
                plan["fence"]()
            return pre_merge(gh, key, head, record, plan, merged_now, out, validate, refresh=False)
        skip_retried(key, f"{CHECK_ERROR_SKIP}: main moved again during the check", out)
        return False
    if not validate():
        return False
    events, _ = read_train_events()
    items_now, aliases_now = fold(events)
    fresh = items_now.get(aliases_now.get(key, key)) or {}
    if dependencies_changed(key, checked_deps, fresh, aliases_now, out):
        return False
    if fresh.get("state") != "ready":
        out["skipped"].append({"item": key, "reason": f"the ledger says {fresh.get('state')} now, after its "
                                                      "pre-merge check"})
        return False
    if APPROVAL_CHECK is not None and not APPROVAL_CHECK(key):
        reason = "no current owner approval from the Maestro page: it went while the pre-merge check ran"
        out["skipped"].append({"item": key, "reason": reason})
        out["tell_user"].append({"text": f"{key} was not merged: {reason}.", "item": key})
        return False
    out.setdefault("checked_trees", {})[key] = check["tree"]
    return main


def pace_before(gh, key, landed, out):
    """Before a merge in a repo whose last merge may have started a run, wait for it."""
    last = landed.pop(repo_of(key), None)
    if last is None or repo_of(key) not in PACED_WORKFLOWS:
        return
    after, sha = last
    result = wait_for_run(gh, repo_of(key), sha) if sha else {"sha": None, "result": "no-sha", "waited_seconds": 0}
    out["paced"].append({"repo": repo_of(key), "after": after, **result})


def merge_summary(out):
    parts = []
    for word, field in (("merged", "merged"), ("would merge", "would_merge"),
                        *((("would settle", "settled"),) if out["dry_run"] else ())):
        if out[field]:
            parts.append(f"{word} {', '.join(entry['item'] for entry in out[field])}")
    for word, field in (("blocked", "blocked"), ("skipped", "skipped")):
        for entry in out[field]:
            parts.append(f"{word} {entry['item']}: {entry['reason']}")
    if out.get("gone"):
        parts.append(f"stopped, nothing more written for the wave: {out['gone']}")
    return f"wave {out['wave']}: " + ("; ".join(parts) if parts else "nothing to merge")


def merge_plan(facts, number):
    """Who is in the wave, from a facts file. Raises UsageError."""
    if facts.get("source") != "github":
        raise UsageError("this facts file has no GitHub facts, so no wave was verified")
    waves = [w for w in facts.get("waves") or [] if isinstance(w, dict)]
    wave = next((w for w in waves if w.get("wave") == number), None)
    # Absent is for the caller to judge: a dead run of this wave can still be finished.
    members = wave.get("items") if wave else []
    if not isinstance(members, list) or not all(isinstance(key, str) and is_pr_item(key) for key in members):
        raise UsageError(f"wave {number} must list PR items")
    earlier = {key for w in waves if isinstance(w.get("wave"), int) and w["wave"] < number
               for key in w.get("items") or []}
    rows = [row for row in facts.get("items") or [] if isinstance(row, dict) and isinstance(row.get("item"), str)]
    after = {row["item"]: row.get("after") or [] for row in rows}
    # The PR head each item's facts read: the one a merge hands the script.
    heads = {row["item"]: row.get("head_oid") for row in rows}
    # The open PRs each one's branch contains (#1482).
    below = {row["item"]: row["below"] for row in rows if row.get("below")}
    unread = {row["item"] for row in rows if row.get("chain_unread")}
    return {"wave": number, "members": sorted(members, key=item_sort_key), "earlier": earlier, "after": after,
            "heads": heads, "below": below, "lands": lands_in(rows), "chain_unread": unread,
            "absent": wave is None}


def leave_unresolved(key, unresolved, out, reason="GitHub could not show whether the dead run's merge of it landed"):
    """A dead run's item that may have landed (#1482): GitHub can't say, so it's neither merged again nor given up."""
    unresolved[repo_of(key)] = key
    out["skipped"].append({"item": key, "reason": reason})
    out["tell_user"].append({"text": f"{key}: {reason}. The wave stays unfinished and tries again.", "item": key})


def settle_dead_run_item(gh, key, plan, merged_now, landed, unresolved, out):
    """An item of a dead run, read fresh before this run merges anything. A merge that landed
    just before the run died gets its record, with the head GitHub says it merged: the
    approval is of the PR, so a push since the owner's Approve doesn't make it another
    merge. Anything else is left as it is, and reported unless this run plans to merge it. One
    is unresolved when the read can't say whether it landed: a failed read, no state, or a
    merged PR with no head."""
    events, trains = read_train_events()
    items, aliases = fold(events)
    record = items.get(aliases.get(key, key)) or {}
    state = record.get("state")
    if state == "merged":
        return
    # A planned one is read as merge_item reads it, before its merge.
    fields = "headRefOid,state,mergeCommit" if key in plan["members"] else "state,mergeCommit,headRefOid"
    fields += ",baseRefName"
    pr = read_pr(gh, key, fields) if is_pr_item(key) else None
    merged_here = state == "ready" and bool(pr) and pr.get("state") == "MERGED"
    if not pr or not pr.get("state") or (merged_here and not pr.get("headRefOid")):
        out["skipped"].append({"item": key, "reason": "the dead run's item could not be read"})
        out["tell_user"].append({"text": f"{key}: the dead run's item could not be read, so it may have merged. "
                                         "The wave stays unfinished: run train merge again.", "item": key})
        unresolved[repo_of(key)] = key
        return
    if merged_here and not FULL_SHA.fullmatch(str(record.get("head"))):
        reason = "merged, but its ready approved no head, so it isn't this wave's merge"
        out["skipped"].append({"item": key, "reason": reason})
        out["tell_user"].append({"text": f"{key} {reason}. No merged event was written.", "item": key})
        return
    if merged_here or (state == "ready" and pr.get("state") == "OPEN"):
        # Open too (#1482): it may have landed inside its chain's top, or while GitHub lagged.
        merged, sha, head = landing(gh, key, pr, pr.get("headRefOid"))
        if merged:
            # A run records each merge before its next, so what it left unrecorded is its last: the next one paces after it.
            record_landed(key, record, plan, sha, head, merged_now, landed, out)
            out["settled"].append({"item": key, "merge_sha": sha})
            return
        if merged is None:
            leave_unresolved(key, unresolved, out)
            return
    if key in plan["members"]:
        return  # not landed: this run merges it, or says why not
    if merged_here:
        skip_merged_elsewhere(key, pr, out)
        return
    if (state == "ready" and pr.get("state") == "OPEN"
            and key in deferred_checks(items, aliases, trains, {key: pr.get("headRefOid")})):
        out["skipped"].append({"item": key, "reason": f"{CHECK_ERROR_SKIP} at {short_sha(pr.get('headRefOid'))}: a later "
                                                      "wave checks it again"})
        return
    out["skipped"].append({"item": key, "reason": f"the dead run's item reads {state} here and {pr.get('state')} on "
                                                  "GitHub, and isn't in this facts file's wave"})


def refuse_active_train(number, statuses):
    """(the items this wave's run already holds, the repos a join may add to or None when
    this run isn't a join, the active status or None, wave instance, window_join).
    Raises UsageError if a train is active that this call can neither resume nor join."""
    events, trains = read_train_events()
    items, aliases = fold(events)
    active = active_train(items, aliases, trains, statuses)
    instance = len(wave_states(trains))  # how many waves the ledger has started, for wave_fence
    if active is None:
        return [], None, None, instance, False
    state = wave_state(trains)
    window_held = is_window_held(state)
    resuming_window = active["status"] == "merging" and resuming_window_join(state)
    if active.get("requested") and active["wave"] == number and not (window_held or resuming_window):
        raise UsageError(f"wave {number} is the owner's requested deploy of {', '.join(active['repos'])}, which takes "
                         "no joins: this waits for the next train")
    # merging: a dead run of this wave, finished by running it again. The lock has already
    # ruled out that it is still alive. merged: nothing has started deploying, so newly
    # approved items can join it. A wave held for a quiet window also accepts joins from
    # any repo, both before any deploy (merged) and after partial deploys (deploying), and so does
    # the owner's requested deploy, held for one (window_join_repos).
    if active["wave"] == number and active["status"] in ("merging", "merged"):
        if state["merged_at"]:
            joined = window_join_repos(state) if (window_held or resuming_window) else wave_repos(state, items, aliases)
            return active["items"], joined, active["status"], instance, bool(window_held or resuming_window)
        return active["items"], None, active["status"], instance, False
    if active["wave"] == number and active["status"] == "deploying":
        if window_held:
            return active["items"], window_join_repos(state), active["status"], instance, True
        raise UsageError(f"wave {number} has started deploying, so nothing can join it: it waits for the next train")
    raise UsageError(active_train_reason(active))


def stored_join_wait(joined, status):
    """The join wait a merge start stores (#1333): a new train's is the project's now; a resumed run's is what its
    wave first stored (None, an old record's 30, stays None); a join stores none, keeping its train's."""
    if joined is not None:
        return None
    if status == "merging":
        return wave_state(read_train_events()[1])["join_wait"]
    return current_join_wait(PROJECT)


def merging_wave_is(number, statuses):
    """Is this wave's run unfinished in the ledger? Alive or dead: the lock tells which."""
    events, trains = read_train_events()
    items, aliases = fold(events)
    active = active_train(items, aliases, trains, statuses)
    return active is not None and active["status"] == "merging" and active["wave"] == number


def cmd_merge(args):
    """Merge one wave through the project's merge script, one call per item. Prints JSON. Ready is
    the approval, and it never deploys. A dead run of this wave is finished by running
    it again, whether or not fresh facts still list the wave. A wave that has finished
    merging and has not started deploying takes a join: the facts file's ready items
    in its repos merge into it, and it needs a new pin."""
    try:
        facts = load_facts_file(args.file, "merge")
        age = age_seconds(facts.get("as_of"), datetime.now(timezone.utc))
        if age is None or age > ACT_MAX_AGE_SECONDS:
            raise UsageError(f"{args.file} is not a facts file from the last {ACT_MAX_AGE_SECONDS // 60} minutes")
        out = run_merge(facts, args.wave, args.dry_run)
    except (UsageError, OSError) as error:
        print(f"train merge: {error}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def run_members(planned, resumed, joined, joinable, status, wave, heads, below):
    """Which of a facts file's items for this wave a run of it takes, for the real merge and the dry run alike. resumed,
    joined and status are refuse_active_train's, heads the PR heads the facts read, below the open PRs each contains.
    A chain that would be split is left out whole (#1482)."""
    kept = _run_members(planned, resumed, joined, joinable, status, wave, heads)
    split = split_chains(kept, planned, below)
    return [key for key in kept if key not in split]


def _run_members(planned, resumed, joined, joinable, status, wave, heads):
    if joined is not None:
        # A dead join's own members were enrolled before it died, so they finish; only what it would add now must be
        # joinable. Its start lists the wave's earlier members too, so one whose check couldn't run (#988) is left out
        # here, as it is from any join.
        events, trains = read_train_events()
        items, aliases = fold(events)
        deferred = deferred_checks(items, aliases, trains, heads)
        return [key for key in planned if repo_of(key) in joined
                and (key in joinable or (status == "merging" and key in resumed and key not in deferred))]
    if status == "merging":
        # #1040: resuming an interrupted initial merge run keeps its already-enrolled members (resumed) but
        # excludes any PR approved after a combined pre-merge check in this wave began, and (#988) one whose check
        # couldn't run in it: a later wave checks that again.
        events, trains = read_train_events()
        items, aliases = fold(events)
        excluded = batch_excluded_items(items, aliases, trains, wave)
        deferred = deferred_checks(items, aliases, trains[run_start(trains, wave):], heads)
        return [key for key in planned if key not in deferred and (key in resumed or key not in excluded)]
    return planned


def is_same_run(status, joined, wave_items, resumed):
    """A dead run resumed with nothing new to add is the run already started: another start would say nothing new (and,
    retried through an outage, fill the ledger)."""
    return status == "merging" and joined is None and wave_items == list(dict.fromkeys(resumed))


def settle_dead_run(gh, resumed, plan, request, merged_now, landed, out):
    """settle_dead_run_item for each of a dead run's items, planned again or not (#1482): {repo: item} of those it
    couldn't read."""
    unresolved = {}
    for key in dict.fromkeys(resumed):
        if repo_of(key) in request.get("repos", ()):
            continue  # the request's own: merged before it was asked for, whatever its record reads
        settle_dead_run_item(gh, key, plan, merged_now, landed, unresolved, out)
    return unresolved


def run_merge(facts, wave, dry_run):
    """train merge's work, from a facts dict: its output, or UsageError (or OSError) when it
    refuses with nothing done. The controller calls it with its own fresh facts."""
    args = argparse.Namespace(wave=wave, dry_run=dry_run)
    out = {"dry_run": args.dry_run, "wave": args.wave, "held": None, "checkout": None, "merged": [], "would_merge": [],
           "settled": [], "landed": [], "blocked": [], "skipped": [], "paced": [], "messages": [], "tell_user": [], "commands": [], "recorded": 0,
           "join": False, "github_calls": 0, "errors": [], "summary": ""}
    gh = GitHub()
    lock = None
    try:
        plan = merge_plan(facts, args.wave)
        statuses = {row["item"]: row.get("github") for row in facts.get("items") or []
                    if isinstance(row, dict) and isinstance(row.get("item"), str)}
        if plan["absent"] and not merging_wave_is(args.wave, statuses):
            raise UsageError(f"no wave {args.wave} in this facts file")
        if not args.dry_run:
            lock = take_lock()
        resumed, joined, status, instance, window_join = refuse_active_train(args.wave, statuses)
        out["join"] = joined is not None
        # A window join of the owner's requested deploy carries the request on (#1479).
        request = requested_join(wave_state(read_train_events()[1])) if window_join else {}
        # A ready item for a repo the wave doesn't deploy waits for the next train, and one
        # the facts file holds (a deploy running, a range or GitHub read that can't be
        # trusted) waits too: only its active_train.joinable may join.
        listed = (facts.get("active_train") or {}) if isinstance(facts.get("active_train"), dict) else {}
        joinable = [key for key in listed.get("joinable") or [] if isinstance(key, str)]
        members = run_members(plan["members"], resumed, joined, joinable, status, args.wave, plan["heads"],
                              plan["below"])
        left_out = [key for key in plan["members"] if key not in members]
        plan["members"] = members
        if joined is not None:
            held = {entry.get("item"): entry.get("reasons") for entry in listed.get("join_held") or []
                    if isinstance(entry, dict)}
            for key in left_out:
                if status == "merging" and key in resumed:
                    continue  # settle_dead_run reads it again and says why
                if repo_of(key) not in joined and key not in held:
                    out["skipped"].append({"item": key, "reason": f"{repo_of(key)} is not in wave {args.wave}, which has "
                                                                  "finished merging, so it waits for the next train"})
                else:
                    why = "; ".join(held.get(key) or ["this facts file doesn't list it as joinable"])
                    out["skipped"].append({"item": key, "reason": f"held from joining wave {args.wave}: {why}"})
            if status in ("merged", "deploying") and not plan["members"]:
                why = "; ".join(f"{entry['item']}: {entry['reason']}" for entry in out["skipped"])
                raise UsageError(f"nothing in this facts file's wave {args.wave} can join wave {args.wave}"
                                 + (f": {why}" if why else ""))
        else:
            out["skipped"] += [{"item": key, "reason": "approved after the combined pre-merge check began: waits for the "
                                                       "next train"} for key in left_out if key not in resumed]
    except BaseException:
        if lock:
            lock.close()
        raise

    # With nothing to hand the merge script, a dead run's items are only read and recorded.
    held = plans.drive(HOOK.prepare("merge", out)) if plan["members"] else None
    if held:
        out["held"] = held
        out["tell_user"].append({"text": held, "notice_kind": "held_problem"})
    else:
        merged_now = set()
        landed = {}  # repo -> (item, merge SHA) of its last merge this run
        if resumed:
            # A join, or a dead run carried on, paces after the wave's own last merge in each paced repo, as the next
            # merge of one run would: that merge's push run may still be going. The last by its merged event, not by the
            # wave's list: a chain merges ahead of lower-numbered PRs (#1482).
            merges, _ = read_train_events()
            records, names = fold(merges)
            members = {names.get(key, key) for key in resumed}
            for event in merges:
                key = names.get(event["item"], event["item"])
                if (event.get("state") == "merged" and key in members and repo_of(key) in PACED_WORKFLOWS
                        and records[key].get("state") == "merged"):
                    landed[repo_of(key)] = (key, event.get("merge_sha"))
        plan["resumed"] = resumed
        try:
            with MERGE_LOCK:  # op_hold's too, so a hold is either seen here or comes once the PR is in the wave
                leave_held_out(plan, resumed if status == "merging" else (), out)
                if not plan["members"] and status != "merging":
                    # No start: a join's would clear the wave's pin for nothing.
                    raise WaveGone("Trakker holds every PR it would merge")
                wave_items = list(dict.fromkeys([*resumed, *plan["members"]]))
                same_run = is_same_run(status, joined, wave_items, resumed)
                if not args.dry_run and not same_run:
                    # A join or a resumed run carries on the active wave it read (status), so its start is fenced to that
                    # instance (wave_fence, #213): an abandon during the prepare above writes nothing. A fresh start, with
                    # no wave active, opens a wave instance of its own, which the finish below is fenced to.
                    append_events([build_train_event("merge", phase="started", wave=args.wave, items=wave_items,
                                                     join=True if joined is not None else None,
                                                     window_join=True if window_join else None,
                                                     join_wait_minutes=stored_join_wait(joined, status), **request)],
                                  check=wave_fence(args.wave, instance) if status is not None else None)
                    out["recorded"] += 1
                    if joined is None:
                        instance += 1
            if not args.dry_run:
                plan["fence"] = wave_fence(args.wave, instance)  # for a check's merge, which can come hours on (#981)
            # A join's earlier items finished merging, so only a dead run's are read again.
            unresolved = {}
            if status not in ("merged", "deploying"):
                plan["resumed"] = set(resumed)
                unresolved = settle_dead_run(gh, resumed, plan, request, merged_now, landed, out)
            batch_passed = {}
            batch_skipped = set()
            pending_conflicts = {}
            batch_expected_main = {}
            batch_step_trees = {}
            # Only a chain's top is checked and merged (#1482): it holds the rest, which settle_chain records.
            tops = chain_tops([key for key in plan["members"] if key not in merged_now], plan["below"])
            checked_repos = list(dict.fromkeys(repo_of(k) for k in plan["members"] if premerge.configured(k)))
            to_check = {}  # repo -> the parts of its failed group still to check, each a list of tops (#1480)

            def check_group(repo, eligible, rest=()):
                """Check eligible's PRs together. When that fails, its halves are what the repo checks next, then rest."""
                passed_trees, skipped, main_checked, step_trees = pre_merge_batch(
                    gh, repo, eligible, plan, merged_now, out, pending_conflicts,
                )
                batch_skipped.update(skipped)
                if passed_trees:
                    batch_passed.update(passed_trees)
                    batch_step_trees.update(step_trees)
                    if main_checked:
                        batch_expected_main[repo] = (main_checked, None)
                if passed_trees is None:
                    to_check[repo] = [*halve([key for key, _head, _record in eligible if key not in skipped]), *rest]
                    return False
                return True

            for repo in checked_repos:
                if repo in unresolved:
                    continue
                eligible = _batch_eligible(gh, repo, tops, plan, merged_now)
                parts = split_known_failures([(key, head) for key, head, _record in eligible], plan["wave"])
                if len(parts) > 1:
                    to_check[repo] = parts
                elif len(eligible) >= 2:
                    check_group(repo, eligible)

            def merge_order():
                """Each top, when it's its turn. A repo whose group failed goes last, and each part of it is checked only
                once the parts before it have merged: what passes never waits for the search for the bad PR."""
                waiting = {key for parts in to_check.values() for part in parts for key in part}
                yield from [key for key in tops if key not in waiting]
                for repo, parts in to_check.items():
                    while parts:
                        part, *parts = parts
                        if len(part) > 1 and repo not in unresolved:
                            eligible = _batch_eligible(gh, repo, part, plan, merged_now)
                            if len(eligible) > 1 and not check_group(repo, eligible, parts):
                                # One that can't be checked now goes on alone, so merge_item says why.
                                alone = [key for key in part if key not in {row[0] for row in eligible}]
                                parts = [*[[key] for key in alone], *to_check[repo]]
                                continue
                        yield from part

            def invalidate_repo_batch(repo_name):
                for member in list(batch_passed):
                    if repo_of(member) == repo_name:
                        batch_passed.pop(member, None)
                batch_expected_main.pop(repo_name, None)

            for key in merge_order():
                if key in batch_skipped:
                    continue
                repo_name = repo_of(key)
                if repo_name in unresolved:
                    if key in {entry["item"] for entry in out["skipped"]}:
                        continue  # its own reason is there
                    skip_retried(key, f"the earlier merge of {unresolved[repo_name]} is unresolved", out)
                    continue
                pace_before(gh, key, landed, out)
                was_batched = key in batch_passed
                try:
                    merge_item(gh, key, plan, merged_now, landed, out, unresolved=unresolved,
                               batch_passed=batch_passed, batch_expected_main=batch_expected_main)
                    settle_chain(gh, key, plan, merged_now, landed, out, unresolved)
                finally:
                    MERGING.clear()  # what merged is recorded by now
                # A previously ineligible member can land outside this repo's batch. Even if
                # the next fetch still shows the batch base, it no longer describes this wave.
                if not args.dry_run and not was_batched and key in merged_now:
                    invalidate_repo_batch(repo_name)
                if not args.dry_run and was_batched:
                    if key not in merged_now:
                        invalidate_repo_batch(repo_name)
                    elif key in batch_passed and repo_name in batch_expected_main:
                        exp_step_tree = batch_step_trees.get(key)
                        try:
                            new_sha, new_tree = premerge.main_state(repo_name)
                            if exp_step_tree is None or new_tree != exp_step_tree:
                                invalidate_repo_batch(repo_name)
                            else:
                                batch_expected_main[repo_name] = (new_sha, new_tree)
                        except premerge.CheckError:
                            invalidate_repo_batch(repo_name)
            # Only ask a worker to rebase if the scratch conflict survived the actual merges.
            for repo, conflicts in pending_conflicts.items():
                confirmed = {}
                if repo not in unresolved and not premerge.CUT.is_set():
                    confirmed = premerge.confirmed_conflicts(repo, conflicts, prior_merges(repo, plan, merged_now))
                for key, head in conflicts:
                    report_batch_conflict(gh, key, head, confirmed.get(key), out)
            for key in plan["members"]:
                if key not in tops and key not in merged_now and key not in {entry["item"] for entry in out["skipped"]}:
                    over = [top for top in tops if key in plan["below"].get(top, ())]
                    why = next((entry["reason"] for entry in out["blocked"] + out["skipped"] if entry["item"] in over), None)
                    out["skipped"].append({"item": key, "reason": f"it merges with {', '.join(over)}, which did not merge"
                                                                  + (f": {why}" if why else "")})
            # With an item unread the run stays unfinished, so the next one reads it.
            if not args.dry_run and not unresolved:
                append_events([build_train_event(
                    "merge", phase="finished", wave=args.wave, items=wave_items,
                    merged=[entry["item"] for entry in out["merged"]],
                    blocked=[entry["item"] for entry in out["blocked"]],
                    skipped=[entry["item"] for entry in out["skipped"]],
                    # Why each was left out (#152), so the owner's page can say it. Item -> one line.
                    reasons={entry["item"]: " ".join(scrub(str(entry["reason"])).split())[:300]
                             for entry in out["blocked"] + out["skipped"] if entry.get("reason")} or None)], check=wave_fence(args.wave, instance))
                out["recorded"] += 1
            # All of the run's merges, a dead run's earlier ones too: `merged` is only this call's.
            items, aliases = fold(read_train_events()[0])
            out["landed"] = [key for key in wave_items if items.get(aliases.get(key, key), {}).get("state") == "merged"]
        except WaveGone as gone:
            # Abandoned (or replaced) mid-merge: what merged on GitHub is recorded on its items, nothing more for the wave.
            out["gone"] = str(gone)
        except premerge.CheckCut as cut:
            out["cut"] = str(cut)
        except OSError as error:
            # A merge nobody can record must not be followed by another.
            out["tell_user"].append({"text": f"wave {args.wave} stopped, the ledger can't be used: {error}. "
                                             "Check GitHub for what merged."})
    if lock:
        lock.close()
    out["summary"] = merge_summary(out) if not held else f"wave {args.wave}: held: {held}"
    out["github_calls"] = gh.calls
    out["errors"] = list(gh.errors)
    return out
