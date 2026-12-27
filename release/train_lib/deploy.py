"""The deploy: running the project's deploy, as its hook plans it, for a pinned wave, and reading what came
back.

The hook reads its own deploy log (verdict) and settles a run nobody saw end (recover). What
only GitHub can say is read here, generically: whether production holds the pin, a run's
state, a failed run's logs and whether a known flake explains them (judge_run).
"""

import argparse
import itertools
import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from . import plans, proc
from .board import stacked_bases
from .common import (
    DEPLOY_ORDER, OWNER, HOOK, PROJECT, REPO_NAMES, REPOS_DISAGREE, RESUMABLE_REPOS, HookRefused, facts_snapshot_path, state_dir,
    now_utc, parse_ts, read_json_object, short_sha, take_lock, UsageError,
)
from .ledger import (failed_deploy_event, append_event, append_events, fold, is_count, read_train_events)
from .classify import failure_text
from .live_checkout import checkout_holds, local_checkout, on_origin_main
from .rerun import local_deploys
from .failures import failed_jobs, read_red_logs, safe_line
from .github import DEPLOYMENTS_QUERY, SKIPPED_DEPLOY_STATES, GitHub, resolve_production, resumable_record
from .trainstate import (
    WaveGone, current_hold, member_unfinished, pin_deploy_now, pin_override, wave_fence, wave_state,
)
from .captain import build_train_event
from .merge import SCRIPT, captain_item_event, list_message, outbox_message, owner_notice, read_pr
from .pin import (
    BATCH_WAIT_MINUTES, batch_pending, chain_facts, hhmm_utc, iso_utc, join_excluded, read_wave, refuse_settled_wave, utc_now,
    wave_members, without_held,
)
from .waves import repo_of


# --- The deploy ------------------------------------------------------------------

# A failed run whose failure text matches this is a hold, not a failure: it refused before it
# touched anything, and running again later is the cure (the hook's run_hold_pattern).
RUN_HOLD = re.compile(PROJECT.config["run_hold_pattern"]) if PROJECT.config["run_hold_pattern"] else None
# The workflow a deploy dispatches, whose runs a deploy gone unseen is matched against.
DEPLOY_WORKFLOW = PROJECT.config["deploy_workflow"]
EXCERPT_FOR_REASON = 3
# How much of a deploy's log the hook reads for its verdict: the end, where a script says why.
VERDICT_LOG_MAX = 256 * 1024
RUN_POLL_SECONDS = 60
_LOG_SEQ = itertools.count(1)
_LOG_SIDECARS = ("", ".claim", ".receipt", ".exit")


def run_link(repo, run_id):
    return f"https://github.com/{OWNER}/{REPO_NAMES[repo]}/actions/runs/{run_id}"


def read_production(gh, repo, strict=False):
    """resolve_production for one repo now, or None if it can't be read. strict, for the decision to start a deploy:
    a reply with errors is unread too, since its data may be partial (a field error leaves a record's latestStatus
    null, which would read as no status, #837 review). Not after a deploy: there a partial reply whose intact fields
    say production didn't take the SHA must still stop the wave, never read as unconfirmed success (review round 4)."""
    query = (f'query {{ repository(owner: "{OWNER}", name: "{REPO_NAMES[repo]}") {{ {DEPLOYMENTS_QUERY} }} }}')
    errors = len(gh.errors)
    data = gh.graphql(query, f"production {repo}", ("repo", repo))
    if strict and len(gh.errors) > errors:
        return None
    block = data.get("repository") if isinstance(data.get("repository"), dict) else None
    deployments = block.get("deployments") if block else None
    if not isinstance(deployments, dict) or not isinstance(deployments.get("nodes"), list):
        return None
    return {**resolve_production(deployments["nodes"]), "nodes": deployments["nodes"]}


def record_state(prod, sha):
    """The newest Deployment record for this SHA and its state, lower case, or
    (None, None). "none" is a record with no status yet, which counts as unfinished."""
    for node in prod["nodes"]:
        if isinstance(node, dict) and node.get("commitOid") == sha:
            status = node.get("latestStatus")
            state = status.get("state") if isinstance(status, dict) else None
            return node, state.lower() if isinstance(state, str) else "none"
    return None, None


def compare_status(gh, repo, base, head):
    data = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/compare/{base}...{head}?per_page=1",
                   f"compare {repo} {short_sha(base)}...{short_sha(head)}", ("repo", repo))
    return data.get("status") if isinstance(data, dict) else None


def production_status(gh, repo, sha, prod):
    """Production relative to the pin, or None if unreadable."""
    if prod is None or not prod.get("prod_sha"):
        return None
    if prod["prod_sha"] == sha:
        return "identical"
    return compare_status(gh, repo, sha, prod["prod_sha"])


def production_holds(gh, repo, sha, prod):
    """Does production already carry sha? True, False, or None for can't tell."""
    status = production_status(gh, repo, sha, prod)
    if status in ("ahead", "identical"):
        return True
    return False if status else None


def clean_pins(state, number):
    """(pins, members) of the wave's current pin, when it is clean. The owner's approval of
    each item was the go, so nothing else is asked for. Raises UsageError."""
    refuse_settled_wave(state, number)
    if not state["finished"]:
        raise UsageError(f"wave {number} is still merging: run train merge to the end, then train pin")
    pin = state["pin"]
    if pin is None:
        raise UsageError(f"wave {number} has no pinned SHAs: run train pin first")
    if not pin["clean"] or not pin["pins"]:
        raise UsageError(f"wave {number}'s pin is not clean, so it won't deploy: "
                         + "; ".join(pin.get("problems") or ["nothing was pinned"]))
    return pin["pins"], pin.get("members") or {}


class DeployRun:
    """One run of `train deploy`: what's approved, what has happened, and the report."""

    def __init__(self, gh, number, pins, members, state, out, facts=None):
        self.gh = gh
        self.wave = number
        self.pins = pins
        self.members = members
        self.out = out
        self.facts = facts
        self.dry_run = out["dry_run"]
        # The owner's requested deploy has no worktrees, and a repo of it may have nothing of the
        # owner's at all: the hook's deploy is planned with the pin alone.
        self.requested = bool(state["started"].get("requested"))
        # Per repo: a PR of another repo that joined during a window hold (#1479) deploys as in any wave.
        self.requested_repos = set(state["started"].get("repos") or ()) if self.requested else set()
        self.live_update = bool(state["started"].get("live_update"))
        # The wave's own train events are written only while it is still this wave (#213): read_wave's instance.
        self.fence = wave_fence(number, state["instance"]) if "instance" in state else None
        self.trains = read_train_events()[1]
        self.override = pin_override(state)
        # A wave may wait for joins only until a repo starts: after that nothing can join it.
        self.started_any = bool(state["deploys"])
        self.deploy_now = pin_deploy_now(state)
        self.merged_at = parse_ts(state["merged_at"])
        # The join wait the wave's first start stored (#1333): a wave from before waits the old 30.
        self.join_wait = BATCH_WAIT_MINUTES if state.get("join_wait") is None else state["join_wait"]
        self.wave_items = list(state["started"].get("items", []))
        self.finished = {event["repo"] for event in state["deploys"]
                         if event["phase"] == "finished" and event["sha"] == pins.get(event["repo"])}
        self.prior_finished_pins = {
            event["repo"]: event["sha"]
            for event in state["deploys"]
            if event.get("phase") == "finished" and event.get("repo") and event.get("sha")
        }
        # Scoped to the pinned SHA, so a second SHA for the same repo in a window-held wave gets its own retry.
        # A launch can be interrupted or held at dispatch. Keep the run until the pin settles.
        self.retried = set()
        self.release_runs = {}
        for event in state["deploys"]:
            repo = event.get("repo")
            if repo and event.get("sha") == pins.get(repo):
                if event["phase"] == "retry":
                    self.retried.add(repo)
                    if "release_run_id" in event:
                        self.release_runs[repo] = event["release_run_id"]
                elif event["phase"] in ("finished", "failed"):
                    self.release_runs.pop(repo, None)
        self.held_until = {}
        for event in state["holds"]:
            repo = event.get("repo")
            if repo and event.get("dispatch") is True and event.get("window") and event.get("sha") == pins.get(repo):
                until = parse_ts(event.get("wait_until"))
                if until is not None:
                    self.held_until[repo] = (event.get("reason") or "held", until, event.get("window"))
        self.window_held = []
        # When this wave first started each repo. A failed record since then is this wave's.
        self.first_started = {}
        for event in state["deploys"]:
            if event["phase"] == "started":
                self.first_started.setdefault(event["repo"], event["ts"])
        # A run whose end nobody saw, also from the ledger. Until it is settled nothing
        # new may be dispatched for its repo, restart or not.
        self.lost = {}
        for event in state["deploys"]:
            if event["phase"] == "lost-run":
                self.lost[event["repo"]] = event["run_id"]
            elif event.get("repo") in self.lost:
                del self.lost[event["repo"]]

    def record(self, phase, repo=None, messages=None, **fields):
        append_events([build_train_event("deploy", wave=self.wave, phase=phase, repo=repo,
                                         sha=self.pins.get(repo) if repo else None, **fields)], check=self.fence, messages=messages)
        self.out["recorded"] += 1
        self.started_any = True

    def confirmed_stacked(self, items, aliases, excluded):
        """Stacked PRs from cached/saved facts, confirmed live against GitHub for any
        candidate that would otherwise hold this wave (#1204). A read failure keeps the PR in
        the batch rather than skipping one that may have been retargeted to main."""
        facts = self.facts if self.facts is not None else read_json_object(facts_snapshot_path())
        cached = stacked_bases(facts)
        if not cached:
            return {}
        if self.gh is None:
            # Dry-run simulation (no GitHub client): trust the freshly fetched in-memory facts.
            return cached if self.facts is not None else {}
        cached = {aliases.get(key, key): base for key, base in cached.items()}
        candidates = batch_pending(items, aliases, self.wave_items, set(self.pins), excluded)
        confirmed = {}
        for entry in candidates:
            key = entry["item"]
            if key not in cached or "#" not in key:
                continue
            pr = read_pr(self.gh, key, "state,baseRefName")
            if isinstance(pr, dict) and pr.get("state") == "OPEN":
                base = pr.get("baseRefName")
                if isinstance(base, str) and base and base != "main":
                    confirmed[key] = base
        return confirmed

    def batch_hold(self):
        """{"until", "waiting_on"} while this wave waits for work that can still join it,
        or None. Until its cap, and only before any repo starts. ws never deploys, so its
        items are never waited for. The owner's requested deploy never waits: they asked for
        it now, and it takes no joins."""
        if self.requested or self.started_any or self.merged_at is None or self.deploy_now:
            return None
        cap = self.merged_at + timedelta(minutes=self.join_wait)
        now = utc_now()
        if now >= cap:
            return None
        events, trains = read_train_events()
        items, aliases = fold(events)
        facts = self.facts if self.facts is not None else read_json_object(facts_snapshot_path())
        excluded = join_excluded(items, aliases, trains, self.wave, facts)
        items = without_held(items, aliases, trains, facts)
        # A PR whose check couldn't run (#988), that was approved after a combined check began (#1040), or that
        # targets a non-main branch (#1204) doesn't join this merged wave, so the wave doesn't wait for it either.
        stacked = self.confirmed_stacked(items, aliases, excluded)
        pending = batch_pending(items, aliases, self.wave_items, set(self.pins), excluded, stacked,
                                **chain_facts(facts))
        return {"until": cap, "waiting_on": pending} if pending else None

    def batch_reason(self, batch):
        waits = "; ".join(f"{entry['item']} ({entry['why']})" for entry in batch["waiting_on"])
        return (f"wave {self.wave} waits until {hhmm_utc(batch['until'])}, {self.join_wait} min after it merged, "
                f"for work in its repos that can still join it: {waits}")

    def hold_for(self, repo, held, batch):
        """One hold for the hook's hold (its holds, with a window), for joins, or both.
        When other unfinished repos remain alongside a window-held repo during a batch wait,
        wake at the batch cutoff so those unheld repos deploy before the quiet window ends."""
        reasons, untils = [], []
        if held:
            reasons.append(held["reason"])
            untils.append(held["window"]["until"])
        if batch:
            reasons.append(self.batch_reason(batch))
            untils.append(batch["until"])
        other_remaining = any(name != repo and name not in self.finished for name in self.pins)
        until = batch["until"] if (held and batch and other_remaining) else max(untils)
        return self.hold(repo, "; and ".join(reasons), until, held["label"] if held else None,
                         batch["waiting_on"] if batch else None, announce_changes=True)

    def hold(self, repo, reason, wait_until=None, window=None, waiting_on=None, *, announce_changes=False,
             dispatch=False):
        """Not a failure: nothing is blocked, and running this again carries on. The
        ledger gets a held event, unless it is the one this wave last recorded. Written first: a wave gone meanwhile
        (WaveGone) holds nothing and tells nothing."""
        wait_iso = iso_utc(wait_until) if wait_until else None
        again = f" until {wait_iso}" if wait_iso else ""
        notice = {"text": f"wave {self.wave} held at {repo}{again}: {reason}",
                  "notice_kind": "held_planned" if wait_iso else "held_problem"}
        if not self.dry_run:
            event = build_train_event("deploy", wave=self.wave, phase="held", repo=repo, sha=self.pins.get(repo),
                                      reason=reason, wait_until=wait_iso, window=window,
                                      waiting_on=[entry["item"] for entry in waiting_on] if waiting_on else None,
                                      dispatch=True if dispatch else None)
            last = current_hold(wave_state(read_train_events()[1]))
            if not last or {k: v for k, v in last.items() if k != "ts"} != {k: v for k, v in event.items() if k != "ts"}:
                messages = []
                if announce_changes:
                    # The next check's deadline can move without changing why the wave is waiting.
                    changed = not last or not last.get("wait_until") or any(
                        last.get(key) != event.get(key) for key in ("repo", "reason", "window", "waiting_on"))
                    if changed:
                        messages.append(notice)
                append_events([event], check=self.fence, messages=messages)
                self.out["recorded"] += 1
        self.out["held"] = {"repo": repo, "reason": reason}
        if window:
            self.out["held"]["window"] = window
        if waiting_on:
            self.out["held"]["waiting_on"] = waiting_on
        self.out["wait_until"] = wait_iso
        if self.dry_run or not announce_changes:
            self.out["tell_user"].append(notice)
        return "held"

    def pending_settlement(self, remaining):
        """Repos in remaining that must settle before any other repo launches (controller-only)."""
        return []

    def effective_window(self, repo, hook_hold):
        """Quiet-window hold for repo from hook_hold or a persisted dispatch refusal for this SHA."""
        window = hook_hold if hook_hold.get("window") else None
        if not window and not self.override and repo in self.held_until:
            stored_reason, stored_until, stored_window = self.held_until[repo]
            if stored_until > utc_now():
                return {"reason": stored_reason, "window": {"until": stored_until}, "label": stored_window,
                        "dispatch": True}
        return window

    def not_started(self, repo):
        order = [name for name in DEPLOY_ORDER if name in self.pins]
        return order[order.index(repo) + 1:]

    def records(self):
        events, _ = read_train_events()
        return fold(events)

    def unfinished(self, record, repo):
        """Does this member's ledger record still owe a deployed or blocked event?
        (trainstate.member_unfinished)"""
        return member_unfinished(record, repo in self.requested_repos)

    def running_note(self, repo, sha):
        """What the deployed notice says runs the new code (#109): the supervised run's loop checks it. None here."""
        return None

    def finish(self, repo, deployed_sha, how):
        """deployed events for this repo's wave items, then the repo's own finish. In
        that order: a crash between them is put right by the next run, which finds
        production holding the pin and skips what already reads deployed. The owner's
        deployed notice says what runs the new code (running_note), when that's known; a
        requested deploy, with no item to carry it, has the finish carry it."""
        items, aliases = self.records()
        note = self.running_note(repo, self.pins[repo])
        said = False
        for key in self.members.get(repo, []):
            record = items.get(aliases.get(key, key)) or {}
            if not self.unfinished(record, repo):
                continue
            text = f"deployed {key} at {short_sha(deployed_sha)}. You can remove your worktree now."
            notice = f"{key} deployed at {short_sha(deployed_sha)} (wave {self.wave})" + (f": {note}" if note else "")
            append_event(captain_item_event(key, "deployed", f"deployed at {deployed_sha}, wave {self.wave}",
                                            deploy_sha=deployed_sha), messages=[outbox_message(record.get("session"), key, text, notice_kind="deployed"),
                                   *owner_notice("deployed", key, notice)])
            said = True
            self.out["recorded"] += 1
            self.out["deployed"].append({"item": key, "repo": repo, "deploy_sha": deployed_sha})
            list_message(self.out, record.get("session"), key, text)
        messages = None
        if note and not said and not self.members.get(repo):
            messages = [dict(message, item=None) for message in owner_notice(
                "deployed", repo, f"{repo} deployed at {short_sha(deployed_sha)} (wave {self.wave}): {note}")]
        self.record("finished", repo, reason=how, messages=messages)
        self.finished.add(repo)
        self.out["repos"].append({"repo": repo, "sha": self.pins[repo], "result": "deployed", "how": how})
        return "deployed"

    def fail(self, repo, reason, run_url=None, log=None):
        """Stop the train. The failed event goes first: whatever happens next, the wave holds."""
        sha = self.pins[repo]
        where = f" {run_url}" if run_url else ""
        self.record("failed", repo, reason=reason, run_url=run_url, log=log, items=self.members.get(repo, []))
        items, aliases = self.records()
        for key in self.members.get(repo, []):
            record = items.get(aliases.get(key, key)) or {}
            # One already blocked has heard: no second blocked event, as in any wave.
            if not self.unfinished(record, repo) or record.get("state") == "blocked":
                continue
            text = (f"blocked {key}: the deploy of {repo} at {short_sha(sha)} failed: {reason}.{where} Your PR "
                    "stays merged. Keep your worktree until you hear from the user.")
            # A project with a Trakker pastes nothing into the workers (#217): the wave-failed notice tells Trakker, who
            # names one worker to look into it, so the wave's workers don't all dig into the same failure.
            messages = [] if PROJECT.trakker else [outbox_message(record.get("session"), key, text)]
            append_event(captain_item_event(key, "blocked", f"deploy of {repo} at {short_sha(sha)} failed: {reason}{where}"), messages=messages)
            self.out["recorded"] += 1
            self.out["blocked"].append({"item": key, "repo": repo, "reason": reason, "run_url": run_url})
            if not PROJECT.trakker:
                list_message(self.out, record.get("session"), key, text)
        waiting = self.not_started(repo)
        done = [name for name in DEPLOY_ORDER if name in self.finished]
        # #817: the id train rerun and maestro rerun take for it, a local deploy's only one (it names no run)
        event = failed_deploy_event(self.wave, repo)
        self.out["failed"] = {"repo": repo, "sha": sha, "reason": reason, "run_url": run_url, "log": log,
                              "not_started": waiting, "event": event}
        self.out["tell_user"].append({"text": (
            f"wave {self.wave} stopped: {repo} at {short_sha(sha)} failed: {reason}.{where}"
            + (f" Its failed deploy is {event}." if event else "")
            + (f" Log: {log}." if log else "")
            + (f" Still deployed: {', '.join(done)}." if done else "")
            + (f" Not started: {', '.join(waiting)}." if waiting else "")
            + f" The wave holds until `train abandon --wave {self.wave} --reason TEXT`."), "notice_kind": "wave_failed", **({"cause_event_id": int(event.split(":")[1])} if event else {})})
        self.out["repos"].append({"repo": repo, "sha": sha, "result": "failed"})
        return "failed"

    def worktrees(self, repo):
        """(worktrees, an item with none recorded or None)."""
        items, aliases = self.records()
        paths = []
        for key in self.members.get(repo, []):
            path = (items.get(aliases.get(key, key)) or {}).get("worktree")
            if not path:
                return [], key
            paths.append(path)
        return paths, None

    def log_path(self, repo):
        """A fresh deploy log path (neither it nor any launcher sidecar already on disk). The per-process counter
        prevents same-second retry collisions even with an identical random suffix, and 8 random bytes plus the
        existence check cover restarts across PIDs (#663)."""
        folder = os.path.join(state_dir(), "logs")
        stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
        pid = os.getpid()
        while True:
            name = f"deploy-wave{self.wave}-{repo}-{stamp}-{pid}-{next(_LOG_SEQ)}-{secrets.token_hex(8)}.log"
            path = os.path.join(folder, name)
            if not any(os.path.exists(path + suffix) for suffix in _LOG_SIDECARS):
                return path

    def run_deploy_script(self, plan, repo):
        """(exit code or None, everything it printed, log path). No timeout: a deploy
        runs as long as its CI does, the project's script bounds its own waits, and killing
        it mid-flight would leave more to clean up than a slow one does."""
        path = self.log_path(repo)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as log:
                code = proc.run(plan["argv"], cwd=plan.get("cwd"), stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=plans.step_env(plan)).returncode
            with open(path, encoding="utf-8", errors="replace") as log:
                return code, log.read(), path
        except OSError as error:
            return None, f"{SCRIPT} could not run: {error}", path

    def earlier_failure(self, repo, sha, nodes):
        """How this wave's earlier attempt at sha failed, by its Deployment record in nodes (newest first), or None."""
        record, state = record_state({"nodes": nodes}, sha)
        started = self.first_started.get(repo)
        # A local publisher can retire its own record to leave only the
        # descendant resumable. If that deploy failed, retry this pin.
        yielded = (state == "inactive" and local_deploys() and repo in RESUMABLE_REPOS
                   and record["latestStatus"].get("description") == "waiting for a descendant to publish")
        if (started and record and state in SKIPPED_DEPLOY_STATES and not yielded
                and str(record.get("createdAt")) >= started):
            return f"Deployment {record.get('databaseId')} for this wave's earlier attempt reads {state}"
        return None

    def deploy_repo(self, repo):
        """Returns deployed, held, failed or would-deploy."""
        sha = self.pins[repo]
        while True:
            if repo in self.lost:
                if self.dry_run:
                    return self.hold(repo, f"run {self.lost[repo]} from an earlier attempt is unresolved, and a real "
                                           "run would read it first")
                result = self.settle(repo, self.recover_lost(repo, sha, self.lost[repo], wait=False))
                if result:
                    return result
                continue
            if not self.live_update:
                prod = read_production(self.gh, repo, strict=True)
                if prod is None:
                    return self.hold(repo, f"can't read what production holds in {repo}, so nothing was started")
                # First: while production is changing, what it last held says nothing, and
                # a repo marked finished now could close the wave under a moving deploy. An
                # unfinished record for this SHA in a resumable repo is what its deploy resumes,
                # when every moving record is this SHA's (#837 review: no other one hidden behind it).
                # A local deploy resumes only a record with no status, and only the newest record of
                # its SHA: deploy-live's open_record finishes that one and no other, so one with a
                # status, or a newer failed one, would have it make another (#837 reviews, the owner:
                # no hook field for this, the local deploy is deploy-live's).
                if local_deploys():
                    resumes = resumable_record(prod, repo, sha)
                else:
                    resumes = repo in RESUMABLE_REPOS and all(record["sha"] == sha for record in prod["moving"])
                if prod["deploying"] and not resumes:
                    return self.hold(repo, f"a deploy is running in {repo} at {short_sha(prod['deploying_sha'])}")
                if not prod["deploying"]:
                    holds = production_holds(self.gh, repo, sha, prod)
                    if holds is None:
                        return self.hold(repo, f"can't read what production holds in {repo}, so nothing was started")
                    if holds:
                        # The wait for joins first: recording this repo finished would end it.
                        batch = self.batch_hold()
                        if batch:
                            return self.hold_for(repo, None, batch)
                        if self.dry_run:
                            self.out["repos"].append({"repo": repo, "sha": sha, "result": "already-in-production"})
                            return "would-deploy"
                        return self.finish(repo, prod["prod_sha"], "production already held it")
                # This wave already tried and production said no, though nobody was here to
                # hear it (a restart). Another call would dispatch a fresh deploy.
                reason = self.earlier_failure(repo, sha, prod["nodes"])
                if reason:
                    if self.dry_run:
                        self.out["would_fail"] = {"repo": repo, "reason": reason}
                        return "held"
                    return self.fail(repo, reason)
            disagree = [] if self.dry_run else PROJECT.repo_problems()
            if disagree:
                return self.hold(repo, f"{REPOS_DISAGREE}: {'; '.join(disagree)}")
            # The checkout goes to main first: the hook's holds and whether its script can
            # carry the override are read from what will run.
            requested = repo in self.requested_repos
            held = plans.drive(HOOK.prepare("deploy", self.out, requested=requested))
            if held:
                return self.hold(repo, held)
            # The hook's own hold, and the owner's override of it, which goes to the hook's
            # deploy whenever its script can carry it: its own check at the dispatch counts.
            hook_hold = HOOK.holds([repo], utc_now(), self.trains, override=self.override,
                                   requested=requested, dry_run=self.dry_run)[repo] or {}
            during = hook_hold.get("during")
            window = self.effective_window(repo, hook_hold)
            # Before the wave's first repo starts, it also waits for work that can still join
            # it: the whole wave waits, since nothing can join once a repo has started.
            batch = self.batch_hold()
            if batch:
                return self.hold_for(repo, window, batch)
            if window:
                self.window_held.append((repo, window["reason"], window["window"]["until"], window["label"],
                                         bool(window.get("dispatch"))))
                return "window-held"
            worktrees, missing = self.worktrees(repo) if not requested else ([], None)
            if missing:
                if self.dry_run:
                    self.out["would_fail"] = {"repo": repo, "reason": f"no worktree recorded for {missing}"}
                    return "held"
                return self.fail(repo, f"no worktree recorded for {missing}")

            plan = HOOK.deploy(repo, sha, worktrees, requested=requested, dry_run=self.dry_run, during=during,
                               release_run_id=self.release_runs.get(repo))
            if plan.get("notice"):
                # #716: its kind says it comes before the deploy and decides nothing, so Maestro records it unpushed
                self.out["tell_user"].append({"text": f"wave {self.wave}: {plan['notice']}", "notice_kind": "deploy_notice"})
            self.out["commands"].append(plan["argv"])
            if self.dry_run and not plan.get("rehearsal"):
                # A deploy with no dry run of its own: the command is the rehearsal.
                self.out["repos"].append({"repo": repo, "sha": sha, "result": "would-deploy", "output": []})
                return "would-deploy"
            if self.dry_run:
                code, stdout, stderr = plans.run_script(plan)
                if code != 0:
                    self.out["would_fail"] = {"repo": repo, "reason": HOOK.reason(code, stdout, stderr)}
                    return "held"
                self.out["repos"].append({"repo": repo, "sha": sha, "result": "would-deploy", "output": stdout.splitlines()})
                return "would-deploy"

            self.record("started", repo)
            self.first_started.setdefault(repo, now_utc())
            code, text, log = self.run_deploy_script(plan, repo)
            verdict = self.deployed_verdict(repo, sha) if code == 0 else self.failed_verdict(repo, sha, code, text)
            result = self.settle(repo, verdict, log)
            if result:
                return result

    def settle(self, repo, verdict, log=None):
        """What a verdict comes to: deployed, held or failed, or None to call the deploy again."""
        kind = verdict["kind"]
        if kind == "lost":
            # In the ledger before the wait: a restart during it must find the run too.
            self.lost[repo] = verdict["run_id"]
            self.record("lost-run", repo, run_id=verdict["run_id"], run_url=verdict["run_url"], log=log)
            return self.settle(repo, self.recover_lost(repo, self.pins[repo], verdict["run_id"], wait=True), log)
        if kind == "finished":
            if verdict.get("unconfirmed"):
                self.out["tell_user"].append({"text": f"{repo}: {SCRIPT} finished but production could not be "
                                                      "read, so the deploy is unconfirmed."})
            return self.finish(repo, verdict["sha"], verdict.get("how") or f"{SCRIPT} deployed it")
        if kind == "hold":
            if verdict.get("window"):
                # Persist dispatch-time window refusals immediately so a later repo's launch cannot drop the deadline.
                self.hold(repo, verdict["reason"], verdict.get("wait_until"), verdict.get("window"),
                          announce_changes=True, dispatch=True)
                self.window_held.append((repo, verdict["reason"], verdict.get("wait_until"), verdict.get("window"), True))
                return "window-held"
            return self.hold(repo, verdict["reason"], verdict.get("wait_until"), verdict.get("window"))
        if kind == "retry" and repo not in self.retried:
            self.retried.add(repo)
            if "release_run_id" in verdict:
                self.release_runs[repo] = verdict["release_run_id"]
            self.lost.pop(repo, None)
            self.record("retry", repo, reason=verdict["reason"], run_url=verdict.get("run_url"), log=log,
                        signature=verdict.get("signature"), release_run_id=verdict.get("release_run_id"))
            self.out["retried"].append({"repo": repo, "reason": verdict["reason"],
                                        "signature": verdict.get("signature"), "run_url": verdict.get("run_url")})
            return None
        reason = verdict["reason"] + ("; it had already been retried once" if kind == "retry" else "")
        return self.fail(repo, reason, verdict.get("run_url"), log)

    def failed_verdict(self, repo, sha, code, text):
        """What a deploy that exited non-zero comes to. The hook reads its log first: its own
        refusal is a hold or a stop as it says. Otherwise production decides (it may hold the pin
        after all), then a lost run is followed and a failed run judged."""
        verdict = HOOK.verdict(repo, sha, code, text[-VERDICT_LOG_MAX:], utc_now())
        if verdict["kind"] in ("hold", "stop"):
            return verdict
        if not self.live_update:
            prod = read_production(self.gh, repo)
            if production_holds(self.gh, repo, sha, prod):
                if prod["deploying"]:
                    return deploy_running_hold(repo, prod)
                return {"kind": "finished", "sha": prod["prod_sha"], "how": f"{SCRIPT} failed after production took it"}
        if verdict["kind"] == "lost":
            return {"kind": "lost", "run_id": verdict["run_id"],
                    "run_url": verdict.get("run_url") or run_link(repo, verdict["run_id"])}
        return failed_outcome(self.gh, repo, verdict)

    def recover_lost(self, repo, sha, run_id, wait):
        """Settle a run whose end nobody saw: the hook decides from what GitHub says of the run,
        production and the pin's Deployment record. Its "wait" (allowed only when wait is set)
        has this poll the run until it ends, up to the seconds it named, and ask again."""
        for asking_to_wait in ((True, False) if wait else (False,)):
            verdict = HOOK.recover({"mode": "lost", "repo": repo, "sha": sha, "wait": asking_to_wait,
                                    "now": iso_utc(utc_now()), **lost_facts(self.gh, repo, sha, run_id)})
            if verdict["kind"] != "wait":
                break
            if not asking_to_wait:
                raise HookRefused("recover", "it asked to wait when it was told not to")
            wait_for_lost_run(self.gh, repo, verdict["run_id"], verdict["seconds"])
        if verdict["kind"] in ("lost", "ambiguous", "redeploy"):
            raise HookRefused("recover", f"a lost run can't come to {verdict['kind']!r}")
        if verdict["kind"] == "failed":
            return failed_outcome(self.gh, repo, verdict)
        return verdict

    def deployed_verdict(self, repo, sha):
        """The deploy script said yes. What GitHub says decides, as it does for a merge."""
        if self.live_update:
            _, checkout = local_checkout(repo)
            if checkout:
                holds = checkout_holds(checkout, sha)
                if holds:
                    return {"kind": "finished", "sha": sha}
                if holds is None:
                    return {"kind": "finished", "sha": sha, "unconfirmed": True}
                return {"kind": "stop", "reason": f"{SCRIPT} finished but {checkout} does not hold {short_sha(sha)}"}
        prod = read_production(self.gh, repo)
        status = production_status(self.gh, repo, sha, prod)
        if status in ("ahead", "identical"):
            if prod["deploying"]:
                return deploy_running_hold(repo, prod)
            return {"kind": "finished", "sha": prod["prod_sha"]}
        if not status:
            return {"kind": "finished", "sha": sha, "unconfirmed": True}
        # #1093: a later success at an ancestor can inactivate the pin. Require
        # both its Deployment and local confirmation. A source checkout alone
        # proves nothing for hooks deploying from a separate worktree.
        if status == "behind":
            _, checkout = local_checkout(repo)
            record, state = record_state(prod, sha)
            started = self.first_started.get(repo)
            if (checkout and started and state in ("inactive", "success")
                    and started <= (record.get("createdAt") or "") <= (prod["deployed_at"] or "")
                    and checkout_holds(checkout, sha)):
                if prod["deploying"]:
                    return deploy_running_hold(repo, prod)
                return {"kind": "finished", "sha": sha}
        return {"kind": "stop", "reason": f"{SCRIPT} finished but production is at {short_sha(prod['prod_sha'])}"}


def read_run(gh, repo, run_id):
    """One workflow run, read now, or None."""
    run = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/actions/runs/{run_id}", f"run {repo} {run_id}", ("repo", repo))
    return run if isinstance(run, dict) else None


def deploy_running_hold(repo, prod):
    return {"kind": "hold", "reason": f"a deploy is running in {repo} at {short_sha(prod['deploying_sha'])}"}


def run_facts(run):
    """What the hook is told of a run: its state, or None when it couldn't be read."""
    if not isinstance(run, dict):
        return None
    attempt = run.get("run_attempt")
    return {"status": run.get("status") if isinstance(run.get("status"), str) else None,
            "conclusion": run.get("conclusion") if isinstance(run.get("conclusion"), str) else None,
            "updated_at": run.get("updated_at") if isinstance(run.get("updated_at"), str) else None,
            "run_attempt": attempt if is_count(attempt, 1) else None}


def lost_facts(gh, repo, sha, run_id):
    """What GitHub says now that a lost run's settling needs: the run, production (and whether it
    holds sha), and the newest Deployment record for sha."""
    prod = read_production(gh, repo)
    production = record = None
    if prod is not None:
        production = {"prod_sha": prod.get("prod_sha"), "deploying": bool(prod.get("deploying")),
                      "deploying_sha": prod.get("deploying_sha"),
                      "holds": None if prod.get("deploying") else production_holds(gh, repo, sha, prod)}
        node, state = record_state(prod, sha)
        if node is not None:
            node_id = node.get("databaseId")
            record = {"id": node_id if is_count(node_id, 1) else None, "state": state,
                      "created": node.get("createdAt") if isinstance(node.get("createdAt"), str) else None}
    return {"run_id": run_id, "run": run_facts(read_run(gh, repo, run_id)), "production": production,
            "record": record}


def wait_for_lost_run(gh, repo, run_id, seconds):
    """Poll a run until it completes or seconds pass (the hook's "wait")."""
    pause = float(os.environ.get("TRAIN_PACE_POLL_SECONDS", RUN_POLL_SECONDS))
    waited = 0
    while waited < seconds:
        run = read_run(gh, repo, run_id)
        if run and run.get("status") == "completed":
            return
        time.sleep(pause)
        waited += RUN_POLL_SECONDS


def run_logs(gh, repo, run_id, run):
    """A completed red run's failed jobs read: a red dict with its signature and parse
    (read_red_logs), or None when its jobs can't be listed."""
    red = {"repo": repo, "id": run_id, "attempt": run.get("run_attempt") if is_count(run.get("run_attempt"), 1) else 1}
    jobs = failed_jobs(gh, red)
    if jobs is None:
        return None
    read_red_logs(gh, red, jobs)
    return red


def run_hold(red):
    """The failure line that makes a red run a hold (RUN_HOLD), or None."""
    if RUN_HOLD is None or not red:
        return None
    return next((safe_line(line) for line in failure_text(red.get("parsed") or {}) if RUN_HOLD.search(line)), None)


def red_summary(red):
    lines = (red.get("excerpt") or [])[:EXCERPT_FOR_REASON]
    return "; ".join(lines) if lines else (red.get("log_error") or "no failing test was found in its log")


def failed_outcome(gh, repo, verdict):
    """A hook's "failed": the run it names judged, or a stop with its reason."""
    run = verdict.get("run")
    if run:
        return judge_run(gh, repo, run["id"], run["retryable"], verdict["reason"], verdict.get("run_url"))
    return {"kind": "stop", "reason": verdict["reason"], "run_url": verdict.get("run_url")}


def judge_run(gh, repo, run_id, retryable, reason, run_url=None):
    """The run a failed deploy stopped on, judged from GitHub.

    A retryable run gates the deploy and acts on nothing (a release CI run): one still going
    or green is a watch that dropped (retry; the script reuses it), and one a known flake
    explains is retried once. A run that isn't retryable acts on production, so it is never
    retried. Either way a failure RUN_HOLD matches is a hold, and anything else stops."""
    link = run_url or run_link(repo, run_id)
    run = read_run(gh, repo, run_id)
    if retryable:
        if run is None:
            return {"kind": "stop", "reason": f"{reason}, and run {run_id} could not be read", "run_url": link}
        if run.get("status") != "completed" or run.get("conclusion") == "success":
            return {"kind": "retry", "release_run_id": run_id, "run_url": link,
                    "reason": f"the watch of run {run_id} dropped; the run reads {run.get('status')}/{run.get('conclusion')}"}
    red = run_logs(gh, repo, run_id, run) if run else None
    if retryable and red is None:
        return {"kind": "stop", "reason": f"{reason}, and run {run_id}'s jobs could not be read", "run_url": link}
    hold = run_hold(red)
    if hold:
        return {"kind": "hold", "reason": hold, "run_url": link}
    if retryable and red["signature"] and not red["log_error"]:
        return {"kind": "retry", "reason": f"run {run_id} failed with the known flake {red['signature']}",
                "signature": red["signature"], "run_url": link}
    return {"kind": "stop", "reason": f"{reason}: {red_summary(red)}" if red else reason, "run_url": link}


def deploy_runs_since(gh, repo, since, log):
    """The repo's runs of the deploy workflow created at or after since, newest first; [] when
    GitHub shows none; None when that can't be read (or the hook names no deploy workflow), once
    log has been told why (#1570)."""
    def unread(why):
        log(f"deploy: {repo}'s deploy runs since {since} couldn't be read: {why}")

    if not DEPLOY_WORKFLOW:
        return unread("the project's hook names no deploy workflow")
    data = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/actions/workflows/{DEPLOY_WORKFLOW}/runs"
                   f"?created=>={since}&per_page=20", f"deploy runs {repo}", ("repo", repo))
    if data is None:
        return unread(safe_line(gh.errors[-1]))
    runs = data.get("workflow_runs")
    if not isinstance(runs, list):
        return unread("GitHub's answer has no list of runs")
    if isinstance(data.get("total_count"), int) and data["total_count"] > len(runs):
        # More than one page: what isn't listed can't be ruled out.
        return unread(f"GitHub listed only {len(runs)} of {data['total_count']}")
    found = [{"id": run["id"], "display_title": str(run.get("display_title") or ""),
              "created_at": str(run.get("created_at") or "")}
             for run in runs if isinstance(run, dict) and is_count(run.get("id"), 1)
             and str(run.get("created_at") or "") >= since]
    return sorted(found, key=lambda run: run["created_at"], reverse=True)


def file_time(path):
    try:
        return datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return None


def cmd_deploy(args):
    """Deploy a wave at its clean pin, one deploy per repo as the hook plans it, in order. Prints JSON.
    Exits 2 on a refusal, 0 on anything else: read held and failed."""
    try:
        out = run_deploy(args.wave, args.dry_run)
    except (UsageError, OSError) as error:
        print(f"train deploy: {error}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def run_deploy(wave, dry_run, run_class=None, extra=None):
    """train deploy's work: its output, or UsageError (or OSError) when it refuses with nothing
    done. run_class is DeployRun or the controller's subclass, which launches each deploy
    detached and supervises it (supervise.SupervisedDeployRun); extra goes to its constructor."""
    run_class = run_class or DeployRun
    args = argparse.Namespace(wave=wave, dry_run=dry_run)
    out = {"dry_run": args.dry_run, "wave": args.wave, "pins": {}, "held": None, "wait_until": None, "failed": None,
           "would_fail": None, "closed": False, "repos": [], "retried": [], "deployed": [], "blocked": [],
           "checkout": None, "messages": [], "tell_user": [], "commands": [], "recorded": 0, "github_calls": 0,
           "errors": [], "summary": ""}
    gh = GitHub()
    lock = None
    try:
        if not args.dry_run:
            lock = take_lock()
        state, items, aliases = read_wave(args.wave)
        if state["pin"] is None and not wave_members(state, items, aliases):
            raise UsageError(f"wave {args.wave} has nothing to deploy")
        pins, members = clean_pins(state, args.wave)
        out["pins"] = pins
        run = run_class(gh, args.wave, pins, members, state, out, **(extra or {}))
        order = [repo for repo in DEPLOY_ORDER if repo in pins]
        out["repos"] = [{"repo": repo, "sha": pins[repo], "result": "already-finished"}
                        for repo in order if repo in run.finished]
        remaining = [repo for repo in order if repo not in run.finished]
        unread = []
        live_update = bool(state["started"].get("live_update"))
        for repo in remaining:
            if live_update:
                _, checkout = local_checkout(repo)
                on_main = on_origin_main(checkout, pins[repo]) if checkout else None
                if on_main is None:
                    unread.append(repo)
                elif not on_main:
                    raise UsageError(f"the pin for {repo}, {short_sha(pins[repo])}, is not on origin/main")
                continue
            status = compare_status(gh, repo, pins[repo], "main")
            if status is None:
                unread.append(repo)
            elif status not in ("ahead", "identical"):
                raise UsageError(f"the pin for {repo}, {short_sha(pins[repo])}, is not on origin/main "
                                 f"(compare says {status})")
    except BaseException:
        if lock:
            lock.close()
        raise

    try:
        if unread:
            run.hold(unread[0], f"can't read whether the pin for {unread[0]} is on origin/main")
        else:
            settled = set(run.pending_settlement(remaining))
            ordered = [repo for repo in remaining if repo in settled] + [repo for repo in remaining if repo not in settled]
            stopped = False
            for repo in ordered:
                if run.deploy_repo(repo) not in ("deployed", "would-deploy", "window-held"):
                    stopped = True
                    break
            if not stopped:
                if run.window_held:
                    repo, reason, wait_until, window, dispatch = min(
                        run.window_held,
                        key=lambda entry: (
                            entry[2] is None,
                            entry[2] if isinstance(entry[2], str) else (iso_utc(entry[2]) if entry[2] else ""),
                        ),
                    )
                    run.hold(repo, reason, wait_until, window, announce_changes=True, dispatch=dispatch)
                elif not args.dry_run:
                    items, aliases = run.records()
                    all_pins = {**run.prior_finished_pins, **pins}
                    all_members = {repo: list(keys) for repo, keys in members.items()}
                    for item in run.wave_items:
                        key = aliases.get(item, item)
                        repo = repo_of(key)
                        if repo in all_pins and repo not in pins and key not in all_members.get(repo, ()):
                            all_members.setdefault(repo, []).append(key)
                    run.record("closed", messages=[complete_notice(args.wave, all_pins,
                                                                   deployed_shas(items, aliases, all_members, all_pins))])
                    out["closed"] = True
    except WaveGone as gone:
        # Abandoned (or replaced) mid-step: nothing more is written for it, and nothing more starts.
        out["gone"] = str(gone)
    except OSError as error:
        # A deploy nobody can record must not be followed by another.
        out["tell_user"].append({"text": f"wave {args.wave} stopped, the ledger can't be used: {error}. "
                                         "Check GitHub for what deployed.", "notice_kind": "wave_failed"})
    finally:
        if lock:
            lock.close()
    out["github_calls"] = gh.calls
    out["errors"] = list(gh.errors)
    out["summary"] = deploy_summary(out)
    return out


def deployed_shas(items, aliases, members, pins):
    """{repo: the SHA its wave items read deployed at} from the folded ledger, for each repo of the pin that has one.
    Production can already be past the pin (deploy_repo finishes at production's SHA), and a repo may have finished in
    an earlier run, so the items' own deployed events are what say what went out."""
    shas = {}
    for repo in pins:
        for key in members.get(repo, []):
            sha = (items.get(aliases.get(key, key)) or {}).get("deploy_sha")
            if sha:
                shas[repo] = sha
    return shas


def complete_notice(wave, pins, deployed=None):
    """The owner's notice that the wave's train is complete, in the closed event's transaction: every repo of its pin
    deployed (a failed wave says so on its own, wave_failed), each at the SHA that went out (deployed_shas), else its
    pin's. Notice kind train_complete."""
    deployed = deployed or {}
    repos = ", ".join(f"{repo} at {short_sha(deployed.get(repo) or pins[repo])}" for repo in DEPLOY_ORDER if repo in pins)
    return {"session": None, "item": None, "text": f"wave {wave} is complete: deployed {repos}.",
            "notice_kind": "train_complete"}


def deploy_summary(out):
    parts = [f"{entry['repo']} {entry['result']}" for entry in out["repos"]]
    if out["held"]:
        until = f" until {out['wait_until']}" if out["wait_until"] else ""
        parts.append(f"held at {out['held']['repo']}{until}: {out['held']['reason']}")
    if out["failed"]:
        parts.append(f"stopped: {out['failed']['reason']}")
    if out["would_fail"]:
        parts.append(f"would stop at {out['would_fail']['repo']}: {out['would_fail']['reason']}")
    if out["closed"]:
        parts.append("closed")
    if out.get("gone"):
        parts.append(f"stopped, nothing more written: {out['gone']}")
    return f"wave {out['wave']}: " + ("; ".join(parts) if parts else "nothing to do")
