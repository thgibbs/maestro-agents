"""Wave planning: which approved items merge together, and in what order."""

from .common import MERGE_ONLY_REPOS, REPOS, moved
from .ledger import PR_ITEM, is_pr_item

# How a PR that conflicts with main is left out, here and by a merge (merge.RETRIED_SKIPS).
CONFLICT_SKIP = "conflicts with main"
# Why a PR whose pre-merge check failed at its head is left out (#981), in waves and in the merge.
CHECK_FAILED_SKIP = "its pre-merge check failed at"
# Why a PR whose chain GitHub didn't show in full is neither joined nor merged (#1482).
CHAIN_UNREAD = "GitHub's open PRs could not all be read, so its chain isn't known"


# ---------------------------------------------------------------------------
# Wave planning (pure; shared by `facts` and `propose --note`)


def repo_of(item):
    """The short repo of a <repo>#<n> item, or None for a bare name."""
    match = PR_ITEM.fullmatch(item)
    return match.group(1) if match else None


def item_sort_key(item):
    match = PR_ITEM.fullmatch(item)
    if not match:
        return (len(REPOS), 0, item)
    repo = match.group(1)
    return (REPOS.index(repo) if repo in REPOS else len(REPOS), int(match.group(2)), item)


def repo_sort_key(repo):
    return REPOS.index(repo) if repo in REPOS else len(REPOS)


def lands_in(rows):
    """{PR into main: every open PR its merge would land}, from a facts file's items (facts.read_chains)."""
    lands = {row["item"]: row.get("lands") or row.get("below") for row in rows or []}
    return {key: landed for key, landed in lands.items() if landed}


def held_text(hold):
    """Why a held PR (ledger.merge_holds, #505) is in no wave and doesn't merge."""
    return f"held by {'the owner' if hold.get('by') == 'owner' else 'Trakker'}: {hold['reason']}"


def spread_holds(holds, lands):
    """holds (ledger.merge_holds, #505), and each one on the PRs whose merge would land the held one too (lands_in)."""
    return {**{key: {**holds[held], "reason": f"{holds[held]['reason']} (on {held}, which it would land too)"}
               for key, landed in lands.items() for held in landed if held in holds}, **holds}


def dep_satisfied(key, github):
    """A dep is done only when GitHub verifies it: deployed, or merged for a merge-only repo
    (it never deploys). The ledger state alone never counts, so a bare-name
    dep, an unknown one or one GitHub could not read stays unsatisfied."""
    status = github.get(key)
    return status == "deployed" or (repo_of(key) in MERGE_ONLY_REPOS and status == "merged")


def find_cycle(start, graph):
    """A dependency path from start back to itself within graph, or None."""
    stack = [(start, [start])]
    seen = set()
    while stack:
        node, path = stack.pop()
        for dep in graph.get(node, ()):
            if dep == start:
                return path + [start]
            if dep in graph and dep not in seen:
                seen.add(dep)
                stack.append((dep, path + [dep]))
    return None


# ---------------------------------------------------------------------------
# Chains (#1482): PRs into main whose branches contain each other. below maps a PR to every open PR into main whose
# head its own branch holds, so merging it lands them all in one step. A chain is approved PRs in one wave linked that
# way. Only its top PR, which no other approved one contains, is handed to the merge.


def chain_tops(members, below):
    """The members to merge, in merge order: each one no other member contains. In a repo a chain's top goes before the
    PRs on their own, so none of them leaves the chain in conflict with main."""
    inside = chain_lowers(members, below)
    present = set(members)
    return sorted((key for key in members if key not in inside),
                  key=lambda key: (repo_sort_key(repo_of(key)), not present & set(below.get(key, ())), item_sort_key(key)))


def chain_lowers(members, below):
    """The members another member contains: they land with it."""
    present = set(members)
    return {lower for key in members for lower in below.get(key, ()) if lower in present}


def split_chains(kept, planned, below):
    """{key: the PR it can't merge without} for each of kept whose chain in planned isn't whole in it: one that contains
    a planned PR left out, or that only left-out PRs contain. A chain merges whole or not at all."""
    kept, dropped = list(kept), {}
    while True:
        present = set(kept)
        missing = {}
        for key in kept:
            lower = next((dep for dep in below.get(key, ()) if dep in planned and dep not in present), None)
            tops = [top for top in planned if key in below.get(top, ())]
            if lower or (tops and not present & set(tops)):
                missing[key] = lower or tops[-1]
        if not missing:
            return dropped
        dropped.update(missing)
        kept = [key for key in kept if key not in missing]


def approved_above(items, aliases, github, below, holds=()):
    """{PR: the approved PRs that contain it and would ship with it now}. One the train blocked counts: it was
    approved, and its merge failed. A worker's own block doesn't. One that waits for a dependency's deploy, or contains one that does, ships later by its own note.
    Nor does one a hold of Trakker's stops (#505, spread_holds): the PRs below it go on without it."""
    def waits(key):
        return any(not dep_satisfied(aliases.get(dep, dep), github) for dep in (items.get(key) or {}).get("after") or [])

    above = {}
    for top, lowers in below.items():
        record = items.get(top) or {}
        if (top not in holds and (record.get("state") == "ready" or record.get("train_blocked"))
                and github.get(top) == "open"
                and not any(waits(key) for key in (top, *lowers))):
            for lower in lowers:
                above.setdefault(lower, []).append(top)
    return above


def hold_broken_chains(items, candidates, excluded, below, above, conflicted):
    """Move the candidates whose chain can't merge whole from candidates to excluded, each with the PR it waits for. One
    above a PR that isn't ready waits for it. One below an approved PR that can't merge waits for that, unless another
    approved one that contains it can. An unapproved PR above holds nothing. conflicted maps a candidate that conflicts
    with main on its own to that reason: it still lands inside a chain whose top doesn't conflict."""
    waiting = set()  # held by an earlier PR that isn't ready
    held = {}        # held by an approved PR above it: item -> that PR

    def leave(key, reason):
        excluded[key] = reason
        del candidates[key]

    changed = True
    while changed:
        changed = False
        # The tops first, so a hold names the PR that caused it.
        for key in sorted(candidates, key=lambda key: (-len(below.get(key, ())), item_sort_key(key))):
            tops = above.get(key, ())
            missing = [dep for dep in below.get(key, ())
                       if dep not in candidates and (items.get(dep) or {}).get("state") not in ("merged", "deployed")]
            stuck = [top for top in tops if top not in waiting]
            if tops and stuck and not any(top in candidates for top in tops):
                top = held.get(stuck[0], stuck[0])
                held[key] = top
                leave(key, f"in a chain with {top}, which can't merge now "
                           f"({excluded.get(top) or 'it is ' + str(items[top].get('state'))}): they merge together")
            elif missing:
                dep = next((dep for dep in missing if dep not in waiting), missing[0])
                waiting.add(key)
                state = (items.get(dep) or {}).get("state")
                why = excluded.get(dep) or ("not approved yet" if state in (None, "building", "pr-open") else state)
                leave(key, f"waits on {dep}, an earlier PR in its chain ({why})")
            elif key in conflicted and not any(top in candidates for top in tops):
                leave(key, conflicted[key])
            else:
                continue
            changed = True


def plan_waves(items, aliases, github=None, bases=None, heads=None, mergeable=None, failed=None, below=None,
               holds=None, lands=None, behind=None):
    """Group ready items into waves. Returns (waves, excluded).

    A PR of a repo that moved off the train (common.moved) is in neither.
    A candidate is a ready PR that GitHub reads as open, that targets main, whose
    ready note approved a head and whose head GitHub reads, and that doesn't
    conflict with main. The approval is of the PR: a push since the ready note
    doesn't exclude it, and the merge takes the head GitHub reads now. A
    conflicting PR is left out and stays approved, so it joins a wave once it's
    rebased. It joins wave k only when each of its after entries is done (see
    dep_satisfied) or sits in a wave below k. github maps item -> derived GitHub
    status, bases maps item -> base branch, heads maps item -> PR head and
    mergeable maps item -> GitHub's mergeable; all may be empty (ledger-only
    plan, where nothing is a candidate). failed maps item -> the head its
    pre-merge check failed at (#981): that head is left out until it moves. below maps
    item -> the open PRs its branch contains (#1482): a chain is placed whole or not at all.
    holds maps item -> Trakker's hold on its merge (#505, ledger.merge_holds): it's in no wave, and nor is a PR
    whose merge would land it. lands maps item -> the open PRs it would land, whatever they target; below without it.
    behind maps item -> the open PRs below it that were pushed to since (#1607, facts.read_behind): it waits for one that
    isn't approved, as for one in below.
    """
    below = below or {}
    failed = failed or {}
    github = github or {}
    bases = bases or {}
    heads = heads or {}
    holds = spread_holds(holds or {}, lands or below)
    mergeable = mergeable or {}
    candidates = {}
    excluded = {}
    conflicted = {}
    above = approved_above(items, aliases, github, below, holds)
    for key, record in items.items():
        if record.get("state") != "ready" or moved(repo_of(key)):
            continue
        if not is_pr_item(key):
            excluded[key] = "no PR yet (bare worktree item)"
            continue
        status = github.get(key)
        if status != "open":
            # Only a PR GitHub verifies as open can be merged in a train.
            if status == "closed-unmerged":
                excluded[key] = "closed on GitHub without merging"
            elif status in ("merged-undeployed", "deployed", "merged"):
                excluded[key] = f"already merged on GitHub ({status})"
            else:
                excluded[key] = "GitHub status unknown"
            continue
        base = bases.get(key)
        if base != "main":
            # Merging into another branch ships nothing to production.
            excluded[key] = (f"targets {base}, not main" if isinstance(base, str) and base
                             else "base branch unknown, not main")
            continue
        if key in holds:
            excluded[key] = held_text(holds[key])
            continue
        if not record.get("head"):
            excluded[key] = "no approved head recorded"
            continue
        if not heads.get(key):
            excluded[key] = "PR head unknown"
            continue
        if failed.get(key) == heads[key]:
            excluded[key] = f"{CHECK_FAILED_SKIP} {heads[key][:7]}: a push to the PR clears it"
            continue
        if mergeable.get(key) == "CONFLICTING":
            reason = f"{CONFLICT_SKIP}: rebase onto main to join a wave"
            if not above.get(key):
                excluded[key] = reason
                continue
            conflicted[key] = reason
        after = record.get("after") or []
        candidates[key] = [aliases.get(dep, dep) for dep in after]
    unapproved = {key: [low for low in lowers if (items.get(low) or {}).get("state") != "ready"]
                  for key, lowers in (behind or {}).items()}
    waits = {key: [*below.get(key, ()), *unapproved.get(key, ())] for key in {*below, *unapproved}}
    hold_broken_chains(items, candidates, excluded, waits, above, conflicted)

    # A PR goes no earlier than the ones its branch contains.
    chained = {key: [dep for dep in below.get(key, ()) if dep in candidates] for key in candidates}
    wave_of = {}
    wave = 0
    while True:
        wave += 1
        placed = [
            key for key, deps in candidates.items()
            if key not in wave_of and all(
                dep_satisfied(dep, github) or wave_of.get(dep, wave) < wave for dep in deps
            )
        ]
        while True:
            ready = [key for key in placed if all(dep in wave_of or dep in placed for dep in chained[key])]
            if ready == placed:
                break
            placed = ready
        if not placed:
            break
        for key in placed:
            wave_of[key] = wave

    unplaced = {key: deps for key, deps in candidates.items() if key not in wave_of}
    # Direct problems first: an unknown dep, or one that is neither done nor ready.
    for key, deps in unplaced.items():
        for dep in deps:
            if dep_satisfied(dep, github) or dep in candidates:
                continue
            if dep not in items:
                excluded[key] = f"unknown dep {dep}"
            elif dep in excluded:
                excluded[key] = f"waits on {dep} (excluded: {excluded[dep]})"
            else:
                excluded[key] = (f"waits on {dep} (ledger {items[dep].get('state', 'no state')}, "
                                 f"GitHub {github.get(dep) or 'not checked'})")
            break
    # What is left only waits on other unplaced ready items: a cycle, or behind one.
    graph = {key: [dep for dep in (*deps, *chained[key]) if dep in unplaced] for key, deps in unplaced.items()}
    for key in sorted(unplaced, key=item_sort_key):
        if key in excluded:
            continue
        cycle = find_cycle(key, graph)
        if cycle:
            excluded[key] = "cycle: " + " -> ".join(cycle)
    for key in sorted(unplaced, key=item_sort_key):
        dep = next((dep for dep in chained[key] if dep in excluded), None)
        if key not in excluded and dep:
            excluded[key] = f"waits on {dep}, an earlier PR in its chain ({excluded[dep]})"
    for key in sorted(unplaced, key=item_sort_key):
        if key in excluded:
            continue
        blocker = next((dep for dep in graph[key] if dep in excluded), graph[key][0] if graph[key] else "?")
        excluded[key] = f"waits on {blocker}, which cannot be placed"

    waves = []
    for number in range(1, (max(wave_of.values()) if wave_of else 0) + 1):
        members = sorted((k for k, w in wave_of.items() if w == number), key=item_sort_key)
        waves.append({
            "wave": number,
            "items": members,
            "repos": sorted({repo_of(k) for k in members if repo_of(k) not in MERGE_ONLY_REPOS}, key=repo_sort_key),
            "merge_only": [k for k in members if repo_of(k) in MERGE_ONLY_REPOS],
        })
    excluded_list = [{"item": key, "reason": excluded[key]}
                     for key in sorted(excluded, key=item_sort_key)]
    return waves, excluded_list


def wave_summary(waves):
    """The part of a wave plan a propose event records."""
    return [{"wave": w.get("wave", n), "items": list(w["items"]),
             "repos": list(w.get("repos", [])), "merge_only": list(w.get("merge_only", []))}
            for n, w in enumerate(waves, start=1)]
