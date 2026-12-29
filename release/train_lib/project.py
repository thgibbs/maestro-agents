"""The project: which hook speaks for it, which repos it has, and where its state lives.

A project is a directory, ~/.maestro/projects/<name>/, holding project.json:

    {
      "name": "web",                          the project (default: the name it was found by)
      "hook": "/abs/path/to/hook",            the project's hook executable (docs/hook-contract.md)
      "repos": {"app": {"github": "acme/web", "checkout": "~/src/web", "deploys": true}},
                                              the project's repos, by the key its PRs are named with
                                              (app#12): GitHub's owner/name, the main checkout, and
                                              whether a merge is followed by a deploy (#1576). Left out,
                                              no merge, pin or deploy starts
      "owner": "someone@example.com",         the owner's Tailscale login: who may use the owner API
                                              (train controller's --owner overrides it)
      "store": "~/.x/train/train.db",         the SQLite store, the train's one record (default:
                                              train.db in the state folder)
      "state": "~/.x/train",                  the state folder: the switch file, socket, facts, pins,
                                              serve.json, logs and hook.log are in it
      "page_mount": "/train/<name>",          where the controller is mounted, the owner API's prefix (default /train/<name>)
      "hosts": ["page.example.ts.net"],       optional: the names the Maestro page is reached by, for the address
                                              the controller records (train controller's --host overrides them)
      "public_port": 8443,                    optional: the HTTPS port tailscale serve publishes the page on (default
                                              443; train controller's --public-port overrides it)
      "maestro_bin": "~/bin/maestro",         optional: the maestro the sender runs `maestro notify` with
                                              (default ~/.claude/skills/maestro/bin/maestro)
      "hook_timeouts": {"verdict": 300},      optional: seconds per hook command, over the schema's
      "agent_roots": ["~/src/web"],           optional: the folders whose sessions are this project's, and
                                              whose commands find it from their cwd (below)
      "launch_cwd": "~/src/web",              optional: where Maestro starts a launched agent (default:
                                              Maestro's own; Maestro reads it, release/ only checks
                                              its shape)
      "maestro_state": "~/.x/maestro",        optional: the folder Maestro's history for the project is in
                                              (#1576; default maestro/ beside this file; Maestro reads it,
                                              release/ only checks its shape)
      "owner_notices": ["merged", "deployed"] optional: the item events that also tell the owner
                                              (default [])
      "join_wait_minutes": 5,                 optional: how long a merged train waits, before its first
                                              deploy, for work that can still join it: 0 to 30 minutes
                                              (default 30). A train keeps the wait it started with
      "notify_sources": {"sre-watcher": {"attention": true}}
                                              optional: the project's own tools that may open owner
                                              items with `maestro notify --from NAME --to-owner`, and
                                              whether each may mark one --attention (Maestro reads it;
                                              release/ only checks its shape)
      "trakker": true,                        optional: the project has a Trakker, who hears a failed wave
                                              and names one worker to look into it, so a failed deploy
                                              pastes nothing into the workers' sessions (default true;
                                              false pastes it into each, as before #217)
      "github_updates": true,                 optional: a comment, close or reopen on an issue the owner is
                                              subscribed to on GitHub wakes Trakker (#1636; default false;
                                              Maestro reads it; release/ only checks its shape)
      "trakker_session": {"model": "opus", "effort": "medium"}
                                              optional: the model and effort the Maestro page starts
                                              and restarts Trakker on (#1476; Maestro reads it;
                                              release/ only checks its shape)
      "trakker_name": "Trakker"               optional: the name the owner knows this project's Trakker by
                                              (#936; Maestro reads it). release/ only checks that it's
                                              1 to 24 characters on one line
      "services": [{"name": "sre-watcher", ...}]
                                              optional: the project's services, which `maestro shutdown
                                              --all` stops for a reboot and `maestro after-restart` starts
                                              again, each with its stop and start commands and start order
                                              (#231; Maestro reads it; release/ only checks it's a list of
                                              objects)
      "tools": [{"name": "Open bugs", "command": ["scripts/open-bugs"]}]
                                              optional: the commands on the Maestro page's menu (#1555;
                                              Maestro reads and checks it; release/ checks nothing, so a
                                              bad entry never stops the controller)
      "wait_checks": ["python3", "~/src/web/tools/checks.py"]
                                              optional: the command `maestro wait add --check` runs, with
                                              no shell (#471; Maestro reads it; release/ only checks its
                                              shape)
      "workstream_docs": "~/src/web/docs/workstreams"
                                              optional: folder where per-workstream agent documents live
                                              (<folder>/<slug>.md, #869; omitted means none)
    }

"hook" and "state" are required. A project file from before #255 may name "export" (the
retired JSONL export's path) in place of "state": its folder is the state folder, for one
release. A relative "hook", "store", "state", "export" or "maestro_bin" is
relative to the directory that holds project.json, resolved once, here (with ~ expanded), so
the CLI, the controller and its LaunchAgent (which runs from /) all find the same files
whatever their cwd.
Everything else about the project (the deploy order, the words the owner reads, the known
flakes) is the hook's answer to `config`, asked once a process, here. The hook's answer names the
repos too: it's only compared with the file's (Project.repo_problems), and no merge, pin or
deploy starts while the two disagree, or the file lists none.

Which project: TRAIN_PROJECT_FILE (a project.json anywhere), else TRAIN_PROJECT (a name under
~/.maestro/projects/), else the one project under ~/.maestro/projects/ whose agent_roots hold the
cwd, or the main checkout behind the cwd's worktree (project_for). A cwd no project holds, or one
more than one holds, is refused, and every command but `train project init` refuses with it,
saying how to name one. TRAIN_STATE (or, for one release, the folder of TRAIN_LEDGER) and TRAIN_DB
still win over the file.

Stdlib only at import time, and nothing from train_lib but errors and maestro_state; hook is imported lazily when
a Project is loaded or a hook config is validated, so Maestro's CLI/page can import the pure path
helpers without reading hook_schema.json.
"""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import re
import stat
import sys
import unicodedata

from . import maestro_state
from .errors import HookRefused, UsageError

# A repo's short key, as the ledger names items with it (`<key>#<n>`, ledger.PR_ITEM) and
# GitHub queries alias its block (`repo_<key>`): ASCII letters and digits only. One pattern
# for all three, so a project can't name a repo the train can't represent.
REPO_KEY = r"[A-Za-z0-9]+"
PROJECT_NAME = r"[A-Za-z0-9][A-Za-z0-9_-]*"
PROJECT_FIELDS = ("name", "hook", "repos", "owner", "store", "state", "export", "page_mount", "maestro_bin", "hook_timeouts", "agent_roots",
                  "hosts", "public_port", "launch_cwd", "owner_notices", "notify_sources", "trakker", "services",
                  "workstream_docs", "name_pack", "pre_merge", "join_wait_minutes", "trakker_session",
                  "trakker_name",
                  "tools", "maestro_state", "wait_checks", "github_updates")
# trakker_session's model and effort (#1476): a Claude model key and an effort word. Maestro checks the values.
TRAKKER_SESSION_VALUE = re.compile(r"[a-z][a-z0-9-]{0,79}")
# join_wait_minutes' bounds and default (#1333): a merged train's wait for joins, before its first deploy.
JOIN_WAIT_MINUTES = (0, 30)
DEFAULT_JOIN_WAIT_MINUTES = 30
# pre_merge's timeout bounds, in seconds (#981).
PRE_MERGE_TIMEOUTS = (60, 6 * 3600)
# A notify source's name (maestro's NOTIFY_SOURCE). release-train is the controller's own, never listed.
NOTIFY_SOURCE = re.compile(r"[a-z][a-z0-9-]{0,31}")
OWNER_NOTICES = ("merged", "deployed")
DEFAULT_MAESTRO_BIN = "~/.claude/skills/maestro/bin/maestro"
DEFAULT_PAGE_MOUNT = "/train/{name}"
FACTS_SNAPSHOT_FILE = "facts-latest.json"

INIT_HINT = "`train project init --name NAME --hook PATH` writes a project file."


def join_wait_problem(minutes):
    """Why minutes isn't a join wait (a whole number of minutes in JOIN_WAIT_MINUTES), or None."""
    low, high = JOIN_WAIT_MINUTES
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not low <= minutes <= high:
        return f"join_wait_minutes must be a whole number of minutes, {low} to {high}"
    return None


class ProjectError(UsageError):
    """A project file, or a hook config, that can't be used."""


def project_name():
    return os.environ.get("TRAIN_PROJECT") or None


def projects_dir():
    return os.path.join(os.path.expanduser("~"), ".maestro", "projects")


def project_file_for(name, root=None):
    """The project.json path for project `name` under `root` (or projects_dir())."""
    return os.path.join(root or projects_dir(), name, "project.json")


def facts_snapshot_path(state_dir):
    """Where the controller publishes facts-latest.json inside `state_dir`."""
    return os.path.join(state_dir, FACTS_SNAPSHOT_FILE)


@dataclass(frozen=True)
class TrainContext:
    """Explicit, side-effect-free project & state context for Layer 1 reads."""
    project_name: str | None = None
    project_file: str | None = None
    state_dir: str | None = None
    socket_path: str | None = None
    merge_only_repos: tuple[str, ...] | None = None
    db_path: str | None = None


def _abs_env_path(raw, cwd=None):
    expanded = os.path.expanduser(raw)
    if cwd is not None and not os.path.isabs(expanded):
        return os.path.abspath(os.path.join(cwd, expanded))
    return os.path.abspath(expanded)


def resolve_context(project_name=None, project_file=None, state_dir=None, socket_path=None,
                    *, environ=None, projects_root=None, cross_project=False, cwd=None,
                    db_path=None):
    """Resolve an explicit TrainContext without mutating globals or reading os.environ at import time.

    - Honors MAESTRO_PROJECT_ROOT (or explicit projects_root) when locating <root>/<name>/project.json.
    - When cross_project=True, ignores caller TRAIN_PROJECT_FILE / TRAIN_STATE / TRAIN_LEDGER / TRAIN_DB
      overrides so cross-project reads (e.g. controller_moving_live) always resolve the target project's own files.
    """
    env = os.environ if environ is None else environ
    root = projects_root or env.get("MAESTRO_PROJECT_ROOT") or projects_dir()
    name = project_name
    pfile = project_file

    if pfile is None:
        if not cross_project and env.get("TRAIN_PROJECT_FILE"):
            pfile = os.path.expanduser(env["TRAIN_PROJECT_FILE"])
        else:
            if name is None and not cross_project:
                name = env.get("TRAIN_PROJECT") or env.get("MAESTRO_PROJECT") or None
            if name is None and not cross_project:
                target_cwd = cwd
                if target_cwd is None:
                    try:
                        target_cwd = os.getcwd()
                    except OSError:
                        target_cwd = None
                if target_cwd is not None:
                    found, _why = project_for(target_cwd, project_roots(root))
                    if found:
                        name = found
            if name:
                pfile = project_file_for(name, root=root)

    data = None
    if pfile and os.path.isfile(pfile):
        try:
            data = read_project_file(pfile)
            if name is None and isinstance(data.get("name"), str):
                name = data["name"]
        except ProjectError:
            data = None

    state_moved_by_env = False
    if state_dir is not None:
        resolved_state = _abs_env_path(state_dir, cwd)
    elif not cross_project and env.get("TRAIN_STATE"):
        resolved_state = _abs_env_path(env["TRAIN_STATE"], cwd)
        state_moved_by_env = True
    elif not cross_project and env.get("TRAIN_LEDGER"):
        resolved_state = os.path.dirname(_abs_env_path(env["TRAIN_LEDGER"], cwd))
        state_moved_by_env = True
    elif isinstance(data, dict):
        raw_state = data.get("state")
        if isinstance(raw_state, str) and raw_state:
            resolved_state = resolve_path(raw_state, pfile)
        elif isinstance(data.get("export"), str) and data["export"]:
            resolved_state = os.path.dirname(resolve_path(data["export"], pfile))
        else:
            resolved_state = None
    else:
        resolved_state = None

    if db_path is not None:
        resolved_db = _abs_env_path(db_path, cwd)
    elif not cross_project and env.get("TRAIN_DB"):
        resolved_db = _abs_env_path(env["TRAIN_DB"], cwd)
    elif (
        state_dir is None
        and not state_moved_by_env
        and isinstance(data, dict)
        and isinstance(data.get("store"), str)
        and data["store"]
    ):
        resolved_db = resolve_path(data["store"], pfile)
    elif resolved_state:
        resolved_db = os.path.join(resolved_state, "train.db")
    else:
        resolved_db = None

    return TrainContext(
        project_name=name,
        project_file=pfile,
        state_dir=resolved_state,
        socket_path=socket_path,
        db_path=resolved_db,
    )


def load_project(ctx, deadline=None):
    """Load the Project named by a TrainContext without touching process-global selection."""
    if ctx.project_file is None:
        raise ProjectError(f"no project file in TrainContext ({ctx.project_name or 'unnamed'}). {INIT_HINT}")
    return load_file(ctx.project_file, ctx.project_name, deadline=deadline)


def project_file(name=None):
    """The project.json to read, whether or not it exists, or None when no project is named."""
    explicit = os.environ.get("TRAIN_PROJECT_FILE")
    if explicit:
        return explicit
    name = name or project_name()
    return project_file_for(name) if name else None


# Shared with Maestro CLI and page (Layer 1): `train` and `maestro` find a project from a folder by one rule.

def agent_roots(name, data):
    """A project file's agent_roots, each ~-expanded. Only absolute ones count."""
    roots = data.get("agent_roots")
    if not isinstance(roots, list):
        return []
    expanded = (os.path.expanduser(root) for root in roots if isinstance(root, str) and root)
    return [root for root in expanded if os.path.isabs(root)]


def git_common_dir(path):
    """The common git dir of the repo or worktree a path sits in, read from the files git keeps
    there (a worktree's .git file names its gitdir, whose commondir names the main repo's), never
    by running git. None when there's none."""
    current = path
    try:
        while True:
            dot = os.path.join(current, ".git")
            if os.path.isdir(dot):
                return os.path.realpath(dot)
            if os.path.isfile(dot):
                with open(dot, encoding="utf-8") as handle:
                    line = handle.readline().strip()
                if not line.startswith("gitdir:"):
                    return None
                gitdir = os.path.join(current, line[len("gitdir:"):].strip())
                try:
                    with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as handle:
                        return os.path.realpath(os.path.join(gitdir, handle.readline().strip()))
                except FileNotFoundError:
                    return os.path.realpath(gitdir)
            parent = os.path.dirname(current)
            if parent == current:
                return None
            current = parent
    except (OSError, UnicodeDecodeError):
        return None


def same_path_form(path):
    """A path in the one form the scope check compares: normcase(normpath(...)). On Linux and
    macOS normcase changes nothing."""
    return os.path.normcase(os.path.normpath(path))


def roots_hold(roots, path):
    """Whether path belongs under these roots: it's in one, or it's in a git worktree whose common
    git dir is in one (a worktree made beside its repo, such as ~/src/web-wt-x for ~/src/web)."""
    bases = {same_path_form(spelled) for root in roots for spelled in (root, os.path.realpath(root))}

    def under(candidate):
        candidate = same_path_form(candidate)
        return any(candidate == base or candidate.startswith(base + os.sep) for base in bases)

    if under(path) or under(os.path.realpath(path)):
        return True
    common = git_common_dir(path)
    return common is not None and under(common)


def project_for(path, projects):
    """(the one project whose roots hold path, None), or (None, why) when none does or more than
    one does. projects maps each project's name to its roots, absolute paths. An overlap is
    refused, never guessed."""
    matches = sorted(name for name, roots in projects.items() if roots and roots_hold(roots, path))
    if len(matches) == 1:
        return matches[0], None
    if not matches:
        return None, (f"{path} matches no Maestro project's agent_roots: run it inside a project's checkout, or set "
                      "MAESTRO_PROJECT (TRAIN_PROJECT for train)")
    return None, (f"{path} matches more than one Maestro project's agent_roots ({', '.join(matches)}): set "
                  "MAESTRO_PROJECT (TRAIN_PROJECT for train) to the one it's for")


def project_roots(directory=None):
    """{name: roots} for project_for: each project's configured agent_roots in the given directory,
    or under projects_dir(). An unreadable file claims nothing."""
    directory = directory or projects_dir()
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return {}
    roots = {}
    for name in names:
        if not re.fullmatch(PROJECT_NAME, name):
            continue
        try:
            with open(os.path.join(directory, name, "project.json"), encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            roots[name] = agent_roots(name, data)
    return roots


def cwd_project():
    """(name, None) for the project whose agent_roots hold this process's cwd, or (None, why)."""
    try:
        cwd = os.getcwd()
    except OSError as error:
        return None, f"the current directory can't be read ({error.strerror or error})"
    return project_for(cwd, project_roots())


def read_project_file(path):
    """The file's object. Raises ProjectError."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        raise ProjectError(f"no project file at {path}. `train project init --name NAME --hook PATH` writes one.")
    except (OSError, ValueError) as error:
        raise ProjectError(f"{path} can't be read: {error}")
    if not isinstance(data, dict):
        raise ProjectError(f"{path} is not a JSON object")
    unknown = [key for key in data if key not in PROJECT_FIELDS]
    if unknown:
        raise ProjectError(f"{path}: unknown field(s) {', '.join(unknown)} (a project.json has "
                           f"{', '.join(PROJECT_FIELDS)})")
    return data


# --- repos (#1576): the project's own list, which Maestro reads without the hook -------------------

REPO_FIELDS = ("github", "checkout", "deploys")
GITHUB_REPO = re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{0,99})/([A-Za-z0-9._-]{1,100})")
REPO_SHAPE = '{"app": {"github": "acme/web", "checkout": "~/src/web", "deploys": true}}'


def release_problem(value):
    """Why a repo's `release` can't be used, or None (#1591): its release command (docs/release-command.md), and whether
    Trakker may try its failed deploys again without limit."""
    if not isinstance(value, dict) or "argv" not in value or set(value) - {"argv", "unlimited_retries"}:
        return 'must be {"argv": [...]}, with "unlimited_retries": true if Trakker\'s retries have no limit'
    argv = value["argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(word, str) and word for word in argv):
        return "argv must be a non-empty list of non-empty strings"
    if not isinstance(value.get("unlimited_retries", False), bool):
        return "unlimited_retries must be true or false"
    return None


def file_repos(data, where="project.json"):
    """(repos, GitHub owner) from a project file's `repos`, or (None, None) when it has none. repos is {key: {"github":
    the name without its owner, "checkout": an absolute path, "deploys": bool}}, in the file's order, with "release" as
    the file has it for a repo that has one. Raises ProjectError. Reads the file's object alone: no hook, no git."""
    listed = data.get("repos")
    if listed is None:
        return None, None

    def refuse(why):
        raise ProjectError(f"{where}: repos{why}")

    if not isinstance(listed, dict) or not listed:
        refuse(f" must name at least one repo, as in {REPO_SHAPE}")
    repos, owners, named, folders, keys = {}, {}, {}, {}, {}
    for key, repo in listed.items():
        if not re.fullmatch(REPO_KEY, key):
            refuse(f" has {key!r}: a repo's key is ASCII letters and digits only")
        if key.lower() in keys:
            refuse(f" has {keys[key.lower()]} and {key}, which differ only in case")
        keys[key.lower()] = key
        if not isinstance(repo, dict) or set(repo) - {"release"} != set(REPO_FIELDS):
            refuse(f".{key} must hold exactly {', '.join(REPO_FIELDS)}, as in {REPO_SHAPE}, and may hold release")
        match = GITHUB_REPO.fullmatch(repo["github"]) if isinstance(repo["github"], str) else None
        if not match:
            refuse(f".{key}.github is {repo['github']!r}: it must be OWNER/NAME on GitHub")
        checkout = os.path.expanduser(repo["checkout"]) if isinstance(repo["checkout"], str) else ""
        if not os.path.isabs(checkout):
            refuse(f".{key}.checkout is {repo['checkout']!r}: it must be an absolute or ~ path")
        if not isinstance(repo["deploys"], bool):
            refuse(f".{key}.deploys must be true or false")
        if "release" in repo and (problem := release_problem(repo["release"])):
            refuse(f".{key}.release {problem}")
        owner, name = match.groups()
        folder = same_path_form(os.path.realpath(checkout))
        if name.lower() in named:
            refuse(f".{key}.github is {repo['github']}, which repos.{named[name.lower()]} already names")
        if folder in folders:
            refuse(f".{key}.checkout is {checkout}, which is already repos.{folders[folder]}'s")
        named[name.lower()], folders[folder] = key, key
        owners.setdefault(owner.lower(), owner)
        repos[key] = {"github": name, "checkout": os.path.normpath(checkout), "deploys": repo["deploys"],
                      **({"release": repo["release"]} if "release" in repo else {})}
    if len(owners) > 1:
        refuse(f" are under {' and '.join(owners.values())}: a project's repos share one GitHub owner")
    return repos, next(iter(owners.values()))


ORIGIN_REPO = re.compile(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", re.I)


def checkout_problem(key, repo, owner):
    """Why a repo's checkout isn't its main checkout, or None: no .git folder there, or an origin that isn't this GitHub
    repo. Reads .git/config itself and runs no git."""
    checkout = repo["checkout"]
    if not os.path.isdir(os.path.join(checkout, ".git")):
        return f"{key}: {checkout} isn't a main checkout (it has no .git folder)"
    url = None
    try:
        with open(os.path.join(checkout, ".git", "config"), encoding="utf-8", errors="replace") as handle:
            section = None
            for line in map(str.strip, handle):
                if line.startswith("["):
                    section = line
                elif section == '[remote "origin"]' and url is None and line.partition("=")[0].strip() == "url":
                    url = line.partition("=")[2].strip()
    except OSError as error:
        return f"{key}: {checkout}'s git config can't be read: {error}"
    match = ORIGIN_REPO.search(url or "")
    wanted = f"{owner}/{repo['github']}"
    if not match or match[1].lower() != wanted.lower():
        return f"{key}: {checkout}'s origin is {match[1] if match else url or 'not set'}, not {wanted}"
    return None


def no_repos_words(name, path):
    """What a project whose file lists no repos says, everywhere it says it (#1576)."""
    return (f"{path} lists no repos. `TRAIN_PROJECT={name} train project repos --write` adds them from the project's hook; "
            "then restart its release controller")


def context_repos(ctx):
    """(repos, GitHub owner) of a TrainContext's project, from its file alone: no hook. Raises ProjectError."""
    if ctx.project_file is None or not os.path.isfile(ctx.project_file):
        raise ProjectError(f"{ctx.project_name} has no project file{f' at {ctx.project_file}' if ctx.project_file else ''}")
    repos, owner = file_repos(read_project_file(ctx.project_file), ctx.project_file)
    if repos is None:
        raise ProjectError(no_repos_words(ctx.project_name, ctx.project_file))
    return repos, owner


def repo_differences(repos, owner, config):
    """Each way the file's repos and the hook's config disagree, both values in it. A checkout the hook doesn't name
    (repo_roots needn't list every repo) isn't one."""
    found = []
    for key in [*repos, *(key for key in config["repos"] if key not in repos)]:
        if key not in config["repos"]:
            found.append(f"{key} is in project.json and not in the hook")
            continue
        if key not in repos:
            found.append(f"{key} is in the hook and not in project.json")
            continue
        ours, theirs = repos[key], config["repos"][key]
        slugs = f"{owner}/{ours['github']}", f"{config['github_owner']}/{theirs['github']}"
        if slugs[0].lower() != slugs[1].lower():
            found.append(f"{key}'s GitHub repo is {slugs[0]} in project.json and {slugs[1]} in the hook")
        if ours["deploys"] != theirs["deploys"]:
            found.append(f"{key}'s deploys is {json.dumps(ours['deploys'])} in project.json and "
                         f"{json.dumps(theirs['deploys'])} in the hook")
        root = config["repo_roots"].get(key)
        if root is not None and (same_path_form(os.path.realpath(ours["checkout"]))
                                 != same_path_form(os.path.realpath(os.path.expanduser(root)))):
            found.append(f"{key}'s checkout is {ours['checkout']} in project.json and {root} in the hook")
    return found


def with_file_repos(config, repos, owner):
    """The hook's config with the file's repos, owner and checkouts in place of its own, and nothing left in it that
    names a repo the file doesn't. Where the two disagree nothing starts (Project.repo_problems), so what matters here is
    that everything else still runs, on the file's repos."""
    deploying = [key for key, repo in repos.items() if repo["deploys"]]
    ordered = [key for key in config["deploy_order"] if key in deploying]
    out = dict(config, github_owner=owner,
               repos={key: {"github": repo["github"], "deploys": repo["deploys"]} for key, repo in repos.items()},
               repo_roots={key: repo["checkout"] for key, repo in repos.items()},
               deploy_order=ordered + [key for key in deploying if key not in ordered],
               known_flakes=[row for row in config["known_flakes"] if row.get("repo") is None or row["repo"] in repos])
    for field in ("override_repos", "resumable_repos", "ui_release_repos"):
        if field in config:
            out[field] = [key for key in config[field] if key in deploying]
    for field in ("push_workflows", "rerun_workflows"):
        out[field] = {key: value for key, value in config[field].items() if key in repos}
    if config["coordinator_repo"] not in repos:
        out["coordinator_repo"] = None
    return out


def regex_problem(where, pattern):
    if pattern is None:
        return None
    try:
        re.compile(pattern)
    except re.error as error:
        return f"{where} is not a regular expression: {error}"
    return None


def config_problem(config):
    """What in the hook's config release/ can't use, beyond the schema, or None."""
    repos = config["repos"]
    if not repos:
        return "repos is empty"
    deploying = [key for key, repo in repos.items() if repo["deploys"]]
    if sorted(config["deploy_order"]) != sorted(deploying) or len(set(config["deploy_order"])) != len(deploying):
        return "deploy_order must list each deploying repo once"
    for field in ("override_repos", "resumable_repos"):
        unknown = [key for key in config[field] if key not in deploying]
        if unknown:
            return f"{field} names {', '.join(unknown)}, which isn't a deploying repo"
    for field in ("push_workflows", "rerun_workflows", "repo_roots"):
        unknown = [key for key in config[field] if key not in repos]
        if unknown:
            return f"{field} names {', '.join(unknown)}, which isn't a repo"
    if config["coordinator_repo"] is not None and config["coordinator_repo"] not in repos:
        return f"coordinator_repo {config['coordinator_repo']!r} isn't a repo"
    from . import hook as hook_lib
    problem = (regex_problem("summary_line", config["summary_line"])
               or regex_problem("run_hold_pattern", config["run_hold_pattern"])
               or hook_lib.texts_problem(config["texts"]))
    if problem:
        return problem
    names = set()
    for index, row in enumerate(config["known_flakes"]):
        if row["name"] in names:
            return f"known_flakes has {row['name']!r} twice"
        names.add(row["name"])
        if row.get("repo") is not None and row["repo"] not in repos:
            return f"known_flakes[{index}].repo {row['repo']!r} isn't a repo"
        for field in ("pattern", "test", "also"):
            problem = regex_problem(f"known_flakes[{index}].{field}", row.get(field))
            if problem:
                return problem
    return None


def notify_sources_problem(sources):
    """Why notify_sources can't be used, or None: an object from each source's name to {"attention": true|false}."""
    if not isinstance(sources, dict):
        return 'notify_sources must be an object, such as {"sre-watcher": {"attention": false}}'
    for name, settings in sources.items():
        if not NOTIFY_SOURCE.fullmatch(name) or name == "release-train":
            return (f"notify_sources names {name!r}: a source is 1 to 32 of lowercase letters, digits and -, starting "
                    "with a letter, and never release-train")
        if not isinstance(settings, dict) or set(settings) != {"attention"} or not isinstance(settings["attention"], bool):
            return f'notify_sources {name!r} must be {{"attention": true}} or {{"attention": false}}'
    return None


def workstream_docs_problem(value):
    """Why workstream_docs can't be used, or None: an absolute or ~ folder path that expands to an absolute path (#869)."""
    if value is None:
        return None
    if (not isinstance(value, str) or not value.strip() or not value.startswith(("/", "~"))
            or any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn") for c in value)
            or not os.path.isabs(os.path.expanduser(value))):
        return "workstream_docs must be an absolute or ~ path"
    return None


def pre_merge_problem(value, config):
    """Why pre_merge can't be used, or None: repo -> {"argv": [str, ...], "timeout": seconds}, each repo one the hook
    has, with a repo_roots checkout for its scratch worktree (#981)."""
    if not isinstance(value, dict):
        return 'pre_merge must be an object, such as {"app": {"argv": ["make", "test"], "timeout": 3600}}'
    low, high = PRE_MERGE_TIMEOUTS
    for repo, spec in value.items():
        if repo not in config["repos"]:
            return f"pre_merge names {repo!r}, which isn't a repo"
        if repo not in config["repo_roots"]:
            return f"pre_merge names {repo!r}, which has no repo_roots checkout to make its scratch worktree in"
        if not isinstance(spec, dict) or set(spec) != {"argv", "timeout"}:
            return f'pre_merge {repo!r} must be {{"argv": [...], "timeout": SECONDS}}'
        argv = spec["argv"]
        if not isinstance(argv, list) or not argv or not all(isinstance(word, str) and word for word in argv):
            return f"pre_merge {repo!r} argv must be a non-empty list of non-empty strings"
        timeout = spec["timeout"]
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not low <= timeout <= high:
            return f"pre_merge {repo!r} timeout must be whole seconds from {low} to {high}"
    return None


def resolve_path(value, project_path=None):
    """A path from a project file, with ~ expanded and a relative one taken as relative to the file's directory
    (the cwd's without a file): one resolution, whatever the cwd."""
    value = os.path.expanduser(value)
    base = os.path.dirname(os.path.abspath(project_path)) if project_path else os.getcwd()
    return value if os.path.isabs(value) else os.path.normpath(os.path.join(base, value))


def state_dir_from_data(data, project_path):
    """The state folder named by a project.json dict (`state`, else the folder of `export`), resolved relative to
    project_path's folder (matching resolve_path/Project.state_path), or None when neither is a non-empty string."""
    if not isinstance(data, dict):
        return None
    for key in ("state", "export"):
        value = data.get(key)
        if isinstance(value, str) and value:
            resolved = resolve_path(value, project_path)
            return resolved if key == "state" else os.path.dirname(resolved)
    return None


class Project:
    """One project: its file's fields, and its hook's config."""

    def __init__(self, name, data, path=None, deadline=None):
        where = path or f"project {name!r}"
        self.name = name
        self.path = os.path.abspath(path) if path is not None else None

        def resolved(value):
            return resolve_path(value, path)

        hook_path = data.get("hook")
        if not isinstance(hook_path, str) or not hook_path:
            raise ProjectError(f"{where}: \"hook\" must be the path of the project's hook executable (absolute, "
                               "or relative to the project file's directory)")
        hook_path = resolved(hook_path)
        if not os.path.isfile(hook_path) or not os.access(hook_path, os.X_OK):
            raise ProjectError(f"{where}: the hook {hook_path} is not an executable file")
        from . import hook as hook_lib
        timeouts = data.get("hook_timeouts") or {}
        if not isinstance(timeouts, dict) or any(
                command not in hook_lib.COMMANDS or isinstance(seconds, bool)
                or not isinstance(seconds, (int, float)) or not 0 < seconds <= 86400
                for command, seconds in timeouts.items()):
            raise ProjectError(f"{where}: hook_timeouts must map hook commands to seconds (0 to 86400)")
        # The state folder (state), or for one release the old JSONL export's path (export), whose folder it is.
        for key in ("state", "export"):
            value = data.get(key)
            if value is not None and (not isinstance(value, str) or not value):
                raise ProjectError(f"{where}: {key} must be a path")
        if not data.get("state") and not data.get("export"):
            raise ProjectError(f"{where} has no state folder (\"state\": the folder the train's state lives in)")
        self.state = resolved(data["state"]) if data.get("state") else None
        self.export = resolved(data["export"]) if data.get("export") else None
        self.store = data.get("store")
        if self.store is not None and (not isinstance(self.store, str) or not self.store):
            raise ProjectError(f"{where}: store must be a path")
        self.store = resolved(self.store) if self.store else None
        self.page_mount = data.get("page_mount") or f"/train/{name}"
        if not isinstance(self.page_mount, str) or not self.page_mount.startswith("/"):
            raise ProjectError(f"{where}: page_mount must be a path starting with /")
        maestro_bin = data.get("maestro_bin")
        if maestro_bin is not None and (not isinstance(maestro_bin, str) or not maestro_bin.strip()
                                        or any(ord(c) < 32 for c in maestro_bin)):
            raise ProjectError(f"{where}: maestro_bin must be the path of the maestro executable")
        # The sender's maestro (sender.notify). Not required to exist here: without it the sender
        # sends nothing and the owner API's problems say why.
        self.maestro_bin = resolved(maestro_bin or DEFAULT_MAESTRO_BIN)
        page_owner = data.get("owner")
        if page_owner is not None and (not isinstance(page_owner, str) or not page_owner.strip()
                                       or any(ord(c) < 32 for c in page_owner)):
            raise ProjectError(f"{where}: owner must be the owner's Tailscale login")
        # Who may use the owner API. Not the GitHub owner of the repos: that's the hook's
        # github_owner (self.owner).
        self.page_owner = page_owner
        hosts = data.get("hosts", [])
        if not isinstance(hosts, list) or not all(isinstance(host, str) and host.strip() for host in hosts):
            raise ProjectError(f"{where}: hosts must be a list of host names")
        public_port = data.get("public_port")
        if public_port is not None and (isinstance(public_port, bool) or not isinstance(public_port, int)
                                        or not 1 <= public_port <= 65535):
            raise ProjectError(f"{where}: public_port must be a port number, 1 to 65535")
        # The Maestro page's address, when train controller's --host and --public-port leave it out (serve.page_address):
        # kept here, per project, so install-agent --all writes each project's own (#441).
        self.hosts = tuple(hosts)
        self.public_port = public_port
        roots = data.get("agent_roots")
        if roots is not None and (not isinstance(roots, list) or not all(isinstance(root, str) for root in roots)):
            raise ProjectError(f"{where}: agent_roots must be a list of paths")
        # Printed by `train project show`, where a worker finds its project's worktree folder (#691).
        self.agent_roots = tuple(agent_roots(name, data))
        launch_cwd = data.get("launch_cwd")
        if launch_cwd is not None and not (isinstance(launch_cwd, str) and launch_cwd.startswith(("/", "~"))):
            # Maestro's (windows-plan.md step 5): where its launches start. Only the shape is release/'s.
            raise ProjectError(f"{where}: launch_cwd must be an absolute or ~ path")
        problem = maestro_state.setting_problem(data.get("maestro_state"))
        if problem:  # Maestro's (#1576): where its history is. Only the shape is release/'s
            raise ProjectError(f"{where}: {problem}")
        notices = data.get("owner_notices", [])
        if not isinstance(notices, list) or any(notice not in OWNER_NOTICES for notice in notices):
            raise ProjectError(f"{where}: owner_notices must be a list of {', '.join(OWNER_NOTICES)}")
        # The item events (merge.owner_notice) that also put a line in the owner's outbox.
        self.owner_notices = tuple(notices)
        join_wait = data.get("join_wait_minutes", DEFAULT_JOIN_WAIT_MINUTES)
        if join_wait_problem(join_wait):
            raise ProjectError(f"{where}: {join_wait_problem(join_wait)}")
        # The wait a new train stores on its first start (merge.py), which deploy.py's join wait reads back (#1333).
        self.join_wait_minutes = join_wait
        trakker = data.get("trakker", True)
        if not isinstance(trakker, bool):
            raise ProjectError(f"{where}: trakker must be true or false")
        # DeployRun.fail: with a Trakker, a failed deploy tells the owner only, and Trakker names one investigator (#217).
        self.trakker = trakker
        if not isinstance(data.get("github_updates", False), bool):
            # Maestro's (#1636): its forwarder reads the owner's GitHub notifications. Only the shape is release/'s.
            raise ProjectError(f"{where}: github_updates must be true or false")
        session = data.get("trakker_session")
        if session is not None and not (isinstance(session, dict) and set(session) == {"model", "effort"} and all(
                isinstance(value, str) and TRAKKER_SESSION_VALUE.fullmatch(value) for value in session.values())):
            # Maestro's (#1476): the page's model and effort for Trakker. Only the shape is release/'s.
            raise ProjectError(f'{where}: trakker_session must be {{"model": MODEL, "effort": EFFORT}}')
        shown = data.get("trakker_name")
        if shown is not None and not (isinstance(shown, str) and shown.strip() and len(shown) <= 24 and shown.isprintable()):
            # Maestro's (#936). Only the shape is release/'s.
            raise ProjectError(f"{where}: trakker_name must be a name of 1 to 24 characters")
        problem = notify_sources_problem(data.get("notify_sources", {}))
        if problem:
            raise ProjectError(f"{where}: {problem}")
        services = data.get("services", [])
        if not isinstance(services, list) or not all(isinstance(entry, dict) for entry in services):
            # Maestro's (#231): it checks each entry whole. Only the shape is release/'s, so a file with services runs.
            raise ProjectError(f"{where}: services must be a list of objects")
        checks = data.get("wait_checks")
        if checks is not None and not (isinstance(checks, list) and checks and all(
                isinstance(part, str) and part for part in checks)):
            # Maestro's (#471): the command its check waits run. Only the shape is release/'s.
            raise ProjectError(f"{where}: wait_checks must be a command: a list of non-empty strings")
        workstream_docs = data.get("workstream_docs")
        problem = workstream_docs_problem(workstream_docs)
        if problem:
            raise ProjectError(f"{where}: {problem}")
        self.file_repos, file_owner = file_repos(data, where)
        self.hook_path = hook_path
        self.runner = hook_lib.HookRunner(hook_path, name, timeouts, deadline)
        try:
            config = self.runner.call("config")
        except HookRefused as error:
            raise ProjectError(f"{where}: {error}")
        problem = config_problem(config)
        if problem:
            raise ProjectError(f"{where}: the project's hook refused at config: {problem}")
        self.hook_config = config  # as the hook answered
        # The repos that moved off the train (#1591, common.moved): {repo: its release setting}.
        self.release = {key: repo["release"] for key, repo in (self.file_repos or {}).items() if "release" in repo}
        if self.file_repos is not None:
            config = with_file_repos(config, self.file_repos, file_owner)
        pre_merge = data.get("pre_merge", {})
        problem = pre_merge_problem(pre_merge, config)
        if problem:
            raise ProjectError(f"{where}: {problem}")
        # Each repo's check before a merge (#981, train_lib.premerge).
        self.pre_merge = {repo: {"argv": list(spec["argv"]), "timeout": spec["timeout"]}
                          for repo, spec in pre_merge.items()}
        self.config = config
        self.hook = hook_lib.ProjectHook(self.runner, config)
        self.repos = tuple(config["repos"])
        self.workstream_docs = os.path.normpath(os.path.expanduser(workstream_docs)) if workstream_docs is not None else None
        self.repo_names = {key: repo["github"] for key, repo in config["repos"].items()}
        self.service_repos = tuple(key for key, repo in config["repos"].items() if repo["deploys"])
        self.merge_only_repos = tuple(key for key in self.repos if key not in self.service_repos)
        self.owner = config["github_owner"]
        self.author = config["github_author"]
        self.deploy_order = tuple(config["deploy_order"])

    def repo_problems(self):
        """Why no merge, pin or deploy may start, one line each (#1576): the project file's repos and the hook's, asked
        now, disagree, the file has none, or it's changed since this process read them."""
        if self.path is None:
            return []
        try:
            repos, owner = file_repos(read_project_file(self.path), self.path)
        except ProjectError as error:
            return [str(error)]
        if repos != self.file_repos or (repos is not None and owner != self.owner):
            return [f"the repos in {self.path} changed after this process read them: restart the project's release "
                    "controller to use them"]
        if repos is None:
            return [no_repos_words(self.name, self.path)]
        try:
            return repo_differences(repos, owner, self.runner.call("config"))
        except HookRefused as error:
            return [str(error)]

    def state_path(self):
        """The state folder: state, else the folder of the export a project file from before #255 names."""
        return self.state or os.path.dirname(self.export)

    def store_path(self):
        return os.path.expanduser(self.store) if self.store else None


# The projects this process has loaded, by project file: one hook config a process, however
# many callers load it (the PR-create hook, then bin/train it loads to write the note).
_LOADED = {}


def load(deadline=None):
    """The project this process runs, from the environment or else its cwd (cwd_project), loaded
    once a process. deadline (a time.monotonic()) bounds every hook call it makes, config's
    included: for a caller with a budget of its own. Raises ProjectError."""
    path, name = project_file(), project_name()
    if path is None:
        name, why = cwd_project()
        if why:
            raise ProjectError(f"no project: {why}. {INIT_HINT}")
        path = project_file(name)
    return load_file(path, name, deadline)


def project_file_signature(path):
    """Content/mtime signature for project.json (and its local hook file, if any), or None if unreadable.

    Used by load_file() and Maestro's warm page cache so editing project.json or its hook invalidates cached
    Project/repo metadata in long-lived processes."""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    hook_sig = None
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
        hook = raw.get("hook") if isinstance(raw, dict) else None
        if isinstance(hook, str) and hook:
            hpath = resolve_path(hook, path)
            hst = os.stat(hpath)
            hook_sig = (os.path.realpath(hpath), hst.st_mtime_ns, hst.st_size)
    except (OSError, ValueError):
        pass
    return (os.path.realpath(path), st.st_mtime_ns, st.st_size, hook_sig)


def current_join_wait(project):
    """Read just the setting a fresh train captures. All other project config stays as loaded."""
    if project.path is None:
        return project.join_wait_minutes
    data = read_project_file(project.path)
    minutes = data.get("join_wait_minutes", DEFAULT_JOIN_WAIT_MINUTES)
    if problem := join_wait_problem(minutes):
        raise ProjectError(f"{project.path}: {problem}")
    return minutes


def load_file(path, name, deadline=None):
    """Load a specific project without selecting it for the process."""
    key = (os.path.abspath(path), name)
    sig = project_file_signature(path)
    cached = _LOADED.get(key)
    if cached is not None:
        cached_sig, proj = cached
        if sig is not None and cached_sig == sig:
            return proj
    data = read_project_file(path)
    name = data.get("name") or name
    if not isinstance(name, str) or not re.fullmatch(PROJECT_NAME, name):
        raise ProjectError(f"{path}: the project needs a name ({PROJECT_NAME})")
    proj = Project(name, data, path, deadline)
    _LOADED[key] = (sig, proj)
    return proj


def home_form(path):
    """An absolute path as a project file spells it: under the home folder, with ~."""
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def hook_repos(config, release=()):
    """The `repos` block a hook's config amounts to, for the project file, with release (Project.release), which the hook
    doesn't know. Raises ProjectError for a repo whose checkout the hook doesn't name."""
    missing = [key for key in config["repos"] if key not in config["repo_roots"]]
    if missing:
        raise ProjectError(f"the hook names no checkout (repo_roots) for {', '.join(missing)}: write repos by hand, as in "
                           f"{REPO_SHAPE}")
    return {key: {"github": f"{config['github_owner']}/{repo['github']}",
                  "checkout": home_form(os.path.normpath(os.path.expanduser(config["repo_roots"][key]))),
                  "deploys": repo["deploys"], **({"release": release[key]} if key in release else {})}
            for key, repo in config["repos"].items()}


def write_repos(path, block):
    """Put block in the project file as its repos. Returns the backup's path."""
    return write_fields(path, {"repos": block}, "repos")


def write_fields(path, fields, label):
    """Put fields in the project file, beside its hook, with everything else as it was. Returns the backup's path, which
    label names. The file is replaced whole, with its own mode."""
    path = os.path.realpath(path)
    with open(path, "rb") as handle:
        before = handle.read()
    data = json.loads(before)
    after = {}
    for key, value in data.items():
        if key not in fields:
            after[key] = value
        if key == "hook":
            after.update(fields)
    after.update(fields)
    mode = stat.S_IMODE(os.stat(path).st_mode)
    backup = f"{path}.before-{label}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    scratch = f"{path}.tmp-{os.getpid()}"
    for name, content in ((backup, before),
                          (scratch, (json.dumps(after, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))):
        with os.fdopen(os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode), "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(scratch, path)
    return backup


def issue_repos_main(argv):
    """`train project issue-repos`: the GitHub repos of every project on this machine, one OWNER/NAME a line, from the
    project files alone (#1576). A project whose file lists none, or can't be read, is named on stderr and left out."""
    argparse.ArgumentParser(prog="train project issue-repos", description="the GitHub repos of every project on this "
                            "machine, from their project.json files alone").parse_args(argv)
    try:
        names = sorted(name for name in os.listdir(projects_dir()) if re.fullmatch(PROJECT_NAME, name))
    except OSError:
        names = []
    found = {}
    for name in names:
        path = project_file_for(name)
        if not os.path.lexists(path):
            continue
        try:
            repos, owner = file_repos(read_project_file(path), path)
        except ProjectError as error:
            print(f"left out {name}: {error}", file=sys.stderr)
            continue
        if repos is None:
            print(f"left out {name}: its project.json lists no repos (`TRAIN_PROJECT={name} train project repos` prints "
                  "them)", file=sys.stderr)
            continue
        for repo in repos.values():
            slug = f"{owner}/{repo['github']}"
            found.setdefault(slug.lower(), slug)
    for slug in sorted(found.values(), key=str.lower):
        print(slug)
    return 0


def sample_project_file(name, hook, repos=None):
    """The project.json `train project init` writes: every field spelled out, so the file says
    what it configures (repos too, when it's given any). The state lives under the project's own directory until edited."""
    base = f"~/.maestro/projects/{name}"
    return {"name": name, "hook": hook, **({"repos": repos} if repos else {}), "owner": None, "store": f"{base}/train.db",
            "state": base, "page_mount": f"/train/{name}",
            "maestro_bin": DEFAULT_MAESTRO_BIN}


def init_main(argv):
    """`train project init --name N --hook PATH [--to PATH|-]`: write a project.json and create the
    project's empty store (the train's one record), refusing to replace either. It runs with no
    project loaded: it's how a project comes to exist. --to - prints the file and creates nothing."""
    parser = argparse.ArgumentParser(prog="train project init",
                                     description="write a project.json that names the project's hook")
    parser.add_argument("--name", required=True, help="the project")
    parser.add_argument("--hook", required=True, help="the absolute path of the project's hook executable")
    parser.add_argument("--repo", nargs=3, action="append", default=[], metavar=("KEY", "OWNER/NAME", "CHECKOUT"),
                        help="one of its repos: the key its PRs are named with (KEY#12), its GitHub name and its main "
                             "checkout. Give it once per repo")
    parser.add_argument("--deploys", action="append", default=[], metavar="KEY",
                        help="a --repo whose merge is followed by a deploy (default: it only merges)")
    parser.add_argument("--to", metavar="PATH", default=None,
                        help="where to write it (default ~/.maestro/projects/NAME/project.json); - prints it")
    args = parser.parse_args(argv)
    if not re.fullmatch(PROJECT_NAME, args.name):
        print(f"train project init: the name must match {PROJECT_NAME}", file=sys.stderr)
        return 2
    if not os.path.isabs(os.path.expanduser(args.hook)):
        print("train project init: --hook must be an absolute path", file=sys.stderr)
        return 2
    keys = [key for key, _github, _checkout in args.repo]
    unknown = [key for key in args.deploys if key not in keys]
    if unknown or len(set(keys)) != len(keys):
        print("train project init: " + (f"--deploys {unknown[0]} isn't a --repo" if unknown else "two --repo share a key"),
              file=sys.stderr)
        return 2
    repos = {key: {"github": github, "checkout": checkout, "deploys": key in args.deploys}
             for key, github, checkout in args.repo}
    try:
        file_repos({"repos": repos or None}, "--repo")
    except ProjectError as error:
        print(f"train project init: {error}", file=sys.stderr)
        return 2
    sample = sample_project_file(args.name, args.hook, repos)
    text = json.dumps(sample, indent=2, ensure_ascii=False) + "\n"
    if args.to == "-":
        sys.stdout.write(text)
        return 0
    path = args.to or os.path.join(projects_dir(), args.name, "project.json")
    store = resolve_path(sample["store"], path)
    if os.path.lexists(store):
        print(f"train project init: a store is already at {store}; nothing was written", file=sys.stderr)
        return 2
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        print(f"train project init: {path} exists; nothing was written", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"train project init: {error}", file=sys.stderr)
        return 2
    from .store import Store, StoreError  # here: store reads nothing of a project, and none is loaded yet
    try:
        # Owner-only, as the import made it: the store holds production-write commands and their sealed files.
        os.makedirs(os.path.dirname(os.path.abspath(store)), exist_ok=True)
        os.close(os.open(store, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        Store(store).close()
    except (StoreError, OSError) as error:
        print(f"train project init: wrote {path}, but the store {store} couldn't be created: {error}", file=sys.stderr)
        return 2
    print(path)
    return 0
