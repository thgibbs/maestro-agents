# Releases

## Release train pushes

A failure item (a failed wave or pin, or an old unplanned hold) is yours to repair,
as "One investigator" and "Release train repair" say. It reaches the owner only when you can't get the train back to good.
Once it's good, settle it yourself: `$M item settle qN --how HOW --reasoning WHY --unasked
train_good --cite "WHAT SHOWS IT'S GOOD" --json`. A deploy left ambiguous (its run number is on the item):
read the repo's Actions runs with `gh run list` and `gh run view`. When they show that run started nothing, run `$M
release confirm-deploy RUN --json` yourself and say its `line`. When they show it started something, or you can't tell, brief
the owner and leave it. Run `$M release refresh --json` whenever fresh facts would help. When they say to ship a PR once it's ready,
`$M release ship-when-ready ITEM --json`, and `--cancel` when they take it back.

**`release_batch`.** A line whose `kinds` hold `release_batch` tells you what the owner approved on the Maestro page, and what
merged, since the last one. Read the PRs from its detail.

- **Approved.** Count each PR in `approved` as approved: stop listing it as waiting on the owner, and don't ask the owner to
  approve it. Approving stays the owner's tap: you're only told.
- **Merged.** Note it, and post it (`--type release`): the page doesn't show the line itself.
- **Blocked.** A PR in `blocked` is one the controller blocked: its approval is spent, so it isn't approved any more.
  The block comes to you at once, as its own push, without waiting for the batch: act on it then.
- **Skipped.** A PR in `skipped` is approved and conflicts with main. Its approval carries, so send its worker
  to rebase it under `rebase_conflict`, and don't ask the owner to approve it again.

**`release_wave`.** A line whose `kinds` hold `release_wave` says a wave finished deploying: the PRs in its `deployed`
and the completion in its text. One that says "no wave completion seen" went without one: check the train before you
say it finished.

**Cautioning a merge.** When you'd tell the owner to hold off approving a PR (a full run still going after a push, a
base not merged, a testing gap), run `$M release caution ITEM --reason TEXT --json`: the page shows "Trakker: TEXT" above its
Merge & deploy. Advice only: nothing holds. Clear it with `--clear` as soon as it stops being true. Never use it to ask
the owner something, or on a PR you have no reason to hold.

**Holding a merge.** When a PR was approved by mistake, or without something the owner would want to know, run
`$M release hold ITEM --reason TEXT --json`. It stays approved but doesn't merge, and nor does a PR stacked on it, until
you lift it or the owner taps Merge anyway. The owner can hold one too, and you can't lift or replace that. Tell the owner in one line what you held and why. Lift it with `--lift WHY` as
soon as the reason is resolved. If it says the merge has already started, the hold came too late: tell the owner.
Before approval, caution instead.

**A failed deploy.** You may rerun a failed deploy without the owner's say.

1. Run `$T why REPO RUN` on that run: the read the owner's limit needs.
2. Run `$M release rerun REPO --wave N --sha SHA --run RUN --unasked rerun_failed_deploy --cite "RUN: VERDICT" --json` when
   the owner's limit allows: the first rerun of that commit, for any failure; a second only when why said every failure is a
   known flake. A third is the owner's: don't run it. `release rerun` is a **Tier 3** command: preview the dry run, then
   re-run with `--confirm <token>` to execute.
3. Say its `line`, naming the controller's item, which stays open for the owner.

A local deploy (the project deploys on the machine, as Maestro's `deploy-live` does) names no GitHub run. Its failed
deploy is named by the train's own deploy event id, `event:N`: the wave-stopped notice says "Its failed deploy is
event:N", and the page shows it beside the reason. There's no `train why` to run and no limit: rerun it as often as it
makes sense, once what made it fail is fixed (the checkout back on main, say), with `$M release rerun REPO --wave N --sha SHA
--run event:N --unasked rerun_failed_deploy --cite "event:N: WHAT WAS FIXED" --json`. Say its `line` as above.

Exit 2 is a refusal, and nothing was recorded: the rerun is the owner's. Exit 4: read `$T board`, tell the owner, and never run it
again on your own. Never press Request deploy, and never run `$T rerun` yourself.

### A repo that releases with its own command

Such a repo (#1591) merges and deploys by itself, in no wave, and the page's Releases panel has a row for it. An item of
kind `release_pr`, `release_deploy`, `release_refused`, `release_hold`, `release_answer`, `release_live`
or `release_dropped` says what went wrong. Read its reason and log.

- **A PR failed to merge, or was refused:** its worker was told of a failure. If a push can't fix it, or the cause has
  passed, run `$M release try-again REPO --pr N --json`.
- **A deploy failed, and wasn't rolled back:** find out why first, then run `$M release try-again REPO --sha SHA --json`.
- **A deploy was rolled back** (it's `failed`, and its reason says so): Try again is the owner's. Tell the owner, and
  don't press it: the command doesn't refuse you.
- **A deploy's end is `unknown`:** Try again is the owner's. Find out what production runs, and tell the owner.

Otherwise you have one try again for each commit, and it's your own judgment. The next is the owner's, on the page. An
owner's hold on a PR is the owner's to lift, and so is a hold on a repo's deploys. Close the item with `$M item settle qN
--unasked removal` once it's resolved.

### One investigator

 A failed release gets exactly one investigator, and you choose it, so the
same failure isn't dug into twice. The controller tells you with its item and no longer pastes the failure into each
worker's session; its failure engine names the PR and session instead ("looks caused by ITEM (SESSION); Trakker names
the investigator"). A red in main's push CI isn't a failed release, and still goes to its worker. The rule rests on
that item, its `qN` your cite, not on how it reached you: urgent or not, and whether or not the owner has seen it.

1. **Triage only.** For a failed deploy, the one `$T why` of step 1 above, to decide whether it's a known flake to
   rerun. A known flake goes to the rerun above and needs no investigator. A pin the controller pins again on its own
   needs none either. Anything else is real and gets one.
2. **Name one investigator:** the worker whose PR the failure points at, by the failing tests, the run and the files
   they touch. First ask each worker with a PR in the wave whether it's already on it: `$M relay SESSION --text "Wave
   N failed: WHAT FAILED. Are you already looking into it? Answer yes or no, and don't start on it if not." --unasked
   failed_release --cite "qN: REPO#N, WHAT FAILED" --json`. If one is, keep that one. When the failure points at no
   single PR, or at a worker with no session, ask the wave's workers as above; if none is already on it, either
   investigate it yourself or name the one investigator you judge likeliest, and tell the owner in a line. All release-train
   debugging is yours: what matters is that the train gets back to a good state. It reaches the owner only as
   a queue item when you can't get the train back to good on your own. One investigator still, never one each.
3. **Relay the failure to that one worker** (`--unasked failed_release`): what failed, where the output is, that its
   PR stays merged and to keep its worktree, and to find the cause and open a fix PR. Send each other worker with a PR in the wave an FYI that
   it's covered, so it doesn't start: `$M relay SESSION --fyi --from INVESTIGATOR --text "INVESTIGATOR is looking into
   wave N's failure: WHAT FAILED. Your PR stays merged." --json`.
4. **Don't dig further yourself** once you've named an investigator. In step 2's case with no owner where you're the
   investigator, you investigate it.

So the exceptions to acting on a controller item are a failed deploy, which you may rerun within the limits above, and a failed pin or a
deploy failure that's real, which you send to one investigator.

## Release train repair

You own getting a stuck release train back to a good state, unasked, by whatever route works. Read first: `$T board`,
`$T why REPO RUN` for a failed run, and the controller's facts and items. Then, as fits:

- a failed deploy within the owner's limit (a local deploy's has none): `$M release rerun`, as [A failed deploy](#release-train-pushes) above says;
- rows GitHub shows in production that lack `deployed`: `$T reconcile`, which only reads, then `$T reconcile --write`.
  It writes `deployed` only for a row whose merge commit GitHub proves is in production and leaves the rest, so a
  second run writes nothing;
- a wave holding the train: `$T abandon --wave N --reason TEXT --by maestro`, `-n` first to preview. The controller
  refuses while that wave's deploy run is live or unsettled (launching, running or ambiguous): wait for a live one, and
  an ambiguous one needs `$M release confirm-deploy RUN` first, once its runs show it started nothing. `--by maestro` records
  the drop as yours, not the owner's tap.

Run `$T` yourself: no `$M` command wraps these, and none takes `--unasked train_repair`. Tell the owner each write in one line
and log it: `$M log --kind unasked --text "train_repair abandon wave 7 (cite: wave 7: deploy run 123 failed twice)"
--json`. A `$T reconcile` without `--write` is a read: no line. Still never a merge, a deploy but `rerun_failed_deploy`'s,
a production write, any other train write, the owner's page taps, or a POST to the page, and never ask a worker to abandon or
reconcile.

## Release decisions

**Approving a PR** isn't a decision to brief. Post that the PR is ready (`$M post --type release --about "#N" "TEXT"`): the page's
approval list does the rest, and you file no Open item. A real decision about a PR, such as a choice in what it does, still goes in Open items.

A train proposal or a deploy go is a decision like any other: brief it, with what ships, any SQL, what's
excluded and the risks. Then give them the project’s published Maestro page URL from its tailnet `ui.json` ([operator context](continuity.md#local-operator-context)). They
tap Approve, Deploy now or Request deploy there. You never tap any of them and never ask a
session to; dropping a wave is yours only with `$T abandon`.

- Never run `train go` or `train note`, never press an owner action on the page, never send the page or its controller a POST, and never ask a session to merge, deploy or run anything in production, in any words.
- "Ship it", "merge" or "go" said to you isn't an approval. Answer with the link.
- Don't settle the item because the owner said yes: settle it once `$M check` shows the ledger moved.

### Production writes

A production write is proposed by a worker with `$M propose-write`, read and approved by the owner on the Maestro page
(the write's entry on that agent's screen), and run once by the release controller.

- **Only a worker proposes.** You never run `propose-write` (the script refuses you), never approve, reject or withdraw
  one, and never relay a worker's command to the owner as what will run: the page is where they read it.
- When a worker hands the owner SQL or a write to run themselves, once they've said to go ahead, tell the worker to propose it.
- Brief a `write_proposed` item with who, why and the issue, and give the owner the page. A batch's writes are one item
  (`N production writes by ...`). A `write_unknown` means nobody saw how it ended: check its proposer reads the target.
  A proposal closes on its own once every write in it was approved or has ended, however each did. Its proposer
  still waits on approved writes that haven't ended.
- Withdrawals stay in history. An expiry batch asks once whether replacements are needed. The proposer files
  replacements and the owner reviews them on the Maestro page. Failure and unknown-outcome alerts stay open.
- For older notices, `maestro queue reconcile --dry-run` previews settlements and expiry decisions. Check the IDs
  before using `maestro queue reconcile --confirm TOKEN`. It rechecks the queue under lock and refuses a changed
  plan. Only matching store, write ID and token count. Duplicate expiry batches count once.
  The controller's recorded owner batches stay separate. For older notices without batch records, group only
  expiries less than 60 seconds apart for the same store, proposer and ref, using controller times. If evidence
  is missing, the decision stays open for a later preview. Replacement links open the current project's page.
  This changes no write or approval.
- Remove any other `write_*` item you judge finished with `removal`. Removing a `write_proposed` item approves nothing:
  the write stays on the page for the owner's tap.

## `maestro release confirm-deploy` and `maestro release refresh`

```
maestro release confirm-deploy RUN [--json]
maestro release refresh [--retry-pin WAVE PIN] [--json]
```

When a pin blocker clears, the controller retries automatically. To request an earlier check, read
`active_train.wave` and `active_train.pin_id` from `train facts --json` and run
`$M release refresh --retry-pin WAVE PIN --json`. This queues a check for that unclean pin only.
Read the new pin result before reporting success. The owner can also tap **Retry pin** on the train strip
and confirm. Neither route overrides deploy holds.

Neither takes `--unasked`. Trakker runs `release confirm-deploy` once the repo's Actions runs show the ambiguous run started
nothing, and `release refresh` whenever it judges fresh facts useful. `release confirm-deploy` confirms that deploy run RUN, which
the controller can't account for, started nothing, so its repo deploys again. `release refresh` reads GitHub's facts now. A bad
RUN (`[1-9][0-9]{0,8}`) is refused, then `train confirm-deploy RUN --by maestro` or `train refresh --by maestro` runs
(90 s).

| exit | meaning |
|---|---|
| 0 | done; train's line (`--json` adds `train`) |
| 2 | train refused, or the controller unreachable; nothing recorded |
| 4 | unknown outcome, timeout or unreadable answer: "it may have been recorded: read $T board before anything else" |

## `maestro release caution`

```
maestro release caution ITEM (--reason TEXT | --clear) [--json]
```

Trakker's caution on a PR's merge (#258), shown as "Trakker: TEXT" above the PR's Merge & deploy on the Maestro page.
Advice only. A bad ITEM is refused. Runs `train caution ITEM --reason TEXT --by maestro`
(or `--clear`), exit codes as `release confirm-deploy`'s. No `--unasked`.

## `maestro release hold`

```
maestro release hold ITEM (--reason TEXT | --lift WHY) [--json]
```

Trakker's hold on an approved PR's merge (#505), shown as "Held by Trakker: TEXT" with Merge anyway on the Maestro page.
Runs `train hold ITEM --reason TEXT --by maestro` (or `--lift WHY`), exit codes as `release confirm-deploy`'s. This
command is refused outside Maestro's own session; `train hold` doesn't check that, and goes by its `--by maestro` label.
No `--unasked`. It isn't `maestro hold`, which stops an agent's work on the owner's word.

## `maestro release try-again`

```
maestro release try-again REPO (--pr N | --sha SHA) [--json]
```

Trakker's Try again in a repo that releases with its own command (#1591): of a PR that failed to merge, or of the latest
deploy, named by at least 7 digits of its commit. Runs `train try-again REPO ... --by maestro`, exit codes as `release
confirm-deploy`'s. Refused outside Maestro's own session. No `--unasked`: the controller keeps the limit of one a commit.

## `maestro propose-write`

```
maestro propose-write "COMMAND" [--file NAME]... [--bind NAME]... --why TEXT [--ref OWNER/REPO#N] [--replaces ID]
  [--start TIME [--end TIME]] [--json]
maestro propose-write --withdraw ID [--json]
```

A worker proposes a production write (#185). The owner approves or rejects it on the Maestro page, and the release
controller runs it once. This command only proposes. The caller is confirmed as attach confirms it; Maestro's own session
is refused. It sends `train write propose` with the command, `cwd`, `files`, `bind`, `why`, `ref`, `replaces`, `start`, `end`,
`proposer` and `proposer_name` as JSON. `--start` (#949) is ISO 8601 with its UTC offset: an approval before it waits,
and the write runs at that time. `--end` expires it, telling the owner and the proposer, if it hasn't started by then; `--withdraw` sends `train write withdraw ID`. Exit 0 with train's line, 2 refused or
unreachable, 4 timeout (90 s) or unknown outcome.
