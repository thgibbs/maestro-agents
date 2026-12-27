"""The package's refusals, in a leaf module: project, hook and common all raise them, and
project loads the hook while common is still importing.

UsageError is invalid input or a step that can't be taken now, reported with exit status 2.
HookRefused is a reply from the project's hook that the controller won't act on (late, too
big, not JSON, the wrong contract version, or not what the schema says): a UsageError, so
every caller that already refuses a step on bad input refuses it the same way, never guessing.
"""


class UsageError(Exception):
    """Invalid input; reported with exit status 2."""


class HookRefused(UsageError):
    """The project's hook gave no reply the controller can use. command is the hook command."""

    def __init__(self, command, why):
        super().__init__(f"the project's hook refused at {command}: {why}")
        self.command = command
        self.why = why


class ReleaseRefused(UsageError):
    """A repo's release command gave no answer that can be used. command is the one it was asked."""

    def __init__(self, command, why):
        super().__init__(f"the release command's answer to {command} can't be used: {why}")
        self.command = command
        self.why = why


class BadAnswer(ReleaseRefused):
    """The release command answered, and its answer breaks the contract."""


class ControllerUnreachable(Exception):
    """The switch is on and the controller can't be asked. Nothing was recorded."""


class ControllerHalted(ControllerUnreachable):
    """The controller answered, and it is halted: never treat its refusal as 'no events'."""

    def __init__(self, message, halted=None):
        super().__init__(message)
        self.halted = halted


class OutcomeUnknown(Exception):
    """The request was sent whole and no answer came: the controller may have recorded it."""
