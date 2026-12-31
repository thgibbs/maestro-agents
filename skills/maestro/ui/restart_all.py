"""maestro-ui-restart --all [--install | --undo] [--dry-run] [-- MAESTRO-UI-ARGS...]: the one service that runs every
project's page on this computer (#1658, page_service.py), as a launchd or systemd service of its own.

  --all             restart it, and wait for every page to come back
  --all --install   run every project's page from it. Pages that run on their own today are moved over: their services and
                    arguments are saved, they're stopped, and the one service starts on the lowest port they used. If a page
                    doesn't come back, they're put back. Arguments after `--` replace the ones read from today's pages, and
                    are needed where there are none
  --all --undo      stop it, and start what the move saved
  --dry-run         say what would be done, and do nothing

It never changes Tailscale's settings: it prints the commands to run."""

import argparse
import concurrent.futures
import contextlib
import fcntl
import glob
import io
import json
import os
import shlex
import shutil
import subprocess
import sys

import maestro_lib
import page_service
import restart
import server
from restart import Failed, Refused, Stopped, say

ALL_SECONDS = 45.0  # for every page to come back: a page that found its old one's lock held waits 10 seconds
OWN_ENV = ("PATH", "HOME", "MAESTRO_PROJECT")  # in every page's service, and no setting of the owner's


def folder():
    """Where the service's log and what a move saved are."""
    return os.path.join(maestro_lib.home(), ".maestro", "page-service")


def saved_path():
    return os.path.join(folder(), "before.json")


def read_saved():
    """What the last move saved, or None."""
    try:
        with open(saved_path(), encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise Refused(f"can't read what the move saved in {saved_path()}: {error}")


def write_saved(saved):
    temp = f"{saved_path()}.{os.getpid()}.tmp"
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
        json.dump(saved, handle, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, saved_path())


@contextlib.contextmanager
def no_deploy():
    """Refuse while a deploy runs or has page restarts to finish: it would look for the pages where it left them. Its lock
    is held here, so that none starts meanwhile."""
    records = os.path.join(maestro_lib.home(), ".maestro", "page-recovery")
    with contextlib.ExitStack() as held:
        for path in glob.glob(os.path.join(records, "*.lock")):
            lock = held.enter_context(open(path, "a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("a deploy is running. Try again once it's done") from None
        if glob.glob(os.path.join(records, "*.json")):
            raise Refused("a deploy still has page restarts to finish. Finish it first, then try again")
        yield


# ---- today's pages, each on its own

def parsed(name, words):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            return server.launch_parser().parse_args(words)
    except SystemExit:
        raise Refused(f"can't read {name}'s page's arguments: {' '.join(words)}") from None


def own_page(name, kind, program):
    """How this project's page runs on its own today: {"name", "args", "directory", "env", and "path" and "text" of its
    service's file, or neither for a page started by hand}. None when it has none."""
    path = restart.service_path(name, kind)
    loaded = restart.service_loaded(name, kind)
    if loaded or os.path.exists(path):
        if not loaded:
            raise Refused(f"{name}'s page service is installed and isn't loaded ({path}): load it, or remove that file")
        command, env = restart.installed_command(name, kind, program)
        path = restart.installed_path(name, kind)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        return dict(name=name, args=command[2:], env=env, path=path, text=text, directory=directory_of(name, env))
    directory = directory_of(name, os.environ)
    if not restart.lock_held(directory):
        return None
    _pid, command = restart.target(name, restart.read_ui_json(directory))
    words = command.split()
    at = max(i for i, word in enumerate(words) if os.path.basename(word) == "maestro-ui")
    return dict(name=name, args=words[at + 1:], env={}, directory=directory)


def directory_of(name, env):
    if env.get("MAESTRO_QUEUE"):
        return os.path.dirname(os.path.abspath(env["MAESTRO_QUEUE"]))
    try:
        return maestro_lib.maestro_state.folder_in(name, env)
    except maestro_lib.maestro_state.StateFolderUnknown as error:
        raise Refused(str(error)) from error


def shared_settings(pages, extra):
    """(the one service's arguments, its environment) that keep what these pages have, or a Refused naming what it
    can't. Arguments given after `--` are the owner's answer on the address."""
    env = restart.service_env(None)
    for page in pages:
        args = page["parsed"] = parsed(page["name"], page["args"])
        for flag, value in (("--maestro", args.maestro), ("--train-mount", args.train_mount)):
            if value:
                raise Refused(f"{page['name']}'s page has {flag}, which the one service can't keep")
    own = [(page["name"], {key: value for key, value in page["env"].items() if key not in OWN_ENV}) for page in pages
           if "path" in page]
    for name, settings in own:
        for key in settings:
            if key in page_service.ONE_PROJECTS:
                raise Refused(f"{name}'s page has its own {key}, which the one service can't keep")
        if settings != own[0][1]:
            raise Refused(f"{name}'s and {own[0][0]}'s page services have different settings "
                          f"({', '.join(sorted(k for k in settings.keys() | own[0][1].keys() if settings.get(k) != own[0][1].get(k)))}), "
                          "and one service can have only one")
    if own:
        env = {**{key: env[key] for key in ("PATH", "HOME")}, **own[0][1]}
    else:
        env = {key: value for key, value in env.items() if key not in page_service.ONE_PROJECTS}
    if extra:
        words = ["--every-project", *(word for word in extra if word != "--every-project")]
        return words, env, service_parsed(words)
    if not pages:
        raise Refused("no page runs here yet, so there are no arguments to start the service with; give them after --, "
                      "such as: maestro-ui-restart --all --install -- --tailnet --owner you@example.com --host NAME.ts.net "
                      "--public-port 8443 --port 8790")
    first = pages[0]["parsed"]
    for page in pages:
        if address(page["parsed"]) != address(first):
            raise Refused(f"{page['name']}'s and {pages[0]['name']}'s pages have different owners or addresses, so they "
                          "can't share a service. Give the one to use after --")
    words = ["--every-project", *server.page_arguments(first, min(page["parsed"].port for page in pages))]
    return words, env, service_parsed(words)


def service_parsed(words):
    args = parsed("the new service", words)
    if problem := server.page_service_problem(args):
        raise Refused(f"the new service can't start: {problem}")
    return args


def address(args):
    return args.tailnet, args.owner, args.host, args.public_port, args.bundle_mode


# ---- every page at once

def check(name, args, env, program):
    """The folder of a page that can start with the service's arguments, checked with its real launcher, or a Refused."""
    each = [word for word in args if word != "--every-project"]
    return restart.preflight([sys.executable, program, *each, "--project", name], {**env, "MAESTRO_PROJECT": name})


def checked(names, args, env, program):
    """{project: its folder} for each page that can start with these arguments, found before any is stopped. A page that works now and couldn't start again is a Refused. One that's stopped, or doesn't work now
    either, is only named."""
    def answer_for(name):
        try:
            return check(name, args, env, program)
        except Refused as why:
            return why
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        answers = dict(zip(names, pool.map(answer_for, names)))
    found = {}
    for name, answer in answers.items():
        if isinstance(answer, str):
            found[name] = answer
        elif isinstance(answer, Stopped):
            say(f"{name} is stopped, so its page only says so: {answer}")
        elif restart.lock_held(directory_of(name, env)):
            raise Refused(f"{name}'s page works now and couldn't start again ({answer}). Nothing was stopped or started")
        else:
            say(f"warning: {name}'s page doesn't run now and can't start: {answer}")
    return found


def pids(directories):
    return {name: ((info := restart.read_ui_json(directory) or {}).get("pid"), info.get("page_pid"))
            for name, directory in directories.items()}


def wait_for_pages(directories, before):
    """Wait until every page has a new service and a new process of its own, and still has them a moment later."""
    def missing():
        now = pids(directories)
        return [name for name, directory in directories.items()
                if None in now[name] or now[name][0] == before[name][0] or now[name][1] == before[name][1]
                or not restart.lock_held(directory)]
    restart.wait_until(lambda: not missing(), ALL_SECONDS)
    if not missing():
        restart.time.sleep(restart.SETTLE_SECONDS)
    if left := missing():
        logs = "\n".join(f"{name}'s log, {directories[name]}/ui.log:\n{restart.log_tail(os.path.join(directories[name], 'ui.log'))}"
                         for name in left)
        raise Failed(f"{' and '.join(left)}'s page didn't come up in {ALL_SECONDS:g}s.\n{logs}\nThe service's log, "
                     f"{folder()}/ui.log:\n{restart.log_tail(os.path.join(folder(), 'ui.log'))}")
    for name, directory in directories.items():
        info = restart.verify_page(name, restart.read_ui_json(directory))
        say(f"{name}'s maestro-ui is up at {info.get('url')}")


def names():
    found = server.served_projects()
    if found is None:
        raise Refused("the projects can't be listed")
    return found[0]


def adopt(env):
    """Look for each project's folder where the one service does, whatever this shell's own settings."""
    for key in restart.STATE_OVERRIDES:
        os.environ.pop(key, None)
        if env.get(key):
            os.environ[key] = env[key]


def restart_now(kind, program, dry_run):
    if not restart.all_installed(kind):
        raise Refused(f"no page service for every project is installed here ({restart.service_path(None, kind)}); "
                      "install it with maestro-ui-restart --all --install")
    argv = restart.restart_argv(restart.service_name(None, kind), kind)
    if dry_run:
        say(f"would run {' '.join(argv)}, which restarts every project's page")
        return
    command, env = restart.installed_command(None, kind, program)
    adopt(env)
    directories = checked(names(), command[2:], env, program)
    before = pids(directories)
    say("restarting every project's page")
    restart.call_or_fail(argv, "restarting the page service")
    wait_for_pages(directories, before)


def restart_one(name, kind, directory, program, dry_run):
    """Replace one project's page process. The service starts the new one. Returns its ui.json, or None for a dry run."""
    command, env = restart.installed_command(None, kind, program)
    directory = directory_of(name, env)
    info = restart.read_ui_json(directory) or {}
    page = info.get("page_pid")
    if not restart.lock_held(directory) or type(page) is not int or page <= 1:
        raise Refused(f"{name}'s page isn't up, and the page service keeps trying to start it. Its log, {directory}/ui.log:\n"
                      f"{restart.log_tail(os.path.join(directory, 'ui.log'))}")
    running = restart.command_of(page) or ""
    if "maestro-ui" not in running or restart.project_of(running) != name:
        raise Refused(f"ui.json's page_pid {page} isn't {name}'s page; restart them all with maestro-ui-restart --all")
    if dry_run:
        say(f"would stop {name}'s page (pid {page}), which the page service starts again")
        return None
    check(name, command[2:], env, program)  # refused for a stopped project too: its page couldn't come back
    say(f"replacing {name}'s page (pid {page})")
    with contextlib.suppress(ProcessLookupError):  # it has just ended by itself
        restart.os.kill(page, restart.signal.SIGTERM)

    def up():
        now = (restart.read_ui_json(directory) or {}).get("page_pid")
        return type(now) is int and now != page and restart.lock_held(directory)
    if restart.wait_until(up, restart.START_SECONDS):
        restart.time.sleep(restart.SETTLE_SECONDS)
    if not up():
        raise Failed(f"{name}'s page didn't come back in {restart.START_SECONDS:g}s. Its log, {directory}/ui.log:\n"
                     f"{restart.log_tail(os.path.join(directory, 'ui.log'))}")
    return restart.verify_page(name, restart.read_ui_json(directory))


# ---- the move, and back

def unload(name, kind, path):
    """Stop a service and take its file away, so that it doesn't start at the next login either."""
    service = restart.service_name(name, kind)
    if restart.service_loaded(name, kind):
        restart.call_or_fail(["launchctl", "bootout", f"{restart.domain()}/{service}"] if kind == "launchd"
                             else ["systemctl", "--user", "disable", "--now", service], f"stopping {service}")
    if not restart.wait_until(lambda: not restart.service_loaded(name, kind), restart.STOP_SECONDS + restart.KILL_SECONDS):
        raise Failed(f"{service} is still loaded after it was told to stop")
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)
    if kind == "systemd":
        restart.call_or_fail(["systemctl", "--user", "daemon-reload"], "systemctl --user daemon-reload")


def wait_free(directories):
    if not restart.wait_until(lambda: not any(map(restart.lock_held, directories)),
                              restart.STOP_SECONDS + restart.KILL_SECONDS):
        raise Failed("a page is still running after it was told to stop")


def take_down(page, kind):
    if "path" in page:
        unload(page["name"], kind, page["path"])
        wait_free([page["directory"]])
    elif restart.lock_held(page["directory"]):
        pid, _command = restart.target(page["name"], restart.read_ui_json(page["directory"]))
        restart.stop(page["name"], page["directory"], pid)


def put_back(page, kind, program):
    """Start one page as it ran before the move. Nothing to do for one that still does."""
    name, directory = page["name"], page["directory"]
    if restart.lock_held(directory) and ("path" not in page or restart.service_loaded(name, kind)):
        return
    stopped = None
    try:
        restart.preflight([sys.executable, program, *page["args"]], {**os.environ, "MAESTRO_PROJECT": name})
    except Stopped as why:  # its page would only say so, and never report itself up
        stopped = why
    except Refused:
        pass  # starting it says what's wrong, from its log
    if "path" in page:
        old = (restart.read_ui_json(directory) or {}).get("pid")
        restart.write_service(page["path"], page["text"])
        if kind == "launchd" and restart.service_loaded(name, kind):
            restart.service_call(["launchctl", "bootout", f"{restart.domain()}/{restart.service_name(name, kind)}"])
            restart.wait_until(lambda: not restart.service_loaded(name, kind), restart.STOP_SECONDS)
        restart.load_service(name, kind, page["path"])
        if stopped:
            say(f"{name} is stopped, so its page only says so: {stopped}")
            return
        info = restart.wait_for_new_server(name, directory, old, os.path.join(directory, "ui.log"))
    elif stopped:
        say(f"{name} is stopped, so its page wasn't started: {stopped}\nOnce that's fixed, start it with "
            f"maestro-ui-restart {name} -- {shlex.join(page['args'])}")
        return
    else:
        info = restart.start(name, directory, program, page["args"])
    say(f"{name}'s maestro-ui is back at {info.get('url')}")


def put_all_back(pages, kind, program):
    """Stop the one service, and start each of these. Every one is tried. Raises Failed naming those that didn't."""
    there = restart.all_installed(kind)
    unload(None, kind, restart.installed_path(None, kind))
    if there:  # launchd says it's unloaded before it has ended. It lets the port go before its pages, any project's
        directories = []
        for name in names():
            with contextlib.suppress(Refused):  # no folder, so no page
                directories.append(directory_of(name, os.environ))
        wait_free(directories)
    failed = []
    for page in pages:
        try:
            put_back(page, kind, program)
        except (Failed, Refused, OSError) as why:
            failed.append(f"{page['name']}: {why}")
    if failed:
        raise Failed("; ".join(failed) + f"\nWhat the move saved is kept in {saved_path()}. Once that's fixed, run "
                     "maestro-ui-restart --all --undo")


def install(kind, program, extra, dry_run):
    path, log = restart.installed_path(None, kind), os.path.join(folder(), "ui.log")
    there = restart.all_installed(kind)
    saved = read_saved()
    if saved and not there:
        raise Refused("an earlier move didn't finish. Put the pages back with maestro-ui-restart --all --undo, then try again")
    if there:
        adopt(restart.installed_command(None, kind, program)[1])
    projects = names()
    pages = [] if there else [page for name in projects if (page := own_page(name, kind, program))]
    if there and not extra:
        raise Refused("the one service runs already: restart it with maestro-ui-restart --all, or give its new arguments "
                      "after --")
    args, env, options = shared_settings(pages, extra)
    adopt(env)
    text = restart.service_text(None, kind, program, args, log, env)
    before = None
    was = []
    if there or os.path.exists(path):
        command, _env = restart.installed_command(None, kind, program)  # ours, or a Refused
        was = [parsed("the one service", command[2:]).port]
        with open(path, encoding="utf-8") as handle:
            before = handle.read()
    serve = tailscale(options, {page["name"]: page["parsed"].port for page in pages}, was)
    if dry_run:
        for page in pages:
            say(f"would save and stop {page['name']}'s page {'service' if 'path' in page else 'started by hand'} "
                f"(port {page['parsed'].port})")
        say(f"would write {path}, and load it: every project's page on port {options.port}")
        say("then run:\n" + "\n".join(serve["now"]) if serve["now"] else "Tailscale needs no change")
        sys.stdout.write(text)
        return
    directories = checked(projects, args, env, program)
    if not directories:
        raise Refused("no project's page can start, so nothing was changed")
    os.makedirs(folder(), mode=0o700, exist_ok=True)  # the service manager opens the log before the service runs
    if pages:
        kept = [{key: page[key] for key in page if key not in ("parsed", "env")} for page in pages]
        write_saved({"pages": kept, "env": env, "tailscale": serve["before"]})
    old = pids(directories)
    try:
        for page in pages:
            say(f"stopping {page['name']}'s own page")
            take_down(page, kind)
        if there:
            unload(None, kind, path)
        wait_free(directories.values())
        restart.write_service(path, text)
        restart.load_service(None, kind, path)
        wait_for_pages(directories, old)
    except BaseException as why:
        say("the one service didn't take over, so what ran before is being put back")
        if not there:
            put_all_back(pages, kind, program)
            with contextlib.suppress(FileNotFoundError):
                os.remove(saved_path())
        else:
            unload(None, kind, path)
            wait_free(directories.values())
            old = pids(directories)
            restart.write_service(path, before)
            restart.load_service(None, kind, path)
            wait_for_pages(directories, old)
        raise Failed(f"nothing was moved, and what ran before is back. {why}") from why
    say(f"every project's page now runs from {restart.service_name(None, kind)}, on port {options.port}")
    if serve["now"]:
        say("now run these, and the pages can be reached again:\n" + "\n".join(serve["now"]))
    if pages:
        say("to go back: maestro-ui-restart --all --undo")


def undo(kind, program, dry_run):
    saved = read_saved()
    if not saved:
        raise Refused("no move is saved here, so there's nothing to go back to")
    adopt(saved["env"])
    here = names()
    pages = [page for page in saved["pages"] if page["name"] in here]
    if dry_run:
        say(f"would stop {restart.service_name(None, kind)} and start {', '.join(page['name'] for page in pages)}'s own "
            "pages again")
    else:
        put_all_back(pages, kind, program)
        os.remove(saved_path())
    if saved["tailscale"]:
        say("then run:\n" + "\n".join(saved["tailscale"]))
    ports = [parsed(page["name"], page["args"]).port for page in saved["pages"]]
    for port, name in enumerate(sorted(set(here) - {page["name"] for page in saved["pages"]}), max(ports) + 1):
        first = parsed("the page", saved["pages"][0]["args"])
        say(f"{name} was added since, and never had a page of its own. To give it one:\n"
            f"maestro-ui-restart {name} --install -- {shlex.join(server.page_arguments(first, port))}")


# ---- Tailscale, which only the owner changes

def tailscale(options, ports, was=()):
    """{"now": the commands that point Tailscale at the one service, "before": the ones that put back what it has now}.
    ports are today's pages', {project: port}, and was the one service's until now. Only asks Tailscale what it serves."""
    if not options.tailnet:
        return {"now": [], "before": []}
    host = next(host for host in options.host if host.strip()).strip()
    port = options.public_port or int(host.partition(":")[2] or 443)
    base = f"{'' if sys.platform == 'darwin' else 'sudo '}tailscale serve"
    want = f"http://127.0.0.1:{options.port}"
    off, on = f"{base} --https={port} off", f"{base} --bg --https={port}"
    paths = serving(port)
    if paths is None:
        say(f"warning: Tailscale couldn't be asked what it serves. If port {port} serves more than Maestro, the first command "
            "below removes that too")
        # What the install guide has the owner set for each page. Which one / opened can't be told.
        guide = []
        for project, own in sorted(ports.items()):
            mount = server.train_mount(project)[0]
            guide += [(f"/{project}", f"http://127.0.0.1:{own}")]
            guide += [(mount, f"http://127.0.0.1:{own}{mount}")] if mount else []
        return {"now": [off, f"{on} {want}"],
                "before": [off, *(f"{on} --set-path={path} {target}" for path, target in guide)] if ports else []}
    if paths == {"/": want}:
        return {"now": [], "before": []}
    for path, target in paths.items():
        if not any((target or "") == f"http://127.0.0.1:{own}" or (target or "").startswith(f"http://127.0.0.1:{own}/")
                   for own in (*ports.values(), *was, options.port)):
            say(f"warning: Tailscale also serves {path} on port {port} ({target or 'not a web address'}), which isn't one of "
                "these pages. The first command below removes it too, so put it back afterwards")
    before = [off, *(f"{on} " + (f"--set-path={shlex.quote(path)} " if path != "/" else "") + shlex.quote(target)
                     for path, target in sorted(paths.items()) if target)]
    return {"now": [*([off] if paths else []), f"{on} {want}"], "before": before if paths else []}


def serving(port):
    """{path: the address behind it, or None for a file or text} that Tailscale serves on this port, under any name (`off`
    removes them all), or None when it can't be asked."""
    tool = shutil.which("tailscale")
    if not tool:
        return None
    try:
        answer = subprocess.run([tool, "serve", "status", "--json"], capture_output=True, text=True, timeout=10,
                                stdin=subprocess.DEVNULL)
        web = json.loads(answer.stdout).get("Web") or {} if answer.returncode == 0 else None
        return None if web is None else {path: handler.get("Proxy") for name, site in web.items()
                                         if name.rpartition(":")[2] == str(port)
                                         for path, handler in (site.get("Handlers") or {}).items()}
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None


def main(argv, extra, program):
    parser = argparse.ArgumentParser(prog="maestro-ui-restart --all", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--install", action="store_true", help="run every project's page from the one service")
    what.add_argument("--undo", action="store_true", help="go back to the pages the move saved")
    parser.add_argument("--dry-run", action="store_true", help="say what would be done, and do nothing")
    args = parser.parse_args(argv)
    kind = restart.scheduler()
    try:
        if not os.access(program, os.X_OK):
            raise Refused(f"{program} isn't an executable maestro-ui; run maestro-ui-restart from its own bin/")
        if extra and not args.install:
            raise Refused("arguments after -- are for --install")
        if args.install or args.undo:
            with no_deploy():
                if args.install:
                    install(kind, program, extra, args.dry_run)
                else:
                    undo(kind, program, args.dry_run)
        else:
            restart_now(kind, program, args.dry_run)
    except Refused as why:
        say(str(why))
        return 2
    except (Failed, OSError) as why:
        say(str(why))
        return 1
    return 0
