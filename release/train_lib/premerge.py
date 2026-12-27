"""The pre-merge check (#981, docs/pre-merge-plan.md). For a repo whose project file names a pre_merge command, each
approved PR is merged onto main in a scratch worktree of the repo's repo_roots checkout, the command runs there, and
the PR merges only if it passes. The worktree and the command run under the pin's journal (pin.PIN_JOURNAL), so a
restart finds and closes what a dead controller left."""

import json
import os
import re
import secrets
import subprocess
import threading

from . import pin as pin_lib, proc
from .common import PROJECT, short_sha, state_dir
from .failures import safe_line
from .ledger import FULL_SHA
from .waves import repo_of

GIT_TIMEOUT = 300
# The scratch merge's author: the commit is only checked here; GitHub makes the one that lands.
GIT_IDENTITY = ("-c", "user.name=Release train", "-c", "user.email=train@localhost")
PREFIX = "train-premerge-"
# A scratch worktree's own name: the folder it's in is TMPDIR's, spelled however that is.
WORKTREE_NAME = re.compile(r"^" + re.escape(PREFIX) + r"[A-Za-z0-9._-]+$")
FAILING_NAMES = 10
# Where the fetched heads are kept in the checkout, apart from its branches and remotes.
REF_PREFIX = "refs/train-premerge/"
# Set by the controller's stop before it ends a check: that check is cut short, not failed.
CUT = threading.Event()
# The check group gets up to this long to finish after SIGTERM.
TERM_GRACE_SECONDS = 60
CHECK_LABEL = "pre-merge check"
CHECK_RETRY_LABEL = "pre-merge check (retry)"
TERM_SENT = "SIGTERM sent at "
# A command's exit code for "couldn't check, run this head again later" (#988): EX_TEMPFAIL. Not a failure, so no hold.
RETRY_CODE = 75
# The owner hears of it when this many checks of one head in a row come to it.
RETRY_TELL_AFTER = 3


class CheckCut(Exception):
    """A stop ended the check: the merge run stops unfinished, as a crash would leave it, and runs again."""


def checks():
    """Repo -> {"argv", "timeout", "root"}: each repo with a pre_merge command, and its repo_roots checkout. Read from
    the project at each call, as a controller run in a test's process rebinds it."""
    return {repo: {**spec, "root": os.path.expanduser(PROJECT.config["repo_roots"][repo])}
            for repo, spec in PROJECT.pre_merge.items()}


def configured(key):
    return repo_of(key) in checks()


def git(root, *args, timeout=GIT_TIMEOUT):
    """(exit code or None, stdout, stderr) of one git call in root."""
    try:
        result = proc.run(["git", "-C", root, *GIT_IDENTITY, *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        return None, "", str(error)
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def last_line(text, default):
    return safe_line((text.strip().splitlines() or [default])[-1])


def _test_names(names):
    return list(dict.fromkeys(safe_line(name, 200) for name in names))[:FAILING_NAMES]


def _unittest_summary(lines):
    """Read the counted headings of the last suite, including pin-tests' runner diagnostics."""
    count = sum(int(n) for n in re.findall(r"\b(?:failures|errors)=(\d{1,9})\b", lines[-1]))
    names, errors = [], []
    for i in range(len(lines) - 2, -1, -1):
        line = lines[i]
        if line.startswith(("== ", "FAILED (", "OK (")) or line == "OK":
            break
        # unittest may print the test's one-line description before the second separator.
        if not i or lines[i - 1] != "=" * 70 or "-" * 70 not in lines[i + 1:i + 3]:
            continue
        if line.startswith("FAIL: "):
            names.append(line.removeprefix("FAIL: "))
        elif line.startswith("ERROR: "):
            detail = line.removeprefix("ERROR: ")
            if re.fullmatch(r"\S+ \(\S+\)(?: \[.*\])?(?: \(.*\))?", detail):
                names.append(detail)
            else:
                # pin-tests frames runner diagnostics like unittest errors.
                errors.append(detail)
        if len(names) + len(errors) == count:
            return safe_line(errors[-1] if errors else lines[-1]), _test_names(reversed(names))
    return safe_line(lines[-1]), []


def _pytest_summary(lines, *, allow_quiet=False):
    if lines and re.match(r"\d+ failed\b", lines[-1].strip("= ")):
        lines = lines[:-1]
    elif not allow_quiet:
        return []
    names = []
    for line in reversed(lines):
        if line.strip("= ") == "short test summary info":
            return _test_names(reversed(names))
        match = re.match(r"FAILED (\S+::\S+)", line)
        if match:
            names.append(match[1])
        elif not re.match(r"(?:ERROR|SKIPPED|XFAIL|XPASS|PASSED) \S", line):
            break
    return []


def _legacy_failure(text, stdout=""):
    """Use only the final failure summary. A hook may append a refusal to the summary."""
    lines = text.strip().splitlines()
    if not lines:
        return "no output", []
    last = lines[-1]
    if last.startswith("FAILED ("):
        return _unittest_summary(lines)
    if last.startswith("refusing:") and re.search(r"(?:: |\btier )unittest(?=[:\s]|$)", last, re.IGNORECASE):
        if len(lines) > 1 and lines[-2].startswith("FAILED ("):
            return safe_line(last), _unittest_summary(lines[:-1])[1]
    match = re.search(r"(?:^FAILED |^refusing: .*?tier [^:]+: (?:FAILED )?)(\S+::\S+)", last)
    if match:
        return safe_line(last), _test_names([match[1]])
    if re.search(r"(?:^|: |\btier )pytest(?=[:\s]|$)", last, re.IGNORECASE):
        # Prefer the summary immediately before the refusal over a separate stdout summary.
        # pytest -qq omits totals. Only a pytest refusal can confirm that block.
        quiet = last.startswith("refusing:")
        names = (_pytest_summary(lines[:-1], allow_quiet=quiet)
                 or _pytest_summary(stdout.strip().splitlines(), allow_quiet=quiet))
    else:
        names = _pytest_summary(lines)
    return safe_line(last), names


def worktree_path(key):
    repo, number = key.split("#")
    base = os.path.realpath(os.environ.get("TMPDIR") or "/tmp")
    return os.path.join(base, f"{PREFIX}{repo}-{number}-{os.getpid()}-{secrets.token_hex(4)}")


def batch_worktree_path(repo):
    base = os.path.realpath(os.environ.get("TMPDIR") or "/tmp")
    return os.path.join(base, f"{PREFIX}{repo}-batch-{os.getpid()}-{secrets.token_hex(4)}")


def is_worktree_path(path):
    """Whether path is one this module makes: only those are ever removed by a restart's cleanup."""
    return (isinstance(path, str) and os.path.isabs(path) and "\x00" not in path and "\n" not in path
            and ".." not in path.split("/") and os.path.normpath(path) == path
            and WORKTREE_NAME.match(os.path.basename(path)) is not None)


def remove_step(root, path):
    """The step that removes a scratch worktree, done when it's gone."""
    script = ('git -C "$1" worktree remove --force "$2" 2>/dev/null; git -C "$1" worktree prune; '
              'if [ -e "$2" ]; then echo "$2 is still there" >&2; exit 1; fi')
    return {"argv": ["/bin/sh", "-c", script, "train-premerge-cleanup", root, path], "label": "worktree remove",
            "timeout": GIT_TIMEOUT}


def item_of(path):
    """The PR a scratch worktree was made for, from its name (PREFIX + repo-number-pid-token), or None."""
    name = os.path.basename(path)
    if not name.startswith(PREFIX):
        return None
    parts = name[len(PREFIX):].rsplit("-", 3)
    if len(parts) != 4 or not parts[1].isdigit():
        return None
    return f"{parts[0]}#{parts[1]}"


def repo_of_path(path):
    """The repo a scratch worktree belongs to, from either a single-PR or batch worktree name, or None."""
    name = os.path.basename(path)
    if not name.startswith(PREFIX):
        return None
    parts = name[len(PREFIX):].rsplit("-", 3)
    if len(parts) != 4 or not (parts[1].isdigit() or parts[1] == "batch"):
        return None
    return parts[0] or None


def root_of(path):
    """The repo_roots checkout a scratch worktree belongs to, from its name, or None. From repo_roots, not pre_merge:
    a check left by a crash is cleaned up even once its repo's pre_merge entry is gone."""
    repo = repo_of_path(path)
    if not repo:
        return None
    spec = checks().get(repo)
    if spec:
        return spec["root"]
    root = (PROJECT.config.get("repo_roots") or {}).get(repo)
    return os.path.expanduser(root) if root else None


def signal_process(pid, signum):
    """Signal a journaled process: its whole group when it leads one (the check does), else it alone."""
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signum)
        else:
            os.kill(pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def close(path):
    """(closed, why not) for a scratch worktree a dead controller left, from its journaled path."""
    if not is_worktree_path(path):
        return False, f"{path!r} is not a scratch worktree the pre-merge check makes"
    root = root_of(path)
    if root is None:
        return False, f"no repo_roots checkout owns {path}"
    return pin_lib.run_guarded(remove_step(root, path))


def preview(key, head):
    """The commands a check would run, for a rehearsal: nothing is started."""
    repo, number = key.split("#")
    spec = checks()[repo]
    path = os.path.join("$TMPDIR", f"{PREFIX}{repo}-{number}")
    return [["git", "-C", spec["root"], "fetch", "origin", "main", f"refs/pull/{number}/head"],
            ["git", "-C", spec["root"], "worktree", "add", "--detach", path, "origin/main"],
            ["git", "-C", path, "merge", "--no-ff", "--no-edit", head or "?"],
            list(spec["argv"]),
            ["git", "-C", spec["root"], "worktree", "remove", "--force", path]]


def preview_batch(repo, entries):
    """The commands a combined check would run, for a rehearsal: nothing is started."""
    spec = checks()[repo]
    path = os.path.join("$TMPDIR", f"{PREFIX}{repo}-batch")
    pull_refs = [f"refs/pull/{key.split('#')[1]}/head" for key, _head in entries]
    commands = [["git", "-C", spec["root"], "fetch", "origin", "main", *pull_refs],
                ["git", "-C", spec["root"], "worktree", "add", "--detach", path, "origin/main"]]
    for _key, head in entries:
        commands.append(["git", "-C", path, "merge", "--no-ff", "--no-edit", head or "?"])
    commands.append(list(spec["argv"]))
    commands.append(["git", "-C", spec["root"], "worktree", "remove", "--force", path])
    return commands


def log_path(label):
    safe = label.replace("#", "-").replace("/", "-")
    stamp = pin_lib.utc_now().strftime("%Y%m%dT%H%M%SZ")
    return os.path.join(state_dir(), "logs",
                        f"pre-merge-{safe}-{stamp}-{os.getpid()}-{secrets.token_hex(2)}.log")


def keep_log(label, head, main, outcome):
    """The run's whole output, under logs/ beside the store: (its path, or None with why not)."""
    path = log_path(label)
    text = (f"{label}'s pre-merge check of {head} on main {main} exited {outcome.get('code')}\n"
            f"--- stdout ---\n{outcome.get('stdout') or ''}\n--- stderr ---\n{outcome.get('stderr') or ''}\n")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
    except OSError as error:
        return None, str(error)
    return path, None


class CheckError(Exception):
    """The check couldn't run (not a failure of the PR): git or the checkout wouldn't do it."""


def main_state(repo):
    """(main SHA, main tree SHA) on origin right now, fetched into the checkout. Raises CheckError."""
    root = checks()[repo]["root"]
    code, _, err = git(root, "fetch", "--quiet", "--no-tags", "origin", f"+refs/heads/main:{REF_PREFIX}main")
    if code != 0:
        raise CheckError(f"the fetch of main from origin failed: {last_line(err, 'no output')}")
    code, sha, err = git(root, "rev-parse", "--verify", f"{REF_PREFIX}main^{{commit}}")
    if code != 0 or not FULL_SHA.fullmatch(sha):
        raise CheckError(f"main could not be read after the fetch: {last_line(err, 'no output')}")
    code, tree, err = git(root, "rev-parse", "--verify", f"{REF_PREFIX}main^{{tree}}")
    if code != 0 or not FULL_SHA.fullmatch(tree):
        raise CheckError(f"main tree could not be read after the fetch: {last_line(err, 'no output')}")
    return sha, tree


def current_main(repo):
    """main SHA on origin right now, fetched into the checkout. Raises CheckError."""
    return main_state(repo)[0]


def fetch_batch(repo, entries):
    """(main SHA, {key: PR head SHA}) as GitHub has them now, fetched in one git call. Raises CheckError."""
    root = checks()[repo]["root"]
    refspecs = [f"+refs/heads/main:{REF_PREFIX}main"]
    for key, _head in entries:
        number = key.split("#")[1]
        refspecs.append(f"+refs/pull/{number}/head:{REF_PREFIX}pull-{number}")
    code, _, err = git(root, "fetch", "--quiet", "--no-tags", "origin", *refspecs)
    if code != 0:
        raise CheckError(f"the fetch from origin failed: {last_line(err, 'no output')}")
    code, main, err = git(root, "rev-parse", "--verify", f"{REF_PREFIX}main^{{commit}}")
    if code != 0 or not FULL_SHA.fullmatch(main):
        raise CheckError(f"main could not be read after the fetch: {last_line(err, 'no output')}")
    fetched = {}
    for key, _head in entries:
        number = key.split("#")[1]
        code, out, err = git(root, "rev-parse", "--verify", f"{REF_PREFIX}pull-{number}^{{commit}}")
        if code != 0 or not FULL_SHA.fullmatch(out):
            raise CheckError(f"pull-{number} could not be read after the fetch: {last_line(err, 'no output')}")
        fetched[key] = out
    return main, fetched


def confirmed_conflicts(repo, entries, prior):
    """Scratch conflicts can disappear when a sibling fails. Prove each against the same
    post-wave main and unchanged head, leaving uncertain notices to the next facts read."""
    try:
        main, fetched = fetch_batch(repo, entries)
    except CheckError:
        return {}
    root = checks()[repo]["root"]
    if missing_merge(root, main, prior):
        return {}
    confirmed = {}
    for key, head in entries:
        if CUT.is_set():
            break
        if fetched[key] == head:
            code, _, _ = git(root, "merge-tree", "--write-tree", main, head)
            if code == 1:  # git merge-tree reserves 1 for conflicts
                confirmed[key] = main
    return confirmed


def fetch(key):
    """(main SHA, PR head SHA) as GitHub has them now, fetched into the checkout. Raises CheckError."""
    repo = key.split("#")[0]
    main, fetched = fetch_batch(repo, [(key, None)])
    return main, fetched[key]


def _failure_details(record):
    """A v1 failure supplies both the summary and the only test IDs to report."""
    failure = record.get("failure")
    if not isinstance(failure, dict):
        return None
    tier, error, tests = failure.get("tier"), failure.get("error"), failure.get("tests", [])
    if not isinstance(tests, list) or not all(isinstance(value, str) and value.strip()
                                              for value in (tier, error, *tests)):
        return None
    return safe_line(f"tier {safe_line(tier, 60)}: {error}"), _test_names(tests)


def _classify_outcome(label, head_label, main, tree, outcome, run_number):
    if error := outcome.get("capture_error"):
        return {"result": "retry", "main": main, "run": run_number, "why": safe_line(error)}
    if outcome.get("code") == 0:
        return {"result": "passed", "main": main, "tree": tree, "run": run_number}
    stdout, record = _terminal_result(outcome)
    output = (outcome.get("stderr") or "").strip() or stdout
    if outcome.get("code") == RETRY_CODE:
        said = last_line(output, "no output")
        return {"result": "retry", "main": main, "run": run_number,
                "why": f"it exited {RETRY_CODE}, couldn't check: {said}"}
    log, problem = keep_log(label, head_label, main, outcome)
    said, tests = _failure_details(record) or _legacy_failure(output, stdout)
    if outcome.get("code") is None:
        detail = f"it did not finish: {last_line(outcome.get('stderr') or '', 'no output')}"
    else:
        detail = f"it exited {outcome['code']}: {said}"
    return {"result": "failed", "main": main, "tree": tree, "run": run_number, "log": log, "log_problem": problem,
            "tests": tests, "why": detail}


def _terminal_result(outcome):
    """Separate a reserved final stdout line from the human output, even for unknown versions."""
    stdout = (outcome.get("stdout") or "").rstrip("\r\n")
    before, _, line = stdout.rpartition("\n")
    prefix = "MAESTRO_PREMERGE_RESULT "
    if not line.startswith(prefix):
        return stdout, {}
    if (outcome.get("code") or 0) <= 0:
        return before, {}

    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("ambiguous pre-merge result")
        return fields

    try:
        record = json.loads(line[len(prefix):], object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return before, {}
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1:
        return before, {}
    return before, record


def _static_failure(outcome):
    """Only the command's explicit final stdout record can rule out a flaky failure (#1121)."""
    _, record = _terminal_result(outcome)
    retry = record.get("retry")
    if not isinstance(retry, dict) or retry.get("classification") != "deterministic":
        return None
    reason = retry.get("reason")
    return reason if reason in ("lint", "encoding") else None


def missing_merge(root, main, prior):
    """A wave merge we can't prove is in this fetch. GitHub sometimes reports only the landed head."""
    for event in prior:
        refs = (event.get("merge_sha"), event.get("head"))
        if not any(FULL_SHA.fullmatch(sha or "") and git(root, "merge-base", "--is-ancestor", sha, main)[0] == 0
                   for sha in refs):
            return event["item"]
    return None


def run_check(spec, path, label, journal):
    return pin_lib.run_planner({"argv": list(spec["argv"]), "cwd": path, "timeout": spec["timeout"],
                                "label": label, "new_session": True, "term_grace": TERM_GRACE_SECONDS,
                                "cut": CUT}, journal)


def run_batch(repo, entries, wave, *, allow_retry=True, on_run1_fail=None, prior=()):
    """#1040: check one or more PRs together: merge each (key, head) onto main in one scratch worktree and run the
    repo's pre_merge command. For a retryable failure with allow_retry set (for a PR on its own, never
    for a group: #1480), invoke on_run1_fail(run1_info) and run once more on the same tree. Returns {"result": ...}."""
    spec = checks()[repo]
    root = spec["root"]
    single = len(entries) == 1
    label = entries[0][0] if single else f"{repo}-batch"
    head_label = entries[0][1] if single else ",".join(f"{k}@{short_sha(h)}" for k, h in entries)
    try:
        # A successful fetch can still lag GitHub's merge response. Check before running even a
        # failing lint: a stale failure would hold the head until a push. Allow one fresh fetch.
        for _ in range(2):
            main, fetched = fetch_batch(repo, entries)
            missing = missing_merge(root, main, prior)
            if not missing:
                break
        else:
            return {"result": "retry", "main": main,
                    "why": f"cannot verify earlier merge {missing} on main {short_sha(main)}"}
    except CheckError as error:
        return {"result": "error", "why": str(error)}
    moved = {key: fetched[key] for key, head in entries if fetched[key] != head}
    if moved:
        if single:
            return {"result": "moved", "main": main, "now": moved[entries[0][0]]}
        return {"result": "moved", "main": main, "moved": moved}
    if CUT.is_set():
        return {"result": "cut-short", "main": main, "run": 1}
    path = worktree_path(entries[0][0]) if single else batch_worktree_path(repo)
    journal = pin_lib.PIN_JOURNAL
    if journal is not None:
        journal.rule(wave, path, kind="pre-merge")  # before anything could make it
    tree = None
    try:
        made, why = pin_lib.run_guarded({"argv": ["git", "-C", root, "worktree", "add", "--detach", "--quiet", path,
                                                  main], "label": "worktree add", "timeout": GIT_TIMEOUT}, journal)
        if not made:
            return {"result": "error", "main": main, "why": f"the scratch worktree could not be made: {why}"}
        step_trees = {}
        for key, head in entries:
            code, said, err = git(path, "merge", "--no-ff", "--no-edit", "--quiet", head)
            if code != 0:
                git(path, "merge", "--abort")
                if "CONFLICT" in said or "CONFLICT" in err:
                    return {"result": "conflict", "main": main, "at": key}
                return {"result": "error", "main": main,
                        "why": f"the scratch merge failed: {last_line(err, 'no output')}"}
            code, revision, err = git(path, "rev-parse", "HEAD", "HEAD^{tree}")
            commit, _, stree = revision.partition("\n")
            if code != 0 or not FULL_SHA.fullmatch(commit) or not FULL_SHA.fullmatch(stree):
                return {"result": "error", "main": main,
                        "why": f"the scratch merge's tree could not be read: {last_line(err, 'no output')}"}
            step_trees[key] = stree
        tree = step_trees[entries[-1][0]]
        if CUT.is_set():
            return {"result": "cut-short", "main": main, "run": 1}
        outcome1 = run_check(spec, path, CHECK_LABEL, journal)
        if CUT.is_set():
            return {"result": "cut-short", "main": main, "run": 1}
        first = _classify_outcome(label, head_label, main, tree, outcome1, 1)
        if first["result"] == "passed":
            first["step_trees"] = step_trees
        if first["result"] != "failed" or not allow_retry:
            return first
        reason = _static_failure(outcome1)
        if reason:
            code, current, _ = git(path, "rev-parse", "HEAD")
            if CUT.is_set():
                return {"result": "cut-short", "main": main, "run": 1}
            if code == 0 and current == commit:
                first["why"] = f"retry skipped (deterministic {reason}): {first['why']}"
                return first
        # #1268: a head pushed during run 1 is no longer the PR. Check it, not the old one. Heads that can't be read
        # can't be shown current, so a later wave fetches them again before another full check (v254 f1).
        try:
            _, refetched = fetch_batch(repo, entries)
        except CheckError as error:
            if CUT.is_set():  # a stop ends the wave unfinished, never as a skip (v254 r2 f2)
                return {"result": "cut-short", "main": main, "run": 1}
            return {"result": "retry", "main": main, "run": 1,
                    "why": f"run 1 failed and the heads could not be read again before a retry: {error}"}
        if CUT.is_set():
            return {"result": "cut-short", "main": main, "run": 1}
        moved = {key: refetched[key] for key, head in entries if refetched[key] != head}
        if moved:
            if single:
                return {"result": "moved", "main": main, "now": moved[entries[0][0]]}
            return {"result": "moved", "main": main, "moved": moved}
        if on_run1_fail is not None:
            on_run1_fail(first)
        if CUT.is_set():
            return {"result": "cut-short", "main": main, "run": 2}
        outcome2 = run_check(spec, path, CHECK_RETRY_LABEL, journal)
        if CUT.is_set():
            return {"result": "cut-short", "main": main, "run": 2}
        second = _classify_outcome(label, head_label, main, tree, outcome2, 2)
        if second["result"] == "passed":
            second["step_trees"] = step_trees
            second["flaky_tests"] = list(first.get("tests") or [])
            second["first_log"] = first.get("log")
            second["first_why"] = first.get("why")
        elif second["result"] == "failed":
            second["first_tests"] = list(first.get("tests") or [])
            second["first_log"] = first.get("log")
        return second
    finally:
        removed, why = pin_lib.run_guarded(remove_step(root, path))
        if journal is not None:
            journal.closed(path, removed, why)


def run(key, head, wave, *, allow_retry=False, on_run1_fail=None, prior=()):
    """Check one PR at head: merge it onto main in a scratch worktree and run the repo's command there. Returns
    {"result": passed, failed, retry, conflict, moved or error, and "main", "tree", "log", "tests", "why" as they
    apply}. A failure's why uses the hook's final failure record or the last line of stderr (else stdout).
    Nothing here writes the ledger: the merge records what came of it."""
    return run_batch(key.split("#")[0], [(key, head)], wave, allow_retry=allow_retry,
                     on_run1_fail=on_run1_fail, prior=prior)


def failure_text(key, head, check):
    """The line the owner and the worker read for a failed check: the command's summary, then confirmed test names."""
    tests = check.get("tests") or []
    named = "; ".join(part for part in (check.get("why"), f"failing: {', '.join(tests)}" if tests else "")
                      if part) or "it failed"
    where = (f"; the full log is {check['log']}" if check.get("log")
             else f"; its log couldn't be kept: {check['log_problem']}" if check.get("log_problem") else "")
    return (f"{key}'s pre-merge check failed at {short_sha(head)} on main {short_sha(check.get('main'))}, so it was "
            f"not merged ({named}){where}. It stays approved and is checked again once its head changes.")
