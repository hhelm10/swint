"""What swint sends where a session had an image or a file: for recognized attachments, the media type and, when
available, the byte count and SHA-256 fingerprint, at every capture level. Identical files can be recognized across
uploads by the fingerprint. The placeholder never holds the bytes, the name or where the file lies on the machine, so
nothing of what it shows and none of its metadata, such as EXIF, is in it.

`item` gives the placeholder, `{"mime", "bytes", "sha256"}`, which goes into the payload of the event that the media was
part of, as `media`, a list. `label` gives a line such as "[Image: PNG, 240 KB]" for that event's text, so that a
console that doesn't know `media` still shows that something was there."""

import base64
import binascii
import hashlib
import mimetypes
import re
from urllib.parse import unquote_to_bytes

MIME = re.compile(r"[a-z]{1,20}/(\*|[a-z0-9][a-z0-9.+-]{0,60})")  # "image/*": an image of a kind not given
DATA_URL = re.compile(r"data:([^;,]{0,100})((?:;[^;,]{0,100}){0,5}),(.*)", re.S)
UNKNOWN = "application/octet-stream"
KINDS = {"image": "Image", "audio": "Audio", "video": "Video"}
NAMES = {"application/pdf": "PDF", "image/svg+xml": "SVG", "image/jpeg": "JPEG", "text/plain": "text"}


def mime(value):
    """The MIME type as swint sends it: only one that looks like one, in lower case, else "application/octet-stream"."""
    v = value.strip().lower() if isinstance(value, str) else ""
    return v if MIME.fullmatch(v) else UNKNOWN


MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF8", "image/gif"),
    (b"%PDF-", "application/pdf"),
)


def sniff(raw, kind=UNKNOWN):
    """The MIME type that the first bytes show, for media whose type was not given."""
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return next((m for magic, m in MAGIC if raw.startswith(magic)), kind)


def item(kind, raw=None):
    """The placeholder for media of the MIME type `kind`, whose bytes are `raw` if known."""
    if raw is None:
        return {"mime": mime(kind), "bytes": None, "sha256": None}
    kind = mime(kind)
    if kind == UNKNOWN or kind.endswith("/*"):
        kind = sniff(raw, kind)
    return {"mime": kind, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def by_name(path, kind):
    """The placeholder for media known only by its file's name: its type from the name's ending, else `kind`, such as
    "image/*". Nothing of the name is kept, and the file is not read."""
    guess = mimetypes.guess_type(path)[0] if isinstance(path, str) else None
    top = kind.split("/")[0]
    return item(guess if guess and guess.startswith(top + "/") else kind)


SPACE = re.compile(r"[ \t\r\n]+")


def decoded(data):
    """The bytes of base64 text, or None if it isn't strictly that: only spaces and ends of lines may stand between, so
    that no size or hash is made up from what isn't the file. An empty text is an empty file."""
    if isinstance(data, str):
        data = data.encode("ascii", "replace")
    if not isinstance(data, bytes):
        return None
    try:
        return base64.b64decode(SPACE.sub("", data.decode("ascii")), validate=True)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None


def from_base64(kind, data):
    """The placeholder for media given in base64, as Claude Code and Codex keep it. Where the data can't be read, the
    size and hash are left out."""
    raw = decoded(data)
    return item(kind) if raw is None else item(kind, raw)


def from_url(url):
    """The placeholder for media given as a URL. Only a data: URL says what it holds; for any other, nothing of the URL
    is kept, as it may name a file on the machine or carry a token."""
    m = DATA_URL.fullmatch(url) if isinstance(url, str) else None
    if not m:
        return item(UNKNOWN)
    raw = unquote_to_bytes(m[3])  # as RFC 2397 has it: %-escapes stand for bytes, and "+" for itself
    if "base64" in [p.strip().lower() for p in m[2].split(";")[1:]]:
        return from_base64(m[1] or UNKNOWN, raw)
    return item(m[1] or "text/plain", raw)


def size(n):
    if n is None:
        return ""
    if n < 1024:
        return f"{n} bytes"
    if n < 1024 * 1024:
        return f"{round(n / 1024)} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def label(media):
    """A line for each placeholder, such as "[Image: PNG, 240 KB]"."""
    lines = []
    for m in media:
        kind, sub = m["mime"].split("/", 1)
        name = None if m["mime"] == UNKNOWN or sub == "*" else NAMES.get(m["mime"]) or sub.split("+")[0].upper()
        said = ", ".join(x for x in (name, size(m["bytes"])) if x)
        lines.append(f"[{KINDS.get(kind, 'File')}: {said}]" if said else f"[{KINDS.get(kind, 'File')}]")
    return "\n".join(lines)


def joined(text, media):
    """The text of an event with a line for each placeholder after it."""
    return "\n".join(x for x in (text, label(media)) if x)


def block(b):
    """The placeholder for an "image" or "document" block, as the Messages API writes them and Claude Code keeps them,
    or None for any other block."""
    if not isinstance(b, dict) or b.get("type") not in ("image", "document"):
        return None
    s = b.get("source") if isinstance(b.get("source"), dict) else {}
    kind = s.get("media_type") or ("image/*" if b["type"] == "image" else UNKNOWN)
    if s.get("type") == "base64":
        return from_base64(kind, s.get("data"))
    if s.get("type") == "text" and isinstance(s.get("data"), str):
        return item(kind if s.get("media_type") else "text/plain", s["data"].encode())
    return item(kind)  # a URL or a file id: nothing of it is kept


def blocks(content):
    """The placeholders for the media blocks in a list of blocks."""
    return [m for m in map(block, content if isinstance(content, list) else []) if m]
