"""`train controller install-agent --all`: write every project's service in one go.

It runs with no project loaded, as `train project init` does: it reads each project's file under
~/.maestro/projects, refuses before writing anything if one can't be read or
names another folder's project, then runs the ordinary
`install-agent` once per project, in a process of its own named by TRAIN_PROJECT. It loads nothing:
each install-agent prints its own load commands.
"""

import argparse
import os
import re
import subprocess
import sys

from . import project as project_lib

# bin/train, found from this package's real path (common.TRAIN_SCRIPT, which can't be imported: it loads a project).
TRAIN_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin", "train")
# Paths that name another project's folders or store: each project's own, so --all leaves them to its file.
PER_PROJECT_ENV = ("TRAIN_PROJECT_FILE", "TRAIN_STATE", "TRAIN_LEDGER", "TRAIN_DB")


def project_names():
    """([project folder names], problems) for each project under projects_dir() whose file reads and names its own
    folder, if it names one."""
    names, problems = [], []
    try:
        folders = sorted(os.listdir(project_lib.projects_dir()))
    except OSError:
        return names, []
    for name in folders:
        path = os.path.join(project_lib.projects_dir(), name, "project.json")
        if not re.fullmatch(project_lib.PROJECT_NAME, name) or not os.path.isfile(path):
            continue
        try:
            data = project_lib.read_project_file(path)
        except project_lib.ProjectError as error:
            problems.append(str(error))
            continue
        named = data.get("name")
        if named is not None and named != name:
            # install-agent finds the file, and names the service, by the file's name: under another folder it would
            # find no file, or write over that project's service.
            problems.append(f"{path}: its name is {named!r}, not its folder's {name!r}. install-agent finds a project "
                            "by its name, so rename one to match")
            continue
        names.append(name)
    return names, problems


def main(argv):
    parser = argparse.ArgumentParser(prog="train controller install-agent --all",
                                     description="write every project's controller service; load nothing")
    parser.add_argument("--all", action="store_true", required=True)
    parser.add_argument("--scheduler", choices=("launchd", "systemd"))
    parser.add_argument("--print", action="store_true", help="print each service and write nothing")
    args = parser.parse_args(argv)
    names, problems = project_names()
    for problem in problems:
        print(f"train controller install-agent --all: {problem}", file=sys.stderr)
    if problems:
        print("train controller install-agent --all: fix those files first. Nothing was written.", file=sys.stderr)
        return 2
    if not names:
        print(f"train controller install-agent --all: no project under {project_lib.projects_dir()}. "
              "Nothing was written.", file=sys.stderr)
        return 2
    base = [sys.executable, TRAIN_SCRIPT, "controller", "install-agent"]
    if args.scheduler:
        base += ["--scheduler", args.scheduler]
    if args.print:
        base.append("--print")
    failed = []
    for name in names:
        env = {key: value for key, value in os.environ.items() if key not in PER_PROJECT_ENV}
        env["TRAIN_PROJECT"] = name
        print(f"== {name}", flush=True)
        if subprocess.run(base, env=env, stdin=subprocess.DEVNULL).returncode != 0:
            failed.append(name)
    if failed:
        rest = "nothing was written" if args.print else "the others were written"
        print(f"train controller install-agent --all: {', '.join(failed)} failed (see above); {rest}.", file=sys.stderr)
        return 1
    return 0
