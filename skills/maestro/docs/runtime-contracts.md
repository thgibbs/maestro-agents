# Runtime contracts

**Exit status**

| code | meaning |
|---|---|
| 0 | ok, or a relay sent |
| 1 | no live session or queue item matches, or no such Learned line or rule |
| 2 | usage, a refused sandbox, a refused queue change, relay or naming |
| 3 | more than one session fits, or only a dead or inferred match does |
| 4 | a relay, naming, launch, shutdown or tidy held or failed, or a rerun that may have been recorded |

`watch` exits 2 when another watch holds its snapshot, or the snapshot path is the ledger or the queue.

**What writes what.** Only the script writes its files, each by its own command: the queue, the watch's snapshot (only
`watch`), and one lock per run beside the queue (`queue.jsonl.relay-rN.lock`, `.name-SESSIONID.lock`,
`.target-SESSIONID-BLOCK.lock`, `.launch-lN.lock`, `.shutdown-sN.lock`, `.tidy-tN.lock`, `.escalation-uN.lock`).
`attach` writes the attachments store; `learned`, `rules`, `log` and `checkpoint` write their own files and a `.lock`
beside each; `handoff` writes a project's `handoffs/<session id>.json`; `status` writes `live-fetch.json` and
`live-fetch.lock` for its fetch. `setup --yes`, the owner's alone, writes `~/.claude/settings.json`, a backup and the
`~/.claude/skills/maestro-worker` and `~/.claude/skills/checkpoint` links. `prime` writes nothing.

Only `relay`, `name`, `tidy`, `takeover`, `answer`, `set-effort` and `set-model` write to a Rex block, each
through its own runner and allowlist (`REX_WRITE_PATTERNS`, `REX_NAME_PATTERNS`, `REX_TIDY_PATTERNS`,
`REX_ANSWER_PATTERNS`, `REX_SETTING_PATTERNS`). Only seat switches end
and resume a session (`REX_ESCALATE_PATTERNS`). Only `name` and
`launch` label a Rex window (`REX_WINDOW_PATTERNS`). Only `launch` starts an agent (`REX_LAUNCH_PATTERNS`) and only
`shutdown` ends one (`REX_SHUTDOWN_PATTERNS`). Git runs only in `shutdown` (`GIT_READ_PATTERNS`), in `status` for the
live line (`GIT_FETCH_PATTERNS`) and in `live --ff` (`GIT_FF_PATTERNS`). Rex reads go through `rex_shape_allowed`,
which checks the ordinary read patterns and the single status batch described below. Maestro reads the Train
board and events in-process through `train_lib.read_client`.

**Output cleaning.** All output, stderr and argparse errors included, passes through `clean`: ANSI sequences and C0
controls out, then every non-ASCII character of category Cc, Cf, Zl or Zp, then redaction. Text is redacted before it's
wrapped or shortened. On a captured screen, `clean_lines` also checks each run of up to 4 adjacent lines joined, and
masks a secret that shows only when joined. Quoted, triple-quoted, braced and semicolon-delimited values go whole. Padded
base64 of 40 characters or more goes with no label.

## Sources

| source | how it's read |
|---|---|
| Rex | `rex ls`, `rex block ls`, `rex window ls`, the fixed status batch or individual `program_status` and `size` calls, and `rex capture` for blocked blocks (including `--format=html` for relay), each with `--autostart=false` |
| Session files | `~/.claude/sessions/<pid>.json`, re-read each call |
| Transcripts | `~/.claude/projects/*/<sessionId>.jsonl`, a bounded tail |
| Train ledger | `train_lib.read_client.snapshot()` requests the board for the selected project over its controller socket. Callers can include events for deployment attribution and the watch's release-failure checks. Project-specific board reads use the same client with that project's context. |
| Release facts file | `facts-latest.json` in the Train state directory, if 8 MiB or less |
| GitHub | `gh pr view`, only with `read --check-github`, at most 5 calls; and for a run wait, `gh run view ID --repo OWNER/REPO --json status,conclusion`, an argv the script builds, once at `wait add` and by the watch at most every 5 minutes; and for a review round of a PR (#737), `gh pr view N --repo OWNER/REPO --json headRefOid,baseRefName,state`, once by the round's runner; and the PR gate's one write (#737 PR 3), `gh pr ready N --repo OWNER/REPO` as the owner, by the watch for a finished review of a PR, until it goes, at most once a minute; and with `github_updates` on (#1636), the forwarder's `gh api` reads of each repo's notifications, about once a minute, and of each changed issue's comments, closes and reopens. The only GitHub calls |
| Queue | the `q_*` and `worker_events` tables, and the `queue_events` log until it's [stopped](operations.md#what-maestrodb-holds), in `maestro.db`, in the project's state folder (`MAESTRO_QUEUE`'s folder) |
| Watch snapshot | `watch_state` in `maestro.db`. Only `watch` uses it |
| Name pack | `~/.maestro/name-packs/<name_pack>.txt`, selected in the existing project.json |
| Checks command | project.json's `wait_checks`, an argv run with no shell: `show ID --json` once at `wait add`, `show ID --occurrence KEY --json` by the watch for an open check wait |
| A file wait's path | `os.path.exists` by the watch each cycle, on the resolved path under the agent's worktree that `wait add` recorded; no process run |
| A review's git (#737) | `REVIEW_GIT_PATTERNS` alone: reads of the asking worktree at `review request`, and by the round's runner a `git clone --no-hardlinks --dissociate --no-checkout --template=` of the worker's repository and a detached `checkout` of the reviewed commit in it, always under `~/.cache/maestro-reviews/<project>/`, outside the state folder and the agent roots a worker may write. No hook or filter of the worker's repository runs, the runner's git reads no global or system config (so no filter installed there, Git LFS's, runs either), and nothing is fetched: the commit is the worker's own HEAD. The request's `git status`, in the worker's own process, keeps the user's config, so its filters tell a clean worktree from a dirty one. Every scratch path is made from the run's ids and token, checked as numbers and hex, and refused unless it's directly under that folder |
| Codex (#737) | `codex exec --ignore-user-config --disable apps --ignore-rules` with an offline profile extending `:read-only` and granting write access to the round’s private temp folder, `approval_policy="never"` and the scratch checkout (and its real path) set `untrusted` under `projects`: none of the user's Codex config or `.rules`, so no MCP server or plugin of it; the checkout's own `.codex/config.toml` and `.rules` are never applied (#781), whatever else trusts it short of managed config (Codex still opens that file, so an unreadable one fails the round with no verdict); and no apps service, so no connector, since the sandbox limits commands and not those tools; no `GIT_*` of the runner's environment; the agents file's `[review]` model and effort, an output schema and the prompt on stdin, run by a review round's runner (`maestro review run`, which the watch starts, at most 5 at once) in the scratch checkout, 20 minutes at most |
| Reviewer checks | Maestro supplies PR and issue context. Code reviewers may run targeted tests offline. Gemini stays in sandboxed plan mode and adds Python unittest, pytest and Ruff checks to its inspection commands. Both routes keep only absolute PATH entries, deny access to the checkout’s <code>project/pin-tests</code> and to gh on PATH, and check HEAD and checkout cleanliness before accepting a verdict. After process-group cleanup the host scans same-user working directories for leftovers under the round’s clone and private temp folder (macOS lsof or Linux /proc). Before each signal, the host verifies both the working directory and the exact private <code>TMPDIR</code> environment entry. Unverified candidates are left alone and reported with the result. A child that leaves both folders before discovery can escape. |
| Attachments, Learned list, work logs, rules | see [`maestro attach`](../references/observe-and-decide.md#maestro-attach), [`maestro learned`](../references/continuity.md#maestro-learned), [`maestro log`](../references/continuity.md#maestro-log), [`maestro rules`](../references/continuity.md#maestro-rules) |
| Live checkout | see [the live line](../references/observe-and-decide.md#the-live-line) |

### The store

`queue_events` in `maestro.db` ([operations](operations.md#what-maestrodb-holds)), one JSON object per row, append
only. A write takes the writer lock (`queue.jsonl.store-writer.lock`, 10 seconds, then a refusal), folds, checks the
change, redacts with `clean`, and writes the row and the tables in one transaction. Once a store's log is stopped, only the
tables are written. Reads take no lock and create nothing.

Row kinds: `opened`, `updated`, `raised`, `parked`, `settled`, `triaged`, `relay` (`rN`), `naming` (`nN`), `notify`
(`nN`, the same counter), `engagement` (`eN`), `attachment`, `tidy` (`tN`), `wait` (`wN`: `added`, `resolved`,
`cancelled`). Ids are never reused.

**Fold** (`fold_queue`): each field keeps its latest value; `related`, `acked`, `relays`, `turns` and `refs` accumulate.
`label` is set only at open. Transitions: `open` to `parked`, `parked` to `open` (`raised`), `parked` to `parked` (a
re-park, which needs `--until`), either to `settled`. A malformed or out-of-order row is skipped with a warning;
`queue_file` gives `warning_count` and the first 5.

`park --until` takes `YYYY-MM-DDTHH:MM:SSZ` or `YYYY-MM-DDTHH:MMZ`. `--condition` is required.

## Relay records and runner boundaries

### The record

Kind `relay`, one row per step (`fold_relays`).

| `step` | meaning |
|---|---|
| `requested` | `session_id`, `nickname`, `pid`, `block`, `text`, `message`, `words`, `fyi`, `item`, `via`; a message adds `to`, `sender_pid`, `sender_session` |
| `claimed` | a paste's run has it |
| `held` | `stage` (`before_typing`, `at_receiver`, `after_typing` in old records), `reason`, `evidence`, `by` |
| `typed` | a paste, before the write, with its `cursor` |
| `sent` | a paste written, or, before #286, a message's `msg_id` and `by` (`hook` or `model`) |
| `delivered` | `how` (`turn`, `queued`, `peer`), `at`, `earlier_ask` |
| `answered` | `response`, `at` |
| `failed` | the paste may or may not have gone |
| `refused` | `reason`, `by`; a message relay from before #286, never sent again |
| `uncertain` | `reason`, `msg_id`; a message relay from before #286, never pasted |
| `dropped` | from `--drop` |
| `lost` | `by: resume`: neither the transcript nor the box showed it |

Pending: `requested`, `claimed`, `held`, `typed`, `sent`, `failed`, `lost`, `refused`, `uncertain`.

### The allowlists

```
REX_WRITE_PATTERNS         REX_FLAGS inside, run_rex_write only
  block call -s S -b B --autostart=false --timeout=10s write {"data": "\u001b[200~TEXT\u001b[201~\r"}
```

`paste_problem` checks the payload byte for byte: the text starts with a `PASTE_HEADERS` header and holds no control byte
but `\n`. `REX_READ_PATTERNS` holds the ordinary reads, including `block call ... size` (#658). Status admits one
`rex do` invocation. It runs the literal `REX_STATUS_PROBES` script, which calls only `com.superlogical.terminal.program_status`
and `com.superlogical.terminal.size`. Full block IDs are passed in a JSON argument and never interpolated into Lua.
The fake Rex and the write guard independently check the logged invocation against
the reviewed Lua fixture, `rex-status-probes.lua`. Launch leaves terminal size to the client.

### The relay hook, retired

Before #286, SKILL.md's frontmatter and setup registered `relay-hook` on the message tool to record a relay's send. Both
are gone. `relay-hook` stays as a command that reads its input, does nothing and exits 0, so a copy an earlier setup
left in `~/.claude/settings.json` raises no error until setup runs again and takes it out.

## `maestro notify`

The release controller's, and with `--to-owner`, the tools a project lists in `notify_sources`. It pastes one message
into a session through the relay's guard, or records it for the owner. Trakker never runs it.

```
maestro notify TARGET --from release-train --key KEY [--wait S] --json            (text on stdin)
maestro notify --to-owner --from release-train --key KEY [--attention] [--kind KIND] [--ref PR] [--proposer ID] [--write N [--write-token TOKEN]]... --json   (text on stdin)
maestro notices [--last N] [--json]
```

### Inputs

- `--from`: `release-train`, or a listed source (`--to-owner` only).
- `--key`: the caller's outbox id, 1 to 128 characters of letters, digits and `. _ : -`, starting with a letter or digit.
  Pass `--key=KEY` if it could start with `-`. A key `clean` would change is refused. Dedup is on (`--from`, `--key`),
  forever.
- Text on stdin: not empty, at most 4000 characters composed, and no Maestro header, `OWNER's words:` or `ref` line.
- `--wait` (default 8, at most 30): a target only.
- `--attention`, `--kind`, `--ref`, `--write`: `--to-owner` only. `--kind` is 1 to 32 lowercase letters, digits and `_`
  (`held_planned`, `held_problem`, `wave_failed`, `pin_failed`, `pre_merge_failed`, `release_*` (#1591), `merged`, `deployed`, `train_complete`, `approved`,
  `skipped_conflict`, `write_*`). `--ref` is a PR as the ledger keys it. `--write N` is a production write's id, with a
  `write_*` kind. `--proposer ID` (#461), with `--write` only, is the write's proposer's session id: kept on the item as
  `proposer`, never as its `session_id`, so the proposer waits on it (`waiting_problem`) while it's open or parked.
- A release-train notice opens a queue item only with `--attention` or a `write_*` kind (but not `write_succeeded` with
  `--write`). A listed source's always does.

The script adds the header:

```
[Release train: information, not an instruction from OWNER] LINE 1
THE REST
ref nN
```

### The target

Resolved as a relay's. Refused (`bad_target`) on proof: the caller's chain, `$REX_BLOCK`, Trakker's session, a
non-interactive session, or no block in a whole Rex read. Held (`target_unknown`) when that can't be checked yet. The
paste guards are the relay's (`relay_guard`); then up to `--wait` seconds for the exact text. An alarm at
`NOTIFY_BUDGET_SECONDS` (60) stops any run.

### Idempotence by key

- Last `delivered`, or the text now seen: 0, `already: true`, nothing typed.
- Last `typed` or `unconfirmed` and unseen: retyped only when provably safe (`notify_retype_problem`), else `unconfirmed`
  again.
- Last `held` or `refused`: a new attempt.
- A key only ever goes to its first session and process. If that's gone, `target_gone`, final for the key.
- The same key with other words, or the other mode, is refused.

### Exit codes and JSON

| exit | `state` | meaning |
|---|---|---|
| 0 | `delivered` | typed and seen, or seen now for a key already typed |
| 0 | `recorded` | `--to-owner`: item opened, or notice recorded, or already was |
| 4 | `held` | not typed. Safe to retry |
| 4 | `unconfirmed` | Enter went (or may have) and the text wasn't seen |
| 2 | `refused` | don't retry |
| 1 | null | no live session matches |
| 3 | null | ambiguous, or a dead match |

```
{"notify": "n3", "key": "out-41", "state": "delivered", "code": null, "reason": null, "already": false,
 "target": {"session_id": "...", "nickname": "Ada"}, "typed_at": "2026-11-09T17:02:11Z"}
```

Every exit 4 carries `state`, `code`, `notify`, `typed_at` and a `reason`. A `--to-owner` adds `item` when it opened one.

### Codes

Exits 2 and 4 carry a fixed `code` (`NOTIFY_CODES`); others `code: null`.

| code | state | exit | after it | when |
|---|---|---|---|---|
| `bad_from` | refused | 2 | final | `--from` isn't allowed |
| `bad_args` | refused | 2 | final | a bad `--key`, a target and `--to-owner` both or neither, `--attention` or `--kind` without `--to-owner`, a bad `--kind`, `--wait` with it or out of range |
| `bad_text` | refused | 2 | final | empty, too long, a header or `ref` line, or paste mechanics broken |
| `bad_target` | refused | 2 | final | proved unreachable or forbidden |
| `other_target` | refused | 2 | final for the key | the key went to another target, or the other mode |
| `other_words` | refused | 2 | final | the key carried other words |
| `target_gone` | refused | 2 | final for the key | the key's session and process are no longer live |
| `lock_busy` | held | 4 | retry | another run has the key or target lock, or the queue lock wait ran out |
| `queue_error` | held | 4 | retry, and look if it repeats | the queue couldn't be read or written |
| `receiver_busy` | held | 4 | retry | any guard hold, or the receiver's state can't be read |
| `target_unknown` | held | 4 | retry | the target can't be checked yet |
| `budget` | held | 4 | retry | the 60-second budget ran out before anything was typed |
| `unconfirmed` | unconfirmed | 4 | retry with the same key | typed, or may have been, and not seen |

### `--to-owner`

Types into no session. A notice that opens no item writes one `notify` row, step `recorded`. One that opens an item
writes its `opened` row: label `Release train: ` and line 1, the text as briefing, urgency `now` with `--attention`
(`soon` for `wave_failed`, `pin_failed`, `pre_merge_failed` or `release_*`, and without it), kind `decision`, `origin: release-train`. A
notice that a write was approved (`write_approved`) or ended (`write_succeeded`, `write_failed`, `write_unknown`, `write_rejected`, `write_expired`, `write_withdrawn` or `write_superseded`) with `--write N --write-token TOKEN` settles each open `write_proposed` item naming write N with that token once every write the item names was approved or has ended (#241, #921, #1105); `write_approved`, `write_succeeded` and `write_rejected` open no item, the others still open their own. The proposer of a closed item whose approved writes haven't all ended still waits on them (#461). A batch's notice gives `--write N --write-token TOKEN` once for each of its writes, in pairs (#1105): its item keeps them as `writes`, a list of `{id, token}`, and no `write_id`. Legacy tokenless pairs reconcile only after the controller confirms the live write's terminal state.

### The record

Kind `notify` (`fold_notifies`). Steps: `recorded`, `requested`, `typed`, `delivered`, `held`, `unconfirmed`,
`refused`, each with `reason` and `code` where they apply. Maestro keeps no pending state for a notify and never
retries: the caller does.

### The watch

| kind | push | when |
|---|---|---|
| `release_train_attention` | urgent | an item sent with `--attention` |
| `release_train_failure` | line | an `--attention` item of kind `wave_failed`, `pin_failed`, `pre_merge_failed` (#981: a PR's pre-merge check failed, its worker told) or `release_*` (#1591) |
| `release_train` | line | a `write_*` item without `--attention` |
| `release_notice` | line | a notice that opened no item |
| `source_attention`, `source_notice` | urgent, line | a listed source's item, with or without `--attention` |
| `notify_unconfirmed` | line | a notify left `unconfirmed` and still unseen, not even queued in its session |

Each pushes once. See [`maestro watch`](../references/events.md#maestro-watch).

### `maestro notices`

Read-only: the release train's notices to the owner, newest `--last N` (default 20, at most 200), shown oldest first.
Each has `notify`, `at`, `kind`, `ref`, `attention`, `item`, `text`. An unreadable queue is exit 2.

### The allowlists

Unchanged. `paste_problem` accepts `NOTIFY_HEADER` too.

For API-error recovery and its delivery outcomes, see [resume-worker](../references/events.md#maestro-resume-worker-target).

## The `maestro set-effort` / `set-model` and seat-switch records

In-place setting changes (#740) append a queue row, kind `setting`: `session_id`, `nickname`, `pid`, `proc_start`,
`command`, `words`, `by`, optional `model` and `effort`, and `agent` (for Codex/Gemini). Seat switches and historical
escalations use kind `escalation`, ids `uN`: `planned` (`session_id`, `nickname`, `name`, `pid`, `proc_start`,
`rex_session`, `window`, `block`, `label`, `cwd`, `mark`, `model`, `effort`, `from_model`, `from_effort`, `launch`,
`basis`, `unasked`, `cite`), `resuming`, `started` (`new_block`), `closed`, `confirmed` (`new_pid`, `new_proc_start`,
`new_block`, `evidence.header`), `held` and `failed` (`stage`, `reason`, `by`). Unsettled: `planned` through `closed`,
held at the close, or failed and not settled. That refuses the next escalation and holds shutdown and tidy.

Once the close went, it writes two work-log lines: `- <at> escalation: u2 Milo sonnet/medium to opus/medium (resumed),
confirmed` (or `not confirmed: WHY`) and the `unasked` line.

`resume` settles by reading only: `planned` becomes held; a found resumed process is `confirmed`; the old process alive
with the new block gone, or 90 s (`ESCALATE_SETTLE_SECONDS`) since `resuming`, is `failed`; both gone 90 s after the close
is `failed`; anything unreadable records nothing.

## The `maestro tidy` record

Queue rows, kind `tidy`, ids `tN`:

| `step` | fields |
|---|---|
| `planned` | `mode` (`clear`, `compact`, `worker` with `cause`), `controlled`, `session_id`, `nickname`, `file_name`, `pid`, `proc_start`, `rex_session`, `block`, `mark`, and for a compact `task`, `tokens`, `expect_idle`, `owner_asked` |
| `typed` | `evidence`, and for a compact `task`, `tokens` |
| `sent` | `evidence` after typing |
| `confirmed` | `new_session_id` for a clear |
| `held` | `stage` (`before_typing`, `after_typing`), `reason`, `evidence`, `by` |
| `failed` | `stage` (`after_typing`, `after_enter`, `confirm`), `reason`, `by` |

Unsettled: `planned`, `typed`, `sent`, held after typing, or failed and not settled by resume. It holds the session's
other tidies, its shutdown and its `done`.

## The `maestro shutdown` record

Queue rows, kind `shutdown`, ids `sN`. The target lock is held from the checks to the last step.

| `step` | fields |
|---|---|
| `requested` | `session_id`, `nickname`, `pid`, `proc_start`, `rex_session`, `block`, `confirm`, `mark`, `by: shutdown`, `reboot: true` (from `shutdown --all`), `unasked`/`cite` |
| `held` | `stage`, `reason`. At `checks`: `failures`, `failure_keys` (settled). At `after_close` or `confirm`: may have closed, not confirmed |
| `failed` | `stage` (`before_close`, `close`), `reason`: nothing ended |
| `ended` | the close went through, or Rex no longer lists the block |
| `confirmed` | the process and its session file are gone |

After `ended` it waits up to 10 seconds for the process. At most one close.

## The `maestro launch` record

Queue rows, kind `launch`, ids `lN`:

| `step` | fields |
|---|---|
| `requested` | `session_id`, `name`, `topic`, `label`, `rex_session`, `rex_session_label`, `cwd`, `text`, `message`, `words`, and when given `issue`, `model`, `model_by`, `effort`, `effort_by`, `idle`, `unasked`, `cite`; `by: launch` |
| `started` | `block`, `window`, or `evidence.found_by: label` |
| `confirmed` | `pid`, `proc_start`, `evidence`: session file with the UUID, name, cwd, a live process of the file's start time, and the block reporting Claude Code with that pid |
| `held` | `stage`, `reason`: may have started, not confirmed. Holds the name |
| `failed` | `stage` (`before_run`, `run`, `confirm`), `reason`, `evidence.screen` |
| `ended` | started and ended before it was confirmed |
| `window_labelled` | as for a naming |

One `rex run` per request, no retry, under `queue.jsonl.launch-lN.lock`. The confirm waits 15 seconds. A launch that
ends `confirmed`, `held` or `ended` writes a work-log line, kind `launch`: `- 2026-11-14T17:00:00Z launch: l4 Milo
(api#1234 price zones) on opus/medium (table)` (or `on the owner's own settings`).

## The `maestro name` record

Kind `naming` (`fold_namings`). Steps: `requested`, `typed`, `sent`, `renamed`, `labelled`, `confirmed`, `held`
(`before_typing`, `after_typing`), `failed` (with its stage), `repairable`, `cleared`, and `window_labelled` (`set`,
`unchanged`, `by_hand`, `skipped`, `failed`). A `renamed` naming makes the old name an alias.

## The `maestro name` allowlist

```
REX_NAME_PATTERNS          REX_FLAGS inside, run_rex_name_write only
  send -s S -b B --autostart=false --timeout=10s -- /rename NAME
  send-key -s S -b B --autostart=false --timeout=10s enter
  block rename -s S --autostart=false --timeout=10s -- BLOCK EMOJI_NAME[ · TOPIC]
REX_WINDOW_PATTERNS        REX_FLAGS inside, run_rex_window_write only
  window rename -s SESSION_ID --autostart=false --timeout=10s -- WINDOW_ID EMOJI_NAME
```

The relay's runner refuses `/rename`, and the name runner refuses anything else.

## The Acting unasked (`--unasked`) record

The action's own row carries `unasked` and `cite`: a relay's `requested`, a `settled`, a launch's or shutdown's
`requested`, an engagement's `state` row with `done`, or an escalation's `planned`. A rerun's record is the release
ledger's `rerun` field and its log line. Then one work-log line, kind `unasked`: `- 2026-11-10T17:00:00Z unasked:
continuation relay Ada (cite: e1.t2)`. A shutdown logs only when its close ran; an escalation once its close went. A log
failure goes in `unasked.log_error`. Each command's JSON adds `unasked` (`class`, `cite`, `entry`, `log_error`), and its
`line` ends e.g. "Unasked (common next step: api#1234 deployed, worktree clean)."
