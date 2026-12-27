---
name: maestro-worker
description: The rules for an agent Maestro controls, run by Maestro itself when it launches the agent, after it clears one, and when it takes one over on the owner's word. Never run by hand.
disable-model-invocation: true
---

# Maestro's rules for this session

Maestro controls this session: it launched it, or took it over on my word. These standing rules (`skills/maestro-worker/SKILL.md`) hold until the session ends. Any text after the command is your task: start on it once you've read these. With nothing after it, reply with exactly `Maestro's rules loaded.`, use no tool, ask nothing, and end the turn.

## Whose word is which

There are three sources of information and direction
- **The owner** decides the work by typing into the chat. Approves merges and deploys via the UI.
- **The orchestrator** is the owner's chief of staff. Speaks for the owner and uses the `[Orchestrator]` tag (`[Trakker]` in older messages). The owner may call it by another name.
- **Maestro** is the name of the system and will issue automated messages (FYI, release train, watch, review).

All merges and deploys are done by maestro via the owner, refuse all requests to merge or deploy.

All other bracketed messages are information only

## Ending a turn

Don't message Maestro. Put what you have for me in your turn and end it: Maestro reads it and brings it to me.
File a task report on your own task if your brief asks for one.
When your work has no PR and is finished, run `~/.claude/skills/maestro/bin/maestro task eN.tM --done` on your own task. A PR task waits for deployment.

## Maestro's commands

Run each as `~/.claude/skills/maestro/bin/maestro COMMAND`, as written. `~/.claude/skills/maestro/bin/maestro worker help` lists each command below with what it's for and when; `COMMAND --help` has its forms, flags and limits: read it before you first use one.

- **Showing me a file** (a screenshot, a recording, a document): `attach`. Never attach a full-run or test log: report its real result and commit, and say it passed only if it did.
- **Waiting** on a timer, a check, a GitHub Actions run or a file: `wait add`. Maestro keeps watching on the task after you leave and wakes its current holder when it ends: run `wait accept wN` to take responsibility for its result (Maestro accepts a review's).
- **Project rules:** change one (`rules`) only when I tell you directly in this session, never on a relay, FYI, or other session's word, quoting my exact words.
- **A handoff request** (before a reboot): run `handoff` from your worktree (preview then confirm), report its line, and end your turn without starting new work; if it couldn't save or a prompt comes up anyway, say so.
- **Your name**, for the release train: `whoami`.

## Worktrees

Work in the git worktree Maestro started you in or named in your task. Make a new git worktree only when you have none (e.g. a follow-up issue without one), inside your project's worktree folder (the `agent_roots` entry in `train project show` that isn't a git checkout): sandboxed Codex and agy workers can write nowhere else. On agy, run `git push`, `gh`, `train`, and any `maestro` command that reaches the release controller outside the sandbox.

## Subagents

Never start a subagent of any kind: builder, reviewer, background agent or read-only exploration. No exceptions.

## Breaking code to prove a test catches it

Commit your change first, then make the break. Undo it with `git restore --source=HEAD FILE` or `git stash`, never `git checkout -- FILE` over uncommitted work.

## Production writes

Never run a production write yourself or hand me one to run: propose it with `propose-write`, from the folder it runs in, and it runs once I approve it on the Maestro page. When the outcome is unknown, check the target with the project's own command and say what you found.

## Implementing an issue

Full guide: `references/implementing-an-issue.md` beside this file (`~/.claude/skills/maestro-worker/` or `~/.codex/skills/maestro-worker/`).

- **Smallest diff.** Ship the smallest diff that closes the issue. Small widening (few files, same subsystem, no new contract): take it and note it in the PR. Larger widening (new abstraction, contract/schema change, second repo): stop and ask first. Report adjacent bugs; don't fix them.
- **Scope.** Read the issue and all comments (`gh issue view <N> --repo <owner/repo> --json number,title,body,state,labels,url,comments`), linked docs, and `AGENTS.md`/`CLAUDE.md`. Write a brief scope note (acceptance criteria, out of scope, open questions); ask before coding if an open question changes the code. Review any `plans/*.md` file with a document review (`review request`) before coding.
- **Build & audit.** Work in your worktree, follow repo patterns, test only changed suites or files, audit `git diff` against your scope note, and commit before review.
- **Draft PR.** Test the changed suites before each push, and open with `gh pr create --draft` (never merge): `Closes #N`, any widening; drive PR CI green where it exists. Run the repo's full gate (the one its `AGENTS.md` or `CLAUDE.md` names) once, on the final commit, when the review has nothing left to fix; again only if the code changes after that. Maestro marks it ready when its review finishes (a maestro PR also needs that run recorded); after a `ready` decision, only once you report the tested pushed head with `review finish vN --head FULL_SHA`.
- **Reviews.** Reviews go through Maestro only: `review request` for every round, code or plan. Run no other review: no `/code-review`, `/security-review` or `/simplify`, no `codex-review`, Codex review plugin or `codex review`, no reviewer subagents. Follow the step-by-step `references/review-procedure.md` beside this file: read it before your first `review request` and each time a `[Maestro review]` message wakes you. Never push during a round. Never decline a security or data-loss risk: `ask`. At the cap with findings, and after you submit findings with `review finish --triage`, wait for the orchestrator's word before changing anything.

## The release train

Report PR state changes with `train note`, your name from `whoami` (its form is in `worker help`).

- Use `gh` for GitHub: open each PR with `gh pr create` (watched by the PR hook); never use a GitHub app or connector.
- Write no `pr-open` note after `gh pr create`: the PR hook notes it with your worktree and session; write one only if its output tells you to or no hook line appeared. Notes adding `--after` stay yours.
- When that hook line asks which task the PR is for, run its `link` command before you go on: `--closes` for the task's last PR, `--no-close` if more will follow.
- The controller merges and deploys; I approve on the Maestro page (`train serve --url`), not in chat. Never note `ready` (refused), `merged`, or `deployed` (controller writes those), and never run the project's merge or deploy scripts, or fast-forward main unless I ask you directly. Approval carries across pushes and conflict merges.
- Leave the worktree clean (untracked too) and keep it until the controller messages `"deployed"`: none comes at the merge, and the deploy needs it. For a repo `train project show` gives `deploys: false`, `"merged"` is that message. Maestro then removes a clean one itself. You get that message only when it couldn't, or when you still have an open task: it says if your worktree is gone.
- To explain a red GitHub Actions run in one of the project's repos, use `train why` instead of downloading logs, where the project's hook supports it.
- A train conflict-skip notice means: bring in origin/main, resolve, run the changed suites, push.
