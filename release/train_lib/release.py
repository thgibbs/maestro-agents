"""A repo's release command, and `train release-check` (#1591). docs/release-command.md is the contract and
release_schema.json its schema; release_examples.json has answers that pass and answers that don't.

ReleaseCommand calls the command the way hook.HookRunner calls a hook: a timeout, a size cap, exit 0 and one JSON
object that matches the schema. Unlike a hook, it acts, so proc never counts it as a read.

`train release-check` reads an answer with the same code, from a saved file or from a real `status` call. The file
form loads no project, so a project's own tests can run it anywhere. repo_release.py is the controller's side.
"""

import argparse
import json
import os
import shlex
import sys

from . import schema
from .errors import BadAnswer, ReleaseRefused, UsageError
from .hook import MAX_REPLY_BYTES, HookRunner

CONTRACT_VERSION = 1
SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "release_schema.json")


def load_schema():
    with open(SCHEMA_PATH, encoding="utf-8") as handle:
        data = json.load(handle)
    if data.get("contract_version") != CONTRACT_VERSION:
        raise schema.SchemaError(f"{SCHEMA_PATH} is for contract {data.get('contract_version')}, "
                                 f"not {CONTRACT_VERSION}")
    return data


class ReleaseCommand(HookRunner):
    """One repo's release command. argv is the configured words, which status or another command follows. deploys:
    whether the repo ever deploys, which decides what its status must say."""

    schema = load_schema()
    refused = ReleaseRefused

    def __init__(self, argv, project, repo, deploys, deadline=None):
        # Not HookRunner's own __init__: that lets the path run in the controller's dry run, as a read.
        self.argv = [os.path.expanduser(word) for word in argv]
        self.path = self.argv[0] if argv else ""  # read_file has an answer and no command
        self.cwd = os.path.expanduser("~")
        self.project = project
        self.repo = repo
        self.deploys = deploys
        self.timeouts = {}
        self.deadline = deadline
        self.calls = 0

    def envelope(self, command, dry_run):
        return {"contract_version": self.schema["contract_version"], "command": command, "project": self.project,
                "repo": self.repo}

    def reply_schema(self, command):
        spec = self.schema["commands"][command]
        return spec["reply_never_deploys"] if command == "status" and not self.deploys else spec["reply"]

    def read_reply(self, command, stdout):
        try:
            reply = super().read_reply(command, stdout)
        except ReleaseRefused as error:
            raise BadAnswer(command, error.why)
        if command == "status":  # the one rule a schema can't state
            seen = set()
            for entry in reply["prs"]:
                if entry["pr"] in seen:
                    raise BadAnswer(command, f"its reply breaks the contract: reply.prs has #{entry['pr']} twice")
                seen.add(entry["pr"])
        return reply


def read_file(path, deploys):
    """The status answer saved in path, checked as a real one is. Raises ReleaseRefused, or OSError."""
    with open(path, "rb") as handle:
        data = handle.read(MAX_REPLY_BYTES + 1)
    if len(data) > MAX_REPLY_BYTES:
        raise ReleaseRefused("status", f"its reply is over {MAX_REPLY_BYTES} bytes")
    return ReleaseCommand([], None, None, deploys).read_reply("status", data)


def live_problem(repo, live):
    """Why GitHub doesn't vouch for the live commit, or None."""
    from .common import OWNER, REPO_NAMES
    from .github import GitHub
    gh = GitHub()
    path = f"repos/{OWNER}/{REPO_NAMES[repo]}/commits/{live}"
    if gh.rest(path, f"live commit {live[:7]}") is None:
        return "; ".join(gh.errors)
    return None


def summary(reply, deploys):
    """A good answer in one line."""
    count = len(reply["prs"])
    said = [f"{count} PR{'' if count == 1 else 's'}"]
    if deploys:
        deploy, hold = reply["deploy"], reply["hold"]
        said += [f"live {reply['live'][:7]}" if reply["live"] else "live not known",
                 f"latest deploy {deploy['state']}" if deploy else "no deploy",
                 {True: "deploys held", False: "deploys not held", None: "hold not known"}[hold]]
    return ", ".join(said)


def check_repo(repo, command=None):
    """(the repo's status answer, whether it deploys), from a real call of command, or of its release setting's. Raises
    UsageError."""
    from . import common  # loads the project
    if repo not in common.REPO_NAMES:
        raise UsageError(f"{repo} isn't one of {common.PROJECT.name}'s repos: {', '.join(common.REPO_NAMES)}")
    if command is None:
        if not common.moved(repo):
            raise UsageError(f"{repo} has no release setting in project.json: name its command with --argv")
        argv = common.PROJECT.release[repo]["argv"]
    else:
        try:
            argv = shlex.split(command)
        except ValueError as error:
            raise UsageError(f"--argv can't be read: {error}")
        if not argv:
            raise UsageError("--argv is empty")
    deploys = repo not in common.MERGE_ONLY_REPOS
    reply = ReleaseCommand(argv, common.PROJECT.name, repo, deploys).call("status")
    problem = live_problem(repo, reply["live"]) if deploys and reply["live"] else None
    if problem:
        raise ReleaseRefused("status", f"GitHub couldn't confirm its live commit: {problem}")
    return reply, deploys


def check_main(argv):
    """`train release-check`: exit 0 when the answer is one Maestro would take, 1 with why it isn't, 2 on bad use."""
    parser = argparse.ArgumentParser(
        prog="train release-check",
        description="check a release command's status answer as Maestro would. It changes nothing.")
    parser.add_argument("repo", nargs="?", metavar="REPO", help="ask this repo's command for its status")
    parser.add_argument("--argv", metavar="COMMAND", help="the release command to ask, quoted as one word (default: the "
                                                       "repo's release setting)")
    parser.add_argument("--file", metavar="ANSWER.json", help="check a saved answer instead; needs no project")
    parser.add_argument("--never-deploys", action="store_true",
                        help="with --file: the answer is from a repo that only merges")
    args = parser.parse_args(argv)
    if (args.repo is None) == (args.file is None):
        parser.error("give a REPO or --file, not both")
    if args.file is not None and args.argv is not None:
        parser.error("--argv goes with a REPO")
    if args.repo is not None and args.never_deploys:
        parser.error("--never-deploys goes with --file: a REPO's own setting says whether it deploys")
    try:
        if args.file is not None:
            reply, deploys = read_file(args.file, not args.never_deploys), not args.never_deploys
        else:
            reply, deploys = check_repo(args.repo, args.argv)
    except ReleaseRefused as error:
        print(f"train release-check: {error.why}", file=sys.stderr)
        return 1
    except (UsageError, OSError) as error:
        print(f"train release-check: {error}", file=sys.stderr)
        return 2
    print(f"good: {summary(reply, deploys)}")
    return 0
