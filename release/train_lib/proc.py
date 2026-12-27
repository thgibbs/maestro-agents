"""The one door every child process goes through.

Every `train` module starts processes with run or popen here, never subprocess directly. That
gives the controller's dry run (`train controller --dry-run`) one choke point: with
set_dry_run on, anything that isn't a read is refused before it starts, by what it runs, not by
what its caller says it is. Allowed reads are gh's read commands, git's read commands, ps and
lsof, and the project's hook (allow_read), which is a read-only helper by contract
(docs/hook-contract.md): the dry run still asks it. So is a repo's release command asked for its `status` (allow_call),
and nothing else of it. Everything else is refused: the steps the
hook plans (a merge, a pin's steps, a deploy), the deploy launcher, rex, maestro, claude, az,
sqlcmd, any gh or git write. The refusal is an OSError, so a caller that already treats a process that
couldn't start as a failure carries on.

Without the dry run every call goes through unchanged.
"""

import os
import subprocess


class ExternalRefused(OSError):
    """The dry run refused to start this process."""


DRY_RUN = False
REFUSED = []  # argv of every refused call, for the dry run's report

GH_READ_COMMANDS = {("pr", "view"), ("pr", "list"), ("pr", "checks"), ("pr", "diff"), ("run", "view"),
                    ("run", "list"), ("issue", "list"), ("issue", "view"), ("auth", "status")}
GH_BODY_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")
GIT_READ_COMMANDS = {"rev-parse", "status", "ls-remote", "merge-base", "log", "show", "diff", "cat-file",
                     "rev-list", "for-each-ref", "symbolic-ref", "describe", "branch"}
GIT_VALUE_OPTIONS = ("-C", "-c", "--git-dir", "--work-tree")
READ_TOOLS = ("ps", "lsof")
# Executables that only read by contract, by real path: the project's hook (hook.HookRunner).
READ_PATHS = set()
# Whole command lines that only read: a release command's `status` (repo_release.RepoRelease).
READ_CALLS = set()


def allow_read(path):
    """Count path's executable as a read, so the dry run still runs it. Only for the project's
    hook, which the contract keeps to reads."""
    READ_PATHS.add(os.path.realpath(path))


def allow_call(argv):
    """Count exactly this command line as a read. Never its program alone: the same program with other words may act."""
    READ_CALLS.add(tuple(str(word) for word in argv))


def set_dry_run(on):
    global DRY_RUN
    DRY_RUN = bool(on)
    REFUSED.clear()


def gh_is_read(args):
    """A gh call that only reads: a read subcommand, or `gh api` that is a GET. `gh api` with
    a body field is a POST unless it says GET, except a GraphQL query (never a mutation)."""
    if len(args) >= 2 and (args[0], args[1]) in GH_READ_COMMANDS:
        return True
    if not args or args[0] != "api":
        return False
    method = None
    for index, word in enumerate(args):
        if word in ("-X", "--method") and index + 1 < len(args):
            method = args[index + 1].upper()
        elif word.startswith("--method="):
            method = word.split("=", 1)[1].upper()
    if method not in (None, "GET"):
        return False
    if len(args) > 1 and args[1] == "graphql":
        return not any("mutation" in word for word in args[2:])
    return method == "GET" or not any(word in GH_BODY_FLAGS or word.startswith(("--field=", "--raw-field="))
                                      for word in args)


def git_is_read(args):
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in GIT_VALUE_OPTIONS else 1
    if index >= len(args):
        return False
    command = args[index]
    if command == "branch":  # listing only
        return all(word in ("--show-current", "--list", "-a", "-r") for word in args[index + 1:])
    return command in GIT_READ_COMMANDS


def is_read(argv):
    if not argv:
        return False
    if tuple(str(word) for word in argv) in READ_CALLS:
        return True
    from .github import gh_binary  # github starts its processes here too
    program = str(argv[0])
    name = os.path.basename(program)
    if program == gh_binary() or name == "gh":
        return gh_is_read([str(word) for word in argv[1:]])
    if name == "git":
        return git_is_read([str(word) for word in argv[1:]])
    if READ_PATHS and os.path.realpath(program) in READ_PATHS:
        return True
    return name in READ_TOOLS


def check(argv):
    if DRY_RUN and not is_read(list(argv)):
        REFUSED.append([str(word) for word in argv])
        raise ExternalRefused(f"the dry run starts no {os.path.basename(str(argv[0]))}")


def run(argv, **kwargs):
    check(argv)
    return subprocess.run(argv, **kwargs)


def popen(argv, **kwargs):
    check(argv)
    return subprocess.Popen(argv, **kwargs)
