"""An OpenClaw assistant, from what the plugin in plugins/openclaw writes to a local folder
(plugins/openclaw/README.md).

The assistant as a whole is a run; each chat thread is one more, and its subagents are agents in it. There is never any
text: the plugin leaves it out, and every field is checked again here, because the assistant runs as the same user and
could write to the folder itself. What does not look right is not sent."""

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .stream import BEAT
from .client import ServerError, accepted, spool, ulid
from .redact import redact_text

FOLDER = Path(os.environ.get("SWINT_STATE", Path.home() / ".local" / "state" / "swint")) / "openclaw"
CAPTURE = "metadata"  # the only level there is
TITLE, RUN = "OpenClaw", "oc-"  # what harnesses.py asks of every harness
CAPTURES, TAKES = (CAPTURE,), ()  # it can only be read for now
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
WORD, SIZE = re.compile(r"[A-Za-z][\w.:/-]{0,79}"), re.compile(r"unknown|0|\d{1,6}-\d{1,6}|over \d{1,6}")
FIELDS = {
    "thread": re.compile(r"[0-9a-f]{16}"),
    "child": re.compile(r"[0-9a-f]{16}"),
    "contact": re.compile(r"[0-9a-f]{12}"),
    "version": re.compile(r"unknown|[\d.]{1,20}"),
    "outcome": re.compile("ok|error|timeout|killed|reset|deleted|other"),
    "reason": re.compile("new|reset|idle|daily|compaction|deleted|shutdown|restart|unknown|other"),
    **{k: WORD for k in ("channel", "tool", "provider", "model")},
    **{k: SIZE for k in ("length", "input", "output")},
}
WHOLE = {"openclaw started", "openclaw stopped"}  # about the assistant, not about one thread
KINDS = WHOLE | {
    "message received",
    "text written",
    "message sent",
    "message failed",
    "tool call",
    "model call",
    "thread started",
    "thread ended",
    "stopped",
    "subagent started",
    "subagent ended",
}
NOTE = (
    "swint never gets text, names, numbers or chat ids. It does see when and how often this assistant is in touch "
    "with each contact, under a pseudonym. Sent messages may be missing: not every channel reports them."
)
ALIVE = 20  # seconds after which the plugin, or this watch, counts as gone


def place(root=None):
    return Path(root or os.environ.get("OPENCLAW_STATE_DIR", Path.home() / ".openclaw")) / "agents"


def sessions(root=None):
    """The assistants on this machine, by the names of OpenClaw's folders. Nothing in them is read."""
    root = place(root)
    try:
        return sorted(
            (p for p in root.iterdir() if NAME.fullmatch(p.name) and p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []


def title(path):
    return f"OpenClaw assistant {path.name}"


def find(query, paths):
    return [p for p in paths if p.name == query.strip().lower()]


def session_of(path):
    """Its name, which becomes the name of a folder, so nothing else may come out."""
    if not NAME.fullmatch(path.name):
        raise ValueError("not an OpenClaw assistant")
    return path.name


def private(folder):
    """Makes the folder if needed, and refuses one that others could read or that belongs to somebody else."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    s = os.lstat(folder)
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
        raise RuntimeError(f"{folder} must be a folder that only you can read: chmod 700 it, or move it away")
    return folder


def secret(folder):
    """The key behind the pseudonyms, made by whoever comes first: this or the plugin."""
    path = private(folder) / "pseudonym.key"
    try:
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_hex(32) + "\n")
    except FileExistsError:
        pass
    text = path.read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        raise RuntimeError(f"{path} is damaged. Without it contacts get new pseudonyms: remove it to start over")
    return bytes.fromhex(text)


def fact(line):
    """One line of the plugin with only what is known and well formed, or None."""
    try:
        d = json.loads(line)
    except ValueError:
        return None
    whole = lambda v, most: isinstance(v, int) and not isinstance(v, bool) and 0 <= v < most
    if (
        not isinstance(d, dict)
        or d.get("v") != 1
        or d.get("what") not in KINDS
        or not whole(d.get("n"), 2**53)
        or not whole(d.get("t"), 32503680000000)
    ):
        return None
    out = {"n": d["n"], "t": d["t"], "what": d["what"]}
    for k, rule in FIELDS.items():
        if isinstance(d.get(k), str) and rule.fullmatch(d[k]):
            out[k] = redact_text(d[k])
    for k in ("ms", "files"):
        if whole(d.get(k), 10**9):
            out[k] = d[k]
    for k in ("failed", "subagent"):
        if isinstance(d.get(k), bool):
            out[k] = d[k]
    return out if d["what"] in WHOLE or "thread" in out else None


def contact(key, assistant, channel, who):
    """The pseudonym the plugin gives this person."""
    return hmac.new(key, "\0".join(("contact", assistant, channel, who)).encode(), hashlib.sha256).hexdigest()[:12]


def mine(folder):
    """The owner's own pseudonyms. Their ids are kept nowhere."""
    try:
        return set(re.findall(r"^[0-9a-f]{12}$", (folder / "owner").read_text(), re.M))
    except OSError:
        return set()


def add_mine(folder, pseudonym):
    all_ = mine(private(folder)) | {pseudonym}
    replace(folder / "owner", "".join(x + "\n" for x in sorted(all_)))


def replace(path, text):
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    os.replace(tmp, path)


def new_key(top):
    """Makes new pseudonyms for everybody. Not while a watch runs: it would mix old and new ones."""
    secret(top)
    folders, held = [p for p in top.iterdir() if p.is_dir() and NAME.fullmatch(p.name)], []
    try:
        for p in folders:
            held.append(alone(p))
        if any(writes(p) for p in folders):  # it goes on for a moment after a watch that was cut off
            raise RuntimeError("a watch ended just now: try again in half a minute")
        if any(next(p.glob(x), None) for p in folders for x in ("*.jsonl", "*.taken")):
            raise RuntimeError("some facts are not sent yet: run the watch once more, then make the new key")
        replace(top / "pseudonym.key", secrets.token_hex(32) + "\n")
        for p in folders:
            for x in ("owner", "known.json"):  # both are about the old pseudonyms
                (p / x).unlink(missing_ok=True)
    finally:
        for lock in held:
            lock.close()


def writes(folder):
    """Whether the plugin still takes this assistant for watched."""
    try:
        return abs(time.time() - os.lstat(folder / "watching").st_mtime) < ALIVE + 5
    except OSError:
        return False


def said(f):
    """A note in swint's own words: there are no others."""
    more = [
        f"on {f['channel']}" if "channel" in f else "",
        f"{f['length'].replace('-', ' to ')} characters" if f.get("length", "unknown") != "unknown" else "",
        f.get("outcome") or f.get("reason") or "",
        f"version {f['version']}" if "version" in f else "",
    ]
    return ", ".join([f["what"].capitalize().replace("Openclaw", "OpenClaw"), *(x for x in more if x)])


class Assistant:
    """Turns facts into what the API takes. `known` is what has to outlive this process: where each subagent belongs,
    the channel of a thread, and the last number from each start of the plugin."""

    def __init__(self, name, key, known=None, swarm=None, swarm_name=None, role="agent"):
        self.name, self.role, self.mine, known = name, role, set(), known if isinstance(known, dict) else {}
        self.parents, self.channels, self.last = (
            {k: v for k, v in (known.get(x) if isinstance(known.get(x), dict) else {}).items()}
            for x in ("parents", "channels", "last")
        )
        self.id = "oc-" + hmac.new(key, b"assistant\0" + name.encode(), hashlib.sha256).hexdigest()[:16]
        self.swarm, self.swarm_name = swarm or self.id, swarm_name or (None if swarm else f"{name} (OpenClaw)")

    def known(self):
        return {
            "parents": dict(list(self.parents.items())[-2000:]),
            "channels": dict(list(self.channels.items())[-2000:]),
            "last": dict(list(self.last.items())[-20:]),
        }

    def root(self, thread):
        for _ in range(10):
            if thread not in self.parents:
                break
            thread = self.parents[thread]
        return thread

    def run(self, thread=None):
        name = self.name if thread is None else f"{self.channels.get(thread, 'Thread')} {thread[:4]}"
        return {
            "id": self.id if thread is None else f"oc-{thread}",
            "name": name,
            "swarm": self.swarm,
            **({"swarm_name": self.swarm_name} if self.swarm_name else {}),
            "config": {
                "harness": "openclaw",
                "assistant": thread is None,
                **({} if thread is None else {"heartbeat_from": self.name}),
            },
        }

    def agent(self, thread=None):
        me = {"harness": "openclaw", "capabilities": {"actions": []}}
        if thread is None or thread not in self.parents:
            return {**me, "id": "main", "name": self.name, "role": self.role}
        up = self.parents[thread]
        return {
            **me,
            "id": f"agent-{thread}",
            "name": "subagent",
            "role": "subagent",
            "parent_id": f"agent-{up}" if up in self.parents else "main",
        }

    def bodies(self, facts):
        """`facts`: (which start of the plugin, fact). One body per run, in the order things happened."""
        facts, out = sorted(facts, key=lambda x: (x[1]["t"], x[0], x[1]["n"])), {}

        def put(start, f, part, kind, payload, thread=None):
            top = None if thread is None else self.root(thread)
            b, a = out.setdefault(top, {"run": self.run(top), "agents": {}, "events": []}), self.agent(thread)
            b["agents"][a["id"]] = a
            b["events"].append(
                {
                    "id": ulid(
                        f["t"] / 1000,
                        int(hashlib.sha256(f"{self.id}:{start}:{f['n']}:{part}".encode()).hexdigest()[:20], 16),
                    ),
                    "ts": datetime.fromtimestamp(f["t"] / 1000, timezone.utc).isoformat(),
                    "kind": kind,
                    "agent_id": a["id"],
                    "payload": {k: v for k, v in payload.items() if v is not None},
                    "refs": None,
                }
            )

        for _, f in facts:  # first, so that a subagent's own facts find their place in any order
            if f["what"] == "subagent started" and "child" in f and self.root(f["thread"]) != f["child"]:
                self.parents.setdefault(f["child"], f["thread"])
            if f["what"] == "message received" and f.get("channel", "other") != "other":
                self.channels.setdefault(f["thread"], f["channel"])
        for start, f in sorted(facts, key=lambda x: (x[0], x[1]["n"])):
            want = self.last.get(start, f["n"] - 1) + 1
            if f["n"] > want:
                put(
                    start,
                    f,
                    "gap",
                    "annotation",
                    {
                        "subtype": "gap",
                        "text": f"{f['n'] - want} facts are missing: the plugin could not keep them",
                        "lost": f["n"] - want,
                    },
                )
            self.last[start] = max(f["n"], want - 1)
        for start, f in facts:
            what, size = f["what"], lambda k: {"length": f.get(k, "unknown")}
            do = lambda kind, payload, part=0: put(
                start, f, part, kind, payload, None if what in WHOLE else f["thread"]
            )
            if what == "message received":
                do(
                    "message",
                    {
                        "from": "unknown"
                        if "contact" not in f
                        else "owner"
                        if f["contact"] in self.mine
                        else f"contact {f['contact']}",
                        "via": f.get("channel"),
                        "text": size("length"),
                        "files": f.get("files"),
                    },
                )
            elif what == "text written":
                do("output", {"text": size("length")})
            elif what == "tool call":
                call = f"{start}-{f['n']}"
                do("tool_call", {"tool": f.get("tool", "other"), "call_id": call, "input": size("input")})
                do(
                    "tool_result",
                    {
                        "call_id": call,
                        "is_error": f.get("failed", False),
                        "output": size("output"),
                        "duration_ms": f.get("ms"),
                    },
                    1,
                )
            elif what == "model call":
                do(
                    "model_call",
                    {
                        "model": f.get("model"),
                        "provider": f.get("provider"),
                        "duration_ms": f.get("ms"),
                        "failed": f.get("failed") or None,
                    },
                )
            else:
                do(
                    "annotation",
                    {
                        "subtype": what,
                        "text": said(f),
                        **{k: f.get(k) for k in ("channel", "length", "reason", "outcome", "version")},
                        "subagent": f"agent-{f['child']}" if "child" in f else None,
                    },
                )
        return [{**b, "agents": list(b["agents"].values())} for b in out.values()]


def take(folder):
    """Moves what the plugin has written out of its way. It opens its file anew for each line, so the next one starts a
    new file, and a line it is just writing is whole by the next look: what was moved is read then, and removed once it
    is sent."""
    ready = sorted(folder.glob("*.taken"))
    for p in sorted(folder.glob("*.jsonl")):
        try:
            os.rename(p, folder / f"{p.stem}.{time.time_ns()}.taken")
        except FileNotFoundError:
            pass
    return ready


def read(paths):
    found, bad = [], 0
    for p in paths:
        start = p.name.split(".")[0].rpartition("-")[0]
        if not re.fullmatch(r"\d{1,20}-\d{1,10}", start) or p.is_symlink() or not p.is_file():
            continue
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                x = fact(line) if len(line) < 5000 else None
                bad += x is None
                if x:
                    found.append((start, x))
    return found, bad


def plugin(folder):
    """The version of OpenClaw that the plugin runs in, or None if it gives no sign of life."""
    try:
        p = folder / "plugin"
        if abs(time.time() - os.lstat(p).st_mtime) > ALIVE:
            return None
        v = json.loads(p.read_text()).get("version")
        return v if isinstance(v, str) and FIELDS["version"].fullmatch(v) else "unknown"
    except (OSError, ValueError, AttributeError):
        return None


_held = {}


def alone(folder):
    """The lock of one watch. Whoever has it is the only one; the plugin takes no notice of it."""
    import fcntl

    lock = open(os.open(folder / "lock", os.O_RDWR | os.O_CREAT, 0o600), "r+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        raise RuntimeError("another watch of this assistant is running")
    return lock


def hold(folder):
    """Says that somebody watches, from a thread of its own: also while swint is unreachable, so that nothing is missed
    then. Ends with the process."""
    if folder in _held:
        return
    lock = alone(folder)
    end = threading.Event()

    def touch():
        with open(os.open(folder / "watching", os.O_WRONLY | os.O_CREAT, 0o600), "w"):
            os.utime(folder / "watching")

    def go_on():
        while not end.wait(ALIVE / 4):
            touch()

    touch()  # before this returns, so that the plugin writes from now on
    t = threading.Thread(target=go_on, name="swint-watching", daemon=True)
    _held[folder] = (lock, end, t)
    t.start()


def release(folder):
    lock, end, t = _held.pop(folder, (None, None, None))
    if lock:
        end.set()
        t.join(2)
        try:
            os.unlink(folder / "watching")
        except FileNotFoundError:
            pass
        lock.close()


def done(path, root=None):
    release(Path(root or FOLDER) / path.name)


def sync(
    path,
    transport,
    capture=CAPTURE,
    role="agent",
    follow=True,
    offsets=None,
    log=print,
    poll=1.0,
    swarm=None,
    swarm_name=None,
    root=None,
    rounds=None,
    batch=500,
):
    """Sends what the plugin writes about one assistant, until it is stopped. `rounds` ends it after so many looks, for
    tests."""
    top = Path(root or FOLDER)
    key, folder = secret(top), private(top / path.name)
    hold(folder)
    state = folder / "known.json"
    try:
        known = json.loads(state.read_text())
    except (OSError, ValueError):
        known = {}
    a, sent, beat, there, began = (
        Assistant(path.name, key, known, swarm, swarm_name, role),
        0,
        None,
        None,
        time.monotonic(),
    )

    def send(body, what):
        """If swint has deleted it, the assistant starts anew there: what the plugin wrote before was sent once and
        isn't kept here."""
        if not accepted(transport, body, what):
            if not accepted(transport, {**body, "again": True}, what):
                raise ConnectionError("swint is still deleting what it had of this assistant")
            log(
                "swint had deleted what it knew of this assistant, as nothing had come for a long time. It starts "
                "anew there"
            )

    while rounds is None or rounds > 0:
        ready = take(folder)
        facts, bad = read(ready)
        a.mine = mine(folder)
        if bad:
            log(f"{bad} lines of the plugin were not understood and are left out")
        for b in a.bodies(facts):
            for i in range(0, len(b["events"]), batch):
                some = b["events"][i : i + batch]
                who = {e["agent_id"] for e in some}
                part = {**b, "events": some, "agents": [x for x in b["agents"] if x["id"] in who]}
                try:
                    send(part, "batch")
                    sent += len(part["events"])
                except ServerError as e:  # one bad batch must not block the rest
                    log(
                        f"{e}; set {len(part['events'])} events aside in {spool(part, transport)}, carrying on "
                        "(`swint flush` resends them)"
                    )
        if facts:
            replace(state, json.dumps(a.known()))
        for p in ready:
            p.unlink()
        version = plugin(folder)
        if bool(version) != there and (version or time.monotonic() - began > ALIVE):
            there = bool(version)
            log(
                f"the plugin answers, in OpenClaw {version}"
                if version
                else "the plugin does not answer: is OpenClaw running, with the plugin switched on? Until then this "
                "assistant shows as disconnected"
            )
        # without the plugin nothing is seen, so nothing says otherwise
        if version and (beat is None or time.monotonic() - beat >= BEAT):
            try:
                send({"run": a.run(), "agents": [a.agent()], "events": [], "heartbeat": True}, "heartbeat")
            except ServerError:
                pass
            beat = time.monotonic()
        if rounds is not None:
            rounds -= 1
        time.sleep(poll)
    return sent
