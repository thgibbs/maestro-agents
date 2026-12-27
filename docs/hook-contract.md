# The release hook contract

Maestro's release controller (`release/`) is the same for every project: the store, approvals,
the train, the loop, the supervised deploys, the failure engine and the dry run. What differs
between projects is how a PR merges, what a pin checks, how a deploy runs and what its log
says. A project supplies that through one executable, its **hook**, kept in the project's own
repo. This page is the contract between the two. The schema both sides check is
[`release/train_lib/hook_schema.json`](../release/train_lib/hook_schema.json).

**Contract version: 1.**

## The call

A project's `project.json` names its hook:

```json
{ "name": "acme", "hook": "/abs/path/to/hook", "owner": "owner@example.com",
  "state": "~/.acme/train", "store": "~/.acme/train/train.db", "page_mount": "/train/acme",
  "maestro_bin": "~/.claude/skills/maestro/bin/maestro" }
```

`hook` and `state` are required. `state` is the folder of the train's state: the switch file, the
controller's socket, facts, pins, logs and, unless `store` names another, the store (`train.db`), the
train's one record. For one release a file from before #255 may name `export`, the retired JSONL
export's path, in place of `state`: its folder is the state folder. A relative `hook`, `store`, `state`
or `export` is relative to the directory that holds `project.json`, whatever the working directory. `owner` is the owner's Tailscale login, the only one who may
use the owner API (docs/owner-api.md); `train controller --owner` overrides it, and with
neither the API is read-only. It is not the repos' GitHub owner, which is the hook's
`github_owner`. `hook_timeouts` (`{command: seconds}`) may lengthen or shorten a command's
timeout. `maestro_bin` is the `maestro` the sender runs `maestro notify` with (default
`~/.claude/skills/maestro/bin/maestro`; relative to the file's directory like `hook`). `owner_notices`
(`merged`, `deployed`, default `[]`) and `agent_roots` (Maestro's) are optional; [project configuration](../release/docs/configuration.md#the-project) says what they do. `train project init --name NAME --hook PATH` writes a template with every field.

Maestro runs the hook as:

```
HOOK <command>
```

with its working directory set to the hook's own directory, and writes one JSON object to its
stdin:

```json
{"contract_version": 1, "command": "merge", "project": "acme", "dry_run": false, ...fields}
```

The hook prints one JSON object to stdout and exits 0:

```json
{"contract_version": 1, ...fields}
```

`dry_run` is true when the step is a rehearsal: always under the controller's dry run (`train
controller --dry-run`), and under a `train` command's `-n` for the commands that command asks
(`prepare`, `merge`, `pin`, `pin-result`, `holds` and `deploy`).

### What the controller enforces

On every call:

- **A timeout.** Each command has one (the table below), which `hook_timeouts` can change. A
  hook still running then is killed with its whole process group (it starts in a session of
  its own), and the step is refused.
- **A size cap.** A reply over 1 MiB is refused and the hook is killed.
- **Exit 0.** Any other exit is refused, with the last line of stderr.
- **One JSON object.** Anything else is refused.
- **The version.** Every reply carries `contract_version`. One that isn't this controller's
  version is refused, so a hook and a controller that disagree never act on each other.
- **The schema.** The reply must match the command's `reply` schema exactly: every required
  field, nothing the contract doesn't define. A few checks a schema can't state are made too,
  and named under each command.

A refused reply raises `HookRefused`, a `UsageError`. The step is refused, as a bad input
would be. The controller never guesses what a hook meant. The controller checks its own
requests against the schema before it sends them, too.

### What a hook may do

**A hook answers questions; it never acts.** It may:

- read files, processes and git;
- read GitHub (`gh` read commands, `gh api` GETs and GraphQL queries);
- run read-only commands, such as a script's `--print-table` flag.

It must not:

- start anything that writes: no merge, no git write, no deploy, no GitHub write, no message;
- write the store, the switch file or any of the controller's state;
- keep state between calls that changes its answers, beyond caches of what it read.

Everything a hook returns that runs (a merge, a pin's steps, a deploy) is run by the
controller: through its journal, the gate a child waits behind until it's journaled, the dry
run's one choke point, the detached launcher and crash cleanup. That is what keeps a crash or
a restart from deploying twice, leaving a resource open or losing an outcome. A hook that ran
its own writes would bypass all of it.

The controller runs the hook itself as a read, so the dry run still asks it, and it must only
read. The hook is the project's code, reviewed and gated in the project's repo, so the
controller trusts it to keep to reads, and checks everything it says.

### Shapes used below

- **step:** `{"argv": [...], "cwd"?: abs path, "env"?: {NAME: value}, "timeout"?: seconds,
  "label"?: text, "name"?: text}`. The controller runs `argv` with `cwd`, and with `env` added
  to its own environment. `name` is how the owner reads the script ("ship could not run");
  `label` names a pin step in the journal.
- **result:** `{"code": int or null, "stdout": text, "stderr": text}`. No code means the step
  couldn't start or didn't finish; stderr says why.
- **time:** UTC, `YYYY-MM-DDTHH:MM:SSZ`.
- **repo:** a repo key from `config`, ASCII letters and digits only.

## Commands

| Command | Timeout | Asked when | Answers |
|---|---|---|---|
| `config` | 30 s | once a process, at load | the project: repos, order, words, data |
| `prepare` | 180 s | before a merge, pin or deploy | why to wait, after any steps it needs run |
| `merge` | 30 s | each approved PR | the step that merges it at its head |
| `pin` | 60 s | a wave's pin | each row's first fields, and the checks' plan |
| `pin-result` | 60 s | after the checks ran | what they mean: problems, lines, a warning |
| `pin-cleanup` | 30 s | a restart or stop finds a resource open | the step that closes it |
| `holds` | 90 s | before a repo deploys | the project's own holds, for every repo asked |
| `deploy` | 30 s | each repo of a wave | the step that deploys it |
| `progress` | 30 s | each supervision pass | the last run ids a deploy's log names |
| `verdict` | 120 s | a deploy exited non-zero | what its log says |
| `recover` | 120 s | a run's end wasn't seen | what it comes to, from what GitHub says |
| `classify` | 60 s | a red run's failing tests | who owns each test, and its issue prefix |
| `deploy-times` | 600 s | each facts pass | how long deploys take, and any creep to file |
| `running-code` | 60 s | after each deploy, at each start, and while a process waits; only with `running_code` | what each long-lived process runs |

### `config`

Asked once a process, when the project loads. Request: no fields.

| Reply field | What release/ does with it |
|---|---|
| `github_owner`, `github_author` | The GitHub owner of every repo; whose PRs are the owner's own work. |
| `repos` | `{key: {"github": name, "deploys": bool}}`, in the order the tool lists them. A merge-only repo merges and never deploys. |
| `deploy_order` | The order a wave deploys its repos in: each deploying repo once. |
| `script_name` | What the owner reads the merge and deploy script called ("ship finished but..."). |
| `texts` | The words for the project's own holds and resources (below). |
| `known_flakes` | The known flakes, matched by the failure engine (below). |
| `refusal_prefixes` | A merge's reason line: the last stderr line starting with one of these, else the last stderr line, else the last stdout line. |
| `run_hold_pattern` | A regex over a failed run's failure text. A match is a hold, not a failure: the run refused before it touched anything. Or null. |
| `deploy_workflow` | The workflow a deploy dispatches. A deploy gone unseen is checked against its runs. Or null. |
| `push_workflows` | Repo to the workflow a push to main starts. A merge there waits for the run its last merge started; red push runs are watched. |
| `watched_dispatch_workflows` | The owner's dispatches of these are watched for failures in deploying repos. |
| `rerun_workflows` | Repo to the only workflow a first unknown failure may be rerun in. Never one that acts on production. |
| `coordinator_repo` | The repo whose push runs are the cross-repo harness, or null. |
| `coordinator_test_dir` | That repo's directory in a runner's paths, for making a test path relative, or null. |
| `summary_line` | A regex for a log line that restates failed tests already listed, or null. |
| `override_repos` | Deploying repos whose hold the owner may override on the Maestro page. |
| `resumable_repos` | Deploying repos whose deploy resumes an unfinished Deployment record of the same SHA. |
| `pin_key` | The field `train pin` reports the pin's resource under. |
| `retryable_pin_problems` | Pin problems a later pin can clear by itself. |
| `repo_roots` | Repo to its main checkout, where the PR-create hook finds a PR's worktree, for a Claude Code, Codex or agy worker's PR alike. When the project file lists `repos`, `repos`, `github_owner` and these must agree with it, or nothing merges, pins or deploys ([configuration](../release/docs/configuration.md#the-projects-repos)). |
| `supports_release_run_id` | Optional. Set to `true` to accept a known release CI run ID on a deploy retry. |
| `running_code` | Optional. `true`: ask `running-code` (below) after each deploy. Left out or `false`, it's never asked. |

Checked beyond the schema: `deploy_order` lists each deploying repo once; `override_repos` and
`resumable_repos` name deploying repos; `push_workflows`, `rerun_workflows`, `repo_roots`,
`coordinator_repo` and a flake's `repo` name known repos; every regex compiles; flake names are
unique; `texts` has exactly the names below.

**`texts`.** A template may use only its own fields, by name: `{wave}`, never `{wave.x}`,
`{wave!r}` or `{wave:>3}`.

| Name | Fields | Where the owner reads it |
|---|---|---|
| `override-not-owner` | page | `train override` refused for someone else |
| `override-nothing` | wave | an override of a wave with nothing to override |
| `override-way` | window, page | how to get past a hold |
| `override-recorded`, `deploy-now-recorded` | wave, pin | the Maestro page, after the owner's tap (the owner API's answer) |
| `offer-nothing`, `offer-started`, `offer-not-held` | | why the Maestro page offers no override (the owner API's `override_reason`) |
| `override-warning`, `override-reason`, `override-label`, `override-confirm` (wave, pin) | | nowhere now: the retired release page's override form |
| `overridden` | reason | nowhere now: the retired release page, once an override was recorded |
| `held-window` | window | nowhere now: the retired release page, for a hold with a window |
| `deploy-now-caveat` | | nowhere now: the retired release page said Deploy now alone won't pass the hold |
| `cleanup-kind`, `cleanup-subject` (rule), `cleanup-attention` (rule, why) | | an attention row for a resource left open |
| `stop-wait` | seconds | the controller's log, while a stop waits for the pin |
| `dry-run-pin`, `pin-dry-run` (wave) | | the dry run's pin |
| `process-kinds` | | what `ps` may fail to read, in an attention row |

**`known_flakes`.** Each row: `name`, `symptom` (an issue title's words) and `pattern` (a regex
over a run's failure text), and optionally `test` (a regex over the failing test's id),
`also` (a second regex the test's own failure text must match), `min_count` (default 1),
`repo` (where its issue goes) and `search` (the open-issue search term). The engine that reads
logs and matches them is the controller's.

### `prepare`

Before a merge, pin or deploy: anything the project's scripts need first, such as bringing a
checkout to main, and why the step must wait.

Request: `step` (`merge`, `pin` or `deploy`), `requested` (the owner's requested deploy), and
`results`, the result of each step this prepare has had run so far, in order.

Reply: `next`, one of:

- `{"kind": "run", "step": step}`: run this step, then ask again with its result appended to
  `results`.
- `{"kind": "done", "held": text or null, "commands": [argv...], "checkout": object or null}`:
  finished. `held` is why the step must wait. `commands` and `checkout` are shown in `train`'s
  output.

The hook replays from the start each time, with the results so far: a stateless way to say "do
this, then depending on how it went, that". At most 16 steps. A step with no timeout gets 600
seconds.

```json
{"contract_version": 1, "next": {"kind": "run", "step": {"argv": ["git", "-C", "/src/deploy", "fetch", "origin"], "timeout": 120}}}
```

### `merge`

Request: `item` (`<repo>#<number>`), `head` (the PR head the controller's facts read, which GitHub still reads; the
owner's approval is of the PR and carries across a push), `worktree`, `preview`.

Reply: `step`, the script that merges this PR at exactly this head, with a merge commit, never a squash or a
rebase: a chain of dependent PRs is merged through its top PR alone, and the rest land because their commits do
(#1482). `dry_run` asks for its rehearsal. A real merge's step must have a timeout. With `preview` (the controller's dry run)
only its `argv` is shown, so it may be short.

What GitHub says afterwards decides whether the merge happened, not the exit code.

### `pin`

Request: `wave`, `rows` (`[{"repo", "sha"}]`; a sha may be null when main couldn't be read),
`preview`, and, optionally, `checked` (#981): the repos whose pinned tree, read from GitHub, is the tree the
project's `pre_merge` command passed for the repo's last merge. Their tests already ran on that exact tree, so a
hook may answer them with no step. It's sent only when there are some.

Reply:

- `fields`: `{repo: object}`, what each row starts with before anything runs (every row, on a
  real pin).
- `plan`: null when nothing needs checking. With `preview`, `{"commands": [argv...]}`. Otherwise:

```json
{"resource": "lease-123", "open": {"argv": [...], "label": "lease take", "timeout": 60},
 "steps": [{"argv": [...], "repo": "app", "label": "app", "timeout": 1200}],
 "cleanup": {"argv": [...], "label": "lease give back", "timeout": 60},
 "left_open": "the lease lease-123 may still be held ({why})",
 "commands": [["ship", "lease", "lease-123"], ["ship", "check", "app", "abc1234"], ["ship", "release", "lease-123"]]}
```

The controller journals `resource` before anything could open it, runs `open`, then each step,
then `cleanup` whatever happened. A step's pid is journaled before it may run. `left_open`
(with `{why}`) is what the owner reads when the cleanup fails. Each step names a pinned repo at
most once.

### `pin-result`

After the plan ran. Request: `wave`; `rows`, each row with the fields `pin` gave it; `outcomes`,
`{repo: outcome}` for each planned step: `{"dry_run": true}`, `{"opened": false, "why"}` when
the open failed, or a result; `now`; and `deploy_minutes`, each repo's last recorded deploy
time (last-5 median in minutes, or null).

Reply: `rows` (`{repo: fields to set}`), `problems` (lines; any problem means the pin is not
clean and won't deploy), `lines` (`{repo: [lines]}` for the pin's prompt), and `warning`
(text or null). When the reply has a problem, the controller keeps the tail of each step that
exited non-zero (its stderr and stdout) under `logs/` in the state folder and adds a problem line
naming the file, so the owner's item can point at it after the cleanup. Name the failing tests in
your own problem: the controller can't read your checks' output.

### `pin-cleanup`

A restart, a crash or a stop found a pin's resource still open; only its journaled name is
left. Request: `resource`. Reply: `step`, with `label` and `timeout`, that closes it.

### `holds`

Request: `repos` (every repo the controller is about to deploy or simulate), `now`,
`deploy_minutes`, `override` (`{"reason"}`, the owner's override for this pin, or null),
`requested`, and `simulate` (the controller's dry run).

Reply: `holds`, `{repo: null or hold}` for every repo asked, where a hold is:

```json
{"window": {"until": "2026-11-08T15:45:00Z", "start": "2026-11-08T14:00:00Z", "labels": ["the evening batch"]},
 "during": null, "reason": "feed waits for the evening batch until 15:45 UTC", "label": "the evening batch", "note": null}
```

A repo with a `window` waits until `until`. `during` is the override reason to pass to the
deploy, when the project's script can carry it: then no window holds. `note` is shown in the
dry run.

### `deploy`

Request: `repo`, `sha`, `worktrees` (the members' worktrees; none for a requested deploy),
`requested`, `during` (from `holds`), `preview`, and optionally `release_run_id` (a positive integer).

The controller sends `release_run_id` only if the hook declares `supports_release_run_id: true`
and a running or successful release CI run lost its watch. The same retry keeps the ID across
interrupted launches and holds for that repo and pinned SHA. Before watching or reusing the
run, the hook verifies that it is a release gate on main for this repo and pinned SHA.
Ordinary launches and retries of failed known flakes omit the field.

Reply: `step` (a real deploy's needs `cwd`: the launcher starts it there, detached), `rehearsal`
(whether `dry_run` may run it as its own rehearsal, or only show it), and `notice` (text for
the owner, or null).

A deploy runs detached and supervised, with no timeout of the controller's: the project's
script bounds its own waits.

### `progress`

Request: `lines`, the non-empty lines at the end of a running deploy's log (its last 64 KiB),
and `log_path`, the log's absolute path. A hook that needs only the recent lines reads `lines`;
one that needs the whole log reads the file at `log_path`, which the deploy is still writing.
Reply: `found`, `{"release_run"?: id, "deploy_run"?: id, "request"?: id}`: the last of each
the log names, with only what it names. The supervisor records the run ids as they appear,
which a restart needs, and keeps the ones it recorded when a later reply names none. It asks
on every supervision pass, so the request and the reply stay this small whatever the log's
length.

A `progress` that fails (it times out, exits non-zero or breaks the contract) records nothing.
A deploy that exits still settles from its exit status. One that ends with no exit status holds
until `progress` answers. After 5 minutes of failures on one deploy, an attention row
(`deploy-progress`) tells the owner. It resolves when `progress` answers again or the deploy is
settled.

### `verdict`

A deploy exited non-zero. Request: `repo`, `sha`, `exit_code`, `log` (its last 256 KiB), `now`.

Reply: `verdict`, one of:

| Kind | Fields | What the controller does |
|---|---|---|
| `hold` | reason, wait_until?, window?, run_url? | the script's own "not now": hold, and try again then |
| `stop` | reason, run_url? | the script's own refusal: the wave fails |
| `lost` | run_id, run_url? | its watch of a run dropped: settle it with `recover` |
| `failed` | reason, run_url?, run? | anything else |

For `lost` and `failed`, the controller first reads production. If it holds the sha, the
deploy finished after all, or a deploy still running there holds. Otherwise it follows a
`lost` run, and for `failed`:

- with `run: {"id", "retryable": true}` (a gate that acts on nothing, like release CI), a run
  still going or green is a dropped watch (retried), a known flake is retried once, a failure
  matching `run_hold_pattern` holds, and anything else stops;
- with `run: {"id", "retryable": false}` (a run that acts on production), it is never
  retried: a `run_hold_pattern` match holds, anything else stops;
- with no run, it stops with `reason`.

### `recover`

A run whose end nobody saw. The controller reads GitHub and sends what it found. The hook
decides.

Request, always: `mode`, `repo`, `sha`, `wait`, `now`, `run` (the run's `status`,
`conclusion`, `updated_at` and `run_attempt`, or null when it couldn't be read).

- `mode: "lost"`: a deploy's watch of `run_id` dropped. Also `production` (`prod_sha`,
  `deploying`, `deploying_sha`, and `holds`: whether production holds the sha, or null) and
  `record` (the newest Deployment record for the sha: `id`, `state`, `created`, or null).
- `mode: "unseen"`: a supervised deploy ended unseen with only its gating run, `release_run_id`,
  known. Also `deploy_id`, `launched`, `workflow_runs` (the `deploy_workflow` runs created since
  the launch: `id`, `display_title`, `created_at`; null when they couldn't be listed), `log` and
  `log_updated`.

Reply: `verdict`, one of `hold` (reason, wait_until?), `finished` (sha, how), `retry` (reason),
`stop`, `failed` (as for `verdict`), and:

| Kind | Fields | Mode | What the controller does |
|---|---|---|---|
| `wait` | run_id, seconds | lost, only when `wait` is true | polls the run until it completes or the seconds pass, then asks again with `wait` false |
| `lost` | run_id | unseen | follows that deploy run as a lost run |
| `ambiguous` | why | unseen | holds the repo until the owner confirms nothing started (`train confirm-deploy RUN`) |
| `redeploy` | why | unseen | nothing was dispatched: the repo deploys again |

A `lost` mode can't come to `lost`, `ambiguous` or `redeploy`. An `unseen` mode can't come to
`finished`, `retry` or `wait`. Both are refused.

### `classify`

Request: `run_repo` (the red run's repo) and `tests`, each failing test's `test`, `name`,
`file`, `kind`, `rootdir` and `job`, all at once. Reply: `tests`, one `{"owner": repo or null,
"prefix": text}` a test: the repo its flaky issue goes to (null when that can't be told, and the
owner hears instead), and how the issue's title starts ("Flaky").

### `deploy-times`

Request: `now`, `production` (the facts' production entry per repo) and `recorded` (each repo's
last recorded deploy-time event). Reply: `deploy_time`, `{repo: section}`, the facts'
deploy-time section: how long deploys take, whether they creep, and any issue to file. This is
the one command a hook answers by reading GitHub itself.

### `running-code`

Asked only of a hook whose config sets `running_code`. A project whose deploy restarts long-lived
processes (Maestro's restarts its page servers, forwarders and release controllers on every deploy)
says here what each one runs, so the controller can tell the owner of any still on old code.
Request: `repo`, `sha` (the full SHA the repo's last deploy put live) and `now`. Reply: `processes`,
one entry each:

| Field | Meaning |
|---|---|
| `name` | What the owner reads it called ("maestro's Maestro page server"). It keys the process's attention row. |
| `alive` | Whether it runs now, as the process the hook read the state of; null when that can't be told (its service manager couldn't be asked). Only false is down: a null one past its time is behind, its code unknown. |
| `pid` | Its pid, or null. |
| `running` | The full commit it started on, or null when it can't be told. |
| `ahead` | Whether `running` is past `sha` (the checkout moved on without a deploy). It counts as current. |
| `updates_itself` | Whether it restarts itself once told (a release controller), rather than being restarted by the deploy. |
| `update` | For one that updates itself: the update it was told of, `{"asked", "busy" (what it waits on, or null when quiet), "since" (when that began, or null)}`, or null when it wasn't told. |
| `halted` | Whether it's halted. A halt has its own notice, so the controller only reports it. |
| `why` | A line on why it isn't plainly current, or null. |
| `by_hand` | The command that restarts it by hand. |

The controller (`running.judge`) counts a process current when it is alive and runs `sha` exactly, or
is `ahead`. Anything else is behind or down, an urgent attention row (`old-code`) for the owner, once
the process has had its time: 2 minutes after the deploy for one the deploy restarts; for one that
updates itself, until its busy work is done (at most 12 hours after it was told), 15 minutes once it
is quiet, and 15 minutes after the deploy when it isn't running. One behind that wasn't told is a
problem at once. The deployed notice says what runs the new code. A reply the controller refuses is
an attention row too, and the deploy still counts.

## Versioning

`contract_version` is one integer. Any change a hook or a controller of the other version
can't handle bumps it: a field added, removed, renamed or retyped, a new command, or a new
meaning. Both sides check it on every reply, so a mismatch refuses the step and says so,
before anything acts. The schema file carries the same number.

One exception: an optional config field that turns on an optional command (`running_code` and
`running-code`). A hook that leaves the field out works with a controller of either kind, and is
never asked the command. A hook that sets it needs a controller that knows the field, since an
older one refuses its config: Maestro's hook ships with the controller code it runs, and a running
controller asks for config only once, when it starts.

The same rollout order applies to `supports_release_run_id`. Upgrade the controller before
the hook advertises support. A hook that omits the flag or sets it to false receives the
original deploy request. Restart the controller to pick up the new config.

Another: a request field a hook may ignore (`progress`'s `log_path`, #682). A hook that reads only
`lines` works as before. One that reads `log_path` needs a controller that sends it. `pin`'s `checked` (#981) is
the same: a hook that ignores it runs its checks as before.

## The `pre_merge` command

Not a hook command: `project.json`'s `pre_merge` names, per repo, an argv the controller runs before it merges each
approved PR ([configuration](../release/docs/configuration.md#the-project)). It runs in a scratch worktree of the
repo's `repo_roots` checkout, holding main with the PR merged in, and exit 0 is a pass. On timeout or graceful
controller stop, the check's process group gets SIGTERM. Live group members have up to 60 s to finish before SIGKILL,
even if the check leader has already exited. Ordinary completion ends the group immediately. A command that starts
children in other groups must stop them on SIGTERM, as maestro's `project/pin-tests` does. The next start after a crash
attempts to stop a surviving journaled check. The check's output goes to temporary files so inherited output
descriptors cannot stall the train. The owner's and worker's alerts lead with the failure summary and link to the full log.

End stderr with a single refusal naming the failing tier and first error (#988). For commands without structured
failure details, the controller uses the last line of stderr, falling back to stdout when stderr is empty. It names
tests only from the final unittest or pytest failure summary or a pytest node ID in the refusal. If pytest writes
its summary to stdout, identify pytest in the final stderr refusal, for example `refusing: merge checks failed in
tier integration: pytest exited 1`. This lets the controller use the complete final pytest summary on stdout.
Diagnostics from earlier tiers and passing tests stay in the log.

Exit 75 (`EX_TEMPFAIL`) means "couldn't check, run this head again later": the command never got to the tests, for
example because a fetch failed. The PR isn't held or marked failed, and its worker isn't told. The controller checks
the same head again on a later pass, and tells the owner, with the last line of stderr, once three checks of that head
in a row have exited 75. Use it only when no test ran: any other nonzero exit is a failure, and holds the head until a
push.

### Optional terminal result

A failing command can end stdout with one line prefixed by `MAESTRO_PREMERGE_RESULT ` followed by a JSON
object with integer `version` 1. Keep the human refusal on stderr for older controllers. The optional `failure`
and `retry` fields can appear together or separately in the same record.

```text
MAESTRO_PREMERGE_RESULT {"version":1,"failure":{"tier":"driver","error":"local-dev/upc/gtin14_backfill.py:47: subprocess.run(...) is missing encoding and errors","tests":[]},"retry":{"classification":"deterministic","reason":"encoding"}}
```

For `failure`, send the final failing `tier` and its first `error` as nonempty strings. Include the file path and
line number in `error` when known. Escape quotes and newlines as JSON. The optional `tests` array contains only
confirmed failing test IDs from that tier, each a nonempty string. Omit it or send `[]` when none are known.
The controller uses this summary and only these IDs for the owner and worker, with a link to its full log.
It keeps up to ten distinct names of up to 200 characters each and a single-line summary of up to 300 characters.
Missing or invalid failure details and unknown versions fall back to the human summary above.

#### Optional retry classification

When a PR checked on its own fails, the train normally runs the command once more on the same scratch commit. A group
of PRs gets no retry: it's split instead, so the classification changes nothing for it. When a static check
conclusively found a lint rule violation or an encoding error, the command can report it even without structured
failure details.

```text
MAESTRO_PREMERGE_RESULT {"version":1,"retry":{"classification":"deterministic","reason":"encoding"}}
```

Use integer version 1 and reason `encoding` or `lint`. Reserve the prefix for the command itself and keep
the JSON on one line. Omit the classification for uncertain results, including tool failures and flaky tests.
Missing, malformed or unknown classifications leave that retry enabled. Where there would be a retry, on a normal
failure exit with this record and an unchanged scratch commit, the train records the skipped retry and reason in the failed check's
`why`. A new PR head is checked normally. Success, exit 75,
timeouts and interruptions keep their usual handling.

## A project that only merges

A project whose repos all have `deploys: false` needs no hook of its own: `release/bin/merge-only-hook` is one, set up
by the project file's `repos` ([configuration](../release/docs/configuration.md#a-project-that-only-merges)). The controller asks
such a project's hook only `config`, `prepare` (step `merge`), `merge`, `classify` and `deploy-times`. This hook
refuses the rest.

## Testing a hook

Validate each reply against `hook_schema.json` (any JSON Schema validator reads its subset, or
use `release/train_lib/schema.py`). `release/tests/fake_hook/hook` implements every command for
a made-up project. Maestro's own tests run against it. Test your
project's own behaviour in its hook's repo.
