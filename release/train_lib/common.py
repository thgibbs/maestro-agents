"""Shared constants, state-file paths and small time and text helpers."""

import contextlib
import fcntl
import json
import os
import tempfile
from datetime import datetime, timezone

from . import project as project_lib
from .errors import HookRefused, UsageError  # noqa: F401  (re-exported: every module imports them from here)

# bin/train, the entry point, found from this package's real path, so a symlinked install
# (~/.local/bin/train) still runs the copy beside this package.
TRAIN_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin", "train")

# The project this process runs (project.py): its hook, its repos and where its state lives.
# Read once, at import, so every module that imports a name below sees one configuration.
PROJECT = project_lib.load()
HOOK = PROJECT.hook

REPOS = PROJECT.repos


def state_dir():
    """The folder the train's state lives in: the switch file and the socket, facts, pins, serve.json, the logs,
    hook.log and, by default, the store. TRAIN_STATE; else the folder of TRAIN_LEDGER (read for one release, as
    the folder it names); else the project's (project.Project.state_path)."""
    if os.environ.get("TRAIN_STATE"):
        return os.path.abspath(os.path.expanduser(os.environ["TRAIN_STATE"]))
    if os.environ.get("TRAIN_LEDGER"):
        return os.path.dirname(os.path.abspath(os.path.expanduser(os.environ["TRAIN_LEDGER"])))
    return PROJECT.state_path()


def take_lock():
    """One merge, pin or deploy at a time: the lock in the state folder, held until the handle is
    closed or this process exits, however it exits. Raises UsageError when another holds it."""
    path = os.path.join(state_dir(), "merge.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    handle = open(path, "a", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise UsageError("another train merge or deploy is already running")
    return handle


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


OWNER = PROJECT.owner
GH_AUTHOR = PROJECT.author
REPO_NAMES = dict(PROJECT.repo_names)
SERVICE_REPOS = PROJECT.service_repos        # the repos that deploy
MERGE_ONLY_REPOS = PROJECT.merge_only_repos  # the repos that merge and never deploy


def moved(repo):
    """Whether repo releases with its own command (project.json's `release`, #1591), so the train leaves it out."""
    return repo in PROJECT.release


def train_deploys():
    """The repos the train deploys, in order. DEPLOY_ORDER has every repo that deploys: a wave pinned before a repo moved
    still finishes."""
    return [repo for repo in DEPLOY_ORDER if not moved(repo)]


# The repos whose deploy resumes an unfinished Deployment record of the same SHA: a deploy
# running there at the pin is the one this deploy resumes, not one to wait for.
RESUMABLE_REPOS = tuple(PROJECT.config.get("resumable_repos") or ())
# The repos whose pin builds, smoke-tests and publishes a train-owned UI bundle release (#1206).
UI_RELEASE_REPOS = tuple(PROJECT.config.get("ui_release_repos") or ())
# #716: the notice kind of an owner's row about a deploy the controller reconciled from GitHub's facts, which no wave made
RECONCILED_NOTICE = "deployed_reconciled"
DEPLOY_ORDER = PROJECT.deploy_order


def parse_ts(ts):
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def age_seconds(ts, now):
    then = parse_ts(ts)
    return None if then is None else max(0, int((now - then).total_seconds()))


def short_sha(sha):
    return sha[:7] if isinstance(sha, str) else "?"


def minutes_label(value):
    return "-" if value is None else f"{value} min"


def write_json_atomic(path, data):
    """Write a JSON file so a reader sees the old one or the new one, never part."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, prefix=".tmp-", suffix=".json", delete=False)
    try:
        with handle:
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(handle.name)
        raise


def facts_snapshot_path():
    return os.path.join(state_dir(), "facts-latest.json")


def facts_error_path():
    return os.path.join(state_dir(), "facts-latest.error")


def pin_sidecar_path(pin):
    return os.path.join(state_dir(), "pins", f"{pin}.json")


def serve_info_path():
    return os.path.join(state_dir(), "serve.json")


def read_json_object(path):
    """The object in a JSON file, or None when it's missing or isn't one."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# Why nothing starts when the project file's repos and the hook's differ (#1576), before each difference.
REPOS_DISAGREE = "project.json and the project's hook disagree on the repos"

# Where the owner acts (Approve, Deploy now, Override, Request deploy, Abandon), for a message.
MAESTRO_PAGE = "the Maestro page"
