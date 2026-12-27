"""Body of the train-hook-pr-create PostToolUse hook.

Reads Claude Code's PostToolUse JSON on stdin. When a Bash call executed
`gh pr create` and its stdout holds exactly one PR URL for a known repo, it asks
the release controller (op note, if_absent: train_lib/client.py) to note it pr-open
when the ledger has never seen that item, with the worktree whose branch is the
PR's head when that is certain, and never over a worker's hold at that worktree
(absorb_building_only, #979). The controller checks and writes it in one
transaction. With the switch off, or the controller unreachable, nothing is
recorded and the hook log says why.

The hook is a backstop: a miss is cheap and a wrong write is expensive. When
anything is uncertain it writes nothing, or leaves the worktree out.

Claude Code marks a call it saw create a PR (tool_response.gitOperation.pr, action created).
With that mark the command may have any shape, as workers' commands do (a body file written first,
`;` between steps, `URL=$(gh pr create ...)`), but it must run exactly one gh pr create: Claude Code also marks a
grep or a script whose output names a PR (#979). The worktree then comes only from an explicit --head. Without the
mark, the command must be the plain shape find_create accepts (#292). The release controller adopts an open PR the
hook missed from its own read of GitHub (#979).

The note carries the worker's Maestro name, resolved by `maestro whoami` from the payload's session id
(a subagent's call carries its parent's), so the controller's merged and deployed messages reach the worker.
Without that lookup, the hook falls back to the app's own session file or title.

Codex sends the same hook (codex-plan.md PR 7, seen live on codex-cli 0.171.0): tool_name "Bash",
tool_input.command, and tool_response as one string, stderr and stdout together, with no exit code,
and it fires for a call that failed too. Its session_id is the thread's id. With no exit code, a
gh pr create that failed because the branch's PR already exists still names that PR, so a Codex
response saying so notes nothing.

agy sends it too, on run_command (agy-plan.md PR 7, seen live on agy 1.5.17), with no output and no exit code, and
writes the command's result to its transcript only once the hook has returned. So for a gh pr create a detached child
reads the result there and notes the PR, and its line for the worker reaches it through Maestro's own agy hook at the
next model call (run_agy).

A `git push` the call ran, plain and last in its command, from a checkout that is a worktree on the train's open PR,
also tells the controller the checkout's new head (op pushed, #371): it writes a row with no state, so the PR's state and
its approval stay, and the release controller reads GitHub for the new head.

It must never fail the tool call: every error goes to the hook log
(TRAIN_HOOK_LOG, default hook.log in the project's state folder) and the exit status is 0.
Once it knows a project's PR was opened, it always tells the worker what it did, as PostToolUse
additionalContext on stdout: noted with the worktree and session, noted without one of them, on
the train already, or not noted, with the train note to run. Workers write no pr-open note of
their own unless it says so, or says nothing (#297): a call that exits non-zero after opening a
PR fires no PostToolUse at all.

Explicit train selectors retain the legacy route. Only the selector-free hook installed by setup
opts in to automatic routing: a unique PR repository match, then the worker's folder as a fallback.
In that mode a push routes by its checkout alone.
"""

import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from train_lib import project as project_lib  # noqa: E402  (stdlib only: the no-match path stays cheap)

_PROJECT = []
_PROJECT_FILE = None
_FOLDER_PROJECT = []  # the project `maestro link` would infer from the worker's folder, once whoami gave it
_TASKS = []  # the worker's open tasks, (id, title), once whoami gave them: which one is a new PR for?
_OPENED = []  # the item, once a project's PR is known to have been opened: a miss is then told to the worker


def auto_route():
    return os.environ.get("TRAIN_HOOK_ROUTE_BY_REPO") == "1" and project_lib.project_file() is None


def remember_legacy_project_file():
    global _PROJECT_FILE
    _PROJECT_FILE = project_lib.project_file()


def projects_directory():
    return os.environ.get("MAESTRO_PROJECT_ROOT") or project_lib.projects_dir()


def project_for_folder(cwd, roots):
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise Skip("the hook payload has no readable working directory")
    name, why = project_lib.project_for(cwd, roots)
    if why:
        raise Skip(why.rsplit(": ", 1)[0])
    return name


def select_project(cwd):
    directory = projects_directory()
    try:
        name = project_for_folder(cwd, project_lib.project_roots(directory))
    except Skip as error:
        raise Skip(f"no project: {error}") from error
    bind_project(directory, name)


def bind_project(directory, name):
    global _PROJECT_FILE
    _PROJECT_FILE = os.path.abspath(os.path.join(directory, name, "project.json"))
    overrides = ("TRAIN_STATE", "TRAIN_LEDGER", "TRAIN_REPO_ROOTS")
    if any(os.environ.get(key) for key in overrides):
        try:
            inherited = project_for_folder(os.getcwd(), project_lib.project_roots(directory))
        except (OSError, Skip):
            inherited = None
        if inherited != name:
            for key in overrides:
                os.environ.pop(key, None)
    os.environ["TRAIN_PROJECT"] = name
    os.environ["TRAIN_PROJECT_FILE"] = _PROJECT_FILE


def project():
    """The bound project. The train CLI reuses the config already read for PR routing."""
    if not _PROJECT:
        if remaining() <= 0:
            raise Skip("out of time before the project could load")
        try:
            selected = project_lib.load(deadline=time.monotonic() + remaining())
            if not (os.environ.get("TRAIN_STATE") or os.environ.get("TRAIN_LEDGER")):
                os.environ["TRAIN_STATE"] = selected.state_path()
            _PROJECT.append(selected)
        except project_lib.ProjectError as error:
            raise Skip(str(error))
    return _PROJECT[0]


def github_repos(current):
    """owner/name, lower case -> the short repo name."""
    return {f"{current.owner}/{name}".lower(): key for key, name in current.repo_names.items()}


def repo_owner():
    return project().owner.lower()

PR_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]+)")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
HEREDOC_START = re.compile(r"(?<!<)<<(?!<)")  # not <<<
HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*(\\?)(['\"]?)([^\s'\"<>;&|()]+)\3")  # <<EOF, <<-'PR-BODY', <<\EOF
UNSAFE_HEAD = re.compile(r"[$`\\\"'*?\[\]{}~\s]")
PUNCTUATION = "();<>|&\n"
# Commands that cannot change the shell's cwd. Before the gh segment, anything
# else (cd, source, ., eval, exec, a function, an unknown) makes the cwd uncertain.
CWD_SAFE_COMMANDS = ("echo", "printf", "sed", "true", ":", "test", "[", "export")
CWD_SAFE_GH = (("pr", "view"), ("pr", "list"), ("pr", "status"), ("pr", "checks"),
               ("issue", "view"), ("issue", "list"), ("repo", "view"), ("auth", "status"))
EXIT_CODE_FIELDS = ("exit_code", "exitCode", "returncode", "returnCode", "return_code")
# git push's flags that take no value, and so leave the positional words (remote, refspec) as they are.
PUSH_FLAGS = ("-u", "--set-upstream", "-f", "--force", "--no-verify", "-q", "--quiet", "-v", "--verbose", "--follow-tags")
# gh pr create's refusal when the branch has an open PR, on stderr: "a pull request for branch "x" into branch "main"
# already exists:" then the PR's URL. Codex's one-string response carries it with no exit code.
ALREADY_EXISTS = re.compile(r"a pull request for branch .* already exists", re.IGNORECASE)

def env_seconds(name, default):
    """A time limit: default, unless the environment sets name to a positive number of seconds. Only tests set them,
    to give the hook room on a loaded machine (#236), or to make one limit short."""
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


DEADLINE_SECONDS = env_seconds("TRAIN_HOOK_DEADLINE_SECONDS", 5.0)  # the whole match path
NOTE_WAIT_SECONDS = env_seconds("TRAIN_HOOK_NOTE_WAIT_SECONDS", 2.0)  # the controller's answer to the note
PR_CHECK_SECONDS = env_seconds("TRAIN_HOOK_PR_CHECK_SECONDS", 1.5)  # GitHub's answer to issue_problem
GIT_TIMEOUT_SECONDS = env_seconds("TRAIN_HOOK_GIT_TIMEOUT_SECONDS", 1.5)
WORKER_NAME_TIMEOUT_SECONDS = 1.5
TASK_ID = re.compile(r"e[1-9][0-9]*\.t[1-9][0-9]*")
TASK_TITLE_CHARS, MAX_TASKS_ASKED = 80, 12

_started = time.monotonic()


class Skip(Exception):
    """Stop without writing; the message goes to the hook log."""


def remaining():
    return DEADLINE_SECONDS - (time.monotonic() - _started)


def log_path():
    if os.environ.get("TRAIN_HOOK_LOG"):
        return os.environ["TRAIN_HOOK_LOG"]
    if _PROJECT_FILE:
        if os.environ.get("TRAIN_STATE"):
            return os.path.join(os.path.expanduser(os.environ["TRAIN_STATE"]), "hook.log")
        if os.environ.get("TRAIN_LEDGER"):
            return os.path.join(os.path.dirname(os.path.expanduser(os.environ["TRAIN_LEDGER"])), "hook.log")
    state = os.path.expanduser("~")
    try:
        path = _PROJECT_FILE
        data = project_lib.read_project_file(path) if path else {}
        if isinstance(data.get("state"), str) and data["state"]:
            state = project_lib.resolve_path(data["state"], path)
        elif isinstance(data.get("export"), str) and data["export"]:
            state = os.path.dirname(project_lib.resolve_path(data["export"], path))
    except project_lib.ProjectError:
        pass
    return os.path.join(state, "hook.log")


def log(message):
    try:
        path = log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(path, "a", encoding="utf-8") as handle:
            for line in str(message).splitlines() or [""]:
                handle.write(f"{stamp} train-hook-pr-create: {line}\n")
    except Exception:  # noqa: BLE001 - the log is best effort
        pass


def load_train():
    project()
    loader = importlib.machinery.SourceFileLoader("train_cli", os.path.join(HERE, "train"))
    spec = importlib.util.spec_from_loader("train_cli", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def repo_roots():
    """short repo name -> main checkout. TRAIN_REPO_ROOTS (a JSON object) replaces the defaults."""
    override = os.environ.get("TRAIN_REPO_ROOTS")
    if override is None:
        return dict(project().config["repo_roots"])
    roots = json.loads(override)
    if not isinstance(roots, dict):
        raise ValueError("TRAIN_REPO_ROOTS must be a JSON object")
    return roots


# --- the command -------------------------------------------------------------

def without_comments(command):
    """The command with each Bash comment taken out up to, not including, its newline (v81 r4 f2): shlex's own comment
    handling took the newline too, so `git push # why` and the next line's gh pr create read as one command. A `#`
    starts one only where a word does, outside quotes and not after a backslash, as in bash."""
    kept, quote, i = [], None, 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = None if c == "'" else quote
        elif c == "\\":
            kept.append(command[i:i + 2])
            i += 2
            continue
        elif quote == '"':
            quote = None if c == '"' else quote
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or command[i - 1] in " \t\r\n" or command[i - 1] in PUNCTUATION):
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            continue
        kept.append(c)
        i += 1
    return "".join(kept)


def segments(command):
    """Split a command at shell operators (newline included) into
    (preceding operator, words) pairs. Raises ValueError when it does not tokenize."""
    lexer = shlex.shlex(without_comments(command.replace("\\\n", " ")), posix=True, punctuation_chars=PUNCTUATION)
    lexer.commenters = ""  # without_comments took them out, newlines kept
    lexer.whitespace = " \t\r"  # a newline separates commands, as in the shell
    lexer.whitespace_split = True
    result, words, before = [], [], None
    for token in lexer:
        if token and set(token) <= set(PUNCTUATION):
            result.append((before, words))
            words, before = [], token
        else:
            words.append(token)
    result.append((before, words))
    return result


def command_words(words):
    """The words after leading VAR=x assignments and a `command`/`env` prefix."""
    i = 0
    while i < len(words) and ASSIGNMENT.fullmatch(words[i]):
        i += 1
    if i < len(words) and words[i] in ("command", "env"):
        i += 1
        while i < len(words) and ASSIGNMENT.fullmatch(words[i]):
            i += 1
    return words[i:]


def find_create(command, *, codex=False):
    """Return ((gh pr create args, cwd certain, has prefix), None), or (None, reason for skipping)."""
    text, complete = read_heredocs(command, literal_only=True)
    if not complete:
        return None, "incomplete or expanding here-document"
    try:
        parts = segments(text)
    except ValueError:
        return None, "could not tokenize command"
    found = [(i, command_words(words)[3:]) for i, (_, words) in enumerate(parts)
             if command_words(words)[:3] == ["gh", "pr", "create"]]
    if not found:
        return None, "no direct gh pr create"
    if len(found) != 1:
        return None, "multiple gh pr create commands"
    index, args = found[0]
    if any(before and "||" in before for before, _ in parts):
        return None, "|| could skip gh pr create or mask its failure"
    tail = parts[index + 1:]
    while tail and not tail[-1][1] and tail[-1][0].replace("\n", "") in ("", ";"):
        tail.pop()  # a trailing newline or `;` with nothing after it
    # A here-document supplies stdin to gh. Its delimiter isn't an argument or a command.
    if tail and heredoc_segment(tail[0]):
        tail.pop(0)
    if any(before.replace("\n", "") != "|" or not words for before, words in tail):
        return None, "unexpected operator after gh pr create"
    # Setup commands may be separated by newlines or && (#1194).
    # A simple file redirect belongs to the preceding command. Never treat its target as a command.
    for i in range(1, index + 1):
        before, words = parts[i]
        if before.strip("\n") in ("", "&&"):
            continue
        if i < index and before in (">", ">>", "<") and len(words) == 1 and parts[i - 1][1]:
            continue
        if i < index and heredoc_segment(parts[i]):
            continue
        return None, "unexpected operator before gh pr create"
    redirects = ("<", ">", ">>", "<<")
    if index or any(op in redirects for op, _ in parts):
        # shlex removes quotes even from a word consisting solely of a separator.
        # Check the original spelling before trusting any such command boundary.
        source = without_comments(text.replace("\\\n", " "))
        marks = [source[i] for i in shell_marks(source, outer_operators=True)]
        for char in "\n&":
            if sum(op.count(char) for op, _ in parts if op) != marks.count(char):
                return None, "ambiguous command separator"
        if sum(op == "<<" for op, _ in parts) != marks.count("<"):
            return None, "ambiguous here-document"
        if "`" in marks or create_args(text, stripped=True) is None:
            return None, "cannot verify a single gh pr create"
    if index and codex and ambiguous_prefix(parts[:index], text):
        return None, "an earlier command could have printed the PR URL"
    cwd_certain = all(cwd_safe(command_words(words)) for op, words in parts[:index] if op not in redirects)
    return (args, cwd_certain, bool(index)), None


def heredoc_segment(part):
    operator, words = part
    return operator == "<<" and len(words) == 1 and bool(words[0])


def cat_body(parts):
    """cat > file <<EOF and cat <<EOF > file have the same stdin and stdout."""
    if len(parts) != 3 or parts[0][1] != ["cat"]:
        return False
    first, second = parts[1:]
    if heredoc_segment(first):
        first, second = second, first
    return first[0] in (">", ">>") and len(first[1]) == 1 and heredoc_segment(second)


def commit_expands(text, index):
    """Mark active substitutions before shlex removes quotes. Only inspect this commit's message."""
    marked = list(text)
    for i in shell_marks(text):
        if text[i] in "$`":
            marked[i] = "\0"  # not a shell argument character
    return "\0" in segments("".join(marked))[index][1][-1]


def redirects_stdout(text, index, last):
    """Only unquoted digits touching > select an fd. shlex drops both quotes and spacing."""
    if not last.isdigit() or last == "1":
        return True
    marked = re.sub(r"(?<!\S)(?=[0-9]+>)", "\0", text)
    return not segments(marked)[index][1][-1].startswith("\0")


def ambiguous_prefix(parts, text):
    """Codex combines all output and gives no exit status. A prior URL could be the only one on failure."""
    for i, (op, words) in enumerate(parts):
        if op in ("<", ">", ">>", "<<"):
            continue
        cmd = command_words(words)
        if not cmd:
            continue
        # A body writer sends its links to the file. An fd redirect like 2>
        # can leave stdout untouched, and /dev/stdout can point back to the tool.
        if cmd[0] in ("printf", "echo", "cat") and i + 1 < len(parts):
            redirect, target = parts[i + 1]
            if (redirect in (">", ">>") and redirects_stdout(text, i, cmd[-1])
                    and not target[0].startswith(("/dev/", "/proc/"))):
                continue
        # Reject identifiable URL sources without requiring a list of every setup tool.
        if any(PR_URL.search(word) for word in cmd):
            return True
        if os.path.basename(cmd[0]) == "gh" and {"pr", "api", "prs", "--include-prs"}.intersection(cmd):
            return True
        if cmd[:2] == ["git", "add"] and not all(re.fullmatch(r"[\w ./@+=-]+", word) for word in cmd[2:]):
            return True
        if cmd[:2] == ["git", "commit"]:
            if (len(cmd) != 4 or cmd[2] not in ("-m", "--message")
                    or not re.fullmatch(r"[^\r\n]+", cmd[3]) or commit_expands(text, i)):
                return True
        if cmd[0] == "echo" and all(re.fullmatch(r"[\w .-]+", word) for word in cmd[1:]):
            continue
        if cmd[0] in ("cat", "printf", "echo"):
            if cat_body(parts[i:i + 3]):
                continue
            return True
    return False


def log_skipped_create(cwd, reason, command=None):
    """Log a candidate without recording its command or body. Push-only calls stay quiet."""
    candidate = r"\bgh\s+(?:(?:(?:-R|--repo)\s+|--repo=)\S+\s+)?pr\s+create\b"
    if command is not None and not re.search(candidate, command.replace("\\\n", " ")):
        return
    if auto_route():
        try:
            select_project(cwd)
        except Skip:
            pass  # No project for this folder: log_path falls back to ~/hook.log.
    else:
        remember_legacy_project_file()
    log(f"skip: gh pr create: {reason}; noted nothing")


def cwd_safe(cmd):
    """True when this simple command cannot change the shell's cwd."""
    if not cmd:
        return True  # empty, or only VAR=x assignments
    if cmd[0] in CWD_SAFE_COMMANDS:
        return True
    if cmd[0] == "git":
        return "-C" not in cmd
    if cmd[0] == "gh":
        return tuple(cmd[1:3]) in CWD_SAFE_GH
    return False


def shell_marks(text, quotes=None, *, outer_operators=False):
    """Positions of active <<, $, backticks, newlines and ampersands. Keep the quote stack across lines, including inside $(...)."""
    if quotes is None:
        quotes = [None]
    i = 0
    while i < len(text):
        c = text[i]
        quote = quotes[-1]
        if quote == "'":
            if c == "'":
                quotes[-1] = None
        elif c == "\\":
            i += 1
        elif c in "$`":
            yield i
            if text.startswith("$(", i):
                quotes.append(None)
                i += 1
        elif quote == '"':
            if c == '"':
                quotes[-1] = None
        elif c in "'\"":
            quotes[-1] = c
        elif c == ")" and len(quotes) > 1:
            quotes.pop()
        elif c in "\n&" or HEREDOC_START.match(text, i):
            # shlex keeps a quoted $(...) inside one word. Its operators belong to
            # the inner command, but read_heredocs still needs its delimiters.
            if not outer_operators or len(quotes) == 1:
                yield i
        i += 1


def read_heredocs(command, *, literal_only=False):
    """(the command without its here-documents' bodies, whether every `<<` parsed and closed). A `<<` misread (in
    quotes, say) drops the lines after it."""
    kept, ends, quotes = [], [], [None]
    for line in command.split("\n"):
        if ends:
            dash, quote, word = ends[0]
            if (line.lstrip("\t") if dash else line) == word:
                ends.pop(0)
            elif literal_only and not quote and ("$(" in line or "`" in line or line.endswith("\\")):
                # Unquoted bodies can run commands or join a line to the apparent delimiter.
                return "\n".join(kept), False
            continue
        kept.append(line)
        if literal_only:
            starts = [i for i in shell_marks(line, quotes) if line[i] == "<"]
        else:
            starts = [m.start() for m in HEREDOC_START.finditer(line)]
        for start in starts:
            match = HEREDOC.match(line, start)
            if match:
                dash, backslash, quote, word = match.groups()
                ends.append((dash, backslash or quote, word))
        if len(ends) != len(starts):
            return "\n".join(kept), False  # a << whose word doesn't parse: what follows may be its body
        if literal_only:
            # shlex treats the dash of <<- 'EOF' as a separate word. Keep it in ends for tab
            # stripping, but give the command parser just << and the delimiter in either spelling.
            for start, (dash, _, _) in zip(starts, ends):
                if dash:
                    line = line[:start + 2] + " " + line[start + 3:]
            kept[-1] = line
    return "\n".join(kept), not ends  # one never closed may have been a misread <<


def without_heredocs(command):
    """The command without its here-documents' bodies, which are data, not commands. A `<<` misread (in quotes,
    say) or never closed drops the lines after it, so a gh pr create there goes unread: never a wrong one."""
    return read_heredocs(command)[0]


def substitution_end(command, start):
    """The index of the `)` that closes a `$(` whose text begins at start, past quoted text and escapes. Raises
    ValueError when none does."""
    depth, quote, i = 1, None, start
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = None if c == "'" else quote
        elif c == "\\":
            i += 1
        elif quote == '"':
            quote = None if c == '"' else quote
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("an unclosed $(")


def quoted_substitutions(command):
    """The command of each `$(...)` inside double quotes, which bash runs but shlex keeps inside one word
    (URL="$(gh pr create ...)"). Never single-quoted or escaped text, nor an arithmetic $((...)). Raises ValueError on
    an unclosed one."""
    found, quote, i = [], None, 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = None if c == "'" else quote
        elif c == "\\":
            i += 1
        elif quote == '"' and command.startswith("$(", i) and not command.startswith("$((", i):
            end = substitution_end(command, i + 2)
            found.append(command[i + 2:end])
            i = end
        elif quote == '"':
            quote = None if c == '"' else quote
        elif c in "'\"":
            quote = c
        i += 1
    return found


def executed_creates(command):
    """The args of each executed `gh [-R REPO] pr create` in command: each command's own, then those inside double-quoted
    $(...) (v81 r3 f2). Raises ValueError when it doesn't tokenize."""
    found = []
    for _, words in segments(command):
        words = command_words(words)
        if words[:1] != ["gh"]:
            continue
        rest = words[1:]
        if rest[:1] in (["-R"], ["--repo"]):
            rest = rest[2:]
        elif rest[:1] and rest[0].startswith("--repo="):
            rest = rest[1:]
        if rest[:2] == ["pr", "create"]:
            found.append(rest[2:])
    for inner in quoted_substitutions(without_comments(command)):
        found.extend(executed_creates(inner))
    return found


def create_args(command, *, stripped=False):
    """The args of the command's one executed `gh pr create`, its here-documents' bodies aside, or None when it runs
    none or more than one, or doesn't tokenize (#979: Claude Code's mark alone isn't proof a PR was opened). A `<<`
    that doesn't parse leaves the lines after it unread for args, so they name no worktree: the whole command then only
    has to run exactly one."""
    text, complete = (command, True) if stripped else read_heredocs(command)
    try:
        found = executed_creates(text)
        if not complete and not found and len(executed_creates(command)) == 1:
            return []
    except ValueError:
        return None
    return found[0] if len(found) == 1 else None


def find_push(command):
    """(directory the push ran in or None for the payload's cwd, whether that is certain) for a command whose last
    simple command is a plain `git push [-C DIR] [flags] [REMOTE [BRANCH]]`, else None. A BRANCH other than HEAD is
    returned in the answer's third place, to compare with the checkout's branch."""
    try:
        parts = segments(without_heredocs(command))
    except ValueError:
        return None
    if any(before and "||" in before for before, _ in parts):
        return None  # the push may have been skipped
    while parts and not parts[-1][1] and parts[-1][0] is not None and parts[-1][0].replace("\n", "") in ("", ";"):
        parts.pop()  # a trailing newline or `;` with nothing after it
    if not parts:
        return None
    words = command_words(parts[-1][1])
    if words[:1] != ["git"]:
        return None
    where, rest = None, words[1:]
    if rest[:1] == ["-C"] and len(rest) > 1:
        where, rest = rest[1], rest[2:]
    if rest[:1] != ["push"]:
        return None
    flags = [word for word in rest[1:] if word.startswith("-")]
    if any(flag not in PUSH_FLAGS and not flag.startswith("--force-with-lease") for flag in flags):
        return None
    positional = [word for word in rest[1:] if not word.startswith("-")]
    if len(positional) > 2:
        return None
    cwd_certain = all(cwd_safe(command_words(earlier)) for _, earlier in parts[:-1])
    return where, cwd_certain, (positional[1] if len(positional) == 2 else None)


def created(tool_response):
    """The URL of the PR Claude Code saw this call create (tool_response.gitOperation.pr), or None."""
    operation = tool_response.get("gitOperation") if isinstance(tool_response, dict) else None
    pr = operation.get("pr") if isinstance(operation, dict) else None
    if isinstance(pr, dict) and pr.get("action") == "created" and isinstance(pr.get("url"), str):
        return pr["url"]
    return None


def head_flag(args):
    """(present, value) for --head/-H; value is None when it has none."""
    present, value = False, None
    for i, arg in enumerate(args):
        if arg.startswith("--head="):
            present, value = True, arg[len("--head="):]
        elif arg in ("--head", "-H"):
            present = True
            value = args[i + 1] if i + 1 < len(args) else None
    return present, value


def resolve_branch(args, cwd_certain, cwd):
    """The PR's head branch in the project's owner's repo, or None when that is not certain."""
    present, value = head_flag(args)
    if present:
        if not value or UNSAFE_HEAD.search(value):
            return None  # unexpanded or unparseable: do not guess
        if ":" in value:
            owner, value = value.split(":", 1)
            if owner.lower() != repo_owner() or not value:
                return None  # a fork's branch is not one of our worktrees
        return value
    if not cwd_certain:
        return None
    return current_branch(cwd)


# --- git ---------------------------------------------------------------------

def git(*args):
    timeout = min(GIT_TIMEOUT_SECONDS, remaining())
    if timeout <= 0:
        raise Skip("deadline passed before a git call")
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
    try:
        result = subprocess.run(["git", *args], capture_output=True, text=True,
                                timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        log(f"git {' '.join(args)} timed out; leaving the worktree out")
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def current_branch(cwd):
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return None
    out = git("-C", cwd, "symbolic-ref", "--quiet", "--short", "HEAD")
    return (out.strip() or None) if out else None


def worktree_for(root, branch):
    """The linked worktree in root's `git worktree list` that has branch checked out.

    The first block is the main checkout. It is skipped: a session whose cwd is
    a main checkout on `main` would otherwise pin that checkout as the PR's
    worktree.
    """
    if not root or not branch or not os.path.isdir(root):
        return None
    out = git("-C", root, "worktree", "list", "--porcelain")
    if out is None:
        return None
    path = None
    blocks = 0
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
            blocks += 1
        elif line == f"branch refs/heads/{branch}" and blocks > 1:
            return path
    return None


# --- the response ------------------------------------------------------------

def response_prs(tool_response):
    """(GitHub owner/repo, PR number) pairs in a successful call's stdout."""
    if isinstance(tool_response, str):
        text = tool_response
    elif isinstance(tool_response, dict):
        if tool_response.get("interrupted") is True:
            return set()
        for field in EXIT_CODE_FIELDS:
            if field in tool_response:
                code = tool_response[field]
                success = code == "0" or (type(code) is int and code == 0)
                if not success:
                    return set()
        text = tool_response.get("stdout")
        if not isinstance(text, str):
            return set()
    else:
        return set()
    return {(f"{owner}/{repo}".lower(), int(number)) for owner, repo, number in PR_URL.findall(text)}


def known_prs(urls, current):
    known = github_repos(current)
    return {(remote, number): known[remote] for remote, number in urls if remote in known}


def ambiguous_prs(prs, unique_project=None):
    labels = sorted(((unique_project or {}).get((remote, number), remote), number) for remote, number in prs)
    seen = ", ".join(f"{repo}#{number}" for repo, number in labels)
    scope = " of the project's" if unique_project is not None else " known"
    log(f"skip: one call printed {len(prs)} PRs ({seen}); noted none")
    say(f"{HEADER} noted nothing: this call printed {len(prs)}{scope} PRs ({seen}), and it notes only "
        "a call's one PR. Note each PR this call opened yourself: train note --item ITEM --state pr-open "
        "--session NAME --worktree PATH")


def route_pr(urls, cwd):
    """Return the single known PR and bind its controller, or leave the train untouched."""
    if not auto_route():
        remember_legacy_project_file()
        prs = known_prs(urls, project())
        if len(prs) > 1:
            ambiguous_prs(prs, prs)
        if len(prs) == 1:
            (_, number), repo = next(iter(prs.items()))
            return repo, number
        return None

    directory = projects_directory()
    roots = project_lib.project_roots(directory)
    matches, errors = {}, {}
    # Discovery gets at most a third of the hook budget. Each candidate gets a share so one can't starve the rest.
    discovery_end = time.monotonic() + max(0, remaining()) / 3
    for index, name in enumerate(roots):
        path = os.path.join(directory, name, "project.json")
        now = time.monotonic()
        deadline = now + max(0, discovery_end - now) / (len(roots) - index)
        try:
            found = known_prs(urls, project_lib.load_file(path, name, deadline=deadline))
        except project_lib.ProjectError as error:
            errors[name] = error
            continue
        if found:
            matches[name] = found

    prs = set().union(*matches.values())
    if len(prs) > 1:
        unique_project = next(iter(matches.values())) if len(matches) == 1 else None
        ambiguous_prs(prs, unique_project)
        return None

    try:
        # A failed config could hide another match. In that case only the folder can break the tie.
        name = next(iter(matches)) if len(matches) == 1 and not errors else project_for_folder(cwd, roots)
        if name not in matches:
            raise Skip(str(errors[name]) if name in errors else f"no PR repository matched project {name!r}")
    except Skip as error:
        links = ", ".join(f"https://github.com/{remote}/pull/{number}" for remote, number in sorted(urls))
        log(f"skip: no project for {links}: {error}")
        say(f"{HEADER} didn't record {links}: the PR URL and the worker's folder didn't identify a project "
            f"that could record it ({error}). Check which project owns the PR before noting it by hand.")
        return None
    bind_project(directory, name)
    (_, number), repo = next(iter(matches[name].items()))
    return repo, number


def codex_payload(payload):
    """Whether this is Codex's PostToolUse payload: it carries the turn's id, and its tool_response is one string."""
    return isinstance(payload.get("turn_id"), str) and isinstance(payload.get("tool_response"), str)


def codex_thread_name(thread_id):
    """A Codex worker's name: its thread's last name in session_index.jsonl, under CODEX_HOME (as Codex reads it, and
    as the hook inherits it), else ~/.codex. None when it has none yet."""
    if not isinstance(thread_id, str) or not thread_id:
        return None
    path = os.path.join(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"), "session_index.jsonl")
    name = None
    try:
        with open(path, "rb") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict) and row.get("id") == thread_id and isinstance(row.get("thread_name"), str):
                    name = row["thread_name"].strip() or name
    except OSError:
        return None
    return name


def session_name(session_id):
    """The worker's name, from Claude Code's session files (~/.claude/sessions/<pid>.json) whose sessionId is
    session_id, or None when none has one or they disagree."""
    if not isinstance(session_id, str) or not session_id:
        return None
    folder = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "sessions")
    names = set()
    try:
        files = [name for name in os.listdir(folder) if name.endswith(".json")]
    except OSError:
        return None
    for name in files:
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("sessionId") == session_id:
            names.add(data.get("name") if isinstance(data.get("name"), str) else "")
    if len(names) != 1:
        return None
    return names.pop() or None


def effective_worker_name(agent, session_id):
    """Ask the same identity reader as the worker, with the hook payload's agent and id."""
    native = {"claude": session_name, "codex": codex_thread_name, "gemini": agy_title}[agent]
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", session_id):
        return None
    timeout = min(WORKER_NAME_TIMEOUT_SECONDS, remaining() / 2)
    if timeout > 0 and (os.environ.get("REX_BLOCK") or os.environ.get("TMUX_PANE")):
        current = project()
        if os.path.isfile(current.maestro_bin):
            variables = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID", "gemini": "ANTIGRAVITY_CONVERSATION_ID"}
            env = {key: value for key, value in os.environ.items() if key not in variables.values()}
            env.update(MAESTRO_PROJECT=current.name, **{variables[agent]: session_id})
            try:
                result = subprocess.run([current.maestro_bin, "whoami", "--json"], env=env, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
                reply = json.loads(result.stdout) if result.returncode == 0 else None
                if isinstance(reply, dict) and reply.get("agent") == agent and isinstance(reply.get("name"), str):
                    name = reply["name"].strip()
                    if name:
                        _TASKS[:] = whoami_tasks(reply)
                        _FOLDER_PROJECT[:] = [reply.get("folder_project")]
                        return name
            except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
                pass
    return native(session_id)


def whoami_tasks(reply):
    """[(id, title)] from whoami's reply. The id goes into a command, so one of another shape is left out."""
    tasks = reply.get("tasks")
    return [(task["id"], " ".join(str(task.get("title") or "").split())[:TASK_TITLE_CHARS])
            for task in (tasks if isinstance(tasks, list) else [])
            if isinstance(task, dict) and isinstance(task.get("id"), str) and TASK_ID.fullmatch(task["id"])]


def task_question(item):
    """The one question about a new PR (#1545): which task it's for, and whether that task has more PRs to come. Empty
    when no task is known. Unanswered, Maestro's watch links only a sole match."""
    if not _TASKS:
        return ""
    target = _TASKS[0][0] if len(_TASKS) == 1 else "eN.tM"
    listed = "; ".join(f"{task} ({title})" for task, title in _TASKS[:MAX_TASKS_ASKED])
    more = f"; and {len(_TASKS) - MAX_TASKS_ASKED} more" if len(_TASKS) > MAX_TASKS_ASKED else ""
    current = project()  # the one whoami read the tasks from
    command = f"{shlex.quote(current.maestro_bin)} link {target} {item}"
    # Named only when the worker's shell or folder doesn't: setup's allow rule doesn't match past a leading assignment.
    if (os.environ.get("MAESTRO_PROJECT") or (_FOLDER_PROJECT or [None])[0]) != current.name:
        command = f"MAESTRO_PROJECT={shlex.quote(current.name)} {command}"
    return (f" Which of your open tasks is this PR for: {listed}{more}? If it's for none of them, run nothing. Otherwise "
            f"run {command} with --no-close if that task has more PRs to "
            "come, or --closes if this is its last.")


# --- agy (agy-plan.md PR 7, Option A: the owner's call) ----------------------------------------------------------------
#
# agy runs this as a PostToolUse hook on run_command. Its payload names the command (toolCall.args.CommandLine), the step
# (stepIdx), the transcript and the worker's folder (cwd), but no output and no exit code, and agy writes the step's
# result to the transcript only once the hook has returned (seen live on agy 1.5.17: a hook that waited 8 s for it never
# saw it). So for a gh pr create the hook leaves a pending mark, starts a detached child and returns. The child waits
# for the result, notes the PR as for the others, and leaves what it would have told the worker as a line, which
# Maestro's own agy hook (gemini-hook, train_line) hands the worker at its next model call: agy's PostToolUse can't hand
# the model anything. Each run leaves a distinct result file. A git push
# needs no output, so it's told to the controller here, as for the others.

AGY_RESULT_WAIT_SECONDS = env_seconds("TRAIN_HOOK_AGY_RESULT_SECONDS", 30.0)  # live: the row lands 0.25 s after the hook
AGY_LINE_KEEP_SECONDS = 600  # a line no hook took: a session Maestro doesn't control is told nothing
AGY_ID = re.compile(r"[A-Za-z0-9-]{1,128}")
# The step's GENERIC row, and a background task's closing message, end the same way (seen live on agy 1.5.17).
AGY_RESULT = re.compile(r"Command exited with code (-?[0-9]+)\.\n\nCommand output:\n(.*)", re.S)
AGY_BACKGROUND = re.compile(r"Tool is running as a background task with task id: ([A-Za-z0-9-]{1,128}/task-[0-9]{1,9})")
AGY_LOG_TAIL = re.compile(r"\n\nLog: file://\S*\n</SYSTEM_MESSAGE>\s*$")
_LINES = None  # in an agy child, the lines for the worker, which say() collects instead of printing


def agy_payload(payload):
    """Whether this is agy's PostToolUse payload: its hookEventName and its toolCall, which neither Claude's nor Codex's
    has."""
    return payload.get("hookEventName") == "PostToolUse" and isinstance(payload.get("toolCall"), dict)


def agy_home():
    """agy's own folder: AGY_HOME, else ~/.gemini/antigravity-cli, as Maestro's agy adapter finds it."""
    return os.environ.get("AGY_HOME") or os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli")


def agy_lines_dir():
    """Where an agy child leaves its line, and gemini-hook looks: maestro-train-lines in agy's own folder. Both hooks run
    outside agy's sandbox, and a worker inside it can't reach agy's folder (agy-plan.md PR 3), so it can't leave a line
    there for another worker's model to read."""
    return os.path.join(agy_home(), "maestro-train-lines")


def run_agy(payload):
    call = payload["toolCall"]
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    command = args.get("CommandLine")
    if call.get("name") != "run_command" or not isinstance(command, str):
        return
    create, reason = find_create(command)
    if create is None:
        if "push" in command and not payload.get("error"):
            note_push(payload, command)
        log_skipped_create(payload.get("cwd"), reason, command)
        return
    conversation, step, path = payload.get("conversationId"), payload.get("stepIdx"), payload.get("transcriptPath")
    if not (isinstance(conversation, str) and AGY_ID.fullmatch(conversation) and type(step) is int and step >= 0
            and isinstance(path, str)):
        log("skip: agy's payload names no conversation, step or transcript; noted nothing")
        return
    tag = f"{conversation}.{step}.{os.urandom(4).hex()}"
    pending = agy_mark(tag)
    if detach(pending):
        return
    global _LINES, _started
    _LINES = []
    try:
        response = agy_result(path, step)
        _started = time.monotonic()  # the deadline counts from the result, not from the wait for it
        if response is None:
            raise Skip(f"agy's result for step {step} of {conversation} didn't land in {AGY_RESULT_WAIT_SECONDS:g} s, or "
                       "doesn't read")
        note_create(create, None, response, payload.get("cwd"), lambda: effective_worker_name("gemini", conversation))
    except Skip as skip:
        log(f"skip: {skip}")
        tell_worker(str(skip))
    except Exception as error:  # noqa: BLE001 - as main: logged, and told when the PR is known
        log(f"error: {type(error).__name__}: {error}")
        tell_worker(f"{type(error).__name__}: {error}")
    finally:
        agy_hand_off(tag, pending)


def _drop_pending(pending):
    if pending:
        try:
            os.unlink(pending)
        except OSError:
            pass


def detach(pending=None):
    """True in the hook, which then returns at once; False in a child that outlives it, in a session of its own, with
    stdin, stdout and stderr on /dev/null: agy waits for the hook's output to end, so it never waits on the child. Only
    tests set TRAIN_HOOK_AGY_INLINE, to run the child's work in the hook itself."""
    if os.environ.get("TRAIN_HOOK_AGY_INLINE"):
        return False
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        first = os.fork()
    except BaseException:
        _drop_pending(pending)
        raise
    if first:
        os.waitpid(first, 0)
        return True
    try:
        os.setsid()
        if os.fork():
            os._exit(0)
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        if null > 2:
            os.close(null)
    except BaseException:  # noqa: B036 - a child that can't detach does nothing
        _drop_pending(pending)
        os._exit(0)
    return False


def agy_result(path, step):
    """{"exit_code", "stdout"} for the step's command, once agy writes it: the step's GENERIC row, or, for a command agy
    moved to the background (its row RUNNING, naming the task), the message the task sends when it ends. None when
    neither lands in AGY_RESULT_WAIT_SECONDS, or what lands doesn't read."""
    offset, task, deadline = 0, None, time.monotonic() + AGY_RESULT_WAIT_SECONDS
    while True:
        try:
            with open(path, "rb") as handle:
                handle.seek(offset)
                chunk = handle.read()
        except OSError:
            chunk = b""
        end = chunk.rfind(b"\n") + 1  # whole rows only: one agy is still writing waits for the next read
        offset += end
        for line in chunk[:end].split(b"\n"):
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            content = row.get("content") if isinstance(row, dict) else None
            if not isinstance(content, str):
                continue
            if task is None and row.get("step_index") == step:
                running = AGY_BACKGROUND.search(content) if row.get("status") == "RUNNING" else None
                if running is None:
                    return agy_response(content)
                task = running.group(1)
            elif task is not None and row.get("type") == "SYSTEM_MESSAGE" and f"sender={task} " in content:
                head = f'Task id "{task}" finished with result:\n'
                if head in content:
                    return agy_response(AGY_LOG_TAIL.sub("", content.split(head, 1)[1]))
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.2)


def agy_response(text):
    found = AGY_RESULT.search(text)
    return {"exit_code": int(found.group(1)), "stdout": found.group(2)} if found else None


def agy_title(conversation):
    """An agy worker's name: its conversation's title in agy's database (under AGY_HOME, else ~/.gemini/antigravity-cli),
    used when Maestro can't supply a name. None when it has none yet, or the database can't be read."""
    path = os.path.join(agy_home(), "conversation_summaries.db")
    if not os.path.isfile(path):
        return None
    import sqlite3  # here: only a PR's child reads a name
    try:
        connection = sqlite3.connect("file:" + path.replace("?", "%3f").replace("#", "%23") + "?mode=ro", uri=True,
                                     timeout=2)
        try:
            row = connection.execute("SELECT title FROM conversation_summaries WHERE conversation_id = ?",
                                     (conversation,)).fetchone()
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError):
        return None
    return row[0].strip() if row and isinstance(row[0], str) and row[0].strip() else None


def agy_mark(tag):
    """The pending mark, made before the child starts so gemini-hook waits for its line: <tag>.pending, the tag being
    <conversation>.<step>.<this run's own>. None when it can't be made: the line then may come a model call late, and the
    log says why."""
    folder = agy_lines_dir()
    path = os.path.join(folder, f"{tag}.pending")
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600))
    except OSError as error:
        log(f"agy: no pending mark {tag} ({error})")
        return None
    return path


def agy_hand_off(tag, pending):
    """The child's lines as one line file, <tag>.line, written whole by rename, then its pending mark taken away; and any
    line or mark older than AGY_LINE_KEEP_SECONDS swept."""
    folder = agy_lines_dir()
    try:
        if _LINES:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            temporary = os.path.join(folder, f".{tag}.tmp")
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n\n".join(_LINES))
            os.replace(temporary, os.path.join(folder, f"{tag}.line"))
    except OSError as error:
        log(f"agy: the line {tag} wasn't left ({error})")
    finally:
        if pending:
            try:
                os.unlink(pending)
            except OSError:
                pass
    try:
        with os.scandir(folder) as entries:
            old = [entry.path for entry in entries if entry.name.endswith((".line", ".pending"))
                   and time.time() - entry.stat(follow_symlinks=False).st_mtime > AGY_LINE_KEEP_SECONDS]
    except OSError:
        return
    for name in old:
        try:
            os.unlink(name)
        except OSError:
            pass


def run(payload):
    if agy_payload(payload):
        run_agy(payload)
        return
    if payload.get("tool_name") not in (None, "Bash"):
        return
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str):
        return
    create, reason = find_create(command, codex=codex_payload(payload))
    marked = created(payload.get("tool_response"))
    if create is None:
        if marked is None:
            if "push" in command:
                note_push(payload, command)
            log_skipped_create(payload.get("cwd"), reason, command)
            return
        args = create_args(command)
        if args is None:
            log("skip: Claude Code marked this call as opening a PR, but its command runs no single gh pr create; "
                "noted nothing")
            return
        create = (args, False, False)  # any shape: the cwd is uncertain, so only --head names the branch
    if codex_payload(payload) and ALREADY_EXISTS.search(payload["tool_response"]):
        log("skip: Codex's response says the branch's PR already exists, and it gives no exit code; noted nothing")
        return
    agent = "codex" if codex_payload(payload) else "claude"
    note_create(create, marked, payload.get("tool_response"), payload.get("cwd"),
                lambda: effective_worker_name(agent, payload.get("session_id")))


def check_pr(train, item):
    """train.issue_problem within the time the note itself doesn't need: with none to spare, GitHub isn't asked."""
    spare = min(PR_CHECK_SECONDS, remaining() - NOTE_WAIT_SECONDS)
    if spare <= 0:
        return None, "no time left to ask GitHub"
    return train.issue_problem(item, timeout=spare)


def note_create(create, marked, tool_response, cwd, session_of):
    """Note the one project PR a `gh pr create` printed pr-open, and tell the worker what was done. create is find_create's
    answer, marked Claude Code's URL for it or None, cwd the session's folder, and session_of gives its name."""
    urls = response_prs(tool_response)
    confirmed = urls if marked is None else response_prs(marked) & urls
    if not confirmed:
        log_skipped_create(cwd, "no confirmed PR URL in the response")
        return  # Claude's mark must agree with stdout for calls whose command shape isn't conclusive.
    args, cwd_certain, has_prefix = create
    if has_prefix and marked is None:
        # A URL earlier in the output could belong to setup, especially with no exit code on Codex.
        output = tool_response if isinstance(tool_response, str) else tool_response["stdout"]
        last = output.strip().split("\n")[-1]
        if not PR_URL.fullmatch(last):
            log_skipped_create(cwd, "combined output did not end with a PR URL")
            return
        if len(confirmed) != 1:
            log_skipped_create(cwd, "combined output contained multiple PR URLs")
            return
    pr = route_pr(confirmed, cwd)
    if pr is None:
        return
    repo, number = pr
    _OPENED.append(f"{repo}#{number}")

    train = load_train()
    item = train.validate_item(f"{repo}#{number}")
    root = repo_roots().get(repo)
    # A foreign checkout can have a branch with the same name as the PR's head.
    common = project_lib.git_common_dir(root) if root and cwd_certain and isinstance(cwd, str) else None
    from_repo = common is not None and os.path.isabs(cwd) and common == project_lib.git_common_dir(cwd)
    branch = resolve_branch(args, from_repo, cwd)
    worktree = worktree_for(root, branch)
    # Built here, not with train.build_event, which fills a missing worktree
    # from this process's own cwd.
    event = {"ts": train.now_utc(), "kind": "item", "item": item}
    if worktree:
        event["worktree"] = train.normalize_path(worktree)
    session = session_of()
    if session:
        event["session"] = session
    event.update(state="pr-open", note="opened (hook)", by="worker")
    sock = train.controller_socket()  # the switch: the controller writes; this never does
    if sock is None:
        raise Skip(f"{item}: no release train controller (its switch is off), and its store is the train's only "
                   "record; nothing was recorded")
    problem, unread = check_pr(train, item)
    if problem:  # #855, as train note refuses it: never told to note it by hand
        log(f"skip: {problem}")
        say(f"{HEADER} wrote nothing: {problem}.")
        return
    if unread:
        log(f"couldn't check that {item} is a pull request: {unread}")
    if not note_through_controller(train, sock, event):
        say(f"{HEADER} wrote nothing: {item} is on the train already. Write no pr-open note for it."
            + task_question(item))
        return
    log(f"noted {item} pr-open worktree={worktree or '-'} branch={branch or '-'} session={session or '-'}")
    missing = [what for what, have in (("worktree", worktree), ("session", session)) if not have]
    if missing:
        say(f"{HEADER} noted {item} pr-open without its {' or '.join(missing)}. Add "
            f"{'them' if len(missing) > 1 else 'it'}: train note --item {item} --state pr-open --session NAME "
            "--worktree PATH" + (f".{task_question(item)}" if _TASKS else ""))
    else:
        say(f"{HEADER} noted {item} pr-open with worktree {event['worktree']} and session {session}. "
            "Write no pr-open note for it." + task_question(item))


def note_push(payload, command):
    """Tell the controller the head of the checkout a plain `git push` ran in (#371). Silent: a push is no PR to tell
    the worker about, and a miss costs only the controller's next timed read."""
    found = find_push(command)
    if found is None:
        return
    where, cwd_certain, branch = found
    cwd = payload.get("cwd")
    if where is not None and os.path.isabs(where):
        cwd = where
    elif not cwd_certain:
        return  # an earlier command may have moved the shell, and a relative -C starts from where it is
    elif where is not None:
        cwd = os.path.join(cwd, where) if isinstance(cwd, str) else None
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return
    if branch is not None and branch != "HEAD" and branch != current_branch(cwd):
        return  # it pushed something other than the checkout's head
    top, head = git("-C", cwd, "rev-parse", "--show-toplevel"), git("-C", cwd, "rev-parse", "HEAD")
    if not top or not head:
        return
    if auto_route():
        select_project(cwd)
    else:
        remember_legacy_project_file()
    train = load_train()
    sock = train.controller_socket()
    if sock is None:
        return
    try:
        reply = train.call(sock, {"op": "pushed", "fields": {"worktree": train.normalize_path(top.strip()),
                                                             "head": head.strip()}},
                           timeout=min(NOTE_WAIT_SECONDS, remaining()))
    except (train.ControllerUnreachable, train.OutcomeUnknown) as error:
        log(f"push: {error}")
        return
    log(f"push {head.strip()[:12]} in {top.strip()}: " + (f"noted {reply.get('item')}" if reply.get("written")
                                                       else str(reply.get("why") or reply.get("error"))))


def note_through_controller(train, sock, event):
    """Ask the controller to write the note if the ledger has never seen the item, checked
    and written in one transaction there. Returns True when it wrote. An unreachable
    controller is a Skip: the hook never writes the ledger itself while the switch is on."""
    fields = {name: event[name] for name in ("item", "state", "session", "worktree", "note", "by") if name in event}
    try:
        # absorb_building_only (#979): a worker's hold (a blocked branch entry at the worktree) stays; a controller on
        # older code ignores it and absorbs as before.
        reply = train.call(sock, {"op": "note", "fields": fields, "if_absent": True, "absorb_building_only": True},
                           timeout=min(NOTE_WAIT_SECONDS, remaining()))
    except train.ControllerUnreachable as error:
        raise Skip(f"{event['item']}: {error}")
    except train.OutcomeUnknown as error:
        # Likely recorded, with the note committed and the answer late. A worker's own note
        # or the next gh pr create's hook settles it: if_absent never writes the item twice.
        raise Skip(f"{event['item']}: {error}")
    if not reply["ok"]:
        raise Skip(f"the controller refused {event['item']}: {reply.get('error')}")
    if not reply.get("written") and reply.get("why", "").endswith("wrote nothing"):
        raise Skip(reply["why"])
    return bool(reply.get("written"))


HEADER = "The release train's gh pr create hook"


def say(message):
    """Tell the worker, in their context (PostToolUse additionalContext). An agy child keeps it for its line instead."""
    if _LINES is not None:
        _LINES.append(message)
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": message}}))


def tell_worker(why):
    """Tell the worker, in their context, that their new PR isn't on the train."""
    if not _OPENED:
        return  # No project item was identified.
    item = _OPENED[0]
    say(f"{HEADER} didn't note {item} pr-open: {why}. "
        f"Note it yourself: train note --item {item} --state pr-open --session NAME --worktree PATH"
        + (f". Once it's noted: {task_question(item).strip()}" if _TASKS else ""))


def main():
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError("payload is not a JSON object")
        run(payload)
        if agy_payload(payload) and _LINES is None:
            print("{}")  # agy reads a PostToolUse hook's {} as nothing to add
    except Skip as skip:
        log(f"skip: {skip}")
        tell_worker(str(skip))
    except BaseException as error:  # noqa: BLE001 - never fail the tool call
        log(f"error: {type(error).__name__}: {error}")
        tell_worker(f"{type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
