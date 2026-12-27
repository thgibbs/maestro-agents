"""The train fold: wave states, holds and the active train, from the ledger's train events."""

from .common import MERGE_ONLY_REPOS, SERVICE_REPOS
from .fold_state import (
    active_train_reason as active_train_reason,
    active_wave as _active_wave,
    current_hold as current_hold,
    deploy_phase as deploy_phase,
    is_window_held as is_window_held,
    kept_pins as kept_pins,
    requested_join as requested_join,
    resuming_window_join as resuming_window_join,
    joins as joins,
    pin_id as pin_id,
    wave_state as wave_state,
    wave_states as wave_states,
)
from .ledger import is_finished, read_train_events
from .waves import repo_of


class WaveGone(Exception):
    """The wave a step read is gone: abandoned, or another wave started since (wave numbers come round again).
    Nothing of the step's was written for it; the step stops here (#213)."""


def wave_gone(trains, wave, instance):
    """Why wave number `wave`, the instance-th wave the ledger started (wave_states), is no longer the wave to write
    for, or None. A join carries a wave on, so it stays the same instance."""
    states = wave_states(trains)
    if len(states) != instance or states[-1]["wave"] != wave:
        return f"wave {wave} isn't the wave this step read any more: another wave started since"
    if states[-1]["abandoned"]:
        return f"wave {wave} was abandoned while this step ran"
    return None


def wave_fence(wave, instance):
    """The check for ledger.append_events that fences a write keyed on a wave to the wave instance its step read:
    it runs under the writer's lock (the controller's, or the ledger file's) in the write's own transaction, and
    raises WaveGone, so nothing is written, when the wave is gone (wave_gone). The one check every such write uses."""
    def check():
        why = wave_gone(read_train_events()[1], wave, instance)
        if why:
            raise WaveGone(why)
    return check


def pin_override(state):
    """The owner's override of the hook's hold for this wave's current pin, or None."""
    override = state["override"] if state else None
    if override and state["pin"] and override.get("pin_id") == pin_id(state["pin"]):
        return override
    return None


def pin_deploy_now(state):
    """The owner's Deploy now, past the wait for joins, for this wave's current pin, or None."""
    event = state["deploy_now"] if state else None
    if event and state["pin"] and event.get("pin_id") == pin_id(state["pin"]):
        return event
    return None


def member_unfinished(record, requested):
    """Does a wave member's ledger record still owe a deployed or blocked event? A wave's
    members are merged, in a repo that deploys: a merge-only repo's merged member owes
    nothing. A requested deploy's are whatever GitHub shows merged and undeployed, so
    anything not finished: a failed wave's blocked item, or a merge the ledger never heard
    of. DeployRun and the owner API's state both ask this."""
    unfinished = not is_finished(record, record.get("item"))
    return unfinished if requested else unfinished and record.get("state") == "merged"


def wave_members(state, items, aliases):
    """(deploying, blocked, skipped): the wave's started items split by what its merge step said (#152). Blocked and
    skipped are the finished event's lists, read as the ledger's keys; deploying is every other started item. Before
    a finish, or from a finish that lists neither, every started item is deploying: the wave's plan is all there is."""
    started = [aliases.get(item, item) for item in state["started"].get("items", [])]
    # Read from the lists kept so far, so a join's merge step (finished=False, and its start lists the items blocked
    # before) doesn't bring them back into the wave until it says otherwise.
    left = {field: [aliases.get(item, item) for item in state[field] if aliases.get(item, item) in started]
            for field in ("blocked", "skipped")}
    # A skip of an item already merged (a dead run's merge landing late) still deploys: it is in the pin. Not one in a
    # merge-only repo: no pin holds it, and merged there is reconcile recording a merge by hand (#816 review).
    left["skipped"] = [key for key in left["skipped"] if (items.get(key) or {}).get("state") not in ("merged", "deployed")
                       or repo_of(key) in MERGE_ONLY_REPOS]
    # A dead run's settle reports an item that reads blocked in the ledger as skipped: it is blocked, whatever it was called.
    again = [key for key in left["skipped"] if (items.get(key) or {}).get("state") == "blocked"]
    left["blocked"] += [key for key in again if key not in left["blocked"]]
    left["skipped"] = [key for key in left["skipped"] if key not in again]
    return [key for key in started if key not in left["blocked"] and key not in left["skipped"]], left["blocked"], left["skipped"]


def active_train(items, aliases, trains, statuses):
    """The wave `train merge` last started, while it isn't closed, or None."""
    return _active_wave(items, aliases, trains, statuses, merge_only_repos=MERGE_ONLY_REPOS)


def wave_repos(state, items, aliases):
    """The service repos of a wave's merged items: the ones a join may add to. Never ws: a
    ws item changes nothing in the pin, so it waits for the next train rather than force
    a new pin."""
    keys = (aliases.get(item, item) for item in state["started"].get("items", []))
    return {repo_of(key) for key in keys if items.get(key, {}).get("state") == "merged"
            and not is_finished(items[key], key)}


def window_join_repos(state):
    """The repos a join may add to while a quiet window holds the wave: every one, as only the held repo's deploy waits.
    Not one the owner's requested deploy still names (#1479): that ships the commit asked for, so a PR merged past it would be
    in no deploy. It waits until that repo's requested deploy is done."""
    return (set(SERVICE_REPOS) | set(MERGE_ONLY_REPOS)) - set(requested_join(state).get("repos") or ())
