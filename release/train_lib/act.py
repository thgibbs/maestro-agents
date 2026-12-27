"""`train act`: carrying out the plans of one facts file."""

import json
import re
import sys
from datetime import datetime, timezone

from .common import OWNER, REPO_NAMES, SERVICE_REPOS, age_seconds, moved, UsageError
from .ledger import is_count, notice_state_problem, read_train_events
from .board import clip_text
from .github import DEPLOYMENTS_QUERY, gh_binary, GitHub, resolve_production, summarize_compare
from .classify import RED_CONCLUSIONS
from .failures import (
    COORDINATOR, OWNER_FAILURE_ACTIONS, RERUN_WORKFLOWS, action_key, failure_bookkeeping, failure_notices, normalize_run,
    owner_notice_keys, recorded_plan, rerun_events, rerun_gate, workflow_busy,
)
from .captain import load_facts_file, record_bodies


# ---------------------------------------------------------------------------
# train act: carry out the plans of one facts file. Facts decide; this runs
# what they decided, and records each thing as soon as it is done.

ISSUE_URL = re.compile(r"/issues/([1-9][0-9]*)")
MAX_OPEN_ISSUES = 200
ACT_MAX_AGE_SECONDS = 15 * 60   # older plans rest on stale reads: run facts again
CAPTAIN_ACTIONS = ("message", "tell-user", "show", "wait")
DONE_WORDS = {"message": ("would message", "messaged"), "tell-user": ("would tell", "told"),
              "show": ("would show", "showed"), "rerun": ("would rerun", "reran")}


def mark_done(planned, **fields):
    planned.update(fields, done=True)
    words = DONE_WORDS.get(planned.get("action"))
    if words and str(planned.get("text", "")).startswith(words[0]):
        planned["text"] = words[1] + planned["text"][len(words[0]):]


def gh_write(gh, args, label, out):
    """One gh write, or under -n only its command line. Returns (stdout, error)."""
    out["commands"].append([gh_binary(), *args])
    if out["dry_run"]:
        return "", None
    return gh.text(args, label)


def failed_action(out, run_label, planned, error):
    out["failed"].append({"run": run_label, "action": planned.get("action"), "error": clip_text(str(error), 300),
                          "text": planned.get("text")})


def repo_slug(repo):
    return f"{OWNER}/{REPO_NAMES[repo]}"


def open_issue_titled(gh, repo, title):
    """(number, url, body) of an open issue with exactly this title, None, or
    "error". It lists the newest MAX_OPEN_ISSUES open issues, which holds no
    pull requests, rather than the search index, which can lag a create lost
    moments ago. The search in facts finds older ones."""
    listed, code, _ = gh.run(["issue", "list", "-R", repo_slug(repo), "--state", "open", "--limit",
                              str(MAX_OPEN_ISSUES), "--json", "number,title,body,url"], f"open issues {repo}", ("failures",))
    if code != 0 or not isinstance(listed, list):
        return "error"
    hit = next((issue for issue in listed if isinstance(issue, dict) and issue.get("title") == title
                and is_count(issue.get("number"), 1)), None)
    return (hit["number"], hit.get("url"), hit.get("body") or "") if hit else None


def is_replay(issue_body, label, planned):
    """Did this plan's own create write the issue? Its body holds the run's link.
    A deploy-time alarm has no one run, so its whole body must match."""
    marker = label if label.startswith("http") else planned["body"].strip()
    return re.search(re.escape(marker) + r"(?![\w/])", issue_body) is not None


def act_on_issue(gh, planned, label, filed, out):
    """File, comment or attach. True when done. A failure is listed in out and
    left undone, so the next pass retries it."""
    repo, action = planned.get("repo"), planned.get("action")
    if repo not in REPO_NAMES or not isinstance(planned.get("body"), str):
        failed_action(out, label, planned, "the plan names no known repo or no body")
        return False
    key = (repo, planned.get("key"))
    if action == "file":
        title = planned.get("title")
        if not isinstance(title, str) or not title:
            failed_action(out, label, planned, "the plan has no title")
            return False
        # Replaying a fresh file after a create whose record was lost.
        found = None if out["dry_run"] else open_issue_titled(gh, repo, title)
        if found == "error":
            failed_action(out, label, planned, "could not read the open issues, so nothing was created")
            return False
        if found and not is_replay(found[2], label, planned):
            # Another run's issue with this title: it gets this run's link too.
            planned.update(action="comment", issue=found[0], issue_url=found[1])
            action = "comment"
        elif found:
            filed[key] = found[:2]
            out["filed"].append({"run": label, "repo": repo, "issue": found[0], "url": found[1], "title": title,
                                 "existing": True})
            mark_done(planned, issue=found[0], issue_url=found[1], text=f"found {repo}#{found[0]}: {title}")
            return True
    if action == "file":
        text, error = gh_write(gh, ["issue", "create", "-R", repo_slug(repo), "--title", title,
                                    "--body", planned["body"]], f"issue create {repo}", out)
        if text is None:
            failed_action(out, label, planned, error)
            return False
        number = f"(new issue for {label})"
        url = None
        if not out["dry_run"]:
            url = text.strip().splitlines()[-1] if text.strip() else ""
            match = ISSUE_URL.search(url)
            if not match:
                # It may exist: the next pass's title search finds it.
                failed_action(out, label, planned, f"gh printed no issue URL: {clip_text(text, 120)}")
                return False
            number = int(match.group(1))
        filed[key] = (number, url)
        out["filed"].append({"run": label, "repo": repo, "issue": number, "url": url, "title": title})
        mark_done(planned, issue=number, issue_url=url, text=f"filed {repo}#{number}: {title}")
        return True
    if action == "attach":
        if key not in filed:
            failed_action(out, label, planned, f"the issue planned for run {planned.get('attach_to')} wasn't filed")
            return False
        number, url = filed[key]
    else:
        number, url = planned.get("issue"), planned.get("issue_url")
    if not is_count(number, 1) and not out["dry_run"]:
        failed_action(out, label, planned, "the plan names no issue")
        return False
    text, error = gh_write(gh, ["issue", "comment", str(number), "-R", repo_slug(repo), "--body", planned["body"]],
                           f"issue comment {repo}#{number}", out)
    if text is None:
        failed_action(out, label, planned, error)
        return False
    if planned.get("key"):
        filed.setdefault(key, (number, url))
    out["commented"].append({"run": label, "repo": repo, "issue": number})
    mark_done(planned, issue=number, issue_url=url, text=f"commented on {repo}#{number} with run {label}")
    return True


def fresh_production(gh, repo, sha):
    """The repo's production record as it is now, for one rerun's range gate.
    Compares only when the SHA isn't main's head."""
    data = gh.graphql(f'query {{ repo_{repo}: repository(owner: "{OWNER}", name: "{REPO_NAMES[repo]}") {{ '
                      f'main: ref(qualifiedName: "refs/heads/main") {{ target {{ oid }} }} {DEPLOYMENTS_QUERY} }} }}',
                      f"production {repo}", ("failures",), narrow=False)
    block = data.get(f"repo_{repo}") if isinstance(data.get(f"repo_{repo}"), dict) else {}
    main = block.get("main") if isinstance(block.get("main"), dict) else {}
    target = main.get("target") if isinstance(main.get("target"), dict) else {}
    deployments = block.get("deployments") if isinstance(block.get("deployments"), dict) else {}
    record = dict(resolve_production(deployments.get("nodes")), main_sha=target.get("oid"), compare=None)
    if record["prod_sha"] and record["main_sha"] and sha != record["main_sha"] != record["prod_sha"]:
        compare = gh.rest(f"repos/{repo_slug(repo)}/compare/{record['prod_sha']}...{record['main_sha']}",
                          f"compare {repo}", ("failures",))
        if compare is not None:
            record["compare"] = summarize_compare(compare, record["main_sha"])
    return record


def rerun_gate_now(gh, entry, run):
    """The gates of plan_rerun, read again from GitHub: the plan may be minutes old."""
    repo = run["repo"]
    red = {"repo": repo, "id": run["id"], "attempt": run["attempt"], "workflow": run["workflow"], "sha": run["sha"],
           "url": entry.get("url"), "parsed": {"tests": entry.get("tests") or []}}
    if repo == COORDINATOR:
        return rerun_gate(gh, red, {}, False, {})
    prod = fresh_production(gh, repo, run["sha"])
    # A failed read can't show the workflow is idle, so it waits.
    return rerun_gate(gh, red, prod, workflow_busy(gh, repo, run["workflow"]) is not False, {})


def act_on_rerun(gh, entry, planned, label, out):
    """One rerun of a run's failed jobs. Never of a workflow outside
    RERUN_WORKFLOWS, whatever the file says: GitHub's answer for the run decides,
    just before the rerun, along with whether it still sits at this red
    attempt. The other gates are read again too: one that now stops the rerun
    replaces the plan, with a wait or a line for the user. True when issued."""
    repo, run_id = entry.get("repo"), entry.get("run_id")
    if RERUN_WORKFLOWS.get(repo) != entry.get("workflow") or entry.get("attempt") != 1:
        failed_action(out, label, planned, f"refusing to rerun {entry.get('workflow')} attempt {entry.get('attempt')}")
        return False
    if not out["dry_run"]:
        raw = gh.rest(f"repos/{repo_slug(repo)}/actions/runs/{run_id}", f"run {repo} {run_id}", ("failures",))
        run = normalize_run(raw, repo) if raw is not None else None
        if run is None:
            failed_action(out, label, planned, "could not read the run")
            return False
        if RERUN_WORKFLOWS.get(repo) != run["workflow"]:
            failed_action(out, label, planned, f"refusing to rerun {run['workflow']}")
            return False
        if run["attempt"] != 1 or run["status"] != "completed" or run["conclusion"] not in RED_CONCLUSIONS:
            failed_action(out, label, planned, f"the run moved on: attempt {run['attempt']}, {run['status']}")
            return False
        stopped = rerun_gate_now(gh, entry, run)
        if stopped:
            planned.clear()
            planned.update(stopped[0])
            return False
    _, error = gh_write(gh, ["run", "rerun", str(run_id), "--failed", "-R", repo_slug(repo)],
                        f"run rerun {repo} {run_id}", out)
    if error is not None:
        failed_action(out, label, planned, error)
        return False
    out["rerun"].append({"run": label, "repo": repo, "run_id": run_id, "workflow": entry.get("workflow")})
    mark_done(planned)
    return True


def list_for_captain(planned, entry, out):
    """What only the captain can do: a message to send, or a line for the user. Returns the
    outbox message it comes to ({"session", "item", "text"}, session None for the owner), or
    None for a wait. The caller records it with the event that marks it done (act_on_run), so
    under the controller the outbox row and the record commit together."""
    action = planned["action"]
    if action == "message":
        out["messages"].append({"session": planned.get("session"), "text": planned.get("message"),
                                "item": planned.get("item"), "run": entry.get("url")})
        message = {"session": planned.get("session") or None, "item": planned.get("item"),
                   "text": str(planned.get("message"))}
    elif action == "wait":
        out["waiting"].append({"text": planned.get("text"), "run": entry.get("url")})
        return None  # planned again next pass
    else:
        text = re.sub(r"^would (tell|show) the user: ", "", str(planned.get("text")))
        out["tell_user"].append({"text": text, "run": entry.get("url")})
        message = {"session": None, "item": None, "text": text + (f" ({entry['url']})" if entry.get("url") else "")}
    mark_done(planned)
    return message


def same_action(planned, recorded):
    return all(planned.get(key) == recorded.get(key) for key in ("title", "session", "why")) and (
        planned.get("title") is not None or planned.get("action") == recorded.get("action"))


def stale_notice_plan(previous, observed):
    """Don't apply plan text from facts that discard evidence already kept for this attempt."""
    return (previous.get("revision", 0) > observed.get("revision", 0)
            or previous.get("attempt", 0) > observed.get("attempt", 0)
            or previous.get("peer", []) > observed.get("peer", [])
            or (previous.get("headed") != observed.get("headed")
                and previous.get("headed_at", 0) > observed.get("headed_at", 0)))


def merge_notice_state(previous, observed):
    """Keep known evidence on replay. Independent facts can also use the same revision for different new results."""
    if not previous or not observed:
        return observed or previous
    merged = dict(observed, attempt=max(previous["attempt"], observed["attempt"]))
    if previous.get("peer", []) > observed.get("peer", []):
        merged["peer"] = previous["peer"]
    if "headed" in previous and previous.get("headed_at", 0) >= observed.get("headed_at", 0):
        merged["headed"] = previous["headed"]
        if "headed_at" in previous:
            merged["headed_at"] = previous["headed_at"]
    if previous["revision"] == observed["revision"] and (
            merged["attempt"] > previous["attempt"] or merged.get("peer", []) > previous.get("peer", [])
            or (previous.get("headed") is False and merged.get("headed") is True)):
        merged["revision"] += 1
    return merged


def act_on_run(gh, entry, body, prior, announced, reruns, filed, out):
    """Carry out one run's undone actions, recording after each one. A failure
    leaves the run incomplete, so the next pass retries it, and the caller goes
    on with the other runs."""
    repo, run_id, attempt = entry.get("repo"), entry.get("run_id"), entry.get("attempt")
    label = entry.get("url") or f"{repo} run {run_id}"
    prior_notice = (prior or {}).get("notice") or {}
    notice = (body or {}).get("notice") or prior_notice
    if stale_notice_plan(prior_notice, notice):
        return  # replay of a facts file superseded by new run evidence
    notice = merge_notice_state(prior_notice, notice)
    revision = notice.get("revision", 0)
    planned = [dict(p) for p in entry.get("planned") or [] if isinstance(p, dict)]
    done_before = [p for p in (prior or {}).get("planned") or [] if isinstance(p, dict) and p.get("done")]
    notified = set(announced)

    def notice_done(plan):
        if plan["action"] not in OWNER_FAILURE_ACTIONS:
            return False
        if plan.get("notice_revision", 0) != revision:
            plan.pop("done", None)
        plan["notice_revision"] = revision
        if owner_notice_keys(revision, plan)[-1] in notified:
            mark_done(plan)
            return True
        return False

    for p in planned:
        if p.get("action") in OWNER_FAILURE_ACTIONS:
            notice_done(p)
            continue
        # The same facts file acted on twice, or a pass that stopped part way.
        match = next((q for q in done_before if same_action(p, q)), None)
        if match and not p.get("done"):
            p.update({k: match[k] for k in ("action", "issue", "issue_url", "done", "text") if k in match})
            if p.get("issue") and p.get("key"):
                filed.setdefault((p.get("repo"), p["key"]), (p["issue"], p.get("issue_url")))

    written = []
    queued = []  # messages whose actions are marked done, for the next record to carry

    def record(extra=()):
        undone = any(not p.get("done") and p.get("action") != "wait" for p in planned)
        event = dict(body or prior or {}, event="seen-run", repo=repo, run_id=run_id, attempt=attempt,
                     planned=[recorded_plan(p) for p in planned], action_key=action_key(planned))
        if notice:
            event["notice"] = notice
        event.pop("incomplete", None)
        if undone:
            event["incomplete"] = True
        if out["dry_run"] or (not extra and not queued and written and written[-1] == event):
            return
        # The messages go with the record that marks them done: one transaction under the
        # controller, so a crash can neither lose a message nor send it twice.
        record_bodies([event, *extra], "act", messages=list(queued))
        queued.clear()
        out["recorded"] += 1 + len(extra)
        written.append(event)

    # Written first: it holds the failing tests and excerpt a rerun overwrites.
    record()
    for p in planned:
        if p.get("done"):
            continue
        action = p.get("action")
        if action in ("file", "comment", "attach"):
            if act_on_issue(gh, p, label, filed, out):
                record()
        elif action == "rerun":
            if (repo, run_id) in reruns:
                mark_done(p)
                record()
            elif act_on_rerun(gh, entry, p, label, out):
                reruns.add((repo, run_id))
                record([{"event": "rerun", "repo": repo, "run_id": run_id, "attempt": attempt,
                         "workflow": entry.get("workflow"), "sha": entry.get("sha")}])
        elif action not in CAPTAIN_ACTIONS:
            failed_action(out, label, p, "unknown action")
        if p.get("action") in CAPTAIN_ACTIONS and not notice_done(p):
            message = list_for_captain(p, entry, out)
            if message is not None and message["text"]:
                queued.append(message)
                if p["action"] in OWNER_FAILURE_ACTIONS:
                    notified.update(owner_notice_keys(revision, p))
    record()


def record_or_report(bodies, label, out):
    """Bookkeeping after actions ran: a problem here must not lose the output."""
    if not bodies or out["dry_run"]:
        return
    try:
        record_bodies(bodies, "act")
        out["recorded"] += len(bodies)
    except (OSError, UsageError) as error:
        out["failed"].append({"run": label, "action": "record", "error": clip_text(str(error), 300)})


def act_on_failures(gh, failures, trains, out):
    runs = failures.get("runs") if isinstance(failures.get("runs"), list) else []
    bodies = failures.get("to_record") if isinstance(failures.get("to_record"), list) else []
    if any(not isinstance(b, dict) or b.get("event") not in ("seen-run", "cursor") for b in bodies):
        raise UsageError("failures.to_record must list seen-run and cursor events")
    for body in bodies:
        if body["event"] == "seen-run" and "notice" in body:
            problem = notice_state_problem(body["notice"])
            if problem:
                raise UsageError(problem)
    # Facts saved before a repo moved off the train (#1591) may still list it.
    runs, bodies = ([entry for entry in entries if not (isinstance(entry, dict) and moved(entry.get("repo")))]
                    for entries in (runs, bodies))
    _, seen = failure_bookkeeping(trains)
    notices = failure_notices(trains)
    reruns = rerun_events(trains)
    by_run = {(b.get("repo"), b.get("run_id"), b.get("attempt")): b for b in bodies if b["event"] == "seen-run"}
    filed = {}
    acted = set()
    # Oldest first, as they were planned, so an attach finds its issue.
    for entry in sorted((e for e in runs if isinstance(e, dict)),
                        key=lambda e: (str(e.get("created_at") or ""), e.get("run_id") or 0, e.get("attempt") or 0)):
        key = (entry.get("repo"), entry.get("run_id"), entry.get("attempt"))
        if not entry.get("new"):
            continue
        acted.add(key)
        try:
            act_on_run(gh, entry, by_run.get(key), seen.get(key), notices.get(key, {}), reruns, filed, out)
        except (OSError, UsageError, ValueError, TypeError, KeyError) as error:
            out["failed"].append({"run": entry.get("url"), "action": "record", "error": clip_text(repr(error), 300)})
    # What isn't acted on is only bookkeeping: a plan whose lookups completed, and the cursor.
    rest = []
    for body in bodies:
        key = (body.get("repo"), body.get("run_id"), body.get("attempt"))
        prior = seen.get(key)
        if body["event"] == "seen-run":
            if key in acted:
                continue
            if prior:
                old_notice = prior.get("notice") or {}
                observed = body.get("notice") or old_notice
                if stale_notice_plan(old_notice, observed):
                    continue
                if observed:
                    notice = merge_notice_state(old_notice, observed)
                    body = dict(body, notice=notice)
                    if notice["revision"] > observed["revision"] and any(
                            plan.get("action") in OWNER_FAILURE_ACTIONS for plan in body.get("planned") or []
                            if isinstance(plan, dict)):
                        body["incomplete"] = True  # the next fresh plan sends the new notice
                if all(prior.get(field) == body.get(field) for field in
                       ("classification", "action_key", "lookups_complete", "notice")):
                    continue
        rest.append(body)
    record_or_report(rest, "bookkeeping", out)


def act_on_deploy_time(gh, section, trains, out):
    """File or comment on a deploy-time alarm, then record that repo's state.
    A failed write records nothing, so the next pass plans it again."""
    recorded = {event["repo"]: event for event in trains if event["event"] == "deploy-time"}
    for repo in SERVICE_REPOS:
        entry = section.get(repo)
        body = entry.get("to_record") if isinstance(entry, dict) else None
        if body is None or moved(repo):
            continue
        if not isinstance(body, dict) or body.get("event") != "deploy-time" or body.get("repo") != repo:
            out["failed"].append({"run": f"{repo} deploy time", "action": "record",
                                  "error": f"to_record isn't a deploy-time event for {repo}"})
            continue
        prior = recorded.get(repo)
        if prior and all(prior.get(field) == body.get(field) for field in ("prod_sha", "deployment_id")):
            continue  # this file was acted on already
        planned = [dict(p) for p in entry.get("planned") or [] if isinstance(p, dict)]
        complete = True
        for p in planned:
            if p.get("action") in ("file", "comment"):
                complete = act_on_issue(gh, p, f"{repo} deploy time", {}, out) and complete
        if complete:
            record_or_report([dict(body, planned=[recorded_plan(p) for p in planned])], f"{repo} deploy time", out)


def new_out(dry_run):
    return {"dry_run": dry_run, "filed": [], "commented": [], "rerun": [], "messages": [], "tell_user": [],
            "waiting": [], "failed": [], "commands": [], "recorded": 0, "github_calls": 0}


def act_on_facts(gh, facts, dry_run=False):
    """Carry out the failure and deploy-time plans of one facts object: `train act`'s work,
    for the command and for the controller's loop (Loop.act). Returns its out. The ledger it
    reads and records to is the controller's store (the event source and sink), and every
    GitHub write goes through proc, so the controller's dry run refuses it."""
    out = new_out(dry_run)
    _, trains = read_train_events()
    if isinstance(facts.get("failures"), dict):
        act_on_failures(gh, facts["failures"], trains, out)
    if isinstance(facts.get("deploy_time"), dict):
        act_on_deploy_time(gh, facts["deploy_time"], trains, out)
    out["github_calls"] = gh.calls
    return out


def cmd_act(args):
    """Carry out a facts file's plans. Prints JSON; failed actions are listed
    and retried next pass, so they don't change the exit code."""
    gh = GitHub()
    try:
        facts = load_facts_file(args.file, "act")
        age = age_seconds(facts.get("as_of"), datetime.now(timezone.utc))
        if age is None or age > ACT_MAX_AGE_SECONDS:
            raise UsageError(f"{args.file} is not a facts file from the last {ACT_MAX_AGE_SECONDS // 60} minutes")
        out = act_on_facts(gh, facts, args.dry_run)
    except UsageError as error:
        print(f"train act: {error}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0
