"""Shared write operations for the CLI and the page server (#1200 PR 5).

Every migrated write keeps one set of validation, authority, redaction and
persistence rules across both callers. Server paths pass `touch=False` so no
raw open/close can drop another thread's POSIX SQLite locks, and pass the
remaining deadline to store and queue locks.
"""
import json
import os
import re
import sqlite3
import threading
import unicodedata

_SETTINGS_WRITE_LOCK = threading.Lock()


class JoinWaitOwnerRefused(Exception):
    """The authenticated page login does not own this release project."""


def _verify_owner_key(sources, owner_key, prefix):
    problem = sources.owner_key_problem(owner_key)
    if problem:
        raise sources.QueueRefused(f"{prefix}: {problem}. Nothing was written")


def initiative_note_data(
    sources,
    slug,
    text,
    *,
    reply=None,
    by_owner=False,
    owner_key=None,
    owner_said=None,
    caller=None,
    touch=True,
    wait=None,
):
    """Append a note to an initiative. Returns {"note": ..., "line": ...}."""
    checked_slug = sources.parse_initiative_ref(slug)
    if by_owner:
        _verify_owner_key(sources, owner_key, "--by-owner is the page's, on the owner's tap")
        fixed_actor, fixed_words = "owner", None
    else:
        fixed_actor, fixed_words = None, None
    cleaned = sources.stored_text(text if isinstance(text, str) else "", "--note", sources.MAX_NOTE_CHARS)
    parent = None
    if reply is not None:
        match = (
            re.fullmatch(re.escape(checked_slug) + r"\.n([1-9][0-9]{0,15})", reply)
            if isinstance(reply, str)
            else None
        )
        if not match:
            raise sources.QueueRefused(f"--re needs a note on {checked_slug}")
        parent = int(match[1])

    def append(conn):
        if fixed_actor is not None:
            actor, words = fixed_actor, fixed_words
        else:
            actor, refusal = sources.authorize_initiative_write(
                conn,
                checked_slug,
                allow_grant="note" in sources.INITIATIVE_GRANT_COMMANDS,
                caller=caller,
            )
            if refusal:
                return {"_refused": refusal}
            if actor == "trakker":
                words = sources.initiative_words(owner_said)
            else:
                words = sources.stored_text(owner_said, "--owner-said") if owner_said else None
        sources.known_initiative(conn, checked_slug)
        if parent and not conn.execute(
            "SELECT 1 FROM initiative_notes WHERE slug=? AND number=?", (checked_slug, parent)
        ).fetchone():
            raise sources.QueueRefused(f"{checked_slug} has no note {reply}")
        number = conn.execute(
            "SELECT coalesce(max(number),0)+1 FROM initiative_notes WHERE slug=?", (checked_slug,)
        ).fetchone()[0]
        at = sources.iso(sources.now_utc())
        conn.execute(
            "INSERT INTO initiative_notes(slug,number,at,actor,text,parent,words) VALUES (?,?,?,?,?,?,?)",
            (checked_slug, number, at, actor, cleaned, parent, words),
        )
        return {"id": f"{checked_slug}.n{number}", "at": at, "by": actor, "text": cleaned, "re": reply}

    note = sources.store_write(append, touch=touch, wait=wait)
    if isinstance(note, dict) and "_refused" in note:
        raise sources.QueueRefused(note["_refused"])
    return {"note": note, "line": f"{note['id']} added to {checked_slug}"}


def engagement_note_data(
    sources,
    eid,
    text,
    *,
    reply=None,
    by_owner=False,
    owner_key=None,
    owner_said=None,
    touch=True,
    wait=None,
):
    """Append a note to an engagement. Returns the CLI JSON view dict."""
    if by_owner:
        _verify_owner_key(sources, owner_key, "--by-owner is the page's, on the owner's tap")
    if eid is None or not sources.ENGAGEMENT_ID.fullmatch(eid):
        raise sources.QueueRefused("name the engagement the note is on, such as e1")
    cleaned = sources.clean(text if isinstance(text, str) else "").strip()
    if not cleaned:
        raise sources.QueueRefused("the note is empty. Nothing was written")
    if len(cleaned) > sources.MAX_NOTE_CHARS:
        raise sources.QueueRefused(
            f"the note is {len(cleaned)} characters, over the limit of {sources.MAX_NOTE_CHARS}. Nothing was written"
        )
    if reply is not None:
        match = sources.NOTE_ID.fullmatch(reply) if isinstance(reply, str) else None
        if not match:
            raise sources.QueueRefused(f"{reply} isn't a note id such as {eid}.n1")
        if match.group(1) != eid:
            raise sources.QueueRefused(f"{reply} is {match.group(1)}'s note, not {eid}'s. Nothing was written")
    words = None if by_owner else sources.trakker_words(owner_said, "adds a note to an engagement")[1]
    written = {}

    def build(queue):
        if eid not in queue["engagements"]:
            raise sources.QueueRefused(f"{eid} isn't an engagement", status=1)
        held = (queue.get("notes") or {}).get(eid, [])
        if reply is not None and not any(note["id"] == reply for note in held):
            raise sources.QueueRefused(f"{eid} has no note {reply}. Nothing was written", status=1)
        written["id"] = f"{eid}.n{queue['note_tops'].get(eid, 0) + 1}"
        fields = {"note": written["id"], "under": eid, "by": "owner" if by_owner else "trakker", "text": cleaned}
        if words:
            fields["words"] = words
        if reply is not None:
            fields["re"] = reply
        return [sources.queue_event("engagement_note", **fields)]

    receipt = {"error": None, "warnings": []}

    def read_receipt(conn):
        receipt["state"], = conn.execute("SELECT state FROM q_engagements WHERE id = ?", (eid,)).fetchone()
        sources.read_view_queue_warnings(conn, receipt)

    sources.append_queue(build, wait=wait, touch=touch, extra_write=read_receipt,
                         read_snapshot=lambda reader: sources.read_engagement_note_snapshot(reader, eid, reply))
    line = (
        f"{written['id']} added to {eid} ({receipt['state']})"
        + (f", re {reply}" if reply else "")
        + (", from the page" if by_owner else f", by {sources.coordinator_name()} on your word")
    )
    return {
        "note": written["id"],
        "engagement": eid,
        "re": reply,
        "words": words,
        "line": line,
        "queue_file": sources.queue_file_report(receipt),
        "github_calls": 0,
    }


def initiative_attachment_remove_data(
    sources,
    att_id,
    slug,
    *,
    by_owner=False,
    owner_key=None,
    owner_said=None,
    as_json=False,
    confirm_fn=None,
    touch=True,
    wait=None,
    memo=True,
):
    """Unpin an initiative's attachment for the CLI or page (#1394)."""
    if not isinstance(att_id, str) or not sources.ATTACHMENT_ID.fullmatch(att_id):
        raise sources.QueueRefused(f"{att_id} isn't an attachment id, <sha256>.<ext>")
    if problem := sources.initiative_slug_problem(slug):
        raise sources.QueueRefused(problem)
    if by_owner:
        _verify_owner_key(sources, owner_key, "--by-owner is the page's, on the owner's tap")
    unknown = f"{slug} isn't an initiative. See initiative list"
    missing_pin = f"{att_id[:12]}... isn't attached to initiative {slug}"

    def read_pin(reader, *, preview=False):
        if reader is None:
            return None
        meta = sources.store_meta(reader)
        if int(meta["version"]) < sources.QUEUE_VIEWS_VERSION:
            return None
        if preview and not reader.execute("SELECT 1 FROM initiatives WHERE slug = ?", (slug,)).fetchone():
            raise sources.QueueRefused(unknown, status=1)
        if issue := sources.queue_store_problem(reader, meta):
            raise sources.QueueRefused(f"can't read the queue file: {issue}. Nothing was written")
        sources.queue_projection_cursor(reader, sources.queue_next_id(reader, meta))
        pin = reader.execute(
            "SELECT 1 FROM q_attachment_pins WHERE scope_kind = 'initiative' AND slug = ? AND attachment_id = ? "
            "AND pinned = 1 AND EXISTS (SELECT 1 FROM q_attachments WHERE id = ?)",
            (slug, att_id, att_id),
        ).fetchone()
        if pin is None:
            raise sources.QueueRefused(missing_pin, status=1)
        queue = {"error": None, "warnings": [], "pin_confirmed": True}
        if not preview:
            sources.read_view_queue_warnings(reader, queue)
        return queue

    try:
        with sources.store_reader() as reader:
            preview = read_pin(reader, preview=True)
    except sources.StoreProblem as error:
        raise sources.QueueRefused(f"can't read initiatives: {error}. Nothing was written") from error
    except sqlite3.Error as error:
        raise sources.QueueRefused(f"can't read the queue file: {error}. Nothing was written") from error

    def check_legacy_pin(queue):
        if not any(entry["row"]["id"] == att_id for entry in sources.initiative_attachments_map(queue).get(slug, ())):
            raise sources.QueueRefused(missing_pin, status=1)

    if preview is None:
        state, store_problem = sources.read_store_state()
        if store_problem:
            raise sources.QueueRefused(f"can't read initiatives: {store_problem}. Nothing was written")
        if not state.get("initiatives_known"):
            raise sources.QueueRefused("initiatives aren't available in this store. Nothing was written")
        if not any(row["slug"] == slug for row in state["initiatives"]):
            raise sources.QueueRefused(unknown, status=1)
        queue = sources.load_queue(memo=memo)
        if queue["error"]:
            raise sources.QueueRefused(f"can't read the queue file: {queue['error']}. Nothing was written")
        check_legacy_pin(queue)

    words = None
    by = "owner" if by_owner else "trakker"
    if not by_owner:
        warnings = []
        action = "removes an initiative attachment"
        session_id, words = sources.trakker_words(
            owner_said, action, warnings=warnings, as_json=as_json, log=False
        )
        words = words or None
        if confirm_fn is not None:
            dry_plan = {"action": "attachments --remove", "attachment": att_id, "initiative": slug, "by": by}
            if not confirm_fn(dry_plan, warnings):
                return None
        if warnings:
            sources.log_advisory(action, words=words, warnings=warnings, caller=session_id)

    def read_locked(reader):
        queue = read_pin(reader)
        return queue if queue is not None else sources.load_queue(reader)

    view = {
        "attachment": att_id, "initiative": slug, "by": by, "github_calls": 0,
        "line": f"Removed {att_id[:12]}... from initiative {slug}",
    }
    if words is not None:
        view["words"] = words

    def build(queue):
        if not queue.get("pin_confirmed"):
            check_legacy_pin(queue)
        view["queue_file"] = sources.queue_file_report(queue)
        extra = {"words": words} if words is not None else {}
        return [sources.queue_event("attachment", step="init_unpinned", id=att_id, slug=slug, by=by, **extra)]

    sources.append_queue(build, wait=wait, touch=touch, read_snapshot=read_locked)
    return view


def initiative_attachment_pin_data(
    sources,
    path,
    slug,
    *,
    caption=None,
    title=None,
    filename=None,
    owner_key=None,
    touch=True,
    wait=None,
    memo=True,
):
    """Pin a file to an initiative on the owner's tap from the page (#1394)."""
    problem = sources.initiative_slug_problem(slug)
    if problem:
        raise sources.QueueRefused(problem)
    _verify_owner_key(sources, owner_key, "--by-owner is the page's, on the owner's tap")
    sources.check_initiative_pin_target(slug)
    sources.attach_preflight_queue()
    clean_name = sources.clean_attachment_filename(filename) if filename is not None else None
    raw_caption = caption if (isinstance(caption, str) and caption.strip()) else (clean_name or "Pinned file")
    clean_caption = sources.one_line_arg(raw_caption, "--caption", sources.MAX_CAPTION_CHARS)
    clean_title = sources.one_line_arg(title, "--title", sources.ATTACHMENT_TITLE_CHARS)
    init_pin = {
        "slug": slug,
        "by": "owner",
        "nickname": "you",
        "caption": clean_caption,
        "title": clean_title,
        "filename": clean_name,
    }
    row, pruned, reused, after, _size = sources.attach_file(
        path, None, clean_caption, clean_title, None, init_pin=init_pin, touch=touch, wait=wait
    )
    entry = next((e for e in sources.initiative_attachments_map(after).get(slug, []) if e["row"]["id"] == row["id"]), None)
    view = sources.initiative_attachment_public(entry, after, present=True) if entry else sources.attachment_public(row, after, present=True)
    view["pruned"] = len(pruned)
    view["reused"] = reused
    return view


def open_items_answer_data(sources, payload, *, owner_key=None, touch=True, wait=None, timings=None):
    """Shared `open-items answer --by-owner --json` write (single or batch)."""
    _verify_owner_key(sources, owner_key, "--by-owner is the page's, on the owner's tap")
    if not isinstance(payload, dict):
        raise sources.QueueRefused("Expected an explicit option, item, revision, words and request IDs")
    if "answers" in payload:
        if set(payload) - {"answers", "key"}:
            raise sources.QueueRefused("Expected an explicit option, item, revision, words and request IDs")
        return sources.board_answers(payload["answers"], touch=touch, wait=wait, timings=timings)
    data = dict(payload, key=owner_key)
    return sources.board_answer(data, touch=touch, wait=wait, timings=timings)


def _join_wait_record(sources, folder):
    train = sources.train_project
    with os.fdopen(sources.open_own("project.json", os.O_RDONLY, folder), encoding="utf-8") as handle:
        identity = sources.file_identity(os.fstat(handle.fileno()))
        record = json.load(handle)
    if not isinstance(record, dict):
        raise ValueError("project.json must contain a JSON object")
    minutes = record.get("join_wait_minutes", train.DEFAULT_JOIN_WAIT_MINUTES)
    if problem := train.join_wait_problem(minutes):
        raise ValueError(problem)
    return record, minutes, identity


def _open_join_wait_folder(sources, project):
    path = (sources.train_env(project).get("TRAIN_PROJECT_FILE")
            or sources.train_project.project_file_for(project))
    projects_root = os.path.dirname(os.path.dirname(path))
    return sources.open_folder(projects_root, create=False, extra=(project,))


def join_wait_view(sources, project):
    """The current page project's settings, if it has a readable release configuration."""
    try:
        folder = _open_join_wait_folder(sources, project)
        try:
            _, minutes, _ = _join_wait_record(sources, folder)
        finally:
            os.close(folder)
    except (OSError, ValueError):
        return None
    return {"project": project, "minutes": minutes}


def save_join_wait(sources, project, payload, *, owner_key=None, login=None):
    """Update only the bound project's release configuration using the existing settings lock."""
    _verify_owner_key(sources, owner_key, "settings is the page's, with the owner key")
    if set(payload) != {"join_wait_minutes", "expected_join_wait_minutes"}:
        raise sources.QueueRefused("Join wait needs the new and previously shown values. Nothing was written")
    minutes, expected = payload["join_wait_minutes"], payload["expected_join_wait_minutes"]
    problem = sources.train_project.join_wait_problem(minutes) or sources.train_project.join_wait_problem(expected)
    if problem:
        raise sources.QueueRefused(f"{problem}. Nothing was written")
    with _SETTINGS_WRITE_LOCK, sources.settings_write_lock():
        try:
            folder = _open_join_wait_folder(sources, project)
            try:
                record, current, identity = _join_wait_record(sources, folder)
                if login is not None and record.get("owner") != login:
                    raise JoinWaitOwnerRefused("Refused: not signed in as this project's owner. Nothing was written")
                if current != expected:
                    raise sources.QueueRefused("Join wait changed elsewhere. Reload Settings before saving. Nothing was written")
                if minutes != current:
                    record["join_wait_minutes"] = minutes
                    sources.write_atomic(folder, "project.json", json.dumps(record, indent=2, ensure_ascii=False) + "\n",
                                         expected=identity)
            finally:
                os.close(folder)
        except (OSError, ValueError) as error:
            raise sources.QueueRefused(f"Couldn't save join wait: {error}. Nothing was written") from error
    return {"join_wait": {"project": project, "minutes": minutes}}


# #1476: the model and effort the page starts and restarts Trakker on. Only the models Claude Code's /model picker
# lists, since the restart picks it there; owner-only ones too, as only the owner writes this.
TRAKKER_SESSION_MODELS = ("opus", "sonnet", "haiku", "fable")
# Trakker's effort before the setting: Claude Code's own effortLevel, high on the owner's machine (seen live).
TRAKKER_SESSION_DEFAULT = {"model": "opus", "effort": "high"}


def trakker_session_pair(record):
    """(the project's saved pair or the default, whether one is saved). A malformed one reads as not saved."""
    saved = record.get("trakker_session") if isinstance(record, dict) else None
    if isinstance(saved, dict) and set(saved) == {"model", "effort"} and all(isinstance(v, str) for v in saved.values()):
        return {"model": saved["model"], "effort": saved["effort"]}, True
    return dict(TRAKKER_SESSION_DEFAULT), False


def trakker_session_problem(sources, pair):
    """Why pair can't be Trakker's model and effort, or None."""
    if not isinstance(pair, dict) or set(pair) != {"model", "effort"}:
        return "Trakker's session needs a model and an effort"
    agents, problem = sources.agents_file()
    if problem:
        return problem
    models = agents["agents"][sources.CLAUDE.KIND]["models"]
    if pair["model"] not in TRAKKER_SESSION_MODELS or pair["model"] not in models:
        return f"{pair['model']!r} isn't one Trakker can run: {', '.join(TRAKKER_SESSION_MODELS)}"
    if pair["effort"] not in sources.CLAUDE.EFFORTS:
        return f"{pair['effort']!r} isn't a Claude effort ({', '.join(sources.CLAUDE.EFFORTS)})"
    return None


def trakker_session_view(sources, project, *, settings=False):
    """The current page project's Trakker pair and its choices, if its project.json is readable. A project with no
    project.json has the default pair for its restarts, but no setting for
    Settings to show (settings=True): there's no file to save it in."""
    try:
        try:
            folder = _open_join_wait_folder(sources, project)
            try:
                record, _, _ = _join_wait_record(sources, folder)
            finally:
                os.close(folder)
        except FileNotFoundError:
            if settings:
                return None
            record = {}
        agents, problem = sources.agents_file()
    except (OSError, ValueError):
        return None
    if problem:
        return None
    rules = agents["agents"][sources.CLAUDE.KIND]
    pair, saved = trakker_session_pair(record)
    models = [{"model": model, "owner_only": model in rules["owner_only_models"]}
              for model in TRAKKER_SESSION_MODELS if model in rules["models"]]
    return {"project": project, **pair, "saved": saved, "models": models, "efforts": list(sources.CLAUDE.EFFORTS)}


def save_trakker_session(sources, project, payload, *, owner_key=None, login=None):
    """Update only the bound project's trakker_session, under the settings lock, against the pair the page showed."""
    _verify_owner_key(sources, owner_key, "settings is the page's, with the owner key")
    if set(payload) != {"trakker_session", "expected_trakker_session"}:
        raise sources.QueueRefused("Trakker's session needs the new and previously shown pairs. Nothing was written")
    pair, expected = payload["trakker_session"], payload["expected_trakker_session"]
    problem = trakker_session_problem(sources, pair)
    if problem or not isinstance(expected, dict):
        raise sources.QueueRefused(f"{problem or 'the previously shown pair is missing'}. Nothing was written")
    with _SETTINGS_WRITE_LOCK, sources.settings_write_lock():
        try:
            folder = _open_join_wait_folder(sources, project)
            try:
                record, _minutes, identity = _join_wait_record(sources, folder)
                if login is not None and record.get("owner") != login:
                    raise JoinWaitOwnerRefused("Refused: not signed in as this project's owner. Nothing was written")
                current, _saved = trakker_session_pair(record)
                if current != expected:
                    raise sources.QueueRefused("Trakker's session changed elsewhere. Reload Settings before saving. "
                                               "Nothing was written")
                if record.get("trakker_session") != pair:
                    record["trakker_session"] = {"model": pair["model"], "effort": pair["effort"]}
                    sources.write_atomic(folder, "project.json", json.dumps(record, indent=2, ensure_ascii=False) + "\n",
                                         expected=identity)
            finally:
                os.close(folder)
        except (OSError, ValueError) as error:
            raise sources.QueueRefused(f"Couldn't save Trakker's session: {error}. Nothing was written") from error
    return {"trakker_session": trakker_session_view(sources, project, settings=True)}


def trakker_name_view(sources, project):
    """The name chosen for the page project's Trakker (#936), the one it goes by with none, and the pack's names to
    suggest, or None when there's no readable project.json to save one in."""
    try:
        folder = _open_join_wait_folder(sources, project)
        try:
            record, _, _ = _join_wait_record(sources, folder)
        finally:
            os.close(folder)
    except (OSError, ValueError):
        return None
    return {"project": project, "name": record.get("trakker_name") or "", "default": sources.owner_record()["coordinator"],
            "suggestions": [entry["name"] for entry in sources.load_names()[0] or []]}


def save_trakker_name(sources, project, payload, running, *, owner_key=None, login=None):
    """Update only the bound project's trakker_name, against the one the page showed; empty takes it out. A pack's name is
    saved as the pack spells it. running: (name, what it's on) for each running agent, whose name is refused, or None when
    status hasn't been read."""
    _verify_owner_key(sources, owner_key, "settings is the page's, with the owner key")
    name, expected = payload.get("trakker_name"), payload.get("expected_trakker_name")
    if set(payload) != {"trakker_name", "expected_trakker_name"} or not isinstance(name, str) or not isinstance(expected, str):
        raise sources.QueueRefused("Trakker's name needs the new and previously shown names. Nothing was written")
    name = unicodedata.normalize("NFC", name.strip(" "))
    if name:
        if problem := sources.chosen_name_problem(name):
            raise sources.QueueRefused(f"{problem}. Nothing was written")
        name = (sources.name_entry(sources.load_names()[0], name) or {"name": name})["name"]
        if running is None:
            raise sources.QueueRefused("Maestro is still reading the running agents' names. Try again in a moment. "
                                       "Nothing was written")
        for held, work in running:
            if held.lower() == name.lower():
                raise sources.QueueRefused(f"A running agent is named {held}" + (f" ({work})" if work else "")
                                           + ". Choose another name. Nothing was written")
        seats, problem = sources.seat_names()
        if problem or name.lower() in seats:
            raise sources.QueueRefused((problem or f"{name} is a seat's name. Choose another name") + ". Nothing was written")
    with _SETTINGS_WRITE_LOCK, sources.settings_write_lock():
        try:
            folder = _open_join_wait_folder(sources, project)
            try:
                record, _minutes, identity = _join_wait_record(sources, folder)
                if login is not None and record.get("owner") != login:
                    raise JoinWaitOwnerRefused("Refused: not signed in as this project's owner. Nothing was written")
                current = record.get("trakker_name") or ""
                if current != expected:
                    raise sources.QueueRefused("Trakker's name changed elsewhere. Reload Settings before saving. "
                                               "Nothing was written")
                if name != current:
                    record.pop("trakker_name", None)
                    if name:
                        record["trakker_name"] = name
                    sources.write_atomic(folder, "project.json", json.dumps(record, indent=2, ensure_ascii=False) + "\n",
                                         expected=identity)
            finally:
                os.close(folder)
        except (OSError, ValueError) as error:
            raise sources.QueueRefused(f"Couldn't save Trakker's name: {error}. Nothing was written") from error
    return {"trakker_name": trakker_name_view(sources, project)}


def save_settings_data(sources, payload, *, owner_key=None):
    """Owner-only write for ~/.maestro/settings.json (owner identity, enabled providers, and optional review default)."""
    _verify_owner_key(sources, owner_key, "settings is the page's, with the owner key")
    if not isinstance(payload, dict):
        raise sources.QueueRefused("settings must be a JSON object. Nothing was written")
    extra_top = set(payload) - {"owner", "providers", "review", "expected_revision"}
    if extra_top or "owner" not in payload or "providers" not in payload:
        raise sources.QueueRefused("settings must hold owner and providers. Nothing was written")
    expected_revision = payload.get("expected_revision")
    if expected_revision is not None and not isinstance(expected_revision, str):
        raise sources.QueueRefused("settings expected_revision must be a string. Nothing was written")
    owner_in = payload["owner"]
    if not isinstance(owner_in, dict):
        raise sources.QueueRefused("settings owner must be a JSON object. Nothing was written")
    extra_owner = set(owner_in) - {"name", "pronouns", "coordinator"}
    if extra_owner or "name" not in owner_in or "pronouns" not in owner_in:
        raise sources.QueueRefused("settings owner must hold name and pronouns. Nothing was written")
    with _SETTINGS_WRITE_LOCK, sources.settings_write_lock():
        try:
            current_record = sources.settings_record()
            current_coordinator = current_record["owner"]["coordinator"]
            current_revision = sources.settings_revision(current_record)
            current_review = current_record.get("review")
        except sources.OwnerProblem:
            current_coordinator = sources.DEFAULT_OWNER["coordinator"]
            current_revision = None
            current_review = None
        if expected_revision is not None and current_revision is not None and expected_revision != current_revision:
            raise sources.QueueRefused(
                "Settings changed elsewhere. Reload Settings before saving. Nothing was written"
            )
        coordinator = owner_in["coordinator"] if "coordinator" in owner_in else current_coordinator
        record = {
            "owner": {
                "name": owner_in["name"],
                "coordinator": coordinator,
                "pronouns": owner_in["pronouns"],
            },
            "providers": payload["providers"],
        }
        if "review" in payload:
            if payload["review"] is not None:
                record["review"] = payload["review"]
        elif current_review is not None:
            record["review"] = dict(current_review)
        problem = sources.settings_record_problem(record)
        if problem:
            raise sources.QueueRefused(f"settings {problem}. Nothing was written")
        if "review" in payload and payload["review"] is not None:
            policy_problem = sources.review_policy_problem(record["review"])
            if policy_problem:
                raise sources.QueueRefused(f"settings {policy_problem}. Nothing was written")
        try:
            sources.write_settings_record(record)
        except OSError as error:
            raise sources.QueueRefused(f"couldn't write settings: {error}. Nothing was written") from error
        return sources.settings_view()
