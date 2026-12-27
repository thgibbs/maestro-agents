"""Scratch-only Rex supervisor. No launch command, owner operations or live delivery.

One trusted host per scratch project. Pending and active records, the generation
and lock live only in that process. Losing the host loses all authority. The
SQLite name and Rex labels are display data and never inputs to authorization.
"""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import secrets
import subprocess
import sys
import threading
from time import monotonic


class Refused(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def peer_parent(conn):
    """Darwin LOCAL_PEERPID. A caller never supplies its pid, parent or thread."""
    require(sys.platform == "darwin", "Rex peer credentials unavailable")
    try:
        peer = conn.getsockopt(0, 2)
        require(peer > 1, "unknown peer")
        return int(subprocess.check_output(["/bin/ps", "-p", str(peer), "-o", "ppid="], timeout=2))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise Refused("cannot confirm peer") from error


# Only the trusted host binds this during a checked call. Never derive it from
# an environment, session file, caller-supplied role or shared registration.
_current = ContextVar("trakker", default=None)
_observer = ContextVar("trakker_observer", default=None)


def current():
    host = _current.get()
    return host.identity() if host else None


def protected():
    """Exclusion only. Keep the block and pid out of worker discovery even before the hook and after revocation."""
    host = _observer.get()
    return (host.active or host.launch) if host else None


def registration():
    host = _observer.get()
    return host.target("forwarder") if host and host.active else None


def rollout_ok(codex, record, rows):
    thread, cwd = record["sessionId"], record["cwd"]
    path = codex.find_transcript(thread)
    if not path or path != record.get("transcriptPath") or os.path.realpath(path) != path:
        return False
    try:
        with open(path, encoding="utf-8") as stream:
            rows.extend(json.loads(line) for line in stream)
    except (OSError, ValueError, RecursionError):
        return False
    if not rows or not all(isinstance(r, dict) and isinstance(r.get("payload"), dict) for r in rows):
        return False
    meta = rows[0]["payload"]
    if rows[0].get("type") != "session_meta" or meta.get("id") != thread or meta.get("cwd") != cwd:
        return False
    turns = [r["payload"] for r in rows if r.get("type") == "turn_context"]
    if not turns or not all(codex.coordinator_context_ok(turn, cwd) for turn in turns):
        return False
    for turn in turns:
        mode = turn.get("collaboration_mode", "default")
        if (mode.get("mode") if isinstance(mode, dict) else mode) != "default":
            return False
    for row in rows:
        payload = row["payload"]
        if payload.get("type") in ("function_call", "custom_tool_call"):
            tool = str(payload.get("name", "")).split(".")[-1].split("__")[-1]
            if tool in ("request_user_input", "request_user_input_async", "send_message_to_user_async",
                        "AskUserQuestion"):
                return False
    receipt = next((i for i, r in enumerate(rows) if codex.prompt_row(r)), None)
    return (receipt is not None and codex.prompt_row(rows[receipt])[0] == "$maestro"
            and any(codex.skill_loaded(r, "maestro") for r in rows[receipt + 1:])
            and not any(codex.skill_loaded(r, "maestro-worker") for r in rows))


def scratch(api):
    home = Path(api.home()).resolve()
    root = Path(api.project_root()).resolve()
    require(api.launch_scratch_state() and api.project_name() == "maestro"
            and home != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve() and root.is_relative_to(home),
            "disposable HOME and project stores required")
    return root


class Host:
    def __init__(self, api):
        self.api = api
        self.lock = threading.RLock()
        self.root = self.launch = self.active = None
        self.revoked = self.reopen = False
        self.resume_thread = self.repair = None
        self.named = False
        self.policy = self.last_reload = self.pending_thread = None
        self.load_policy = self.startup_step = None
        self.steps, self.needs = {}, []

    def start(self, session, spawn):
        """spawn is the trusted scratch Rex runner, returning the new pid/start/block, never hook data."""
        a = self.api
        with self.lock:
            root = scratch(a)
            require(self.root in (None, root), "changed scratch project")
            self.root = root
            require(a.read_registration()[0] is None, "a registered coordinator is still running")
            require(not self.launch and not self.revoked, "already launched")
            require(a.terminal_kind() == "rex" and a.session_id_ok(session), "Rex only")
            cwd = a.project_launch_cwd()
            require(a.project_name() == "maestro" and cwd and a.project_for(cwd, a.project_roots()) == ("maestro", None),
                    "ambiguous or unsupported project")
            before = a.read_terminals()
            require(before["ok"], "cannot check existing terminals")
            deadline = monotonic() + 60
            argv = a.launch_run_argv(session, "Trakker startup", cwd, a.CODEX.coordinator_argv())
            pid, start, block = spawn(argv)
            require(pid > 1 and start and a.block_id_ok(block) and pid not in before["codex_by_pid"]
                    and not any(row["block"] == block for row in before["labels"]), "expected a new Rex process")
            self.launch = dict(project="maestro", agent="codex", backend="rex", pid=pid, proc_start=start,
                               rex_session=session, block=block, cwd=cwd, model="gpt-6.3-astra", effort="medium")
            self.deadline = deadline

    def _require_identity(self, matches, reason):
        # Missing evidence refuses one request. Only a confirmed change retires the generation.
        if not matches:
            if self.active:
                self.revoked = self.reopen = True
            raise Refused(reason)

    def _verify(self):
        a, p = self.api, self.launch
        require(p and not self.revoked and (self.active or monotonic() < self.deadline), "no current launch")
        require(a.project_name() == p["project"] and a.terminal_kind() == "rex"
                and a.project_for(p["cwd"], a.project_roots()) == (p["project"], None), "wrong project or backend")
        require(scratch(a) == self.root, "project folder changed")
        pid = p["pid"]
        rex = a.read_terminals()
        block = rex["codex_by_pid"].get(pid)
        require(rex["ok"] and block, "cannot verify Rex owner")
        self._require_identity(block["block"] == p["block"] and block["rex_session"] == p["rex_session"],
                               "Rex owner changed")
        commands = a.process_commands({pid})
        program, _, args = (commands or {}).get(pid, "").partition(" ")
        expected = a.CODEX.coordinator_argv(self.resume_thread)
        require(os.path.basename(program) == expected[0] and args == " ".join(expected[1:]),
                "unexpected coordinator command")
        records = a.CODEX.read_records(a.MAX_PID)
        record = next((r for r in records if r["pid"] == pid), None)
        require(record and "appServer" not in record and record.get("rexSession") == p["rex_session"]
                and record["rexBlock"] == p["block"] and record["cwd"] == p["cwd"]
                and record["procStart"] == p["proc_start"], "waiting for matching hook")
        sid = record["sessionId"]
        self._require_identity(self.pending_thread in (None, sid), "thread changed")
        matches = [r for r in records if r["sessionId"] == sid]
        starts = a.process_start_times({r["pid"] for r in matches})
        alive = a.liveness(record, starts)["alive"]
        require(alive is not None, "cannot verify process")
        if not alive:
            if self.active:
                self.revoked = True
            raise Refused("stale process")
        require(all(
            r is record or r["pid"] not in starts for r in matches), "stale or duplicate thread")
        target = dict(p, session_id=sid, block=block)
        try:
            queue = a.store_read(lambda reader: a.read_agent_lineage_snapshot(target, reader))
        except a.QueueRefused as error:
            raise Refused("worker or unreadable queue") from error
        require(not queue["error"] and not a.worker_controlled(target, queue), "worker or unreadable queue")
        rows = []
        require(rollout_ok(a.CODEX, record, rows), "unverified rollout")
        if self.resume_thread:
            path, offset, digest = self.prior
            require(sid == self.resume_thread and record["transcriptPath"] == path, "not the previous thread")
            raw = Path(path).read_bytes()
            require(hashlib.sha256(raw[:offset]).digest() == digest, "old rollout changed")
            fresh = rows[raw[:offset].count(b"\n"):]
            prompt = next((i for i, row in enumerate(fresh) if a.CODEX.prompt_row(row)), None)
            require((self.active or record.get("source") == "resume") and prompt is not None
                    and a.CODEX.prompt_row(fresh[prompt])[0] == expected[-1]
                    and any(r.get("type") == "turn_context" for r in fresh)
                    and any(a.CODEX.skill_loaded(r, "maestro") for r in fresh[prompt + 1:]),
                    "missing successor reload evidence")
        self._require_identity(record.get("source") != "clear", "clear requires a new launch")
        require(record.get("source") in ("startup", "resume", "compact") and record.get("updatedAt"),
                "missing hook evidence")
        self.stamp = (sid, record["transcriptPath"], record.get("source"), record.get("updatedAt"),
                      sum(row.get("type") == "compacted" for row in rows))
        holders, problem = a.coordinator_holders(target, rex)
        require(not problem and not holders, "coordinator name unavailable")
        titles = a.CODEX.thread_names(r["sessionId"] for r in records)
        require(titles.get(sid) and list(titles.values()).count(titles[sid]) == 1, "ambiguous footer title")
        box, problem = a.capture_box(block, agent="codex")
        require(box is not None and not problem, "unverified live thread")
        self._require_identity(not a.CODEX.footer_problem(box, titles[sid]), "thread footer changed")
        self.screen = block, box
        return record, target

    def prime(self):
        """The trusted scratch hook must deliver the full read even when only the pointer fits."""
        with self.lock, self.observer():
            self.policy = None
            self.needs = ["policy"]
            a = self.api
            record, _ = self._verify()
            self.pending_thread = record["sessionId"]
            stamp = self.stamp
            if self.last_reload and self.last_reload[-1] != stamp[-1]:
                require(stamp[2] == "compact" and stamp[3] != self.last_reload[3], "waiting for compact hook")
            root = Path(__file__).resolve().parent.parent
            docs = ["SKILL.md", "references/authority.md", "references/messaging.md",
                    "references/events.md", "references/releases.md", "references/continuity.md"]
            try:
                texts = [(root / name).read_text(encoding="utf-8") for name in docs]
            except (OSError, UnicodeError) as error:
                raise Refused(f"cannot read policy: {error}") from error
            require(all(text.strip() for text in texts), "empty policy")
            rules, problem = a.read_rules("maestro")
            require(not problem, problem)
            learned = a.start_step(["learned"], a.cmd_learned, add=None, replace=None, remove=None)
            require(not learned.get("code") and "result" in learned, learned.get("error", "Learned unavailable"))
            owner = a.owner_view()
            policy = "\n".join([*texts, json.dumps(dict(owner=owner, coordinator=a.coordinator_name(), rules=rules,
                learned=learned["result"]["lines"]), ensure_ascii=False)])
            prompt = policy if len(policy.encode()) <= a.CODEX_HOOK_BUDGET else (
                "Trakker: reload the complete skill, authority, rules and Learned list before acting.")
            require(self.load_policy and self.load_policy(prompt, policy) is True, "policy read not confirmed")
            self._verify()
            require(self.stamp == stamp, "hook changed during reload")
            self.steps["owner"] = owner
            self.policy = self.last_reload = stamp
            self.capability = secrets.token_hex(32)
            self.needs = []

    def _startup(self):
        a = self.api
        if self.policy != self.stamp:
            self.prime()
        with self.observer():
            for name in ("seats", "context", "checkpoint", "resume", "eligible", "after_restart"):
                if name in self.steps:
                    continue
                self.needs = [name]
                self._verify()
                require(self.stamp == self.policy, "reload policy")
                if name == "context":
                    result = a.start_context("maestro")
                    require(not result["problems"], str(result["problems"]))
                elif name in ("checkpoint", "seats"):
                    if name == "checkpoint":
                        step = a.start_step(["checkpoint", "--restore"], a.cmd_checkpoint, save=False,
                                            restore=True, text=None)
                    else:
                        step = a.start_step(["seat"], a.seat_read, name=None, model=None, effort=None,
                                            no_pair=False, idle=None, owner_said=None)
                    require(not step.get("code") and "result" in step, step.get("error", name))
                    result = step["result"]
                else:
                    # No live service restarts, terminal actions or resume relays during the drill.
                    require(self.startup_step and self.startup_step(name) is True, f"{name} failed")
                    result = True
                self.steps[name] = result
            self.needs = []

    def register(self):
        with self.lock:
            require(not self.active, "already registered")
            self._verify()
            require(self.api.read_registration()[0] is None, "another coordinator registered during launch")
            self._startup()
            record, _ = self._verify()
            require(self.stamp == self.policy, "policy changed")
            require(self.api.read_registration()[0] is None, "competing registration")
            require(monotonic() < self.deadline, "launch expired")
            if self.resume_thread:
                with journal(self.api) as (_, state):
                    require(state["mode"] == "paused" and state.get("generation") == self.launch["predecessor"]
                            and not state["claim"], "registration changed during recovery")
            self.active = dict(self.launch, session_id=record["sessionId"], id=secrets.token_hex(16))
            self.capability = secrets.token_hex(32)
            self.repair_name()
            return deepcopy(self.active)

    def identity(self):
        with self.lock:
            require(self.active and not self.revoked, "no active coordinator")
            record, _ = self._verify()
            if self.policy != self.stamp:
                self.policy = None
                raise Refused("reload policy")
            return record

    @contextmanager
    def observer(self):
        token = _observer.set(self)
        try:
            yield
        finally:
            _observer.reset(token)

    @contextmanager
    def caller(self):
        with self.lock, self.observer():
            self.identity()
            token = _current.set(self)
            try:
                yield
            finally:
                _current.reset(token)

    def repair_name(self):
        a = self.api
        with self.caller():
            sid = self.active["session_id"]

            def remember(conn):
                name = a.ROLE_NAME
                a.write_session_name_row(conn, "codex", sid, name, a.iso(a.now_utc()))
                key = ("codex", sid)
                entry = dict(agent="codex", session_id=sid, name=name, role="coordinator",
                             started_at=None, ended_at=None)
                a._write_token_delta(conn, {key: entry}, {}, [], [], {}, {key: "ok"})

            a.store_write(remember)
            _, target = self._verify()
            block = target["block"]
            entry = a.coordinator_entry()
            label, error = a.block_label(block)
            require(not error, "cannot read Rex label")
            wanted = a.label_text(entry)
            if label != wanted:
                _, error = a.name_write(a.label_argv(block, wanted), a.ROLE_NAME, typing=False, target=target)
                require(not error, "cannot label Rex block")
                observed, error = a.block_label(block)
                require(not error and observed == wanted, "Rex label did not stick")
            window = a.set_window_label(block["rex_session"], block["block"], entry,
                                        allowed=[label] if label else (), target=target)
            require(window.get("result") in ("set", "unchanged", "by_hand"), "cannot label Rex window")
            self.named = True

    def target(self, sender):
        """Read only. Neither sender can choose a target from a shared file."""
        require(sender in ("page", "forwarder"), "unknown sender")
        with self.lock:
            self.identity()
            require(self.named, "repair coordinator name")
            return deepcopy(self.active)

    def request(self, conn, generation, data):
        """The entire scratch command surface. No shell, configuration, paths or arbitrary CLI dispatch."""
        with self.lock:
            require(self.active and self.named and secrets.compare_digest(self.capability, generation)
                    and peer_parent(conn) == self.active["pid"], "denied")
            with self.caller():
                if data == b"status":
                    return {k: self.active[k] for k in ("project", "agent", "session_id", "backend")}
                require(self.repair is not None and self.api.launch_scratch_state(), "denied")
                with journal(self.api) as (_, state):
                    require(state["mode"] == "reading" and state["generation"] == self.active["id"]
                            and not state["claim"], "delivery not settled")
                    return self._repair(data)

    def _repair(self, data):
        try:
            fields = json.loads(data.decode("utf-8"), object_pairs_hook=self.api.trakker_fields)
        except (ValueError, RecursionError) as error:
            raise Refused("invalid request") from error
        require(isinstance(fields, dict), "invalid request")
        op = fields.pop("op", None)
        if op == "preview-reconcile" and not fields:
            return self.repair.preview_reconcile()
        if op == "reconcile" and not fields:
            return self.repair.reconcile()
        if op == "confirm-deploy" and fields.keys() == {"run"} and type(fields["run"]) is int:
            return self.repair.confirm_deploy(fields["run"])
        if op in ("preview-abandon", "abandon") and fields.keys() == {"wave", "reason"}:
            require(type(fields["wave"]) is int and isinstance(fields["reason"], str), "invalid wave")
            action = self.repair.preview_abandon if op == "preview-abandon" else self.repair.abandon
            return action(fields["wave"], fields["reason"])
        raise Refused("denied")

    def serve_one(self, conn):
        """One bounded request per accepted Unix connection. Return whether the reply was written."""
        conn.settimeout(3)
        try:
            with conn.makefile("rb") as stream:
                frame = stream.read(4097)
            require(len(frame) <= 4096, "oversized frame")
            token, _, operation = frame.partition(b" ")
            response = json.dumps(self.request(conn, token.decode("ascii"), operation)).encode()
        except (Refused, ValueError, OSError):
            response = b"denied"
        try:
            conn.sendall(response)
        except OSError:
            return False
        return True


JOURNAL = "trakker-delivery.json"


@contextmanager
def journal(api, *, initialize=False, legacy=False, freeze=None):
    """The lock survives atomic journal replacement and preference reset. Missing state after enrollment holds."""
    folder = lock = target = None
    initialize = initialize or freeze is not None
    try:
        try:
            project = api.project_name()
            # Only maestro can enroll. Pin its directory even before the first journal exists,
            # so enrollment cannot pass a legacy sender between the check and the paste.
            folder = api.open_folder(api.project_root(), create=initialize or (legacy and project == "maestro"),
                                     extra=(project,))
            if initialize or legacy:
                fcntl.flock(folder, (fcntl.LOCK_EX if initialize else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            # A refused first freeze must not leave even a lock file signalling enrollment.
            if freeze is not None:
                target, busy = api.take_target_lock(freeze["session_id"], freeze["block"])
                require(not busy, "another sender")
                current, error = api.read_registration()
                require(not error and current == freeze, "legacy registration moved")
            try:
                lock = api.open_own(JOURNAL + ".lock", os.O_RDWR, folder)
            except FileNotFoundError:
                if not initialize:
                    raise
                lock = api.open_own(JOURNAL + ".lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, folder)
                api.write_atomic(folder, JOURNAL, json.dumps({"mode": "paused", "claim": None}), replace=False)
        except FileNotFoundError:
            if legacy and ((folder is None and project != "maestro") or
                           (folder is not None and not os.path.lexists(os.path.join(api.project_root(), project, JOURNAL)))):
                yield None
                return
            raise
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with os.fdopen(api.open_own(JOURNAL, os.O_RDONLY, folder), encoding="utf-8") as stream:
            state = json.load(stream)
        require(isinstance(state, dict) and state.get("mode") in ("paused", "legacy", "reading", "snapshot")
                and "claim" in state, "invalid delivery record")
        yield folder, state
    finally:
        if lock is not None:
            os.close(lock)
        if target is not None:
            api.drop_relay_lock(target)
        if folder is not None:
            os.close(folder)


@contextmanager
def legacy_gate(api):
    with ExitStack() as stack:
        try:
            pair = stack.enter_context(journal(api, legacy=True))
        except (OSError, ValueError, Refused, RecursionError):
            yield "protected delivery state unavailable"
            return
        if pair and (pair[1]["mode"] != "legacy" or pair[1]["claim"] is not None):
            yield "managed delivery held for reconciliation"
        else:
            yield None


class Delivery:
    """One in-flight claim across all scratch writers. Only trusted host adapters supply the write callbacks."""

    Refused = Refused

    class NotAttempted(Refused):
        """The paste adapter proved that no write process started."""

    def __init__(self, host):
        self.host, self.api = host, host.api
        if host.root is None:
            host.root = scratch(self.api)
        require(scratch(self.api) == host.root, "scratch only")
        self.api.check_trakker_folder()

    def journal(self, *, initialize=False, freeze=None):
        require(scratch(self.api) == self.host.root, "project folder changed")
        self.api.check_trakker_folder()
        return journal(self.api, initialize=initialize, freeze=freeze)

    def save(self, folder, state):
        self.api.write_atomic(folder, JOURNAL, json.dumps(state))

    def reading(self, generation):
        with self.host.lock:
            active = self.host.target("forwarder")
            require(active["id"] == generation, "stale reader")
            with self.journal(initialize=True) as (folder, state):
                require(state["mode"] == "paused" and not state["claim"] and
                        (not self.host.resume_thread or state["generation"] == active["predecessor"]),
                        "unresolved delivery")
                if state.get("pid") is not None:
                    require(self.api.process_start_times({state["pid"]}) == {}, "prior process still present")
                state.pop("resume_waiting", None)
                state.pop("legacy_key", None)
                state.update(mode="reading", generation=generation, pid=active["pid"])
                self.save(folder, state)

    def page_session(self):
        """A scratch page gets both its transcript and its destination from this supervisor."""
        try:
            with self.host.lock, self.journal() as (_, state):
                active = self.host.target("page")
                require(state["mode"] == "reading" and state["generation"] == active["id"], "delivery paused")
                path = self.host.identity()["transcriptPath"]
                return dict(session_id=active["session_id"], pid=active["pid"], agent="codex", state=self.host.screen[0]["state"],
                            block={k: active[k] for k in ("backend", "block", "rex_session")},
                            transcript={"path": path}, generation=active["id"],
                            codex=[active["project"], active["session_id"]])
        except (Refused, OSError, ValueError):
            return None

    def pending(self):
        with self.journal() as (_, state):
            return state["claim"]

    def pause(self):
        with self.host.lock, self.journal() as (folder, state):
            require(state.get("generation") == self.host.active["id"], "stale supervisor")
            state.pop("resume_waiting", None)
            state["mode"] = "paused"
            self.save(folder, state)
            self.host.revoked = True

    def rollback(self):
        with self.host.lock, self.journal() as (folder, state):
            require(state["mode"] == "paused", "not paused")
            if state.get("legacy_key"):
                current, error = self.api.read_registration()
                require(not error and current and current.get("agent", "claude") == "claude" and current.get("id"),
                        "missing live Claude registration")
                if self.api.nudge_key(current) != state["legacy_key"]:
                    require(state.get("pid") and self.api.process_start_times({state["pid"]}) == {},
                            "outgoing Claude still present or unknown")
            else:
                require(self.host.active and state.get("generation") == self.host.active["id"], "wrong generation")
            if state["claim"]:
                require(state["claim"].get("confirmed") or self.seen(state["claim"]), "unresolved delivery")
                self._confirm(folder, state)
            if not state.pop("legacy_key", None):
                require(state.get("pid") and self.api.process_start_times({state["pid"]}) == {},
                        "old process still present or unknown")
            state.pop("resume_waiting", None)
            state.update(mode="legacy", generation=None, pid=None)
            self.save(folder, state)

    def freeze_legacy(self, old):
        """Before exit, copy both legacy claims while their original registration key is still known."""
        a = self.api
        require(old.get("agent", "claude") == "claude" and old.get("id"), "not a legacy registration")
        with self.host.lock, self.journal(freeze=old) as (folder, state):
            require(state["mode"] in ("legacy", "paused", "snapshot") and not state["claim"]
                    and not state.get("generation"), "another generation owns the barrier")
            state["mode"] = "snapshot"
            self.save(folder, state)
            key, cursor = a.nudge_key(old), a.inbox_acked()
            data, problem = a.read_forward_record()
            require(not problem, problem)
            data = data or {}
            claims = []
            for kind, row in (("nudge", dict(registration=data.get("nudged_for"), session=old["session_id"],
                    through=data.get("nudged_through"), context=data.get("nudge_text"), at=data.get("nudged_at"))),
                    ("prompt", data.get("owner_prompt") or {})):
                if row.get("through") is not None and row["through"] > cursor:
                    # A restart can leave an older nudge in the forwarder. Its session is unknown.
                    if kind == "nudge" and row.get("registration") != key:
                        row["session"] = None
                    claims.append(dict(row, kind=kind))
            state.update(mode="paused", generation=old["id"], pid=old["pid"], legacy_key=key)
            if claims:
                verified = all(r.get("registration") == key and r.get("session") == old["session_id"]
                               and r.get("context") and r.get("at") for r in claims)
                state["claim"] = dict(kind="legacy", claims=claims, key=key, owner_only=not verified,
                                      span=[cursor, max(r["through"] for r in claims)])
            self.save(folder, state)

    def batch(self, kind, text):
        a = self.api
        if kind == "page":
            require(text and not text.lstrip().startswith(("!", "/")) and "@" not in text and not a.control_problem(text),
                    "unsupported page input")
            return text, None
        lines, problem = a.read_inbox()
        require(not problem, problem)
        cursor = a.inbox_acked()
        unread = [r for r in lines if r["seq"] > cursor]
        if kind == "prompt":
            prompt = a.unwrap_paste(text or "").strip()
            require(prompt and not prompt.startswith(("/", "!", "$maestro", a.WATCH_HEADER, "<task-notification>",
                    "<agent-message>")) and not a.is_relay_text(prompt) and not a.is_notify_text(prompt),
                    "not an owner prompt")
            end = max((i + 1 for i, row in enumerate(unread) if a.inbox_line_is_quiet(row)), default=0)
            batch = unread[:end]
            message = a.owner_prompt_batch_context(batch) if batch else None
        else:
            require(kind == "forwarder" and text is None, "unknown writer")
            batch, message = a.nudge_batch(unread)
        require(batch and message and all(row["seq"] == cursor + i for i, row in enumerate(batch, 1)),
                "no contiguous batch")
        return message, [cursor, batch[-1]["seq"]]

    def send(self, generation, kind, write, *, text=None, page_claim=None):
        a, host = self.api, self.host
        with host.lock, self.journal() as (folder, state):
            require(state["mode"] == "reading" and state["generation"] == generation and not state["claim"],
                    "delivery paused or awaiting receipt")
            active = host.active
            require(active and active["id"] == generation, "wrong registration")
            lock, busy = a.take_target_lock(active["session_id"], active["block"])
            require(not busy, "another sender")
            try:
                message, span = self.batch(kind, text)
                record = host.identity()
                path = record["transcriptPath"]
                before = Path(path).read_bytes()
                require(before.endswith(b"\n"), "partial rollout")
                claim = dict(kind=kind, key=a.nudge_key(active), message=message, span=span, path=path,
                             offset=len(before), prefix=hashlib.sha256(before).hexdigest())
                state["claim"] = claim
                self.save(folder, state)

                def guard():
                    require(not span or a.inbox_acked() == span[0], "cursor moved")
                    require(Path(path).read_bytes() == before, "rollout changed")
                    host.identity()
                    block, box = host.screen
                    require(block["state"] in ("idle", "done") or kind == "prompt" and block["state"] == "working",
                            "coordinator not idle")
                    problem = a.CODEX.box_before_typing(box)
                    require(not problem, problem)
                    return block

                try:
                    block = guard()
                    if page_claim:
                        info = os.stat(path)
                        cursor = dict(path=path, inode=info.st_ino, device=info.st_dev, offset=len(before),
                                      prefix=claim["prefix"], codex=[active["project"], active["session_id"]])
                        problem = page_claim(cursor)
                        require(not problem, problem)
                        block = guard()  # the outbox lock may have taken time
                except (Refused, OSError, ValueError) as error:
                    state["claim"] = None  # proven unsent
                    self.save(folder, state)
                    if isinstance(error, Refused):
                        raise
                    # Only failures before write() can release the page's outbox claim.
                    raise Refused(str(error)) from error
                try:
                    return write(deepcopy(block), message)
                except self.NotAttempted:
                    state["claim"] = None
                    self.save(folder, state)
                    raise
            finally:
                a.drop_relay_lock(lock)

    def read_receipt(self, generation, context):
        """Trusted explicit turn-start read. Returning hook context alone is never a receipt."""
        with self.host.lock, self.journal() as (folder, state):
            claim = state["claim"]
            require(claim and claim["kind"] == "prompt" and state["mode"] == "reading"
                    and state["generation"] == generation == self.host.target("forwarder")["id"]
                    and claim["message"] == context, "wrong read receipt")
            self._confirm(folder, state)

    def seen(self, claim):
        if claim["kind"] == "legacy":
            if claim.get("owner_only"):
                return False
            return all(self.api.nudge_seen({"session_id": row["session"]}, row["context"], row["at"],
                                           owner_prompt=row["kind"] == "prompt") == "seen"
                       for row in claim["claims"])
        if claim["kind"] == "prompt":
            return False
        require(os.path.realpath(claim["path"]) == claim["path"], "redirected rollout")
        raw = Path(claim["path"]).read_bytes()
        offset = claim["offset"]
        require(hashlib.sha256(raw[:offset]).hexdigest() == claim["prefix"], "rollout changed")
        return self.api.codex_turn_receipt(raw[offset:], claim["message"]) is not None

    def _confirm(self, folder, state):
        claim = state["claim"]
        claim["confirmed"] = True
        self.save(folder, state)
        if claim["span"]:
            start, through = claim["span"]
            cursor = self.api.inbox_acked()
            require(cursor in (start, through), "cursor changed")
            if cursor == start:
                require(self.api.ack_inbox(through, expected=start) == through, "cursor changed")
        state["claim"] = None
        self.save(folder, state)

    def settle(self):
        with self.host.lock, self.journal() as (folder, state):
            claim = state["claim"]
            if not claim or not (claim.get("confirmed") or self.seen(claim)):
                return False
            self._confirm(folder, state)
            return True

    def resolve(self, generation, delivered):
        """Local owner decision after inspecting a paused generation. Never available on the client channel."""
        with self.host.lock, self.journal() as (folder, state):
            require(state["mode"] == "paused" and state.get("generation") == generation and state["claim"]
                    and type(delivered) is bool, "wrong hold")
            if delivered:
                self._confirm(folder, state)
            else:
                state["claim"] = None
                self.save(folder, state)

    def resume(self, generation, spawn):
        """Only this host can issue a replacement. A hand resume never supplies the trusted spawn result."""
        a, old = self.api, self.host
        with old.lock, self.journal() as (folder, state):
            active = old.active
            waiting = state["mode"] == "paused" and state.get("resume_waiting") is True
            require(not old.reopen and active and (state["mode"] == "reading" or waiting)
                    and state["generation"] == generation == active["id"],
                    "registration moved")
            starts = a.process_start_times({active["pid"]})
            require(starts is not None and active["pid"] not in starts, "old pid still present or unknown")
            old.revoked = True
            state.update(mode="paused", resume_waiting=True)
            self.save(folder, state)
            if state["claim"]:
                require(state["claim"].get("confirmed") or self.seen(state["claim"]), "old receipt missing")
                self._confirm(folder, state)
            thread = active["session_id"]
            path = a.CODEX.find_transcript(thread)
            # Compaction invalidates policy, but the last confirmed reload still identifies the predecessor.
            require(path and old.last_reload and old.last_reload[:2] == (thread, path)
                    and os.path.realpath(path) == path, "missing prior rollout")
            before = Path(path).read_bytes()
            require(before.endswith(b"\n"), "partial rollout")
            records = a.CODEX.read_records(a.MAX_PID)
            starts = a.process_start_times({r["pid"] for r in records if r["sessionId"] == thread})
            require(starts == {}, "another live holder or unreadable processes")
            # Consume permission before spawn. A timeout may have left a live successor.
            argv = a.CODEX.coordinator_argv(thread)
            state.pop("resume_waiting")
            self.save(folder, state)
            deadline = monotonic() + 60
            pid, start, block = spawn(argv)
            require(pid > 1 and pid != active["pid"] and start and block == active["block"], "wrong successor")
            new = Host(a)
            new.root, new.pending_thread = old.root, thread
            new.lock, new.deadline = old.lock, deadline
            new.launch = dict(old.launch, pid=pid, proc_start=start, predecessor=generation)
            new.load_policy = old.load_policy
            new.steps = deepcopy(old.steps)
            new.resume_thread = thread
            new.prior = (path, len(before), hashlib.sha256(before).digest())
            return new
