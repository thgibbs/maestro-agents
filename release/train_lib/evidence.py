"""The evidence `train why` keeps (#713): what it read of each failed job of a judged run, in the train's store, so a later
analysis reads it there once GitHub has dropped the run.

`train why` never opens the store. It sends what it read to the controller, the store's one writer, as the `why-save` op;
a judgement the controller makes itself (`train rerun`'s) calls the same write. `train why-saved` reads it back through
the `why-saved` op and asks GitHub nothing.

One row a job of an attempt (why_jobs, store.SCHEMA_V12). Judging again replaces it, except that a log GitHub no longer
serves never replaces what was read of it while it did.
"""

import json
import sys

from .client import (
    UNREACHABLE_EXIT, ControllerUnreachable, OutcomeUnknown, call, controller_socket,
)
from .common import REPO_NAMES, REPOS, UsageError
from .ledger import is_count
from .why import WHY_KEEP_BYTES, WHY_RUN_ID, why_target, why_verdict

SAVE_CALL_SECONDS = 10  # the verdict is already out: a controller that takes longer isn't waited for
SAVED_PAGE = 100        # rows one answer holds: 100 of the largest are a tenth of client.MAX_ANSWER
MAX_JOBS = 100          # what one page of GitHub's job list holds, all that train why reads
MAX_TEXT = 300          # safe_line's limit
RUN_FIELDS = {"repo", "run", "attempt", "workflow", "started_at", "jobs"}
JOB_FIELDS = {"id", "name", "conclusion", "log", "problem", "evidence"}
EVIDENCE_LISTS = ("tests", "errors", "lines")
TEST_FIELDS = {"kind", "project", "file", "test", "message", "flake", "lines"}


def is_text(value, optional=False):
    return value is None and optional or isinstance(value, str) and len(value) <= MAX_TEXT


def are_lines(value):
    return isinstance(value, list) and all(map(is_text, value))


def is_test(value):
    return (isinstance(value, dict) and set(value) == TEST_FIELDS and are_lines(value["lines"])
            and all(is_text(value[name], optional=True) for name in ("project", "file", "flake"))
            and all(is_text(value[name]) for name in ("kind", "test", "message")))


def is_error(value):
    return (isinstance(value, dict) and set(value) - {"summary"} == {"line", "flake"} and is_text(value["line"])
            and is_text(value["flake"], optional=True) and value.get("summary", True) is True)


def is_evidence(value):
    """Whether this is why.why_evidence's shape, all the way down: it may replace a good row."""
    return (isinstance(value, dict) and set(value) == {*EVIDENCE_LISTS, "cut"} and are_lines(value["lines"])
            and isinstance(value["tests"], list) and all(map(is_test, value["tests"]))
            and isinstance(value["errors"], list) and all(map(is_error, value["errors"]))
            and isinstance(value["cut"], dict) and set(value["cut"]) == set(EVIDENCE_LISTS)
            and all(map(is_count, value["cut"].values())))


def job_problem(job):
    if not isinstance(job, dict) or set(job) != JOB_FIELDS:
        return f"a job takes {', '.join(sorted(JOB_FIELDS))}"
    if not is_count(job["id"], 1) or job["id"] >= 2 ** 63:
        return "a job's id must be a positive number"
    if not is_text(job["name"]) or not is_text(job["conclusion"]) or not is_text(job["problem"], optional=True):
        return f"a job's name, conclusion and problem are text of at most {MAX_TEXT} characters"
    evidence = job["evidence"]
    if job["log"] == "unread":
        return None if evidence is None and job["problem"] else "an unread log has a reason and no evidence"
    if job["log"] != "read" or job["problem"] is not None:
        return "a job's log is read, with no problem, or unread"
    if not is_evidence(evidence):
        return f"a read log's evidence is {', '.join(EVIDENCE_LISTS)} and cut, in train why's own shape"
    if len(json.dumps(evidence)) > WHY_KEEP_BYTES:
        return f"a job's evidence is at most {WHY_KEEP_BYTES} bytes"
    return None


def record_problem(record):
    """Why the controller won't keep this record (why.why_record's shape), or None."""
    if not isinstance(record, dict) or set(record) != RUN_FIELDS:
        return f"a judged run takes {', '.join(sorted(RUN_FIELDS))}"
    if record["repo"] not in REPO_NAMES:
        return f"unknown repo {record['repo']!r}"
    if not isinstance(record["run"], str) or not WHY_RUN_ID.fullmatch(record["run"]):
        return "run must be a run id"
    if not is_count(record["attempt"], 1) or record["attempt"] >= 2 ** 63:
        return "attempt must be 1 or more"
    if not is_text(record["workflow"], optional=True) or not is_text(record["started_at"], optional=True):
        return f"workflow and started_at are text of at most {MAX_TEXT} characters"
    jobs = record["jobs"]
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= MAX_JOBS:
        return f"a judged run has 1 to {MAX_JOBS} failed jobs"
    problem = next(filter(None, map(job_problem, jobs)), None)
    if problem is None and len({job["id"] for job in jobs}) != len(jobs):
        return "a job is listed twice"
    return problem


def save_evidence(record):
    """train why's save: hand the record to the controller. Raises when it wasn't kept."""
    sock = controller_socket()
    if sock is None:
        raise UsageError("the release train controller's switch is off, so there is no store to keep it in")
    try:
        reply = call(sock, {"op": "why-save", "fields": record}, timeout=SAVE_CALL_SECONDS)
    except OutcomeUnknown:
        raise UsageError("the controller took it and didn't answer, so the evidence may not have been saved") from None
    if not reply["ok"]:
        raise UsageError(reply.get("error"))


def cmd_why(args):
    try:
        return why_verdict(args.repo, args.run, args.attempt, save=save_evidence)
    except UsageError as error:
        print(f"train why: {error}", file=sys.stderr)
        return 2


def saved_request(fields):
    """The why-saved op's fields, checked: (repo, run, attempt, after), or UsageError."""
    if not isinstance(fields, dict) or set(fields) - {"repo", "run", "attempt", "after"}:
        raise UsageError("why-saved takes repo, run, attempt and after, nothing else")
    repo, run, attempt, after = (fields.get(name) for name in ("repo", "run", "attempt", "after"))
    if repo is not None and repo not in REPOS or run is not None and (repo is None or not isinstance(run, str)) \
            or attempt is not None and (run is None or not is_count(attempt, 1)) \
            or after is not None and not is_count(after):
        raise UsageError("why-saved takes a known repo, a run id of it, an attempt of that run and a row to start after")
    return repo, run, attempt, after or 0


def saved_view(row):
    """One kept job, as train why-saved prints it. An unread log has no tests, errors or lines at all."""
    view = {"repo": row["repo"], "run": row["run_id"], "attempt": row["attempt"], "workflow": row["workflow"],
            "started_at": row["started_at"], "judged_at": row["judged_at"], "job_id": row["job_id"], "job": row["job"],
            "conclusion": row["conclusion"], "log": row["log"], "problem": row["problem"]}
    return view if row["evidence"] is None else dict(view, **json.loads(row["evidence"]))


def cmd_why_saved(args):
    """train why-saved: print what the train kept, one job a line of JSON, oldest first. Asks GitHub nothing."""
    fields, found = {"repo": args.repo}, 0
    try:
        if args.run is not None:
            fields["repo"], fields["run"], fields["attempt"] = why_target(args)
        elif args.attempt is not None:
            raise UsageError("--attempt needs a run")
        sock = controller_socket()
        if sock is None:
            raise ControllerUnreachable("the release train controller's switch is off, so there is no store to read.")
        while True:
            reply = call(sock, {"op": "why-saved", "fields": fields})
            if not reply["ok"]:
                raise UsageError(reply.get("error"))
            for job in reply["jobs"]:
                print(json.dumps(job, ensure_ascii=False))
            found += len(reply["jobs"])
            if reply["after"] is None:
                break
            fields["after"] = reply["after"]
    except UsageError as error:
        print(f"train why-saved: {error}", file=sys.stderr)
        return 2
    except (ControllerUnreachable, OutcomeUnknown) as error:  # a read: nothing could have been recorded
        print(f"train why-saved: {error}", file=sys.stderr)
        return UNREACHABLE_EXIT
    if not found:
        print("train why-saved: nothing saved for that", file=sys.stderr)
        return 1
    return 0
