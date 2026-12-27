"""`train rerun`: redeploy the repo a failed wave stopped on, at the commit that failed (maestro#83).

One narrow write, for the owner by hand and for Maestro unasked (`maestro rerun`): drop the failed
wave that holds the train and request a deploy of that one repo, carrying the commit, in one
transaction. It goes to the release controller as its `rerun` op and is checked there, under the
controller's lock: the wave is the active one and failed in that repo, its pin there is the commit,
main hasn't moved off it, and the owner's limit allows another rerun. The requested wave carries the
commit (the merge start's `shas`), and its pin drops the wave rather than pin anything else
(pin.drop_moved_rerun), so the deploy ships exactly the commit that failed.

The limit (the owner's option A, maestro#83) is per repo and commit, counted from the ledger: the
first rerun for any failure, a second only when `train why` says every failure in the failed run is a
known flake, and after that the owner's. rerun_count is the one place it's counted.

A local deploy (#817: the project's deploy_workflow is None, as deploy-live) names no GitHub run. --run then names the
failed deploy by the train's own deploy event id, event:N (ledger.failed_deploy_event), which the wave-stopped notice
and the page show; any failed deploy may be named so. A local deploy's reruns have no limit (the owner, q8): there is no
run for train why to judge.
"""

import json
import re
import sys
import types

from .common import OWNER, PROJECT, REPO_NAMES, SERVICE_REPOS, moved, short_sha, UsageError
from .ledger import RERUN_BY, failed_deploy_event, fold, read_train_events
from .trainstate import active_train, deploy_phase, wave_state
from .why import WHY_RUN_URL, why_target, why_verdict
from .client import UNKNOWN_EXIT, UNREACHABLE_EXIT, ControllerUnreachable, OutcomeUnknown, call, controller_socket

# A prefix the failed wave's pin for the repo must start with: the owner's notices show 7.
RERUN_SHA = re.compile(r"[0-9a-f]{7,40}")
RERUN_FIELDS = ("wave", "repo", "sha", "run", "reason", "by", "dry_run")
RERUN_REASON_MAX = 300
# The GitHub reads (the request's facts, and `train why` on a second rerun) run in the controller
# before it answers, so the client waits longer than a note's 30 s. bin/maestro waits longer still.
RERUN_CALL_TIMEOUT = 600
# How often the op reads GitHub again when an event lands meanwhile, before it refuses.
RERUN_TRIES = 3
# #817: a failed deploy named by the train's own deploy event id, as the failure notice and the page show it.
RERUN_EVENT = re.compile(r"event:[1-9][0-9]{0,18}")


def local_deploys():
    """Whether this project deploys on the machine (deploy-live): no workflow dispatches its deploy, so a failed one names
    no GitHub run, and its reruns have no limit (the owner, #817 q8)."""
    return PROJECT.config.get("deploy_workflow") is None


def rerun_count(trains, repo, sha):
    """How many times repo was rerun at sha already: the count the owner's limit reads, and the one
    place it's counted. Only `train rerun`'s abandons count, never the controller's own in-wave
    flake retry. To count that retry too, also count `deploy` events with phase `retry` for the
    same repo and sha: add `or (event.get("event") == "deploy" and event.get("phase") == "retry" and
    event.get("repo") == repo and event.get("sha") == sha)` to the condition below."""
    return sum(1 for event in trains
               if event.get("event") == "abandon" and isinstance(event.get("rerun"), dict)
               and event["rerun"].get("repo") == repo and event["rerun"].get("sha") == sha)


def rerun_allowance(count, repo, sha):
    """What the owner's limit allows after count earlier reruns of repo at sha: "any" failure,
    only an all-known-flake one ("flake"), or UsageError: the next one is his."""
    if count == 0:
        return "any"
    if count == 1:
        return "flake"
    raise UsageError(f"{repo}'s {short_sha(sha)} was rerun twice; the next one is the owner's")


def rerun_request(fields):
    """The op's fields, checked: a SimpleNamespace, or UsageError."""
    if not isinstance(fields, dict):
        raise UsageError("a rerun needs its fields")
    unknown = sorted(set(fields) - set(RERUN_FIELDS))
    if unknown:
        raise UsageError(f"a rerun has no field {unknown[0]!r}")
    wave = fields.get("wave")
    if not isinstance(wave, int) or isinstance(wave, bool) or wave < 1:
        raise UsageError("--wave must be a positive wave number")
    repo = fields.get("repo")
    if repo not in SERVICE_REPOS:
        raise UsageError(f"--repo must be a service repo: {', '.join(SERVICE_REPOS)}")
    if moved(repo):
        raise UsageError(f"{repo} releases with its own command, not the train")
    sha = fields.get("sha")
    if not isinstance(sha, str) or not RERUN_SHA.fullmatch(sha):
        raise UsageError("--sha must be the commit that failed: 7 to 40 lowercase hex")
    run = fields.get("run")
    if not isinstance(run, str) or not run.strip():
        raise UsageError("--run must name the failed run: its URL or id")
    reason = fields.get("reason")
    if reason is not None:
        if not isinstance(reason, str):
            raise UsageError("--reason must be text")
        reason = reason.strip() or None
        if reason and (len(reason) > RERUN_REASON_MAX or any(ord(char) < 32 for char in reason)):
            raise UsageError(f"--reason must be one line of at most {RERUN_REASON_MAX} characters")
    by = fields.get("by") or "owner"
    if by not in RERUN_BY:
        raise UsageError(f"--by must be one of {', '.join(RERUN_BY)}")
    dry_run = fields.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise UsageError("dry_run must be true or false")
    if RERUN_EVENT.fullmatch(run.strip()):
        run_id = None  # the failed deploy's event id, checked against the ledger in plan_rerun
    elif run.strip().startswith("event:"):
        raise UsageError(f"--run: bad run {run.strip()!r}: a failed deploy's id is event:N, as its notice names it")
    else:
        try:
            _, run_id, _ = why_target(types.SimpleNamespace(repo=repo, run=run.strip(), attempt=None))
        except UsageError as error:
            raise UsageError(f"--run: {error}") from None
    return types.SimpleNamespace(wave=wave, repo=repo, sha=sha, run=run.strip(), run_id=run_id, reason=reason, by=by,
                                 dry_run=dry_run)


def failed_run_id(run_url):
    """The run id a failed deploy's run_url names, or None."""
    match = WHY_RUN_URL.fullmatch(run_url) if isinstance(run_url, str) else None
    return match.group(3) if match else None


def plan_rerun(req):
    """The ledger's checks, run under the controller's lock: a dict of what the rerun is, or
    UsageError naming why it's refused. Reads no GitHub."""
    events, trains = read_train_events()
    items, aliases = fold(events)
    active = active_train(items, aliases, trains, {})
    if active is None or active["wave"] != req.wave:
        holding = f"wave {active['wave']} holds it" if active else "no wave holds it"
        raise UsageError(f"wave {req.wave} isn't the active wave ({holding}), so there is no failed deploy of it to "
                         "rerun")
    if active["status"] != "failed":
        raise UsageError(f"wave {req.wave} hasn't failed: it is {active['status']}. Only a failed wave is rerun")
    if active.get("failed_repo") != req.repo:
        raise UsageError(f"wave {req.wave} failed in {active.get('failed_repo')}, not {req.repo}")
    state = wave_state(trains)
    failed = deploy_phase(state, "failed")
    pinned = ((state["pin"] or {}).get("pins") or {}).get(req.repo)
    if not pinned or not pinned.startswith(req.sha) or failed.get("sha") != pinned:
        raise UsageError(f"wave {req.wave}'s pin for {req.repo} is {short_sha(pinned) if pinned else 'nothing'}, not "
                         f"{short_sha(req.sha)}")
    event = failed_deploy_event(req.wave, req.repo)
    if req.run_id is None:
        if req.run != event:
            raise UsageError(f"wave {req.wave}'s failed deploy is {event or 'not named by an event id here'}, and --run "
                             "must name it")
    elif failed.get("run_url") and failed_run_id(failed["run_url"]) != req.run_id:
        raise UsageError(f"wave {req.wave}'s failed deploy names run {failed['run_url']}, and --run must be that run")
    local = local_deploys() and not failed.get("run_url")
    if local and req.run_id is not None:
        raise UsageError(f"wave {req.wave}'s deploy is local and names no run: --run is its failed deploy, "
                         f"{event or 'not named by an event id here'}")
    count = rerun_count(trains, req.repo, pinned)
    needs = "any" if local else rerun_allowance(count, req.repo, pinned)
    if needs == "flake" and not failed.get("run_url"):
        raise UsageError(f"{req.repo}'s {short_sha(pinned)} was rerun once already, and wave {req.wave}'s failed deploy "
                         "names no run for train why to judge, so the next one is the owner's")
    finished = {event.get("repo") for event in state["deploys"]
                if event.get("phase") == "finished" and event.get("sha") == state["pin"]["pins"].get(event.get("repo"))}
    left = [repo for repo in state["pin"]["pins"] if repo != req.repo and repo not in finished]
    run = failed.get("run_url") or (req.run if req.run_id is None else
                                     f"https://github.com/{OWNER}/{REPO_NAMES[req.repo]}/actions/runs/{req.run_id}")
    what = f"rerun {req.repo} at {short_sha(pinned)} after wave {req.wave}'s failed deploy ({run})"
    return {"wave": req.wave, "repo": req.repo, "sha": pinned, "run": run, "count": count, "needs": needs, "local": local,
            "live_update": bool(state["started"].get("live_update")),
            "left": left, "reason": f"{what}: {req.reason}" if req.reason else what}


def judge_flake(plan, cache, save=None):
    """None when `train why` says every failure in the failed run is a known flake, else UsageError:
    a second rerun needs that. cache keeps the verdict across the op's tries. save keeps what train why read
    (why.why_verdict), or None on a dry run."""
    if plan["run"] not in cache:
        lines = []
        try:
            code = why_verdict(plan["repo"], plan["run"], emit=lines.append, save=save)
        except UsageError as error:
            code, lines = 2, [f"refused: {error}"]
        cache[plan["run"]] = (code, lines)
    code, lines = cache[plan["run"]]
    if code == 0:
        return None
    said = next((line for line in reversed(lines) if line.startswith(("verdict:", "no verdict:", "refused:"))),
                lines[-1] if lines else f"exit {code}")
    raise UsageError(f"{plan['repo']}'s {short_sha(plan['sha'])} was rerun once already, and a second needs train why to "
                     f"find a known flake for every failure in {plan['run']}. It said {said}, so the next one is "
                     "the owner's")


def rerun_line(plan, out, dry_run):
    """The one line the owner reads."""
    nth = plan["count"] + 1
    verb = "Would rerun" if dry_run else "Reran"
    line = (f"{verb} {plan['repo']} at {short_sha(plan['sha'])} (rerun {nth}{'' if plan.get('local') else ' of 2'}): "
            f"{'would drop' if dry_run else 'dropped'} wave {plan['wave']} and "
            f"{'would request' if dry_run else 'requested'} wave 1, {plan['repo']} at {short_sha(plan['sha'])} only, "
            f"after {plan['run']}.")
    if plan["needs"] == "flake":
        line += " train why found a known flake for every failure."
    members = out["members"].get(plan["repo"]) or []
    if members:
        line += f" It ships {', '.join(members)}."
    if plan["left"]:
        line += (f" Not in it: {', '.join(plan['left'])}, which never deployed in wave {plan['wave']}; Request deploy "
                 "ships them.")
    return line


def cmd_rerun(args):
    """train rerun: the controller's rerun op, asked over its socket. With the switch off there is
    no controller to check it under, so it refuses."""
    try:
        sock = controller_socket()
    except ControllerUnreachable as error:
        print(f"train rerun: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    if sock is None:
        print("train rerun: a rerun goes through the release train controller, and its switch is off. Nothing was "
              "recorded.", file=sys.stderr)
        return 2
    fields = {"wave": args.wave, "repo": args.repo, "sha": args.sha, "run": args.run, "reason": args.reason,
              "by": args.by, "dry_run": args.dry_run}
    try:
        reply = call(sock, {"op": "rerun", "fields": fields}, timeout=RERUN_CALL_TIMEOUT)
    except ControllerUnreachable as error:
        print(f"train rerun: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    except OutcomeUnknown as error:
        print(f"train rerun: {error}", file=sys.stderr)
        return UNKNOWN_EXIT
    if not reply["ok"]:
        print(f"train rerun: {reply.get('error')}", file=sys.stderr)
        return reply.get("exit") if isinstance(reply.get("exit"), int) else 2
    print(json.dumps({key: value for key, value in reply.items() if key != "ok"}, indent=2, ensure_ascii=False))
    return 0
