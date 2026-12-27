"""The switch, and the client side of the controller's socket.

The switch is a file: controller.json in the state folder (common.state_dir). With it, `train note`, `train
rerun`, the PR-create hook, `train board`, `train events` and `train facts` talk to the controller's Unix socket, and
the commands that would write the ledger themselves refuse. With no such file the switch is off: there's no controller
to ask, and the controller's store is the train's only record, so every command that reads or writes it refuses with
UNREACHABLE_EXIT, as with a controller that doesn't answer. Nothing reads or writes a file in its place.

The file is a JSON object. {} means the socket is controller.sock beside the ledger; a
"socket" key names another (an absolute path).

The protocol: one connection per request. The client sends one JSON object on one line, and
the controller answers with one JSON object on one line and closes. Every request carries
"v": PROTOCOL and an "op": note, rerun, confirm-deploy, refresh, update, why-save, why-saved, events or ping. An answer has "ok": true and the op's fields, or "ok": false,
an "error" to print as the command would and the "exit" status to leave with.
"""

import json
import os
import socket

from .common import state_dir
from .errors import (
    ControllerHalted as ControllerHalted,
    ControllerUnreachable as ControllerUnreachable,
    OutcomeUnknown as OutcomeUnknown,
)
from .owner_contract import PROTOCOL

SWITCH_FILE = "controller.json"
SOCKET_FILE = "controller.sock"
# A production write's proposal (#185) carries up to 64 KB of command text, and JSON may escape a character to six:
# the envelope leaves room for that.
MAX_REQUEST = 512 * 1024
MAX_ANSWER = 64 * 1024 * 1024
CALL_TIMEOUT_SECONDS = 30
PING_CALL_SECONDS = 5  # one ping's answer: a controller that takes longer is not answering
# A command that can't reach the controller exits with this, and records nothing.
UNREACHABLE_EXIT = 3
# A command whose request reached the controller but got no answer exits with this: the
# controller may have recorded it. Check train board before trying again.
UNKNOWN_EXIT = 4
# train events exits with this when the controller is halted: its events aren't the train's state, and "none" isn't either.
HALTED_EXIT = 5


def switch_path():
    return os.path.join(state_dir(), SWITCH_FILE)


def default_socket_path():
    return os.path.join(state_dir(), SOCKET_FILE)


def controller_socket():
    """The controller's socket when the switch is on, or None when it's off. A switch file
    that can't be read is on and broken: ControllerUnreachable."""
    path = switch_path()
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ControllerUnreachable(f"the controller switch {path} can't be read ({error}). Nothing was recorded.")
    if not isinstance(data, dict):
        raise ControllerUnreachable(f"the controller switch {path} isn't a JSON object. Nothing was recorded.")
    sock = data.get("socket", default_socket_path())
    if not isinstance(sock, str) or not os.path.isabs(sock):
        raise ControllerUnreachable(f"the controller switch {path} names no absolute socket path. Nothing was recorded.")
    return sock


def unreachable(path, why):
    return ControllerUnreachable(
        f"the release train controller isn't answering at {path} ({why}). Nothing was recorded, and train won't "
        "write the record any other way. Start the controller, or ask the user.")


def unknown(path, why):
    return OutcomeUnknown(
        f"the release train controller at {path} took the request but didn't answer ({why}), so whether it was "
        "recorded is unknown. Check train board before trying again.")


def call(path, request, timeout=CALL_TIMEOUT_SECONDS):
    """Send one request to the socket at path and return its answer, a dict. Raises
    ControllerUnreachable when it couldn't be sent whole (the socket is missing, refuses or
    times out first): nothing was recorded. Raises OutcomeUnknown when it was sent and no
    answer, or no train answer, came back: it may have been."""
    data = (json.dumps({"v": PROTOCOL, **request}, ensure_ascii=False) + "\n").encode("utf-8")
    if timeout is not None and timeout <= 0:
        raise unreachable(path, "no time left to ask")
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(timeout)
        try:
            conn.connect(path)
            conn.sendall(data)
        except FileNotFoundError:
            raise unreachable(path, "no socket there") from None
        except ConnectionRefusedError:
            raise unreachable(path, "the socket refused the connection") from None
        except socket.timeout:
            raise unreachable(path, f"it didn't take the request within {timeout} s") from None
        except OSError as error:
            raise unreachable(path, str(error)) from None
        # Sent whole: from here the controller may have acted on it.
        try:
            answer = read_line(conn, MAX_ANSWER)
        except socket.timeout:
            raise unknown(path, f"no answer within {timeout} s") from None
        except OSError as error:
            raise unknown(path, str(error)) from None
    finally:
        conn.close()
    if answer is None:
        raise unknown(path, "it closed the connection without an answer")
    try:
        reply = json.loads(answer)
    except ValueError:
        raise unknown(path, "its answer isn't JSON") from None
    if not isinstance(reply, dict) or not isinstance(reply.get("ok"), bool):
        raise unknown(path, "its answer isn't a train answer")
    return reply


def read_line(conn, limit):
    """Bytes up to the first newline (without it), or None when the peer closed first or
    sent more than limit."""
    chunks, size = [], 0
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            return None
        cut = chunk.find(b"\n")
        if cut >= 0:
            chunks.append(chunk[:cut])
            return b"".join(chunks).decode("utf-8", errors="replace")
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            return None


def socket_events(path):
    """A callable for ledger.set_event_source: the controller's events, asked once, as
    [(kind, event)]."""
    cache = []

    def source():
        if not cache:
            try:
                reply = call(path, {"op": "events"})
            except OutcomeUnknown as error:  # a read: nothing could have been recorded
                raise unreachable(path, str(error)) from None
            if isinstance(reply.get("halted"), dict):
                # It answered: it's running, and halted. The halt is what to tell, not "isn't answering".
                raise ControllerUnreachable(reply.get("error") or "the release train is halted. Nothing was recorded.")
            if not reply["ok"]:
                raise unreachable(path, reply.get("error") or "it refused to list its events")
            lines = reply.get("lines")
            if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
                raise unreachable(path, "its events aren't a list of lines")
            events = [json.loads(line) for line in lines]
            cache.append([(event["kind"], event) for event in events])
        return cache[0]
    return source
