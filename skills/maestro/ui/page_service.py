"""One page service per computer (#1658): it owns the port, runs each project's page as a process of its own, and hands each
connection to the page it's for.

It reads a request's first line without taking it off the connection, then gives the open connection to that project's page
over a private socket. From there the page and the browser talk directly: the page makes every check and sends every byte,
with the code it has on a port of its own. That holds only while the page closes each connection after one answer
(HTTP/1.0), so that a connection is one project's from start to end.

A page that hangs is stopped and started again by the same watchdog as a page of its own (page_watchdog)."""

import collections
import os
import re
import select
import socket
import socketserver
import sys
import threading
import time

import maestro_lib
import page_watchdog

CONNECTIONS = "_MAESTRO_PAGE_CONNECTIONS"  # the page's end of its socket from the service, as a file descriptor
SERVICE_CODE = "_MAESTRO_PAGE_SERVICE_CODE"  # the service's own commit, for each page's ui.json
LOOK_SECONDS = 5          # how often the project list is read
FIRST_LINE_SECONDS = 10   # for a connection's first line to come
FIRST_LINE_BYTES = 65536  # http.server's own limit
HAND_SECONDS = 2          # for a page to have room for one more connection
QUICK_STARTS = 3          # this many starts in a minute, then one every SLOW_SECONDS
SLOW_SECONDS = 10
FIRST_LINE = re.compile(rb"[A-Za-z]+ (/[^ \r\n]*)(?: [^\r\n]*)?\r?\n")
# The overrides that name one project, or its own files. Every page would read them.
ONE_PROJECTS = ("MAESTRO_QUEUE", "MAESTRO_WATCH_STATE", "MAESTRO_ATTACHMENTS", "MAESTRO_LEARNED", "TRAIN_STATE",
                "TRAIN_LEDGER", "TRAIN_DB", "TRAIN_PROJECT", "TRAIN_PROJECT_FILE")


# ---- the page's side

class ServiceGone(Exception):
    """The service closed its end: this page is stopped, or the service ended."""


def inherited():
    """This page's socket from the service, or None for a page with a port of its own."""
    fd = os.environ.pop(CONNECTIONS, None)
    return socket.socket(fileno=int(fd)) if fd else None


def take(connections):
    """The next connection handed over, as socketserver's get_request returns one."""
    data, fds, _, _ = socket.recv_fds(connections, 1, 1)
    if not data:
        raise ServiceGone
    connections.sendall(b"t")  # one for each, so the service lets go of its own copy of this one
    if not fds:  # this page has too many files open
        raise OSError("a connection was lost on its way here")
    conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM, fileno=fds[0])  # named, so nothing is asked of it: it may be gone
    conn.set_inheritable(False)
    conn.setblocking(True)
    return conn, ("127.0.0.1", 0)


# ---- the service's side

def target_of(line, names, mounts):
    """The project a request's first line is for, or None. The names and mounts are matched whole and as they came:
    nothing is decoded, tidied or guessed. / is the first project's, by name, whose page moves the browser to its address."""
    found = FIRST_LINE.match(line)
    if not found:
        return None
    path = found[1].decode("latin-1").split("?", 1)[0]
    if path == "/":
        return min(names, default=None)
    parts = path.split("/")
    if parts[1] == "train":
        return mounts.get("/".join(parts[:3]))
    return parts[1] if parts[1] in names else None


class Page:
    """One project's page, started again whenever it ends, until stop()."""

    def __init__(self, name, command):
        self.name, self.command = name, command
        self.stopping = []
        self.lock = threading.Lock()
        self.connections = None
        self.handed = collections.deque()  # connections the page hasn't said it has, oldest first
        self.ended = threading.Event()
        self.thread = threading.Thread(target=self.keep, name=f"page {name}")
        self.thread.start()

    def log(self):
        """The page's own ui.log, or None (the service's) while the project has no folder."""
        try:
            return open(os.path.join(maestro_lib.maestro_state.folder_in(self.name, os.environ), "ui.log"), "ab")
        except (OSError, maestro_lib.maestro_state.StateFolderUnknown):
            return None

    def run(self):
        ours, theirs = socket.socketpair()
        ours.settimeout(HAND_SECONDS)
        log = self.log()
        try:
            with self.lock:
                self.connections = ours
            return page_watchdog.run_page(self.command, dict(os.environ, **{CONNECTIONS: str(theirs.fileno())}), self.name,
                                          self.stopping, pass_fds=(theirs.fileno(),), after_start=theirs.close, output=log)
        finally:
            with self.lock:
                self.connections = None
                left = [ours, theirs, log, *self.handed]
                self.handed.clear()
            for held in left:
                if held:
                    held.close()

    def keep(self):
        starts = []
        while not self.stopping:
            now = time.monotonic()
            starts = [at for at in starts if now - at < 60] + [now]
            try:
                code, _started = self.run()
            except OSError as error:  # no process or socket to be had: only this page waits
                code = error
            if self.stopping:
                return
            wait = SLOW_SECONDS if len(starts) >= QUICK_STARTS else 0
            say(f"{self.name}'s page ended ({code}), starting it again" + (f" in {wait} seconds" if wait else ""))
            self.ended.wait(wait)

    def hand(self, conn):
        """Give it the connection. False when it can't take one.

        This side keeps its copy open until the page says it has its own: macOS can lose a socket that's on its way
        between processes while nobody else has it open, about one in 10,000 here."""
        with self.lock:
            if self.connections is None:
                return False
            self.let_go()
            kept = conn.dup()
            try:
                socket.send_fds(self.connections, [b"c"], [kept.fileno()])
            except OSError:  # it ended, or it's stuck with no room left
                kept.close()
                return False
            self.handed.append(kept)
            return True

    def let_go(self):
        """Close this side's copy of each connection the page has taken since. With the lock held."""
        news = select.poll()
        news.register(self.connections, select.POLLIN)
        if not news.poll(0):  # asked first: recv would wait out the socket's timeout
            return
        try:
            taken = len(self.connections.recv(FIRST_LINE_BYTES))
        except OSError:  # it ended, and run() closes them all
            return
        for _ in range(taken):
            self.handed.popleft().close()

    def tick(self):
        if self.lock.acquire(blocking=False):  # held while a stuck page is waited for, which must not hold up the others
            try:
                if self.connections:
                    self.let_go()
            finally:
                self.lock.release()

    def stop(self):
        self.stopping.append(True)
        self.ended.set()


class Service(socketserver.ThreadingTCPServer):
    """look() returns (the projects' names, {page_mount: name}), or None when the list can't be read: then nothing changes."""
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, port, look, command_for):
        self.look, self.command_for = look, command_for
        self.pages, self.mounts, self.looked_at = {}, {}, None
        super().__init__(("127.0.0.1", port), None)

    def service_actions(self):
        for page in self.pages.values():
            page.tick()
        now = time.monotonic()
        if self.looked_at is not None and now - self.looked_at < LOOK_SECONDS:
            return
        self.looked_at = now
        found = self.look()
        if found is None:
            return
        names, self.mounts = found
        pages = dict(self.pages)
        for name in pages.keys() - set(names):
            say(f"{name} is no longer a project here, stopping its page")
            pages.pop(name).stop()
        for name in set(names) - pages.keys():
            # The page it had may still be ending. The new one then finds ui.lock held, and is started again.
            pages[name] = Page(name, self.command_for(name))
        self.pages = pages

    def finish_request(self, conn, _address):
        line = first_line(conn)
        if line is None:
            return
        pages = self.pages
        name = target_of(line, pages, self.mounts)
        if name not in pages:
            refuse(conn, "404 Not Found", "Not found")
        elif not pages[name].hand(conn):
            refuse(conn, "503 Service Unavailable", "This page is restarting. Try again in a moment.")

    def shutdown_request(self, request):
        """Only close: shutting it down would end it for the page that has it now."""
        self.close_request(request)

    def handle_error(self, request, client_address):
        error = sys.exception()
        if not isinstance(error, OSError):
            say(f"a connection failed: {error!r}")

    def stop_pages(self):
        for page in self.pages.values():
            page.stop()
        for page in self.pages.values():
            page.thread.join()


def first_line(conn):
    """What has come of the request, once its first line is whole, left on the connection for the page. None without one."""
    until, seen = time.monotonic() + FIRST_LINE_SECONDS, b""
    readable = select.poll()
    readable.register(conn, select.POLLIN)
    while True:
        left = until - time.monotonic()
        if left <= 0 or not readable.poll(left * 1000):
            return None
        came = conn.recv(FIRST_LINE_BYTES, socket.MSG_PEEK)
        if b"\n" in came or len(came) == FIRST_LINE_BYTES:
            return came
        if not came:
            return None
        if came == seen:
            time.sleep(.01)  # what was peeked at stays readable, so poll doesn't wait for more
        seen = came


def refuse(conn, status, words):
    """An answer of the service's own: fixed words, and nothing of any project."""
    conn.settimeout(1)
    conn.sendall(f"HTTP/1.0 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {len(words)}\r\n"
                 f"Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n{words}".encode())
    conn.shutdown(socket.SHUT_WR)
    until = time.monotonic() + 1  # closed with the request unread, the browser could lose the answer
    while time.monotonic() < until and conn.recv(FIRST_LINE_BYTES):
        pass


def say(text):
    print(f"maestro-ui: {text}", file=sys.stderr, flush=True)


def run(port, look, command_for):
    """Serve every project's page until SIGTERM or SIGINT. Returns the exit status."""
    own = [name for name in ONE_PROJECTS if os.environ.get(name)]
    if own:
        say(f"{' and '.join(own)} is one project's, and every page would use it: start this without it")
        return 2
    try:
        service = Service(port, look, command_for)
    except OSError as error:
        say(f"can't listen on 127.0.0.1:{port}: {error}")
        return 2
    try:
        with service:  # the port is let go before the pages stop: once their locks are free, another can have it
            page_watchdog.on_signals(lambda: threading.Thread(target=service.shutdown).start())
            say(f"serving every project's page on 127.0.0.1:{service.server_address[1]}")
            service.service_actions()  # know the projects before the first connection
            service.serve_forever()
    finally:
        service.stop_pages()
    return 0
