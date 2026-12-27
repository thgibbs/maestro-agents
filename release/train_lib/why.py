"""`train why`: explain one red run."""

import argparse
import json
import os
import re
import shutil
import stat
import sys
import tempfile

from .common import OWNER, PROJECT, REPO_NAMES, REPOS, UsageError
from .ledger import is_count
from .github import gh_binary, GitHub
from .logs import log_lines
from .classify import KNOWN_FLAKES, RED_CONCLUSIONS, failure_text, row_explains, signature_verdict
from .failures import failed_jobs, read_red_logs, safe_line


# ---------------------------------------------------------------------------
# train why: explain one red run. It reads GitHub and writes only the saved job
# logs: no ledger, no locks, no facts file, no rerun, no issue. What it read goes to
# its caller's save (evidence.py), which hands it to the controller, the store's one writer.

WHY_RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
WHY_RUN_URL = re.compile(r"https://github\.com/([^/\s]+)/([^/\s]+)/actions/runs/([1-9][0-9]{0,19})"
                         r"(?:/attempts/([0-9]{1,9}))?(?:/job/[0-9]+)?/?(?:[?#]\S*)?")
WHY_EXIT_CODE = re.compile(r"^##\[error\]Process completed with exit code (\d+)\.?\s*$")
# The hook's summary line: one that restates the failed tests listed above it, so it
# needs no row of its own. It never counts as a failure read: a job with only this line
# stays unexplained.
WHY_SESSION_LINE = re.compile(PROJECT.config.get("summary_line") or r"(?!)")
WHY_MAX_TESTS = 20     # failed tests printed per job, the unexplained first
WHY_MAX_LINES = 15     # detail lines, and error lines, printed per job
# What the train keeps of one job (#713), more than is printed and still bounded: each line is
# safe_line's, masked and clipped.
WHY_KEEP_TESTS = 200
WHY_KEEP_LINES = 50        # error lines, and detail lines outside any test
WHY_KEEP_TEST_LINES = 30   # detail lines of one test
WHY_KEEP_BYTES = 64 * 1024  # one job's evidence, as JSON


def why_target(args):
    """(repo, run id, attempt or None) from the arguments, or UsageError."""
    if args.repo not in REPO_NAMES:
        raise UsageError(f"unknown repo {args.repo!r} (known: {', '.join(REPOS)})")
    attempt = args.attempt
    if attempt is not None and attempt < 1:
        raise UsageError("--attempt must be 1 or more")
    if WHY_RUN_ID.fullmatch(args.run):
        return args.repo, args.run, attempt
    match = WHY_RUN_URL.fullmatch(args.run)
    if not match:
        raise UsageError(f"bad run {args.run!r}: expected a run id or a run URL")
    owner, name, run_id, in_url = match.groups()
    if f"{owner}/{name}".lower() != f"{OWNER}/{REPO_NAMES[args.repo]}".lower():
        raise UsageError(f"run URL is for {owner}/{name}, not {args.repo} ({OWNER}/{REPO_NAMES[args.repo]})")
    if in_url is not None:
        if int(in_url) < 1:
            raise UsageError("the URL's attempt must be 1 or more")
        if attempt is not None and attempt != int(in_url):
            raise UsageError(f"--attempt {attempt} disagrees with the URL's attempt {in_url}")
        attempt = int(in_url)
    return args.repo, run_id, attempt


def why_log_dir():
    """The private directory for saved logs, or UsageError. Checked with lstat
    after the mkdir, so nothing is written through a link or another's directory."""
    path = os.path.join(tempfile.gettempdir(), f"{PROJECT.name}-train-why-{os.getuid()}")
    try:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(path)
    except OSError as error:
        raise UsageError(f"cannot use log directory {path}: {error}") from error
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise UsageError(f"refusing log directory {path}: it must be a directory you own, mode 0700")
    return path


def why_save_log(directory, repo, run_id, attempt, job, text):
    """Save one raw job log. Returns (path, None), or (None, what went wrong)."""
    path = os.path.join(directory, f"{repo}-{run_id}-a{attempt}-job{job['id']}.log")
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", errors="replace") as handle:
            handle.write(text)
    except OSError as error:
        return None, str(error)
    return path, None


def why_judge(job, part):
    """One job's failures against the known flakes. Exit 0 needs "explained" on
    every job, and this is stricter than signature_verdict over the whole run,
    which is satisfied by covered tests alone. Here each job must stand on its
    own: a job with nothing parsed, an error line no row explains beside covered
    tests, a node failure outside any test's block, or a job that didn't end in
    plain failure (a timeout isn't accounted for by the tests it printed) all
    leave the job unexplained. A block_ambiguous test fails row_explains."""
    signature = signature_verdict(part)[0]
    lines = failure_text(part)
    rows = [row for row in KNOWN_FLAKES
            if sum(1 for line in lines if re.search(row["pattern"], line)) >= row.get("min_count", 1)]
    # Each test against every eligible row, on its own text. signature_verdict's
    # covered map is keyed by job and id, so a repeat of one id shares its entry
    # whatever its own failure was.
    tests = [(test, next((row for row in rows if row_explains(row, test)), None)) for test in part["tests"]]
    run_rows = [row for row in rows if not row.get("test") and not row.get("also")]
    errors = []
    for line in part["errors"]:
        errors.append((line, next((row for row in run_rows if re.search(row["pattern"], line)), None)))
    nested = {id(sub) for test in part["tests"] for sub in test["subtests"]}
    stray = [sub for sub in part["subtests"] if id(sub) not in nested]
    explained = (job.get("conclusion") == "failure" and signature is not None and not stray
                 and all(row for _, row in tests)
                 and all(row or WHY_SESSION_LINE.search(line) for line, row in errors))
    return {"tests": tests, "errors": errors, "stray": stray, "explained": explained}


def why_print_capped(lines, limit, what, log_path, emit=print):
    for line in lines[:limit]:
        emit(f"  {line}")
    if len(lines) > limit:
        emit(f"  {len(lines) - limit} more {what} cut; see {log_path or 'the job log'}")


def why_print_job(job, read, emit=print):
    """One failed job's block. read is None when its log wasn't read."""
    emit(f"job {safe_line(job.get('name') or job['id'])}: {safe_line(job.get('conclusion'))}")
    steps = job.get("steps") if isinstance(job.get("steps"), list) else []
    failed = [step.get("name") for step in steps if isinstance(step, dict) and step.get("conclusion") in RED_CONCLUSIONS]
    emit(f"  failed step: {', '.join(safe_line(name) for name in failed) if failed else 'none listed'}")
    if read is None:
        emit("  log not read")
        return
    codes = read["codes"]
    emit(f"  exit code{'s' if len(codes) > 1 else ''} {', '.join(codes)}" if codes else "  exit code not in log")
    part, judged, log_path = read["part"], read["judged"], read["path"]
    # Unexplained first, so a cap never hides the failure worth reading.
    tests = sorted(judged["tests"], key=lambda pair: pair[1] is not None)
    for test, row in tests[:WHY_MAX_TESTS]:
        message = f" - {safe_line(test['message'])}" if test.get("message") else ""
        emit(f"  {test['kind']} {safe_line(test['test'])}{message}")
        if row:
            emit(f"    known flake {row['name']}: {row['symptom']}")
        elif test.get("block_ambiguous"):
            emit("    no known flake explains this (same-name tests; their failure blocks can't be told apart)")
        else:
            emit("    no known flake explains this")
    if len(tests) > WHY_MAX_TESTS:
        hidden = sum(1 for _, row in tests[WHY_MAX_TESTS:] if not row)
        emit(f"  {len(tests) - WHY_MAX_TESTS} more tests cut, {hidden} of them with no known flake; "
             f"see {log_path or 'the job log'}")
    for sub in judged["stray"][:WHY_MAX_LINES]:
        emit(f"  node {safe_line(sub['test'])}: {safe_line(sub.get('message'))}")
        emit("    no known flake explains this (outside any failed pytest test)")
    if len(judged["stray"]) > WHY_MAX_LINES:
        emit(f"  {len(judged['stray']) - WHY_MAX_LINES} more node failures cut; see {log_path or 'the job log'}")
    errors = []
    for line, row in judged["errors"]:
        if row:
            note = f"known flake {row['name']}"
        elif WHY_SESSION_LINE.search(line):
            note = "the session's summary line"
        else:
            note = "no known flake explains this"
        errors.append(f"error: {safe_line(line)} ({note})")
    why_print_capped(errors, WHY_MAX_LINES, "error lines", log_path, emit)
    detail = [f"{sub['test']}: {sub.get('message') or ''}" for test in part["tests"] for sub in test["subtests"]]
    why_print_capped([f"detail: {safe_line(line)}" for line in detail + part["detail"]], WHY_MAX_LINES,
                     "detail lines", log_path, emit)
    if not part["tests"] and not part["errors"]:
        emit("  nothing parsed: no failed test or error line in this log")
    emit(f"  log: {log_path}" if log_path else f"  log not saved: {safe_line(read['save_error'])}")


def why_no_verdict(reason, emit=print):
    emit(f"no verdict: {safe_line(reason, 500)}")
    return 3


def why_evidence(part, judged):
    """What the train keeps of one job's log: its failing tests with their own lines, its error lines and the detail
    lines outside any test, each with the known flake that explains it, and how many of each were cut. The errors, then
    the tests' names, then lines take the room there is, in that order, the unexplained first."""
    room = WHY_KEEP_BYTES - 200  # the keys and the counts around the lists
    cut = {"tests": 0, "errors": 0, "lines": 0}

    def keep(items, limit, what):
        nonlocal room
        kept = []
        for item in items[:limit]:
            size = len(json.dumps(item)) + 2
            if size > room:
                break
            room -= size
            kept.append(item)
        cut[what] += len(items) - len(kept)
        return kept

    errors = []
    for line, row in judged["errors"]:
        error = {"line": safe_line(line), "flake": row["name"] if row else None}
        if not row and WHY_SESSION_LINE.search(line):
            error["summary"] = True  # it restates the failed tests, so it isn't a failure of its own
        errors.append(error)
    errors = keep(sorted(errors, key=lambda error: error["flake"] is not None), WHY_KEEP_LINES, "errors")
    failing = sorted(judged["tests"] + [(sub, None) for sub in judged["stray"]], key=lambda pair: pair[1] is not None)
    # The project (a Playwright browser) and the file tell apart tests of one name: a node test's name has no file in it.
    tests = keep([{"kind": test["kind"], **{key: safe_line(test[key]) if test.get(key) else None for key in ("project", "file")},
                   "test": safe_line(test["test"]), "message": safe_line(test.get("message")),
                   "flake": row["name"] if row else None, "lines": []} for test, row in failing], WHY_KEEP_TESTS, "tests")
    for index, (test, _) in enumerate(failing):
        own = list(test.get("detail") or [])
        for sub in test.get("subtests") or []:
            own.append(f"{sub['file'] + ' › ' if sub.get('file') else ''}{sub['test']}: {sub.get('message') or ''}")
        cut["lines"] += test.get("detail_cut", 0)
        if index < len(tests):
            tests[index]["lines"] = keep([safe_line(line) for line in own], WHY_KEEP_TEST_LINES, "lines")
        else:
            cut["lines"] += len(own)  # its lines went with it
    lines = keep([safe_line(line) for line in part["loose"]], WHY_KEEP_LINES, "lines")
    return {"tests": tests, "errors": errors, "lines": lines, "cut": cut}


def why_record(red, workflow, jobs, reads, unread):
    """One judged attempt as the train keeps it, a job at a time. A job whose log wasn't read says so and why, and has
    no evidence: never an empty list, which would read as no failures."""
    kept = []
    for job in jobs:
        read = reads.get(job["id"])
        kept.append({"id": job["id"], "name": safe_line(job.get("name") or job["id"]),
                     "conclusion": safe_line(job.get("conclusion")), "log": "read" if read else "unread",
                     "problem": None if read else safe_line(unread.get(job["id"]) or "its log wasn't read"),
                     "evidence": why_evidence(read["part"], read["judged"]) if read else None})
    return {"repo": red["repo"], "run": red["id"], "attempt": red["attempt"], "workflow": safe_line(workflow),
            "started_at": red.get("started_at"), "jobs": kept}


def why_verdict(repo, run, attempt=None, emit=print, save=None):
    """`train why`'s verdict on one run, its lines handed to emit as it goes: 0 when every failure is
    a known flake, 1 when one isn't, 3 for no verdict. UsageError (exit 2) when it's refused before
    GitHub is asked. The release controller's `rerun` op calls it with emit collecting the lines.
    save, when given, gets what it read of each failed job (why_record) once the verdict is out. A save that
    fails is told on stderr and changes nothing: not a line of the verdict, and not the exit code."""
    repo, run_id, attempt = why_target(argparse.Namespace(repo=repo, run=run, attempt=attempt))
    if shutil.which(gh_binary()) is None:
        raise UsageError(f"{gh_binary()} not found")
    directory = why_log_dir()
    gh = GitHub()
    run = gh.rest(f"repos/{OWNER}/{REPO_NAMES[repo]}/actions/runs/{run_id}", f"run {repo} {run_id}")
    if run is None:
        return why_no_verdict(gh.errors[-1], emit)
    latest = run.get("run_attempt")
    if not is_count(latest, 1):
        return why_no_verdict(f"run {repo} {run_id}: GitHub's answer has no attempt number", emit)
    selected = latest if attempt is None else attempt
    workflow = os.path.basename(run["path"]) if isinstance(run.get("path"), str) else run.get("name")
    status, conclusion = run.get("status"), run.get("conclusion")
    emit(f"{repo} run {run_id}, workflow {safe_line(workflow)}: attempt {selected} of {latest}, "
         f"run conclusion {safe_line(conclusion or status)}")
    if selected > latest:
        return why_no_verdict(f"this run has only {latest} attempt{'s' if latest > 1 else ''}", emit)
    if latest > 1:
        others = ", ".join(f"--attempt {n}" for n in range(1, latest + 1) if n != selected)
        emit(f"other attempts: {others}")
    if selected == latest:
        # The run's status and conclusion describe its latest attempt. An earlier
        # attempt is always finished, and its jobs say whether it failed.
        earlier = f" Look at an earlier attempt with --attempt {latest - 1}." if latest > 1 else ""
        if status != "completed":
            return why_no_verdict(f"attempt {selected} is still {status}.{earlier}", emit)
        if conclusion == "success":
            return why_no_verdict(f"attempt {selected} passed, nothing to explain.{earlier}", emit)
        if conclusion not in RED_CONCLUSIONS:
            return why_no_verdict(f"attempt {selected} concluded {conclusion}, not a failure.{earlier}", emit)
    red = {"repo": repo, "id": run_id, "attempt": selected}
    jobs = failed_jobs(gh, red)
    if jobs is None:
        return why_no_verdict(gh.errors[-1], emit)
    if not jobs:
        return why_no_verdict(f"attempt {selected} lists no failed job", emit)
    reads, unread = {}, {}

    def on_log(job, text, part):
        path, save_error = why_save_log(directory, repo, run_id, selected, job, text)
        reads[job["id"]] = {"part": part, "path": path, "save_error": save_error, "judged": why_judge(job, part),
                            "codes": [match.group(1) for match in
                                      (WHY_EXIT_CODE.match(line) for _, line in log_lines(text, job.get("name")))
                                      if match]}

    read_red_logs(gh, red, jobs, on_log, lambda job, problem: unread.update({job["id"]: problem}))
    for job in jobs:
        why_print_job(job, reads.get(job["id"]), emit)
    code = why_conclusion(red, reads, emit)
    if save is not None:
        try:
            save(why_record(red, workflow, jobs, reads, unread))
        except Exception as error:
            print(f"train why: the evidence wasn't saved: {error}", file=sys.stderr)
    return code


def why_conclusion(red, reads, emit):
    """The verdict's last line, and its exit code."""
    # A verdict over part of a run says nothing about the rest: this check comes first.
    if red["log_error"]:
        return why_no_verdict(red["log_error"], emit)
    if not any(read["part"]["tests"] or read["part"]["errors"] for read in reads.values()):
        return why_no_verdict("the logs show no failed test or error line", emit)
    if all(read["judged"]["explained"] for read in reads.values()):
        names = sorted({row["name"] for read in reads.values()
                        for _, row in read["judged"]["tests"] + read["judged"]["errors"] if row})
        emit(f"verdict: every failure is explained by a known flake ({', '.join(names)})")
        return 0
    emit("verdict: at least one failure has no known flake that explains it")
    return 1
