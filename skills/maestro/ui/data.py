"""The page's data: agents and their details, built from `maestro status --json` and `maestro queue --json`.

Everything here is a pure function of that JSON (plus the names file and `now`), so tests drive it with canned JSON.
"""

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone

import maestro_lib

# Fields bin/maestro may add. Each is read in one place below, with today's behaviour
# as the fallback when it's absent, so swapping a name is a one-line change.
ISSUE_FIELD = "issue"          # status --json sessions[].issue: "repo#N" or null
PARK_UNTIL_FIELD = "until"     # queue --json items[].parked.until: ISO UTC or null
PARK_OVERDUE_FIELD = "overdue"  # queue --json items[].parked.overdue: bool

REF_RE = re.compile(r"^(api|hr|fn|if|ws)#\d+$")
ANY_REF_RE = re.compile(r"^[A-Za-z0-9]+#\d+$")
GITHUB_REPO_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")  # a repo's page, nothing after

# The owner API clips a PR description at this many characters (release's PAGE_BODY_CLIP), with this note.
PAGE_BODY_CLIP = 20000
CLIPPED_NOTE = "\n\n[clipped: the rest is on the PR]"
# The train states a PR box can show, the release controller's words. The ledger alone gives only some of them.
TRAIN_STATES = ("approved", "merging", "merged", "deploying", "deployed", "failed", "held", "none")
# Attachments. The id is <sha256>.<ext>; the extension fixes the mime (bin/maestro's ATTACHMENT_TYPES, which every
# added row must match, so it is the row's mime). Nothing else is ever served: no SVG. Markdown is served as text the
# page shows through text nodes; a PDF opens in the browser's own viewer (#84); HTML opens as a working page (#1666).
ATTACHMENT_ID_RE = re.compile(r"^[0-9a-f]{64}\.(png|jpg|gif|webp|mp4|webm|mov|md|pdf|html)$")
MEDIA_TYPES = {"png": ("image", "image/png"), "jpg": ("image", "image/jpeg"), "gif": ("image", "image/gif"),
               "webp": ("image", "image/webp"), "mp4": ("video", "video/mp4"), "webm": ("video", "video/webm"),
               "mov": ("video", "video/quicktime"), "md": ("document", "text/markdown; charset=utf-8"),
               "pdf": ("document", "application/pdf"), "html": ("document", "text/html; charset=utf-8")}
HEVC_CODECS = ("hvc1", "hev1")
MAX_ATTACHMENT_ROWS = 200  # newest first; the section says "N of total"
MAX_CAPTION_CHARS = 500
MAX_TITLE_CHARS = 120  # bin/maestro's limit for attach --title (#387)
MAX_FILENAME_CHARS = 120  # bin/maestro's limit for an attachment's filename (#697)
ITEM_RE = re.compile(r"^q[1-9][0-9]{0,8}$")
# The live line (status --json `live`): where the checkout Maestro runs from stands against origin/main.
LIVE_STATES = ("behind", "ahead", "diverged")
LIVE_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")  # fullmatch: no trailing new line
MAX_LIVE_COUNT = 10 ** 9      # bin/maestro reads at most nine digits of each count
MAX_LIVE_ENTRIES = 10         # per side; the counts say how many more there are
MAX_LIVE_SUBJECT_CHARS = 120  # bin/maestro's own cut
MAX_LIVE_NAME_CHARS = 80
MAX_LIVE_ERROR_CHARS = 200    # bin/maestro's own cut
STATE_ORDER = ("blocked", "finished", "working", "compacting", "background", "idle", "unknown", "dead")


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def unread_turns(status, began):
    """(when this status's read began, {session id: [turns still to read]}) for chat.mark_handled (#496): each session
    status could list whole. None with no status or no time, so no push shows as handled."""
    if not isinstance(status, dict) or not isinstance(began, (int, float)) or isinstance(began, bool):
        return None
    lists = {}
    for session in map(_dict, _list(status.get("sessions"))):
        turns = session.get("unread_turns")
        if isinstance(session.get("session_id"), str) and isinstance(turns, list) and all(isinstance(t, str) for t in turns):
            lists[session["session_id"]] = turns
    return (began, lists)


def parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def span_words(seconds):
    """21h, 2h 14m, 5m, 40s."""
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        hours, minutes = divmod(seconds // 60, 60)
        return f"{hours}h {minutes}m" if minutes and hours < 10 else f"{hours}h"
    return f"{seconds // 86400}d"


def age_from(fact, now):
    """Seconds since a roster fact ({at, age_seconds}), from `at` and now so it stays current between refreshes."""
    fact = _dict(fact)
    moment = parse_time(fact.get("at"))
    if moment is not None:
        return max(0, (now - moment).total_seconds())
    age = fact.get("age_seconds")
    return age if isinstance(age, (int, float)) else None


def description(session):
    """The topic from the Rex block label ("🐦 Milo · milk order form"), else the session title."""
    label = _dict(session.get("block")).get("label")
    if isinstance(label, str) and " · " in label:
        topic = label.split(" · ", 1)[1].strip()
        if topic:
            return topic
    return session.get("title") or ""


def ledger_train_state(entry):
    """The train state a ledger entry (status --json sessions[].items[]) supports, all in one place. The page shows
    the release controller's `train_state` instead whenever it can read one.

    deployed (or `deployed` true) is deployed; merged (or `merged` true) is merged; ready, the owner's approval on
    this page, is approved. building, pr-open, blocked (a worker's own block, not a train hold) and dropped
    are none: the box shows the ledger word itself. The ledger can't say merging, deploying, failed or held."""
    entry = _dict(entry)
    state = entry.get("state")
    if entry.get("deployed") is True or state == "deployed":
        return "deployed"
    if entry.get("merged") is True or state == "merged":
        return "merged"
    if state == "ready":
        return "approved"
    return "none"


def pr_facts(facts, ref):
    """A PR's title, link, description and GitHub status from the release controller's cached facts, or Nones."""
    found = _dict(_dict(facts).get(ref))
    return {"title": found.get("title"), "url": found.get("url"), "body": found.get("body"),
            "body_clipped": bool(found.get("body_clipped")),
            "github": found.get("github"), "is_draft": found.get("is_draft"), "mergeable": found.get("mergeable"),
            "train_excluded": bool(found.get("train_excluded")), "train_excluded_reason": found.get("train_excluded_reason"),
            "base_ref": found.get("base_ref")}


def repo_of(ref, repos):
    """The status --json `repos` entry (bin/maestro's repos_view) for a ref's repo, or {}."""
    return _dict(_dict(repos).get(ref.split("#", 1)[0])) if isinstance(ref, str) and "#" in ref else {}


def merge_terminal(ref, repos):
    """Whether a merge in the ref's repo is as far as it goes (bin/maestro's repo_merge_is_terminal: a
    repo that doesn't deploy). False when status can't say, so the box stays."""
    return repo_of(ref, repos).get("merge_terminal") is True


def issue_url(ref, repos):
    """The ref's page on GitHub, from its repo's `url` in status --json `repos`, or None. Only an https://github.com/
    link, as a PR link (the page checks again)."""
    url = repo_of(ref, repos).get("url")
    number = ref.split("#", 1)[1] if isinstance(ref, str) and "#" in ref else ""
    if isinstance(url, str) and GITHUB_REPO_URL.fullmatch(url) and number.isdigit():
        return f"{url}/issues/{number}"
    return None


def pr_link(ref, repos):
    """The PR's page on GitHub from its repo's `url`, as issue_url builds an issue's: the ≡ overlay's "Open on GitHub"
    when the facts have no link (#400)."""
    url = repo_of(ref, repos).get("url")
    number = ref.split("#", 1)[1] if isinstance(ref, str) and "#" in ref else ""
    if isinstance(url, str) and GITHUB_REPO_URL.fullmatch(url) and number.isdigit():
        return f"{url}/pull/{number}"
    return None


def reviews_view(status):
    """#737 PR 3: status's Maestro-run reviews by PR ref ({"maestro#740": [newest first]}), for the PR cards. Only a text
    key and objects pass: the store is one a worker may write, and the page reads each field for itself."""
    return {ref: [row for row in _list(rows) if isinstance(row, dict)]
            for ref, rows in _dict(_dict(status).get("reviews")).items() if isinstance(ref, str)}


def with_link(chip, repos):
    return dict(chip, url=chip["url"] or pr_link(chip["ref"], repos))


def ledger_pr(row, ref):
    """A numbered ledger ref whose current state or history shows that it is a pull request."""
    row = _dict(row)
    return bool(isinstance(ref, str) and ANY_REF_RE.fullmatch(ref) and (
        row.get("was_pr") is True or ("was_pr" not in row and row.get("state") in ("pr-open", "ready", "merged", "deployed"))
    ))


def prs_of(session, facts=None, repos=None):
    """PR chips: joined ledger items (with their ledger state and the train state it supports), then PR links the
    session made that the ledger lacks. Each carries the cached title, link and description when facts have them,
    and whether its repo's merge is final (merge_terminal): the page drops such a box once it's merged."""
    chips, seen = [], set()
    for item in _list(session.get("items")):
        ref = _dict(item).get("item")
        if ledger_pr(item, ref) and ref not in seen:
            seen.add(ref)
            chips.append(with_link({"ref": ref, "state": item.get("state"), "source": "ledger",
                                    "train_state": ledger_train_state(item), "merge_terminal": merge_terminal(ref, repos),
                                    **pr_facts(facts, ref)}, repos))
    for ref in _list(session.get("pr_links")):
        if isinstance(ref, str) and ANY_REF_RE.fullmatch(ref) and ref not in seen:
            seen.add(ref)
            chips.append(with_link({"ref": ref, "state": None, "source": "pr link", "train_state": "none",
                                    "merge_terminal": merge_terminal(ref, repos), **pr_facts(facts, ref)}, repos))
    return chips


DEPLOYED_SHOWN_FOR = timedelta(days=3)


def hidden_from_page(item, now):
    """A ledger item the page's PR list leaves out: dropped, or first deployed more than DEPLOYED_SHOWN_FOR before now
    (state_since stays put across a redeploy). A deployed item with no readable time stays."""
    if item.get("state") == "dropped":
        return True
    since = parse_time(item.get("state_since"))
    return item.get("state") == "deployed" and since is not None and now is not None and now - since > DEPLOYED_SHOWN_FOR


def page_prs(session, facts, repos, now):
    """The PR list the page shows, and the refs it leaves out (hidden_from_page), which the page still counts as this
    agent's so they aren't listed as orphaned. issue_chip and work_words read prs_of, so they still see every PR."""
    session = _dict(session.get("card_prs")) or session
    seen, hidden = set(), []
    linked = {ref for ref in _list(session.get("pr_links")) if isinstance(ref, str) and ANY_REF_RE.fullmatch(ref)}
    for item in _list(session.get("items")):
        ref = _dict(item).get("item")
        if isinstance(ref, str) and ref not in seen and (ref in linked or ledger_pr(item, ref)):
            seen.add(ref)
            if hidden_from_page(_dict(item), now):
                hidden.append(ref)
    return [chip for chip in prs_of(session, facts, repos) if chip["ref"] not in hidden], hidden


def linked_issue(chip, repos):
    """The Issue chip with its GitHub link (issue_url) added, or None for no chip."""
    return dict(chip, url=issue_url(chip["ref"], repos)) if chip else None


def clip_body(text):
    """A description as the owner API shows it: cleaned (ANSI, invisible characters, secrets), then clipped at
    PAGE_BODY_CLIP with the owner API's note. None for no text, or when bin/maestro's clean is gone."""
    if not isinstance(text, str) or not text.strip():
        return None, False
    try:
        text = maestro_lib.clean(text)
    except maestro_lib.BorrowMissing:
        return None, False  # never an unredacted description
    if len(text) > PAGE_BODY_CLIP:
        return text[:PAGE_BODY_CLIP] + CLIPPED_NOTE, True
    return text, False


def _is_facts_ref(ref, repos=None):
    if not isinstance(ref, str) or not ANY_REF_RE.match(ref):
        return False
    if isinstance(repos, dict) and repos:
        return ref.split("#", 1)[0] in repos
    return True


def _clean_reason(reason):
    """The train's reason as page text: cleaned as a title is, capped, or None."""
    try:
        return _text(maestro_lib.clean(reason), 300) if isinstance(reason, str) else None
    except maestro_lib.BorrowMissing:
        return None


def facts_view(facts, repos=None):
    """item ref -> {title, url, body, body_clipped, github, is_draft, mergeable, train_excluded, train_excluded_reason,
    base_ref} from facts-latest.json. When `repos` (status --json `repos`) is given, only refs in configured project
    repos are kept. #1089: train_excluded_reason is the train's own words for leaving the PR out, and base_ref the branch
    the PR targets, for the agent view's red line."""
    facts = _dict(facts)
    excluded = {
        row.get("item"): _clean_reason(row.get("reason"))
        for row in _list(facts.get("excluded"))
        if isinstance(row, dict) and _is_facts_ref(row.get("item"), repos)
    }
    out = {}
    for row in _list(facts.get("items")):
        ref = _dict(row).get("item")
        if _is_facts_ref(ref, repos) and ref not in out:
            title = row.get("title")
            try:
                title = maestro_lib.clean(title) if isinstance(title, str) else None
            except maestro_lib.BorrowMissing:
                title = None
            github = row.get("github") if isinstance(row.get("github"), str) and row.get("github") else None
            is_draft = row.get("is_draft") if isinstance(row.get("is_draft"), bool) else None
            mergeable = row.get("mergeable") if isinstance(row.get("mergeable"), str) and row.get("mergeable") else None
            out[ref] = {"title": title, "url": pr_url(row.get("url")), "body": None, "body_clipped": False,
                        "github": github, "is_draft": is_draft, "mergeable": mergeable,
                        "train_excluded": ref in excluded, "train_excluded_reason": excluded.get(ref),
                        "base_ref": _text(row.get("base_ref"), 200)}
    for ref, detail in _dict(facts.get("release_details")).items():
        if _is_facts_ref(ref, repos):
            body, clipped = clip_body(_dict(detail).get("body"))
            slot = out.setdefault(ref, {"title": None, "url": None, "body": None, "body_clipped": False,
                                        "github": None, "is_draft": None, "mergeable": None,
                                        "train_excluded": ref in excluded, "train_excluded_reason": excluded.get(ref),
                                        "base_ref": None})
            slot.update(body=body, body_clipped=clipped)
    return out


def issue_ref_in_project(ref, repos):
    if not isinstance(ref, str):
        return False
    if not repos:
        return REF_RE.fullmatch(ref) is not None
    return bool(ANY_REF_RE.fullmatch(ref) and ref.split("#", 1)[0] in repos)


def issue_chip(session, open_items, repos=None):
    """The Issue chip, all in one place so its source can change.

    1. `sessions[].issue` (ISSUE_FIELD), recorded at launch: shown as fact.
    2. A single recorded issue from an active relay booking.
    3. Else, inferred: a ref in this session's open queue items' `refs` that isn't one of its PRs, then the first of
       `refs_mentioned` that isn't one of its PRs.
    None when nothing is found: the chip is left out."""
    recorded = session.get(ISSUE_FIELD)
    if isinstance(recorded, str) and ANY_REF_RE.fullmatch(recorded):
        return {"ref": recorded, "inferred": False, "source": f"status: {ISSUE_FIELD}"}
    relayed = {ref for ref in _list(session.get("relay_issues"))
               if isinstance(ref, str) and ANY_REF_RE.fullmatch(ref)}
    if len(relayed) == 1:
        return {"ref": next(iter(relayed)), "inferred": False, "source": "status: relay_issues"}
    prs = {chip["ref"] for chip in prs_of(session)}
    for item in open_items:
        if not _dict(item.get("session")).get("session_id") and _dict(item).get("card_session"):
            continue  # a wait's item on its card (#777) is the owner's: it says nothing of the agent's work
        for ref in _dict(item.get("refs")):
            if issue_ref_in_project(ref, repos) and ref not in prs:
                return {"ref": ref, "inferred": True, "source": f"queue {item.get('id')} refs"}
    for ref in _list(session.get("refs_mentioned")):
        if issue_ref_in_project(ref, repos) and ref not in prs:
            return {"ref": ref, "inferred": True, "source": "refs_mentioned"}
    return None


def park_info(item, now):
    """A parked item's condition and its time, all in one place.

    `parked.until` (PARK_UNTIL_FIELD) gives "in 21h"; `parked.overdue` (PARK_OVERDUE_FIELD), Maestro's own call,
    gives "overdue". Without `overdue`, until < now counts as overdue. Without `until`, the condition stands alone."""
    parked = _dict(item.get("parked"))
    info = {"condition": parked.get("condition") or "", "parked_age": age_from(parked, now), "until": None,
            "overdue": False, "due": None}
    until = parse_time(parked.get(PARK_UNTIL_FIELD))
    if until is not None:
        info["until"] = until.strftime("%Y-%m-%dT%H:%M:%SZ")
        overdue = parked.get(PARK_OVERDUE_FIELD)
        info["overdue"] = overdue if isinstance(overdue, bool) else until <= now
        info["due"] = "overdue" if info["overdue"] else "in " + span_words((until - now).total_seconds())
    elif parked.get(PARK_OVERDUE_FIELD) is True:
        info["overdue"] = True
        info["due"] = "overdue"
    return info


def card_of(item):
    """The session whose card shows an item: its own, else the worker whose wait opened it (#777)."""
    item = _dict(item)
    return _dict(item.get("session")).get("session_id") or item.get("card_session")


def with_item_sessions(queue, status):
    """The queue with what status last saw of each item's session (#1511): its name and state, and for a wait's open item
    its worker's card (#777; parked, it's the owner's alone, though that status saw it open). The items read looks at no
    agent, so an item newer than that status has none of these yet."""
    seen = _dict(_dict(_dict(status).get("queue")).get("item_sessions"))

    def joined(item, card):
        found = _dict(seen.get(_str(_dict(item).get("id"))))
        if not found:
            return item
        return dict(item, card_session=found.get("card_session") if card else None, session=dict(
            _dict(item.get("session")), nickname=found.get("nickname"), state=found.get("state")))
    return queue and dict(queue, **{key: [joined(item, key == "queue") for item in queue[key]] for key in ("queue", "parked")
                                    if isinstance(queue.get(key), list)})


def items_by_session(queue):
    """session_id -> (open items, parked items)."""
    out = {}
    for item in _list(_dict(queue).get("queue")):
        sid = card_of(item)
        if sid:
            out.setdefault(sid, ([], []))[0].append(item)
    for item in _list(_dict(queue).get("parked")):
        sid = card_of(item)
        if sid:
            out.setdefault(sid, ([], []))[1].append(item)
    return out


def recommended(item):
    """Trakker's pick and why. An older item can recommend its own None of these, which is never shown as one (#1548)."""
    pick = item.get("recommendation")
    none = isinstance(pick, str) and " ".join(pick.split()).casefold() == "none of these"
    return {name: None if none else item.get(name) for name in ("recommendation", "rationale")}


def question_view(item, now):
    return {"id": item.get("id"), "label": item.get("label"), "briefing": item.get("briefing"), "prompt": item.get("prompt"),
            "weight": item.get("weight"), **recommended(item), "unsure": item.get("unsure"), "kind": item.get("kind") or "decision",
            "urgency": item.get("urgency"), "briefed_age": age_from(item.get("briefing_written"), now),
            "state_age": age_from(item.get("state_behind"), now),
            "blocks": [b for b in _list(item.get("blocks")) if isinstance(b, str)],
            "command": item.get("command"), "run_from": item.get("run_from"), "needed_for": item.get("needed_for"),
            "waiting_prompt": item.get("waiting_prompt"),
            "moved": []}  # #1511: never filled now. A page still on the bundle from before reads its length


def open_items_view(status, queue, now, media_url=None):
    """Owner decisions before roster and tag filtering. None means the count is unknown."""
    items = _dict(queue).get("queue")
    if not isinstance(items, list) or _dict(queue.get("queue_file")).get("error"):
        return None
    url_for = media_url or (lambda _aid: None)
    sessions = {s["session_id"]: s for s in _list(_dict(status).get("sessions"))
                if isinstance(s, dict) and s.get("session_id")}
    decisions = {}
    for item in items:
        key = _str(_dict(item).get("id"))
        if not key or not re.fullmatch(r"q[0-9]+", key) or item.get("broken"):
            return None
        # Notifications are informational. Commands, runs and permissions keep their guarded surfaces.
        if (key in decisions or item.get("origin") or item.get("state") != "open"
                or item.get("receipt") or item.get("kind") not in ("decision", "question", "trakker_ask")):
            continue
        session = _dict(item.get("session"))
        card = sessions.get(card_of(item), {})
        name = session.get("nickname") or card.get("nickname") or session.get("nickname_at_open")
        row = question_view(item, now)
        row.update(nickname="Trakker" if item.get("kind") == "trakker_ask" else name,
                   advice=item.get("advice"), revision=item.get("revision"),
                   reason_agent=card.get("agent"), attachments=attachment_rows({"attachments": item.get("attachments")}, url_for))
        decisions[key] = row

    # qN is allocated in opening order. The CLI groups related items together, so re-sort here.
    ranks = {"now": 0, "soon": 1, "later": 2}
    return sorted(decisions.values(), key=lambda row: (ranks.get(row["urgency"], 1), int(row["id"][1:])))


def work_words(session):
    """What names this agent's work, to find other items' `blocks` that mention it."""
    words = {ref for item in _list(session.get("items")) if isinstance(ref := _dict(item).get("item"), str)}
    words.update(ref for ref in _list(session.get("pr_links")) if isinstance(ref, str) and ANY_REF_RE.fullmatch(ref))
    for key in (session.get("key"), session.get("nickname")):
        if isinstance(key, str) and key:
            words.add(key.split(" ")[0])
    words.update(a for a in _list(session.get("aliases")) if isinstance(a, str))
    return {w for w in words if w}


def ledger_entries(status):
    """item ref ("ws#1856") -> its ledger entry, from every session's `items` and the top-level `unattached_items`.
    Every session, Maestro's own included, because a dependency can belong to another session."""
    entries = {}
    status = _dict(status)
    rows = [row for s in _list(status.get("sessions")) for row in _list(_dict(s).get("items"))]
    for row in rows + _list(status.get("unattached_items")):
        ref = _dict(row).get("item")
        if isinstance(ref, str):
            entries.setdefault(ref, row)
    return entries


def landed(entry):
    """True when the ledger says this item is merged or deployed: a waits_on on it no longer holds."""
    entry = _dict(entry)
    return entry.get("merged") is True or entry.get("deployed") is True or entry.get("state") in ("merged", "deployed")


def waiting_view(session, open_items, parked_items, all_open, now, ledger=None):
    """Parked conditions, roster waiting_on, ledger waits_on (less any the ledger shows merged or deployed), and open
    items whose blocks name this agent's work."""
    ledger = ledger or {}
    rows, seen = [], set()

    def add(icon, title, sub, extra=None):
        if not title or title in seen:
            return
        seen.add(title)
        rows.append({"icon": icon, "title": title, "sub": sub, **(extra or {})})

    for item in parked_items:
        info = park_info(item, now)
        age = info["parked_age"]
        add("park", info["condition"], f"{item.get('id')} · {item.get('label')} · parked"
            + (f" {span_words(age)} ago" if age is not None else ""), {"due": info["due"], "overdue": info["overdue"]})
    waits_by_words = {}
    for w in _list(session.get("waits")):
        w = _dict(w)
        words_text = _str(w.get("words"))
        if words_text:
            waits_by_words[words_text] = w
    def add_wait(words_text, matched):
        # #995: a review wait is its review, linked to its PR's card: no wait number, nothing for the Waits list to open.
        review = _str(matched.get("kind")) == "review"
        sub_parts = [p for p in (None if review else _str(matched.get("id")),
                                 f"task {matched['task']}" if _str(matched.get("task")) else None,
                                 _str(matched.get("kind"))) if p]
        sub = " · ".join(sub_parts) if sub_parts else "roster: the session's own state"
        desc = _text(matched.get("description") if matched.get("description") is not None
                     else matched.get("message"), 4000)
        extra = ({"review": {"review": _str(matched.get("review")), "round": matched.get("round"),
                             "label": _str(matched.get("label"))}}
                 if review else {"wait_id": _str(matched.get("id"))})
        if desc:
            extra["description"] = desc
        add("mech", words_text, sub, extra)

    for word in _list(session.get("waiting_on")):
        if isinstance(word, str):
            matched = waits_by_words.pop(word, None)
            if matched:
                add_wait(word, matched)
            else:
                add("mech", word, "roster: the session's own state")
    for words_text, matched in waits_by_words.items():
        add_wait(words_text, matched)
    for item in _list(session.get("items")):
        for dep in _list(_dict(item).get("waits_on")):
            if isinstance(dep, str) and not landed(ledger.get(dep)):
                add("dep", dep, f"ledger: {item.get('item')} waits on it")
    words = work_words(session)
    for item in all_open:
        for block in _list(item.get("blocks")):
            if isinstance(block, str) and any(re.search(r"(?<![\w#])" + re.escape(w) + r"(?![\w])", block)
                                              for w in words):
                add("dep", f"Your answer to {item.get('id')}", f"{item.get('label')} · blocks {block}")
    return rows


def attachments_brief(session):
    """{total, latest} from status --json sessions[].attachments_total and attachments[0].id, or None when bin/maestro
    gives neither (an older one): the page then shows no attachments at all. The key the refresher refetches on."""
    total = session.get("attachments_total")
    rows = session.get("attachments")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0 or not isinstance(rows, list):
        return None
    first = _dict(rows[0]) if rows else {}
    latest = first.get("id") if isinstance(first.get("id"), str) and ATTACHMENT_ID_RE.match(first["id"]) else None
    return {"total": total, "latest": latest}


def _text(value, limit):
    if not isinstance(value, str) or not value.strip():
        return None
    return value if len(value) <= limit else value[:limit - 3] + "..."


def _count(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def attachment_row(row, url_for):
    """One `maestro attachments --json` row as the page gets it, or None to drop it. The id must match the regex and
    its kind and mime must be the extension's. source_path is never passed on. url_for(id) is the media URL."""
    row = _dict(row)
    aid = row.get("id")
    match = ATTACHMENT_ID_RE.match(aid) if isinstance(aid, str) else None
    if not match:
        return None
    kind, mime = MEDIA_TYPES[match.group(1)]
    if row.get("kind") != kind or row.get("mime") != mime:
        return None
    present = row.get("present") is True
    codec = row.get("codec") if isinstance(row.get("codec"), str) else None
    turn = row.get("turn") if isinstance(row.get("turn"), str) and row.get("turn") else None
    items = [i for i in [row.get("item")] + _list(row.get("linked_items")) if isinstance(i, str) and ITEM_RE.match(i)]
    return {"id": aid, "kind": kind, "mime": mime, "bytes": _count(row.get("bytes")), "width": _count(row.get("width")),
            "height": _count(row.get("height")), "duration_s": _count(row.get("duration_s")), "codec": codec,
            "hevc": kind == "video" and (codec or "").lower() in HEVC_CODECS, "caption": _text(row.get("caption"), MAX_CAPTION_CHARS),
            "title": _text(row.get("title"), MAX_TITLE_CHARS),
            "at": row.get("at") if isinstance(row.get("at"), str) else None, "turn": turn,
            "items": list(dict.fromkeys(items)), "present": present, "url": url_for(aid) if present else None}


def attachment_rows(view, url_for):
    """The page's rows from `maestro attachments SESSION --json`, newest first as given, at most MAX_ATTACHMENT_ROWS."""
    rows = [attachment_row(r, url_for) for r in _list(_dict(view).get("attachments"))]
    return [r for r in rows if r][:MAX_ATTACHMENT_ROWS]


def _pinned_attachment_row(row, url_for):
    """One pinned file's row, with who pinned it and its filename."""
    base = attachment_row(row, url_for)
    if base is None:
        return None
    row = _dict(row)
    by = row.get("by") if row.get("by") in ("worker", "trakker", "owner") else None
    nickname = _text(row.get("nickname"), 60)
    filename = _text(row.get("filename"), MAX_FILENAME_CHARS)
    if filename and ("/" in filename or "\\" in filename or "\n" in filename):
        filename = None
    return dict(base, by=by, nickname=nickname, filename=filename)


def attachment_groups(rows):
    """Rows grouped by `turn` as given, newest group first (a group sits where its newest row does). A null turn is one
    "No turn" group. Each group carries its title (attach --title, #387) from the first row, the newest, that has one.
    No turn excerpt (#411): the titles and captions are what it shows."""
    groups, by_turn = [], {}
    for row in rows:
        group = by_turn.get(row["turn"])
        if group is None:
            group = {"turn": row["turn"], "title": None, "rows": []}
            by_turn[row["turn"]] = group
            groups.append(group)
        if group["title"] is None and row["title"]:
            group["title"] = row["title"]
        group["rows"].append(row)
    return attachment_versions(groups)


def attachment_versions(groups):
    """#460 (the owner, "a"): a later group with the same title, from the same agent (the rows are one agent's), is a new
    version of it. The newest stands where it is and carries the older ones, newest first, in `earlier`; they leave the
    list. An untitled group never versions."""
    out, newest = [], {}
    for group in groups:
        first = newest.get(group["title"]) if group["title"] else None
        if first is None:
            if group["title"]:
                newest[group["title"]] = group
            out.append(group)
        else:
            first.setdefault("earlier", []).append(group)
    return out


def attachments_by_item(rows, groups=()):
    """qN -> the rows naming it, by `item` (given at attach) or `linked_items` (linked later), newest first. Of a titled
    group's versions (attachment_versions), only the newest that names the item gives its rows (#460)."""
    older = set()  # (item, turn): an earlier version's, when a newer one names that item too
    for group in groups:
        named = set()
        for version in [group] + group.get("earlier", []):
            items = {item for row in version["rows"] for item in row["items"]}
            older.update((item, version["turn"]) for item in items & named)
            named |= items
    out = {}
    for row in rows:
        for item in row["items"]:
            if (item, row["turn"]) not in older:
                out.setdefault(item, []).append(row)
    return out


PAGE_AGENT_KINDS = ("claude", "codex", "gemini")  # the agent kinds the page shows (agy-plan.md, PR 1; gemini in PR 2)


def page_kind(session):
    """The session's agent kind when it's one the page knows, or None. A session with no agent field is Claude Code, as
    every status before codex-plan.md PR 2 was; any other kind is never shown as Claude's."""
    kind = session.get("agent")
    kind = "claude" if kind is None else kind
    return kind if isinstance(kind, str) and kind in PAGE_AGENT_KINDS else None


def unblock_target(sessions, session_id):
    """The one roster session the unblock screen reaches for this id, or None: App.unblock_agent's lookup and each agent
    row's `unblockable`, so the page never shows a screen the server refuses. It's blocked or unknown (an unknown agent
    may sit on a prompt Maestro can't read, #1041), alive, with a block. An id two rows share, as after a restart resumes
    a crashed session, reaches neither."""
    if not isinstance(session_id, str) or not session_id:
        return None
    matches = [s for s in _list(sessions) if isinstance(s, dict) and s.get("session_id") == session_id]
    session = matches[0] if len(matches) == 1 else {}
    if (session.get("state") in ("blocked", "unknown") and page_kind(session)
            and _dict(session.get("liveness")).get("alive") is True and isinstance(session.get("block"), dict)):
        return session
    return None


def agent_view(session, open_items, parked_items, all_open, now, ledger=None, facts=None,
               attachments_on=False, repos=None):
    nickname = session.get("nickname") or "?"
    parked = park_info(parked_items[0], now) if parked_items else None
    current = _dict(session.get("current_tool")).get("summary")
    second = next((w for w in [(_list(session.get("waiting_on")) or [None])[0],
                               parked and parked["condition"], current] if w), None)
    block = _dict(session.get("block"))
    liveness = _dict(session.get("liveness")).get("alive")
    shown_prs, hidden_prs = page_prs(session, facts, repos, now)
    idle = age_from(session.get("transcript"), now)
    blocked = _dict(session.get("blocked_prompt"))
    last = _dict(session.get("last_assistant"))
    # #245: one in the roots Maestro neither launched nor took over. Listed, last, and said in the meta line it already
    # shows; None (the queue couldn't say) or no field at all is watched.
    watched = session.get("watched") is not False
    # codex-plan.md, PR 2: a Codex agent's mark beside its name, with the model its newest turn ran on; agy-plan.md, PR 2:
    # a Gemini agent's, the same way. A session with no agent field is Claude Code, as every status before PR 2 was
    # (page_kind).
    kind = page_kind(session)
    codex, gemini = kind == "codex", kind == "gemini"
    model = [w for w in (session.get("model"),) if isinstance(w, str) and w]
    status, latest, tasks = task_status(session)
    return {
        "session_id": session.get("session_id"),
        "nickname": nickname,
        "agent": kind,
        "codex_mark": " ".join(["Codex", *model]) if codex else None,
        "gemini_mark": " ".join(["Gemini", *model]) if gemini else None,
        "model": _str(session.get("current_model")) or _str(session.get("model")),
        "effort": _str(session.get("current_effort")) or _str(session.get("effort")),
        "idle_policy": _str(session.get("idle_policy")),
        "emoji": "",
        "state": session.get("state"),
        "state_words": session.get("state_words"),
        "open_count": len(open_items),
        "description": description(session),
        "second": second if watched else " · ".join(w for w in ("not watched", second) if w),
        "second_due": parked["due"] if parked and second == parked["condition"] else None,
        "watched": watched,
        "task_status": status,
        "engagement": latest,
        "tasks": tasks,  # #1010: the open tasks it holds, each linking to its engagement view
        "engagements": agent_engagements(session, facts=facts, repos=repos),  # #1242: open engagements it actively works on
        "rex": (f"{block.get('rex_session_label') or 'Rex'} / block {block.get('short')}" if block else "no Rex block"),
        "alive": liveness,
        "idle_age": idle if session.get("state") not in ("working", "blocked") else None,
        "working_on": {"issue": linked_issue(issue_chip(session, open_items, repos), repos), "prs": shown_prs, "hidden_prs": hidden_prs},
        "questions": [question_view(i, now) for i in open_items],
        "initiatives": [slug for slug in _list(session.get("initiatives")) if _str(slug)],
        "open_question": session.get("open_question"),
        "blocked_prompt": blocked.get("show") if blocked else None,
        "waiting": waiting_view(session, open_items, parked_items, all_open, now, ledger),
        "last": {"text": last.get("text"), "truncated": bool(last.get("truncated")), "age": age_from(last, now),
                 # #753: when it was said, its transcript message id and the cut status --full-last applied; an
                 # older roster has no id or cut
                 "at": last.get("at") if isinstance(last.get("at"), str) else None,
                 "id": last.get("id") if isinstance(last.get("id"), str) else None,
                 "limit": last.get("limit") if isinstance(last.get("limit"), int) and not isinstance(last.get("limit"), bool) else None}
        if last.get("text") else None,
        "attachments": attachments_brief(session) if attachments_on else None,
    }


def _engagement_number(ref):
    found = ID_ENGAGEMENT.fullmatch(ref) if isinstance(ref, str) else None
    return int(found.group(1)[1:]) if found else -1


def _task_number(ref):
    tail = ref.rpartition(".t")[2] if isinstance(ref, str) else ""
    return int(tail) if tail.isdigit() else -1


def task_status(session):
    """#578: its page's task status, from status's engagements. working: it holds a task in an open engagement;
    blocked: one it holds is blocked; open: it holds none. #1010: with it, its tasks, by eN then tN, each as its id,
    engagement, title and state, for its Working on list (#1083: the done and dropped ones too, for its Done fold); and
    the engagement its subtitle names, only when it holds no open task: status's `last_engagement`, the newest it ever
    had a task in, `ended` when that engagement has. (None, None, []) when status couldn't read the engagements whole,
    or is older."""
    if "last_engagement" not in session:
        return None, None, []
    listed = [e for e in map(_dict, _list(session.get("engagements")))
              if isinstance(e.get("engagement"), str) and ID_ENGAGEMENT.fullmatch(e["engagement"])
              and not ID_ENGAGEMENT.fullmatch(e["engagement"]).group(2)
              and not e.get("wait_only") and not e.get("standalone_waits")]
    tasks = sorted(({"id": e["task"], "engagement": e["engagement"], "title": _str(e.get("task_title")) or "",
                     "state": _text(e.get("task_state"), 40) or "open",
                     **({"initiatives": [s for s in _list(e["initiatives"]) if _str(s)]} if "initiatives" in e else {})}
                    for e in listed if isinstance(e.get("task"), str) and ID_ENGAGEMENT.fullmatch(e["task"])
                    and e["task"].partition(".")[0] == e["engagement"]),
                   key=lambda t: (_engagement_number(t["engagement"]), _task_number(t["id"])))
    held = [e for e in listed if e.get("task_state") not in ("done", "dropped")]
    if held:
        return "blocked" if any(e.get("task_state") == "blocked" for e in held) else "working", None, tasks
    last = _dict(session.get("last_engagement"))
    if not (isinstance(last.get("id"), str) and ID_ENGAGEMENT.fullmatch(last["id"])
            and not ID_ENGAGEMENT.fullmatch(last["id"]).group(2)):
        return "open", None, tasks
    return ("open", {"id": last["id"], "title": _str(last.get("title")) or "", "ended": last.get("ended") is True},
            tasks)


ENGAGEMENT_REV_RE = re.compile(r"^[0-9a-f]{16}$")


def engagement_rev(engagement):
    """#1242: compact freshness digest over an engagement's state, regular tasks' states and open questions, and
    engagement-level open questions. Matches `maestro_cli.engagement_rev`."""
    eng = _dict(engagement)
    regular = sorted(
        (_dict(t) for t in _list(eng.get("tasks")) if isinstance(t, dict) and not t.get("wait_only")),
        key=lambda t: str(t.get("id") or ""),
    )
    payload = {
        "state": eng.get("state"),
        "items": sorted(
            [str(i.get("id") or ""), str(i.get("state") or "")]
            for i in _list(eng.get("items")) if isinstance(i, dict)
        ),
        "tasks": [
            [
                str(t.get("id") or ""),
                str(t.get("state") or ""),
                sorted(
                    [str(i.get("id") or ""), str(i.get("state") or "")]
                    for i in _list(t.get("items")) if isinstance(i, dict)
                ),
            ]
            for t in regular
        ],
    }
    return hashlib.sha256(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()[:16]


def agent_engagements(session, facts=None, repos=None):
    """#1242: open engagements this agent actively holds an open task in, newest activity first, with id, title, state
    and PRs (each carrying its ledger train_state and merge_terminal/github/base_ref for the live controller overlay).
    Empty when status couldn't read engagements whole (no `last_engagement`)."""
    if "last_engagement" not in session:
        return []
    out, seen = [], set()
    for row in map(_dict, _list(session.get("active_engagements"))):
        eid = row.get("id")
        match = ID_ENGAGEMENT.fullmatch(eid) if isinstance(eid, str) else None
        if not match or match.group(2) or eid in seen:
            continue
        state = _text(row.get("state"), 40) or "open"
        if state in ("done", "dropped"):
            continue
        seen.add(eid)
        prs, seen_prs = [], set()
        for pr in map(_dict, _list(row.get("prs"))):
            ref = pr.get("ref")
            if not ledger_pr(pr, ref) or ref in seen_prs:
                continue
            seen_prs.add(ref)
            pr_state = _text(pr.get("state"), 40)
            train_state = ledger_train_state(pr)
            pf = pr_facts(facts, ref)
            mt = merge_terminal(ref, repos)
            if (pr_state in ("dropped", "abandoned", "deployed") or pr.get("deployed") is True
                    or train_state == "deployed" or pf["github"] in ("closed-unmerged", "deployed")):
                continue
            if mt and (train_state == "merged" or (pf["github"] in ("merged", "merged-undeployed")
                                                   and pf["base_ref"] == "main")):
                continue
            prs.append({"ref": ref, "state": pr_state, "train_state": train_state,
                        "merge_terminal": mt, "github": pf["github"],
                        "base_ref": pf["base_ref"]})
        rev = _str(row.get("rev"))
        out.append({"id": eid, "title": _str(row.get("title")) or "", "state": state,
                    "activity_at": _str(row.get("activity_at")),
                    "rev": rev if rev and ENGAGEMENT_REV_RE.fullmatch(rev) else None, "prs": prs})
    out.sort(key=lambda e: (e["activity_at"] or "", _engagement_number(e["id"])), reverse=True)
    return out


def sort_key(agent):
    """Needs you first: blocked, then sessions with open queue items, then the rest by state. A session the watch doesn't
    follow (#245) comes after every one it does."""
    if agent["state"] == "blocked":
        group = 0
    elif agent["open_count"]:
        group = 1
    else:
        group = 2
    state = STATE_ORDER.index(agent["state"]) if agent["state"] in STATE_ORDER else len(STATE_ORDER)
    return (agent.get("watched") is False, group, -agent["open_count"], state, agent["nickname"].lower())


def other_view(open_items, parked_items, now):
    """Queue items no listed agent holds: no session, a session that's left the roster, or Maestro's own. Shown as one
    entry at the bottom of the list, each item with the nickname it was opened under and its session's state."""
    def owner_of(item):
        session = _dict(item.get("session"))
        name = session.get("nickname") or session.get("nickname_at_open")
        state = session.get("state") or ("none" if not session.get("session_id") else "unknown")
        return {"nickname": name, "session_state": state}

    questions = [dict(question_view(i, now), **owner_of(i)) for i in open_items]
    parked = []
    for item in parked_items:
        info = park_info(item, now)
        parked.append(dict(owner_of(item), id=item.get("id"), label=item.get("label"), condition=info["condition"],
                           due=info["due"], overdue=info["overdue"], parked_age=info["parked_age"]))
    first = (questions or parked)[0]
    return {
        "session_id": OTHER_ID, "other": True, "nickname": "Other open items", "emoji": "", "state": None,
        "state_words": None, "open_count": len(open_items),
        "description": "Queue items whose session isn't in the list",
        "key": first["id"], "second": f"{first.get('nickname') or 'no session'} ({first['session_state']})",
        "second_due": None, "questions": questions, "parked": parked,
    }


OTHER_ID = "__other__"


def initiatives_view(status, now, failed=False):
    """Pass on the CLI's order and local dates. An expired cached read cannot clear a blocker."""
    section = _dict(_dict(status).get("initiatives"))
    repos = _dict(status).get("repos")
    if not isinstance(section.get("rows"), list):
        return None
    view = {key: _str(section.get(key)) for key in ("as_of", "day", "zone", "refresh_at")}
    errors = [e for e in _list(section.get("errors")) if _str(e)]
    if failed and "Status unavailable" not in errors:
        errors.append("Status unavailable")
    view.update(rows=[], errors=errors, due_count=_num(section.get("due_count")), done_count=_num(section.get("done_count")))
    deadline = parse_time(section.get("approval_expires_at"))
    boundary = parse_time(section.get("day_ends_at"))
    expired = deadline is not None and now >= deadline
    rollover = boundary is not None and now >= boundary
    if rollover:
        view.update(day=None, due_count=0)
    # Engagements in no initiative, for the list's "No initiative" group.
    view["without_initiative"] = [
        {"id": e["id"], "title": _text(e.get("title"), 300) or "", "state": _text(e.get("state"), 40) or "open"}
        for e in map(_dict, _list(section.get("without_initiative")))
        if isinstance(e.get("id"), str) and ID_ENGAGEMENT.fullmatch(e["id"])]
    still_open = {_str(e.get("id")) for e in map(_dict, _list(_dict(status).get("engagements"))) if e.get("state") == "open"}
    for source in section["rows"]:
        source = _dict(source)
        if not _str(source.get("slug")) or not _str(source.get("title")):
            return None
        row = {k: _str(source.get(k)) for k in ("slug", "title", "description", "state", "next", "next_at", "next_by",
                                               "edited_at", "edited_by", "revisit_on", "due", "waiting_on", "waiting")}
        raw_grant = _dict(source.get("grant"))
        row["grant"] = (
            {"nickname": _str(raw_grant.get("nickname")), "granted_at": _str(raw_grant.get("granted_at"))}
            if _str(raw_grant.get("nickname")) else None
        )
        for field in ("engagement_ids", "errors"):
            row[field] = [s for s in _list(source.get(field)) if _str(s)]
        for field in ("issues", "engagement_issues"):
            row[field] = [{"ref": ref, "url": issue_url(ref, repos)} for ref in _list(source.get(field)) if _str(ref)]
        row["revision"] = _num(source.get("revision"))
        row["note_count"] = _num(source.get("note_count"))
        row["attachment_revision"] = _str(source.get("attachment_revision"))
        # Which of its engagements are open: an open initiative reads its detail again when one starts or ends.
        row["engagement_revision"] = ",".join(e for e in row["engagement_ids"] if e in still_open)
        row["observed"] = [{k: _str(w.get(k)) for k in ("kind", "id", "summary", "holder", "at")}
                           for w in map(_dict, _list(source.get("observed")))
                           if w.get("kind") in ("decision", "approval", "wait") and _str(w.get("id")) and _str(w.get("summary"))]
        stale = (failed or expired) and source.get("approval_refs")
        if stale or failed or rollover:
            if stale:
                row["observed"] = [o for o in row["observed"] if o["kind"] != "approval"]
                row["errors"].append("PR approvals unavailable")
            if rollover:
                row["due"] = None
                row["errors"].append("Initiative calendar unavailable")
            if failed:
                row["errors"].append("Status unavailable")
            row["errors"] = list(dict.fromkeys(row["errors"]))
            errors.extend(e for e in row["errors"] if e not in errors)
            observed = row["observed"]
            more = f"+{len(observed)-1} more" if len(observed) > 1 else None
            row["waiting"] = " · ".join(filter(None, [*(o["summary"] for o in observed[:1]),
                                                      row["waiting_on"], more, *row["errors"]]))
        view["rows"].append(row)
    return view


def running_names(status):
    """(name, what it's on) for each session of status's that's running, Trakker's own left out, or None with no status."""
    if status is None:
        return None
    return [(session["nickname"], description(session)) for session in _list(_dict(status).get("sessions"))
            if _str(_dict(session).get("nickname")) and not maestro_lib.is_trakker_name(session["nickname"])
            and _dict(session.get("liveness")).get("alive") is not False]


def waits_view(status, name_image_url, trakker):
    """trakker: how the page shows Trakker (server's trakker_view), for its own waits."""
    waits = _dict(status).get("waits")
    if not isinstance(waits, list):
        return None
    profiles = {row["name"].lower(): row for row in _list(_dict(status).get("names"))
                if isinstance(row, dict) and _str(row.get("name"))}
    out = []
    for row in waits:
        if not isinstance(row, dict):
            continue
        recipient = _dict(row.get("recipient"))
        nickname = _str(recipient.get("nickname"))
        if maestro_lib.is_trakker_name(row.get("added_by")):
            row = dict(row, added_by=trakker["name"])
        if maestro_lib.is_trakker_name(nickname):
            recipient = dict(recipient, nickname=trakker["name"], emoji=trakker.get("emoji"),
                             image_url=trakker.get("image_url"))
        elif nickname:
            profile = profiles.get(nickname.lower(), {})
            image = _str(profile.get("image"))
            recipient = dict(recipient, emoji=_str(profile.get("emoji")),
                             image_url=name_image_url(image) if image else None)
        out.append(dict(row, recipient=recipient or None))
    return out


def build_agents(status, queue, maestro_session_id, now=None, facts=None, attachments_on=False,
                 name_image_url=None):
    now = now or datetime.now(timezone.utc)
    by_session = items_by_session(queue)
    all_open = [i for i in _list(_dict(queue).get("queue")) if isinstance(i, dict)]
    ledger = ledger_entries(status)
    profiles = {row["name"].lower(): row for row in _list(_dict(status).get("names"))
                if isinstance(row, dict) and _str(row.get("name"))}
    agents, listed = [], set()
    for session in _list(_dict(status).get("sessions")):
        if not isinstance(session, dict) or session.get("session_id") == maestro_session_id:
            continue
        if page_kind(session) is None:  # a kind the page doesn't know is left out, its items under Other, never as Claude's
            continue
        listed.add(session.get("session_id"))
        open_items, parked_items = by_session.get(session.get("session_id"), ([], []))
        agent = agent_view(session, open_items, parked_items, all_open, now, ledger, facts,
                           attachments_on, _dict(status).get("repos"))
        agent["unblockable"] = unblock_target(_dict(status).get("sessions"), session.get("session_id")) is session
        profile = profiles.get((_str(agent["nickname"]) or "").lower(), {})
        if _str(profile.get("emoji")):
            agent["emoji"] = profile["emoji"]
        if _str(profile.get("pronouns")):
            agent["pronouns"] = profile["pronouns"]
        if name_image_url and _str(profile.get("image")):
            url = name_image_url(profile["image"])
            if url:
                agent["image_url"] = url
                motion = name_image_url(profile["image"].removesuffix(".png") + ".gif")
                if motion:
                    agent["motion_url"] = motion
        agents.append(agent)
    agents.sort(key=sort_key)
    stray_open = [i for i in all_open if card_of(i) not in listed]
    stray_parked = [i for i in _list(_dict(queue).get("parked")) if isinstance(i, dict) and card_of(i) not in listed]
    if stray_open or stray_parked:
        agents.append(other_view(stray_open, stray_parked, now))
    return agents


def _str(value):
    return value if isinstance(value, str) else None


def _num(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _initiative_attachment(row, url_for):
    """Sanitize a pinned file or task attachment row for an initiative."""
    base = _pinned_attachment_row(row, url_for or (lambda _aid: None))
    if base is None:
        return None
    ext = base["id"].rsplit(".", 1)[-1] if "." in base["id"] else ""
    return {
        "id": base["id"], "kind": base["kind"], "mime": base["mime"], "ext": ext,
        "bytes": base["bytes"], "width": base["width"], "height": base["height"],
        "duration_s": base["duration_s"], "codec": base["codec"], "hevc": base["hevc"],
        "filename": base["filename"], "caption": base["caption"], "title": base["title"],
        "at": base["at"], "present": base["present"], "url": base["url"],
        "pinned": _dict(row).get("pinned") is True,
        "by": base["by"], "nickname": base["nickname"],
    }


def seat_view(seat):
    """One status --json `seats[]` entry as the page gets it, or None without a name: its pair in words (the agents
    table's when it has none), its idle policy and its holder ({nickname, session_id}, or None when it's vacant or can't
    be read now), and holder_unknown, why its holder can't be read now (#514), or None: unknown is never vacant."""
    seat = _dict(seat)
    name = _str(seat.get("name"))
    if not name:
        return None
    model, effort = _str(seat.get("model")), _str(seat.get("effort"))
    holder = _dict(seat.get("holder"))
    return {"name": name, "pair": f"{model}/{effort}" if model and effort else "the agents table's pair",
            "idle": _str(seat.get("idle")),
            "brief": _str(seat.get("brief")),
            "assignment": _str(seat.get("assignment")),
            "vacancy": _str(seat.get("vacancy")),
            "holder": {"nickname": _str(holder.get("nickname")), "session_id": holder["session_id"]}
            if _str(holder.get("session_id")) else None,
            "holder_unknown": _str(seat.get("holder_unknown"))}


def seats_view(status):
    """The page's seats (docs/seats-design.md: the page shows each seat, vacant ones included, with its settings and
    holder): {seats, error}, in status's order, or None when status carries neither `seats` nor `seats_error` (an older
    bin/maestro): then the page shows no seats."""
    status = _dict(status)
    if "seats" not in status and "seats_error" not in status:
        return None
    error = status.get("seats_error")
    return {"seats": [view for view in (seat_view(seat) for seat in _list(status.get("seats"))) if view],
            "error": error if isinstance(error, str) and error.strip() else None}


def maestro_alerts(maestro_session, found, refresh_error, refresh_age):
    """The top bar's label: only what needs the owner. Blocked (on what), dead, unknown or not found, and the page's
    own refresh failing (with how old the data shown is). Anything else shows no label."""
    alerts = []
    session = maestro_session or {}
    state = session.get("state")
    if not found:
        alerts.append({"kind": "unknown", "text": "Maestro's session isn't found"})
    elif state == "blocked":
        prompt = _dict(session.get("blocked_prompt")).get("show") or session.get("open_question")
        alerts.append({"kind": "blocked", "text": "Maestro blocked" + (f": {prompt}" if prompt else "")})
    elif state == "dead":
        alerts.append({"kind": "dead", "text": "Maestro dead"})
    elif state == "unknown":
        alerts.append({"kind": "unknown", "text": "Maestro " + (session.get("state_words") or "unknown")})
    if refresh_error:
        age = f", showing data {span_words(refresh_age)} old" if refresh_age is not None else ", no data yet"
        alerts.append({"kind": "refresh", "text": f"Refresh failing: {refresh_error}{age}"})
    return alerts


FORWARDER_NOT_READING = "not reading: "  # bin/maestro's FORWARD_NOT_READING, the parked forwarder's state


def forwarder_outage(status):
    """{reading, outage} from status's forwarder view, for the chat's outage lines (#1095): whether it runs and reads,
    and when the stretch it's parked in began. None with no word."""
    view = _dict(_dict(status).get("forwarder"))
    if not isinstance(view.get("reading"), bool) or not isinstance(view.get("alive"), bool):
        return None
    outage = view.get("outage") if isinstance(view.get("outage"), str) else None
    return {"reading": view["alive"] and view["reading"], "outage": outage}


def forwarder_banner(status):
    """#1095: the page's banner while the forwarder runs but isn't reading, so no pushes reach Trakker. From status's
    forwarder view, never the chat, so it shows whether or not a Trakker is live. None otherwise: a forwarder that isn't
    running at all is status's own line."""
    view = _dict(_dict(status).get("forwarder"))
    if view.get("alive") is not True or view.get("reading") is not False:
        return None
    if view.get("retrying_baseline") is True:
        return {"text": "No pushes are reaching Trakker because the watch baseline failed. The forwarder retries "
                        "automatically. Check forward.log if the failure persists."}
    state = view.get("state")
    try:
        why = maestro_lib.clean(state.removeprefix(FORWARDER_NOT_READING)).strip() if isinstance(state, str) else ""
    except maestro_lib.BorrowMissing:
        why = ""
    return {"text": "No pushes are reaching Trakker: the forwarder isn't reading" + (f" ({why})" if why else "")
                    + ". They start again once Trakker registers (maestro register)."}


def _live_count(value):
    """A commit count: an int (never a bool or a float), 0 to MAX_LIVE_COUNT. None otherwise."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_LIVE_COUNT else None


def _live_text(value, limit):
    """Text from bin/maestro for the live line: cleaned (ANSI, invisible characters, secrets), on one line, cut. None
    for no text. Raises BorrowMissing when bin/maestro's clean is gone, so the caller decides what's left out."""
    if not isinstance(value, str):
        return None
    text = " ".join(maestro_lib.clean(value).split())
    return text[:limit] or None


def live_entry(row):
    """One `lacks` or `extra` entry: {commit, pr, subject, name}, or None to drop it. commit is short hex, pr a positive
    int or null. subject and name are cleaned text; without bin/maestro's clean both are null, never unredacted."""
    row = _dict(row)
    commit, pr = row.get("commit"), row.get("pr")
    if not isinstance(commit, str) or not LIVE_COMMIT_RE.fullmatch(commit):
        return None
    if pr is not None and (not isinstance(pr, int) or isinstance(pr, bool) or not 0 < pr <= MAX_LIVE_COUNT):
        return None
    try:
        subject = _live_text(row.get("subject"), MAX_LIVE_SUBJECT_CHARS)
        name = _live_text(row.get("name"), MAX_LIVE_NAME_CHARS)
    except maestro_lib.BorrowMissing:
        subject = name = None
    return {"commit": commit[:7], "pr": pr, "subject": subject, "name": name}


def live_view(live, now):
    """The top bar's live line from status --json `live`, page-safe, or None. None in is None out (live is even with
    origin/main, or there's no checkout, or git failed), and so is any bad shape: an unknown state, a count that isn't a
    non-negative int, or counts that contradict the state. Entries that don't pass `live_entry` are dropped, and each
    side keeps its newest MAX_LIVE_ENTRIES: the counts say how many there are.

    `fetch_failed` is the last try's error as a fact, kept even when bin/maestro's clean is gone and the error's words
    (`fetch_error`) can't be shown. `fetch_age` is seconds since the last good fetch, from `fetched_at` and now."""
    if not isinstance(live, dict):
        return None
    state, behind, ahead = live.get("state"), _live_count(live.get("behind")), _live_count(live.get("ahead"))
    if state not in LIVE_STATES or behind is None or ahead is None:
        return None
    if (state == "behind" and not (behind and not ahead)) or (state == "ahead" and not (ahead and not behind)) \
            or (state == "diverged" and not (behind and ahead)):
        return None
    lacks = [e for e in (live_entry(r) for r in _list(live.get("lacks"))) if e][:MAX_LIVE_ENTRIES]
    extra = [e for e in (live_entry(r) for r in _list(live.get("extra"))) if e][:MAX_LIVE_ENTRIES]
    error = live.get("fetch_error")
    failed = isinstance(error, str) and bool(error.strip())
    try:
        words = _live_text(error, MAX_LIVE_ERROR_CHARS) if failed else None
    except maestro_lib.BorrowMissing:
        words = None
    at = parse_time(live.get("fetched_at"))
    checkout = live.get("checkout")
    try:
        checkout = (_live_text(os.path.basename(checkout.rstrip("/")), MAX_LIVE_NAME_CHARS)
                    if isinstance(checkout, str) else None)
    except maestro_lib.BorrowMissing:
        checkout = None
    return {"state": state, "behind": behind, "ahead": ahead, "lacks": lacks, "extra": extra,
            "fetch_failed": failed, "fetch_error": words,
            "fetched_at": at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if at else None,
            "fetch_age": max(0, (now - at).total_seconds()) if at else None, "checkout": checkout}


def top_bar(status, queue, agents, maestro_session, watch_mtime, now, refresh_error=None, refresh_age=None,
            found=True):
    listed = [a for a in agents if not a.get("other")]
    need_you = sum(1 for a in agents if a["state"] == "blocked" or a["open_count"])
    return {
        "alerts": maestro_alerts(maestro_session, found, refresh_error, refresh_age),
        "agents": len(listed),
        "need_you": need_you,
        "watch_age": (now.timestamp() - watch_mtime) if watch_mtime else None,
        "live": live_view(_dict(status).get("live"), now),
    }


def pr_url(value):
    """A PR link only ever goes to GitHub."""
    return value if isinstance(value, str) and re.match(r"^https://github\.com/[^\s\"'<>]+$", value) else None


# ---- #498: what an id the page shows is (plans: skills/maestro/id-cards-plan.md)

ID_ITEM = re.compile(r"q[1-9][0-9]{0,6}")
ID_ENGAGEMENT = re.compile(r"(e[1-9][0-9]{0,8})(\.t[1-9][0-9]{0,8})?")  # the CLI's ENGAGEMENT_ID and TASK_ID (#285)
ID_REPO_REF = re.compile(r"([A-Za-z0-9][A-Za-z0-9_-]{0,38})#([1-9][0-9]{0,8})")
ID_BARE_REF = re.compile(r"#[1-9][0-9]{0,8}")
CARD_TEXT_CHARS = 600


def card_text(text, *, one_paragraph=True):
    """Clean and clip an id card's text. Repo previews can span paragraphs."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        text = maestro_lib.clean(text)
    except maestro_lib.BorrowMissing:
        return None
    text = text.strip()
    if one_paragraph:
        text = text.split("\n\n", 1)[0].strip()
    return text if len(text) <= CARD_TEXT_CHARS else text[:CARD_TEXT_CHARS - 1].rstrip() + "…"


def id_kind(ref, status):
    """What an id to look up is: "item", "ref" (a PR or issue in one of status's repos) or "bare" (a #N with no repo,
    #574, while status lists one), or None. Strict, since the ref comes from page text: nothing else reaches a command
    line. The page opens an agent, an engagement or a task itself, with no look-up."""
    if not isinstance(ref, str) or len(ref) > 80:
        return None
    if ID_ITEM.fullmatch(ref):
        return "item"
    found = ID_REPO_REF.fullmatch(ref)
    if found:
        return "ref" if found.group(1) in _dict(_dict(status).get("repos")) else None
    if ID_BARE_REF.fullmatch(ref):
        return "bare" if _dict(_dict(status).get("repos")) else None
    return None


def _card(ref, kind, title, text=None, state=None, at=None, who=(), link=None):
    return {"ref": ref, "kind": kind, "title": title, "text": card_text(text, one_paragraph=kind not in ("pr", "issue")),
            "state": state, "at": at,
            "who": [w for w in dict.fromkeys(who) if isinstance(w, str) and w], "link": link}


def _session_by_id(status, session_id):
    return next((s for s in map(_dict, _list(_dict(status).get("sessions")))
                 if session_id and s.get("session_id") == session_id), None)


def item_card(ref, parsed, status):
    """A queue item, open or settled, from `maestro item qN --json`."""
    item = _dict(_dict(parsed).get("item"))
    if item.get("id") != ref:
        return None
    holder = _dict(item.get("session"))
    settled = _dict(item.get("settled"))
    state = item.get("state")
    if state == "settled" and isinstance(settled.get("how"), str):
        state = "settled: " + settled["how"]
    live = _session_by_id(status, holder.get("session_id"))
    card = _card(ref, "item", item.get("label") or ref, state=state,
                 at=_dict(item.get("opened")).get("at"), who=[holder.get("nickname") or holder.get("nickname_at_open")],
                 link={"label": "Open " + live["nickname"] + "'s pane", "agent": live["session_id"]} if live else None)
    item = {**item, **recommended(item)}
    for name in ("prompt", "briefing", "recommendation", "rationale", "unsure"):
        value = item.get(name)
        if isinstance(value, str) and value.strip():
            try:
                card["text" if name == "briefing" else name] = maestro_lib.clean(value).strip()
            except maestro_lib.BorrowMissing:
                break
    if not card["text"]:
        card["text"] = card.pop("prompt", None)
    return card


def ref_holders(ref, status):
    """Agents a PR or issue is with: its key, its ledger items, its recorded issue."""
    return [s.get("nickname") for s in map(_dict, _list(_dict(status).get("sessions")))
            if s.get("key") == ref or s.get(ISSUE_FIELD) == ref or ref in _list(s.get("relay_issues"))
            or any(_dict(i).get("item") == ref for i in _list(s.get("items")))]


def pr_card(ref, body, status):
    """A PR's GitHub preview with its ledger state and agents."""
    repos = _dict(status).get("repos")
    state = _dict(ledger_entries(status).get(ref)).get("state")  # unattached entries too (Codex)
    url = pr_url(_dict(body).get("url")) or pr_link(ref, repos)
    return _card(ref, "pr", card_text(body.get("title")) or ref, text=body.get("body"), state=state,
                 who=ref_holders(ref, status), link={"label": "Open on GitHub", "href": url} if url else None)


def issue_card(ref, body, status):
    """An issue's GitHub preview with its Maestro agents, when known."""
    who = ref_holders(ref, status)
    if not body and not who:
        return None
    url = pr_url(body.get("url")) or issue_url(ref, _dict(status).get("repos"))
    return _card(ref, "issue", card_text(body.get("title")) or ref, text=body.get("body"), who=who,
                 link={"label": "Open on GitHub", "href": url} if url else None)


def bare_candidates(ref, status, board):
    """#574: the refs a bare #N may be, from what Maestro has seen with no GitHub call: the ledger's entries and the
    engagements' PRs (`board --all`) in one of status's repos with that number. Sorted, so a card lists them alike."""
    repos = _dict(_dict(status).get("repos"))
    seen = list(ledger_entries(status)) + [p for e in _list(_dict(board).get("engagements")) for p in _list(_dict(e).get("prs"))]
    return sorted({r for r in seen if isinstance(r, str) and (m := ID_REPO_REF.fullmatch(r)) and m.group(1) in repos
                   and "#" + m.group(2) == ref})


def bare_card(ref, found, status):
    """With no unique match, choose a configured repo before reading GitHub."""
    repos = _dict(_dict(status).get("repos"))
    choices = found or [name + ref for name in sorted(repos) if issue_url(name + ref, repos)]
    return dict(_card(ref, "pick", ref, text="Choose the repository to preview this reference."),
                choices=[{"ref": choice} for choice in choices])


def issue_link(ref, repos):
    url = issue_url(ref, repos)
    return {"label": "Open on GitHub", "href": url} if url else None


# #1295: the Limits card. Each tool's newest reading of its weekly and five-hour windows, from the watch's snapshot
# (page_limits_read), and the weekly window's hourly points for the history line. A window past its reset reads as
# reset, never its old percentage. At LIMIT_HOT percent or more a window is highlighted.
LIMIT_TOOLS = (("claude", "Claude Code"), ("codex", "Codex"), ("agy", "agy (Gemini)"))  # agy: its Gemini group
LIMIT_WINDOW_LABELS = (("seven_day", "Weekly"), ("five_hour", "5-hour"))
LIMIT_HOT = 80
LIMIT_HISTORY_DAYS = 7


def _limit_number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def limits_view(raw, now):
    """{rows: [{tool, label, windows: [{name, label, used, reset, hot, resets_at, seen_at}], history}], hot_at}, or
    None before the watch has any reading. A tool with no reading has no windows: the card says so."""
    raw = _dict(raw)
    latest, points = _dict(raw.get("latest")), _dict(raw.get("points"))
    if not latest and not points:
        return None
    rows = []
    since = (now - timedelta(days=LIMIT_HISTORY_DAYS)).strftime("%Y-%m-%dT%H")
    for tool, label in LIMIT_TOOLS:
        windows = []
        for name, words in LIMIT_WINDOW_LABELS:
            reading = _dict(_dict(latest.get(tool)).get(name))
            used, resets = _limit_number(reading.get("used")), _limit_number(reading.get("resets_at"))
            seen = parse_time(reading.get("seen_at"))
            if used is None or resets is None or seen is None:
                continue
            reset = resets <= now.timestamp()
            windows.append({"name": name, "label": words, "used": None if reset else round(used, 1), "reset": reset,
                            "hot": not reset and used >= LIMIT_HOT,
                            "resets_at": datetime.fromtimestamp(resets, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "seen_at": seen.strftime("%Y-%m-%dT%H:%M:%SZ")})  # the page counts its age (v259 r2 f2)
        history = []
        for key in sorted(points):
            parts = key.split(":")
            point = _list(points[key])
            if len(parts) != 3 or parts[0] != tool or parts[1] != "seven_day" or parts[2] < since or len(point) != 2:
                continue
            used = _limit_number(point[0])
            if used is not None:
                history.append({"hour": f"{parts[2]}:00:00Z", "used": round(used, 1)})
        rows.append({"tool": tool, "label": label, "windows": windows, "history": history})
    return {"rows": rows, "hot_at": LIMIT_HOT}
