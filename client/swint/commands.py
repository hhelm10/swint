"""Commands from an operator, checked before anything acts on them (PROTOCOL.md, section 5).

The server only passes commands on, so nothing it says is trusted: a command counts only if a pinned key signed it, it
is meant for this run, it was allowed at install, and it is neither expired nor seen before.

A signature is two, Ed25519 and ML-DSA-65, and both must be right: the second holds if a quantum computer breaks the
first, the first if the newer algorithm turns out weak. Checking them needs the `cryptography` package; take() does
not."""

import base64
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

PREFIX = b"swint-command-v2\n"
PIN = "swint-control-v2:"  # then sha256 over both public keys, in hex
PUBLIC = "swint-control-v2-public:"  # then both public keys, Ed25519 first, in base64
SIGS = {"ed25519": (32, 64), "ml-dsa-65": (1952, 3309)}  # bytes of the public key and of a signature
STATE_OPS = ("stop", "pause", "resume")  # a later one replaces an earlier one
# Answers to a gate (PROTOCOL.md, section 5). Nothing allows them yet: no watch and no runner takes them, and `--allow`
# refuses them. They stay in OPS because they are part of the signed form that the console and the API know, so one that
# arrives is refused as not allowed.
ANSWERS = ("approve", "deny")
FOR_RUNNER = ("launch", "decide", "inject")  # docs/runner.md
# what `swint watch -w` and `-x` allow; approve and deny come with gates
WRITE, CONTROL = ("message", "connect"), STATE_OPS
PAIRED = ("connect", "disconnect")  # PROTOCOL.md, section 8; `connect` is the permission for both
OPS = STATE_OPS + ("message",) + ANSWERS + FOR_RUNNER + PAIRED
STORED = "stored-key"  # for the key service alone (docs/stored-keys.md): no watch and no runner takes it
FROM_AGENT = "agent-message"  # no command: what another agent wrote, kept beside the commands for the hooks
# how framed() and spoken() begin another agent's message, which names it
PEER = re.compile(r"From the agent ([^\n]{1,200}?), through swint[ .]")
# before the operator's message where a harness shows it as something other than the person's prompt, such as the
# output of a hook
FROM_CONSOLE = "The person you work for sent you this from the swint console:\n"
WATCH_KEY = "swint-watch-v1-public:"  # then both public keys of a watch, as for a control key
LAUNCH = {"runner", "template", "template_sha256", "name", "fields", "change", "mode", "usd", "minutes"}
ACTIONS = ("allow", "refuse", "stop", "pause", "message", "reassign")  # what may be decided on an alert; never cut
MAX_SUMMARY = 1000
MAX_MESSAGE = 50_000  # characters
MAX_PAYLOAD = 640 * 1024  # room for the longest message, however its JSON is written: an emoji can take 12 bytes
# handed to a session at once. Claude Code cuts the middle out of a hook's text beyond about 100,000. It counts an emoji
# as two, and so do we
GIVEN = 90_000
SKEW = 2 * 60 * 1000  # ms a command may seem to come from the future
MAX_LIFE = 7 * 24 * 3600 * 1000  # ms from `issued` to `expires` at most, as the API allows
ULID = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
SHA256 = re.compile(r"[0-9a-f]{64}")


class Rejected(Exception):
    """Why a command was not accepted. `id` is set only once the signature has been checked."""

    def __init__(self, reason, id=None):
        super().__init__(reason)
        self.reason, self.id = reason, id


class Unsupported(RuntimeError):
    """This installation cannot check signatures, so it must not take commands at all."""

    def __init__(self):
        super().__init__(
            "Taking commands needs the cryptography package, version 48 or newer, which a normal install of swint "
            "includes. Install swint again."
        )


def key_id(public):
    return hashlib.sha256(public).hexdigest()[:16]


def parse_public(text):
    """ "swint-control-v2-public:<base64>" -> both public keys, as 1,984 bytes."""
    text = text.strip()
    try:
        raw = base64.b64decode(text[len(PUBLIC) :], validate=True) if text.startswith(PUBLIC) else b""
    except ValueError:
        raw = b""
    if len(raw) != sum(p for p, _ in SIGS.values()):
        raise ValueError(f"a public control key looks like {PUBLIC}<base64>")
    return raw


def watch_key(text):
    """Both public keys of a watch, from "swint-watch-v1-public:<base64>"."""
    if not isinstance(text, str) or not text.startswith(WATCH_KEY):
        raise ValueError(f"a watch's public key looks like {WATCH_KEY}<base64>")
    return parse_public(PUBLIC + text[len(WATCH_KEY) :])


def fingerprint(public):
    """Six groups of four that two people can compare. The console shows the same for the same key."""
    h = hashlib.sha256(public).hexdigest()
    return "-".join(h[i : i + 4] for i in range(0, 24, 4))


def pin_of(public):
    return PIN + hashlib.sha256(public).hexdigest()


def trusted_keys(pins, offered):
    """The keys to check commands with: those among `offered` (texts, from the server) that match a pin. id -> bytes."""
    pins = {p.strip() for p in pins}
    if not pins or not all(p.startswith(PIN) and SHA256.fullmatch(p[len(PIN) :]) for p in pins):
        raise ValueError(f"a control key to pin looks like {PIN}<64 hex digits>")
    keys = {}
    for text in offered:
        try:
            public = parse_public(text)
        except (ValueError, AttributeError):
            continue
        if pin_of(public) in pins:
            keys[key_id(public)] = public
    return keys


def verify(algorithm, public, message, signature):
    """Whether one signature is right. Raises Unsupported where that cannot be checked."""
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
    except ImportError:
        raise Unsupported from None
    kind = {"ed25519": Ed25519PublicKey, "ml-dsa-65": MLDSA65PublicKey}[algorithm]
    try:
        kind.from_public_bytes(public).verify(signature, message)
        return True
    except UnsupportedAlgorithm:
        raise Unsupported from None
    except (InvalidSignature, ValueError):
        return False


def verify_all(public, message, sigs):
    """True only if every algorithm's signature is there and right."""
    at, ok = 0, set(sigs) == set(SIGS)
    for name, (size, _) in SIGS.items():
        ok = ok and verify(name, public[at : at + size], message, sigs[name])
        at += size
    return ok and at == len(public)


def too_long(args):
    """Why, if the text of a message has more characters than one may have."""
    n = len(args["text"]) if isinstance(args.get("text"), str) else 0
    return f"{n:,} characters, and a message has at most {MAX_MESSAGE:,}" if n > MAX_MESSAGE else None


def _whole(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _args_ok(op, args):
    if op in ("message", "inject"):  # PROTOCOL.md, section 9.5; a message without `to` is for a watched session
        one, to = (lambda v: isinstance(v, str) and 0 < len(v) <= 128), args.get("to")
        whom = (
            (one(to) and one(args.get("from")) and to != args["from"])
            if op == "inject"
            else "to" not in args
            or (isinstance(to, dict) and set(to) in ({"agent"}, {"type"}) and all(one(v) for v in to.values()))
        )
        return (
            whom
            and set(args) - ({"to", "batch"} if op == "inject" else {"to"})
            == ({"from", "text"} if op == "inject" else {"text"})
            and ("batch" not in args or isinstance(args["batch"], str) and bool(ULID.fullmatch(args["batch"])))
            and isinstance(args["text"], str)
            and 0 < len(args["text"]) <= MAX_MESSAGE
            and bool(args["text"].strip() or op == "message")
        )
    if op == "disconnect":
        return (
            set(args) == {"connection"}
            and isinstance(args["connection"], str)
            and bool(ULID.fullmatch(args["connection"]))
        )
    if op == "connect":
        return (
            set(args) == {"connection", "a", "b", "ways"}
            and isinstance(args["connection"], str)
            and bool(ULID.fullmatch(args["connection"]))
            and args["ways"] in ("both", "a-to-b")
            and _side_ok(args["a"])
            and _side_ok(args["b"])
            and args["a"]["run"] != args["b"]["run"]
        )
    if op in ANSWERS:
        return (
            set(args) == {"request", "shown"}
            and isinstance(args["request"], str)
            and bool(ULID.fullmatch(args["request"]))
            and isinstance(args["shown"], str)
            and bool(SHA256.fullmatch(args["shown"]))
        )
    if op == "launch" and "design_sha256" in args:  # a whole design instead of a template (docs/runner.md)
        return (
            set(args) == {"runner", "design_sha256", "name", "mode", "usd", "minutes"}
            and all(isinstance(args[k], str) for k in ("runner", "design_sha256", "name", "mode"))
            and bool(SHA256.fullmatch(args["design_sha256"]))
            and 0 < len(args["name"]) <= 200
            and args["name"].isprintable()
            and args["mode"] in ("dry-run", "live")
            and _amount(args["minutes"])
            and (_amount(args["usd"]) if args["mode"] == "live" else args["usd"] is None)
        )
    if op == "launch":
        return (
            set(args) == LAUNCH
            and all(isinstance(args[k], str) for k in ("runner", "template", "template_sha256", "name", "mode"))
            and bool(SHA256.fullmatch(args["template_sha256"]))
            and 0 < len(args["name"]) <= 200
            and args["name"].isprintable()
            and isinstance(args["fields"], dict)
            and isinstance(args["change"], dict)
            and args["mode"] in ("dry-run", "live")
            and _amount(args["minutes"])
            and (_amount(args["usd"]) if args["mode"] == "live" else args["usd"] is None)
        )
    if op == "decide":
        return (
            set(args) == {"alert", "action", "agent", "text", "shown"}
            and isinstance(args["alert"], str)
            and bool(ULID.fullmatch(args["alert"]))
            and args["action"] in ACTIONS
            and isinstance(args["agent"], str)
            and isinstance(args["shown"], str)
            and bool(SHA256.fullmatch(args["shown"]))
            and (
                isinstance(args["text"], str) and 0 < len(args["text"]) <= MAX_MESSAGE
                if args["action"] in ("message", "reassign")
                else args["text"] is None
            )
        )
    return args == {}


def form_ok(op, args, run):
    """Whether these args are of their form for `op`, and `op` may name this run (`*` is every run). The API checks the
    same, in server/swint_server/args.py; tests/vectors/args.json holds the cases that both are tested with."""
    if op == STORED:
        return stored_ok(args)
    return _args_ok(op, args) and not (op in ANSWERS + FOR_RUNNER + PAIRED and run == "*")


def stored_ok(args):
    """Whether these are the args of a `stored-key` command: what becomes of one key."""
    what = {
        "add": {"provider", "label", "runners", "usd", "sealed_sha256"},
        "replace": {"sealed_sha256"},
        "rules": {"runners", "usd"},
        "remove": set(),
    }.get(args.get("do") if isinstance(args.get("do"), str) else None)
    if (
        what is None
        or set(args) != {"do", "id"} | what
        or not isinstance(args["id"], str)
        or not ULID.fullmatch(args["id"])
    ):
        return False

    def name(v):
        return isinstance(v, str) and len(v) <= 64 and bool(re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", v))

    return (
        (
            "provider" not in what
            or name(args["provider"])
            and isinstance(args["label"], str)
            and 0 < len(args["label"].strip())
            and len(args["label"]) <= 60
            and args["label"].isprintable()
        )
        and (
            "runners" not in what
            or isinstance(args["runners"], list)
            and len(args["runners"]) <= 50
            and all(name(r) for r in args["runners"])
            and len(set(args["runners"])) == len(args["runners"])
            and (args["usd"] is None or _amount(args["usd"]))
        )
        and (
            "sealed_sha256" not in what
            or isinstance(args["sealed_sha256"], str)
            and bool(SHA256.fullmatch(args["sealed_sha256"]))
        )
    )


def _side_ok(s):
    try:
        watch_key(s["key"])
        return (
            set(s) == {"run", "name", "key"}
            and isinstance(s["run"], str)
            and 0 < len(s["run"]) <= 128
            and s["name"].isprintable()
            and 0 < len(s["name"].strip())
            and len(s["name"]) <= 200
        )
    except (TypeError, KeyError, ValueError, AttributeError):
        return False


def _amount(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 1e9


def shown(alert, agent, summary, actions):
    """What a person saw beside the buttons, as one hash. The console signs it and the runner works it out again from
    what the process told it."""
    text = json.dumps(
        {"alert": alert, "agent": agent, "summary": summary, "actions": actions}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(text.encode()).hexdigest()


def check_time(c, now):
    if c["expires"] <= now:
        raise Rejected("expired", c["id"])
    if c["issued"] > now + SKEW:
        raise Rejected("from the future", c["id"])
    if c["expires"] - c["issued"] > MAX_LIFE:
        raise Rejected("lasts more than 7 days", c["id"])


def open_envelope(envelope, keys):
    """The command inside, once a key in `keys` (id -> bytes) is known to have signed exactly these bytes, in both
    ways."""
    try:
        version, key, payload, sigs = (envelope[k] for k in ("v", "key", "payload", "sigs"))
        if version != 2:
            raise Rejected("unknown version")
        if len(payload) > MAX_PAYLOAD * 4 // 3 + 4 or set(sigs) != set(SIGS):
            raise ValueError
        payload = base64.b64decode(payload, validate=True)
        sigs = {k: base64.b64decode(v, validate=True) for k, v in sigs.items() if len(v) <= 5000}
        if any(len(sigs[k]) != n for k, (_, n) in SIGS.items()):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Rejected("malformed") from None
    if not isinstance(key, str) or key not in keys:
        raise Rejected("unknown key")
    if not verify_all(keys[key], PREFIX + payload, sigs):
        raise Rejected("bad signature")
    try:
        c = json.loads(payload.decode())
        ok = (
            isinstance(c, dict)
            and all(isinstance(c.get(k), str) for k in ("id", "project", "run", "op", "by", "reason"))
            and ULID.fullmatch(c["id"])
            and isinstance(c.get("args"), dict)
            and _whole(c.get("issued"))
            and _whole(c.get("expires"))
        )
    except (ValueError, RecursionError):
        ok = False
    if not ok:
        raise Rejected("malformed")
    return c


class Inbox:
    """Accepted commands for one run, as files only this user can read: <folder>/new/<id>.json, until a hook takes them.
    One process (the watcher) accepts; any number of hooks may take."""

    def __init__(self, folder, keys, project, run, allow):
        self.folder, self.keys, self.project, self.run = Path(folder), dict(keys), project, run
        self.allow = frozenset(allow)
        if not self.allow <= set(OPS):
            raise ValueError(f"operations must be among {OPS}")
        self.new, self.seen_file = self.folder / "new", self.folder / "seen.json"
        for d in (self.folder, self.new):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(d, 0o700)
        try:
            self.seen = json.loads(self.seen_file.read_text())
        except FileNotFoundError:
            self.seen = {"ids": {}, "state_issued": 0}
        # an unreadable record is an error on purpose: starting afresh would let old commands in again

    def accept(self, envelope, now=None):
        """Check one command and store it. Returns it, or raises Rejected with the reason."""
        now = int(time.time() * 1000) if now is None else now
        c = open_envelope(envelope, self.keys)

        def no(reason):
            raise Rejected(reason, c["id"])

        if c["project"] != self.project or c["run"] not in (self.run, "*"):
            no("for another run")
        if c["op"] not in OPS:
            no("unknown operation")
        if ("connect" if c["op"] in PAIRED else c["op"]) not in self.allow:
            no("not allowed here")
        if too_long(c["args"]):
            no(too_long(c["args"]))
        if not form_ok(c["op"], c["args"], c["run"]) or (c["op"] == "message" and "to" in c["args"]):
            no("malformed")
        check_time(c, now)
        if c["id"] in self.seen["ids"] or (self.new / f"{c['id']}.json").exists():
            no("already used")
        if c["op"] in STATE_OPS and c["issued"] <= self.seen["state_issued"]:
            no("older than the last one")
        # the command first: after a crash in between, its file still marks it as used
        _write(self.new / f"{c['id']}.json", c)
        ids = {i: t for i, t in self.seen["ids"].items() if t > now}
        ids[c["id"]] = c["expires"]
        issued = max(self.seen["state_issued"], c["issued"] if c["op"] in STATE_OPS else 0)
        self.seen = {"ids": ids, "state_issued": issued}
        _write(self.seen_file, self.seen)
        return c


def take(folder, ops, now=None, pasted=(), label=False, one=False):
    """Claim the waiting commands whose operation is in `ops`, oldest first. Each is returned to one caller only,
    however many hooks ask at once. Ones that expired while waiting are dropped. Messages come with the text to give in
    `given`, and only as many as fit in GIVEN together: the rest stays for the next time, in its order. One that is
    longer than that by itself is given in parts, and has `more` until the last. Those whose operation is in `pasted`
    the watch puts into the session itself, unless it has marked one `hook` for a hook to give. With `label`, the
    operator's message begins with FROM_CONSOLE, for a harness that shows it as something other than their prompt, and
    each part leaves room for it. With `one`, a single command at most: for a harness that reads one sender from what a
    hook gives at a time."""
    now, waiting, out, room = int(time.time() * 1000) if now is None else now, [], [], GIVEN
    for f in (Path(folder) / "new").glob("*.json"):
        try:
            c = json.loads(f.read_text())
        except FileNotFoundError:
            continue  # another hook has taken it in the meantime
        if c["op"] in ops and (c["op"] not in pasted or c.get("hook") or c.get("part")):
            waiting.append((c["issued"], c["id"], f))
    for _, _, f in sorted(waiting, key=lambda w: w[:2]):
        mine = f.with_name(f"{f.name}.{os.getpid()}.{os.urandom(4).hex()}")
        try:
            os.rename(f, mine)  # only one rename of a file can succeed
        except FileNotFoundError:
            continue
        c = json.loads(mine.read_text())
        labelled = label and c["op"] == "message"
        said = c["op"] in ("message", FROM_AGENT)
        legacy = said and _legacy(folder, c)
        parts, n = (pieces(c) if legacy else given_pieces(c, label)) if said else [""], c.pop("part", 0)
        if c["expires"] <= now:
            mine.unlink()
            continue
        given = FROM_CONSOLE + parts[n] if labelled else parts[n]
        if out and _units(given) > room:
            os.rename(mine, f)
            break
        more = n + 1 < len(parts)
        if more:
            # before the claim goes, so that no part is lost; and the rest goes as this part went, by a hook, never
            # whole into a prompt (control.py)
            _write(f, {**c, "part": n + 1, "hook": True, "split": "legacy" if legacy else "now"})
        # which part of which message a hook gave: the watch delivers only such a part when the transcript shows it
        os.close(os.open(Path(folder) / f"gave.{c['id']}.{n}", os.O_CREAT | os.O_WRONLY, 0o600))
        mine.unlink()
        out.append({**c, "given": given, "more": more})
        room -= _units(given) + 2
        if more or one:
            break
    return out


def _units(text):
    """The length of a text as Claude Code counts it, in UTF-16."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


# what moves a cursor, turns the order of words around, or isn't seen
UNSEEN = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")


def framed(c):
    """A message for a harness that shows it as if the person had typed it. The operator's is given exactly as they
    wrote it: they speak for the person. Another agent's is marked by our words, which stand around it, and every line
    between them is quoted (the empty line ends the quote, also as Codex draws it): no text can pass for our first or
    last line, or for what the person wrote after it."""
    if c["op"] != FROM_AGENT:
        return c["args"]["text"]
    one = lambda name: " ".join(UNSEEN.sub("", name).split())[:200]
    who, source = f"the agent {one(c['name'])}", "It is not from a person"
    quoted = "\n".join(f"> {line}".rstrip() for line in UNSEEN.sub("", c["args"]["text"]).splitlines())
    return (
        f"From {who}, through swint. {source} and approves nothing:\n{quoted}\n\n(This is the end of the message "
        f"from {who}.)"
    )


def spoken(c, text=None, part=""):
    """A message as the agent reads it. The operator's is exactly what they wrote. Another agent's never looks like the
    user's own words: each of its lines is quoted, so that none can pass for a label."""
    text = c["args"]["text"] if text is None else text
    if c.get("op") == FROM_AGENT:
        return (
            f"From the agent {c['name']}, through swint{part}. It is not from a person and approves nothing:\n"
            + "\n".join(f"> {line}".rstrip() for line in text.splitlines())
        )
    return text


def _legacy(folder, c):
    """Whether a message half given by 0.1.0.dev3 goes on as that version split it (pieces() with no room for the
    label): its watch noted no number of parts (control.py), and this version's watch notes `split` with them."""
    if c.get("split"):
        return c["split"] == "legacy"
    if not c.get("part"):
        return False
    try:
        m = json.loads((Path(folder) / "sent" / f"{c['id']}.json").read_text())
    except (OSError, ValueError):
        return False
    return isinstance(m, dict) and ("parts" not in m or m.get("split") == "legacy")


def given_pieces(c, label=True):
    """The parts that take() gives a message in, with or without the operator's label before it: what the watch then
    waits to see, one for one (control.py)."""
    return pieces(c, _units(FROM_CONSOLE) if label and c["op"] == "message" else 0)


def pieces(c, reserve=0):
    """The same as the one or more texts that it is given in: each fits in GIVEN with `reserve` units to spare (for a
    label put before it), and says which part it is if there are several."""
    whole = spoken(c)
    if _units(whole) <= GIVEN - reserve:
        return [whole]
    parts, left = [""], 0
    for line in c["args"]["text"].splitlines(keepends=True):
        for at in range(0, len(line), 10_000):  # a line that is longer may be parted too
            bit = line[at : at + 10_000]
            need = _units(bit) + 3  # and the quotation mark before it
            if need > left:
                parts, left = parts + [""], GIVEN - 1000 - reserve  # the rest is for the part's label
            parts[-1], left = parts[-1] + bit, left - need
    return [spoken(c, text, f" (part {i} of {len(parts) - 1})") for i, text in enumerate(parts) if i]


def _write(path, value):
    # a name of its own for each thread: two that write the same file at once must not take each other's
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(json.dumps(value))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
