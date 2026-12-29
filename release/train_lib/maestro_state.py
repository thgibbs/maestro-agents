"""Where a project's Maestro keeps its history, and whether one is there (#1576). bin/maestro, the page, maestro-hook and
page recovery all ask here, so they can't disagree. It only reads. Stdlib only.

The folder is project.json's `maestro_state`, else maestro/ beside project.json. No project is built in.
"""

import errno
import glob
import json
import os
import stat

NO_PROJECT = "_none"  # what stands in for a process with no project: no project can have the name
STORE_FILE = "maestro.db"
QUEUE_FILE = "queue.jsonl"
MAX_FILE_CHARS = 1024 * 1024  # what bin/maestro reads of a project file


class StateFolderUnknown(ValueError):
    """The project's settings don't say where its history is, so nothing may guess."""


def setting_problem(value):
    """Why value can't be `maestro_state`, or None."""
    if value is None or isinstance(value, str) and (os.path.isabs(value) or value == "~" or value.startswith("~/")):
        return None
    return "maestro_state must be an absolute or ~ path"


def folder(name, data, root, home):
    """The project's state folder, from its settings (project.json's object). root holds a folder for each project."""
    value = data.get("maestro_state")
    problem = setting_problem(value)
    if problem:
        raise StateFolderUnknown(f"{os.path.join(root, name, 'project.json')}: {problem}")
    if value is not None:
        return os.path.normpath(home + value[1:] if value.startswith("~") else value)
    return os.path.join(root, name, "maestro")


def project_text(name, root, home):
    """project.json's text, reached as bin/maestro's read_project_file reaches it, so that no reader takes a file the
    others refuse: one folder at a time from home (or from a root outside it), never through a symlink, and only a plain
    file with one link. Raises OSError or UnicodeDecodeError."""
    base, root = os.path.abspath(home), os.path.abspath(root)
    inside = root.startswith(base + os.sep)
    parts = root[len(base) + 1:].split(os.sep) if inside else []
    fd = os.open(base if inside or root == base else root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part, flags in (*((part, os.O_DIRECTORY) for part in (*parts, name)), ("project.json", os.O_NONBLOCK)):
            child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("it isn't a plain file of its own")
        with os.fdopen(os.dup(fd), encoding="utf-8") as handle:
            return handle.read(MAX_FILE_CHARS)
    finally:
        os.close(fd)


def folder_in(name, env):
    """The state folder a process with this environment uses, MAESTRO_QUEUE aside. Raises StateFolderUnknown."""
    home = env.get("HOME") or os.path.expanduser("~")
    root = env.get("MAESTRO_PROJECT_ROOT") or os.path.join(home, ".maestro", "projects")
    path = os.path.join(root, name, "project.json")
    try:
        data = json.loads(project_text(name, root, home))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as error:
        link = isinstance(error, OSError) and error.errno in (errno.ELOOP, errno.ENOTDIR)
        why = "it, or a folder on the way to it, is a symlink, and Maestro never goes through one" if link else error
        raise StateFolderUnknown(f"{path} can't be read: {why}") from error
    if not isinstance(data, dict):
        raise StateFolderUnknown(f"{path} isn't a JSON object")
    return folder(name, data, root, home)


def history_there(queue):
    """Whether a history is beside this queue path: a store, or a queue file or archive from before the store. An empty
    maestro.db is what a creation that died leaves, so it isn't one."""
    directory = os.path.dirname(os.path.abspath(queue))
    store = os.path.join(directory, STORE_FILE)
    try:
        if os.stat(store).st_size:
            return True
    except FileNotFoundError:
        if os.path.islink(store):
            return True  # a link to a store that's gone: opening it says so, and nothing is made in its place
    except OSError:
        return True  # there, or can't be told: the open says why
    names = {os.path.basename(queue), QUEUE_FILE} - {STORE_FILE}
    return any(os.path.lexists(os.path.join(directory, name))
               or glob.glob(glob.escape(os.path.join(directory, name)) + ".archive-*") for name in names)


def review_waits_for_head(finish):
    """Whether a review that ended this way (its finish) still waits for its worker to report a tested pushed head, with
    `maestro review finish vN --head` (#1268): decided ready, and not taken as is. Until then its PR isn't ready."""
    finish = finish or ""
    return finish.startswith("decided ready") and " at " not in finish and not finish.endswith(" as is")


def stopped_words(name, queue, project_file, overridden=False):
    """What a project with no history says, everywhere it says it."""
    directory = os.path.dirname(os.path.abspath(queue))
    where = ("point MAESTRO_QUEUE, which this process has set, at it, then restart Maestro" if overridden else
             f"set `maestro_state` to that folder in {project_file}, then restart Maestro")
    return (f"{name} is stopped: no Maestro history at {directory}. Nothing was created or changed. If its history is in "
            f"another folder, {where}. For a project that has never had a history, run "
            f"`MAESTRO_PROJECT={name} maestro history create`")
