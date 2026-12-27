# Delivery

## The write path

The only write to anything outside the UI's own files. `sender.py`, `rexio.py`. It is the relay's Rex paste path
([guarded paste path](../../references/messaging.md#the-paste-path-r11)): one Rex write, a bracketed paste of the message and its Enter together, so
nothing is ever left typed and unsent in Maestro's box.

**Text rules** (`prepare_text`, refused at the API with the reason, nothing queued): the relay's paste rules, less its
header, since this is the owner typing. CR and CRLF become LF (a CR in a paste would send early); a tab becomes a space
(Tab drives completion in the box; the relay refuses a tab, the UI converts it, so no tab byte is ever written); runs of
spaces collapse and each line is trimmed, as `compose_relay` does. Refused: any control or format character, ESC among
them, so no escape sequence and no `ESC[201~` end-of-paste can ride in the text; a leading `/` (Claude Code would run
it); a leading `!` except from the owner's login (`!` commands, below); a `<pasted_content` or `</pasted_content` tag
(that's how a long paste is marked, so delivery couldn't tell it apart); over `PASTE_FILE_CHARS` (100,000) after
conversion. A message over `MAX_RELAY_CHARS` (4000, bin/maestro's) goes as a file (#396): the owner's words, whole and
as typed, in a 0600 file in `chat-pastes/` beside the outbox (named by the time, kept 30 days), and a two-line message
that is sent and shown instead: the text's first line, then `Sent as a file, N characters: @PATH (attached; if it
isn't, Read that file).` Photo lines stay after it; a `!` command over the limit is refused. An `@` and non-ASCII text go as typed (#72, the owner's call): a pasted `@word` doesn't open the
file picker, though an `@` before a real path attaches that file to Maestro's turn. Smart punctuation is no longer
converted to ASCII, since nothing refuses it now. Multi-line text stays one turn, at any line count.

**`!` commands** (#42). A message starting with `!` runs in Maestro's session as a shell command: a pasted `!` line
switches Claude Code to bash mode exactly as a typed one does (seen live, 2.1.322), idle or mid-turn, where it queues
and runs when the turn ends. A `!` pasted during a turn of tool calls is never absorbed into that turn, as plain text
pasted alongside it was (a `queued_command` attachment): it waited and ran after the turn as its own `<bash-input>` row
(seen live, three Bash calls in a row). Since it runs in Maestro's shell, only the owner's authenticated login may send one:

- Tailnet mode only. tailscale serve vouches for `Tailscale-User-Login`, and `/api/send` is reached only with exactly one,
  the owner's ([Security](operations.md#security)). The server hands that login to `Sender.request`, which takes a `!` line only when it's the
  `--owner` login, and records it on the `requested` row as `login`.
- Loopback mode refuses one: its token proves a local reader of `ui.json`, not the owner, and a login header there is
  no substitute.
- Before the claim, the attempt checks the entry's recorded `login` against the owner again, so a row the server
  didn't write (an edited outbox) is `refused`, with nothing written.
- One line, with a command after the `!` (Enter would run only a first line; a bare `!` would leave the box in bash
  mode). The inner spaces are kept as typed, since the shell reads them; the line's ends are trimmed. The other text
  rules hold: no `<pasted_content` tag, `MAX_RELAY_CHARS` at most. A 900-character
  `!` line went unwrapped and ran, live.
- Delivery is its `<bash-input>` row: a user row with no `origin` whose content is `<bash-input>`, the command after
  the `!`, and `</bash-input>`, matched with all whitespace set aside (`sender.shell_matches`, #74). Claude Code writes
  the command unescaped, `&` and `<` included, as its box held it: the row may keep the space after the `!` or drop it,
  and a long command can carry the box's line breaks and indent, even mid-word, or a space where one was (all seen in
  Maestro's transcript). An exact match left those bubbles pending for good. Commands that differ only in whitespace are
  one group, taken oldest first. `how` is `shell`. The same text in a human row confirms nothing.
- **Not seen.** A sent message, `!` or not, that its transcript hasn't shown within `NOT_SEEN_SECONDS` (two minutes)
  reads "sent, not seen in Trakker's transcript yet", with Dismiss, instead of waiting forever. Delivery still watches
  it: a `!` queued behind a long turn runs when the turn ends, and its row clears the bubble then. Nothing is sent again.

**Once per press.** The page allows one send in flight, from the button, ↵ and ⌘/Ctrl-↵ alike (⇧↵ is a new line; an Enter inside an IME composition, and a held key's repeats, send nothing), and sends a random key with
the text. A retry of the same text (a double press, a lost response) reuses the key, and the server, under the outbox
lock, answers a known key with the first entry's id and queues nothing. The guard is released as soon as the POST
answers; the chat refresh it asks for runs on its own and is never waited on.

**The outbox.** The `outbox_events` table in maestro.db, append-only, written under its own flock
(`ui-outbox.jsonl.lock`) in one transaction per step and read back (`skills/maestro/docs/operations.md`, "What
maestro.db holds"). One row per step. The fold accepts a step only from the states in `ALLOWED_FROM`, checked under the
lock before writing, on a fold read then. Every other reader (`Outbox.entries`: each chat read, publish and tick) gets
the last fold until a row is written: the store's newest row id changes (#378). With no store yet there are no entries
and a send waits for one. A store that can't be read, or doesn't hold the outbox though it was moved in, reads as no
entries and refuses every write, never a fresh outbox whose ids would start again at m1:

| step | from | meaning |
|---|---|---|
| `requested` | new | the owner pressed Send |
| `written` | requested | the claim, recorded before the Rex write, with the transcript cursor and what the guard read. The only way to write, so once ever. Written whole (short writes looped) and read back; a claim the file doesn't hold whole writes nothing |
| `sent` | written | the write returned |
| `failed` | written | the write errored or was refused after the claim: the paste and its Enter may or may not have gone |
| `delivered` | written, sent, failed (and the old `typed`, `stuck`) | the pasted row (or a human `queued_command`) appeared in Maestro's transcript after the cursor, in the same file, its text, with any `<pasted_content>` wrapper set aside, exactly the prepared text. The row's offset is recorded: one row confirms one entry. Entries with the same text go oldest first; a row that could be either's (past the next one's cursor) settles nothing until there are rows enough for all. An entry written once and then dismissed stays in that count: its cursor still counts and it still takes a row in its turn, so dismissing it never hands its row to another entry, and it's never marked delivered itself |
| `cancelled` | requested | the owner cancelled a waiting message |
| `refused` | requested | the relay's paste builder refused the text (prepare_text should already have): nothing written |
| `dismissed` | written, failed, refused (and the old `typed`, `stuck`) | the owner dismissed a message that's written and unconfirmed, failed or refused |

**Never sent twice.** Once `written` is on disk, nothing writes that entry again, whatever happens. A `written` row
with nothing after it is a crash or an unknown result between the claim and the write's return: the page shows
"written, unconfirmed" with a Dismiss button, and delivery decides, as it does for `failed`. The owner decides the rest.

**One bubble per send (#89).** The chat snapshot (re-read every 3 s) and the sender's delivery tick (every 2 s) run on
their own clocks. Before this, `/api/chat` paired one snapshot with the outbox as it stood: when the snapshot read the
row first, the received bubble showed above the pending one until the tick. When the tick came first, the pending
bubble left before the received one came. Every row shape did it: typed, a wrapped paste, `@` and non-ASCII, mid-turn
(`queued_command`), a `!` command. Now each snapshot carries its mark (as `chat.read_tail` gives it, kept by `ChatLog.read_transcript`): the transcript file (path, inode, device) and the offset just
past the last whole line it read, from that read's own `fstat`. `/api/chat` reads the snapshot first, then shows the
outbox against its mark (`Sender.view(mark)`). An entry whose row starts below the mark is in the snapshot, so it isn't
pending too, whether or not the tick has marked it delivered yet. The row is found by the sender's own match
(`assign_deliveries` limited to the mark), run read only, outside the sender's lock, and cached per mark and outbox. The
entry being pasted counts, since its row can land before the paste returns. A delivered entry whose row is at or past
the mark stays pending, as "sent", until a snapshot reads its row. So the answer that brings the received bubble is the
one that drops the pending one. The page draws both in one render, the received bubble last, where the pending one
stood. Only the tick writes `delivered`. Same-text sends that one row could belong to don't wait in the view: the row
is one of theirs, and the oldest shows it, so there are as many bubbles as sends. With a dismissed send among them they
do wait, since the row may be the dismissed one's, and a live send is never shown received on a row that may not be
its own. Without a mark (no snapshot yet, or the conversation unavailable), or for a row in another file, the view is
as before: delivered entries are gone and the rest pending. A row the chat hides (owner text that starts like
`<local-command-stdout>`) leaves no bubble, as delivery did before. When bin/maestro has lost `unwrap_paste`, no
row is matched, so a sent entry stays pending beside its row until the helper is back; a poll never fails on it, and a
bad row (`RecursionError` included) is skipped.

**Older outboxes.** The UI used to type with `rex send` and press Enter after checking the box. Its two steps, `typed`
(the claim) and `stuck` (typed, not sent: a check after typing failed), are still read, so an old file folds as it
was, but nothing writes them now (`Outbox.append` refuses both). A `typed` or `stuck` entry shows as "typed, not sent"
with Dismiss, its text may still sit in Maestro's box, and since only `requested` may become `written`, the new path
never sends it. Delivery still watches it.

**The guard** (#51). Each attempt builds the write's argv first (`Rex.paste_argv`: bin/maestro's `paste_arg`, checked),
takes the transcript cursor, then reads everything afresh, in this order, all immediately before the claim and the write.
A working Maestro takes the message: Claude Code queues a paste made mid-turn, drawn above the box with "Press up to
edit queued messages" dim in it, and runs it when the turn ends, as its own row with `promptSource` queued (seen live,
2.1.322). Maestro is working nearly all the time, handling watch pushes back to back, so requiring rest meant the page
could rarely send; the relay's pastes already go into working sessions. Any miss holds the message in the outbox, with
the reason shown on it:

1. Maestro's roster row gives the pid, session id, block and transcript. Unknown holds.
2. The session file for that pid holds that session id (not a `/clear` or a restart). Its `status` doesn't hold:
   `busy` is a turn running, where a paste queues, and `waiting` is a prompt, which the screen must show. It's
   recorded on the claim as `file_status`.
3. `program_status` for that exact block: app `claude-code`, `owner.pid` Maestro's pid, and a state in `KNOWN_STATES`
   (`idle`, `done`, `working`, `blocked`). Anything else holds, naming what Rex read. `working` and `blocked` go on to
   the screen.
4. Last, `rex capture --format=html`, which decides, on positive evidence: an input box (bin/maestro's `input_box`),
   empty by `box_before_typing`, and no prompt marker (`DIALOG_MARKERS`: "Do you want to proceed?", "Enter to select",
   "Esc to cancel", "Tab to amend", "Enter to confirm", a `❯ 1.` menu line) in the lines under the box. Any plain
   character in the box holds (a draft, which a paste would join), so does a second line, blank or not, and so does
   styled text that isn't dim; a dim suggestion or placeholder counts as empty, since a paste replaces it, seen live.
   No box holds: a permission prompt, a question and the folder-trust dialog each replace the box (seen live, 2.1.322;
   `tests/fixtures/live_*.html`), so Enter can't answer a prompt while a box is drawn. A marker in the scrollback above
   an empty box doesn't hold. It's old output, such as Maestro quoting another session's prompt, or a queued message
   starting "1." drawn as `❯ 1.` above the box, and either would otherwise hold every send. Rex splits a capture into
   several top-level `white-space: pre` containers with no newline between them; `input_box` and `sender.screen_lines`
   each start a new line at every one but the first, unless the line is already empty (#88).
5. When Rex reads `blocked` (`PROMPT_STATES`) or the session file `waiting` (`FILE_PROMPT_STATUSES`) and the screen is
   clear, the screen is read once more after `PROMPT_RECHECK_SECONDS` (1 s), since Rex can lead the prompt it reports by a
   moment. Clear again, the message goes, with `rechecked` on the claim; a prompt drawn by then holds.
6. The claim (`written`) under the outbox lock, written whole and read back, with what the guard read (`status`, `rex`
   with its `state`, `kind`, `msg` and `updated_at`, `file_status`, `rechecked`, `box`), then the one write. `sent` when
   it returns, `failed` when it errors. Delivery is watched every 2 s.

**What a hold says.** A screen hold names exactly what was seen, then when, then what Rex and the session file said,
each quoted through bin/maestro's `clean` on one line and cut at `SEEN_CHARS` (160). Seen live, with a question open:

```
Maestro's screen shows a prompt, which Enter would answer: 'Enter to select · ↑/↓ to navigate · Esc to cancel'.
Seen 02:08:07Z; Rex read 'blocked' (question: answer: What is your favorite color? (Red · Blue)) as of 02:08:06Z;
the session file reads 'waiting'
```

With no box and no marker it's "Maestro's screen shows no input box, so a dialog may be open. Its last line reads
'…'"; with a draft, `box_before_typing`'s words and "(it reads '…')"; with a marker under the box, "Maestro's screen
shows a prompt under its input box, which Enter would answer: '…'". The time after "as of" is Rex's record's
`updated_at`, in UTC.

**The window that's left.** Rex has no conditional write, so the last read and the write can't be one step. Between the
capture in step 4 returning and the paste landing there's the claim's write (an fsync'd append and its read-back) and
the time one `rex block call` process takes to start and reach the server. If a permission prompt opens or the owner
types into Maestro's box in exactly that gap, the paste joins the draft, or vanishes into the prompt with its Enter
answering it. A working Maestro can open a prompt at any tool call, so sending while it works meets this gap more often
than writing only to a resting one did. It's the same window Maestro's own paste relay accepts for a working session
(the race before Enter). It's narrowed as far as it goes: the bytes are built and the cursor taken before the reads, and only the claim
runs between the last read and the write. There's no check after the write any more, because nothing is left to check
before an Enter: the paste and its Enter are one write.

**Delivery.** A paste over 3 lines or 800 characters lands in the transcript wrapped, seen live with Claude Code
2.1.319: a `user` row, `origin.kind` human, `promptSource` typed, string content
`"\n\n<pasted_content id=\"35d7\">\n" + text + "\n</pasted_content id=\"35d7\">\n"`. A shorter paste lands bare, the
same row with the text alone, exactly as typed text does. Only a row of exactly that live shape (`maestro_lib.LIVE_PASTE`:
two new lines, the opening tag, the text, the closing tag with the same id, one new line), or the queued shape below, is unwrapped, through
bin/maestro's `unwrap_paste`, before the exact match, for user rows and `queued_command` attachments alike. A paste
sent mid-turn lands as a `queued_command` attachment with the same wrapper and nothing around it,
`"<pasted_content id=\"d3ff\">\n" + text + "\n</pasted_content id=\"d3ff\">"` (seen live, Claude Code 2.1.332, #534):
that shape (`maestro_lib.QUEUED_PASTE`) is unwrapped too. Once such a paste becomes its own turn it can land instead as a
`queue-operation` enqueue and a `user` row with `promptSource` queued in the same bare shape, no attachment (seen live,
Claude Code 2.1.340, #1038): that row is unwrapped the same way. Only those two; a typed user row in the bare shape isn't. Any other row is matched as it stands, so the tags typed bare around `yes` in a user row are never `yes`, and a half wrapper or other words
around it confirm nothing. The owner can't send the tags at all (Text rules). The chat log reads through the wrapper the same way,
so the owner sees his words, not the wrapper.

One sender thread works the outbox oldest first, one message at a time.

**The Rex allowlist** (`rexio.UI_REX_READS`, `rexio.UI_REX_WRITES`, matched against the whole argv; `Rex.check` also
refuses any `-s`/`-b` but Maestro's own block). `rex send` and `rex send-key` are not on it:

```
block call -s S -b B program_status --autostart=false --timeout=10s
capture -s S -b B --format=html --autostart=false --timeout=10s
block call -s S -b B --autostart=false --timeout=10s write {"data": "\u001b[200~TEXT\u001b[201~\r"}
```

The write's shape is bin/maestro's `REX_WRITE_PATTERNS` (a test pins them equal). Its last argument must pass
`paste_payload_problem`, which is bin/maestro's `paste_problem` less the relay-header rule: one JSON object holding
`data` alone, written as `json.dumps` writes it; `data` exactly `ESC[200~`, the text, `ESC[201~` and one `\r`; no
control byte in the text but `\n`, so no second Enter, no escape and no end-of-paste. Last, the argument must be byte for
byte what bin/maestro's `paste_arg` builds from that text. The relay's own `paste_problem` can't be used as is: it
requires the relay header, which the owner's words don't carry.

The only maestro commands run are `status --json`, `queue --json`, `item ID --json`, `attachments SESSION --json`,
`pr-body REF --json` (#400), `ref-body REF --json` (#678), and `board [--all | ID] --json` (#498, #285)
(`server.MAESTRO_READS`).

**If bin/maestro changes.** If any name in `BORROWED` is gone, or the module won't load, Send fails closed
(`SEND_NAMES` is all of them: a message whose conversation can't be shown can't be confirmed): a new message is refused
at the API with "Send unavailable: bin/maestro changed: NAME", a waiting one holds with that reason and the sender's
error shows in the top bar, and nothing is written or settled. Every borrowed name is used before the claim, so a name
lost mid-attempt can't leave a half-done write; one lost inside the write's own check, after the claim, is `failed`
before any process starts. The conversation needs `clean` (it redacts secrets) and `command_of` (`CHAT_NAMES`): without
either, `/api/chat` answers `unavailable: "conversation unavailable: bin/maestro changed: NAME"` with no rows at all, the
page shows that line in place of the log, and Maestro detection (which reads `command_of`) reports why and holds no
target instead of failing the refresh. `/api/state` keeps working.
The chat shows a paste's wrapper as is (still cleaned) if `unwrap_paste` is the name that went. A load that fails is
kept for `LOAD_RETRY_SECONDS` (30) or until bin/maestro's mtime changes, so the helper module isn't executed again on every
borrowed call, and the UI recovers on its own once it's fixed.
