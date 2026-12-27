# The release train

Maestro's release system: the `train` command and `train controller`. Worker sessions record
PR state changes; the owner approves PRs on a page; the controller merges each approved PR,
pins what a deploy will ship, deploys it and tells the worker. Python 3.11 or later, stdlib only.

This directory is the generic train. Everything a project does its own way (how it merges,
what it checks before a deploy, how it deploys, what its logs say, its known flakes) is its
**hook**: one executable in the project's own repo, which Maestro asks questions and never
imports. The contract is [`docs/hook-contract.md`](../docs/hook-contract.md), and its schema is
`train_lib/hook_schema.json`. No project's names live here; `tests/test_guard.py` checks that.

Workers record their own PR states. The one they don't is `pr-open`: `bin/train-hook-pr-create`, a PostToolUse
hook that `maestro setup` installs once per configured app (Claude Code, Codex, or agy), notes it after a
`gh pr create`. The setup entry opts into routing by the PR URL's repo. If the repo doesn't decide, it falls
back to the worker's folder and the projects' `agent_roots`. An explicit `TRAIN_PROJECT` or
`TRAIN_PROJECT_FILE` keeps the old single-project route. agy writes the command's result only after the
hook has returned. A detached child reads the result, notes the PR, and leaves a line for
Maestro's own agy hook to give the worker at its next model call (`skills/maestro/agy-plan.md`, PR 7).
Two backstops catch a PR the hook missed (#979). Each facts read, the controller notes `pr-open` for an open PR the
train has never seen when its branch is checked out in exactly one linked worktree of its repo's `repo_roots` folder,
and gives a `pr-open` entry with no worktree that one.
Maestro's review of a PR notes it with its worker's name and worktree once round 1 has read its head on GitHub, filling only what its entry lacks.

The SQLite store holds release state. Start with `train board` for the current train and `train events` for its history. Check controller health before attempting recovery.

- [Configuration and installation](docs/configuration.md)
- [Command semantics](docs/commands.md)
- [Controller architecture and sender](docs/architecture.md)
- [Diagnosis, updates, halt and restore](docs/operations.md)
- [Legacy imports](docs/migrations.md)
- [Owner API](../docs/owner-api.md)
