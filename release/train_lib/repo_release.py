"""The controller's side of a repo that releases with its own command (#1591): docs/release-command.md is the contract and
docs/repo-owned-releases-design.md the design.

Each such repo has one RepoRelease and one thread, so nothing here waits for the old train. A pass (pass_once):

1. asks the command for its `status` and saves a good answer with the messages it causes, in one transaction;
2. reads GitHub for the repo's own PRs, and records what merged and what's live (Loop.reconcile_deployed);
3. sends what is due: `hold` and `stop` always, `merge` and `deploy` only after a good answer to this pass's `status`.

Every merge and deploy is a repo_requests row, saved before it's sent. A call that fails or runs late may have arrived, so
its row stays `sending`, and the next pass reads `status` before it sends the same thing again. Only a reply that says
accepted: false is a refusal, and a refused merge or deploy is never sent again by itself. An unfinished one is sent again
at a start and every RESEND_SECONDS, which wakes a repo whose own process died.

No lock is held during a call or a GitHub read. The plan is made again under the controller's lock when each is sent.
"""

import json
import threading
import time
import traceback
import uuid

from . import proc
from .board import clip_text
from .common import MERGE_ONLY_REPOS, PROJECT, now_utc, parse_ts, short_sha
from .deploy import production_holds
from .errors import BadAnswer, ReleaseRefused, UsageError
from .facts import chains_unread, derive_status, gather_github
from .failures import scrub
from .github import GitHub
from .loop import env_seconds
from .release import ReleaseCommand
from .store import StoreError
from .waves import dep_satisfied, repo_of, spread_holds

STATUS_SECONDS = 60   # between passes
OPEN_SECONDS = 10     # between passes while the page is open, and the least time between any two
PAGE_OPEN_SECONDS = 30  # how long after its last read the page counts as open: it reads every 5 s
REPEAT_SECONDS = 50   # a hold, a stop and a GitHub read repeat each minute's pass, however long the one before took
RESEND_SECONDS = 300
TELL_SECONDS = 600    # how long a repo may be silent, or a hold unconfirmed, before Trakker hears of it
AGE_SECONDS = 120     # how old the last good answer may be before the page says so
SAID_LIMIT = 300
LOG_LIMIT = 1000
RUNNING = ("waiting", "deploying")
ENDED = ("live", "failed", "unknown")
UNFINISHED = ("new", "sending", "sent")


class Stale(UsageError):
    """What the page showed has changed since."""


def clean(reply, deploys):
    """A good status answer as it's kept and shown: the contract's fields, with the repo's own words masked and clipped."""
    def entry(found, names):
        kept = {name: found[name] for name in names}
        kept.update({name: clip_text(scrub(found[name]), LOG_LIMIT if name == "log" else SAID_LIMIT)
                     for name in ("detail", "reason", "log") if found.get(name)})
        return kept

    answer = {"prs": [entry(pr, ("pr", "head", "state", "since")) for pr in reply["prs"]]}
    if deploys:
        answer.update(live=reply["live"], hold=reply["hold"],
                      deploy=reply["deploy"] and entry(reply["deploy"], ("sha", "state", "started_at")))
    return answer


def tried(entry, sha, seen):
    """Whether a status entry says that sha was tried and won't go on by itself. seen: what it said before it was asked."""
    return bool(entry) and entry["head"] == sha and entry["state"] in ("failed", "held") and entry["since"] != seen


def merge_step(row, head, entry, due):
    """What to do about a PR that may merge at head now: "send", "again" (the row it already has) or None. row is its
    newest repo_requests row, entry what status says of it, due whether a repeat is due."""
    if row is None or row["sha"] != head:
        return None if tried(entry, head, None) else "send"
    if row["state"] == "new":
        return "again"
    if row["state"] in ("stopping", "stopped", "dropped"):  # its hold was lifted, or it's approved again
        return None if entry and entry["head"] == head and entry["state"] == "failed" else "again"
    if row["state"] in ("sending", "sent") and not tried(entry, head, row["seen"]):
        return "again" if due or row["state"] == "sending" else None
    return None


def deploy_step(row, deploy, live, due):
    """What to do about a repo's newest deploy row: "send", "done" or None. deploy is status's latest one. Never a second
    deploy: once one that started since the press has ended, the row is finished, whatever came of it."""
    if row["state"] not in UNFINISHED:
        return None
    if live:
        return "done"
    if row["state"] == "new":
        return "send"
    fresh = deploy is not None and deploy["started_at"] != row["seen"]
    if fresh and deploy["state"] in ENDED:
        return "done"
    if fresh and deploy["sha"] != row["sha"]:
        return None  # another one runs: the repo has moved on, or hasn't come to this yet
    return "send" if due or row["state"] == "sending" else None


def has_retried(rows, by, sha):
    """Whether by has had its Try again at sha. One dropped was never sent, so it doesn't count."""
    return any(row["retry"] and row["by"] == by and row["sha"] == sha and row["state"] != "dropped" for row in rows)


def may_merge(repo, items, aliases, approved, holds, github):
    """{item: head} for each PR of repo that may be sent now: approved, open on main, not held, with every --after in
    production, and with every open PR its branch contains in here too."""
    nodes = github["ledger_prs"]
    statuses = {key: derive_status(key, node, github["production"]) for key, node in nodes.items()}
    lands = {key: [low for low in found if (items.get(low) or {}).get("state") not in ("merged", "deployed")]
             for key, found in {**github["below"], **github["lands"]}.items()}
    held = spread_holds(holds, lands)
    ready = {}
    for key, record in items.items():
        node = nodes.get(key)
        if (repo_of(key) == repo and key in approved and key not in held and statuses.get(key) == "open"
                and node.get("baseRefName") == "main" and node.get("headRefOid")
                and all(dep_satisfied(aliases.get(dep, dep), statuses) for dep in record.get("after") or [])):
            ready[key] = node["headRefOid"]
    for key in chains_unread(list(ready), items, github):
        del ready[key]
    while True:
        blocked = [key for key in ready if any(low not in ready for low in lands.get(key, ()))]
        if not blocked:
            # A lower PR first, so the repo has it when the one above arrives.
            return dict(sorted(ready.items(), key=lambda pair: (len(lands.get(pair[0], ())), pair[0])))
        for key in blocked:
            del ready[key]


class RepoRelease:
    def __init__(self, controller, repo):
        self.controller = controller
        self.repo = repo
        self.deploys = repo not in MERGE_ONLY_REPOS
        self.setting = PROJECT.release[repo]
        self.command = ReleaseCommand(self.setting["argv"], PROJECT.name, repo, self.deploys)
        proc.allow_call([*self.command.argv, "status"])
        self.status_seconds = env_seconds("TRAIN_RELEASE_STATUS_SECONDS", STATUS_SECONDS)
        self.wakeup = threading.Event()
        self.calling = None  # the command out now, for busy_reason
        self.good = False    # the last status was answered, and well
        self.problem = None  # why the last status couldn't be used
        self.started = time.monotonic()
        self.github = None   # the last read of the repo's own PRs
        self.github_at = None
        self.last_pass = None
        self.woken = False
        self.begun = False
        self.problems = None  # why no merge or deploy may go now (Project.repo_problems), asked at most once a pass
        self.sent = {}       # what was sent, by this process -> when: a start sends everything unfinished again
        self.since = {}      # what has been wrong -> since when
        self.contained = {}  # (commit, later commit) -> whether the later one has it

    # --- the thread -------------------------------------------------------------------------

    def run(self):
        while not self.controller.stopping.is_set():
            self.wakeup.wait(self.wait_seconds())
            self.wakeup.clear()
            if self.controller.stopping.is_set() or self.wait_seconds(least=True) > 0:
                continue
            self.last_pass = time.monotonic()
            if self.controller.halted or self.controller.store is None or not self.controller.loop_active():
                continue
            try:
                self.pass_once()
            except Exception:
                self.log(f"a pass failed:\n{traceback.format_exc()}")

    def wait_seconds(self, least=False):
        """How long until the next pass: at once at the start. least: until a wake may bring one."""
        if self.last_pass is None:
            return 0
        now, read = time.monotonic(), self.controller.page_read_at
        soon = least or self.woken or (read is not None and now - read < PAGE_OPEN_SECONDS)
        return max(0.0, self.last_pass + (min(OPEN_SECONDS, self.status_seconds) if soon else self.status_seconds) - now)

    def wake(self):
        """Something changed: look again, at GitHub too, though no sooner than OPEN_SECONDS after the last pass."""
        self.woken = True
        self.wakeup.set()

    def log(self, message):
        self.controller.log(f"{self.repo}'s release: {message}")

    # --- one pass ---------------------------------------------------------------------------

    def pass_once(self):
        woken, self.woken, self.problems = self.woken, False, None
        if not self.begun:
            with self.controller.lock, self.controller.writable_store().transaction():
                # Not known to be wanted still: the store may be a backup's. Whoever pressed it can press again.
                for row in self.rows("WHERE repo = ? AND command = 'deploy' AND state = 'new'"):
                    self.update(row, state="dropped")
                    self.tell("release-dropped", f"{self.repo} {row['id']}", f"{self.repo}'s deploy of "
                              f"{short_sha(row['sha'])} was asked for and not sent before the controller restarted, so it "
                              "won't be. Ask again if it's still wanted.")
            self.begun = True
        self.read_status()
        self.send_hold()
        if woken or self.github is None or self.waited("github", min(REPEAT_SECONDS, self.status_seconds)):
            self.read_github()
        self.send_requests()

    def call(self, command, fields=None):
        self.calling = command
        try:
            return self.command.call(command, fields)
        finally:
            self.calling = None

    def read_status(self):
        try:
            answer, problem = clean(self.call("status"), self.deploys), None
        except ReleaseRefused as error:
            answer, problem = None, error
        self.good = answer is not None
        self.problem = clip_text(scrub(problem.why), SAID_LIMIT) if problem is not None else None
        silent = self.lasted("silent", problem is not None and not isinstance(problem, BadAnswer))
        with self.controller.lock:
            store = self.controller.writable_store()
            with store.transaction():
                if answer is None:
                    if isinstance(problem, BadAnswer) or silent:
                        text = self.problem
                        self.tell("release-answer", f"{self.repo} {text}", f"{self.repo}'s release command gave no answer "
                                  f"Maestro can use: {text}. It's sent nothing new until it does.", again=True)
                    return
                self.save_answer(answer)

    def save_answer(self, answer):
        state = self.state()
        hold, pressed = state["hold"], state["hold_pressed"]
        if self.deploys:
            if answer["hold"] and not hold and not pressed:
                hold = 1  # nobody lifted it, so it stands
            if pressed and answer["hold"] == bool(hold):
                pressed = None
        self.controller.store.update("repo_state", state["id"], answer=json.dumps(answer, ensure_ascii=False),
                                     answered_at=now_utc(), hold=hold, hold_pressed=pressed)
        self.settle("release-answer")
        failed = []
        items, _ = self.controller.items()
        for pr in answer["prs"]:
            if pr["state"] != "failed":
                continue
            key = f"{self.repo}#{pr['pr']}"
            failed.append(f"{key} {pr['head']} {pr['since']}")
            said = f"{key} didn't merge at {short_sha(pr['head'])}: {pr['reason']}" + log_words(pr)
            self.tell("release-pr", failed[-1], said, item=key, worker=(items.get(key) or {}).get("session"))
        self.settle("release-pr", failed)
        deploy, ended = answer.get("deploy"), []
        if deploy and deploy["state"] in ("failed", "unknown"):
            ended.append(f"{self.repo} {deploy['sha']} {deploy['started_at']}")
            what = "failed" if deploy["state"] == "failed" else "may or may not have gone live, so someone must look"
            self.tell("release-deploy", ended[0], f"{self.repo}'s deploy of {short_sha(deploy['sha'])} {what}: "
                                                  f"{deploy['reason']}" + log_words(deploy))
        self.settle("release-deploy", ended)

    def read_github(self):
        numbered, items, aliases = self.controller.fold_state_snapshot()
        self.mark("github")
        try:
            self.github = gather_github(items, aliases, for_repo=self.repo)
        except Exception:
            self.github = None
            self.log(f"GitHub couldn't be read:\n{traceback.format_exc()}")
            return
        self.controller.loop.reconcile_deployed(self.github, self.repo)
        prod = self.github["production"].get(self.repo) or {}
        stuck = sorted(key for key, held in (prod.get("holds") or {}).items() if held is None)
        unsure = self.lasted("live", bool(stuck))
        with self.controller.lock, self.controller.writable_store().transaction():
            subject = f"{self.repo} {short_sha(prod.get('prod_sha'))} {' '.join(stuck)}"
            if unsure:
                self.tell("release-live", subject, f"GitHub can't say whether {self.repo}'s live commit "
                          f"{short_sha(prod['prod_sha'])} has {', '.join(stuck)}, so they still read merged, not live.")
            self.settle("release-live", [subject] if stuck else [])

    # --- sending ----------------------------------------------------------------------------

    def send_hold(self):
        """The deploy hold Maestro wants, until status repeats it. It goes whatever the last answer was."""
        if not self.deploys:
            return
        state = self.state()
        answer = json.loads(state["answer"]) if state["answer"] else None
        wanted = bool(state["hold"])
        if answer is None and not state["hold_pressed"]:
            return  # nothing is known of it yet, and nobody pressed anything
        off = hold_pending(state, answer)
        if self.lasted("hold", off):
            with self.controller.lock:
                self.tell("release-hold", f"{self.repo} {wanted}", f"{self.repo} hasn't confirmed that its deploys are "
                          f"{'held' if wanted else 'released'}. Maestro keeps asking.", again=True)
        if not off:
            self.settle("release-hold")
        elif self.waited(("hold", wanted), REPEAT_SECONDS):
            self.mark(("hold", wanted))
            self.send(None, "hold", {"on": wanted})

    def send_requests(self):
        items, aliases = self.controller.items()
        approved, holds = self.controller.current_approvals(), self.controller.merge_holds()
        answer = self.answer()
        entries = {entry["pr"]: entry for entry in answer["prs"]}
        allowed = may_merge(self.repo, items, aliases, approved, holds, self.github) if self.github else {}
        latest = {row["pr"]: row for row in self.rows("WHERE repo = ? AND command = 'merge'")}
        for number, row in latest.items():
            entry = entries.get(number)
            if row["state"] == "sending" and entry and (entry["head"], entry["state"]) == (row["sha"], "waiting"):
                self.update(row, state="sent")  # no answer came, and it arrived
            self.stop_or_finish(f"{self.repo}#{number}", row, entries.get(number), items, approved, holds, answer)
        if not self.good:
            return
        for key, head in allowed.items():
            number = int(key.partition("#")[2])
            row, entry = latest.get(number), entries.get(number)
            step = merge_step(row, head, entry, self.waited(row and row["id"], RESEND_SECONDS))
            if step and self.may_send():
                self.send_merge(key, row if step == "again" else None, head, entry)
        for row in self.rows("WHERE repo = ? AND command = 'deploy'")[-1:]:
            if row["state"] not in UNFINISHED:
                continue
            deploy = answer["deploy"]
            if (row["state"] == "sending" and deploy and deploy["state"] in RUNNING and deploy["sha"] == row["sha"]
                    and deploy["started_at"] != row["seen"]):
                self.update(row, state="sent")  # no answer came, and it arrived
            step = deploy_step(row, deploy, self.has(row["sha"], answer["live"]) is True,
                               self.waited(row["id"], RESEND_SECONDS))
            if step == "done":
                self.update(row, state="done")
            elif step and self.may_send() and self.may_deploy(row, answer):
                self.send(row, "deploy", {"sha": row["sha"], "request": row["request"]})

    def may_deploy(self, row, answer):
        """Whether a deploy may go now, with its row marked `sending`: not while deploys are held, or a release isn't
        confirmed. One never sent is dropped by a hold, as a merge is."""
        with self.controller.lock:
            if self.state()["hold"]:
                if row["state"] == "new":
                    self.update(row, state="dropped")
                return False
            if answer["hold"] is not False:
                return False
            self.update(row, state="sending")
            return True

    def may_send(self):
        """Whether a merge or a deploy may go: not while the repos in project.json have changed under this process."""
        if self.problems is None:
            self.problems = PROJECT.repo_problems()
        return not self.problems

    def stop_or_finish(self, key, row, entry, items, approved, holds, answer):
        """What a PR's newest merge row needs besides a first send: its end, `stop`, or a repeat that wakes the repo for the
        deploy of a PR that has merged."""
        if row["state"] in ("done", "refused", "dropped"):
            return
        state = (items.get(key) or {}).get("state")
        node = ((self.github or {}).get("ledger_prs") or {}).get(key) or {}
        if state in ("merged", "deployed"):
            merge = (node.get("mergeCommit") or {}).get("oid") or items[key].get("merge_sha")
            deploy = answer.get("deploy")
            if (state == "deployed" or not self.deploys or row["state"] == "new"
                    or (deploy and deploy["state"] in ("failed", "unknown") and self.has(merge, deploy["sha"]))):
                self.update(row, state="done")
            elif self.good and self.waited(row["id"], RESEND_SECONDS) and self.may_send():
                self.send(row, "merge", {"pr": row["pr"], "head": row["sha"]})
            return
        if node.get("state") == "MERGED" or (key in approved and key not in holds and node.get("state") != "CLOSED"):
            return
        if row["state"] == "new":
            self.update(row, state="dropped")
        elif row["state"] != "stopped":
            asked = ("stop", row["id"])
            if self.good and asked in self.sent and not (entry and entry["state"] == "waiting"):
                self.update(row, state="stopped")
            elif self.waited(asked, REPEAT_SECONDS):
                self.update(row, state="stopping")
                self.mark(asked)
                self.send(None, "stop", {"pr": row["pr"], "head": row["sha"]})

    def send_merge(self, key, row, head, entry):
        """Save the request, if it's still wanted, and send it."""
        with self.controller.lock:
            if key not in self.controller.current_approvals() or key in self.controller.merge_holds():
                return  # held, or no longer approved, since the plan was made
            seen = entry["since"] if entry and entry["head"] == head else None
            if row is None:
                row = self.insert("merge", pr=int(key.partition("#")[2]), sha=head, by="captain", state="sending", seen=seen)
            elif row["state"] not in ("sending", "sent"):
                self.update(row, seen=seen)
        self.send(row, "merge", {"pr": row["pr"], "head": head})

    def send(self, row, command, fields):
        """One call. row, if it has one, is `sending` before it goes and is settled by the reply."""
        if row is not None:
            if row["state"] != "sending":
                self.update(row, state="sending")
            self.mark(row["id"])
            self.sent.pop(("stop", row["id"]), None)  # one after this is a new one
        try:
            reply = self.call(command, fields)
        except ReleaseRefused as error:
            self.log(f"{command} may not have arrived: {error.why}")
            return
        if reply["accepted"]:
            if row is not None:
                self.update(row, state="sent")
            return
        reason = clip_text(scrub(reply["reason"]), SAID_LIMIT)
        key = f"{self.repo}#{fields['pr']}" if "pr" in fields else None
        what = {"merge": f"to merge {key}", "deploy": f"to deploy {short_sha(fields.get('sha'))}",
                "stop": f"to stop {key}", "hold": f"to {'hold' if fields.get('on') else 'release'} its deploys"}[command]
        subject = f"{key or self.repo} {command} {row['id'] if row is not None else fields.get('head', fields.get('on'))}"
        with self.controller.lock, self.controller.writable_store().transaction():
            if row is not None:
                self.update(row, state="refused", reason=reason)
            self.tell("release-hold" if command == "hold" else "release-refused", subject,
                      f"{self.repo}'s release command refused {what}: {reason}", again=command == "hold")

    # --- what a person asks for ---------------------------------------------------------------

    def standing(self):
        """The last answer, for something that needs a good one. Under the controller's lock."""
        self.controller.writable_store()
        if not self.good:
            raise UsageError(f"{self.repo}'s release command hasn't given a good answer, so it can't be asked for anything new")
        return self.answer()

    def may_retry_merge(self, number, by):
        """The commit Try again on a PR would send, or UsageError: it failed, was refused, or is held with no hold of
        Maestro's. Trakker has one a commit."""
        key = f"{self.repo}#{number}"
        with self.controller.lock:
            answer = self.standing()
            entry = next((one for one in answer["prs"] if one["pr"] == number), None)
            rows = self.rows("WHERE repo = ? AND command = 'merge' AND pr = ?", number)
            row = rows[-1] if rows else None
            if row is not None and row["state"] == "refused":
                sha = row["sha"]
            elif row is not None and (row["state"] == "new" or row["state"] in UNFINISHED
                                      and not tried(entry, row["sha"], row["seen"])):
                raise UsageError(f"{key} is already with {self.repo}'s release command")
            elif entry is not None and entry["state"] in ("failed", "held"):
                sha = entry["head"]
            else:
                raise UsageError(f"{key} hasn't failed, so there's nothing to try again")
            if key not in self.controller.current_approvals():
                raise UsageError(f"{key} has no current approval")
            if key in self.controller.merge_holds():
                raise UsageError(f"{key}'s merge is held")
            if by == "maestro" and has_retried(rows, by, sha):
                raise UsageError(f"Trakker has tried {key} again at {short_sha(sha)}: the next one is the owner's")
        return sha

    def retry_merge(self, number, by):
        with self.controller.lock:
            sha = self.may_retry_merge(number, by)
            self.insert("merge", pr=number, sha=sha, by=by, retry=1, state="new")
        self.wake()
        return f"{self.repo}#{number} will be tried again at {short_sha(sha)}."

    def may_ask_deploy(self, sha, by):
        """UsageError unless a deploy may be asked for now."""
        if self.state()["hold"] or self.answer()["hold"] is not False:
            raise UsageError(f"{self.repo}'s deploys are held")
        rows = self.rows("WHERE repo = ? AND command = 'deploy'")
        if rows and rows[-1]["state"] in UNFINISHED:
            raise UsageError(f"{self.repo} has been asked to deploy {short_sha(rows[-1]['sha'])} already")
        if by == "maestro" and not self.setting.get("unlimited_retries") and has_retried(rows, by, sha):
            raise UsageError(f"Trakker has tried {self.repo}'s {short_sha(sha)} again: the next one is the owner's")

    def ask_deploy(self, sha, by, retry):
        """Save a deploy, for retry_deploy and request_deploy. Under the controller's lock."""
        self.may_ask_deploy(sha, by)
        deploy = self.answer()["deploy"]
        self.insert("deploy", sha=sha, by=by, retry=retry, request=uuid.uuid4().hex, state="new",
                    seen=deploy["started_at"] if deploy else None)
        self.wake()

    def may_retry_deploy(self, sha, by):
        """The commit Try again on the latest deploy would send, or UsageError. One whose end isn't known is the owner's alone."""
        with self.controller.lock:
            deploy = self.standing().get("deploy")
            if by == "maestro" and deploy and len(sha) >= 7 and deploy["sha"].startswith(sha):
                sha = deploy["sha"]  # Trakker's items name it by its first digits
            if not deploy or deploy["sha"] != sha or deploy["state"] not in ("failed", "unknown"):
                raise UsageError(f"{self.repo}'s latest deploy isn't a failed one of {short_sha(sha)}")
            if by == "maestro" and deploy["state"] == "unknown":
                raise UsageError(f"whether {self.repo}'s {short_sha(sha)} went live isn't known: trying it again is the "
                                 "owner's")
            self.may_ask_deploy(sha, by)
        return sha

    def retry_deploy(self, sha, by):
        with self.controller.lock:
            sha = self.may_retry_deploy(sha, by)
            self.ask_deploy(sha, by, 1)
        return f"{self.repo}'s {short_sha(sha)} will be deployed again."

    def main_sha(self):
        return (((self.github or {}).get("production") or {}).get(self.repo) or {}).get("main_sha")

    def may_request_deploy(self, sha):
        """UsageError unless the owner may ask for main, sha as the page showed it, to be deployed."""
        with self.controller.lock:
            answer = self.standing()
            if not self.deploys:
                raise UsageError(f"{self.repo} never deploys")
            main = self.main_sha()
            if main != sha:
                self.wake()  # to read GitHub again: the page may have the newer main
                raise Stale(f"{self.repo}'s main is at {short_sha(main)}, not {short_sha(sha)}" if main else
                            f"{self.repo}'s main couldn't be read")
            deploy = answer["deploy"]
            if deploy and deploy["state"] in RUNNING:
                raise UsageError(f"{self.repo} is deploying {short_sha(deploy['sha'])} now")
            if sha == answer["live"] or (deploy and deploy["sha"] == sha):
                raise UsageError(f"{short_sha(sha)} is {'live' if sha == answer['live'] else 'the latest deploy'} already")
            self.may_ask_deploy(sha, "owner")

    def request_deploy(self, sha):
        """The owner's Request deploy, of main as the page showed it."""
        with self.controller.lock:
            self.may_request_deploy(sha)
            self.ask_deploy(sha, "owner", 0)
        return f"{self.repo} will deploy {short_sha(sha)}."

    def set_hold(self, on):
        """The owner's Hold deploys, or Release. It needs no good answer: it's a safety catch."""
        if not self.deploys:
            raise UsageError(f"{self.repo} never deploys")
        with self.controller.lock:
            self.controller.writable_store().update("repo_state", self.state()["id"], hold=int(on), hold_pressed=now_utc())
            self.sent.pop(("hold", bool(on)), None)
        self.wake()
        return f"{self.repo}'s deploys will be {'held' if on else 'released'} once it confirms."

    # --- the page's row ---------------------------------------------------------------------------

    def shown(self, items, approved):
        """The repo's row in the page's Releases panel, for the owner API's state (docs/owner-api.md). It offers what the
        same checks would take. Under the controller's lock, and it reads only what's saved."""
        state, answer = self.state(), self.answer()
        prs = self.shown_prs(items, approved, answer)
        deploy, asked = answer["deploy"], (self.rows("WHERE repo = ? AND command = 'deploy'") or [None])[-1]
        again = main = refused = None
        if deploy and offered(self.may_retry_deploy, deploy["sha"], "owner"):
            again = deploy["sha"]
        if any(pr["state"] == "merged" for pr in prs) and offered(self.may_request_deploy, self.main_sha()):
            main = self.main_sha()
        if asked and asked["state"] == "refused" and asked["sha"] == (again if asked["retry"] else main):
            refused = asked["reason"]
        if asked and asked["state"] in UNFINISHED and not (deploy and deploy["started_at"] != asked["seen"]):
            latest = {"state": "waiting", "detail": "asked for, not started yet"}  # status hasn't said anything since
        else:
            latest = said(deploy) if deploy and deploy["state"] != "live" else None
        since = parse_ts(state["answered_at"]) if state["answered_at"] else None
        age = ((parse_ts(now_utc()) - since).total_seconds() if since else time.monotonic() - self.started)
        states = {pr["state"] for pr in prs} | ({latest["state"]} if latest else set())
        return {"repo": self.repo,
                "state": "failed" if states & {"failed", "unknown"} else "no-answer" if age >= TELL_SECONDS
                else "working" if states & set(RUNNING) else "quiet",
                "prs": prs, "deploy": latest and {**latest, "try_again": again}, "refused": refused, "request_deploy": main,
                "hold": self.shown_hold(state, answer), "answered_at": state["answered_at"],
                "late": age >= AGE_SECONDS, "problem": self.problem if age >= AGE_SECONDS else None}

    def shown_prs(self, items, approved, answer):
        """Each PR sent or merged that isn't live, with its state. One that lost its approval or was closed has left."""
        entries = {entry["pr"]: entry for entry in answer["prs"]}
        rows = {row["pr"]: row for row in self.rows("WHERE repo = ? AND command = 'merge'")}
        nodes = (self.github or {}).get("ledger_prs") or {}
        merged = {int(key.partition("#")[2]) for key, record in items.items()
                  if self.deploys and record.get("state") == "merged" and key.startswith(f"{self.repo}#")}
        found = []
        for number in sorted({*entries, *rows, *merged}):
            key = f"{self.repo}#{number}"
            row, entry = rows.get(number), entries.get(number)
            if number in merged:
                found.append({"pr": number, "state": "merged", "since": items[key].get("state_since")})
                continue
            if key not in approved or (nodes.get(key) or {}).get("state") in ("MERGED", "CLOSED"):
                continue
            if row and (row["state"] == "new" or row["state"] in UNFINISHED and not (
                    entry and entry["head"] == row["sha"] and entry["since"] != row["seen"])):
                found.append({"pr": number, "state": "waiting"})  # status hasn't said anything since it was sent
            elif row and row["state"] == "refused":
                found.append({"pr": number, "state": "failed", "reason": row["reason"]})
            elif entry:
                found.append({"pr": number, **said(entry)})
        return [{**pr, "try_again": pr["state"] in ("failed", "held") and offered(self.may_retry_merge, pr["pr"], "owner")}
                for pr in found]

    def shown_hold(self, state, answer):
        """Where the deploy hold stands: "held" or "off" once the repo confirms it, "holding" or "releasing" while Maestro
        is still sending it."""
        if not self.deploys:
            return None
        pending = hold_pending(state, answer) if state["answer"] else bool(state["hold_pressed"])
        return ("holding" if pending else "held") if state["hold"] else ("releasing" if pending else "off")

    # --- the store, and small things ------------------------------------------------------------

    def state(self):
        with self.controller.lock:
            store = self.controller.writable_store()
            found = store.rows("repo_state", "WHERE repo = ?", (self.repo,))
            if not found:
                store.insert("repo_state", repo=self.repo)
                found = store.rows("repo_state", "WHERE repo = ?", (self.repo,))
        return found[0]

    def answer(self):
        """The last good answer. One that says nothing, before the first."""
        saved = self.state()["answer"]
        return {"live": None, "deploy": None, "hold": None, **(json.loads(saved) if saved else {"prs": []})}

    def rows(self, where, *params):
        with self.controller.lock:
            return self.controller.writable_store().rows("repo_requests", where, (self.repo, *params))

    def insert(self, command, **fields):
        now = now_utc()
        with self.controller.lock:
            row_id = self.controller.writable_store().insert("repo_requests", repo=self.repo, command=command, created=now,
                                                             updated=now, **fields)
            return self.controller.store.rows("repo_requests", "WHERE id = ?", (row_id,))[0]

    def update(self, row, **fields):
        with self.controller.lock:
            self.controller.writable_store().update("repo_requests", row["id"], updated=now_utc(), **fields)
        row.update(fields)

    def tell(self, kind, subject, text, item=None, worker=None, again=False):
        """Trakker's item, and with worker that session's message, once for each subject. again: once each time it comes
        back after it was settled."""
        store = self.controller.writable_store()
        if again and kind == "release-answer":
            self.settle(kind, [subject])  # another problem than the last one
        said = store.rows("attention", "WHERE kind = ? AND subject = ?" + (" AND resolved IS NULL" if again else ""),
                          (kind, subject))
        if said:
            return
        with store.transaction():
            store.add_attention(kind, subject, text, notice_kind=kind.replace("-", "_"))
            if worker:
                store.add_outbox("worker", text, recipient=worker, item=item)
        self.controller.sender_wakeup.set()  # it waits for the controller's lock, so for the commit

    def settle(self, kind, standing=()):
        """Resolve this repo's items of a kind that no longer stand."""
        with self.controller.lock:
            store = self.controller.writable_store()
            for row in store.rows("attention", "WHERE kind = ? AND resolved IS NULL", (kind,)):
                if row["subject"].partition(" ")[0].partition("#")[0] == self.repo and row["subject"] not in standing:
                    store.update("attention", row["id"], resolved=now_utc())

    def mark(self, what):
        self.sent[what] = time.monotonic()

    def waited(self, what, seconds):
        return what not in self.sent or time.monotonic() - self.sent[what] >= seconds

    def lasted(self, what, wrong):
        """Whether what has been wrong for TELL_SECONDS, counted from the first look that found it so."""
        if not wrong:
            self.since.pop(what, None)
            return False
        return time.monotonic() - self.since.setdefault(what, time.monotonic()) >= TELL_SECONDS

    def has(self, sha, later):
        """Whether the commit later contains sha: True, False, or None when GitHub can't say."""
        if not sha or not later:
            return None
        if self.contained.get((sha, later)) is None:
            self.contained[(sha, later)] = production_holds(GitHub(), self.repo, sha, {"prod_sha": later})
        return self.contained[(sha, later)]

    # --- the dry run --------------------------------------------------------------------------

    def run_dry(self, emit):
        """One pass on the copy in memory. Its status is read, and proc refuses every other command, which the dry run
        lists."""
        try:
            self.pass_once()
        except (StoreError, UsageError) as error:
            emit({"step": "release", "repo": self.repo, "why": str(error)})
            return
        emit({"step": "release", "repo": self.repo, "answered": self.good, "status": self.answer(),
              "would_send": [{name: row[name] for name in ("command", "pr", "sha")}
                             for row in self.rows("WHERE repo = ? AND state = 'sending'")]})


def hold_pending(state, answer):
    """Whether the repo has yet to confirm the deploy hold, or its release, since it was last pressed."""
    return bool(state["hold_pressed"]) or answer["hold"] != bool(state["hold"])


def offered(check, *args):
    try:
        check(*args)
    except UsageError:
        return False
    return True


def said(entry):
    """A status entry's state and words, for the page."""
    return {name: entry[name] for name in ("state", "detail", "reason", "log") if entry.get(name)}


def log_words(entry):
    return f" (log: {entry['log']})" if entry.get("log") else ""
