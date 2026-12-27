"""Classifying a red run: flaky, legit or unclassified. Pure."""

import os
import re

from .common import HOOK
from .waves import item_sort_key


# ---------------------------------------------------------------------------
# Classifying a red run: flaky, legit or unclassified. Pure.

# Known flakes, in one table: the hook's config (known_flakes). Each row has a name, the
# symptom an issue title uses, and a regex matched against the run's failure text (test
# messages, pytest E lines, unittest and Playwright block lines, TAP error lines and
# ##[error] lines). Optional keys:
#   test       the failing test the row covers (regex over the test id); without
#              it, the row covers any test, or a run that failed outside any test;
#   also       a second regex the test's own failure text must match too;
#   min_count  how many matching lines it takes (default 1);
#   repo       where its issue goes (default: the failing test's owner);
#   search     the open-issue search term (default: the test name).
KNOWN_FLAKES = HOOK.known_flakes
FIRST_FAILURE_REASON = "a single unknown failure"
RERUN_DIFFERENT = "its rerun failed a different test"


def failure_text(parsed):
    """Every line a signature is matched against, once each: pytest's block lines are in the run's detail already,
    and a unittest message is a line of its own block."""
    lines = []
    for test in parsed.get("tests") or []:
        own = [] if test["kind"].startswith("pytest") else test.get("detail") or []
        lines += own if test.get("message") in own else [test.get("message") or "", *own]
    lines += [t.get("message") or "" for t in parsed.get("subtests") or []]
    return lines + list(parsed.get("detail") or []) + list(parsed.get("errors") or [])


def own_failure_text(test):
    """The lines of one test's own failure: its summary message, its failure
    block's lines (pytest's E lines) and the node failures printed inside that block."""
    lines = [test.get("message") or ""] + list(test.get("detail") or [])
    return lines + [sub.get("message") or "" for sub in test.get("subtests") or []]


def row_explains(row, test):
    """Does a known-flake row explain this test's own failure?"""
    if test.get("block_ambiguous"):
        return False
    if row.get("test") and not re.search(row["test"], test.get("test") or ""):
        return False
    own = own_failure_text(test)
    if not any(re.search(row["pattern"], line) for line in own):
        return False
    return not row.get("also") or any(re.search(row["also"], line) for line in own)


def occurrence(test):
    """One failure of a test: its job and its id."""
    return f"{test.get('job') or ''}\t{test['test']}"


def signature_verdict(parsed):
    """(signature row, {test id: row name}) when known flakes explain the whole
    failure, else (None, partial map). Each failing test must be explained by
    its own failure text, never by a line elsewhere in the run. A run that
    failed outside any test needs a row without a `test` key."""
    lines = failure_text(parsed)
    matched = [row for row in KNOWN_FLAKES
               if sum(1 for line in lines if re.search(row["pattern"], line)) >= row.get("min_count", 1)]
    covered, every = {}, True
    tests = parsed.get("tests") or []
    for test in tests:
        # Per occurrence: the same test id can fail in two jobs for two reasons.
        row = next((row for row in matched if row_explains(row, test)), None)
        if row:
            covered[occurrence(test)] = row["name"]
        else:
            every = False
    if tests:
        if every:
            return flake_row(covered[occurrence(tests[0])]), covered
        return None, covered
    # Failed outside any test: every error line is a diagnostic, and each one
    # must be explained by a run-level row. A mix (a dropped connection plus
    # a schema mismatch) stays unexplained.
    run_rows = [row for row in matched if not row.get("test") and not row.get("also")]
    diagnostics = [line for line in parsed.get("errors") or [] if line.strip()]
    if not diagnostics or not run_rows:
        return None, covered
    explained = []
    for line in diagnostics:
        row = next((row for row in run_rows if re.search(row["pattern"], line)), None)
        if row is None:
            return None, covered
        explained.append(row)
    return explained[0], covered


def ask_owners(red):
    """Ask the hook, in one call, who owns each of a red run's failing tests (its classify),
    so owning_repo and flaky_prefix answer from what it said."""
    tests = (red.get("parsed") or {}).get("tests") or []
    if tests and red.get("repo") in HOOK.config["repos"]:
        HOOK.classify(tests, red["repo"])


def owning_repo(test, run_repo):
    """Which repo a failing test belongs to, so a flaky issue goes there, or None when that
    can't be told (the caller then tells the user). The hook knows its repos' layouts."""
    return HOOK.test_owner(test, run_repo)


def flaky_prefix(test, run_repo):
    """The start of a flaky issue's title for this test: the hook's word for its kind."""
    return HOOK.test_prefix(test, run_repo)


def test_label(test):
    """The short test name for titles and messages: no path, no params."""
    name = test.get("name") or test.get("test") or "?"
    return name.split("[", 1)[0] if str(test.get("kind", "")).startswith("pytest") else name


def test_keys(parsed):
    return {t["test"] for t in parsed.get("tests") or []}


def run_group(run):
    """Runs that test the same thing: repo, workflow, ci mode and target SHA."""
    return (run.get("repo"), run.get("workflow"), run.get("mode"), run.get("sha"))


def later_attempt(red, runs):
    """This run at a later attempt, if it was rerun. A list shows a run once,
    at its latest attempt. Another run of the same SHA isn't evidence: a
    harness change can turn it green."""
    for run in runs:
        if run.get("id") == red.get("id") and (run.get("attempt") or 0) > (red.get("attempt") or 0):
            return run
    return None


def rerun_failed_differently(red, reds):
    """(earlier tests, these tests) when this red is a rerun whose earlier
    attempt, fully read, failed none of the same tests. Else None."""
    mine = test_keys(red.get("parsed") or {})
    for other in reds:
        if other.get("id") != red.get("id") or other.get("attempt") != (red.get("attempt") or 0) - 1:
            continue
        if other.get("pending") or other.get("log_error"):
            return None
        theirs = test_keys(other.get("parsed") or {})
        if mine and theirs and not mine & theirs:
            return sorted(theirs), sorted(mine)
    return None


def repeated_tests(red, reds):
    """Failing tests this red shares with another red attempt or dispatch of
    its group, or with an earlier attempt of its run known only from its record."""
    mine = test_keys(red.get("parsed") or {})
    shared = mine & set(red.get("earlier_tests") or ())
    for other in reds:
        if other is red or run_group(other) != run_group(red):
            continue
        if (other.get("id"), other.get("attempt")) == (red.get("id"), red.get("attempt")):
            continue
        shared |= mine & test_keys(other.get("parsed") or {})
    return sorted(shared)


def classify_red(red, runs, reds, touched=None):
    """Classify one red run attempt. Precedence: its own rerun went green,
    unless the test had already failed twice (flaky), its rerun failed another
    test (tell the user), a known-flake signature (flaky), the same test red
    twice (legit), its rerun ended neither way (tell the user), a failing test
    touched by a PR in the deploy range (legit), else unclassified. A first
    unknown failure is unclassified until its one rerun decides.

    touched is [(test id, PR item, mine)] for the range, or None when the
    range or the PR files are unknown.
    """
    parsed = red.get("parsed") or {}
    # An incomplete or unread log can't support any verdict: tell the user.
    if red.get("pending"):
        return {"classification": "unclassified", "reason": red["pending"], "signature": None, "green_run": None}
    if red.get("log_error"):
        reason = red["log_error"]
        if not reason.startswith(("log unavailable", "no failed job")):
            reason = f"log unavailable ({reason})"
        return {"classification": "unclassified", "reason": reason, "signature": None, "green_run": None}
    later = later_attempt(red, runs)
    if "signature" in red:
        # Computed from the full log when it was read; a cached record keeps
        # only part of the log, so the name is carried instead.
        signature = red["signature"]
    else:
        row = signature_verdict(parsed)[0] if parsed else None
        signature = row["name"] if row else None
    repeated = repeated_tests(red, reds)
    if later is not None and later.get("conclusion") == "success" and not repeated:
        return {"classification": "flaky", "reason": "same SHA went green in a later attempt",
                "signature": signature, "green_run": later.get("id")}
    different = rerun_failed_differently(red, reds)
    if different:
        return {"classification": "unclassified", "signature": None, "green_run": None,
                "reason": f"{RERUN_DIFFERENT}: attempt {red.get('attempt') - 1} failed {', '.join(different[0])}; "
                          f"attempt {red.get('attempt')} failed {', '.join(different[1])}"}
    if signature is not None:
        return {"classification": "flaky", "reason": f"known flake: {signature}",
                "signature": signature, "green_run": None}
    if repeated:
        return {"classification": "legit", "reason": f"failed twice on this SHA: {', '.join(repeated)}",
                "signature": None, "green_run": None}
    if later is not None and later.get("conclusion") not in RED_CONCLUSIONS:
        return {"classification": "unclassified", "signature": None, "green_run": None,
                "reason": f"its rerun ended {later.get('conclusion')}"}
    if later is not None:
        return {"classification": "unclassified", "signature": None, "green_run": None,
                "reason": f"attempt {later.get('attempt')} of this run didn't repeat this failure"}
    if touched:
        names = sorted({item for _, item, _ in touched}, key=item_sort_key)
        return {"classification": "legit", "reason": f"failing test touched by {', '.join(names)}",
                "signature": None, "green_run": None}
    if not parsed.get("tests"):
        reason = "no failing test found in the log"
    elif (red.get("attempt") or 1) > 1:
        reason = f"red on attempt {red.get('attempt')}, with no earlier attempt to compare; not rerun again"
    else:
        reason = FIRST_FAILURE_REASON
    return {"classification": "unclassified", "reason": reason, "signature": None, "green_run": None}


CODE_EXTENSIONS = (".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".sql", ".ps1", ".sh", ".cs")


def module_stem(path):
    """A file's module name: basename up to the first dot, without test affixes."""
    stem = os.path.basename(path or "").split(".", 1)[0].lower()
    if stem.startswith("test_"):
        stem = stem[len("test_"):]
    for suffix in ("_test", "_spec", "-test", "-spec"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    return stem


def touches(test_file, changed):
    """Does a PR's file list touch this test's file or its module?

    Yes for the test file itself, or a changed file whose stem or directory
    equals the test's module stem, extends it at a word boundary, or is a
    word-boundary prefix of it ('pos_journal.py' for test_pos_journal_tables).
    A part shorter than 5 characters ('db') never matches by prefix, so a
    broad name can't touch everything.
    """
    if not test_file:
        return False
    module = module_stem(test_file)
    for path in changed:
        if path == test_file or path.endswith("/" + test_file):
            return True
        if len(module) < 4 or os.path.splitext(path)[1].lower() not in CODE_EXTENSIONS:
            continue  # a module-name match counts only for code, not docs or data
        parts = [module_stem(path)] + [p.lower() for p in path.split("/")[:-1]]
        for part in parts:
            if not part:
                continue
            if part == module:
                return True
            if len(part) >= 5 and any(module.startswith(part + sep) or part.startswith(module + sep)
                                      for sep in ("_", "-")):
                return True
    return False


RED_CONCLUSIONS = ("failure", "timed_out", "startup_failure")


def flake_row(name):
    return next((row for row in KNOWN_FLAKES if row["name"] == name), None)
