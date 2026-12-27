"""The controller's systemd user unit: `train controller install-agent --scheduler systemd [--print]`.

The Linux twin of launchd.py (windows-plan.md section 5), for WSL2 and any Linux with a systemd user manager. One
unit per project, UNIT_PREFIX + the project's name + ".service", with launchd.py's program, arguments, environment and
log, and launchd's behaviour spelled the systemd way:

- Restart=always with RestartSec=THROTTLE_SECONDS, and StartLimitIntervalSec=0 so systemd never gives up: launchd's
  KeepAlive and ThrottleInterval. WantedBy=default.target starts it with the owner's user manager: RunAtLoad.
- TimeoutStopSec=exit_timeout(): how long systemd waits after SIGTERM before SIGKILL, launchd's ExitTimeOut, sized
  from the controller's own stop bounds.
- KillMode=process: a stop signals the controller alone. A deploy it started (double fork, setsid) runs on in the
  unit's cgroup, as it outlives a launchd restart; the default, control-group, would kill it mid-deploy.
- ExecStopPost records the service result and main process exit status, including fatal signals.
- StandardOutput and StandardError append to the controller's log, as launchd's StandardOutPath does.

Every value goes through unit_quote, so a path with a space, quote, % or $ reaches the program as it is, and a value
with a control character is refused rather than written: a new line would end the setting and start another.

install-agent writes $XDG_CONFIG_HOME/systemd/user/<unit> (default ~/.config/systemd/user) and prints the systemctl
commands; it never runs systemctl. --print writes nothing and prints the unit. A user unit runs only while the owner's
user manager does: `loginctl enable-linger` keeps it running without a login, and under WSL2 systemd needs
`systemd=true` in /etc/wsl.conf, which the printed steps say.
"""

import os
import sys

from .common import PROJECT, TRAIN_SCRIPT
from .launchd import THROTTLE_SECONDS, agent_environment, controller_arguments, exit_timeout, log_path
from .units import UNIT_PREFIX, UnitRefused, unit_quote


def unit_name():
    return f"{UNIT_PREFIX}{PROJECT.name}.service"


def unit_dir(home=None):
    config = os.environ.get("XDG_CONFIG_HOME")
    if not (config and os.path.isabs(config)):
        config = os.path.join(home or os.path.expanduser("~"), ".config")
    return os.path.join(config, "systemd", "user")


def unit_path(home=None):
    return os.path.join(unit_dir(home), unit_name())


def render_unit(description, argv, env, log, stop_seconds=None):
    """The unit's text: a service that runs argv from / with env, restarted always, logging to log."""
    lines = ["[Unit]", f"Description={description}", "StartLimitIntervalSec=0", "", "[Service]", "Type=simple",
             "ExecStart=" + " ".join(unit_quote(part) for part in argv), "WorkingDirectory=/"]
    lines += [f"Environment={unit_quote(f'{key}={value}', expand_dollar=False)}" for key, value in env.items()]
    stop_log = (r"""printf 'train controller: systemd result=%s code=%s status=%s\n' """
                '"${SERVICE_RESULT:-unknown}" "${EXIT_CODE:-unknown}" "${EXIT_STATUS:-unknown}"')
    lines += ["ExecStopPost=/bin/sh -c " + unit_quote(stop_log),
              "Restart=always", f"RestartSec={THROTTLE_SECONDS}", "KillMode=process"]
    if stop_seconds is not None:
        lines.append(f"TimeoutStopSec={stop_seconds}")
    if "\n" in log or any(ord(char) < 32 for char in log) or " " in log:
        raise UnitRefused(f"the log path {log!r} holds a space or control character, which StandardOutput can't name")
    lines += [f"StandardOutput=append:{log.replace('%', '%%')}", f"StandardError=append:{log.replace('%', '%%')}", "",
              "[Install]", "WantedBy=default.target", ""]
    return "\n".join(lines)


def controller_unit(args, rex_dir):
    return render_unit(f"Maestro release controller for {PROJECT.name}",
                       [sys.executable, TRAIN_SCRIPT, *controller_arguments(args)], agent_environment(rex_dir),
                       log_path(), exit_timeout())


def install_unit(args, rex_dir):
    try:
        text = controller_unit(args, rex_dir)
    except UnitRefused as refusal:
        print(f"train controller install-agent: {refusal}. Nothing was written.", file=sys.stderr)
        return 2
    if args.print:
        sys.stdout.write(text)
        return 0
    path = unit_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.makedirs(os.path.dirname(log_path()), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(temp, 0o644)
    os.replace(temp, path)
    name = unit_name()
    print(f"wrote {path}\n"
          f"load it (cutover only, with nothing else serving on its port):\n"
          f"  systemctl --user daemon-reload\n"
          f"  systemctl --user enable --now {name}\n"
          f"  systemctl --user restart {name}    # restart on new code\n"
          f"  systemctl --user stop {name}       # stop it (train halt replay and clear need that)\n"
          f"keep it running without a login: loginctl enable-linger $USER. Under WSL2, systemd needs systemd=true in "
          f"/etc/wsl.conf's [boot] section.")
    return 0
