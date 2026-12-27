# Operating Maestro

A layer over the owner's parallel Claude sessions in the selected project. It lists every session and its state, keeps the queue of every
open decision, relays the owner's decisions into sessions, watches for what needs him, names sessions from his list,
launches and shuts down agents on his word, tracks engagements and their tasks, and carries attachments, the Learned
list, work logs and the live line.

`bin/maestro` holds the state and mechanics, prints facts and enforces every relay and naming rule. Its code is
`bin/maestro_cli.py`; `bin/maestro` is a launcher that imports it, so Python caches its bytecode. `SKILL.md` tells the
model how to read the prose, sort it and write the briefings. Python 3.11 or later, stdlib only.

## Start a session

Use /maestro in the owner-facing session. Trakker runs the installed maestro start command and consumes its context and needs before answering. Workers have their own [standing instructions](../maestro-worker/SKILL.md). Prime reinjects the worker body during lifecycle transitions. Linked procedures are read when the task calls for them.

For installation, project selection and the push service, see [operations](docs/operations.md). For current command spelling and options, run `~/.claude/skills/maestro/bin/maestro --help`, then request help on the subcommand.

## Find a procedure

Use the [task index](SKILL.md#procedures) to select the reference for a decision, relay, worker lifecycle change, watch event, release or recovery. For an owner briefing, start with [status and decision triage](references/observe-and-decide.md#answering-status). For a command whose effects are unclear, check [exit states](SKILL.md#what-a-commands-exit-means) before proceeding.

## Working on Maestro

The [operating core](SKILL.md) defines Trakker’s responsibilities. See [runtime contracts](docs/runtime-contracts.md) for records and runner boundaries.
