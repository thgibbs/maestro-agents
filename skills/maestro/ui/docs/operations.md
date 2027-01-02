# Operations

## Publishing it on the tailnet

Not done by this tool, and never from a test. One service runs every project's page on one loopback port
([The one service](#one-service-for-every-projects-page)), beside each project's controller (`train controller`, which
serves the owner API on its owner socket, with no port):

```
~/.claude/skills/maestro/bin/maestro-ui-restart --all --install -- \
    --tailnet --owner you@example.com --host NAME.ts.net --public-port 8443 --port 8790
tailscale serve --bg --https=8443 http://127.0.0.1:8790
tailscale serve status
```

A project added later needs nothing more. The controllers have no HTTP port: a project's page answers
`/train/NAME/api/...` itself and forwards each request to that project's owner socket (see `docs/owner-api.md`, "The owner
socket").

A computer that hasn't moved to the one service has a page server and a loopback port for each project, and maps each
page's `/NAME` and `/train/NAME` to its port with `--set-path`.

`--owner` is the login tailscale serve sends, the same value as the project file's `owner`, which the controller takes. The
pages are then `https://NAME.ts.net:8443/acme/` and `.../maestro/`, and the controllers' owner
APIs `https://...:8443/train/acme/api/` and `.../train/maestro/api/` (one controller per project, each under its `page_mount`; it serves no page). `/` goes to the first project
by name, here acme, whose page moves the browser to `/acme/`. A `--host` without a port matches that host name on any port;
`--host NAME:8443` also pins the port. Never use Funnel. To take it down: `tailscale serve --https=8443 off`.

## On WSL2

The page runs inside WSL as it runs on the Mac, from the one service, here a systemd user unit. The move to it and back was
tried on Ubuntu 24.04, 2026-12-29, not yet on WSL2.

- **Tailscale inside WSL**, not only on Windows: `tailscale serve` then proxies to `127.0.0.1` in the same Linux system,
  as on the Mac. The page's trust in the `Tailscale-User-Login` header rests on only `tailscale serve` reaching its
  loopback port. WSL joins the tailnet as its own device; its `….ts.net` name is the page's `--host`.
  - Install it with Tailscale's install script, then `sudo tailscale up`.
  - `tailscale serve` needs `sudo`, unless `sudo tailscale set --operator=$USER` made you its operator.
- **Windows needs Tailscale of its own** to open the page. WSL's tailnet address is the VM's, which Windows can't route
  to. Windows' localhost reaches the loopback port, and the page refuses that (421, the Host check), as it should: any
  process there could send a login header.
- **Start it from the owner's own terminal.** On Linux Maestro reads tmux by itself, so the page's Send reaches
  Trakker's pane:

```
~/.claude/skills/maestro/bin/maestro-ui-restart --all --install -- \
    --tailnet --owner LOGIN --host NAME.ts.net --public-port 8443 --port 8790
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8790
```

- **After a reboot** (or `wsl --shutdown`), systemd starts the service again, without a login once lingering is on
  (`maestro setup` turns it on). `tailscale serve --bg` keeps its mapping across restarts.
- **A deploy's restart** runs under the release controller's environment, which carries the `MAESTRO_TERMINAL`
  `install-agent` read (release/docs/configuration.md).

## Restarting a page server

The page serves `static/` from disk, but its Python is loaded when the server starts, so a server-side change (to
`server.py`, `sender.py` and the rest) takes effect only after a restart. A deploy of Maestro does that itself: on
every deploy, `project/deploy-live` runs the new checkout's `maestro-ui-restart`, once for the one service, or for each
project with a page of its own. The server records
the commit it started on in `ui.json` (`code`), and the release controller checks it against the deployed SHA after
the deploy, and tells the owner of a server still on old code (`project/README.md`, "deploy-live"). Run it by hand
for that, or after a change that didn't go through a deploy. A restarted server answers at once, and the page shows it
loading until its first read lands ([At start](state-and-rendering.md#what-each-part-reads)).

```
~/.claude/skills/maestro/bin/maestro-ui-restart --all        # the one service, with every page
~/.claude/skills/maestro/bin/maestro-ui-restart maestro      # one project's page
~/.claude/skills/maestro/bin/maestro-ui-restart maestro --dry-run
~/.claude/skills/maestro/bin/maestro-ui-restart demo -- --port 8792    # never ran: give maestro-ui's arguments
```

The rest of this part is about a page server that runs on its own.
It works in the project's own state folder, the one its server uses (`ui.json` and `ui.lock` beside the queue: see
"A page per project"). The arguments come from that `ui.json`: `--port`, and in tailnet mode `--owner`, and `--host`
and `--public-port` from its url (443 when the url has no port), always with `--project NAME`. Arguments after `--`
replace them, with `--project NAME` added when they have neither it nor `--train-mount` (another project's name is
refused); the new server checks them, after the old one has stopped. With no readable `ui.json` and nothing after `--`
it refuses (exit 2) and starts nothing. `ui.json` records only the first host, no port on it and no `--maestro`, and the
rebuild always has `--project`: when the running server's command line has something the rebuild won't keep, it says
so in a warning, and giving the arguments after `--` keeps them.

It refuses (exit 2), stopping nothing, unless `bin/maestro-ui` beside it is executable. If a server holds the project's
`ui.lock`, it checks that `ui.json`'s pid is a `maestro-ui` (by `ps`), and not another project's, before it sends
SIGTERM; otherwise it refuses and signals nothing. `--dry-run` makes the same checks and refuses the same way. It waits up to 10 s for the lock
to come free, then sends SIGKILL and waits 5 s more; a lock still held then is exit 1 with nothing started. It starts
the new server detached (its own session), from `bin/maestro-ui` beside itself, so run it from
`~/.claude/skills/maestro/bin/`, not a worktree. Its output is appended to `ui.log` in the state folder, after a line
with the time and the command. It waits up to 20 s for the new server's `ui.json` to carry its pid, and a second more
for it to still be running, then prints the pid and the page's address (exit 0). A new server that exits or never
writes `ui.json` is exit 1, with the last lines of `ui.log`. It never runs `tailscale`: the loopback ports don't
change, so the `tailscale serve` mappings still point at the new servers. A loopback server gets a new token, so its
address changes. The new server runs under the caller's `python3` (the `#!/usr/bin/env python3` line, so the caller's
`PATH`) and inherits the caller's environment, `REX_*` included, as a hand start does: restart the live servers from
the owner's own terminal, not from an agent's session. deploy-live's restart runs under the release controller's
LaunchAgent environment (its `PATH`, with Rex's directory first, and `HOME`), without the controller's `TRAIN_STATE`,
`TRAIN_LEDGER`, `TRAIN_DB`, `TRAIN_PROJECT` or `TRAIN_PROJECT_FILE`.

### One service for every project's page

`maestro-ui --every-project` (`page_service.py`, #1658) owns one loopback port and runs each project's page as a process of
its own. It reads a request's first line, picks the project, and hands the open connection to that project's page. The page
answers the browser itself and makes every check in [Security](#security), so nothing of a project passes through the
service.

| Path | Goes to |
|---|---|
| `/NAME`, `/NAME/...` | that project's page |
| `/train/X/...` | the project whose `page_mount` that is; 404 when two projects name the same one |
| `/` | the first project by name |
| anything else | 404 |
| a page that's down | 503 |

A page answers only its own project's paths. The service reads the project list every five seconds: it starts a new
project's page and stops a removed one's. A page that hangs or ends is started again without touching the others, after three
quick starts in a minute once every 10 seconds. Without `--tailnet` the pages are at `http://127.0.0.1:PORT/NAME/`, each
with a token of its own. It won't start with flags or variables that are one project's (`--project`, `--maestro`,
`MAESTRO_QUEUE`, `TRAIN_STATE` and the like).

`maestro-ui-restart --all` (`restart_all.py`) runs it as `com.maestro.pages` or `maestro-pages.service`, with the launchd and
systemd settings in the table below:

- **`--install`** writes the service and starts it. Pages that run on their own are moved over: their service files and
  arguments are saved in `~/.maestro/page-service/before.json`, they're stopped, and the service starts on the lowest port
  they used. Arguments after `--` replace the ones read from those pages, and are needed when there are none. If a page
  doesn't come up in 45 seconds, everything is put back. With the service in place already, `--install -- ARGS` changes its
  arguments.
- **`--undo`** stops the service and starts what the move saved.
- **With neither,** it restarts the service and waits for every page.
- **`--dry-run`** goes with any of them, and changes nothing.

It refuses (exit 2) before it stops anything when the pages have different owners, addresses or settings, when one uses its
own data folder, `--maestro` or `--train-mount`, when a working page couldn't start again, and, for a move or an undo, while a
deploy runs or has page restarts to finish. It never runs a command that changes Tailscale's settings: it prints them, and
names anything else on that port that they'd remove.

Once the service is in place, `maestro-ui-restart NAME` replaces only NAME's page process, and refuses `--install` and
arguments after `--`. In each page's `ui.json`, `pid` is the service's, `page_pid` the page's, and `service` the commit the
service started on, which counts as the page's version while it differs from the page's own. The service's log is
`~/.maestro/page-service/ui.log`, and each page's is still `ui.log` in its state folder.

### The page as a service of its own

This is the way before the one service. It keeps working for one public release, and
[updating.md](../../docs/updating.md#moving-to-the-one-page-service) has the move.

The `maestro-ui` launcher supervises one page process, even for a detached start. In `ui.json`,
`pid` identifies the supervisor and `page_pid` identifies its current child. They exchange a fresh
challenge over private pipes before the first refresh. The serving loop reports publisher progress
and outstanding deadlines every five seconds. After 15 seconds without progress or a job more than
15 seconds overdue, the supervisor stops that page group, allows five seconds to exit and starts
a fresh page. It logs failures to stderr and exits after more than three restarts in a minute.
The replacement loads the saved status and queue with their ages. Reopen a loopback page with
the new token. Check interrupted actions before repeating them.

Use `--install` to have launchd or systemd start the supervisor again after it exits (#375).

```
~/.claude/skills/maestro/bin/maestro-ui-restart maestro --install       # or any project
~/.claude/skills/maestro/bin/maestro-ui-restart maestro --install --dry-run
```

It takes the page's arguments the way a restart does (from `ui.json`, or after `--`) and writes them into the
service file, with `bin/maestro-ui` beside it and the `python3` it runs under:

| | launchd (macOS) | systemd (Linux, WSL2: no `launchctl`) |
|---|---|---|
| The file | `~/Library/LaunchAgents/com.maestro.page.NAME.plist` | `~/.config/systemd/user/maestro-page-NAME.service` |
| Starts it again | `KeepAlive`, `ThrottleInterval` 10 | `Restart=always`, `RestartSec=10`, no start limit |
| Loads it | `launchctl bootstrap gui/<uid> FILE` | `systemctl --user daemon-reload`, `enable`, `restart` |

The service's environment is `PATH` (the terminal's folder first: `rex`, or `tmux` under `MAESTRO_TERMINAL=tmux`;
no `fnm_multishells` folder), `HOME`, `MAESTRO_PROJECT=NAME` (as a detached start has it), and, when they're set, `MAESTRO_TERMINAL`, `MAESTRO_TMUX_SOCKET` and the
state-path overrides the forwarder's service carries (`MAESTRO_QUEUE`, `MAESTRO_PROJECT_ROOT` and the rest), so the
service reads the state folder the install did. Its output is appended to `ui.log` in the state folder. It stops the detached server it replaces (the
same checks and signals as a restart), or unloads the job it replaces, then loads the new one and waits for the
new server's `ui.json`, as a restart does. A file it would replace is backed up beside it
(`.maestro-backup-<UTC>`); one at that path that isn't this page's service is refused (exit 2). `--dry-run` says what
it would do and prints the file.

Once the service is in place (launchd has the job loaded, or systemd has the unit enabled), `maestro-ui-restart NAME`
restarts the page through it, with `launchctl kickstart -k gui/<uid>/com.maestro.page.NAME` or
`systemctl --user restart maestro-page-NAME.service`, and waits for a new pid in `ui.json`; new arguments after `--`
are refused, since they belong in the service: give them with `--install`. deploy-live uses the same restart helper.
It checks ownership, project, launcher and a live watchdog handshake before stopping the old page.
The installed command already points at `maestro-ui`, so an upgrade preserves the service definition,
arguments and environment. A failed preflight leaves the old service running. A new page must
record both processes for this project before the restart helper reports success.

To go back to a detached server: `launchctl bootout gui/$(id -u)/com.maestro.page.NAME` (or `systemctl --user
disable --now maestro-page-NAME.service`), remove the file (then `systemctl --user daemon-reload` under systemd), and run
`maestro-ui-restart NAME`.

## A page per project

`--project NAME` makes the server that project's page. Before anything reads a Maestro path it sets
`MAESTRO_PROJECT=NAME` in its own environment, so its own paths (`maestro_lib`: `maestro.db`, the names file,
the attachments store, the train ledger's facts, and `ui.json` and `ui.lock` beside `maestro.db`) and every
`maestro` it runs follow that project, as bin/maestro does:
`maestro/` in the project's folder under bin/maestro's project root (`MAESTRO_PROJECT_ROOT`, else `~/.maestro/projects`); the
train facts sit in the train state folder: the project file's `state`, else the folder of its `export`, or with
neither the project's folder. These are mirrors of bin/maestro's `state_dir` and
`train_state_path`, not
borrows, so the page finds its lock and outbox even when bin/maestro won't load; `test_borrowed.py` pins them to
bin/maestro's answers. The `MAESTRO_*`, `TRAIN_STATE` and `TRAIN_LEDGER` (its folder) overrides still win. Each project's server takes its own
state folder's lock, so two projects' servers run side by side. `NAME` must be a project name (bin/maestro's
`PROJECT_NAME`, `[A-Za-z0-9][A-Za-z0-9_-]*`); anything else exits 2 before
anything is read or written, and so does a reserved name (`RESERVED_PROJECT_NAMES`: `api`, `static` and `train`, the
first path segments this server routes and the controller's mount, which a stripped `/NAME/...` would land on). The
switcher leaves those out too. With no `--project`, `MAESTRO_PROJECT` is left as it is.

In tailnet mode the page is served under `/NAME`. `tailscale serve --set-path` strips the mount before proxying, but
the server takes either: a path under `/NAME/` loses that prefix once, exactly (`route_path`), and anything else is
looked up as it came, so `/NAME/api/state` and `/api/state` are the same route. The prefix comes off before the guard,
so the guard sees the route it always did: every refusal, prefixed or not, is the one the bare route gets, and
another project's prefix, a doubled prefix or `/NAMEx` is a 404. `/NAME` alone redirects (308, after the guard) to
`/NAME/`. The page itself (`page_html`) has its own files under the prefix and the prefix on `<body data-base>`;
`app.js` builds every Maestro route and media URL under it (`BASE`), and the controller's mount stays root-absolute.
The page's own address is `/NAME/`: reached at anything else (`/`, which goes to one project's page, or `/NAME`
with the mount stripped), it moves there with `location.replace` before it fetches anything. That's how `/` lands on
`/acme/`: with the mount stripped, `/` and `/acme/` reach acme's server as the same request, so the server can't
tell them apart and the page does it. Loopback mode serves no prefix, except from the one service: the page stays at `/`.

**The switcher.** The server lists `~/.maestro/projects/*/project.json` for each `/api/state`, so a project added or
removed shows at an open page's next update, with no restart (#1563): folder names only, each a project name with a
file, and nothing else of another project read. The state carries `project` and `projects` (this one always among them).
The Project section of the conductor image menu marks the current project and shows its live needs-you count, using the
same total as the Agents badge. Other projects are listed by name only. Picking another project goes to `/NAME/`. With
one project, in loopback mode or without `--project`, `projects` is empty and there's no switcher. There's no combined
view of any kind.

## The mount

The page builds every controller URL from one mount, `<mount>/api/<route>` (docs/owner-api.md), which the Maestro
server passes it in `/api/state` as `train_mount`. The launcher names it one of two ways (they're exclusive):

- `--project NAME` (which also makes the page that project's, A page per project, above) reads
  `~/.maestro/projects/NAME/project.json`, the release code's project file
  (`release/train_lib/project.py`), and takes only its `page_mount`; with none, the release code's default
  `/train/NAME`. The file is found from the home folder alone, as the release code finds it. `MAESTRO_PROJECTS_DIR` is
  not an override for it: that variable is Claude Code's transcript folders (bin/maestro's `projects_dir`). `NAME` must
  be a project name (`[A-Za-z0-9][A-Za-z0-9_-]*`), so it can't climb out of the folder. The file is read once, at
  start (at most 1 MiB).
- `--train-mount PATH` gives it directly.

Either way it must match `^/train/[a-z0-9][a-z0-9-]{0,40}$` (`TRAIN_MOUNT_PATTERN`, checked with `re.fullmatch`, so a
trailing new line is refused too), and the page checks it again with the same pattern. Anything else (no option, a
missing or unreadable file, a file that isn't a JSON object, a mount that doesn't match) still starts the server, prints
why to stderr, and sends `train_mount: null` with the reason in `train_mount_problem`. The page then calls no
controller and shows no Merge & deploy, train strip or Request deploy; the line under the PR boxes gives the reason.

Run only one maestro-ui per state directory (one per project). To move the live page from loopback to tailnet mode, stop the loopback
server by its pid in `ui.json`, then start the tailnet one.

## Security

Bound to 127.0.0.1 in both modes.

**Loopback mode.** A random token (`secrets.token_urlsafe(32)`) per run. Every `/api/` call needs it in
`X-Maestro-Token` (constant-time compare). Every request needs `Host: 127.0.0.1:PORT` exactly (DNS rebinding). An
`Origin`, when present, must be `http://127.0.0.1:PORT`; a POST must carry one. A `Tailscale-User-Login` header counts
for nothing here.

**Tailnet mode** (`tailnet_problem`, the owner check the controller's HTTP server once made, applied to every request, GETs and the page itself
included, with its refusal words): exactly one `Host`, named by a `--host` (`header_host`); exactly one
`Tailscale-User-Login`, equal to `--owner`; and for a POST, or any request carrying one, exactly one `Origin`, http or
https, whose host:port equals the `Host`'s. A repeated header is refused, never picked from. No token.
`tailscale serve` is what makes the login header trustworthy: it strips any login header a client sends and sets its
own from the tailnet identity. It is not authentication against this Mac: any local process can reach 127.0.0.1:PORT
and forge the header, the same trust domain as the release controller's owner API, which has the same rule.

**Both.** `Sec-Fetch-Site` must be same-origin or none. POST only under `/api/`: `/api/send` and `/api/cancel` are
`Content-Type: application/json`, body at most 16 KiB. The one exception is `/api/photo`, which is
`application/octet-stream`, at most 25 MB ([Photos in the chat box](media.md#photos-in-the-chat-box)). There's no route under `/train` and the server makes no HTTP
request at all (`test_tailnet.NoOutboundHttp`): the release controller is the page's to call. Because the controller
shares the origin, every response, refusals and http.server's own errors included (`Handler.end_headers`), carries
`Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self';
media-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'` (nothing inline, no eval),
`X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and `X-Content-Type-Options: nosniff` (a media response sends
its own set instead: [Attachments](media.md#attachments)). The page has no inline
script, style or handler. Every string from a transcript, the roster, the facts or the controller reaches the DOM
through React text children or `textContent` (never raw HTML); `web/src/` has no `innerHTML`, `outerHTML`,
`insertAdjacentHTML`, `document.write`, `DOMParser`, `createContextualFragment`, `setHTML`, `dangerouslySetInnerHTML`,
`eval` or `new Function`, and the built `app.js` bundle has no `eval(` or `new Function` (`web/tests/security.test.ts`
checks both). The static page holds no secret.

**The project's tools** (#1555, `project_tools.py`). The menu runs commands on this Mac, so `POST /api/tools/run` passes
the checks above and, in tailnet mode, the login must also be the `owner` in the project's own `project.json`, as for
its join wait. The page sends a tool's name and nothing else; the command is read from `project.json` at that moment and
runs without a shell, as the page's user and with its environment. The output is untrusted: control sequences and secrets are taken out (`clean`), it's cut
at 100,000 bytes, and it's drawn by the page's Markdown view, where HTML is text. The command leads a process group, which
is killed at its time limit, when it exits and when the page goes away. A process that a tool moves to another group
(`setsid`) isn't followed. Each run adds a line to `ui-tools.jsonl` in the state folder: the tool's name, when it
started, how long it took, how it ended and its exit code, never its output. A tool has no approval step, so it's for
looking things up: a change to production goes through a production write. `tools` in a project file:
[release configuration](../../../../release/docs/configuration.md).

**Refresh on the Limits card** (#1688, `refresh_limits` in `maestro_cli.py`). The button sends `POST /api/limits/refresh`
once for each tool, and the page server asks that tool for its account's usage: `claude -p /usage`, the
`account/rateLimits/read` request of `codex app-server`, and `agy usage --json`. None makes a model call, keeps a session or
shows Maestro a sign-in token. Each has 20 seconds, then its process group is killed. The answer goes to
`~/.maestro/limits.json`, stamped with the time it came. A tool that fails keeps its old reading, and its row
says why in fixed words, never the tool's own text, which can hold part of a key. Nothing else starts a
refresh: between presses, readings come from the status lines and Codex's session logs as before.

## Files

`server.py` HTTP and the refresher; `data.py` agents, issue chip, parked times; `chat.py` transcript, Maestro detection,
markers; `sender.py` text rules, guard, outbox, delivery; `project_tools.py` the project's tools; `photos.py` the chat box's photos: typing, sips conversion,
store, prune, the composed message; `rexio.py` the Rex allowlist and the paste payload check;
`maestro_lib.py` the read-only helpers borrowed from bin/maestro (`BORROWED`: `input_box`, `box_before_typing`,
`unwrap_paste`, `paste_arg`, `PASTE_START`, `PASTE_END`, `MAX_RELAY_CHARS`, `clean`, `command_of`) and the optional
ones (`OPTIONAL`: `attachment_path`, `detect_type`), loaded with `SourceFileLoader` and no bytecode written, plus the
train facts and attachments store paths; `static/` the served static assets (minimal `index.html` shell, plain `app.css`, and `conductor.webp`); `release/app.js`
the train-published JavaScript bundle served at `/static/app.js`; `web/` the React 19 + TypeScript source (`src/`), Vite config, and Vitest suites (`tests/`). The chat log publishes each refresh as one immutable
snapshot (`ChatLog.snapshot`), so a poll never sees a new sequence number beside old entries. The snapshot carries
the mark the outbox is shown against ([One bubble per send](delivery.md#the-write-path)). Writes: `ui.json`, `ui.lock`, the outbox (maestro.db's `outbox_events` table, which the CLI makes:
[the outbox](delivery.md#the-write-path)) and its lock, `ui-tools.jsonl` and the `chat-photos/` store, all in the state folder; and, for the whole machine, `~/.maestro/limits.json`
and its `limits.json.lock` (the Limits card's Refresh). Read only outside them: Maestro's transcript, the rest of maestro.db (the queue, the inbox, the watch's age), the names file,
the release controller's `facts-latest.json`, the attachments store and, with `--project`, that project's `project.json`. Nothing under `~/.claude/skills/maestro/` but this directory, `bin/maestro-ui` and
`bin/maestro-ui-restart` (`restart.py`, which also appends to `ui.log` in the state folder).
