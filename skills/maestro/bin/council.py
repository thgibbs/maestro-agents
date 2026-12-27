"""Two-pass research councils. The forwarder advances saved barriers; only Trakker starts members."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import uuid


COUNCIL_ID = re.compile(r"c-[0-9a-f]{24}")
LIMIT = 128 * 1024
STEPS = ("r1-questions", "r1-proposal", "r2-questions", "r2-answers", "r2-proposal")
DONE = ("finished", "cancelled")


def add_parser(commands, handler):
    council = commands.add_parser(
        "council",
        help="research a brief with an owner-authorized council",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Flags:\n"
            "  --brief FILE           brief file for start or revise\n"
            "  --member KIND:MODEL    council member (repeatable on start)\n"
            "  --file PATH            JSON answers file for answer\n"
            "  --owner-said TEXT      optional logged record of the owner's words\n"
            "  --confirm TOKEN        confirm Tier 3 cancel after previewing its dry run\n"
            "  --json                 machine-readable output\n\n"
            "Examples:\n"
            "  maestro council start --brief brief.md\n"
            "  maestro council status c-0123456789abcdef01234567\n"
            "  maestro council cancel c-0123456789abcdef01234567 --confirm <token>"
        ),
    )
    sub = council.add_subparsers(dest="council_action", required=True)
    start = sub.add_parser("start", help="launch the members and start the owner question pass")
    start.add_argument("--brief", required=True)
    start.add_argument("--member", action="append", metavar="KIND:MODEL")
    start.add_argument("--effort", default="medium")
    start.add_argument("--rounds", type=int, choices=(1, 2), default=2)
    start.add_argument("--pause-between-rounds", action="store_true")
    start.add_argument("--initiative", metavar="SLUG", help="pin the final packet and its files to this initiative")
    verb_help = {
        "status": "show a council's current pass, members, and artifacts (read-only)",
        "answer": "submit the owner's answers JSON file for a council's question pass",
        "revise": "update a council's brief before advancing",
        "next": "advance a paused council to the next round",
        "resume": "resume a stopped council from its saved state",
        "cancel": "end a council and close its members (Tier 3: dry run, then --confirm TOKEN)",
    }
    for action in ("status", "answer", "revise", "next", "resume", "cancel"):
        parser = sub.add_parser(action, help=verb_help[action])
        parser.add_argument("id")
        if action == "answer":
            parser.add_argument("--file", required=True, help="JSON object keyed by owner question id, null if left open")
        if action == "revise":
            parser.add_argument("--brief", required=True)
        if action in ("answer", "revise", "resume", "cancel"):
            parser.add_argument("--owner-said")
        if action == "cancel":
            parser.add_argument("--confirm", metavar="TOKEN",
                                help="confirm and run a Tier 3 dry run using the token printed by the unconfirmed call")
        parser.add_argument("--json", action="store_true")
    start.add_argument("--owner-said")
    start.add_argument("--json", action="store_true")
    council.set_defaults(handler=handler)


def state_path(m):
    return os.path.join(m.state_dir(), "councils")


@contextlib.contextmanager
def locked(m, *, create=False):
    with contextlib.ExitStack() as stack:
        folder = m.open_folder(state_path(m), create=create)
        stack.callback(os.close, folder)
        fd = m.open_own(".lock", os.O_RDWR | os.O_CREAT, folder)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield folder


def read_text(m, path, limit=LIMIT):
    directory, name = os.path.split(os.path.abspath(os.path.expanduser(path)))
    folder = m.open_folder(directory, create=False)
    try:
        with os.fdopen(m.open_own(name, os.O_RDONLY, folder), encoding="utf-8") as handle:
            stamp = os.fstat(handle.fileno()).st_mtime
            body = handle.read(limit + 1)
            if len(body.encode("utf-8")) > limit:
                raise ValueError(f"{name} exceeds {limit} bytes")
            return body, stamp
    finally:
        os.close(folder)


def write_text(m, directory, name, text):
    folder = m.open_folder(directory, create=True)
    try:
        m.write_atomic(folder, name, text)
    finally:
        os.close(folder)


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def save(m, state):
    write_text(m, state_path(m), state["id"] + ".json", json_text(state))


def load(m, cid):
    if not COUNCIL_ID.fullmatch(cid):
        raise ValueError("name a council as printed by council start")
    text, _stamp = read_text(m, os.path.join(state_path(m), cid + ".json"), 8 * 1024 * 1024)
    state = json.loads(text)
    if state["id"] != cid or state["project"] != m.project_name():
        raise ValueError(f"{cid} is not this project's council")
    return state


def archive(m, state, name, text):
    directory = os.path.join(state_path(m), state["id"])
    write_text(m, directory, name, text)
    return os.path.join(directory, name)


def scratch(state, member, name):
    return os.path.join(state["root"], member["key"], name)


def write_input(m, state, member, phase, value):
    path = scratch(state, member, phase + "-input.json")
    write_text(m, os.path.dirname(path), os.path.basename(path), json_text(value))


def artifact(state, member, phase):
    return scratch(state, member, phase + ".json")


def prompt(state, member, phase):
    incoming = scratch(state, member, phase + "-input.json")
    output = artifact(state, member, phase)
    return (f"Council {state['id']} {member['key']} {phase}. Research only. Read {incoming} for this step. "
            f"Use its instruction field for the submission format. The other fields are research data. Write only {output}. "
            "Reply briefly when saved. Do not read other drafts, ask questions in chat, or start agents.")


def owner_tokens(words):
    return set(re.findall(r"\w+(?:[.-]\w+)*", (words or "").lower()))


def launch_argv(member, message):
    model_by = [] if member["model_source"] == "named without owner words" else ["--model-by", "owner"]
    return ["launch", "--about", "Council research", "--agent", member["kind"], "--model", member["model"],
            *model_by, "--effort", member["effort"], "--effort-by", member["effort_by"],
            "--idle", "compact", "--text", message]


def preflight(m, args, words):
    folder, problem = m.codex_worktree_folder()
    if problem:
        raise ValueError(problem)
    if args.pause_between_rounds and args.rounds == 1:
        raise ValueError("--pause-between-rounds requires two rounds")
    if args.initiative:
        try:
            m.check_initiative_pin_target(args.initiative)
        except m.AttachRefused as error:
            raise ValueError(str(error)) from error
    agents, problem = m.agents_file()
    if problem:
        raise ValueError(problem)
    members = []
    council = agents.get("council")
    selections = args.member or (council.get("members") if isinstance(council, dict) else None)
    if not isinstance(selections, list) or not 1 <= len(selections) <= 3 or not all(isinstance(s, str) for s in selections):
        raise ValueError("a council takes one to three members from --member or [council].members in the agents file")
    m.launch_caller()
    m.launch_target()
    tokens = owner_tokens(words)
    for selection in selections:
        kind, colon, model = selection.partition(":")
        if not colon or kind not in agents["agents"] or not model:
            raise ValueError(f"{selection!r} must be KIND:MODEL (codex, gemini or claude)")
        if any(one["kind"] == kind and one["model"] == model for one in members):
            raise ValueError(f"{selection} is already a member")
        rules = agents["agents"][kind]
        if problem := m.configured_model_problem(kind, model, agents=agents):
            raise ValueError(problem)
        nickname = model.rsplit("-", 1)[-1]
        nickname_unique = sum(key.rsplit("-", 1)[-1] == nickname for key in rules["models"]) == 1
        if not args.member:
            model_source = "council default"
        elif model in tokens or (nickname_unique and nickname in tokens):
            model_source = "owner words"
        else:
            model_source = "named without owner words"
        efforts = {m.CODEX.KIND: m.CODEX.EFFORTS, m.GEMINI.KIND: m.GEMINI.EFFORTS}.get(kind, m.LAUNCH_EFFORTS)
        if args.effort not in efforts:
            raise ValueError(f"{kind} does not take {args.effort} effort")
        disabled = m.provider_disabled_problem(kind)
        if disabled:
            hint = "; enable it in Settings or pick members with --member" if not args.member else ""
            raise ValueError(f"{disabled}{hint}")
        if kind == m.GEMINI.KIND:
            problem = (m.gemini_model_problem(model, args.effort) or m.gemini_color_problem()
                       or m.gemini_trust_problem(folder) or m.gemini_launch_settings(folder)[1]
                       or m.gemini_hook_problem(folder))
        elif kind == m.CODEX.KIND:
            problem = m.codex_executable_problem()
            if problem and not args.member:
                problem = f"{problem}; restore codex on PATH or pick members with --member"
            problem = problem or m.codex_model_problem(model)
        else:
            problem = m.claude_executable_problem()
            if problem and not args.member:
                problem = f"{problem}; restore claude on PATH or pick members with --member"
        problem = problem or m.worker_skill_problem(kind)
        if problem:
            raise ValueError(problem)
        members.append({"key": f"m{len(members) + 1}", "kind": kind, "model": model, "effort": args.effort,
                        "model_source": model_source, "effort_by": "owner" if args.effort in tokens else "table"})
    return folder, members


def begin(m, state, phase):
    questions = state.get("peer_questions", [])
    inputs = {}
    for member in state["members"]:
        key = member["key"]
        value = {"brief": state["brief"], "research_sources_relative_to": state["brief_dir"]}
        if phase in ("r1-questions", "r2-questions"):
            value["instruction"] = ("Submit a JSON array of question strings for the owner, any question you want. "
                                    if phase == "r1-questions" else
                                    "Submit a JSON array of objects with 'to' (one member ID) and 'question'. "
                                    "Use separate entries to ask several members the same question. ")
            value["instruction"] += "Submit [] if you have no questions."
        if phase.startswith("r2-"):
            value["owner_qa"] = state["owner_qa"]
            value["members"] = [dict(key=one["key"], model=one["model"]) for one in state["members"]]
            value["first_proposals"] = state["results"]["r1-proposal"]
        if phase == "r2-answers":
            incoming = [row for row in questions if row["to"] == key]
            if not incoming:
                continue
            value["questions"] = incoming
            value["instruction"] = "Respond only to the assigned questions. Submit a JSON object with each question ID mapped to its answer, or null to leave it open."
        if phase.endswith("-proposal"):
            value["owner_qa"] = state["owner_qa"]
            if phase == "r2-proposal":
                value["peer_qa"] = state.get("peer_qa", [])
            value["instruction"] = ("Submit a JSON object with a complete Markdown 'proposal' and a short 'position', "
                                    "'agreement', 'differences' and 'changes'. Use empty strings where a comparison does "
                                    "not apply. Do not include any new questions.")
        inputs[key] = {"sent": None, "turn": None}
        write_input(m, state, member, phase, value)
    state["steps"][phase] = inputs
    state["phase"] = phase
    save(m, state)


def notice(m, state, label, message, *, blocked=False):
    state["notices"][label] = {"key": f"council:{state['id']}:{label}", "kind": "council_blocked" if blocked else "council_ready",
                               "subject": state["id"], "clause": message, "at": m.iso(m.now_utc()), "session_id": None}


def start(m, args, sid):
    folder, members = preflight(m, args, args.owner_said)
    brief, _stamp = read_text(m, args.brief)
    if not brief.strip():
        raise ValueError("the brief is empty")
    cid = "c-" + uuid.uuid4().hex[:24]
    root = os.path.join(folder, ".maestro-councils", cid)
    state = {"id": cid, "project": m.project_name(), "owner_session": sid, "owner_words": args.owner_said,
             "brief": brief, "brief_dir": os.path.dirname(os.path.abspath(os.path.expanduser(args.brief))),
             "root": root, "rounds": args.rounds, "pause": args.pause_between_rounds, "initiative": args.initiative,
             "members": members, "steps": {}, "results": {}, "notices": {}, "owner_qa": [], "peer_qa": []}
    for member in members:
        message = prompt(state, member, "r1-questions")
        problem = m.control_problem(message) or m.launch_text_problem(m.compose_relay(message), message, None)
        if problem:
            raise ValueError(problem)
    archive(m, state, "brief-r1.md", brief)
    begin(m, state, "r1-questions")
    launch_members(m, state)
    return state


def launch_members(m, state):
    for member in state["members"]:
        dispatch(m, state, member, "r1-questions", None)


def resume_dispatch(m, state):
    phase = state["phase"]
    if phase not in STEPS:
        raise ValueError("the council has no dispatch step to resume")
    queue = m.read_council_resume_queue(state)
    if queue["error"] or queue["warnings"]:
        raise ValueError("the queue cannot prove which dispatches were recorded")
    for member in state["members"]:
        key = member["key"]
        step = state["steps"][phase].get(key)
        if not step or step["turn"] is not None:
            continue
        if phase == "r1-questions":
            recorded = member.get("launch") or launch_requests(m, state, member, queue)
        else:
            recorded = step.get("relay") or relay_requests(m, state, member, phase, queue)
        if not recorded:
            step.update(sent=None, problem=None)
            step.pop("session_id", None)
            state["notices"].pop(f"{phase}-{key}-send", None)
    save(m, state)
    if phase == "r1-questions":
        launch_members(m, state)


def launch_requests(m, state, member, queue):
    message = prompt(state, member, "r1-questions")
    return [one for one in queue["launches"].values() if one["message"] == message
            and m.handled_kind_or_none(one, m.CLAUDE, m.CODEX, m.GEMINI) == member["kind"]]


def launched(m, state, member, queue):
    rows = launch_requests(m, state, member, queue)
    return rows[0] if len(rows) == 1 else None


def relay_requests(m, state, member, phase, queue):
    step = state["steps"][phase][member["key"]]
    message = prompt(state, member, phase)
    return [row for row in queue["relays"].values() if row["session_id"] == step.get("session_id")
            and row["message"] == message and m.handled_kind_or_none(row, m.CLAUDE, m.CODEX, m.GEMINI) == member["kind"]]


def matching(m, launch, session):
    if not launch or launch["state"] != "confirmed" or session["liveness"]["alive"] is not True:
        return False
    process, block = launch.get("confirmed_process") or {}, session.get("block") or {}
    return (m.same_kind_target(session, launch) is not None and process.get("pid") == session["pid"]
            and bool(process.get("proc_start")) and process["proc_start"].split() == (session.get("proc_start") or "").split()
            and launch.get("rex_session") == block.get("rex_session") and launch.get("block") == block.get("block"))


def dispatch_problem(m, state, phase, key, problem):
    step = state["steps"][phase][key]
    label = f"{phase}-{key}-send"
    if step.get("problem") == problem and label in state["notices"]:
        return
    step["problem"] = problem
    notice(m, state, label, f"{key} could not start {phase}. Read council status.", blocked=True)
    save(m, state)


def dispatch(m, state, member, phase, session, *, watch=False):
    step = state["steps"][phase][member["key"]]
    if step["sent"] is not None:
        return
    message = prompt(state, member, phase)
    if phase == "r1-questions" and "model_source" not in member:
        # Older councils did not record whether a member was the default or explicitly named.
        tokens = owner_tokens(state["owner_words"])
        member["model_source"] = "owner words" if member["model"] in tokens else "named without owner words"
        member["effort_by"] = "owner" if member["effort"] in tokens else "table"
    step["sent"] = m.wall_clock()
    if session:
        step["session_id"] = session["session_id"]
    save(m, state)
    try:
        if phase == "r1-questions":
            view = m.cmd_launch(m.parse_args(launch_argv(member, message)), return_view=True,
                                council_named_without_owner=member["model_source"] == "named without owner words")
            member.update(launch=view["launch"], name=view.get("name"))
            if view["state"] != "confirmed":
                raise ValueError(f"{view['launch']} {view['state']}")
        else:
            plan = {"query": session["session_id"], "session_id": session["session_id"], "agent": member["kind"],
                    "text": m.compose_relay(message), "message": message, "fyi": False, "_watch_auto": watch}
            status, view = m.run_relay(plan, 0)
            if not view.get("relay"):
                raise ValueError(view.get("line") or "the relay was not recorded")
            step["relay"] = view["relay"]
            if status:
                problem = view.get("reason") or view.get("line") or "dispatch did not succeed"
                raise ValueError(f"{view['relay']} {view['state']}: {problem}")
    except (ValueError, m.RelayRefused, m.QueueRefused) as error:
        dispatch_problem(m, state, phase, member["key"], str(error))
        return
    save(m, state)


def submission(state, member, phase, text):
    body = json.loads(text)
    if phase == "r1-questions":
        if not isinstance(body, list) or not all(isinstance(q, str) and q.strip() for q in body):
            raise ValueError("expected an array of nonempty questions, or []")
    elif phase == "r2-questions":
        peers = {one["key"] for one in state["members"]} - {member["key"]}
        if not isinstance(body, list) or not all(isinstance(q, dict) and isinstance(q.get("to"), str)
                and q["to"] in peers and isinstance(q.get("question"), str) and q["question"].strip() for q in body):
            raise ValueError("expected an array of questions addressed to peers, or []")
    elif phase == "r2-answers":
        required = {q["id"] for q in state["peer_questions"] if q["to"] == member["key"]}
        check_answers(body, required)
    else:
        fields = {"proposal", "position", "agreement", "differences", "changes"}
        if not isinstance(body, dict) or set(body) != fields or not all(isinstance(v, str) for v in body.values()):
            raise ValueError("expected proposal, position, agreement, differences and changes")
        if not body["proposal"].strip() or not body["position"].strip():
            raise ValueError("the proposal and its short position cannot be empty")
    return body


def check_answers(body, required):
    if not isinstance(body, dict) or set(body) != required or not all(v is None or isinstance(v, str) and v.strip()
                                                                    for v in body.values()):
        raise ValueError("each question id needs a nonempty answer or explicit null")


def from_relay(user, message):
    return user.get("source") == "relay" and (user.get("text") or "").startswith(message)


def from_step(user, message, launch_prompt):
    return from_relay(user, message) or (launch_prompt is not None and user.get("source") == "typed"
                                         and user.get("text") == launch_prompt)


def step_received(m, state, member, phase, session, user, queue):
    message = m.compose_relay(prompt(state, member, phase))
    launch_prompt = None
    if phase == "r1-questions" and member["kind"] == m.CODEX.KIND:
        launch = launched(m, state, member, queue)
        if (matching(m, launch, session) and launch["session_id"] == session["session_id"]
                and launch.get("text") == message):
            # Codex keeps the skill prefix in its first typed input. Later steps must be relays.
            launch_prompt = m.CODEX_WORKER_TYPED + launch["text"]
    step = state["steps"][phase][member["key"]]
    return from_step(user, message, launch_prompt) or resumed_step(m, session, step, message, launch_prompt, user, queue)


def resumed_step(m, session, step, message, launch_prompt, user, queue):
    resume = m.compose_relay(m.RESUME_MESSAGE)
    if not from_relay(user, resume) or not (received := m.parse_time(user.get("at"))):
        return False
    sid = session["session_id"]
    requests = sorted(((typed, int(row["id"][1:]), row["error_turn"]) for row in queue["relays"].values()
                       if row["session_id"] == sid and row.get("error_turn") and m.same_kind(row, session)
                       and row["message"] == m.RESUME_MESSAGE and (typed := m.parse_time(row.get("typed_at")))),
                      reverse=True)
    for typed, _number, error_turn in requests:
        if typed > received:
            continue
        if step.get("error_turn") == [sid, error_turn]:
            return True
        earlier = before_error(m, session, error_turn)
        if from_step(earlier, message, launch_prompt):
            return True
        if not from_relay(earlier, resume) or not (received := m.parse_time(earlier.get("at"))):
            break
    return False


def before_error(m, session, error_turn):
    sid = session["session_id"]
    transcript = m.read_transcript(sid, turn=error_turn, agent=m.agent_of(session))
    last = {}
    for entry in (transcript.get("digest") or {}).get("entries", []):
        if entry["role"] == "assistant" and entry.get("turn_id") == error_turn:
            return last
        if entry["role"] == "user":
            last = entry
    return {}


def finished_turn(m, state, member, phase, session, queue):
    turn, user = session.get("last_turn") or {}, session.get("last_user") or {}
    sent = m.parse_time(user.get("at"))
    answered = m.parse_time(turn.get("at"))
    if not (turn.get("ended") and not session.get("api_error") and not session.get("open_question")
            and session["state"] in ("finished", "idle") and sent and answered and sent <= answered):
        return None
    return turn.get("id") if step_received(m, state, member, phase, session, user, queue) else None


def collect_step(m, state, member, phase, session, queue):
    key = member["key"]
    step = state["steps"][phase][key]
    error = session.get("api_error")
    if error:
        user = session.get("last_user") or {}
        if step_received(m, state, member, phase, session, user, queue):
            identity = [session["session_id"], error["turn"]]
            if step.get("error_turn") != identity:
                step["error_turn"] = identity
                save(m, state)
        return
    turn = finished_turn(m, state, member, phase, session, queue)
    if not turn:
        return
    try:
        text, stamp = read_text(m, artifact(state, member, phase))
        if stamp < step["sent"]:
            raise ValueError("submission predates this dispatch")
        body = submission(state, member, phase, text)
    except (OSError, ValueError) as error:
        label = f"{phase}-{key}-file"
        if step.get("problem") != str(error) or label not in state["notices"]:
            step["problem"] = str(error)
            notice(m, state, label, f"{key} did not submit a valid {phase} artifact. Read council status.", blocked=True)
            save(m, state)
        return
    state["results"].setdefault(phase, {})[key] = body
    state["notices"].pop(f"{phase}-{key}-file", None)
    state["notices"].pop(f"{phase}-{key}-send", None)
    step.update(turn=[session["session_id"], turn], problem=None)
    if phase.endswith("-proposal"):
        archive(m, state, f"{key}-{phase}.md", body["proposal"].rstrip() + "\n")
    save(m, state)


def build_questions(results, peer):
    prefix = "p" if peer else "q"
    rows = []
    for key, questions in sorted(results.items()):
        for question in questions:
            text = question["question"] if peer else question
            rows.append({"id": f"{prefix}{len(rows) + 1}", "from": key, "to": question["to"] if peer else "owner", "question": text})
    return rows


def advance(m, state):
    phase = state["phase"]
    results = state["results"].get(phase, {})
    if phase == "r1-questions":
        state["owner_qa"] = build_questions(results, False)
        archive(m, state, "owner-questions.md", qa_markdown("Questions for the owner", state["owner_qa"]))
        if state["owner_qa"]:
            state["phase"] = "owner"
            notice(m, state, "owner", "owner questions ready. Read council status to send the batch.")
            save(m, state)
            return
        phase = "r1-proposal"
    elif phase == "r1-proposal" and state["rounds"] == 2:
        notice(m, state, "r1", "round 1 proposals ready. Read council status.")
        phase = "between" if state["pause"] else "r2-questions"
        if phase == "between":
            state["phase"] = phase
            save(m, state)
            return
    elif phase == "r2-questions":
        state["peer_questions"] = build_questions(results, True)
        phase = "r2-answers" if state["peer_questions"] else "r2-proposal"
    elif phase == "r2-answers":
        state["peer_qa"] = [dict(row, answer=results[row["to"]][row["id"]]) for row in state["peer_questions"]]
        phase = "r2-proposal"
    else:
        state["phase"] = "closing"
        save(m, state)
        return
    begin(m, state, phase)


def qa_markdown(title, rows):
    lines = [f"# {title}"]
    for row in rows:
        lines += ["", f"## {row['id']} · {row['from']} → {row['to']}", "", row["question"]]
        if "answer" in row:
            lines += ["", row["answer"] or "_Left open._"]
        else:
            lines += ["", "_No answer recorded._"]
    return "\n".join(lines) + "\n"


def make_packet(m, state):
    results = state["results"]
    lines = [f"# Council {state['id']}", "", "- [Original brief](brief-r1.md)"]
    if state.get("revision"):
        lines.append("- [Revised brief](brief-r2.md)")
    files = ["brief-r1.md"] + (["brief-r2.md"] if state.get("revision") else [])
    owner = state["owner_qa"] or build_questions(results.get("r1-questions", {}), False)
    peer = state["peer_qa"] or build_questions(results.get("r2-questions", {}), True)
    if not state["peer_qa"]:
        for row in peer:
            answers = results.get("r2-answers", {}).get(row["to"], {})
            if row["id"] in answers:
                row["answer"] = answers[row["id"]]
    for name, title, rows in (("owner-qa.md", "Owner questions and answers", owner),
                              ("peer-qa.md", "Peer questions and answers", peer)):
        if name == "peer-qa.md" and "r2-questions" not in state["steps"]:
            continue
        archive(m, state, name, qa_markdown(title, rows))
        files.append(name)
        lines.append(f"- [{title}]({name})")
    for member in state["members"]:
        key = member["key"]
        lines += ["", f"## {member.get('name') or key} · {member['model']}"]
        for phase in ("r1-proposal", "r2-proposal"):
            result = results.get(phase, {}).get(key)
            if result is None:
                continue
            name = f"{key}-{phase}.md"
            files.append(name)
            label = "Original proposal" if state["rounds"] == 2 and phase == "r1-proposal" else "Final proposal"
            lines += ["", f"### [{label}]({name})", "", result["position"]]
            for field in ("changes", "agreement", "differences"):
                if result[field]:
                    lines += ["", f"**{field.capitalize()}.** {result[field]}"]
    packet = archive(m, state, "packet.md", "\n".join(lines) + "\n")
    return packet, files


def close_members(m, state, report, queue, *, watch=False):
    for member in state["members"]:
        if member.get("closed") is True:
            continue
        launch = launched(m, state, member, queue)
        targets = [one for one in report["sessions"] if matching(m, launch, one)]
        try:
            if len(targets) != 1:
                if launch and launch.get("state") in ("failed", "ended"):
                    member["closed"] = True
                elif launch and any(row["state"] == "confirmed" and row["rex_session"] == launch["rex_session"]
                                    and row["block"] == launch["block"] and row["pid"] == (launch.get("confirmed_process") or {}).get("pid")
                                    for row in queue["shutdowns"].values()):
                    member["closed"] = True
                elif state["steps"]["r1-questions"][member["key"]]["sent"] is None:
                    member["closed"] = True
                else:
                    raise ValueError("no confirmed live council member; check its launch and terminal")
            else:
                args = m.parse_args(["shutdown", targets[0]["session_id"]])
                args._watch_auto = watch
                view = m.cmd_shutdown(args, return_view=True)
                if view["state"] != "confirmed":
                    raise ValueError("; ".join(view["failures"]) or view["reason"] or view["state"])
                member["closed"] = True
        except (m.RelayRefused, m.QueueRefused, ValueError) as error:
            member["closed"] = str(error)
        save(m, state)


def cancel_relays(m, state, queue, *, watch=False):
    pending = set()
    for phase, steps in state["steps"].items():
        for member in state["members"]:
            step = steps.get(member["key"])
            if step and step.get("session_id") and not step["turn"]:
                message = prompt(state, member, phase)
                pending.update(row["id"] for row in queue["relays"].values()
                               if row["session_id"] == step["session_id"] and row["message"] == message
                               and row["state"] in m.RELAY_PENDING and m.relay_waiting(row, queue["relays"], queue.get("_watch_relay_evidence")))
    for rid in sorted(pending):
        try:
            m.relay_drop(m.parse_args(["relay", "--drop", rid, "--reason", "the owner cancelled the council"]), quiet=True, watch=watch)
        except (m.QueueRefused, m.RelayRefused):
            # A relay already being typed still guards its target against shutdown.
            continue


def close(m, state, report, queue, *, cancelled=False, watch=False):
    if cancelled:
        cancel_relays(m, state, queue, watch=watch)
    packet, files = make_packet(m, state)
    state["packet"] = packet
    if state.get("initiative"):
        attached = {entry["row"]["sha256"]: entry["row"]["id"]
                    for entry in m.initiative_attachments_map(queue).get(state["initiative"], [])}
        for name in ["packet.md", *files]:
            if name in state.get("attachments", {}):
                continue
            try:
                path = os.path.join(os.path.dirname(packet), name)
                body, _stamp = read_text(m, path, 2 * 1024 * 1024)
                digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
                if digest in attached:
                    state.setdefault("attachments", {})[name] = attached[digest]
                    save(m, state)
                    continue
                args = m.parse_args(["attach", packet, "--initiative", state["initiative"]])
                args.caller, problem = m.own_session()
                if problem or m.caller_is_maestro(args.caller) is not True:
                    m.advisory_warning(f"council close: {problem or 'active coordinator could not be confirmed'}", as_json=True)
                by, caller, nickname, _owner = m.initiative_attach_caller(args, state["initiative"])
                pin = {"slug": state["initiative"], "by": by, "nickname": nickname, "caption": name,
                       "title": f"Council {state['id']}", "filename": name}
                row, *_rest = m.attach_file(path, caller, name, pin["title"], None, init_pin=pin, watch=watch)
                attached[digest] = row["id"]
                state.setdefault("attachments", {})[name] = row["id"]
                state.pop("attachment_problem", None)
                save(m, state)
            except (m.RelayRefused, m.QueueRefused, OSError, ValueError) as error:
                state["attachment_problem"] = str(error)
                break
    close_members(m, state, report, queue, watch=watch)
    state["phase"] = "cancelled" if cancelled else "finished"
    blocked = sum(one.get("closed") is not True for one in state["members"])
    message = f"{state['phase']}. Read council status for the packet"
    if blocked or state.get("attachment_problem"):
        message += " and remaining close work"
    notice(m, state, "final", message + ".")
    save(m, state)


def tick(m, state, report, queue, *, watch=False):
    phase = state["phase"]
    if phase == "closing":
        close(m, state, report, queue, cancelled=state.get("cancelled", False), watch=watch)
        return
    if phase not in STEPS:
        return
    steps = state["steps"][phase]
    for member in state["members"]:
        key = member["key"]
        if key not in steps or steps[key]["turn"] is not None:
            continue
        launch = launched(m, state, member, queue)
        sessions = [one for one in report["sessions"] if matching(m, launch, one)]
        session = sessions[0] if len(sessions) == 1 else None
        if steps[key]["sent"] is None and phase == "r1-questions":
            continue
        if not session:
            if steps[key]["sent"] is not None and not launch and not steps[key].get("problem"):
                dispatch_problem(m, state, phase, key, "no confirmed launch record; a launch may have been interrupted")
            continue
        if steps[key]["sent"] is None:
            if session["state"] not in ("finished", "idle"):
                continue
            dispatch(m, state, member, phase, session, watch=watch)
        else:
            if phase != "r1-questions" and not queue.get("warnings"):
                step = steps[key]
                if not step.get("relay"):
                    rows = relay_requests(m, state, member, phase, queue)
                    if len(rows) == 1:
                        step["relay"] = rows[0]["id"]
                        save(m, state)
                    elif not rows and not step.get("problem"):
                        dispatch_problem(m, state, phase, key, "no relay request recorded; use council resume to retry")
                row = queue["relays"].get(step.get("relay")) or {}
                outcome = row.get("state")
                if outcome in ("held", "failed", "refused", "uncertain", "lost", "dropped"):
                    reason = (row.get(outcome) or {}).get("reason") or "dispatch did not succeed"
                    dispatch_problem(m, state, phase, key, f"{step['relay']} {outcome}: {reason}")
            collect_step(m, state, member, phase, session, queue)
    if all(step["turn"] is not None for step in steps.values()):
        advance(m, state)


def states(m, folder):
    for name in sorted(os.listdir(folder)):
        cid = name.removesuffix(".json")
        if name.endswith(".json") and COUNCIL_ID.fullmatch(cid):
            yield cid


def observed_turns(m, state, report, queue):
    for phase, steps in state["steps"].items():
        for member in state["members"]:
            step = steps.get(member["key"])
            if not step:
                continue
            if step["turn"] is not None:
                yield tuple(step["turn"])
            elif step["sent"] is not None and phase == state["phase"]:
                launch = launched(m, state, member, queue)
                for session in report["sessions"]:
                    if matching(m, launch, session) and (turn := finished_turn(m, state, member, phase, session, queue)):
                        yield session["session_id"], turn


def observe(m, report, queue, *, advance_council, queue_for=None):
    events, turns, problems = {}, set(), []

    def read(folder, can_advance):
        for cid in states(m, folder):
            try:
                state = load(m, cid)
                context = queue_for(state) if queue_for else queue
                if can_advance and report["rex"]["ok"]:
                    tick(m, state, report, context, watch=queue_for is not None)
                events.update((event["key"], event) for event in state["notices"].values() if m.within_keep(event["at"]))
                turns.update(observed_turns(m, state, report, context))
            except (OSError, ValueError, m.QueueRefused, m.RelayRefused) as error:
                problems.append(f"{cid}: {error}")

    try:
        try:
            with locked(m) as folder:
                if advance_council:
                    try:
                        m.launch_caller()
                    except m.RelayRefused:
                        advance_council = False
                read(folder, advance_council)
        except BlockingIOError:
            folder = m.open_folder(state_path(m), create=False)
            try:
                read(folder, False)
            finally:
                os.close(folder)
    except FileNotFoundError:
        pass
    except OSError as error:
        problems.append(f"councils: {error}")
    return events, turns, problems


def output_path(m, session, queue, path):
    """A council exemption never covers an unexpected path or an unverified process."""
    try:
        folder = m.open_folder(state_path(m), create=False)
        try:
            for cid in states(m, folder):
                state = load(m, cid)
                for member in state["members"]:
                    for phase, steps in state["steps"].items():
                        step = steps.get(member["key"]) or {}
                        if step.get("sent") is not None and path == artifact(state, member, phase):
                            if matching(m, launched(m, state, member, queue), session):
                                read_text(m, path)
                                return True
        finally:
            os.close(folder)
    except (OSError, ValueError):
        return False
    return False


def public(m, state):
    live = {"id": state["id"], "phase": state["phase"], "rounds": state["rounds"], "members": state["members"],
            "initiative": state.get("initiative"), "owner_words": state["owner_words"], "steps": state["steps"]}
    if state["phase"] == "owner":
        live["owner_questions"] = state["owner_qa"]
    live["proposals"] = {phase: {key: os.path.join(state_path(m), state["id"], f"{key}-{phase}.md") for key in results}
                         for phase, results in state["results"].items() if phase.endswith("-proposal")}
    if state.get("packet"):
        live.update(packet=state["packet"], attachments=state.get("attachments", {}),
                    attachment_problem=state.get("attachment_problem"))
    return live


def command(m, args):
    action = args.council_action
    try:
        if action == "status":
            m.launch_caller()
            state = load(m, args.id)
        else:
            sid = m.trakker_words(args.owner_said, "starts a council")[0] if action == "start" else None
            said = None
            with locked(m, create=action == "start"):
                if action == "start":
                    state = start(m, args, sid)
                else:
                    m.launch_caller()
                    state = load(m, args.id)
                    words = getattr(args, "owner_said", None)
                    if words is not None:
                        said = m.trakker_words(words, f"{action}s a council")
                    if action == "answer":
                        if state["phase"] != "owner":
                            raise ValueError("the council is not waiting for owner answers")
                        text, _stamp = read_text(m, args.file)
                        answers = json.loads(text)
                        check_answers(answers, {one["id"] for one in state["owner_qa"]})
                        state["owner_qa"] = [dict(one, answer=answers[one["id"]]) for one in state["owner_qa"]]
                        state["answer_words"] = words
                        state["notices"].pop("owner", None)
                        begin(m, state, "r1-proposal")
                    elif action == "revise":
                        if state["phase"] != "between":
                            raise ValueError("the council is not paused between rounds")
                        text, _stamp = read_text(m, args.brief)
                        if not text.strip():
                            raise ValueError("the brief is empty")
                        state.update(brief=text, revision=words,
                                     brief_dir=os.path.dirname(os.path.abspath(os.path.expanduser(args.brief))))
                        archive(m, state, "brief-r2.md", text)
                        save(m, state)
                    elif action == "next":
                        if state["phase"] != "between":
                            raise ValueError("the council is not paused between rounds")
                        begin(m, state, "r2-questions")
                    elif action == "resume":
                        resume_dispatch(m, state)
                    elif action == "cancel":
                        will_cancel = state["phase"] != "finished"
                        dry_plan = {
                            "action": "council cancel",
                            "id": state["id"],
                            "phase": state["phase"],
                            "will_cancel": will_cancel,
                            "members": [mem.get("nickname") or mem.get("kind") for mem in state.get("members") or []],
                        }
                        summary = (
                            "Irreversible: cancels the active council, discards in-progress rounds, and moves it to closing to shut down member agents."
                            if will_cancel
                            else "Irreversible: transitions the finished council to closing to shut down remaining member agents and cancel pending relays."
                        )
                        if not m.dry_run_or_confirm(args, "council cancel", dry_plan, summary_lines=(summary,)):
                            return 0
                        state["cancelled"] = will_cancel or state["phase"] == "cancelled"
                        state["phase"] = "closing"
                        save(m, state)
            if said:
                m.log_owner_words(f"council: {action} {state['id']}", said[1], said[0])
        m.out_json(public(m, state))
        return 0
    except (OSError, ValueError) as error:
        raise m.QueueRefused(f"council: {error}") from error
