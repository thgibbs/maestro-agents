"""Facts: GitHub reads joined with the folded ledger, and `train facts`."""

import contextlib
import fcntl
import json
import os
import re
import time
from datetime import datetime, timezone

from . import client as client_lib
from . import ledger as ledger_lib
from . import project as project_lib
from . import read_client as read_client_lib
from . import ui_publish
from .common import (
    GH_AUTHOR, MERGE_ONLY_REPOS, OWNER, HOOK, PROJECT, REPO_NAMES, REPOS, SERVICE_REPOS, UI_RELEASE_REPOS, HookRefused,
    age_seconds, facts_error_path, facts_snapshot_path, minutes_label, moved, now_utc, parse_ts, read_json_object, short_sha,
    state_dir, write_json_atomic,
)
from .deploy_time import recorded_deploy_times
from .ledger import (FULL_SHA, batch_excluded_items, deferred_checks, fold, held_checks, is_finished, is_pr_item,
                     merge_holds,
                     read_train_events, running_check, warn)
from .waves import CHAIN_UNREAD, item_sort_key, plan_waves, repo_of, repo_sort_key, split_chains, wave_summary
from .board import board_items, clip
from .github import (
    CONSISTENT_STATES, NO_VERIFY, author_query, GitHub, main_query, resolve_production, search_query, summarize_compare,
)
from .trainstate import (
    active_train, active_train_reason, is_window_held, wave_repos, wave_state, window_join_repos,
)
from .failures import gather_failures



# ---------------------------------------------------------------------------
# Facts: GitHub reads joined with the folded ledger. Read-only: never writes
# the ledger and never runs git.


IN_FLIGHT_STATES = ("building", "pr-open")


def lookup_keys(items, aliases):
    """PR items to read by number: every one still in flight, plus each PR
    dep of a ready item whatever its ledger state, since only GitHub can say
    a dep is done."""
    keys = {key for key, record in items.items()
            if is_pr_item(key) and not is_finished(record, key)}
    for record in items.values():
        if record.get("state") == "ready":
            for dep in record.get("after") or []:
                dep = aliases.get(dep, dep)
                if is_pr_item(dep) and dep in items:
                    keys.add(dep)
    return keys


def read_compare(gh, repo, record):
    """Read what record's main has that its production lacks into record["compare"], None when they're the same."""
    record["compare"] = None
    if not record["prod_sha"] or not record["main_sha"] or record["prod_sha"] == record["main_sha"]:
        return
    compare = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/compare/"
                      f"{record['prod_sha']}...{record['main_sha']}",
                      f"compare {repo}", ("repo", repo))
    if compare is not None:
        record["compare"] = summarize_compare(compare, record["main_sha"])


# What a long PR's extra reads said (#1482), kept for the process: neither changes for the same SHAs.
CONTAINS = {}  # (repo, lower head, upper head) -> whether the upper one contains the lower
PR_FILES = {}  # (item, head) -> its files
# In the controller, what gives {repo: its live commit} for each repo that moved off the train (#1591, Controller.lives).
LIVE_SOURCE = None
# In the controller, what keeps which PR was built on which (#1607, Controller.stacks): with no arguments
# {PR: {a lower PR: its last head seen in the PR's branch}}, and with a PR and its new {lower PR: head}, saves them.
STACKS = None


def connection(node, name, read):
    """([read(entry)], whether GitHub has more) of one PR node's connection, or None when it wasn't read."""
    block = node.get(name)
    if not isinstance(block, dict):
        return None
    nodes = [entry for entry in block.get("nodes") or [] if isinstance(entry, dict)]
    total = block.get("totalCount")
    return [read(entry) for entry in nodes], isinstance(total, int) and total > len(nodes)


def head_contains(gh, key, lower_head, head):
    """Whether key's head contains lower_head, by a compare, or None when that can't be read: it's key's error then."""
    if lower_head == head:
        return True
    known = (repo_of(key), lower_head, head)
    if known not in CONTAINS:
        data = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo_of(key)]}/compare/{lower_head}...{head}",
                       f"compare {short_sha(lower_head)}...{short_sha(head)}", ("item", key))
        if not isinstance(data, dict) or not data.get("status"):
            return None
        CONTAINS[known] = data.get("status") in ("ahead", "identical")
    return CONTAINS[known]


def branch_contains(gh, key, lower_head, head):
    """head_contains, where a failed read counts as yes, so key never merges without the other's approval, and its error
    holds the train."""
    return head_contains(gh, key, lower_head, head) is not False


def all_files(gh, key, head):
    """Every file of a PR that changes more than GraphQL's page of them, or None. Only a warning reads them, so a failed
    read holds no train."""
    if (key, head) not in PR_FILES:
        repo, number = key.split("#")
        files = []
        for page in range(1, 31):  # GitHub lists 3000 at most
            rows = gh.rest_list(f"repos/{OWNER}/{REPO_NAMES[repo]}/pulls/{number}/files?per_page=100&page={page}",
                                f"files of {key}", ("files", key))
            if rows is None:
                return None
            files += [row["filename"] for row in rows if isinstance(row, dict) and isinstance(row.get("filename"), str)]
            if len(rows) < 100:
                break
        PR_FILES[(key, head)] = files
    return PR_FILES[(key, head)]


def read_chains(gh, ledger_prs, open_prs):
    """(below, files, lands) for each open PR into main the ledger tracks (#1482): the open PRs into main whose head its
    branch contains, the files it changes, and every open PR its merge would land (#505): those, one at its own head, and
    a tracked one that targets another branch. No extra call unless a PR has over 100 commits or files."""
    nodes = {**open_prs, **{key: node for key, node in ledger_prs.items() if isinstance(node, dict)}}
    every = {key: node["headRefOid"] for key, node in nodes.items()
             if (node.get("baseRefName") == "main" or key in ledger_prs) and isinstance(node.get("headRefOid"), str)
             and str(node.get("state") or "OPEN").upper() == "OPEN"}
    heads = {key: head for key, head in every.items() if nodes[key].get("baseRefName") == "main"}
    below, files, lands = {}, {}, {}
    for key in sorted(set(heads) & set(ledger_prs), key=item_sort_key):
        commits = connection(nodes[key], "commits", lambda entry: (entry.get("commit") or {}).get("oid"))
        oids, more = commits or ((), False)
        landed = [other for other in sorted(every, key=item_sort_key)
                  if other != key and repo_of(other) == repo_of(key)
                  and (every[other] == heads[key] or every[other] in oids
                       or (more and branch_contains(gh, key, every[other], heads[key])))]
        # Two PRs at one head contain each other: the later number is the top.
        found = [other for other in landed if commits and other in heads
                 and (heads[other] != heads[key] or item_sort_key(other) < item_sort_key(key))]
        if landed:
            lands[key] = landed
        if found:
            below[key] = found
        paths = connection(nodes[key], "files", lambda entry: entry.get("path"))
        if paths:
            names, more = paths
            files[key] = (all_files(gh, key, heads[key]) if more else None) or [name for name in names if name]
    return below, files, lands


def read_behind(gh, items, ledger_prs, open_prs, lands, repo=None):
    """{PR: the open PRs below it that were pushed to since it was built on them} (#1607): its branch still has a commit
    of theirs, though not their head, so read_chains can't tell. Brings what STACKS keeps up to date: a lower PR that
    merged or closed, or whose commit left the branch, is forgotten. repo: the only one whose PRs were all read."""
    if STACKS is None:
        return {}
    nodes = {**open_prs, **{key: node for key, node in ledger_prs.items() if isinstance(node, dict)}}
    searched = not any(scope is None or scope == ("search",) for scope in gh.scopes)
    stacks, behind = STACKS(), {}
    for key in sorted({*stacks, *lands}):
        node = ledger_prs.get(key, {})
        if (repo not in (None, repo_of(key)) or node is None or ("item", key) in gh.scopes
                or (key not in ledger_prs and key not in items)):  # noted since this read began
            continue  # not read, so nothing is known to have changed: chains_unread keeps one that failed back
        commits, more = connection(node, "commits", lambda entry: (entry.get("commit") or {}).get("oid")) or ((), False)
        contained, saved, kept = lands.get(key, ()), stacks.get(key, {}), {}
        # With what the PRs it contains were built on: one of those may have been pushed to before this PR was opened.
        links = [saved, *(stacks.get(mid, {}) for mid in contained)]
        lows = {*contained, *(low for link in links for low in link if low != key)}
        for low in sorted(lows if node.get("state") == "OPEN" else (), key=item_sort_key):
            lower = nodes.get(low)
            if low in contained:
                # Of two PRs at one head the later number is the top, as in read_chains.
                if lower["headRefOid"] != node["headRefOid"] or item_sort_key(low) < item_sort_key(key):
                    kept[low] = lower["headRefOid"]
                continue
            if (searched and low not in ledger_prs) if lower is None else str(lower.get("state") or "OPEN").upper() != "OPEN":
                continue  # it merged or closed
            has = next((link[low] for link in links if low in link and (
                link[low] in commits or (more and branch_contains(gh, key, link[low], node["headRefOid"])))), None)
            if has:
                kept[low] = has
                behind.setdefault(key, []).append(low)
        if kept != saved:
            STACKS(key, kept)
    return behind


def chains_unread(keys, items, github):
    """The PRs of keys whose chain the read may have got wrong (#1482): none of them is merged or joins a wave. All of them
    after a failed open-PR search, which could hide a PR nobody approved. A PR whose own read failed, and when that one is
    approved or blocked by the train, every PR of its repo: it may be the top that any of them merges with."""
    scopes = (github or {}).get("error_scopes") or []
    if any(scope is None or scope == ("search",) for scope in scopes):
        return set(keys)
    unread = {scope[1] for scope in scopes if scope[0] == "item"}
    unread |= {key for key, node in ((github or {}).get("ledger_prs") or {}).items() if node is None}
    repos = {repo_of(key) for key in unread
             if (items.get(key) or {}).get("state") == "ready" or (items.get(key) or {}).get("train_blocked")}
    return {key for key in keys if key in unread or repo_of(key) in repos}


def find_overlaps(keys, below, files):
    """[{"items": [[item...], [item...]], "files": [...]}]: each two approved chains, or PRs on their own, of one repo that
    change the same files (#1482). PRs that share an earlier or a later PR are one chain, whether or not that one is
    approved."""
    links = {key: {key, *below.get(key, ()), *(top for top, lowers in below.items() if key in lowers)} for key in keys}
    groups = []
    for key in sorted(keys, key=item_sort_key):
        linked = [group for group in groups if any(links[key] & links[other] for other in group)]
        groups = [group for group in groups if group not in linked]
        groups.append(sorted([key, *(other for group in linked for other in group)], key=item_sort_key))
    groups.sort(key=lambda group: item_sort_key(group[0]))
    changed = [{name for key in group for name in files.get(key, ())} for group in groups]
    return [{"items": [groups[a], groups[b]], "files": sorted(changed[a] & changed[b])}
            for a in range(len(groups)) for b in range(a + 1, len(groups))
            if repo_of(groups[a][0]) == repo_of(groups[b][0]) and changed[a] & changed[b]]


def settle_moved(gh, repo, ledger_prs, record):
    """What the shared reads can't say of a moved repo's merged PRs (#1591): one that merged into another branch and is in
    main all the same, or that GitHub names no merge commit for, reads as merged into main by the commit that has it, and
    one whose place in production the compare left open is asked about by itself (record["holds"]). record is None for a
    repo that never deploys."""
    from .deploy import production_holds
    from .merge import head_landed
    for key, node in ledger_prs.items():
        if repo_of(key) != repo or not isinstance(node, dict) or node.get("state") != "MERGED":
            continue
        head = node.get("headRefOid")
        if head and (node.get("baseRefName") != "main" or not node.get("mergeCommit")):
            landed, sha = head_landed(gh, key, head)
            if not landed:
                continue
            node = ledger_prs[key] = {**node, "baseRefName": "main", "mergeCommit": {"oid": sha or head}}
        sha = (node.get("mergeCommit") or {}).get("oid")
        if record and record["prod_sha"] and sha and derive_status(key, node, {repo: record}) == "unknown":
            record["holds"][key] = production_holds(gh, repo, sha, record)


def gather_github(items, aliases, live=None, for_repo=None):
    """Read GitHub once: a GraphQL request, at most four compares, at most
    one more GraphQL request for PR authors, and read_chains' reads of a PR
    with over 100 commits or files. Returns a dict for build_facts.

    live is {repo: the live commit its release command gave} (#1591), which is a moved repo's production in place of
    GitHub's record; one that isn't there isn't known. In the controller it comes from LIVE_SOURCE. for_repo reads what
    that moved repo's own thread needs: its PRs, and those they wait for."""
    if live is None:
        live = LIVE_SOURCE() if LIVE_SOURCE is not None else {}
    compared = set(SERVICE_REPOS)
    if for_repo is not None:
        waited = {aliases.get(dep, dep) for key, record in items.items() if repo_of(key) == for_repo
                  for dep in record.get("after") or []}
        items = {key: record for key, record in items.items() if repo_of(key) == for_repo or key in waited}
        compared &= {repo_of(key) for key in waited} | {for_repo}
    gh = GitHub()
    numbers_by_repo = {}
    for key in lookup_keys(items, aliases):
        numbers_by_repo.setdefault(repo_of(key), set()).add(int(key.split("#")[1]))
    data = gh.graphql(main_query(numbers_by_repo), "graphql main")

    short_of = {name.lower(): repo for repo, name in REPO_NAMES.items()}
    open_prs = {}
    search = data.get("mine") if isinstance(data.get("mine"), dict) else {}
    found = list(search.get("nodes") or [])
    search_total = search.get("issueCount") if isinstance(search.get("issueCount"), int) else None
    page = search
    while search_total is not None and search_total > len(found):
        cursor = (page.get("pageInfo") or {}).get("endCursor")
        page = (gh.graphql(search_query(cursor), "graphql open PRs", ("search",)).get("mine") if cursor else None) or {}
        if not page.get("nodes"):
            break
        found += page["nodes"]
    for node in found:
        if not isinstance(node, dict) or not isinstance(node.get("number"), int):
            continue
        repository = node.get("repository") or {}
        owner = (repository.get("owner") or {}).get("login", "")
        repo = short_of.get(str(repository.get("name", "")).lower())
        if repo is None or str(owner).lower() != OWNER.lower():
            continue
        open_prs[f"{repo}#{node['number']}"] = node
    if search_total is not None and search_total > len(found):
        gh.add(f"open PR search returned {len(found)} of {search_total}",
               ("search",))

    ledger_prs = {}
    production = {}
    mains = {}  # #716: each repo's main head, as this read saw it
    for repo in REPOS:
        block = data.get(f"repo_{repo}") if isinstance(data.get(f"repo_{repo}"), dict) else {}
        for number in numbers_by_repo.get(repo, ()):
            node = block.get(f"pr{number}")
            ledger_prs[f"{repo}#{number}"] = node if isinstance(node, dict) else None
        main = block.get("main") if isinstance(block.get("main"), dict) else {}
        target = main.get("target") if isinstance(main.get("target"), dict) else {}
        if isinstance(target.get("oid"), str):
            mains[repo] = target["oid"]
        if repo not in SERVICE_REPOS:
            continue
        deployments = block.get("deployments") if isinstance(block.get("deployments"), dict) else {}
        record = resolve_production([] if moved(repo) else deployments.get("nodes"))
        if moved(repo):
            deployments = {}
            record.update(prod_sha=live.get(repo), holds={})
        # Kept for failure ranges and deploy times; build_facts never prints it.
        record["deployments"] = [n for n in deployments.get("nodes") or [] if isinstance(n, dict)]
        record["main_sha"] = target.get("oid")
        production[repo] = record

    for repo in SERVICE_REPOS:
        if repo in compared:
            read_compare(gh, repo, production[repo])
        else:
            production[repo]["compare"] = None
    for repo in REPOS:
        if moved(repo):
            settle_moved(gh, repo, ledger_prs, production.get(repo))

    lookup = {}
    for repo in SERVICE_REPOS:
        if moved(repo) or for_repo is not None:
            continue  # who rides along is a wave's question, and a failed read of it holds the train
        compare = production[repo]["compare"]
        for pr in compare["prs"] if compare else []:
            if f"{repo}#{pr['number']}" not in items:
                lookup.setdefault(repo, set()).add(pr["number"])
    authors = {}
    if lookup:
        data = gh.graphql(author_query(lookup), "graphql authors", ("authors",), narrow=False)
        for repo, numbers in lookup.items():
            block = data.get(f"repo_{repo}") if isinstance(data.get(f"repo_{repo}"), dict) else {}
            for number in numbers:
                node = block.get(f"pr{number}")
                if isinstance(node, dict):
                    authors[f"{repo}#{number}"] = node
    below, files, lands = read_chains(gh, ledger_prs, open_prs)
    behind = read_behind(gh, items, ledger_prs, open_prs, lands, for_repo)
    for key, lowers in behind.items():
        lands[key] = [*lands.get(key, ()), *lowers]  # it would land what it has of them
    return {"calls": gh.calls, "errors": gh.errors, "error_scopes": gh.scopes, "open_prs": open_prs,
            "below": below, "files": files, "lands": lands, "behind": behind,
            "ledger_prs": ledger_prs, "production": production, "authors": authors, "mains": mains}


def derive_status(key, pr, production):
    """GitHub's view of one PR item: open, merged-undeployed, deployed, merged
    (ws), closed-unmerged or unknown."""
    if not isinstance(pr, dict):
        return "unknown"
    state = str(pr.get("state", "")).lower()
    if state == "open":
        return "open"
    if state == "closed":
        return "closed-unmerged"
    if state != "merged":
        return "unknown"
    repo = repo_of(key)
    if repo in MERGE_ONLY_REPOS:
        return "merged"
    # Only a PR into main can be proven deployed: production follows main.
    if pr.get("baseRefName") != "main":
        return "unknown"
    prod = production.get(repo)
    asked = ((prod or {}).get("holds") or {}).get(key)
    if asked is not None:
        return "deployed" if asked else "merged-undeployed"
    if not prod or prod.get("deploying") or not prod.get("prod_sha") or not prod.get("main_sha"):
        return "unknown"
    if prod["prod_sha"] == prod["main_sha"]:
        return "deployed"
    compare = prod.get("compare")
    merge = pr.get("mergeCommit") if isinstance(pr.get("mergeCommit"), dict) else {}
    if not compare or not merge.get("oid"):
        return "unknown"
    if merge["oid"] in {c["sha"] for c in compare["commits"]}:
        # In main but not production. Certain even in a truncated or
        # diverged compare: the list holds only commits production lacks.
        return "merged-undeployed"
    # Absent proves deployed only when the list is complete and production
    # sits on main's history (ahead or identical, not diverged).
    if compare["truncated"] or compare.get("status") not in ("ahead", "identical"):
        return "unknown"
    return "deployed"


# Why reconcile leaves a merged row alone, by what GitHub reads it as.
RECONCILE_LEFT = {
    "merged-undeployed": "its merge is in main and not yet in production",
    "unknown": "GitHub can't prove its merge is in production",
}


def reconcile_plan(items, aliases, trains, github, by="owner", reconciled=False, merges=False):
    """`train reconcile` and `Loop.reconcile_deployed`: (the deployed events to write, the rows
    left alone with why). A PR row in a repo that deploys, not finished, that is merged (in the
    ledger, or on GitHub for a row in any other state, such as one a failed deploy left blocked:
    #157), is deployed when GitHub proves its merge commit is in production (derive_status).
    `train reconcile` writes as the owner; the controller loop writes as the captain with
    reconciled=True and the full production deploy_sha. A member of the active train is left to
    its deploy, which writes its deployed and tells its worker. Every candidate left alone is
    listed with why.

    merges (the controller loop's, #816): a PR row in a repo that merges and never deploys, merged into main on
    GitHub outside the train, gets its merged event instead, which is its end. `train reconcile` leaves it.

    A PR of a repo that moved off the train (#1591) gets its merged from here too, whatever the repo last said of it, and
    its deployed once the live commit has it: both at once when it's first seen live. Each carries the PR's head, which a
    worktree's cleanup goes by."""
    production = github["production"]
    # The statuses build_facts derives, so the active train is the one the controller sees.
    statuses = {key: derive_status(key, pr, production) for key, pr in github["ledger_prs"].items()}
    active = active_train(items, aliases, trains, statuses)
    in_train = {aliases.get(item, item) for item in (active or {}).get("items", [])}
    events, left = [], []
    for key in sorted(items, key=item_sort_key):
        record = items[key]
        if not is_pr_item(key) or is_finished(record, key):
            continue
        state = record.get("state")
        pr = github["ledger_prs"].get(key)
        merged_on_github = isinstance(pr, dict) and str(pr.get("state", "")).lower() == "merged"
        if state != "merged" and not merged_on_github:
            continue  # not merged anywhere: not reconcile's
        if moved(repo_of(key)) and not merges:
            left.append({"item": key, "reason": "its repo releases with its own command, so the release controller records "
                                                "it"})
            continue
        if repo_of(key) in MERGE_ONLY_REPOS and not merges:
            left.append({"item": key, "reason": f"it is {state} here and merged on GitHub, in a repo that merges and "
                                                "never deploys, so reconcile has no deployed to write (the release "
                                                "controller's loop records its merged)"})
            continue
        merge_only = repo_of(key) in MERGE_ONLY_REPOS
        # Only what the merge step still records: an item still ready. One noted back from ready, or past the merge step
        # (skipped by it, then the wave deploying or failed), nothing in the wave records (#816 review).
        if key in in_train and merge_only and active["status"] == "merging" and state == "ready":
            left.append({"item": key, "reason": f"it is in wave {active['wave']}, whose merge records it"})
            continue
        if key in in_train and not merge_only:
            left.append({"item": key, "reason": f"it is in wave {active['wave']}, whose deploy records it"})
            continue
        if merge_only:
            if pr.get("baseRefName") != "main":
                left.append({"item": key, "reason": f"it was merged into {pr.get('baseRefName') or 'a branch'}, not "
                                                    "main"})
                continue
            merge = pr.get("mergeCommit") if isinstance(pr.get("mergeCommit"), dict) else {}
            how = "merged on GitHub" if moved(repo_of(key)) else "reconciled: merged on GitHub outside the train"
            event = {"ts": now_utc(), "kind": "item", "item": key, "state": "merged", "by": by,
                     "note": f"{how} ({short_sha(merge.get('oid'))})"}
            if isinstance(merge.get("oid"), str):
                event["merge_sha"] = merge["oid"]
            events.append(with_head(event, pr))
            continue
        if moved(repo_of(key)) and state != "merged" and pr.get("baseRefName") == "main":
            merge = pr.get("mergeCommit") if isinstance(pr.get("mergeCommit"), dict) else {}
            events.append(with_head({"ts": now_utc(), "kind": "item", "item": key, "state": "merged", "by": by,
                                     "note": f"merged on GitHub ({short_sha(merge.get('oid'))})",
                                     **({"merge_sha": merge["oid"]} if isinstance(merge.get("oid"), str) else {})}, pr))
        status = statuses.get(key, "unknown")
        if status != "deployed":
            left.append({"item": key, "reason": RECONCILE_LEFT.get(status, f"GitHub reads it as {status}")})
            continue
        prod_sha = production[repo_of(key)]["prod_sha"]
        if reconciled and (not isinstance(prod_sha, str) or not FULL_SHA.fullmatch(prod_sha)):
            left.append({"item": key, "reason": "production SHA is not a full commit SHA"})
            continue
        merge = pr.get("mergeCommit") if isinstance(pr.get("mergeCommit"), dict) else {}
        was = "" if state == "merged" else f" (it was {state})"
        event = {"ts": now_utc(), "kind": "item", "item": key, "state": "deployed", "by": by,
                 "note": f"reconciled: merge {short_sha(merge.get('oid'))} is in production "
                         f"{short_sha(prod_sha)}{was}"}
        if reconciled:
            event["deploy_sha"] = prod_sha
            event["reconciled"] = True
        events.append(with_head(event, pr))
    return events, left


def with_head(event, pr):
    """event, with the PR's head in a repo that moved off the train (#1591)."""
    head = pr.get("headRefOid") if isinstance(pr, dict) else None
    return {**event, "head": head} if moved(repo_of(event["item"])) and isinstance(head, str) else event


def pr_details(node):
    """The open-PR fields facts reports, from a search or lookup node."""
    if not isinstance(node, dict):
        return {}
    merge = node.get("mergeCommit") if isinstance(node.get("mergeCommit"), dict) else {}
    rollup = node.get("statusCheckRollup") if isinstance(node.get("statusCheckRollup"), dict) else {}
    details = {
        "title": node.get("title"),
        "url": node.get("url"),
        "base_ref": node.get("baseRefName"),
        "head_ref": node.get("headRefName"),
        "head_oid": node.get("headRefOid"),
        "is_draft": node.get("isDraft"),
        "review_decision": node.get("reviewDecision"),
        "mergeable": node.get("mergeable"),
        "checks": rollup.get("state"),  # the head's check rollup (SUCCESS, PENDING, ...); absent with no checks
        "merged_at": node.get("mergedAt"),
        "merge_commit": merge.get("oid"),
        "updated_at": node.get("updatedAt"),
    }
    if isinstance(node.get("body"), str):
        details["no_verify"] = bool(NO_VERIFY.search(node["body"]))
    return {key: value for key, value in details.items() if value is not None}


def last_proposal(trains):
    """The last proposal from the captain's events, or None."""
    return next((event for event in reversed(trains) if event["event"] == "propose"), None)


def build_facts(items, aliases, trains, github, now, simulated=None):
    """Join the folded ledger, captain events and (optionally) GitHub reads.

    github is gather_github's result, or None for a ledger-only view. simulated is a dry run's
    {item: status} for what it has merged and deployed so far, which GitHub can't show.
    """
    proposal = last_proposal(trains)
    production = github["production"] if github else {}
    open_prs = github["open_prs"] if github else {}
    ledger_prs = github["ledger_prs"] if github else {}
    authors = github["authors"] if github else {}

    statuses = {}
    for key in ledger_prs:
        statuses[key] = derive_status(key, ledger_prs[key], production)
    statuses.update(simulated or {})

    # The open PRs each PR's branch contains (#1482). One the ledger has merged is done, though GitHub may lag. One whose
    # own read failed still counts: the search showed it open.
    landed = ("merged", "merged-undeployed", "deployed")
    below, lands = {}, {}
    for name, left in (("below", below), ("lands", lands)):
        for key, lowers in ((github or {}).get(name) or {}).items():
            lowers = [lower for lower in lowers if statuses.get(lower) not in landed
                      and items.get(lower, {}).get("state") not in ("merged", "deployed")]
            if lowers and statuses.get(key) == "open":
                left[key] = lowers

    def mismatch(key):
        consistent = CONSISTENT_STATES.get(statuses.get(key))
        return consistent is not None and items.get(key, {}).get("state") not in consistent

    unread = chains_unread([key for key in items if is_pr_item(key)], items, github)
    rows = []
    # Every looked-up PR, a deployed or dropped dep of a ready item included.
    mismatches = [{"item": key, "ledger": items[key].get("state"), "github": statuses[key]}
                  for key in sorted(statuses, key=item_sort_key) if key in items and mismatch(key)]
    for row in board_items(items, aliases, False):
        key = row["item"]
        row = dict(row)
        row.pop("finished_ts", None)  # for ledger.merge_holds only (#505)
        row["repo"] = repo_of(key)
        # The open-PR search carries the body (no_verify); the lookup carries state.
        row.update(pr_details(open_prs.get(key)))
        row.update(pr_details(ledger_prs.get(key)))
        row["github"] = statuses.get(key)
        row["mismatch"] = mismatch(key)
        if key in below:
            row["below"] = below[key]
        if lands.get(key) != below.get(key):
            row["lands"] = lands.get(key)  # more than its chain, for a hold (#505, waves.lands_in)
        if key in unread:
            row["chain_unread"] = True
        rows.append(row)

    release_prs = ui_publish.known_release_prs(state_dir()) if UI_RELEASE_REPOS else {}
    untracked = []
    for key in sorted(open_prs, key=item_sort_key):
        if key not in items and key not in release_prs:
            entry = {"item": key, "repo": repo_of(key), "number": open_prs[key]["number"]}
            entry.update(pr_details(open_prs[key]))
            untracked.append(entry)

    repos = {}
    merged_undeployed = {}
    for repo in SERVICE_REPOS:
        if repo not in production:
            continue
        prod = production[repo]
        compare = prod.get("compare")
        entry = {k: prod.get(k) for k in ("prod_sha", "main_sha", "deployment_id", "deployed_at",
                                          "deploying", "deploying_sha")}
        entry["in_sync"] = bool(prod.get("prod_sha")) and prod.get("prod_sha") == prod.get("main_sha")
        entry["mine"], entry["riders"] = [], []
        if compare:
            for field in ("ahead_by", "behind_by", "status", "truncated", "classification",
                          "commits", "unattributed"):
                entry[field] = compare[field]
            for pr in compare["prs"]:
                key = f"{repo}#{pr['number']}"
                if key in release_prs:
                    continue
                lookup = authors.get(key) or {}
                author = (lookup.get("author") or {}).get("login")
                if key in items:
                    record = items[key]
                    entry["mine"].append({"item": key, "ledger": record.get("state"),
                                          "title": (pr_details(ledger_prs.get(key)) or {}).get("title"),
                                          "merge_sha": pr["merge_sha"]})
                elif author == GH_AUTHOR:
                    entry["mine"].append({"item": key, "ledger": None, "title": lookup.get("title"),
                                          "url": lookup.get("url"), "merge_sha": pr["merge_sha"]})
                else:
                    entry["riders"].append({"item": key, "author": author,
                                            "title": lookup.get("title"), "url": lookup.get("url"),
                                            "merge_sha": pr["merge_sha"]})
        elif entry["in_sync"]:
            entry["ahead_by"] = 0
        if entry["mine"]:
            merged_undeployed[repo] = [m["item"] for m in entry["mine"]]
        repos[repo] = entry

    bases = {}
    heads = {}
    mergeable = {}
    for key in set(open_prs) | set(ledger_prs):
        node = ledger_prs.get(key) or open_prs.get(key)
        if isinstance(node, dict) and node.get("baseRefName"):
            bases[key] = node["baseRefName"]
        if isinstance(node, dict) and node.get("headRefOid"):
            heads[key] = node["headRefOid"]
        if isinstance(node, dict) and node.get("mergeable"):
            mergeable[key] = node["mergeable"]
    waves, excluded = plan_waves(items, aliases, statuses, bases, heads, mergeable, held_checks(trains, aliases), below,
                                 merge_holds(trains, items, aliases), lands, (github or {}).get("behind"))
    ready_count = sum(1 for row in rows if row.get("state") == "ready" and not moved(row["repo"]))
    active = active_train(items, aliases, trains, statuses)
    hold_reasons = train_hold_reasons(items, aliases, github, waves, ready_count, active)
    state = wave_state(trains)
    window_held = is_window_held(state)
    if active and (active["status"] == "merged" or (active["status"] == "deploying" and window_held)):
        # Ready items that `train merge` would add to the wave: while held for a quiet window,
        # approved items for any repo (not just repos already in the wave) may join, the owner's requested deploy's
        # wave too (#1479). With no window, that one takes no joins.
        join_repos = window_join_repos(state) if window_held else wave_repos(state, items, aliases)
        takes_joins = window_held or not active.get("requested")
        same = next((wave for wave in waves if wave["wave"] == active["wave"]), {}) if takes_joins else {}
        active["joinable"], active["join_held"] = [], []
        # #988: a PR whose check couldn't run doesn't join a merged wave: its next check could start just before the
        # wave's wait for joins ends and run for hours, holding the landed work. A later wave checks it again.
        deferred = deferred_checks(items, aliases, trains, heads)
        # #1040: a PR approved while a combined pre-merge check ran waits for the next train rather than joining the
        # checked wave and delaying it with another test run. Derived from ledger check events so restarts keep it.
        # #1479: not while a quiet window holds the wave: that keeps it open for hours, so the next train is no short
        # wait, and only the repo the window names should wait it out.
        batch_excluded = {} if window_held else batch_excluded_items(items, aliases, trains, active["wave"])
        for key in same.get("items", []):
            repo = repo_of(key)
            if repo not in join_repos:
                if window_held:
                    active["join_held"].append({"item": key, "reasons": [
                        f"{repo}'s requested deploy waits for its window, and ships only the commit asked for: this waits "
                        "until that deploy is done"]})
                continue
            check_repos = [] if repo in MERGE_ONLY_REPOS else [repo]
            reasons = train_hold_reasons({key: items[key]}, aliases, github, [{"repos": check_repos}], 1)
            if key in unread:
                reasons = [*reasons, CHAIN_UNREAD]
            if key in deferred:
                reasons = [*reasons, f"its pre-merge check couldn't run at {short_sha(deferred[key])}: a later wave "
                                     "checks it again"]
            if key in batch_excluded:
                reasons = [*reasons, "approved after the combined pre-merge check began: waits for the next train"]
            if reasons:
                active["join_held"].append({"item": key, "reasons": reasons})
            else:
                active["joinable"].append(key)
        for key, other in split_chains(active["joinable"], same.get("items", []), below).items():
            active["joinable"].remove(key)
            active["join_held"].append({"item": key, "reasons": [f"in a chain with {other}, which can't join: they merge "
                                                                 "together"]})
    for wave in waves:
        wave["also_ships"] = {
            repo: [k for k in merged_undeployed.get(repo, []) if k not in wave["items"]]
            for repo in wave["repos"]
        }

    in_flight = []
    for row in rows:
        if row.get("state") not in IN_FLIGHT_STATES:
            continue
        in_flight.append({
            "item": row["item"],
            "state": row["state"],
            "session": row.get("session"),
            "eta": row.get("eta"),
            "eta_ts": row.get("eta_ts"),
            "eta_age_seconds": age_seconds(row.get("eta_ts"), now),
            "state_since": row.get("state_since"),
        })
    current = wave_summary(waves)
    if proposal is None:
        proposal_changed = bool(current)
    else:
        proposal_changed = current != proposal.get("waves", [])

    if proposal is not None:
        proposal = {"ts": proposal["ts"], "age_seconds": age_seconds(proposal["ts"], now),
                    "items": proposal.get("items", []), "waves": proposal.get("waves", []),
                    "note": proposal.get("note")}

    return {
        "as_of": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "github" if github else "ledger",
        "github_calls": github["calls"] if github else 0,
        "errors": list(github["errors"]) if github else [],
        "items": rows,
        "mismatches": mismatches,
        "untracked": untracked,
        "production": repos,
        "merged_undeployed": merged_undeployed,
        "ready_count": ready_count,
        "proposable": not hold_reasons,
        "hold_reasons": hold_reasons,
        "waves": waves,
        "excluded": excluded,
        # #1482: approved PRs or chains that change the same files, for the warning to their sessions.
        "overlaps": find_overlaps([key for key, record in items.items() if record.get("state") == "ready"
                                   and statuses.get(key) == "open" and bases.get(key) == "main"
                                   and not moved(repo_of(key))],
                                  below, (github or {}).get("files") or {}),
        # #716: each repo's main head as GitHub read it, for a conflict skip's worker notice
        "mains": dict((github or {}).get("mains") or {}),
        "in_flight": in_flight,
        "proposal": proposal,
        "proposal_changed": proposal_changed,
        "active_train": active,
        # The active wave's pre-merge check running now (#981), {item, since}, or None.
        "checking": running_check(trains, aliases, active["wave"]) if active else None,
        # The plans `train act` carries out.
        "failures": github.get("failures") if github else None,
        "deploy_time": github.get("deploy_time") if github else None,
    }


def deploy_range_problem(prod):
    """Why a repo's deploy range is not fully known, or None.

    Complete means production equals main, or the compare listed every
    commit and production sits on main's history (ahead or identical).
    Otherwise a proposal could hide commits that would ship.
    """
    if not prod.get("prod_sha") or not prod.get("main_sha"):
        return "unknown (no production SHA)" if not prod.get("prod_sha") else "unknown (no main SHA)"
    if prod["prod_sha"] == prod["main_sha"]:
        return None
    compare = prod.get("compare")
    if not compare:
        return "unknown (no compare)"
    if compare.get("truncated"):
        return (f"incomplete (truncated: {compare.get('ahead_by', '?')} ahead, "
                f"{len(compare.get('commits') or [])} listed)")
    if compare.get("status") == "diverged":
        return f"incomplete (diverged: production is {compare.get('behind_by', '?')} commits off main)"
    if compare.get("status") not in ("ahead", "identical"):
        return f"incomplete (compare status {compare.get('status') or 'missing'})"
    return None


def train_hold_reasons(items, aliases, github, waves, ready_count, active=None):
    """Why no train may be proposed now; empty means proposable.

    Proposable is necessary, not sufficient: the captain proposes
    only when the plan changed or the user asked.
    """
    reasons = []
    if not github:
        reasons.append("no GitHub facts (ledger-only view)")
    else:
        candidates = {key for key, record in items.items()
                      if record.get("state") == "ready" and is_pr_item(key) and not moved(repo_of(key))}
        touched = set(candidates)
        for key in candidates:
            touched.update(aliases.get(dep, dep) for dep in items[key].get("after") or [])
        repos = {repo_of(key) for key in candidates}
        for text, scope in zip(github["errors"], github.get("error_scopes") or []):
            if scope is None:
                touches = True  # a global failure touches everything
            elif scope[0] == "item":
                touches = scope[1] in touched
            elif scope[0] == "repo":
                touches = scope[1] in repos
            elif scope[0] == "authors":
                touches = bool(waves)  # riders in a deploy range are unclassified
            elif scope[0] == "search":
                touches = bool(candidates)  # it finds the untracked PRs a branch contains (#1482)
            else:
                touches = False  # a warning's files
            if touches:
                reasons.append(f"GitHub error: {text}")
        for repo in sorted({r for wave in waves for r in wave["repos"]}, key=repo_sort_key):
            prod = github["production"].get(repo, {})
            if prod.get("deploying"):
                reasons.append(f"a deploy is running in {repo}")
            else:
                problem = deploy_range_problem(prod)
                if problem:
                    reasons.append(f"{repo} deploy range {problem}")
    if active:
        reasons.append(active_train_reason(active))
    if ready_count == 0:
        reasons.append("nothing ready")
    elif not waves:
        reasons.append(f"{ready_count} ready but none can be placed in a wave")
    return reasons


def facts_summary(facts):
    lines = [f"as of {facts['as_of']}; github calls {facts['github_calls']}; "
             f"{len(facts['items'])} items, {facts['ready_count']} ready, "
             f"{len(facts['in_flight'])} in flight, {len(facts['mismatches'])} mismatches, "
             f"{len(facts['untracked'])} untracked"]
    for error in facts["errors"]:
        lines.append(f"error: {error}")
    for m in facts["mismatches"]:
        lines.append(f"mismatch: {m['item']} ledger {m['ledger']} github {m['github']}")
    for repo, prod in facts["production"].items():
        line = f"{repo}: prod {short_sha(prod['prod_sha'])} main {short_sha(prod['main_sha'])}"
        if prod.get("in_sync"):
            line += " in sync"
        elif prod.get("ahead_by") is not None:
            line += (f" ahead {prod['ahead_by']}{'+' if prod.get('truncated') else ''}"
                     f" (mine {len(prod['mine'])}, riders {len(prod['riders'])}, "
                     f"unattributed {len(prod.get('unattributed') or [])})")
        if prod.get("status") == "diverged":
            line += f" DIVERGED (production is {prod.get('behind_by')} commits off main)"
        if prod.get("deploying"):
            line += f" DEPLOYING {short_sha(prod['deploying_sha'])}"
        lines.append(line)
    lines.append("proposable" if facts["proposable"] else "hold: " + "; ".join(facts["hold_reasons"]))
    active = facts.get("active_train")
    if active:
        lines.append(f"train active: wave {active['wave']}, {active['status']}, open {' '.join(active['open'])}")
    for wave in facts["waves"]:
        line = f"wave {wave['wave']}: {' '.join(wave['items'])}"
        line += f" (deploy {', '.join(wave['repos']) or 'none'}"
        if wave["merge_only"]:
            line += f"; merge-only {' '.join(wave['merge_only'])}"
        lines.append(line + ")")
    for entry in facts["excluded"]:
        lines.append(f"excluded: {entry['item']}: {entry['reason']}")
    for entry in facts["in_flight"]:
        eta = entry["eta"] or "no eta"
        lines.append(f"in flight: {entry['item']} {entry['state']} eta {eta!r} session {entry['session'] or '-'}")
    lines.extend(failure_summary_lines(facts.get("failures")))
    lines.extend(deploy_time_summary_lines(facts.get("deploy_time")))
    return "\n".join(lines)


def failure_summary_lines(failures):
    """The failure lines of the text summary. A plan not yet carried out says 'would'."""
    if not isinstance(failures, dict):
        return []
    if failures.get("skipped"):
        return [f"failures: skipped ({failures['skipped']})"]
    counts = failures.get("counts") or {}
    lines = [f"failures: {failures.get('red', 0)} red of {failures.get('runs_considered', 0)} runs "
             f"considered since {failures.get('window_start')} (flaky {counts.get('flaky', 0)}, "
             f"legit {counts.get('legit', 0)}, unclassified {counts.get('unclassified', 0)})"]
    for run in failures.get("runs") or []:
        test = (run.get("tests") or [{}])[0].get("test") or (run.get("errors") or ["no test"])[0]
        head = (f"failure: {run.get('repo')} {run.get('workflow')} run {run.get('run_id')} attempt "
                f"{run.get('attempt')} {short_sha(run.get('sha'))} {run.get('classification')}"
                f"{' NEW' if run.get('new') else ''}: {clip(test, 100)}")
        lines.append(head)
        for planned in run.get("planned") or []:
            lines.append(f"  {planned.get('text')}")
    return lines


def deploy_time_summary_lines(section):
    if not isinstance(section, dict):
        return []
    if section.get("skipped"):
        return [f"deploy time: skipped ({section['skipped']})"]
    lines = []
    for repo in SERVICE_REPOS:
        entry = section.get(repo)
        if not isinstance(entry, dict):
            continue
        target = entry.get("target_minutes")
        lines.append(f"deploy time: {repo} last-5 {minutes_label(entry.get('last5_median'))}, prior-20 "
                     f"{minutes_label(entry.get('prior20_median'))}, {entry.get('count')} deploys, "
                     f"{entry.get('state')}, {f'target {target} min' if target else 'no target'}"
                     f"{' NEW' if entry.get('new') else ''}")
        for planned in entry.get("planned") or []:
            lines.append(f"  {planned.get('text')}")
    return lines


def github_unavailable(github):
    """The main read failed outright: a global error and no main SHA anywhere.
    Then the follow-up reads are skipped, so a GitHub outage costs one call."""
    return (any(scope is None for scope in github["error_scopes"])
            and not any(p.get("main_sha") for p in github["production"].values()))


def gather_followups(github, items, aliases, trains, now):
    """The failure and deploy-time reads, added to github in place, calls and errors
    included. A bug here must never break facts, so it is caught and
    reported as an error the hold rule ignores."""
    if github_unavailable(github):
        github["failures"] = {"skipped": "GitHub unavailable (the main read failed)"}
        github["deploy_time"] = {"skipped": "GitHub unavailable (the main read failed)"}
        return
    gh = GitHub()
    try:
        github["failures"] = gather_failures(gh, items, aliases, trains, github["production"], now)
    except Exception as error:  # these reads must never take facts down
        gh.add(f"failures: internal error: {error!r}", ("failures",))
        github["failures"] = {"skipped": "internal error"}
    try:
        # Measuring deploys is the hook's (deploy-times): which workflows a deploy runs, and
        # where a creep is filed. It reads GitHub itself.
        def on_train(found):  # the hook doesn't know which repos moved off the train (#1591)
            return {repo: entry for repo, entry in found.items() if not moved(repo)}

        github["deploy_time"] = on_train(HOOK.deploy_times(on_train(recorded_deploy_times(trains)),
                                                           on_train(github["production"]), now))
    except HookRefused as error:
        gh.add(f"deploy time: {error}", ("deploy-time", None))
        github["deploy_time"] = {"skipped": str(error)}
    except Exception as error:  # these reads must never take facts down
        gh.add(f"deploy time: internal error: {error!r}", ("deploy-time", None))
        github["deploy_time"] = {"skipped": "internal error"}
    github["calls"] += gh.calls
    github["errors"] = list(github["errors"]) + gh.errors
    github["error_scopes"] = list(github["error_scopes"]) + gh.scopes


# The fallback when GitHub links no issue: "Closes #1", "Part of owner/x#2", "Refs web#3", or an issue URL.
BODY_ISSUE = re.compile(r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+)/issues/([1-9][0-9]{0,8})\b"
                        r"|\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs?|part of):?\s+"
                        r"(?:(?:([A-Za-z0-9][A-Za-z0-9-]*)/)?([A-Za-z0-9._-]+))?#([1-9][0-9]{0,8})\b", re.IGNORECASE)
MAX_PR_ISSUES = 5
SNAPSHOT_LOCK_WAIT_SECONDS = 2


def issue_link(owner, repo, number):
    return {"label": f"{owner}/{repo}#{number}", "url": f"https://github.com/{owner}/{repo}/issues/{number}"}


def issues_from_body(body, repo):
    """Issues a PR body names. A bare #n is the PR's own repo, and repo#n needs a repo
    this tool knows. A coordinator's issues often live in another repo, so the link says which."""
    found = {}
    for match in BODY_ISSUE.finditer(body or ""):
        url_owner, url_repo, url_number, owner, name, number = match.groups()
        if url_number:
            entry = issue_link(url_owner, url_repo, url_number)
        elif name is None:
            entry = issue_link(OWNER, REPO_NAMES[repo], number)
        elif owner:
            entry = issue_link(owner, name, number)
        elif name in REPO_NAMES or name in REPO_NAMES.values():
            entry = issue_link(OWNER, REPO_NAMES.get(name, name), number)
        else:
            continue
        found.setdefault(entry["url"], entry)
    return list(found.values())[:MAX_PR_ISSUES]


def closing_issues(node):
    """The issues GitHub says a PR closes, from its search or lookup node."""
    references = node.get("closingIssuesReferences") if isinstance(node, dict) else None
    links = []
    for issue in (references.get("nodes") or []) if isinstance(references, dict) else []:
        if not isinstance(issue, dict) or not isinstance(issue.get("url"), str):
            continue
        repository = issue.get("repository")
        name = repository.get("nameWithOwner") if isinstance(repository, dict) else None
        links.append({"label": f"{name}#{issue.get('number')}" if name else issue["url"], "url": issue["url"]})
    return links


def release_details(github):
    """item -> {body, issues, closing_issues}, for the owner API's state and the Maestro page. Other people's text, kept out of
    what facts prints so it doesn't reach the captain."""
    details = {}
    for key in {*github["open_prs"], *github["ledger_prs"]}:
        nodes = [github["open_prs"].get(key), github["ledger_prs"].get(key)]
        body = next((node["body"] for node in nodes if isinstance(node, dict) and isinstance(node.get("body"), str)), None)
        issues = next((links for links in map(closing_issues, nodes) if links), None)
        details[key] = {"body": body, "issues": issues or issues_from_body(body, repo_of(key)),
                        "closing_issues": issues or []}
    return details


def flock_within(handle, seconds):
    give_up = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= give_up:
                return False
            time.sleep(0.05)


def publish_facts_snapshot(facts, github):
    """What the owner API and the Maestro page read. A run can take minutes and as_of is from its start, so
    an older one can finish last: it replaces only what isn't newer. It has its own lock,
    since facts must never wait on a deploy. The captain's facts must never depend on any
    of this, so whatever goes wrong is a warning, and a file beside the snapshot (facts-latest.error)."""
    path = facts_snapshot_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path + ".lock", "a", encoding="utf-8") as lock:
            if not flock_within(lock, SNAPSHOT_LOCK_WAIT_SECONDS):
                raise OSError(f"another facts run held the snapshot lock for {SNAPSHOT_LOCK_WAIT_SECONDS} s")
            standing = parse_ts((read_json_object(path) or {}).get("as_of"))
            if standing is not None and standing > parse_ts(facts["as_of"]):
                return
            write_json_atomic(path, {**facts, "release_details": release_details(github)})
            with contextlib.suppress(OSError):
                os.unlink(facts_error_path())
    except Exception as error:
        warn(f"could not write {path}: {error}")
        with contextlib.suppress(OSError):
            write_json_atomic(facts_error_path(), {"as_of": facts["as_of"], "reason": f"{path}: {error}"})


def cmd_facts(args):
    holds = ledger_lib.EVENT_SOURCE is not None and ledger_lib.EVENT_SINK is not None
    sock = None if holds else client_lib.controller_socket()
    if sock is not None:
        ctx = project_lib.TrainContext(
            project_name=PROJECT.name,
            project_file=project_lib.project_file(PROJECT.name),
            state_dir=state_dir(),
            socket_path=sock,
            merge_only_repos=tuple(sorted(MERGE_ONLY_REPOS)),
        )
        snap = read_client_lib.snapshot(ctx, include_events=False, include_facts=False, include_items=True)
        items, aliases, trains = snap["items"], snap["aliases"], snap["trains"]
        live = snap.get("live") or {}
    else:
        live = None
        events, trains = read_train_events()
        items, aliases = fold(events)
    now = datetime.now(timezone.utc)
    github = gather_github(items, aliases, live)
    gather_followups(github, items, aliases, trains, now)
    facts = build_facts(items, aliases, trains, github, now)
    if args.json:
        publish_facts_snapshot(facts, github)
        print(json.dumps(facts, indent=2, ensure_ascii=False))
    else:
        print(facts_summary(facts))
    return 0


def undeployed_problem(entry):
    """Why a snapshot can't say what a service repo has merged and not deployed, or None."""
    if not isinstance(entry, dict):
        return "GitHub wasn't read"
    if entry.get("deploying"):
        return f"a deploy is running at {short_sha(entry.get('deploying_sha'))}"
    # The snapshot flattens the compare's fields into the repo's entry.
    problem = deploy_range_problem({**entry, "compare": entry if "truncated" in entry else None})
    if problem:
        return f"range {problem}"
    if any(isinstance(rider, dict) and rider.get("author") is None for rider in entry.get("riders") or []):
        return "the authors of some merged PRs couldn't be read"
    return None


def undeployed_work(page):
    """(what's merged and not in production, why any repo can't say), from facts' comparison
    with production and never from the ledger's state, which often never hears of a deploy.
    ws has no production, so a merged ws item is finished and can't appear here, and a repo that moved off the train
    deploys its own."""
    snapshot = page["snapshot"]
    if snapshot is None:
        return [], []
    production = snapshot.get("production") if isinstance(snapshot.get("production"), dict) else {}
    work, unknown = {}, []
    for repo in (repo for repo in SERVICE_REPOS if not moved(repo)):
        entry = production.get(repo)
        problem = undeployed_problem(entry)
        if problem:
            unknown.append(f"{repo}: {problem}")
            continue
        for mine in entry.get("mine") or []:
            if isinstance(mine, dict) and isinstance(mine.get("item"), str):
                work[mine["item"]] = mine
        # A ledger PR whose merge commit is in the range but whose message names no PR, as a rebase's doesn't.
        for key, row in page["rows"].items():
            if row.get("github") == "merged-undeployed" and repo_of(key) == repo:
                work.setdefault(key, {"item": key})
    return sorted(work.values(), key=lambda mine: item_sort_key(mine["item"])), unknown
