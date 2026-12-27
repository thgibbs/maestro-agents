"""One owner action to a project's release controller, over its owner socket (release/train_lib/owner_socket.py).

The page server calls this only after its own tailnet identity check. The request carries the owner key, read from
~/.maestro/owner.key on every call (release/train_lib/owner_key.py makes it). The key is accident-proofing, not
protection from a deliberate local attacker. The socket is a file in the project's state folder, not the network."""

import json
import os
import socket
import sys
from urllib.parse import parse_qsl

_RELEASE_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "..", "release"))
if _RELEASE_DIR in sys.path:
    sys.path.remove(_RELEASE_DIR)
sys.path.insert(0, _RELEASE_DIR)

from train_lib.owner_contract import PROTOCOL, ROUTES as ROUTES, SOCKET_FILE, WRITE_ID  # noqa: E402
from train_lib.owner_key import KEY_FILE as KEY_FILE, KEY_LENGTH as KEY_LENGTH, OwnerKeyError, read_key as _read_owner_key  # noqa: E402

TIMEOUT_SECONDS = 120  # an Approve merges and may wait on GitHub
MAX_ANSWER = 8 * 1024 * 1024
TOO_LARGE = (f"the controller's answer is too large for this page (over {MAX_ANSWER // (1024 * 1024)} MiB). The "
             "controller is running; this page can't read what it sent")


def failure(status, text):
    return status, {"ok": False, "error": text}


def read_payload(route, query):
    """(payload, None) for a read, from its query string, or (None, why not). Only write-show reads anything: one
    write's id, ?id=N (#1107), and for one file of its series that file's place in it, ?id=N&file=K (#1104)."""
    if route != "write-show":
        return None, None
    pairs = parse_qsl(query, keep_blank_values=True)
    keys = [key for key, _ in pairs]
    values = dict(pairs)
    if (keys not in (["id"], ["id", "file"], ["file", "id"])
            or not all(WRITE_ID.fullmatch(value) for value in values.values())):
        return None, "refused: write-show takes one write's id, as ?id=N, and a series file's place, as &file=K"
    return {key: int(value) for key, value in values.items()}, None


def read_key():
    """(key, None) or (None, why): a plain file only its owner can use, holding 64 hex digits."""
    try:
        return _read_owner_key(), None
    except OwnerKeyError as error:
        return None, str(error)


def forward(state, route, payload, *, timeout=TIMEOUT_SECONDS):
    """(status, body) from the controller whose state folder this is, for this route, or a 502 or 503 saying why it
    didn't answer."""
    key, why = read_key()
    if key is None:
        return failure(503, why + ". Nothing was sent.")
    path = os.path.join(state, SOCKET_FILE)
    line = json.dumps({"v": PROTOCOL, "key": key, "route": route, "payload": payload}, ensure_ascii=False) + "\n"
    chunks, size = [], 0
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(path)
            conn.sendall(line.encode("utf-8"))
            while size <= MAX_ANSWER:  # the answer is one line; the controller closes after it
                chunk = conn.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if chunk.endswith(b"\n"):
                    break
    except OSError as error:
        return failure(502, f"the controller didn't answer on {path} ({error.strerror or error}). "
                            "If this was a write, reload to see whether it took effect.")
    if size > MAX_ANSWER:
        # It answered: the page says so, rather than that it didn't (#1107).
        return 502, {"ok": False, "error": TOO_LARGE, "too_large": True}
    try:
        answer = json.loads(b"".join(chunks).decode("utf-8"))
        status, body = answer["status"], answer["body"]
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return failure(502, "the controller's answer wasn't one this page reads")
    if not (isinstance(status, int) and isinstance(body, dict)):
        return failure(502, "the controller's answer wasn't one this page reads")
    return status, body
