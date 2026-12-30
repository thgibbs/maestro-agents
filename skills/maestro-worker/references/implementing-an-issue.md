# Implementing an issue

Detailed workflow for implementing a GitHub issue end to end in a Maestro worker session: scope, worktree, build, the draft PR, and the review loop.

## The one rule everything else serves

**Ship the smallest diff that closes the issue.** Abstraction layers, config knobs, defensive branches for unreachable states, and refactors of code that was never in scope — whether you are tempted to write them or a reviewer asks for them — are not free: each is diff a human now has to review.

"Smallest" never means wrong-shaped. When the correct fix is a better abstraction than the one the code has, or a broader change than the issue's literal wording (the same bug in the sibling caller, the helper that three call sites should share):

- **Small widening** — a few files, same subsystem, no new contract or dependency — take it, and say so in the PR body and final report as a deliberate widening.
- **Larger widening** — a new abstraction other code will adopt, a contract or schema change, a second repo — stop and tell the owner before building it: what the issue literally asks, what you think the right shape is, and the cost of each. Build what they choose.

What never widens on its own: speculative generality for cases nobody named, a new dependency or config knob, and an unrelated bug you happened to see (report it, do not fix it). A reviewer suggesting a bigger change is input to the judgment above, not permission.

## Phase 0 — Scope

1. **Resolve the target.** Issue number from the task or URL; repo from `owner/repo` or `gh repo view --json nameWithOwner -q .nameWithOwner` in the worktree. If ambiguous across nested repos, ask rather than guess.
2. **Read it.**
   ```bash
   gh issue view <N> --repo <owner/repo> --json number,title,body,state,labels,url,comments
   ```
   Read every comment — requirements often change in later comments. Read any plan or design doc the issue references. If the repo's rules require a `plans/issue<N>-<slug>.md` file, write it in your worktree, commit it, and review it with `~/.claude/skills/maestro/bin/maestro review request`, run from that worktree, before coding (Phase 3 and `review-procedure.md`; a plan has no PR, so nothing is marked ready).
3. **Read the repo's own rules.** `AGENTS.md` / `CLAUDE.md` at the repo root and in directories you touch — they may require doc updates, test placement, or manifest syncs that count as part of done.
4. **Write the scope note** in the conversation before coding, with three short lists:
   - **Acceptance criteria**: observable behaviors that close the issue.
   - **Out of scope**: specific adjacent changes you must not make.
   - **Open questions**: anything where two readings produce different code.
5. **Ask before coding** if any open question changes the code — one message, then wait. Decide everything else yourself.

## Phase 1 — Worktree

Use the worktree Maestro started you in or named in your task. Never implement in the main checkout.

When Maestro gave you a worktree, record its path, branch, and base branch before moving to Phase 2:

```bash
WT="<worktree path Maestro started you in or named in the task>"
BRANCH=$(git -C "$WT" branch --show-current)
BASE=$(gh repo view <owner/repo> --json defaultBranchRef -q .defaultBranchRef.name)
```

Create a worktree yourself only when Maestro did not give you one (for example, a follow-up issue in an existing session):

```bash
REPO_DIR="<absolute path to the repo's main checkout>"
BASE=$(gh repo view <owner/repo> --json defaultBranchRef -q .defaultBranchRef.name)
BRANCH="issue<N>-<short-slug>"
WT="<project worktree folder>/$BRANCH"

git -C "$REPO_DIR" fetch origin "+refs/heads/$BASE:refs/remotes/origin/$BASE"
git -C "$REPO_DIR" worktree add -b "$BRANCH" "$WT" "origin/$BASE"
```

Put new worktrees in the project's worktree folder (the `agent_roots` entry in `train project show` that isn't a git checkout; prefix `<repo>-` on multi-repo worktrees so paired changes don't collide). When you create a worktree yourself, report it to the release train (`train note --item "<repo>-$(basename "$WT")" --state building --worktree "$WT" --session <name> "#<N> <short title>"`, with `<name>` from `~/.claude/skills/maestro/bin/maestro whoami`). Work at absolute paths under `$WT` and keep it in place until the `"deployed"` message.

## Phase 2 — Implement

Read callers, tests, and existing patterns before editing.

**Simplicity contract:**
- Smallest diff that satisfies the acceptance criteria; touch only required files plus any allowed small widening.
- Follow existing repo patterns; no new dependencies, abstraction layers, config knobs, env vars, or feature flags.
- No speculative generality or unrequested refactors/tidying.
- Handle real error paths and edge cases this code can actually receive.
- Tests cover the named behavior and its real failure mode without excessive harnesses.
- Honor `AGENTS.md`/`CLAUDE.md` obligations; beyond those, write no new docs.
- Record adjacent bugs and report them at the end rather than fixing them.
- Stop and ask if the right fix requires an unsettled design decision.

**Verify:** Run only the suites or files the change touches. Report exact commands and real results. Save the full run for the end of the review (Phase 3).

**Self-audit before committing:** Read `git -C "$WT" diff` hunk by hunk against your written scope note. Cut any hunk that serves no acceptance criterion, then commit:

```bash
git -C "$WT" add -A && git -C "$WT" commit -m "<type>: <what> (#<N>)"
```

Branch reviews read committed work only, so every review round starts with a commit.

## Phase 3 — The draft PR and the review loop

Maestro runs the reviews: a worker asks for each round, and Maestro runs the reviewer, Codex or Gemini, on the pushed commit, stores the round and its findings, reports the cap, and wakes the worker when the round ends. Maestro keeps every round's record, so the worker writes no round block and no review ledger.

### Open the PR as a draft

1. Run the changed suites or files before this push and before each later one. Run the repo's full gate (the one its `AGENTS.md` or `CLAUDE.md` names) once, on the final commit, when the review has nothing left to fix, and again only if the code changes after that. Report the real result.
2. Push and open the PR as a draft:
   ```bash
   git -C "$WT" push -u origin "$BRANCH"
   gh pr create --draft --repo <owner/repo> --base "$BASE" --head "$BRANCH" \
     --title "<what changed> (#<N>)" --body-file <body>
   ```
   Body: what changed and why (2–4 sentences), `Closes #<N>`, any deliberate widening, and anything deliberately left undone. Let the `gh pr create` hook note `pr-open`; write a `pr-open` note yourself only when the hook line tells you to or didn't appear (notes adding `--after` stay yours). When the line asks which task the PR is for, run its `link` command: `--closes` for the task's last PR, `--no-close` if more will follow.
3. A draft is never offered Approve. Maestro marks the PR ready (`gh pr ready`) when its review finishes; mark it ready yourself only on an explicit fix-and-ship relay after the pushed head passes.

### The review rounds

Follow [`review-procedure.md`](review-procedure.md) beside this guide, step by step: read it before your first `review request` and each time a `[Maestro review]` message wakes you. It covers asking for a round, triage, the next round or the end, the cap, and the fix-and-ship relay.

### PR CI

**Drive PR CI green** where PR CI exists. Where the repo's `AGENTS.md` or `CLAUDE.md` says nothing runs on a pull request, don't poll `gh pr checks`; report `"no PR CI"` and the gate's result. Elsewhere, watch checks (`gh pr checks <PR> --repo <owner/repo> --watch`, confirmed with `gh pr view <PR> --repo <owner/repo> --json statusCheckRollup`), inspect real logs on failure, reproduce and fix in the worktree (never skip/loosen checks), and stop to ask the owner if a failure is external (infra/flake/broken base) or repeats 3 times after real fixes. A CI fix after the review finished isn't reviewed again (the owner's choice: commits after a finished review are ignored); say in your turn what it changed. Before the review finishes, a CI fix is a commit like any other, reviewed in the next round: push it only once the round running has woken you, never while one is queued or running, since a clean verdict on the earlier commit finishes the review.

**Never merge, enable auto-merge, or squash-and-merge.**

## Final report

Keep it short: PR link + one sentence on the change, the review's id and where it stands, the full run's real result and the commit it ran at (never attach a full-run or test log to the Maestro page: keep it in your scratchpad), honest CI status, declined findings and adjacent bugs left undone, worktree path and branch, Maestro page address (`train serve --url`), and any open questions for the owner.

## Notes

- The reviewer sees only the diff plus what it reads in the scratch checkout — not this conversation or your scope note. Each round is a fresh run; Maestro gives it the earlier rounds' findings and your triage.
- Never start a subagent, not even for read-only exploration: do the work in your own session. Reviews Maestro runs (`review request`) are not subagents.
- Do not skip the review loop. Where Maestro runs the reviews, never open a PR as ready for review or mark one ready yourself.
