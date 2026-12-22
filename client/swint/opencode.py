"""Sessions of OpenCode 2 as swint events, read from OpenCode's own server on this machine.

Each session is a run "opencode-<session id>". OpenCode keeps its sessions in a server that runs in the background. That
server writes where it listens, with a password, to ~/.local/state/opencode/service.json, which only its owner may read.
The watch reads that file when it starts, keeps the password in memory only, and sends it nowhere but to that server on
this machine. It makes only the calls in CALLS, to 127.0.0.1, without a proxy and without following a redirect. Reading
is all it does unless the person allows more: messages with -w, which OpenCode takes as a prompt of the person's, as
the operator speaks for them, and a stop with -x, which interrupts the session and each of its subagents. OpenCode
cannot be paused here.

The main agent is "main". A subagent is a session of its own, whose parent is the session that started it, and is
"agent-<session id>". Reasoning is never sent."""

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from . import media
from .client import ServerError, spool, ulid
from .redact import redact, redact_text, shape

TITLE, RUN = "OpenCode", "opencode-"  # what harnesses.py asks of every harness
CAPTURES, TAKES = ("redacted", "metadata", "full"), ("message", "stop")
FIRST, LAST = (2, 6, 4), (2, 6, 4)  # the versions this was tested with, the oldest and the newest
NOTE = (
    "Read from OpenCode's own server on this machine, with the password in its service.json, which stays in this "
    "process. Tested with OpenCode 2.6.4 on Linux."
)
ARRIVES = (
    "Messages arrive before OpenCode's next call to the model: at once if the session is idle, starting a turn, "
    "otherwise between\n"
    "two steps of its work. While OpenCode asks you for a permission, they wait."
)
CANNOT = (
    "The console can stop OpenCode, but can't yet pause, resume or connect it with other agents.\n"
    "A stop interrupts the session and each of its subagents; you can give it a new prompt afterwards."
)

# Every call that the watch makes to OpenCode's server. Nothing else can be asked for: tests/test_opencode.py fails if
# this grows.
CALLS = {
    ("GET", "/api/session"),  # the sessions, and those whose parent is one of them
    ("GET", "/api/session/{id}"),  # one session: its title, folder and times
    ("GET", "/api/session/{id}/message"),  # its messages
    ("POST", "/api/session/{id}/prompt"),  # a message from the operator, with -w
    ("POST", "/api/session/{id}/interrupt"),  # a stop, with -x
}
QUERY = {"limit", "order", "cursor", "parentID"}
SESSION = re.compile(r"ses_[0-9A-Za-z]{16,64}")
MESSAGE = re.compile(r"msg_[0-9A-Za-z]{16,64}")
HOSTS = {"127.0.0.1": "127.0.0.1", "localhost": "127.0.0.1", "::1": "::1"}
# a model's price is known only from its maker; others host at their own prices
MAKERS = {"anthropic", "openai", "google"}
SUBAGENT = "You are a subagent spawned by another session.\n"
RESULT = re.compile(r'<background-result kind="subagent"[^>]*>\n?(.*?)\n?</background-result>\s*', re.S)
QUIET = {"agent-switched", "model-switched", "location-switched"}
POLL, LOOK, BEAT, PAGE = 1.0, 5, 30, 200  # seconds between looks for messages and for subagents, heartbeat; page size
HELD = 5000  # events held at most before they are sent, when a long session is read


# Where Linux says who listens on which port, and the addresses there (hex, as it writes them) at which a server answers
# to ours, including one that listens on every address
NET = {
    "/proc/net/tcp": {"127.0.0.1": {"0100007F", "00000000"}, "::1": set()},
    "/proc/net/tcp6": {
        "127.0.0.1": {"0000000000000000FFFF00000100007F", "0" * 32},
        "::1": {"00000000000000000000000001000000", "0" * 32},
    },
}


class Unknown(RuntimeError):
    """OpenCode cannot be read here, with the reason in plain words."""


def registration():
    """Where OpenCode's server says where it is. An empty XDG_STATE_HOME counts as unset, as in OpenCode."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "opencode" / "service.json"


def place():
    return registration().parent


class Server:
    """OpenCode's server on this machine. The password is only in `_auth`, which goes into one header and nowhere
    else."""

    __slots__ = ("host", "port", "version", "_auth")

    def __init__(self, host, port, version, auth):
        self.host, self.port, self.version, self._auth = host, port, version, auth

    def __repr__(self):
        return f"<OpenCode {'.'.join(map(str, self.version))} on {self.host}:{self.port}>"

    @classmethod
    def open(cls, path=None):
        """Reads service.json. Missing, readable by others or not as expected: Unknown, with the reason."""
        path = Path(path or registration())
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            raise Unknown(
                f"OpenCode's server isn't running: there is no {path}. Start OpenCode, or its server with `opencode "
                "service start`. A session started with --standalone can't be watched."
            ) from None
        except OSError as e:
            raise Unknown(f"could not read {path}: {e.strerror}") from None
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise Unknown(f"{path} is not a plain file, so swint does not use it")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise Unknown(f"{path} belongs to another user, so swint does not use the password in it")
            if st.st_mode & 0o077:
                raise Unknown(
                    f"{path} can be read or changed by other users of this machine (its mode is "
                    f"{stat.S_IMODE(st.st_mode):o}), so swint does not use the password in it. OpenCode makes it "
                    "readable by its owner only; swint leaves it as it is"
                )
            raw = f.read(65536)
        try:
            d = json.loads(raw)
            url, password, version = d["url"], d["password"], d["version"]
            if not (isinstance(url, str) and isinstance(password, str) and password and isinstance(version, str)):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise Unknown(f"{path} is not as swint knows it from OpenCode {'.'.join(map(str, LAST))}") from None
        u = urlsplit(url)
        try:
            port = u.port
        except ValueError:
            port = None
        if (
            u.scheme != "http"
            or u.hostname not in HOSTS
            or not port
            or u.username
            or u.password
            or u.path not in ("", "/")
            or u.query
            or u.fragment
        ):
            raise Unknown(
                "OpenCode's server is not on this machine (127.0.0.1), so swint does not send it the password"
            )
        auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        return cls(HOSTS[u.hostname], port, parse_version(version), auth)

    def _call(self, method, template, id=None, query=None, body=None, timeout=10):
        """One of CALLS. The answer's JSON, or Unknown with the reason, which never holds the password."""
        if (method, template) not in CALLS:
            raise ValueError(f"not a call that swint makes to OpenCode: {method} {template}")
        if ("{id}" in template) != (id is not None) or (id is not None and not SESSION.fullmatch(id)):
            raise ValueError("not a session of OpenCode")
        query = {k: v for k, v in (query or {}).items() if v is not None}
        if set(query) - QUERY or not all(isinstance(v, str) for v in query.values()):
            raise ValueError("not a question that swint asks OpenCode")
        target = template.replace("{id}", id or "") + (f"?{urlencode(query)}" if query else "")
        if (method == "POST") != (body is not None):
            raise ValueError("a body goes with a POST, and only there")
        data = None if body is None else json.dumps(body).encode()
        # never a proxy, and it follows no redirect
        c = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            c.connect()
            whose = listeners(self.host, self.port) if hasattr(os, "getuid") else None
            # now that it listens there, nobody else can take the port until it stops
            if whose is not None and whose != {os.getuid()}:
                raise Unknown(
                    f"another user of this machine listens on {self.host}:{self.port}, where service.json says "
                    "OpenCode's server is, so swint does not send it the password. OpenCode's server has probably "
                    "stopped: start it again"
                )
            c.request(
                method,
                target,
                data,
                {
                    "Authorization": self._auth,
                    "Accept": "application/json",
                    **({"Content-Type": "application/json"} if data else {}),
                },
            )
            r = c.getresponse()
            body = r.read(64 << 20)
        except (OSError, http.client.HTTPException) as e:
            raise ConnectionError(
                f"OpenCode's server on {self.host}:{self.port} does not answer ({type(e).__name__})"
            ) from None
        finally:
            c.close()
        if r.status == 401:
            raise Unknown("OpenCode's server didn't accept its own password; it may have restarted. Watch again.")
        if r.status == 404 and id:
            raise Unknown(f"OpenCode has no session {id} (any more).")
        if r.status != 200:
            raise Unknown(f"OpenCode's server answered {r.status} to {method} {template}")
        try:
            return json.loads(body)
        except ValueError:
            raise Unknown(f"OpenCode's server sent something that is not JSON for {method} {template}") from None

    def sessions(self, parent=None):
        """The sessions, newest first; with `parent`, those that it started."""
        out, query = [], {"limit": str(PAGE), "order": "desc", "parentID": parent}
        for _ in range(50 if parent else 1):  # all subagents; of the others the 200 most recent
            d = self._call("GET", "/api/session", query=query)
            page = d.get("data") if isinstance(d, dict) else None
            if not isinstance(page, list):
                raise Unknown("OpenCode's list of sessions is not as swint knows it")
            out += [
                s for s in page if isinstance(s, dict) and isinstance(s.get("id"), str) and SESSION.fullmatch(s["id"])
            ]
            nxt = (d.get("cursor") or {}).get("next")
            if not page or not isinstance(nxt, str):
                break
            query = {"cursor": nxt}
        return out

    def session(self, id):
        d = self._call("GET", "/api/session/{id}", id)
        s = d.get("data") if isinstance(d, dict) else None
        if not isinstance(s, dict) or s.get("id") != id:
            raise Unknown("OpenCode's answer about a session is not as swint knows it")
        return s

    def messages(self, id, after=None):
        """The session's messages after the one with the id `after`, or all, oldest first, one page at a time. In
        OpenCode's order, which is the order in which they came: a message that waited in the inbox, such as one from
        swint, comes later than its id says. Stops at a cursor it was given before."""
        query, used = ({"cursor": cursor_after(after)} if after else {"limit": str(PAGE), "order": "asc"}), set()
        while True:
            d = self._call("GET", "/api/session/{id}/message", id, query)
            page = d.get("data") if isinstance(d, dict) else None
            if not isinstance(page, list):
                raise Unknown("OpenCode's list of messages is not as swint knows it")
            for m in page:
                if not (
                    isinstance(m, dict)
                    and isinstance(m.get("id"), str)
                    and MESSAGE.fullmatch(m["id"])
                    and isinstance(m.get("type"), str)
                ):
                    raise Unknown(
                        f"OpenCode {'.'.join(map(str, self.version))} writes messages in a form that swint does not "
                        "know yet"
                    )
            yield from page
            nxt = d["cursor"].get("next") if isinstance(d.get("cursor"), dict) else None
            if not page or not isinstance(nxt, str) or nxt in used:
                return
            used.add(nxt)
            query = {"cursor": nxt}

    def say(self, id, message, text, swint_id):
        """Adds the operator's message as a prompt of the person's, which OpenCode records as such. Our id goes in its
        metadata, which the model doesn't see. The same `message` id again adds nothing."""
        d = self._call(
            "POST",
            "/api/session/{id}/prompt",
            id,
            body={"id": message, "text": text, "metadata": {"swint": swint_id}, "delivery": "steer"},
        )
        if not isinstance(d, dict) or not isinstance(d.get("data"), dict) or d["data"].get("id") != message:
            raise Unknown("OpenCode's answer to a message is not as swint knows it")

    def interrupt(self, id):
        """Whether OpenCode stopped something that ran in the session."""
        d = self._call("POST", "/api/session/{id}/interrupt", id, body={})
        return bool(isinstance(d, dict) and d.get("interrupted"))


def listeners(host, port):
    """The users that listen on host:port of this machine, from /proc/net. None where that can't be seen, as on macOS,
    or where it shows nobody there: then the watch goes on as before."""
    seen, read = set(), False
    for path, at in NET.items():
        try:
            with open(path) as f:
                lines = f.read(64 << 20).splitlines()[1:]
        except OSError:
            continue
        read = True
        for line in lines:
            f = line.split()
            # f[3] is the state, where 0A means listening, and f[7] the user's number
            if len(f) > 7 and f[3] == "0A" and f[7].isdigit():
                addr, _, p = f[1].partition(":")
                if addr.upper() in at[host] and re.fullmatch(r"[0-9A-Fa-f]{4}", p) and int(p, 16) == port:
                    seen.add(int(f[7]))
    return seen if read and seen else None


def cursor_after(id):
    """OpenCode's cursor for the messages that came after this one. It calls its cursors opaque; in 2.6.4 they are this
    JSON in base64url, and a cursor it can't read gets a 400, so another form stops the watch with a sentence rather
    than missing messages."""
    return (
        base64.urlsafe_b64encode(
            json.dumps({"id": id, "order": "asc", "direction": "next"}, separators=(",", ":")).encode()
        )
        .rstrip(b"=")
        .decode()
    )


def parse_version(v):
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", v.strip())
    if not m:
        raise Unknown("OpenCode's service.json names no version that swint can read")
    return tuple(int(x) for x in m.groups())


def check(server, log=print):
    """Refuses a version that this was not made for; a newer one of the same major version is read, with a notice."""
    v, shown = server.version, ".".join(map(str, server.version))
    if v[0] != LAST[0] or v < FIRST:
        raise Unknown(
            f"swint reads OpenCode {'.'.join(map(str, FIRST))} to {'.'.join(map(str, LAST))} so far; this is {shown}"
        )
    if v > LAST:
        log(
            f"OpenCode {shown} is newer than the {'.'.join(map(str, LAST))} that swint was tested with; it stops if "
            "something looks different"
        )


# ---------- which sessions there are

_known = {}  # id -> what the list of sessions said, for titles and times


def _server():
    try:
        return Server.open()
    except Unknown:
        return None


def sessions():
    """The sessions on this machine without subagents, most recently active first. None while OpenCode's server is away,
    which it says if OpenCode is here."""
    if not registration().exists():
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "opencode"
        if data.is_dir():  # OpenCode is here, but its server is not running
            print(
                "OpenCode: its server isn't running, so its sessions can't be listed. Start OpenCode, or run "
                "`opencode service start`.",
                file=sys.stderr,
            )
        return []
    try:
        found = Server.open().sessions()
    except (Unknown, ConnectionError) as e:
        print(f"OpenCode: {e}", file=sys.stderr)
        return []
    _known.update({s["id"]: s for s in found})
    roots = [s for s in found if not s.get("parentID")]
    roots.sort(key=lambda s: _ms((s.get("time") or {}).get("updated")) or 0, reverse=True)
    return [place() / s["id"] for s in roots]


def session_of(path):
    """The session's id. It becomes the name of a folder, so nothing else may come out."""
    id = Path(path).name
    if not SESSION.fullmatch(id):
        raise ValueError("not a session of OpenCode")
    return id


def _about(path):
    id = session_of(path)
    if id not in _known:
        s = _server()
        try:
            _known[id] = s.session(id) if s else {}
        except (Unknown, ConnectionError):
            _known[id] = {}
    return _known[id]


def title(path):
    """The session's title. Untrusted text, for this machine."""
    t = _about(path).get("title")
    return t if isinstance(t, str) and t else None


def active(path):
    """When the session last changed, in seconds since 1970: its sessions are no files with times of their own."""
    return (_ms((_about(path).get("time") or {}).get("updated")) or 0) / 1000


def short(id):
    """Every id begins with "ses_", so the list shows the 8 characters after it."""
    return id[4:12]


def find(query, paths):
    """Sessions matching an id, the start of one (with or without "ses_") or a title; the closest kind of match wins,
    and all that tie are returned."""
    q = query.strip()
    q = q if q.startswith("ses_") or not re.fullmatch(r"[0-9A-Za-z]{8,64}", q) else "ses_" + q
    by_id = [p for p in paths if session_of(p) == q] or [
        p for p in paths if len(q) >= 12 and session_of(p).startswith(q)
    ]
    if by_id or not q:
        return by_id
    names = [(p, (title(p) or "").lower()) for p in paths]
    q = q.lower()
    return [p for p, n in names if n == q] or [p for p, n in names if q in n]


def done(path):
    pass


# ---------- what a session says


def _ms(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def _ts(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def _text(v):
    return v if isinstance(v, str) else ""


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _file(f, uri):
    """The placeholder for a file that OpenCode keeps with a message: its bytes in base64 under "data", or a URI under
    `uri`. Only a data: URI is read; its name, and any other URI, which may be a path on the machine, are not kept."""
    if isinstance(f.get("data"), str):
        return media.from_base64(_text(f.get("mime")) or media.UNKNOWN, f["data"])
    got = media.from_url(f.get(uri))
    return got if got["mime"] != media.UNKNOWN else media.item(_text(f.get("mime")) or media.UNKNOWN)


def _content(items):
    """What a tool gave back, as text, and placeholders for the files in it. Other kinds of content are only named."""
    out, files = [], []
    for c in items if isinstance(items, list) else []:
        if isinstance(c, dict) and c.get("type") == "text":
            out.append(_text(c.get("text")))
        elif isinstance(c, dict) and c.get("type") == "file":
            files.append(_file(c, "uri"))
        elif isinstance(c, dict):
            out.append(f"[{_text(c.get('type')) or 'content'}]")
    return media.joined("\n".join(out), files), files


def complete(m):
    """Whether a message stays as it is now."""
    if m["type"] == "assistant":
        return bool(_ms((m.get("time") or {}).get("completed"))) or bool(m.get("error"))
    if m["type"] == "shell":
        return bool(_ms((m.get("time") or {}).get("completed")))
    if m["type"] == "compaction":
        return m.get("status") != "running"
    return True


class Session:
    """Turns OpenCode's messages into (run, agents, events) for one session and its subagents."""

    def __init__(self, session, capture="redacted", role="agent", host=None, swarm=None, swarm_name=None, log=print):
        self.session, self.capture, self.log = session, capture, log
        self.run = {
            "id": RUN + session,
            "name": None,
            "config": {"host": host or socket.gethostname()},
            **({"swarm": swarm} if swarm else {}),
            **({"swarm_name": swarm_name} if swarm and swarm_name else {}),
        }
        self.agents = {
            "main": {
                "id": "main",
                "name": "opencode",
                "role": role,
                "harness": "opencode",
                "capabilities": {"actions": []},
            }
        }
        self.edges, self.sent, self.started, self.strange_seen = [], set(), {}, set()

    def agent_of(self, id):
        return "main" if id == self.session else f"agent-{id}"

    def about(self, s):
        """What OpenCode says about the session itself."""
        if _text(s.get("title")):
            self.run["name"] = redact_text(s["title"])[:200]
        folder = (s.get("location") or {}).get("directory") if isinstance(s.get("location"), dict) else None
        if isinstance(folder, str) and folder:
            self.run["config"]["cwd"] = folder

    def subagent(self, s):
        aid = self.agent_of(s["id"])
        a = self.agents.setdefault(
            aid, {"id": aid, "role": "subagent", "harness": "opencode", "capabilities": {"actions": []}}
        )
        a["name"], a["parent_id"] = (
            redact_text(_text(s.get("agent")) or _text(s.get("title")) or "subagent")[:200],
            self.agent_of(s.get("parentID")),
        )
        if s["id"] in self.started:
            a["spawned_by"] = self.started[s["id"]]

    def strange(self, what):
        if what not in self.strange_seen:
            self.strange_seen.add(what)
            self.log(f"OpenCode wrote something that swint does not know and leaves out: {what}")

    def message(self, m, sid):
        """Events for one message of session `sid` that were not sent yet."""
        aid, kind, out = self.agent_of(sid), m["type"], []
        agent = self.agents.get(aid) or self.agents["main"]
        created = _ms((m.get("time") or {}).get("created"))
        if not created:
            raise Unknown("OpenCode wrote a message without a time, which swint does not know")

        def ev(part, kind, payload, ms=None):
            t = _ts(ms or created)
            h = int(hashlib.sha256(f"{sid}:{m['id']}:{part}".encode()).hexdigest()[:20], 16)
            e = {
                "id": ulid(t.timestamp(), h),
                "ts": t.isoformat(),
                "kind": kind,
                "agent_id": aid,
                "parent_id": None,
                "payload": payload,
                "refs": None,
            }
            if e["id"] not in self.sent:
                self.sent.add(e["id"])
                out.append(e)

        if kind == "user":
            text = _text(m.get("text"))
            if sid != self.session:  # only the parent writes there, without a mark of its own
                if text.startswith(SUBAGENT):
                    text = text[len(SUBAGENT) :]
                    task = shape(text, self.capture, 900)
                    if isinstance(task, str):
                        agent.setdefault("task", task)
                ev("message", "message", {"from": "agent", "meta": False, "text": shape(text, self.capture)})
            else:
                who = {"from": "operator", "via": "console"} if _swint_id(m) else {"from": "operator"}
                files = [_file(f, "uri") for f in m.get("files") or [] if isinstance(f, dict)]
                more = {"media": files} if files else {}
                ev(
                    "message",
                    "message",
                    {**who, "meta": False, "text": shape(media.joined(text, files), self.capture), **more},
                )
        elif kind == "synthetic" and _swint_id(m):  # how swint gave the operator's messages before
            ev(
                "message",
                "message",
                {
                    "from": "operator",
                    "via": "console",
                    "meta": False,
                    "text": shape(_text(m.get("text")), self.capture),
                },
            )
        elif kind == "synthetic":
            meta, text = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}, _text(m.get("text"))
            child = meta.get("childID") if meta.get("source") == "subagent" else None
            sender = (
                self.agents.get(self.agent_of(child)) if isinstance(child, str) and SESSION.fullmatch(child) else None
            )
            if child:
                r = RESULT.fullmatch(text)
                name = sender["name"] if sender else redact_text(_text(meta.get("agent")) or "subagent")[:100]
                ev(
                    "message",
                    "message",
                    {
                        "from": f"subagent {name}"[:200],
                        "via": "subagent",
                        "meta": False,
                        "text": shape(r[1] if r else text, self.capture),
                    },
                )
            else:  # OpenCode itself, or a plugin, or a program like this one
                ev("message", "message", {"from": "opencode", "meta": True, "text": shape(text, self.capture)})
        elif kind in ("system", "skill"):
            ev(
                "message",
                "message",
                {"from": "opencode", "meta": True, "text": shape(_text(m.get("text")), self.capture)},
            )
        elif kind == "shell":  # a command the person ran with "!"
            call = f"{sid}:{m['id']}"
            ev(
                "call",
                "tool_call",
                {"tool": "shell", "call_id": call, "input": shape({"command": _text(m.get("command"))}, self.capture)},
            )
            if complete(m):
                ev(
                    "result",
                    "tool_result",
                    {
                        "call_id": call,
                        "is_error": m.get("exit") not in (0, None),
                        "output": shape(
                            _text(m.get("output")) if isinstance(m.get("output"), str) else m.get("output"),
                            self.capture,
                        ),
                    },
                    _ms(m["time"].get("completed")),
                )
        elif kind == "assistant":
            self.answer(m, sid, agent, ev)
        elif kind == "compaction":
            if m.get("status") == "completed":
                ev(
                    "note",
                    "annotation",
                    {"subtype": "compact_summary", "text": shape(_text(m.get("summary")), self.capture)},
                )
        elif kind == "idle":
            if m.get("outcome") in ("failed", "interrupted"):
                why = (m.get("error") or {}).get("message") if isinstance(m.get("error"), dict) else None
                ev("note", "annotation", {"subtype": f"turn_{m['outcome']}", "text": shape(_text(why), self.capture)})
        elif kind not in QUIET:
            self.strange(f"messages of the type {redact_text(kind)[:40]!r}")
        return out

    def answer(self, m, sid, agent, ev):
        """One step of the model: its tool calls as they come, and its text and tokens once it is complete."""
        model = m.get("model") if isinstance(m.get("model"), dict) else {}
        provider, name = _text(model.get("providerID")), _text(model.get("id"))
        name = (
            redact_text(name if provider in MAKERS else f"{provider}/{name}" if provider and name else name)[:200]
            or None
        )
        if name:
            agent["model"] = name
        for i, c in enumerate(m.get("content") if isinstance(m.get("content"), list) else []):
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool":
                st = c.get("state") if isinstance(c.get("state"), dict) else {}
                if st.get("status") in (None, "streaming"):
                    continue  # its input is still being written
                call, tool = f"{sid}:{_text(c.get('id')) or i}", redact_text(_text(c.get("name")) or "unknown")[:200]
                times = c.get("time") if isinstance(c.get("time"), dict) else {}
                ev(
                    f"call:{i}",
                    "tool_call",
                    {"tool": tool, "call_id": call, "input": shape(st.get("input"), self.capture)},
                    _ms(times.get("created")),
                )
                if tool == "subagent":
                    for child in set(SESSION.findall(json.dumps([st.get("content"), st.get("metadata")]))):
                        self.started[child] = call
                        if self.agent_of(child) in self.agents:
                            self.agents[self.agent_of(child)]["spawned_by"] = call
                if st.get("status") in ("completed", "error"):
                    text, files = _content(st.get("content"))
                    if st["status"] == "error":
                        why = (st.get("error") or {}).get("message") if isinstance(st.get("error"), dict) else None
                        text = "\n".join(x for x in (text, _text(why)) if x)
                    ev(
                        f"result:{i}",
                        "tool_result",
                        {
                            "call_id": call,
                            "is_error": st["status"] == "error",
                            "output": shape(text, self.capture),
                            **({"media": files} if files else {}),
                        },
                        _ms(times.get("completed")) or _ms(m["time"].get("completed")),
                    )
            elif c.get("type") == "text" and complete(m):
                if _text(c.get("text")):
                    ev(f"text:{i}", "output", {"text": shape(c["text"], self.capture)}, _ms(m["time"].get("completed")))
            elif c.get("type") not in ("reasoning", "text"):
                self.strange(f"parts of an answer of the type {redact_text(_text(c.get('type')))[:40]!r}")
        if complete(m):
            t = m.get("tokens") if isinstance(m.get("tokens"), dict) else None
            if t is not None:
                cache = t.get("cache") if isinstance(t.get("cache"), dict) else {}
                finish = {"tool-calls": "tool_use", "stop": "end_turn", "length": "max_tokens"}.get(
                    _text(m.get("finish")), _text(m.get("finish")) or None
                )
                ev(
                    "usage",
                    "model_call",
                    {
                        "model": name,
                        "input_tokens": _count(t.get("input")),
                        "output_tokens": _count(t.get("output")),
                        "cache_read_tokens": _count(cache.get("read")),
                        "cache_write_tokens": _count(cache.get("write")),
                        **({"reasoning_tokens": _count(t["reasoning"])} if _count(t.get("reasoning")) else {}),
                        "stop_reason": finish,
                    },
                    _ms(m["time"].get("completed")),
                )
            if isinstance(m.get("error"), dict):
                ev(
                    "error",
                    "annotation",
                    {"subtype": "model_error", "text": shape(_text(m["error"].get("message")), self.capture)},
                    _ms(m["time"].get("completed")),
                )

    def body(self, events):
        ids = {e["agent_id"] for e in events}
        named = lambda a: {**a, "name": self.run["name"]} if a["id"] == "main" and self.run["name"] else a
        return {
            "run": redact(self.run),
            "agents": redact([named(a) for a in self.agents.values() if a["id"] in ids]),
            "events": events,
        }


# ---------- writing and stopping, only as the person allowed

_allowed, _ids = {}, {}  # session -> what the watch allows; swint's id of a message -> OpenCode's


def add_hooks(session, allow, folder):
    """OpenCode needs no hooks. This only notes what the person allowed, which push and halt check again."""
    _allowed[session_of(Path(session))] = set(allow) & set(TAKES)


def remove_hooks(session, folder, file=None):
    if session is None:
        _allowed.clear()
    else:
        _allowed.pop(session, None)


def settings_file():
    """Where swint would have put something into OpenCode. It never puts anything there."""
    return place()


def _new_id(ms=None):
    """An id for a message as OpenCode makes them, which sort by time: 12 hex digits of the time and a counter, then 14
    random letters."""
    ms = int(time.time() * 1000) if ms is None else ms
    rnd = "".join("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"[b % 62] for b in os.urandom(14))
    return "msg_" + f"{(ms * 0x1000 + 1) & 0xFFFFFFFFFFFF:012x}" + rnd


def push(session, id, text):
    """Hands a message to the session. Asked again with the same id, it gives OpenCode the same id of its own, which
    then adds nothing."""
    if "message" not in _allowed.get(session, ()):
        raise ValueError("messages were not allowed for this session")
    srv = Server.open()
    _ids.setdefault(id, _new_id())
    srv.say(session, _ids[id], text, id)


def withdraw(session, ids):
    """OpenCode could take back what is still in its inbox, but that is a call that swint does not make, so nothing
    comes back."""
    return set()


def halt(session):
    """A stop: interrupts the session and each of its subagents, which run on their own. Returns how many were at
    work."""
    if "stop" not in _allowed.get(session, ()):
        raise ValueError("a stop was not allowed for this session")
    srv = Server.open()
    family, todo = [session], [session]
    while todo:
        todo = [k["id"] for p in todo for k in srv.sessions(parent=p) if k["id"] not in family]
        family += todo
    return sum(srv.interrupt(x) for x in family)


def _swint_id(m):
    """swint's id of the message, if swint gave it: from its metadata, or from the id that swint chose for it."""
    if not isinstance(m, dict) or m.get("type") not in ("user", "synthetic"):
        return None
    meta = m.get("metadata")
    if isinstance(meta, dict) and isinstance(meta.get("swint"), str) and meta["swint"]:
        return meta["swint"]
    if m.get("type") == "user" and isinstance(m.get("id"), str):
        return next((k for k, v in _ids.items() if v == m["id"]), None)
    return None


def given(line):
    """The id of the message from swint that this line shows the session was given, or None."""
    return _swint_id(line.get("message") if isinstance(line, dict) else None)


def typed(line):
    m = line.get("message") if isinstance(line, dict) else None
    return isinstance(m, dict) and m.get("type") == "user" and not _swint_id(m)


def rests(line):
    """OpenCode doesn't keep a message back for the person: one to an interrupted session starts a turn."""
    return None


# ---------- sending it


def sync(
    path,
    transport,
    capture="redacted",
    role="agent",
    follow=False,
    offsets=None,
    swarm=None,
    swarm_name=None,
    log=print,
    poll=POLL,
    once=False,
    server=None,
    **more,
):
    """Send one session with its subagents. `offsets` remembers for each of them the last message before the first one
    that may still change, as {"after": id}, so a restart resumes after it; resending is harmless, since event ids stay
    the same."""
    srv = server or Server.open()
    check(srv, log)
    sid = session_of(path)
    s = Session(sid, capture, role, swarm=swarm, swarm_name=swarm_name, log=log)
    keep = lambda x: str(Path(path).parent / x)  # subagents keep their place as sessions of their own
    since = {}
    beating = {
        "heartbeat": True,
        **({"allows": sorted(more["allows"])} if more.get("allows") else {}),
        **({"watch_key": more["watch_key"]} if more.get("watch_key") else {}),
    }
    family, looked, beat, sent = [sid], None, None, 0

    def send(body):
        nonlocal beat
        try:
            if transport.send({**body, **beating} if follow else body) is None:
                raise RuntimeError(f"swint rejected a batch: {transport.failed[-1]}")
            beat = time.monotonic()
            return True
        except ServerError as e:
            log(
                f"{e}; set {len(body['events'])} events aside in {spool(body, transport)}, carrying on (`swint flush` "
                "resends them)"
            )
            return False

    while True:
        if looked is None or time.monotonic() - looked >= LOOK:
            s.about(srv.session(sid))
            family, todo = [sid], [sid]
            while todo:  # subagents can start their own
                kids = [k for p in todo for k in srv.sessions(parent=p) if k["id"] not in family]
                for k in kids:
                    s.subagent(k)
                    family.append(k["id"])
                todo = [k["id"] for k in kids]
            for x in family:
                kept = offsets[keep(x)] if offsets is not None and keep(x) in offsets else None
                if (
                    x not in since
                    and isinstance(kept, dict)
                    and isinstance(kept.get("after"), str)
                    and MESSAGE.fullmatch(kept["after"])
                ):
                    # before 0.1.0 the id alone was kept, and it does not say enough: read again from the start
                    since[x] = kept["after"]
            looked = time.monotonic()
        events = []

        def flush(events):
            nonlocal sent
            events.sort(key=lambda e: e["ts"])
            for i in range(0, len(events), 500):
                if send(s.body(events[i : i + 500])):
                    sent += len(events[i : i + 500])
            events.clear()

        for x in family:
            waiting = False  # for a message that may still change: from it on, all is read again next time
            for m in srv.messages(x, since.get(x)):
                events += s.message(m, x)
                if x == sid and more.get("seen"):
                    more["seen"](
                        {"timestamp": _ts(_ms((m.get("time") or {}).get("created")) or 1).isoformat(), "message": m}
                    )
                waiting = waiting or not complete(m)
                if not waiting:
                    since[x] = m["id"]
                if len(events) >= HELD:  # a long session goes in parts, not all at once
                    flush(events)
        flush(events)
        for x in family if offsets is not None else ():
            if x in since:
                offsets[keep(x)] = {"after": since[x]}
        if once or not follow:
            break
        if beat is None or time.monotonic() - beat >= BEAT:
            try:
                send(s.body([]))
            except ServerError:
                pass
            beat = time.monotonic()
        time.sleep(poll)
    log(f"{sid}: {sent} events sent for run {s.run['id']}")
