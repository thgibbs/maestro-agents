"""Host-only repair drill. No socket op, shell arguments or live controller connection.

The supervisor supplies fresh facts, train why, Actions list/view evidence and an audit sink.
The agent can name only an operation, a wave and reason, or a deploy run number.
"""
import os
import tempfile
import time

from . import ledger
from .common import OWNER, REPO_NAMES, parse_ts
from .facts import reconcile_plan
from .ledger import FULL_SHA, fold
from .trainstate import wave_state


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


class ScratchRepair:
    def __init__(self, controller, github, why, actions, audit, gh):
        root = os.path.realpath(tempfile.gettempdir())
        check(not controller.loop_enabled and controller.socket_path is None and
              os.path.commonpath([root, os.path.realpath(controller.db)]) == root, "offline scratch controller only")
        self.controller = controller
        self.gh = gh
        self.github, self.why, self.actions, self.audit = github, why, actions, audit
        self.preview = None
        self.unknown = False

    def evidence(self):
        check(ledger.EVENT_SOURCE == self.controller.event_source, "wrong controller")
        check(not self.unknown, "inspect the prior outcome first")
        check(not self.controller.halted and not self.controller.stopping.is_set(), "controller unavailable")
        cite = self.why()
        check(isinstance(cite, str) and cite.strip(), "read the failure evidence first")
        return cite

    def plan(self):
        rows = self.controller.writable_store().events()
        items, aliases = fold([e for _, e in rows if e["kind"] == "item"])
        trains = [e for _, e in rows if e["kind"] == "train"]
        ids = {aliases.get(e["item"], e["item"]): i for i, e in rows if e["kind"] == "item"}
        proof = self.github()
        check(not proof.get("errors"), "production proof unavailable")
        events, _ = reconcile_plan(items, aliases, trains, proof, by="captain", reconciled=True)
        keys = {}
        for event in events:
            key = event["item"]
            sha = (proof["ledger_prs"][key].get("mergeCommit") or {}).get("oid")
            if isinstance(sha, str) and FULL_SHA.fullmatch(sha) and items[key].get("merge_sha") in (None, sha):
                keys[key] = (ids[key], items[key]["state"], sha)
        return keys, events

    def remember(self, kind, values):
        self.preview = kind, values, time.monotonic() + 60

    def take(self, kind):
        preview, self.preview = self.preview, None
        check(preview and preview[0] == kind and time.monotonic() < preview[2], "fresh matching preview required")
        return preview[1]

    def preview_reconcile(self):
        with self.controller.lock:
            self.preview = None
            self.evidence()
            keys, _ = self.plan()
            self.remember("reconcile", keys)
            return dict(keys)

    def reconcile(self):
        with self.controller.lock:
            expected = self.take("reconcile")
            cite = self.evidence()
            current, events = self.plan()
            chosen = [e for e in events if e["item"] in expected and current.get(e["item"]) == expected[e["item"]]]
            written = [e["item"] for e in chosen]
            if chosen:
                self.unknown = True
                self.controller.commit(chosen)
                self.audit(f"train_repair reconcile {', '.join(written)} (cite: {cite})")
                self.unknown = False
            return {"written": written, "skipped": sorted(set(expected) - set(written))}

    def wave_request(self, wave, reason, dry):
        # The controller checks deploy runs. A live merge may have no deploy run yet.
        current = wave_state(e for _, e in self.controller.writable_store().events() if e["kind"] == "train")
        check(not current or current["wave"] != wave or current["finished"], "wave is still merging")
        result = self.controller.op_abandon({"fields": dict(wave=wave, reason=reason, by="maestro", dry_run=dry)})
        check(result["ok"], result.get("error"))
        return result["line"]

    def preview_abandon(self, wave, reason):
        with self.controller.lock:
            self.preview = None
            self.evidence()
            line = self.wave_request(wave, reason, True)
            self.remember("abandon", (wave, reason, self.controller.store.last_event_id()))
            return line

    def abandon(self, wave, reason):
        with self.controller.lock:
            expected = self.take("abandon")
            cite = self.evidence()
            check(expected == (wave, reason, self.controller.store.last_event_id()), "wave or reason changed")
            self.wave_request(wave, reason, True)
            self.unknown = True
            line = self.wave_request(wave, reason, False)
            self.audit(f"train_repair abandon wave {wave} (cite: {cite})")
            self.unknown = False
            return line

    def check_actions(self, row):
        """Require a readable history predating the attempt as well as the host's explicit negative proof."""
        repo = f"{OWNER}/{REPO_NAMES[row['repo']]}"
        fields = ["--repo", repo, "--json", "databaseId,headSha,status,updatedAt"]
        cutoff = parse_ts(row["created"])
        history = self.gh(["gh", "run", "list", "--commit", row["sha"], "--limit", "100", *fields])
        check(cutoff and isinstance(history, list) and 0 < len(history) < 100, "incomplete Actions history")
        for run in history:
            check(isinstance(run, dict) and type(run.get("databaseId")) is int and run["databaseId"] > 0
                  and run.get("headSha") == row["sha"] and run.get("status") == "completed"
                  and (parse_ts(run.get("updatedAt")) or cutoff) < cutoff, "possible Actions run")
            view = self.gh(["gh", "run", "view", str(run["databaseId"]), *fields])
            check(view == run, "Actions evidence changed")

    def confirm_deploy(self, run):
        with self.controller.lock:
            self.preview = None
            cite = self.evidence()
            check(type(run) is int and 1 <= run < 10**9, "invalid run")
            rows = self.controller.store_rows("deploy_runs", "WHERE id = ?", (run,))
            check(rows and rows[0]["state"] == "ambiguous", "not an ambiguous deploy")
            row = rows[0]
            evidence = self.actions(row["repo"], run, row["sha"], row["created"])
            check(isinstance(evidence, dict) and evidence.get("run") == run and evidence.get("repo") == row["repo"]
                  and evidence.get("sha") == row["sha"] and evidence.get("complete") is True
                  and evidence.get("started") is False, "Actions does not prove nothing started")
            self.check_actions(row)
            self.unknown = True
            result = self.controller.op_confirm_deploy({"fields": dict(run=run, by="maestro")})
            if result["ok"]:
                self.audit(f"train_repair confirm-deploy {run} (cite: {cite})")
            self.unknown = False
            check(result["ok"], result.get("error"))
            return result["line"]
