"""The owner key: a secret in a file that only the Maestro page and the controllers read, which
the owner socket (owner_socket.py) asks every request for.

It is accident-proofing, not protection from a deliberate local attacker. It keeps a worker that
reads this repo, or one that guesses at the train's sockets, from sending an owner action
(Approve, Deploy now, Override, Request deploy, write approve or reject) by mistake: no train
command and no worker skill reads the file, and it isn't in the repo. A process running as this
user can read the file, as it can read everything else this user owns.

One key a machine, in ~/.maestro/owner.key, mode 0600, made by the first controller that starts."""

import hmac
import os
import secrets
import stat

KEY_FILE = "owner.key"
KEY_BYTES = 32
KEY_LENGTH = KEY_BYTES * 2  # hex digits


class OwnerKeyError(Exception):
    """The key can't be used. The owner socket refuses everything while this is so."""


def key_path():
    return os.path.join(os.path.expanduser("~"), ".maestro", KEY_FILE)


def read_key():
    """The key, or OwnerKeyError naming why not: missing, not 0600, or not a key. Read afresh
    each time, so a replaced file takes effect without a restart."""
    path = key_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise OwnerKeyError(f"the owner key {path} can't be read ({error.strerror or error})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise OwnerKeyError(f"the owner key {path} must be a plain file only its owner can use (mode 0600)")
        text = os.read(fd, KEY_LENGTH + 8).decode("ascii", errors="replace").strip()
    finally:
        os.close(fd)
    if len(text) != KEY_LENGTH or any(char not in "0123456789abcdef" for char in text):
        raise OwnerKeyError(f"the owner key {path} isn't a key this code made ({KEY_LENGTH} hex digits)")
    return text


def ensure_key():
    """The key, made first when there is none. Made whole under a temporary name and linked into
    place, so a reader never sees a part of it and two controllers starting at once end up with
    one key. A key that exists but is unusable is an error, never replaced."""
    path = key_path()
    if not os.path.lexists(path):
        temporary = f"{path}.{os.getpid()}.{secrets.token_hex(4)}"
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(secrets.token_hex(KEY_BYTES) + "\n")
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass  # another controller made it first
        except OSError as error:
            raise OwnerKeyError(f"the owner key {path} can't be made ({error.strerror or error})") from None
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return read_key()


def key_matches(sent):
    """True when sent is the key. False for anything else, and when the key can't be read: it
    fails closed."""
    if not isinstance(sent, str):
        return False
    try:
        return hmac.compare_digest(sent.encode("utf-8"), read_key().encode("ascii"))
    except OwnerKeyError:
        return False
