# Updating Maestro

While your page runs, it looks for a new version every hour. When there is one, an update icon shows at the top. Tap it,
then **Update**. That runs the command below. The page restarts partway, comes back by itself, and shows how the update
went until you dismiss it. A check that fails, such as when you're offline, says nothing and is made again an hour
later.

You can also run it in your own terminal. A page opened without Tailscale shows this command in place of the button, because
its address changes when it restarts:

```
~/.claude/skills/maestro/bin/maestro update
```

Either way, it updates every project on the machine:

1. It fetches `main` from the repo your Maestro was cloned from, and lists what's new.
2. It stops, with nothing changed, if the checkout has local changes or isn't on `main`, or a release train is moving it.
3. It copies each project's `maestro.db` and `train.db` to a new folder in `~/.maestro/updates/`. If anything can't be
   copied, it stops there. The newest five updates' copies are kept.
4. It moves the checkout forward.
5. It restarts the page service and each project's forwarder, and tells its release controller to restart once its train is quiet. A
   service you turned off stays off.
6. It checks which version each one runs, and prints anything left for you to do, such as a `maestro setup` step.

Trakker and running agents keep going. If something didn't restart, run it again: it only restarts what's still on older
code. On the page, this shows with what the update said. In a terminal, it exits 0 when it's done, 2 when it changed
nothing, and 4 when something is left to do.

If one of your projects has the Maestro checkout in its `agent_roots`, there's no hourly check, and the button isn't offered
unless that project's release controller deploys Maestro.

## Your page's address

With Tailscale, it stays the same through everything on this page. Without it, the address holds a key that's new each time
the page restarts, so after an update, or going back, your old address no longer works. This restarts a project's page and
prints its new one:

```
~/.claude/skills/maestro/bin/maestro-ui-restart PROJECT
```

## Moving to the one page service

Maestro used to run a service and a port for each project's page, each with its own Tailscale paths. One service now runs
them all, on one port, and new projects show up by themselves. Updating doesn't move you. Your old page services keep
working for now, and a later version will drop them, so move each computer once:

1. **See what would change.** This changes nothing:

   ```
   ~/.claude/skills/maestro/bin/maestro-ui-restart --all --install --dry-run
   ```
2. **Move.** Run it again without `--dry-run`. It saves how each page runs today, stops them, and starts the one service on
   the lowest port they used. If a page doesn't come up, it puts them all back as they were.
3. **Reach your pages again.**
   - **With Tailscale,** run the `tailscale serve` commands it prints. Until you do, the pages can't be reached. The first
     command removes everything on that port, so look at `tailscale serve status` before you run it, and put back anything
     there that isn't Maestro's. Each project's address stays the same, and the address with no project name now opens
     the first project by name.
   - **Without Tailscale,** open each project's new address, which it prints too.

Trakker, your agents and the release controllers keep running.

It refuses, and changes nothing, if your pages have different owners or addresses, if one has a setting that one service
can't keep, or if a deploy is still running or restarting pages.

**To undo the move,** run this. Then, with Tailscale, run the `tailscale serve` commands it prints, looking at the status
first as in step 3, or without it, open the new addresses it prints:

```
~/.claude/skills/maestro/bin/maestro-ui-restart --all --undo
```

It starts the services it saved. A project you added since never had one, so it prints how to give it one. With Tailscale,
that project's page needs paths of its own too: run the two `--set-path` commands printed for another project again, with
this project's name and the port in its own command.

## Going back

The update prints a folder with the version it left (`version.txt`), the copies, and where each came from
(`stores.txt`). In these steps, `COPY` is that folder and `PROJECT` a project's name. Do steps 2 and 4 for every project.

**First, check that the older version has the one page service:**

```
git -C ~/.claude/skills/maestro cat-file -e "$(cat COPY/version.txt):skills/maestro/ui/restart_all.py" && echo yes
```

If it doesn't print `yes`, that version can't run the service, and your pages would stay down. If you moved to it, [undo the
move](#moving-to-the-one-page-service) before step 1. If you installed with it, there's nothing to undo. In step 2, remove
the service instead of only stopping it, and after step 3 start each page as that version's install guide says. On Linux:

```
systemctl --user disable --now maestro-pages
rm ~/.config/systemd/user/maestro-pages.service
systemctl --user daemon-reload
```

On macOS:

```
launchctl bootout gui/$UID/com.maestro.pages
rm ~/Library/LaunchAgents/com.maestro.pages.plist
```

1. **Close Trakker and your agents**, so nothing writes to the data.
2. **Stop the services.**

   | | Linux, WSL2 | macOS |
   |---|---|---|
   | Forwarder | `systemctl --user stop maestro-forward-PROJECT` | `launchctl bootout gui/$UID/com.maestro.forward.PROJECT` |
   | Release controller | `systemctl --user stop maestro-train-PROJECT` | `launchctl bootout gui/$UID/com.maestro.train.PROJECT` |
   | The page service, once for every project | `systemctl --user stop maestro-pages` | `launchctl bootout gui/$UID/com.maestro.pages` |
   | A page with a service of its own | `systemctl --user stop maestro-page-PROJECT` | `launchctl bootout gui/$UID/com.maestro.page.PROJECT` |

   A page that isn't a service is the process whose `pid` is in `ui.json`, beside the project's `maestro.db`. Stop it with
   `kill`.
3. **Go back to the version you left:**

   ```
   git -C ~/.claude/skills/maestro checkout -B main "$(cat COPY/version.txt)"
   ```
4. **Start the services again.** On Linux, use `start` in place of `stop`. On macOS, for each one:
   `launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.maestro.forward.PROJECT.plist`. Start a page that isn't a
   service with `~/.claude/skills/maestro/bin/maestro-ui-restart PROJECT`. If `launchctl bootstrap` fails with an error 5 or
   37, macOS is still stopping the service: wait a few seconds and run it again.
5. **Check that the older version can read the data:**

   ```
   MAESTRO_PROJECT=PROJECT ~/.claude/skills/maestro/bin/maestro queue
   TRAIN_PROJECT=PROJECT train controller ping
   ```

   If both answer and the second doesn't say `HALTED`, nothing was lost. Without Tailscale, get each page's
   [new address](#your-pages-address), and you're done.

Until you run the update again, you stay on that version.

### If the older version refuses the data

The newer version changed the data's format, so the copies have to go back. **Everything recorded since the update is
lost.** Stop the project's services again (step 2). For each of its lines in `COPY/stores.txt`, with `STORE` the path at
the end of the line and `FILE` the name at its start:

```
mkdir "STORE.newer"
mv STORE STORE-wal STORE-shm "STORE.newer/"
cp COPY/FILE STORE && chmod 600 STORE
```

`mv` may say there's no `-wal` or `-shm` file, which is fine. The newer data stays in `STORE.newer`. If the controller had
halted, clear that before starting it:

```
TRAIN_PROJECT=PROJECT train halt replay
TRAIN_PROJECT=PROJECT train halt clear
```

Then start the services (step 4) and check again (step 5).
