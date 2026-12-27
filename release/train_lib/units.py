"""Pure systemd unit quoting helpers shared by release/train_lib/systemd.py, Maestro CLI, and maestro-ui-restart.

Layer 1 shared module: stdlib only, zero import-time side effects, never imports train_lib.common.
"""

UNIT_PREFIX = "maestro-train-"


class UnitRefused(ValueError):
    """A value holds a character a systemd unit file can't safely carry."""


def unit_quote(value, expand_dollar=True):
    """value as one double-quoted word systemd reads back exactly: \\ and " escaped, % doubled (a specifier), and in
    ExecStart $ doubled (a variable). Raises UnitRefused (a ValueError) for a control character, which no escape keeps
    in one line."""
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise UnitRefused(f"{value!r} holds a control character, which a unit file can't carry")
    quoted = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if expand_dollar:
        quoted = quoted.replace("$", "$$")
    return f'"{quoted}"'
