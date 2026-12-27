"""Train-owned Maestro UI bundle publication, verification, reuse, and recovery."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

def _write_json_atomic(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB = "skills/maestro/ui/web"
BUNDLE = "skills/maestro/ui/release/app.js"
WORKING = "skills/maestro/ui/static/app.js"
BRANCH_PREFIX = "maestro-ui-release/"
MAX_ATTEMPTS = 3
GIT_TIMEOUT = 120
GH_TIMEOUT = 120
GIT_IDENTITY = ("-c", "user.name=Release train", "-c", "user.email=train@localhost", "-c", "commit.gpgsign=false")
TRANSIENT_GITHUB_MARKERS = (
    "http 500", "http 502", "http 503", "http 504",
    "status 500", "status 502", "status 503", "status 504",
    "500 internal server error", "502 bad gateway", "503 service unavailable", "504 gateway timeout",
    "bad gateway", "service unavailable", "gateway timeout",
    "timed out", "timeout", "connection reset", "unexpected eof", "temporary failure", "tls handshake",
)
TRANSIENT_GIT_MARKERS = (
    "timed out", "timeout", "could not resolve host", "unable to access",
    "connection reset", "connection refused", "broken pipe", "the remote end hung up",
    "rpc failed", "early eof", "unexpected eof", "tls", "ssl", "temporary failure",
    "network is unreachable", "http 500", "http 502", "http 503", "http 504",
    "500 internal server error", "502 bad gateway", "503 service unavailable", "504 gateway timeout",
)
PERMANENT_GIT_MARKERS = (
    "non-fast-forward", "[rejected]", "permission denied", "authentication failed",
    "repository not found", "http 401", "http 403", "http 404", "403 forbidden",
)


PROJECT_HELPER_MODULES = ("ui_build", "ui_smoke", "ui_release")
_PINNED_MODULES = {}


def preload_project_modules(checkout=None):
    """Eagerly import project/ui_{build,smoke,release} from the controller's own checkout at startup,
    pinning them (and ui_smoke's controller-owned browser runner) in memory so a later deploy-live
    fast-forward cannot mix newer helpers into this process."""
    loaded = {}
    for name in PROJECT_HELPER_MODULES:
        mod = _load_project_module(name, checkout=checkout)
        _PINNED_MODULES[name] = mod
        loaded[name] = mod
    smoke = loaded.get("ui_smoke")
    if smoke is not None and callable(getattr(smoke, "pin_browser_script", None)):
        smoke.pin_browser_script()
    return loaded


def _load_project_module(name, checkout=None):
    """Load a helper from project/ (returning the startup-pinned module when preloaded)."""
    if name in _PINNED_MODULES:
        return _PINNED_MODULES[name]
    candidates = []
    if checkout is not None:
        candidates.append(Path(checkout).resolve() / "project")
    candidates.append(REPO_ROOT / "project")
    for folder in reversed(candidates):
        if folder.is_dir():
            folder_str = str(folder)
            if folder_str in sys.path:
                sys.path.remove(folder_str)
            sys.path.insert(0, folder_str)
    return __import__(name)


class PublishError(Exception):
    pass


class TransientGitHubError(PublishError):
    """Transient or ambiguous GitHub API/network error that may clear on a bounded repin."""


def _is_transient_github_error(err):
    if isinstance(err, (TransientGitHubError, TimeoutError, subprocess.TimeoutExpired)):
        return True
    text = str(err).lower()
    return any(marker in text for marker in TRANSIENT_GITHUB_MARKERS)


def _is_transient_git_error(err):
    if isinstance(err, (TimeoutError, subprocess.TimeoutExpired)):
        return True
    text = _format_git_error(err).lower()
    if any(marker in text for marker in PERMANENT_GIT_MARKERS):
        return False
    return any(marker in text for marker in TRANSIENT_GIT_MARKERS)


def _format_git_error(err):
    if isinstance(err, subprocess.CalledProcessError):
        detail = (err.stderr or err.stdout or str(err)).strip()
        return detail[:400] if detail else str(err)[:400]
    return str(err)[:400]


def _git(cwd, *args, text=True):
    res = subprocess.run(
        ["git", "--no-replace-objects", "-c", "log.showSignature=false", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=text,
        stdin=subprocess.DEVNULL,
        timeout=GIT_TIMEOUT,
    )
    return res.stdout.strip() if text else res.stdout


def _utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tested_digest_dir(state_root):
    return Path(state_root) / "ui-tested"


def tested_digest_path(state_root, tree_sha):
    return tested_digest_dir(state_root) / f"{tree_sha}.json"


def record_tested_digest(state_root, tree_sha, inputs_tree, digest):
    path = tested_digest_path(state_root, tree_sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(str(path), {
        "tree": tree_sha,
        "inputs_tree": inputs_tree,
        "digest": digest,
        "recorded_at": _utc_now(),
    })
    return str(path)


def read_tested_digest(state_root, tree_sha):
    candidates = [tested_digest_path(state_root, tree_sha)]
    default_cache = Path(os.path.expanduser("~/.cache/maestro-ui-tested")) / f"{tree_sha}.json"
    if default_cache not in candidates:
        candidates.append(default_cache)
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and data.get("tree") == tree_sha and isinstance(data.get("digest"), str):
                return data
        except (OSError, ValueError):
            pass
    return None


def _publish_dir(state_root):
    return Path(state_root) / "ui-publish"


def journal_path(state_root, wave, instance, repo):
    return _publish_dir(state_root) / f"wave-{wave}-{instance}-{repo}.json"


def read_journal(state_root, wave, instance, repo):
    path = journal_path(state_root, wave, instance, repo)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_journal(state_root, wave, instance, repo, data):
    path = journal_path(state_root, wave, instance, repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(str(path), data)


def merging_journals(state_root, wave, instance):
    """Return any UI publication journals for (wave, instance) whose merge is currently in flight."""
    pub_dir = _publish_dir(state_root)
    if not pub_dir.is_dir():
        return []
    prefix = f"wave-{wave}-{instance}-"
    found = []
    for path in sorted(pub_dir.glob(f"{prefix}*.json")):
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("state") == "merging":
            found.append(data)
    return found


def release_prs_index_path(state_root):
    return _publish_dir(state_root) / "release-prs.json"


def record_release_pr(state_root, pr_item, meta):
    path = release_prs_index_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = known_release_prs(state_root)
    existing[pr_item] = dict(meta, recorded_at=_utc_now())
    _write_json_atomic(str(path), existing)


def known_release_prs(state_root):
    path = release_prs_index_path(state_root)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


class GitHubPublisher:
    """GitHub REST client for release PR creation, inspection, close, and head-guarded merge."""

    def __init__(self, owner, repo_name, *, gh_bin=None):
        self.owner = owner
        self.repo_name = repo_name
        self.gh_bin = gh_bin or os.environ.get("TRAIN_GH") or "gh"

    def _api(self, endpoint, *, method="GET", body=None):
        argv = [self.gh_bin, "api", "-X", method, endpoint, "-H", "Accept: application/vnd.github+json"]
        inp = None
        if body is not None:
            argv += ["--input", "-"]
            inp = json.dumps(body)
        try:
            res = subprocess.run(
                argv,
                input=inp,
                capture_output=True,
                text=True,
                stdin=None if inp is not None else subprocess.DEVNULL,
                timeout=GH_TIMEOUT,
            )
        except subprocess.TimeoutExpired as err:
            raise TransientGitHubError(f"GitHub {method} {endpoint} timed out: {err}") from err
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or f"gh api exited {res.returncode}").strip()
            msg = f"GitHub {method} {endpoint} failed: {detail[:400]}"
            if _is_transient_github_error(detail):
                raise TransientGitHubError(msg)
            raise PublishError(msg)
        try:
            return json.loads(res.stdout) if res.stdout.strip() else {}
        except ValueError as err:
            raise PublishError(f"GitHub {method} {endpoint} returned invalid JSON: {err}") from err

    def create_pr(self, *, title, body, head, base):
        return self._api(
            f"repos/{self.owner}/{self.repo_name}/pulls",
            method="POST",
            body={"title": title, "body": body, "head": head, "base": base},
        )

    def list_prs(self, *, head, base="main", state="all"):
        data = self._api(
            f"repos/{self.owner}/{self.repo_name}/pulls?state={state}&head={self.owner}:{head}&base={base}"
        )
        return data if isinstance(data, list) else []

    def get_pr(self, number):
        return self._api(f"repos/{self.owner}/{self.repo_name}/pulls/{number}")

    def get_main_sha(self):
        data = self._api(f"repos/{self.owner}/{self.repo_name}/git/ref/heads/main")
        sha = ((data or {}).get("object") or {}).get("sha")
        if not sha:
            raise PublishError("could not read main SHA from GitHub")
        return sha

    def close_pr(self, number):
        return self._api(
            f"repos/{self.owner}/{self.repo_name}/pulls/{number}",
            method="PATCH",
            body={"state": "closed"},
        )

    def merge_pr(self, number, *, expected_sha):
        return self._api(
            f"repos/{self.owner}/{self.repo_name}/pulls/{number}/merge",
            method="PUT",
            body={"merge_method": "merge", "sha": expected_sha},
        )


def is_authorized(wave_state, repo, source_sha):
    """Ordinary waves and unpinned CLI requests authorize publication automatically.
    Exact-SHA requests require explicit owner consent bound to (wave, repo, full source_sha)."""
    started = (wave_state or {}).get("started") or {}
    if not started.get("requested"):
        return True
    shas = started.get("shas") or {}
    if repo not in shas:
        return True
    consent = (wave_state or {}).get("publish_consent")
    return (
        isinstance(consent, dict)
        and consent.get("wave") == wave_state.get("wave")
        and consent.get("repo") == repo
        and consent.get("sha") == source_sha
    )


def _trailers_for(source_sha, inputs_tree, digest):
    return [
        f"Maestro-UI-Source: {source_sha}",
        f"Maestro-UI-Inputs: {inputs_tree}",
        f"Maestro-UI-SHA256: {digest}",
    ]


def _verify_candidate_commit(checkout, source_sha, release_sha, inputs_tree, expected_bytes, expected_digest):
    """Strict one-file diff, parent, mode, bytes, and trailer verification for commit R."""
    parents = _git(checkout, "show", "-s", "--format=%P", release_sha).split()
    if parents != [source_sha]:
        raise PublishError(f"release commit {release_sha[:12]} parent {parents} != [{source_sha[:12]}]")
    changed = _git(checkout, "diff-tree", "--no-renames", "--no-commit-id", "--name-only", "-r", "-z",
                   source_sha, release_sha, text=False)
    if changed != BUNDLE.encode() + b"\0":
        raise PublishError(f"release commit {release_sha[:12]} changed unexpected paths: {changed!r}")
    entry = _git(checkout, "ls-tree", release_sha, "--", BUNDLE)
    if not entry.startswith("100644 blob "):
        raise PublishError(f"release bundle is not a regular non-executable blob: {entry!r}")
    blob = _git(checkout, "cat-file", "blob", f"{release_sha}:{BUNDLE}", text=False)
    if blob != expected_bytes:
        raise PublishError("release commit blob differs from builder output")
    if hashlib.sha256(blob).hexdigest() != expected_digest:
        raise PublishError("release commit blob digest mismatch")
    message = _git(checkout, "show", "-s", "--format=%B", release_sha)
    trailers = _git(checkout, "show", "-s", "--format=%(trailers:only)", release_sha)

    def metadata(text):
        return sorted(line for line in text.splitlines() if line.strip().lower().startswith("maestro-ui-"))

    expected = sorted(_trailers_for(source_sha, inputs_tree, expected_digest))
    if metadata(trailers) != expected or metadata(message) != expected:
        raise PublishError("missing, duplicate, or mismatched release trailers on candidate commit")


def _verify_landed_merge(checkout, source_sha, release_sha, merge_sha, expected_digest):
    """Verify M's parents [S, R], R's sole parent S, M^{tree} == R^{tree}, and ui_release.verify."""
    _git(checkout, "fetch", "--quiet", "origin")
    parents = _git(checkout, "show", "-s", "--format=%P", merge_sha).split()
    if parents != [source_sha, release_sha]:
        raise PublishError(
            f"landed merge {merge_sha[:12]} parents {parents} != expected [{source_sha[:12]}, {release_sha[:12]}]"
        )
    r_parents = _git(checkout, "show", "-s", "--format=%P", release_sha).split()
    if r_parents != [source_sha]:
        raise PublishError(f"release commit {release_sha[:12]} parent {r_parents} != [{source_sha[:12]}]")
    if _git(checkout, "rev-parse", f"{merge_sha}^{{tree}}") != _git(checkout, "rev-parse", f"{release_sha}^{{tree}}"):
        raise PublishError("landed merge tree differs from smoke-tested release tree")
    ui_release = _load_project_module("ui_release", checkout)
    try:
        verified = ui_release.verify(checkout, merge_sha)
    except ui_release.InvalidRelease as err:
        raise PublishError(f"client release verification failed for {merge_sha[:12]}: {err}") from err
    if verified != expected_digest:
        raise PublishError(f"verified digest {verified} != expected {expected_digest}")


def reconcile_moved_main(state_root, checkout, wave_state, rows, *, github_factory=None):
    """Before rerun_moved in pin_locked: recover a journaled S -> R -> M merge if main is now M,
    and finish closing any stale PR left in pending_close before a moved exact-SHA wave is dropped."""
    wave = wave_state["wave"]
    instance = wave_state.get("instance", 1)
    recovered = {}
    for row in rows:
        repo = row["repo"]
        main_sha = row.get("sha")
        if not main_sha:
            continue
        journal = read_journal(state_root, wave, instance, repo)
        if not journal:
            continue
        if journal.get("state") == "pending_close":
            pr_number = journal.get("pr_number")
            if not pr_number:
                journal["state"] = "withdrawn"
                journal["updated_at"] = _utc_now()
                write_journal(state_root, wave, instance, repo, journal)
                continue
            gh = github_factory(repo) if callable(github_factory) else None
            if gh is None:
                recovered[repo] = {
                    "ok": False,
                    "mode": "pending_close",
                    "retryable": False,
                    "reason": f"cannot reconcile pending close of stale release PR #{pr_number}: no GitHub publisher",
                    "source_sha": journal.get("source_sha"),
                    "pr_number": pr_number,
                }
                continue
            try:
                pr = gh.get_pr(pr_number)
            except Exception as err:
                recovered[repo] = {
                    "ok": False,
                    "mode": "pending_close",
                    "retryable": _is_transient_github_error(err),
                    "reason": f"could not reconcile pending close of stale release PR #{pr_number}: {err}",
                    "source_sha": journal.get("source_sha"),
                    "pr_number": pr_number,
                }
                continue
            if pr.get("state") == "open":
                if ((pr.get("head") or {}).get("ref") == journal.get("branch")
                        and (pr.get("head") or {}).get("sha") == journal.get("release_sha")):
                    try:
                        gh.close_pr(pr_number)
                    except Exception as err:
                        recovered[repo] = {
                            "ok": False,
                            "mode": "pending_close",
                            "retryable": _is_transient_github_error(err),
                            "reason": f"could not close stale release PR #{pr_number}: {err}",
                            "source_sha": journal.get("source_sha"),
                            "pr_number": pr_number,
                        }
                        continue
                else:
                    recovered[repo] = {
                        "ok": False,
                        "mode": "pending_close",
                        "retryable": False,
                        "reason": (
                            f"stale release PR #{pr_number} is still open with unexpected head "
                            f"{(pr.get('head') or {}).get('sha')}; refusing to drop wave"
                        ),
                        "source_sha": journal.get("source_sha"),
                        "pr_number": pr_number,
                    }
                    continue
            journal["state"] = "withdrawn"
            journal["updated_at"] = _utc_now()
            write_journal(state_root, wave, instance, repo, journal)
            continue
        source_sha = journal.get("source_sha")
        release_sha = journal.get("release_sha")
        digest = journal.get("bundle_sha256")
        if not (source_sha and release_sha and digest and journal.get("smoke_passed")):
            continue
        if not is_authorized(wave_state, repo, source_sha):
            continue
        if journal.get("state") not in ("smoke_passed", "merging", "merged"):
            continue
        try:
            _verify_landed_merge(checkout, source_sha, release_sha, main_sha, digest)
        except subprocess.SubprocessError as err:
            # Transient/unreachable Git fetch: cannot tell whether main_sha is our M or an unrelated advance.
            # Return a distinct retryable recovery result so pin_locked holds instead of abandoning the wave.
            recovered[repo] = {
                "ok": False,
                "mode": "recovery_pending",
                "retryable": True,
                "reason": (
                    f"could not inspect moved main {main_sha[:12]} while reconciling pending release merge: "
                    f"{_format_git_error(err)}"
                ),
                "source_sha": source_sha,
                "pr_number": journal.get("pr_number"),
            }
            continue
        except PublishError:
            continue
        journal["state"] = "merged"
        journal["merge_sha"] = main_sha
        journal["updated_at"] = _utc_now()
        write_journal(state_root, wave, instance, repo, journal)
        recovered[repo] = {
            "ok": True,
            "mode": "recovered",
            "pin_sha": main_sha,
            "source_sha": source_sha,
            "release_sha": release_sha,
            "pr_number": journal.get("pr_number"),
            "branch": journal.get("branch"),
            "inputs_tree": journal.get("inputs_tree"),
            "bundle_sha256": digest,
            "smoke_log": journal.get("smoke_log"),
        }
    return recovered


def _run_smoke_in_worktree(worktree, expected_digest, smoke_fn, log_dir):
    # Write a poisoned static/app.js beside release/app.js to prove serving ignores it.
    working = Path(worktree) / WORKING
    working.parent.mkdir(parents=True, exist_ok=True)
    working.write_bytes(b'throw new Error("stale working app.js must never be served");\n')
    try:
        return smoke_fn(worktree, expected_digest, log_dir=log_dir)
    except Exception as err:
        raise PublishError(f"smoke test failed: {err}") from err


def publish_repo(state_root, checkout, repo, wave_state, source_sha, *,
                 github=None, build_fn=None, smoke_fn=None, recheck_fn=None, check_active=None):
    """Build, smoke-test, and publish (or reuse) the Maestro UI release for source_sha."""
    state_root = Path(state_root)
    checkout = Path(checkout)
    build_fn = build_fn or _load_project_module("ui_build", checkout).build
    smoke_fn = smoke_fn or _load_project_module("ui_smoke", checkout).run_smoke
    ui_release = _load_project_module("ui_release", checkout)
    wave = wave_state["wave"]
    instance = wave_state.get("instance", 1)
    log_dir = state_root / "logs"

    def _ensure_active():
        if check_active is not None:
            check_active()

    def hold(reason, *, pr_number=None, needs_publish_consent=None, retryable=False):
        out = {
            "ok": False,
            "reason": reason,
            "source_sha": source_sha,
            "pr_number": pr_number,
            "retryable": bool(retryable),
        }
        if needs_publish_consent is not None:
            out["needs_publish_consent"] = needs_publish_consent
        return out

    def _retire_previous_journal(old_journal):
        """Reconcile and close an unchanged superseded release PR before replacing an older source's journal."""
        if not old_journal or old_journal.get("source_sha") == source_sha:
            return None
        if old_journal.get("state") in ("merged", "reused", "withdrawn"):
            return None
        old_pr_num = old_journal.get("pr_number")
        old_branch = old_journal.get("branch")
        old_release_sha = old_journal.get("release_sha")
        if not (old_pr_num or (old_branch and old_release_sha)):
            return None
        if github is None:
            return hold(
                f"cannot reconcile superseded release journal for {str(old_journal.get('source_sha') or '')[:12]}: "
                "no GitHub publisher configured",
                pr_number=old_pr_num,
            )
        if old_pr_num is None and old_branch and old_release_sha:
            list_prs = getattr(github, "list_prs", None)
            if callable(list_prs):
                try:
                    existing_prs = list_prs(head=old_branch, base="main", state="all") or []
                except Exception as err:
                    return hold(
                        f"could not reconcile superseded release branch {old_branch}: {err}",
                        retryable=_is_transient_github_error(err),
                    )
                for cand in existing_prs:
                    if (isinstance(cand, dict)
                            and (cand.get("head") or {}).get("ref") == old_branch
                            and (cand.get("head") or {}).get("sha") == old_release_sha
                            and (cand.get("base") or {}).get("ref") == "main"):
                        old_pr_num = cand.get("number")
                        if isinstance(old_pr_num, int):
                            old_journal["pr_number"] = old_pr_num
                            old_journal["updated_at"] = _utc_now()
                            write_journal(state_root, wave, instance, repo, old_journal)
                            record_release_pr(state_root, f"{repo}#{old_pr_num}", {
                                "wave": wave,
                                "instance": instance,
                                "repo": repo,
                                "pr_number": old_pr_num,
                                "source_sha": old_journal.get("source_sha"),
                                "release_sha": old_release_sha,
                                "branch": old_branch,
                                "bundle_sha256": old_journal.get("bundle_sha256"),
                            })
                        break
        if old_pr_num is None:
            return None
        try:
            old_pr = github.get_pr(old_pr_num)
        except Exception as err:
            return hold(
                f"could not reconcile superseded release PR #{old_pr_num}: {err}",
                pr_number=old_pr_num,
                retryable=_is_transient_github_error(err),
            )
        if old_pr.get("state") == "open":
            if ((old_pr.get("head") or {}).get("ref") == old_branch
                    and (old_pr.get("head") or {}).get("sha") == old_release_sha):
                try:
                    github.close_pr(old_pr_num)
                except Exception as err:
                    return hold(
                        f"could not close superseded release PR #{old_pr_num}: {err}",
                        pr_number=old_pr_num,
                        retryable=_is_transient_github_error(err),
                    )
            else:
                return hold(
                    f"superseded release PR #{old_pr_num} is open with unexpected head "
                    f"{(old_pr.get('head') or {}).get('sha')}; refusing to orphan",
                    pr_number=old_pr_num,
                )
        old_journal["state"] = "withdrawn"
        old_journal["updated_at"] = _utc_now()
        write_journal(state_root, wave, instance, repo, old_journal)
        return None

    try:
        _git(checkout, "fetch", "--quiet", "origin")
        source_tree = _git(checkout, "rev-parse", f"{source_sha}^{{tree}}")
        inputs_tree = _git(checkout, "rev-parse", f"{source_sha}:{WEB}")
    except subprocess.SubprocessError as err:
        return hold(
            f"could not inspect source commit {source_sha[:12]}: {_format_git_error(err)}",
            retryable=_is_transient_git_error(err),
        )

    worktree = Path(tempfile.mkdtemp(prefix=f"maestro-ui-pub-{source_sha[:12]}-"))
    shutil.rmtree(worktree)
    wt_added = False
    try:
        try:
            _git(checkout, "worktree", "add", "--detach", str(worktree), source_sha)
        except (subprocess.SubprocessError, OSError) as err:
            return hold(f"could not create detached worktree at {source_sha[:12]}: {_format_git_error(err)}")
        wt_added = True

        # Step 2: build offline in fresh detached worktree at S and compare with tested digest.
        try:
            bundle_bytes = build_fn(worktree, expected_tree=inputs_tree)
        except Exception as err:
            return hold(f"UI bundle build failed at {source_sha[:12]}: {err}")
        digest = hashlib.sha256(bundle_bytes).hexdigest()

        tested = read_tested_digest(state_root, source_tree)
        if tested is None and recheck_fn is not None:
            try:
                recheck_fn(worktree, source_sha)
            except Exception as err:
                return hold(f"recheck of {source_sha[:12]} failed after missing tested digest: {err}")
            tested = read_tested_digest(state_root, source_tree)
        if tested is None:
            return hold(f"tested digest evidence missing for {source_sha[:12]} (tree {source_tree[:12]}); recheck S")
        if tested.get("digest") != digest:
            return hold(
                f"built bundle digest {digest[:12]} differs from tested digest "
                f"{str(tested.get('digest'))[:12]} for {source_sha[:12]}"
            )

        # Identical output check: never open an empty PR.
        try:
            existing_entry = _git(checkout, "ls-tree", source_sha, "--", BUNDLE)
            existing_bytes = (
                _git(checkout, "cat-file", "blob", f"{source_sha}:{BUNDLE}", text=False)
                if existing_entry else None
            )
        except subprocess.SubprocessError as err:
            return hold(f"could not inspect existing release bundle at {source_sha[:12]}: {_format_git_error(err)}")
        if existing_entry and existing_bytes == bundle_bytes:
            retired = _retire_previous_journal(read_journal(state_root, wave, instance, repo))
            if retired is not None:
                return retired
            try:
                verified = ui_release.verify(checkout, source_sha)
            except ui_release.InvalidRelease as err:
                return hold(f"identical bundle at {source_sha[:12]} lacks valid provenance: {err}")
            if verified != digest:
                return hold(f"identical bundle provenance digest mismatch at {source_sha[:12]}")
            try:
                smoke_res = _run_smoke_in_worktree(worktree, digest, smoke_fn, log_dir)
            except PublishError as err:
                return hold(str(err))
            record = {
                "wave": wave,
                "instance": instance,
                "repo": repo,
                "state": "reused",
                "source_sha": source_sha,
                "source_tree": source_tree,
                "inputs_tree": inputs_tree,
                "bundle_sha256": digest,
                "pin_sha": source_sha,
                "smoke_passed": True,
                "smoke_log": smoke_res.get("log_path"),
                "updated_at": _utc_now(),
            }
            write_journal(state_root, wave, instance, repo, record)
            return {
                "ok": True,
                "mode": "reused",
                "pin_sha": source_sha,
                "source_sha": source_sha,
                "inputs_tree": inputs_tree,
                "bundle_sha256": digest,
                "smoke_log": smoke_res.get("log_path"),
            }

        # New bytes needed: enforce exact-SHA consent gate BEFORE any external write.
        if not is_authorized(wave_state, repo, source_sha):
            return hold(
                f"exact-SHA request for {source_sha[:12]} requires new UI bundle bytes; "
                f"explicit consent ('Publish release for {source_sha[:12]} and deploy its verified merge') is required",
                needs_publish_consent={"wave": wave, "repo": repo, "sha": source_sha},
            )

        if github is None:
            return hold("no GitHub publisher configured")

        # Journal intent and bound attempts before external writes.
        branch = f"{BRANCH_PREFIX}{source_sha}"
        journal = read_journal(state_root, wave, instance, repo)
        if journal and journal.get("source_sha") == source_sha:
            attempts = int(journal.get("attempts") or 0)
            if attempts >= MAX_ATTEMPTS and journal.get("state") != "merged":
                return hold(
                    f"UI release publication exceeded {MAX_ATTEMPTS} attempts for {source_sha[:12]}; "
                    "ambiguous state requires owner attention",
                    pr_number=journal.get("pr_number"),
                )
            journal["attempts"] = attempts + 1
            journal["updated_at"] = _utc_now()
        else:
            retired = _retire_previous_journal(journal)
            if retired is not None:
                return retired
            journal = {
                "wave": wave,
                "instance": instance,
                "repo": repo,
                "state": "intent",
                "attempts": 1,
                "source_sha": source_sha,
                "source_tree": source_tree,
                "inputs_tree": inputs_tree,
                "bundle_sha256": digest,
                "branch": branch,
                "release_sha": None,
                "pr_number": None,
                "merge_sha": None,
                "smoke_passed": False,
                "smoke_log": None,
                "updated_at": _utc_now(),
            }
        write_journal(state_root, wave, instance, repo, journal)

        def _record_pr_index(num, r_sha):
            record_release_pr(state_root, f"{repo}#{num}", {
                "wave": wave,
                "instance": instance,
                "repo": repo,
                "pr_number": num,
                "source_sha": source_sha,
                "release_sha": r_sha,
                "branch": branch,
                "bundle_sha256": digest,
            })

        def _finish_merged(num, r_sha, merge_sha):
            try:
                _verify_landed_merge(checkout, source_sha, r_sha, merge_sha, digest)
            except (PublishError, subprocess.SubprocessError) as err:
                return hold(str(err), pr_number=num)
            journal.update(state="merged", release_sha=r_sha, pr_number=num,
                           merge_sha=merge_sha, updated_at=_utc_now())
            write_journal(state_root, wave, instance, repo, journal)
            return {
                "ok": True,
                "mode": "published",
                "pin_sha": merge_sha,
                "source_sha": source_sha,
                "release_sha": r_sha,
                "pr_number": num,
                "branch": branch,
                "inputs_tree": inputs_tree,
                "bundle_sha256": digest,
                "smoke_log": journal.get("smoke_log"),
            }

        # Reconcile existing PR if already opened for this wave and source_sha.
        pr_number = journal.get("pr_number")
        release_sha = journal.get("release_sha")
        reused_pr = False
        if pr_number and release_sha and journal.get("state") != "withdrawn":
            try:
                pr = github.get_pr(pr_number)
            except Exception as err:
                return hold(
                    f"could not reconcile existing release PR #{pr_number}: {err}",
                    pr_number=pr_number,
                    retryable=_is_transient_github_error(err),
                )
            if pr.get("merged") and pr.get("merge_commit_sha"):
                return _finish_merged(pr_number, release_sha, pr["merge_commit_sha"])
            if (pr.get("state") == "open"
                    and (pr.get("head") or {}).get("ref") == branch
                    and (pr.get("head") or {}).get("sha") == release_sha
                    and (pr.get("base") or {}).get("ref") == "main"):
                reused_pr = True
                try:
                    _git(checkout, "fetch", "--quiet", "origin", f"refs/heads/{branch}")
                    _git(worktree, "checkout", "--detach", "-q", release_sha)
                except subprocess.SubprocessError as err:
                    return hold(
                        f"could not check out existing release commit {release_sha[:12]}: {_format_git_error(err)}",
                        pr_number=pr_number,
                        retryable=_is_transient_git_error(err),
                    )
            else:
                return hold(
                    f"existing release PR #{pr_number} is in unexpected state ({pr.get('state')}, "
                    f"head={(pr.get('head') or {}).get('sha')}); refusing to duplicate",
                    pr_number=pr_number,
                )

        if not reused_pr:
            # First check whether the remote branch already exists from an interrupted push/PR attempt.
            try:
                ls_remote = _git(checkout, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
            except subprocess.SubprocessError as err:
                return hold(
                    f"could not inspect remote branch {branch}: {_format_git_error(err)}",
                    retryable=_is_transient_git_error(err),
                )
            remote_sha = ls_remote.split()[0] if ls_remote else None

            if remote_sha:
                if release_sha and remote_sha != release_sha:
                    return hold(
                        f"remote branch {branch} head {remote_sha[:12]} != journaled {release_sha[:12]}; "
                        "refusing to overwrite"
                    )
                try:
                    _git(checkout, "fetch", "--quiet", "origin", f"refs/heads/{branch}")
                    _verify_candidate_commit(checkout, source_sha, remote_sha, inputs_tree, bundle_bytes, digest)
                    _git(worktree, "checkout", "--detach", "-q", remote_sha)
                except (PublishError, subprocess.SubprocessError) as err:
                    return hold(f"existing remote branch {branch} failed verification: {_format_git_error(err)}")
                release_sha = remote_sha
                journal.update(state="pushed", release_sha=release_sha, updated_at=_utc_now())
                write_journal(state_root, wave, instance, repo, journal)
            else:
                # Reuse a previously committed (unpushed) R if still present locally; else create commit R.
                reuse_local = False
                if release_sha:
                    try:
                        _git(checkout, "cat-file", "-e", f"{release_sha}^{{commit}}")
                        _verify_candidate_commit(checkout, source_sha, release_sha, inputs_tree, bundle_bytes, digest)
                        _git(worktree, "checkout", "--detach", "-q", release_sha)
                        reuse_local = True
                    except (PublishError, subprocess.SubprocessError):
                        reuse_local = False

                if not reuse_local:
                    try:
                        dest = worktree / BUNDLE
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(bundle_bytes)
                        dest.chmod(0o644)
                        _git(worktree, "add", "--", BUNDLE)
                        trailers = "\n".join(_trailers_for(source_sha, inputs_tree, digest))
                        msg = f"Publish Maestro UI bundle for {source_sha[:12]}\n\n{trailers}\n"
                        _git(worktree, *GIT_IDENTITY, "commit", "-q", "-m", msg)
                        release_sha = _git(worktree, "rev-parse", "HEAD")
                        _verify_candidate_commit(worktree, source_sha, release_sha, inputs_tree, bundle_bytes, digest)
                    except (PublishError, subprocess.SubprocessError, OSError) as err:
                        return hold(f"could not create release commit for {source_sha[:12]}: {_format_git_error(err)}")
                    # Persist verified R BEFORE pushing so a crash during push never creates a second SHA.
                    journal.update(state="committed", release_sha=release_sha, updated_at=_utc_now())
                    write_journal(state_root, wave, instance, repo, journal)

                # Push without force!
                _ensure_active()
                try:
                    _git(worktree, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
                except subprocess.SubprocessError as err:
                    return hold(
                        f"non-force push to {branch} failed: {_format_git_error(err)}",
                        retryable=_is_transient_git_error(err),
                    )
                journal.update(state="pushed", release_sha=release_sha, updated_at=_utc_now())
                write_journal(state_root, wave, instance, repo, journal)

            # Look up any existing PR for (branch, release_sha, main) before opening a new one.
            matched_pr = None
            list_prs = getattr(github, "list_prs", None)
            if callable(list_prs):
                try:
                    existing_prs = list_prs(head=branch, base="main", state="all") or []
                except Exception as err:
                    return hold(
                        f"could not check existing release PRs for {branch}: {err}",
                        retryable=_is_transient_github_error(err),
                    )
                for cand in existing_prs:
                    if (isinstance(cand, dict)
                            and (cand.get("head") or {}).get("ref") == branch
                            and (cand.get("head") or {}).get("sha") == release_sha
                            and (cand.get("base") or {}).get("ref") == "main"):
                        matched_pr = cand
                        break

            if matched_pr is not None:
                pr_number = matched_pr.get("number")
                if not isinstance(pr_number, int):
                    return hold(f"GitHub list_prs returned invalid PR number: {matched_pr!r}")
                _record_pr_index(pr_number, release_sha)
                if matched_pr.get("merged") and matched_pr.get("merge_commit_sha"):
                    return _finish_merged(pr_number, release_sha, matched_pr["merge_commit_sha"])
                if matched_pr.get("state") == "open":
                    journal.update(state="pr_open", pr_number=pr_number, updated_at=_utc_now())
                    write_journal(state_root, wave, instance, repo, journal)
                else:
                    journal.update(pr_number=pr_number, updated_at=_utc_now())
                    write_journal(state_root, wave, instance, repo, journal)
                    return hold(
                        f"existing release PR #{pr_number} for {release_sha[:12]} is {matched_pr.get('state')}; "
                        "refusing to duplicate",
                        pr_number=pr_number,
                    )
            else:
                _ensure_active()
                try:
                    pr = github.create_pr(
                        title=f"Publish Maestro UI bundle for {source_sha[:12]}",
                        body=(f"Train-owned UI bundle release for wave {wave} ({source_sha}).\n\n"
                              f"- `Maestro-UI-Source: {source_sha}`\n"
                              f"- `Maestro-UI-Inputs: {inputs_tree}`\n"
                              f"- `Maestro-UI-SHA256: {digest}`\n"),
                        head=branch,
                        base="main",
                    )
                except Exception as err:
                    return hold(
                        f"could not open release PR for {branch}: {err}",
                        retryable=_is_transient_github_error(err),
                    )
                pr_number = pr.get("number")
                if not isinstance(pr_number, int):
                    return hold(f"GitHub create_pr returned invalid PR number: {pr!r}")
                journal.update(state="pr_open", pr_number=pr_number, updated_at=_utc_now())
                write_journal(state_root, wave, instance, repo, journal)
                _record_pr_index(pr_number, release_sha)

        # Smoke-test candidate R in the detached worktree (with stale static/app.js beside it).
        try:
            smoke_res = _run_smoke_in_worktree(worktree, digest, smoke_fn, log_dir)
        except PublishError as err:
            journal.update(smoke_passed=False, updated_at=_utc_now())
            write_journal(state_root, wave, instance, repo, journal)
            return hold(str(err), pr_number=pr_number)
        smoke_log = smoke_res.get("log_path")
        journal.update(state="smoke_passed", smoke_passed=True, smoke_log=smoke_log, updated_at=_utc_now())
        write_journal(state_root, wave, instance, repo, journal)

        # Recheck identity, diff, and main == S immediately before merge.
        try:
            pr = github.get_pr(pr_number)
            main_now = github.get_main_sha()
        except Exception as err:
            return hold(
                f"could not recheck PR #{pr_number} and main before merge: {err}",
                pr_number=pr_number,
                retryable=_is_transient_github_error(err),
            )

        if main_now != source_sha:
            # Main advanced: withdraw stale PR from automatic processing and close if still train-owned & unchanged.
            if pr.get("state") == "open":
                if ((pr.get("head") or {}).get("ref") == branch
                        and (pr.get("head") or {}).get("sha") == release_sha):
                    try:
                        github.close_pr(pr_number)
                    except Exception as err:
                        journal.update(state="pending_close", updated_at=_utc_now())
                        write_journal(state_root, wave, instance, repo, journal)
                        return hold(
                            f"main moved from {source_sha[:12]} to {main_now[:12]} before merge, and closing "
                            f"stale PR #{pr_number} failed: {err}",
                            pr_number=pr_number,
                            retryable=_is_transient_github_error(err),
                        )
                else:
                    journal.update(state="pending_close", updated_at=_utc_now())
                    write_journal(state_root, wave, instance, repo, journal)
                    return hold(
                        f"main moved from {source_sha[:12]} to {main_now[:12]} before merge, and stale PR "
                        f"#{pr_number} head changed; refusing to withdraw silently",
                        pr_number=pr_number,
                    )
            journal.update(state="withdrawn", updated_at=_utc_now())
            write_journal(state_root, wave, instance, repo, journal)
            return hold(
                f"main moved from {source_sha[:12]} to {main_now[:12]} before merge; withdrew stale PR #{pr_number}",
                pr_number=pr_number,
            )

        if (pr.get("state") != "open"
                or (pr.get("base") or {}).get("ref") != "main"
                or (pr.get("head") or {}).get("ref") != branch
                or (pr.get("head") or {}).get("sha") != release_sha
                or pr.get("commits", 1) != 1):
            return hold(
                f"release PR #{pr_number} identity changed before merge; refusing automatic approval",
                pr_number=pr_number,
            )

        try:
            # Asked of origin itself: FETCH_HEAD is the checkout's last fetch, whoever ran it (#1516).
            ls_remote = _git(checkout, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
            remote_head = ls_remote.split()[0] if ls_remote else "none"
            if remote_head != release_sha:
                return hold(
                    f"remote branch {branch} head {remote_head[:12]} != recorded {release_sha[:12]}",
                    pr_number=pr_number,
                )
            _verify_candidate_commit(checkout, source_sha, remote_head, inputs_tree, bundle_bytes, digest)
        except subprocess.SubprocessError as err:
            return hold(
                f"pre-merge verification of PR #{pr_number} failed: {_format_git_error(err)}",
                pr_number=pr_number,
                retryable=_is_transient_git_error(err),
            )
        except PublishError as err:
            return hold(f"pre-merge verification of PR #{pr_number} failed: {err}", pr_number=pr_number)

        # Merge via GitHub with expected PR head SHA.
        # Journal "merging" before revalidating the wave fence so controller abandon cannot race past it.
        journal.update(state="merging", updated_at=_utc_now())
        write_journal(state_root, wave, instance, repo, journal)
        try:
            _ensure_active()
        except BaseException:
            journal.update(state="smoke_passed", updated_at=_utc_now())
            write_journal(state_root, wave, instance, repo, journal)
            raise
        try:
            merged = github.merge_pr(pr_number, expected_sha=release_sha)
        except Exception as err:
            retryable = _is_transient_github_error(err)
            if not retryable:
                journal.update(state="smoke_passed", updated_at=_utc_now())
                write_journal(state_root, wave, instance, repo, journal)
            return hold(
                f"GitHub merge of release PR #{pr_number} failed or timed out: {err}",
                pr_number=pr_number,
                retryable=retryable,
            )

        merge_sha = (merged or {}).get("sha")
        if not merge_sha:
            try:
                merge_sha = github.get_main_sha()
            except Exception as err:
                return hold(
                    f"could not determine merge commit SHA for PR #{pr_number}: {err}",
                    pr_number=pr_number,
                    retryable=_is_transient_github_error(err),
                )

        try:
            _verify_landed_merge(checkout, source_sha, release_sha, merge_sha, digest)
        except PublishError as err:
            journal.update(state="merge_failed", updated_at=_utc_now())
            write_journal(state_root, wave, instance, repo, journal)
            return hold(str(err), pr_number=pr_number)
        except subprocess.SubprocessError as err:
            return hold(str(err), pr_number=pr_number, retryable=_is_transient_git_error(err))

        journal.update(state="merged", merge_sha=merge_sha, updated_at=_utc_now())
        write_journal(state_root, wave, instance, repo, journal)
        return {
            "ok": True,
            "mode": "published",
            "pin_sha": merge_sha,
            "source_sha": source_sha,
            "release_sha": release_sha,
            "pr_number": pr_number,
            "branch": branch,
            "inputs_tree": inputs_tree,
            "bundle_sha256": digest,
            "smoke_log": smoke_log,
        }
    finally:
        if wt_added:
            subprocess.run(
                ["git", "-C", str(checkout), "worktree", "remove", "--force", str(worktree)],
                capture_output=True,
                stdin=subprocess.DEVNULL,
            )
            subprocess.run(
                ["git", "-C", str(checkout), "worktree", "prune"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
            )
        shutil.rmtree(worktree, ignore_errors=True)
