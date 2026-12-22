"""What the args of a signed command may be, for each op: the same rules as the machine's (client/swint/commands.py),
so that the API refuses at once what a watch, a runner or the key service would refuse later.
client/tests/vectors/args.json holds the cases that both test suites check, which keeps the two copies the same. The
API is not built with the client, so this is a copy and not an import."""

import base64
import re

MAX_MESSAGE = 50_000
PUBLIC = "swint-control-v2-public:"
WATCH_KEY = "swint-watch-v1-public:"
SIGS = {"ed25519": (32, 64), "ml-dsa-65": (1952, 3309)}
LAUNCH = {"runner", "template", "template_sha256", "name", "fields", "change", "mode", "usd", "minutes"}
ACTIONS = ("allow", "refuse", "stop", "pause", "message", "reassign")
ANSWERS = ("approve", "deny")  # nothing allows them yet; kept as part of the signed form (client/swint/commands.py)
FOR_RUNNER = ("launch", "decide", "inject")
PAIRED = ("connect", "disconnect")
ULID = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
SHA256 = re.compile(r"[0-9a-f]{64}")


def ok(op, args, run):
    """Whether these args are of their form for op, and op may name this run (`*` is every run)."""
    if op == "stored-key":
        return stored_ok(args)
    return _args_ok(op, args) and not (op in ANSWERS + FOR_RUNNER + PAIRED and run == "*")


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
    if op == "launch" and "design_sha256" in args:  # a whole design instead of a template (docs/runner.md, "Designs")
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
    name = lambda v: isinstance(v, str) and len(v) <= 64 and bool(re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", v))  # noqa: E731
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
