# Release operations

## Diagnosis and recovery

### Failure handling

After each failure read the loop runs `train act` itself (`Loop.act`): it files a flaky-test
issue or comments on the open one, reruns a first unexplained failure once, messages the worker
whose PR clearly caused a legit failure (in a release run with a Trakker, it names that PR to the owner instead, according to [project configuration](configuration.md)), tells the owner the rest, and files a deploy-time
alarm. The classification and the plans are the controller's. The project's own data reaches
them only through its hook: the known flakes and `run_hold_pattern` through `config`, who owns
a failing test (and its issue's prefix) through `classify`, and how long deploys take through
`deploy-times`.

- **Budget.** The failure reads, and the act after them, run at most once a poll interval (600 s,
  `TRAIN_LOOP_FAILURES_SECONDS`), not on every facts read after a write; between them the facts
  snapshot keeps the last ones. `act` adds calls only for a plan with something new to do.
- **GitHub writes go through `proc`.** `gh issue create`, `gh issue comment` and `gh run rerun`
  are writes, so the dry run refuses each and lists it under `refused`.
- **Once.** Each run's plan is recorded (`seen-run`) before its first action and again after
  each one, and a worker or owner message goes into the outbox in the transaction of the record
  that marks it done: a restart neither repeats an action nor loses a message. A create whose
  record was lost is found by its title, with its body naming the run, and recorded, not filed
  again. A rerun is recorded with its `rerun` event, and GitHub is asked again just before any
  rerun: a run past attempt 1 isn't rerun.

### train controller ping

`train controller ping` asks the running controller's socket (the switch's, else `controller.sock` in the state folder,
or `--socket`) and exits 0 once it answers, a halted controller included: it runs, and the line it prints says it is
halted. With no answer it asks again each second for `--wait` seconds (default 10, since a controller launchd has just
started binds a moment later) and exits 3. It's the `running` check for a project's `train` service: `launchctl print`
only says the job is loaded, and a controller that refuses to start and is restarted every 30 seconds is loaded too.

### train controller update

A controller runs the `release/` code it started with. `train controller update` is its `update` op
(`Controller.op_update`): the controller records an update pending, in memory, and answers at once,
with what it's waiting on. Once it is quiet (`Controller.busy_reason`: no active train, no deploy run
launching, running or ambiguous, no pin attempt open, no outbox row sending, and asked on the loop's
thread between passes, so no step is in flight), it logs why and takes the same stop as SIGTERM, with
the same waits and cleanup, and exits 0. launchd's `KeepAlive` starts it again from the checkout, on
the new code. Busy, it looks again on every wake and at least every 15 s, and starts nothing new once
it is quiet. A controller that runs its own project's deploy is busy until that wave closes, so it
never restarts mid-deploy. Halted, only the deploys the halt still watches and its notice to the owner
count: the halt is stored, and the next start comes back into it.

Every Maestro deploy runs it for each controller on the machine: Maestro's own project's deploy step does
(`project/deploy-live`). While the update is pending, `health.json` says so (`update`: when it was asked, what it
waits on, since when), beside the controller's `pid` and the commit it started on (`code`), so a deploy's
running-code check can tell a controller waiting for its train from one that's stuck. With the switch off it refuses, like the other ops; with no
controller answering it exits 3; a controller started before the op answers "unknown op" (exit 2).
Either way that controller keeps its old code until it's restarted by hand.

### The running-code check

For a hook whose config sets `running_code` (Maestro's, #109), the loop asks `running-code` what each long-lived
process runs (`running.py`; `docs/hook-contract.md`, "running-code"): after each deploy, as the deploy finishes and
before its deployed events, at each start (against each repo's last finished deploy in the ledger), and then while
any process is waiting or behind, at least every 10 minutes. A process is current when it runs the deployed SHA
exactly, or a commit past it. Each one behind or down, once its time is up (2 minutes after the deploy for a page
server or forwarder; for a release controller told to update, until its busy work is done, at most 12 hours, or 15
minutes once quiet), is an urgent attention row, `old-code`, keyed by the process's name: raised once while it lasts,
and resolved when a later check finds it current or halted, or no longer names it. Each grace also runs from when the
process was first seen not current, so one caught mid-restart isn't raised at once, and no recheck runs while a deploy
run is open (the deploy's own check judges what it restarted). A check the hook can't answer is an `old-code` row too, for the
repo. Neither stops a deploy from counting. The owner's deployed notice (`owner_notices`) ends with what runs the new
code ("running abc1234: ...; updating once quiet: ..."); a requested deploy, with no item to carry it, gets the line
on its finish.

### Halt on a damaged record

The controller halts when `PRAGMA integrity_check` fails (at the start and hourly,
`TRAIN_INTEGRITY_SECONDS`), when the store's schema version is one it doesn't know or the store
won't open, when an events row fails validation, or when wave events contradict each other
(the import's checks). The rows and the wave history are checked at the start and on every loop
pass that finds events added, before anything else the pass does, so a row that fails them never
reaches a backup.

- **Frozen:** the store is closed. Every merge, pin, deploy, approve, request, abandon,
  override, Deploy now, Confirm and worker note is refused with the halt's reason and record;
  the owner API's writes answer 409.
- **Nothing is read:** the store isn't trusted, and there is no other copy to show. `train events`
  prints nothing and exits 5; `train board` and `train facts` refuse with the halt (exit 3). `GET
  state` is the halt (`problems`, and a top-level `halted`) with no items and no wave, so the page
  shows the halt notice only. A stale copy of the train would show a train that can't move.
- **Not frozen:** a deploy that was running is still watched, an ambiguous one too (a slow
  launch can turn ambiguous before its receipt lands). Its receipt, run ids, exit status
  or disappearance go to the halt journal, `<store dir>/halt/`, one fsynced JSON file each.
- **A pin in flight is still closed,** and so is one an earlier crash left open. The halt keeps
  each open pin attempt and its steps' processes (from the store before it closes it, read-only
  from a store that won't open, or from `health.json` across a restart), so a stop while halted
  waits for a pin in flight and then closes every resource still open, the idle loop or not; the
  close goes to the halt journal (`pin-closed`). `train halt
  replay` marks the store's attempt deleted only for a delete that succeeded with nothing of the
  pin still running; a failed delete, or a step still alive, leaves it open, so the next start
  waits for that process and deletes the resource again.
- **Told:** `health.json` beside the store (state, reason, record, since, the runs watched), and
  one notice to the owner, `maestro notify --to-owner --attention`, its key
  `<project>:<store uuid>:halt-<since, UTC Z form>` and its text built from the halt alone. A
  restart into the same halt keeps the uuid `health.json` saved for it, even once the store is
  restored, so the key never changes. A new halt's uuid comes from the store as it closed, else
  the file read-only, else the last `health.json`, else one derived from the store's path. Both are written without reading the store. The notice is
  journaled once Maestro has it, retried with backoff until then, and never retried after a
  refusal.
- **Nothing repairs itself,** and it doesn't exit. The halt is sticky across restarts until a
  person clears it. With the controller stopped: repair or restore the store, run `train halt
  replay` (each journal entry checked against GitHub, its run ids written to the deploy's row,
  its exit status put back beside the log; an entry GitHub contradicts, or one the store
  predates, is refused and named), then `train halt clear`, which refuses while the store fails
  a check or the journal has an entry left. The next start settles the deploy as after any
  restart.

### Daily backup and restore

Once a UTC day, on the first loop pass that has passed the halt checks, the controller copies the store with SQLite's
online backup API to `backups/train-<YYYY-MM-DD>.db` beside it (mode 0600, the folder 0700), checks the copy with
`PRAGMA integrity_check`, fsyncs it and renames it into place. It keeps the newest 14. A halted controller takes none.
A failed backup is logged, removed and tried again an hour later; the backups before it are kept.

To restore a damaged store, with standard commands:

1. `launchctl bootout gui/$UID/com.maestro.train.<project>` (under systemd, `systemctl --user stop
   maestro-train-<project>.service`), to stop the controller.
2. Move the damaged `train.db`, `train.db-wal` and `train.db-shm` into a `damaged-<UTC>/` folder beside them. Keep
   all three as they are for recovery, and never open them in place: a read-write open checkpoints the WAL into the
   damaged file, and even `sqlite3 -readonly` rewrites or creates its `-shm`. To look inside, copy the folder
   (`cp -Rp damaged-<UTC> inspect-<UTC>`) and open the copy.
3. Copy in the newest backup: `cp backups/train-<date>.db train.db`, then `chmod 600 train.db`, the mode the store is
   made with. A backup is a closed file, so `cp` is safe. Check it with
   `sqlite3 "file:train.db?mode=rw" "PRAGMA integrity_check"`: the URI refuses a missing `train.db`, where a plain
   `sqlite3 train.db` would make an empty one and print `ok`. If it doesn't print `ok`, remove `train.db` and its
   `-wal` and `-shm`, and copy in the next newest. If no backup passes, stop here and leave the controller halted.
4. Run `train halt replay` against the checked store. Inspect any refused entries, settle their causes and rerun replay. Then run `train halt clear`. Clear checks the store again and refuses while deploy, pin or unreadable journal entries remain.
5. `launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.maestro.train.<project>.plist` (under systemd,
   `systemctl --user start maestro-train-<project>.service`), then `train reconcile`
   and `train reconcile --write` for a deploy GitHub shows that the restored store lacks.

A backup can be up to a day old. If replay refuses an entry for a deploy the backup predates, so the halt won't
clear, the owner settles it by hand.

**Rows written since the backup.** SQLite's salvage can sometimes read them out of the damaged copy, run on the
copy from step 2 (make it first if you haven't): `sqlite3 inspect-<UTC>/train.db .recover > recovered.txt`. It's a
by-hand step for the owner, after the restore, never in its place. Read what it gives; never keep its output as the
store on `PRAGMA integrity_check` alone. A salvage passes that check even when it recovered nothing, or half the rows.

### Going back to code from before store version 13

#1591's sender raised the store from version 12 to 13. Each project's store upgrades when its controller first starts on the
new code. **Older code refuses the upgraded store:** its controller halts, so nothing merges or deploys in any project
whose controller runs from that checkout. Deploying a fix on top of the new code is nearly always better than going back.

**The halt stays,** even once newer code is back. To go forward again, stop the controller, run `train halt clear` with the
new code and start it.

To run the older code, for each project:

1. If a repo has the `release` setting, put it back on the train first, while the new code still runs: hold its deploys
   and, with `train hold`, its PRs that haven't merged. Don't use the owner's hold on a PR, which older code can't read
   (below). Wait until the repo says they're held and no deploy runs, then take `release` out of its entry in
   `project.json`.
2. Stop the controller (step 1 of the restore above), and copy `train.db`, `train.db-wal` and `train.db-shm` to a safe folder.
3. Take the store back to version 12. Nothing but the two new tables is lost:

   ```
   sqlite3 "file:train.db?mode=rw" "BEGIN; DROP TABLE repo_requests; DROP TABLE repo_state; UPDATE schema_version SET version = 12; COMMIT;"
   ```

4. With the older code checked out, run `train halt clear` if it had halted, and start the controller.

**Once the owner has held a PR, step 3 isn't enough.** Older code takes the owner's own hold in the record as damage and
halts, even after it's lifted. Then only a backup from before that hold works, or from before the upgrade, and everything
recorded since is lost: approvals, notes, and what merged and deployed. The newest 14 daily backups are kept. One made after the
upgrade is version 13 too, and needs step 3.

### Memory

systemd's memory peak for the controller's unit counts every program the controller starts (pre-merge checks, pins,
deploys, production writes) and the file cache their disk work fills, which the kernel can take back. The controller
logs a line that splits them, every 10 minutes (`TRAIN_MEMORY_LOG_SECONDS`) and at the stop, from a sample every 30 s
(`TRAIN_MEMORY_SAMPLE_SECONDS`) taken on a thread of its own. Either setting takes a positive number of
seconds; 0 or anything else gives the default:

    memory: the controller 120 MB (highest 266 MB); its programs 3.1 GB in 4 processes (highest 5.0 GB); file cache 529 MB (highest 2.0 GB); shared memory 0 MB; the service 3.8 GB in all (peak 8.4 GB)

- **The controller** and **its programs** are anonymous memory (`RssAnon`). File-backed and shared pages are the
  cgroup's. Its programs are every other process in the unit's cgroup, a detached deploy included.
- **File cache** is the cgroup's `memory.stat` `file` less its `shmem`, and **shared memory** is its `shmem`: each page
  counted once, however many processes map it. Where the unit's memory controller is off, neither is read, and the
  process figures still are. **The service** is `memory.current` and `memory.peak`: systemd's own figures.
- **Highest** is the highest sample since the start. A short spike between two samples can be missed.
- Outside its unit (a controller in a terminal or a container), its programs are its descendants, and there is no
  cache or service figure. A process it may not read (another user's, under `hidepid`) is left out. On macOS the
  figures are `ps`'s resident size, file pages included, with no cache figure.
- A figure it can't read says `not available`, never 0. After a failed read, the line gives only the highest
  figures, since the last good sample's programs may have ended.

## Tests

```
python3 -m unittest discover -s release/tests
```

The tests run `train` in the test process (`tests/inproc.py`), and the fake gh, the fake hook and
`tests/fake_world.py`'s scripts with it: the same commands and fakes, without an interpreter
start-up for each call. A `train controller` a test starts runs in a thread of the test process
too, and a test that something does *not* happen waits for the loop's passes, not for seconds.
Its clock is the test's too (`inproc.Clock`): a test of a timer, a floor or a recheck moves the clock past it
(`LoopCase.advance`) instead of sitting it out. Only the tests' copy of `train_lib` reads that clock.
A test's record is a store it seeds with `Store.append` (`inproc.Record`); `train` runs over it as
its event source and sink, as in the controller's process, or as a client of a test controller.
Set `TRAIN_TESTS_SUBPROCESS=1` to run every other one as a real process instead (a run over a test's
record stays in process: a process would have no record to read). The few tests
whose point is the process boundary (a hook that misbehaves, a pin killed mid-check, the
controller binding loopback only) run real processes either way.

The tests that kill a controller mid-step and check what the next one does are in
`tests/restarts_loop.py`, outside unittest's default pattern, so the run above skips them. Run
them with

```
python3 -m unittest discover -s release/tests -p 'restarts_*.py'
```

The pin runs them only when the pinned SHA changes the controller's code
(`project/maestro-hook`'s `CONTROLLER_CODE`).

Two settings only tests use shorten real waits, and never lengthen them:
`TRAIN_STOP_JOIN_SECONDS` (a stop's wait for the loop's pass) and `TRAIN_RECEIPT_WAIT_SECONDS` (a
launch's wait for the launcher's receipt). The controller's socket servers don't poll for a stop:
their serve loop wakes on a pipe the stop writes.

The tests wait on what the controller reports, never on a clock. These only report and change
nothing:

- The socket's `passes` op, `{"v": 1, "op": "passes", "fields": {"after": N}}`, answers once a
  pass of the loop ends after the first `N` (a count of ended passes), or the controller is
  stopping, or 5 s go by. It answers with `loop_ticks` (passes ended, the loop acting or not),
  `loop_passes`, `loop_wakes` and `stopping`, and holds no lock while it waits. `ping` gives
  `loop_ticks` too, and lists the `passes` feature.
- A stop with a pass still running logs `stopping: the loop's pass is still running; waiting for
  it to end (at most N s)` before it waits.
- `train import` prints `waiting for the import lock` before it waits for another import's lock.

Every test runs on the fake hook (`tests/fake_hook/hook`), which implements the whole contract
for a made-up project, acme, against `tests/fake_world.py` (one fake GitHub and production).
`test_contract.py` checks every command's reply against the schema, the config and project-file
checks, and drives a full wave, a restart's cleanup and the dry run through a real controller.
`test_hook.py` checks the runner: timeouts, the size cap, exit codes, bad JSON, the schema and
the version, and that the hook runs as a read under the dry run. `test_hook_loop.py` runs the
loop on the hook: a hold and its override, a restart mid-deploy, failed deploys (a dropped
watch, a refusal, a red production run, a lost run), a reply off the contract, and the failure
engine on the hook's flakes and classify. `test_pr_hook.py` checks the PR-create hook, which
asks the project's hook nothing until a command is an executed `gh pr create`, on Claude Code's
payload and on Codex's (codex-plan.md PR 7).

The merge, pin, deploy, request, loop, dry-run, failure-engine and `train why` suites
(`test_merge.py`, `test_pin.py`, `test_deploy.py`, `test_request.py`, `test_loop.py`,
`test_dry_run_equivalence.py`, `test_failures.py`, `test_why.py`) are the first project's own
tests of the generic code, ported to acme. They run on the fake hook's ship mode
(`tests/ship_cases.py`: `tests/fake_ship.py` merges and deploys, `tests/fake_check.py` is the
pin's lease and checks) or on fake_world. The tests that checked that project's own behaviour
are listed in the phase-2 list in `docs/`, for its hook's repo to rebuild.

The owner API, its dev harness, the sender, halt and launchd have suites of their own
(`test_owner_api.py`, `test_owner_api_loop.py`, `test_dev_controller.py`, `test_sender.py` on
`tests/fake_maestro.py`, `test_halt.py`, `test_launchd.py`, `test_systemd.py`); the loop's failure handling and a halt
through a real controller are in `test_failures.py` (`LoopActTests`) and `test_loop.py`
(`HaltTests`).

`test_guard.py` checks that nothing under `release/` or `docs/` names a real project, with each
reviewed exception listed.

Every test runs on a temp HOME and state directory, with a tripwire `gh`, `rex`, `claude`,
`maestro`, `az`, `sqlcmd` and `launchctl` first on PATH where it spawns and the fake
`tests/fake_maestro.py` as the project file's `maestro_bin`, and stops only the processes it
started, through their own handles. None touches the real ledger, GitHub writes, a real deploy script
or production.
