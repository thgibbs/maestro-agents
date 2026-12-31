# State and rendering

For request bodies and status codes see the [owner API](../../../../docs/owner-api.md).

## What each part reads

Nothing here calls GitHub. The open and parked items, briefings included, are read straight from `maestro.db` by a loop
of their own (#1511, below). Every other Maestro fact comes from the CLI's `--json`, run by one background refresher
(single flight, 120 s timeout). Each reads when one of its sources changes, and at least every 30 s. The last good
result is kept; an error shows in the top bar with the result's age.

**At start (#377).** The server serves before it runs any `maestro`: status takes seconds, and
a page asking meanwhile would get no answer at all. Nothing is saved between runs (#1306): a starting server serves
empty, `loaded` false, and the first status read starts at once on the refresher's thread, with the items' own beside
it, which never waits for it. Until status lands the page says
"Loading Maestro's status…", and "Still trying to read Maestro's status…" once that read fails (with why, from
`errors.status`) or after 10 seconds of page time. Maestro is found from the first status, so the chat waits for it
too. A server before #1306 saved status and queue to `ui-last.json` (~550 KB, after every refresh); a starting server
removes that file.

**How the page gets it (#253).** The page doesn't poll Maestro's routes. It holds one server-sent event stream,
`GET /api/events` (in loopback mode with the token as `?t=`, since an `EventSource` can't send `X-Maestro-Token`; that
route alone takes it there), and the server pushes:

- `state`: the whole `/api/state` view, when what it shows changes. It is sent whole because it's a few kilobytes and
  the page draws from a whole one, not as a diff. The ages in it (`ages`, `age`, every `*_age`) are compared as the
  moment each counts from (`server.steady`), so an age counting on sends nothing and the page counts it on itself from
  when the state came (`aged` in `web/src/lib/format.ts`). An age that starts again, such as the watch's snapshot written, is a change.
- `chat`: a nudge with the conversation's `seq`, when the conversation, the outbox, Maestro's working state, the status updates or
  the tabs' seen marks change. The page then reads `/api/chat?after=SEQ&posts=ID`, so it fetches only the entries and updates it lacks and the boot and stale-answer
  checks are unchanged. A read that fails is tried again every 5 s until one works.
- `ping`: every 15 s with nothing else, so a page can tell a quiet stream from a dead one, and a dead page's thread
  ends on its failed write.

On connect, or reconnect, the server sends what it has at once, so the page is never behind for long. The work doesn't
grow with the pages open: one publisher thread builds the view every 2 s (`PUBLISH_SECONDS`) and compares it with what
it last sent, and every stream sends that one build. The open items have a loop of their own (#1511): it stats `maestro.db`
and its WAL once a second and reads the items as soon as either changes, in one database snapshot that looks at no agent,
PR, ledger or facts, so a new, rewritten or settled item reaches the page within a few seconds whatever the status read is
doing. Which agent's card an item goes on is still status's to say (`status --json` `queue.item_sessions`: its session's
name and state, and for an open wait's item its worker's card, #777), so an item newer than the last status that has no
listed agent of its own is under Other open items until the next. What moved since an item opened is `maestro queue`'s and `maestro check`'s to say, never the page's. For status,
another watcher stats its sources once a second: `maestro.db` and its WAL
(the queue, the inbox, the watch's snapshot, the initiatives), the names file, the train ledger and facts, the sessions folder, and each listed session's transcript
and session file (where Claude Code writes busy or idle). A change starts a
status read no sooner than 10 s after the last one (`REFRESH_GAP_SECONDS`): a read costs a few seconds of
CPU, and a working session's transcript changes all the time. With no change, status and the items are read every 30 s
(`REFRESH_SECONDS`), since Rex has no file to watch. Maestro's transcript is read every 3 s, as before.

The browser reconnects a dropped stream itself. A stream it gave up on (a 502 from tailscale serve while the server
restarts) is reopened by the page after 1, 2, 5, 10 and then every 30 s. So is one that has sent nothing, not even a
ping, for 40 s (a phone that slept), checked every 5 s and when the tab shows again. Once it has stayed down past a
10 s grace period or after a reconnect attempt fails, the line under the top bar says "not connected: reconnecting,
showing what came at TIME" (a brief drop or server restart that reconnects within the grace shows nothing). `/api/state` still answers a one-off read
(curl, the tests), and the page never calls it.

| part | source |
|---|---|
| Top bar label | `data.maestro_alerts`: shown only when Maestro needs the owner. Its roster `state` blocked (with `blocked_prompt.show`), dead or unknown (with `state_words`), Maestro's session not found, or this page's own refresh failing (the error, and how old the data shown is). Any other state shows no label |
| UTC clock (top bar, beside Stats) | the viewer's device clock, shown in UTC as "15:51 UTC" and redrawn on the page's 5 s tick. The top bar shows no agent count and no need-you count: the agents' red badges carry the latter, and the marker (below) says what's new (the server still sends `top.agents` and `top.need_you`; the page doesn't show them) |
| Request deploy (top bar) | the controller's `request` (The release train, below) |
| Live line | `status --json` `live`, as `top.live` in `/api/state`, under the top bar (The live line, below). Hidden when it's null |
| Release train icon and strip | the controller's `train`: a train icon in the top bar while a train is active, merged work is stranded or a train note waits; a tap shows or hides the strip under the live line (The release train, below) |
| Seats | `status --json` `seats` and `seats_error`, as `seats` (`data.seats_view`, `{seats, error}`, or null from an older bin/maestro). Not drawn: carried for maestro#458, which shows a seat's settings on hover or tap of its holder's image |
| Running icon and list | the controller's `writes`: a running man in the top bar while an approved write is queued or running, or a failed one waits to be dismissed; a tap shows or hides the list (Production writes, below) |
| Production writes | the controller's `writes`: an entry on the proposing agent's screen ("Other open items" when no listed agent proposed it), and an overlay from its View (Production writes, below) |
| Agent list | `status --json` `sessions`, Maestro's own left out. Order: blocked, then sessions with open queue items (most first), then the rest by state (finished, working, background, idle, unknown, dead), then name. A session with `watched` false (#245: in the roots, neither launched nor taken over, so the watch says nothing of it) comes after every watched one, in that same order among themselves. Then "Orphaned PRs" when there are any (drawn by the page, not the server), and last "Other open items" when there are any (the page adds it itself when only a production write needs it) |
| Orphaned PRs | the release controller's `items` that no listed agent's PR boxes show and that the owner can act on or are still moving (approvable; approved, merging, deploying, held or failed; merged or deployed only inside the active train), worked out by the page (The PR boxes, below). Its red count is how many of them the owner can approve now (`can_approve`), with no count at 0, as red means "needs you" everywhere on the page; its second line lists every orphan's ref (the first three, then "+N"). Its detail draws each as a full PR box |
| Other open items | `data.other_view`: open and parked queue items on no listed agent's card (`data.card_of`: the item's `session.session_id`, else, for an open wait's item, the `card_session` status gave it): no session, a session gone from the roster, or Maestro's own. Its detail lists each with the nickname it was recorded under and `session.state` (live, dead, gone, replaced, unknown, none), and the production writes no listed agent proposed (Production writes, below) |
| Row emoji | The current pack’s validated profiles in `status --json` |
| Provider symbol | `data.page_kind`, as `agent` (`claude`, `codex`, `gemini`, else null): a small monochrome letter badge (Cl, Cx, Ge; never a vendor logo) with the kind's name as its label, after the agent's name in its row of the agent list, and nowhere else (#567, #573). The letters come from CSS, so they add no text. An unknown kind shows none. No agent shows its model, Codex's (`codex_mark`) or Gemini's (`gemini_mark`), in its row or on its page: only this symbol (#578) |
| Row red count | open items on the session's card (`data.card_of`) |
| Row pill | roster `state`, verbatim |
| Description | `block.label` after ` · `, else `title`. Shown in the detail header and the identity card, not in the row (#992) |
| Row wait link | review waits (#995) first: one "In review: LABEL vN, round R" per review among the agent's `waiting` rows with a `review`, at its highest open round, each a link that opens LABEL's card when it's a PR or issue ref (plain words otherwise), never the Waits list. Then the first of the agent's `waiting` rows with a `wait_id` that is in `waits`: that wait's id and title (the title alone when it already names the id), a link under the row that opens the wait in the detail pane as the Waits list does. When the agent has no wait or review link, so nothing else says what it's on, the row shows its old detail line, `second`: the first of `waiting_on[0]` (a scheduled wakeup, say), the first parked item's `condition` (with its due time), `current_tool.summary`; otherwise none of them. A session not watched (#245) says "not watched", leading that line when it shows |
| Detail header | the name, with no model mark (#578) · description · task status · most recent engagement · `block.rex_session_label` / block `short` · liveness, and idle age from `transcript.at`. The task status and engagement are `data.task_status`'s, from status's `sessions[].engagements` (each with its task's board state) and `last_engagement` (#578): "Task: working" when it holds a task (not done or dropped) in an open engagement, "Task: blocked" when one it holds is `blocked`, "Task: open" when it holds none. The engagement is the newest (highest `eN`) open one it holds a task in, with "· +N more" for the other open ones it holds tasks in; else `last_engagement`: the newest it ever had a task in, from the queue's assignment history (so one it was taken off still counts, as does one folded off the board), marked "(ended)" when that engagement has ended. Its `eN` is tappable (#498). Both are left out when status couldn't read the engagements whole (a queue error or a damaged engagement row), or sends no `last_engagement` |
| Working on: Issue | `data.issue_chip`: `sessions[].issue` (`ISSUE_FIELD`) when set; else, marked "inferred", a ref in the session's open items' `refs` that isn't one of its PRs, then the first such ref in `refs_mentioned`. Left out when none. With a GitHub link (`data.issue_url`: its repo's `url` in status `repos`, then `/issues/N`) the whole chip is the link, opening in a new tab; only an `https://github.com/` link, checked again by `prUrl`. Without one it's plain |
| Working on: PR | `items` (`item`, ledger `state`), then `pr_links` the ledger lacks. Each box: the ledger state, the train state, a description icon, and Merge & deploy or the controller's reason (The PR boxes, below). A merged box whose repo's merge is final (`merge_terminal`, from status `repos`: a repo that doesn't deploy) leaves the panel, merged by the controller's train state or, without it, the ledger's: nothing more is owed (#77). It's still the agent's, never an orphan. A service PR stays until it deploys, and once deployed (by the controller's train state, else the ledger's) moves under a "Deployed · N" fold, shut until a tap opens it (#387) |
| Open questions | open queue items for the session: id · label, briefing, command/run_from/needed_for, recommendation and rationale, unsure, then kind, urgency, briefed and state ages, blocks. Also roster `blocked_prompt.show` and `open_question` |
| Command to run | an open `owner_command` or `production_run` item with a `command` (#85), in Open questions with the others (Other open items when no listed agent owns it): a blue edge, the command as a monospace button, "Run from" its `run_from`, and "Needed for". A tap fills the send box with `! ` and the command exactly, new lines kept; with a RUN_FROM, the command runs in a subshell behind the cd, `! ( cd RUN_FROM || exit 1; COMMAND )`, so a failed cd runs none of it (a `;` or `||` list included) and Trakker's shell keeps its directory, and when a `)` can't follow on the command's line (several lines, a heredoc, a trailing comment) it closes on a line of its own; focuses the box (closing the phone overlay first) and sends nothing. RUN_FROM is one shell word: single-quoted with each `'` written `'\''`, a leading `~/` (or a bare `~`) left outside the quotes so the shell expands it; nothing else expands (`$HOME`, `~user`). A draft in the box (text no tap put there) is set aside, never dropped: the note under the box says so, and Put it back returns it, setting aside whatever the box held unless it's the command the tap put in (still on its card). It stays aside after a send. A tap while one draft is aside and the box holds another fills nothing and says so. A command of several lines fills as written with a note: Send takes a `!` command as one line, so the owner joins it or runs it in a terminal. A settled item leaves the items read, so its card goes with the next `state` pushed, within a few seconds |
| Waiting on | parked items' `condition` with park age and due time (`data.park_info`), roster `waiting_on`, ledger `waits_on` on its items (less any dependency the ledger shows merged or deployed: `merged`/`deployed` true or `state` merged/deployed, looked up across every session's `items` and `unattached_items`; one with no ledger entry stays), and any open item whose `blocks` names this agent's PRs, key, nickname or aliases. "Nothing" when empty |
| Attachments | `attachments SESSION --json`, grouped by turn, always open with no chevron of its own, and each group open under its heading until a tap shuts it (it stays shut across re-renders), behind the status key `attachments_total` and `attachments[0].id` ([Attachments](media.md#attachments)). Left out when the agent has none, or bin/maestro gives no attachments |
| Last thing it said | roster `last_assistant.text` and its age. The page's read is `status --json --full-last`, which keeps 20,000 characters of it (1,500 without the flag, for Trakker); the page shows the first 1,500 and Show all expands the rest from the same roster, Show less folds it back (#753). Tapping an agent's name in the chat opens its card, which shows the same section from the same roster row, found by the session the card opens (#754) |
| Conversation | Maestro's transcript and the queue file, below |

**Initiatives** (`data.initiatives_view`). `/api/state` `initiatives` is status's own section, or null from an older
bin/maestro. Status alone says which engagements are in an initiative; the page never works it out.

- **The filter.** The Initiatives menu above the left-hand list narrows Agents and Initiatives to the checked
  initiatives, or to what is in none ("No initiative"). It is kept in `localStorage` under `maestro-initiatives:` plus the
  page's base path. A line under it counts what needs the owner outside the filter, with Clear.
- **No initiative.** Under that choice the Initiatives list shows `initiatives.without_initiative`: each engagement in no
  initiative, as `{id, title, state}`. A row opens the engagement.
- **An open initiative** is read again when its `engagement_ids` or `engagement_revision` (which of its engagements are open) change.

**The live line** (`data.live_view`). `status --json` gives `live` when the checkout Maestro runs from isn't at
origin/main (see [the live line](../../references/observe-and-decide.md#the-live-line)), and null when it's even, when there's no checkout, and when git
fails. `/api/state` passes it on as `top.live`: `state` (`behind`, `ahead` or `diverged`), `behind` and `ahead` (ints,
0 to 10^9, which must agree with the state), `lacks` and `extra` (each side's newest 10 entries, `{commit, pr, subject,
name}`: `commit` 7 to 40 hex characters given as 7, `pr` a positive int or null; an entry that fails either is dropped),
`fetch_failed` (the last try's `fetch_error` was a non-empty string), `fetch_error` (its words), `fetched_at` (the last
good fetch, as UTC) with `fetch_age` (seconds from it to now, so it stays current while status is cached) and
`checkout` (the folder's name only). `subject`, `name`, `fetch_error` and `checkout` go through bin/maestro's `clean`, on
one line, cut at 120, 80, 200 and 80 characters. Without `clean` (`BorrowMissing`) they're null, never unredacted, and
the facts stay: the commit and PR, and `fetch_failed`. Any other shape, a state the counts contradict included, is null:
no line. `status --json` never fetches, so the line shows the last fetch (r199): Maestro fetches on text `status` and
when it learns a maestro PR merged.

The page shows it as a row under the top bar, amber, on one line where it fits: "Live Maestro is 2 behind main: #37
role, #36 x · fetched 14:02 (3h ago)". Ahead names live's own commits; diverged says "it lacks 2 (…) and has 1 of its
own". The line names three, then "+N more" from the count, since the log's cap can leave a side with fewer names than
commits, or none. PR numbers are text, not links: nothing in `live` names the repository. The fetch part reads
"fetched 14:02 (3h ago)", "the last fetch failed: ERROR; main as fetched 14:02 (3h ago)", "no fetch has worked yet",
or "no fetch has worked yet; the last try failed: ERROR", the error verbatim and in red. A click opens the detail: each
side's entries with their commits (the subject on hover), the fetch, and the checkout. When live is even and the last
fetch failed, `live` is null, so that failure doesn't show here; `maestro live` says it.

**Parked times** (`data.park_info`): `parked.until` (`PARK_UNTIL_FIELD`) renders "in 21h"; `parked.overdue`
(`PARK_OVERDUE_FIELD`) renders "overdue", and only when that field is absent is `until` compared with now. Without
`until` the condition shows alone. The three field names are constants at the top of `data.py`; tests use them.

## The PR boxes

Every PR box, under an agent's Working on or under Orphaned PRs (below), reads two sources: the release controller, which the page calls itself, and the
Maestro server's fallbacks, which never call it.

**The release controller.** The page reads `GET <mount>/api/state` ([The mount](operations.md#the-mount)) on its own origin (`credentials: same-origin`, no
`X-Maestro-Token`: the token never leaves Maestro's routes) every 5 s and after every `state` event, one read at a time,
and only in tailnet mode. A read with no answer after 10 s (a controller restarting mid-deploy) is cut off and counts as
not reachable, so the next one goes; a write is never cut off, since its outcome would then be unknown. That 5 s read is the page's only poll: the controller is its own server and isn't on the
stream (#253). `parseTrainState` in `web/src/lib/controllerParse.ts` is the one place its fields are read. It gives no buttons at all, and
one small line under the boxes says why, when the call fails ("release controller not reachable"), is refused by the
owner check (403: "the release controller refused this page:" and its words), answers another status other than 200,
isn't JSON, has an `ok` field other than `true`, has
`version` other than exactly `1`, or has no `items` list. Other fields (`ts`, `problems`) are ignored.
Per item it reads `item`, `head` (a full 40-character lowercase sha, or no button), `mark` (a string, or no button),
`can_approve` (exactly `true`), `reason`, `train_state`, `hold_reason`, `approval_carried_from` (a full 40-character
lowercase sha, or no line), `ship_when_ready` (an object with a string `at` and a boolean `fired`, or no line), `caution` (an object with a
non-empty string `reason`, or no line; an older controller sends none), `hold` (an object with a whole-number `id`, the hold's own, and non-empty strings `reason` and `at`, when it was set, or no line), `title`, `url`, `body`, and `state` (the ledger word, used only by an orphan's box, below). Top-level `facts_age_s`
shows in the section's tag. `train` and `request` drive the strip and Request deploy (The release train, below).

**Merge & deploy.** Shown only when the controller says `can_approve`; otherwise its `reason`, as small text. Two
taps: the first arms it and the button reads "Confirm: merge and deploy api#123 at 0123456" (the head's first 7, as
release's `short_sha`); the second sends `POST <mount>/api/approve` with `{item, head, mark}` from the state
that was rendered, as JSON. A tap within 0.5 s of arming only arms, so a double tap never sends. The confirm disarms
after 10 s, and on the next state read if the item's head or mark changed, it can't be approved any more, it's gone,
the controller can't be read, or the mount changed (a server restarted with another project): the arm keeps the mount
it was armed against, and Confirm posts there. While the request is in flight every Merge & deploy button is disabled, so a double
tap on Confirm sends once. One controller write is in flight at a time across the whole page: while an approval, Deploy
now, Override, Abandon or Request deploy is in flight, every one of their buttons is disabled. The answer shows under the box as text: `ok` (with `already` for a repeat), any error's `error`
verbatim (400, 403, 404, 405, 409, 411, 413, 415, 500, 503: the controller writes it for the owner; a 403 names the
part of the owner check that failed), a 403 with no JSON as "not signed in as the owner", no JSON or no answer said
so. The state is re-read after every send, whatever it answered.

A 409 with `"stale": true` (#183: GitHub contradicts the controller's facts, and it is reading them again) shows
"Refreshing from GitHub…" instead, with that PR's button off. The page keeps polling `state` until its facts are newer
than those the tap was sent from (`ts` less `facts_age_s`, the controller's clock). If that state offers the same item,
head and mark on the same mount, the same approval goes again, once, and its answer shows as any other; a second stale
answer is shown as text and waits no more. If the head moved, nothing is sent and it reads "the PR changed since you
looked: approve again". Otherwise nothing is sent and the state's own reason shows. Each PR waits on its own. After
4 minutes it stops, even when the first read after a sleeping tab wakes has fresh facts: "the refresh from GitHub didn't
finish, so nothing was approved". A new mount drops every wait.

**Train state.** The controller's `train_state` (approved, merging, merged, deploying, deployed, failed, held, with
`hold_reason` on its own line under the pill; `none` shows nothing; an unknown word shows as is). When the controller
gives `approval_carried_from`, a line under it reads "approval carried from 0123456" (that head's first 7): the owner
approved an older head, and a push since kept the approval. When the controller gives `ship_when_ready` (#130: Trakker
marked the PR on the owner's word), nothing shows while it waits, with Merge & deploy still offered, and a line
reads "approved by you, via Trakker" once `fired` (the controller wrote the approval from it), so it's never passed off as
the owner's own tap. When the controller gives `caution` (#258: Trakker's own advice, `maestro caution`), a
line just above Merge & deploy reads a warning sign and "Trakker: REASON", as text; Merge & deploy stays offered and
unchanged. When it gives `hold` (#505: Trakker's hold on an approved PR, `maestro release hold`), the PR reads held and a
line says "Held by Trakker: REASON", or "Held by you: REASON" for the owner's own (#1591), with **Merge anyway** beside it: two taps, as Merge & deploy is, which send
`lift-hold` with `{item, hold}`, `hold` the hold's `id`. After a push since the approval, "approved at 0123456 · carries to 89abcde" shows above it, there and on Approvals. Approvals lists held PRs last, under "Approved, held", and its count leaves
them out. An approved PR that isn't held has a **Hold** button (#1591): the first tap asks for a reason, which may stay
empty, and Confirm sends `hold` with `{item, reason}`. A deployed item leaves
the controller's `items` when its train closes, and the box goes back to the ledger's word. Without the controller, `data.ledger_train_state`
maps the ledger fields in `status --json` `sessions[].items[]`:

| ledger | train state |
|---|---|
| `deployed`, or `deployed: true` | deployed |
| `merged`, or `merged: true` | merged |
| `ready` (the owner's approval on this page) | approved |
| `building`, `pr-open`, `blocked` (a worker's own block, not a train hold), `dropped` | none: the box shows the ledger word |

The ledger can't say merging, deploying, failed or held. The pill's tooltip names its source.

**The description.** The icon opens a popover with the PR's ref, title, description and a link to the PR, all set
with `textContent`; Esc, × or a click outside closes it. The controller's `title`, `url` and `body` come first. Without
them, the Maestro server reads the release controller's cached facts read only: `facts-latest.json` in the train state folder
(`TRAIN_STATE`, else `TRAIN_LEDGER`'s directory, else the project's as bin/maestro finds it, [A page per project](operations.md#a-page-per-project)), re-read when its mtime or size changes, at most 16 MiB. `items[]`
gives `title` and `url`, `release_details[ref].body` the description. Titles and bodies go through bin/maestro's
`clean` (no description at all if `clean` is gone) and a body is clipped at 20000 characters with the owner API's
"[clipped: the rest is on the PR]" (`PAGE_BODY_CLIP`). The icon always opens the popover (#400). With no description
anywhere, the popover shows the ref, the title and the "Open on GitHub" link (the facts' link, else one built from its
repo's `url` in status `repos`, `data.pr_link`), and reads the description through
the page server: `GET /api/pr-body?ref=REF` starts one `maestro pr-body REF --json` (one `gh pr view`, its own
`GH_TIMEOUT_SECONDS`, and the server's `PR_BODY_TIMEOUT_SECONDS`) on a thread of its own and answers `loading` at once;
the popover asks again each second while it's open on that PR, up to 30 times. The answer is cleaned and clipped as
above, and kept for the server's life, so a second open reads nothing; a failure is kept too, shown with the link, and
read again only after `PR_BODY_RETRY_SECONDS` (300). Only an `https://github.com/` URL is ever a PR link
(`data.pr_url`, `prUrl`). Those are the page's only GitHub calls, with an id card's `ref-body` below.

**Ids (#498).** Every id in the page's text is a button (`idref`, dotted underline). A PR or issue opens a small
preview card (`#idpop`). Anything else opens its normal view in the detail pane (`openLinked`). The text is Trakker's
replies and the owner's messages (`<RichText>` / `parseRich`, not inside inline code or a fenced block),
pushes, and an agent pane's question and parked labels. An id is one of these:
- a queue item `qN`;
- an engagement `eN` or a task `eN.tM`;
- `REPO#N` for a repo in status `repos` (the state's `id_repos`);
- a bare `#N` while status lists a repo (#574), not inside a word (`page#3`), after `/` (a URL's anchor) or `&` (an
  entity), nor followed by a letter (`#12abc`; `#fff` has no digit to start). An all-digit colour such as `#333` reads
  as one;
- a listed agent's nickname, whole and case as written (not inside a longer or hyphenated word).

When the set of names or repos changes, the chat is drawn again, so old messages gain or lose their links. What a tap opens:
- **An agent:** its pane, with the Agents list beside it. An agent that has left the list isn't a link.
- **An engagement:** its page, finished or not.
- **A task:** its engagement's page, with the task's row in view and focused.
- **An item:** its Open items detail. An item that isn't in that list (settled, parked, or of a kind answered
  elsewhere) shows what `GET /api/id?ref=qN` holds of it there: its title, state, text, Trakker's pick, and a link to its
  agent's pane.

On a phone the view covers the chat. Opened from the chat, its Back names the open tab ("‹ Trakker" or "‹ Status") and returns there, where the owner
left it (`chatLink`). Opened from anywhere else, Back goes where it goes from the list.

A PR's or issue's card asks `GET /api/id?ref=REF`, every 1.5 s while the answer is `loading`, up to 36 times, as an
item's look-up does. The server first checks the ref against status (`data.id_kind`), so anything else is "not found"
with nothing read. Each kind's read:
- **An item:** `maestro item qN --json` (open and settled; "isn't in the queue" is not found).
- **A ref:** one `maestro ref-body REF --json` read (#678) gets the title, description, and link for an issue or PR
  from GitHub. The card keeps its Maestro agents and any ledger state. An unavailable look-up
  says so and keeps the local details and GitHub link when known. Reads start only on a tap, off the request thread.
  Requests for the same ref share the read in flight and reuse a successful result for five minutes.
- **A bare `#N` (#574):** with one repo in status it's that repo's `REPO#N`, as above. With
  several, its repo comes from what Maestro has seen, with no GitHub call: the ledger's entries and the engagements'
  PRs (`maestro board --all --json`) in one of status's repos with that number. One fits: that ref's card, titled
  with it. Several: a `pick` card listing each to tap. None: the picker lists every configured GitHub repo.
  No GitHub read starts for a picker until a repo is chosen. A board that can't be read says why.

The `item` and `board` reads run on a thread and are kept `ID_READ_SECONDS` (30), so a run of taps costs one read. A
read whose queue store couldn't be read (`queue_file.error`) is that error, never "not found". A
card shows its title, its state and age, text (cleaned and clipped at 600), who's on it, and a link to GitHub
(`prUrl` only). The plan is `skills/maestro/id-cards-plan.md`; the owner later replaced its cards for agents,
engagements, tasks and items with their normal views.

**Orphaned PRs.** A PR is orphaned when it's in the controller's `items` (every unfinished PR on its board, and the
active wave's members) but no listed agent's PR boxes show it: its agent has ended and left the roster, or no session
ever held it. Only those the owner can act on or that are still moving are listed (r237): approvable (`can_approve`),
or a `train_state` of approved, merging, deploying, held or failed. Merged and deployed are listed only while the active
train's `items` hold the ref, since the controller says merged both for a wave member still owed its deploy and for a
long-merged PR with no wave; outside one they drop out, as does `none` that can't be approved and any state the page
doesn't know. Past that filter two more show here: a PR Maestro's own session holds (Maestro isn't in the list), and,
briefly, one a listed agent has just opened, since the controller is read every 5 s and the roster only every 30 s (longer while the
status read fails and the last good roster stays). A listed agent keeps its boxes whatever its state, dead or finished included, so its PRs are never
orphans. The page works this out itself after every controller read and every `state` event, matching refs
exactly as a box looks the controller up (`item` against each agent's `working_on.prs[].ref`); the controller's keys are
already folded through its aliases (a bare name absorbed into a PR leaves the board), so one PR can't be listed under
two refs. The orphans get one row in the agents list, "Orphaned PRs", after the agents and before "Other open items",
with a red badge counting those the controller says can be approved now (none at 0; the row stays while any listed orphan
exists, and the pane's header gives the total). It's shown only when there's at least one, the controller was read and the roster has
loaded: with no mount, a 403, no answer or any other refusal there's no row (the reason line under an agent's boxes says
why), and no PR is claimed orphaned. Its detail draws each orphan, in the controller's order, with the same PR box an
agent's Working on uses: the controller's `state` as the box's word ("no ledger state" when it has none), its train
state and hold reason, the description, and Merge & deploy or the controller's reason, with every rule above (two
taps, the grace, the disarms, one write at a time, the answer under the box). The arm belongs to the item, not the
pane: a PR an agent now shows takes its box, and an armed Confirm with it, to that agent; one that leaves the
controller's list disarms. When the last orphan goes, a selected "Orphaned PRs" row falls back to the first row, as
for an agent that leaves the roster; one failed controller read does the same, and the selection stays on that agent
when the row comes back. A reload starts with no controller read, so a kept pick of the row falls back too.

## The release train

**The icon.** A steam locomotive button in the top bar, there only while the controller's `train` isn't null, `stranded` isn't
null, or a train note waits to be dismissed (#980). Its background is the train's state, in the strip's pill colors:
held, failed and unclean red; merging, pinned and deploying blue; merged and stranded amber; anything else, and a
note with no train, grey. A train with blocked or skipped items, or holds, is red whatever its state. Its label names
the state ("Release train: deploying, blocked"; "Release train: no train now" for a note alone). A tap shows the strip,
another hides it and drops any armed action and its reason. The strip starts hidden, and nothing opens it but a tap:
when the icon goes (the train ends, a read fails, the page's controller changes) the strip goes with it and the next
train starts hidden. When the controller can't be read there's no icon and no strip, even with a note waiting, and the
top bar's health line says "train status unknown: WHY" (not on a page with no controller mount, a loopback page's
included, nor while the first read is out). The note stays, and the icon is back with the next good read. Failing reads close the strip once, as they start; a
strip a write held open stays open, and so does a strip whose write answer no good read has followed yet, so
the answer shows when reads recover. A write that's
out keeps the icon and the open strip, even when a read sees the train gone first, so its answer lands in it, and the answer to a Request deploy opens it.

**The strip.** Full width under the live line, shown while the icon is there and tapped open. `parseTrainState`
reads it: `wave` (a JSON integer, 1 or more), `pin` (8 lower-case hex, or null), `token` (16 lower-case hex), `state`,
`items`, `holds`, `requested`, `failed_repo` and the three offers. Its first line is "Release train", "Wave N", the
state as a pill, one chip per repo with its PRs (`items` grouped by the part before `#`), and the pin (and "your Request
deploy" when `requested`). After the merge step `items` holds only what merged, so a red "blocked: ..." chip and an amber "skipped: ..." chip
name the `blocked` and `skipped` items apart from it (#152), and each has a line under the strip, "item: reason" as text (an old
controller that sends neither field shows none). Then each hold's `reason` on its own red line (without one: its repo, "held" and `until`), or,
for a failed train, "`failed_repo` deploy failed", then ": `failure_reason`" as text when the controller sends one, and
"the run" linking `failure_url` only when it's an `https://github.com/` URL (both fields come with release-h3; without
them the line stops at "deploy failed"). Last, the actions.

**Deploy now, Override, Abandon.** Each is a button only when its `can_deploy_now`, `can_override` or `can_abandon` is
exactly `true` and what its write sends back can be read (the wave and pin for Deploy now and Override, the wave and
token for Abandon). An action not offered shows its reason as small text only where the owner would look for it:
Abandon's on a failed train ("No Abandon: …"), and on a held train that offers neither Deploy now nor Override, one
line with the first of their reasons. Otherwise nothing. All take two taps, with approve's double-tap grace (a confirm within 0.5 s of arming only arms):

- **Deploy now:** the first tap arms it ("Confirm: deploy wave N now"); the second sends `POST <mount>/api/deploy-now`
  `{wave, pin}`. It disarms after 10 s.
- **Override:** the first tap shows a reason field (at most 300 characters, the contract's) beside "Confirm: override
  feed's dev quiet window, wave N" (the repo and window of the first hold that names one, else "the hold"). The reason
  is optional (#1290): the confirm sends `{wave, pin, reason}` with the reason trimmed, empty if nothing was typed, and
  the controller records "no reason given" (Enter in the field is the same confirm).
- **Abandon:** the same, "Confirm: abandon wave N", sending `{wave, train, reason}` with `train` the state's `token`.

The body is exactly the contract's fields, `wave` a JSON integer, from the train that was rendered when the first tap
armed it. Override and Abandon disarm after 10 s too, but not while their reason has the focus or any text. Every
state read disarms an armed action whose wave, pin or token moved, or that isn't offered any more, and clears its
reason (a reason typed for one train never goes to another); a confirm tapped after that sends nothing (Deploy now's
only arms again, on the new state). `<TrainStrip>` keeps the uncontrolled reason field mounted across React renders, so a
reason being typed keeps its text and focus through the 5 s reads. One send per
confirm. The answer shows as text under the actions: the controller's `message` on success, any `error` verbatim
(400 to 503, as for approve), a 403 with no JSON as "not signed in as the owner", no JSON or no answer said so. The
state is re-read after every send. The answer, with a Dismiss button, stays until it's dismissed or the next action is
armed. When the re-read finds no train (the write closed it, or a 409 because it had closed), the strip stays for it with
"no train now"; when the read fails, with "train status unknown:" and why. Only a state read that worked says there's
no train.

**Repos that release with their own command (#1591).** When the controller gives `releases`, `<ReleaseRows>` shows a row
for each repo above the strip, and the strip goes under "Old train", only while it has something to show. The same icon
opens both, and shows the worst of both: red for failed, crossed out for no recent answer, blue for working, amber for the
old train's merged or stranded work, grey for quiet. Its words are only in its tooltip and label. Each button takes two
taps, as Deploy now does, and is there only while the controller offers it (`docs/owner-api.md`, `releases[]`). A button
that worked shows in the row's next state; one that didn't leaves its error in the row. With no such repo, the icon and the
strip are as described above.

**The last abandon (#213).** With no train, a read that worked, and the controller's `last_abandon` set, the strip
shows "no train now" and one line under it: "Wave N abandoned by WHO: REASON · HH:MM" (the day too when it isn't
today), WHO being Trakker for `by` `maestro`, "you" for `owner`, and the release controller for `captain` or none.
The reason is text. It has nothing to tap, and it goes once a train holds again (the controller sends `null` then).

**Request deploy.** A button at the right of the top bar, shown whenever the controller answers. Enabled only when
`request.can_request` is exactly `true` (and `repos` names at least one repo); otherwise disabled, with `request.reason`
as its title and as small text beside it, except while a wave is simply running: then no reason shows, since the strip
shows the wave (#226). A failed wave's reason still shows. A click opens the picker: one checkbox per repo in `request.repos` (each a
repo key, `[A-Za-z0-9]+`, once, in the controller's order), nothing else per repo, an optional reason (at most 300
characters; blank is recorded as "no reason given", #1290), and the confirm, "Request deploy: web, api" naming the checked
repos in that order, disabled until at least one repo is checked. It sends `POST <mount>/api/request` `{repos, reason}` once per confirm
and re-reads the state. The answer shows in the strip, "Request deploy: " and the controller's words, with Dismiss, not in
the picker: the owner may close the picker while the request is in flight, and a success disables the button that would
reopen it. A success also clears the picks and reason and closes the picker; a refusal leaves them for another try. Esc,
a click outside it or its button again closes it.

**Production writes.** (#185, #197, #681) The controller's `writes` supplies one row per visible write in the
proposing agent's "Production writes" section. A proposed write has View and counts toward the pending badge.
On approval it stops counting as pending (#259) and the same row becomes a read-only run status. A successful
run seen finishing on the page shows green for three seconds, then fades over one second. With reduced motion it
stays opaque until it goes away. Failed and unknown rows are red and stay until Dismiss clears them from this
page (persisted in `localStorage` per controller mount and synced across tabs, #921), without changing the controller record or settling the queue item. Rejected, withdrawn, expired and superseded
writes are not shown. A write goes to the listed agent whose `session_id` is the write's `proposer_session`
(never by `proposer`, a display name two agents can share); a listed agent is any roster row, dead or finished too, as
for Orphaned PRs. A write no listed agent proposed (its proposer has ended, or a project tool such as an SRE watcher
proposed it), and every write while the roster hasn't loaded, goes under "Other open items", which the page adds to the
list itself when the server sent none. Each proposed write counts toward its row's red badge, and toward the top bar's marker until Approvals shows it.
The entry has no Approve or Reject. On a proposal, View opens the write's
overlay, built like the PR description's (a close X top right; Escape or a click on the backdrop closes it too), which
shows the reason, the folder it runs from, and then, byte for byte in a `<pre>`, the command and every sealed and bound
file with its name and the start of its SHA-256. Every control, format, private or unassigned code
point, and every separator but a newline and a space, shows as a marked `\u{XXXX}`, so a carriage return, a tab, a
bidirectional override or a zero-width space can't hide in what the owner reads. An open write says that sealed and bound
files are best effort. Approve and Reject are at
the overlay's bottom, and nowhere else. Approve shows only when
`can_approve` is exactly `true` and the page could read the hash and every file whole; else its `approve_reason` as small
text. Approve takes two taps, as Deploy now does, and sends `POST <mount>/api/write-approve` `{id, hash}`, the hash of the
state that was rendered, never text; the next read disarms it if that hash moved or Approve isn't offered. Reject arms an
optional reason field (at most 300 characters; blank tells the proposer "no reason given", #1290) and a confirm, and sends `POST <mount>/api/write-reject` `{id, reason}`.
One send per confirm, one controller write at a time across the page, the answer shown under the write (in the overlay
and on its entry) as text while it is still proposed, and the state re-read after every send. Closing the overlay
disarms it, and it closes itself when a good read no longer lists its write as proposed or the mount changes, so no
stale button stays: on approval the overlay and its answer close and the entry becomes status only. On rejection the
entry also goes away. A failed controller read
closes nothing and takes nothing away: the entries, the red badges and the overlay keep the writes as the last good read
gave them (a mount change clears them), the writes section says "Showing the last read:" and the read's problem, and
the overlay says "Write state unknown, showing the last read:" and the problem. It disarms an armed Approve and shows
Approve and Reject disabled until a read works again; an armed Reject keeps its field and the reason typed into it, with
its confirm off, and a good read that still offers it turns the confirm back on.
Reject and its confirm are the neutral secondary button, the shape and size of Approve. `<WriteOverlay>` reconciles in
place across the 5 s reads, keeping each block's scroll, the overlay's scroll, and a typed reject reason with its focus.

**The running icon.** (#1638) A running man in the top bar, after the train icon, there while a write is `approved` and
not `waiting`, `launching` or `running`, while its success still shows (above), and after a failed or unknown outcome until
Dismiss. It's blue, green once only successes are left, and red with any failed or unknown write. With two or more it
shows how many it lists, in the same colour. It moves only while a write is launching or running, never with reduced motion. Its label names
each write and its state. A tap shows the list under the release train's strip and another hides it; it starts hidden,
and it hides when the icon goes. The list has the same rows as the agents' screens, so Dismiss in either place clears
both. A row says "running for 4m" from `started_at`, or "ran for 4m" once it succeeded or failed. When a
controller read fails, the icon and list keep the last good read: the icon stops moving, its label says "from the last
read", and the list says "Showing the last read:" and the problem.

**A change of mount.** The mount in `/api/state` can change while the page is open (the server restarted with another
project, or with none). Everything that leads to a controller write or shows its answer belongs to one mount:

| state | on a change of mount (to another, or to none) |
|---|---|
| the controller's state (items, train, request) | dropped at once ("reading the release controller at …") on the `/api/state` read that names the new mount, even while a read of the old controller is still out: no button from the old state stays. Every controller answer carries the mount it was sent to; a state read from a mount that isn't current any more is discarded when it arrives, and the new mount is read |
| Merge & deploy's arm | keeps its mount; dropped (the state is gone, and its mount differs), and Confirm posts only to the arm's mount |
| Deploy now, Override and Abandon arms | the same; dropped, and their reason drafts cleared |
| the Request picker's draft (picks, reason) | bound to the mount it was opened against: closed and cleared; Confirm needs that mount to be the current one |
| answers shown (under a PR, in the strip) | cleared |
| a write in flight | left to finish (it went to its own mount); the one-write guard holds until it answers; its answer says "from <mount>: …"; a late Request success leaves the new mount's draft alone |
| the 10 s disarm timers | cleared with their arms |

## The conversation

**Which session is Maestro.** `chat.MaestroFinder` scans each live roster session's transcript (whole file, a byte check
for `maestro` before any parse, resumed from where the last scan stopped) for a real row: a user row, not meta, sidechain,
tool result or peer, whose content is a command row naming `/maestro`, or an assistant `Skill` tool_use with
`skill: maestro`. Quoting either doesn't count. The newest `started_at` wins. `--maestro` overrides.

**The tail.** The last 4 MiB of `~/.claude/projects/*/<sessionId>.jsonl` (the roster's `transcript.path`), or as much
further back as it takes to hold 100 messages, at most 32 MiB (`chat.tail_front`): pictures land in the transcript as
base64, and a few can fill 4 MiB (#1613). Re-read every 3 s when its size or mtime (or
`maestro.db`'s and its WAL's, which hold the inbox) changed. Only what's new is read (#378): each row is worked out once (`chat.row_steps`: `clean`, paste unwrapping, push JSON) and kept by its
offset, a transcript that grew in place is read from where the last read stopped, and the fold (`chat.fold_steps`)
replays every kept row on each refresh, so the entries are what a full read of the tail gives. A shrink, a new inode or
path, the same size with a new mtime, or an append of 32 MiB or more reads the whole tail again. An inbox, store or
status change alone reads no transcript.

The initiative filter does not affect chat. Tapping a reply’s time shows its id.

| entry | rows |
|---|---|
| Owner (blue, right) | user rows with `origin.kind` human: typed, queued, or a taken suggestion. Also a `queued_command` attachment with `origin.kind` human: a message that arrived mid-turn and was absorbed has no user row of its own. Nothing is merged. In the real transcripts an absorbed message is a `queue-operation` remove plus this attachment, the two linked by `deliveryId`/`delivery_id`; a queued message that became its own turn is an enqueue plus a user row (`promptSource` queued). No field links an attachment to a user row (`source_uuid` names no row in the file), and none of 18 absorbed messages in 60 recent transcripts also had a user row of its own. So every owner row shows: a rare double line is cheaper than a lost instruction. A `!` command shows too, as `!` and the command, from its `<bash-input>` row, which Claude Code writes with no `origin` (seen live, 2.1.322). Hidden: slash commands (tagged or bare), `<local-command-*>` rows, a `<bash-*>` row with `origin.kind` human, meta, sidechain, tool results, and the forwarder's paste of pushes (the urgent ones show from the inbox): text starting `[Maestro watch: information]`, or exactly one `<pasted_content id="X">` block, matching ids and only whitespace around it, whose text starts with it, as a batch queued mid-turn lands (#263). Any other paste shows, the header further in included |
| Shell (dashed, right, monospace) | a `!` command's output: the `<bash-stdout>`/`<bash-stderr>` row with no `origin`, the two parts unescaped (Claude Code HTML-escapes them; the input it doesn't), joined, through `clean`, cut at `SHELL_OUTPUT_CHARS` (2000) with a count of the rest; "(no output)" when both are empty |
| Trakker (white, left) | assistant `text` blocks, under the speaker name Trakker: the agent is Trakker (#11). The chat panel names the agent Trakker throughout (q214): its title, the box's placeholder ("Answer Trakker…"), "Trakker is working…", and the send status words. The page title, its heading and the other panels stay Maestro. Rows of one turn join until the next user row that isn't a tool result, or the next shown entry. No tool calls, no thinking. Leading lines that repeat the pushes just before it are dropped. A turn whose text ends in a line that is just "Posted" shows none of its replies, unless the owner wrote during the turn (#1665, `chat.fold_steps`) |
| Push (box) | only an urgent push (`push` urgent) shows, a red box with a solid red border; the page leaves every other one out (#1665, `shownInChat`), and `maestro pushes` keeps them; no text tag and no hover title. Source: a task notification whose content holds `<summary>Monitor event: "Maestro pushes"</summary>`, from a user row or a `queued_command` attachment, each JSON line in `<event>` one push (`push`, `text`, `at`). The same `at` and `text` seen both ways shows once. A non-JSON event (`[Monitor expired ...]`) and every other task notification are hidden. So is the release train's routine information (#397, `chat.routine_train`): a line push whose `kinds` are only `release_notice`, `deployed`, `release_batch` and `release_wave` (#716), unless the batch skipped or blocked a PR (or its line doesn't say) or a deploy is "not verified". The watch, the inbox and `maestro pushes` keep it. A "needs reading" push Trakker has dealt with is marked handled (#496, `chat.mark_handled`): a line push whose kinds are only `turn` and `turn_question`. One that names its turns (`turns`) is handled once each is off its session's `unread_turns` in a status read that began after the push, so a mark (or the owner's reply after it) clears it and a multi-agent push stays while any of its turns is unread; a session status can't list whole keeps it. One from before the watch named its turns is handled once a reply of Trakker's starts after it. The server works it out, so a reload shows the same; a status change alone re-marks the pushes, with nothing read again |
| "Trakker is working…" | Trakker's roster `state` is `working` (as fresh as the last status read: 10 to 30 s) and the newest turn holds something the owner wrote, so an automatic update doesn't show it (#1665) |

Every string from a transcript goes through bin/maestro's `clean` (ANSI, invisible characters, secrets) and reaches the
page through `textContent` only. Inline `` `code` `` and `**bold**` become DOM nodes, never HTML. Times are ISO UTC on
the wire and local on the page. The log stays scrolled to the bottom unless the owner has scrolled up.

The page runs one chat fetch at a time. A refresh requested during a fetch (a chat stream event, a send, or a cancel)
runs once after it. A response whose `seq` is older than what's applied is dropped before it touches anything, and a
changed `boot` (the server restarted, so numbering began again) clears the page at once and starts over from a full
read. The page updates the log whenever `order` changes, so a row that drops out of the tail leaves the page even when
no entry changed. `<ChatPane>` renders keyed React rows (`key={"e:" + entry.id}`) from `chatStore` (#378): new entries
insert at their position, changed entries (such as a growing reply) update in
place, removed entries unmount, and unchanged message DOM nodes stay put. Day lines, the outbox's
bubbles and the working row are derived on each render. A day line goes only above an entry that draws (#566). "No conversation yet." shows with no outbox when the log is
empty, or when nothing draws. Shown ids, new photo links, restarts and
the log going unavailable all flow through the same declarative render.

**The Chat and Status tabs (#1665).** On the page the Chat tab carries Trakker's name, or the one the project chose with
its picture or emoji, and a long name is cut short (#1671). Status lists what Trakker posts with `maestro post`, from `status_posts` in
`maestro.db`: the newest 200 on load, then every newer one. It doesn't depend on Trakker's session. The message box and the
conversation stay mounted behind it, so a draft and the scroll position keep. Anything that fills the box or jumps to an
urgent push opens Chat first (`uiStore.showTabletChat`).

The tab that isn't open has a dot while it holds something newer than its seen mark: the newest reply, shell output or
urgent push's `at` in Chat, never the owner's own message, and the newest post's id in Status. Marks live in
`page_tab_seen`, saved by `POST /api/chat/seen`, and never move back, so opening a tab on one device clears its dot on the
others. The open tab is marked only while it's on screen in the window in use: the page visible and focused
(`document.hasFocus()`; on a phone, meaning the phone layout with a touch pointer, visible is enough), with no drawer, detail or modal dialog over it (`useModalOpen`). A save that fails goes again with
the next read.

**Urgent pushes.** The page is the only place an urgent push reaches the owner, so it stands out. The top bar shows
"N urgent" (red, hidden at 0) for the urgent pushes he hasn't seen, and the tab title reads "(N) Maestro" while N > 0.
A click on the count scrolls the oldest unseen one into the middle of the conversation and outlines it for 2 s; the
click alone doesn't mark it seen. Seen: at least half the box has been on screen, inside both the conversation pane's
scroll area and the browser viewport, for 1 s while `document.visibilityState` is `visible`. Between 600 and 900 px the
page itself scrolls, so the pane can be off screen. On a phone, no dwell runs while the agents drawer or an agent's
overlay covers the conversation (the observer can't see what covers a box), and closing it starts a full second again. This uses one `IntersectionObserver` with the implicit root (the
viewport), threshold 0.5: its ratio is the box clipped by the pane and then by the viewport. Each box gets a timer that
a hidden tab, the box leaving the screen, or a render without the box (it left the tail, or the log is unavailable)
cancels; a re-render that keeps the box doesn't. Urgent pushes more than 24 h old when
the page loaded count as seen, so a backlog doesn't; the cutoff is fixed at load, so a push that ages while the tab is
hidden still counts. Seen marks live in `localStorage` as one key per push, `maestro-ui-urgent-seen:<id>`, whose value
is the push's `at` in ms (empty when unknown). A tab only ever writes its own marks, so two tabs marking at once can't
drop each other's. On load the page reads every mark, removes those older than the 24 h cutoff, and copies the first
release's single key (`maestro-ui-urgent-seen`, `{"v": 1, "seen": {id: at ms}}`) into keys of their own before removing
it. Another tab's mark arrives by its `storage` event. Marks are keyed by push id, not `seq`: a push's id is its `at` and a hash of its text, the same after a restart, while `seq` restarts
with each `boot` and moves whenever an entry changes. Every storage call is in try/catch; when storage throws, seen
lives in the tab's memory. Without `IntersectionObserver` nothing is marked seen, and the count and click still work.
Only fields the chat entries already carry (`id`, `kind`, `push`, `at`, `text`) are used.

## The top bar's marker

One marker says how many things that need the owner are new to this browser (#1655): a red count on the hamburger at 600 px
and narrower, an amber dot on the conductor image above that, with "N new" in that button's label. `topMarker.ts` counts
each open item, proposed write and approvable PR, and each command, run and permission, until it has been on screen:

- an open item in the Open items list, or opened on its own (on a phone, in its agent's view too);
- a write or a PR on the Approvals page;
- a command, a run or a permission, which the Open items list leaves out, in its agent's view.

A new revision of an item, or new commits on a PR, are new again. The marks are in `localStorage`, per project. The
counts in the lists ("Open items (2)", "Approvals (1)", each agent's badge) don't clear: they show everything outstanding.

## On a phone

At 600 px and narrower the page is the conversation with Maestro alone. The top bar keeps Request deploy (top left),
the urgent count, Maestro's alert pill and the health line; the agent count and the heading go.
The live line isn't shown on a phone. While the running icon and the urgent count both show, the UTC clock is hidden, so the top
bar keeps to one row with every icon showing at 360 px and up. The train icon sits in the top bar as on a desktop, and its strip shows above
the conversation, whole, when tapped open. Open, it scrolls inside a third of the screen at most, and the conversation keeps at least
260 px (the page scrolls beyond that). With the keyboard up the box wins (#176): `app.js` pins the page to
`window.visualViewport` (the class `vv` and `--vvh`/`--vvtop` on the html element, re-read on its `resize` and `scroll`),
so the strip's third and the conversation's log shrink with the visible height and the box stays above the keyboard and its
AutoFill bar, a log at its newest message staying there; not under pinch zoom or without `visualViewport`. A hamburger (top right) opens the lists as a drawer from the right. Its red badge is the top bar's marker (above),
and the conductor image has none. A tap on a row opens that agent's pane as a
full-screen overlay; "‹ Agents" goes back to the list and × to the conversation, and Esc closes the overlay, then the
drawer. Only a tap opens the overlay: the selection restored from storage, or the first row by default, doesn't. The
overlay closes when its agent leaves the list, so a poll never puts another agent's buttons under the owner's finger.
Crossing the breakpoint (a rotation, a resized window) closes both.
These are the same nodes as the wide layout (`.list` and `#detail`, rendered by `<App />` inside `<div id="root">` with
`#root` flex pass-through rules across all three breakpoints in `static/app.css`), restyled by the classes `uiStore` puts on
`#page` (`drawer-open`, `detail-open`); the stylesheet's phone block holds the phone rules, and `uiStore` asks
`matchMedia("(max-width: 600px)")` only to decide whether a row tap opens the overlay and whether to pin the page. Above 600 px nothing changes.
Text fields are 16 px there, so iOS doesn't zoom on focus. On load, `bootstrap.tsx` mounts `<App />` into `#root` (or, if
a browser loaded a pre-cutover `index.html` across a deploy, clears `document.body` and creates `#root` first).
