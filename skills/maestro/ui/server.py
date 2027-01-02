"""maestro-ui: a local page over Maestro. Bound to 127.0.0.1 only. In loopback mode (the default) every API call
carries a per-run token; in tailnet mode (behind tailscale serve) every request carries the owner's tailnet login.

Reads: the open items, from maestro.db alone, as soon as it changes (#1511). `maestro status --json` when one of its
sources changes (maestro.db, which holds the queue, the inbox and the watch's snapshot; the names file, the train ledger
and facts, the sessions, each one's transcript), at most every REFRESH_GAP_SECONDS. Both at least every REFRESH_SECONDS,
the last good result kept with its age and error. Maestro's transcript tail every 3 s, maestro.db for relay
markers and when the watch last wrote, the names file, the release controller's cached facts (PR titles and descriptions, read
only). The page polls none of it (#253): one publisher builds what the page shows every 2 s, for every page at once,
and GET /api/events pushes it to each page as server-sent events when it changed, and nothing else but a heartbeat. Writes: the outbox, ui.json, the chat box's photo store (photos.py) and the one Rex write path
in sender.py. Unblock captures a selected blocked agent's terminal and records owner sends in ui-unblock.jsonl.
project_tools.py runs the commands the project lists as its tools and logs each run in ui-tools.jsonl (#1555).

The release controller's page calls `<mount>/api/...` on the same origin, the mount this server reads from the project
file (--project) and passes on in /api/state. In tailnet mode this server answers those calls itself: after its own
identity check, owner_forward.py sends each one to that project's controller over its owner socket, a file in the
project's state folder. It makes no HTTP request of any kind (tests/test_tailnet.py checks it).
"""

import argparse
import concurrent.futures
from contextvars import copy_context
import fcntl
import errno
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import socketserver
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, urlsplit

import chat
import data
import maestro_lib
import owner_forward
import photos
import page_service
import page_watchdog
import project_tools
import self_update
import trakker_restart
import trakker_start
import unblock
from maestro_core.writes import JoinWaitOwnerRefused
from sender import Outbox, Sender

DEFAULT_PORT = 8790
REFRESH_SECONDS = 30      # status and queue are read at least this often
REFRESH_GAP_SECONDS = 10  # and status, when a source changed, no sooner than this after the last: one costs seconds of CPU
IDLE_REFRESH_SECONDS = 300  # with no page connected, every this often whatever changed (#1299)
PAGE_GONE_SECONDS = 60       # no page is connected once no event stream has asked for events for this long
WATCH_SECONDS = 1         # how often the sources are looked at (a stat each)
CHAT_SECONDS = 3
VERSION_SECONDS = 3600    # how often a new Maestro version is looked for, where no Maestro project owns the checkout (#1650)
VERSION_LOOK_SECONDS = 60  # and how often the last look's age is read, so a restarted page keeps to the hour
PUBLISH_SECONDS = 2       # how often the publisher builds what the page shows and compares it with what it sent
HEARTBEAT_SECONDS = 15    # an event stream with nothing to send says so this often: a dead page's thread ends
RETRY_MS = 3000           # the browser's own wait before it reconnects a dropped stream
EVENTS_PATH = "/api/events"
MAESTRO_TIMEOUT_SECONDS = 120
READ_WATCHDOG_SECONDS = 60  # page reads stay watched; stuck reads restart after READ_WATCHDOG_SECONDS + GRACE
DISCOVERY_SECONDS = 2
MAX_BODY_BYTES = 512 * 1024  # #396: room for a paste of sender.PASTE_FILE_CHARS, 4 bytes a character at worst
OLD_LAST_FILE = "ui-last.json"  # what servers before #1306 saved (~550 KB, after every refresh): removed at start
STATIC_DIR = os.path.join(maestro_lib.UI_DIR, "static")
RELEASE_DIR = os.path.join(maestro_lib.UI_DIR, "release")
BUNDLE_MODES = ("static", "release")
DEFAULT_BUNDLE_MODE = "release"
STATIC_FILES = {"/": ("index.html", "text/html; charset=utf-8"),
                "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
                "/static/app.css": ("app.css", "text/css; charset=utf-8"),
                "/static/conductor.webp": ("conductor.webp", "image/webp")}


def read_bundle(mode=DEFAULT_BUNDLE_MODE):
    """Return app.js bytes for mode ('static' or 'release').

    In 'release' mode, serves only RELEASE_DIR/app.js (a regular non-empty file) and
    never falls back to STATIC_DIR/app.js or attempts a build.
    """
    if mode not in BUNDLE_MODES:
        raise ValueError(f"unknown bundle mode {mode!r}; expected one of {', '.join(BUNDLE_MODES)}")
    if mode == "release":
        path = os.path.join(RELEASE_DIR, "app.js")
        try:
            st = os.lstat(path)
        except FileNotFoundError as error:
            raise FileNotFoundError(
                f"missing release bundle at {path}; refusing to build or fall back to static/app.js"
            ) from error
        if not stat.S_ISREG(st.st_mode) or os.path.realpath(path) != os.path.join(os.path.realpath(RELEASE_DIR), "app.js"):
            raise OSError(f"release bundle at {path} is not a regular file")
        with open(path, "rb") as handle:
            data = handle.read()
        if not data:
            raise OSError(f"release bundle at {path} is empty")
        return data
    with open(os.path.join(STATIC_DIR, "app.js"), "rb") as handle:
        return handle.read()
TOKEN_HEADER = "X-Maestro-Token"
LOGIN_HEADER = "Tailscale-User-Login"  # set by tailscale serve, from the tailnet identity
MAX_FACTS_BYTES = 16 * 1024 * 1024
# Sent on every response, the refusals and http.server's own errors included (Handler.end_headers). The release
# controller shares this origin, so nothing inline and nothing from anywhere else may run here.
SECURITY_HEADERS = (
    ("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                                "img-src 'self'; media-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
                                "frame-ancestors 'none'"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Content-Type-Options", "nosniff"),
)

# A media response (GET /api/attachment/<id>) carries these instead: the file is never a document that can run anything.
MEDIA_SECURITY_HEADERS = (
    ("Content-Security-Policy", "sandbox; default-src 'none'"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Content-Type-Options", "nosniff"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)
# An HTML attachment (GET /api/attachment/<sha256>.html) opens as a working page (#1666): no CSP so its own styles,
# scripts and external libraries (e.g. a chart CDN) run freely.
HTML_ATTACHMENT_HEADERS = (
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Content-Type-Options", "nosniff"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)
MEDIA_PREFIX = "/api/attachment/"
# The chat box's uploads (#219, #1387): POST PHOTO_UPLOAD takes one file's raw bytes (and optional URL-encoded
# X-Maestro-Filename); images are converted and stored as <sha256>.<jpg|png>, other files raw as <sha256>-<safe_name>.
# GET PHOTO_PREFIX<id> serves images inline and non-image files strictly as downloads (attachment, octet-stream, nosniff).
# A loopback URL is signed as "photo/<id>", so an attachment's signature never opens a chat upload.
PHOTO_UPLOAD = "/api/photo"
INITIATIVE_ATTACHMENT_UPLOAD = "/api/initiative/attachment"
PHOTO_PREFIX = "/api/photo/"
NAME_IMAGE_PREFIX = "/api/name-image/"
NAME_IMAGE_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.(?:png|gif)")
NAME_IMAGE_LIMIT = 256 * 1024
MEDIA_CACHE = "private, max-age=3600"
MEDIA_CHUNK_BYTES = 256 * 1024
# The window bin/maestro's detect_type reads at attach (ATTACHMENT_HEAD_BYTES; a test pins them equal). A WebM's DocType
# can follow kilobytes of EBML Void padding, so a shorter read would refuse a file attach accepted.
MAGIC_HEAD_BYTES = 64 * 1024
# Loopback mode: a media URL carries ?exp=<unix>&sig=<hmac>, since an <img> or <video> can't send X-Maestro-Token. exp
# is an hour boundary 1 to 2 hours ahead, so a URL stays the same for an hour (the browser's cache works) and one handed
# out just before a boundary still has an hour left for a video's Range requests.
SIGN_WINDOW_SECONDS = 3600
SIGN_MAX_AHEAD_SECONDS = 3 * SIGN_WINDOW_SECONDS
ATTACHMENT_REFRESH_SECONDS = 30
ATTACHMENT_TIMEOUT_SECONDS = 60
MAX_ATTACHMENT_FETCHES = 3      # per pass of the refresher
MAX_WANTED_SESSIONS = 8         # sessions whose rows are kept fresh: the ones a page asked for lately
WANTED_SECONDS = 600
ATTACHMENT_STALE_SECONDS = 600  # a prune changes no status key, so rows are read again at least this often
SESSION_ARG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")  # never starts with "-": no flag rides in

# The release controller's mount on this origin (tailscale serve's --set-path): the page builds every controller URL from
# it, and this server never calls it. From the project file's page_mount (--project; the release code's default when
# the file has none) or --train-mount. A mount that doesn't match gives the page no controller and says why.
TRAIN_MOUNT_PATTERN = r"^/train/[a-z0-9][a-z0-9-]{0,40}$"
from train_lib.project import DEFAULT_PAGE_MOUNT as TRAIN_MOUNT_DEFAULT  # noqa: E402
TRAIN_API_PATTERN = r"/train/([a-z0-9][a-z0-9-]{0,40})/api/([a-z-]{1,20})"  # a controller call: (project, route)
PROJECT_NAME = maestro_lib.PROJECT_NAME  # bin/maestro's and release's project names
MAX_PROJECT_BYTES = 1024 * 1024
# A project name that is a first path segment this server routes (its files, its API, media) or the controller's mount:
# with the mount stripped, /<name>/... would land on those routes, so no page may be served under it.
RESERVED_PROJECT_NAMES = frozenset([path.split("/")[1] for path in STATIC_FILES if path != "/"]
                                   + [MEDIA_PREFIX.split("/")[1], TRAIN_MOUNT_DEFAULT.format(name="x").split("/")[1]])
NO_MOUNT = "no release controller mount: maestro-ui was started without --project NAME or --train-mount PATH"

# #285: the page's writes on the owner's tap run in-process through maestro_core with the owner key verified privately.
ENGAGEMENT_ID = re.compile(r"^e[1-9][0-9]{0,8}$")
TASK_ID = re.compile(r"^(e[1-9][0-9]{0,8})\.t[1-9][0-9]{0,8}$")
# #1083: a kept board read older than this that lacks the task the page asks for is read again.
TASK_REREAD_SECONDS = 2
TASK_STATE = re.compile(r"^[a-z_]{1,40}$")
ENGAGEMENT_REV = re.compile(r"^[0-9a-f]{16}$")
NOTE_ID = re.compile(r"^e[1-9][0-9]{0,8}\.n[1-9][0-9]{0,8}$")
MAX_NOTE_TEXT = 8 * 1024
OWNER_WRITE_TIMEOUT_SECONDS = 120  # an assembly reads the board once
OPEN_ITEMS_ANSWER_TIMEOUT_SECONDS = 25  # strictly below the browser's 30s answer timeout (#1200 PR 6)
ATTACHMENT_REMOVE_TIMEOUT_SECONDS = 60
# The id card's reads run off the request thread and share an in-flight read for the same arguments.
ID_READ_SECONDS = 30
GITHUB_PREVIEW_SECONDS = 300
ID_READ_TIMEOUT_SECONDS = 30
INTERACTIVE_WORKERS = 2
INTERACTIVE_PENDING = 4
BACKGROUND_READ_WORKERS = 2
BACKGROUND_READ_PENDING = 2
BULK_WORKERS = 1
BULK_PENDING = 2
MUTATION_WORKERS = 1
MUTATION_PENDING = 2
# #400: a PR's description for the ≡ overlay when nothing has it cached: one `maestro pr-body` per PR, off the request
# thread, kept for the server's life; a failed read is kept too and tried again only after PR_BODY_RETRY_SECONDS.
PR_BODY_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*#[1-9][0-9]{0,8}$")
PR_BODY_TIMEOUT_SECONDS = 20
PR_BODY_RETRY_SECONDS = 300
STATS_CACHE_SECONDS = 25
STATS_FAIL_CACHE_SECONDS = 15
STATS_TIMEOUT_SECONDS = 60
STATS_MAX_CACHE = 24
STATS_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STATS_RUNTIMES = frozenset(("all", "claude", "codex", "gemini"))
STATS_ROLES = frozenset(("all", "worker", "coordinator"))
STATS_PROVIDERS = frozenset(("all", "anthropic", "openai", "google", "other"))
STATS_MODEL_RE = re.compile(r"^(?:all|[A-Za-z0-9._:@/-]{1,128})$")


class PoolSaturated(RuntimeError):
    """Transient capacity refusal when a bounded page worker pool has no free slots."""


def ref_body_slot(ref, *, reader=None):
    """One `ref-body` read as a kept slot: ok with its title, link and description, or failed with why."""
    if reader is not None:
        parsed, error = reader(ref)
    else:
        parsed, error = page_ref_body(maestro_lib.project(), ref, time.monotonic() + PR_BODY_TIMEOUT_SECONDS)
    error = error or (parsed or {}).get("error") or ("not found" if (parsed or {}).get("kind") == "not_found" else None)
    if error:
        return {"state": "failed", "error": str(error)[:300]}
    body, clipped = data.clip_body(parsed.get("body"))
    try:
        title = maestro_lib.clean(parsed["title"]) if isinstance(parsed.get("title"), str) else None
    except maestro_lib.BorrowMissing:
        title = None
    return {"state": "ok", "title": title, "url": data.pr_url(parsed.get("url")), "body": body, "body_clipped": clipped}


# The routes get() and post() answer, so a timed run (#776) is named only by one of them: a caller's own path text is
# never kept. A test checks this against their dispatch.
API_ROUTES = frozenset(("/api/open-items/source", "/api/open-items/history", "/api/open-items/answer",
                        "/api/state", "/api/attachments", "/api/pr-body",
                        "/api/stats", "/api/id", "/api/engagement", "/api/chat",
                        "/api/send", "/api/cancel", "/api/engagement/note", "/api/initiative", "/api/initiative/note",
                        INITIATIVE_ATTACHMENT_UPLOAD, "/api/initiative/attachment/remove",
                        "/api/unblock", "/api/urgent/seen", "/api/chat/seen", "/api/writes/dismiss",
                        "/api/settings", "/api/trakker/restart", "/api/trakker/restart/dismiss", "/api/trakker/start",
                        "/api/self-update", "/api/self-update/dismiss", "/api/tools/run", "/api/limits/refresh", PHOTO_UPLOAD))


def api_timing_path(method, path):
    """The timed run (#776) an API answer is, or None for one that isn't timed: the page and its static files, and the
    event stream, which lasts as long as the page is open. A path's own ids are left out, so each route is one path,
    and any path that isn't a route is one path too."""
    if path == EVENTS_PATH:
        return None
    train = re.fullmatch(TRAIN_API_PATTERN, path)
    if train:
        route = train.group(2)
        return f"ui:{method} controller {route if route in owner_forward.ROUTES else '?'}"
    for prefix in (MEDIA_PREFIX, PHOTO_PREFIX, NAME_IMAGE_PREFIX):
        if path.startswith(prefix):
            return f"ui:{method} {prefix}*"
    if not path.startswith("/api/"):
        return None
    return f"ui:{method} {path if path in API_ROUTES else '/api/?'}"


def status_dependencies():
    # Load the same trusted modules in the restart preflight and on the status lane.
    import maestro_cli
    from maestro_core import operations
    return operations.page_status, maestro_cli


def page_status(project, deadline):
    read, sources = status_dependencies()
    return read(sources, project, deadline)


def initiative_dependencies():
    import maestro_cli
    from maestro_core import operations
    return operations.page_initiative_detail, maestro_cli


def page_initiative_detail(project, slug, cache, deadline, submit=None, record_timing=None):
    read, sources = initiative_dependencies()
    return read(sources, project, slug, cache, deadline, submit=submit, record_timing=record_timing)


def page_queue(project, deadline, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_queue(maestro_cli, project, deadline, record_timing=record_timing)


def page_item(project, item_id, cache, deadline, submit=None, flight_scope=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_item(
        maestro_cli, project, item_id, cache, deadline,
        submit=submit, flight_scope=flight_scope, record_timing=record_timing,
    )


def page_board(project, only, everything, deadline, submit=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_board(maestro_cli, project, only, everything, deadline, submit=submit, record_timing=record_timing)


def page_session_attachments(project, session_id, cache, deadline, submit=None, flight_scope=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_session_attachments(
        maestro_cli, project, session_id, cache, deadline,
        submit=submit, flight_scope=flight_scope, record_timing=record_timing,
    )


def page_ref_body(project, ref, deadline, submit=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_ref_body(
        maestro_cli, project, ref, deadline, submit=submit, record_timing=record_timing
    )


def page_stats(
    project,
    *,
    days=7,
    since=None,
    until=None,
    all_time=False,
    runtime_filter="all",
    role_filter="all",
    provider_filter="all",
    model_filter="all",
    deadline=None,
    submit=None,
    record_timing=None,
):
    import maestro_cli
    from maestro_core import operations
    return operations.page_stats(
        maestro_cli,
        project,
        days=days,
        since=since,
        until=until,
        all_time=all_time,
        runtime_filter=runtime_filter,
        role_filter=role_filter,
        provider_filter=provider_filter,
        model_filter=model_filter,
        deadline=deadline,
        submit=submit,
        record_timing=record_timing,
    )


def page_initiative_note(project, slug, text, *, reply=None, owner_key=None, deadline=None, submit=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_initiative_note(
        maestro_cli,
        project,
        slug,
        text,
        reply=reply,
        owner_key=owner_key,
        deadline=deadline,
        submit=submit,
        record_timing=record_timing,
    )


def page_engagement_note(project, eid, text, *, reply=None, owner_key=None, deadline=None, submit=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_engagement_note(
        maestro_cli,
        project,
        eid,
        text,
        reply=reply,
        owner_key=owner_key,
        deadline=deadline,
        submit=submit,
        record_timing=record_timing,
    )


def page_initiative_attachment_pin(
    project,
    path,
    slug,
    *,
    caption=None,
    title=None,
    filename=None,
    owner_key=None,
    deadline=None,
    submit=None,
    record_timing=None,
):
    import maestro_cli
    from maestro_core import operations
    return operations.page_initiative_attachment_pin(
        maestro_cli,
        project,
        path,
        slug,
        caption=caption,
        title=title,
        filename=filename,
        owner_key=owner_key,
        deadline=deadline,
        submit=submit,
        record_timing=record_timing,
    )


def page_initiative_attachment_remove(
    project, att_id, slug, *, owner_key=None, deadline=None, submit=None, record_timing=None
):
    import maestro_cli
    from maestro_core import operations
    return operations.page_initiative_attachment_remove(
        maestro_cli,
        project,
        att_id,
        slug,
        owner_key=owner_key,
        deadline=deadline,
        submit=submit,
        record_timing=record_timing,
    )


def page_open_items_source(project, target, deadline, *, submit=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_open_items_source(
        maestro_cli,
        project,
        target,
        deadline,
        submit=submit,
        record_timing=record_timing,
    )


def page_open_items_history(project, offset, deadline, *, submit=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_open_items_history(
        maestro_cli,
        project,
        offset,
        deadline,
        submit=submit,
        record_timing=record_timing,
    )


OPEN_ITEMS_ANSWER_FIELDS = frozenset(("response", "item", "batch", "revision", "choice", "words"))
OPEN_ITEMS_ANSWER_BATCH_LIMIT = 100


def valid_open_items_answer_body(body):
    if "answers" in body:
        if set(body) != {"answers"}:
            return False
        entries = body["answers"]
        if not isinstance(entries, list) or not entries or len(entries) > OPEN_ITEMS_ANSWER_BATCH_LIMIT:
            return False
        seen_items, seen_responses = set(), set()
        for entry in entries:
            if (not isinstance(entry, dict)
                    or set(entry) != OPEN_ITEMS_ANSWER_FIELDS
                    or not all(isinstance(entry[k], str) for k in OPEN_ITEMS_ANSWER_FIELDS)):
                return False
            if entry["item"] in seen_items or entry["response"] in seen_responses:
                return False
            seen_items.add(entry["item"])
            seen_responses.add(entry["response"])
        return True
    return set(body) == OPEN_ITEMS_ANSWER_FIELDS and all(isinstance(body[k], str) for k in OPEN_ITEMS_ANSWER_FIELDS)


def page_open_items_answer(project, payload, *, owner_key=None, deadline=None, submit=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_open_items_answer(
        maestro_cli,
        project,
        payload,
        owner_key=owner_key,
        deadline=deadline,
        submit=submit,
        record_timing=record_timing,
    )


def page_settings(project, deadline, *, submit=None, record_timing=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_settings(
        maestro_cli,
        project,
        deadline,
        submit=submit,
        record_timing=record_timing,
    )


def page_save_settings(project, payload, *, owner_key=None, login=None, deadline=None, submit=None, record_timing=None,
                       running=None):
    import maestro_cli
    from maestro_core import operations
    return operations.page_save_settings(
        maestro_cli,
        project,
        payload,
        owner_key=owner_key,
        login=login,
        deadline=deadline,
        submit=submit,
        record_timing=record_timing,
        running=running,
    )


def read_store_meta(key):
    """Read one value without creating or upgrading the store."""
    path = maestro_lib.store_path()
    if not os.path.exists(path):
        return None
    conn = sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro", uri=True, timeout=1)
    try:
        # Match the CLI store reader. A refused first write can leave a file without any tables.
        if key == "version" and not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
            return None
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def watch_written_time():
    """When the watch last wrote its snapshot, as epoch seconds, or None."""
    try:
        return datetime.strptime(read_store_meta("watch_written_at"), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except (sqlite3.Error, TypeError, ValueError):
        return None


def sign_media(token, attachment_id, exp):
    return hmac.new(token.encode("utf-8"), f"{attachment_id}|{exp}".encode("utf-8"), hashlib.sha256).hexdigest()


def media_exp(now=None):
    """The hour boundary 1 to 2 hours ahead: the same for every URL handed out within one hour."""
    now = int(time.time() if now is None else now)
    return (now // SIGN_WINDOW_SECONDS + 2) * SIGN_WINDOW_SECONDS


def media_query(token, attachment_id, now=None):
    exp = media_exp(now)
    return f"exp={exp}&sig={sign_media(token, attachment_id, exp)}"


def media_sig_ok(path, query, token, now=None):
    """True when a loopback media URL's exp and sig are this server's for exactly this id and not expired."""
    if path.startswith(PHOTO_PREFIX):
        attachment_id = "photo/" + path[len(PHOTO_PREFIX):]
    elif path.startswith(NAME_IMAGE_PREFIX):
        attachment_id = "name-image/" + path[len(NAME_IMAGE_PREFIX):]
    elif path.startswith(MEDIA_PREFIX):
        attachment_id = path[len(MEDIA_PREFIX):]
    else:
        return False
    fields = parse_qs(query or "", keep_blank_values=True)
    exps, sigs = fields.get("exp") or [], fields.get("sig") or []
    if len(exps) != 1 or len(sigs) != 1 or not re.fullmatch(r"[0-9]{1,12}", exps[0]):
        return False
    exp = int(exps[0])
    now = int(time.time() if now is None else now)
    if exp <= now or exp - now > SIGN_MAX_AHEAD_SECONDS:
        return False
    return hmac.compare_digest(sigs[0].encode("utf-8", "replace"), sign_media(token, attachment_id, exp).encode("utf-8"))


def events_token_ok(path, query, token):
    """True for GET /api/events?t=TOKEN with this server's token (loopback mode): an EventSource can't send
    X-Maestro-Token, so the page's stream carries it in its query. No other route takes it there."""
    if path != EVENTS_PATH:
        return False
    given = parse_qs(query or "", keep_blank_values=True).get("t") or []
    return len(given) == 1 and hmac.compare_digest(given[0].encode("utf-8", "replace"), token.encode("utf-8"))


def steady(value, now, aged=False):
    """The view as it stands still: `now` left out, and each age (ages, age, *_age) as the moment it counts from, now
    (the view's own, as a Unix time) less the age. An age counting on is no change, since the page counts it on itself
    from when the view came; an age that starts again (the watch's snapshot written, a transcript touched) is one."""
    if isinstance(value, dict):
        return {k: steady(v, now, aged or k in ("ages", "age") or k.endswith("_age")) for k, v in value.items() if k != "now"}
    if isinstance(value, list):
        return [steady(v, now, aged) for v in value]
    if aged and isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(now - value, 3)
    return value


def iso_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- Security

class Tailnet:
    """Tailnet mode: the owner's tailnet login and the host names tailscale serve publishes this page under. A host
    given with a port must match the whole Host value; one without matches its host name, as bin/train's does."""

    def __init__(self, owner, hosts, public_port=None):
        self.owner = owner
        self.hosts = tuple(h.lower() for h in hosts)
        self.public_port = public_port  # the HTTPS port tailscale serve publishes on; only for the advertised URL

    def allows(self, name, netloc):
        return any(spec == netloc if ":" in spec else spec == name for spec in self.hosts)

    def url_problem(self):
        """Why the page's address can't be told, or None. The port comes from --public-port, else from the first
        --host's own port; with neither the URL would silently mean 443. Both, and different, is refused too: every
        request would then carry a Host the check refuses."""
        name, netloc = header_host(self.hosts[0])
        carried = urlsplit("//" + netloc).port if name else None
        if self.public_port is None and carried is None:
            return ("tailnet mode needs --public-port N (the HTTPS port tailscale serve publishes on), "
                    "or a first --host with its :PORT")
        if self.public_port is not None and carried is not None and carried != self.public_port:
            return f"--public-port {self.public_port} and --host {self.hosts[0]} name different ports"
        return None

    def url(self):
        """The address tailscale serve publishes the page at, or None (url_problem says why). Host matching never
        reads this: it's what's printed, written to ui.json and opened by --open."""
        if self.url_problem():
            return None
        name, netloc = header_host(self.hosts[0])
        port = self.public_port if self.public_port is not None else urlsplit("//" + netloc).port
        return f"https://{name}/" if port == 443 else f"https://{name}:{port}/"


def header_values(headers, name):
    """Every value of a header: a request's headers can repeat one, and a repeat is refused, never picked from."""
    get_all = getattr(headers, "get_all", None)
    if get_all is not None:
        return list(get_all(name) or [])
    value = headers.get(name)
    return [] if value is None else [value]


def header_host(value):
    """The lowercased hostname and the whole host:port of a Host value, or (None, None). Once bin/train's, before its HTTP server went."""
    if not value or not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", value):
        return None, None
    try:
        parts = urlsplit(f"//{value}")
        name, _ = parts.hostname, parts.port
    except ValueError:
        return None, None
    return (name.lower(), value.lower()) if name else (None, None)


def tailnet_problem(method, headers, tailnet):
    """(status, reason) to refuse, or None: the owner check the controller's HTTP server once made (its Origin required for a
    write), on every request, the page's GETs included.
    Exactly one Host, an allowed one; exactly one Tailscale-User-Login, the owner's; and for a POST (or any request
    that carries one) exactly one Origin whose host:port is the Host's. tailscale serve sets the login header from the
    tailnet identity; anything that can reach 127.0.0.1 directly could forge it (see README, Security)."""
    hosts = header_values(headers, "Host")
    if len(hosts) != 1:
        return 421, "refused: expected one Host header"
    name, netloc = header_host(hosts[0])
    if name is None or not tailnet.allows(name, netloc):
        return 421, "refused: that Host isn't served here"
    logins = header_values(headers, LOGIN_HEADER)
    if len(logins) != 1 or logins[0] != tailnet.owner:
        return 403, "refused: not signed in as the owner"
    origins = header_values(headers, "Origin")
    if method == "POST" or origins:
        if len(origins) != 1:
            return 403, "refused: expected one Origin header"
        try:
            origin = urlsplit(origins[0])
            origin_netloc = origin.netloc.lower()
        except ValueError:
            return 403, "refused: bad Origin"
        if origin.scheme not in ("http", "https") or origin_netloc != netloc:
            return 403, "refused: Origin doesn't match Host"
    return None


def request_problem(method, path, headers, token, port, tailnet=None, query=""):
    """(status, reason) to refuse, or None.

    Loopback mode (tailnet None): Host must be this server (DNS rebinding); an Origin, when there is one, must be the
    page's own, and a POST must carry one; every /api/ call needs the token. Tailnet mode: `tailnet_problem` instead,
    and no token. Both: Sec-Fetch-Site must not be cross-site; a POST needs a JSON body within the size cap.
    A loopback GET under MEDIA_PREFIX may carry a signed query (media_sig_ok) in place of the token header."""
    if tailnet is not None:
        problem = tailnet_problem(method, headers, tailnet)
        if problem:
            return problem
        return common_problem(method, path, headers, tailnet_mode=True)
    own_host = f"127.0.0.1:{port}"
    own_origin = f"http://{own_host}"
    if headers.get("Host") != own_host:
        return 421, "wrong Host"
    origin = headers.get("Origin")
    if origin is not None and origin != own_origin:
        return 403, "cross-origin request"
    return common_problem(method, path, headers, token=token, origin=origin, query=query)


def common_problem(method, path, headers, token=None, origin=None, tailnet_mode=False, query=""):
    site = headers.get("Sec-Fetch-Site")
    if site is not None and site not in ("same-origin", "none"):
        return 403, "cross-site request"
    if method not in ("GET", "POST"):
        return 405, "method not allowed"
    if not tailnet_mode and path.startswith("/api/"):
        given = headers.get(TOKEN_HEADER) or ""
        signed = method == "GET" and (media_sig_ok(path, query, token) or events_token_ok(path, query, token))
        if not signed and not hmac.compare_digest(given.encode("utf-8", "replace"), token.encode("utf-8")):
            return 401, "missing or wrong token"
    if method == "POST":
        if not (path.startswith("/api/") or (tailnet_mode and re.fullmatch(TRAIN_API_PATTERN, path))):
            return 405, "method not allowed"
        if not tailnet_mode and origin is None:
            return 403, "a POST must carry its Origin"
        # A file upload is its raw bytes, under its own cap, judged from Content-Length first.
        if path in (PHOTO_UPLOAD, INITIATIVE_ATTACHMENT_UPLOAD):
            wanted, cap = "application/octet-stream", photos.MAX_UPLOAD_BYTES
            bad_type = "a file's bytes only"
            too_big = f"a file can be at most {cap // (1024 * 1024)} MB"
        else:
            wanted, cap = "application/json", MAX_BODY_BYTES
            bad_type = "JSON only"
            too_big = "body too large"
        if not (headers.get("Content-Type") or "").split(";")[0].strip() == wanted:
            return 415, bad_type
        try:
            length = int(headers.get("Content-Length") or "")
        except ValueError:
            return 411, "Content-Length required"
        if length < 0 or length > cap:
            return 413, too_big
    return None


# ---- Attachments: the media route's guards, in order

class MediaRefused(Exception):
    def __init__(self, status, body):
        super().__init__(body.get("error"))
        self.status = status
        self.body = body


def inside(path, directory):
    """True when path is strictly inside directory. Both are realpaths."""
    try:
        return path != directory and os.path.commonpath([path, directory]) == directory
    except ValueError:
        return False


def open_attachment(attachment_id):
    """(fd, size, mime) for an attachment the page may show, or raises MediaRefused. The guards, all of them, in order:
    the id matches the regex; bin/maestro has the optional names; attachment_path (which answers only for an id an index
    row holds) gives a path; its realpath is inside the store's realpath; it opens with O_NOFOLLOW (a symlink is
    refused, never followed) as a regular, non-empty file; its first bytes are, by bin/maestro's detect_type, the type
    its id names. The mime is the extension's, which is the row's (bin/maestro refuses a row whose mime differs)."""
    match = data.ATTACHMENT_ID_RE.match(attachment_id) if isinstance(attachment_id, str) else None
    if not match:
        raise MediaRefused(404, {"error": "not found"})
    if not maestro_lib.attachments_available():
        raise MediaRefused(404, {"error": "not found"})
    path = maestro_lib.attachment_path(attachment_id)
    if not isinstance(path, str) or not path:
        raise MediaRefused(404, {"error": "not found"})
    store = os.path.realpath(maestro_lib.attachments_dir())
    if not inside(os.path.realpath(path), store):
        raise MediaRefused(404, {"error": "not found"})
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        raise MediaRefused(404, {"error": "removed", "present": False})
    except OSError:
        raise MediaRefused(404, {"error": "not found"})
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise MediaRefused(404, {"error": "not found"})
        ext = match.group(1)
        if maestro_lib.detect_type(os.pread(fd, MAGIC_HEAD_BYTES, 0)) != ext:
            raise MediaRefused(404, {"error": f"not served: its bytes aren't a {ext}"})
    except BaseException:
        os.close(fd)
        raise
    return fd, info.st_size, data.MEDIA_TYPES[ext][1]


def open_photo(photo_id):
    """(fd, size, mime) for a stored chat photo or file, or raises MediaRefused. Image ids (PHOTO_ID_RE) verify their
    magic bytes and serve their image MIME inline; non-image file ids (FILE_ID_RE) always serve as
    application/octet-stream (with attachment disposition in media_disposition), never inline."""
    is_photo = photos.is_photo_id(photo_id)
    if not (is_photo or photos.is_file_id(photo_id)):
        raise MediaRefused(404, {"error": "not found"})
    try:
        fd = os.open(os.path.join(photos.store_real(), photo_id),
                     os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        raise MediaRefused(404, {"error": "removed", "present": False})
    except OSError:
        raise MediaRefused(404, {"error": "not found"})
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise MediaRefused(404, {"error": "not found"})
        if is_photo:
            ext = photo_id.rsplit(".", 1)[1]
            if photos.sniff(os.pread(fd, 16, 0)) != ext:
                raise MediaRefused(404, {"error": "not found"})
            mime = photos.MIME[ext]
        else:
            mime = "application/octet-stream"
    except BaseException:
        os.close(fd)
        raise
    return fd, info.st_size, mime


def open_portrait(folder, filename, *, dir_fd=None):
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= NAME_IMAGE_LIMIT
                or photos.sniff(os.pread(fd, 16, 0)) != filename[-3:]):
            raise MediaRefused(404, {"error": "not found"})
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def open_name_image(filename):
    if not NAME_IMAGE_FILE.fullmatch(filename):
        raise MediaRefused(404, {"error": "not found"})
    try:
        home = os.open(maestro_lib.home(), os.O_RDONLY | os.O_DIRECTORY)
        try:
            user_dir = os.open(".maestro", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home)
        finally:
            os.close(home)
        try:
            return open_portrait("name-images", filename, dir_fd=user_dir)
        finally:
            os.close(user_dir)
    except (MediaRefused, OSError):
        raise MediaRefused(404, {"error": "not found"}) from None


def media_disposition(attachment_id):
    """Content-Disposition for a served attachment, photo, or chat file. Non-image chat files (FILE_ID_RE) are always
    served as downloads (attachment) so HTML, SVG, and scripts never render on the page's origin. Images stay inline;
    agent-attached documents stay inline under MEDIA_SECURITY_HEADERS' sandbox CSP."""
    name = photos.file_name(attachment_id)
    if name is not None:
        return f'attachment; filename="{name}"'
    ext = attachment_id.rsplit(".", 1)[1]
    if data.MEDIA_TYPES[ext][0] != "document":
        return "inline"
    return f'inline; filename="attachment-{attachment_id[:12]}.{ext}"'


def parse_range(value, size):
    """None for the whole file (no Range, or one this server ignores: not bytes, several ranges, malformed), (start,
    end) inclusive for one satisfiable range, or "unsatisfiable"."""
    if not value:
        return None
    match = re.fullmatch(r"\s*bytes\s*=\s*([0-9]*)\s*-\s*([0-9]*)\s*", value)
    if not match or (not match.group(1) and not match.group(2)):
        return None
    first, last = match.group(1), match.group(2)
    if not first:
        suffix = int(last)
        if suffix == 0:
            return "unsatisfiable"
        return max(0, size - suffix), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if last and end < start:
        return None
    if start >= size:
        return "unsatisfiable"
    return start, min(end, size - 1)


def mount_problem(mount):
    """None for a mount the page may build controller URLs from, else why not. fullmatch: `$` alone would let a
    trailing new line through."""
    if isinstance(mount, str) and re.fullmatch(TRAIN_MOUNT_PATTERN, mount):
        return None
    return f"the release controller mount {json.dumps(mount)} doesn't match {TRAIN_MOUNT_PATTERN}"


def train_mount(project=None, mount=None):
    """(mount, None) or (None, why there's no controller). Reads only the project file's page_mount."""
    if mount is not None:
        problem = mount_problem(mount)
        return (None, f"--train-mount: {problem}") if problem else (mount, None)
    if project is None:
        return None, NO_MOUNT
    if not PROJECT_NAME.fullmatch(project):
        return None, f"--project {json.dumps(project)} isn't a project name"
    path = maestro_lib.train_project_file(project)
    data, problem = train_project_data(path)
    return (None, problem) if problem else project_mount(project, path, data)


def train_project_data(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_PROJECT_BYTES + 1)
    except OSError as error:
        return None, f"can't read {path}: {error.strerror or error}"
    if len(raw) > MAX_PROJECT_BYTES:
        return None, f"{path} is over {MAX_PROJECT_BYTES} bytes"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        return None, f"{path} isn't JSON: {error}"
    if not isinstance(data, dict):
        return None, f"{path} isn't a JSON object"
    return data, None


def project_mount(project, path, data):
    found = data.get("page_mount")
    if found is None:
        found = TRAIN_MOUNT_DEFAULT.format(name=project)
    problem = mount_problem(found)
    return (None, f"{path}: page_mount: {problem}") if problem else (found, None)


def live_train_mount():
    """The release project explicitly configured with the installed Maestro deploy hook.
    Agent roots describe worker folders, not deployment. Never execute project hooks here."""
    checkout = maestro_lib.live_checkout_resolved_fn()
    path = checkout() if checkout else None
    if not path:
        return None
    installed = os.path.join(path, "project", "maestro-hook")
    mounts, owners = [], []
    for name in project_names():
        file = maestro_lib.train_project_file(name)
        data, _ = train_project_data(file)
        if data is None:
            continue
        mount, _ = project_mount(name, file, data)
        mounts.append(mount)
        hook = data.get("hook")
        if isinstance(hook, str) and hook:
            try:
                if os.path.samefile(os.path.join(os.path.dirname(file), os.path.expanduser(hook)), installed):
                    owners.append(mount)
            except (OSError, ValueError):
                continue
    return owners[0] if len(owners) == 1 and mounts.count(owners[0]) == 1 else None


def mount_state(segment):
    """(state folder, owner login) of the release project whose page_mount ends in this segment, or None: the project
    named for it by its file, not by the segment, since a mount needn't carry its project's name. Two projects on one
    mount are none: a write goes to neither."""
    found = [name for name in project_names() if train_mount(name)[0] == TRAIN_MOUNT_DEFAULT.format(name=segment)]
    return maestro_lib.release_project(found[0]) if len(found) == 1 else None


def project_names():
    """Every release project with a project file, by folder name: the switcher's links, read again for each state so a
    new project shows with no restart (#1563). Names that aren't project names are skipped. Nothing else of another
    project is read."""
    try:
        names = os.listdir(maestro_lib.train_projects_dir())
    except OSError:
        return []
    return sorted(n for n in names if PROJECT_NAME.fullmatch(n) and n not in RESERVED_PROJECT_NAMES
                  and os.path.isfile(maestro_lib.train_project_file(n)))


def route_path(path, prefix):
    """(the path the guard and the routes see, a redirect or None). `tailscale serve --set-path /<project>` may hand the
    path on with its mount or without it, so both are served: `/<project>/...` loses the prefix once, exactly; anything
    else is looked up as it came. `/<project>` alone is the page, redirected to `/<project>/` so the page's URLs resolve
    under it."""
    if prefix:
        if path == prefix:
            return "/", prefix + "/"
        if path.startswith(prefix + "/"):
            return path[len(prefix):], None
    return path, None


def own_path(raw, prefix, project, tailnet):
    """Whether a page of a service's (#1658) answers this path, as it came: / (the first project's page), its own prefix's,
    or a call to its own controller, which only a tailnet page makes."""
    call = re.fullmatch(TRAIN_API_PATTERN, route_path(raw, prefix)[0])
    if call:
        return tailnet is not None and train_mount(project)[0] == TRAIN_MOUNT_DEFAULT.format(name=call[1])
    return raw in ("/", prefix) or raw.startswith(prefix + "/")


def served_projects():
    """What a page service serves (#1658): (every project's name, {page_mount: name}), or None when the list can't be read.
    A mount two projects name is neither's, as for mount_state."""
    try:
        os.listdir(maestro_lib.train_projects_dir())
    except FileNotFoundError:
        return [], {}
    except OSError:
        return None
    names = project_names()
    mounts = [(train_mount(name)[0], name) for name in names]
    every = [mount for mount, _ in mounts]
    return names, {mount: name for mount, name in mounts if mount and every.count(mount) == 1}


def page_html(prefix):
    """index.html, its own files under the prefix and the prefix on <body data-base>, where app.js reads it."""
    with open(os.path.join(STATIC_DIR, "index.html"), "rb") as handle:
        raw = handle.read()
    if not prefix:
        return raw
    base = prefix.encode("ascii")  # a project name: [A-Za-z0-9_-] only
    raw = raw.replace(b'="/static/', b'="' + base + b'/static/')
    return raw.replace(b'data-base=""', b'data-base="' + base + b'"', 1)


# ---- State held by the server

class App:
    def __init__(self, maestro_override=None, token=None, port=DEFAULT_PORT, sender_interval=2.0, tailnet=None,
                 train_mount=None, train_mount_problem=NO_MOUNT, project=None, scratch_page=None,
                 bundle_mode=None, shared=False):
        self.shared = shared  # one of a page service's (#1658): it answers its own project's paths only
        self.bundle_mode = bundle_mode or os.environ.get("MAESTRO_UI_BUNDLE_MODE") or DEFAULT_BUNDLE_MODE
        self.supervisor_pid = os.getpid()
        self.status_project = project or maestro_lib.project()
        self.status_thread = None
        self._initiative_cache = None
        self._interactive_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=INTERACTIVE_WORKERS, thread_name_prefix="interactive"
        )
        self._interactive_slots = threading.Semaphore(INTERACTIVE_WORKERS + INTERACTIVE_PENDING)
        self._interactive_lock = threading.Lock()
        self._interactive_inflight = {}
        self._background_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=BACKGROUND_READ_WORKERS, thread_name_prefix="background"
        )
        self._background_slots = threading.Semaphore(BACKGROUND_READ_WORKERS + BACKGROUND_READ_PENDING)
        self._background_lock = threading.Lock()
        self._background_inflight = {}
        self._bulk_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=BULK_WORKERS, thread_name_prefix="bulk"
        )
        self._bulk_slots = threading.Semaphore(BULK_WORKERS + BULK_PENDING)
        self._bulk_lock = threading.Lock()
        self._bulk_inflight = {}
        self._timing_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="timing")
        self._timing_slots = threading.Semaphore(16)
        self._mutation_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=MUTATION_WORKERS, thread_name_prefix="mutation"
        )
        self._mutation_slots = threading.Semaphore(MUTATION_WORKERS + MUTATION_PENDING)
        self.last_pulse = 0.0
        self.jobs = page_watchdog.Jobs()
        self.published_at = time.monotonic()
        self.token = token or secrets.token_urlsafe(32)
        self.port = port
        self.tailnet = tailnet  # None: loopback mode, the token
        # Tailnet mode with --project: the page is published at /<project>/ (tailscale serve --set-path), and the
        # switcher links to every project's. Loopback mode keeps the page at / and shows no switcher: another project's
        # page is on another port there.
        self.project = project
        self.prefix = "/" + project if (tailnet is not None or shared) and project is not None else None
        # The page's to call, never this server's: passed on in /api/state, and only a mount that passes mount_problem.
        self.train_mount = train_mount if train_mount is not None and mount_problem(train_mount) is None else None
        self.live_train_mount = live_train_mount() if tailnet else None
        self.train_mount_problem = None if self.train_mount else (train_mount_problem or NO_MOUNT)
        self.facts = {"key": None, "view": {}}  # facts-latest.json, re-read when its mtime or size changes
        self.override = maestro_override
        self.lock = threading.Lock()
        self.refreshing = threading.Lock()  # single flight
        self.page_asked = None  # time.monotonic() an event stream last asked for events (#1299)
        self.page_arrived = False  # a stream asked after none had for PAGE_GONE_SECONDS: read at the next look (#1299)
        self.status = {"data": None, "at": None, "error": None, "read_from": None}  # read_from: when its read began
        self.queue = {"data": None, "at": None, "error": None}
        self.pr_bodies = {}  # ref -> {"state": "loading" | "ok" | "failed", "at", and title, url, body or error} (#400)
        self.pr_titles = {}  # ref -> the same read's {"state", "at", and title or error}, for the PR list (#1048)
        self.stats_cache = {}  # argv -> {"state": "loading" | "ok" | "failed", "at", "data", "error"} (#614)
        self.id_reads = {}  # (argv) -> {"state": "loading" | "ok" | "failed", "at", "data" or "error"} (#498)
        self.id_gens = {}  # (argv) -> a count a write bumps (#285): a read begun before it never lands after it
        self.task_rereads = {}  # (eid, task, state) -> when a task screen's ask last read board again (#1083)
        self.delivery = scratch_page[0] if scratch_page else None
        self.finder = chat.MaestroFinder()
        self.maestro = None
        self.maestro_how = None
        self.discovery_pending = True
        self.start_blocked = None  # #1476: why a Start would be refused, found with discovery
        self.chat = chat.ChatLog()
        self.outbox = Outbox()
        # A ! command runs in Maestro's shell, so only the owner's tailnet login may send one (#42); loopback has none.
        self.sender = Sender(self.outbox, self.maestro_target, interval=sender_interval,
                             owner=tailnet.owner if tailnet else None, ride_alongs=self.ride_along_events)
        if scratch_page:
            self.sender.delivery, self.sender.rex_factory = scratch_page
        self.trakker_restart = trakker_restart.TrakkerRestarter(
            self.maestro_target,
            sender_lock=self.sender.lock,
            rex_factory=self.sender.rex_factory,
            tmux_factory=self.sender.tmux_factory,
            on_change=self.publish,
            managed_delivery=bool(self.delivery),
            # #1476: the page's model and effort for Trakker, and Start when none runs.
            session_pair_fn=lambda: maestro_lib.trakker_session(self.status_project),
            launcher=trakker_start.Launcher(self.status_project),
            live_fn=self.trakker_live_problem,
        )
        self.tools = project_tools.ToolRunner()
        self.stop = threading.Event()
        self.boot = secrets.token_hex(8)  # tells the page the chat's seq numbering started over
        # Attachments: session id -> {"key", "rows", "error", "at", "rev"}, fetched by one background refresher for the
        # sessions a page asked for lately (wanted: session id -> when). Never fetched per page poll.
        self.attachments = {}
        self.wanted = {}
        self.attachments_refreshing = threading.Lock()  # single flight
        self.attachments_wake = threading.Event()
        self.attachments_rev = 0
        # What GET /api/events sends (#253): each kind's (number, data), the number bumped when the data changed.
        # The publisher writes it under `changed` and wakes every stream; each stream sends what it hasn't yet.
        self.changed = threading.Condition()
        self.published = {"state": None, "chat": None, "seen": None}
        self.steady_state = None

    def pr_body(self, ref):
        """GET /api/pr-body (#400): the PR's description as last read, starting the one read when there's none yet (or
        the last failed over PR_BODY_RETRY_SECONDS ago). Never waits on GitHub: the page asks again while it's loading."""
        return self.kept_read(self.pr_bodies, ref, self.read_pr_body)

    def pr_title(self, ref):
        """#1048: a listed PR's title when the facts have none, from the same read as pr_body's but kept apart, so listing
        a PR never fills the popup's description before its first open."""
        return self.kept_read(self.pr_titles, ref, self.read_pr_title)

    def kept_read(self, kept, ref, reader):
        if not isinstance(ref, str) or not PR_BODY_REF.match(ref):
            return {"state": "failed", "error": "not a PR ref"}
        with self.lock:
            slot = kept.get(ref)
            if slot is None or (slot["state"] == "failed" and time.time() - slot["at"] > PR_BODY_RETRY_SECONDS):
                slot = kept[ref] = {"state": "loading", "at": time.time()}
                threading.Thread(target=reader, args=(ref,), daemon=True).start()
            return {key: value for key, value in slot.items() if key != "at"}

    def _read_ref_body_interactive(self, ref):
        deadline = time.monotonic() + PR_BODY_TIMEOUT_SECONDS
        try:
            return page_ref_body(
                self.status_project, ref, deadline,
                submit=self._submit_interactive, record_timing=self._submit_timing,
            )
        except PoolSaturated:
            raise
        except (Exception, SystemExit) as error:
            return None, str(error)[:300]

    def _read_ref_body_background(self, ref):
        deadline = time.monotonic() + PR_BODY_TIMEOUT_SECONDS
        try:
            return page_ref_body(
                self.status_project, ref, deadline,
                submit=self._submit_background, record_timing=self._submit_timing,
            )
        except PoolSaturated:
            raise
        except (Exception, SystemExit) as error:
            return None, str(error)[:300]

    def read_pr_body(self, ref):
        try:
            slot = ref_body_slot(ref, reader=self._read_ref_body_interactive)
        except PoolSaturated:
            with self.lock:
                if (self.pr_bodies.get(ref) or {}).get("state") == "loading":
                    self.pr_bodies.pop(ref, None)
            return
        with self.lock:
            self.pr_bodies[ref] = dict(slot, at=time.time())

    def read_pr_title(self, ref):
        try:
            slot = ref_body_slot(ref, reader=self._read_ref_body_background)
        except PoolSaturated:
            with self.lock:
                if (self.pr_titles.get(ref) or {}).get("state") == "loading":
                    self.pr_titles.pop(ref, None)
            return
        slot = {"state": "ok", "title": slot["title"]} if slot["state"] == "ok" else slot
        with self.lock:
            self.pr_titles[ref] = dict(slot, at=time.time())

    def stats_view(self, query):
        """GET /api/stats (#614): cached single-project token & operational stats, read off the request thread."""
        raw_days = (query.get("days") or [""])[0].strip().lower()
        raw_from = (query.get("from") or [""])[0].strip()
        raw_to = (query.get("to") or [""])[0].strip()
        runtime = (query.get("runtime") or ["all"])[0].strip().lower() or "all"
        role = (query.get("role") or ["all"])[0].strip().lower() or "all"
        provider = (query.get("provider") or ["all"])[0].strip().lower() or "all"
        raw_model = (query.get("model") or ["all"])[0].strip() or "all"
        model = "all" if raw_model.lower() == "all" else raw_model
        refresh = (query.get("refresh") or [""])[0].strip().lower() in ("1", "true", "yes")

        if runtime not in STATS_RUNTIMES:
            return 400, {"state": "failed", "error": "runtime must be all, claude, codex or gemini"}
        if role not in STATS_ROLES:
            return 400, {"state": "failed", "error": "role must be all, worker or coordinator"}
        if provider not in STATS_PROVIDERS:
            return 400, {"state": "failed", "error": "provider must be all, anthropic, openai, google or other"}
        if not STATS_MODEL_RE.fullmatch(model):
            return 400, {"state": "failed", "error": "invalid model filter"}

        tail = ("--runtime", runtime, "--role", role, "--provider", provider, "--model", model, "--json")
        if raw_from or raw_to:
            if not raw_from or not STATS_DATE_RE.fullmatch(raw_from):
                return 400, {"state": "failed", "error": "from must be YYYY-MM-DD"}
            to_val = raw_to or datetime.now().strftime("%Y-%m-%d")
            if not STATS_DATE_RE.fullmatch(to_val):
                return 400, {"state": "failed", "error": "to must be YYYY-MM-DD"}
            try:
                d_from = datetime.strptime(raw_from, "%Y-%m-%d").date()
                d_to = datetime.strptime(to_val, "%Y-%m-%d").date()
            except ValueError:
                return 400, {"state": "failed", "error": "invalid from/to date"}
            if d_from > d_to:
                return 400, {"state": "failed", "error": "from date is after to date"}
            argv = ("stats", "--since", raw_from, "--until", to_val, *tail)
        elif raw_days == "all":
            argv = ("stats", "--all", *tail)
        else:
            days_str = raw_days or "7"
            if not re.fullmatch(r"[1-9][0-9]{0,3}", days_str) or int(days_str) > 3650:
                return 400, {"state": "failed", "error": "days must be a positive integer (1..3650) or all"}
            argv = ("stats", "--days", days_str, *tail)

        now = time.time()
        with self.lock:
            slot = self.stats_cache.get(argv)
            fresh = (
                slot is not None
                and not refresh
                and (
                    (slot["state"] == "ok" and (now - slot["at"]) < STATS_CACHE_SECONDS)
                    or (slot["state"] == "failed" and (now - slot["at"]) < STATS_FAIL_CACHE_SECONDS)
                )
            )
            if slot is None or (slot["state"] != "loading" and not fresh):
                prev_data = slot.get("data") if slot else None
                slot = self.stats_cache[argv] = {"state": "loading", "at": now, "data": prev_data, "error": None}
                threading.Thread(target=self.read_stats, args=(argv,), daemon=True).start()
            return 200, {"state": slot["state"], "stats": slot.get("data"), "error": slot.get("error")}

    def read_stats(self, key):
        try:
            days, since, until, all_time = 7, None, None, False
            runtime, role, provider, model = "all", "all", "all", "all"
            i = 1
            while i < len(key):
                tok = key[i]
                if tok == "--all":
                    all_time = True
                    i += 1
                elif tok == "--days" and i + 1 < len(key):
                    days = int(key[i + 1])
                    i += 2
                elif tok == "--since" and i + 1 < len(key):
                    since = key[i + 1]
                    i += 2
                elif tok == "--until" and i + 1 < len(key):
                    until = key[i + 1]
                    i += 2
                elif tok == "--runtime" and i + 1 < len(key):
                    runtime = key[i + 1]
                    i += 2
                elif tok == "--role" and i + 1 < len(key):
                    role = key[i + 1]
                    i += 2
                elif tok == "--provider" and i + 1 < len(key):
                    provider = key[i + 1]
                    i += 2
                elif tok == "--model" and i + 1 < len(key):
                    model = key[i + 1]
                    i += 2
                else:
                    i += 1
            deadline = time.monotonic() + STATS_TIMEOUT_SECONDS
            parsed, error = page_stats(
                self.status_project,
                days=days,
                since=since,
                until=until,
                all_time=all_time,
                runtime_filter=runtime,
                role_filter=role,
                provider_filter=provider,
                model_filter=model,
                deadline=deadline,
                submit=self._submit_bulk,
                record_timing=self._submit_timing,
            )
            error = error or (parsed or {}).get("error") if not isinstance(parsed, dict) or "totals" not in parsed else None
            if error:
                slot = {"state": "failed", "error": str(error)[:300]}
            else:
                slot = {"state": "ok", "data": parsed, "error": None}
        except PoolSaturated:
            with self.lock:
                prev = self.stats_cache.get(key)
                if prev is not None and prev.get("state") == "loading":
                    if prev.get("data") is not None:
                        self.stats_cache[key] = {"state": "ok", "data": prev["data"], "error": None, "at": 0}
                    else:
                        self.stats_cache.pop(key, None)
            return
        except (Exception, SystemExit) as error:
            slot = {"state": "failed", "error": str(error)[:300]}
        with self.lock:
            prev = self.stats_cache.get(key) or {}
            if "data" not in slot:
                slot["data"] = prev.get("data")
            self.stats_cache[key] = dict(slot, at=time.time())
            if len(self.stats_cache) > STATS_MAX_CACHE:
                for old in sorted(self.stats_cache, key=lambda k: self.stats_cache[k]["at"])[:-STATS_MAX_CACHE]:
                    del self.stats_cache[old]

    def id_read(self, argv, keep_ok=ID_READ_SECONDS):
        """Start an id card read if none is in flight or fresh. The page polls while it's loading."""
        key = tuple(argv)
        with self.lock:
            slot = self.id_reads.get(key)
            keep = keep_ok if slot and slot["state"] == "ok" else ID_READ_SECONDS
            if slot is None or (slot["state"] != "loading" and time.time() - slot["at"] >= keep):
                slot = self.id_reads[key] = {"state": "loading", "at": time.time()}
                threading.Thread(target=self.run_id_read, args=(key, self.id_gens.get(key, 0)), daemon=True).start()
            return slot

    def run_id_read(self, key, gen=0):
        github_preview = key[0] == "ref-body"
        try:
            if github_preview:
                parsed, error = self._read_ref_body_interactive(key[1])
            else:
                deadline = time.monotonic() + ID_READ_TIMEOUT_SECONDS
                if key[0] == "item":
                    parsed, error = page_item(
                        self.status_project,
                        key[1],
                        self.initiative_cache,
                        deadline,
                        submit=self._submit_interactive,
                        flight_scope="interactive",
                        record_timing=self._submit_timing,
                    )
                elif key[0] == "board":
                    if key == ("board", "--all", "--json"):
                        parsed, error = page_board(
                            self.status_project,
                            None,
                            True,
                            deadline,
                            submit=self._submit_interactive,
                            record_timing=self._submit_timing,
                        )
                    else:
                        parsed, error = page_board(
                            self.status_project,
                            key[1],
                            False,
                            deadline,
                            submit=self._submit_interactive,
                            record_timing=self._submit_timing,
                        )
                else:
                    raise ValueError(f"unsupported id_read key: {key!r}")
        except PoolSaturated:
            with self.lock:
                if self.id_gens.get(key, 0) != gen:
                    return
                kept = self.id_reads.get(key)
                if kept is not None and kept.pop("refreshing", False):
                    return
                if kept is not None and kept.get("state") == "loading":
                    self.id_reads.pop(key, None)
            return
        except (Exception, SystemExit) as exc:
            parsed, error = None, str(exc)[:300]
        # A queue store that can't be read gives JSON with no engagements: its error, never "not found" (Codex).
        error = error or (parsed or {}).get("error") or data._dict((parsed or {}).get("queue_file")).get("error")
        if error:
            slot = {"state": "failed", "error": str(error)[:300]}
        elif github_preview and parsed.get("kind") == "not_found":
            slot = {"state": "not_found"}
        else:
            slot = {"state": "ok", "data": parsed}
        with self.lock:
            if self.id_gens.get(key, 0) != gen:
                return  # a write came between: this read is from before it, and the next look reads afresh
            kept = self.id_reads.get(key)
            if kept is not None and kept.pop("refreshing", False) and slot["state"] != "ok":
                return  # #1083: a task's re-read that failed keeps the good read it was refreshing
            self.id_reads[key] = dict(slot, at=time.time())

    def engagement_view(self, eid, task=None, state=None, since=None, rev=None):
        """GET /api/engagement (#285): {"state": "ok", "engagement"}, "loading", "not_found" or "failed" with why: one
        engagement in full, from `maestro board eN --json`, read off the request thread and kept ID_READ_SECONDS, as an
        id card's reads are. The id is checked by its shape first, so nothing else reaches a command line."""
        if not isinstance(eid, str) or not ENGAGEMENT_ID.fullmatch(eid):
            return {"state": "not_found"}
        slot = self.id_read(["board", eid, "--json"])
        wanted = TASK_ID.fullmatch(task) if isinstance(task, str) else None
        since_dt = data.parse_time(since) if isinstance(since, str) else None
        seen = state if isinstance(state, str) and TASK_STATE.fullmatch(state) else None
        seen_rev = rev if isinstance(rev, str) and ENGAGEMENT_REV.fullmatch(rev) else None
        if slot["state"] == "loading" or ((wanted or since_dt is not None or seen is not None or seen_rev is not None)
                                          and slot.get("refreshing")):
            return {"state": "loading"}
        if slot["state"] == "failed":
            return {"state": "not_found"} if "isn't an engagement" in slot["error"] else {"state": "failed",
                                                                                          "error": slot["error"]}
        found = [e for e in data._list(data._dict(slot["data"]).get("engagements")) if data._dict(e).get("id") == eid]
        if not found:
            return {"state": "not_found"}
        # #1083 / #1242: the roster can name a new task, a task's or engagement's new state/revision, or newer
        # engagement activity (`since`) before the kept read has it. Read again once, unless that read was just made.
        kept = [data._dict(t) for t in data._list(data._dict(found[0]).get("tasks")) if data._dict(t).get("id") == task]
        # Status can derive a state board never does (#782: no terminal read), so one ask reads again once a kept read.
        now = time.time()
        asked = None
        if now - slot.get("at", 0) >= TASK_REREAD_SECONDS:
            if wanted and wanted.group(1) == eid and (not kept or (seen is not None and kept[0].get("state") != seen)):
                asked = (eid, task, seen if kept else None)
            elif not wanted and seen_rev is not None:
                if data.engagement_rev(found[0]) != seen_rev:
                    asked = (eid, "rev", seen_rev)
            elif not wanted and seen is not None:
                regular = [data._dict(t) for t in data._list(data._dict(found[0]).get("tasks"))
                           if not data._dict(t).get("wait_only")]
                kept_states = {t.get("state") for t in regular}
                kept_eng_state = ("waiting_owner" if "waiting_owner" in kept_states
                                  else "blocked" if "blocked" in kept_states
                                  else data._dict(found[0]).get("state"))
                if kept_eng_state != seen:
                    asked = (eid, "state", seen)
            if asked is None and since_dt is not None and slot.get("at", 0) < since_dt.timestamp():
                asked = (eid, "since", since)
        if asked is not None:
            key = ("board", eid, "--json")
            with self.lock:
                self.task_rereads = {k: at for k, at in self.task_rereads.items() if now - at < ID_READ_SECONDS}
                again = asked not in self.task_rereads and self.id_reads.get(key) is slot
                if again:
                    # The good read stays, for every other request, until its replacement works.
                    self.task_rereads[asked] = now
                    slot["refreshing"] = True
            if again:
                threading.Thread(target=self.run_id_read, args=(key, self.id_gens.get(key, 0)), daemon=True).start()
                return {"state": "loading"}
        engagement = dict(data._dict(found[0]))
        # #1008: what the panel no longer shows: the owner's words line, the relays, and each task's reports.
        for gone in ("words", "relays"):
            engagement.pop(gone, None)
        # #1080: a file kept only through a task's report names that task, for the task screen, before reports go.
        report_task = {}
        for t in data._list(engagement.get("tasks")):
            tid = data._dict(t).get("id")
            for r in data._list(data._dict(t).get("reports")) + [data._dict(t).get("report")]:
                if isinstance(tid, str) and isinstance(data._dict(r).get("id"), str):
                    report_task[data._dict(r)["id"]] = tid
        tasks = [dict(data._dict(t)) for t in data._list(engagement.get("tasks"))]
        for task in tasks:
            for field in ("report", "reports", "ledger_notes"):
                task.pop(field, None)
        issue_bookings = set()
        for entry in [engagement, *tasks]:
            if "release" in entry:
                prs = []
                for fact in map(data._dict, data._list(entry["release"])):
                    ref = fact.get("item")
                    if data.ledger_pr(fact, ref):
                        prs.append(fact)
                    elif isinstance(ref, str):
                        issue_bookings.add(ref)
                entry["release"] = prs
        if "prs" in engagement:
            engagement["prs"] = [ref for ref in data._list(engagement["prs"])
                                 if isinstance(ref, str) and data.ANY_REF_RE.fullmatch(ref) and ref not in issue_bookings]
        engagement["tasks"] = tasks
        with self.lock:
            repos = data._dict(self.status["data"]).get("repos")
        # Links built here, as the id cards' are (only ever a github.com link), and each kept file's signed media URL.
        refs = [r for r in data._list(engagement.get("issues")) if isinstance(r, str)]
        refs += [data._dict(m).get("ref") for m in data._list(engagement.get("mentions"))]
        engagement["issue_links"] = {ref: data.issue_url(ref, repos) for ref in refs if isinstance(ref, str)}
        prs = {data._dict(f).get("item") for f in data._list(engagement.get("release"))}
        prs |= {data._dict(f).get("item") for t in data._list(engagement.get("tasks")) for f in data._list(data._dict(t).get("release"))}
        engagement["pr_links"] = {ref: data.pr_link(ref, repos) for ref in prs if isinstance(ref, str)}
        kept = []
        for entry in data._list(engagement.get("kept")):
            row = data.attachment_row(entry, self.media_url)
            if row:
                report = data._dict(entry).get("report")
                task = data._dict(entry).get("task") or (report_task.get(report) if isinstance(report, str) else None)
                kept.append(dict(row, task=task, report=report,
                                 nickname=data._text(data._dict(entry).get("nickname"), 60)))
        engagement["kept"] = kept
        return {"state": "ok", "engagement": engagement}

    def open_items_source(self, target):
        deadline = time.monotonic() + ID_READ_TIMEOUT_SECONDS
        try:
            result, error = page_open_items_source(
                self.status_project,
                target,
                deadline,
                submit=self._submit_interactive,
                record_timing=self._submit_timing,
            )
        except PoolSaturated:
            return 503, {"error": "Server busy; try again shortly."}
        except TimeoutError:
            return 503, {"error": "Open item source timed out"}
        except (Exception, SystemExit) as error:
            return 503, {"error": str(error)[:300]}
        if error or result is None:
            return 503, {"error": str(error or "Open item source unavailable")[:300]}
        return 200, result

    def open_items_history(self, offset):
        deadline = time.monotonic() + ID_READ_TIMEOUT_SECONDS
        try:
            result, error = page_open_items_history(
                self.status_project,
                offset,
                deadline,
                submit=self._submit_interactive,
                record_timing=self._submit_timing,
            )
        except PoolSaturated:
            return 503, {"error": "Server busy; try again shortly."}
        except TimeoutError:
            return 503, {"error": "Open items history timed out"}
        except (Exception, SystemExit) as error:
            return 503, {"error": str(error)[:300]}
        if error or result is None:
            return 503, {"error": str(error or "Open items history unavailable")[:300]}
        return 200, result

    def open_items_answer(self, body):
        from maestro_core import operations
        started = time.perf_counter()
        is_batch = isinstance(body, dict) and "answers" in body
        count = len(body["answers"]) if is_batch and isinstance(body.get("answers"), list) else 1
        metrics = {}
        status, payload = 502, {"error": "Write failed"}
        outcome = "error"
        saved = changed = refused = 0
        try:
            key, why = owner_forward.read_key()
            if key is None:
                status, payload = 503, {"error": why + ". Nothing was written.", "code": "owner_key_unavailable"}
                outcome = "owner_key_unavailable"
                return status, payload
            deadline = time.monotonic() + OPEN_ITEMS_ANSWER_TIMEOUT_SECONDS
            invalidate = self.invalidate_initiative_cache

            def submit(fn, dl):
                return self._submit_mutation(fn, dl, on_complete=invalidate)

            token = operations.answer_metrics.set(metrics)
            try:
                parsed, error = page_open_items_answer(
                    self.status_project,
                    body,
                    owner_key=key,
                    deadline=deadline,
                    submit=submit,
                    record_timing=self._submit_timing,
                )
            except PoolSaturated:
                status, payload = 503, {"error": "Another write is in progress; try again shortly.", "code": "busy"}
                outcome = "busy"
                return status, payload
            except TimeoutError:
                invalidate()
                status, payload = 504, {"error": "Write timed out; refresh to check whether it landed."}
                outcome = "timeout"
                return status, payload
            except (Exception, SystemExit):
                invalidate()
                status, payload = 502, {"error": "Write failed"}
                outcome = "error"
                return status, payload
            finally:
                operations.answer_metrics.reset(token)
            if error or parsed is None:
                outcome, saved, changed, refused = operations.summarize_open_items_answer_outcome(
                    is_batch, count, None, error
                )
                if isinstance(error, dict):
                    status = 503 if outcome == "busy" else 409
                    payload = error
                else:
                    status, payload = 409, {"error": str(error or "Write refused")[:300]}
                return status, payload
            parsed_dict = data._dict(parsed)
            outcome, saved, changed, refused = operations.summarize_open_items_answer_outcome(
                is_batch, count, parsed_dict, None
            )
            if is_batch and isinstance(parsed_dict.get("results"), list):
                status, payload = 200, {"results": parsed_dict["results"]}
                return status, payload
            status, payload = 200, {"receipt": parsed_dict.get("receipt")}
            return status, payload
        finally:
            total_ms = round((time.perf_counter() - started) * 1000, 1)
            lock_started = metrics.get("lock_wait_started")
            if lock_started is not None:
                lock_val = round((time.perf_counter() - lock_started) * 1000, 1)
                lock_field = f"lock_wait_ms={lock_val} lock_wait=incomplete"
            elif "lock_wait_ms" in metrics:
                lock_field = f"lock_wait_ms={metrics['lock_wait_ms']}"
            else:
                lock_field = "lock_wait_ms=none"
            sys.stderr.write(
                f"maestro-ui: open-items answer status={status} outcome={outcome} "
                f"count={count} saved={saved} changed={changed} refused={refused} "
                f"{lock_field} total_ms={total_ms}\n"
            )

    def _track_read(self, _deadline=None):
        return self.jobs.running(time.monotonic() + READ_WATCHDOG_SECONDS)

    @property
    def initiative_cache(self):
        with self.lock:
            if self._initiative_cache is None:
                from maestro_core.store import GenerationCache
                self._initiative_cache = GenerationCache(self.status_project, track=self._track_read)
            return self._initiative_cache

    def invalidate_initiative_cache(self):
        with self.lock:
            cache = self._initiative_cache
        if cache is not None:
            cache.invalidate()

    def _submit_direct(self, pool, slots, label, fn, deadline):
        if not slots.acquire(blocking=False):
            raise PoolSaturated(f"{label} pool saturated")

        def run():
            try:
                with self._track_read():
                    return fn()
            finally:
                slots.release()

        try:
            future = pool.submit(copy_context().run, run)
        except BaseException:
            slots.release()
            raise
        wait = max(0.0, deadline - time.monotonic())
        try:
            return future.result(timeout=wait)
        except concurrent.futures.TimeoutError:
            raise TimeoutError(f"{label} read timed out") from None

    def _submit_pooled(self, pool, slots, lock, inflight, label, fn, deadline, *, key=None):
        if key is None:
            return self._submit_direct(pool, slots, label, fn, deadline)
        with lock:
            flight = inflight.get(key)
            if flight is None:
                if not slots.acquire(blocking=False):
                    raise PoolSaturated(f"{label} pool saturated")
                flight = {"done": threading.Event(), "value": None, "error": None}
                inflight[key] = flight
                is_leader = True
            else:
                is_leader = False
        if is_leader:
            def run():
                try:
                    with self._track_read():
                        flight["value"] = fn()
                except BaseException as exc:
                    flight["error"] = exc
                finally:
                    with lock:
                        inflight.pop(key, None)
                    flight["done"].set()
                    slots.release()

            try:
                pool.submit(copy_context().run, run)
            except BaseException as exc:
                flight["error"] = exc
                with lock:
                    inflight.pop(key, None)
                flight["done"].set()
                slots.release()
                raise
        wait = max(0.0, deadline - time.monotonic())
        if not flight["done"].wait(timeout=wait):
            raise TimeoutError(f"{label} read timed out")
        if flight["error"] is not None:
            raise flight["error"]
        return flight["value"]

    def _submit_interactive_direct(self, fn, deadline):
        return self._submit_direct(self._interactive_pool, self._interactive_slots, "interactive", fn, deadline)

    def _submit_interactive(self, fn, deadline, *, key=None):
        if key is None:
            return self._submit_interactive_direct(fn, deadline)
        return self._submit_pooled(
            self._interactive_pool, self._interactive_slots, self._interactive_lock,
            self._interactive_inflight, "interactive", fn, deadline, key=key,
        )

    def _submit_background(self, fn, deadline, *, key=None):
        return self._submit_pooled(
            self._background_pool, self._background_slots, self._background_lock,
            self._background_inflight, "background", fn, deadline, key=key,
        )

    def _submit_bulk(self, fn, deadline, *, key=None):
        return self._submit_pooled(
            self._bulk_pool, self._bulk_slots, self._bulk_lock,
            self._bulk_inflight, "bulk", fn, deadline, key=key,
        )

    def _submit_timing(self, fn, deadline):
        if not self._timing_slots.acquire(blocking=False):
            return

        def run():
            try:
                with self._track_read():
                    fn()
            except Exception:
                pass
            finally:
                self._timing_slots.release()

        try:
            self._timing_pool.submit(run)
        except BaseException:
            self._timing_slots.release()

    def _submit_mutation(self, fn, deadline, *, on_complete=None):
        """Submit one write to the bounded single-worker mutation pool, tracked on app.jobs."""
        if not self._mutation_slots.acquire(blocking=False):
            raise PoolSaturated("mutation pool saturated")
        cancel = threading.Event()

        def run():
            try:
                if cancel.is_set() or (deadline is not None and time.monotonic() >= deadline):
                    return None
                with self.jobs.running(deadline):
                    return fn()
            finally:
                if on_complete is not None:
                    try:
                        on_complete()
                    except Exception:
                        pass
                self._mutation_slots.release()

        try:
            future = self._mutation_pool.submit(copy_context().run, run)
        except BaseException:
            self._mutation_slots.release()
            raise
        wait = max(0.0, deadline - time.monotonic())
        try:
            return future.result(timeout=wait)
        except concurrent.futures.TimeoutError:
            cancel.set()
            raise TimeoutError("mutation timed out") from None

    def _drop_engagement_reads(self, eid):
        with self.lock:
            for read in (("board", eid, "--json"), ("board", "--all", "--json")):
                self.id_reads.pop(read, None)
                self.id_gens[read] = self.id_gens.get(read, 0) + 1
        self.invalidate_initiative_cache()

    def _run_owner_mutation(self, op_fn, *, timeout=OWNER_WRITE_TIMEOUT_SECONDS, on_invalidate=None, format_ok=None):
        key, why = owner_forward.read_key()
        if key is None:
            return 503, {"error": why + ". Nothing was written."}
        deadline = time.monotonic() + timeout
        invalidate = on_invalidate or (lambda: None)

        def submit(fn, dl):
            return self._submit_mutation(fn, dl, on_complete=invalidate)

        try:
            parsed, error = op_fn(key, deadline, submit)
        except JoinWaitOwnerRefused as refusal:
            return 403, {"error": str(refusal)}
        except PoolSaturated:
            return 503, {"error": "Another write is in progress; try again shortly."}
        except TimeoutError:
            invalidate()
            return 504, {"error": "Write timed out; refresh to check whether it landed."}
        except (Exception, SystemExit):
            invalidate()
            return 502, {"error": "Write failed"}
        if error or parsed is None:
            return 409, {"error": str(error or "Write refused")[:300]}
        if format_ok is not None:
            return 200, format_ok(parsed)
        return 200, {"ok": True, "line": data._dict(parsed).get("line")}

    def settings_view(self, *, timeout=MAESTRO_TIMEOUT_SECONDS):
        deadline = time.monotonic() + timeout
        try:
            parsed, error = page_settings(
                self.status_project,
                deadline,
                submit=self._submit_interactive,
                record_timing=self._submit_timing,
            )
        except PoolSaturated:
            return 503, {"error": "Server is busy; try again shortly."}
        except TimeoutError:
            return 504, {"error": "Settings read timed out."}
        except (Exception, SystemExit):
            return 502, {"error": "Settings unavailable"}
        if error or parsed is None:
            return 409, {"error": str(error or "Settings unavailable")[:300]}
        return 200, parsed

    def save_settings(self, body, *, login=None):
        """POST /api/settings: owner-only machine or project settings write. The page shows a new name at once (#936)."""
        with self.lock:
            status = self.status["data"]
        code, answer = self._run_owner_mutation(
            lambda key, deadline, submit: page_save_settings(
                self.status_project,
                body,
                owner_key=key,
                login=login,
                deadline=deadline,
                submit=submit,
                record_timing=self._submit_timing,
                running=data.running_names(status),
            ),
            timeout=OWNER_WRITE_TIMEOUT_SECONDS,
            on_invalidate=self.invalidate_initiative_cache,
            format_ok=lambda parsed: parsed,
        )
        if code == 200 and "trakker_name" in body:
            with self.lock:  # reads kept from before it hold the old name
                self.stats_cache.clear()
                for read in list(self.id_reads):
                    self.id_reads.pop(read)
                    self.id_gens[read] = self.id_gens.get(read, 0) + 1
            self.publish()
        return code, answer

    def trakker_view(self):
        shown = maestro_lib.trakker_shown()
        image = shown.pop("image", None)
        return dict(shown, image_url=self.name_image_url(image) if image else None)

    def initiative_detail(self, query, *, timeout=MAESTRO_TIMEOUT_SECONDS):
        slug = (query.get("id") or [""])[0]
        if not re.fullmatch("[a-z][a-z0-9-]{1,19}", slug):
            return 400, {"error": "Invalid initiative"}
        deadline = time.monotonic() + timeout
        try:
            parsed, error = page_initiative_detail(
                self.status_project,
                slug,
                self.initiative_cache,
                deadline,
                submit=self._submit_interactive,
                record_timing=self._submit_timing,
            )
        except (Exception, SystemExit):
            return 409, {"error": "Initiative details unavailable"}
        if error or data._dict(parsed).get("error"):
            return 409, {"error": "Initiative details unavailable"}
        rows = data._list(data._dict(parsed).get("initiatives"))
        if not rows or data._dict(rows[0]).get("slug") != slug:
            return 404, {"error": "Initiative unavailable"}
        initiative = rows[0]
        detail = {"notes": [{k: note.get(k) for k in ("id", "text", "by", "at", "re")}
                            for note in data._list(initiative.get("notes")) if isinstance(note, dict)],
                  "log": [{k: entry.get(k) for k in ("revision", "at", "by", "changed")}
                          for entry in data._list(initiative.get("log")) if isinstance(entry, dict)],
                  "plan": data._str(initiative.get("plan")), "status": data._str(initiative.get("status")),
                  "status_at": data._str(initiative.get("status_at")),
                  "attachments": [file for row in data._list(initiative.get("attachments"))
                                  if (file := data._initiative_attachment(row, self.media_url))]}
        for field in ("engagements", "earlier"):
            detail[field] = [{k: e.get(k) for k in ("id", "title", "state", "ended_at")}
                             for e in data._list(initiative.get(field)) if isinstance(e, dict)]
        return 200, detail

    def add_initiative_note(self, body):
        slug, text, reply = body.get("id"), body.get("text"), body.get("re")
        if not isinstance(slug, str) or not re.fullmatch("[a-z][a-z0-9-]{1,19}", slug):
            return 400, {"error": "Invalid initiative"}
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_NOTE_TEXT:
            return 400, {"error": "Enter a note of up to 8192 characters"}
        if reply is not None and not (isinstance(reply, str) and re.fullmatch(re.escape(slug) + r"\.n[1-9][0-9]{0,15}", reply)):
            return 400, {"error": "Reply to a note on this initiative"}
        return self._run_owner_mutation(
            lambda key, deadline, submit: page_initiative_note(
                self.status_project,
                slug,
                text,
                reply=reply,
                owner_key=key,
                deadline=deadline,
                submit=submit,
                record_timing=self._submit_timing,
            ),
            timeout=OWNER_WRITE_TIMEOUT_SECONDS,
            on_invalidate=self.invalidate_initiative_cache,
        )

    def pin_initiative_attachment(self, query, raw, *, filename=None, caption=None):
        """POST /api/initiative/attachment?id=SLUG (#1394): pin raw uploaded bytes to an initiative."""
        slug = (query.get("id") or [""])[0]
        if not isinstance(slug, str) or not re.fullmatch("[a-z][a-z0-9-]{1,19}", slug):
            return 400, {"error": "Invalid initiative"}
        if not raw:
            return 400, {"error": "File is empty"}
        tmp = tempfile.mkdtemp(prefix="maestro-init-att-")
        temp_path = os.path.join(tmp, "upload.bin")
        scheduled = False

        def cleanup():
            shutil.rmtree(tmp, ignore_errors=True)

        try:
            with open(temp_path, "wb") as handle:
                handle.write(raw)

            def run_op(key, deadline, _submit):
                def submit_with_cleanup(fn, dl):
                    nonlocal scheduled
                    scheduled = True
                    try:
                        return self._submit_mutation(
                            fn,
                            dl,
                            on_complete=lambda: (cleanup(), self.invalidate_initiative_cache()),
                        )
                    except BaseException as exc:
                        if not isinstance(exc, TimeoutError):
                            scheduled = False
                        raise

                return page_initiative_attachment_pin(
                    self.status_project,
                    temp_path,
                    slug,
                    caption=caption,
                    filename=filename,
                    owner_key=key,
                    deadline=deadline,
                    submit=submit_with_cleanup,
                    record_timing=self._submit_timing,
                )

            return self._run_owner_mutation(
                run_op,
                timeout=ATTACHMENT_REMOVE_TIMEOUT_SECONDS,
                on_invalidate=self.invalidate_initiative_cache,
            )
        finally:
            if not scheduled:
                cleanup()

    def remove_initiative_attachment(self, body):
        """POST /api/initiative/attachment/remove {slug, id} (#1394)."""
        slug, att_id = body.get("slug"), body.get("id")
        if not isinstance(slug, str) or not re.fullmatch("[a-z][a-z0-9-]{1,19}", slug):
            return 400, {"error": "slug isn't an initiative slug"}
        if not isinstance(att_id, str) or not data.ATTACHMENT_ID_RE.fullmatch(att_id):
            return 400, {"error": "id isn't an attachment id"}
        return self._run_owner_mutation(
            lambda key, deadline, submit: page_initiative_attachment_remove(
                self.status_project,
                att_id,
                slug,
                owner_key=key,
                deadline=deadline,
                submit=submit,
                record_timing=self._submit_timing,
            ),
            timeout=ATTACHMENT_REMOVE_TIMEOUT_SECONDS,
            on_invalidate=self.invalidate_initiative_cache,
        )

    def add_note(self, body):
        """POST /api/engagement/note {id, text, re?}: the note box."""
        eid, text, re_note = body.get("id"), body.get("text"), body.get("re")
        if not isinstance(eid, str) or not ENGAGEMENT_ID.fullmatch(eid):
            return 400, {"error": "id is an engagement, such as e1"}
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_NOTE_TEXT:
            return 400, {"error": "a note is text, at most 8 KB"}
        if re_note is not None and not (isinstance(re_note, str) and NOTE_ID.fullmatch(re_note)):
            return 400, {"error": "re is a note id, such as e1.n1"}
        return self._run_owner_mutation(
            lambda key, deadline, submit: page_engagement_note(
                self.status_project,
                eid,
                text,
                reply=re_note,
                owner_key=key,
                deadline=deadline,
                submit=submit,
                record_timing=self._submit_timing,
            ),
            timeout=OWNER_WRITE_TIMEOUT_SECONDS,
            on_invalidate=lambda: self._drop_engagement_reads(eid),
        )

    def id_card(self, ref):
        """GET /api/id (#498): {"state": "ok", "card"}, "loading", "not_found" (with the GitHub link for a ref Maestro
        has no record of), or "failed" with why. The ref is checked against status first (data.id_kind), so nothing
        else reaches a command line."""
        with self.lock:
            status = self.status["data"]
        if status is None:
            return {"state": "failed", "error": "Maestro's status hasn't been read yet"}
        kind = data.id_kind(ref, status)
        if kind is None:
            return {"state": "not_found"}
        if kind == "bare":
            # #574: one repo's #N is that repo's. With several, the PRs Maestro has seen decide, and only one fits.
            repos = sorted(k for k in data._dict(status.get("repos")) if isinstance(k, str))
            if len(repos) == 1:
                return self.id_card(repos[0] + ref)
            slot = self.id_read(["board", "--all", "--json"])
            if slot["state"] != "ok":
                return {"state": "loading"} if slot["state"] == "loading" else {"state": "failed", "error": slot["error"]}
            found = data.bare_candidates(ref, status, slot["data"])
            return self.id_card(found[0]) if len(found) == 1 else {"state": "ok", "card": data.bare_card(ref, found, status)}
        if kind == "ref":
            return self.ref_card(ref, status)
        slot = self.id_read(["item", ref, "--json"])
        if slot["state"] == "loading":
            return {"state": "loading"}
        if slot["state"] == "failed":
            if "isn't in the queue" in slot["error"]:
                return {"state": "not_found"}
            return {"state": "failed", "error": slot["error"]}
        card = data.item_card(ref, slot["data"], status)
        return {"state": "ok", "card": card} if card else {"state": "not_found"}

    def ref_card(self, ref, status):
        slot = self.id_read(["ref-body", ref, "--json"], keep_ok=GITHUB_PREVIEW_SECONDS)
        if slot["state"] == "loading":
            return {"state": "loading"}
        if slot["state"] == "ok":
            body = slot["data"]
            card = data.pr_card(ref, body, status) if body["kind"] == "pr" else data.issue_card(ref, body, status)
            return {"state": "ok", "card": card}

        # An unavailable GitHub lookup doesn't erase what Maestro knows locally.
        entry = data.ledger_entries(status).get(ref)
        linked = any(ref in data._list(data._dict(s).get("pr_links")) for s in data._list(status.get("sessions")))
        card = (data.pr_card(ref, {}, status) if data.ledger_pr(entry, ref) or linked else data.issue_card(ref, {}, status))
        if card:
            error = slot.get("error") or "GitHub didn't return this reference"
            return {"state": "ok", "card": card, "error": error}
        link = data.issue_link(ref, status.get("repos"))
        if slot["state"] == "not_found":
            return {"state": "not_found", "link": link}
        return {"state": "failed", "error": slot["error"], "link": link}

    def maestro_target(self):
        if self.delivery:
            session = self.delivery.page_session()
            if not session:
                return None
            return dict(chat.maestro_target(session), codex=session["codex"], generation=session["generation"])
        with self.lock:
            return chat.maestro_target(self.maestro)

    def refresh(self):
        if not self.refreshing.acquire(blocking=False):
            return
        with maestro_lib.timing_run("ui:refresh") as run:
            run["exit"] = self.refresh_reads()

    def status_read(self, timeout=MAESTRO_TIMEOUT_SECONDS):
        """One slot. A timeout abandons the result, never the slot or its deadline."""
        if self.status_thread and self.status_thread.is_alive():
            return None, "status still busy"
        deadline = time.monotonic() + timeout
        result = []

        def read():
            try:
                with self._track_read():
                    value = page_status(self.status_project, deadline)
                if time.monotonic() <= deadline:
                    result.append((value, None))
            except (Exception, SystemExit):
                result.append((None, "status unavailable"))

        self.status_thread = threading.Thread(target=read, name="refresh-status", daemon=True)
        self.status_thread.start()
        self.status_thread.join(max(0, deadline - time.monotonic()))
        return result[0] if result else (None, "status timed out")

    def refresh_reads(self):
        """The refresh's status read; whether it failed, its run's exit."""
        try:
            began = time.time()
            with maestro_lib.timing_step("maestro status"):
                result = self.status_read()
            failed = self.land("status", began, result)
            with self.lock:
                status = self.status["data"]
            if status:
                self.find_maestro(status)
        finally:
            self.refreshing.release()
        return failed

    def land(self, name, began, result):
        """Fill the status or queue slot from its read. Returns 1 for a failed read, else 0."""
        parsed, error = result
        answer = data._dict(parsed)
        refused = answer.get("error")
        if name == "queue":
            refused = refused or data._dict(answer.get("queue_file")).get("error")
        if refused:  # #1508: JSON, but no data in it: a refusal, or a queue store it couldn't read
            parsed, error = None, str(refused).rstrip(".")
        with self.lock:
            slot = getattr(self, name)
            if parsed is None:
                slot["error"] = error  # the last good data stays, with the time it was read
                return 1
            slot.update(data=parsed, at=time.time(), error=None, read_from=began)
        # A status whose roster is good, but that couldn't read the queue: a failed read for the timing.
        return int(name == "status" and bool(data._dict(answer.get("queue")).get("error")))

    def read_items(self):
        """The open items' own read (#1511), from the database alone: it never waits for the status read."""
        began = time.time()
        try:
            with self._track_read():
                result = page_queue(self.status_project, time.monotonic() + MAESTRO_TIMEOUT_SECONDS,
                                    record_timing=self._submit_timing)
        except (Exception, SystemExit) as error:
            result = (None, f"{type(error).__name__}: {error}")
        return self.land("queue", began, result)

    def trakker_live_problem(self):
        """#1476: why the page won't start a Trakker now, from what it shows: one found, or still looking."""
        with self.lock:
            if self.maestro:
                return "the page shows Trakker running"
            if self.discovery_pending:
                return "the page is still looking for Trakker; try again in a moment"
        return None

    def find_maestro(self, status):
        pending = False
        try:
            if self.delivery:
                session = self.delivery.page_session()
                how = "verified Codex coordinator" if session else "managed coordinator unavailable"
            else:
                session, how = self.finder.find(status.get("sessions"), self.override,
                                                deadline=time.monotonic() + DISCOVERY_SECONDS)
                pending = bool(self.finder.pending)
        except maestro_lib.BorrowMissing as missing:
            session, how = None, f"Maestro can't be detected: {missing}"
        # #1476: with none shown, whether a Start would still be refused (a registration after /clear, a session that
        # hasn't registered yet), so the menu offers Start only when it would go.
        start_blocked = None if session or pending or self.delivery else self.start_running_problem()
        with self.lock:
            self.maestro = session
            self.maestro_how = how
            self.discovery_pending = pending
            self.start_blocked = start_blocked

    def start_running_problem(self):
        try:
            restarter = self.trakker_restart
            return trakker_start.start_problem(restarter.sessions_dir or maestro_lib.sessions_dir(),
                                               restarter.read_registration_fn)
        except maestro_lib.BorrowMissing as missing:
            return str(missing)

    def start_empty(self):
        """Before serving: the first publish, loading (#1306): no status or queue until the first reads, on their
        background threads, land, and the page says so. An older server's saved status (OLD_LAST_FILE) is removed. No
        process runs here."""
        try:
            os.unlink(os.path.join(maestro_lib.state_dir(), OLD_LAST_FILE))
        except FileNotFoundError:
            pass
        except OSError as error:
            sys.stderr.write(f"maestro-ui: can't remove {OLD_LAST_FILE}: {error}\n")
        self.publish()

    # -- attachments

    def status_sessions(self):
        with self.lock:
            status = self.status["data"]
        return {s.get("session_id"): s for s in data._list(data._dict(status).get("sessions")) if isinstance(s, dict)}

    def unblock_agent(self, session_id):
        with self.lock:
            if session_id == data._dict(self.maestro).get("session_id"):
                return None
            status = self.status["data"]
        return data.unblock_target(data._dict(status).get("sessions"), session_id)

    def media_url(self, attachment_id):
        url = MEDIA_PREFIX + attachment_id
        return url if self.tailnet else url + "?" + media_query(self.token, attachment_id)

    def want_attachments(self, session_id):
        """A page asked for this session's rows: keep them fresh for WANTED_SECONDS, at most MAX_WANTED_SESSIONS."""
        with self.lock:
            self.wanted[session_id] = time.time()
            for old in sorted(self.wanted, key=self.wanted.get)[:-MAX_WANTED_SESSIONS]:
                del self.wanted[old]

    def refresh_attachments(self):
        """One pass: for each wanted session, newest ask first, refetch `maestro attachments SESSION --json` when its key
        in status (attachments_total, the latest id) changed, or its rows are ATTACHMENT_STALE_SECONDS old (a prune
        turns a row's present false without changing the key). At most MAX_ATTACHMENT_FETCHES fetches, each with a
        timeout. A total of 0 needs no fetch. Nothing at all when bin/maestro lacks the optional names."""
        if not maestro_lib.attachments_available():
            return
        if not self.attachments_refreshing.acquire(blocking=False):
            return
        try:
            sessions = self.status_sessions()
            now = time.time()
            with self.lock:
                for old in [sid for sid, at in self.wanted.items() if now - at > WANTED_SECONDS]:
                    del self.wanted[old]
                wanted = sorted(self.wanted, key=self.wanted.get, reverse=True)
            fetched = 0
            for session_id in wanted:
                brief = data.attachments_brief(sessions.get(session_id) or {})
                if brief is None or not SESSION_ARG.match(session_id or ""):
                    continue
                key = (brief["total"], brief["latest"])
                with self.lock:
                    known = self.attachments.get(session_id)
                if known and known["key"] == key and now - (known.get("at") or 0) < ATTACHMENT_STALE_SECONDS:
                    continue
                if brief["total"] == 0:
                    rows, error = [], None
                elif fetched >= MAX_ATTACHMENT_FETCHES:
                    break
                else:
                    fetched += 1
                    try:
                        parsed, error = page_session_attachments(
                            self.status_project,
                            session_id,
                            self.initiative_cache,
                            time.monotonic() + ATTACHMENT_TIMEOUT_SECONDS,
                            submit=self._submit_background,
                            flight_scope="background",
                            record_timing=self._submit_timing,
                        )
                    except (Exception, SystemExit) as exc:
                        parsed, error = None, str(exc)[:300]
                    rows = None
                    if parsed is not None and isinstance(parsed.get("attachments"), list):
                        rows = parsed["attachments"]
                    elif parsed is not None:
                        error = parsed.get("error") if isinstance(parsed.get("error"), str) else "no attachments list"
                with self.lock:
                    self.attachments_rev += 1
                    if rows is not None:
                        self.attachments[session_id] = {"key": key, "rows": rows, "error": None, "at": time.time(),
                                                        "rev": self.attachments_rev}
                    else:  # keep the last good rows; the key stays old, so the next pass tries again
                        slot = self.attachments.setdefault(session_id, {"key": None, "rows": None, "at": None})
                        slot.update(error=error, rev=self.attachments_rev)
        finally:
            self.attachments_refreshing.release()

    def attachments_loop(self):
        while not self.stop.is_set():
            try:
                self.refresh_attachments()
            except Exception as error:
                sys.stderr.write(f"maestro-ui: attachments: {error}\n")
            self.attachments_wake.wait(ATTACHMENT_REFRESH_SECONDS)
            self.attachments_wake.clear()

    def attachments_view(self, session_id):
        """GET /api/attachments?session=SID, from the cache only: no process runs here. A session not in status, or
        bin/maestro without the optional names, gives available false."""
        if not maestro_lib.attachments_available():
            return {"available": False}
        session = self.status_sessions().get(session_id)
        brief = data.attachments_brief(session or {})
        if brief is None:
            return {"available": False}
        self.want_attachments(session_id)
        with self.lock:
            known = dict(self.attachments.get(session_id) or {})
        if known.get("key") != (brief["total"], brief["latest"]):
            self.attachments_wake.set()
        rows = data.attachment_rows({"attachments": known["rows"]}, self.media_url) if known.get("rows") is not None else None
        groups = data.attachment_groups(rows or [])
        return {"available": True, "session": session_id, "total": brief["total"], "loading": rows is None and not known.get("error"),
                "error": known.get("error"), "shown": len(rows) if rows is not None else 0,
                "groups": groups, "by_item": data.attachments_by_item(rows or [], groups),
                "exp": None if self.tailnet else media_exp()}

    def refresh_then_wake(self):
        self.refresh()
        self.attachments_wake.set()  # status may carry a new attachments key

    def sources_key(self):
        """A stat of every file status is read from that this server can name: a change in any is a reason
        to read it again. Each session's transcript and session file (where Claude Code writes busy or idle, in
        place) come from the last status read; the sessions folder changes when one starts or ends. The train's store
        is train.db in its state folder, where a write lands in the WAL first (#255). The project's store is
        maestro.db, with its WAL: a queue row, a push, the watch's snapshot, a note, a filing or a button changes what
        status shows."""
        return paths_key(self.source_paths())

    def source_paths(self):
        """sources_key's files: the fixed ones, and each session's transcript and session file from the last status."""
        paths = fixed_source_paths()
        sessions = self.status_sessions().values()
        found = {data._dict(s.get("transcript")).get("path") for s in sessions}
        found |= {os.path.join(maestro_lib.sessions_dir(), f"{s['pid']}.json") for s in sessions
                  if isinstance(s.get("pid"), int) and not isinstance(s.get("pid"), bool)}
        paths += sorted(p for p in found if isinstance(p, str))
        return paths

    def paired_refresh(self):
        """refresh_then_wake, and whether to read again at once (#782): a source that changed while status was read (a PR
        marked merged, an owner's reply) may not be in it. A source the read named for the first time has no earlier
        stat to compare: read again too."""
        paths = self.source_paths()
        before = paths_key(paths)
        self.refresh_then_wake()
        return paths_key(paths) != before or bool(set(self.source_paths()) - set(paths))

    def first_refresh_then_loop(self):
        """The first read, at once and off the request path: main() serves before it, loading (start_empty). Then the
        loop, whose first sources key is taken after this read, as it was when main() read first; with a reread when a
        source changed during it (paired_refresh)."""
        reread = False
        try:
            reread = self.paired_refresh()
        except Exception as error:  # a bad read must not end the loop
            sys.stderr.write(f"maestro-ui: {error}\n")
        self.refresh_loop(reread=reread)

    def refresh_loop(self, reread=False):
        """status: read again when a source changed, at most every REFRESH_GAP_SECONDS (a read costs seconds
        of CPU, and a working session's transcript changes all the time), and at least every REFRESH_SECONDS (Rex has no
        file to watch), or the gap after a read that failed (#1508). One loop for every page: none of this grows with
        the pages open. Started after the first read.
        A read during which a source changed (paired_refresh) is followed by one more at the next look, whatever the gap:
        one, never a chain, so a busy transcript costs no more than the gap allows."""
        last_key, last_at = self.sources_key(), time.monotonic()
        refreshed_deadline = None
        startup = reread  # the first read's follow-up is made whether or not a page is looking
        while not self.stop.wait(WATCH_SECONDS):
            try:
                # Taken from the stream's own ask (review round 4): a page that lapses and reconnects during a read
                # is never seen absent by a look.
                arrived, self.page_arrived = self.page_arrived, False
                looking = self.page_looking() or self.waiting_on_status()
                if reread and not looking and not startup:
                    reread = False  # #1299: nobody looking, so the next idle read has the change
                key = self.sources_key()
                since = time.monotonic() - last_at
                with self.lock:
                    deadline = data.parse_time(data._dict(data._dict(self.status["data"]).get("initiatives")).get("refresh_at"))
                    failed = self.status["error"]
                due = deadline and deadline != refreshed_deadline and datetime.now(timezone.utc) >= deadline
                # #1299: with nobody looking, every IDLE_REFRESH_SECONDS; a page that connects is read for at once.
                every, gap = (REFRESH_SECONDS, REFRESH_GAP_SECONDS) if looking else (IDLE_REFRESH_SECONDS,) * 2
                if due or arrived or reread or since >= every or ((failed or key != last_key) and since >= gap):
                    startup = False
                    if due:
                        refreshed_deadline = deadline
                    last_key, last_at = key, time.monotonic()  # taken before the read: a change during it reads again
                    reread = self.paired_refresh() and not reread
            except Exception as error:  # a bad read must not end the loop
                reread = False
                sys.stderr.write(f"maestro-ui: {error}\n")

    def items_loop(self):
        """The open items (#1511): read again as soon as maestro.db changes, whatever the status read is doing, and at
        least every REFRESH_SECONDS. A read that failed is made again after REFRESH_GAP_SECONDS. With nobody looking,
        every IDLE_REFRESH_SECONDS (#1299)."""
        last_key = last_at = None
        while not self.stop.is_set():
            try:
                key, now = paths_key(store_files()), time.monotonic()  # before the read: a change during it reads again
                since = None if last_at is None else now - last_at
                looking = self.page_looking()
                if (since is None or since >= (REFRESH_SECONDS if looking else IDLE_REFRESH_SECONDS)
                        or looking and (key != last_key or self.queue["error"] and since >= REFRESH_GAP_SECONDS)):
                    last_key, last_at = key, now
                    self.read_items()
            except Exception as error:  # a bad read must not end the loop
                sys.stderr.write(f"maestro-ui: {error}\n")
            self.stop.wait(WATCH_SECONDS)

    def page_looking(self):
        """Whether a page is connected (#1299): an event stream asked for events in the last PAGE_GONE_SECONDS (an open
        one asks at least every HEARTBEAT_SECONDS)."""
        asked = self.page_asked
        return asked is not None and time.monotonic() - asked < PAGE_GONE_SECONDS

    def page_asks(self):
        """An event stream asked for events (#1299): a page is looking, and one that arrives after none was is read for
        at the next look."""
        if not self.page_looking():
            self.page_arrived = True
        self.page_asked = time.monotonic()

    def waiting_on_status(self):
        """Keep the page cadence for sendable messages, including those awaiting discovery (#1299).
        A draft bound to a departed session waits for the owner."""
        waiting = [entry for entry in self.outbox.entries().values() if entry.get("state") == "requested"]
        if not waiting:
            return False
        target = self.maestro_target()
        with self.lock:
            found = target is not None or self.discovery_pending
        return any((found or not entry.get("draft_thread")) and not self.sender.stale_draft(entry, target)
                   for entry in waiting)

    def publish(self):
        """Build what the page shows, once for every page, and publish each part that changed: the state view whole
        (one snapshot per change, which the page draws from whole: hundreds of kilobytes on a busy status, so a hidden page
        asks for chat alone, #1301), compared as it stands still
        (steady); and for the chat, a nudge carrying its seq, since each page reads only the entries it lacks. The
        state's data is replaced on every build, its number only on a change: a page that connects gets current ages."""
        now = datetime.now(timezone.utc)
        state = self.state_view(now)
        held = steady(state, now.timestamp())
        chat = json.dumps(self.chat_view(self.chat.seq), sort_keys=True)
        with self.changed:
            fresh = False
            number = (self.published["state"] or (0, None))[0]
            if held != self.steady_state:
                self.steady_state = held
                number += 1
                fresh = True
            self.published["state"] = (number, json.dumps(state, ensure_ascii=False))
            if self.published["chat"] is None or self.published["chat"][2] != chat:
                number = (self.published["chat"] or (0,))[0] + 1
                self.published["chat"] = (number, json.dumps({"seq": self.chat.seq, "boot": self.boot}), chat)
                fresh = True
            # #1301: the urgent seen marks alone, for a hidden page's chat-only stream (the whole one has them in state).
            seen = json.dumps({"urgent_seen": state.get("urgent_seen") or {}}, sort_keys=True)
            if self.published["seen"] is None or self.published["seen"][1] != seen:
                self.published["seen"] = ((self.published["seen"] or (0,))[0] + 1, seen)
                fresh = True
            if fresh:
                self.changed.notify_all()

    def publish_loop(self):
        while not self.stop.is_set():
            try:
                self.publish()
                self.published_at = time.monotonic()
            except Exception as error:
                sys.stderr.write(f"maestro-ui: publish: {error}\n")
            self.stop.wait(PUBLISH_SECONDS)

    def next_events(self, sent, timeout=None, kinds=None):
        """[(kind, number, data)] published since `sent` ({kind: number}), waiting up to `timeout` for one, of `kinds`
        alone when given. [] when nothing came (a heartbeat is due) or the server is stopping."""
        def due():
            return [(kind, slot[0], slot[1]) for kind, slot in self.published.items()
                    if slot is not None and slot[0] != sent.get(kind) and (kinds is None or kind in kinds)]
        self.page_asks()
        with self.changed:
            self.changed.wait_for(lambda: due() or self.stop.is_set(), HEARTBEAT_SECONDS if timeout is None else timeout)
            self.page_asks()
            return [] if self.stop.is_set() else due()

    def stop_all(self):
        self.stop.set()
        self.trakker_restart.stop()
        with self.changed:
            self.changed.notify_all()  # every stream's wait ends
        with self.lock:
            cache = self._initiative_cache
            self._initiative_cache = None
        if cache is not None:
            cache.close()
        self._interactive_pool.shutdown(wait=False, cancel_futures=True)
        self._background_pool.shutdown(wait=False, cancel_futures=True)
        self._bulk_pool.shutdown(wait=False, cancel_futures=True)
        self._timing_pool.shutdown(wait=False, cancel_futures=True)
        self._mutation_pool.shutdown(wait=False, cancel_futures=True)

    def refresh_chat(self):
        target = self.maestro_target()
        path = (target or {}).get("transcript_path")
        if path:
            with self.lock:
                status, status_from = self.status["data"], self.status.get("read_from")
            self.chat.refresh(path, maestro_lib.inbox_path(), unread=data.unread_turns(status, status_from),
                              session_id=(target or {}).get("session_id"),
                              ride_along_words=self.sender.ride_along_words,
                              forwarder=data.forwarder_outage(status), codex=target.get("codex"))

    def loop(self, interval, work):
        while not self.stop.is_set():
            try:
                work()
            except Exception as error:  # a bad read must not end the loop
                sys.stderr.write(f"maestro-ui: {error}\n")
            self.stop.wait(interval)

    def version_loop(self):
        while not self.stop.wait(VERSION_LOOK_SECONDS):
            try:
                self.check_version()
            except Exception as error:  # a failed look must not end the loop
                sys.stderr.write(f"maestro-ui: {error}\n")

    def check_version(self):
        """#1650: the hourly fetch. The next status read shows what it found."""
        path = maestro_lib.self_update_checkout()
        if path:
            maestro_lib.fetch_if_older(path, VERSION_SECONDS)

    def self_update_view(self):
        """#1650: the banner's own Update, or None where a Maestro project owns the checkout and its controller updates
        it. Not offered in loopback mode, as the controller's isn't: a restart gives that page a new token, so an open
        tab couldn't come back to say how it went."""
        if maestro_lib.self_update_checkout() is None:
            return None
        return {"can_update": self.tailnet is not None, "run": self_update.view()}

    def start_update(self):
        """POST /api/self-update: run `maestro update`."""
        if self.tailnet is None or maestro_lib.self_update_checkout() is None:
            return 409, {"error": "This page can't update Maestro"}
        code, error = self_update.start()
        self.publish()
        return code, {"error": error} if error else {"ok": True}

    def dismiss_update(self):
        error = self_update.dismiss()
        self.publish()
        return (409, {"error": error}) if error else (200, {"ok": True})

    def start_threads(self):
        threading.Thread(target=self.first_refresh_then_loop, daemon=True).start()
        threading.Thread(target=self.items_loop, daemon=True).start()
        threading.Thread(target=self.loop, args=(CHAT_SECONDS, self.refresh_chat), daemon=True).start()
        threading.Thread(target=self.publish_loop, daemon=True).start()
        threading.Thread(target=self.attachments_loop, daemon=True).start()
        threading.Thread(target=self.sender.run, daemon=True).start()
        threading.Thread(target=self.version_loop, daemon=True).start()

    def facts_view(self, repos=None):
        """PR titles, links and descriptions from the release controller's cached facts, read only. No file, an unreadable
        one or a bad shape is no facts: the PR boxes fall back to a link, or to nothing."""
        path = maestro_lib.train_facts_path()
        try:
            info = os.stat(path)
            repo_key = tuple(sorted(k for k in repos if isinstance(k, str))) if isinstance(repos, dict) and repos else ()
            key = (info.st_mtime_ns, info.st_size, repo_key)
        except OSError:
            return {}
        with self.lock:
            if self.facts["key"] == key:
                return self.facts["view"]
        view = {}
        if info.st_size <= MAX_FACTS_BYTES:
            try:
                with open(path, encoding="utf-8") as handle:
                    view = data.facts_view(json.load(handle), repos=repos)
            except (OSError, ValueError, UnicodeDecodeError):
                view = {}
        with self.lock:
            self.facts = {"key": key, "view": view}
        return view

    # -- views

    def fill_pr_titles(self, agents):
        """#1048: a listed PR the facts don't name (deployed, or only linked from a transcript) takes its title from the
        PR-description read (pr_title), started once and kept: a placeholder the popup's own read replaces."""
        for agent in agents:
            for pr in data._list(data._dict(agent.get("working_on")).get("prs")):
                if isinstance(pr, dict) and not pr.get("title"):
                    slot = self.pr_title(pr.get("ref"))
                    if slot.get("state") == "ok" and slot.get("title"):
                        pr.update(title=slot["title"], title_placeholder=True)

    def state_view(self, now=None):
        now = now or datetime.now(timezone.utc)
        with self.lock:
            status, queue = self.status["data"], self.queue["data"]
            maestro = self.maestro
            how = self.maestro_how
            pending = self.discovery_pending
            errors = {"status": self.status["error"], "queue": self.queue["error"]}
            ages = {k: (now.timestamp() - v["at"]) if v["at"] else None for k, v in (("status", self.status),
                                                                                  ("queue", self.queue))}
        queue = data.with_item_sessions(queue, status)
        sid = (maestro or {}).get("session_id")
        attachments_on = maestro_lib.attachments_available()
        repos = status.get("repos") if isinstance(status, dict) else None
        facts = self.facts_view(repos)
        open_items = data.open_items_view(status, queue, now, media_url=self.media_url)
        agents = (data.build_agents(status, queue or {}, sid, now, facts,
                                    attachments_on, self.name_image_url) if status else [])
        self.fill_pr_titles(agents)
        with self.lock:
            revs = {k: v.get("rev") for k, v in self.attachments.items()}
        window = None if self.tailnet else media_exp()
        for agent in agents:
            if agent.get("attachments"):
                # rev changes when the cache does, or (loopback) when the signing hour does: the page refetches then.
                agent["attachments"]["rev"] = f"{revs.get(agent['session_id'])}-{window}"
        watch_mtime = watch_written_time()
        problems = [f"{k}: {v}" for k, v in errors.items() if v]
        stale = max((a for a in ages.values() if a is not None), default=None)
        top = data.top_bar(status, queue, agents, maestro, watch_mtime, now, "; ".join(problems) or None, stale,
                           found=maestro is not None or status is None)
        page_state = maestro_lib.page_state_read()
        trakker = self.trakker_view()
        projects = sorted({*project_names(), self.project}) if self.prefix and self.tailnet else []
        return {"now": iso_now(), "top": top, "mode": "tailnet" if self.tailnet else "loopback",
                "live_train_mount": self.live_train_mount,
                "train_mount": self.train_mount, "train_mount_problem": self.train_mount_problem,
                "project": self.project, "projects": projects if len(projects) > 1 else [],
                "open_items": open_items,
                "item_receipts": {i["id"]: i["receipt"] for i in data._list(data._dict(queue).get("queue"))
                                  if data._dict(i).get("receipt") and i.get("id")},
                "agents": agents, "waits": data.waits_view(status, self.name_image_url, trakker),
                "initiatives": data.initiatives_view(status, now, failed=bool(errors["status"])),
                "seats": data.seats_view(status) if status else None,
                "reviews": data.reviews_view(status),  # #737 PR 3: each PR's reviews, for its card
                "id_repos": sorted(k for k in data._dict(data._dict(status).get("repos")) if isinstance(k, str)),  # #498
                "maestro": {"session_id": sid, "nickname": (maestro or {}).get("nickname"),
                                              "how": how, "block": (maestro or {}).get("block"),
                                              # #1476: Start Trakker shows only when none runs and the page has looked
                                              "can_start": (not maestro and not pending and not self.delivery
                                                            and not self.start_blocked)},
                "trakker": trakker,  # #936: the name the page says for Trakker, and its picture
                "trakker_restart": self.trakker_restart.view(),
                "self_update": self.self_update_view(),
                "tools": project_tools.menu(),  # #1555
                "forwarder_banner": data.forwarder_banner(status),  # #1095
                "limits": data.limits_view(maestro_lib.page_limits_read(), now),  # #1295: the Stats view's Limits card
                "urgent_seen": page_state["urgent_seen"],
                "dismissed_writes": page_state["dismissed_writes"],
                "errors": errors, "ages": ages, "chat_error": self.chat.error,
                "sender_error": self.sender.last_error, "loaded": status is not None}

    def save_urgent_seen(self, body):
        """POST /api/urgent/seen {entries: [{id, at?}]} or {id, at?}: persist seen urgent alerts in maestro.db (#925)."""
        raw = body.get("entries") if "entries" in body else ([body] if "id" in body else None)
        if not isinstance(raw, list) or not raw or len(raw) > 200:
            return 400, {"error": "entries must be a non-empty list of up to 200 items"}
        entries = []
        for item in raw:
            if not isinstance(item, dict):
                return 400, {"error": "each entry must be an object"}
            eid = item.get("id")
            if not isinstance(eid, str) or not eid.strip() or len(eid) > 200 or any(ord(c) < 32 for c in eid):
                return 400, {"error": "invalid entry id"}
            at = item.get("at")
            if at is not None:
                if isinstance(at, bool) or not isinstance(at, (int, float)):
                    return 400, {"error": "invalid entry timestamp"}
                at = int(at)
            entries.append({"id": eid, "at": at})
        try:
            seen = maestro_lib.page_urgent_seen_save(entries)
        except Exception as error:
            return 500, {"error": f"couldn't save seen alerts: {error}"}
        self.publish()
        return 200, {"ok": True, "urgent_seen": seen}

    def refresh_limits(self, body):
        """POST /api/limits/refresh {tool}: ask that tool for its usage now (#1688). Answers once the page's state has the
        new reading, or with why there's none."""
        if set(body) != {"tool"} or body["tool"] not in [tool for tool, _label in data.LIMIT_TOOLS]:
            return 400, {"error": "Expected one tool"}
        problem = maestro_lib.refresh_limits(body["tool"])
        if problem:
            return 502, {"error": problem}
        self.publish()
        return 200, {"ok": True}

    def save_tab_seen(self, body):
        """POST /api/chat/seen {tab, mark}: how far the owner has seen Chat or Status, for every device (#1665)."""
        tab, mark = body.get("tab"), body.get("mark")
        if tab not in ("chat", "status") or type(mark) is not int or not 0 < mark < 2 ** 53:
            return 400, {"error": "expected a tab, chat or status, and a positive whole number"}
        try:
            seen = maestro_lib.page_tab_seen_save(tab, mark)
        except Exception as error:
            return 500, {"error": f"couldn't save what's been seen: {error}"}
        self.publish()
        return 200, {"ok": True, "tab_seen": seen}

    def save_dismissed_writes(self, body):
        """POST /api/writes/dismiss {mount, ids: [str|int]} or {mount, id}: persist dismissed writes in maestro.db (#925)."""
        mount = body.get("mount")
        if mount_problem(mount) is not None:
            return 400, {"error": "invalid train mount"}
        raw = body.get("ids") if "ids" in body else ([body.get("id")] if "id" in body else None)
        if not isinstance(raw, list) or not raw or len(raw) > 200:
            return 400, {"error": "ids must be a non-empty list of up to 200 items"}
        ids = []
        for wid in raw:
            if isinstance(wid, str):
                if not wid.strip() or len(wid) > 300 or any(ord(c) < 32 for c in wid):
                    return 400, {"error": "invalid write dismissal token"}
                ids.append(wid)
            elif isinstance(wid, int) and not isinstance(wid, bool) and wid > 0:
                ids.append(str(wid))
            else:
                return 400, {"error": "each write id must be a non-empty token or positive integer"}
        try:
            dismissed = maestro_lib.page_dismissed_writes_save(mount, ids)
        except Exception as error:
            return 500, {"error": f"couldn't save dismissed writes: {error}"}
        self.publish()
        return 200, {"ok": True, "dismissed_writes": dismissed}

    def portrait_url(self, name, info):
        identity = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)
        revision = hashlib.sha256(repr(identity).encode()).hexdigest()[:16]
        url = f"{NAME_IMAGE_PREFIX}{name}?rev={revision}"
        return url if self.tailnet else url + "&" + media_query(self.token, "name-image/" + name)

    def name_image_url(self, filename):
        try:
            fd, info = open_name_image(filename)
        except MediaRefused:
            return None
        os.close(fd)
        return self.portrait_url(filename, info)

    def open_name_image(self, filename):
        profiles = maestro_lib.pack_profiles(maestro_lib.names_source())
        # A name's GIF sits beside its PNG, the only one the pack names (#1635).
        if not any(row.get("image") == filename[:-4] + ".png" for row in profiles):
            raise MediaRefused(404, {"error": "not found"})
        fd, info = open_name_image(filename)
        return fd, info.st_size, data.MEDIA_TYPES[filename[-3:]][1]

    def photo_url(self, photo_id):
        url = PHOTO_PREFIX + photo_id
        return url if self.tailnet else url + "?" + media_query(self.token, "photo/" + photo_id)

    def with_photos(self, view, everything):
        """The owner's photos shown as photos (#219): each owner entry and outbox entry in the view loses its trailing
        photo lines (photos.split) and carries their ids instead, and photo_urls maps every id the conversation names,
        in `everything` as well as in the view, to a URL while its file is still stored. A gone one gets no URL."""
        ids = set()
        for entry in everything:
            if entry.get("kind") == "owner":
                ids.update(entry.get("photos") or ())
                ids.update(photos.split(entry.get("text"))[1])
        for group in ("entries", "outbox"):
            shown = []
            for entry in view.get(group) or []:
                if group == "outbox" or entry.get("kind") == "owner":
                    existing = list(entry.get("photos") or ())
                    text, found = photos.split(entry.get("text"))
                    if found:
                        existing.extend(found)
                        entry = dict(entry, text=text, photos=existing)
                    if existing:
                        ids.update(existing)
                shown.append(entry)
            view[group] = shown
        view["photo_urls"] = {photo_id: self.photo_url(photo_id) for photo_id in sorted(ids)
                              if photos.photo_path(photo_id)}
        return view

    def ride_along_events(self):
        project = maestro_lib.release_project(maestro_lib.project())
        if project is None:
            return []
        try:
            status, payload = owner_forward.forward(project[0], "ride-alongs", None, timeout=0.5)
        except OSError as error:
            sys.stderr.write(f"maestro-ui: cannot read ride-alongs: {error}\n")
            return []
        if status != 200:
            if status != 404:  # an older controller has no receipts to read
                sys.stderr.write(f"maestro-ui: ride-along read returned {status}\n")
            return []
        passed = maestro_lib.passed_ride_outcomes_fn()
        writes, notices = passed() if passed is not None else (set(), set())
        events = []
        for event in data._list(payload.get("events")):
            if (not isinstance(event, dict) or event.get("write_token") in writes
                    or any(notify in notices for notify in data._list(event.get("outcome_notices")))):
                continue
            details = data._dict(event.get("details"))
            repos = data._list(details.get("repos"))
            by_repo = data._dict(event.get("repo_outcomes"))
            if repos and by_repo:
                remaining = [repo for repo in repos
                             if not any(notify in notices for notify in data._list(by_repo.get(repo)))]
                if not remaining:
                    continue
                event = dict(event, details=dict(details, repos=remaining))
            events.append(event)
        return events

    def chat_view(self, after, posts_after=0):
        """The chat pane's two tabs: the conversation (conversation_view), then the status updates after id `posts_after`
        and how far each tab has been seen (#1665), which don't depend on a live session."""
        status = maestro_lib.page_status_read(posts_after)
        return {**self.conversation_view(after), "posts": status["posts"], "tab_seen": status["tab_seen"]}

    def answering(self, maestro):
        """Trakker is working on something the owner wrote, not on an automatic update (#1665)."""
        return maestro.get("state") == "working" and self.chat.answering

    def conversation_view(self, after):
        with self.lock:
            maestro = self.maestro or {}
            how = self.maestro_how
            discovery_pending = self.discovery_pending
        unavailable = maestro_lib.chat_unavailable()
        if self.delivery:
            maestro = self.delivery.page_session() or {}
            seq, _entries, _seqs, _mark, sid, loaded = self.chat.snapshot
            if not maestro or maestro["session_id"] != sid:
                if maestro and not unavailable and not loaded and seq == 0:
                    return self.with_photos({"seq": 0, "order": [], "entries": [], "loading": True,
                                             "working": self.answering(maestro), "outbox": self.sender.view(),
                                             "boot": self.boot, "session_id": maestro.get("session_id")}, ())
                unavailable = "managed chat unavailable, waiting for a verified session"
        elif not unavailable and not discovery_pending and how is not None and not (chat.maestro_target(maestro) or {}).get("transcript_path"):
            seq, _entries, _seqs, _mark, _sid, loaded = self.chat.snapshot
            if not loaded and seq == 0:
                unavailable = how or "chat unavailable, no live coordinator"
        if unavailable:
            # bin/maestro lost clean or command_of: no conversation rows at all, never unredacted ones.
            return self.with_photos({"seq": 0, "order": [], "entries": [], "unavailable": unavailable,
                                     "working": self.answering(maestro), "outbox": self.sender.view(),
                                     "boot": self.boot, "session_id": maestro.get("session_id")}, ())
        # The snapshot first, then the outbox shown against its mark: a send is one bubble, pending or received (#89).
        view, mark, everything = self.chat.read_snapshot(after)
        view["working"] = self.answering(maestro)
        view["outbox"] = self.sender.view(mark)
        view["boot"] = self.boot
        return self.with_photos(view, everything)


# ---- HTTP

def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "maestro-ui"
        sys_version = ""

        def log_message(self, fmt, *args):
            pass

        def end_headers(self):
            # Every response, http.server's own send_error (a bad request line, an unknown method) included. A media
            # response sends MEDIA_SECURITY_HEADERS in their place, never both: one CSP per response.
            for name, value in getattr(self, "security_headers", None) or SECURITY_HEADERS:
                self.send_header(name, value)
            self.security_headers = None
            super().end_headers()

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _owner_call(self, method, path, raw):
            """A controller call from the page, after the guard has checked the owner's login: sent to that project's
            owner socket (owner_forward.py), and its status and body sent back as they came."""
            segment, route = re.fullmatch(TRAIN_API_PATTERN, path).groups()
            found = mount_state(segment)
            if found is None:
                return self._send(404, {"ok": False, "error": f"no release project is mounted at {segment}"})
            state, owner = found
            # The project's own owner: the page's login is not enough for it. The controller checks only that it has one.
            if owner is None or header_values(self.headers, LOGIN_HEADER) != [owner]:
                return self._send(403, {"ok": False, "error": "refused: not signed in as this project's owner"})
            wanted = owner_forward.ROUTES.get(route)
            if wanted is None:
                return self._send(404, {"ok": False, "error": "not found"})
            if method != wanted:
                return self._send(405, {"ok": False, "error": f"{route} takes {wanted} only"})
            payload, why = None, None
            if method == "GET":
                payload, why = owner_forward.read_payload(route, urlparse(self.path).query)
            if why:
                return self._send(400, {"ok": False, "error": why})
            if method == "POST":
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    payload = None
                if not isinstance(payload, dict):
                    return self._send(400, {"ok": False, "error": "refused: the body must be a JSON object"})
            self._send(*owner_forward.forward(state, route, payload))

        def _guard(self, method):
            parts = urlparse(self.path)
            # The prefix comes off before the guard: its rules (the token on /api/, a POST only there) see the route.
            path, redirect = route_path(parts.path, app.prefix)
            problem = request_problem(method, path, self.headers, app.token, app.port, app.tailnet, parts.query)
            if problem:
                self._send(problem[0], {"error": problem[1]})
                return None
            if getattr(app, "shared", False) and not own_path(parts.path, app.prefix, app.project, app.tailnet):
                self._send(404, {"error": "not found"})
                return None
            if redirect:
                self.send_response(308)
                self.send_header("Location", redirect)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return None
            return path

        def do_GET(self):
            with maestro_lib.timing_run(api_timing_path("GET", route_path(urlparse(self.path).path, app.prefix)[0])) as run:
                self.get()
                run["exit"] = self.sent_status

        def do_POST(self):
            with maestro_lib.timing_run(api_timing_path("POST", route_path(urlparse(self.path).path, app.prefix)[0])) as run:
                self.post()
                run["exit"] = self.sent_status

        sent_status = None  # a timed answer's exit is its HTTP status (#776)

        def send_response(self, code, message=None):
            self.sent_status = code
            super().send_response(code, message)

        def get(self):
            path = self._guard("GET")
            if path is None:
                return
            if path == "/":
                self._send(200, page_html(app.prefix), STATIC_FILES["/"][1])
            elif path == "/static/app.js":
                _, ctype = STATIC_FILES[path]
                mode = getattr(app, "bundle_mode", DEFAULT_BUNDLE_MODE)
                try:
                    data = read_bundle(mode)
                except (OSError, ValueError) as error:
                    self._send(500, {"error": str(error)})
                else:
                    self._send(200, data, ctype)
            elif path in STATIC_FILES:
                name, ctype = STATIC_FILES[path]
                with open(os.path.join(STATIC_DIR, name), "rb") as handle:
                    self._send(200, handle.read(), ctype)
            elif path == "/api/state":
                self._send(200, app.state_view())
            elif path == "/api/settings":
                self._send(*app.settings_view())
            elif path == "/api/unblock":
                query = parse_qs(urlparse(self.path).query)
                session = app.unblock_agent((query.get("session") or [""])[0])
                if session is None:
                    return self._send(404, {"error": "No live terminal for this agent in a blocked or unknown state."})
                self._send(*unblock.read(session, app.token))
            elif app.tailnet and re.fullmatch(TRAIN_API_PATTERN, path):
                self._owner_call("GET", path, None)
            elif path == EVENTS_PATH:
                self._events()
            elif path.startswith(MEDIA_PREFIX):
                self._media(path[len(MEDIA_PREFIX):])
            elif path.startswith(PHOTO_PREFIX):
                self._media(path[len(PHOTO_PREFIX):], open_photo)
            elif path.startswith(NAME_IMAGE_PREFIX):
                self._media(path[len(NAME_IMAGE_PREFIX):], app.open_name_image)
            elif path == "/api/attachments":
                query = parse_qs(urlparse(self.path).query)
                self._send(200, app.attachments_view((query.get("session") or [""])[0]))
            elif path == "/api/pr-body":
                query = parse_qs(urlparse(self.path).query)
                self._send(200, app.pr_body((query.get("ref") or [""])[0]))
            elif path == "/api/stats":
                query = parse_qs(urlparse(self.path).query)
                code, body = app.stats_view(query)
                self._send(code, body)
            elif path == "/api/tools/run":
                query = parse_qs(urlparse(self.path).query)
                self._send(*app.tools.view((query.get("name") or [""])[0]))
            elif path == "/api/id":
                query = parse_qs(urlparse(self.path).query)
                self._send(200, app.id_card((query.get("ref") or [""])[0]))
            elif path == "/api/initiative":
                self._send(*app.initiative_detail(parse_qs(urlparse(self.path).query)))
            elif path == "/api/engagement":
                query = parse_qs(urlparse(self.path).query)
                self._send(200, app.engagement_view((query.get("id") or [""])[0], (query.get("task") or [None])[0],
                                                       (query.get("state") or [None])[0], (query.get("since") or [None])[0],
                                                       (query.get("rev") or [None])[0]))
            elif path in ("/api/open-items/source", "/api/open-items/history"):
                query = parse_qs(urlparse(self.path).query)
                if set(query) != {"id"} or len(query["id"]) != 1:
                    return self._send(400, {"error": "Expected one reference"})
                op = path.rsplit("/", 1)[1]
                value = query["id"][0]
                if not re.fullmatch(r"q[1-9][0-9]{0,8}" if op == "source" else r"[0-9]{1,8}", value):
                    return self._send(400, {"error": "Invalid reference"})
                status, payload = app.open_items_source(value) if op == "source" else app.open_items_history(value)
                self._send(status, payload)
            elif path == "/api/chat":
                query = parse_qs(urlparse(self.path).query)
                try:
                    after = int((query.get("after") or ["0"])[0])
                except ValueError:
                    after = 0
                req_boot = (query.get("boot") or [""])[0]
                if req_boot and req_boot != app.boot:
                    after = 0
                posts = (query.get("posts") or [""])[0]  # sent only by a page that has some (#1665)
                self._send(200, app.chat_view(after, **({"posts_after": int(posts)} if re.fullmatch("[0-9]{1,15}", posts) else {})))
            else:
                self._send(404, {"error": "not found"})

        def _events(self):
            """GET /api/events: server-sent events until the page goes or the server stops (#253). What's published
            now first, so a page that connects, or reconnects, has the current state at once; then each change as it's
            published, and a ping every HEARTBEAT_SECONDS with none, whose failed write ends a dead page's thread.
            With only=chat (a hidden page, #1301), chat events, urgent seen marks and pings: no state, ~480 KB a change."""
            only = parse_qs(urlparse(self.path).query).get("only") or []
            kinds = {"chat", "seen"} if only == ["chat"] else {"state", "chat"}
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            sent = {}
            try:
                self.wfile.write(f"retry: {RETRY_MS}\n\n".encode("utf-8"))
                self.wfile.flush()
                while not app.stop.is_set():
                    events = app.next_events(sent, kinds=kinds)
                    if app.stop.is_set():
                        break
                    out = [f"event: {kind}\ndata: {data}\n\n" for kind, _number, data in events] or ["event: ping\ndata: {}\n\n"]
                    self.wfile.write("".join(out).encode("utf-8"))
                    self.wfile.flush()
                    sent.update({kind: number for kind, number, _data in events})
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass  # the page went
            except OSError as error:
                if error.errno not in (errno.EPIPE, errno.ECONNRESET):
                    raise

        def _media(self, attachment_id, opener=open_attachment):
            try:
                fd, size, mime = opener(attachment_id)
            except MediaRefused as refused:
                return self._send(refused.status, refused.body)
            sec_headers = (HTML_ATTACHMENT_HEADERS if opener is open_attachment and mime == "text/html; charset=utf-8"
                           else MEDIA_SECURITY_HEADERS)
            try:
                wanted = parse_range(self.headers.get("Range"), size)
                if wanted == "unsatisfiable":
                    self.security_headers = sec_headers
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    return
                start, end = wanted if wanted else (0, size - 1)
                self.security_headers = sec_headers
                self.send_response(206 if wanted else 200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(end - start + 1))
                if wanted:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Disposition", media_disposition(attachment_id))
                self.send_header("Cache-Control", MEDIA_CACHE)
                self.end_headers()
                offset = start
                while offset <= end:
                    chunk = os.pread(fd, min(MEDIA_CHUNK_BYTES, end - offset + 1), offset)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    offset += len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # browsers drop video requests all the time
            except OSError as error:
                if error.errno not in (errno.EPIPE, errno.ECONNRESET):
                    raise
            finally:
                os.close(fd)

        def post(self):
            path = self._guard("POST")
            if path is None:
                return
            length = int(self.headers["Content-Length"])
            raw = self.rfile.read(length)
            if len(raw) != length:
                return self._send(400, {"error": "incomplete request body"})
            if app.tailnet and re.fullmatch(TRAIN_API_PATTERN, path):
                return self._owner_call("POST", path, raw)
            if path == PHOTO_UPLOAD:
                raw_name = self.headers.get("X-Maestro-Filename")
                filename = urllib.parse.unquote(raw_name) if raw_name else None
                try:
                    photo_id = photos.save(raw, filename=filename)
                except photos.PhotoRefused as refused:
                    return self._send(refused.status, {"error": refused.message})
                return self._send(200, {"id": photo_id, "url": app.photo_url(photo_id),
                                        "name": photos.file_name(photo_id),
                                        "kind": "image" if photos.is_photo_id(photo_id) else "file"})
            if path == INITIATIVE_ATTACHMENT_UPLOAD:
                raw_name = self.headers.get("X-Maestro-Filename")
                filename = urllib.parse.unquote(raw_name) if raw_name else None
                raw_cap = self.headers.get("X-Maestro-Caption")
                caption = urllib.parse.unquote(raw_cap) if raw_cap else None
                query = parse_qs(urlparse(self.path).query)
                return self._send(*app.pin_initiative_attachment(query, raw, filename=filename, caption=caption))
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return self._send(400, {"error": "bad JSON"})
            if not isinstance(body, dict):
                return self._send(400, {"error": "bad JSON"})
            if path == "/api/unblock":
                session = app.unblock_agent(body.get("session"))
                if session is None:
                    return self._send(404, {"error": "No live terminal for this agent in a blocked or unknown state."})
                return self._send(*unblock.send(session, app.token, body,
                                                self.headers.get(LOGIN_HEADER) if app.tailnet else None))
            if path == "/api/send":
                # Tailnet mode: _guard has already refused any request without exactly one login header, the owner's.
                logins = header_values(self.headers, LOGIN_HEADER) if app.tailnet else []
                login = logins[0] if len(logins) == 1 else None
                # Photo ids only: each becomes a line naming its stored file (photos.message), and the whole is the text.
                text, problem = photos.message(body.get("text"), body.get("photos"))
                if problem:
                    return self._send(400, {"error": problem})
                entry_id, problem = app.sender.request(text, body.get("key"), login=login, from_page=True)
                if problem:
                    return self._send(400, {"error": problem})
                return self._send(200, {"id": entry_id})
            if path == "/api/cancel":
                problem = app.sender.cancel(str(body.get("id") or ""))
                if problem:
                    return self._send(409, {"error": problem})
                return self._send(200, {"ok": True})
            if path == "/api/open-items/answer":
                if not valid_open_items_answer_body(body):
                    return self._send(400, {"error": "Invalid answer fields"})
                return self._send(*app.open_items_answer(body))
            if path == "/api/initiative/note":
                return self._send(*app.add_initiative_note(body))
            if path == "/api/initiative/attachment/remove":
                return self._send(*app.remove_initiative_attachment(body))
            if path == "/api/engagement/note":  # #285: past _guard, so the owner's (token, or his tailnet login)
                return self._send(*app.add_note(body))
            if path == "/api/urgent/seen":
                with app.jobs.running(time.monotonic() + MAESTRO_TIMEOUT_SECONDS):
                    answer = app.save_urgent_seen(body)
                return self._send(*answer)
            if path == "/api/chat/seen":
                with app.jobs.running(time.monotonic() + MAESTRO_TIMEOUT_SECONDS):
                    answer = app.save_tab_seen(body)
                return self._send(*answer)
            if path == "/api/writes/dismiss":
                with app.jobs.running(time.monotonic() + MAESTRO_TIMEOUT_SECONDS):
                    answer = app.save_dismissed_writes(body)
                return self._send(*answer)
            if path == "/api/settings":
                # The tailnet guard has already verified that exactly one login header matches the page owner.
                login = self.headers.get(LOGIN_HEADER) if app.tailnet else None
                return self._send(*app.save_settings(body, login=login))
            if path == "/api/tools/run":
                if set(body) != {"name"} or not isinstance(body["name"], str):
                    return self._send(400, {"error": "Expected a tool's name only"})
                login = self.headers.get(LOGIN_HEADER) if app.tailnet else None  # the guard checked there's just one
                return self._send(*app.tools.start(body["name"], login=login))
            if path == "/api/limits/refresh":
                return self._send(*app.refresh_limits(body))
            if path == "/api/self-update":
                return self._send(*app.start_update())
            if path == "/api/self-update/dismiss":
                return self._send(*app.dismiss_update())
            if path == "/api/trakker/restart":
                snapshot, code, error = app.trakker_restart.start(body.get("mode"))
                if error:
                    return self._send(code, {"error": error})
                return self._send(code, {"ok": True, "restart": snapshot})
            if path == "/api/trakker/start":
                snapshot, code, error = app.trakker_restart.launch()
                if error:
                    return self._send(code, {"error": error})
                return self._send(code, {"ok": True, "restart": snapshot})
            if path == "/api/trakker/restart/dismiss":
                error = app.trakker_restart.dismiss()
                if error:
                    return self._send(409, {"error": error})
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "not found"})

        def do_PUT(self):
            self._guard("PUT")

        do_DELETE = do_PATCH = do_OPTIONS = do_PUT

    return Handler


STARTED_CODE = {}  # {"code": head_commit()}: the commit this server started on (#109), set as it starts


def write_ui_json(app, url):
    directory = maestro_lib.state_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=directory, prefix=".ui.json.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            # code: the commit this server started on, for the release controller's running-code check (#109).
            json.dump({"url": url, "port": app.port, "token": None if app.tailnet else app.token, "pid": app.supervisor_pid,
                       "page_pid": os.getpid(), "project": app.status_project,
                       "started_at": iso_now(), "mode": "tailnet" if app.tailnet else "loopback",
                       "owner": app.tailnet.owner if app.tailnet else None, "code": STARTED_CODE.get("code"),
                       # The page service's own commit (#1658): its pages can be newer, started again after an update.
                       **({"service": STARTED_CODE.get("service")} if app.shared else {})}, handle)
            handle.write("\n")
        os.replace(temp, os.path.join(directory, "ui.json"))
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def store_files():
    """The project's maestro.db and its WAL, where a write lands first."""
    store = maestro_lib.store_path()
    return [store, store + "-wal"]


def fixed_source_paths():
    """The files status reads whatever sessions there are (sources_key's first part): the names file, the
    train's store and its WAL, the project's maestro.db and its WAL, the controller's facts and the sessions folder."""
    store = os.path.join(maestro_lib.train_state_path(), "train.db")
    project = os.path.join(maestro_lib.maestro_project_root(), maestro_lib.project(), "project.json")
    return [maestro_lib.names_path(), project, store, store + "-wal", *store_files(), maestro_lib.train_facts_path(),
            maestro_lib.sessions_dir()]


def paths_key(paths):
    key = []
    for path in paths:
        try:
            info = os.stat(path)
            key.append((path, info.st_mtime_ns, info.st_size))
        except (OSError, TypeError, ValueError):
            key.append((path, None, None))
    return tuple(key)


def take_instance_lock():
    directory = maestro_lib.state_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(directory, "ui.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def launch_parser():
    parser = argparse.ArgumentParser(prog="maestro-ui", description="A local web page over Maestro.")
    parser.add_argument("--check-watchdog", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--maestro", help="Maestro's session: an id, an id prefix of 8+, or a nickname")
    parser.add_argument("--every-project", action="store_true",
                        help="serve every project's page on this one port, each under /NAME (#1658)")
    parser.add_argument("--open", action="store_true", help="open the page in the browser")
    parser.add_argument("--tailnet", action="store_true",
                        help="serve behind tailscale serve: every request needs --owner's login, no token")
    parser.add_argument("--owner", help="tailnet mode: the owner's Tailscale-User-Login")
    parser.add_argument("--host", action="append", default=[],
                        help="tailnet mode: a host name (or name:port) the page is published under; repeatable")
    parser.add_argument("--public-port", type=int,
                        help="tailnet mode: the HTTPS port tailscale serve publishes on, for the page's URL "
                             "(needed unless the first --host has :PORT)")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--project", help="the release project whose controller the page calls: its page_mount, from "
                                         "~/.maestro/projects/NAME/project.json")
    where.add_argument("--train-mount", metavar="PATH",
                       help="the release controller's mount on this origin, in place of --project's")
    parser.add_argument("--bundle-mode", choices=BUNDLE_MODES,
                        default=os.environ.get("MAESTRO_UI_BUNDLE_MODE") or DEFAULT_BUNDLE_MODE,
                        help="which app.js to serve at /static/app.js ('static' or 'release')")
    return parser


class PageServer(ThreadingHTTPServer):
    """The page's HTTP server, on a port of its own, or on the connections a page service hands it (#1658).

    HTTPServer looks its address's name up between taking the port and listening. The page never uses the name, and a Mac
    can take longer over it than the watchdog waits, so the page never came up (#1624)."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def __init__(self, port, handler, connections=None):
        super().__init__(("127.0.0.1", port), handler, bind_and_activate=connections is None)
        self.handed = connections is not None
        if self.handed:
            self.socket.close()
            self.socket, self.server_address = connections, ("127.0.0.1", port)

    def get_request(self):
        return page_service.take(self.socket) if self.handed else super().get_request()


class HistoryFound(Exception):
    """A stopped project's settings or history are back, so its page can start."""


class StoppedPage:
    """What a stopped project's page is (#1576): the reason, under the page's own guard, and nothing read or written.
    It keeps the watchdog's pulse, and ends once the project can start, so that the supervisor starts the real page."""
    CHECK_SECONDS = 5

    def __init__(self, problem, channel, project, port, tailnet, connections=None):
        self.problem, self.channel, self.tailnet, self.port = problem, channel, tailnet, port
        self.connections, self.project = connections, project
        self.prefix = "/" + project if tailnet is not None or connections else None
        self.token = secrets.token_urlsafe(32)
        self.last_pulse = 0.0
        self.published_at = self.checked_at = time.monotonic()
        self.jobs = page_watchdog.Jobs()

    def tick(self):
        now = self.published_at = time.monotonic()
        page_watchdog.pulse(self.channel, self)
        if now - self.checked_at >= self.CHECK_SECONDS:
            self.checked_at = now
            self.problem = maestro_lib.stop_problem()
            if self.problem is None:
                raise HistoryFound

    def handler(page):
        class Handler(BaseHTTPRequestHandler):
            server_version = "maestro-ui"
            sys_version = ""

            def log_message(self, fmt, *args):
                pass

            def end_headers(self):
                for name, value in SECURITY_HEADERS:
                    self.send_header(name, value)
                super().end_headers()

            def answer(self):
                parts = urlparse(self.path)
                path, _redirect = route_path(parts.path, page.prefix)
                refused = request_problem(self.command, path, self.headers, page.token, page.port, page.tailnet, parts.query)
                if refused:
                    code, words = refused
                elif page.connections and not own_path(parts.path, page.prefix, page.project, page.tailnet):
                    refused = code, words = 404, "not found"
                else:
                    code, words = 503, page.problem or "Maestro is starting"
                if refused or path.startswith("/api/"):
                    kind, body = "application/json", json.dumps({"ok": False, "error": words}, ensure_ascii=False)
                else:
                    kind, body = "text/html", ("<!doctype html><meta charset=utf-8><meta name=viewport content="
                                               "'width=device-width'><title>Maestro is stopped</title>"
                                               f"<h1>Maestro is stopped</h1><p>{html.escape(words)}</p>")
                raw = body.encode("utf-8")
                self.close_connection = True  # a POST's body is never read
                self.send_response(code)
                self.send_header("Content-Type", f"{kind}; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = answer

        return Handler

    def serve(self):
        """The exit status: 3 once the project can start, which its supervisor answers with a new page."""
        try:
            server = PageServer(self.port, self.handler(), self.connections)
        except OSError as error:
            sys.stderr.write(f"maestro-ui: can't listen on 127.0.0.1:{self.port}: {error}\n")
            return 2
        self.port = server.server_address[1]
        server.daemon_threads = True
        server.service_actions = self.tick
        sys.stderr.write(f"maestro-ui: {self.problem}\n")
        try:
            server.serve_forever()
        except HistoryFound:
            return 3
        except (KeyboardInterrupt, page_service.ServiceGone):
            pass
        finally:
            server.server_close()
        return 0


def tailnet_from(args):
    """(the Tailnet these flags ask for or None, what's wrong with them or None)."""
    if not args.tailnet:
        if args.owner or args.host or args.public_port is not None:
            return None, "--owner, --host and --public-port are for --tailnet mode"
        return None, None
    hosts = [h.strip() for h in args.host if h.strip()]
    if not args.owner or not hosts:
        return None, "--tailnet needs --owner LOGIN and at least one --host HOSTNAME[:PORT]"
    if any(header_host(h)[0] is None for h in hosts):
        return None, "a --host must be a host name, optionally with :PORT"
    if args.public_port is not None and not 0 < args.public_port < 65536:
        return None, "--public-port must be a port number"
    tailnet = Tailnet(args.owner, hosts, args.public_port)
    return tailnet, tailnet.url_problem()


def bundle_problem(mode):
    """Why the page's built app can't be served, or None."""
    if mode == "release":
        try:
            read_bundle("release")
        except (OSError, ValueError) as error:
            return str(error)
    return None


def page_arguments(args, port):
    """The flags every page of a page service gets from the service's own (#1658), as parsed."""
    words = ["--port", str(port), *(["--bundle-mode", args.bundle_mode] if args.bundle_mode else [])]
    if args.tailnet:
        words += ["--tailnet", f"--owner={args.owner}", *(f"--host={host}" for host in args.host)]
        words += [f"--public-port={args.public_port}"] if args.public_port is not None else []
    return words


def page_service_problem(args):
    """Why a page service can't have these flags, or None: what would stop every page, said before any is started."""
    for given, flag in ((args.project, "--project"), (args.train_mount, "--train-mount"), (args.maestro, "--maestro"),
                        (args.open, "--open"), (args.check_watchdog, "--check-watchdog")):
        if given:
            return f"{flag} is for one project's page, not --every-project"
    if not 0 < args.port < 65536:
        return "--every-project needs a --port from 1 to 65535"
    return tailnet_from(args)[1] or bundle_problem(args.bundle_mode)


def serve_every_project(args, launcher):
    """The page service (#1658): the same settings for every page, and --project for each."""
    if problem := page_service_problem(args):
        sys.stderr.write(f"maestro-ui: {problem}\n")
        return 2
    os.environ[page_service.SERVICE_CODE] = json.dumps(maestro_lib.head_commit(__file__))
    each = page_arguments(args, args.port)
    return page_service.run(args.port, served_projects,
                            lambda name: [sys.executable, launcher, *each, "--project", name])


def main(argv=None, *, launcher=None):
    args = launch_parser().parse_args(argv)
    if args.every_project:
        return serve_every_project(args, launcher)
    if args.project is not None:
        if not PROJECT_NAME.fullmatch(args.project):
            sys.stderr.write(f"maestro-ui: --project {json.dumps(args.project)} isn't a project name "
                             "([A-Za-z0-9][A-Za-z0-9_-]*)\n")
            return 2
        if args.project in RESERVED_PROJECT_NAMES:
            sys.stderr.write(f"maestro-ui: --project {json.dumps(args.project)} is reserved: the page's own routes and "
                             f"the controller's mount use it ({', '.join(sorted(RESERVED_PROJECT_NAMES))})\n")
            return 2
        # Before anything reads a Maestro path: maestro_lib's paths and every `maestro` child follow it (bin/maestro
        # reads MAESTRO_PROJECT), so this page is that project's Maestro.
        os.environ["MAESTRO_PROJECT"] = args.project
    elif not os.environ.get("MAESTRO_PROJECT"):
        sys.stderr.write("maestro-ui: name the project this page is for, with --project NAME or MAESTRO_PROJECT\n")
        return 2
    project = os.environ["MAESTRO_PROJECT"]
    if launcher and page_watchdog.CHANNEL not in os.environ:
        return page_watchdog.supervise(launcher, project, check=args.check_watchdog)
    mount, mount_why = train_mount(args.project, args.train_mount)
    if mount_why and (args.project is not None or args.train_mount is not None):
        sys.stderr.write(f"maestro-ui: no release controller on the page: {mount_why}\n")
    tailnet, problem = tailnet_from(args)
    if problem:
        sys.stderr.write(f"maestro-ui: {problem}\n")
        return 2
    connections = page_service.inherited()
    stopped = maestro_lib.stop_problem()
    # Both upgrade_store and the first status read can erase pre-29 staged assignments.
    try:
        version = None if stopped else read_store_meta("version")
        if version is not None and int(version) < 29:
            sys.stderr.write(f"maestro-ui: found store version {version} at {maestro_lib.store_path()}. "
                             "Upgrade separately to version 29 or later before the automatic initiative reset\n")
            return 2
    except (sqlite3.Error, ValueError) as error:
        sys.stderr.write(f"maestro-ui: can't check store version before upgrade: {error}\n")
        return 2
    try:
        channel = page_watchdog.handshake(project)
    except (KeyError, ValueError, OSError):
        sys.stderr.write("maestro-ui: no matching page watchdog\n")
        return 2
    if args.check_watchdog:
        status_dependencies()
        os.close(channel)
        print(json.dumps({"project": project, "directory": maestro_lib.state_dir(),
                          **({"stopped": stopped} if stopped else {})}), flush=True)
        return 0
    if stopped:
        return StoppedPage(stopped, channel, project, args.port, tailnet, connections).serve()
    STARTED_CODE["code"] = maestro_lib.head_commit(__file__)
    STARTED_CODE["service"] = json.loads(os.environ.pop(page_service.SERVICE_CODE, "null"))
    lock_fd = take_instance_lock()
    if lock_fd is None:
        sys.stderr.write("maestro-ui: another maestro-ui is running (its address is in ui.json)\n")
        return 2
    problem = maestro_lib.upgrade_store()  # #1006: before the first read, as a deploy restarts the page with no write
    if problem:
        sys.stderr.write(f"maestro-ui: couldn't upgrade maestro.db: {problem}\n")
        if version is not None and int(version) < 31:
            return 2
    problem = bundle_problem(args.bundle_mode)
    if problem:
        sys.stderr.write(f"maestro-ui: {problem}\n")
        return 2
    app = App(maestro_override=args.maestro, port=args.port, tailnet=tailnet, train_mount=mount,
              train_mount_problem=mount_why, project=args.project, bundle_mode=args.bundle_mode,
              shared=connections is not None)
    try:
        server = PageServer(args.port, make_handler(app), connections)
    except OSError as error:
        sys.stderr.write(f"maestro-ui: can't listen on 127.0.0.1:{args.port}: {error}\n")
        return 2
    app.supervisor_pid = os.getppid()
    server.service_actions = lambda: page_watchdog.pulse(channel, app)
    app.port = server.server_address[1]
    server.daemon_threads = True
    if tailnet:
        url = tailnet.url() + (app.prefix[1:] + "/" if app.prefix else "")  # the page's own address, under its mount
    else:
        url = f"http://127.0.0.1:{app.port}{app.prefix or ''}/#t={app.token}"
    write_ui_json(app, url)
    if tailnet:
        sys.stderr.write(f"maestro-ui: tailnet mode on 127.0.0.1:{app.port}, owner {tailnet.owner}, "
                         f"hosts {', '.join(tailnet.hosts)}, release controller {app.train_mount or 'none'}\n")
    print(url, flush=True)
    photos.prune()  # and on each upload
    # No `maestro` process before serving (#377): status takes seconds, and a page asking meanwhile
    # would get nothing. The page shows it's loading until the first read, on its thread, lands; the chat loop reads at once.
    app.start_empty()
    app.start_threads()
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except (KeyboardInterrupt, page_service.ServiceGone):
        pass
    finally:
        app.stop_all()
        app.sender.stop.set()
        app.sender.wake.set()
    return 0
