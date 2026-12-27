"""Photos and files the owner attaches in the chat box (#219, #1387): stored by the page server, named in the pasted
message so Claude Code attaches or reads them on Maestro's turn.

The store is chat-photos/ beside the outbox (maestro_lib.state_dir), mode 700, its files 600: images named
<sha256>.<jpg|png> of their converted bytes, other files named <sha256>-<safe_name> of their raw bytes. It's this
server's alone: bin/maestro never reads it, and `maestro attach`'s store and queue rows are a different thing. A file is
pruned 7 days after its last upload, by mtime, on each upload and when the server starts, and the store enforces a total
byte budget (MAX_STORE_BYTES).

An upload's first bytes decide whether it is an image (JPEG, PNG, HEIC/HEIF, WebP, GIF) or a raw file; empty uploads and
uploads over MAX_UPLOAD_BYTES are refused. Images are converted with /usr/bin/sips on macOS, or with ImageMagick's
/usr/bin/magick where there's no sips (Linux, under WSL2 among others), and nothing else. ImageMagick is told the
input's coder from the sniffed type, so it never picks a coder from the bytes itself. The longest side is shrunk to
MAX_SIDE when it's larger, never enlarged. A stored photo is at most MAX_STORED_BYTES, or Claude Code drops its mention
unseen (#229): a PNG that fits stays PNG, so a screenshot's text stays sharp, and anything else becomes a JPEG, its
quality and then its side stepped down until it fits. sips keeps an EXIF orientation tag without turning the pixels
(seen on macOS, also from HEIC), so the server turns them itself (ORIENTATION_STEPS) and then drops the EXIF block from
every stored photo, the tag with it (and a phone's location, which the model has no use for). A conversion that fails,
or whose output doesn't read as the type asked for, refuses the upload. Non-image files are stored raw without running
any converter, keeping a sanitized filename, and are served only as downloads (never inline).

The message: each image is `Photo N: @<path> (attached; if it isn't, Read that file).` and each non-image file is
`File N (<name>, <type>): @<path> (attached; if it isn't, Read that file).`, the mention mid-line. An @path at a line's
end can lose the paste's Enter (#219's probe), and a message Claude Code takes in mid-turn gets no attachment, so the
line asks for a Read then. The client sends ids only: every path is built here from an id that names a file in the
store.
"""

import errno
import hashlib
import mimetypes
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import time

import maestro_lib

STORE_NAME = "chat-photos"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_STORE_BYTES = 250 * 1024 * 1024  # total cap on chat-photos/ so large raw uploads can't fill the state volume
MIN_FREE_BYTES = 100 * 1024 * 1024  # free-space reserve left on the state volume for the outbox and other state writes
MAX_SIDE = 1600  # the longest side sent to the model: a phone screenshot's text stays readable
MAX_PER_MESSAGE = 4
KEEP_SECONDS = 7 * 86400
TEMP_PREFIX = ".upload-"  # an upload's working folder in the store; the id regex never matches it
TEMP_KEEP_SECONDS = 3600  # one left by a crash goes after this; an upload takes seconds
SIPS = "/usr/bin/sips"
SIPS_TIMEOUT_SECONDS = 60
MAGICK = "/usr/bin/magick"
# The input coder for each sniffed type; [0] is the first frame, so a GIF's animation is never read past it.
MAGICK_CODERS = {"jpg": "jpeg", "png": "png", "gif": "gif", "webp": "webp", "heic": "heic"}
# Caps on what one conversion may take: a hostile upload can't exhaust memory or disk, or run past the timeout.
MAGICK_LIMITS = ("-limit", "memory", "256MiB", "-limit", "map", "512MiB", "-limit", "disk", "1GiB",
                 "-limit", "width", "32KP", "-limit", "height", "32KP", "-limit", "time", str(SIPS_TIMEOUT_SECONDS))
# Claude Code drops an @-mentioned image over 262,144 bytes on disk without a word: no attachment, no notice (measured
# on Claude Code 2.1.326, #229). A stored photo stays under it, with room to spare.
MAX_STORED_BYTES = 250_000
JPEG_QUALITIES = ("85", "75", "65", "55", "45")  # tried in turn at each side until the photo fits
SIDES = (MAX_SIDE, 1280, 1024, 800)
PHOTO_ID_RE = re.compile(r"^[0-9a-f]{64}\.(jpg|png)$")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
FILE_ID_RE = re.compile(r"^[0-9a-f]{64}-([A-Za-z0-9][A-Za-z0-9._-]{0,79})$")
MAX_FILENAME_CHARS = 80
MIME = {"jpg": "image/jpeg", "png": "image/png"}
ENCODING_MIME = {"gzip": "application/gzip", "bzip2": "application/x-bzip2", "xz": "application/x-xz",
                 "compress": "application/x-compress"}
LINE_TAIL = " (attached; if it isn't, Read that file)."
PHOTO_LINE = re.compile(r"^Photo ([1-9][0-9]*): @(/\S+)/([0-9a-f]{64}\.(?:jpg|png))" + re.escape(LINE_TAIL) + r"$")
FILE_LINE = re.compile(
    r"^File ([1-9][0-9]*)(?: \([^)\r\n]+\))?: @(/\S+)/([0-9a-f]{64}-[A-Za-z0-9][A-Za-z0-9._-]{0,79})"
    + re.escape(LINE_TAIL) + r"$"
)
ACCEPTED = "a JPEG, PNG, HEIC, WebP or GIF photo"
# The sips steps that turn pixels stored under EXIF orientation N upright, in order (checked against ImageMagick's
# -auto-orient for every N).
ORIENTATION_STEPS = {2: [["-f", "horizontal"]], 3: [["-r", "180"]], 4: [["-f", "vertical"]],
                     5: [["-r", "90"], ["-f", "horizontal"]], 6: [["-r", "90"]],
                     7: [["-r", "90"], ["-f", "vertical"]], 8: [["-r", "270"]]}
HEIF_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class PhotoRefused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def store_dir():
    return os.path.join(maestro_lib.state_dir(), STORE_NAME)


def store_real():
    """The store's real path: the one form every mention is built, read and checked in (a temp folder can be a symlink)."""
    return os.path.realpath(store_dir())


def ensure_store():
    path = store_dir()
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return os.path.realpath(path)


def is_photo_id(item_id):
    return isinstance(item_id, str) and bool(PHOTO_ID_RE.match(item_id))


def is_file_id(item_id):
    return isinstance(item_id, str) and bool(FILE_ID_RE.match(item_id))


def is_valid_id(item_id):
    return is_photo_id(item_id) or is_file_id(item_id)


def file_name(item_id):
    """Sanitized display/download filename for a stored non-image file id, or None for a photo/invalid id."""
    match = FILE_ID_RE.match(item_id) if isinstance(item_id, str) else None
    return match.group(1) if match else None


_STORE_LOCK = threading.Lock()


def _clean_text(text):
    """Run maestro_lib.clean when available so stored filenames never trigger transcript redaction."""
    try:
        return maestro_lib.clean(text)
    except Exception:
        return text


def _sanitize_stem(stem, max_len):
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "file"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("._-") or "file"
    return cleaned


def safe_filename(name):
    """Sanitize an uploaded filename to a single ASCII-safe path component matching SAFE_NAME_RE that survives
    transcript redaction (maestro_lib.clean) unchanged."""
    if not isinstance(name, str) or not name.strip():
        return "file"
    base = re.split(r"[/\\]", name.strip())[-1]
    stem, raw_ext = os.path.splitext(base)
    ext_clean = re.sub(r"[^A-Za-z0-9]", "", raw_ext[1:]) if raw_ext.startswith(".") else ""
    ext = f".{ext_clean}" if 1 <= len(ext_clean) <= 15 else ""
    if not ext:
        stem = base
    max_stem = MAX_FILENAME_CHARS - len(ext)
    candidate = _sanitize_stem(stem, max_stem) + ext
    if not SAFE_NAME_RE.match(candidate):
        candidate = "file" + ext if SAFE_NAME_RE.match("file" + ext) else "file"
    cleaned = _clean_text(candidate)
    if cleaned != candidate:
        # Replace any redacted span with a safe placeholder while preserving the extension where possible.
        replaced = cleaned.replace("[redacted]", "file")
        stem_part = replaced[:-len(ext)] if ext and replaced.endswith(ext) else replaced
        candidate = _sanitize_stem(stem_part, max_stem) + ext
        if not SAFE_NAME_RE.match(candidate) or _clean_text(candidate) != candidate:
            candidate = "file" + ext if SAFE_NAME_RE.match("file" + ext) and _clean_text("file" + ext) == "file" + ext else "file"
    return candidate


def describe_file(path, name):
    """Informational media type label for Trakker's file line (never used as an HTTP Content-Type)."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(4096)
    except OSError:
        head = b""
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    guessed, encoding = mimetypes.guess_type(name)
    if guessed and encoding:
        return f"{guessed}, {encoding}"
    if encoding:
        return ENCODING_MIME.get(encoding, encoding)
    if guessed:
        return guessed
    if head and b"\x00" not in head:
        try:
            head.decode("utf-8")
            return "text/plain"
        except UnicodeDecodeError:
            pass
    return "application/octet-stream"


def sniff(head):
    """The type an upload's first bytes say: jpg, png, gif, webp or heic, else None. A name or a mime never counts."""
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:8] == PNG_SIGNATURE:
        return "png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp" and head[8:12] in HEIF_BRANDS:
        return "heic"
    return None


# ---- EXIF orientation, read and dropped from sips's output

def _tiff_orientation(tiff):
    """The Orientation tag (0x0112) in IFD0 of a TIFF block, or None."""
    if len(tiff) < 8 or tiff[:2] not in (b"II", b"MM"):
        return None
    order = "<" if tiff[:2] == b"II" else ">"
    try:
        (offset,) = struct.unpack(order + "I", tiff[4:8])
        (count,) = struct.unpack(order + "H", tiff[offset:offset + 2])
        for index in range(count):
            at = offset + 2 + 12 * index
            tag, kind = struct.unpack(order + "HH", tiff[at:at + 4])
            if tag == 0x0112 and kind == 3:
                return struct.unpack(order + "H", tiff[at + 8:at + 10])[0]
    except struct.error:
        return None
    return None


def _jpeg_segments(raw):
    """(start, end, marker, data) for each marker segment before the scan, or None when the bytes don't walk."""
    segments, at = [], 2
    while at + 4 <= len(raw):
        if raw[at] != 0xFF:
            return None
        marker = raw[at + 1]
        if marker == 0xDA:  # start of scan: the image data follows, no more headers
            return segments
        (length,) = struct.unpack(">H", raw[at + 2:at + 4])
        segments.append((at, at + 2 + length, marker, raw[at + 4:at + 2 + length]))
        at += 2 + length
    return None


def _png_chunks(raw):
    chunks, at = [], len(PNG_SIGNATURE)
    while at + 12 <= len(raw):
        (length,) = struct.unpack(">I", raw[at:at + 4])
        kind = raw[at + 4:at + 8]
        chunks.append((at, at + 12 + length, kind, raw[at + 8:at + 8 + length]))
        if kind == b"IEND":
            return chunks
        at += 12 + length
    return None


def orientation(raw, ext):
    """The EXIF orientation of sips's output, 1 when it has none."""
    if ext == "jpg":
        for _start, _end, marker, data in _jpeg_segments(raw) or []:
            if marker == 0xE1 and data[:6] == b"Exif\x00\x00":
                return _tiff_orientation(data[6:]) or 1
    else:
        for _start, _end, kind, data in _png_chunks(raw) or []:
            if kind == b"eXIf":
                return _tiff_orientation(data) or 1
    return 1


def drop_exif(raw, ext):
    """The bytes without their EXIF block (a JPEG's Exif APP1, a PNG's eXIf chunk): once the pixels are upright, a tag
    left behind would turn them again."""
    if ext == "jpg":
        cut = [(s, e) for s, e, marker, data in _jpeg_segments(raw) or [] if marker == 0xE1 and data[:6] == b"Exif\x00\x00"]
    else:
        cut = [(s, e) for s, e, kind, _data in _png_chunks(raw) or [] if kind == b"eXIf"]
    for start, end in reversed(cut):
        raw = raw[:start] + raw[end:]
    return raw


# ---- sips and ImageMagick

def converter():
    """"sips" on macOS, "magick" where there's no sips and ImageMagick is installed, else None."""
    if os.path.isfile(SIPS):
        return "sips"
    if os.path.isfile(MAGICK):
        return "magick"
    return None


def sips(args):
    """Run /usr/bin/sips; raises PhotoRefused when it fails."""
    return run_tool([SIPS, *args])


def magick(args):
    """Run ImageMagick with its limits; raises PhotoRefused when it fails."""
    return run_tool([MAGICK, *args[:1], *MAGICK_LIMITS, *args[1:]] if args[:1] == ["identify"] else [MAGICK, *MAGICK_LIMITS, *args])


def magick_input(source, kind):
    return f"{MAGICK_CODERS[kind]}:{source}[0]"


def run_tool(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                                timeout=SIPS_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as error:
        raise PhotoRefused(422, f"the photo couldn't be converted: {error}")
    if result.returncode != 0:
        lines = [line for line in (result.stderr or "").splitlines() if line.strip()]
        raise PhotoRefused(422, "the photo couldn't be converted" + (f": {lines[0][:200]}" if lines else ""))
    return result.stdout or ""


def pixel_size(path, kind=None):
    """(width, height) as the converter reads them. sips answers <nil> for bytes it can't decode, with exit 0;
    ImageMagick exits non-zero."""
    if converter() == "magick":
        out = magick(["identify", "-ping", "-format", "pixelWidth: %w\npixelHeight: %h\n", magick_input(path, kind)])
    else:
        out = sips(["-g", "pixelWidth", "-g", "pixelHeight", path])
    width = re.search(r"pixelWidth: ([0-9]+)", out)
    height = re.search(r"pixelHeight: ([0-9]+)", out)
    if not width or not height:
        raise PhotoRefused(422, "the photo couldn't be read: is it a whole image?")
    return int(width.group(1)), int(height.group(1))


NO_CONVERTER = ("photos can't be converted on this machine: they need macOS's /usr/bin/sips or ImageMagick's "
                "/usr/bin/magick (on Ubuntu: apt install imagemagick)")


def convert(source, kind, work):
    """The stored bytes and extension for an upload saved at `source`, at most MAX_STORED_BYTES. A PNG that fits after
    the MAX_SIDE shrink stays PNG. Anything else becomes a JPEG, its quality stepped down through JPEG_QUALITIES at each
    of SIDES until it fits. Upright, no EXIF. Refused when nothing fits, and on a machine with no sips."""
    if converter() is None:
        raise PhotoRefused(501, NO_CONVERTER)
    longest = max(pixel_size(source, kind))
    if kind == "png":
        raw = encode(source, kind, "png", None, longest, MAX_SIDE, work)
        if len(raw) <= MAX_STORED_BYTES:
            return raw, "png"
    # A photo is never enlarged, so a side at or above its own longest one would only repeat the first.
    for side in [side for side in SIDES if side == MAX_SIDE or side < longest]:
        for quality in JPEG_QUALITIES:
            raw = encode(source, kind, "jpg", quality, longest, side, work)
            if len(raw) <= MAX_STORED_BYTES:
                return raw, "jpg"
    raise PhotoRefused(422, f"the photo is too detailed to send: even at {SIDES[-1]} px and JPEG quality "
                            f"{JPEG_QUALITIES[-1]} it's over {MAX_STORED_BYTES:,} bytes, the most Claude Code attaches")


def encode(source, kind, ext, quality, longest, side, work):
    """The converter's `ext` bytes for `source` (sniffed as `kind`), at JPEG `quality` for a jpg, the longest side
    shrunk to `side` if larger, upright, no EXIF."""
    out = os.path.join(work, "out." + ext)
    if converter() == "magick":
        # -auto-orient turns the pixels by the EXIF tag and clears it; -strip drops every profile after. A JPEG has no
        # alpha, so transparency goes onto white, as sips does, rather than ImageMagick's black.
        shrink = ["-resize", f"{side}x{side}>"] if longest > side else []
        flatten = ["-background", "white", "-alpha", "remove", "-alpha", "off", "-quality", quality] if ext == "jpg" else []
        magick([magick_input(source, kind), "-auto-orient", *shrink, *flatten, "-strip",
                ("jpeg:" if ext == "jpg" else "png:") + out])
    else:
        options = ["-s", "format", "jpeg", "-s", "formatOptions", quality] if ext == "jpg" else ["-s", "format", "png"]
        shrink = ["-Z", str(side)] if longest > side else []
        sips([*options, *shrink, source, "--out", out])
        for step in ORIENTATION_STEPS.get(orientation(_read(out), ext), []):
            sips([*options, *step, out])
    raw = drop_exif(_read(out), ext)
    if not raw or sniff(raw[:16]) != ext:
        raise PhotoRefused(422, "the photo couldn't be converted: it gave no " + ext.upper())
    return raw


def _read(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        raise PhotoRefused(422, "the photo couldn't be converted: nothing was written")


# ---- The store

def prune(now=None):
    """Remove photos older than KEEP_SECONDS and upload folders older than TEMP_KEEP_SECONDS, by mtime. Only names this
    module makes are touched. Returns how many went."""
    now = time.time() if now is None else now
    directory = store_dir()
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    removed = 0
    for name in names:
        path = os.path.join(directory, name)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if is_valid_id(name) and now - info.st_mtime > KEEP_SECONDS:
            try:
                os.unlink(path)
                removed += 1
            except OSError:
                pass
        elif name.startswith(TEMP_PREFIX) and stat.S_ISDIR(info.st_mode) and now - info.st_mtime > TEMP_KEEP_SECONDS:
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    return removed


def store_bytes(store):
    """Total size in bytes of stored uploads matching is_valid_id in `store`."""
    total = 0
    try:
        names = os.listdir(store)
    except OSError:
        return 0
    for name in names:
        if not is_valid_id(name):
            continue
        try:
            info = os.lstat(os.path.join(store, name))
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
    return total


def _require_free_space(store, needed):
    if shutil.disk_usage(store).free - needed < MIN_FREE_BYTES:
        raise PhotoRefused(507, "the server is low on disk space to store the upload")


def _write_stored(store, work, item_id, data):
    final = os.path.join(store, item_id)
    with _STORE_LOCK:
        if os.path.isfile(final) and not os.path.islink(final):
            os.utime(final)
            return item_id
        if store_bytes(store) + len(data) > MAX_STORE_BYTES:
            raise PhotoRefused(
                507,
                f"the upload store is full ({MAX_STORE_BYTES // (1024 * 1024)} MB limit; "
                f"files expire after {KEEP_SECONDS // 86400} days)",
            )
        _require_free_space(store, len(data))
        staged = os.path.join(work, "stored")
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(staged, final)
        return item_id


def save(raw, filename=None):
    """Store one upload; its id. Images (JPEG, PNG, HEIC, WebP, GIF) are converted and stored as <sha256>.<jpg|png>;
    any other non-empty file under MAX_UPLOAD_BYTES is stored raw as <sha256>-<safe_filename>. Re-uploading the same
    file keeps it and refreshes its mtime, so it's kept 7 days from now."""
    if not raw:
        raise PhotoRefused(400, "the file is empty")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise PhotoRefused(413, f"a file can be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    kind = sniff(raw[:16])
    work = None
    try:
        store = ensure_store()
        prune()
        work = tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=store)
        if kind is None:
            file_id = hashlib.sha256(raw).hexdigest() + "-" + safe_filename(filename)
            return _write_stored(store, work, file_id, raw)
        _require_free_space(store, len(raw))
        source = os.path.join(work, "in." + kind)
        fd = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        data, ext = convert(source, kind, work)
        photo_id = hashlib.sha256(data).hexdigest() + "." + ext
        return _write_stored(store, work, photo_id, data)
    except OSError as error:
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            raise PhotoRefused(507, "the server has no space left to store the upload")
        raise PhotoRefused(500, f"the upload couldn't be stored: {error.strerror or error}")
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


def photo_path(photo_id):
    """The stored file's real path for an id, or None: the id matches PHOTO_ID_RE or FILE_ID_RE and names a regular
    file (never a symlink) in the store."""
    if not is_valid_id(photo_id):
        return None
    path = os.path.join(store_real(), photo_id)
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return path if stat.S_ISREG(info.st_mode) else None


# ---- The message

def message(text, ids):
    """(raw text for the sender, problem): the owner's text with one line per attached photo/file, or the text as it
    came with none. The sender's prepare_text then applies every rule, the length cap on the whole among them."""
    if ids is None or ids == []:
        return text, None
    if not isinstance(ids, list):
        return None, "photos must be a list of photo ids"
    if len(ids) > MAX_PER_MESSAGE:
        return None, f"at most {MAX_PER_MESSAGE} photos a message"
    if text is not None and not isinstance(text, str):
        return None, "the message must be text"
    words = (text or "").strip()
    if words.startswith("!"):
        return None, "a ! command can't carry photos: send them in a message of their own"
    store = store_real()
    if re.search(r"\s", store):
        return None, f"the photo store's path holds a space, so it can't be named in a message: {store}"
    items = []
    for item_id in ids:
        if not is_valid_id(item_id):
            return None, "a photo id isn't one this page gave out"
        path = photo_path(item_id)
        if path is None:
            return None, (f"photo {item_id[:12]} is gone: photos are kept {KEEP_SECONDS // 86400} days. "
                          "Remove it and attach it again")
        items.append((item_id, path))
    lines = []
    for number, (item_id, path) in enumerate(items, 1):
        if is_photo_id(item_id):
            lines.append(f"Photo {number}: @{path}{LINE_TAIL}")
        else:
            name = file_name(item_id)
            ftype = describe_file(path, name)
            lines.append(f"File {number} ({name}, {ftype}): @{path}{LINE_TAIL}")
    return "\n".join(([words] if words else []) + lines), None


def split(text):
    """(text, attachment ids) for showing a message: its trailing photo/file lines that name this store, numbered from
    1, are taken off and their ids returned. Outer horizontal box spaces (`maestro_lib.BOX_SPACES`, #884) at the start
    or end of the message are tolerated when recognizing lines; unmatched text and any other line stay untouched."""
    if not isinstance(text, str) or ("Photo " not in text and "File " not in text):
        return text, []
    store = store_real()
    lines = text.split("\n")
    found = []
    while lines:
        line = lines[-1]
        if not found:
            line = line.rstrip(maestro_lib.BOX_SPACES)
        if len(lines) == 1:
            line = line.lstrip(maestro_lib.BOX_SPACES)
        match = PHOTO_LINE.match(line) or FILE_LINE.match(line)
        if not match or match.group(2) != store:
            break
        found.append((int(match.group(1)), match.group(3)))
        lines.pop()
    found.reverse()
    if not found or [number for number, _id in found] != list(range(1, len(found) + 1)):
        return text, []
    return "\n".join(lines), [item_id for _number, item_id in found]
