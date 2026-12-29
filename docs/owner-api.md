# The owner API

The Maestro page (`ui/`) calls these JSON routes for everything the owner does to the release train: Approve, Deploy
now, Override, Request deploy and Abandon. The browser calls the Maestro page's own server, on the page's own origin,
which checks who is asking and sends each request to the project's release controller (`train controller`) on its
owner socket (below). The code is `release/train_lib/owner_api.py`, served on that socket (`owner_socket.py`). The
controller has no HTTP server.

The contract was agreed with the page's builder. This page is the whole of it.

## Mount and paths

The page calls `<page_mount>/api/<route>`, for example `/train/acme/api/state`, or `/train/acme/api/write-show?id=7`
for one write. `page_mount` comes from the project
file and defaults to `/train/<project>`. The Maestro page's server answers that path itself
(`skills/maestro/ui/owner_forward.py`), so `tailscale serve` needs no route to a controller: the mount's requests
reach the page's server, which forwards them.

`train serve` serves nothing: `train serve --url` prints the Maestro page's address the controller recorded in
`serve.json` (from `--host` and `--public-port`, else the project file's `hosts` and `public_port`), and `train serve` alone is a usage error.

## The owner check

It happens in the Maestro page's server, before anything is sent: the owner's login on every request, a POST's Origin
and JSON body, the mount naming exactly one project, that project's own `owner`, and an owner route and method
("The page server forwards", below). The controller then checks the owner key, and that it has an owner (the project
file's `owner`, or `--owner`): with none, every request is 403.

## Status codes

| Code | When |
|---|---|
| 200 | `state`, `write-show`, or a write that was recorded or was already recorded |
| 400 | a bad body: not JSON, not an object, a missing or unknown field, a field of the wrong type, or a malformed value (a head that isn't a full SHA, an empty reason); or `write-show` without one write's number |
| 403 | the page's owner check failed, the owner key is missing or wrong, or the controller has no owner |
| 404 | no such route, or no such write (`write-show`) |
| 405 | GET to a write route or POST to a read (`state`, `write-show`) (the page's server answers it) |
| 411, 413, 415 | a write with no `Content-Length`, a body too large, or not `Content-Type: application/json` (the page's server answers it) |
| 421 | a `Host` the page's server doesn't answer on |
| 409 | the record as it stands refuses the write: stale input (a head, mark, pin, wave or train token that has moved), an action state doesn't offer now, or the controller is halted (`state`'s `halted`) |
| 500 | the controller failed. Reload state to see whether it took effect |
| 502 | the controller didn't answer on its owner socket; or it answered with more than the page's server reads (8 MiB), and then the body has `"too_large": true` and says so (#1107) |
| 503 | Approve couldn't read the PR on GitHub, so nothing was written; or the page's server couldn't read the owner key, so nothing was sent |

Every reply is `{"ok": true, ...}` or `{"ok": false, "error": "text for the owner"}`, `state`'s too. A write's
success is `{"ok": true, "already": false, "message": "..."}`. A repeat that wrote nothing is
`{"ok": true, "already": true, "message": "..."}`. The error text is written for the owner
and is safe to show as it is. Stale answers carry a third field, `{"ok": false, "error": "...", "stale": true}`
(POST approve, POST request with `shas`, POST release-deploy and POST write-approve, below). No other answer has `stale`.

## GET state

```json
{
  "ok": true,
  "version": 1,
  "ts": "2026-11-08T21:00:00Z",
  "facts_age_s": 42,
  "items": [
    {"item": "app#101", "head": "<40 hex>", "mark": "<16 hex>", "can_approve": true, "reason": null,
     "title": "Checkout: show the delivery day", "url": "https://github.com/acme/acme-app/pull/101", "body": "...",
     "state": "pr-open", "train_state": "none", "hold_reason": null, "approval_carried_from": null,
     "ship_when_ready": null, "caution": null, "check_failed": null}
  ],
  "train": null,
  "last_abandon": null,
  "stranded": null,
  "releases": [],
  "request": {"can_request": true, "reason": null, "repos": ["hub", "feed", "app", "site"], "deploys": true},
  "writes": [],
  "writes_unlisted": 0,
  "problems": [],
  "halted": null
}
```

Top level:

| Field | What it is |
|---|---|
| `ok` | `true`. |
| `version` | `1`. A change that breaks a reader gets a new version. |
| `ts` | When this state was read, UTC. |
| `facts_age_s` | Seconds since the GitHub facts it uses were read, or `null` before the first read. The controller's loop refreshes them. |
| `items` | The owner's PRs, below. |
| `train` | The active train, or `null`. |
| `last_abandon` | While no train is active, the abandon that dropped the last wave (#213): `{"wave", "by", "reason", "ts"}`, the reason with secrets masked, on one line and clipped. `by` is who dropped it: `"owner"` (the page's Abandon or `train abandon`), `"maestro"` (Trakker's train repair) or `"captain"` (the release controller's own, and every abandon from before `by` said who). `null` while a train holds the train, and once the next wave starts. Additive: a page that doesn't know it reads the rest as before. |
| `stranded` | While no train is active and not halted, merged-but-undeployed ledger PRs that have no active wave to deploy them (#594), or `null` when none exist (or before the first facts read). Additive: a page that doesn't know it reads the rest as before. See `stranded` below. |
| `releases` | A row for each repo that releases with its own command (#1591), or `[]`. Additive. See `releases[]` below. |
| `request` | Request deploy. |
| `problems` | Lines about the controller itself, such as messages that aren't going out, or a halt. Usually empty. |
| `halted` | `null`, or `{"reason", "record", "since"}` while the controller is halted on a damaged record. Then every write answers 409 with the halt's reason and record, nothing is offered, and nothing of the train is read: `items` is `[]`, `train`, `last_abandon` and `stranded` are `null`, `releases` is `[]`, and `request` offers nothing. Show the halt alone, loudly: nothing ships until a person repairs the store. |

`items[]` holds every PR item the board shows (anything not finished: deployed, dropped, or merged
in a repo that never deploys), plus the active train's members until it closes, deployed ones
included. Items with no PR yet (bare worktree items) aren't listed.

| Field | What it is |
|---|---|
| `item` | `<repo>#<number>`. |
| `head` | The full head SHA from the facts. Approve sends it back. `null` when the facts have none. |
| `mark` | The approval mark (`ledger.approval_mark`): names the item's whole record as the owner saw it. Approve sends it back, and any worker note since makes it stale. |
| `can_approve` | Whether Approve is offered now. Only once the PR's Maestro review has finished: none is open or waiting for a decision, and the newest finished (`serve.review_problem`, #1644). One decided ready counts once its worker has reported the tested commit (`maestro review finish vN --head`). A PR with no review is offered only when no worker opened it (its item has no `session`). When Maestro's review records (`maestro.db`) can't be read, nothing is offered and `reason` says so. |
| `reason` | Why not, when `can_approve` is false. |
| `title`, `url` | From GitHub. |
| `body` | The PR description, or `null`. Secrets are masked (`failures.scrub`) and it's clipped at 20000 characters with a closing line saying so, by one function (`serve.pr_body`). It's someone's text: render it as text, never as HTML. |
| `state` | The ledger's state: `building`, `pr-open`, `ready`, `blocked`, `merged`, `deployed` or `dropped`. |
| `train_state` | One of `approved` (the owner approved this PR, waiting for a train), `merging`, `merged` (also reported for an unfinished `blocked` PR that GitHub still reads as `merged-undeployed` while no train is active), `deploying`, `deployed`, `failed` (its train's deploy failed), `held` (its train is held) or `none`. In a repo that releases with its own command, an approved PR that was sent has the repo's own word: `waiting`, `failed` or `held`. |
| `hold_reason` | The hold's text when `train_state` is `held`, or why a repo with its own release command says the PR `failed`. Else `null`. |
| `approval_carried_from` | The head the owner approved (40 hex), when the item has a current approval and the facts show the PR at another head since: a push kept the approval. Else `null`. |
| `ship_when_ready` | The owner's ship when ready (`train ship-when-ready`, set through Maestro on his word): `{"at": "<when it was set>", "fired": false}` while it waits for the PR to be ready, `{"at": ..., "fired": true}` while the approval the controller wrote from it is current, else `null`. A waiting flag doesn't change `can_approve`: Approve stays offered. |
| `caution` | Trakker's caution on this PR's merge (#258, `train caution`, on its own judgment): `{"reason": "<one line, at most 200 characters>", "at": "<when it was set>"}`, shown beside Approve, else `null`. Advice only: it never changes `can_approve`, `mark` or `reason`. It's `null` once cleared, once the item is merged, deployed or dropped, or once the facts read the PR as closed or merged; a push keeps it. An Approve given while one stands is recorded with it: its `ready`'s `note` and its `approved` notice say "over Trakker's caution: REASON". |
| `hold` | Trakker's hold on this approved PR's merge (#505, `train hold`), or the owner's own (#1591): `{"id": <its event's id>, "reason": "<one line, at most 200 characters>", "at": "<when it was set>", "by": "maestro" or "owner"}`, else `null`. While it stands the PR joins no wave and doesn't merge, nor does a PR whose branch contains it or one at the same commit (one gap: `release/docs/commands.md`, `train hold`). The approval stays, so `state`, `train_state`, `can_approve` and `mark` don't change. lift-hold sends `id` back. It's `null` once lifted, or in the cases `caution` is; a push or a new approval keeps it. |
| `check_failed` | The PR's failed pre-merge check (#981), while its head is the head that failed: `{"head": "<40 hex>", "tests": ["<failing test>", ...], "log": "<the full log's path>" or null, "why": "<one line>" or null}`. `tests` lists up to ten, and may be empty. `null` when it has none, or a push moved the head. |

`releases[]`, for the page's Releases panel. Each button is offered only while its POST would be taken. The live commit
isn't here:

| Field | What it is |
|---|---|
| `repo` | The repo. |
| `state` | `failed`, `no-answer` (no good answer for 10 minutes), `working` or `quiet`, the first that applies. |
| `prs` | Each PR sent or merged that isn't live: `pr`, `state` (`waiting`, `failed`, `held` or `merged`), `try_again`, and any of `detail`, `reason`, `log` and `since` (when it merged). A refused `merge` is `failed`. |
| `deploy` | The latest deploy unless it's live, or `null`: `state`, any of `detail`, `reason` and `log`, and `try_again`, its commit when Try again is offered. |
| `refused` | Why the repo refused the last Try again or Request deploy, while that button is still offered. |
| `request_deploy` | Main's commit when Request deploy is offered, else `null`. |
| `hold` | `off` or `held` once the repo confirms it, `releasing` or `holding` until then. `off` too before its first good answer, if nobody has pressed either. `null` for a repo that never deploys. |
| `answered_at`, `late`, `problem` | When the last good answer came, whether that's over two minutes ago, and then why the newer one couldn't be used. |

`train`, when a train is active:

| Field | What it is |
|---|---|
| `wave` | The wave number (an integer). Deploy now, Override and Abandon send it back. |
| `pin` | The current pin's id (8 hex), or `null` before the pin. Deploy now and Override send it back. |
| `token` | Names this train, not just its wave number, which comes round again (`serve.train_token`, 16 hex). Abandon sends it back. |
| `state` | `merging`, `merged` (not pinned yet), `unclean` (its pin won't deploy), `pinned` (about to deploy), `held`, `deploying` or `failed`. |
| `items` | Its members: while the merge step runs, the whole plan; after it, only what merged and is deploying (#152). |
| `blocked` | `[{"item", "reason"}]`: the wave's items the merge step blocked (the finished `merge` event's `blocked`), each with the reason that event recorded (`reasons`), secrets masked, on one line and clipped at 300 characters; an event from before reasons were kept says "blocked at the merge step". `[]` before the merge step finishes and when none. An item the later merge of a join names again counts once, as its latest word says. Render the reason as text. |
| `skipped` | `[{"item", "reason"}]`: the items the merge step left out (the event's `skipped`; a conflict with main is one, and the PR stays approved), with the merge step's own reason as for `blocked`, else "skipped at the merge step". One the ledger shows merged still deploys and isn't listed. `[]` when none. |
| `requested` | True for the owner's Request deploy. |
| `failed_repo` | The repo whose deploy failed, when `state` is `failed`. |
| `failure_reason` | Why it failed, when `state` is `failed`: the reason the controller recorded with the failed deploy (from the hook's verdict), secrets masked (`failures.scrub`), on one line and clipped at 300 characters. `null` when nothing has failed. Render it as text. |
| `failure_url` | The failing run's GitHub URL, `https://github.com/<github_owner>/<repo>/actions/runs/<id>`, when the failure names a run of the failed repo; else `null` (and `null` when nothing has failed). |
| `failure_event` | The failed deploy's own id, `event:N` (its event in the controller's store), which `train rerun --run` and `maestro rerun --run` take: a local deploy names no run (#817). `null` when nothing has failed. |
| `holds` | The hold it's stopped on, as `[{"repo", "reason", "until", "window", "waiting_on": [items]}]`, or `[]`. `until` is UTC; `window` names the hook's hold window; `waiting_on` lists the items it waits for to join. |
| `can_retry_pin` | Retry pin is available for an unclean pin while the controller loop is active. |
| `can_deploy_now`, `deploy_now_reason` | Deploy now: offered while the wave waits for items to join it. |
| `can_override`, `override_reason` | Override: offered while a window holds a repo the hook lets the owner override (its config's `override_repos`), or the pin warned of one and that repo hasn't started. |
| `can_abandon`, `abandon_reason` | Abandon: offered for a failed train. |
| `checking` | The PR whose pre-merge check runs now (#981): `{"item", "since"}`, `since` UTC. `null` when none runs. |

`stranded`, when no train is active and at least one deploying repo has unfinished ledger PRs that are merged and not in production (#594):

| Field | What it is |
|---|---|
| `can_deploy` | True when at least one stranded repo is deployable (ahead of production with a readable range and no deploy running). |
| `reason` | Why not, when `can_deploy` is false (`problems[0]`), else `null`. |
| `repos` | Deployable stranded repos in deploy order: `[{"repo", "prod_sha", "main_sha", "ahead_by", "items": [keys], "riders": [{"item", "author", "title"}], "unattributed": int}]`. |
| `items` | Sorted list of all stranded ledger PRs across deployable and problem repos. |
| `waiting` | Approved `ready` PRs waiting (directly or transitively through unsatisfied deps) on any item in `items`. |
| `problems` | Lines naming stranded repos whose deploy range can't be read or where a deploy is already running. |

`request`:

| Field | What it is |
|---|---|
| `can_request` | Offered while no train is active. |
| `reason` | Why not. |
| `repos` | The repos Request deploy may name, in deploy order. A repo that [releases on its own](../release/docs/configuration.md#a-repo-that-releases-on-its-own) isn't one. |
| `deploys` | Whether any of the project's repos deploys, by the train or on its own. |

Each `reason` is `null` when its `can_*` is true.

`writes` (#185, the production write runner, `release/train_lib/writes.py`): the open writes
(`proposed`, `approved`, `launching`, `running`), oldest first, as many as fit beside the 5 that ended last, which
follow them and always show (#1107). They have all the room the rest of `state` leaves under the page's 8 MiB, so a
write is left out only when listing it would make `state` too large for the page to read. `writes_unlisted` counts the open writes that didn't fit; handling a listed
one makes room for the next once its outcome passes those 5, and a new proposal never pushes a listed one out. So no number or size of writes makes `state` too large for the page.
Each write is a summary: no `command`, no file `text` and no `output`. `GET write-show` gives one in full, with
every field below. `train write list` has them all. A field added to version 1: a client
that doesn't know it reads the rest as before, and one that does renders nothing when it's absent.

| Field | What it is |
|---|---|
| `id` | The write's number. |
| `state` | `proposed`, `approved`, `launching`, `running`, `succeeded`, `failed`, `unknown`, `rejected`, `expired`, `withdrawn` or `superseded`. |
| `command` | The exact command, run by `/bin/sh -c` from `cwd`. Show it byte for byte. `write-show` only. |
| `cwd` | The directory it was proposed from, and runs from. |
| `files` | The sealed files, `[{"name", "sha256", "text"}]`: each copied at proposal time, and read by the command as `$MAESTRO_SEALED/NAME`. `text` is the whole file, in `write-show` only: `state` gives `name` and `sha256`. |
| `bound` | The bound files, the same shape: used in place, and hashed again right before the launch. |
| `series_count`, `series` | A series (#1104): one command run once for each file, in order, approved once. `series_count` is how many files it has (0 for a write that runs once). `series` lists them in run order, `[{"index", "name", "sha256", "size"}]`, with no text, in `write-show` only. `write-show?id=N&file=K` gives file K's text. `progress` (`{"total", "done", "current"}`) shows while a series runs. |
| `why`, `ref` | The proposer's reason, and the issue it serves (or `null`). |
| `proposer`, `proposer_session` | The proposing session's name (or its id) and its id. |
| `hash` | SHA-256 of the canonical JSON of the command, `cwd`, both lists' names and checksums, and the window. Approve sends it back. |
| `replaces` | The write this one superseded, or `null`. |
| `proposed_at`, `approved_at`, `started_at`, `ended_at`, `expires_at` | UTC times, or `null`. `expires_at` is when an open proposal or approval expires. |
| `start_at`, `end_at` | The write's window (#949), UTC times, or `null`. It never launches before `start_at`, so an Approve before then queues it; not started by `end_at`, it expires. Show both in the owner's local time and UTC. |
| `waiting` | `true` for a `proposed` or `approved` write whose `start_at` hasn't come: an Approve queues it, and an approved one shows as waiting until then. |
| `age_s` | Seconds since the proposal. |
| `exit_code`, `reason`, `output`, `pid` | How it ended: the exit status, why it's in its state, the end of its output (at most 64 KB, `write-show` only), and its process while it runs. |
| `can_approve`, `approve_reason` | Approve: offered for a `proposed` write that hasn't expired, while not halted. |
| `can_reject`, `reject_reason` | Reject: offered for a `proposed` or `approved` write that hasn't started, a queued one included. |

The page must show a write in full before it offers Approve: the command, every sealed and bound
file's `text`, and a series' whole list, read with `write-show` when the owner opens it, with the `hash` `state` lists.
Each series file's text is viewable one at a time. A client that can't show
all of it doesn't offer Approve. Every control, format and
separator character but a newline and a space should be shown visibly (escaped), so nothing hides.

## GET write-show?id=N

One production write in full (#1107), for the page to show when the owner opens it: `{"ok": true, "write": {...}}`,
the write with every field of `state`'s `writes` table, its `command`, its files' and bound files' `text` and its
`output` included, and `state`'s offers for it. Its `hash` is the one `write-approve` checks, so the Approve covers the
text the page showed. `id` is the write's number, one to nine digits; anything else is a 400, and a number no write has
is a 404. It reads nothing else and writes nothing. While halted it's a 409 with the halt, since `state` lists no writes then.

`write-show?id=N&file=K` (#1104) gives file K of write N's series, by its place in it from 1:
`{"ok": true, "file": {"index", "name", "sha256", "text"}}`, read from its sealed copy and checked against the
`sha256` the proposal recorded. A place the series doesn't have is a 404, and a copy that's missing or changed is a 409.

### State and the writes agree

`state` is built from the controller's own read (`ControllerPage.page_data`) with its own
offers (`approve_offer`, `deploy_now_offer`, `override_offer`). Each write runs the
controller's own action, which checks the same offer again under the controller's lock,
from the record as it stands then, before it writes. So:

- an action `state` offers is accepted by its write, unless something changed in between,
  which is a 409 with the reason; and
- an action `state` doesn't offer is refused with 409 and the reason `state` gave.

Request deploy reads GitHub again before it records, so it can still refuse a repo whose
production already holds main, or one whose undeployed work can't be read (409).

## The writes

Each is a `POST` with a JSON object body and `Content-Type: application/json`. A body has
exactly the fields listed, no more. Each runs the controller's own action
(`controller.ControllerPage`), under the controller's lock, and records the same events
`train` would.

### POST approve `{item, head, mark}`

`head` and `mark` are the item's from `state`. Records the owner's ready at `head` with its
approval row. The approval is of the PR: a push since keeps it, and the controller merges the
head its facts read then, in its next train or a wave of its repo still waiting to deploy. The
next state event on the item voids it, a worker's note included. A PR that conflicts with main
waits out of the train, still approved, until it's rebased.

- 409 when the mark has moved (a worker noted something since), the head has moved (the
  facts or GitHub say another head), or the item can't be approved now (`reason` in `state`).
- 409 with `"stale": true` when GitHub contradicts the facts the offer was drawn from: the PR
  is at another head than the one sent, or reads as a draft or not open. Nothing is written, and
  the controller starts the facts read `train refresh` does (`ReleaseServer.refresh_soon`): at
  once; not at all while one is already running; or, when GitHub was read less than a minute ago,
  once the minute is up, with at most one waiting. Repeated taps start nothing more. Once
  `state`'s facts are newer (`ts` less `facts_age_s`), a client may send the same
  `{item, head, mark}` again if `state` still offers that item at that head and mark: every check
  above runs again, the live GitHub head included, so an approval never lands on a head the
  owner didn't see. The controller holds no pending approval; a restart loses nothing.
- 503 when GitHub can't be read.
- A repeat for an item already approved, at that head or any other, answers
  `{"ok": true, "already": true}`, writes nothing and reads nothing from GitHub.

### POST lift-hold `{item, hold}`

The owner's **Merge anyway** (#505): lifts the hold on the PR, whoever set it. `hold` is the hold's `id` from state; if another hold
has replaced it, the answer is 409 and nothing is recorded. It writes one `merge-hold` event by the owner with `hold:
false`, and a `hold_lifted` notice so Trakker hears. It approves nothing: a PR with a current approval goes on under it.
With no hold standing it answers 200 with `already`.

### POST hold `{item, reason}`

The owner's Hold on an approved PR (#1591). It writes a `merge-hold` event by the owner, in place of any hold of Trakker's,
and a notice to Trakker. The PR stays approved, and only `lift-hold` ends it. 409 once its merge has started or landed.

### For a repo that releases on its own

These four are only for a repo with a [release command](release-command.md) (#1591). Each saves what was asked and answers at
once. The repo's own thread sends it within about 10 seconds. 409 says why it can't be asked now, and records nothing.

| Request | Asks for |
|---|---|
| POST try-again `{repo, pr}` | A PR that `failed`, was refused or is `held` by the repo to be merged again at the same commit |
| POST try-again `{repo, sha}` | The latest deploy, `failed` or `unknown`, to be run again |
| POST release-deploy `{repo, sha}` | Main to be deployed. `sha` is main as the page showed it: `"stale": true` if it has moved |
| POST hold-deploys `{repo, on}` | No deploy to start while it's `true`. It needs no good answer from the repo |

### POST retry-pin `{wave, pin}`

Queues an early recheck on the release loop for the displayed unclean pin. A pending request for
that same pin returns `already`. A stale wave, a changed or clean pin, or an inactive loop returns 409.
A successful response means the request was queued. A fresh clean result and the usual deploy checks
are still required. The normal retry timer covers a restart before the controller processes the request.

### POST deploy-now `{wave, pin}`

Stops the wave waiting for items to join it. It doesn't get past a window the hook holds a repo for.

- 409 when the wave or pin isn't the current one, or Deploy now isn't offered.
- Repeated for the same pin: `already`.

### POST override `{wave, pin, reason}`

Lets the repo the hook holds deploy inside its window. The reason is required (at most 300
characters) and goes into the record, the hook's `holds` request and so the deploy.

- 400 for an empty or too-long reason.
- 409 when the wave or pin isn't the current one, or Override isn't offered.
- Repeated for the same pin with the same reason: `already`.

### POST request `{repos, reason, shas?}`

Deploys main of each repo named, with no merge and no approved PR. `repos` is a non-empty list
from `state.request.repos`, and the reason is required.

Optional `shas` (`{repo: "<40 hex>"}` naming every repo in `repos`, and no others) pins the request
to the exact `main_sha` values the owner saw on the page (used by the stranded-work deploy control):
the controller checks live GitHub before recording and returns 409 with `"stale": true` (and starts
`refresh_soon`) if any repo's `main` moved or production already holds `main`, and the pin drops the
wave rather than pinning a different commit if `main` moves before pin.

- 400 for an empty list, a repo that doesn't deploy, an empty reason, or a malformed `shas` map
  (wrong type, missing/extra repo key, or non-40-hex SHA).
- 409 with `"stale": true` when `shas` was given and live GitHub shows a repo's `main` moved off its
  expected SHA or production already holds `main` (starts `refresh_soon`, writes nothing).
- 409 when a train is active, production already holds main in a repo (without `shas`), what a deploy
  would ship can't be read from GitHub, or the ledger changed while GitHub was read.

### POST abandon `{wave, train, reason}`

Drops the failed wave that holds the train. `train` is `state.train.token`. What shipped
stays shipped, and its blocked items stay blocked. The abandon event says `by: "owner"`, apart from
Trakker's `train abandon --by maestro` (#213).

- 400 for an empty reason or a malformed token.
- 409 when the token names an older train, the wave isn't the one holding the train, or it
  hasn't failed.

### POST write-approve `{id, hash, series_seen?}`

For a series, `write-show` sets `series_seen_required: true` on the write. The page then sends
`series_seen` with the number of files it listed. The hash covers their contents and order.
An older controller awaiting restart omits the flag and accepts only `{id, hash}`.
An updated controller always checks the count for a series. If the count is missing or wrong,
including after a restart between viewing and approving, it returns 409 and asks the owner to reload.

The owner's Approve of a production write. `hash` is the write's from `state`. The write runs once,
verbatim, as soon as its `start_at` has come and no other write of the project is starting or running
(a deploy wave doesn't hold it back). It expires if it hasn't started within 60 minutes of the later of
the Approve and `start_at`, or by `end_at` when it has one. Nothing but this route approves a write: no
socket op, no `train` command and no delegation does.

- 409 with `"stale": true` when `hash` isn't the write's (the page showed other bytes, or another proposal).
- 409 when the write isn't `proposed` (it ended, was rejected, withdrawn or superseded), or it has
  expired (it's recorded `expired` then).
- 400 for an id that isn't a number or a hash that isn't 64 hex.
- Repeated for a write already approved: `already`.

### POST write-reject `{id, reason}`

Ends a `proposed` or `approved` write that hasn't started, as `rejected`. The reason (at most 300
characters) goes to its proposer.

- 400 for an empty or too-long reason.
- 409 when the write has started or ended.
- Repeated for a write already rejected: `already`.

## The owner socket

The routes above, over a Unix socket, the controller's only owner channel: `o.sock`, beside `controller.sock` in the controller's state folder
(mode 0600, in a 0700 folder; `serve.json` records its path as `owner_socket`). The Maestro page sends the owner's
actions there, once it has checked who is asking. No `train` command and no worker skill speaks to it, and the
worker socket (`controller.sock`) has no owner ops. A request is one JSON line and the answer is one line:

```
{"v": 1, "key": "<owner key>", "route": "approve", "payload": {"item": "...", "head": "...", "mark": "..."}}
{"status": 200, "body": {"ok": true, "already": false, "message": "..."}}
```

`route` is any route above, `payload` is the body of a write (a JSON object; a read has none, but for
`write-show`'s `{"id": N}`), and `status` and
`body` are the route's, including the halt's 409. The socket checks no login, Host or Origin: the caller has. It
checks the key, and refuses every request with 403 when the controller has no owner.

**The owner key.** Every request carries the key, a file made once a machine, `~/.maestro/owner.key` (mode 0600),
by the first controller that starts, and read on each request by the controllers and the page. A request with no key,
a wrong one, or while the file can't be read (missing, not 0600, not a key) is refused with 403 and does nothing.
Don't put the key in the repo, a log or a message.

**The page server forwards.** When `maestro-ui` runs behind `tailscale serve` it answers `GET`/`POST /train/NAME/api/ROUTE` itself, after
its own identity check (the owner's login on every request, and a POST's Origin). It reads the key, finds the project
whose `page_mount` is that mount, takes its `o.sock` from the project file's `state`, sends the request, and gives back the status and body it got. It sends
nothing when the check fails, or the signed-in login isn't that project's own `owner` (403), the key can't be read (503), or the route, method, project or body is wrong (404, 405,
400). A controller that doesn't answer is a 502.

The key is accident-proofing, not protection from a deliberate local attacker. It keeps a worker that reads this repo or
finds the socket from sending Approve, Deploy now, Override, Request deploy or a write's approval by mistake. A process
running as this user can read the file, as it can read everything else this user owns.

## The dev harness

`release/tools/dev-controller` runs a real controller on a throwaway store for the made-up
project `acme`, on the tests' fake hook (`release/tests/fake_hook/hook`), against fake GitHub
and fake production, behind a loopback proxy that plays the Maestro page's server. It touches no real
path, GitHub write, production, Rex, Maestro or `claude`.

```
release/tools/dev-controller [--scenario approve|held|failed] [--port N] [--owner LOGIN]
                             [--mount PATH] [--upstream http://HOST:PORT] [--keep]
```

It prints the URLs and `dev-controller: ready` once the controller has read the fake GitHub
once. Stop it with Ctrl-C.

- **Where everything is:** one temp directory holds a scratch `HOME`, acme's project file
  (the fake hook, and `--owner` as its `owner`), the state directory (store, socket,
  switch file), and the fake world (GitHub and production) that the fake `gh` and the fake
  hook's merge and deploy scripts share (`release/tests/fake_world.py`). The pin's lease and
  checks are the fake hook's logged steps. Tripwire `gh`, `rex`, `claude`, `maestro`, `az`,
  `sqlcmd` and `launchctl` sit first on `PATH`. The sender's `maestro` (the project file's
  `maestro_bin`) is `release/tests/fake_maestro.py`: it records each `maestro notify` call in
  `maestro.log` in the temp directory and answers delivered. It's removed at the end unless
  `--keep`.
- **The controller** serves its two sockets with its loop on, and the switch file names its
  socket, so an approval really merges, pins and deploys on the fakes. Its owner comes from
  the project file.
- **The proxy** listens on `127.0.0.1:PORT` (default 8799). A request for `<mount>/api/ROUTE`
  (`--mount`, also written as the project file's `page_mount`; default acme's, `/train/acme`)
  is sent to the controller's owner socket (`o.sock`) with the owner key from the scratch
  `HOME`, as the page's server sends it, and the controller's status and body come back.
  It does no identity check (`--owner` is the project file's owner). Any other path under
  the mount is a 404.
- **The page beside it:** with `--upstream http://127.0.0.1:<port>`, every path outside the
  mount goes to that server (run the Maestro page's server there), with `Tailscale-User-Login`
  set to `--owner` and any `Tailscale-*` header the browser sent dropped. Open
  `http://127.0.0.1:PORT/`, and the page and the API share one origin, as they will under
  `tailscale serve`. Pass `--mount` the path the page calls (the mount the Maestro page's server gives it: the
  project file's `page_mount`, else `/train/<project>`), or its requests go to the page's server
  instead.

Every fake PR's `url` is GitHub-shaped (`https://github.com/acme/<repo>/pull/N`), so the page
links it.

Scenarios (a store holds one train at a time, so a held train and a failed one are separate
runs):

| Scenario | What's in it |
|---|---|
| `approve` (default) | `app#101` and `hub#102` open and approvable (`app#101`'s description has a token in it, shown masked); `app#103` blocked, waiting for its worker's push; `feed#104` merged and not deployed, so Request deploy has `feed` to ship. No train. Approve `app#101` and it merges and deploys within seconds. |
| `held` | Wave 1 merged `feed#201` and `app#202` just now. The loop pins it and holds it, waiting for `app#203` (open, approvable) to join, and for feed's quiet window, which covers the next hour. Deploy now and Override are both offered. |
| `failed` | Wave 1's deploy of `hub#301` failed, so it holds the train: `failure_reason` and `failure_url` say why and link its run. Abandon is offered. `app#302` is open and approvable. |

`release/tests/test_dev_controller.py` is its smoke test: it starts the harness, approves a PR
through the proxy, sees it merge and deploy on the fakes, and stops it; and it starts `held`
and `failed` and checks that `state` offers their buttons.
