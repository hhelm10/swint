"""The swint client: runs, agents and events, sent in the background in batches.

Sending never blocks or breaks the agent. If swint is unreachable, batches are retried with backoff
and, when the run finishes, anything still unsent is spooled to disk and sent by `swint flush`."""

import hashlib
import json
import math
import os
import queue
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .redact import redact, shape

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CONFIG = Path(os.environ.get("SWINT_CONFIG", Path.home() / ".config" / "swint" / "config.json"))
SPOOL = Path(os.environ.get("SWINT_SPOOL", Path.home() / ".cache" / "swint" / "spool"))


def ulid(ts=None, rand=None):
    """A ULID: 48 bits of milliseconds then 80 random bits (or `rand`, for deterministic ids)."""
    # a time before 1970 or after 10889, as a broken transcript may give, still makes a ULID
    ms = min(max(int((ts if ts is not None else time.time()) * 1000), 0), (1 << 48) - 1)
    r = rand if rand is not None else random.SystemRandom().getrandbits(80)
    n = (ms << 80) | (r & ((1 << 80) - 1))
    return "".join(CROCKFORD[(n >> (5 * i)) & 31] for i in range(25, -1, -1))


UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def clean(v):
    """Make any JSON value one the server can store: NUL and unpaired surrogates become U+FFFD, in keys too, and
    numbers too large for a float (1e999 parses as infinity) become null."""
    if isinstance(v, str):
        return UNSTORABLE.sub("\ufffd", v)
    if isinstance(v, dict):
        return {clean(k): clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [clean(x) for x in v]
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def now():
    return datetime.now(timezone.utc)


def iso(t):
    if isinstance(t, (int, float)):
        t = datetime.fromtimestamp(t, timezone.utc)
    return t.isoformat()


def settings(url=None, key=None):
    """(url, key, ca). `ca` is the PEM text of the CA to trust instead of the system ones, or None."""
    cfg = {}
    if CONFIG.exists():
        cfg = json.loads(CONFIG.read_text())
    url = url or os.environ.get("SWINT_URL") or cfg.get("url")
    key = key or os.environ.get("SWINT_API_KEY") or cfg.get("key")
    ca_file = os.environ.get("SWINT_CA")
    ca = Path(ca_file).read_text() if ca_file else cfg.get("ca")
    return url, key, ca


def check_url(url):
    """Keys and transcripts only ever travel over HTTPS; there is no override."""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        raise ValueError("the swint URL must start with https://")
    return url.rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could carry the key to another host or to plain HTTP, so it is an error."""

    def redirect_request(self, *args, **kwargs):
        return None


def opener(ca=None):
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cadata=ca)), _NoRedirect
    )


class ServerError(ConnectionError):
    """swint answered every attempt at a batch with a 5xx: reachable, but unable to take this batch now."""

    def __init__(self, status):
        super().__init__(f"swint answered HTTP {status}")
        self.status = status


MOST = 16 * 1024 * 1024  # bytes of one answer of swint: its largest pages are 2 MiB of signed text


def answer(r, most=MOST):
    """The JSON in an answer of swint. ValueError if it is longer than `most`: whoever took over the API must not fill
    this machine's memory."""
    data = r.read(most + 1)
    if len(data) > most:
        raise ValueError(f"swint's answer is longer than {most:,} bytes")
    return json.loads(data)


def retry_after(e, most=60):
    """The seconds that swint asked to wait before the next try, in `Retry-After`, or 0. At most `most`."""
    v = e.headers.get("Retry-After", "") if isinstance(e, urllib.error.HTTPError) and e.headers is not None else ""
    return min(int(v), most) if isinstance(v, str) and v.isascii() and v.isdigit() else 0


GONE = 410  # swint deleted the run, as nothing had arrived for it for many days


def accepted(transport, body, what="batch"):
    """Sends it. False if swint has deleted the run meanwhile and wants to hear of it from the beginning; any other
    refusal is an error."""
    if transport.send(body) is not None:
        return True
    if transport.failed[-1][0] == GONE:
        return False
    raise RuntimeError(f"swint rejected a {what}: {transport.failed[-1]}")


def newer(theirs, ours):
    """The version that swint names, if it is a newer one. Anything else than 1.2.3 and 1.2.3.dev4, which comes before
    1.2.3, is ignored."""
    if not isinstance(theirs, str) or not re.fullmatch(r"[0-9]{1,4}(\.[0-9]{1,4}){2}(\.dev[0-9]{1,4})?", theirs):
        return None

    def order(version):
        numbers, _, dev = version.partition(".dev")
        return [int(n) for n in numbers.split(".")], int(dev) if dev else math.inf

    return theirs if order(theirs) > order(ours) else None


MAX_BODY = 3 * 1024 * 1024  # bytes of one batch; swint takes 4 MB


class Transport:
    """POSTs batches to /v1/ingest from a daemon thread."""

    def __init__(self, url, key, max_batch=500, interval=1.0, timeout=10, ca=None, tell=None):
        """`tell` is called once, with a line for the person, if swint knows a newer client than this one."""
        self.tell = tell
        self.url, self.key, self.opener = check_url(url), key, opener(ca)
        self.max_batch, self.interval, self.timeout = max_batch, interval, timeout
        self.q = queue.Queue()
        self.failed = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="swint-sender", daemon=True)
        self.thread.start()

    def post(self, body):
        data = json.dumps(clean(body), default=str).encode()
        req = urllib.request.Request(
            self.url + "/v1/ingest",
            data=data,
            method="POST",
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
        )
        with self.opener.open(req, timeout=self.timeout) as r:
            reply = answer(r)
        self._compare(reply)
        return reply

    def ask(self, path, body):
        """One question to swint, answered or an error."""
        req = urllib.request.Request(
            self.url + path,
            data=json.dumps(clean(body)).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
        )
        with self.opener.open(req, timeout=self.timeout) as r:
            return answer(r)

    def _compare(self, reply):
        from . import __version__

        version = newer(reply.get("client"), __version__) if self.tell and isinstance(reply, dict) else None
        if version:
            tell, self.tell = self.tell, None
            tell(
                f"there is a newer swint, {version}; this is {__version__}. Update it the way you installed it, for "
                "example with `uv tool upgrade swint`, and start this again"
            )

    def send(self, body, tries=5):
        """Returns the server's reply, or None if it rejected the batch for good (see self.failed).
        Raises ServerError if it kept answering 5xx, ConnectionError if it could not be reached."""
        n = len(body.get("events", ()))
        # in halves. After an error the whole may be sent again, as every event keeps its id
        if n > 1 and len(json.dumps(body, default=str)) > MAX_BODY:
            first = self.send(
                {
                    **{k: v for k, v in body.items() if k not in ("edges", "exact_edges")},
                    "events": body["events"][: n // 2],
                },
                tries,
            )
            last = self.send({**body, "events": body["events"][n // 2 :]}, tries)
            return last if first else None
        delay, error = 0.5, None
        for i in range(tries):
            asked = 0
            try:
                return self.post(body)
            except urllib.error.HTTPError as e:
                if e.code in (400, 401, 403, 404, 410, 413, 422):  # will never succeed as sent
                    self.failed.append((e.code, e.read(500).decode(errors="replace")))
                    return None
                error = ServerError(e.code) if e.code >= 500 else ConnectionError(f"swint answered HTTP {e.code}")
                asked = retry_after(e)
            except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
                error = ConnectionError(f"swint is unreachable ({type(getattr(e, 'reason', e)).__name__})")
            # what a proxy says, or more than any answer of swint: the batch can be sent again
            except (ValueError, RecursionError):
                error = ConnectionError("swint's answer was not understood")
            if i < tries - 1:
                time.sleep(max(delay, asked))
                delay = min(delay * 2, 30)
        raise error

    def _drain(self, limit):
        items = []
        while len(items) < limit:
            try:
                items.append(self.q.get_nowait())
            except queue.Empty:
                break
        return items

    def _loop(self):
        while not self.stop.is_set() or not self.q.empty():
            self.stop.wait(self.interval)
            items = self._drain(self.max_batch)
            if not items:
                continue
            by_run = {}
            for run, agents, ev, *edge in items:
                b = by_run.setdefault(run["id"], {"run": run, "agents": {}, "events": [], "exact_edges": []})
                b["exact_edges"] += edge
                b["run"] = {**b["run"], **{k: v for k, v in run.items() if v is not None}}
                for a in agents:
                    b["agents"][a["id"]] = a
                if ev:
                    b["events"].append(ev)
            for b in by_run.values():
                body = {"run": b["run"], "agents": list(b["agents"].values()), "events": b["events"]}
                if b["exact_edges"]:
                    body["exact_edges"] = b["exact_edges"]
                try:
                    self.send(body, tries=3 if self.stop.is_set() else 5)
                except ConnectionError:
                    spool(body, self)

    def close(self, timeout=30):
        self.stop.set()
        self.thread.join(timeout)


def destination(t):
    """Where a transport sends: its swint and its key's public id, never the key itself."""
    parts = str(t.key or "").split("_")
    who = parts[1] if len(parts) >= 3 and parts[0] == "swint" else hashlib.sha256(str(t.key).encode()).hexdigest()[:12]
    return f"{t.url} {who}"


def spool(body, transport=None):
    """Set a batch aside on disk, readable only by this user, for `swint flush`, with where it was going."""
    SPOOL.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = SPOOL / f"{ulid()}.json"
    tmp = p.with_suffix(".tmp")
    kept = {"spooled": 1, "to": destination(transport) if transport is not None else None, "body": body}
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(json.dumps(kept, default=str))
    os.replace(tmp, p)
    return p


class Agent:
    def __init__(self, run, id, **info):
        self.run, self.id, self.info = run, id, {"id": id, **{k: v for k, v in info.items() if v is not None}}

    def log(self, kind, payload=None, parent_id=None, ts=None, refs=None, id=None):
        return self.run.log(kind, payload, agent_id=self.id, parent_id=parent_id, ts=ts, refs=refs, id=id)

    def message(self, to, text, **extra):
        return self.log("message", {"to": to, "text": self.run.shape(text), **extra}, refs={"to": to})

    def tool_call(self, tool, input=None, call_id=None):
        return self.log("tool_call", {"tool": tool, "input": self.run.shape(input), "call_id": call_id})

    def tool_result(self, call_id, output=None, is_error=False):
        return self.log("tool_result", {"call_id": call_id, "output": self.run.shape(output), "is_error": is_error})

    def model_call(self, model, input_tokens=0, output_tokens=0, **extra):
        return self.log(
            "model_call", {"model": model, "input_tokens": input_tokens, "output_tokens": output_tokens, **extra}
        )

    def output(self, text):
        return self.log("output", {"text": self.run.shape(text)})

    def write(self, store, key, value, version=None, **extra):
        """`extra`: replaces=VERSION; for a rollback also op="rollback", restores=VERSION and by=WHO."""
        return self._memory("memory_write", store, key, value, version, extra)

    def read(self, store, key, value=None, version=None, **extra):
        return self._memory("memory_read", store, key, value, version, extra)

    def _memory(self, kind, store, key, value, version, extra):
        p = {
            "store": store,
            "key": key,
            "value": self.run.shape(value),
            **({"version": version} if version is not None else {}),
            **extra,
        }
        return self.log(kind, p, refs={"store": store})

    def state(self, state, **extra):
        return self.log("state", {"state": state, **extra})


# Fields of a payload that name things rather than say them: at the capture level metadata they stay, as tool and model
# names do (PROTOCOL.md 4.1)
NAMES = {
    "model",
    "tool",
    "call_id",
    "state",
    "to",
    "store",
    "key",
    "version",
    "replaces",
    "restores",
    "op",
    "by",
    "stop_reason",
    "speed",
    "geo",
}


def lengths(value):
    """Every string inside a JSON-like value replaced by its length, as shape() does at the level metadata."""
    if isinstance(value, str):
        return {"chars": len(value)}
    if isinstance(value, dict):
        return {k: lengths(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [lengths(v) for v in value]
    return value


class Run:
    def __init__(
        self, transport, id=None, name=None, swarm=None, config=None, capture="redacted", mode=None, replay_of=None
    ):
        self.t, self.capture = transport, capture
        self.meta = {
            "id": id or ulid(),
            "name": self.hide(name),
            "swarm": swarm,
            "config": self.hide(config),
            **({"mode": mode} if mode else {}),
            **({"replay_of": replay_of} if replay_of else {}),
        }
        self.agents = {}

    @property
    def id(self):
        return self.meta["id"]

    def shape(self, value):
        return shape(value, self.capture) if value is not None else None

    def hide(self, value):
        """The secrets in it replaced, unless capture is full. A text that shape() redacted comes through as it was."""
        return value if self.capture == "full" or value is None else redact(value)

    def payload(self, payload):
        """At the level metadata, every text in it is sent as its length only, apart from the names in NAMES. Otherwise
        secrets are replaced, unless capture is full."""
        payload = self.hide(payload or {})
        if self.capture != "metadata":
            return payload
        if not isinstance(payload, dict):
            return lengths(payload)
        return {
            k: v if k in NAMES and isinstance(v, (str, int, float, bool, type(None))) else lengths(v)
            for k, v in payload.items()
        }

    def agent(self, id, name=None, role=None, model=None, harness=None, kind="instrumented", actions=None):
        a = Agent(
            self,
            id,
            name=self.hide(name),
            role=self.hide(role),
            model=self.hide(model),
            harness=harness,
            kind=kind,
            capabilities={"actions": actions} if actions else None,
        )
        self.agents[id] = a
        self.t.q.put((self.meta, [a.info], None))
        return a

    def log(self, kind, payload=None, agent_id=None, parent_id=None, ts=None, refs=None, id=None):
        t = ts or now()
        ev = {
            "id": id or ulid(t.timestamp() if isinstance(t, datetime) else t),
            "ts": iso(t),
            "kind": kind,
            "agent_id": agent_id,
            "parent_id": parent_id,
            "payload": self.payload(payload),
            "refs": refs,
        }
        self.t.q.put((self.meta, [], ev))
        return ev["id"]

    def edge(self, kind, source, target, ts=None, id=None, **more):
        """For a broker only, with a key that has the scope `broker`: `source` reached `target`, both agent ids of this
        run.
        kind: messages, forks, or shares-store with store, key and version. more: evidence and receipt (event ids),
        refused (why)."""
        t = ts or now()
        e = {
            "id": id or ulid(t.timestamp() if isinstance(t, datetime) else t),
            "ts": iso(t),
            "kind": kind,
            "from": source,
            "to": target,
            **self.hide(more),
        }
        self.t.q.put((self.meta, [], None, e))
        return e["id"]

    def finish(self, state="finished", **extra):
        self.log("state", {"state": state, **extra})
        self.t.close()

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        self.finish("failed" if et else "finished")


def init(
    project=None,
    id=None,
    name=None,
    swarm=None,
    config=None,
    capture="redacted",
    url=None,
    key=None,
    mode=None,
    replay_of=None,
    ca=None,
):
    """Start a run. The key decides the project; `project` is for the reader of the code and is not checked.
    mode: "dry-run" or "replay" when the model calls it reports were not really made; replay_of: what it replays.
    ca: the PEM text of a certificate authority to trust instead of the system's."""
    url, key, own = settings(url, key)
    ca = ca or own
    if not url or not key:
        raise RuntimeError("swint is not configured: run `swint login` or set SWINT_URL and SWINT_API_KEY")
    return Run(
        Transport(url, key, ca=ca),
        id=id,
        name=name,
        swarm=swarm,
        config=config,
        capture=capture,
        mode=mode,
        replay_of=replay_of,
    )
