"""`train confirm-deploy RUN` and `train refresh`: two owner actions the controller takes over its socket, for
the owner by hand and for Maestro on his word (`maestro confirm-deploy`, `maestro refresh`). `train ship-when-ready
ITEM [--cancel]`, the owner's ship when ready, only through Maestro on his word (`maestro ship-when-ready`). And
`train controller update`, which a deploy of new release/ code runs.

- confirm-deploy: the owner's Confirm that a deploy run the controller can't account for (an ambiguous
  deploy_runs row) started nothing, so its repo may deploy again (Controller.confirm_deploy_run, which
  holds every check).
- refresh: read GitHub's facts now, once, in the background, instead of waiting for the loop
  (ReleaseServer.refresh: one at a time, and at most once a minute).
- ship-when-ready: mark a PR, or the bare item its PR will absorb, to be approved for the owner once it's ready
  (open, mergeable, its checks passing); --cancel takes it back, and voids the approval if it was written
  (Controller.op_ship_when_ready, Loop.fire_ship_when_ready). `--by maestro` only: the owner taps Approve himself.
- caution: Trakker's caution on a PR's merge (#258), on its own judgment: a short reason the Maestro page shows beside
  the PR's Approve, or --clear (Controller.op_caution). Advice only: it never approves, holds or blocks anything.
  `--by maestro` only.
- try-again: Trakker's one Try again for each commit (#1591), in a repo that releases with its own command
  (Controller.op_try_again). `--by maestro` only: the owner's is on the page.
- controller update: the controller restarts on the checkout's code once it is quiet (Controller.op_update,
  Controller.restart_if_quiet). A controller started before the op answers it "unknown op": exit 2.

Each goes to the controller as its op (Controller.op_confirm_deploy, Controller.op_refresh, Controller.op_update),
as `train rerun` does. With the switch off there is no controller to ask, so each refuses. `--by` is a
label for who asked, owner or maestro, and changes no check. A refusal is one line on stderr and exit 2,
nothing recorded; exit 3 and 4 are the socket's, as for train note.
"""

import json
import sys

from .client import UNKNOWN_EXIT, UNREACHABLE_EXIT, ControllerUnreachable, OutcomeUnknown, call, controller_socket
from .owner_contract import RUN_ID

OWNER_OPS_BY = ("owner", "maestro")


def by_problem(by):
    """Why a request's by isn't one this takes, or None."""
    return None if by in OWNER_OPS_BY else f"by must be one of {', '.join(OWNER_OPS_BY)}"


def ask(command, request):
    """Send one op to the controller and print its answer as train does: exit 0 and the reply's JSON,
    or one line on stderr and the reply's exit."""
    try:
        sock = controller_socket()
    except ControllerUnreachable as error:
        print(f"train {command}: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    if sock is None:
        print(f"train {command}: it goes through the release train controller, and its switch is off. Nothing was "
              "recorded.", file=sys.stderr)
        return 2
    try:
        reply = call(sock, request)
    except ControllerUnreachable as error:
        print(f"train {command}: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    except OutcomeUnknown as error:
        print(f"train {command}: {error}", file=sys.stderr)
        return UNKNOWN_EXIT
    if not reply["ok"]:
        print(f"train {command}: {reply.get('error')}", file=sys.stderr)
        return reply.get("exit") if isinstance(reply.get("exit"), int) else 2
    print(json.dumps({key: value for key, value in reply.items() if key != "ok"}, indent=2, ensure_ascii=False))
    return 0


def cmd_confirm_deploy(args):
    if not RUN_ID.fullmatch(args.run):
        print(f"train confirm-deploy: {args.run!r} isn't a deploy run number. Nothing was recorded.", file=sys.stderr)
        return 2
    return ask("confirm-deploy", {"op": "confirm-deploy", "fields": {"run": int(args.run), "by": args.by}})


def cmd_refresh(args):
    fields = {"by": args.by}
    if args.retry_pin:
        fields["retry_pin"] = args.retry_pin
    if args.soon:
        fields["soon"] = True
    return ask("refresh", {"op": "refresh", "fields": fields})


def cmd_ship_when_ready(args):
    return ask("ship-when-ready", {"op": "ship-when-ready",
                                   "fields": {"item": args.item, "cancel": args.cancel, "by": args.by}})


def cmd_caution(args):
    return ask("caution", {"op": "caution", "fields": {"item": args.item, "reason": None if args.clear else args.reason,
                                                      "by": args.by}})


def cmd_hold(args):
    return ask("hold", {"op": "hold", "fields": {"item": args.item, "hold": args.lift is None,
                                                "reason": args.reason if args.lift is None else args.lift, "by": args.by}})


def cmd_try_again(args):
    what = {"pr": args.pr} if args.pr is not None else {"sha": args.sha}
    return ask("try-again", {"op": "try-again", "fields": {"repo": args.repo, **what}})


def cmd_controller_update(args):
    return ask("controller update", {"op": "update"})
