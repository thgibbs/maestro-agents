"""Local live-checkout detection and refusal checks for local-deploy projects (#853).

Compares a local checkout's HEAD with origin/main using read-only git commands (and `git fetch origin`
on poll), never GitHub's API. Refusal checks mirror project/deploy-live so the Maestro page shows why
an update would refuse instead of offering the Update button.
"""

import os
import re
import subprocess
from datetime import datetime, timezone

from .common import DEPLOY_ORDER, PROJECT, train_deploys
from .rerun import local_deploys

BRANCH = "main"
GIT_TIMEOUT = 60
MAX_COMMITS = 20
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
MERGE_PR = re.compile(r"^Merge pull request #(\d+) from \S+")
SQUASH_PR = re.compile(r"\(#(\d+)\)\s*$")
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def local_checkout(repo=None):
    """(repo_name, absolute_path) for a local-deploy project's live checkout, or (None, None)."""
    if not local_deploys():
        return None, None
    roots = PROJECT.config.get("repo_roots") or {}
    if not isinstance(roots, dict):
        return None, None
    candidates = [repo] if repo is not None else train_deploys()
    for name in candidates:
        if name not in DEPLOY_ORDER:
            continue
        raw = roots.get(name)
        if isinstance(raw, str) and raw.strip():
            return name, os.path.expanduser(raw.strip())
    return None, None


def _git(checkout, *args, timeout=GIT_TIMEOUT):
    """(exit_code_or_None, stdout, stderr) with GIT_* stripped and no optional locks or prompts."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        done = subprocess.run(
            ["git", "--no-optional-locks", "-C", checkout, *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=timeout, check=False, env=env,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return None, "", str(error)
    return done.returncode, done.stdout.strip(), done.stderr.strip()


def check_refusal(checkout, target_sha=None):
    """Why deploy-live would refuse to fast-forward checkout to target_sha, or None."""
    code, top, _err = _git(checkout, "rev-parse", "--show-toplevel")
    if code != 0 or not top or os.path.realpath(top) != os.path.realpath(checkout):
        return f"{checkout} is not the top of a git checkout"
    code, branch, _err = _git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD")
    if code != 0 or branch != BRANCH:
        return f"{checkout} is on {branch or 'a detached HEAD'}, not {BRANCH}"
    code, dirty, _err = _git(checkout, "status", "--porcelain", "--untracked-files=no")
    if code != 0:
        return f"cannot read git status in {checkout}"
    if dirty:
        return f"{checkout} has uncommitted changes"
    if target_sha is not None:
        code, full, _err = _git(checkout, "rev-parse", "--verify", "--quiet", f"{target_sha}^{{commit}}")
        if code != 0 or not full:
            return f"{target_sha[:7]} is not a commit in {checkout}"
        code, _out, _err = _git(checkout, "merge-base", "--is-ancestor", "HEAD", full)
        if code == 1:
            return f"{checkout} has commits {BRANCH} doesn't ({full[:7]} is not a fast-forward)"
        if code != 0:
            return f"cannot tell whether {full[:7]} descends from HEAD"
    return None


def local_pin_refusal(repo, target_sha=None):
    """Why deploy-live would refuse to fast-forward repo's local live checkout to target_sha, or None."""
    _, checkout = local_checkout(repo)
    if not checkout:
        return None
    return check_refusal(checkout, target_sha=target_sha)


def count_range(checkout, base_sha, tip_sha):
    """Number of commits reachable from tip_sha but not base_sha, or None on git error."""
    code, out, _err = _git(checkout, "rev-list", "--count", f"{base_sha}..{tip_sha}")
    if code != 0 or not out.isdigit():
        return None
    return int(out)


def checkout_holds(checkout, sha):
    """True when checkout's HEAD is at or past sha, False when behind/diverged, None on git error."""
    code, _out, _err = _git(checkout, "merge-base", "--is-ancestor", sha, "HEAD")
    if code == 0:
        return True
    if code == 1:
        return False
    return None


def on_origin_main(checkout, sha):
    """True when sha is an ancestor of origin/main in checkout, False when not, None on git error."""
    code, _out, _err = _git(checkout, "merge-base", "--is-ancestor", sha, f"origin/{BRANCH}")
    if code == 0:
        return True
    if code == 1:
        return False
    return None


def _parse_commit(sha, subject):
    pr = None
    match = MERGE_PR.match(subject)
    if match:
        pr = int(match.group(1))
    else:
        squash = SQUASH_PR.search(subject)
        if squash:
            pr = int(squash.group(1))
    return {"commit": sha[:7], "pr": pr, "subject": subject[:120]}


def current_live_status(status):
    """A cached read_live_status answer, read again (without a fetch) once the checkout's HEAD or
    origin/main has moved: a deploy moves HEAD, and a pin or merge fetch moves origin/main before
    the next poll (#889, #1361)."""
    repo, checkout = local_checkout(status["repo"])
    if not checkout:
        return status
    code, head, _err = _git(checkout, "rev-parse", "--verify", "--quiet", "HEAD")
    if code != 0:
        return status
    code_t, target, _err = _git(checkout, "rev-parse", "--verify", "--quiet", f"origin/{BRANCH}")
    if code_t != 0:
        return status
    if head == status["head"] and target == status["target"]:
        return status
    return read_live_status(repo, checkout)


def read_live_status(repo, checkout, *, fetch=False):
    """Live-checkout behind-main facts, or None when level with (or ahead of) origin/main or unreadable."""
    if not checkout or not os.path.isdir(checkout):
        return None
    if fetch:
        _git(checkout, "fetch", "--quiet", "origin")
    code, head, _err = _git(checkout, "rev-parse", "--verify", "--quiet", "HEAD")
    if code != 0 or not FULL_SHA.fullmatch(head):
        return None
    code, target, _err = _git(checkout, "rev-parse", "--verify", "--quiet", "origin/main")
    if code != 0 or not FULL_SHA.fullmatch(target):
        return None
    code, counts, _err = _git(checkout, "rev-list", "--left-right", "--count", f"{head}...{target}")
    if code != 0:
        return None
    parts = counts.split()
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    ahead, behind = int(parts[0]), int(parts[1])
    if behind == 0:
        return None
    commits = []
    code, log_out, _err = _git(
        checkout, "log", "--first-parent", "--format=%H%x09%s", f"-n{MAX_COMMITS}", f"{head}..{target}",
    )
    if code == 0 and log_out:
        for line in log_out.splitlines():
            sha, sep, subject = line.partition("\t")
            if sep and FULL_SHA.fullmatch(sha):
                commits.append(_parse_commit(sha, subject.strip()))
    refusal = check_refusal(checkout, target_sha=target)
    return {
        "repo": repo,
        "head": head,
        "target": target,
        "behind": behind,
        "ahead": ahead,
        "commits": commits,
        "refusal": refusal,
        "checked_at": datetime.now(timezone.utc).strftime(TIME_FORMAT),
    }
