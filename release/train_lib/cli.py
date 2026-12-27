"""The command line: `train note`, `train board`, argument parsing and dispatch."""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

from .common import MERGE_ONLY_REPOS, PROJECT, REPOS, SERVICE_REPOS, facts_snapshot_path, read_json_object, state_dir, UsageError
from . import project as project_lib
from . import read_client as read_client_lib
from . import release as release_lib
from .ledger import (
    RERUN_BY, STATES, absent_problem, append_events, held_absorb_problem, build_event, check_alias_finish, check_approval, fold, is_pr_item, read_events, read_train_events,
)
from .board import board_items, render_board_html, render_table, render_train_footer, stacked_bases
from .trainstate import active_train
from . import help_topics as help_topics_lib
from .github import note_problem
from .facts import build_facts, cmd_facts, gather_github, reconcile_plan
from .captain import cmd_deploy_time, cmd_propose, cmd_seen
from .act import cmd_act
from .merge import cmd_merge
from .pin import cmd_abandon, cmd_deploy_now, cmd_override, cmd_pin, cmd_request
from .deploy import cmd_deploy
from .evidence import cmd_why, cmd_why_saved
from .rerun import cmd_rerun
from .writes import cmd_write
from .owner_ops import OWNER_OPS_BY, cmd_caution, cmd_hold, cmd_try_again, cmd_confirm_deploy, cmd_refresh, cmd_ship_when_ready
from .serve import cmd_serve
from .importer import cmd_import
from .client import (
    HALTED_EXIT, PING_CALL_SECONDS, UNKNOWN_EXIT, UNREACHABLE_EXIT, ControllerUnreachable, OutcomeUnknown, call,
    controller_socket, socket_events,
)
from . import ledger as ledger_module


def note_fields(args, event):
    """What a note sends the controller: its arguments, with the worktree and a ready's head
    resolved here, in the caller's cwd, as build_event resolved them."""
    return {"item": args.item, "state": args.state, "session": args.session, "worktree": event.get("worktree"),
            "after": args.after, "eta": args.eta, "note": args.note, "by": args.by, "head": event.get("head"),
            "if_record": args.if_record}


class NotWritten(UsageError):
    """--if-state: the item has moved from the state the caller read it in, so nothing was written (exit 1)."""


def takes_notes(sock):
    """Whether there's a record a note could go to now, asked before GitHub is (#855). False with no record, a halted
    controller or one that doesn't answer soon: the item is taken as a PR, and the note's own answer says how it went."""
    if sock is None:
        return ledger_module.EVENT_SINK is not None
    try:
        return not call(sock, {"op": "ping"}, timeout=PING_CALL_SECONDS).get("halted")
    except (ControllerUnreachable, OutcomeUnknown):
        return False


def cmd_note(args):
    try:
        sock = controller_socket()
    except ControllerUnreachable as error:
        print(f"train note: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    try:
        event = build_event(args)
        # A drop clears an issue's row noted before #855.
        after = event.get("after") or []
        if event["state"] != "dropped" and any(map(is_pr_item, [event["item"], *after])) and takes_notes(sock):
            problem, unread = note_problem(event["item"], after)
            if problem:
                raise UsageError(f"{problem}. Nothing was recorded")
            for item, why in unread:
                print(f"train note: couldn't check that {item} is a pull request: {why}", file=sys.stderr)
        if sock is not None:
            # The controller builds the event again from these, with the same validators.
            request = {"op": "note", "fields": note_fields(args, event)}
            move = ledger_module.is_pr_move(event)
            if args.if_state is not None or move:
                features = call(sock, {"op": "ping"}).get("features") or []
                if move and "pr_move" not in features:
                    print("train note: the controller needs a restart before it can move PRs. Nothing was recorded",
                          file=sys.stderr)
                    return 2
            if args.if_state is not None:
                # maestro#419: a controller on older code would ignore if_state and write anyway: asked first.
                if "note_if_state" not in features:
                    print("train note: the controller runs older code that can't check --if-state. Nothing was "
                          "recorded", file=sys.stderr)
                    return 2
                request["if_state"] = args.if_state
            if args.if_absent:
                request["if_absent"] = True
            if args.absorb_building_only:
                # A controller on older code would ignore it and absorb a worker's hold: asked first.
                if "note_absorb_building_only" not in (call(sock, {"op": "ping"}).get("features") or []):
                    print("train note: the controller runs older code that can't check --absorb-building-only. "
                          "Nothing was recorded", file=sys.stderr)
                    return 2
                request["absorb_building_only"] = True
            reply = call(sock, request)
            if not reply["ok"]:
                print(f"train note: {reply.get('error')}", file=sys.stderr)
                return reply.get("exit") if isinstance(reply.get("exit"), int) else 2
            if reply.get("written") is False:
                print(f"train note: {reply.get('why') or 'the controller wrote nothing'}", file=sys.stderr)
                return 1
            line = reply["line"]
            event = json.loads(line)
            if reply.get("kept"):  # #136: the item kept its state; the note's other fields went in
                print(f"train note: {reply['kept']}", file=sys.stderr)
        else:
            def check():
                check_alias_finish(event)
                if args.if_record is not None:
                    check_approval(event, args.if_record)
                if args.if_state is not None:
                    items, aliases = fold(read_events())
                    state = (items.get(aliases.get(event["item"], event["item"])) or {}).get("state")
                    if state != args.if_state:
                        raise NotWritten(f"{event['item']} is {state or 'not in the ledger'} now, not "
                                         f"{args.if_state}; wrote nothing")
                if args.if_absent:
                    items, aliases = fold(read_events())
                    why = absent_problem(items, event, aliases)
                    if why:
                        raise NotWritten(why)
                if args.absorb_building_only:
                    why = held_absorb_problem(fold(read_events())[0], event)
                    if why:
                        raise NotWritten(why)
            line = append_events([event], check)
    except NotWritten as error:
        print(f"train note: {error}", file=sys.stderr)
        return 1
    except UsageError as error:
        print(f"train note: {error}", file=sys.stderr)
        return 2
    except ControllerUnreachable as error:
        print(f"train note: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    except OutcomeUnknown as error:
        print(f"train note: {error}", file=sys.stderr)
        return UNKNOWN_EXIT
    sys.stdout.write(line)
    warning = bare_pr_warning(event)
    if warning:
        print(f"train note: warning: {warning}", file=sys.stderr)
    return 0


# A bare name past these states should be a PR by now. Not blocked: a branch can
# block before its PR exists.
BARE_WARN_STATES = ("pr-open", "ready", "merged")


def bare_pr_warning(event):
    """What to tell a worker who noted a PR-stage state under a branch name, or None.
    The note is kept: it still counts, and a PR note at the same worktree absorbs it."""
    if is_pr_item(event["item"]) or event.get("state") not in BARE_WARN_STATES:
        return None
    return (f"{event['item']} is a branch name, not a PR, so the Maestro page can't offer Approve for it. "
            f"Note the PR by its number, as <repo>#<number> (api, hr, fn, if or ws), with the same --worktree; "
            f"that note takes over this item.")


def cmd_board(args):
    if args.approval_offers:
        try:
            sock = controller_socket()
            if sock is None:
                raise ledger_module.no_record()
            reply = call(sock, {"op": "approval-offers"})
        except (ControllerUnreachable, OutcomeUnknown) as error:
            print(f"train board: {error}", file=sys.stderr)
            return UNREACHABLE_EXIT
        if not reply.get("ok"):
            print(reply.get("error") or "Approval offers unavailable", file=sys.stderr)
            return HALTED_EXIT if reply.get("halted") else UNREACHABLE_EXIT
        print(json.dumps(reply))
        return 0
    if args.facts is not None and not args.html:
        print("train board: --facts needs --html", file=sys.stderr)
        return 2
    if args.html:
        if args.facts is not None:
            try:
                with open(args.facts, encoding="utf-8") as handle:
                    facts = json.load(handle)
            except (OSError, ValueError) as error:
                print(f"train board: cannot read {args.facts}: {error}", file=sys.stderr)
                return 2
            if not isinstance(facts, dict):
                print(f"train board: {args.facts} is not a facts object", file=sys.stderr)
                return 2
        else:
            sock = None if holds_record() else controller_socket()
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
            else:
                events, trains = read_train_events()
                items, aliases = fold(events)
            facts = build_facts(items, aliases, trains, None, datetime.now(timezone.utc))
        sys.stdout.write(render_board_html(facts))
        return 0
    sock = None if holds_record() else controller_socket()
    if sock is not None:
        ctx = project_lib.TrainContext(
            project_name=PROJECT.name,
            project_file=project_lib.project_file(PROJECT.name),
            state_dir=state_dir(),
            socket_path=sock,
            merge_only_repos=tuple(sorted(MERGE_ONLY_REPOS)),
        )
        snap = read_client_lib.snapshot(
            ctx,
            include_events=False,
            include_facts=not args.json,
            show_all=args.all,
        )
        rows = snap["board"]
        facts_data = snap["facts"] if snap["facts"] is not None else read_json_object(facts_snapshot_path())
        active_wave_data = snap.get("active_wave")
        approvals_data = snap.get("approvals") if isinstance(snap.get("approvals"), dict) else None
    else:
        events, trains = read_train_events()
        items, aliases = fold(events)
        rows = board_items(items, aliases, args.all)
        facts_data = read_json_object(facts_snapshot_path())
        active_wave_data = active_train(items, aliases, trains, {})
        approvals_data = None
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        if not rows:
            print("no items")
        else:
            stacked = stacked_bases(facts_data)
            print(render_table(rows, datetime.now(timezone.utc), stacked=stacked, facts=facts_data,
                               approvals=approvals_data))
        footer = render_train_footer(facts_data, active_wave=active_wave_data)
        if footer:
            print(footer)
    return 0


def cmd_help(args):
    return help_topics_lib.main([args.topic] if args.topic else [])


def cmd_events(args):
    """Every event line, exactly as the controller's store keeps it, one per line, in id order. A halted controller's
    are no answer: nothing on stdout, the halt on stderr, and HALTED_EXIT, so a reader never takes a halt for "no
    events". With the switch off there's no controller to ask: UNREACHABLE_EXIT."""
    try:
        sock = controller_socket()
        if sock is None:
            raise ledger_module.no_record()
        else:
            try:
                reply = call(sock, {"op": "events"})
            except OutcomeUnknown as error:  # a read: nothing could have been recorded
                raise ControllerUnreachable(str(error)) from None
            if isinstance(reply.get("halted"), dict):  # before ok: a halted controller's refusal is the halt too
                from .halt import refusal
                try:
                    text = refusal(reply["halted"])
                except KeyError:
                    text = reply.get("error") or "the release train is halted"
                print(f"train events: {text}", file=sys.stderr)
                return HALTED_EXIT
            if not reply["ok"]:
                print(f"train events: {reply.get('error') or 'the controller refused to list its events'}",
                      file=sys.stderr)
                return UNREACHABLE_EXIT
            lines = reply.get("lines")
            if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
                print("train events: the controller's events aren't a list of lines", file=sys.stderr)
                return UNREACHABLE_EXIT
            lines = [line.encode("utf-8") for line in lines]
    except ControllerUnreachable as error:
        print(f"train events: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    sys.stdout.flush()
    sys.stdout.buffer.write(b"".join(line + b"\n" for line in lines))
    sys.stdout.buffer.flush()
    return 0


def cmd_reconcile(args):
    """Mark deployed the rows of repos that deploy, merged in the ledger or (in any other unfinished
    state) on GitHub, whose merge GitHub proves is in production, as the owner, with the note "reconciled: ...". A dry run unless --write. The
    ledger is read from the controller and each event goes to it as a note, as `train note` sends one. In a process
    that holds the store itself (the event sink), the events go to it in one append, checked under its lock against a
    row that moved since the read (its state is not the one read). A row it can't prove is listed and left."""
    try:
        sock = controller_socket()
    except ControllerUnreachable as error:
        print(f"train reconcile: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    events, trains = read_train_events()
    items, aliases = fold(events)
    github = gather_github(items, aliases)
    planned, left = reconcile_plan(items, aliases, trains, github)
    out = {"dry_run": not args.write, "deployed": [], "left": left, "written": 0,
           "github_calls": github["calls"], "errors": list(github["errors"])}
    exit_code = 0
    written, skipped = set(), {}  # item -> why the controller wrote nothing: it moved since the read
    if args.write and planned:
        try:
            # The state each row was read in: a write goes only while the row is still in it (#157:
            # a row a failed deploy left blocked is reconciled too, not only a merged one).
            read_in = {event["item"]: (items.get(event["item"]) or {}).get("state") for event in planned}
            if sock is None:
                def still_as_read():
                    now, _ = fold(read_events())
                    moved = sorted(key for key, state in read_in.items() if (now.get(key) or {}).get("state") != state)
                    if moved:
                        raise UsageError(f"{', '.join(moved)} changed since the read. Nothing was recorded. "
                                         "Run it again.")
                append_events(planned, still_as_read)
                written.update(event["item"] for event in planned)
            else:
                # A row read in another state than merged needs if_state, which a controller on older
                # code ignores: asked first, and without it those rows are left for a run after it updates.
                features = []
                if any(state != "merged" for state in read_in.values()):
                    features = call(sock, {"op": "ping"}).get("features") or []
                for event in planned:
                    if read_in[event["item"]] != "merged" and "note_if_state" not in features:
                        skipped[event["item"]] = ("the controller runs older code that can't check this "
                                                  f"{read_in[event['item']]} row hasn't moved; run it again once "
                                                  "the controller has updated")
                        continue
                    fields = {"item": event["item"], "state": "deployed", "by": "owner", "note": event["note"]}
                    request = {"op": "note", "fields": fields, "if_state": read_in[event["item"]]}
                    if read_in[event["item"]] == "merged":
                        request["if_merged"] = True  # what a controller still on older code checks
                    reply = call(sock, request)
                    if not reply["ok"]:
                        out["error"] = reply.get("error")
                        exit_code = reply.get("exit") if isinstance(reply.get("exit"), int) else 2
                        break
                    if reply.get("written") is False:
                        skipped[event["item"]] = reply.get("why") or "the controller wrote nothing"
                    else:
                        written.add(event["item"])
        except (UsageError, OSError) as error:
            out["error"], exit_code = str(error), 2
        except ControllerUnreachable as error:
            out["error"], exit_code = str(error), UNREACHABLE_EXIT
        except OutcomeUnknown as error:
            out["error"], exit_code = str(error), UNKNOWN_EXIT
    out["written"] = len(written)
    out["deployed"] = [{"item": event["item"], "note": event["note"], "written": event["item"] in written}
                       for event in planned if event["item"] not in skipped]
    out["skipped"] = [{"item": item, "reason": why} for item, why in skipped.items()]
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print(reconcile_summary(out))
    if "error" in out:
        print(f"train reconcile: {out['error']}", file=sys.stderr)
    return exit_code


def reconcile_summary(out):
    lines = []
    for entry in out["deployed"]:
        verb = "marked" if entry["written"] else "would mark" if out["dry_run"] else "did not mark"
        lines.append(f"{verb} {entry['item']} deployed ({entry['note']})")
    lines += [f"left {entry['item']}: {entry['reason']}" for entry in out["left"]]
    lines += [f"skipped {entry['item']}: {entry['reason']}" for entry in out["skipped"]]
    lines += [f"GitHub: {error}" for error in out["errors"]]
    if out["dry_run"]:
        tail = "Dry run: nothing was written; --write writes them." if out["deployed"] else "Nothing to write."
    else:
        tail = f"Wrote {out['written']} of {len(out['deployed'])}."
    lines.append(f"{len(out['deployed'])} to mark deployed, {len(out['left'])} left. {tail}")
    return "\n".join(lines)


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="train", description="Release-train ledger.")
    commands = parser.add_subparsers(dest="command", required=True)

    help_cmd = commands.add_parser("help", help="explain common release-train situations and what happens next")
    help_cmd.add_argument("topic", nargs="?", help="topic name (omit to list topics)")
    help_cmd.set_defaults(handler=cmd_help)

    note = commands.add_parser("note", help="append a state change for one item")
    note.add_argument("--item", required=True, help="<repo>#<n> or a bare worktree name")
    note.add_argument("--state", required=True, help=" | ".join(STATES))
    note.add_argument("--session", help="worker session name")
    note.add_argument("--worktree", help="absolute path (default: git toplevel of the cwd)")
    note.add_argument("--after", action="append", metavar="ITEM",
                      help="item that must be deployed first; repeat for more; 'none' clears")
    note.add_argument("--eta", help="free text")
    note.add_argument("--by", default="worker", help="worker (default), captain, or owner (the Maestro page)")
    note.add_argument("--head", help="with --state ready: the approved SHA (default: HEAD of --worktree)")
    note.add_argument("--if-record", metavar="MARK",
                      help="with --state ready: refuse, under the ledger lock, unless the item is still what the owner was shown")
    note.add_argument("--if-state", metavar="STATE",
                      help="write only while the item is still in STATE, checked under the ledger lock; else exit 1 "
                           "and write nothing (maestro#419)")
    note.add_argument("--if-absent", action="store_true",
                      help="write only an item the ledger has never seen, checked under the ledger lock; else exit 1 and "
                           "write nothing (#979)")
    note.add_argument("--absorb-building-only", action="store_true",
                      help="write nothing, exit 1, when the note would absorb a branch-named entry at its worktree that "
                           "isn't building (a worker's hold), checked under the ledger lock (#979)")
    note.add_argument("note", nargs="?", help="free-text note (the worker's last line)")
    note.set_defaults(handler=cmd_note)

    board = commands.add_parser("board", help="show current state per item")
    board.add_argument("--all", action="store_true",
                       help="include finished items: deployed, dropped, and merged in a repo that never deploys")
    board.add_argument("--json", action="store_true", help="print folded items as JSON")
    board.add_argument("--html", action="store_true",
                       help="print a static HTML board")
    board.add_argument("--facts", metavar="FILE",
                       help="with --html: render from saved train facts --json output")
    board.add_argument("--approval-offers", action="store_true", help="read current PR offers and facts expiry as JSON")
    board.set_defaults(handler=cmd_board)

    events = commands.add_parser("events", help="print every event line as stored, one per line, in order; exits 5 "
                                                "while the controller is halted, 3 when it can't be reached")
    events.set_defaults(handler=cmd_events)

    facts = commands.add_parser("facts", help="captain: gather GitHub facts joined with the ledger")
    facts.add_argument("--json", action="store_true", help="print the full facts as JSON")
    facts.set_defaults(handler=cmd_facts)

    propose = commands.add_parser("propose", help="captain: record a proposed train")
    propose.add_argument("--file", help="JSON object with a waves list (train facts --json output works)")
    propose.add_argument("--note", help="free text; alone, the waves come from the ledger")
    propose.set_defaults(handler=cmd_propose)

    seen = commands.add_parser("seen", help="captain: record the red runs and cursor a facts file lists")
    seen.add_argument("--file", required=True, help="train facts --json output")
    seen.set_defaults(handler=cmd_seen)

    deploy_time = commands.add_parser("deploy-time",
                                      help="captain: record the deploy-time state a facts file lists")
    deploy_time.add_argument("--file", required=True, help="train facts --json output")
    deploy_time.set_defaults(handler=cmd_deploy_time)

    act = commands.add_parser("act", help="captain: carry out the failure and deploy-time plans of a facts file")
    act.add_argument("--file", required=True, help="train facts --json output")
    act.add_argument("-n", "--dry-run", action="store_true", dest="dry_run",
                     help="print what it would run; write nothing and call nothing on GitHub")
    act.set_defaults(handler=cmd_act)

    merge = commands.add_parser("merge", help="captain: merge one wave of a facts file through the project's merge script")
    merge.add_argument("--file", required=True, help="train facts --json output")
    merge.add_argument("--wave", required=True, type=int, help="the wave's number in that file")
    merge.add_argument("-n", "--dry-run", action="store_true", dest="dry_run",
                       help="print what it would run; write nothing and call nothing that writes")
    merge.set_defaults(handler=cmd_merge)

    pin = commands.add_parser("pin", help="captain: pin a merged wave's SHAs, run the hook's checks, print what ships")
    pin.add_argument("--wave", type=int, required=True, help="the wave last merged")
    pin.add_argument("-n", dest="dry_run", action="store_true",
                     help="print what it would run; no check is run and nothing is pinned")
    pin.set_defaults(handler=cmd_pin)

    override = commands.add_parser("override",
                                   help="the Maestro page: record the owner's override of the hook's hold")
    override.add_argument("--wave", type=int, required=True, help="the wave whose held repo may deploy inside its window")
    override.add_argument("--pin", required=True, help="the pin_id of the pin the owner was shown")
    override.add_argument("--reason", required=True, help="why; the hook's deploy gets it as the override's reason")
    override.add_argument("--by", help="owner: an override comes from the Maestro page, and anything else is refused")
    override.add_argument("-n", dest="dry_run", action="store_true", help="print what it would record; write nothing")
    override.set_defaults(handler=cmd_override)

    deploy_now = commands.add_parser("deploy-now",
                                     help="the Maestro page: record the owner's Deploy now, past the wait for joins")
    deploy_now.add_argument("--wave", type=int, required=True, help="the wave to stop waiting")
    deploy_now.add_argument("--pin", required=True, help="the pin_id of the pin the owner was shown")
    deploy_now.add_argument("--by", help="owner: a Deploy now comes from the Maestro page, and anything else is refused")
    deploy_now.add_argument("-n", dest="dry_run", action="store_true", help="print what it would record; write nothing")
    deploy_now.set_defaults(handler=cmd_deploy_now)

    deploy = commands.add_parser("deploy", help="captain: deploy a wave at its clean pin through the project's deploy")
    deploy.add_argument("--wave", type=int, required=True, help="the wave to deploy or resume")
    deploy.add_argument("-n", dest="dry_run", action="store_true",
                        help="print what it would run; write nothing and call nothing that writes")
    deploy.set_defaults(handler=cmd_deploy)

    abandon = commands.add_parser("abandon", help="drop a wave that holds the train; writes one event, through the "
                                                  "controller when its switch is on")
    abandon.add_argument("--wave", type=int, required=True, help="the wave to drop")
    abandon.add_argument("--reason", required=True, help="why, for the ledger")
    abandon.add_argument("--by", choices=RERUN_BY, default="owner",
                         help="who drops it: owner (default) or maestro (Trakker's train repair); a label for the "
                              "ledger, it changes no check")
    abandon.add_argument("-n", dest="dry_run", action="store_true", help="print what it would record; write nothing")
    abandon.set_defaults(handler=cmd_abandon)

    request = commands.add_parser("request", help="captain: start a deploy the owner asked for in the captain's "
                                                  "session, with no merge and no approved PR")
    request.add_argument("--repos", required=True, help="comma list of service repos: " + ", ".join(SERVICE_REPOS))
    request.add_argument("--reason", required=True, help="the owner's words, for the ledger")
    request.add_argument("-n", dest="dry_run", action="store_true", help="print what it would record; write nothing")
    request.set_defaults(handler=cmd_request)

    rerun = commands.add_parser("rerun", help="drop the failed wave that holds the train and redeploy the repo it "
                                              "failed in at the commit that failed; through the controller")
    rerun.add_argument("--wave", type=int, required=True, help="the failed wave")
    rerun.add_argument("--repo", required=True, help="the repo it failed in: " + ", ".join(SERVICE_REPOS))
    rerun.add_argument("--sha", required=True, help="the commit that failed: the wave's pin for the repo (7 to 40 hex)")
    rerun.add_argument("--run", required=True, help="the failed run its deploy names: a run URL or id, or a failed local deploy's event:N (#817)")
    rerun.add_argument("--reason", help="more words for the ledger, after what the rerun is")
    rerun.add_argument("--by", choices=RERUN_BY, default="owner",
                       help="who asks: owner (default) or maestro (bin/maestro's rerun); a label, it changes no check")
    rerun.add_argument("-n", dest="dry_run", action="store_true",
                       help="check it all and say what it would record; write nothing")
    rerun.set_defaults(handler=cmd_rerun)

    confirm = commands.add_parser("confirm-deploy", help="the owner's Confirm: a deploy run the controller can't account "
                                                         "for started nothing, so its repo deploys again")
    confirm.add_argument("run", help="the deploy run's number, as its attention row and hold name it")
    confirm.add_argument("--by", choices=OWNER_OPS_BY, default="owner",
                         help="who asks: owner (default) or maestro (bin/maestro's confirm-deploy); a label, it changes "
                              "no check")
    confirm.set_defaults(handler=cmd_confirm_deploy)

    refresh = commands.add_parser("refresh", help="read GitHub's facts now, through the controller (at most once a minute)")
    refresh.add_argument("--soon", action="store_true", help="queue one read if already refreshing or rate-limited")
    refresh.add_argument("--by", choices=OWNER_OPS_BY, default="owner",
                         help="who asks: owner (default) or maestro (bin/maestro's refresh); a label, it changes no check")
    refresh.add_argument("--retry-pin", nargs=2, metavar=("WAVE", "PIN"),
                         help="retry the current unclean pin instead of refreshing GitHub facts")
    refresh.set_defaults(handler=cmd_refresh)

    ship = commands.add_parser("ship-when-ready", help="the owner's ship when ready, through Maestro on his word: the "
                                                       "controller approves ITEM for him once its PR is open, mergeable "
                                                       "and passing")
    ship.add_argument("item", help="a PR item, or the bare item its PR will absorb")
    ship.add_argument("--cancel", action="store_true", help="take it back; voids the approval if it was written")
    ship.add_argument("--by", choices=("maestro",), required=True,
                      help="maestro (bin/maestro's ship-when-ready): the owner approves on the page himself")
    ship.set_defaults(handler=cmd_ship_when_ready)

    caution = commands.add_parser("caution", help="Trakker's caution on a PR's merge: a short reason the Maestro page "
                                                  "shows beside its Approve. Advice only, never a block")
    caution.add_argument("item", help="the PR item, such as app#101, or the bare item its PR will absorb")
    what = caution.add_mutually_exclusive_group(required=True)
    what.add_argument("--reason", help="one line, at most 200 characters, such as \"merge after app#101\"")
    what.add_argument("--clear", action="store_true", help="take the caution off")
    caution.add_argument("--by", choices=("maestro",), required=True, help="maestro (bin/maestro's caution)")
    caution.set_defaults(handler=cmd_caution)

    hold = commands.add_parser("hold", help="Trakker's hold on an approved PR's merge: it stays approved, and neither "
                                            "joins a wave nor merges until Trakker lifts it or the owner taps Merge "
                                            "anyway on the Maestro page")
    hold.add_argument("item", help="the approved PR item, such as app#101")
    what = hold.add_mutually_exclusive_group(required=True)
    what.add_argument("--reason", help="why it's held: one line, at most 200 characters")
    what.add_argument("--lift", metavar="WHY", help="lift the hold, with why: one line, at most 200 characters")
    hold.add_argument("--by", choices=("maestro",), required=True, help="maestro (bin/maestro's release hold)")
    hold.set_defaults(handler=cmd_hold)

    again = commands.add_parser("try-again", help="Trakker's one Try again for each commit, in a repo that releases with "
                                                  "its own command: of a PR that failed to merge, or of its latest deploy")
    again.add_argument("repo", help="the repo, such as app")
    what = again.add_mutually_exclusive_group(required=True)
    what.add_argument("--pr", type=int, help="the PR that failed, by number")
    what.add_argument("--sha", help="the commit whose deploy failed, at least 7 digits of it")
    again.add_argument("--by", choices=("maestro",), required=True, help="maestro (bin/maestro's release try-again)")
    again.set_defaults(handler=cmd_try_again)

    write = commands.add_parser("write", help="the production write runner (#185): propose, withdraw, list, show")
    write_commands = write.add_subparsers(dest="write_command", required=True)
    write_commands.add_parser("propose", help="propose a write: the proposal as JSON on stdin (maestro propose-write "
                                              "builds it); the owner approves it on the Maestro page")
    withdraw = write_commands.add_parser("withdraw", help="take back your own write before it runs")
    withdraw.add_argument("id", type=int, help="the write's number")
    withdraw.add_argument("--proposer", required=True, help="the proposing session's id")
    write_commands.add_parser("list", help="every write, without its files' text and output")
    show = write_commands.add_parser("show", help="one write in full: the command, its files and its output")
    show.add_argument("id", type=int, help="the write's number")
    write.set_defaults(handler=cmd_write)

    reconcile = commands.add_parser("reconcile", help="mark deployed the merged PRs GitHub proves are in production; "
                                                      "a dry run unless --write")
    reconcile.add_argument("--write", action="store_true", help="write the deployed events, as the owner")
    reconcile.add_argument("--json", action="store_true", help="print the result as JSON")
    reconcile.set_defaults(handler=cmd_reconcile)

    serve = commands.add_parser("serve", help="--url: print the URL the controller recorded (the release page is retired)")
    serve.add_argument("--url", action="store_true", help="print the URL the controller last recorded, and exit")
    for flag in ("--port", "--owner", "--host", "--public-port"):
        # The retired release page's flags, as its old LaunchAgent passes them: taken, so cmd_serve's
        # refusal says why, and never used.
        serve.add_argument(flag, dest="retired_flags", action="append", help=argparse.SUPPRESS)
    serve.set_defaults(handler=cmd_serve)

    why = commands.add_parser("why", help="explain one red GitHub Actions run; saves its job logs, and has "
                                            "the controller keep the failures it read")
    why.add_argument("repo", help=" | ".join(REPOS))
    why.add_argument("run", help="a run id, or a run URL for that repo")
    why.add_argument("--attempt", type=int, metavar="N",
                     help="the attempt to explain (default: the latest, or the URL's /attempts/N)")
    why.set_defaults(handler=cmd_why)

    saved = commands.add_parser("why-saved", help="print the failures train why kept, one job a line of JSON; asks "
                                                  "GitHub nothing")
    saved.add_argument("repo", nargs="?", help=" | ".join(REPOS) + " (default: every repo)")
    saved.add_argument("run", nargs="?", help="a run id, or a run URL for that repo (default: every run)")
    saved.add_argument("--attempt", type=int, metavar="N", help="one attempt of the run (default: every one)")
    saved.set_defaults(handler=cmd_why_saved)

    importer = commands.add_parser("import", help="the controller's cutover: import the JSONL ledger, strictly, into "
                                                  "a new SQLite store")
    importer.add_argument("--from", dest="source", required=True, metavar="LEDGER", help="the JSONL ledger to read")
    importer.add_argument("--db", required=True, metavar="DB", help="the SQLite store to create")
    importer.add_argument("-n", dest="dry_run", action="store_true",
                          help="check the whole import, in memory; write nothing")
    importer.set_defaults(handler=cmd_import)

    project = commands.add_parser("project", help="the project this runs: show its configuration, or write a "
                                                  "project.json for one")
    project_commands = project.add_subparsers(dest="project_command", required=True)
    show = project_commands.add_parser("show", help="print the configuration in force, as JSON")
    show.set_defaults(handler=cmd_project_show)
    # OWN_PARSER runs it; it's listed here so `train project --help` names it.
    project_commands.add_parser("init", help="write a project.json that names the project's hook (--name, "
                                             "--hook, --to); it needs no project")
    repos = project_commands.add_parser("repos", help="print the project's `repos` setting as its hook has it, checked "
                                                      "against git, and how the project file differs")
    repos.add_argument("--write", action="store_true", help="save it in project.json, after a backup beside it")
    repos.set_defaults(handler=cmd_project_repos)
    # Before any project loads too, as init is.
    issue_repos = project_commands.add_parser("issue-repos", help="the GitHub repos of every project on this machine, "
                                                                  "from the project files alone")
    issue_repos.set_defaults(handler=lambda args: project_lib.issue_repos_main([]))

    # OWN_PARSER runs it; it's listed here so `train --help` names it.
    commands.add_parser("release-check", help="check a repo's release command: whether its status answer is one "
                                              "Maestro would take")

    from .controller import cmd_controller, add_controller_arguments
    controller = commands.add_parser("controller", help="the release-train controller: the store's one writer, its "
                                                        "socket and the owner API, in the foreground")
    add_controller_arguments(controller)
    controller.set_defaults(handler=cmd_controller)

    from .halt import cmd_halt
    halt = commands.add_parser("halt", help="after a halt on a damaged record: replay its journal into the repaired "
                                            "store, or clear it; run with the controller stopped")
    halt_commands = halt.add_subparsers(dest="halt_command", required=True)
    for name, text in (("replay", "replay the halt journal into a repaired or restored store, each entry checked "
                                  "against GitHub"),
                       ("clear", "end the halt, once the store checks out and the journal is replayed")):
        command = halt_commands.add_parser(name, help=text)
        command.add_argument("--db", help="the SQLite store (default: the controller's)")
        command.set_defaults(handler=cmd_halt)
    return parser.parse_args(argv)


def cmd_project_show(args):
    project = PROJECT
    print(json.dumps({"name": project.name, "project_file": project_lib.project_file(project.name),
                      "hook": project.hook_path, "owner": project.page_owner, "github_owner": project.owner, "github_author": project.author,
                      "repos": project.config["repos"], "repos_from": "project.json" if project.file_repos else "the hook",
                      "release": project.release, "deploy_order": list(project.deploy_order),
                      "page_mount": project.page_mount, "maestro_bin": project.maestro_bin,
                      "owner_notices": list(project.owner_notices), "trakker": project.trakker,
                      "join_wait_minutes": project.join_wait_minutes,
                      "agent_roots": list(project.agent_roots),
                      "workstream_docs": project.workstream_docs,
                      "state": state_dir(), "store": project.store_path()},
                     indent=2, ensure_ascii=False))
    return 0


def cmd_project_repos(args):
    """The project's repos as its hook has them, for project.json (#1576). Exit 1 when git, or the file, says otherwise."""
    project = PROJECT
    try:
        block = project_lib.hook_repos(project.hook_config, project.release)
        repos, owner = project_lib.file_repos({"repos": block}, "the hook")
    except UsageError as error:
        print(f"train project repos: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"repos": block}, indent=2, ensure_ascii=False))
    wrong = [problem for key, repo in repos.items() if (problem := project_lib.checkout_problem(key, repo, owner))]
    for problem in wrong:
        print(f"git disagrees: {problem}", file=sys.stderr)
    differ = project.repo_problems() if project.file_repos is not None else []
    if project.file_repos is None:
        print(f"{project.path} has no repos yet, so no merge, pin or deploy starts.", file=sys.stderr)
    for problem in differ:
        print(f"differs: {problem}", file=sys.stderr)
    if not args.write:
        return 1 if wrong or differ else 0
    if wrong:
        print("Nothing was written: fix the hook or the checkout first.", file=sys.stderr)
        return 1
    if project.file_repos is not None and not differ:
        print(f"{project.path} already has them. Nothing was written.", file=sys.stderr)
        return 0
    try:
        backup = project_lib.write_repos(project.path, block)
    except (OSError, ValueError) as error:
        print(f"train project repos: {project.path} wasn't changed: {error}", file=sys.stderr)
        return 1
    print(f"Wrote {project.path}; the file before is {backup}. Restart the project's release controller to use it.",
          file=sys.stderr)
    return 0


# These read the ledger through the controller's socket: with the switch off they refuse.
CONTROLLER_READS = ("board", "facts", "reconcile")
# With the switch on, these refuse: each would write the ledger itself, which the controller owns, and the controller
# runs their work. With it off they refuse too: there's no record to write. They run only where the store is the event
# source and sink, in the controller's own process. train abandon isn't one: with the switch on it goes to the
# controller's abandon op (pin.cmd_abandon).
LEDGER_WRITERS = ("propose", "seen", "deploy-time", "act", "merge", "pin", "override", "deploy-now",
                  "deploy", "request")


def holds_record():
    """Whether this process holds the store itself: the event source and sink a controller sets."""
    return ledger_module.EVENT_SOURCE is not None and ledger_module.EVENT_SINK is not None


# Commands that read their own options. bin/train runs them before any project loads; main, for a caller in process.
OWN_PARSER = ((["project", "init"], project_lib.init_main), (["release-check"], release_lib.check_main))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    for words, run in OWN_PARSER:
        if argv[:len(words)] == words:
            return run(argv[len(words):])
    args = parse_args(argv)
    try:
        # board --html --facts FILE renders that file alone: no record to read, so no controller needed.
        reads_only_a_file = args.command == "board" and getattr(args, "facts", None) is not None
        if (args.command in CONTROLLER_READS and not reads_only_a_file) or args.command in LEDGER_WRITERS:
            sock = controller_socket()
            if sock is not None and args.command in LEDGER_WRITERS:
                print(f"train {args.command}: the release train controller owns the ledger (its switch is "
                      f"{os.path.join(state_dir(), 'controller.json')}), so this command won't write it. "
                      "Nothing was recorded.", file=sys.stderr)
                return 2
            if sock is not None:
                ledger_module.set_event_source(socket_events(sock))
            elif not holds_record():
                raise ledger_module.no_record()
        return args.handler(args)
    except ControllerUnreachable as error:
        print(f"train {args.command}: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
