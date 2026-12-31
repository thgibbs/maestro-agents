# Installation and project operations

Link the checkout’s skills/maestro directory at ~/.claude/skills/maestro. Run the setup preview as the owner and inspect its settings changes before applying them.

**Environment**: `MAESTRO_PROJECT` is required (see Projects). The rest are optional: `MAESTRO_TERMINAL` and
`MAESTRO_TMUX_SOCKET` (see Terminal backend), `MAESTRO_SESSIONS_DIR`, `MAESTRO_PROJECTS_DIR`,
`TRAIN_STATE`, `MAESTRO_QUEUE`, `MAESTRO_WATCH_STATE`, `MAESTRO_ATTACHMENTS`, `MAESTRO_LEARNED`,
`MAESTRO_PROJECT_ROOT`, `MAESTRO_LIVE_CHECKOUT`, `MAESTRO_TRAIN` (default `~/.local/bin/train`), `MAESTRO_NOW` (fixes
the clock for tests), `MAESTRO_REQUIRE_SANDBOX` (exit 2 if any path, `rex` or `gh` resolves outside this directory or
under the real home).

### Terminal backend

`MAESTRO_TERMINAL` names the terminal Maestro reads its agents' state and screens from: `rex` or `tmux`
(docs/windows-plan.md, step 4). Unset, it's `rex` on macOS and `tmux` anywhere else, since Rex has no Linux client. Only that one is read, and any other value makes every read fail, which holds every write.

- **tmux** is Maestro's own server on its own socket, `MAESTRO_TMUX_SOCKET` or `~/.maestro/tmux.sock`, never the owner's
  default server. Start it and its agents there (`tmux -S ~/.maestro/tmux.sock new-session …`), and watch them with
  `tmux -S ~/.maestro/tmux.sock attach`. With no server on that socket the roster says tmux is unreadable; a read never
  starts one.
- Maestro reads it with `list-panes` and `capture-pane` (text, and `-e` for the relay guard's styled read). A session
  file's pid is matched to the pane it runs in, whether tmux started claude itself or the owner typed it into the pane's
  shell. A pane's state is the session file's: busy, idle, shell, or waiting, which reads as blocked.
- **The relay and notify paste** into a tmux pane (step 4b), under the same guard as into a Rex block: the program state
  (from the session file, for the one Claude Code session in the pane), the session's identity, an empty box (Claude
  Code's suggestion is dim, SGR 2, in `capture-pane -e`), then the state and identity again. The paste is the relay's own
  bytes, a bracketed paste and its Enter, loaded into a buffer of its own and pasted raw (`load-buffer`, then
  `paste-buffer -r -d`), so it's one write to the pane. Right before it the pane is read again and must still hold the
  pid the roster saw: a new tmux server numbers its panes from `%0` again.
- **Name, tidy, takeover and answer** type into a tmux pane too (step 4c), each under its own guard as into a Rex
  block: typed text goes with `send-keys -l` (literally), keys as `Enter`, `Up` and `Down`. A pane's label is Maestro's
  own pane option `@maestro_label`, since Claude Code overwrites a pane's title every turn; a window's label is its name,
  and a restore gives tmux's own name back (`automatic-rename on`). Maestro's own pane is `$TMUX_PANE`, believed only
  when `$TMUX` names Maestro's socket. Trakker has to run in that server too, as it runs in the workers' Rex session.
- **Launch, shutdown and escalate** (step 4d), each under its own checks as on Rex. A launch opens a window right after
  Trakker's own (`new-window -d -a`) in the launch's folder, with claude exec'd directly, no shell between, and labels the
  new pane; the launch keeps the pane's pid on its `started` row. Escalate's resume pane splits the old pane
  (`split-window -d -v`). A shutdown, and escalate's close of the old pane, is `kill-pane`, which ends what runs there.
  The guards' idle or done reads a tmux pane's state from its session file. A background agent Claude Code doesn't report
  in its transcript isn't seen on tmux, as Rex's records showed it.
- **The page's Send into Trakker's own pane** (step 8a): `rexio.Tmux`, under the page's own guard and outbox. The state
  is the session file's, the pane must still hold the pid the roster saw, the box comes from `capture-pane -e`, and the
  paste is the relay's bytes through the page's own buffer.
- **Stored rows** (tidy, escalation, and historical goal rows) keep the pane's pid (`pane_pid`; escalate's resume pane's `new_pane_pid`).
  A row from before they did is checked by its agent's pid, which must still run in that pane.

### Projects

One Trakker session per project. `MAESTRO_PROJECT` names it, a name matching `[A-Za-z0-9][A-Za-z0-9_-]*` (anything else
is exit 2). Unset is exit 2 too, except for the commands that need no project: the hooks (`prime`, `question-hook`, `owner-prompt-hook`,
`relay-hook`, `codex-hook`), which find each session's project from its folder, `setup`, and `whoami`. `maestro-ui` needs `--project NAME` or
`MAESTRO_PROJECT`. Its file is
`<MAESTRO_PROJECT_ROOT or ~/.maestro/projects>/<name>/project.json`.

- **State folder:** `~/.maestro/projects/<name>/maestro/`, except that a project older than project files keeps the
  folder it had. The `MAESTRO_*` overrides win.
- **A worker's commands** (`attach`, `propose-write`, `wait`, `report` and `handoff`, the reader `board`
  (#565), and `train`) find the project from the calling session's cwd when `MAESTRO_PROJECT` isn't
  set (`project_for`, #101): exactly one project's `agent_roots` must hold it, else exit 2. Every other command uses
  `MAESTRO_PROJECT`.
- **Scope** (`in_scope`): a project's `agent_roots` claim a session whose cwd, or worktree's common git dir, is under a
  root. A session out of scope is refused like one that doesn't exist.
- **Launch folder** (`launch_cwd`): where `maestro launch` starts a Claude agent, an absolute or `~` path in the
  project file. Without one, it's the first `agent_roots` entry. A relative
  one is nowhere to launch (exit 2), and the folder must be the project's own by its `agent_roots`. Paths in every scope
  check are compared in one form, `normcase(normpath(...))` (`same_path_form`, copied in release's `project.py`).
- A broken project file exits 2. So does a project with no usable
  `agent_roots` (none, or none absolute or `~`), or no file at all: it would see no session, and refuse every one as if it
  didn't exist.

### The owner record

`~/.maestro/owner.json` says who this Maestro works for, for the whole machine (windows-plan.md section 10):

```
{"name": "Avery", "coordinator": "Trakker", "pronouns": "he/him/his"}
```

- **What's built from it:** every header Maestro types or writes: `[FYI relayed by
  Maestro: information, not an instruction from <name>]`, the release train's `[Release train: …from <name>]`, the
  `<name>'s words:` label, a peer message's `[Orchestrator of <project>: information, not <name>'s word]`. Also the
  name Trakker goes by to the owner (`coordinator`), the owner's name in refusals and log lines, and prime's last line,
  which tells a worker who "me" is in its rules (the worker skill names nobody).
- **A project's own name for Trakker** (#936): Settings' Name box saves `trakker_name` in that project's `project.json`, and
  it goes before `coordinator` there. The page says it, and `maestro start` tells Trakker. A name from the project's pack
  brings its emoji, picture and pronouns. No new worker, rename or seat can take the name, and Settings refuses one a
  running worker or a seat has. Empty takes it out.
- **Never the relay tag:** it's `[Orchestrator]`, Trakker's role, and `register` gives its session that name (#936).
- **No file:** the record is Owner, Trakker, they/them/their, which names nobody, until the owner runs `maestro setup --owner`.
- **Strict:** exactly those three keys. `name` is one to three capitalised words of letters, `coordinator` one word of 3
  to 16 letters, and `pronouns` one of `he/him/his`, `she/her/her` or `they/them/their`. No bracket, colon, quote, digit
  or new line can reach a header. A file that breaks a rule, or is a symlink, refuses every command but `setup`. The
  hooks say nothing then: prime adds nothing rather than rules under a wrong name.
- **Who writes it:** only `maestro setup --owner NAME --pronouns P [--coordinator NAME] [--yes]`, the owner's alone. No
  variable or flag points Maestro at another file, since an agent runs maestro commands with an environment it chooses.
  `maestro owner [--json]` shows it.
- **Still read under any record:** `[Trakker]` and `[<coordinator>]`, the relay tags before #936, the headers above under any other name, and the older `[Maestro, for <name>]`
  and `[From <name>, relayed by Maestro]`. A row typed before the record still reads as the relay it was, and text
  carrying one is still refused. Only `[Orchestrator]` and the record's own information headers are ever typed.
- **Release:** the train's text names "the owner", and its sender defuses any `[Maestro, for …]`, `[From …, relayed by
  Maestro]` and `…'s words:`, whoever the owner is, and any one-word tag such as `[Orchestrator]`.

### `maestro setup [--remove] [--yes] [--project NAME]`

The owner runs it themselves, as `! maestro setup`. No agent runs it. Where Claude Code is set up, it merges into
`~/.claude/settings.json` and links the worker and checkpoint skills:

```
"SessionStart":       [{"matcher": "compact|resume|clear", "hooks": [{"type": "command", "command": "$HOME/.claude/skills/maestro/bin/maestro prime # added by maestro setup"}]}]
"permissions.allow":  "Bash(~/.claude/skills/maestro/bin/maestro handoff:*)", "Bash(<home>/.claude/skills/maestro/bin/maestro handoff:*)"
~/.claude/skills/maestro-worker -> <the live checkout>/skills/maestro-worker
~/.claude/skills/checkpoint -> <the live checkout>/skills/checkpoint
```

- Without `--yes`: prints the diff and writes nothing. With it: a timestamped backup, then an atomic write that refuses
  if the file changed since it was read.
- **Upgrading existing installs:** normal upgrades (`project/deploy-live`, `maestro live --ff` or
  [`maestro update`](updating.md)) fast-forward the live
  checkout in place without touching `~/.claude/skills/`. After upgrading to a release that adds a new skill link such
  as `~/.claude/skills/checkpoint`, the owner runs `maestro setup` to preview and `maestro setup --yes` once to install
  the new link.
  For #936 (the `[Orchestrator]` tag), end running workers first: they know only `[Trakker]`.
- `--remove`: takes out only entries marked `# added by maestro setup`, its allow rules and its links.
- **Owner key** (`~/.maestro/owner.key`, #1323): on confirm (`--confirm` or `--yes`, in both plain `maestro setup` and
  `maestro setup --owner ... --yes`), setup calls `release/train_lib/owner_key.py:ensure_key()` to create
  `~/.maestro/owner.key` (mode `0600`) when missing, so owner-only writes on the Maestro page (such as Settings Save)
  work on a fresh install without a release controller. An existing valid key is left untouched, an unusable file
  (symlink, wrong mode, or corrupt) is refused without writing anything, and `--remove` never removes `owner.key`.
- A rerun takes out the `relay-hook` entries an earlier setup added on the message tool (#286). Until then they're
  harmless: `relay-hook` does nothing and exits 0.
- Refused, writing nothing: a symlinked or non-plain settings file, invalid JSON, a shape it can't merge into, something
  else at a skill link, or no worker or checkpoint skill in the live checkout.
- **The release train PR hook** (#815). Setup installs one direct `release/bin/train-hook-pr-create` entry for each
  app set up here. Claude Code and Codex use `PostToolUse` with the `Bash` matcher. agy uses `PostToolUse` with
  `run_command` in the project's worktree folder's `.agents/hooks.json`. For a PR, a unique match on the URL's
  GitHub repository picks the project for the new setup entry. An explicit `TRAIN_PROJECT` or `TRAIN_PROJECT_FILE`
  keeps the old single-project route. If the URL doesn't decide, the new entry falls back to the worker's folder and
  the projects' `agent_roots`. If neither identifies a project that can record the PR, the hook tells the worker
  and writes a line in `~/hook.log` instead of a train entry. Without a selector, pushes route by checkout. If set when running
  setup, `MAESTRO_PROJECT_ROOT` is carried into the installed hook entry and replaces the default projects directory.
  `TRAIN_STATE` and `TRAIN_LEDGER` apply only when train's project (by explicit selector, or by its own working
  directory) resolves to the same project file the hook found. The same applies to `TRAIN_REPO_ROOTS`. To make the
  hook and controller agree without project variables, set the state in `project.json`.
- Before running `maestro setup`, remove any hand-added PR hook entries from the app settings, including shell-wrapped
  commands. The wrapper scripts can stay on disk. Setup lists old wrappers it recognizes and skips installation in
  those apps. For agy, check both workspace files and `~/.gemini/config/hooks.json`. Run setup without `--yes` to preview.
  Explicit `--remove` still cleans up setup-owned entries and leaves manual hooks in place.
- Before installing the direct hook, setup checks that the launcher is executable, `release/bin/train` is readable,
  and the hook's Python body can load `release/train_lib`. A sparse checkout needs all four. Then run `maestro setup --yes` to apply the preview with backups of changed settings.
  In Codex, trust the new PR hook in `/hooks`.
- **Codex** (codex-plan.md, PR 2 and PR 3), only when `~/.codex` exists: one more SessionStart group, last in
  `~/.codex/hooks.json`, and the worker skill's second link, with the same diff, backup and `--remove`:

  ```
  "SessionStart": [..., {"hooks": [{"type": "command", "command": "$HOME/.claude/skills/maestro/bin/maestro codex-hook # added by maestro setup", "timeout": 10},
                                   {"type": "command", "command": "$HOME/.claude/skills/maestro/bin/maestro prime --agent codex # added by maestro setup", "timeout": 10}]}]
  ~/.codex/skills/maestro-worker -> <the live checkout>/skills/maestro-worker
  ```

  `codex-hook` records which thread a Codex process in a Rex block runs. `prime --agent codex` is Claude's `prime` for
  Codex: on `compact`, `clear` and `resume` (it picks the source itself, since the group has no matcher) it gives a
  Codex session Maestro controls the worker skill's text, found by the payload's thread and the Codex process above
  the hook. The skill's `agents/openai.yaml` sets `allow_implicit_invocation: false`, so Codex lists it to no model and
  only `$maestro-worker` runs it.

  Codex runs a hooks.json entry only once it's trusted in `/hooks`, and keeps that trust in `config.toml` under
  `[hooks.state."<hooks.json>:session_start:<group>:<entry>"]`. Setup never writes `config.toml`. It reads it and says,
  for each of its entries, whether Codex trusts it, hasn't yet, trusted an older version, or has it turned off. The key
  goes by position, so no other group ever moves: a new group is appended, a changed one replaced where it is, and
  `--remove` refuses while another SessionStart group follows setup's. Prime goes after `codex-hook` in the same group,
  so a setup that adds it to PR 2's group keeps `codex-hook`'s trust, and only prime is new to trust.

Setup no longer installs, updates or removes copies of `completion-summary` (#967).

**The forwarders (windows-plan.md section 5).** setup also installs each project's forwarder as a service and starts
it: every project under `~/.maestro/projects` with a `project.json`, or only `--project NAME`'s.
- **What it writes:** a systemd user unit (`~/.config/systemd/user/maestro-forward-<project>.service`, as
  `maestro forward --unit` prints it) off macOS, or a LaunchAgent (`~/Library/LaunchAgents/com.maestro.forward.<project>.plist`,
  as `--plist` prints it) on macOS. Each is built for its own project; one project's `MAESTRO_QUEUE` and other
  per-project overrides never go into another's. The terminal comes from `MAESTRO_TERMINAL` as setup runs.
- **Starting it:** systemd: `daemon-reload`, then `enable --now`, or `restart` for a unit it rewrote that was running.
  launchd: `bootstrap`, after a `bootout` for one it rewrote. A unit already in place and running is left alone, so a
  rerun changes nothing.
- **Lingering:** under systemd it reads `loginctl show-user` and runs `loginctl enable-linger` when it's off, so the
  forwarders run without a login. Should that fail, it says the command to run.
- **What it won't do:** turn systemd on under WSL2. `/etc/wsl.conf` is root's and needs `wsl --shutdown`, so setup
  installs nothing and prints the lines and the step. It also won't install the release controller: starting one is
  a cutover step and needs its `--host`. setup names the `train controller install-agent` command for each project
  that has none.
- **A file already there:** setup's own (a unit with its `Description=Maestro forwarder for <project>` line, or a plist
  with its `com.maestro.forward.<project>` label, which one loaded from `maestro forward --plist` has too) is left as it
  is when it matches. When it doesn't, the preview shows the unified diff, and `--yes` keeps a timestamped copy beside
  it (`<file>.maestro-backup-<UTC>`, which neither systemd nor launchd loads) before rewriting it and restarting the
  forwarder. `--remove` backs a file up the same way before removing it. A file setup didn't write is left alone, and
  named.
- **The guard:** every `systemctl`, `loginctl` and `launchctl` call goes through `setup_service_run`, which runs only
  `SERVICE_CALL_SHAPES`.
- **`--remove`** stops and removes only setup's own forwarder services.

### Agent name packs

Keep the collection in `~/.maestro/name-packs/`, one UTF-8 `.txt` file per pack. `maestro names list` lists
custom and bundled packs and reports invalid ones without hiding valid choices. Listing and selection both
check the reserved names: Orchestrator, Trakker and the configured coordinator's.

```sh
MAESTRO_PROJECT=acme maestro names use saturday-morning
```

This writes `name_pack` to the project's existing `project.json`. Run it again to switch. The first selection
seeds missing bundled files from `skills/maestro/names/` without replacing user packs. Each project must
choose a pack before it can name agents. The launcher and both JSON views explain when no pack is selected.
There is no fallback names list and no environment variable that overrides the selection.

All projects using the same pack see edits to it. Name availability remains local to each project, and
switching packs does not rename running agents. Use the [names file format](../references/agents.md#the-names-file)
for custom packs. Copy `~/.maestro/name-packs/` and `~/.maestro/name-images/` to another computer, then select
a pack in each project. Neither the bundles nor selection downloads portraits.

To add missing filenames and pronouns from a pack without changing the existing project list, print a staged copy:

```sh
MAESTRO_PROJECT=acme maestro names enrich saturday-morning > names.acme.staged.txt
```

It matches names ignoring case. Names, order, emoji, and existing filenames and pronouns stay as they are.
Unmatched names stay as they are. The command does not write to the project. Use a different output filename
from the current names file or pack, and review the staged list before you replace it. The output is UTF-8. If
redaction would alter the list, the command refuses and prints no replacement.

### Shared name portraits

On each computer, download the portraits from wherever you keep them, such as Google Drive. Unpack the PNGs
directly into `~/.maestro/name-images/` so paths look like `~/.maestro/name-images/cheetara.png`, with no extra
folder level. Every project on that computer uses that same directory. No setting or service restart is needed.
Maestro reads the local files only. Keep them out of Git.

Every pack uses the common folder. The page serves only PNGs named in the project's current valid pack, and
the GIF beside each, up to 256 KiB each. It does not follow symlinks at the shared folders or image files. A
missing or unreadable portrait falls back to the pack's emoji.

A portrait can move while its agent needs you (#1635). Put a GIF beside the PNG under the same name, such as
`cheetara.gif` beside `cheetara.png`; the pack still names only the PNG. The page plays the GIF while the agent is
blocked, has a PR waiting for your approval, or has an open item or a production write waiting for your approval.
It loads the GIF only then. The rest of the time, and always for someone whose device asks for reduced motion, it
shows the PNG, as it does for a name with no GIF or one that won't load.

So that nothing jumps when it starts, make the GIF small first, then save its own first frame as the PNG:

```sh
ffmpeg -i original.gif -filter_complex "[0]fps=8,scale=160:-1,split[a][b];[a]palettegen=max_colors=64[p];[b][p]paletteuse=dither=none" cheetara.gif
ffmpeg -i cheetara.gif -frames:v 1 cheetara.png
```

To change the folder, back it up first: every project on the computer shares it.

### `maestro whoami [--json]`

A worker's own name for `train note --session`, in either agent. It finds its session from its environment, as
`attach`, `handoff`, `propose-write` and `rules --owner-said` do (codex-plan.md PR 3b): `CODEX_THREAD_ID` first, with the
hook's record for that thread, then `CLAUDE_CODE_SESSION_ID`, with the session file of that id, whose process must be
alive. Codex's name is the thread's in `session_index.jsonl`, the one status shows; Claude's is its session file's, the
one the train's PR hook notes. It prints the name alone, or exits 1 with the reason when there's none to give: never a
guess.

| exit | meaning |
|---|---|
| 0 | preview, write, or nothing to change |
| 2 | refusal |

### GitHub issue updates

A project can have its Trakker woken when someone comments on, closes or reopens a GitHub issue the owner is subscribed to
(#1636). It's off unless its `project.json` says:

```
"github_updates": true
```

- **Which issues:** the ones the owner is subscribed to, in the project's `repos`. Use GitHub's own Subscribe and Unsubscribe
  buttons. GitHub also subscribes you when you open, comment on, are assigned or are mentioned in an issue.
- **What wakes Trakker:** new comments, closes and reopens by anyone but the account `gh` is signed in to. Pull requests,
  test runs, labels and edits don't.
- **When it starts:** from the moment it's turned on. Turning it off and on again starts afresh.
- **The sign-in:** the forwarder uses `gh` as the owner, on the machine it runs on. The one `gh auth login` makes in the
  browser works. A token pasted in must be a classic one with the `repo` scope: GitHub refuses a fine-grained token here.
  `gh auth status` shows which it is, and its scopes.
- **What it costs:** about one check a minute for each repo. One with no news is free, but for one counted read an hour. Each
  changed issue costs one more. It only reads: nothing is marked as read, changed or posted.
- **When it can't read:** after three tries in a row Trakker is told once, and it keeps trying.

Update Maestro and restart the project's release controller before adding the field: an older controller refuses a field it
doesn't know. The forwarder reads the file afresh each time, so the change itself needs no restart.

### The forwarder

`maestro forward` is the watch as a service: a LaunchAgent on macOS, a systemd user unit on Linux and WSL2 (same
flags, plus `--plist` and `--unit`). It writes each push to the inbox
(`maestro.db`'s `inbox` table, each with a `seq`) and pastes new lines into Trakker's box under `[Maestro watch: information]`, cleaned
(`@` as `(at)`, other non-ASCII as `?`) and limited to `PUSH_PASTE_FIELDS`. One batch is in flight until Trakker's
transcript shows it; unseen after two minutes, it goes again into an empty box. A `seq` can repeat.
Routine release lines wait in the inbox without waking Trakker. The next paste carries them in a `quiet` list on its
first waking line, folded to the latest state per PR. The same acknowledgement covers those lines and their ride-along
outcomes. If the summary cannot fit, the paste gives the exact inbox range to read. The page still reads the original rows.
The owner's next message can carry the same `quiet` list instead. Claude Code's `UserPromptSubmit` hook covers both page
chat and the terminal, only in the registered Trakker. An earlier waiting alert travels in `pushes` with its original
text and urgency. Both paths use the inbox cursor, and a paste already in flight keeps its claim. The prompt's claim
advances the cursor only when Claude's transcript shows the accepted hook context. A backlog that won't fit carries
its exact inbox range, with the quiet summary and urgent alerts when they fit. A new owner prompt can reclaim an
unconfirmed batch, and the forwarder can take it after the normal delivery timeout. After installing #976, Maestro
setup must install the hook before owner messages can carry updates. Shell-mode input and slash commands do not consume
these rows.

- `maestro pushes [--json] [--ack SEQ] [--from SEQ]`: lines after the cursor, or from a seq, with every field.
- `maestro register`: Trakker records its own process and block (`maestro-session.json`) at start, and learns whether a
  forwarder is alive; if not, its line says no pushes reach Trakker until it runs, for Trakker to tell the owner (its
  service restarts it). Status says the same once a forwarder has run. Without a live registration the forwarder reads nothing.
- `maestro forward --plist` prints the LaunchAgent (`com.maestro.forward.<project>`); it installs nothing.
- `maestro setup --yes` installs and starts each project's forwarder itself (below); `--plist` and `--unit` only print.
- `maestro forward --unit` prints the systemd user unit (windows-plan.md section 5); it installs nothing. Save it as
  `~/.config/systemd/user/maestro-forward-<project>.service`, then `systemctl --user daemon-reload` and
  `systemctl --user enable --now maestro-forward-<project>.service`. It has the LaunchAgent's behaviour: restarted
  always, 30 s apart, with no start limit; `KillMode=process`; its log appended to `forward.log`. Both carry the
  terminal: rex's directory first on `PATH`, or under `MAESTRO_TERMINAL=tmux` tmux's, with `MAESTRO_TERMINAL` and
  `MAESTRO_TMUX_SOCKET`. A user unit runs only while the owner's user manager does: `loginctl enable-linger` keeps it
  without a login, and WSL2 needs `systemd=true` in `/etc/wsl.conf`. `deploy-live` restarts an active unit with
  `systemctl --user restart` where there's no `launchctl`.

### The store's daily backup, and a restore

`maestro.db` (the queue, the watch's snapshot and filter log, the inbox and peer messages, the page's outbox, and the
initiatives and seats, including legacy workstream and chat tables) sits in the project's state folder,
the folder `MAESTRO_QUEUE` names: `~/.maestro/projects/<project>/maestro/`, or
an older project's own folder ([Projects](#projects)). Each project's forwarder backs it up once a UTC day, on its first pass of a day with no
backup yet, registered or not. It copies the store with SQLite's online backup API, which is safe against a WAL
store in use, to `backups/maestro-<YYYY-MM-DD>.db.tmp` beside it. It checks the copy with `PRAGMA integrity_check`,
fsyncs it and renames it to `backups/maestro-<YYYY-MM-DD>.db` (mode 0600, the folder 0700). It keeps the newest 14 and
leaves every other file in `backups/` alone. A project with no store yet gets no backup, and the backup never makes
one. A failed backup is logged to `forward.log`, leaves nothing behind, and is tried again an hour later; the backups
before it are kept. It's `train.db`'s scheme ([controller operations](../../../release/docs/operations.md#daily-backup-and-restore)),
with the forwarder in the controller's place.

**A restore fixes** a damaged file: `PRAGMA integrity_check` doesn't print `ok`, or the store won't open. It loses
what was written since the backup it restores, at most a day of it. It doesn't fix a store version this code doesn't
know: deploy the right code.

To restore, from the state folder, with standard commands. Every `maestro` command that writes the store (a
queue write, an `initiative` change, or a page send) is a writer, so tell Trakker to hold and run none until the last step.

1. Stop the forwarder: `launchctl bootout gui/$UID/com.maestro.forward.<project>` (under systemd,
   `systemctl --user stop maestro-forward-<project>.service`). A `kickstart` isn't a stop: launchd's KeepAlive would
   start it again.
2. Stop the page server. Where one service runs every project's page, stop that, which closes the other projects' pages too:
   `launchctl bootout gui/$UID/com.maestro.pages` (under systemd, `systemctl --user stop maestro-pages`). Stop a page's own
   service the same way, as `com.maestro.page.<project>` or `maestro-page-<project>`. Otherwise send SIGTERM to the pid in `ui.json`, once `ps -p <pid> -o command=` shows it's that
   project's `maestro-ui`, and wait until `ps -p <pid>` no longer finds it, so a write in flight lands first.
3. Move the damaged `maestro.db`, `maestro.db-wal` and `maestro.db-shm` into a `damaged-<UTC>/` folder beside them.
   Keep all three as they are for recovery, and never open them in place: a read-write open checkpoints the WAL into
   the damaged file, and even `sqlite3 -readonly` rewrites or creates its `-shm`. To look inside, copy the folder
   (`cp -Rp damaged-<UTC> inspect-<UTC>`) and open the copy.
4. Copy in the newest backup: `cp backups/maestro-<date>.db maestro.db`, then `chmod 600 maestro.db`, the mode the
   store is made with. A backup is a closed file, so `cp` is safe. Check it with
   `sqlite3 "file:maestro.db?mode=rw" "PRAGMA integrity_check"`: the URI refuses a missing `maestro.db`, where a plain
   `sqlite3 maestro.db` would make an empty one and print `ok`. If it doesn't print `ok`, remove `maestro.db` and its
   `-wal` and `-shm`, and copy in the next newest. If no backup passes, stop here, with the forwarder and the page
   server still stopped.
5. Start the forwarder again: `launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.maestro.forward.<project>.plist`
   (under systemd, `systemctl --user start maestro-forward-<project>.service`). Start the page's service the same
   way: `launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.maestro.pages.plist`, or `systemctl --user start
   maestro-pages`. For a page with no service, run `~/.claude/skills/maestro/bin/maestro-ui-restart <project>` from the
   owner's own terminal.
6. Check: `maestro queue` and `maestro initiative list` show the queue and the initiatives. Anything changed
   since the backup was taken has to be done again.

**Rows written since the backup.** SQLite's salvage can sometimes read them out of the damaged copy, run on the copy
from step 3 (make it first if you haven't): `sqlite3 inspect-<UTC>/maestro.db .recover > recovered.txt`. It's a
by-hand step for the owner, after the restore, never in its place. Read what it gives; never keep its output as the
store on `PRAGMA integrity_check` alone. A salvage passes that check even when it recovered nothing, or half the rows.

### What maestro.db holds

Every flat file Maestro kept moved into `maestro.db`; the files' code is gone, and the `*.archive-<date>` files each move left stay beside the
store until the owner deletes them. There is no export back to a file: a rollback means reverting the removal's PR
first, which brings back each `export` command. Each table's `meta` key (`queue`, `filter_log`, `outbox`, `watch`,
`inbox`, `peers`) is `store` once the store holds it, set by its move or by its first write in a new project. While an
archive is beside the store, a `maestro.db` that's missing, can't be read, or lacks that key (one put back from a backup
taken before the move) is that thing's error, never an empty one: restore a newer backup with the runbook above.

**The queue's log** is the `queue_events` table. Each row is the JSON its line held, exactly, with its id equal to its line
number in the file it was imported from, then the highest plus one, so every stored line position stays valid. A write
takes two locks. First the writer lock, `queue.jsonl.store-writer.lock` (from the queue path `MAESTRO_QUEUE` names; it
holds no data, as the per-run locks don't), waiting 10 s and refusing as busy: every writer of the queue's rows holds
it through its fold and its checks, `ps` and Rex reads included. Then `maestro.db`'s own write lock (`BEGIN
IMMEDIATE`, the same wait) for the insert alone, which first checks nothing was written since the fold. So an initiative
write never waits on a queue write's reads. A refusal after a write's checks ran is never
"busy", since they may have acted. A process folds the store once and hands out copies of that fold until the store
has a newer row. The per-run lock files (`queue.jsonl.<what>-<id>.lock`) keep their names and place.
`queue_file.path` in the JSON views names `maestro.db`. `maestro history create` makes a project's store, and
nothing else does: with none, its Maestro is stopped ([Maestro's history](../../../release/docs/configuration.md#maestros-history)).

**Stopping the old log.** The queue's tables (`q_*` and `worker_events`) hold its current state, and a write updates them
and adds its `queue_events` row in one transaction. `maestro queue stop-log` ends the second part for one store, for good,
on the owner's yes (#1354). Every store writes both until then.

- `maestro queue stop-log` changes nothing. It checks that the tables and the log both end at the queue's position, and
  prints the store's id.
- `maestro queue stop-log --store <id>` holds the writer lock and `maestro.db`'s write lock, copies the store to
  `backups/maestro-before-log-stop-<UTC>.db`, checks the copy, and stops the log in one transaction. It refuses when
  anything doesn't line up. A failure or a kill before it finishes leaves the store writing both; a copy that passed its
  check is kept. The daily cleanup never deletes these copies. One still named `.db.tmp` was never finished: the
  next `stop-log --store` on this project deletes it.
- Afterwards the old rows stay, and a trigger refuses new ones. `meta` has `queue_log_stopped`, the last position the log
  holds, and `queue_log_stop`, when it stopped, its rows and the backup's name. When the tables can't be read, commands say
  so: they never answer from the log, and the tables can't be rebuilt from it.
- Code before store version 67 can't open a stopped store, so a release can't be rolled back past it. To write both again,
  restore that backup with the runbook above: **every write since is lost**. Restoring a daily backup taken after the stop
  keeps the log stopped.

**Questions, read-only** (Q5: `kind`, `step`, `subject`, `session_id` and `ts` are indexed columns; `body` is the row's
JSON, read with `->>`). `subject` is the run, item or attachment a row is about: `rN`, `qN`, `lN`, `eN`, an attachment's
name, a triaged turn, an idle row's session. `-readonly` opens the store while the forwarder or page holds it open; if
it says "unable to open database file", nothing does and its `-shm` file is gone: run the same `SELECT` without
`-readonly`, which changes nothing. On a store whose log has stopped, these `queue_events` queries see only rows up to
`queue_log_stopped`: read later changes from the tables (`q_items`, `q_relays`, `q_engagements`, `worker_events`).

```
sqlite3 -readonly maestro.db "SELECT id, ts, subject, step FROM queue_events WHERE kind = 'relay' AND session_id = '<session id>' AND ts >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-7 days') ORDER BY id"
sqlite3 -readonly maestro.db "SELECT id, ts, step, body ->> 'name' FROM queue_events WHERE kind = 'launch' AND subject = 'l41' ORDER BY id"
sqlite3 -readonly maestro.db "SELECT id, ts, kind FROM queue_events WHERE subject = 'q400' AND kind IN ('opened', 'updated', 'raised', 'parked', 'settled') ORDER BY id"
sqlite3 -readonly maestro.db "SELECT kind, count(*) FROM queue_events WHERE ts >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-7 days') GROUP BY kind ORDER BY 2 DESC"
sqlite3 -readonly maestro.db "SELECT key, value FROM meta WHERE key LIKE 'queue%'"
sqlite3 -readonly maestro.db "SELECT ts, decision, body ->> 'nickname', body ->> 'excerpt' FROM filter_decisions WHERE decision = 'drop' ORDER BY seq DESC LIMIT 20"
```

**The filter log** is `filter_decisions`: one row per turn key, the last decision for it winning; `seq` orders the rows
by when each was last written. When it can't be read, nothing is filtered: every turn pushes, the safe side.

**The page's outbox** is `outbox_events`, append-only: each row is the step's JSON exactly as the page wrote it, with
the message's id, step, dedup key and time as columns. The CLI makes the table; the page writes each step itself, with
the store's rules (`BEGIN IMMEDIATE`, WAL, `synchronous=FULL`), under the outbox's own lock (`ui-outbox.jsonl.lock`),
and reads each row back. With no store yet the page shows no entries and a send waits until the forwarder's first pass
or a queue write makes one. When the store can't be trusted, the page reads no entries and refuses every send, never
a fresh outbox whose message ids would start again at m1.

**The watch's snapshot** is `watch_state`: one row per entry of its two big maps (`pushed`, `acted`) and one per other
top-level key, each value its JSON. A write changes only the rows that differ from the last one, in one transaction,
and sets `meta.watch_written_at`, which the page reads as the watch's age. Only the watch whose snapshot path is
`watch.json` beside `maestro.db` (the name its lock keeps) reads and writes it: a watch with `MAESTRO_WATCH_STATE`
elsewhere is refused rather than share it under another lock. When the store can't be trusted, the watch reads no
snapshot and takes a new baseline (the silent side); its saves fail, logged once, and it goes on from memory.
Restoring a backup rolls the snapshot back up to a day, so some recent events push again.

**The inbox and the peer messages** are `inbox` and `peer_messages`, each line under its seq: Trakker's acks and the
watch's peer cursor name lines by seq. The cursor is `meta.inbox_acked`. Nothing is trimmed: `maestro pushes` reads a
window (every unacked line and the last 200 acked ones), and `maestro pushes --from SEQ` reaches the whole history. A
project's peer messages live in its own `maestro.db`; a sender from another project writes them there. When the store
can't be trusted, the inbox reads as a problem and a push isn't recorded (it comes again next cycle), and a peer message
to that project is refused, never written where its receiver won't read it. The page's chat reads the pushes from the
store, read only.
