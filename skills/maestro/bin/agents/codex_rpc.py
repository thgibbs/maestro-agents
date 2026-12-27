"""Talking to a Codex agent's own control server, `codex app-server` (docs/codex-app-server.md, "The client"): a
Unix socket, the WebSocket upgrade, JSON-RPC in masked text frames, and the few requests Maestro makes of a thread.

codex.py stays the pure reader: it maps what the server says into Maestro's states. This file does the socket, so it is
the one place a Codex server is asked anything. bin/maestro_cli.py loads it by its path, as it loads the adapters, and
it never imports maestro_cli. Standard library only.

It has no event loop. Each request waits for its own reply and skips whatever the server sends in between: the
notifications it sends every client, and requests meant for the TUI.

Every failure, from a missing socket to an error reply, is an RpcProblem whose reason reads after "because", so a guard
can hold with it.
"""

import base64
import hashlib
import json
import os
import re
import socket
import struct
import time

WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_HEADER = 64 * 1024
MAX_FRAME = 64 * 1024 * 1024  # far past any reply Maestro asks for; a longer length is read as a bad frame
MAX_PAGES = 1000  # a paged list that never ends is a bad server, not a long list
THREAD_ID_SAFE = re.compile(r"[A-Za-z0-9-]{1,80}")

ANOTHER_LOADED = "Codex's server shows another conversation loaded, so the TUI may have moved off the recorded one"
NONE_LOADED = "Codex's server has no conversation loaded, so the TUI isn't on the recorded one"


class RpcProblem(Exception):
    """A request that got no usable answer. `reason` reads after "because"; `code` is the JSON-RPC error code of an error
    reply, else None; `unsent` is True when the request's time ran out before any of it was written; `malformed` is True
    when the server replied with an unrecognized shape."""

    def __init__(self, reason, code=None, unsent=False, malformed=False):
        super().__init__(reason)
        self.reason = reason
        self.code = code
        self.unsent = unsent
        self.malformed = malformed


def not_answering(detail):
    return RpcProblem(f"its Codex server isn't answering ({detail})")


class Connection:
    """One connection to the server at socket_path, initialized on entry. A request's reply must come within `timeout`
    seconds unless the request gives its own. After any failure the connection is closed, since a reply still on its
    way would be read as the next one's."""

    def __init__(self, socket_path, timeout=5.0):
        self.socket_path = socket_path
        self.timeout = timeout
        self.until = None  # a monotonic time no request waits past, whatever its own timeout
        self.sock = None
        self.buffer = b""
        self.next_id = 0

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def open(self):
        deadline = time.monotonic() + self.timeout
        try:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            # Codex makes the path a link to a short one under /tmp: a Unix address longer than 108 bytes is refused
            # before any link is followed.
            self.sock.connect(os.path.realpath(self.socket_path))
        except FileNotFoundError:
            self.close()
            raise not_answering("no socket") from None
        except ConnectionRefusedError:
            self.close()
            raise not_answering("connection refused") from None
        except socket.timeout:
            self.close()
            raise not_answering("timed out") from None
        except OSError as error:
            self.close()
            raise not_answering(error.strerror or str(error)) from None
        self.upgrade(deadline)
        reply = self.request("initialize", {
            "clientInfo": {"name": "maestro", "title": "Maestro", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }, timeout=max(deadline - time.monotonic(), 0.001))
        if not isinstance(reply, dict):
            self.fail(RpcProblem("its Codex server gave a malformed initialize reply", malformed=True))
        self.send_json({"method": "initialized"})

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    # The wire.

    def fail(self, problem):
        self.close()
        raise problem

    def fill(self, deadline):
        """Reads whatever has come in into the buffer, waiting until the deadline for something."""
        left = deadline - time.monotonic()
        if left <= 0:
            self.fail(not_answering("timed out"))
        try:
            self.sock.settimeout(left)
            chunk = self.sock.recv(65536)
        except socket.timeout:
            self.fail(not_answering("timed out"))
        except OSError as error:
            self.fail(not_answering(error.strerror or str(error)))
        if not chunk:
            self.fail(not_answering("it closed the connection"))
        self.buffer += chunk

    def read_bytes(self, n, deadline):
        while len(self.buffer) < n:
            self.fill(deadline)
        out, self.buffer = self.buffer[:n], self.buffer[n:]
        return out

    def upgrade(self, deadline):
        key = base64.b64encode(os.urandom(16)).decode()
        self.send_raw(f"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        while b"\r\n\r\n" not in self.buffer:
            if len(self.buffer) > MAX_HEADER:
                self.fail(RpcProblem("its Codex server sent a WebSocket answer Maestro can't read"))
            self.fill(deadline)
        head, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        status = lines[0].split()
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1((key + WEBSOCKET_GUID).encode()).digest()).decode()
        if len(status) < 2 or status[1] != "101":
            self.fail(RpcProblem(f"its Codex server refused the WebSocket upgrade ({lines[0]!r})"))
        if headers.get("sec-websocket-accept") != expected:
            self.fail(RpcProblem("its Codex server answered the WebSocket upgrade with the wrong key"))

    def send_raw(self, data, deadline=None):
        """Writes data, by the deadline when there's one: nothing once it has passed."""
        try:
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    self.fail(RpcProblem("the time for the request ran out before it was sent", unsent=True))
                self.sock.settimeout(left)
            self.sock.sendall(data)
        except socket.timeout:
            self.fail(not_answering("timed out"))
        except OSError as error:
            self.fail(not_answering(error.strerror or str(error)))

    def send_frame(self, opcode, payload, deadline=None):
        """A client's frame: final, masked, with the 16- or 64-bit length when the payload needs it."""
        n = len(payload)
        if n < 126:
            head = struct.pack(">BB", 0x80 | opcode, 0x80 | n)
        elif n < 65536:
            head = struct.pack(">BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            head = struct.pack(">BBQ", 0x80 | opcode, 0x80 | 127, n)
        mask = os.urandom(4)
        masked = bytearray(payload)
        for i in range(4):
            masked[i::4] = masked[i::4].translate(bytes(b ^ mask[i] for b in range(256)))
        self.send_raw(head + mask + bytes(masked), deadline)

    def send_json(self, message, deadline=None):
        if self.sock is None:
            raise RpcProblem("its Codex server connection was already closed")
        self.send_frame(1, json.dumps(message).encode(), deadline)

    def read_message(self, deadline):
        """The next JSON message, answering pings and joining a fragmented one on the way."""
        parts = []
        while True:
            b0, b1 = self.read_bytes(2, deadline)
            final, opcode, n = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
            if b1 & 0x80:
                self.fail(RpcProblem("its Codex server sent a masked frame, which a server mustn't"))
            if n == 126:
                n = struct.unpack(">H", self.read_bytes(2, deadline))[0]
            elif n == 127:
                n = struct.unpack(">Q", self.read_bytes(8, deadline))[0]
            if n > MAX_FRAME:
                self.fail(RpcProblem("its Codex server sent a frame too long to read"))
            payload = self.read_bytes(n, deadline)
            if opcode == 9:
                self.send_frame(10, payload)
                continue
            if opcode == 10:
                continue
            if opcode == 8:
                self.fail(not_answering("it closed the connection"))
            if opcode not in (0, 1, 2) or (opcode == 0) != bool(parts):
                self.fail(RpcProblem(f"its Codex server sent a frame Maestro can't read (opcode {opcode})"))
            parts.append(payload)
            if final:
                try:
                    return json.loads(b"".join(parts))
                except ValueError:
                    self.fail(RpcProblem("its Codex server sent a message that isn't JSON"))

    # Requests.

    def request(self, method, params, timeout=None):
        """method's result, waited for at most `timeout` seconds (the connection's own when None), so a caller can give
        what's left of its budget. An error reply raises RpcProblem with its code."""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        if self.until is not None:
            deadline = min(deadline, self.until)
        self.next_id += 1
        request_id = self.next_id
        self.send_json({"method": method, "id": request_id, "params": params}, deadline)
        while True:
            message = self.read_message(deadline)
            if not isinstance(message, dict) or "method" in message or message.get("id") != request_id:
                continue
            if "error" in message:
                error = message["error"] if isinstance(message["error"], dict) else {}
                code = error.get("code")
                raise RpcProblem(f"its Codex server refused {method} ({code}: {error.get('message', 'no message')})",
                                 code)
            return message.get("result")

    def paged(self, method, params, timeout=None):
        items, cursor = [], None
        for _ in range(MAX_PAGES):
            result = self.request(method, {**params, **({"cursor": cursor} if cursor else {})}, timeout)
            if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                raise RpcProblem(f"its Codex server's {method} reply has no list", malformed=True)
            items += result["data"]
            cursor = result.get("nextCursor")
            if not cursor:
                return items
        raise RpcProblem(f"its Codex server's {method} never reached its last page")

    def read_thread(self, thread_id, timeout=None):
        """The thread, without its turns: id, status, ephemeral, threadSource, name and the rest of the schema's Thread.
        Requires an exact id match so a mismatched reply for another conversation is never accepted (#1463 round 4 f4)."""
        if not isinstance(thread_id, str) or not thread_id:
            raise RpcProblem(f"its Codex server gave an invalid thread id {thread_id!r}", malformed=True)
        result = self.request("thread/read", {"threadId": thread_id, "includeTurns": False}, timeout)
        thread = result.get("thread") if isinstance(result, dict) else None
        if not isinstance(thread, dict):
            raise RpcProblem(f"its Codex server's thread/read reply has no thread for {thread_id}", malformed=True)
        if thread.get("id") != thread_id:
            raise RpcProblem(
                f"its Codex server's thread/read reply returned thread {thread.get('id')!r}, not {thread_id}",
                malformed=True,
            )
        for field in ("model", "reasoningEffort"):
            if field in thread and thread[field] is not None and not isinstance(thread[field], str):
                raise RpcProblem(
                    f"its Codex server's thread/read reply has a non-string {field} ({thread[field]!r})",
                    malformed=True,
                )
        return thread

    def loaded_threads_with_status(self, timeout=None):
        """(thread_id, status) for each non-ephemeral conversation loaded in the server."""
        ids = self.paged("thread/loaded/list", {}, timeout)
        kept = []
        for thread_id in ids:
            thread = self.read_thread(thread_id, timeout)
            if thread.get("ephemeral") is True or thread.get("threadSource") == "thread_title":
                continue
            kept.append((thread_id, thread.get("status")))
        return kept

    def loaded_threads(self, timeout=None):
        """The ids of the conversations loaded in the server: thread/loaded/list gives ids only, so each is read, and
        the ephemeral ones (the title thread among them) are dropped. An id that can't be read raises."""
        return [thread_id for thread_id, _status in self.loaded_threads_with_status(timeout)]

    def resume(self, thread_id, timeout=None):
        """Loads the thread into the server if it isn't, and subscribes this connection to it."""
        return self.request("thread/resume", {"threadId": thread_id, "excludeTurns": True}, timeout)

    def background_terminals(self, thread_id, timeout=None):
        """The thread's running background terminals: command, cwd, itemId, processId, and osPid when known."""
        return self.paged("thread/backgroundTerminals/list", {"threadId": thread_id}, timeout)

    def compact_start(self, thread_id, timeout=None):
        """Starts a compaction; the pinned success reply is the empty object {}."""
        result = self.request("thread/compact/start", {"threadId": thread_id}, timeout)
        if result != {}:
            raise RpcProblem(f"its Codex server gave a malformed thread/compact/start reply for {thread_id}",
                             malformed=True)
        return result

    def turn_start(self, thread_id, text, timeout=None):
        """Starts a turn, or joins an active one, with `text` as a user text input.
        The pinned success reply carries a turn object with a non-empty string id."""
        result = self.request("turn/start", {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text}],
        }, timeout)
        turn = result.get("turn") if isinstance(result, dict) else None
        if not isinstance(turn, dict) or not isinstance(turn.get("id"), str) or not turn["id"]:
            raise RpcProblem(f"its Codex server's turn/start reply has no turn id for {thread_id}", malformed=True)
        return turn

    def thread_start(self, cwd, *, model=None, effort=None, session_start_source=None, old_thread_id=None, timeout=None):
        """Starts a new thread on the server (#1463). Model and effort are passed explicitly since thread/start
        does not inherit them from the previous thread. Requires a safe, distinct successor id (#1463 round 4 f4)."""
        params = {"cwd": cwd}
        if model is not None:
            params["model"] = model
        if effort is not None:
            params["config"] = {"model_reasoning_effort": effort}
        if session_start_source is not None:
            params["sessionStartSource"] = session_start_source
        result = self.request("thread/start", params, timeout)
        thread = result.get("thread") if isinstance(result, dict) else None
        tid = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(tid, str) or not THREAD_ID_SAFE.fullmatch(tid):
            raise RpcProblem("its Codex server's thread/start reply has no valid thread id", malformed=True)
        if old_thread_id is not None and tid == old_thread_id:
            raise RpcProblem(f"its Codex server's thread/start reply returned the old thread id {tid}", malformed=True)
        return result

    def unsubscribe(self, thread_id, timeout=None):
        """Unsubscribes this connection from thread_id without deleting it."""
        result = self.request("thread/unsubscribe", {"threadId": thread_id}, timeout)
        if not isinstance(result, dict) or result.get("status") not in ("notLoaded", "notSubscribed", "unsubscribed"):
            raise RpcProblem(f"its Codex server gave a malformed thread/unsubscribe reply for {thread_id}", malformed=True)
        return result

    def settings_update(self, thread_id, *, model=None, effort=None, timeout=None):
        """Updates a loaded thread's model and/or reasoning effort via experimental thread/settings/update (#1463).
        The pinned success response is the empty object {}."""
        params = {"threadId": thread_id}
        if model is not None:
            params["model"] = model
        if effort is not None:
            params["effort"] = effort
        result = self.request("thread/settings/update", params, timeout)
        if result != {}:
            raise RpcProblem(f"its Codex server gave a malformed thread/settings/update reply for {thread_id}",
                             malformed=True)
        return result


def check_result(ok, reason=None, status=None, terminals=None, resumed=False):
    return {"ok": ok, "reason": reason, "status": status, "terminals": terminals, "resumed": resumed}


def loaded_status_problem(conn, when=""):
    """([(id, status), ...], None), or (None, a reason) when the list can't be read."""
    try:
        return conn.loaded_threads_with_status(), None
    except RpcProblem as problem:
        return None, f"Codex's server couldn't list its loaded conversations{when}, because {problem.reason}"


def loaded_problem(conn, when=""):
    """(loaded ids, None), or (None, a reason) when the list can't be read. `when` says which read it was."""
    pairs, reason = loaded_status_problem(conn, when)
    if reason:
        return None, reason
    return [thread_id for thread_id, _status in pairs], None


def alone_reason(loaded, thread_id):
    """None when the record's thread is the only one loaded, else the reason to hold."""
    if loaded == [thread_id]:
        return None
    return ANOTHER_LOADED if loaded else NONE_LOADED


def alone_or_predecessor_reason(pairs, thread_id, allowed_predecessor=None):
    """None when thread_id is alone, or accompanied solely by a confirmed, cleared, idle allowed_predecessor
    during Codex's ~65 s unload window (#1463). Anything else loaded holds with ANOTHER_LOADED.
    allowed_predecessor may be a callable resolved lazily only when more than one conversation is loaded."""
    if not pairs:
        return NONE_LOADED
    loaded = [loaded_id for loaded_id, _status in pairs]
    if loaded == [thread_id]:
        return None
    if callable(allowed_predecessor):
        allowed_predecessor = allowed_predecessor()
    if allowed_predecessor and allowed_predecessor != thread_id:
        allowed = {thread_id, allowed_predecessor}
        if thread_id in loaded and all(loaded_id in allowed for loaded_id in loaded):
            predecessor_idle = all(isinstance(st, dict) and st.get("type") == "idle"
                                   for loaded_id, st in pairs if loaded_id == allowed_predecessor)
            if predecessor_idle:
                return None
    return ANOTHER_LOADED


def status_for_thread(pairs, thread_id):
    return next((st for loaded_id, st in pairs if loaded_id == thread_id), None)


def identity_check(conn, thread_id, allowed_predecessor=None):
    """Steps 1 and 2 of the thread check: is the record's thread the only conversation loaded? Nothing is resumed, so an
    empty list holds. Naming asks this before it trusts the footer's thread. Post-clear checks pass the confirmed
    cleared predecessor as allowed_predecessor so it is tolerated only while idle during Codex's ~65 s unload window.
    When ok, also returns thread_id's freshly read status."""
    pairs, reason = loaded_status_problem(conn)
    if reason:
        return check_result(False, reason)
    reason = alone_or_predecessor_reason(pairs, thread_id, allowed_predecessor)
    return check_result(reason is None, reason, status_for_thread(pairs, thread_id) if reason is None else None)


def post_clear_check(conn, thread_id):
    """Thread check for the post-clear worker reload: after `/clear`, Codex may have opened its new thread alongside
    (or in place of) `thread_id` before the hook record advances on the first prompt. Nothing is resumed; at most one
    other non-ephemeral thread may be loaded, and every loaded thread's status is returned so the caller can reject any
    busy, blocked, or errored conversation."""
    try:
        ids = conn.paged("thread/loaded/list", {})
        threads = []
        for loaded_id in ids:
            thread = conn.read_thread(loaded_id)
            if thread.get("ephemeral") is True or thread.get("threadSource") == "thread_title":
                continue
            threads.append((loaded_id, thread.get("status")))
    except RpcProblem as problem:
        return check_result(False, f"Codex's server couldn't list its loaded conversations, because {problem.reason}")
    others = [loaded_id for loaded_id, _status in threads if loaded_id != thread_id]
    if len(others) > 1:
        return check_result(False, ANOTHER_LOADED)
    statuses = [status for _loaded_id, status in threads]
    return {"ok": True, "reason": None, "status": statuses[0] if len(statuses) == 1 else None,
            "statuses": statuses, "terminals": None, "resumed": False}


def thread_check(conn, thread_id, resume_empty=True, allowed_predecessor=None):
    """The thread check every compaction, clear, relay and set runs on one connection (docs/codex-app-server.md,
    "Thread check"):

    1. the loaded threads;
    2. the record's thread alone (or alongside a confirmed, cleared, idle allowed_predecessor) goes on; any other
       conversation holds;
    3. none loaded: with resume_empty, thread/resume reloads the record's thread and it must then satisfy step 2;
       without, hold;
    4. the thread's status and its background terminals, on the now loaded thread;
    5. the loaded threads once more, the last read before the write: still step 2, else hold.

    The result says what was read even when it holds."""
    resumed, status, terminals = False, None, None
    pairs, reason = loaded_status_problem(conn)
    if reason:
        return check_result(False, reason)
    if not pairs:
        if not resume_empty:
            return check_result(False, NONE_LOADED)
        try:
            conn.resume(thread_id)
        except RpcProblem as problem:
            return check_result(False, f"Codex's server refused to reload the recorded conversation, because "
                                       f"{problem.reason}")
        resumed = True
        pairs, reason = loaded_status_problem(conn, " after reloading the recorded one")
        if reason:
            return check_result(False, reason, resumed=resumed)
    reason = alone_or_predecessor_reason(pairs, thread_id, allowed_predecessor)
    if reason:
        return check_result(False, reason, resumed=resumed)
    try:
        status = conn.read_thread(thread_id).get("status")
    except RpcProblem as problem:
        return check_result(False, f"Codex's server couldn't read the recorded conversation's state, because "
                                   f"{problem.reason}", resumed=resumed)
    try:
        terminals = conn.background_terminals(thread_id)
    except RpcProblem as problem:
        return check_result(False, f"Codex's server couldn't list the recorded conversation's background terminals, "
                                   f"because {problem.reason}", status, resumed=resumed)
    pairs, reason = loaded_status_problem(conn, " a last time")
    if not reason:
        reason = alone_or_predecessor_reason(pairs, thread_id, allowed_predecessor)
        if reason is None:
            status = status_for_thread(pairs, thread_id)
    return check_result(reason is None, reason, status, terminals, resumed)
