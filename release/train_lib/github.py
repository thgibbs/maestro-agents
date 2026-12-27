"""The GitHub client and the GraphQL queries facts and the failure reads share."""

import json
import os
import re
import subprocess
import time

from . import proc
from .common import GH_AUTHOR, OWNER, REPO_NAMES, REPOS, RESUMABLE_REPOS, SERVICE_REPOS


GH_TIMEOUT = 90


# Deployment status handling copied from the coordinator's
# resolve_production_deployment. Other, unlisted states count as moving, so
# an unexpected one reads "deploying", never a false "deployed"; DESTROYED is
# terminal and skipped.
SKIPPED_DEPLOY_STATES = ("inactive", "failure", "error", "destroyed")
MERGE_PR = re.compile(r"Merge pull request #([1-9][0-9]{0,8}) from ")
SQUASH_PR = re.compile(r"\(#([1-9][0-9]{0,8})\)\s*$")
NO_VERIFY = re.compile(r"--no-verify")

# In the same request facts already makes, for release_details' issue links.
CLOSING_ISSUE_FIELDS = "closingIssuesReferences(first: 5) { nodes { number url repository { nameWithOwner } } }"
# headRepositoryOwner: a fork's branch is never a worktree here (#979's adoption of untracked PRs).
OPEN_PR_FIELDS = ("number title url baseRefName headRefName headRefOid headRepositoryOwner { login } isDraft reviewDecision "
                  f"mergeable updatedAt body repository {{ name owner {{ login }} }} {CLOSING_ISSUE_FIELDS}")
# statusCheckRollup: the head's checks, for ship when ready (#130); null when the PR has none.
LEDGER_PR_FIELDS = ("number title url state mergedAt mergeCommit { oid } baseRefName headRefName "
                    f"headRefOid isDraft reviewDecision mergeable statusCheckRollup {{ state }} author {{ login }} "
                    f"{CLOSING_ISSUE_FIELDS} "
                    # #1482: which open PRs its branch contains, and the files it changes. facts reads the rest of a longer one.
                    # last, not first: the failure reads' files(first: 100) is how their tests tell the two requests apart.
                    "commits(last: 100) { totalCount nodes { commit { oid } } } files(last: 100) { totalCount nodes { path } }")
AUTHOR_PR_FIELDS = "number title url author { login }"
DEPLOYMENTS_QUERY = (
    'deployments(first: 100, environments: ["production"], '
    "orderBy: {field: CREATED_AT, direction: DESC}) "
    "{ nodes { databaseId commitOid createdAt latestStatus { state description } "
    "statuses(first: 5) { nodes { state createdAt } } } }"
)
# Mismatch rule: the ledger states consistent with each GitHub status.
CONSISTENT_STATES = {
    "open": ("building", "pr-open", "ready", "blocked"),
    "merged-undeployed": ("merged",),
    "deployed": ("deployed",),
    "merged": ("merged", "deployed"),
    "closed-unmerged": ("dropped",),
}


def gh_binary():
    return os.environ.get("TRAIN_GH") or "gh"


class GitHub:
    """Runs gh, counts every call, and collects errors instead of raising.

    Each error carries a scope, which build_facts uses to decide whether it
    touches the train: None (global), ("repo", r), ("item", key),
    ("search",) or ("authors",).
    """

    def __init__(self, timeout=None):
        self.calls = 0
        self.errors = []
        self.scopes = []
        self.timeout = timeout  # seconds for each gh run; None is GH_TIMEOUT

    def add(self, text, scope=None):
        self.errors.append(text)
        self.scopes.append(scope)

    def run(self, args, label, scope):
        """Returns (parsed JSON or None, exit code, first stderr line)."""
        self.calls += 1
        try:
            result = proc.run([gh_binary(), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=self.timeout or GH_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as error:
            self.add(f"{label}: {error}", scope)
            return None, None, ""
        try:
            data = json.loads(result.stdout) if result.stdout.strip() else None
        except ValueError:
            data = None
        detail = (result.stderr.strip().splitlines() or ["no output"])[0]
        return data, result.returncode, detail

    def graphql(self, query, label, scope=None, narrow=True):
        data, code, detail = self.run(["api", "graphql", "-f", f"query={query}"], label, scope)
        if code is None:
            return {}
        if not isinstance(data, dict):
            self.add(f"{label}: gh exited {code}: {detail}" if code
                     else f"{label}: gh printed no JSON object", scope)
            return {}
        errors = data.get("errors")
        if isinstance(errors, list) and errors:
            # gh exits non-zero for a response with an errors array (a ledger
            # PR number that does not exist), but data is still partly filled.
            for error in errors:
                message = error.get("message") if isinstance(error, dict) else error
                self.add(f"{label}: {message}",
                         graphql_error_scope(error, scope) if narrow else scope)
        elif code != 0:
            self.add(f"{label}: gh exited {code}: {data.get('message') or detail}", scope)
        if not isinstance(data.get("data"), dict):
            if code == 0 and not errors:
                self.add(f"{label}: response carried no data", scope)
            return {}
        return data["data"]

    def text(self, args, label, scope=None):
        """Run gh for plain text (a job log). Returns (text or None, error or None).
        A failure is returned, not added to errors: the caller decides."""
        self.calls += 1
        try:
            result = proc.run([gh_binary(), *args], capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=self.timeout or GH_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as error:
            return None, f"{label}: {error}"
        if result.returncode != 0:
            detail = (result.stderr.strip().splitlines() or ["no output"])[0]
            return None, detail
        return result.stdout, None

    def rest_list(self, path, label, scope=None):
        """A REST read whose body is a JSON list (a PR's files), or None."""
        data, code, detail = self.run(["api", path], label, scope)
        if code is None:
            return None
        if code != 0 or not isinstance(data, list):
            self.add(f"{label}: gh exited {code}: {detail}" if code else f"{label}: response was not a list", scope)
            return None
        return data

    def rest(self, path, label, scope=None):
        data, code, detail = self.run(["api", path], label, scope)
        if code is None:
            return None
        if code != 0:
            message = data.get("message") if isinstance(data, dict) else None
            self.add(f"{label}: gh exited {code}: {message or detail}", scope)
            return None
        if not isinstance(data, dict):
            self.add(f"{label}: response was not a JSON object", scope)
            return None
        return data


PR_CHECK_TIMEOUT = 10


def issue_problem(item, timeout=PR_CHECK_TIMEOUT):
    """(problem, unread) for a <repo>#<n> item: problem refuses a number GitHub reads as an issue's (#855), and unread
    says why GitHub couldn't be asked, when the item is taken as it is. One call; a bare item makes none. GitHub's
    issues endpoint answers for both, and only a PR's answer has pull_request."""
    repo, _, number = item.partition("#")
    if not number or repo not in REPO_NAMES:
        return None, None
    gh = GitHub(timeout=timeout)
    # github.com, as the PR hook's URLs are, whatever GH_HOST says.
    data, code, detail = gh.run(["api", "--hostname", "github.com", f"repos/{OWNER}/{REPO_NAMES[repo]}/issues/{number}"],
                                item, None)
    if code is None:
        return None, "; ".join(gh.errors)
    if code != 0 or not isinstance(data, dict) or not isinstance(data.get("number"), int):
        return None, f"gh exited {code}: {detail}" if code else "GitHub's answer wasn't an issue or a pull request"
    if not data.get("pull_request"):  # its number may be another: an issue moved to another repo redirects
        return (f"{item} is an issue, not a pull request, so it can't be a train item. Note the PR's own number, as "
                f"{repo}#<number>. Before the PR exists: if {item} is on the board, drop {item} first (a drop takes in the "
                "names in flight at its worktree), then use a name not used before, such as the new worktree's, and "
                "note the PR once it's open"), None
    return None, None


def note_problem(item, after):
    """(problem, unread) for a note's item and its --after entries (#855): the first one that's an issue, and each
    (item, why) taken as a PR because GitHub couldn't be asked. They share PR_CHECK_TIMEOUT."""
    deadline = time.monotonic() + PR_CHECK_TIMEOUT
    unread = []
    for name in dict.fromkeys([item, *after]):
        spare = deadline - time.monotonic()
        problem, why = issue_problem(name, timeout=spare) if spare > 0 else (None, "no time left to ask GitHub")
        if problem and name != item:
            problem = (f"--after {name}: {name} is an issue, not a pull request. Give the PR's own number, as "
                       f"{name.partition('#')[0]}#<number>, or leave it out until that PR is open")
        if problem:
            return problem, unread
        if why and "#" in name:
            unread.append((name, why))
    return None, unread


def graphql_error_scope(error, default):
    """Narrow a GraphQL error to the repo or PR alias its path names."""
    path = error.get("path") if isinstance(error, dict) else None
    if not isinstance(path, list) or not path or not isinstance(path[0], str):
        return default
    if path[0] == "mine":
        return ("search",)
    if path[0].startswith("repo_") and path[0][5:] in REPOS:
        repo = path[0][5:]
        alias = path[1] if len(path) > 1 and isinstance(path[1], str) else ""
        if alias.startswith("pr") and alias[2:].isdigit():
            return ("item", f"{repo}#{alias[2:]}")
        return ("repo", repo)
    return default


def search_query(cursor):
    """The next page of main_query's open PR search."""
    repo_filter = " ".join(f"repo:{OWNER}/{REPO_NAMES[repo]}" for repo in REPOS)
    return (f'query {{ mine: search(query: "is:pr is:open author:{GH_AUTHOR} {repo_filter}", type: ISSUE, first: 100, '
            f"after: {json.dumps(cursor)}) {{ issueCount pageInfo {{ endCursor }} nodes {{ ... on PullRequest "
            f"{{ {OPEN_PR_FIELDS} }} }} }} }}")


def main_query(numbers_by_repo):
    repo_filter = " ".join(f"repo:{OWNER}/{REPO_NAMES[repo]}" for repo in REPOS)
    parts = [
        f'mine: search(query: "is:pr is:open author:{GH_AUTHOR} {repo_filter}", type: ISSUE, '
        f"first: 100) {{ issueCount pageInfo {{ endCursor }} nodes {{ ... on PullRequest {{ {OPEN_PR_FIELDS} }} }} }}"
    ]
    for repo in REPOS:
        # Every repo's main (#716: a conflict skip's worker notice names the main it conflicts with); a service's
        # deployments too.
        fields = ['main: ref(qualifiedName: "refs/heads/main") { target { oid } }']
        if repo in SERVICE_REPOS:
            fields.append(DEPLOYMENTS_QUERY)
        for number in sorted(numbers_by_repo.get(repo, ())):
            fields.append(f"pr{number}: pullRequest(number: {number}) {{ {LEDGER_PR_FIELDS} }}")
        parts.append(f'repo_{repo}: repository(owner: "{OWNER}", name: "{REPO_NAMES[repo]}") '
                     f'{{ {" ".join(fields)} }}')
    return "query { " + " ".join(parts) + " }"


def author_query(numbers_by_repo, pr_fields=AUTHOR_PR_FIELDS):
    parts = []
    for repo in REPOS:
        numbers = sorted(numbers_by_repo.get(repo, ()))
        if numbers:
            fields = " ".join(f"pr{n}: pullRequest(number: {n}) {{ {pr_fields} }}"
                              for n in numbers)
            parts.append(f'repo_{repo}: repository(owner: "{OWNER}", name: "{REPO_NAMES[repo]}") '
                         f"{{ {fields} }}")
    return "query { " + " ".join(parts) + " }"


def resolve_production(nodes):
    """The production SHA from deployments, newest first. Never raises.

    The newest success is production. Newer inactive/failure/error records
    are skipped. A newer record still moving means a deploy is running now;
    moving lists each such record, newest first, as {"sha", "state"}, state
    "none" for a record with no status yet (#837), and newer every record
    newer than production, skipped ones too, the same way.
    """
    result = {"prod_sha": None, "deployment_id": None, "deployed_at": None,
              "deploying": False, "deploying_sha": None, "moving": [], "newer": []}
    for node in nodes if isinstance(nodes, list) else []:
        if not isinstance(node, dict):
            continue
        status = node.get("latestStatus")
        state = status.get("state") if isinstance(status, dict) else None
        state = state.lower() if isinstance(state, str) else None
        if state != "success":
            result["newer"].append({"sha": node.get("commitOid"), "state": state or "none"})
        if state == "success":
            result.update(prod_sha=node.get("commitOid"), deployment_id=node.get("databaseId"),
                          deployed_at=node.get("createdAt"))
            break
        if state in SKIPPED_DEPLOY_STATES:
            continue
        if not result["deploying"]:
            result.update(deploying=True, deploying_sha=node.get("commitOid"))
        result["moving"].append({"sha": node.get("commitOid"), "state": state or "none"})
    return result


def resumable_record(prod, repo, sha):
    """Is everything production's Deployments show still moving a record of sha with no status, in a repo whose deploy
    finishes it (#837)? A deploy that stopped between its two writes left it; deploying sha resumes it, so it holds
    neither that deploy's request nor its pin. Any other moving record, or any with a status, still does. It must be
    the newest record of sha, failed ones too: that's the one deploy-live finishes (#837 review round 3)."""
    moving = prod.get("moving") or []
    of_sha = [record for record in prod.get("newer") or [] if record["sha"] == sha]
    return (bool(sha) and repo in RESUMABLE_REPOS and bool(moving)
            and all(record["sha"] == sha and record["state"] == "none" for record in moving)
            and of_sha[0]["state"] == "none")


def summarize_compare(data, main_sha):
    """ahead_by, commits and the merged PRs of a compare response.

    When main's head is in the list, only first-parent (mainline) commits are
    classified, so a PR's own branch commits are not counted. A mainline
    commit is PR N when its first line is "Merge pull request #N from ..." or
    ends in "(#N)" (a squash merge); any other mainline commit is
    unattributed. Without main's head, only "Merge pull request #N" commits
    in the list count (message-only), because a branch commit can end in
    "(#N)" too.
    """
    commits = []
    for entry in data.get("commits") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("sha"), str):
            continue
        detail = entry.get("commit") if isinstance(entry.get("commit"), dict) else {}
        message = detail.get("message") if isinstance(detail.get("message"), str) else ""
        author = entry.get("author") if isinstance(entry.get("author"), dict) else {}
        fallback = detail.get("author") if isinstance(detail.get("author"), dict) else {}
        parents = [p.get("sha") for p in entry.get("parents") or [] if isinstance(p, dict)]
        commits.append({
            "sha": entry["sha"],
            "author": author.get("login") or fallback.get("name"),
            "message": (message.splitlines() or [""])[0],
            "parents": parents,
        })
    ahead = data.get("ahead_by") if isinstance(data.get("ahead_by"), int) else None
    by_sha = {c["sha"]: c for c in commits}
    mainline = None
    if main_sha in by_sha:
        mainline, sha, seen = [], main_sha, set()
        while sha in by_sha and sha not in seen:
            seen.add(sha)
            mainline.append(by_sha[sha])
            parents = by_sha[sha]["parents"]
            sha = parents[0] if parents else None
        mainline.reverse()
    prs, unattributed = [], []
    for commit in mainline if mainline is not None else commits:
        match = MERGE_PR.match(commit["message"])
        if not match and mainline is not None:
            match = SQUASH_PR.search(commit["message"])
        if match:
            prs.append({"number": int(match.group(1)), "merge_sha": commit["sha"],
                        "merged_by": commit["author"]})
        elif mainline is not None:
            unattributed.append({k: commit[k] for k in ("sha", "author", "message")})
    return {
        "ahead_by": ahead,
        "behind_by": data.get("behind_by") if isinstance(data.get("behind_by"), int) else None,
        "status": data.get("status") if isinstance(data.get("status"), str) else None,
        "truncated": ahead is None or ahead > len(commits),
        "classification": "first-parent" if mainline is not None else "message-only",
        "commits": [{k: c[k] for k in ("sha", "author", "message")} for c in commits],
        "prs": prs,
        "unattributed": unattributed,
    }
