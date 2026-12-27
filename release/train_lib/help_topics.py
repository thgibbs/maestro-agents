"""Plain-word guides for common release-train situations (`train help [topic]`).

Pure module: no project load, no controller socket, no GitHub calls.
"""

import argparse
import sys

TOPICS = (
    (
        "approved-moved",
        "Approved PR conflicted, was rebased, or got a new push",
        """Approved PR whose head moved (conflict rebase or new push)

The rule:
  Owner approval is of the PR, not a single commit SHA. Once approved on the
  Maestro page, the approval intentionally carries across later pushes and
  conflict rebases. The ledger's `ready` record keeps the original approved
  head, and the page does not offer Approve again because the PR is already
  approved.

What the train does next:
  Once GitHub reads the PR as MERGEABLE (and no earlier wave is failed or
  holding the train), the controller merges the live head GitHub reads now,
  not the older SHA shown on the `ready` event.

What to do:
  - Worker: merge origin/main, resolve conflicts, run the required checks,
    and push. Do not try to clear `ready` or re-request approval.
  - Trakker: check `train board` (and its footer) or `train facts` to see
    whether an earlier wave is failed or deploying. Run `train refresh` if
    you want the controller to read GitHub immediately instead of waiting
    for the next poll.
  - Owner: nothing to re-approve.
""",
    ),
    (
        "skipped",
        "PR left out of a wave or skipped during merge",
        """PR left out of a wave or skipped during merge

The rule:
  A skip leaves the PR `ready` and approved (unlike `blocked`). Common causes:
  - conflicts with main (or conflicts in a scratch batch);
  - head moved while facts or pre-merge checks were running;
  - pre-merge check failed at the current head;
  - PR targets a non-main base branch;
  - its branch contains another open PR that isn't approved or can't merge, or
    it's in a chain whose top PR can't merge (a chain lands whole or not at
    all, through its top PR);
  - GitHub could not read the PR (transient outage).

What the train does next:
  - Transient skips (head moved mid-check, unread PR, batch conflict) retry
    automatically on the controller's merge-retry backoff.
  - Conflict skips stay approved and join the next wave as soon as a push
    makes the PR MERGEABLE.
  - Pre-merge check failures stay excluded at that exact head until a new
    commit is pushed.
  - Wrong-base PRs stay excluded until retargeted to main.

What to do:
  - Worker: for a conflict or pre-merge failure, fix and push; for a wrong
    base, retarget the PR to main. No re-approval is needed.
  - Trakker: no manual intervention for transient skips; follow up with the
    worker only if a conflict, check failure, or wrong base sits unresolved.
""",
    ),
    (
        "blocked",
        "Merge or deploy blocked an item",
        """Item moved to `blocked`

The rule:
  The controller marks an item `blocked` when a merge or deploy refuses it
  for a non-transient reason (for example, a missing worktree, a non-5xx
  merge refusal, or a failed deploy). A blocked item is no longer `ready`.

What the train does next:
  Nothing retries a `blocked` item automatically.

What to do:
  - First, confirm the PR's state on GitHub (and check the block note on
    `train board` or `train events`) before changing a merge block:
  - Merge block (confirmed still open on GitHub):
    - Worker: fix the cause, push if needed, and note `pr-open` via
      `train note` once it is ready for review/approval again.
    - Owner: approve the PR again on the Maestro page after it returns to
      `pr-open`.
  - Ambiguous merge block (PR state could not be read; may have merged):
    - Do NOT note `pr-open` while the outcome is unknown. Keep the block
      and worktree until GitHub can confirm the PR's state.
    - Once GitHub confirms it is open, follow the confirmed-open path
      above; if it actually landed on main, let reconciliation record the
      merge and follow `train help failed` / `train help stranded` for
      deploy recovery.
  - Deploy block (PR was already merged before the deploy failed):
    - The PR stays merged on main and cannot be reopened or re-approved.
      Do NOT note `pr-open` on it.
    - Worker: keep your worktree until `deployed` arrives; investigate or
      fix the deploy failure if assigned.
    - Trakker / Owner: follow `train help failed` (and `train help stranded`
      if the failed wave is abandoned) to deploy the merged work.
""",
    ),
    (
        "held",
        "Wave held by a window, unclean pin, or `after` dependency",
        """Wave held before deploy

The rule:
  An active wave can hold without failing when:
  - a join window is open so approved PRs in the same repo can batch in;
  - a project deploy/quiet window is active;
  - the wave's pin is unclean (a check or publish-consent gate failed);
  - an item declares `--after` on a dependency that has not deployed yet.

What the train does next:
  - Join and quiet windows release automatically when `wait_until` passes
    (or when every waiting PR joins/clears).
  - Unclean pins recheck automatically on the recheck timer, when main
    moves, or when the owner consents/retries.
  - `--after` items move into a wave once their dependency deploys.

What to do:
  - Owner: use Deploy now (for a join window), Override (for a quiet
    window), Retry pin, or publish consent on the Maestro page if you want
    to act early.
  - Worker / Trakker: wait out normal windows; for an unclean pin, check
    the current `pin` event in `train events` or the controller's pin
    attention message on the Maestro page for the actual failure reason,
    then fix that problem before retrying.
""",
    ),
    (
        "failed",
        "Active wave's deploy failed and halted the train",
        """Active wave's deploy failed

The rule:
  When a wave's deploy fails, the active wave enters `status: failed` and
  holds the entire release train. Already-approved PRs (including PRs whose
  heads moved after approval) stay `ready` and wait behind the failed wave.

What the train does next:
  The controller stays idle and will not propose or merge any new wave
  until the failed wave is cleared.

What to do:
  - Trakker: inspect the failure first, then check whether `train rerun`
    applies:
    - Inspection and `--run` ID (depends on whether an Actions run exists):
      - With an Actions run URL/id: inspect with `train why REPO RUN` and
        rerun with `--run RUN`.
      - Without an Actions run (ordinary local deploy hook, live-checkout
        update, or an Actions deploy that failed before a run was created /
        has no run URL): `train why` does not accept `event:N`; inspect the
        failed deploy event (`event:N`) in `train events` and any deploy
        log path in the failure notice, and rerun with `--run event:N`.
    - Rerun limits (depends on deploy type):
      - GitHub Actions deploys: subject to the owner's rerun limit (when
        there is no run URL, only the first rerun via `--run event:N` is
        allowed automatically because `train why` has no run to judge a
        second rerun).
      - Local deploys (ordinary local deploy hook or live-checkout update):
        unlimited reruns via `--run event:N`.
    - SHA rules (`train rerun --wave N --repo REPO --sha SHA --run RUN`):
      - Ordinary service-repo deploy (Actions or local): only redeploys the
        exact commit SHA that failed and refuses if main has already
        advanced. Use it for flakes or external/infra issues while main is
        still at the failed pin.
      - Live-checkout update: accepts the failed pin as long as it is still
        on `origin/main` (even if later commits pushed) and the checkout can
        fast-forward to it.
    - Multi-repo waves: `train rerun` redeploys only the failed repo.
      Before clearing the wave, compare every repo in the wave's `pin`
      event (`train events`) against the repos that recorded a `finished`
      deploy — not just `Not started`, which omits earlier repos skipped
      for a quiet window — and check the rerun result's list of repos left
      out so no repo is left behind.
    - If a fix has advanced main on an ordinary service repo (so rerun
      refuses), ask the owner to Abandon the failed wave and deploy the
      updated main (see `train help stranded`).
  - Owner: if it cannot be rerun (or a fix has advanced main on an ordinary
    service repo), click Abandon on the Maestro page to clear the failed
    wave. Then deploy every still-undeployed repo from the failed pin: use
    `Deploy merged work` on the stranded banner when offered, use
    `Request deploy` for each remaining undeployed service repo not covered
    by the stranded banner (including quiet-window-held or `Not started`
    repos from a multi-repo wave), or approve the next PR so it rides along.
  - Worker: fix the underlying failure if it belongs to your PR; otherwise
    wait for the failed wave to clear.
""",
    ),
    (
        "stranded",
        "Merged PRs left undeployed after a failed or abandoned wave",
        """Stranded (merged, not yet deployed) commits

The rule:
  If a wave fails or is abandoned after merging PRs to main, those commits
  sit on main ahead of production. The Maestro page's train strip lists
  them as stranded.

What the train does next:
  Stranded commits do not deploy on their own while the train is idle;
  they ride along with the next wave in that repo, or ship in a
  deploy-only wave when requested.

What to do:
  - Owner: compare every repo in the failed wave's `pin` event (`train events`)
    against the repos that finished deploying (including any earlier repo
    held by a quiet window, not just `Not started`). Click `Deploy merged work`
    on the Maestro page's stranded banner when offered (to run a deploy-only
    wave), use `Request deploy` for each still-undeployed service repo not
    covered by the stranded banner (for example, commits with no tracked PR
    or quiet-window-held / `Not started` repos from a multi-repo wave), or
    approve the next PR in that repo so both ship together.
  - Worker / Trakker: keep worktrees until `deployed` arrives (for repos
    that deploy).
""",
    ),
    (
        "waiting",
        "Approved PR looks idle after a push",
        """Approved PR looks idle after a push

The rule:
  - Recognized hooked pushes: a normal `git push` from a tracked worktree
    inside a hooked agent session reports the new head to the controller
    and requests a GitHub refresh automatically, subject to the
    controller's refresh floor (at most once a minute).
  - Unobserved pushes and non-push actions: a push made outside a hooked
    session (or from another host), and non-push commands like
    `maestro review finish --head`, do not talk to the controller. When no
    wave is active and no merge-retry timer is pending, the controller only
    re-reads GitHub on its poll interval (`--poll`, 10 minutes by default)
    or when woken by a train event.

What the train does next:
  On the hooked refresh (once past the refresh floor), the next poll, or a
  manual refresh, the controller reads the new head from GitHub, places the
  PR into a wave, and merges it.

What to do:
  - Trakker: check `train board` for any failed/active wave footer or row
    exclusion. Run `train refresh` (or click Refresh on the Maestro page)
    if a push was unobserved or a hooked refresh was delayed.
  - Worker: after a normal hooked push, wait briefly for the refresh; no
    extra `train note` is needed unless you are updating an ETA or clearing
    a merge `blocked` state.
""",
    ),
)

TOPIC_MAP = {name: (summary, body) for name, summary, body in TOPICS}
TOPIC_NAMES = tuple(name for name, _summary, _body in TOPICS)


def render_topic_list():
    width = max(len(name) for name in TOPIC_NAMES)
    lines = ["Release train help topics:", ""]
    for name, summary, _body in TOPICS:
        lines.append(f"  {name.ljust(width)}  {summary}")
    lines.append("")
    lines.append("Usage: train help <topic>")
    return "\n".join(lines) + "\n"


def render_topic(topic):
    key = (topic or "").strip().lower()
    entry = TOPIC_MAP.get(key)
    if entry is None:
        return None
    _summary, body = entry
    return f"[{key}]\n{body.strip()}\n"


def main(argv):
    parser = argparse.ArgumentParser(
        prog="train help",
        description="Explain common release-train situations and what happens next.",
    )
    parser.add_argument("topic", nargs="?", help="topic name (omit to list topics)")
    args = parser.parse_args(argv)
    if not args.topic:
        sys.stdout.write(render_topic_list())
        return 0
    text = render_topic(args.topic)
    if text is None:
        print(
            f"train help: unknown topic {args.topic!r}. Available topics: {', '.join(TOPIC_NAMES)}",
            file=sys.stderr,
        )
        return 2
    sys.stdout.write(text)
    return 0
