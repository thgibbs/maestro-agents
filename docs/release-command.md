# The release command contract

A repo that releases on its own gives Maestro one executable, its **release command**. Maestro calls it to say "merge
this PR at this commit" and to ask "how do things stand". The repo tests, groups, merges, orders and deploys however it
likes, whenever it likes.

This page is the contract between the two. The schema both sides check is
[`release/train_lib/release_schema.json`](../release/train_lib/release_schema.json), and
[`release_examples.json`](../release/train_lib/release_examples.json) has answers that pass and answers that don't.

**Contract version: 1.** Build against this page and [check your answers](#check-your-answers), then give the repo its
[`release` setting](../release/docs/configuration.md#a-repo-that-releases-on-its-own).

## The call

```
COMMAND merge | deploy | stop | hold | status
```

Maestro runs the configured words with the command's name after them, in the home folder of the user it runs as. A word
that starts with `~` is expanded. It writes one JSON object to stdin and reads one from stdout.

Name a copy of the command that nobody works in, since switching branches there changes what Maestro runs. Keep what the
command saves outside any checkout.

Every request carries these, and then the command's own fields:

```json
{"contract_version": 1, "command": "merge", "project": "acme", "repo": "web", "pr": 101, "head": "<40 hex>"}
```

- **30 seconds.** A command still running then is killed with everything in its process group, and Maestro treats the
  outcome as unknown. So long work must run in a session of its own, which also lets it outlive Maestro. A command with
  little to do may merge inside the call, and should end itself before the 30 seconds, so it can save how far it got.
- **Calls can overlap, so take a lock.** Maestro makes one call at a time for each repo, but one left over from a crash of
  its own, or a `train release-check`, can still be running.
- **Exit 0, with one JSON object of at most 1 MiB.** Anything else is no answer.
- **`contract_version`** is in every reply too.
- **Extra fields in a reply are ignored.** A reply that breaks the schema in any other way is refused whole.

| Command | Fields | Asks the repo to | Safe to repeat because |
|---|---|---|---|
| `merge` | `pr`, `head` | test the PR and merge it at that commit, when it chooses | GitHub merges a PR once |
| `deploy` | `sha`, `request` | make that commit live | the repo remembers the last `request` it took |
| `stop` | `pr`, `head` | not merge that PR | it says how things should be |
| `hold` | `on` | start no deploy while it's `true` | it says how things should be |
| `status` | none | answer, and change nothing | it only reads |

`pr` is a whole number, and `head` and `sha` are full 40-character commits.

## `merge`, `deploy`, `stop` and `hold`

All four reply the same way:

```json
{"contract_version": 1, "accepted": true}
```

`"accepted": false` is for a request the repo will never act on, such as one sent from the wrong computer. It needs a
`reason`.

**Save the request before you answer.** Maestro may die, or the call may time out, and it then sends the same thing
again. It also repeats an unfinished `merge` or `deploy` about every 5 minutes, so a command with no process of its own
can go on then.

### `merge`

- **Merge only the named commit.** If GitHub shows another head, the PR stays `waiting` and its `detail` says so.
- **Land nothing you weren't sent.** If the branch contains another open PR, that one needs its own `merge` at the
  commit contained, and mustn't be stopped, `held` or `failed`. Otherwise the PR stays `waiting`. Check again just before you
  merge.
- **After a push to the lower PR,** the branch above may have only its older commit. So look there for both the lower
  PR's current head and the last commit you were sent for it.
- **A new head for the same PR replaces the old one.**
- **A repeat restarts unfinished work,** if your process died. That includes the deploy of a PR that has already merged.
  For a `failed` or `held` PR, `merge` means try again.

### `deploy`

Maestro sends this only when someone presses Try again or Request deploy. Every other deploy is yours to start.

- **`request` is a new id for each press.** Remember the last one you took. If it comes again, never start a second
  deploy: carry on with that one if its process died, and otherwise do nothing.
- **Settle an `unknown` deploy first,** by reading production.
- **If [`live`](#live) is the commit,** or a newer one that contains it, run nothing.
- **If only some apps have it,** finish the rest. Try again after a failed step sends the same commit with a new
  `request`, even though the app itself may already run it.
- **While it's `waiting`, a deploy may move to a newer commit** that contains the one asked for. Report that as a new
  deploy, with a new `started_at`. The request for the older commit ends with it.

### `stop`

Don't merge the PR if its merge hasn't started, and report it `held`. One that has already `failed` stays `failed`.

### `hold`

- **Save it, and obey it until the opposite comes.** Check it under your deploy lock, just before you first change
  production. A deploy that has begun runs to its end. Merges carry on.
- **With no saved hold, treat deploys as held** and answer `"hold": null`. Maestro then sends the current setting.

A repo that never deploys gets neither `deploy` nor `hold`.

## `status`

```json
{"contract_version": 1,
 "prs": [{"pr": 101, "head": "<40 hex>", "state": "waiting", "since": "2026-12-24T18:31:00Z",
          "detail": "tests running"}],
 "live": "<40 hex>",
 "deploy": {"sha": "<40 hex>", "state": "deploying", "started_at": "2026-12-24T18:40:00Z",
            "detail": "database changes done"},
 "hold": false}
```

A repo that never deploys leaves out `live`, `deploy` and `hold`. Every other sends all three.

**`prs`** has every PR you were sent that hasn't merged or closed, each once. Every entry needs `pr`, `head`, `state`
and `since`, when it entered that state. A retry that fails the same way needs a new `since`, or Maestro takes it as not
tried yet and sends it again.

`status` may have to ask GitHub which PRs have merged or closed: once a merge whose call was cut off lands, no other call
need come.

| State of a PR | Means | Also needs |
|---|---|---|
| `waiting` | It will go on by itself | `detail` |
| `failed` | It was tried and didn't merge | `reason` |
| `held` | Maestro stopped it | |

If you can't tell whether a merge went through, ask GitHub again. The PR stays `waiting` until GitHub answers.

**`live`** is the commit production holds now, by [the rule below](#live).

**`deploy`** is the latest deploy, whoever started it, or `null` if there hasn't been one. It needs `sha`, `state` and
`started_at`, the time you took the deploy on, which never changes. A new `request` is a new deploy with a new
`started_at`, even at the same commit.

| State of a deploy | Means | Also needs |
|---|---|---|
| `waiting` | It hasn't begun to change production | `detail` |
| `deploying` | It has begun to change production, database included | |
| `live` | It finished, and `live` is its commit | |
| `failed` | Its commit isn't `live`, and you know what production runs | `reason` |
| `unknown` | It isn't known whether it went live, so a person must look | `reason` |

**`hold`** is the hold you have saved, or `null` if you have none.

- **Times** are UTC, as `YYYY-MM-DDTHH:MM:SSZ`.
- **`detail` and `reason`** are plain text, shown to people. Maestro shows at most 300 characters, and only the `reason`
  if there are both. It shows nothing of a `live` deploy.
- **`log`** is optional on any PR or deploy: an `https` address, or an absolute path.
- **One deploy at a time per repo.** Settle an `unknown` one before the next starts.
- **Bound every step.** Maestro can't tell a slow test from a stuck one, so a step past your limit becomes `failed`, or
  `unknown` for a deploy.

### `live`

`live` is the newest commit that every app in the repo has, or `null` if you can't tell or have never deployed. An app is
anything the repo deploys, such as a site or its worker. It has a commit when it runs:

- that commit, or a newer one that contains it, or
- an older one, with nothing changed for that app since.

Maestro records every PR in `live` as deployed, and sends no `deploy` for a commit `live` already contains. So a commit
reported too early marks a PR deployed while an app still runs the old code, and Try again does nothing.

Read what each app runs back from production, never from a script's exit. For an app that can't report its version, use
GitHub's Deployment record, written only after the deploy has checked itself. With no record you can trust, answer
`null`.

### When a deploy goes wrong

- **The database changed and the code didn't ship:** `failed`, with a `reason` that says so.
- **Another deploy went first:** go back to `waiting` only if this one has changed nothing in production. If it has
  changed the database, stay `deploying` while you retry, and say so in `detail`. Limit the tries: three is fine.
- **One app has the new commit and another step failed:** `failed`, with a `reason` that says which app has it and which
  doesn't. `live` stays at the older commit. If nothing changed for the app whose step failed, the new commit is `live`,
  and so is the deploy. Maestro then shows and tells nobody about the failed step, so raise it yourself.
- **Someone else rolled production back:** the deploy they undid becomes `failed`, with the same `started_at` and a
  `reason` that says it was rolled back. The rollback isn't a deploy of its own. `live` goes back to what production runs
  now. Start no deploy, not even for a repeated `merge`, until Maestro sends a new `deploy` or production moves forward
  again.

## Check your answers

```
train release-check --file ANSWER.json [--never-deploys]
train release-check REPO [--argv 'COMMAND']
```

The first checks a saved answer and needs no project, so your tests can run it on every state you report. The second
makes a real `status` call and asks GitHub whether it knows the live commit. It needs `--argv` until the repo has its
[`release` setting](../release/docs/configuration.md#a-repo-that-releases-on-its-own). Both use the code Maestro will use, and
name the first problem, such as `reply.deploy (failed) lacks 'reason'`.

It can't tell whether an answer is true. Your own tests must.
