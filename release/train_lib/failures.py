"""Failures: which runs to watch, what failed, and what the captain will do."""

import os
import re
import urllib.parse
from datetime import timedelta

from .common import GH_AUTHOR, OWNER, PROJECT, REPO_NAMES, REPOS, SERVICE_REPOS, moved, parse_ts, short_sha
from .ledger import CLASSIFICATIONS, fold, is_count, read_train_events
from .waves import item_sort_key
from .board import clip_text
from .github import MERGE_PR, SQUASH_PR, author_query, summarize_compare
from .trainstate import active_train
from .logs import merge_parsed, parse_failed_log
from .classify import (
    FIRST_FAILURE_REASON, RED_CONCLUSIONS, RERUN_DIFFERENT, ask_owners, classify_red, flaky_prefix, flake_row,
    later_attempt, occurrence, owning_repo, run_group, signature_verdict, test_label, touches,
)


# ---------------------------------------------------------------------------
# Failures: which runs to watch, what failed, and what the captain will do.
# GitHub reads only: `train act` carries out the plan these reads produce.

# The hook's workflows: the owner's dispatches watched in the deploying repos, the workflow
# a push to main starts (watched where it names one), and the only workflows a first unknown
# failure may be rerun in. A workflow that acts on production must never be a rerun workflow.
WATCHED_DISPATCH_WORKFLOWS = tuple(PROJECT.config.get("watched_dispatch_workflows") or ())
PUSH_WORKFLOWS = dict(PROJECT.config.get("push_workflows") or {})
RERUN_WORKFLOWS = dict(PROJECT.config.get("rerun_workflows") or {})
# The repo whose push runs on main are the cross-repo harness: only those runs are listed there,
# and a rerun of one waits until its main head and its other runs can be read.
COORDINATOR = PROJECT.config.get("coordinator_repo")


RUN_LOOKBACK_SECONDS = 48 * 3600   # a red stays in view this long: time for its rerun or green
RUN_CATCHUP_SECONDS = 7 * 86400    # runs created this far back are listed (an old run re-run today)
CURSOR_STEP_SECONDS = 3600         # record a new cursor at most once an hour
MAX_RUN_PAGES = 10                 # 1,000 runs per repo per 7 days; beyond that the cursor holds
MAX_LOG_RUNS = 6                   # red attempts whose logs one facts run reads
MAX_JOB_LOGS = 3                   # failed jobs read per red attempt
MAX_RANGE_PRS = 40
MAX_TESTS_KEPT = 20
MAX_ISSUES_PER_RUN = 3
MAX_EXCERPT_LINES = 20
OWNER_FAILURE_ACTIONS = ("tell-user", "show")
EXCERPT_LINE_CHARS = 300
RUN_TARGET = re.compile(r"\b(?:target|sha):([0-9a-f]{40})\b")
RUN_MODE = re.compile(r"\bmode:([A-Za-z0-9_-]+)")
RUN_DEPLOYMENT = re.compile(r"\bdeployment:(\d+)\b")
PR_FILES_FIELDS = ("number title url author { login } "
                   "files(first: 100) { nodes { path } pageInfo { hasNextPage } }")
MAX_FILE_PAGES = 3   # REST pages of 100 files read for a PR with more than 100
SECRET_PATTERNS = (
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "***"),
    (re.compile(r"github_pat_\w{20,}"), "***"),
    (re.compile(r"(?i)\b(bearer|token|basic)(\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1\2***"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?key|accountkey|client[_-]?secret)"
                r"(\s*[=:]\s*)[^\s;,'\"]+"), r"\1\2***"),
    (re.compile(r"(?i)\bsig=[A-Za-z0-9%+/=]{10,}"), "sig=***"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "***"),
)
CODE_FENCE = "`" * 3


def scrub(text):
    """Mask anything that looks like a token or password before it leaves the log."""
    text = "" if text is None else str(text)
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def safe_line(text, limit=EXCERPT_LINE_CHARS):
    return clip_text(scrub(text), limit)


def login_of(value):
    return value.get("login") if isinstance(value, dict) else None


def normalize_run(raw, repo):
    """The fields of a REST workflow run that failure handling uses.

    sha is the commit under test: a release CI names it as target:<sha> and
    deploy/verify as sha:<sha>, because they are dispatched on main and main
    may have moved on (a partial promotion). Otherwise it is head_sha.
    """
    if not isinstance(raw, dict) or not is_count(raw.get("id"), 1) or not isinstance(raw.get("head_sha"), str):
        return None
    name = " ".join(str(raw.get(key) or "") for key in ("name", "display_title"))
    target = RUN_TARGET.search(name)
    mode = RUN_MODE.search(name)
    deployment = RUN_DEPLOYMENT.search(name)
    commit = raw.get("head_commit") if isinstance(raw.get("head_commit"), dict) else {}
    first_line = (str(commit.get("message") or raw.get("display_title") or "").splitlines() or [""])[0]
    pr = MERGE_PR.match(first_line) or SQUASH_PR.search(first_line)
    path = raw.get("path") if isinstance(raw.get("path"), str) else ""
    attempt = raw.get("run_attempt")
    return {
        "repo": repo, "id": raw["id"], "attempt": attempt if is_count(attempt, 1) else 1,
        "workflow": os.path.basename(path.split("@", 1)[0]), "mode": mode.group(1) if mode else None,
        "sha": target.group(1) if target else raw["head_sha"], "head_sha": raw["head_sha"],
        "event": raw.get("event"), "status": raw.get("status"), "conclusion": raw.get("conclusion"),
        "created_at": raw.get("created_at"), "run_started_at": raw.get("run_started_at"),
        "updated_at": raw.get("updated_at"), "url": raw.get("html_url"),
        "actor": login_of(raw.get("actor")), "triggering_actor": login_of(raw.get("triggering_actor")),
        "branch": raw.get("head_branch"), "pr": int(pr.group(1)) if pr else None,
        "deployment_id": int(deployment.group(1)) if deployment else None,
    }


def watched_kind(run):
    """'dispatch' or 'push' for a run the captain watches, else None.

    A dispatch counts when the user started it: `actor` stays the dispatcher
    across reruns, while `triggering_actor` becomes whoever (or whatever) ran
    the latest attempt. A push run's actor is whoever merged, so push runs
    are attributed by the merged PR instead (checked after the PR lookup).
    """
    repo, workflow, event = run.get("repo"), run.get("workflow"), run.get("event")
    if (repo in SERVICE_REPOS and workflow in WATCHED_DISPATCH_WORKFLOWS
            and event == "workflow_dispatch" and run.get("actor") == GH_AUTHOR):
        return "dispatch"
    if event == "push" and run.get("branch") == "main" and run.get("pr") and (
            repo in PUSH_WORKFLOWS and workflow == PUSH_WORKFLOWS[repo]):
        return "push"
    return None


def window_start(cursor, now):
    """Runs active since this time are in view: 48 hours back, or an older
    cursor (a captain that was down catches up), but never more than 7 days
    back."""
    start = now - timedelta(seconds=RUN_LOOKBACK_SECONDS)
    then = parse_ts(cursor)
    if then is not None and then < start:
        start = max(then, now - timedelta(seconds=RUN_CATCHUP_SECONDS))
    return start


def failure_bookkeeping(trains):
    """The latest cursor and, per (repo, run id, attempt), the latest seen-run."""
    cursor, seen = None, {}
    for event in trains:
        if event["event"] == "cursor":
            cursor = event["since"]
        elif event["event"] == "seen-run":
            seen[(event["repo"], event["run_id"], event["attempt"])] = event
    return cursor, seen


def owner_notice_keys(revision, plan):
    """Every notice covers the failure itself. A notice naming a responsible PR also covers that specific attribution."""
    item = plan.get("item")
    general = (revision, None)
    return (general, (revision, item)) if isinstance(item, str) and item else (general,)


def failure_notices(trains):
    """Which revisions of each red attempt already queued an owner notice, even if a later plan was a wait."""
    notices = {}
    for event in trains:
        if event["event"] != "seen-run":
            continue
        for plan in event.get("planned") or []:
            if (isinstance(plan, dict) and plan.get("action") in OWNER_FAILURE_ACTIONS
                    and plan.get("done") is True and is_count(plan.get("notice_revision", 0))):
                key = (event["repo"], event["run_id"], event["attempt"])
                for notice_key in owner_notice_keys(plan.get("notice_revision", 0), plan):
                    notices.setdefault(key, {})[notice_key] = event
    return notices


def rerun_events(trains):
    """The runs a rerun was already issued for, as (repo, run id)."""
    return {(event["repo"], event["run_id"]) for event in trains if event["event"] == "rerun"}


def last_activity(run):
    """When a run last did anything: a rerun keeps created_at but moves
    run_started_at and updated_at."""
    return max(str(run.get(key) or "") for key in ("created_at", "run_started_at", "updated_at"))


def notice_run_key(run):
    return [run.get("created_at") or "", run["id"], run["attempt"]]


def notice_results(runs):
    """The newest completed result for each comparable target, separate from how a red is classified."""
    results = {}
    for run in runs:
        if run["status"] == "completed" and run["conclusion"] in (*RED_CONCLUSIONS, "success") and watched_kind(run):
            group = run_group(run)
            if group not in results or notice_run_key(results[group]) < notice_run_key(run):
                results[group] = run
    return results


def failure_notice_state(red, prior, announcements, results, prod, now):
    """Advance only on new run evidence or a proven entry into production..main, never on a wait or a missing read."""
    old = prior.get("notice")
    state = dict(old or {"revision": 0})
    legacy = announcements.get((0, None)) if old is None else None
    headed = sha_in_deploy_range(red, prod)
    if headed is False and (prod.get("compare") or {}).get("truncated"):
        headed = None
    was_headed = state.get("headed")
    if legacy and any(" is not in production..main, so it isn't rerun" in plan["why"]
                      for plan in legacy.get("planned") or [] if isinstance(plan, dict) and isinstance(plan.get("why"), str)):
        was_headed = False
    entered = headed is True and was_headed is False
    if headed is not None and headed != state.get("headed"):
        state["headed"] = headed
        state["headed_at"] = int(now.timestamp() * 1_000_000)
    latest = red["latest_attempt"]
    advanced = latest > state.get("attempt", red["attempt"])
    state["attempt"] = max(latest, state.get("attempt", 0))
    peer = results.get(run_group(red))
    key = notice_run_key(peer) if peer else None
    new_result = key and key[:2] > notice_run_key(red)[:2] and key > state.get("peer", [])
    if new_result:
        state["peer"] = key
    # An older record had no revision. Its notice covers what could already be seen when it was queued.
    new_attempt = advanced and (old is not None or bool(legacy and last_activity(red) > legacy["ts"]))
    new_peer = new_result and (old is not None or bool(legacy and last_activity(peer) > legacy["ts"]))
    changed = (f"newer run {peer['id']} {'passed' if peer['conclusion'] == 'success' else 'failed'} on the same target"
               if new_peer else f"rerun attempt {latest} completed" if new_attempt else None)
    if entered or changed:
        if (state["revision"], None) in announcements:
            state.pop("result_update", None)
        state["revision"] += 1
        if changed:
            state["result_update"] = changed
    # A wait records the result, not a delivery. Keep its explanation until this revision is announced.
    pending_result = state.get("result_update") if (state["revision"], None) not in announcements else None
    return state, entered, pending_result


def list_runs(gh, repo, since):
    """Workflow runs created since `since`: every workflow for a service repo, the
    coordinator's push runs on main for the coordinator, every page up to MAX_RUN_PAGES.
    Returns (runs, complete), or (None, False) when the list failed."""
    name = REPO_NAMES[repo]
    created = urllib.parse.quote(f">={since}")
    if repo == COORDINATOR:
        base = f"repos/{OWNER}/{name}/actions/workflows/{PUSH_WORKFLOWS[repo]}/runs?event=push&branch=main&"
    else:
        base = f"repos/{OWNER}/{name}/actions/runs?"
    runs, total, exhausted = [], None, False
    for page in range(1, MAX_RUN_PAGES + 1):
        data = gh.rest(f"{base}created={created}&per_page=100&page={page}&exclude_pull_requests=true",
                       f"runs {repo}", ("failures",))
        if data is None:
            return None, False
        batch = data.get("workflow_runs") if isinstance(data.get("workflow_runs"), list) else []
        runs.extend(batch)
        total = data.get("total_count") if isinstance(data.get("total_count"), int) else None
        if len(batch) < 100 or (total is not None and len(runs) >= total):
            exhausted = True
            break
    if not exhausted:
        # Older runs are unread: the cursor must not move past them.
        gh.add(f"runs {repo}: listed {len(runs)} of {total if total is not None else 'more'} since {since}; "
               "cursor held", ("failures",))
    return runs, exhausted


def failed_jobs(gh, red):
    """The failed jobs of one run attempt (one call), or None."""
    data = gh.rest(f"repos/{OWNER}/{REPO_NAMES[red['repo']]}/actions/runs/{red['id']}/attempts/"
                   f"{red['attempt']}/jobs?per_page=100", f"jobs {red['repo']} run {red['id']}", ("failures",))
    if data is None:
        return None
    jobs = [job for job in (data.get("jobs") if isinstance(data.get("jobs"), list) else [])
            if isinstance(job, dict)]
    starts = [job["started_at"] for job in jobs if isinstance(job.get("started_at"), str) and job["started_at"]]
    if starts:
        red["started_at"] = min(starts)  # when this attempt really started, not when it was queued
    return [job for job in jobs if is_count(job.get("id"), 1) and job.get("conclusion") in RED_CONCLUSIONS]


def read_red_logs(gh, red, jobs, on_log=None, on_unread=None):
    """Read and parse the failed jobs' logs (one call each). A log GitHub no
    longer serves (HTTP 410) becomes log_error, not a facts error. on_log, when
    given, gets (job, raw text, that job's parse) for each log read, and
    on_unread (job, why not) for each that wasn't."""
    parts, missing = [], []

    def unread(job, problem):
        missing.append(problem)
        if on_unread:
            on_unread(job, problem)

    for job in jobs[:MAX_JOB_LOGS]:
        path = f"repos/{OWNER}/{REPO_NAMES[red['repo']]}/actions/jobs/{job['id']}/logs"
        text, problem = gh.text(["api", "--allow-escape-sequences", path], f"log {red['repo']} job {job['id']}")
        if text is None:
            unread(job, f"log unavailable for {job.get('name') or job['id']} ({clip_text(problem, 120)})")
            continue
        parts.append(parse_failed_log(text, job.get("name")))
        if on_log:
            on_log(job, text, parts[-1])
    for job in jobs[MAX_JOB_LOGS:]:
        unread(job, f"log unavailable for {job.get('name') or job['id']} (not read: over {MAX_JOB_LOGS} failed jobs)")
    red["parsed"] = merge_parsed(parts)
    # Any failed job whose log is missing leaves the run incomplete: what was
    # read can't explain the whole failure, so the run can't be called flaky.
    if not jobs:
        red["log_error"] = "no failed job listed"
    else:
        red["log_error"] = "; ".join(missing) if missing else None
    row, covered = signature_verdict(red["parsed"]) if parts else (None, {})
    red["signature"] = row["name"] if row else None
    red["covered"] = covered  # the row that explains each test, even when not all are
    red["excerpt"] = failure_excerpt(red["parsed"])
    ask_owners(red)


def failure_excerpt(parsed):
    """A short, scrubbed excerpt for the board and an issue body."""
    lines = []
    for test in (parsed.get("tests") or [])[:5]:
        message = f" - {test['message']}" if test.get("message") else ""
        lines.append(f"{test['kind']}: {test['test']}{message}")
    for sub in (parsed.get("subtests") or [])[:3]:
        message = f": {sub['message']}" if sub.get("message") else ""
        lines.append(f"  {sub['test']}{message}")
    lines += (parsed.get("detail") or [])[:10]
    lines += (parsed.get("errors") or [])[:5]
    return [safe_line(line) for line in lines if str(line).strip()][:MAX_EXCERPT_LINES]


def apply_seen(red, seen):
    """Reuse what an earlier pass read, so a log is downloaded once."""
    tests = [t for t in seen.get("tests") or [] if isinstance(t, dict) and isinstance(t.get("test"), str)]
    red["covered"] = {occurrence(t): t["signature"] for t in tests if isinstance(t.get("signature"), str)}
    red["parsed"] = {"tests": tests, "subtests": [], "errors": list(seen.get("errors") or []),
                     "detail": list(seen.get("excerpt") or [])}
    red["signature"] = seen.get("signature")
    red["log_error"] = seen.get("log_error")
    red["excerpt"] = list(seen.get("excerpt") or [])
    if isinstance(seen.get("started_at"), str):
        red["started_at"] = seen["started_at"]
    red["seen"] = seen


def deployment_success_time(node):
    """When a production Deployment succeeded, or None if it never did."""
    statuses = node.get("statuses") if isinstance(node.get("statuses"), dict) else {}
    times = [s.get("createdAt") for s in statuses.get("nodes") or []
             if isinstance(s, dict) and isinstance(s.get("createdAt"), str)
             and str(s.get("state", "")).lower() == "success"]
    if times:
        return min(times)
    latest = node.get("latestStatus") if isinstance(node.get("latestStatus"), dict) else {}
    if str(latest.get("state", "")).lower() == "success":
        return latest.get("createdAt") or node.get("createdAt")
    return None


def production_at(deployments, ts):
    """The production SHA at time ts: the latest Deployment that had succeeded by then."""
    best = None
    for node in deployments or []:
        when = deployment_success_time(node) if isinstance(node, dict) else None
        if when and ts and when <= ts and (best is None or when > best[0]):
            best = (when, node.get("commitOid"))
    return best[1] if best else None


def red_start(red):
    """When a red attempt started: its jobs' earliest start, else the run's
    start (the latest attempt's), else its creation. A run queued before
    production moved but started after it tested the newer production."""
    if red.get("started_at"):
        return red["started_at"]
    if red.get("attempt") == red.get("latest_attempt", red.get("attempt")) and red.get("run_started_at"):
        return red["run_started_at"]
    return red.get("created_at")


def red_range(gh, red, production, compares):
    """(PR numbers, unattributed commits, complete) of the deploy range a red
    run tested. A push run tested its own merge. A dispatch tested production
    at the time it started up to its target SHA: the existing prod...main
    compare when that is the same range, else one more compare call."""
    if red.get("push"):
        return ([red["pr"]] if red.get("pr") else []), [], bool(red.get("pr"))
    repo = red["repo"]
    prod = production.get(repo) or {}
    base = production_at(prod.get("deployments"), red_start(red))
    target = red.get("sha")
    if not base or not target:
        return [], [], False
    if base == target:
        return [], [], True
    key = (repo, base, target)
    if key not in compares:
        if prod.get("compare") and prod.get("prod_sha") == base and prod.get("main_sha") == target:
            compares[key] = prod["compare"]
        else:
            data = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/compare/{base}...{target}",
                           f"compare {repo} {short_sha(base)}...{short_sha(target)}", ("failures",))
            compares[key] = summarize_compare(data, target) if data is not None else None
    summary = compares[key]
    if not summary:
        return [], [], False
    complete = not summary["truncated"] and summary.get("status") in ("ahead", "identical")
    return [pr["number"] for pr in summary["prs"]], summary["unattributed"], complete


def range_pr_details(gh, reds):
    """Author, title and files of every PR in the reds' ranges: one aliased
    GraphQL request, only when some red needs it."""
    numbers = {}
    for red in reds:
        for number in (red.get("range") or ([], [], False))[0]:
            numbers.setdefault(red["repo"], set()).add(number)
    if not numbers:
        return {}
    total = sum(len(v) for v in numbers.values())
    if total > MAX_RANGE_PRS:
        gh.add(f"failure PRs: {total} in range, reading the newest {MAX_RANGE_PRS}", ("failures",))
        keep = sorted(((r, n) for r, ns in numbers.items() for n in ns), key=lambda x: -x[1])[:MAX_RANGE_PRS]
        numbers = {}
        for repo, number in keep:
            numbers.setdefault(repo, set()).add(number)
    data = gh.graphql(author_query(numbers, PR_FILES_FIELDS), "graphql failure PRs", ("failures",), narrow=False)
    details = {}
    for repo, wanted in numbers.items():
        block = data.get(f"repo_{repo}") if isinstance(data.get(f"repo_{repo}"), dict) else {}
        for number in wanted:
            node = block.get(f"pr{number}")
            if not isinstance(node, dict):
                continue
            files = node.get("files") if isinstance(node.get("files"), dict) else {}
            paths = [f.get("path") for f in files.get("nodes") or []
                     if isinstance(f, dict) and isinstance(f.get("path"), str)]
            more = bool((files.get("pageInfo") or {}).get("hasNextPage"))
            complete = "nodes" in files and not more
            if more:
                paths, complete = pr_files_rest(gh, repo, number)
            details[f"{repo}#{number}"] = {
                "author": login_of(node.get("author")), "title": node.get("title"), "url": node.get("url"),
                "files": paths, "files_complete": complete,
            }
    return details


def pr_files_rest(gh, repo, number):
    """All of a PR's files over REST, up to MAX_FILE_PAGES pages of 100.
    Returns (paths, complete): a list cut off at the cap, or a failed read,
    is incomplete, and the blame then goes to the user."""
    paths = []
    for page in range(1, MAX_FILE_PAGES + 1):
        batch = gh.rest_list(f"repos/{OWNER}/{REPO_NAMES[repo]}/pulls/{number}/files?per_page=100&page={page}",
                             f"files {repo}#{number}", ("failures",))
        if batch is None:
            return paths, False
        paths += [f.get("filename") for f in batch if isinstance(f, dict) and isinstance(f.get("filename"), str)]
        if len(batch) < 100:
            return paths, True
    return paths, False


def is_mine(key, items, details):
    """The user wrote this PR, by its GitHub author. A ledger item alone
    doesn't count; a PR whose author wasn't read counts as someone else's."""
    return (details.get(key) or {}).get("author") == GH_AUTHOR


def touched_by(red, details, items):
    """(test id, PR item, mine) for each failing test whose file or module a
    PR in the red's range touches. Only the test's own repo's PRs count."""
    out = []
    ask_owners(red)
    for number in (red.get("range") or ([], [], False))[0]:
        key = f"{red['repo']}#{number}"
        files = (details.get(key) or {}).get("files")
        if not files:
            continue
        for test in (red.get("parsed") or {}).get("tests") or []:
            if owning_repo(test, red["repo"]) == red["repo"] and touches(test.get("file"), files):
                out.append((test["test"], key, is_mine(key, items, details)))
    return out


def first_test(red):
    tests = (red.get("parsed") or {}).get("tests") or []
    return tests[0] if tests else None


def red_label(red):
    test = first_test(red)
    return test_label(test) if test else "a step outside any test"


def issue_body(red, verdict, test, row):
    """A ready-to-file issue (or comment) body, posted verbatim."""
    mode = f" mode {red['mode']}" if red.get("mode") else ""
    lines = [
        "Seen by the release captain.",
        "",
        f"- Run: {red.get('url')} ({red['repo']} `{red.get('workflow')}`{mode}, attempt {red.get('attempt')})",
        f"- SHA: `{red.get('sha')}`",
        f"- Test: `{test['test']}`" if test else "- Test: none (the run failed outside a test)",
        f"- Signature: {row['name']} ({row['symptom']})" if row else "- Signature: none",
        f"- Why flaky: {verdict['reason']}",
        "",
        "Log excerpt:",
        "",
        CODE_FENCE,
    ]
    excerpt = [line.replace(CODE_FENCE, "'''") for line in red.get("excerpt") or []]
    lines += excerpt or ["(no log lines)"]
    lines.append(CODE_FENCE)
    return "\n".join(lines)


def tell_user(red, why):
    sha = short_sha(red.get("sha"))
    text = (f"would tell the user: {red['repo']} {red.get('workflow')} failed on {sha} in "
            f"{red_label(red)}: {why}; run {red.get('url')}")
    return {"action": "tell-user", "why": why, "text": text}


def show_user(why):
    return {"action": "show", "why": why, "text": f"would show the user: unclassified ({why})"}


def harness_row(row):
    """A signature whose issue goes to one repo for the whole harness."""
    return bool(row and not row.get("test") and row.get("repo"))


def plan_flaky(red, verdict):
    """Issues to file (or comment on): one per failing test (up to three),
    each with the signature that explains that test and in that test's
    owning repo; a harness-wide signature files once in its own repo."""
    run_row = flake_row(verdict.get("signature"))
    covered = red.get("covered") or {}
    tests = (red.get("parsed") or {}).get("tests") or []
    ask_owners(red)
    targets, unknown = [], []
    for test in tests[:MAX_ISSUES_PER_RUN]:
        # The row matched for this test; an older record without per-test
        # rows falls back to the run's.
        row = flake_row(covered.get(occurrence(test))) if covered else run_row
        if harness_row(row):
            targets.append((row["repo"], row.get("search") or row["name"], f"Flaky: {row['symptom']}", test, row,
                            False))
            continue
        repo = owning_repo(test, red["repo"])
        if repo is None:
            unknown.append(test_label(test))
            continue
        label = test_label(test)
        if row:
            symptom = row["symptom"]
        else:
            message = (test.get("message") or "").splitlines()
            symptom = clip_text(message[0], 90) if message else ""
            symptom = symptom or "failed, then passed on the same SHA"
        prefix = flaky_prefix(test, red["repo"])
        where = f" in {test['file']}" if test.get("file") and test.get("file") != label else ""
        targets.append((repo, label, f"{prefix}: {label}{where} \u2014 {safe_line(symptom)}", test, row, True))
    if not tests and harness_row(run_row):
        targets.append((run_row["repo"], run_row.get("search") or run_row["name"], f"Flaky: {run_row['symptom']}",
                        None, run_row, False))
    if unknown:
        return [tell_user(red, f"flaky, but which repo owns {', '.join(unknown)} is unknown")]
    if not targets:
        return [tell_user(red, "flaky, but no failing test was found to file against")]
    planned, titles = [], set()
    for repo, search, title, test, row, per_test in targets:
        if (repo, title) in titles:
            continue  # parametrized cases of one test, or one harness signature, share an issue
        titles.add((repo, title))
        entry = {"action": "file", "repo": repo, "search": search.replace('"', " ").strip(), "title": title,
                 "body": issue_body(red, verdict, test, row),
                 "key": test.get("test") if per_test else f"signature:{row['name']}"}
        if per_test:
            entry.update(test=test.get("test"), test_file=test.get("file"), test_name=search,
                         test_kind=test.get("kind"))
        else:
            entry["names"] = [search]
        planned.append(entry)
    return planned


def sha_in_deploy_range(red, prod):
    """True or False when it can be told whether the run's SHA is still in
    the repo's production..main range, else None (the range wasn't read)."""
    sha, prod_sha, main_sha = red.get("sha"), prod.get("prod_sha"), prod.get("main_sha")
    if not prod_sha or not main_sha:
        return None
    if sha == main_sha:
        return prod_sha != main_sha
    if prod_sha == main_sha:
        return False
    compare = prod.get("compare")
    if not compare:
        return None
    return any(commit.get("sha") == sha for commit in compare.get("commits") or [])


def workflow_busy(gh, repo, workflow):
    """Is any run of this workflow active, of any event and however old? One
    read per status GitHub calls active. None when a read failed."""
    for status in ("in_progress", "queued"):
        data = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/actions/workflows/{workflow}/runs?status={status}&per_page=1",
                       f"{repo} {workflow} {status} runs", ("failures",))
        if data is None:
            return None
        if data.get("workflow_runs"):
            return True
    return False


def coordinator_rerun_state(gh, cache):
    """(main head, any run of its rerun workflow active), reading the coordinator per cache
    and only when a coordinator rerun is being considered: the runs list holds only
    its push runs and facts read no coordinator main. None when a read failed."""
    repo = COORDINATOR
    if repo not in cache:
        ref = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/git/ref/heads/main", f"{repo} main", ("failures",))
        busy = workflow_busy(gh, repo, RERUN_WORKFLOWS[repo])
        if ref is None or busy is None or not isinstance(ref.get("object"), dict):
            cache[repo] = None
        else:
            cache[repo] = (ref["object"].get("sha"), busy)
    return cache[repo]


def deploying_wave():
    """The wave `train deploy` is partway through, from the ledger, or None."""
    events, trains = read_train_events()
    items, aliases = fold(events)
    active = active_train(items, aliases, trains, {})
    return active["wave"] if active and active["status"] == "deploying" else None


def rerun_gate(gh, red, prod, busy, cache):
    """The plan when a gate stops a rerun now (a wait, or the user), else None.
    prod is the repo's production record and busy whether another run of the
    workflow is active; the coordinator reads its own. Planning and `train act` both use it."""
    repo, workflow = red["repo"], red.get("workflow")

    def wait(why):
        return [{"action": "wait", "why": why, "text": f"would rerun {repo} {workflow} run {red['id']} once {why}"}]
    # A transition, not a rate cap: a rerun of a failed release run could collide with
    # the deploy's own retry, which starts a fresh run or watches an active one.
    wave = deploying_wave()
    if wave is not None:
        return wait(f"wave {wave} has finished deploying")
    if repo == COORDINATOR:
        state = coordinator_rerun_state(gh, cache)
        if state is None:
            return wait(f"when {repo} main and its {os.path.splitext(RERUN_WORKFLOWS[repo])[0]} runs can be read")
        if red.get("sha") != state[0]:
            return [tell_user(red, f"{short_sha(red.get('sha'))} is no longer {repo} main head, so it isn't rerun")]
        busy = state[1] or busy
    else:
        in_range = sha_in_deploy_range(red, prod)
        if in_range is None:
            return wait("when the deploy range can be read")
        if not in_range:
            return [tell_user(red, f"{short_sha(red.get('sha'))} is not in production..main, so it isn't rerun")]
    # A transition, not a rate cap: a rerun during a merge burst fails the same way.
    if busy:
        return wait(f"when no other {workflow} run is in progress")
    return None


def plan_rerun(gh, red, production, runs, reruns, cache):
    """What to do about a first unknown failure: one rerun of its failed jobs,
    a wait for the next pass, or the user. cache holds this facts run's coordinator
    read and the (repo, workflow) pairs that already plan a rerun."""
    repo, workflow = red["repo"], red.get("workflow")
    show = f"{repo} {workflow} run {red['id']}"
    if RERUN_WORKFLOWS.get(repo) != workflow:
        return [tell_user(red, f"{workflow} is never rerun: a rerun touches production")]
    if (repo, red["id"]) in reruns:
        return [{"action": "wait", "why": "rerun requested", "text": f"would wait: {show} was rerun, not started yet"}]
    busy = (repo, workflow) in cache or any(
        repo != COORDINATOR and run.get("repo") == repo and run.get("workflow") == workflow
        and run.get("status") != "completed" for run in runs)
    stopped = rerun_gate(gh, red, production.get(repo) or {}, busy, cache)
    if stopped:
        return stopped
    cache[(repo, workflow)] = True
    return [{"action": "rerun", "repo": repo, "run_id": red["id"], "attempt": red["attempt"], "workflow": workflow,
             "text": f"would rerun {show} once (failed jobs only) to classify it"}]


def plan_legit(red, details, items):
    """Who to tell about a legit failure. A worker is messaged only when the
    blame is clear: the range is complete and one of the user's PRs is the
    only one touching the failing test (with no unattributed commits whose
    files can't be seen), or the user's PR is all the range holds. Anything
    unsure goes to the user: an incomplete range, a rider touching the test
    (alone or beside the user's PR), riders or unattributed commits beside an
    untouched PR of the user's, several owners, or an item with no session."""
    numbers, unattributed, complete = red.get("range") or ([], [], False)
    keys = [f"{red['repo']}#{n}" for n in numbers]
    mine = [k for k in keys if is_mine(k, items, details)]
    riders = [k for k in keys if k not in mine]
    loose = [short_sha(c.get("sha")) for c in unattributed if isinstance(c, dict)]
    touched = red.get("touched") or []
    touched_mine = sorted({k for _, k, m in touched if m}, key=item_sort_key)
    touched_riders = sorted({k for _, k, m in touched if not m}, key=item_sort_key)
    if not complete:
        return [tell_user(red, "deploy range unknown or incomplete")]
    unread = [k for k in keys if not (details.get(k) or {}).get("files_complete")]
    if unread:
        return [tell_user(red, f"file list missing or cut off for {', '.join(unread)}")]
    if touched_mine and touched_riders:
        return [tell_user(red, f"touched by yours ({', '.join(touched_mine)}) and someone else's "
                               f"({', '.join(touched_riders)})")]
    if touched_riders:
        return [tell_user(red, f"traces only to someone else's PR ({', '.join(touched_riders)})")]
    if touched_mine:
        if loose:
            return [tell_user(red, f"touched by {', '.join(touched_mine)}, but unattributed commits "
                                   f"({', '.join(loose)}) are in range too")]
        responsible = touched_mine
    elif mine and (riders or loose):
        return [tell_user(red, f"could be yours ({', '.join(mine)}) or a rider ({', '.join(riders + loose)})")]
    elif mine:
        responsible = mine
    elif riders or loose:
        return [tell_user(red, f"only riders in the deploy range ({', '.join(riders + loose)})")]
    else:
        return [tell_user(red, "no PR of yours in the deploy range")]
    if len(responsible) > 1:
        owners = "; ".join(f"{k} ({(items.get(k) or {}).get('session') or 'no session'})" for k in responsible)
        return [dict(tell_user(red, f"ambiguous: could be any of {owners}"), owners=responsible)]
    item = responsible[0]
    session = (items.get(item) or {}).get("session")
    if not session:
        why = f"looks caused by {item}, which has " + ("no session" if item in items else "no ledger item")
        return [dict(tell_user(red, why), item=item)]
    if PROJECT.trakker and not red.get("push"):
        # A red the owner's dispatch ran is a failed release (#217): Trakker names its one investigator, so the
        # likely PR goes to the owner, not into the worker's session. A push red on main still goes to the worker.
        return [dict(tell_user(red, f"looks caused by {item} ({session}); Trakker names the investigator"), item=item)]
    message = (f"train: {red.get('workflow')} failed on {short_sha(red.get('sha'))} in {red_label(red)} "
               f"— looks caused by {item}; run {red.get('url')}. Fix and note it with train note.")
    return [{"action": "message", "session": session, "item": item, "message": message,
             "text": f"would message {session}: {message}"}]


TITLE_PATH = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.(?:py|js|mjs|cjs|ts)(?:::[\w\[\].-]+)*")


def at_boundary(name, text):
    """name occurs in text as a whole identifier: test_login, not test_login_admin."""
    return bool(name) and re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", text,
                                    re.IGNORECASE) is not None


def flaky_issue_matches(title, names):
    """For a harness signature: a 'Flaky' title that names its term."""
    if not isinstance(title, str) or not title.startswith("Flaky"):
        return False
    return any(at_boundary(name, title) for name in names)


def issue_title_match(title, entry):
    """'match', 'short' or None for a planned per-test issue and an open
    issue's title. A title must start with 'Flaky'. A title that carries a
    path must name this test's full id, or its path (a path with a directory
    may be a suffix of it at a '/') together with its name. A title with no path that names the
    short test name is 'short': it could be another test of that name, unless
    it is exactly the title this plan would file."""
    if not isinstance(title, str) or not title.startswith("Flaky"):
        return None
    if title == entry.get("title"):
        return "match"  # the title we would file: a create whose record was lost
    test_id, test_file = entry.get("test") or "", entry.get("test_file") or ""
    paths = TITLE_PATH.findall(title)
    if paths:
        if test_id in paths:
            return "match"
        # The name must appear outside the path: the file alone isn't this test.
        named = at_boundary(entry.get("test_name"), TITLE_PATH.sub(" ", title))
        for path in paths:
            if named and (path == test_file or ("/" in path and test_file.endswith("/" + path))):
                return "match"
        return None
    return "short" if at_boundary(entry.get("test_name"), title) else None


def search_open_issue(gh, repo, term, cache):
    """Open issues in repo whose titles carry term: one search call per
    distinct term per facts run. Returns a list of hits, or "error"."""
    key = (repo, term)
    if key not in cache:
        query = f'repo:{OWNER}/{REPO_NAMES[repo]} is:issue is:open in:title "{term}"'
        data = gh.rest("search/issues?q=" + urllib.parse.quote(query) + "&per_page=10",
                       f"issue search {repo}", ("failures",))
        cache[key] = "error" if data is None else [
            i for i in data.get("items") or [] if isinstance(i, dict) and is_count(i.get("number"), 1)]
    return cache[key]


def choose_issue(gh, entry, cache):
    """("comment", n, url), ("ambiguous", n, url), None, or "error" for one
    planned issue. A hit counts only by its title (see issue_title_match);
    a short-name-only title is ambiguous, since uniqueness can't be proved."""
    hits = search_open_issue(gh, entry["repo"], entry["search"], cache)
    if hits == "error":
        return "error"
    if not entry.get("test"):
        hit = next((i for i in hits if flaky_issue_matches(i.get("title"), entry.get("names") or [entry["search"]])),
                   None)
        return ("comment", hit["number"], hit.get("html_url")) if hit else None
    verdicts = [(issue_title_match(i.get("title"), entry), i) for i in hits]
    exact = next((i for v, i in verdicts if v == "match"), None)
    if exact:
        return ("comment", exact["number"], exact.get("html_url"))
    short = next((i for v, i in verdicts if v == "short"), None)
    return ("ambiguous", short["number"], short.get("html_url")) if short else None


def recorded_issue_open(gh, repo, number, cache):
    """Is an issue the captain filed still open? One read per issue per facts
    run, only when a new run of its flake shows up. True, False or "error"."""
    key = ("issue", repo, number)
    if key not in cache:
        data = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/issues/{number}", f"issue {repo}#{number}", ("failures",))
        cache[key] = "error" if data is None else data.get("state") == "open"
    return cache[key]


def resolve_issue_actions(gh, red, planned, cache, creates=None, issues=None):
    """Turn each planned issue into 'file' or 'comment on #N'. What an earlier
    pass already did to this run is carried, not done twice. Returns False
    when a search failed (the run is then not recorded, so the next pass
    retries).

    issues maps (repo, test id or signature) to the issue the captain already
    filed or commented on for it: a later run of that flake comments there,
    while the issue is open. creates maps the same key to the run planning its
    issue in this pass: a later run attaches to it instead of planning a second
    one. A plan that was never carried out (recorded in the dry run) seeds
    neither. A create that failed, or whose record was lost, searches again."""
    creates = {} if creates is None else creates
    issues = {} if issues is None else issues
    seen = red.get("seen") or {}
    cached = {}
    if seen.get("classification") == "flaky":
        cached = {p.get("title"): p for p in seen.get("planned") or [] if isinstance(p, dict)}
    ok = True
    for entry in planned:
        if entry["action"] != "file":
            continue
        earlier = cached.get(entry["title"])
        if earlier and earlier.get("done"):
            entry.update({k: earlier[k] for k in ("action", "issue", "issue_url", "attach_to", "done", "text")
                          if k in earlier})
            continue
        recorded = issues.get((entry["repo"], entry.get("key")))
        still_open = recorded and recorded_issue_open(gh, entry["repo"], recorded[0], cache)
        if still_open is True:
            entry.update(action="comment", issue=recorded[0], issue_url=recorded[1],
                         text=f"would comment on {entry['repo']}#{recorded[0]} with run {red.get('url')}")
            continue
        owner = creates.get((entry["repo"], entry.get("key")))
        if owner and owner != red["id"] and still_open != "error":
            entry.update(action="attach", attach_to=owner,
                         text=f"would add to the issue planned for run {owner} ({entry['repo']}: {entry['title']})")
            continue
        # Reused without a search: an open issue already chosen, or a plan
        # recorded in the dry run, which is history and is not carried out.
        history = bool(earlier) and earlier.get("action") == "file" and not seen.get("incomplete")
        if earlier and (history or earlier.get("action") == "comment"):
            if earlier.get("action") == "comment":
                hit = ("comment", earlier.get("issue"), earlier.get("issue_url"))
            elif earlier.get("candidate"):
                hit = ("ambiguous", earlier.get("candidate"), earlier.get("candidate_url"))
            else:
                hit = None
        elif still_open == "error":
            hit = "error"
        else:
            hit = choose_issue(gh, entry, cache)
        if hit == "error":
            # Without the search an existing issue can't be ruled out, so no
            # new one is planned; the run isn't recorded and is retried.
            ok = False
            title = entry["title"]
            entry.clear()
            entry.update(tell_user(red, f"issue search failed for '{title}'; retried next pass"))
        elif hit and hit[0] == "comment":
            entry.update(action="comment", issue=hit[1], issue_url=hit[2],
                         text=f"would comment on {entry['repo']}#{hit[1]} with run {red.get('url')}")
        elif hit:
            entry.update(candidate=hit[1], candidate_url=hit[2],
                         text=f"would file in {entry['repo']}: {entry['title']} (open issue #{hit[1]} names only "
                              f"{entry.get('test_name')}, which could be another test; not commenting there)")
            entry["body"] += (f"\n\nPossibly the same flake as #{hit[1]}: its title names only "
                              f"`{entry.get('test_name')}`, so it can't be told apart from another test of that name.")
        else:
            entry["text"] = f"would file in {entry['repo']}: {entry['title']}"
        if entry["action"] == "file" and entry.get("key") and not history:
            creates.setdefault((entry["repo"], entry["key"]), red["id"])
    return ok


def recorded_plan(planned):
    """A planned action as a seen-run keeps it: everything but its long body."""
    return {key: planned[key] for key in ("action", "repo", "title", "issue", "issue_url", "session", "item",
                                          "message", "why", "text", "candidate", "candidate_url", "key", "attach_to", "run_id",
                                          "attempt", "workflow", "notice_revision", "done")
            if planned.get(key) is not None}


def action_key(planned):
    parts = []
    for p in planned:
        target = p.get("issue") or (f"run {p['attach_to']}" if p.get("attach_to") else None) \
            or p.get("title") or p.get("session") or p.get("why") or ""
        parts.append(f"{p['action']}:{p.get('repo') or ''}:{target}")
    return " | ".join(parts)


def compact_test(test, owner, signature=None):
    entry = {key: safe_line(test[key]) for key in ("kind", "test", "file", "name", "message", "job", "project",
                                                   "rootdir") if test.get(key)}
    entry["owning_repo"] = owner
    if signature:
        entry["signature"] = signature
    return entry


def red_candidates(considered):
    """(run, attempt) pairs that may be red: a completed run whose latest
    attempt is red, and the attempt before any rerun."""
    out = []
    for run in considered:
        if run.get("status") != "completed":
            continue
        if run.get("conclusion") in RED_CONCLUSIONS:
            out.append((run, run["attempt"]))
        if run["attempt"] > 1:
            out.append((run, run["attempt"] - 1))
    return out


def push_owners(gh, candidates):
    """Authors of the merged PRs behind candidate push runs: one GraphQL
    request, only when there are any. A ledger item doesn't prove who wrote
    the PR (a worker may track a rider), so every push PR is looked up.
    Returns {item: author login}."""
    numbers = {}
    for run, _ in candidates:
        if watched_kind(run) == "push":
            numbers.setdefault(run["repo"], set()).add(run["pr"])
    if not numbers:
        return {}
    data = gh.graphql(author_query(numbers), "graphql push authors", ("failures",), narrow=False)
    owners = {}
    for repo, wanted in numbers.items():
        block = data.get(f"repo_{repo}") if isinstance(data.get(f"repo_{repo}"), dict) else {}
        for number in wanted:
            node = block.get(f"pr{number}")
            if isinstance(node, dict):
                owners[f"{repo}#{number}"] = login_of(node.get("author"))
    return owners


def settled(prior, verdict):
    """A recorded legit or unclassified run whose verdict this pass can only
    confirm: its deploy range and PR files are fixed by its SHA and start
    time, so they are not read again. A green rerun (flaky) or a second red
    (legit over unclassified) is a change and is not settled, and neither is
    a plan that waits on a rerun or one made while a compare or PR-file read
    was incomplete."""
    before, now = prior.get("classification"), verdict["classification"]
    planned = prior.get("planned") or []
    if before not in ("legit", "unclassified") or now == "flaky" or not planned:
        return False
    if any(isinstance(p, dict) and p.get("action") in ("rerun", "wait") for p in planned):
        return False  # its rerun is due, or has happened: look again
    if before == "unclassified" and verdict.get("reason") == FIRST_FAILURE_REASON != prior.get("reason"):
        return False  # recorded before reruns went live: it gets its rerun now
    if prior.get("lookups_complete") is not True:
        return False  # its range or PR files weren't all read: try again
    if not all(isinstance(p, dict) and isinstance(p.get("text"), str) for p in planned):
        return False  # an older record without the planned lines: plan again
    return not (now == "legit" and before == "unclassified")


def find_reds(gh, considered, seen, items):
    """Red attempts among the considered runs that belong to the user. A
    push run belongs to the user when the user wrote its merged PR (looked
    up on GitHub, never taken from the ledger); that is settled before any log
    is read. Logs are
    read once (at most MAX_LOG_RUNS attempts per facts run); later passes
    reuse the seen-run record."""
    candidates = red_candidates(considered)
    owners = push_owners(gh, candidates)
    reds, budget, unresolved = [], MAX_LOG_RUNS, []
    for run, attempt in candidates:
        if watched_kind(run) == "push":
            key = f"{run['repo']}#{run['pr']}"
            if key not in owners:
                unresolved.append(last_activity(run))  # the author lookup failed: retry next pass
                continue
            if owners[key] != GH_AUTHOR:
                continue  # someone else's merge
        latest = attempt == run["attempt"]
        red = dict(run, attempt=attempt, latest_attempt=run["attempt"], push=watched_kind(run) == "push")
        # A list shows only the last two attempts; older ones survive in their records.
        red["earlier_tests"] = [t.get("test") for number in range(1, attempt)
                                for t in (seen.get((run["repo"], run["id"], number)) or {}).get("tests") or []
                                if isinstance(t, dict)]
        if not latest:
            red["conclusion"] = None
            red["url"] = f"{run.get('url')}/attempts/{attempt}"
        cached = seen.get((run["repo"], run["id"], attempt))
        if cached:
            apply_seen(red, cached)
            reds.append(red)
            continue
        if budget <= 0:
            unresolved.append(last_activity(run))
            if latest:
                red["pending"] = "logs not read yet (per-run budget); next pass"
                reds.append(red)
            continue
        budget -= 1
        jobs = failed_jobs(gh, red)
        if jobs is None:
            unresolved.append(last_activity(run))
            if latest:
                red["pending"] = "jobs list failed; next pass"
                reds.append(red)
            continue
        if not latest:
            if not jobs:
                continue  # the earlier attempt was not red (cancelled, say)
            red["conclusion"] = "failure"
        read_red_logs(gh, red, jobs)
        reds.append(red)
    return reds, unresolved


def gather_failures(gh, items, aliases, trains, production, now):
    """Read the user's red runs since the cursor and plan what the captain
    will do about each. Read-only for GitHub and for the ledger."""
    cursor, seen = failure_bookkeeping(trains)
    notices = failure_notices(trains)
    reruns = rerun_events(trains)
    since = window_start(cursor, now).strftime("%Y-%m-%dT%H:%M:%SZ")
    listed_since = (now - timedelta(seconds=RUN_CATCHUP_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs, complete = [], True
    for repo in (repo for repo in REPOS if not moved(repo)):  # one that moved off the train watches its own CI
        raw, exhausted = list_runs(gh, repo, listed_since)
        complete = complete and exhausted
        runs.extend(run for run in (normalize_run(entry, repo) for entry in raw or []) if run)
    # In view: the user's runs active since the window start, so a run created
    # days ago and re-run today is seen. Older runs still count as evidence
    # (a later green, a second red).
    considered = [run for run in runs if watched_kind(run) and last_activity(run) >= since]
    results = notice_results(runs)
    reds, unresolved = find_reds(gh, considered, seen, items)

    for red in reds:
        red["verdict"] = classify_red(red, runs, reds)
        later = later_attempt(red, runs)
        # A red rerun speaks for the run: its latest attempt carries the plan.
        red["superseded"] = (later is not None and later.get("conclusion") in RED_CONCLUSIONS
                             and red["verdict"]["classification"] != "flaky")
        prior = red.get("seen") or {}
        if not red["superseded"] and settled(prior, red["verdict"]):
            # Its range, PR files and plan can't have changed: reuse them.
            red["verdict"] = {"classification": prior["classification"], "reason": prior.get("reason") or "",
                              "signature": prior.get("signature"), "green_run": None}
            red["reused_plan"] = [dict(p) for p in prior.get("planned") or [] if isinstance(p, dict)]
    compares = {}
    needing = [red for red in reds if red["verdict"]["classification"] != "flaky"
               and "reused_plan" not in red and (red.get("parsed") or {}).get("tests")
               and not red["superseded"] and not red["verdict"]["reason"].startswith(RERUN_DIFFERENT)]
    for red in needing:
        red["range"] = red_range(gh, red, production, compares)
    details = range_pr_details(gh, needing)
    for red in needing:
        numbers, _, range_complete = red["range"]
        red["lookups_complete"] = range_complete and all(
            (details.get(f"{red['repo']}#{n}") or {}).get("files_complete") for n in numbers)
    for red in reds:
        if red.get("range") is not None and "reused_plan" not in red:
            red["touched"] = touched_by(red, details, items)
            if red["verdict"]["classification"] == "unclassified":
                red["verdict"] = classify_red(red, runs, reds, red["touched"])

    searches, entries, to_record, rerun_cache = {}, [], [], {}
    # Issues the captain really filed or commented on, newest last: a later
    # run of the flake comments there. A plan never carried out seeds nothing.
    creates, issues = {}, {}
    for event in sorted(seen.values(), key=lambda e: (e["run_id"], e["attempt"])):
        for p in event.get("planned") or []:
            if isinstance(p, dict) and p.get("done") and p.get("issue") and p.get("key"):
                issues[(p.get("repo"), p["key"])] = (p["issue"], p.get("issue_url"))
    # Oldest first, so the first run of a flake plans its issue and later
    # runs attach to it; shown newest first.
    for red in sorted(reds, key=lambda r: (r.get("created_at") or "", r["id"], r["attempt"])):
        verdict = red["verdict"]
        classification = verdict["classification"]
        recordable = not red.get("pending")
        if red["superseded"]:
            planned = []
        elif ("reused_plan" in red and red["reused_plan"]
                and not (classification == "unclassified" and verdict["reason"] == FIRST_FAILURE_REASON)):
            planned = red["reused_plan"]
        elif classification == "flaky":
            planned = plan_flaky(red, verdict)
            recordable = resolve_issue_actions(gh, red, planned, searches, creates, issues) and recordable
        elif classification == "legit":
            planned = plan_legit(red, details, items)
        elif verdict["reason"] == FIRST_FAILURE_REASON:
            planned = plan_rerun(gh, red, production, runs, reruns, rerun_cache)
        elif verdict["reason"].startswith(RERUN_DIFFERENT):
            planned = [tell_user(red, verdict["reason"])]
        else:
            planned = [show_user(verdict["reason"])]
        prior = red.get("seen")
        announced = notices.get((red["repo"], red["id"], red["attempt"]), {})
        notice, entered, change = failure_notice_state(red, prior or {}, announced, results,
                                                       production.get(red["repo"]) or {}, now)
        range_notice = f"{short_sha(red['sha'])} is now in production..main"
        if entered and announced and not red["superseded"]:
            if any(p["action"] in OWNER_FAILURE_ACTIONS for p in planned):
                change = ", ".join(filter(None, (change, "the target is now in production..main")))
            else:
                planned.append(tell_user(red, range_notice))
        revision = notice["revision"]
        previous_revision = ((prior or {}).get("notice") or {}).get("revision", 0)
        if (prior and prior.get("incomplete") and revision == previous_revision
                and not red["superseded"] and not any(p["action"] in OWNER_FAILURE_ACTIONS for p in planned)):
            # A crash after recording the rerun can leave its owner update unsent even though the fresh plan is a wait.
            planned.extend(dict(p) for p in prior.get("planned") or [] if isinstance(p, dict)
                           and p.get("action") in OWNER_FAILURE_ACTIONS and not p.get("done")
                           and p.get("notice_revision", 0) == revision
                           and (p.get("why") != range_notice or notice.get("headed") is True))
        notice_due = False
        for plan in planned:
            if plan["action"] in OWNER_FAILURE_ACTIONS:
                plan["notice_revision"] = revision
                notice_keys = owner_notice_keys(revision, plan)
                if notice_keys[-1] in announced:
                    plan["done"] = True
                else:
                    plan.pop("done", None)
                    # Concrete attribution is a separate owner action, not another copy of the generic failure notice.
                    notice_due |= (len(notice_keys) > 1 and notice_keys[0] in announced) or previous_revision != revision
                    if change:
                        why = plan.get("why") or verdict["reason"]
                        base = tell_user(red, why) if plan["action"] == "tell-user" else show_user(why)
                        plan["text"] = f"{base['text']} ({change})"
        key = action_key(planned)
        # A run with an action still undone stays new, so `train act` retries it.
        new = recordable and (prior is None or prior.get("incomplete") is True
                              or prior.get("classification") != classification or prior.get("action_key") != key or notice_due)
        tests = (red.get("parsed") or {}).get("tests") or []
        covered = red.get("covered") or {}
        ask_owners(red)
        compact = [compact_test(t, owning_repo(t, red["repo"]), covered.get(occurrence(t)))
                   for t in tests[:MAX_TESTS_KEPT]]
        entry = {
            "repo": red["repo"], "run_id": red["id"], "attempt": red["attempt"], "workflow": red.get("workflow"),
            "mode": red.get("mode"), "event": red.get("event"), "sha": red.get("sha"), "url": red.get("url"),
            "created_at": red.get("created_at"), "conclusion": red.get("conclusion"), "pr": red.get("pr"),
            "tests": compact, "tests_total": len(tests),
            "errors": [safe_line(e) for e in ((red.get("parsed") or {}).get("errors") or [])[:5]],
            "excerpt": list(red.get("excerpt") or []), "signature": verdict.get("signature"),
            "classification": classification, "reason": verdict["reason"], "log_error": red.get("log_error"),
            "pending": red.get("pending"),
            "range_prs": [f"{red['repo']}#{n}" for n in (red.get("range") or ([], [], False))[0]],
            "planned": planned, "new": new,
        }
        entries.append(entry)
        # A plan whose lookups just became complete is recorded even when its
        # action is unchanged (and not reported again), so later passes can
        # settle it instead of repeating the lookups.
        completed = (recordable and prior is not None and prior.get("lookups_complete") is not True
                     and red.get("lookups_complete", True) is True)
        if new or completed or (recordable and prior and prior.get("notice") != notice):
            to_record.append({
                "event": "seen-run", "repo": red["repo"], "run_id": red["id"], "attempt": red["attempt"],
                "workflow": red.get("workflow") or None, "mode": red.get("mode"), "sha": red.get("sha"),
                "url": red.get("url"), "classification": classification, "action_key": key, "notice": notice,
                "reason": verdict["reason"], "started_at": red.get("started_at"),
                "lookups_complete": red.get("lookups_complete", True),
                "signature": verdict.get("signature"), "log_error": red.get("log_error"),
                "tests": compact, "errors": entry["errors"], "excerpt": entry["excerpt"],
                "planned": [recorded_plan(p) for p in planned],
            })
    # The cursor never passes a candidate still unresolved (logs not read, a
    # failed jobs list or author lookup): it holds at the oldest one's last
    # activity, which keeps that run in view until it is processed.
    then = parse_ts(cursor)
    target = min(unresolved) if unresolved else now.strftime("%Y-%m-%dT%H:%M:%SZ")
    target_ts = parse_ts(target)
    if complete and target_ts is not None and target != cursor and (
            then is None or target_ts < then or (target_ts - then).total_seconds() >= CURSOR_STEP_SECONDS):
        to_record.append({"event": "cursor", "since": target})
    return {
        "window_start": since,
        "listed_since": listed_since,
        "cursor": cursor,
        "runs_considered": len(considered),
        "unresolved": len(unresolved),
        "red": len(entries),
        "counts": {c: sum(1 for e in entries if e["classification"] == c) for c in CLASSIFICATIONS},
        "runs": entries[::-1],
        "to_record": to_record,
    }
