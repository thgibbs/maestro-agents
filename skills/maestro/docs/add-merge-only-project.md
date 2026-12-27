# Adding a merge-only project on macOS

For a project whose PRs merge through the release train and that Maestro never deploys (#1543). The example is a
made-up project, birdsong: the repo `acme/warbler`, its checkout `~/src/warbler`, its page at `/birdsong` on port 8443.
For your project, change those names, the `--owner` login and the `--host` name, and take a loopback port no other
project's page uses in place of 8792. The project's name must be one the page can serve: lower-case letters, digits and hyphens. The first check below says whether it is.

**Who runs what.** The owner runs steps 1 to 6, in their own terminal: they decide who may approve merges, and they
start services. No agent runs `maestro setup` (step 4), and a page server takes on the environment of the terminal that
starts it. An agent may run only the commands marked "Check", which read.

**Do steps 1 to 3 in one sitting.** From the moment `~/.maestro/projects/birdsong` exists until its controller answers
in step 3, Maestro can't tell that birdsong's train is quiet. A deploy of Maestro that changes the release controller's
code waits until then, or for the owner's Override.

## Before you start

- The page can serve the project's name. Check that this prints `birdsong: ok`; anything else says why not, and the
  project needs another name:

  ```
  python3 - birdsong <<'EOF'
  import os, sys
  sys.path.insert(0, os.path.expanduser("~/src/maestro/skills/maestro/ui"))
  import server
  name = sys.argv[1]
  reserved = "the page uses this name itself" if name in server.RESERVED_PROJECT_NAMES else None
  print(f"{name}: {reserved or server.mount_problem('/train/' + name) or 'ok'}")
  EOF
  ```

- The Maestro in `~/src/maestro` has the hook. Check: `ls ~/src/maestro/release/bin/merge-only-hook`
- The repo allows merge commits, and its default branch is `main`. Check:
  `gh repo view acme/warbler --json mergeCommitAllowed,defaultBranchRef`
- Nothing uses the port. Check: `lsof -nP -iTCP:8792 -sTCP:LISTEN` prints nothing.

## 1. The worktree folder

```
mkdir -p ~/src/warbler/.worktrees
```

Until the repo's `.gitignore` lists `.worktrees/`, `git status` in the checkout shows the folder once it has a worktree.

## 2. The project file

```
train project init --name birdsong --hook ~/src/maestro/release/bin/merge-only-hook \
    --repo warbler acme/warbler ~/src/warbler

python3 - <<'EOF'
import json, os
path = os.path.expanduser("~/.maestro/projects/birdsong/project.json")
with open(path, encoding="utf-8") as file:
    project = json.load(file)
project.update(
    owner="you@example.com",
    hosts=["NAME.ts.net"],
    public_port=8443,
    agent_roots=["~/src/warbler", "~/src/warbler/.worktrees"],
    launch_cwd="~/src/warbler",
    owner_notices=["merged"],
)
with open(path, "w", encoding="utf-8") as file:
    json.dump(project, file, indent=2, ensure_ascii=False)
    file.write("\n")
EOF
```

`owner` is the Tailscale login whose approvals count. Leave `page_mount` at `/train/birdsong`: that is the
controller's path, and the page's own is `/birdsong` (step 6).

Check: `TRAIN_PROJECT=birdsong train project show` lists `warbler` with `"deploys": false`, an empty `deploy_order` and
both `agent_roots`. If it refuses, it says which setting to fix.

Then create its Maestro history. This is the only command that makes one, and it runs once:

```
MAESTRO_PROJECT=birdsong ~/.claude/skills/maestro/bin/maestro history create
```

Then pick the pack its agents are named from. Without one, no agent can be launched:

```
~/.claude/skills/maestro/bin/maestro names list
MAESTRO_PROJECT=birdsong ~/.claude/skills/maestro/bin/maestro names use saturday-morning
```

## 3. The release controller

```
TRAIN_PROJECT=birdsong train controller install-agent
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.maestro.train.birdsong.plist
echo '{}' > ~/.maestro/projects/birdsong/controller.json
```

The last line is the train's switch. With it on, the controller merges what the owner approves.

Check: `TRAIN_PROJECT=birdsong train controller ping` says it answers.

## 4. The forwarder

```
~/.claude/skills/maestro/bin/maestro setup --project birdsong
~/.claude/skills/maestro/bin/maestro setup --project birdsong --yes
```

The first shows what the second would change. It installs and starts `com.maestro.forward.birdsong`.

Check: `launchctl print gui/$(id -u)/com.maestro.forward.birdsong` shows a pid.

## 5. The page

```
~/.claude/skills/maestro/bin/maestro-ui-restart birdsong --install -- \
    --tailnet --owner you@example.com \
    --host NAME.ts.net --public-port 8443 --port 8792
```

Add `--dry-run` before `--` to see the service file first.

## 6. The Tailscale paths

```
tailscale serve --bg --https=8443 --set-path=/birdsong http://127.0.0.1:8792
tailscale serve --bg --https=8443 --set-path=/train/birdsong http://127.0.0.1:8792/train/birdsong
```

Check: `tailscale serve status` lists both beside the other projects' paths. Then open
`https://NAME.ts.net:8443/birdsong/`: it loads, and names no train problem.

The project now has all its services. Its own Trakker is a separate session, started in its checkout with
`MAESTRO_PROJECT=birdsong` set ([Projects](operations.md#projects)).
