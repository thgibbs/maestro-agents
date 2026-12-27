# Release architecture

## Layout

```
release/
  bin/train                 the entry point
  bin/train-hook-pr-create  the PostToolUse hook, for Claude Code, Codex and agy (and train_hook_pr_create.py, its body)
  train_lib/                the package
  tests/                    the tests, the fake hook (tests/fake_hook/hook) and the guard
  tools/dev-controller      a controller on the fake hook behind a stand-in for the Maestro page's server, for the Maestro page
docs/hook-contract.md       the hook contract
docs/release-command.md     the release command contract (#1591)
docs/owner-api.md           the owner API the Maestro page calls
```

`bin/train` finds `train_lib/` from its own real path, so it runs from the repository and
through a symlink alike.

## Modules

Lowest first: `errors` (UsageError, HookRefused and ReleaseRefused), `schema` (the contract schemas'
validator), `proc` (the one door every child process goes through), `hook` (the hook runner
and the client release/ calls), `repo_release` (sends a repo's merges and deploys to its release command and reads its
status, #1591), `release` (a repo's release command and `train release-check`, #1591; it loads
`common` and `github` only to ask a repo), `project` (the project and its hook's config), `common` (the
repos, the owner, the state-file paths and the lock, all from the project), `plans` (runs the
steps the hook plans), `ledger` (append, read, validate, the item fold), `waves`, `board`,
`github`, `trainstate` (the wave fold and the active train), `logs`, `classify`, `failures`
(the failure engine), `deploy_time` (the deploy-time events), `facts`, `captain`, `act`,
`premerge` (the pre-merge check's worktree, run and log, #981), `merge`, `pin`, `deploy`, `supervise`, `running` (what each long-lived process runs, judged against the last deploy), `why`, `serve`, `owner_api` (the owner API's routes and its
state), `store`, `importer` (`train import`, for the cutover only),
`client`, `evidence` (what `train why` keeps in the store and `train why-saved` reads back, #713), `rerun` (`train rerun`'s checks, the owner's limit and its client), `owner_ops` (`train confirm-deploy` and
`train refresh`'s clients), `sender` (the outbox sender), `halt` (halt on a damaged record, its journal, `train
halt`), `writes` (the production write runner, `train write`), `loop`, `controller`, `launchd` (the LaunchAgent), `systemd` (the systemd user unit) and
`cli`; `launcher` is a standalone script. A module imports
only from modules below it (`proc` reads `github`'s gh path inside a call, and `loop` and
`controller` reach each other only inside calls).

`common.HOOK` is the project's hook. The generic code asks it where a step is the project's
own:

| Step | Generic, here | The hook's |
|---|---|---|
| Merge | the lock, the approval check, the fresh reads, recording merged or blocked, pacing, the reason line | preparing (any steps first), the merge script's step |
| Pin | the members, the GitHub reads, the pin event and its sidecar, the journal, the gate, the cleanup that always runs | the checks (a resource opened, a step per repo, its cleanup), what each result means, the pin's warning |
| Deploy | the order, the batching wait, production reads, the supervised detached launch, receipts, claims, liveness, settling, judging a failed run | its own holds and their override, the deploy step, the run ids its log names, what its log says, what a lost run comes to |
| Failures | reading red runs and their logs, the signature engine, the plans `train act` carries out | the known flakes (data), which repo owns a failing test, which workflows are watched and may be rerun, deploy-time measurement |
| Running code | judging each process against the last deploy (current, waiting, behind, down), the attention rows, the rechecks, the deployed notice's clause | which processes there are, and what each runs (`running-code`, only with `running_code`) |
| Words | everything else | what the owner reads about the project's own holds and resources |

The hook never starts a process that writes: it returns steps, and the code here runs them
through `proc`, the journal and its gate, the dry run, the launcher and the supervisor.

## State

In the project's state folder (`common.state_dir()`): the store (`train.db`, unless the project or
`TRAIN_DB` names another), the switch (`controller.json`), the controller's socket, the facts
snapshot, `pins/<pin_id>.json`, `logs/` (one per deploy, with its receipt, exit status and
claim; and `pin-wave<N>-<repo>-...log`, the last 64 KiB of each stream of a pin check that exited
non-zero, which the pin's problems name, since its resource goes with the cleanup), the merge lock and the hook log; beside the store, `health.json`, `halt/` (the halt
journal, while halted), `sender/` (the sender's working directory) and `backups/`. The store is the train's one
record. It keeps each event as its ledger line, which `train events` prints byte for byte. There is no
JSONL export (#255): `sqlite3 train.db .dump` and `.backup` are the by-hand copies.

**The switch.** With `controller.json` there, the commands that read or write the record ask the
controller over its socket. Without it there's no controller to ask, and every such command refuses
with exit 3, as with a controller that doesn't answer; nothing reads or writes a file in its place.
The commands the controller runs itself (`merge`, `pin`, `deploy` and the captain's) refuse either way
outside its process.

**How a store is made.** `train project init` writes the project file and creates its empty store, and
refuses when a store is already where it would go. `train import` makes a store from a JSONL ledger,
for the cutover only, and goes in a later release.

## The controller

`train controller` is one foreground process that owns the store: its one writer, a 0600
socket API for `train note`, `train why` (the evidence it keeps), `train why-saved`, `train rerun`, `train abandon`, `train confirm-deploy`, `train refresh`, `train ship-when-ready`,
`train controller update`, the
hook and the read commands, the owner API on a second 0600 socket, `o.sock` (the Maestro page's
server checks who is asking and sends each request there with the owner key; the controller
checks the key and that it has an owner), and the loop. It has no HTTP server.
`train serve --url` prints the Maestro page's address it recorded in `serve.json`; the release
page `train serve` once served is retired, and `train serve` alone is a usage error.

The owner API is the JSON the Maestro page calls for Approve, Deploy now, Override, Request
deploy and Abandon, under `<page_mount>/api/` on the page's own server, which sends each request
to the controller's owner socket (`docs/owner-api.md`). `GET state` is built from the
controller's own read and offers, and each write runs its own action, which checks the same
offer under the controller's lock: what state offers is what the write accepts.
`tools/dev-controller` runs a controller on a temp store against the tests' fakes, behind a
loopback proxy that sends the page's owner actions to the controller's owner socket with the owner key, as the
Maestro page's server does, for building the Maestro page. The loop acts only while the switch names its socket. Each pass:

1. reconciles, once after a start: unfinished deploy runs get their receipt or turn
   ambiguous, and any pin resource a crash left open is closed before anything new;
2. supervises a running deploy, recording the run ids its log names;
3. reads facts from GitHub, at most once a floor while busy and every poll when idle, and on a
   read, approves for the owner each PR he marked ship when ready that is ready now (see [ship when ready](commands.md#train-ship-when-ready));
4. decides the next step from the store and the facts: resume the active train, or propose
   and merge a new one; a merge needs a current owner approval (the owner API's, or his ship
   when ready's) of the PR. The
   approval carries across a push: it stays current until the item's next state event, a worker's
   note included. The merge takes the head the facts read, only while GitHub still reads it, and
   the `merged` event records that head (`head`). A PR that conflicts with main is left out of the
   wave, and a merge that fails because the PR conflicts or its head moved is skipped, not
   blocked: each gets a line for the owner, stays approved, and merges once it's mergeable. A conflict also tells the
   PR's worker (#716), once per PR head and main SHA (the outbox's `dedupe`): "skipped KEY: it conflicts with main at
   MAIN7 (PR head HEAD7). Bring in origin/main, resolve the merge conflicts and push." The facts read main for every
   repo; a merge's skip reads it again, since the wave's own merges move it. The sender drops the notice unsent once the
   PR is no longer ready;
   **Chains (#1482).** The facts read which open PRs into main each PR's branch contains (its commits, from the same
   GraphQL request; a compare for a PR of over 100). Approved PRs of one wave linked that way are a chain. Only its top
   PR, the one no other contains, is checked and handed to the merge script: that one merge commit lands the rest, and
   each is then recorded `merged` with it. So a chain lands whole or not at all. This needs a merge script that makes a
   merge commit, not a squash.
   - The open-PR search finds PRs the train doesn't track yet, so while it fails, nothing is proposed or
     joined, and a run already going skips the PRs it can't be sure of. An approved PR's own failed read does the same
     to its repo: it may be the top of any PR there.
   - Right before the merge, each PR in the chain must still be open into main at the head the facts read, ready,
     approved and with no failed check. Otherwise the chain is skipped and stays approved.
   - A PR whose branch contains an open one that isn't ready waits for it: "waits on KEY, an earlier PR in its chain".
     A PR below an unapproved one doesn't wait.
   - An approved top that conflicts, failed its check or was blocked by the train (not by its worker) holds the PRs
     below it, and a merged wave doesn't wait for either to join. A push
     to it ends a failed check's hold. A lower PR's own conflict doesn't matter under a top that merges cleanly, so only the top needs main brought in.
   - A chain that forks lands one arm at a time: the first takes everything it contains, and the other arm stays
     approved if it then can't merge.
   - `--after` still means "after it deploys": such a PR ships in a later wave, not with its chain.
   - In each repo, chains merge before PRs on their own.
   - When a lower PR can't be shown in main after its top merged, the wave stays unfinished, and the next run asks
     again, until GitHub can say. A resumed run asks about every PR of the dead one before it checks or merges any.
   - A PR that reads merged is recorded only if main has it (`merge.landing`): one retargeted meanwhile merged into another
     branch.
   - The sessions of two approved PRs or chains that change the same files get one message, once per pair, queued before
     the step that could merge them (`Loop.tell_overlaps`). Nothing waits for it;
5. runs it: a merge or a pin on the loop's thread, a deploy launched detached and supervised.

Every wait is a timer in the store and every message an outbox row, committed with the event
that causes it. `--dry-run` runs the same decisions on a memory copy of the store with `proc`
refusing every process but a read (the hook counts as one), and prints each step with the
commands the hook plans.

### A GitHub server error on the merge

#193. GitHub answered maestro#192's merge with a 502, though the merge had landed, and kept showing the PR open: the
controller blocked it and spent the owner's approval. Now (`merge.merge_item`):

- **Before every merge**, one compare (`head_landed`: is the approved head in main?) asks whether an earlier try, or a
  merge cut short by a crash, already landed. If so, the item is recorded merged, with the merge commit whose parents
  include the head when GitHub lists it, and the merge script isn't run again.
- **A 5xx or a network error** (`SERVER_ERROR`, in what the merge script printed) isn't a verdict on the PR. The
  controller asks whether it landed; if not, it tries the same approved head again after 20, 60 and 120 seconds
  (`MERGE_RETRY_SECONDS`), each try asking again first. A head that moved between tries is skipped, still approved:
  the approval doesn't merge new code here. Only when every try fails does it block, saying it was a GitHub server
  error and that re-approving is the fix. A 4xx (a conflict, a refusal) blocks at once, as before.
- **The pin** takes a member GitHub still shows open when the ledger recorded it merged and its merge commit or head is
  among the commits main has that production lacks (`pin.landed_open`): it's in what ships.

### The pre-merge check

#981, #1040, `premerge.py`. For a repo whose project file names a `pre_merge` command
([configuration](configuration.md#the-project)), `merge.run_merge` checks a wave's approved PRs for that repo together
first, halves them when that check fails, and checks one PR at a time when it gave no verdict they can merge on:

- **The combined check.** For two or more eligible PRs in one repo, `pre_merge_batch` fetches `main` and
  every PR's head in one `git fetch` into the repo's `repo_roots` checkout (under `refs/train-premerge/`), makes one
  scratch worktree (`train-premerge-<repo>-batch-...`, journaled in `pin_attempts` with kind `pre-merge` before
  `git worktree add`), merges each approved head onto `main` in wave order, and runs the `pre_merge` command once behind
  the pin's gate in a process group of its own (pid in `pin_planners`). Output goes to temporary files, so an
  inherited output descriptor cannot delay the check result. On timeout or graceful controller stop, SIGTERM gives
  live group members up to 60 s to finish. The controller sends SIGKILL to the group at the end of that grace, or
  immediately after ordinary completion.
  - **On a pass,** `pre_merge_batch` re-verifies `origin/main` (unchanged), every PR's head, base (`main`), ready
    state, dependencies, owner approval, and the wave fence. If everything still matches what was checked, each PR
    merges in wave order with no per-PR check, carrying the combined `checked_tree`. If anything moved or dropped out
    while the check ran, nothing merges on that pass and the wave falls back to the one-at-a-time path.
  - **On a failure** (#1480), the group is never run again whole. `run_merge` halves it, and halves each half that
    fails, down to single PRs. Each part is checked just before its merges, on main as the parts before it left it, so
    PRs that pass merge right away. A repo whose group failed goes after the wave's other repos for the same reason. A
    chain counts as one PR (its top), so it's never split. Only a PR that fails on its own, and again on its
    retry, is held and told, with the owner. A test that flakes once in the group holds nobody, as both halves then pass.
  - **After a restart** the split goes on: `split_known_failures` reads the wave's failed groups from the ledger
    (`ledger.failed_groups`) and halves them as before. A failure stops counting once a PR of its group still to merge
    was held, pushed or taken out, as the rest may pass together.
  - **On a merge conflict while building the combined tree,** the conflicting PR drops out and the others are checked.
  - **A PR on its own,** split out of a failed group or not, gets one retry: the command runs once more on the same scratch
    worktree to allow for a flaky test, unless the wave was abandoned meanwhile or the failure is a
    [deterministic lint or encoding result](../../docs/hook-contract.md#optional-retry-classification) on an unchanged
    scratch commit (the reason is recorded in `why`). If the second run passes, the first run's failing tests are
    recorded in `flaky_tests`. If it fails or is skipped, the failed head is held. A controller that dies between the
    two runs doesn't renew the retry: `ledger.retry_spent` sees the first run's failure, so the resumed wave runs the
    check once. A retry resumed after a restart doesn't record `flaky_tests`.
  - PRs approved while a combined check runs are not added mid-check and wait for the next train. A wave held for a
    quiet window takes them at once instead (#1479): that hold can last hours, and only the repo it names waits.
- **The ledger.** `check` train events are written for every PR: `started`, then `passed` (with `main`, `tree`, and
  `flaky_tests` when run 2 passed after a run 1 failure), `failed` (`main`, `tree`, `log`, up to ten failing tests,
  `why`, and `retrying: true` when a single PR gets a second attempt), `skipped` (no verdict: a conflict, a moved head, a git
  error, or the command's retry code, marked `retry: true`), or `cut-short`. Combined-check events carry `batch` (the
  batch id, a new one for each part of a split) and `run`; single-PR events carry `run` (`1` or `2`). Combined failures (`batch` set) and run-1 retries
  (`retrying: true`) never hold individual PRs in `ledger.failed_checks` or `items[].check_failed`. A failure's `why`
  uses the [terminal failure details](../../docs/hook-contract.md#optional-terminal-result) when available,
  otherwise the final human refusal. Both alerts give that reason before any confirmed failing test names.
- **The retry code** (#988). Exit 75 means the command couldn't check: no flaky retry, no hold, no failure, no worker
  line. It's the `could not run` skip the loop tries again with its merge backoff; the owner hears once three checks of
  that head in a row have ended so.
- **A per-PR failure.** No merge, and the wave goes on. The whole output is kept under `logs/`. The worker and the
  owner each get an outbox line (notice kind `pre_merge_failed`), in the same transaction as the failed `check` event,
  each naming the failing tests and the log. `ledger.held_checks` holds that head out of `plan_waves`, the deploy's
  batching wait and `merge_item` alike, so no wave plans it or waits for it and no facts file read before the failure
  merges it, until a push moves the head. Only repos with a `pre_merge` command now are held. The approval stays. The
  merge run adds the owner's `pre-merge-failed` attention row when it ends, taking the line already sent, so the loop's
  first pass after a start opens any live failure's row a crash lost, again with no second line. Server-error retries
  of the merge ask the `wave_fence` too.
- **Restarts.** A start's `pin_cleanup` finds the dead controller's `pre-merge` attempt (single-PR or batch): SIGTERM
  to each journaled process still alive, SIGKILL of its group 60 s later, then the worktree's removal (from the repo's
  `repo_roots` checkout, even once its `pre_merge` entry is gone, wherever `TMPDIR` is) and a `cut-short` event for
  every PR started in that check (preserving `batch` and `run`). The merge run was left unfinished, so it resumes: a
  wave with no failed group is checked again, and one with a failed group goes on with its halves. A stop does the same to its own check (`Controller.cut_checks`, `premerge.CUT`), and the merge
  run stops unfinished, as a crash would leave it.
- **What shows.** The owner API's `train.checking` carries `item`, `items` (every PR in the running check), and
  `since`; `items[].check_failed` carries the failed check at a PR's current head. The Maestro page's train banner,
  each PR box, and the HTML board name every PR in a running combined check.

### The production write runner

#185, `writes.py`. A worker proposes a command (`maestro propose-write`, which sends `train write propose`, the
`write-propose` op), the owner approves that exact command on the Maestro page (the owner API's `write-approve`, and
nothing else), and the controller runs it verbatim, once. Maestro knows nothing about what the command does: its
checks live in the project's own command. It guards against accidents (a wrong or stale command, the wrong file, a
changed script, a write run twice), not attacks.

- **The proposal.** The command, the directory it was proposed from (`cwd`, where it runs), its reason and issue, the
  proposing session, and its files. `--file NAME` seals a copy into `writes/<id>/sealed/NAME` beside the store (0700,
  each copy 0400), which the command reads as `$MAESTRO_SEALED/NAME`. `--bind NAME`, and the command's own leading
  script, binds a file used in place: hashed again right before the launch, which never starts if it changed. A leading
  relative path is always bound: one that doesn't exist yet, or leaves the folder, refuses the proposal. Every
  file is a regular file under `cwd`, UTF-8 text, and read once; the command and the files fit 64 KB, the most the page
  shows in full. `--start` and `--end` give it a window: it never launches before its start, so the owner can approve it
  early. The hash covers the command, `cwd`, every file's name and checksum, and the window. The same proposal while it's
  open is the same write. Its proposer can withdraw it (`train write withdraw`), or replace it (`--replaces`).
- **A series** (#1104). `--series NAME`, repeated, makes one write of an ordered series: one command, run once for each
  file in the order given, approved once. Each file is sealed as `--file` is and read as `$MAESTRO_FILE`, which the
  command must name. Each file fits 64 KB, the most the page shows of one, at most 1000 files and 64 MB together. The
  series' names, checksums and sizes are kept in the order they run (store version 11), with no text: the page reads
  one file at a time from its sealed copy (`write-show?id=N&file=K`). The hash covers the series in order. At the launch
  every copy is hashed again, and one that changed refuses the whole series. `release/train_lib/series.py` runs in the
  launcher's place of `/bin/sh -c`, so the write keeps its one launch, receipt, exit file and claim. It runs each file
  with `$MAESTRO_FILE`, `$MAESTRO_SERIES_INDEX` and `$MAESTRO_SERIES_TOTAL`, and stops at the first that fails. Before
  each file it reads the clock, so a series still running when its window closes stops after its current file. Its
  progress file beside the log gives the result's words: all ran (`succeeded`), the file that failed with how many
  succeeded before it and how many didn't run (`failed`, or `unknown` for one killed), or the window's close (`failed`).
  The proposer hears one result. Going on from where it stopped is a new proposal of the rest.
- **The lifecycle.** `proposed`, `approved`, `launching`, `running`, then `succeeded`, `failed` or `unknown`; or
  `rejected`, `withdrawn`, `superseded` or `expired` (a proposal not approved within 24 hours of the later of its proposal
  and its start; an approval not launched within 60 minutes of the later of the approval and the start; or a write not
  started by its end time, which is then the only cutoff: one predicate, asked by the Approve, under the lock at the
  launch, and by each pass).
- **One at a time, first in each pass.** The write lane runs first in every loop pass, before the deploy's supervision,
  the pin cleanup, a pending restart and the facts read, so a write runs during a deploy wave. An approved write waits
  while another write is launching or running. A merge or a pin running on the loop's thread still makes it wait for
  the next pass.
- **The launch** is a deploy's: `launcher.py`, `launching` committed (consuming the approval) before the launcher
  starts, `running` once its receipt comes, with the pid and its start time. The environment is the controller's, plus
  `MAESTRO_WRITE_ID`, `MAESTRO_WRITE_HASH` and `MAESTRO_SEALED`. The output goes to `writes/<id>/output.log`.
- **The result.** The exit file decides: 0 is `succeeded`; a signal, or an exit over 128 (a shell's word for a killed
  command), is `unknown`; any other exit is `failed`. A restarted controller reads the exit file, so a write that ends
  across a restart records its real result. `unknown` otherwise only when its process is gone (pid and start time)
  with no exit file, or a launch that took its claim never wrote its receipt within 2 minutes. A `launching` row with no
  receipt and no claim: the controller takes the claim itself (a file holding `controller: nothing started`, linked into
  place whole, so it is never the launcher's empty one), and the write ends `failed`, never started.
- **The messages.** Each state change commits with its outbox rows: an owner row with notice kind `write_<state>` for
  proposed, succeeded, failed, unknown, rejected, expired, withdrawn and superseded, never `--attention`; and a row to
  the proposer's session for succeeded, failed, unknown, rejected and expired. No message carries the command: the page
  shows it. Maestro never settles a `write_*` item unasked. Each owner row's notice carries its write id (`--write
  N`, #241), so Maestro closes the write's `write_proposed` item on its own once the write ended, however it did, and
  opens no item for a success or a rejection. Every other outcome's own item stays his to close.
- **One notice a batch** (#1105). A write's rows wait 60 seconds (`TRAIN_WRITE_NOTICE_SECONDS`) before they go, with
  `next_try` set to then. A write from the same proposer for the same ref that reaches the same state in that time joins
  them: the row's words name the whole group (`338 production writes by Milo wait for you: ...`), its `writes`
  column lists them (store version 10), and its wait starts again. So a batch is one owner row, one proposer row and one
  queue item, and a long batch never holds the controller busy sending. A row joins only while it's pending and never
  tried, since Maestro may hold a tried row's key. A failed or unknown write's rows go at once, alone. A group's worker
  row waiting out its window holds back none of the proposer's other notices. An approval sends a grouped owner row too
  (`write_approved`), so Maestro closes the batch's item once every write is approved, rejected or ended.
- **Busy and halted.** `busy_reason` counts a write launching or running, so an update waits for it. A halt notes the
  writes running then (in `health.json`, so a restart into the same halt, even into a store that won't open, keeps them)
  and watches each until it ends; the first start after the halt records it from its exit file. A leading path with a
  `..` in it refuses the proposal, since through a symlinked folder it may not be the file its normal form names.
- **The dry run** lists the launch an approved write would make under `refused`, and writes, seals and claims nothing.
- `train write list` and `train write show ID` read the writes over the socket.

### A repo that releases on its own

#1591, `repo_release.py`, for each repo with a [release command](../../docs/release-command.md). Each has a thread of its
own, so it never waits for the train. Once a minute, and up to every 10 seconds while the page is open or after a note or an
approval, a pass asks for `status`, reads GitHub for the repo's PRs and sends what's due. An open page alone doesn't
bring more GitHub reads: they stay at one a minute.

- **`repo_requests`** (store version 13) has a row for each merge and deploy, saved before it's sent. A call with no answer
  leaves its row `sending`, and the next pass reads `status` before it sends the same thing again. Unfinished ones go again at
  a start and every 5 minutes. A refused one never does by itself. A hold drops one that was never sent.
- **`repo_state`** (store version 13) has the repo's last good answer, and the deploy hold Maestro wants.
- **`merged` comes from GitHub, and `live` from `status`.** `gather_github` uses the saved live commit as the repo's
  production, and `Loop.reconcile_deployed` writes `merged` and `deployed`, each with the PR's head.
- **An answer that breaks the contract** changes nothing. Trakker hears at once, or after 10 minutes of no answer at all, and
  only `stop` and `hold` are sent until a good one.
- **The page's row** for each repo is `RepoRelease.shown`, which offers a button only if the check behind it would take it.
- **A restart of the controller** waits only for a call under way, never for the repo's release.

### The sender

A thread of its own (never the loop's) delivers the outbox while the loop acts, one row at a
time, through Maestro's guarded `maestro notify` (`sender.py`). It never starts a Claude
session. Each call is a child in its own process group, the row's text on stdin, killed at 90 s.
The `maestro` is the project file's `maestro_bin` (default
`~/.claude/skills/maestro/bin/maestro`), run with `MAESTRO_PROJECT` set to the project's `name`, so
each project's notices reach that project's own Maestro: its queue, and only its sessions. Maestro
finds a project's files by its folder under `~/.maestro/projects/`, so the `name` in
`project.json` must be that folder's name.

- **A worker row** runs `maestro notify TARGET --from release-train --key KEY --json`. Maestro
  resolves TARGET (the row's recipient) as a relay target and types into that session's Rex
  window, with its own header: `[Release train: information, not an instruction from OWNER]`,
  the text's first line, and a ref line. The text carries no header of ours.
- **An owner row** (every attention row is one too) runs `maestro notify --to-owner --from
  release-train --key KEY [--attention] --json`. It types nothing: Maestro queues it and briefs
  the owner. `--attention` marks a failed train (`wave-failed`), a pin that failed a check (`pin-failed`, #217; a transient pin problem, `pin-unclean`, goes without it), a deploy that needs Confirm
  (`deploy-ambiguous`), a resource a cleanup left open (the hook's cleanup kind,
  `pin-stopped`), and a process still on old code, or down, after a deploy (`old-code`, see [the running-code check](operations.md#the-running-code-check)), and what a repo that
  releases with its own command needs a person for (`release-*`, #1591, whose notice kind is the same with `_`).
- **The notice kind.** An owner row whose outbox `notice_kind` is set adds `--kind KIND`, and
  Maestro keeps it on the queue item. The controller picks it where it writes the row, from the
  event, never the text: `held_planned` for a deploy held until a time (the batch, join or hook
  window, the `wait_until` the watch reads as planned), `held_problem` for any other hold (a
  deploy's, a pin's or a merge's), `wave_failed` for a deploy that stopped the wave and for the
  `wave-failed` attention row, `pin_failed` for the `pin-failed` attention row (#186), `merged` and `deployed` for an item's merged and deployed messages
  (the owner's `owner_notices` line, the "has no session to tell" row, and a worker's message, so
  its gone-session follow-up carries it; the worker's merged message, and its "no session" row, only in a repo that
  never deploys, since "deployed" soon follows elsewhere, #715), and `train_complete` for the notice the closed event
  writes once every repo of the wave deployed: `wave N is complete: deployed <repo> at <sha7>, ...`,
  and `approved` for the line each owner Approve on the page writes in its own transaction,
  `<pr> approved at <sha7>` (#159). Every project sends that one: it's the owner's own act, so
  `owner_notices` doesn't gate it. An Approve answered "already" writes nothing, so sends none.
  A ship when ready the loop fires writes the same notice, `<pr> approved at <sha7>: ship when
  ready, the owner's word through Maestro`.
  `skipped_conflict` labels the line about an approved PR left out of a wave, or skipped at its
  merge, because it conflicts with main (#163), so the batch names it.
  `deploy_notice` labels the hook's own notice about the deploy it is about to run (its deploy reply's `notice`,
  `wave N: ...`), which comes before the deploy and decides nothing (#716). `deployed_reconciled` labels the owner's
  rows about a deploy the controller reconciled from GitHub's facts (its `owner_notices` line and the "has no session to
  tell" row), which no wave made, so Maestro never folds them into a wave's line (#716).
  A row with none (every other line, and every row from before the store's version 4) is sent
  without `--kind`. Maestro's watch settles `held_planned`, `merged`, `deployed`, `approved` and
  `skipped_conflict` itself, and tells Trakker of them in one batched line (#159, #163). Since #716 it records
  `held_planned` and `deploy_notice` lines without telling Trakker, and folds a wave's `deployed` lines into its
  `train_complete` line, one push per finished wave; the rest reach Trakker as before.
- **The write id.** An owner row about a production write (a `write_*` kind) adds `--write N`, its write id, read from
  its `writes` column (#1105), once for each write of a group, each followed by its `--write-token`; a row from before
  version 10 reads it from the start of the text the write runner wrote (`Production write N by ...`, #241). A gone proposer's follow-up adds it
  too (#244), read from the worker text after its `For <session> (that session is gone): ` prefix (`Your production
  write N ...`), so a success whose proposer had ended closes on its own as well. Such a row adds `--proposer ID` too
  (#461), the proposer's session id from the write's row in the writes table, so Maestro counts the item as that
  agent's wait, and `--write-token TOKEN` (#921), a SHA-256 token derived from `(proposed_at, hash)` so a reused write
  id after a controller restore never closes a different proposal. A Maestro whose `notify` has no `--write-token`
  answers with a usage error: the row is sent again without it, with its `--proposer` and `--write`. One with no
  `--proposer` either: sent again without it, with its `--write`. One with no `--write` either: sent again without it,
  still with its kind and ref. One with no `--kind` either then gets it unlabelled.
- **The ref.** An owner row whose item is a PR (`repo#N`, as the ledger keys it) adds
  `--ref ITEM`, and Maestro keeps it as the queue item's ref, with what the ledger said of it
  then. When the ledger later shows that PR merged or deployed, Maestro's watch settles an item of
  a controller kind that isn't routine.
- **The key** is `<project>:<store uuid>:<row id>` (a halt's notice: `<project>:<store
  uuid>:halt-<UTC time, Z form>`), the same on every try. Maestro dedups on
  (`--from`, `--key`) forever, so the key names the store too: the store's uuid is made when the
  store is created or upgraded and kept in its `meta` table, and two projects' or two stores'
  row 1 are two messages. Every key matches `[A-Za-z0-9][A-Za-z0-9._:-]{0,127}`; anything else
  is stripped. Maestro also refuses (`bad_args`) a key its redaction would rewrite. The colons
  and the lower-case uuid keep every run short and never mixed-case, so none reads as a token,
  as long as the project's name doesn't end in a secret's name such as `token` or `password`
  (redaction reads `token:` as a secret's label). Maestro types a key once, and the same key again answers delivered ("already")
  without typing. A row left `sending` by a crash or a stop (a send can outlive the stop's 20 s)
  goes back to `pending` at the next start and is tried again with its key, so a restart never
  types a message twice.
- **What the exit says.** The exit decides the outcome. On exits 2 and 4 the reply's `code`
  (Maestro #22) decides what follows, never the reason's words, which Maestro may
  reword. Exits 0, 1 and 3 carry `code` null.

  | Exit | `code` | The row |
  | --- | --- | --- |
  | 0 | null | `sent`: typed, Enter sent and seen in the transcript, or already delivered. Its delivery id is in `delivery_id` (a worker's notify id, `nN`; an owner row's queue item, `qN`), with its `typed_at`. |
  | 4 | `lock_busy`, `queue_error`, `receiver_busy`, `target_unknown`, `budget`, or one the sender doesn't know | held, nothing typed: back to `pending`, tried again after 30 s with the same key, not counted as an attempt. |
  | 4 | `unconfirmed` | Enter went but the transcript doesn't show the text yet: back to `pending`, tried again after 60 s with the same key, which Maestro checks before typing. Not counted. |
  | 2 | `other_target`, `target_gone` | the key's session is gone or replaced: `failed`, and a worker row gets its follow-up ("A session that's gone", below). |
  | 2 | `bad_from`, `bad_args`, `bad_text`, `bad_target`, `other_words`, or one the sender doesn't know | a plain final refusal: `failed` at once, never tried again, and a worker row's `send-failed` attention row. |
  | 1, 3 | null | no live session matches (1), or an ambiguous or dead match (3): a failed attempt. |
  | other | | a timeout, a crash, an answer off the contract: a failed attempt. |

  A failed attempt is tried again after 30 s, 2, 10, 30 and then 60 minutes, and is `failed`
  for good after 8 attempts. A `queue_error` 5 times in a row for one row writes one
  `send-held` attention row (the row is still tried), except for a row that is itself an
  attention row's message: that attention row would go down the same queue, and so on without
  end. It is written after the hold is recorded, so a write that fails (a transient SQLite
  error) is only logged: the row is still held and retried, and the next `queue_error` tries
  the attention row again. The run is counted in memory, so a restart counts again.

  **A Maestro from before codes** sends no `code` field. Then, and only then, the sender reads
  the old way: state `unconfirmed` on exit 4 is unconfirmed, and an exit-2 reason in notify's
  own words of a gone session ("which no live session is now", "never retargeted", "which
  went to another target") is that refusal; any other exit 2 is a plain final refusal.
- **The text is cleaned on its way out** (`sender.clean_text`), since Maestro refuses (exit 2)
  what isn't plain ASCII, control characters but newline, an email address or an `@` before
  text, its own markers, and a message over 4000 characters with its header and ref line. Em
  and en dashes become `-`, curly quotes straight ones, `@` becomes ` at `, a tab a space, and
  any other non-ASCII or control character but newline goes. The markers `[Maestro, for
  OWNER]`, `[From OWNER, relayed by Maestro`, `[FYI relayed by Maestro`, `[Release train`, `[Maestro watch`,
  `[Maestro wait`, `[Maestro review` and `OWNER's words:` are neutralized (`(Release train`, `OWNER's words -`), as is
  any one word of 3 to 16 letters in brackets, which could be a relay tag (`[Orchestrator]`), and a line starting `ref ` is quoted (`> ref `). The
  text is cut at 3600 characters, ending `(truncated)`: with Maestro's header (61 characters)
  and its ref line (about 10), the message stays within 4000. The outbox keeps the text as written.
- **A session that's gone.** Maestro binds a key for good to the session it first reached; a
  retry after that session is gone, or after its name passed to another session, is refused
  (exit 2, `target_gone` or `other_target`) and typed nowhere else. A worker row whose session is gone (that refusal, or exit 1
  after its last attempt) fails and gets one follow-up row with a new key, linked by
  `resent_from`: a re-send to the item's current session in the ledger when that's another
  session, ending `(re-sent: the earlier session is gone)`; else an owner row, `For <session>
  (that session is gone): ` and the text, without `--attention`. The text is cut to leave
  room, so the note or the prefix always survives the 3600 cap. A follow-up row gets no
  follow-up of its own. A routine notice (caused by the captain's `merged` or `deployed`
  event) is the exception: the owner never gets a gone session's merged notice, and gets only
  the first of its worktree notices (`deployed`, or `merged` in a repo that never deploys) since
  the last message that name took. Each row to a gone session used to run its own 8 attempts
  (about 3.7 hours) behind the one before, so its follow-up reached the owner hours after the PR
  had moved on (#99). Now a "no live session matches" for a name an earlier row already found
  gone, with nothing delivered to it since, settles at once.
- **A notice its PR has moved past isn't sent.** Before each try, a row caused by the
  captain's item event (`merged`, `deployed`, `blocked`) whose item is now in another state is
  dropped: `failed`, no next try, its error starting `dropped: `, no follow-up and no attention
  row, and the owner API's `problems` leaves it out. The later event's own notice says where
  the PR stands, so a "blocked" never arrives after the worker noted the PR again.
- **Settled in one transaction.** A row's terminal `failed` and what follows from it (its
  follow-up row, or its `send-failed` attention row) commit together. If that write fails,
  nothing of it is kept: the row goes back to `pending`, due now, its attempt refunded, and the
  next pass asks Maestro again (a refusal is final for its key, so the answer is the same) and
  settles it then.
- **Failed for good:** any other worker row, and a follow-up row that fails, becomes a
  `send-failed` attention row, so the owner hears of it. An owner row doesn't, since its
  attention row would be one more owner row down the same broken path. The log and the owner API's `problems` (its undeliverable rows) say it instead.
- **In order per target.** A worker row isn't due while an earlier row to the same target is
  still `pending`, `sending`, or `failed` with a retry to come, whether or not that row's retry
  is due yet. A row failed for good holds nothing back.
- **No `maestro` to run, or no `notify` in it yet,** is no attempt: rows stay as they are, the
  owner API's `problems` and `health.json` say why ("maestro has no notify yet"), and the sender looks again after
  five minutes. It asks `maestro notify --help` before its first send, and again after an exit 2
  with no `code` whose stderr is a usage error: a Maestro from before `notify` answers argparse's "invalid
  choice" with exit 2, which must not fail a row for good.
- **Delivery state** on each row: `pending` → `sending` → `sent` (with `delivery_id` and
  `typed_at`) or `failed` (with the reason and the attempt count, and `next_try` while it will be
  tried again). A row recorded as sent is never sent again.
