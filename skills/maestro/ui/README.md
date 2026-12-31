# maestro-ui

A local web page over Maestro: the agents, the selected agent's open questions, waits and attachments (the images
and videos it showed the owner), and the conversation with Maestro, with a text box that pastes into Maestro's Rex block
as the owner. The server is Python 3.11 or later, stdlib only, with no CDN; the browser app is React 19 + TypeScript in
`web/`, built offline with Vite and published by the release train into `release/app.js` (so running the server needs no
build step or Node on the client).

```
~/.claude/skills/maestro/bin/maestro-ui [--port N] [--maestro SESSION] [--open]
~/.claude/skills/maestro/bin/maestro-ui --tailnet --owner LOGIN --host HOSTNAME[:PORT] [--host ...] [--public-port N] [--port N]
    [--project NAME | --train-mount PATH]
~/.claude/skills/maestro/bin/maestro-ui --every-project --port N [--tailnet ...]
```

`--every-project` serves the page of every project on this computer from one port. It's how a computer normally runs
them, as [one service](docs/operations.md#one-service-for-every-projects-page). The rest of this page is about one project's page.

**Loopback mode** (the default) prints `http://127.0.0.1:PORT/#t=TOKEN` and writes the same to `ui.json` in the
state folder (mode 600). Open that URL; the page keeps the token in `sessionStorage` and drops it from the address bar.
`--port` defaults to 8790. `--maestro` names Maestro's session by id, an id prefix of 8 or more, or nickname, instead
of detecting it. One instance per state directory: a second exits 2 (`ui.lock`, an flock held for the server's life).
This page shows no Merge & deploy buttons: the release controller isn't on its origin.

**Tailnet mode** is for `tailscale serve`, and it's where the owner approves PRs and drives the release train. The
server still binds 127.0.0.1; `tailscale serve` publishes it, and the project's release controller beside it under its
mount (`/train/NAME`, see [the mount](docs/operations.md#the-mount)), on one HTTPS origin. Every request,
the page and its files included, needs the owner's `Tailscale-User-Login` and an allowed `Host`, and no token is used
(see [security](docs/operations.md#security)). The page's address is `https://HOST:PORT/NAME/` with [a page per project](docs/operations.md#a-page-per-project) (`--project NAME`),
else `https://HOST:PORT/` (`https://HOST/` for 443), from the first `--host`, with
the port from `--public-port`, the HTTPS port tailscale serve publishes on, else from that `--host`'s own `:PORT`. It's
printed, written to `ui.json` (with `mode: tailnet`, the owner, and no token) and opened by `--open`; it's never used
to match a request. `--tailnet` exits 2 without `--owner` and a `--host`, when no port is known for the address (it
would silently mean 443), or when `--public-port` and the first `--host`'s port differ. `--owner`, `--host` or
`--public-port` without `--tailnet` exits 2 too.

## Guides

- [Operations](docs/operations.md) covers publishing, mounts, security and restarts.
- [State and rendering](docs/state-and-rendering.md) explains stale data, chat events, release controls and phone layout.
- [Delivery](docs/delivery.md) follows an owner message from draft to receipt and explains uncertain results.
- [Media](docs/media.md) covers photo uploads and serving worker attachments.
