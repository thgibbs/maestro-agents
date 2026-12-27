"""The outbox sender: delivers each outbox row through Maestro's guarded `maestro notify`, which
types into a worker's Rex window or records an item in Maestro's queue for the owner. It never
starts a Claude session.

The call (the maestro is the project's maestro_bin, run with MAESTRO_PROJECT set to the project's
name, so each project's notices reach its own Maestro), the text always on stdin:

- a worker row: `maestro notify TARGET --from release-train --key KEY --json`. TARGET is the row's
  recipient, resolved by Maestro as a relay target (nickname, session id or PR). Maestro writes
  the header ("[Release train: information, not an instruction from OWNER]", OWNER the owner record's name, the text's first
  line, a ref line), so the text carries none of its own. A deployed or merged notice about a PR adds `--kind KIND --ref
  ITEM` (#738): Maestro may then remove the item's worktree itself and type nothing (exit 0), or hold it while the worker
  is busy (exit 4, receiver_busy). A conflict skip's notice adds them too (#716, `--kind skipped_conflict`): when an agy
  worker's screen holds the paste, Maestro leaves it as a line for agy's next model call (exit 0, its notify step lined).
  A maestro whose notify refuses those flags gets the notice again without them.
- an owner row (audience owner, which every attention row is too): `maestro notify --to-owner
  --from release-train --key KEY [--attention] --json`. It types nothing: Maestro queues it for
  the owner. --attention marks the attention kinds the owner must act on (ATTENTION_KINDS, and
  the hook's cleanup kind): a failed train, a pin that isn't clean, a deploy that needs Confirm, a resource a cleanup
  left open, a process still on old code after a deploy, a hook whose progress keeps failing. A row with a notice kind (the outbox's notice_kind: held_planned, held_problem,
  wave_failed, pin_failed, merged, deployed, train_complete, approved, skipped_conflict, deploy_notice, deployed_reconciled, and a production write's write_<state>,
  chosen where the row was written) adds
  `--kind KIND`, which Maestro keeps on the queue item. A row with none, every row from before
  notice kinds included, is sent without it. A row whose item is a PR (PR_REF, such as
  maestro#134) adds `--ref ITEM`, which Maestro records as the item's ref, so it can tell when
  that PR ships. A production write's row (a write_* kind) adds `--write N`, its write id (#241), so Maestro can close
  the write's items once it ended: once for each id in its writes (#1105: a batch's row names them all, each with its
  --write-token), or one read from the text owner_text wrote, for a row from before them; so does a gone
  proposer's follow-up of one (#244), its id read from the worker text after the follow-up's prefix. Such a row
  adds `--proposer SESSION_ID` too (#461), the write's proposer as its row in the store's writes table names it
  (SESSION_ID), so Maestro counts the item as that agent's wait and never shuts it down while its write is open; a
  write with no row there, or a proposer off that shape, sends none. A maestro whose notify predates --proposer
  answers with a usage error: the row is sent again at once without it, with its --write, kind and ref. One whose
  notify predates --write: sent again without it either, with its kind and ref. One whose notify predates --kind and
  --ref too: sent again without any of them, unlabelled, as before.

KEY is `<project>:<store uuid>:<row id>` (outbox_key), unique across projects and stores, since
Maestro dedups on (--from, --key) forever: two stores' row 1 are two messages. A halt's notice
is `<project>:<store uuid>:halt-<UTC time, Z form>` (halt_key). Every key matches KEY_PATTERN.
It makes a retry idempotent: Maestro types a key once, and the same key again answers 0
("already") without typing. A row's key never changes, so a restart needs nothing more: a row
left sending (a crash, or a stop that outlived its send) goes back to pending and is tried again
with the same key (Sender.recover).

What the exit says (notify). The exit decides the outcome; on exits 2 and 4 the reply's `code`
(Maestro #22) decides what follows, never the reason's words, which Maestro may reword:

- 0 delivered: typed, Enter sent and seen in the transcript, or already delivered for the key.
  The row is sent, with its delivery id (a worker's notify id, nN; an owner's queue item, qN)
  and typed_at.
- 4 held (HOLD_CODES: lock_busy, queue_error, receiver_busy, target_unknown, budget): nothing was
  typed. 4 with code unconfirmed: Enter went but the transcript doesn't show the text yet, so it
  may have arrived. Both go back to pending and are tried again later with the same key, which
  Maestro checks before typing. Neither counts as an attempt. An unknown code on exit 4 is a
  hold too. A queue_error QUEUE_ERROR_ATTENTION times in a row for one row writes one attention
  row (send-held), and the row is still tried.
- 2 refused, final for the key (FINAL_CODES: bad_from, bad_args, bad_text, bad_target,
  other_target, other_words, target_gone): failed at once, never tried again. other_target and
  target_gone (SESSION_GONE_CODES) mean the key's session is gone or replaced: a worker row
  gets a follow-up (below). Any other code, an unknown one included, is a plain final refusal.
- 1 no live session matches, 3 an ambiguous or dead match (state, notify and code null), and
  anything else (a timeout, a crash, an answer off the contract): a failed attempt, tried again
  after BACKOFF_SECONDS, and failed for good after MAX_ATTEMPTS.

A Maestro from before codes sends no `code`. Then, and only then, the sender reads the old way:
state "unconfirmed" on exit 4 is unconfirmed, and an exit-2 reason in notify's own words of a
gone session (SESSION_GONE) is that refusal.

The text is cleaned on its way out (clean_text), since Maestro refuses (exit 2) what isn't plain
ASCII, a control character but newline, an email address or an @ before text, its own reserved
markers (RESERVED, and a line starting "ref "), and a message over 4000 characters with its
header and ref line: dashes and curly quotes become plain ones, @ becomes " at ", anything else
outside ASCII goes, a reserved marker is neutralized, and the text is cut at TEXT_LIMIT with
"(truncated)". The outbox keeps the text as written.

A key is bound for good to the session it first reached. A retry after that session is gone, or
after its name passed to another session, is refused (exit 2, target_gone or other_target:
session_gone_refusal) and never typed elsewhere. A worker row whose session is gone (that refusal, or exit 1 after its last attempt)
fails, and gets one follow-up row with a new key (Sender.follow_up, linked by resent_from):

- a re-send to the item's current session in the ledger, when it has one other than the row's,
  with RESENT_NOTE at the end;
- else an owner row, "For <session> (that session is gone): " and the text, without --attention
  (information: a worker row is never an attention kind).

A routine notice (its cause the captain's merged or deployed event) is the exception (#99): the
owner hears nothing of a merged notice whose session is gone, and of a gone session's worktree
notices (a deployed one, or merged in a repo that never deploys) only the first since its last
delivery. A follow-up row gets none of its own. Any other worker row failed for good, and a
follow-up row that fails, becomes an attention row (send-failed), so the owner hears of it. An owner row
failed for good doesn't: its attention row would be one more owner row through the same broken
path. The log and the owner API's problems (its undeliverable rows) say it instead.

No maestro to run, or a maestro with no notify yet, is no attempt: the rows stay pending, the
page says why, and the thread waits UNAVAILABLE_RETRY_SECONDS before it looks again. Whether
notify is there is asked (`maestro notify --help`, notify_problem) before the first send, and
again after an exit 2 whose stderr is a usage error: argparse's "invalid choice: 'notify'" exits
2, which must not read as a refusal that fails the row for good.

A worker target's rows go in order: a row isn't due while an earlier row to the same target is
still pending, sending, or failed with a retry to come (OUTSTANDING_EARLIER), whether or not that
row's retry is due yet. So each row to a gone session once ran its own MAX_ATTEMPTS backoff
(about 3.7 hours) behind the one before, and its owner follow-up landed hours after its PR had
moved on (#99). Now a no-match for a target an earlier row already found gone, with nothing
delivered to it since, settles at once (found_gone); and a row whose item has moved past the state
its notice announces (moved_past) is dropped before it is sent: failed, no next try, an error
starting DROPPED, no follow-up and no attention row.

The sender runs on its own thread (Controller.sender_loop), never the loop's: the loop only
writes rows. Each notify is a child in its own process group, killed (that group, which this
process started) at NOTIFY_TIMEOUT_SECONDS. Halted, it sends nothing from the store; Halt sends
its one notice with send_direct, which needs no store.
"""

import hashlib
import json
import os
import re
import signal
import subprocess
from datetime import datetime, timedelta, timezone

from . import proc
from .common import HOOK, PROJECT, RECONCILED_NOTICE, facts_snapshot_path, now_utc, parse_ts, read_json_object
from .ledger import fold, is_finished
from .writes import owner_text_write_id, worker_text_write_id

FROM = "release-train"
NOTIFY_TIMEOUT_SECONDS = 90
BACKOFF_SECONDS = (30, 120, 600, 1800, 3600)
MAX_ATTEMPTS = 8
HOLD_RETRY_SECONDS = 30
UNCONFIRMED_RETRY_SECONDS = 60
UNAVAILABLE_RETRY_SECONDS = 300
IDLE_SECONDS = 60
PROBE_TIMEOUT_SECONDS = 30
KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
# An outbox row's item that names a PR, as the ledger keys one (repo key, #, number): sent as `--ref`.
PR_REF = re.compile(r"[A-Za-z0-9]+#[0-9]+")
SESSION_ID = re.compile(r"[A-Za-z0-9._:-]{1,200}")  # Maestro's session id (its SAFE_ID): `notify --proposer` refuses any other
NO_NOTIFY = "maestro has no notify yet"
# Maestro composes its header (61 characters), the text and a ref line (about 10): 3600 keeps
# the whole within its 4000.
TEXT_LIMIT = 3600
TRUNCATED = "\n(truncated)"
# Typographic characters with a plain ASCII stand-in; any other non-ASCII character is dropped.
ASCII_STANDINS = {
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2015": "-", "\u2212": "-",
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"',
    "\u2026": "...", "\u00a0": " ", "\t": " ", "@": " at ",
}
# Maestro's reserved markers, each with its neutral stand-in (matched in any case).
RESERVED = (
    (re.compile(r"\[(\s*Maestro,\s*for\s+[^\]\n]{1,80})\]", re.IGNORECASE), r"(\1)"),
    (re.compile(r"\[(\s*From\s+[^\]\n,]{1,80},\s*relayed\s+by\s+Maestro)", re.IGNORECASE), r"(\1"),
    (re.compile(r"\[(\s*FYI\s+relayed\s+by\s+Maestro)", re.IGNORECASE), r"(\1"),
    (re.compile(r"\[(\s*Release\s+train)", re.IGNORECASE), r"(\1"),
    (re.compile(r"\[(\s*Maestro\s+(?:watch|wait|review))", re.IGNORECASE), r"(\1"),
    # A relay tag: [Orchestrator], [Trakker] before #936, or a name an owner record gave, which release/ doesn't know. So
    # any one word of a tag's length.
    (re.compile(r"\[(\s*[A-Z]{3,16}\s*)\]", re.IGNORECASE), r"(\1)"),
    (re.compile(r"(\b[A-Za-z][A-Za-z' -]{0,70}'s\s+words)\s*:", re.IGNORECASE), r"\1 -"),
    (re.compile(r"^(\s*ref\s)", re.IGNORECASE | re.MULTILINE), r"> \1"),
)
# notify's codes (Maestro #22): every exit 2 and 4 carries one, exits 0, 1 and 3 carry null.
# Exit 2, final for the key. SESSION_GONE_CODES among them say the key's session is gone or replaced.
FINAL_CODES = ("bad_from", "bad_args", "bad_text", "bad_target", "other_target", "other_words", "target_gone")
SESSION_GONE_CODES = ("other_target", "target_gone")
# Exit 4, tried again with the same key and not counted. unconfirmed: Enter may have gone.
HOLD_CODES = ("lock_busy", "queue_error", "receiver_busy", "target_unknown", "budget")
UNCONFIRMED = "unconfirmed"
# A queue_error this many times in a row for one row writes one attention row (QUEUE_ERROR_KIND).
QUEUE_ERROR_ATTENTION = 5
QUEUE_ERROR_KIND = "send-held"
# A Maestro from before codes: its refusals (exit 2) of a key whose session is gone, in notify's
# own words: "key K is nN, sent to <nick> (session ..., pid P), which no live session is now. A
# notify is never retargeted", and "key K is nN, which went to another target". Its third, "which
# carried other words" (the same key, other text), is a plain refusal. Read only with no code.
SESSION_GONE = re.compile(r"which no live session is now|never retargeted|which went to another target")
RESENT_NOTE = "\n(re-sent: the earlier session is gone)"
# A worker row waits while an earlier row to its target hasn't settled (sent, or failed for good).
# A write group's row still waiting out its window (#1105: never tried, writes.tell) holds nothing back: a long batch
# keeps its window open, and the proposer's other notices don't wait for it.
OUTSTANDING_EARLIER = (
    "outbox.audience = 'worker' AND EXISTS (SELECT 1 FROM outbox AS earlier WHERE earlier.audience = 'worker' "
    "AND earlier.recipient = outbox.recipient AND earlier.id < outbox.id AND (earlier.state IN ('pending', "
    "'sending') OR (earlier.state = 'failed' AND earlier.next_try IS NOT NULL)) AND NOT (earlier.writes IS NOT NULL "
    "AND earlier.state = 'pending' AND earlier.attempts = 0 AND earlier.error IS NULL))")
# The attention kinds that reach the owner with --attention; the hook's cleanup kind too
# (attention_kinds). old-code: a process still on old code, or down, after a deploy (#109, Loop.check_running).
# pin-failed: a check failed and needs attention even while the timer retries it, the item
# Trakker's failed_release relay cites (#217). pin-unclean, a transient problem, stays information.
# deploy-progress: the hook's progress keeps failing on a running deploy's log (#682, Loop.refresh_run_ids).
ATTENTION_KINDS = ("wave-failed", "pin-failed", "deploy-ambiguous", "pin-stopped", "old-code", "deploy-progress",
                   # #1591: repo_release.tell's, from a repo that releases with its own command.
                   "release-pr", "release-deploy", "release-refused", "release-hold", "release-answer", "release-live",
                   "release-dropped")
EXIT_STATES = {0: "delivered", 1: "no-match", 2: "refused", 3: "ambiguous", 4: "held"}
# The captain's item events whose worker notice is routine (#99): with its session gone, the owner hears of a merged
# one never, and of a worktree one (finished: deployed, or merged in a repo that never deploys) once a gone session.
ROUTINE_STATES = ("merged", "deployed")
# The start of a worker row's error once it failed for good because its session is gone (found_gone reads it), and of
# a row's error when it was dropped unsent: its item had moved past what it announces.
GONE = "session gone: "
DROPPED = "dropped: "
# The start of a gone session's owner follow-up (follow_up writes it, owner_write reads past it), and its reader.
GONE_FOLLOW_UP = "For {} (that session is gone): "
GONE_PREFIX = re.compile(r"For [^\n]+? \(that session is gone\): ")


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def utcnow():
    return datetime.now(timezone.utc)


def attention_kinds():
    return (*ATTENTION_KINDS, HOOK.text("cleanup-kind"))


# --- the text ----------------------------------------------------------------------------

def plain_text(text):
    """clean_text's text before its cut at TEXT_LIMIT: a grouped write notice measures this (#1105)."""
    text = str(text or "").replace("\r\n", "\n")
    text = "".join(ASCII_STANDINS.get(char, char) for char in text)
    text = "".join(char for char in text if char == "\n" or 32 <= ord(char) < 127)
    for pattern, standin in RESERVED:
        text = pattern.sub(standin, text)
    return text


def clean_text(text):
    """The text as Maestro takes it: plain ASCII with newlines (ASCII_STANDINS, then anything
    else non-ASCII and every control character but newline dropped; CRLF becomes a newline), no
    reserved marker (RESERVED, neutralized as quoted text), and at most TEXT_LIMIT characters,
    ending "(truncated)" when it was cut. Nothing after the marker pass adds a line break, so no
    line starting "ref " can appear after it."""
    text = plain_text(text)
    if len(text) > TEXT_LIMIT:
        text = text[:TEXT_LIMIT - len(TRUNCATED)].rstrip() + TRUNCATED
    return text


def fit_text(text, prefix="", suffix=""):
    """prefix + the cleaned text + suffix, the text cut (ending "(truncated)") so the whole fits
    TEXT_LIMIT and clean_text, which every send applies, cuts nothing more: prefix and suffix
    always survive. prefix and suffix are already clean."""
    room = TEXT_LIMIT - len(prefix) - len(suffix)
    body = clean_text(text)
    if len(body) > room:
        body = body[:room - len(TRUNCATED)].rstrip() + TRUNCATED
    return prefix + body + suffix


# --- keys --------------------------------------------------------------------------------

def key_part(text):
    return re.sub(r"[^A-Za-z0-9._:-]", "", str(text or ""))


def make_key(project, store_uuid, tail):
    """`<project>:<store uuid>:<tail>`, each part stripped to KEY_PATTERN's characters. A key over
    128 characters loses the end of its project, never its uuid or tail. Raises ValueError for a
    key that still doesn't match."""
    rest = f":{key_part(store_uuid)}:{key_part(tail)}"
    project = key_part(project).lstrip("._:-")[:max(1, 128 - len(rest))]
    key = project + rest
    if not KEY_PATTERN.fullmatch(key) or not key_part(store_uuid) or not key_part(tail):
        raise ValueError(f"no key can be made of {project!r}, {store_uuid!r} and {tail!r}")
    return key


def outbox_key(project, store_uuid, row_id):
    """The key of one outbox row: the same on every try, unique across projects and stores."""
    return make_key(project, store_uuid, row_id)


def halt_key(project, store_uuid, since):
    """The key of a halt's notice, its time in UTC Z form (no offset)."""
    try:
        moment = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        when = iso(moment.astimezone(timezone.utc))
    except ValueError:
        when = hashlib.sha256(str(since).encode("utf-8")).hexdigest()[:16]
    return make_key(project, store_uuid, f"halt-{when}")


# --- one notify --------------------------------------------------------------------------

def kill_group(child):
    """Kill the process group this sender started for child, and only that."""
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            child.kill()
        except OSError:
            pass


def reply(stdout):
    """notify's --json reply as a dict: the whole output, else its last line that is a JSON
    object, else {}."""
    text = (stdout or "").strip()
    for candidate in [text] + text.splitlines()[::-1]:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def maestro_env():
    """The environment maestro runs in: this process's, with MAESTRO_PROJECT naming the project, so each project's
    notices reach its own Maestro's queue and sessions."""
    return dict(os.environ, MAESTRO_PROJECT=PROJECT.name)


def no_maestro(maestro):
    return f"there is no maestro to run at {maestro} (project.json's maestro_bin)"


def notify_problem():
    """None when the maestro has notify (`maestro notify --help` exits 0), else why nothing can be
    sent: no maestro, or one with no notify yet."""
    maestro = PROJECT.maestro_bin
    try:
        result = proc.run([maestro, "notify", "--help"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=PROBE_TIMEOUT_SECONDS, env=maestro_env())
    except (FileNotFoundError, PermissionError):
        return no_maestro(maestro)
    except subprocess.TimeoutExpired:
        return f"{NO_NOTIFY}: `{maestro} notify --help` didn't answer in {PROBE_TIMEOUT_SECONDS} s"
    except OSError as error:
        return f"maestro couldn't run: {error}"
    if result.returncode == 0:
        return None
    return f"{NO_NOTIFY}: `{maestro} notify --help` exited {result.returncode}"


def notify(args, text, timeout=None):
    """Run `maestro notify ARGS --json`, the text on stdin, killed at timeout (default
    NOTIFY_TIMEOUT_SECONDS). The text goes through clean_text first. Returns {"state", "reason",
    "code", "delivery", "typed_at", "usage"}, delivery the notify id (nN) or the owner queue's item
    (qN), code the reply's code on an exit 2 or 4 (None when it carries none: a Maestro from before
    codes), and state one of delivered, held, unconfirmed, refused, no-match, ambiguous, failed (a
    timeout, a crash, an exit off the contract) or unavailable (no maestro to run). The exit
    decides the state; on exit 4 the code says whether it is unconfirmed (the reply's state, only
    with no code). usage is True for an exit 2 with no code whose stderr is a usage error
    (argparse's), which may mean the maestro has no notify."""
    timeout = NOTIFY_TIMEOUT_SECONDS if timeout is None else timeout
    maestro = PROJECT.maestro_bin
    argv = [maestro, "notify", *args, "--json"]
    try:
        child = proc.popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                           encoding="utf-8", errors="replace", start_new_session=True, env=maestro_env())
    except (FileNotFoundError, PermissionError):
        return {"state": "unavailable", "reason": no_maestro(maestro)}
    except OSError as error:
        return {"state": "failed", "reason": f"maestro notify couldn't start: {error}"}
    try:
        stdout, stderr = child.communicate(clean_text(text), timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(child)
        try:
            child.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        return {"state": "failed", "reason": f"maestro notify timed out after {int(timeout)} s"}
    data = reply(stdout)
    detail = (stderr or "").strip().splitlines()
    reason = data.get("reason") if isinstance(data.get("reason"), str) and data.get("reason") else None
    reason = reason or (detail[0][:300] if detail else None)
    state = EXIT_STATES.get(child.returncode)
    if state is None:
        return {"state": "failed",
                "reason": f"maestro notify exited {child.returncode}" + (f": {reason}" if reason else "")}
    code = data.get("code") if state in ("refused", "held") else None
    code = code if isinstance(code, str) and code else None
    if state == "held" and (code == UNCONFIRMED if code is not None else data.get("state") == UNCONFIRMED):
        state = "unconfirmed"
    # notify is null when nothing was recorded; --to-owner answers with its queue item instead.
    delivery = next((data[field] for field in ("notify", "item") if isinstance(data.get(field), str) and data[field]),
                    None)
    typed_at = data.get("typed_at") if isinstance(data.get("typed_at"), str) else None
    # A refusal with a code is Maestro's own, never argparse's.
    usage = state == "refused" and code is None and re.search(r"(?m)^usage:", stderr or "") is not None
    return {"state": state, "reason": reason, "code": code, "delivery": delivery, "typed_at": typed_at,
            "usage": usage}


def session_gone_refusal(code, reason):
    """Whether an exit-2 refusal says the key's session is gone or replaced, which a worker row
    answers with a follow-up, not a plain final refusal: its code in SESSION_GONE_CODES; with no
    code (a Maestro from before codes), its reason in notify's own words (SESSION_GONE)."""
    if code is not None:
        return code in SESSION_GONE_CODES
    return isinstance(reason, str) and SESSION_GONE.search(reason) is not None


CLEANUP_KINDS = ("deployed", "merged")  # #738: a worker's shipped notice, which Maestro may answer by cleaning up
LINE_KINDS = ("skipped_conflict",)  # #716: a worker's notice Maestro may leave as a line when agy's screen holds the paste


def worker_args(target, key, notice_kind=None, item=None):
    """A worker row's flags. Its deployed or merged notice about a PR (#738) adds --kind and --ref, so Maestro can
    remove the item's worktree itself instead of typing the notice; a conflict skip's does too (#716), so Maestro can
    leave it as a line for an agy worker whose screen holds the paste."""
    shipped = notice_kind in CLEANUP_KINDS + LINE_KINDS and isinstance(item, str) and PR_REF.fullmatch(item)
    return [target, "--from", FROM, "--key", key, *(["--kind", notice_kind, "--ref", item] if shipped else [])]


def write_proposal_token(proposed_at, write_hash):
    """#921: stable per-proposal identity token derived from a write row's (proposed_at, hash), or None."""
    if not (isinstance(proposed_at, str) and proposed_at and isinstance(write_hash, str) and write_hash):
        return None
    return hashlib.sha256(f"{proposed_at}\0{write_hash}".encode("utf-8")).hexdigest()


def owner_args(key, attention, notice_kind=None, item=None, writes=(), proposer=None):
    """writes: the row's (write id, its token or None) pairs, --write and --write-token once each (#1105)."""
    pairs = [word for write_id, token in writes
             for word in ("--write", str(write_id), *(("--write-token", token) if isinstance(token, str) and token else ()))]
    return ["--to-owner", "--from", FROM, "--key", key, *(["--attention"] if attention else []),
            *(["--kind", notice_kind] if notice_kind else []),
            *(["--ref", item] if isinstance(item, str) and PR_REF.fullmatch(item) else []),
            *(["--proposer", proposer] if writes and isinstance(proposer, str) and SESSION_ID.fullmatch(proposer) else []),
            *pairs]


def base_dedupe(item, base):
    return f"wrong_base:{item}:{base}"


def conflict_resolved(row):
    """#716: why a conflict skip's worker notice is moot by facts read since it was written, or None: the PR's head is no
    longer the one it names, or GitHub no longer reads it as conflicting. Facts older than the row, a row with no head
    in its dedupe key, or a PR the facts don't list decide nothing: it goes. Facts from the row's own second may be from
    before it (a merge's skip is written within a second of the facts it merged on), so only later ones count; and only
    MERGEABLE reads as resolved, since GitHub reads UNKNOWN while it works mergeability out again."""
    parts = (row.get("dedupe") or "").rsplit(":", 2)
    head = parts[1] if len(parts) == 3 and parts[0].startswith("conflict:") else None
    facts = read_json_object(facts_snapshot_path()) or {}
    as_of, written = parse_ts(facts.get("as_of")), parse_ts(row.get("ts"))
    if not head or as_of is None or written is None or as_of <= written:
        return None
    found = next((item for item in facts.get("items") or [] if isinstance(item, dict) and item.get("item") == row["item"]),
                 None)
    if found is None:
        return None
    if found.get("head_oid") and found["head_oid"] != head:
        return f"{row['item']} is at {found['head_oid'][:7]} now, past the head its conflict skip names"
    if found.get("mergeable") == "MERGEABLE":
        return f"{row['item']} reads {found['mergeable']} now, so its conflict skip is moot"
    return None


def row_writes(row):
    """The write ids a production write's row tells of: its writes (#1105), or the one owner_write reads, or []."""
    if row.get("writes"):
        return json.loads(row["writes"])
    write = owner_write(row)
    return [] if write is None else [write]


def owner_write(row):
    """#241: the write id an owner row about a production write carries (notice kind write_*), read from the text
    owner_text wrote, or None. Maestro closes a write's items on its own when its success notice carries it. #244: a
    gone proposer's follow-up (resent_from) carries it too, read from the worker text after its GONE_PREFIX, so a
    success whose proposer had ended opens no item either."""
    if not str(row.get("notice_kind") or "").startswith("write_"):
        return None
    text = row.get("text") or ""
    if row.get("resent_from") is not None:
        found = GONE_PREFIX.match(text)
        return worker_text_write_id(text[found.end():]) if found else None
    return owner_text_write_id(text)


# --- the outbox --------------------------------------------------------------------------

class Sender:
    """Delivers the controller's outbox, one row at a time, on its own thread."""

    def __init__(self, controller):
        self.controller = controller
        self.problem = None  # why nothing is being sent now, for the owner API's problems and health.json
        self.recovered = False
        self.blocked_at = None  # monotonic time of the last pass that found no maestro, or no notify
        self.notify_ok = False  # notify_problem said the maestro has notify (asked again after a usage error)
        # Row id -> its queue_errors in a row, this run (a restart counts again). Any other answer clears it.
        self.queue_errors = {}
        self.queue_alerted = set()  # rows whose run of queue_errors has its attention row

    # --- state -------------------------------------------------------------------------

    def rows(self, where, params=()):
        return self.controller.store_rows("outbox", where, params)

    def update(self, row_id, **fields):
        with self.controller.lock:
            self.controller.store.update("outbox", row_id, updated=now_utc(), **fields)

    def attention(self, kind, subject, text):
        with self.controller.lock:
            store = self.controller.store
            if store.conn.execute("SELECT 1 FROM attention WHERE kind = ? AND subject = ? AND resolved IS NULL",
                                  (kind, subject)).fetchone():
                return
            store.add_attention(kind, subject, text)

    def is_attention(self, row):
        """Whether an owner row is an attention row of a kind the owner must act on."""
        with self.controller.lock:
            found = self.controller.store.conn.execute("SELECT kind FROM attention WHERE outbox_id = ?",
                                                       (row["id"],)).fetchone()
        return bool(found) and found[0] in attention_kinds()

    def is_attention_message(self, row):
        """Whether the row is an attention row's own owner message, of any kind."""
        with self.controller.lock:
            return self.controller.store.conn.execute("SELECT 1 FROM attention WHERE outbox_id = ?",
                                                      (row["id"],)).fetchone() is not None

    def count_queue_error(self, row, code):
        """One more answer for the row: a queue_error adds to its run, anything else ends it.
        Returns whether the run is due its attention row (alert_queue_error): QUEUE_ERROR_ATTENTION
        in a row or more, and none written for this run yet."""
        if code != "queue_error":
            self.queue_errors.pop(row["id"], None)
            self.queue_alerted.discard(row["id"])
            return False
        count = self.queue_errors.get(row["id"], 0) + 1
        self.queue_errors[row["id"]] = count
        return count >= QUEUE_ERROR_ATTENTION and row["id"] not in self.queue_alerted

    def alert_queue_error(self, row, reason):
        """The run's one attention row (send-held), unless the row is itself an attention row's
        message: that one's attention row would go down the same queue, and so on without end.
        Called once the hold is recorded. A write that fails is logged, not raised, and the run
        stays unalerted, so the next queue_error tries it again."""
        try:
            if not self.is_attention_message(row):
                to = row["recipient"] or "the owner"
                self.attention(QUEUE_ERROR_KIND, f"outbox {row['id']}",
                               f"A message to {to} was held {self.queue_errors[row['id']]} times in a row: Maestro's "
                               f"queue file failed (queue_error: {reason or 'no reason given'}). It is still tried. "
                               f"It said: {row['text'][:300]}")
        except Exception as error:
            self.controller.log(f"outbox {row['id']}: its {QUEUE_ERROR_KIND} attention row couldn't be written "
                                f"({type(error).__name__}: {error}); tried again at its next queue_error")
            return
        self.queue_alerted.add(row["id"])

    # --- the pass ------------------------------------------------------------------------

    def recover(self):
        """Rows a crash or a stop left sending go back to pending: the next try uses the same key,
        so Maestro types each at most once."""
        for row in self.rows("WHERE state = 'sending'"):
            self.update(row["id"], state="pending", error="after a restart: tried again with the same key")

    def key(self, row):
        return outbox_key(PROJECT.name, self.controller.store.uuid, row["id"])

    def due(self):
        """The rows to try now, oldest first: pending ones due, and failed ones whose next try came,
        but no worker row while an earlier one to its target is outstanding."""
        now = iso(utcnow())
        return self.rows("WHERE ((state = 'pending' AND (next_try IS NULL OR next_try <= ?)) OR "
                         "(state = 'failed' AND next_try IS NOT NULL AND next_try <= ?)) "
                         f"AND NOT ({OUTSTANDING_EARLIER})", (now, now))

    def blocked_seconds(self, monotonic_now):
        """Seconds left of the wait after a pass that found no maestro, or no notify, or None. The thread
        waits on this, not on the overdue row, so a blocked sender doesn't spin."""
        if self.blocked_at is None:
            return None
        left = UNAVAILABLE_RETRY_SECONDS - (monotonic_now - self.blocked_at)
        return left if left > 0 else None

    def next_due_seconds(self):
        """Seconds until the next try that's waiting on a time, or None."""
        with self.controller.lock:
            row = self.controller.store.conn.execute(
                "SELECT MIN(next_try) FROM outbox WHERE state IN ('pending', 'failed') AND next_try IS NOT NULL "
                f"AND NOT ({OUTSTANDING_EARLIER})").fetchone()
        due = parse_ts(row[0]) if row and row[0] else None
        return None if due is None else max(0.0, (due - utcnow()).total_seconds())

    def pass_once(self, monotonic_now):
        """Deliver every row due now. Returns the number delivered."""
        if not self.recovered:
            self.recover()
            self.recovered = True
        self.blocked_at = None
        rows = self.due()
        if not rows:
            return 0
        self.problem = None
        if not self.notify_ok:
            problem = notify_problem()
            if problem:
                self.problem = problem
                self.blocked_at = monotonic_now
                self.controller.log(f"the sender waits: {problem}")
                return 0
            self.notify_ok = True
        sent = 0
        tried = set()
        while True:
            # Asked again before each send, from the store: a row its target's earlier row released
            # (just sent) goes in this pass, one that row still holds back doesn't (due()).
            rows = [row for row in self.due() if row["id"] not in tried]
            if not rows:
                break
            # A stop, a halt, or the switch turned away (a rollback) ends the pass, so nothing more
            # goes out after it.
            if (self.controller.stopping.is_set() or getattr(self.controller, "halted", None)
                    or not self.controller.loop_active()):
                break
            row = rows[0]
            tried.add(row["id"])
            outcome, _ = self.deliver(row)
            if outcome == "unavailable":
                self.blocked_at = monotonic_now
                break
            sent += outcome == "delivered"
        return sent

    def deliver(self, row):
        """One row's attempt. Returns (outcome, its next try or None)."""
        attempts = row["attempts"] + 1
        if row["audience"] == "worker":
            if not row["recipient"]:
                self.settle(dict(row, attempts=attempts), "refused: a worker message names no session")
                return "refused", None
            args = worker_args(row["recipient"], self.key(row), row.get("notice_kind"), row.get("item"))
        else:
            proposer, writes = self.writes_meta(row_writes(row))
            args = owner_args(self.key(row), self.is_attention(row), row.get("notice_kind"), row.get("item"), writes,
                              proposer)
        stale = self.moved_past(row)
        if stale:
            self.update(row["id"], state="failed", error=DROPPED + stale, next_try=None)
            self.controller.log(f"outbox {row['id']} dropped unsent: {stale}")
            return "dropped", None
        self.update(row["id"], state="sending", attempts=attempts)
        try:
            result = notify(args, row["text"])
            if row["audience"] == "worker" and "--kind" in args and result["state"] == "refused" and (
                    result.get("usage") or result.get("code") == "bad_args"):
                # #738: a maestro whose notify takes no --kind for a worker yet: the notice goes as it always did.
                self.controller.log(f"outbox {row['id']}: maestro notify takes no --kind for a worker yet: sent without it")
                args = worker_args(row["recipient"], self.key(row))
                result = notify(args, row["text"])
            if row["audience"] != "worker":
                # A maestro whose notify predates --write-token (#921): sent again with its proposer and write id. One
                # that predates --proposer (#461): sent again with its write id. One that predates --write (#241): sent
                # again with its kind and ref, so a write's notice still opens its item. One that predates --kind and
                # --ref too: unlabelled, as it went before them. Never failed for good over a label.
                tried = args
                untokened = [(write_id, None) for write_id, _ in writes]
                for older, flags in ((owner_args(self.key(row), self.is_attention(row), row.get("notice_kind"),
                                                 row.get("item"), untokened, proposer), "--write-token"),
                                     (owner_args(self.key(row), self.is_attention(row), row.get("notice_kind"),
                                                 row.get("item"), untokened), "--proposer"),
                                     (owner_args(self.key(row), self.is_attention(row), row.get("notice_kind"),
                                                 row.get("item")), "--write"),
                                     (owner_args(self.key(row), self.is_attention(row)), "--kind or --ref")):
                    if (older != tried and result["state"] == "refused" and result.get("usage")
                            and notify_problem() is None):
                        self.controller.log(f"outbox {row['id']}: maestro notify takes no {flags} yet: sent without them")
                        result, tried = notify(older, row["text"]), older
        except Exception as error:
            # Nothing started (notify returns once a child ran): the row goes back to waiting.
            next_try = iso(utcnow() + timedelta(seconds=BACKOFF_SECONDS[0]))
            self.update(row["id"], state="pending", attempts=row["attempts"], error=f"the send couldn't start: {error}",
                        next_try=next_try)
            self.controller.log(f"outbox {row['id']}: the send couldn't start: {error}")
            return "failed", next_try
        state, reason, code = result["state"], result.get("reason"), result.get("code")
        row = dict(row, attempts=attempts)
        alert = self.count_queue_error(row, code if state == "held" else None)
        if state == "delivered":
            self.update(row["id"], state="sent", delivery_id=result.get("delivery"), typed_at=result.get("typed_at"),
                        sent_at=now_utc(), error=None, next_try=None)
            return "delivered", None
        if state in ("held", "unconfirmed"):
            # Not an attempt: nothing was typed, or what was is checked by its key before typing again.
            seconds = HOLD_RETRY_SECONDS if state == "held" else UNCONFIRMED_RETRY_SECONDS
            next_try = iso(utcnow() + timedelta(seconds=seconds))
            held = f"held ({code})" if code and state == "held" else "held"
            why = (f"{held}: {reason or 'Maestro held it'}" if state == "held"
                   else f"unconfirmed: {reason or 'the transcript does not show it yet'}; tried again with the same key")
            self.update(row["id"], state="pending", attempts=attempts - 1, error=why, next_try=next_try)
            if alert:  # after the hold is recorded, so a failed alert never leaves the row sending
                self.alert_queue_error(row, reason)
            return state, next_try
        if state == "refused" and result.get("usage"):
            # argparse's usage error: maybe a maestro with no notify (yet), not a refusal.
            problem = notify_problem()
            if problem:
                state, reason = "unavailable", problem
        if state == "unavailable":
            self.notify_ok = False
            self.update(row["id"], state="pending", attempts=attempts - 1, error=reason)
            self.problem = reason
            self.controller.log(f"outbox {row['id']}: nothing sent: {reason}")
            return "unavailable", None
        if state == "refused":
            why = f"refused ({code})" if code else "refused"
            why = f"{why}: {reason or 'maestro notify refused it'}"
            settled = self.settle(row, why, follow=row["audience"] == "worker" and session_gone_refusal(code, reason))
            return ("refused" if settled else "failed"), None
        why = {"no-match": f"no live session matches {row['recipient']}",
               "ambiguous": f"{row['recipient']} matches an ambiguous or dead session"}.get(state)
        why = (f"{why}: {reason}" if why and reason else why) or reason or "maestro notify failed"
        # Exit 3 has no structured code. Only the single dead match is evidence
        # the worker is gone. Real ambiguity still gets the normal failure alert.
        if (state == "ambiguous" and row.get("notice_kind") == "wrong_base"
                and (reason or "").startswith("the only match is a dead session (")):
            state = "no-match"
        if state == "no-match" and row["audience"] == "worker" and self.found_gone(row):
            # Not another MAX_ATTEMPTS backoff for each row behind the first: the session was found gone already.
            settled = self.settle(row, f"{why} (an earlier message found it gone)", follow=True)
            return ("refused" if settled else "failed"), None
        return "failed", self.fail(dict(row, _state=state), why)

    def fail(self, row, why):
        """A failed attempt: tried again after the backoff, or failed for good after the last.
        Returns the next try, or None."""
        attempts = row["attempts"]
        if attempts >= MAX_ATTEMPTS:
            self.settle(row, f"{why} (after {attempts} attempts)",
                        follow=row["audience"] == "worker" and row.get("_state") == "no-match")
            return None
        delay = BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1] if attempts else BACKOFF_SECONDS[0]
        next_try = iso(utcnow() + timedelta(seconds=delay))
        self.update(row["id"], state="failed", error=why, next_try=next_try)
        return next_try

    def write_meta(self, write_id):
        """#461, #921: (proposer, write_token) from write write_id's row in the store's writes table, or (None, None)."""
        if write_id is None:
            return None, None
        found = self.controller.store_rows("writes", "WHERE id = ?", (write_id,))
        if not found:
            return None, None
        row = found[0]
        return row["proposer"], write_proposal_token(row["proposed_at"], row["hash"])

    def writes_meta(self, ids):
        """(proposer, [(write id, write_token)]) for a row's writes (#1105), the proposer the first one's."""
        metas = [(write_id, *self.write_meta(write_id)) for write_id in ids]
        return (metas[0][1] if metas else None), [(write_id, token) for write_id, _, token in metas]

    def write_proposer(self, write_id):
        """#461: the proposer's session id on write write_id's row in the store's writes table, or None (no write id, or
        no such row)."""
        return self.write_meta(write_id)[0]

    def item_record(self, item):
        """The item's record folded from the store's item events, or {}."""
        if not item:
            return {}
        with self.controller.lock:
            events = [event for _, event in self.controller.store.events() if event.get("kind") == "item"]
        items, aliases = fold(events)
        return items.get(aliases.get(item, item)) or {}

    def item_session(self, item):
        """The item's current session in the ledger (the store's item events), or None."""
        session = self.item_record(item).get("session")
        return session if isinstance(session, str) and session else None

    def notice(self, cause_event_id):
        """The captain's item event a row announces (its cause: merged, deployed, blocked), or None for any other row,
        an attention row's or the failure engine's among them."""
        if cause_event_id is None:
            return None
        with self.controller.lock:
            found = self.controller.store.conn.execute("SELECT body FROM events WHERE id = ?",
                                                       (cause_event_id,)).fetchone()
        event = json.loads(found[0]) if found else {}
        if event.get("kind") == "item" and event.get("by") == "captain" and isinstance(event.get("state"), str):
            return event
        return None

    def asked(self, cause_event_id):
        """Whether the row is an ETA ask an older controller queued: its cause is a train ask event."""
        if cause_event_id is None:
            return False
        with self.controller.lock:
            found = self.controller.store.conn.execute("SELECT body FROM events WHERE id = ?",
                                                       (cause_event_id,)).fetchone()
        event = json.loads(found[0]) if found else {}
        return event.get("kind") == "train" and event.get("event") == "ask"

    def moved_past(self, row):
        """Why the row is stale, or None: it announces a captain's item event, and the item has moved to another state
        since, whose own notice (queued after it) says where it stands. No "merged, deploying" after "deployed". Or it's
        an ETA ask from before #1536: the controller no longer asks."""
        if row.get("notice_kind") == "wrong_base":
            record = self.item_record(row["item"])
            if record.get("state") == "merged" or is_finished(record, row["item"]):
                return f"{row['item']} is finished"
            facts = read_json_object(facts_snapshot_path()) or {}
            as_of, written = parse_ts(facts.get("as_of")), parse_ts(row["ts"])
            if not as_of or not written or as_of < written:
                return None  # a failed snapshot publication may have left an older base on disk
            found = next((r for r in facts.get("items") or []
                          if isinstance(r, dict) and r.get("item") == row["item"]), None)
            if found and (found.get("merged_at")
                          or found.get("github") in ("closed-unmerged", "merged", "merged-undeployed", "deployed")
                          or (found.get("base_ref") and row["dedupe"] != base_dedupe(row["item"], found["base_ref"]))):
                return f"{row['item']} no longer open against that base"
            return None
        if row["item"] and row["audience"] == "worker" and row.get("notice_kind") in LINE_KINDS:
            state = self.item_record(row["item"]).get("state")
            if state and state != "ready":
                return f"{row['item']} is {state} now, so its conflict skip is moot"  # #716
            return conflict_resolved(row)
        if row["audience"] == "worker" and self.asked(row.get("cause_event_id")):
            return "the train no longer asks workers for ETAs"
        event = self.notice(row.get("cause_event_id")) if row["item"] else None
        if event is None:
            return None
        state = self.item_record(row["item"]).get("state")
        if state and state != event["state"]:
            return f"{row['item']} is {state} now, past this {event['state']} notice"
        return None

    def last_sent(self, store, recipient):
        """The id of the last worker row delivered to recipient, or 0: a gone session's episode is the rows after it."""
        found = store.conn.execute("SELECT MAX(id) FROM outbox WHERE audience = 'worker' AND recipient = ? AND "
                                   "state = 'sent'", (recipient,)).fetchone()
        return found[0] or 0

    def found_gone(self, row):
        """Whether an earlier worker row to the row's recipient failed for good because its session is gone, with
        nothing delivered to that name since."""
        with self.controller.lock:
            store = self.controller.store
            return store.conn.execute(
                "SELECT 1 FROM outbox WHERE audience = 'worker' AND recipient = ? AND id > ? AND id < ? AND "
                "state = 'failed' AND next_try IS NULL AND substr(error, 1, ?) = ?",
                (row["recipient"], self.last_sent(store, row["recipient"]), row["id"], len(GONE), GONE)).fetchone() is not None

    def worktree_notice(self, row):
        """Whether the row is a routine notice that the item's worktree can go: deployed, or merged in a repo that
        never deploys."""
        event = self.notice(row.get("cause_event_id"))
        return bool(event) and event["state"] in ROUTINE_STATES and is_finished(event, row["item"])

    def settle(self, row, why, follow=False):
        """A row failed for good, and what follows from it, in one transaction: the row's terminal
        state, and either its follow-up row (follow: a worker row whose session is gone, see
        follow_up) or, for a worker row, an attention row (send-failed). An owner row's failure
        is only logged: its attention row would be another owner row down the same path.

        If that transaction fails, nothing of it is kept: the row goes back to pending, due now,
        its attempt refunded, so the next pass asks Maestro again and settles it then (a refusal
        is final for its key, so the answer is the same). Returns True once settled."""
        session = self.item_session(row["item"]) if follow else None
        to = row["recipient"] if row["audience"] == "worker" else "the owner"
        try:
            with self.controller.lock:
                store = self.controller.store
                with store.transaction():
                    error = why
                    if follow:
                        where = self.follow_up(store, row, session)
                        error = GONE + (f"{why}; {where}" if where else why)
                    store.update("outbox", row["id"], state="failed", error=error, next_try=None, updated=now_utc())
                    if row["audience"] == "worker" and (not follow or not where):
                        self.attention("send-failed", f"outbox {row['id']}",
                                       f"A message to {row['recipient']} wasn't delivered: {why}. It said: "
                                       f"{row['text'][:300]}")
        except Exception as error:
            self.controller.log(f"outbox {row['id']} to {to}: its failure couldn't be recorded ({error}); "
                                "it is asked about again")
            try:
                self.update(row["id"], state="pending", attempts=max(0, row["attempts"] - 1), next_try=None,
                            error=f"{why}; not recorded ({type(error).__name__}: {error}), so asked again")
            except Exception:
                pass  # left sending: the next start puts it back to pending (recover)
            return False
        self.controller.log(f"outbox {row['id']} to {to} is undeliverable: {error}")
        return True

    def follow_up(self, store, row, session):
        """A worker row whose session is gone gets one new row with a new key, linked by
        resent_from and carrying its cause: to the item's current session when it is another one
        (with RESENT_NOTE), else to the owner ("For <session> (that session is gone): "). Either
        way the text is cut to leave room, so the note or the prefix always survives TEXT_LIMIT. A
        follow-up row, or a row already followed up, gets none.

        A routine notice goes to the owner only as a gone session's one worktree notice (#99): a
        merged one in a repo that deploys never, a worktree one only when no other has gone to the
        owner for that name since its last delivery. Runs inside settle's transaction. Returns
        where it went or why it went nowhere, or None when there is no follow-up."""
        base = row.get("notice_kind") == "wrong_base"
        if row.get("resent_from") is not None or store.conn.execute(
                "SELECT 1 FROM outbox WHERE resent_from = ?", (row["id"],)).fetchone():
            return "Trakker has a separate base notice" if base else None
        cause = row.get("cause_event_id")
        if session and session != row["recipient"]:
            new = store.add_outbox("worker", fit_text(row["text"], suffix=RESENT_NOTE), recipient=session,
                                   item=row["item"], cause_event_id=cause, resent_from=row["id"],
                                   ts=row["ts"] if base else None,
                                   notice_kind=row.get("notice_kind"), dedupe=row.get("dedupe"),  # #716: its facts
                                   writes=json.loads(row["writes"]) if row.get("writes") else None)
            return f"re-sent to {session} as outbox {new}"
        if base:
            return "Trakker has a separate base notice"
        event = self.notice(cause)
        if event is not None and event["state"] in ROUTINE_STATES:
            if not self.worktree_notice(row):
                return "a routine notice, so the owner isn't told"
            told = store.conn.execute(
                "SELECT earlier.id, earlier.item, earlier.cause_event_id FROM outbox AS follow JOIN outbox AS earlier "
                "ON follow.resent_from = earlier.id WHERE follow.audience = 'owner' AND earlier.recipient = ? AND "
                "earlier.id > ?", (row["recipient"], self.last_sent(store, row["recipient"]))).fetchall()
            if any(self.worktree_notice({"item": item, "cause_event_id": cause_id}) for _, item, cause_id in told):
                return f"the owner was told once already that {row['recipient']}'s worktree can go"
        prefix = clean_text(GONE_FOLLOW_UP.format(row["recipient"]))
        kind = row.get("notice_kind")
        if kind == "deployed" and event is not None and event.get("reconciled") is True:
            kind = RECONCILED_NOTICE  # #716: the owner's row says no wave made it, as reconcile's own owner rows do
        new = store.add_outbox("owner", fit_text(row["text"], prefix=prefix), item=row["item"], cause_event_id=cause,
                               resent_from=row["id"], notice_kind=kind,
                               writes=json.loads(row["writes"]) if row.get("writes") else None)  # #1105: its group
        return f"sent to the owner as outbox {new}"


def send_direct(text, key):
    """One owner notice with no outbox row and no store: Halt's notice, with --attention. Returns
    notify's result. key (halt_key) names the halt, so a retry or a restart doesn't queue it
    twice. A usage error from a maestro with no notify yet is unavailable, retried, not refused."""
    result = notify(owner_args(key, True), text)
    if result["state"] == "refused" and result.get("usage"):
        problem = notify_problem()
        if problem:
            return {"state": "unavailable", "reason": problem}
    return result
