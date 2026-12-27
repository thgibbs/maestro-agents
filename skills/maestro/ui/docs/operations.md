# Operations

## Publishing it on the tailnet

Not done by this tool, and never from a test. One page server per project, each on its own loopback port, each beside
its project's controller (`train controller`, which serves the owner API on its owner socket, with no port; each
`/train/NAME` mount below goes to a page server, which forwards):

```
~/.claude/skills/maestro/bin/maestro-ui --tailnet --owner you@example.com \
    --host NAME.ts.net --public-port 8443 --port 8790 --project acme
~/.claude/skills/maestro/bin/maestro-ui --tailnet --owner you@example.com \
    --host NAME.ts.net --public-port 8443 --port 8791 --project maestro
tailscale serve --bg --https=8443 --set-path=/acme http://127.0.0.1:8790
tailscale serve --bg --https=8443 --set-path=/maestro http://127.0.0.1:8791
tailscale serve --bg --https=8443 http://127.0.0.1:8790
tailscale serve --bg --https=8443 --set-path=/train/acme http://127.0.0.1:8790/train/acme
tailscale serve --bg --https=8443 --set-path=/train/maestro http://127.0.0.1:8791/train/maestro
tailscale serve status
```

The controllers have no HTTP port: `maestro-ui` answers `/train/NAME/api/...` itself and forwards each request to that
project's owner socket (see `docs/owner-api.md`, "The owner socket"). Each `/train/NAME` mount goes to a page server,
keeping the mount in the path the server sees (the `.../train/NAME` after the port). This form is untried here: check
`tailscale serve status` and a `GET /train/NAME/api/state` from the page once it's set.

`--owner` is the login tailscale serve sends, the same value as the project file's `owner`, which the controller takes. The
pages are then `https://NAME.ts.net:8443/acme/` and `.../maestro/`, and the controllers' owner
APIs `https://...:8443/train/acme/api/` and `.../train/maestro/api/` (one controller per project, each under its `page_mount`; it serves no page). Each
page's `--set-path` is `/` and its `--project` name; each `/train/NAME` `--set-path` must be that project's
`page_mount`, the same mount `--project` hands the page. `/` goes to one project's server, here acme's, whose page moves the browser to
`/acme/`. A `--host` without a port matches that host name on any port;
`--host NAME:8443` also pins the port. Never use Funnel. To take it down: `tailscale serve --https=8443 off`.

## On WSL2

The page runs inside WSL as it runs on the Mac (docs/windows-plan.md step 8): started by hand, restarted by
`maestro-ui-restart` and by every deploy, never a systemd unit. A unit's own restarts would fight `maestro-ui-restart`'s.
Seen working on a WSL2 machine, 2026-11-21.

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
~/.claude/skills/maestro/bin/maestro-ui-restart maestro -- \
    --tailnet --owner LOGIN --host NAME.ts.net --public-port 8443 --port 8791
sudo tailscale serve --bg --https=8443 --set-path=/maestro http://127.0.0.1:8791
```

- **After a reboot** (or `wsl --shutdown`), `~/.claude/skills/maestro/bin/maestro-ui-restart maestro`.
  The rest comes from `ui.json`. `tailscale serve --bg` keeps its mapping across restarts.
- **A deploy's restart** runs under the release controller's environment, which carries the `MAESTRO_TERMINAL`
  `install-agent` read (release/docs/configuration.md).

## Restarting a page server

The page serves `static/` from disk, but its Python is loaded when the server starts, so a server-side change (to
`server.py`, `sender.py` and the rest) takes effect only after a restart. A deploy of Maestro does that itself: on
every deploy, `project/deploy-live` runs the new checkout's `maestro-ui-restart` for each project. The server records
the commit it started on in `ui.json` (`code`), and the release controller checks it against the deployed SHA after
the deploy, and tells the owner of a server still on old code (`project/README.md`, "deploy-live"). Run it by hand
for that, or after a change that didn't go through a deploy. A restarted server answers at once, and the page shows it
loading until its first read lands ([At start](state-and-rendering.md#what-each-part-reads)).

```
~/.claude/skills/maestro/bin/maestro-ui-restart maestro      # or any project
~/.claude/skills/maestro/bin/maestro-ui-restart maestro --dry-run
~/.claude/skills/maestro/bin/maestro-ui-restart demo -- --port 8792    # never ran: give maestro-ui's arguments
```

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

### The page as a service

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
disable --now maestro-page-NAME.service`), remove the file, and run `maestro-ui-restart NAME`.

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
The page's own address is `/NAME/`: reached at anything else (`/`, which serve routes to one project's server, or `/NAME`
with the mount stripped), it moves there with `location.replace` before it fetches anything. That's how `/` lands on
`/acme/`: with the mount stripped, `/` and `/acme/` reach acme's server as the same request, so the server can't
tell them apart and the page does it. Loopback mode serves no prefix: the page stays at `/`.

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
[the outbox](delivery.md#the-write-path)) and its lock, `ui-tools.jsonl` and the `chat-photos/` store, all in the state folder. Read only outside them: Maestro's transcript, the rest of maestro.db (the queue, the inbox, the watch's age), the names file,
the release controller's `facts-latest.json`, the attachments store and, with `--project`, that project's `project.json`. Nothing under `~/.claude/skills/maestro/` but this directory, `bin/maestro-ui` and
`bin/maestro-ui-restart` (`restart.py`, which also appends to `ui.log` in the state folder).
