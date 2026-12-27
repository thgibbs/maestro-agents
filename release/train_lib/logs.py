"""Failed-run logs: extracting the failing tests. Pure; no GitHub here."""

import re

from .common import PROJECT, REPO_NAMES


# ---------------------------------------------------------------------------
# Failed-run logs: extract the failing tests. Pure; no GitHub here.
#
# Two line shapes reach the parser: `gh run view --log-failed` prints
# "job<TAB>step<TAB>TIMESTAMP text", and the REST job-log endpoint prints
# "TIMESTAMP text" (with a byte-order mark on the first line). Both may carry
# ANSI colour codes. The parser strips all three before matching.

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
LOG_PREFIX = re.compile(r"^([^\t]*)\t([^\t]*)\t")
LOG_TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
# pytest's short summary: "FAILED path::name[params]@xdist_group - message".
# A collection error has no "::name". The "@group" suffix comes from xdist's
# loadgroup and is not part of the test id.
PYTEST_FAILURE = re.compile(
    r"^(FAILED|ERROR) (\S+?\.(?:py|js|mjs|cjs|ts))((?:::[^\s\[@]+)*(?:\[.*?\])?)(@\S+)?(?: - (.*))?\s*$")
PYTEST_DETAIL = re.compile(r"^E\s(.*)$")
PYTEST_ROOTDIR = re.compile(r"^rootdir: (\S+)")
# A pytest failure section: "____ test_x[p] ____" or "_ ERROR at setup of test_x _".
PYTEST_BLOCK = re.compile(r"^_+ (?:ERROR at (?:setup|teardown|call) of )?(.+?) _+$")
PYTEST_SECTION = re.compile(r"^=+ .* =+$")
# A traceback location inside a failure block: "tests/test_a.py:12: ..."
PYTEST_LOCATION = re.compile(r"^([\w./-]+\.py):\d+:")
# node --test (TAP): "not ok 7 - name", optionally "# TODO"/"# SKIP" (not failures).
NODE_NOT_OK = re.compile(r"^\s*not ok \d+ - (.+?)\s*$")
NODE_DIRECTIVE = re.compile(r"#\s*(?:TODO|SKIP)\b", re.IGNORECASE)
NODE_LOCATION = re.compile(r"^\s*location: '(.+?):\d+:\d+'")
NODE_ERROR = re.compile(r"^\s*error: (.*)$")
# Playwright list reporter: "✘ 662 [project] › file:line:col › title (1.0m)",
# the numbered "1) [project] › file:line:col › title › step" header, and the
# final "N failed" block of "[project] › file:line:col › title" lines.
PLAYWRIGHT_ENTRY = r"\[([^\]]+)\] \u203a (\S+?):\d+:\d+ \u203a (.+?)"
PLAYWRIGHT_CROSS = re.compile(r"^\s*\u2718\s+\d+\s+" + PLAYWRIGHT_ENTRY + r"(?:\s+\(\d[\d.]*m?s?\))?\s*$")
PLAYWRIGHT_NUMBERED = re.compile(r"^\s*\d+\) " + PLAYWRIGHT_ENTRY + r"[\s\u2500]*$")  # a rule fills the line
PLAYWRIGHT_BLOCK_LINES = 40  # of one numbered block, a test's detail; detail_cut counts the rest
PLAYWRIGHT_SUMMARY_ENTRY = re.compile(r"^\s+" + PLAYWRIGHT_ENTRY + r"\s*$")
PLAYWRIGHT_COUNT = re.compile(r"^\s*(\d+) (failed|flaky|skipped|passed|did not run|interrupted)\b")
# unittest: a rule of 70 "=", "FAIL: test_x (module.Class.test_x)" (or ERROR:), a rule of "-", the traceback, and the
# next rule. The test's one-line description may come before the "-" rule. A subtest's parameters follow the id, and
# before Python 3.11 the id ended at the class.
UNITTEST_RULE, UNITTEST_THIN_RULE = "=" * 70, "-" * 70
UNITTEST_HEADING = re.compile(r"^(FAIL|ERROR): (.+?)\s*$")
UNITTEST_ID = re.compile(r"^(\w+) \(([\w.]+)\)(.*)$")
UNITTEST_BLOCK_LINES = 40  # of one traceback, a test's detail; detail_cut counts the rest
ACTIONS_ERROR = re.compile(r"^##\[error\](.*)$")
GENERIC_ERRORS = re.compile(r"^Process completed with exit code \d+\.?$")
# The coordinator's directory in a runner's paths (the hook's coordinator_test_dir).
TEST_FILE_PREFIX_RE = re.compile(rf"/({re.escape(PROJECT.config.get('coordinator_test_dir') or '')}/.*)$"
                                 if PROJECT.config.get("coordinator_test_dir") else r"(?!)")


def log_lines(text, job=None):
    """Yield (job, text) per line with the gh prefix, timestamp and ANSI removed."""
    for raw in text.splitlines():
        line_job = job
        match = LOG_PREFIX.match(raw)
        if match:
            line_job = match.group(1) or job
            raw = raw[match.end():]
        raw = LOG_TIMESTAMP.sub("", raw, count=1)
        yield line_job, ANSI_ESCAPE.sub("", raw)


def relative_test_path(path):
    """A runner path made relative: '.../<coordinator dir>/x' -> '<coordinator dir>/x', and
    '.../<repo>/<repo>/<repo>/test/x.js' -> 'test/x.js'."""
    if not isinstance(path, str) or not path.startswith("/"):
        return path
    match = TEST_FILE_PREFIX_RE.search(path)
    if match:
        return match.group(1)
    best = None
    for name in REPO_NAMES.values():
        marker = f"/{name}/"
        index = path.rfind(marker)
        if index >= 0 and (best is None or index + len(marker) > best):
            best = index + len(marker)
    return path[best:] if best is not None else path


def rootdir_prefix(rootdir):
    """The repo-relative directory pytest prints ids under, when it is the
    coordinator's (rootdir .../<coordinator dir>/...); else None."""
    match = TEST_FILE_PREFIX_RE.search(rootdir)
    return match.group(1).rstrip("/") if match else None


def unittest_failure(kind, heading, lines, job):
    """One unittest failure as a test: heading is what follows "FAIL: ", lines the block under it."""
    match = UNITTEST_ID.match(heading)
    name = heading
    if match:
        name, path, params = match.groups()
        heading = (path if path.endswith(f".{name}") else f"{path}.{name}") + params
    # The exception's own line: the first one that isn't a frame's after the last traceback's start.
    start = max((n for n, line in enumerate(lines) if line.startswith("Traceback ")), default=None)
    message = "" if start is None else next((line for line in lines[start + 1:] if not line.startswith(" ")), "")
    return {"kind": "unittest" if kind == "FAIL" else "unittest-error", "test": heading, "file": None, "name": name,
            "message": message, "job": job, "rootdir": None, "detail": lines[:UNITTEST_BLOCK_LINES],
            "detail_cut": len(lines[UNITTEST_BLOCK_LINES:]), "subtests": []}


def parse_failed_log(text, job=None):
    """The failing tests, nested subtests, error lines and detail lines of one log.

    Returns {"tests", "subtests", "errors", "detail", "loose"}: loose is the detail
    lines that belong to no test and no node failure. Each test is
    {"kind", "test", "file", "name", "message", "job", "rootdir", "detail",
    "subtests"}, and a Playwright or unittest one "detail_cut", the lines of its error
    past the block's limit. A test's own "detail" holds the lines of its own failure
    block (pytest's "____ name ____" section, Playwright's numbered error, unittest's traceback),
    and its "subtests" the node failures printed inside that block, so a
    signature can be tied to the failure of one test. "rootdir" is the
    pytest session's rootdir, used to route the test to its repo. A node
    `not ok` in a job that also has a pytest failure is nested detail
    (pytest drove node), not a separate test. Nothing else is capped here.
    """
    tests, nodes, subtests, errors, detail = [], [], [], [], []
    homes = []           # for each detail line, the block or node failure it was printed in, or None
    roots = {}           # job -> rootdir of the latest pytest session
    blocks = {}          # job -> [(block name, lines, subtests)] of pytest failure sections
    current = {}         # job -> the block being read, or None
    pytest_jobs = set()
    play_block = {}      # job -> True while reading the "N failed" block
    play = {}            # job -> {"summary": [], "numbered": [], "cross": [], "errors": []}
    unit = {}            # job -> the unittest failure being read: [kind, heading, its lines, or None before its rule]
    units = []
    pending_node, node_lines = None, 0
    entries = list(log_lines(text, job))
    for number, (line_job, line) in enumerate(entries):
        failure = unit.get(line_job)
        if failure is not None:
            if line == UNITTEST_THIN_RULE and failure[2] is None:
                failure[2] = []
                continue
            if line not in (UNITTEST_RULE, UNITTEST_THIN_RULE) and not line.startswith("##["):
                if failure[2] is not None and line.strip():
                    failure[2].append(line.rstrip())
                continue
            unit[line_job] = None
        # What a failing pytest test printed is that test's, a unittest run of its own included.
        match = UNITTEST_HEADING.match(line) if current.get(line_job) is None else None
        # Both rules, or it's some other tool's banner.
        if (match and number and entries[number - 1] == (line_job, UNITTEST_RULE)
                and (line_job, UNITTEST_THIN_RULE) in entries[number + 1:number + 3]):
            unit[line_job] = [*match.groups(), None]
            units.append((unit[line_job], line_job))
            continue
        node_lines += 1
        if pending_node is not None and node_lines > 40:
            pending_node = None  # a TAP diagnostic block is short
        match = PYTEST_ROOTDIR.match(line)
        if match:
            roots[line_job] = match.group(1)
            current[line_job] = None
            continue
        match = PYTEST_BLOCK.match(line)
        if match:
            block = (match.group(1), [], [], set())
            blocks.setdefault(line_job, []).append(block)
            current[line_job] = block
            continue
        if PYTEST_SECTION.match(line):
            current[line_job] = None  # "= FAILURES =", "= short test summary info =", the totals
            continue
        match = PYTEST_FAILURE.match(line)
        if match:
            kind, path, name, _group, message = match.groups()
            rootdir = roots.get(line_job)
            prefix = rootdir_prefix(rootdir) if rootdir else None
            if prefix and "/" not in path:
                path = f"{prefix}/{path}"
            tests.append({"kind": "pytest" if kind == "FAILED" else "pytest-error",
                          "test": path + (name or ""), "file": path,
                          "name": (name or "").split("::")[-1] or path,
                          "message": (message or "").strip(), "job": line_job, "rootdir": rootdir})
            pytest_jobs.add(line_job)
            current[line_job] = None
            continue
        block = current.get(line_job)
        if block is not None:
            match = PYTEST_LOCATION.match(line)
            if match:
                block[3].add(match.group(1))
                continue
        match = PYTEST_DETAIL.match(line)
        if match:
            detail.append(match.group(1).strip())
            homes.append(block)
            if block is not None:
                block[1].append(match.group(1).strip())
            continue
        match = NODE_NOT_OK.match(line)
        if match and not NODE_DIRECTIVE.search(match.group(1)):
            pending_node = {"kind": "node", "test": match.group(1), "file": None,
                            "name": match.group(1), "message": "", "job": line_job}
            node_lines = 0
            nodes.append(pending_node)
            if block is not None:
                block[2].append(pending_node)
            continue
        if pending_node is not None:
            match = NODE_LOCATION.match(line)
            if match and pending_node["file"] is None:
                pending_node["file"] = relative_test_path(match.group(1))
                continue
            match = NODE_ERROR.match(line)
            if match and not pending_node["message"]:
                pending_node["message"] = match.group(1).strip().strip("'\"")
                detail.append(match.group(1).strip())
                homes.append(pending_node)
                continue
        match = ACTIONS_ERROR.match(line)
        if match:
            message = match.group(1).strip()
            if message and not GENERIC_ERRORS.match(message):
                errors.append(message)
            continue
        entry = play.setdefault(line_job, {"summary": [], "numbered": [], "cross": [], "open": None})
        match = PLAYWRIGHT_COUNT.match(line)
        if match:
            play_block[line_job] = match.group(2) == "failed"
            entry["open"] = None
            continue
        if play_block.get(line_job):
            match = PLAYWRIGHT_SUMMARY_ENTRY.match(line)
            if match:
                entry["summary"].append(match.groups())
                continue
            play_block[line_job] = False
        match = PLAYWRIGHT_NUMBERED.match(line)
        if match:
            entry["open"] = (*match.groups(), [])
            entry["numbered"].append(entry["open"])
            continue
        match = PLAYWRIGHT_CROSS.match(line)
        if match:
            entry["cross"].append((*match.groups(), []))
            continue
        if entry["open"] is not None and line.strip():
            entry["open"][3].append(line.strip())
    for node in nodes:
        (subtests if node["job"] in pytest_jobs else tests).append(node)
    owned = {id(node) for node in nodes}
    for test in tests:
        test.setdefault("detail", [])
        test.setdefault("subtests", [])
        if not test["kind"].startswith("pytest"):
            continue
        own = own_blocks(test, tests, blocks.get(test["job"], []))
        if own is None:
            # Same-name tests whose blocks can't be told apart: their blocks
            # explain nothing, so no signature can call them flaky.
            test["block_ambiguous"] = True
            continue
        for block in own:
            owned.add(id(block))
            test["detail"].extend(block[1])
            test["subtests"].extend(block[2])
    tests.extend(unittest_failure(kind, heading, lines or [], line_job) for (kind, heading, lines), line_job in units)
    for line_job, entry in play.items():
        # The final "N failed" block is authoritative: a ✘ line can be a retry
        # that later passed (flaky). Fall back to the numbered headers, then ✘.
        source = entry["summary"] or [n[:3] for n in entry["numbered"]] or [c[:3] for c in entry["cross"]]
        titled = {}  # (project, file) -> its failed tests by title
        for project, path, title in source:
            if not entry["summary"]:
                # "1) [p] › file › title › step": the step is not part of the
                # id. The ✘ line for the same test carries the bare title.
                title = playwright_title(title, [t for p, f, t, _ in entry["cross"] if (p, f) == (project, path)]) or title
            named = titled.setdefault((project, path), {})
            if title.strip() in named:
                continue
            test = named[title.strip()] = {"kind": "playwright", "test": f"{path} › {title.strip()}",
                                           "file": path, "name": title.strip(), "message": "", "project": project,
                                           "job": line_job, "rootdir": None, "detail": [], "detail_cut": 0, "subtests": []}
            tests.append(test)
        for project, path, header, lines in entry["numbered"]:
            named = titled.get((project, path), {})
            title = playwright_title(header, named)
            if title is not None:
                named[title]["detail"].extend(lines[:PLAYWRIGHT_BLOCK_LINES])
                named[title]["detail_cut"] += len(lines[PLAYWRIGHT_BLOCK_LINES:])
    loose = [line for line, home in zip(detail, homes) if home is None or id(home) not in owned]
    return {"tests": tests, "subtests": subtests, "errors": errors, "detail": detail, "loose": loose}


def playwright_title(header, titles):
    """The title a numbered header names: "title" itself, or "title › step". The longest, as "pays › now" may be a
    title beside "pays". None when it names none of them."""
    return max((t.strip() for t in titles if f"{header.strip()} › ".startswith(f"{t.strip()} › ")), key=len, default=None)


def block_name_matches(block_name, test):
    return block_name == test["name"] or block_name.endswith("." + test["name"])


def same_file(a, b):
    return bool(a and b) and (a == b or a.endswith("/" + b) or b.endswith("/" + a))


def own_blocks(test, tests, blocks):
    """The failure blocks that belong to this test, or None when that can't
    be told. A block header shows only the test's name, so when another
    failing test in the job has the same name, a block belongs to this test
    only if its traceback names this test's file and no same-name sibling's."""
    candidates = [b for b in blocks if block_name_matches(b[0], test)]
    siblings = [t for t in tests if t is not test and t["job"] == test["job"]
                and t["kind"].startswith("pytest") and t["name"] == test["name"]]
    if not siblings or not candidates:
        return candidates  # no same-name sibling, or no block to confuse
    mine = [b for b in candidates if any(same_file(test["file"], f) for f in b[3])
            and not any(same_file(t["file"], f) for t in siblings for f in b[3])]
    return mine or None


def merge_parsed(parts):
    """Combine the parse results of several job logs of one run."""
    merged = {"tests": [], "subtests": [], "errors": [], "detail": []}
    for part in parts:
        for key in merged:
            merged[key].extend(part.get(key) or [])
    return merged
