"""Shared GitHub issue/PR body lookup (`ref-body` and `pr-body`) for CLI and page adapters."""
import json


def github_body_data(sources, ref, *, issue_or_pr=True, allow_not_found=True, timeout=None):
    """Read one issue or PR from GitHub via `gh`. Returns (view_dict, error_str)."""
    noun = "a repo reference" if issue_or_pr else "a PR"
    match = sources.PR_REF.fullmatch(ref) if isinstance(ref, str) else None
    if not match:
        return None, f"{ref!r} isn't {noun}, such as api#1234"
    slug, problem = sources.repo_slug(match.group(1))
    if problem:
        return None, problem
    binary = sources.shutil.which("gh")
    if not binary:
        return None, "gh is not on PATH"
    number = match.group(2)
    query = (
        ["api", "--hostname", "github.com", f"repos/{slug}/issues/{number}"]
        if issue_or_pr
        else ["pr", "view", number, "--repo", slug, "--json", "title,url,body"]
    )
    eff_timeout = sources.GH_TIMEOUT_SECONDS if timeout is None else max(0.1, min(sources.GH_TIMEOUT_SECONDS, timeout))
    try:
        result = sources.subprocess.run(
            [binary, *query],
            capture_output=True,
            text=True,
            timeout=eff_timeout,
            errors="replace",
        )
    except (OSError, sources.subprocess.SubprocessError) as error:
        return None, str(error)
    if result.returncode != 0:
        problem = (result.stderr or "").strip()
        if issue_or_pr and allow_not_found and problem.endswith(("(HTTP 404)", "(HTTP 410)")):
            return {"ref": ref, "kind": "not_found"}, None
        return None, sources.cut(problem, 200) or f"gh exited {result.returncode}"
    try:
        data = json.loads(result.stdout)
    except ValueError as error:
        return None, f"gh gave bad JSON: {error}"
    data = data if isinstance(data, dict) else {}
    url = data.get("html_url" if issue_or_pr else "url")
    view = {
        "ref": ref,
        "title": data.get("title") if isinstance(data.get("title"), str) else None,
        "url": url if isinstance(url, str) else None,
        "body": data.get("body") if isinstance(data.get("body"), str) else "",
        "github_calls": 1,
    }
    if issue_or_pr:
        if view["title"] is None:
            return None, "GitHub returned no title for this reference"
        view["kind"] = "pr" if isinstance(data.get("pull_request"), dict) else "issue"
    return view, None
