# Installing Maestro

For macOS, or Windows with WSL2. It takes about ten commands and one project to start with. The commands have been tried on
a fresh macOS 26 machine and on Ubuntu 24.04, without real sign-ins or Tailscale. **The WSL2 steps haven't been tried on
a fresh Windows machine yet.**

On Windows, everything here runs inside WSL2, in Ubuntu. Windows only hosts it and opens the page.

## 1. What you need

- **On a Mac, [Homebrew](https://brew.sh)**, which also installs Apple's command line tools, with git.
- **Python 3.11 or later** (`python3 --version`). Apple's own is older: `brew install python`.
- **git and tmux.** On Ubuntu: `sudo apt install -y git tmux imagemagick curl python3`. ImageMagick converts photos you
  attach on the page; a Mac doesn't need it. On a Mac: `brew install tmux`.
- **[GitHub's CLI](https://cli.github.com)**, signed in with `gh auth login`.
- **Claude Code**, signed in. Run `claude` once in your project's folder and trust it.
- **[Tailscale](https://tailscale.com)**, to approve and merge pull requests, and to open the page from your phone. Without
  it, the page still works on this machine for everything else.
- **Codex or agy**, only for Maestro's own code reviews and for running those agents.

**On WSL2 only,** turn systemd on, because Maestro's services need it. In Ubuntu:

```
sudo tee -a /etc/wsl.conf <<'EOF'
[boot]
systemd=true
EOF
```

Then run `wsl --shutdown` from PowerShell and open Ubuntu again. `systemctl --user status` should answer. Keep your repos
on WSL's own disk, never under `/mnt/c`.

## 2. Get Maestro

```
git clone https://github.com/thgibbs/maestro-agents ~/.local/share/maestro
mkdir -p ~/.claude/skills ~/.local/bin
ln -s ~/.local/share/maestro/skills/maestro ~/.claude/skills/maestro
ln -s ~/.local/share/maestro/release/bin/train ~/.local/bin/train
```

It has to be a git clone: a downloaded archive can't be set up or updated.

## 3. Name your project

Put these in `~/.zshrc` on a Mac or `~/.bashrc` on Ubuntu, with your own values, then open a new terminal:

```
export PATH="$HOME/.local/bin:$PATH"
export MAESTRO_PROJECT=birdsong            # its name: lowercase letters, digits and hyphens
export CHECKOUT="$HOME/src/warbler"        # your clone of its repo
export MAESTRO_TERMINAL=tmux
```

Leave out the last line if you use [Rex](https://www.superlogical.com/rex/download) as your terminal on a Mac. The name
can't be `api`, `static` or `train`.

Your clone needs a `main` branch on a remote named `origin`, and the repo has to allow merge commits. Make the folder
your agents' worktrees go in, and keep it out of the clone's status:

```
mkdir -p "$CHECKOUT/.worktrees"
echo '/.worktrees/' >> "$CHECKOUT/.git/info/exclude"
```

## 4. Make its project file and history

`warbler` is a short name for the repo, and `acme/warbler` its name on GitHub:

```
train project init --name "$MAESTRO_PROJECT" --hook ~/.local/share/maestro/release/bin/merge-only-hook \
    --repo warbler acme/warbler "$CHECKOUT"
```

This hook merges pull requests and never deploys. To deploy as well, a project needs a hook of its own
([the contract](../../../docs/hook-contract.md)).

Then add who approves and where agents work. Put your Tailscale login in the first line, and this machine's Tailscale name,
which `tailscale status` shows. Without Tailscale, any email address and `localhost` will do:

```
python3 - you@example.com NAME.ts.net <<'EOF'
import json, os, sys
path = os.path.expanduser("~/.maestro/projects/%s/project.json" % os.environ["MAESTRO_PROJECT"])
checkout = os.environ["CHECKOUT"]
with open(path, encoding="utf-8") as file:
    project = json.load(file)
project.update(owner=sys.argv[1], hosts=[sys.argv[2]], public_port=8443, launch_cwd=checkout,
               agent_roots=[checkout, checkout + "/.worktrees"])
with open(path, "w", encoding="utf-8") as file:
    json.dump(project, file, indent=2, ensure_ascii=False)
    file.write("\n")
EOF
cd "$CHECKOUT"
train project show
~/.claude/skills/maestro/bin/maestro history create
~/.claude/skills/maestro/bin/maestro names use saturday-morning
```

`train` finds your project from the folder you run it in, so run it in your checkout. `train project show` should list your
repo and both folders. The last line picks the names your agents get. That pack is
the only one included, and you can [add your own](operations.md).

## 5. Set up the hooks and the forwarder

Say who you are, with your pronouns from `he/him/his`, `she/her/her` or `they/them/their`. The first
command saves that and nothing else, the second shows what setup would change, and the third changes it:

```
~/.claude/skills/maestro/bin/maestro setup --owner NAME --pronouns they/them/their --yes
~/.claude/skills/maestro/bin/maestro setup
~/.claude/skills/maestro/bin/maestro setup --yes
```

It adds Maestro's hooks to Claude Code, and to Codex and agy if you have them, and starts the forwarder, which tells
Trakker when something happens. If you use Codex, trust the new hooks in its `/hooks`.

## 6. Start the release controller

It keeps the record of your pull requests, and merges the ones you approve.

```
cd "$CHECKOUT"
train controller install-agent
echo '{}' > ~/.maestro/projects/$MAESTRO_PROJECT/controller.json
```

| macOS | WSL2 |
|---|---|
| `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.maestro.train.$MAESTRO_PROJECT.plist` | `systemctl --user daemon-reload` then `systemctl --user enable --now maestro-train-$MAESTRO_PROJECT` |

`train controller ping` should say it answers. On WSL2, also run `loginctl enable-linger $USER`, so that the services
run without a login.

## 7. Start the page

**With Tailscale,** so that you can approve, and open it from your phone. Use the same login and name as in step 4:

```
~/.claude/skills/maestro/bin/maestro-ui-restart "$MAESTRO_PROJECT" --install -- \
    --tailnet --owner you@example.com --host NAME.ts.net --public-port 8443 --port 8790
tailscale serve --bg --https=8443 --set-path=/$MAESTRO_PROJECT http://127.0.0.1:8790
tailscale serve --bg --https=8443 --set-path=/train/$MAESTRO_PROJECT http://127.0.0.1:8790/train/$MAESTRO_PROJECT
```

On WSL2, install Tailscale inside WSL and run `tailscale serve` with `sudo`. Install it on Windows too, or Windows can't open
the page. It's at `https://NAME.ts.net:8443/birdsong/`, with your project's name.

**Without Tailscale,** the page works on this machine alone. You can talk to Trakker, answer open items and change settings
there, but not approve or merge. The command prints its address, which holds the page's key, so don't share it:

```
~/.claude/skills/maestro/bin/maestro-ui-restart "$MAESTRO_PROJECT" --install -- --port 8790
```

## 8. Start Trakker

```
tmux -S ~/.maestro/tmux.sock new-session -d -s maestro -n trakker -c "$CHECKOUT" 'claude "/maestro"'
tmux -S ~/.maestro/tmux.sock attach
```

If Claude asks whether you trust the folder, answer it. Trakker then starts, and you can ask it for `status` or to start an
agent on an issue. Each agent gets a window of its own: `Ctrl-b n` and `Ctrl-b p` move between them, and `Ctrl-b d` leaves
them running. In Rex, run `claude "/maestro"` in a new window instead.

After a restart of the computer, the services come back by themselves. Start Trakker again with the first command. On
WSL2, keep a Windows task running `wsl` at logon if things go quiet when your terminals are closed.

## Next

- [Updating Maestro](updating.md), and going back
- [Adding another project](add-merge-only-project.md)
- [Operations](operations.md): settings, backups and what each service does
