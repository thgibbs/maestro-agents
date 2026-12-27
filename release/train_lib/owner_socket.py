"""The owner socket: the owner API's actions (owner_api.OwnerApi) over a Unix socket, for the Maestro
page to send once it has checked the owner's identity. A second socket beside controller.sock, in
the same 0700 folder; no train command and no worker skill speaks to it.

One request is one JSON line, {"v": 1, "key": KEY, "route": "approve", "payload": {...}}, and the
answer is one line, {"status": 200, "body": {...}}: the route's status and body (owner_api.py). Every
request carries the owner key (owner_key.py). A request without it, with a wrong one, or when the
key can't be read, is refused with 403 and does nothing, as is every request to a controller with no
owner (--owner, or the project file's). It is the controller's only owner channel: it has no HTTP server."""

import json
import socketserver
import traceback

from .client import MAX_REQUEST
from .failures import scrub
from .owner_contract import PROTOCOL, SOCKET_FILE as SOCKET_FILE
from .owner_key import key_matches

LOG_TEXT_MAX = 200


def refused(status, text):
    return {"status": status, "body": {"ok": False, "error": text}}


def clean_log_text(value, limit=LOG_TEXT_MAX):
    """One scrubbed line clipped to limit chars, for controller.log."""
    text = " ".join(scrub(str(value)).split())
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def write_context(route, payload):
    """Non-secret identifying fields from a POST write payload, for controller.log.
    Never logs keys, tokens, marks, heads, or hashes."""
    if not isinstance(payload, dict):
        return ""
    parts = []
    if route == "approve":
        if isinstance(payload.get("item"), str):
            parts.append(f"item={clean_log_text(payload['item'], 80)}")
    elif route in ("deploy-now", "retry-pin"):
        if "wave" in payload:
            parts.append(f"wave={clean_log_text(payload['wave'], 20)}")
        if isinstance(payload.get("pin"), str):
            parts.append(f"pin={clean_log_text(payload['pin'], 20)}")
    elif route == "override":
        if "wave" in payload:
            parts.append(f"wave={clean_log_text(payload['wave'], 20)}")
        if isinstance(payload.get("pin"), str):
            parts.append(f"pin={clean_log_text(payload['pin'], 20)}")
        if isinstance(payload.get("reason"), str):
            parts.append(f"reason={clean_log_text(payload['reason'])}")
    elif route == "request":
        repos = payload.get("repos")
        if isinstance(repos, list):
            shown = [clean_log_text(r, 40) for r in repos if isinstance(r, str)]
            parts.append(f"repos=[{', '.join(shown)}]")
        if isinstance(payload.get("reason"), str):
            parts.append(f"reason={clean_log_text(payload['reason'])}")
    elif route == "abandon":
        if "wave" in payload:
            parts.append(f"wave={clean_log_text(payload['wave'], 20)}")
        if isinstance(payload.get("reason"), str):
            parts.append(f"reason={clean_log_text(payload['reason'])}")
    elif route in ("write-approve", "write-reject"):
        if "id" in payload:
            parts.append(f"id={clean_log_text(payload['id'], 20)}")
        if route == "write-reject" and isinstance(payload.get("reason"), str):
            parts.append(f"reason={clean_log_text(payload['reason'])}")
    elif route == "live-update":
        if isinstance(payload.get("repo"), str):
            parts.append(f"repo={clean_log_text(payload['repo'], 40)}")
        if isinstance(payload.get("sha"), str):
            parts.append(f"sha={clean_log_text(payload['sha'][:12], 12)}")
    return (" " + " ".join(parts)) if parts else ""


def log_write(log, route, payload, status, body):
    """Record one line for an owner-socket write (ok, refused, or failed), never logging keys or tokens."""
    detail = write_context(route, payload)
    if 200 <= status < 300:
        outcome = "ok (already)" if isinstance(body, dict) and body.get("already") else "ok"
        text = body.get("message") if isinstance(body, dict) else None
    else:
        outcome = "failed" if status >= 500 else "refused"
        text = body.get("error") if isinstance(body, dict) else None
    tail = f": {clean_log_text(text)}" if text else ""
    log(f"owner write {route}{detail} -> {outcome} ({status}){tail}")


def answer_line(page, raw, log):
    """The answer, a dict, to one request line. Never raises."""
    try:
        request = json.loads(raw)
    except ValueError:
        return refused(400, "that request isn't JSON")
    if not isinstance(request, dict):
        return refused(400, "a request must be a JSON object")
    if request.get("v") != PROTOCOL:
        return refused(400, f"this socket speaks protocol {PROTOCOL}, and the request says {request.get('v')!r}")
    route = request.get("route")
    routes = page.api_routes()
    is_write = isinstance(route, str) and route in routes and routes[route][0] == "POST"
    if not key_matches(request.get("key")):
        reply = refused(403, "the owner key is missing or wrong, or can't be read. Nothing was recorded.")
        if is_write:
            log_write(log, route, None, 403, reply["body"])
        return reply
    if not page.writes_enabled():
        reply = refused(403, "refused: this controller has no owner (--owner, or the project file's \"owner\"), so it "
                             "answers nothing. Nothing was recorded.")
        if is_write:
            log_write(log, route, request.get("payload"), 403, reply["body"])
        return reply
    if not isinstance(route, str) or route not in routes:
        return refused(404, "not found")
    method, handler = routes[route]
    payload = request.get("payload")
    if method == "POST" and not isinstance(payload, dict):
        reply = refused(400, "a write's payload must be a JSON object. Nothing was recorded.")
        log_write(log, route, None, 400, reply["body"])
        return reply
    try:
        # A read has no payload, but for the one write-show reads (its id, #1107).
        status, body = handler(payload) if method == "POST" or payload is not None else handler()
    except Exception as error:
        if method == "POST":
            log_write(log, route, payload, 500, {"error": type(error).__name__})
        log(f"owner socket {route} failed:\n{traceback.format_exc()}")
        return refused(500, f"the controller could not do that ({type(error).__name__}). Reload to see whether it "
                            "took effect. The details are in its log.")
    if method == "POST":
        log_write(log, route, payload, status, body)
    return {"status": status, "body": body}


def make_owner_handler(page, timeout, log):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                raw = self.rfile.readline(MAX_REQUEST + 1)
            except OSError:  # a timeout included
                return
            if not raw:
                return
            if len(raw) > MAX_REQUEST:
                reply = refused(400, f"a request must be at most {MAX_REQUEST} bytes")
            elif not raw.endswith(b"\n"):
                reply = refused(400, "a request is one line, ending in a newline")
            else:
                reply = answer_line(page, raw.decode("utf-8", errors="replace"), log)
            try:
                self.wfile.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()
            except OSError:
                pass

    Handler.timeout = timeout
    return Handler
