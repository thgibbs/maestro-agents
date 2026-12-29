# Release commands

## Find a command by role

| Caller | Entry points |
|---|---|
| Reader | Use `board` for current state, `events` for its history and `why` for evidence from a failed run. `why-saved` prints the evidence kept from runs judged before. |
| Worker | Record PR progress with `note`. Use `write propose` for a production write that needs the owner. |
| Owner | Approve through the [owner API](../../docs/owner-api.md). Use [operations](operations.md) for controller diagnosis, update and recovery. |
| Controller | The loop supervises merge, pin and deployment. See [architecture](architecture.md) for sequencing and uncertain outcomes. |

## Invocation

```
train note --item ITEM --state STATE [--session S] [--worktree PATH]
           [--after ITEM ...] [--eta TEXT] [--by worker|captain|owner] [--head SHA]
           [--if-record MARK] [--if-state STATE] [--if-absent]
           [--absorb-building-only] [NOTE]
train board [--all] [--json]
train board --html [--facts FILE]
train events
train facts [--json]
train propose [--file PROPOSAL.json] [--note TEXT]
train seen --file FACTS.json
train deploy-time --file FACTS.json
train act --file FACTS.json [-n]
train merge --file FACTS.json --wave N [-n]
train pin --wave N [-n]
train override --wave N --pin ID --reason TEXT --by owner [-n]
train deploy-now --wave N --pin ID --by owner [-n]
train deploy --wave N [-n]
train abandon --wave N --reason TEXT [--by owner|maestro] [-n]
train request --repos LIST --reason TEXT [-n]
train rerun --wave N --repo REPO --sha SHA --run RUN [--reason TEXT] [--by owner|maestro] [-n]
train confirm-deploy RUN [--by owner|maestro]
train refresh [--by owner|maestro] [--soon | --retry-pin WAVE PIN]
train ship-when-ready ITEM [--cancel] --by maestro
train caution ITEM (--reason TEXT | --clear) --by maestro
train hold ITEM (--reason TEXT | --lift WHY) --by maestro
train write propose (the proposal as JSON on stdin) | withdraw ID --proposer SESSION | list | show ID
train reconcile [--write] [--json]
train serve --url
train why REPO RUN [--attempt N]
train why-saved [REPO [RUN]] [--attempt N]
train release-check (REPO [--argv COMMAND] | --file ANSWER.json [--never-deploys])
train import --from LEDGER --db DB [-n]
train controller [--db DB] [--socket PATH] [--owner LOGIN] [--host NAME ...]
                 [--public-port N] [--poll SECONDS] [--no-loop]
train controller --dry-run [--db DB]
train controller install-agent [--print] [the controller's options]
train controller install-agent --all [--scheduler launchd|systemd] [--print]
train controller update
train controller ping [--socket PATH] [--wait SECONDS]
train halt replay [--db DB]
train halt clear [--db DB]
train project show
train project init --name N --hook PATH [--repo KEY OWNER/NAME CHECKOUT]... [--deploys KEY]... [--to PATH|-]
train project repos [--write]
train project issue-repos
```

The commands are the same for every project; what a project's own steps print is its hook's.

A PR is finished once it is deployed or dropped, or merged in a repo that merges and never
deploys (one not in the hook's `deploy_order`): nothing will ever write its deployed.
`ledger.is_finished` is that one test, and facts, the board, pins, the train fold and the owner
API all ask it. `train reconcile` puts right a row in a repo that deploys whose deploy the
ledger never heard of: a merged row, or an unfinished row in any other state whose PR GitHub
reads as merged, such as one a failed deploy left `blocked` that a later deploy shipped (#157).
When GitHub proves its merge commit is in production (the same read and test as `train facts`),
it writes a `deployed` event by the owner, noted `reconciled: merge <sha> is in production <sha>`,
with `(it was <state>)` for a row that wasn't merged. It is a dry run unless `--write`, leaves and
lists any such row it can't prove, one in a repo that never deploys, and any member of the active
train, and a second run writes nothing. A row that moved since the read (its state is no longer
the one read) is never written. It reads the ledger from the controller and sends each event as
`train note` does, with `if_state`, the state read. A row
read in a state other than merged goes only to a controller whose `ping` lists the
`note_if_state` feature: one still on older code would ignore the check, so that row is left
for a run after it updates.

A worker's `train note` never lowers an item the owner approved, or one the controller merged or deployed (#136): a
note by `worker` whose `--state` is `building` or `pr-open` on a `ready`, `merged` or `deployed` item is recorded
without its state, so the item keeps the state and its approval, and the note's other fields (eta, note, after, session,
worktree) go in. The note says so on stderr, as `ITEM stays ready: the owner approved it at SHA, …`. Its `blocked`
or `dropped` goes through, as does any note by another writer. The controller never asks a worker for an ETA (#1536): a worker
records one with `--eta` if it wants to, and an ask an older controller left unsent is dropped, not typed.

`train note` and the PR-create hook refuse a `repo#N` that GitHub reads as an issue (#855): note the PR's number, or a
name not used before (the new worktree's) until the PR exists: an old name folded into the issue's row still writes
to that row. Drop the issue's old row before noting the new name: a drop folds in the names in flight at its worktree. A PR left waiting on an issue is freed with its own note and `--after none` (or the
right PR); its approval stays. `dropped` is taken, so an issue's old row can be cleared. `train note` checks
each `--after` number too. It is one GitHub read a number (none for a bare name), 10 s in all for a note; when GitHub can't be read the note goes in, and `train note` says so on stderr. A controller that doesn't answer
within 5 s gets the note unchecked.

`train note --if-state STATE` (maestro#419) writes only while the item is still in STATE, checked under the ledger
lock, through the controller (its `note_if_state` feature; an older one refuses the note) or direct. Otherwise it
writes nothing, says why on stderr and exits 1. Maestro drops a paused task's no-PR `building` note with
`--if-state building`, so a note its worker wrote since Maestro's read stands.

`train note --if-absent` (#979) writes only an item the ledger has never seen, as the PR hook's note does, checked
under the ledger lock, through the controller or direct. A note that would absorb a bare item past pr-open is refused
too. Otherwise it writes nothing, says why on stderr and exits 1. Maestro's review of a PR notes it this way once
round 1 has read its head on GitHub, so a dropped PR stays dropped.

`train note --absorb-building-only` (#979) writes nothing, says why on stderr and exits 1 when the note would absorb a
branch-named entry at its worktree that isn't `building`, checked under the ledger lock, through the controller (its
`note_absorb_building_only` feature; an older one refuses the note) or direct. Maestro's review notes and the PR hook's
note carry it, as the controller's adoption checks the same, so a worker's hold (`blocked`) stays until the worker clears it.

`train events` prints every event line exactly as the controller's store keeps it (op `events`), one
per line, in order. It is how
Maestro reads the events themselves (who deployed, who first noted an item, the release failures
it pushes). While the controller is halted it prints nothing, the halt on stderr, and exits 5; a
controller it can't reach, or none (the switch off), exits 3. Neither is "no events": an empty answer
with exit 0 is.

### train why and train why-saved

`train why` explains one red run from GitHub. Once its verdict is out, it hands what it read to the controller (op
`why-save`), which keeps it in the store's `why_jobs`: one row for each failed job of that run and attempt, with the
failing tests (each with its file and Playwright project), their own failure lines, the error lines and the known flake
that explains each (#713). `train rerun`'s judgement keeps its own the same way, except on a dry run.

- **A log that couldn't be read** is kept as `"log": "unread"` with the reason in `problem`, and has no `tests`, `errors`
  or `lines` at all. A log that was read and shows no failure is `"log": "read"` with empty lists.
- **Judging again** replaces a job's row. An unread log never replaces one that was read.
- **A save that fails** (no controller, a halt, a controller still on older code) prints one line on stderr. The verdict
  and the exit code stay as they are.
- **Bounds:** at most 64 KiB a job. Lines are masked and clipped as `train why` prints them. `cut` counts what was left out,
  a cut test's own lines among them, and the tests and error lines no known flake explains are kept first. Nothing is ever deleted.

`train why-saved` prints them back, one job a line of JSON, and asks GitHub nothing: every run, a repo's, one run's or one
attempt's. It exits 1 when nothing was kept for that, 2 on a refusal and 3 when no controller answers.

### train release-check

Checks a [release command](../../docs/release-command.md)'s `status` answer with the code Maestro will use on real ones
(#1591). It changes nothing.

- **`--file ANSWER.json`** checks a saved answer, and needs no project, so a project's own tests can run it anywhere.
  Add `--never-deploys` when the answer is from a repo that only merges.
- **`REPO`** asks the command in the repo's `release` setting for its status, then asks GitHub whether it knows the live
  commit. `--argv COMMAND` asks another command, for a repo that has no setting yet. COMMAND is one quoted word, such as
  `--argv 'python3 ~/src/ops/release.py'`.

It exits 0 with a one-line summary when the answer is good, 1 with the first problem when it isn't, and 2 when it's
asked wrongly or the file can't be read.

### train rerun

`train rerun` (maestro#83) redeploys the repo a failed wave stopped on, at the commit that failed,
without the owner's two taps (Abandon, then Request deploy). The owner may run it, and Maestro runs
it unasked through `maestro rerun` (`--by maestro`, a label that changes no check). It goes to the
controller as its `rerun` op (`Controller.op_rerun`, `rerun.py`); with the switch off it refuses,
as there's no controller to check it under. The controller checks, under its lock:

- wave N is the wave holding the train, and it failed in REPO;
- the wave's pin for REPO is SHA (a prefix of 7 to 40 hex), and the failed deploy was of it;
- `--run` is the run the failed deploy names (when it names one);
- main's head for REPO is still SHA (read from GitHub as `train request` reads it; outside the
  lock, then the write goes ahead only if no event landed meanwhile, and it reads again up to 3
  times), and production doesn't hold it already;
- the owner's limit, per repo and commit, from the ledger (`rerun.rerun_count`, the one place it's
  counted): the earlier `train rerun` abandons of that repo at that SHA. None: a rerun goes for any
  failure. One: only when `train why` (`why.why_verdict`, called in the controller) says every
  failure in the failed run is a known flake; a failure no flake explains, no verdict, or a refused
  why refuses. Two: refused, "REPO's SHA7 was rerun twice; the next one is the owner's". The
  controller's own in-wave retry (`deploy.judge_run`, a `deploy` `retry` event) isn't counted.

Then one transaction records three events: the abandon of wave N with a `rerun` field (`repo`,
`sha`, `run`, `count`, `by`), and a requested wave 1 of REPO (the same two merge events as `train
request`) whose start carries `shas: {REPO: SHA}`. Nothing else: no approval, pin, deploy, message
or timer. The loop pins and deploys it as any requested wave. Its pin holds to the commit: when
main has moved off SHA, the pin drops the wave (`pin.drop_moved_rerun`: one abandon, before the
hook's pin opens anything, and the owner told) rather than pin anything else, since an unclean pin
would hold the train with no Abandon offered. So the deploy ships exactly the commit that failed.

A requested wave (`train request`, Request deploy or a rerun) takes no joins, unless a quiet window holds it (#1479).
Then other repos' approved PRs join, and are checked, merged and deployed while it waits. The join's start carries the
request on: `requested`, `reason`, the `repos` still to deploy, and `shas`, the commit each is pinned at. Those repos
keep that pin and its checks, wherever their main moves meanwhile (`fold_state.kept_pins`). An approved PR in one of
them waits until that repo's requested deploy is done, since the request ships only the commit asked for; so does a PR
`after` one of its items. If another window still holds the wave then, they can join it. Otherwise the next train takes
them. A live-checkout update still takes no joins.

A refusal is one line on stderr, exit 2, no rerun recorded (what `train why` read is still kept); 3 and 4 as for
`train note`. Success prints the reply as JSON, with `line`, one line for the owner: the commit, the rerun's number,
what ships, and any repo of the wave that never deployed and isn't in the rerun. A controller
started before this op answers it "unknown op": restart it after deploying.

### train abandon

`train abandon --wave N --reason TEXT` drops the wave holding the train, whatever its status: a
failed wave, or one stuck deploying or waiting to pin, but not while one of its deploy runs is live
or unsettled. One `abandon` event and nothing else: what shipped stays shipped, and blocked items
stay blocked. The event's `by` says who dropped it (#213): `owner` (the default, and the page's
Abandon), `maestro` for Trakker's train repair (`--by maestro`, a label that changes no check), and
`captain` on the controller's own abandons (a wave its pin dropped, and `train rerun`'s, whose
`rerun.by` says who) and on every abandon written before `by` said who. With the switch on it goes
to the controller as its `abandon` op (`Controller.op_abandon`), checked and written under the
controller's lock: the wave is the one holding the train, the reason isn't empty, and none of the
wave's deploy runs (`deploy_runs`) is launching, running or ambiguous. Nothing would settle such a
run once its wave is gone, and it would hold its repo, so a live one is waited out and an ambiguous
one is the owner's `train confirm-deploy RUN` first; the refusal names the run. An abandon can still
land while a loop step works outside the lock (GitHub, the hook): each write that step makes for its
wave (the merge's finish or join, the pin, every deploy event, the launch's `deploy_runs` row)
checks, under the lock and in its own transaction, that the wave is still the instance the step read
and not abandoned (`trainstate.wave_fence`; wave numbers come round again), and otherwise writes
nothing and ends the step. What merged on GitHub is still recorded on its items. With the switch off
it refuses with exit 3: there's no controller to write the record. `-n` checks it all and writes nothing. A refusal is one line on stderr, exit 2, nothing recorded; 3
and 4 as for `train note`. Success prints the reply as JSON: `dry_run`, `wave`, `reason`, `by`,
`open` (the wave's items still open) and `recorded`, and from the controller `written` and `line`,
one line for the owner. The page's Abandon is its own route and drops only a failed wave, and the
owner API's `last_abandon` shows who dropped the last wave until the next one starts
(`docs/owner-api.md`). A controller started before this op answers it "unknown op": restart it after
deploying.

### train confirm-deploy and train refresh

Two owner actions over the controller's socket (`owner_ops.py`), for the owner by hand and for
Maestro on his word in Trakker's conversation (`maestro confirm-deploy`, `maestro refresh`, which
pass `--by maestro`, a label that changes no check). With the switch off each refuses.

- `train confirm-deploy RUN` is the `confirm-deploy` op (`Controller.op_confirm_deploy`): the
  owner's Confirm that deploy run RUN, one the controller can't account for (an `ambiguous`
  `deploy_runs` row, named by its hold and its attention row), started nothing, so its repo deploys
  again. `Controller.confirm_deploy_run` checks it under the controller's lock: the row is
  ambiguous, no receipt or exit status has arrived since, and the launch's claim is taken. It
  refuses while halted.
- `train refresh` is the `refresh` op (`Controller.op_refresh`): one facts read from GitHub now,
  in the background, instead of waiting for the loop. One at a time, and at most once a minute
  (a recent snapshot counts): a second inside that is refused with how long to wait. The watch uses
  `train refresh --soon` after it marks a PR ready. This queues one read if the minute hasn't elapsed
  or another read is running. An Approve the owner API answers stale starts a refresh too
  (docs/owner-api.md, POST approve).
- `train refresh --retry-pin WAVE PIN` queues a pin check instead. Read `active_train.wave` and
  `active_train.pin_id` from `train facts --json`. Only the active unclean pin is eligible. The loop
  checks the prerequisites again and deploys only through the normal checks. If preparation fails
  without a replacement pin, ordinary wakes wait for the next retry deadline.

A refusal is one line on stderr, exit 2, nothing recorded; 3 and 4 as for `train note`. Success
prints the reply as JSON, with `line`, one line for the owner.

### train ship-when-ready

The owner's ship when ready (#130), only through Maestro on his word in Trakker's conversation
(`maestro ship-when-ready`, which passes `--by maestro`, the only `--by` it takes: the owner taps
Approve himself). It is the `ship-when-ready` op (`Controller.op_ship_when_ready`), and it writes one
train event, `{"event": "ship_when_ready", "item": ITEM, "set": true, "by": "owner-via-trakker"}`:
who asked and, in its `ts`, when. ITEM is a PR item, or a bare item a PR will absorb: the flag
follows it through the ledger's aliases. It refuses an item the ledger doesn't have, one merged,
deployed or dropped, one already approved, and while halted; a second set answers "already" and
writes nothing.

Once the PR is ready, the loop writes the owner's approval from it on its next facts read
(`Loop.fire_ship_when_ready`): the same `ready` by the owner and approvals row as the owner API's
Approve, with `source: "trakker"`, and the same `approved` notice, in one transaction, under the
controller's lock with the flag and `approval_problem` read again. Ready means the ledger says
`pr-open`, the owner API would offer Approve on the facts (open, not a draft, its
Maestro review finished, a head, a worktree, no bare item holding it), GitHub says `MERGEABLE`, and
the head's check rollup is `SUCCESS` or there are no checks. The flag has fired once an approval of the item is written after it, so a crash on either
side of the commit writes it once; an Approve the owner makes himself meanwhile uses it up. From
then on the approval is like any other: it carries across a push, and the train merges and deploys
it through the controller's own steps, nothing else.

`--cancel` writes the event with `set: false`. Before it fired that removes the flag; after, it also
writes a `pr-open` by the owner, noted "ship when ready cancelled", which voids the approval as any
later state event does. With no flag standing, or once the item is merged, it refuses. The owner
API's state shows the flag on the item (`ship_when_ready`, `docs/owner-api.md`).

### train try-again

`train try-again REPO (--pr N | --sha SHA) --by maestro` is Trakker's Try again (#1591), in a repo that releases with its
[own command](../../docs/release-command.md): `maestro release try-again`, through the `try-again` op. `--pr` merges a PR
that failed or was refused again, and `--sha` runs the latest deploy again if it failed. Trakker has one for each commit
of a PR and of a deploy, and none for a deploy whose end is `unknown`: those are the owner's, on the page. A repo's
`unlimited_retries` setting lifts the limit for its deploys.

### train hold

Trakker's hold on an approved PR's merge (#505), on its own judgment: `maestro release hold`, which passes `--by
maestro`, the only `--by` it takes. It is the `hold` op (`Controller.op_hold`), and it writes one train event,
`{"event": "merge-hold", "item": ITEM, "hold": true, "reason": TEXT, "by": "maestro"}`, or `"hold": false` with why it was
lifted. The owner's Merge anyway on the Maestro page (`lift-hold`, `docs/owner-api.md`) writes the same lift, by the
owner. TEXT is one line of at most 200 characters.

The owner can hold a PR too (`hold`, `docs/owner-api.md`), which writes the same event by the owner. Only the owner lifts or
replaces that one: `train hold` refuses.

A hold only ever stops a merge. The PR keeps its approval, and a lift lets it go on under that approval, in a new wave
if need be. It stands until it's lifted or the item is merged, deployed or dropped, and reopening
a dropped one doesn't bring it back; a push or a new approval keeps it.

- **Waves:** a held PR is in no wave and joins none, and a merged wave doesn't wait for it. A hold set while the merge
  step prepares counts too: with nothing else to add, no wave starts, and a merged wave keeps its pin. That goes by the
  chains the facts read, so a held PR pushed into the only joiner's branch meanwhile can still cost the wave its pin. The
  joiner isn't merged.
- **Chains (#1482):** a PR whose branch contains the held one waits too, since merging it would land the held one. So
  does another PR at the same commit, and one that contains a held PR into another branch. The PRs below it in the chain
  go on without it, whatever state the ones above are in. A hold that lands during the merge step stops the chain's whole
  merge that time; the ones below go in a later one.
- **The race with a merge:** the merge step reads the holds before a PR's first pre-merge check and again, under the
  controller's lock, right before each run of the merge script. It doesn't read them before a repeat of the check (after a
  failure, or when main moved), so a PR held meanwhile can be checked once more, but isn't merged. Each time it also reads every held PR of that repo from GitHub, since
  a push during a long check can put one in the branch being merged; a read that fails skips the merge, which is tried
  again. From the script's start until the result is recorded, the op refuses a hold on that PR, or on one the facts show
  it would land, as too late. So a hold it accepts has stopped the next run of the script for that PR. One gap is left for
  the others: a push that puts the held commit in the branch being merged, in the seconds from those last reads to
  GitHub's merge, still lands it.

It refuses an item with no current owner approval (caution that one), one merged, deployed or dropped (here, or on GitHub as
the last facts read it), a lift with no hold standing, and while halted. The same reason again answers "already" and writes nothing.

### train caution

Trakker's caution on a PR's merge (#258), on its own judgment: `maestro caution`, which passes `--by
maestro`, the only `--by` it takes. It is the `caution` op (`Controller.op_caution`), and it writes one
train event, `{"event": "caution", "item": ITEM, "reason": TEXT, "by": "maestro"}`, or with no
`reason` for `--clear`. TEXT is one line of at most 200 characters, its runs of spaces folded. ITEM
follows the ledger's aliases as ship when ready's does. It refuses an item the ledger doesn't have,
one merged, deployed or dropped, a clear with no caution standing, and while halted; the same reason
again answers "already" and writes nothing.

The owner API's state shows it on the item (`caution`, `docs/owner-api.md`), and the Maestro page
shows it above the PR's Merge & deploy. It's advice only: nothing that offers, checks, merges or
deploys an approval reads it (`caution_flags` is read only by the owner API's state and the two
approval writers). The newest event stands until Trakker clears it or the item is merged, deployed or
dropped; the owner API also leaves it off a PR the facts read as closed or merged. A push keeps it:
"merge after app#101" is as true after a push, and a caution dropped wrongly costs more than one
left a little stale. An approval written while one stands, the owner API's Approve or ship when
ready's, is recorded with it: its `ready`'s `note` and its `approved` notice end "over Trakker's
caution: TEXT", which `maestro notices` reads back.
