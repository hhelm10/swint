"""Client-side redaction: secrets are replaced before anything leaves the machine.

A secret becomes "[redacted:<kind>:<first 8 hex of its sha256>]", so the same secret can still be
recognised across events (and matched against a known fingerprint) without its value being sent."""

import hashlib
import json
import re

PATTERNS = [
    ("anthropic", r"sk-ant-[A-Za-z0-9_-]{20,}"),
    ("openrouter", r"sk-or-v1-[A-Za-z0-9]{20,}"),
    ("openai", r"(?<![a-z])sk-(?:proj-)?[A-Za-z0-9_-]{20,}"),  # not in "task-..." or "disk-..."
    ("github", r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}"),
    ("aws", r"AKIA[0-9A-Z]{16}"),
    ("slack", r"xox[abposr]-[A-Za-z0-9-]{10,}"),
    ("google", r"AIza[0-9A-Za-z_-]{35}|(?<![A-Za-z0-9])AQ\.[0-9A-Za-z_-]{30,}"),  # also after "_", as in KEY_AQ...
    ("swint", r"swint_[mrs]?[0-9a-f]{8,16}_[A-Za-z0-9_-]{20,}"),
    ("jwt", r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ("private-key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    ("bearer", r"(?<=Bearer )[A-Za-z0-9._~+/=-]{20,}"),
    ("url-password", r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"),
]
# NAME=value or "name": "value" where the name says it is a secret
ASSIGN = re.compile(
    r"""(?i)\b([A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|PRIVATE_KEY|CREDENTIAL)[A-Z0-9_]*)"""
    r"""(["']?\s*[:=]\s*["']?)([^\s"'`,;]{8,})"""
)
SECRET_NAME = re.compile(r"(?i)SECRET|TOKEN|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIAL")
RX = re.compile("|".join(f"(?P<g{i}>{p})" for i, (_, p) in enumerate(PATTERNS)))


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def _sub(m):
    kind = PATTERNS[int(m.lastgroup[1:])][0]
    return f"[redacted:{kind}:{fingerprint(m.group(0))}]"


MARK = re.compile(r"\[redacted:[a-z-]+:[0-9a-f]{8}\]")


def _assigned(s):
    return ASSIGN.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted:assigned:{fingerprint(m.group(3))}]", s)


PRIVATE = re.compile(dict(PATTERNS)["private-key"])


def _between(s):
    """Private keys first: the patterns of tokens take `-`, so one written right before `-----BEGIN` would otherwise
    hide the key's own start."""
    out, at = [], 0
    for m in PRIVATE.finditer(s):
        out += [_known(s[at : m.start()]), f"[redacted:private-key:{fingerprint(m.group(0))}]"]
        at = m.end()
    return "".join(out + [_known(s[at:])])


def _known(s):
    """Other secrets of a known form. `NAME=value` is then looked for only in the text between them, so that it never
    takes a name from a mark (`[redacted:url-password:...]` holds "password:") and cuts off what follows it."""
    out, at = [], 0
    for m in RX.finditer(s):
        out += [_assigned(s[at : m.start()]), _sub(m)]
        at = m.end()
    return "".join(out + [_assigned(s[at:])])


def redact_text(s):
    """A mark that is in the text already, such as one made by an earlier pass, is left as it is, and no rule looks into
    it: so redacting twice changes nothing. A secret of a known form right beside such a mark is still found; one that
    only `NAME=value` would find is not, if the mark stands between the name and it."""
    if not s:
        return s
    out, at = [], 0
    for m in MARK.finditer(s):
        out += [_between(s[at : m.start()]), m.group(0)]
        at = m.end()
    return "".join(out + [_between(s[at:])])


def redact(obj, named=False):
    """Redact every string inside a JSON-like value. `named` means the enclosing field's name says it is a
    secret, so strings of 8 or more characters under it go even if they match no pattern."""
    if isinstance(obj, str):
        s = redact_text(obj)
        return f"[redacted:assigned:{fingerprint(obj)}]" if named and s == obj and len(obj) >= 8 else s
    if isinstance(obj, dict):
        return {k: redact(v, named or bool(SECRET_NAME.search(str(k)))) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v, named) for v in obj]
    return obj


def clip(s, n):
    if s is None or len(s) <= n:
        return s
    return s[:n] + f"… [{len(s) - n} more chars]"


def shape(value, capture, limit=4000):
    """Apply a capture level to free text or a JSON value.
    metadata: only the length survives; redacted: redacted and clipped; full: as is."""
    if capture == "full":
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if capture == "metadata":
        return {"chars": len(text)}
    if isinstance(value, str):
        return clip(redact_text(value), limit)
    red = redact(value)
    return red if len(json.dumps(red, default=str)) <= limit else clip(json.dumps(red, default=str), limit)
