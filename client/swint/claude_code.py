"""Claude Code transcripts (~/.claude/projects/<dir>/<session>.jsonl) as swint events.

Each session is a run "cc-<session id>". The main agent is "main"; each subagent has a transcript of its own beside
the session's (<session>/subagents/agent-<id>.jsonl) and is "agent-<id>", with the agent that started it as parent.
Event ids are derived from the transcript line's uuid, so importing the same file twice,
or following it live after an import, never duplicates anything. Thinking blocks are never sent."""

import collections
import json
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import edges, media
from .commands import CONTROL, FROM_CONSOLE, PEER, WRITE
from .hook import NOT_AN_ERROR, SESSION, can_lock
from .hookfile import HOOK, set_hooks
from .redact import redact_text, shape
from .stream import event_id as _eid
from .stream import stream

TITLE, RUN, NOTE = "Claude Code", "cc-", None  # what harnesses.py asks of every harness
CAPTURES, TAKES = ("redacted", "metadata", "full"), (*WRITE, *CONTROL)
DAY = 24 * 3600
SESSION_ID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")


def title(path):
    """The session's name: the one the user gave it, else the generated one, else None."""
    given = generated = None
    with open(path, "rb") as f:
        for line in f:
            if b'-title"' not in line:  # skip parsing nearly every line
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("type") == "custom-title":
                given = d.get("customTitle") or given
            elif isinstance(d, dict) and d.get("type") == "ai-title":
                generated = d.get("aiTitle") or generated
    return given or generated


def place():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "projects"


def sessions(root=None):
    """Transcripts on this machine, most recently active first."""
    root = Path(root or place())
    found = [p for p in root.glob("*/*.jsonl") if SESSION_ID.match(p.stem)]
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def find(query, paths):
    """Transcripts matching a session id, an id prefix or a name; the closest kind of match wins.
    Returns every transcript that ties, so the caller can refuse to guess."""
    q = query.strip().lower()
    by_id = [p for p in paths if p.stem == q] or [p for p in paths if len(q) >= 4 and p.stem.startswith(q)]
    if by_id or not q:
        return by_id
    names = [(p, (title(p) or "").lower()) for p in paths]
    return [p for p, n in names if n == q] or [p for p, n in names if q in n]


def session_of(path):
    """The id in the file's name. It becomes the name of a folder, so nothing else may come out."""
    if not SESSION_ID.match(Path(path).stem):
        raise ValueError("not a transcript of Claude Code")
    return Path(path).stem


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


ASKS = {"AskUserQuestion": "question", "ExitPlanMode": "plan"}  # tools whose permission is an answer, or a plan
SAID = {
    "permission": "permission to run {tool}",
    "question": "an answer",
    "plan": "approval of a plan",
    "input": "the next prompt",
}


def waited(n, capture):
    """What a note of hook.py's `waits` says the session waits for: why, the tool, and what it is about, which the hook
    shaped for this capture level already and is checked again here. None for a note that says nothing new."""
    if n.get("event") == "PermissionRequest":
        tool = redact_text(str(n.get("tool") or ""))[:100] or "a tool"
        why = ASKS.get(tool, "permission")
        payload = {"why": why, "tool": tool, "text": "Waiting for you: " + SAID[why].format(tool=tool)}
        what = n.get("what")
        if capture == "metadata":
            if isinstance(what, dict) and isinstance(what.get("chars"), int):
                payload["what"] = {"chars": what["chars"]}
        elif isinstance(what, str) and what.strip() and why != "plan":
            payload["what"] = shape(what[:200], capture)
        return payload
    if n.get("event") == "Notification" and n.get("type") in ("idle_prompt", "elicitation_dialog"):
        why = "input" if n["type"] == "idle_prompt" else "question"
        return {"why": why, "text": "Waiting for you: " + SAID[why]}
    return None


def _records(session_id, root=None):
    """What Claude Code notes about each of its processes that has this session open."""
    root = Path(root or Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "sessions")
    for p in sorted(root.glob("*.json")):
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("sessionId") == session_id:
            yield d


def reach(session_id, root=None):
    """How others on the network get to this session: the machine's own address and the tmux session it runs in, if
    any."""
    out = {"addresses": edges.addresses()}
    for d in _records(session_id, root):
        if isinstance(d.get("tmux"), str) and ":" in d["tmux"]:
            out["tmux"] = d["tmux"].split(":")[0][:200]
    return out


# Messages from the console. In tmux, the person's own come into the prompt as if they had typed them there: Claude Code
# takes them as the user's. Text that another agent wrote never goes this way.
PANE = re.compile(r"[^:\n]{1,200}:@\d{1,9}\.(%\d{1,9})")  # how Claude Code notes where it runs: session:@window.%pane
PROMPT = "\u276f"  # what stands at the start of the line that the person writes in
SGR = re.compile(r"\x1b\[([0-9;:]*)m")
ESCAPE = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)?|.)")
# what a terminal would take as keys rather than text: all control characters but tab and the end of a line
KEYS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _tmux(*args, text=None):
    """What tmux printed, or None if it failed. Never through a shell: the words go to it as they are."""
    try:
        r = subprocess.run(
            ["tmux", *args], input=text, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _stat(pid):
    """(parent, when it began) of a process, from /proc, or None."""
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            rest = f.read().rpartition(")")[2].split()
        return int(rest[1]), rest[19]
    except (OSError, ValueError, IndexError):
        return None


def pane(session_id, root=None):
    """The tmux pane, as tmux names it ("%3"), in which this session's Claude Code runs, or None. Claude Code notes the
    pane, its process and when that began; the process must still be that one, and in the pane. Only where /proc
    shows processes, as on Linux."""
    for d in _records(session_id, root):
        m = PANE.fullmatch(d["tmux"]) if isinstance(d.get("tmux"), str) else None
        pid = d.get("pid")
        if not m or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
            continue  # a record of another shape: the next may be right
        found = _stat(pid)
        if not found or found[1] != str(d.get("procStart")):
            continue
        first = (_tmux("display-message", "-p", "-t", m[1], "#{pane_pid}") or "").strip()
        line, p = set(), pid  # the process and those above it
        while p > 1 and p not in line and len(line) < 64:
            line.add(p)
            p = (_stat(p) or (0,))[0]
        if first.isdigit() and int(first) in line:
            return m[1]
    return None


def _undimmed(row):
    """The characters of a row of the screen that are not drawn dimmed, each in its place, and the row as text."""
    out, plain, dim, at = [], [], False, 0
    for m in SGR.finditer(row):
        for ch in ESCAPE.sub("", row[at : m.start()]):
            out.append(" " if dim else ch)
            plain.append(ch)
        codes, i = [int(x) if x.isdigit() else 0 for x in m[1].replace(":", ";").split(";")], 0
        while i < len(codes):
            c = codes[i]
            if c in (38, 48, 58):  # a colour: what follows is its number, not another code
                i += 2 if i + 1 < len(codes) and codes[i + 1] == 5 else 4
            elif c in (0, 22):
                dim = False
            elif c == 2:
                dim = True
            i += 1
        at = m.end()
    for ch in ESCAPE.sub("", row[at:]):
        out.append(" " if dim else ch)
        plain.append(ch)
    return "".join(out), "".join(plain)


def _box(pane):
    """What is written in the line that the person writes in, with the rows it wraps onto, as Claude Code shows it
    without what it draws dimmed; None unless that line shows between its two rules and the pane takes keys."""
    if (_tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}") or "").strip() != "0":
        return None  # a pane in copy mode would take the text as keys
    rows = [_undimmed(r) for r in (_tmux("capture-pane", "-p", "-e", "-t", pane) or "").splitlines()]
    rule = lambda i: 0 <= i < len(rows) and "\u2500\u2500\u2500" in rows[i][1]
    for i in range(len(rows) - 1, -1, -1):
        shown, plain = rows[i]
        if plain.lstrip().startswith(PROMPT):
            if not rule(i - 1):
                return None
            end = next((j for j in range(i + 1, len(rows)) if rule(j)), None)
            if end is None:
                return None
            at = plain.index(PROMPT)
            return "\n".join([shown[at + 1 :]] + [r[0] for r in rows[i + 1 : end]])
    return None


def free(pane):
    """Whether the line that the person writes in shows, between its two rules, and is empty. Not so while Claude Code
    asks something, such as whether a command may run, nor while the person has written something that they have not
    sent. Only what Claude Code draws dimmed, such as a suggestion, may stand there."""
    box = _box(pane)
    return box is not None and not box.strip()


PLACED = re.compile(r"\[Pasted text #\d{1,6}(?: \+\d{1,9} lines?)?\]")  # how Claude Code shows a long paste


def _only(box, text):
    """Whether the prompt holds the pasted text and nothing else: the text itself, over as many rows as it takes, or
    the mark Claude Code shows in its place."""
    shown = "".join(box.split())
    return bool(shown) and (shown == "".join(text.split()) or PLACED.fullmatch(" ".join(box.split())) is not None)


def typeable(text):
    """The text as it goes into the prompt: without anything that a terminal takes as keys."""
    return KEYS.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def paste(pane, text):
    """Puts the text into the prompt and sends it, as a person would. A busy session takes it once the step it is at is
    over. What came of it:
      "sent"    the text and Enter went in
      "waits"   nothing was written, as the prompt is not free
      "unsent"  the text may stand in the prompt, unsent: just before Enter something else stood there (Claude Code
                began to ask something, which Enter would have answered, or the person began to write)
      "unsure"  tmux failed or ran out of time while pasting or pressing Enter: the text may be there, and may be sent
    It raises OSError only where nothing was written into the session: tmux did not even take the text."""
    if not free(pane):
        return "waits"
    name = "swint-" + os.urandom(6).hex()
    # bracketed, so that the end of a line in it does not send it
    if _tmux("load-buffer", "-b", name, "-", text=typeable(text)) is None:
        _tmux("delete-buffer", "-b", name)
        raise OSError("tmux did not take the message")
    if _tmux("paste-buffer", "-d", "-p", "-b", name, "-t", pane) is None:
        _tmux("delete-buffer", "-b", name)
        return "unsure"
    time.sleep(min(2.0, 0.3 + len(text) / 50_000))  # until Claude Code has taken in all of it
    # once more just before Enter: only our text may be there. If Claude Code asks something now, Enter would
    # answer it; if the person began to write, Enter would send their words as well
    box = _box(pane)
    if box is None or not _only(box, typeable(text)):
        return "unsent"
    if _tmux("send-keys", "-t", pane, "Enter") is None:
        return "unsure"  # not again: the text is there, and tmux may have pressed Enter before it gave up
    return "sent"


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _origin(row):
    o = row.get("origin")
    return o if isinstance(o, dict) else {}


class Session:
    """Turns transcript lines into (run, agents, events) for one session."""

    def __init__(
        self, capture="redacted", role="agent", host=None, swarm=None, swarm_name=None, reach=None, waits=None
    ):
        self.swarm, self.reach, self.known = {"swarm": swarm, "swarm_name": swarm_name if swarm else None}, reach, None
        # where the hook notes that the session waits, and what is known of the waits, kept over retries (Held)
        self.held = waits if isinstance(waits, Held) else Held(waits)
        self.waits, self.waiting = self.held.folder, self.held.waiting
        for who, w in self.held.closing.items():  # their end wasn't sent: the lines read again end them again
            self.waiting.setdefault(who, w)
        self.held.closing.clear()
        self.reached, self.edges = {}, []  # call id -> who its command reached, until its result says if it worked
        self.capture, self.role, self.host = capture, role, host or socket.gethostname()
        self.run = {}
        self.agents = {}
        self.models = set()
        self.calls = {}  # call id -> agent, for calls that start agents

    def _agent(self, d, model=None):
        if not d.get("isSidechain"):
            aid, new = "main", {"name": "claude-code", "role": self.role}
        else:
            aid = f"agent-{d['agentId']}" if d.get("agentId") else "subagent"  # older versions gave no id
            new = {"name": "subagent", "role": "subagent"}
        a = self.agents.setdefault(aid, {"id": aid, "harness": "claude-code", "capabilities": {"actions": []}, **new})
        if model and model != "<synthetic>":  # a notice Claude Code wrote itself, not a model's
            a["model"] = model
        return aid

    def subagent(self, agent_id, meta):
        """What Claude Code noted about a subagent when it was started."""
        a = self.agents[self._agent({"isSidechain": True, "agentId": agent_id})]
        a["name"] = str(meta.get("agentType") or "subagent")[:200]
        task = meta.get("description") and shape(str(meta["description"]), self.capture, 900)
        if isinstance(task, str):
            a["task"] = task
        if meta.get("toolUseId"):
            a["spawned_by"] = str(meta["toolUseId"])[:200]
        if meta.get("spawnDepth", 1) == 1:
            a["parent_id"] = "main"

    def _parent(self, a):
        """The parent is whoever made the call that started it; only the main agent's are known without looking."""
        by = self.calls.get(a.get("spawned_by"))
        return {**a, "parent_id": by} if by and by != a["id"] else a

    def _note(self, at, uid, kind, payload, agent=""):
        ts = datetime.fromtimestamp(at, timezone.utc)
        e = {
            "ts": ts.isoformat(),
            "kind": kind,
            "agent_id": self._agent({"isSidechain": True, "agentId": agent}) if agent else "main",
            "parent_id": None,
            "payload": payload,
            "refs": None,
        }
        return {"id": _eid(ts, uid, 0), **e}

    def polled(self):
        """What the hook noted since the last look: the session waits for the person (hook.py waits). Each note is read
        once and deleted. A notice that Claude Code waits for a permission adds nothing to the PermissionRequest that
        came before it."""
        out, place = [], self.waits / "waiting" if self.waits else None
        if not self.run or not place or not place.is_dir():
            return out
        for f in sorted(place.glob("*.json")):
            try:
                n = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            finally:
                self.held.read.add(f)  # removed once what it gave was sent (settled)
            if isinstance(n, dict) and self.held.reader and n.get("reader") != self.held.reader:
                continue  # written for a watch that read before this one: what it says is over (and it goes)
            w = waited(n, self.capture) if isinstance(n, dict) else None
            if w and isinstance(n.get("at"), (int, float)):
                agent = n.get("agent") if isinstance(n.get("agent"), str) and SESSION.fullmatch(n["agent"]) else ""
                waits = {"at": n["at"], "why": w["why"], "uid": f"waiting:{f.stem}", "agent": agent}
                out.append(self._note(n["at"], waits["uid"], "annotation", {"subtype": "waiting", **w}, agent))
                later = [t for t in self.held.lines.get(agent, ()) if t > n["at"]]
                if later:  # the agent went on before this note was read: the wait is over already
                    self.waiting[agent] = waits
                    out.extend(self._over(agent, min(later)))
                else:
                    self.waiting[agent] = waits
        return out

    def settled(self):
        """What polled read is sent, or set aside to be sent: the notes go."""
        for f in self.held.read:
            try:
                f.unlink()
            except OSError:
                pass
        self.held.read.clear()
        self.held.closing.clear()

    def _over(self, who, at):
        w = self.waiting.pop(who)
        self.held.closing[who] = w  # until its end is sent (settled)
        return [
            self._note(
                at,
                w["uid"] + ":over",
                "annotation",
                {
                    "subtype": "waiting_over",
                    "why": w["why"],
                    "duration_ms": round((at - w["at"]) * 1000),
                    "text": "No longer waiting for you",
                },
                w["agent"],
            )
        ]

    def line(self, d):
        """Events for one parsed transcript line (possibly none). The first line after the session began to wait for
        the person says that the wait is over: Claude Code writes nothing while it asks. Each agent's wait ends with a
        line of its own: the main agent's with one of the main transcript, a subagent's with one that has its
        agentId."""
        over = []
        who = "" if not d.get("isSidechain") else d.get("agentId") if isinstance(d.get("agentId"), str) else None
        if who is not None and self.waits:
            try:
                at = _ts(str(d.get("timestamp"))).timestamp()
            except ValueError:
                at = None
            if at is not None:
                self.held.lines.setdefault(who, collections.deque(maxlen=200)).append(at)  # for notes read late
                if who in self.waiting and at > self.waiting[who]["at"]:
                    over = self._over(who, at)
        return over + self._line(d)

    def _line(self, d):
        t = d.get("type")
        sid = d.get("sessionId") or d.get("session_id")
        if sid and not self.run:
            self.run = {
                "id": RUN + sid,
                "name": None,
                "config": {"host": self.host, **({"reach": self.reach} if self.reach else {})},
                **{k: v for k, v in self.swarm.items() if v},
            }
        if t == "ai-title" and not self.run.get("custom"):
            self.run["name"] = d.get("aiTitle")
        elif t == "custom-title":
            self.run["name"], self.run["custom"] = d.get("customTitle"), True
        queued = d.get("attachment") if t == "attachment" else None  # what came while the agent was busy
        if t == "attachment" and not (
            isinstance(queued, dict)
            and queued.get("type") == "queued_command"
            and (
                _origin(queued).get("kind") in ("human", "peer")
                or _origin(queued).get("kind") == "task-notification"
                and _hooked(queued.get("prompt"))
            )
        ):
            return []
        if t not in ("user", "assistant", "system", "attachment") or "timestamp" not in d:
            return []
        ts, uid = _ts(d["timestamp"]), d.get("uuid", d["timestamp"])
        cfg = self.run.setdefault("config", {})
        if not d.get("isSidechain"):
            cfg.setdefault("cwd", d.get("cwd"))
        if d.get("gitBranch") and not d.get("isSidechain"):
            cfg["git_branch"] = d["gitBranch"]
        out = []

        def ev(part, kind, payload, parent=None):
            out.append(
                {
                    "id": _eid(ts, uid, part),
                    "ts": ts.isoformat(),
                    "kind": kind,
                    "agent_id": aid,
                    "parent_id": parent,
                    "payload": payload,
                    "refs": None,
                }
            )

        if t == "assistant":
            m = d.get("message") or {}
            aid = self._agent(d, m.get("model"))
            if m.get("id") and m["id"] not in self.models and m.get("usage"):
                self.models.add(m["id"])
                u = m["usage"]
                more = {
                    "cache_write_1h_tokens": (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens"),
                    "web_searches": (u.get("server_tool_use") or {}).get("web_search_requests"),
                    "speed": u.get("speed") if u.get("speed") != "standard" else None,
                    "geo": u.get("inference_geo") if u.get("inference_geo") == "us" else None,
                }
                ev(
                    "usage",
                    "model_call",
                    {
                        "model": m.get("model"),
                        "input_tokens": u.get("input_tokens", 0),
                        "output_tokens": u.get("output_tokens", 0),
                        "cache_read_tokens": u.get("cache_read_input_tokens", 0),
                        "cache_write_tokens": u.get("cache_creation_input_tokens", 0),
                        "stop_reason": m.get("stop_reason"),
                        **{k: v for k, v in more.items() if v},
                    },
                )
            for i, b in enumerate(m.get("content") or []):
                bt = b.get("type")
                if bt == "text" and b.get("text"):
                    ev(i, "output", {"text": shape(b["text"], self.capture)})
                elif bt == "tool_use":
                    if b.get("name") in ("Agent", "Task"):
                        self.calls[b.get("id")] = aid
                    self._reaches(b, ts, aid, _eid(ts, uid, i))
                    ev(
                        i,
                        "tool_call",
                        {"tool": b.get("name"), "call_id": b.get("id"), "input": shape(b.get("input"), self.capture)},
                    )
        elif t == "attachment":
            aid, (who, text) = self._agent(d), self._sender(d, queued, queued.get("prompt"))
            ev(0, "message", {**who, "text": shape(text, self.capture)})
        elif t == "user":
            aid = self._agent(d)
            c = (d.get("message") or {}).get("content")
            if d.get("isCompactSummary"):  # written by Claude Code when it shortens a long conversation
                ev(0, "annotation", {"subtype": "compact_summary", "text": shape(_text(c), self.capture)})
                return out
            who, whole = self._sender(d, d, c)
            if whole is not c:  # another session wrote it, and what Claude Code put around it is left out
                ev(0, "message", {**who, "text": shape(whole, self.capture)})
                return out
            if isinstance(c, str):
                ev(0, "message", {**who, "text": shape(c, self.capture)})
            for i, b in enumerate(c if isinstance(c, list) else []):
                if b.get("type") == "tool_result":
                    self.edges += [
                        {**e, "failed": bool(b.get("is_error"))} for e in self.reached.pop(b.get("tool_use_id"), ())
                    ]
                    got = media.blocks(b.get("content"))
                    ev(
                        i,
                        "tool_result",
                        {
                            "call_id": b.get("tool_use_id"),
                            "is_error": bool(b.get("is_error")),
                            "output": shape(media.joined(_text(b.get("content")), got), self.capture),
                            **({"media": got} if got else {}),
                        },
                    )
                elif b.get("type") == "text" and b.get("text"):
                    ev(i, "message", {**who, "text": shape(b["text"], self.capture)})
                elif (one := media.block(b)) is not None:  # an image or a file that the person gave it
                    got = [one]
                    ev(i, "message", {**who, "text": shape(media.label(got), self.capture), "media": got})
        else:
            aid = self._agent(d)
            ev(0, "annotation", {"subtype": d.get("subtype"), "duration_ms": d.get("durationMs")})
        return out

    def _sender(self, d, row, content):
        """Who a message is from, as its event says it, and its text. `row` has its origin, which older versions do not
        write.
        `via` is "peer" for another session, whose name is only its own claim, and "subagent" for one that reports
        back."""
        o, content = _origin(row), content if isinstance(content, (str, list)) else ""
        if d.get("isSidechain"):  # a subagent is prompted by its parent
            return {"from": "agent", "meta": bool(d.get("isMeta"))}, content
        if o.get("kind") == "peer":
            sub = self.agents.get(f"agent-{o.get('senderTaskId') or o.get('from')}") if o.get("handback") else None
            name = redact_text(
                str(
                    (sub or {}).get("name") or o.get("name") or ("subagent" if o.get("handback") else "another session")
                )
            )[:200]
            # in swint "operator" means the person and "agent" the parent, so no session may pass for them
            if name.strip().lower() in ("operator", "agent"):
                name = f"session named {name}"
            return {"from": name, "via": "subagent" if o.get("handback") else "peer", "meta": False}, o[
                "body"
            ] if isinstance(o.get("body"), str) else _text(content)
        if o.get("kind") == "task-notification" and _hooked(_text(content)):
            return _hooked(_text(content))
        if o.get("kind") not in (None, "human"):  # Claude Code itself, such as the notice that a task has ended
            return {"from": "claude-code", "meta": True}, content
        return {"from": "operator", "meta": bool(d.get("isMeta"))}, content if row is d else _text(content)

    def _reaches(self, b, ts, aid, evidence):
        command = (
            b.get("name") == "Bash"
            and self.capture != "metadata"
            and isinstance(b.get("input"), dict)
            and b["input"].get("command")
        )
        if not command or not b.get("id"):
            return
        if self.known is None:
            self.known = edges.aliases()
        self.reached[b["id"]] = edges.reached(command, self.known, ts, aid, b["id"], evidence)

    def body(self, events):
        run = {k: v for k, v in self.run.items() if k in ("id", "name", "config", "swarm", "swarm_name")}
        ids = {e["agent_id"] for e in events}
        # the main agent is called by the name of its session, since "claude-code" would fit every one
        named = lambda a: (
            {**a, "name": str(self.run["name"])[:200]} if a["id"] == "main" and self.run.get("name") else a
        )
        return {
            "run": run,
            "agents": [named(self._parent(a)) for a in self.agents.values() if a["id"] in ids],
            "events": events,
        }


# what Claude Code puts before the output of the hook that gives a message (hook.py `wait`)
HOOKED = 'Stop hook blocking error from command "UserPromptSubmit": '


def _hooked(text):
    """(who, words) of a message that swint's hook gave the session, or None for any other text. It begins with what
    only the watch writes there; what another agent wrote comes after that, each of its lines quoted."""
    at = text.find(HOOKED) if isinstance(text, str) else -1
    if at < 0:
        return None
    said = text[at + len(HOOKED) :]
    said = said[: said.rfind("\n</system-reminder>")] if "\n</system-reminder>" in said else said
    if said.startswith(FROM_CONSOLE):
        return {"from": "operator", "via": "console", "meta": False}, said[len(FROM_CONSOLE) :]
    m = PEER.match(said[len(NOT_AN_ERROR) :]) if said.startswith(NOT_AN_ERROR) else None
    if not m:
        return None
    name = redact_text(m[1])[:200]
    if name.strip().lower() in ("operator", "agent"):  # those words mean the person and the parent
        name = f"session named {name}"
    return {"from": name, "via": "peer", "meta": False}, said[len(NOT_AN_ERROR) :]


def typed(d):
    """Whether a person wrote a prompt with this line."""
    return d.get("type") == "user" and d.get("promptSource") == "typed"


def given(d):
    """What swint's hook gave the session, as a transcript line shows it, or None. An idle session gets it as a turn,
    a busy one between two tool calls, as an attachment; either way it is the output of the UserPromptSubmit hook
    (HOOKED), and only the part after that counts. What a person sent from the prompt is not here, also where the watch
    pasted it in tmux: `prompt` and control.py's `_pasted` alone match that, so a local "looks ok" never counts as a
    queued "ok"."""
    if d.get("isSidechain"):
        return None
    if d.get("type") == "user" and _origin(d).get("kind") == "task-notification" and isinstance(d.get("message"), dict):
        text = _text(d["message"].get("content"))
    elif (
        d.get("type") == "attachment"
        and isinstance(d.get("attachment"), dict)
        and d["attachment"].get("type") == "queued_command"
        and d["attachment"].get("commandMode") == "task-notification"
    ):
        text = _text(d["attachment"].get("prompt"))
    else:
        return None
    at = text.find(HOOKED) if isinstance(text, str) else -1
    if at < 0:
        return None
    said = text[at + len(HOOKED) :]
    said = said[: said.rfind("\n</system-reminder>")] if "\n</system-reminder>" in said else said
    return said or None


def handed(d):
    """(from the operator, the words) of the one message that swint's hook gave with this line, as take() made it
    (hook.py `wait`): the operator's after FROM_CONSOLE, another agent's after NOT_AN_ERROR, in its own framing. None
    for any other line."""
    said = given(d)
    if said is None:
        return None
    if said.startswith(FROM_CONSOLE):
        return True, said[len(FROM_CONSOLE) :].strip()
    if said.startswith(NOT_AN_ERROR):
        return False, said[len(NOT_AN_ERROR) :].strip()
    return None


WRAPPED = re.compile(r'\s*<pasted_content id="([^"\n]{1,64})">\n(.*)\n</pasted_content id="\1">\s*', re.S)


def prompt(d):
    """What a person sent from the prompt with this line, without the marks Claude Code puts around a long paste, or
    None: what the watch pasted in tmux comes back so, and only so."""
    if d.get("isSidechain"):
        return None
    if d.get("type") == "user" and _origin(d).get("kind") == "human" and isinstance(d.get("message"), dict):
        text = _text(d["message"].get("content"))
    elif (
        d.get("type") == "attachment"
        and isinstance(d.get("attachment"), dict)
        and d["attachment"].get("type") == "queued_command"
        and d["attachment"].get("commandMode") == "prompt"
        and _origin(d["attachment"]).get("kind") == "human"
    ):
        text = _text(d["attachment"].get("prompt"))
    else:
        return None
    m = WRAPPED.fullmatch(text)
    return m[2] if m else text


def _subagents(path):
    """The transcripts of the session's subagents, with what was noted when each was started."""
    for p in sorted((path.parent / path.stem / "subagents").rglob("agent-*.jsonl")):
        try:
            meta = json.loads(p.with_suffix(".meta.json").read_text())
        except (OSError, ValueError):
            meta = {}
        yield p, meta if isinstance(meta, dict) else {}


def settings_file():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "settings.json"


WAITS = True  # notes when the session waits for the person (hook.py waits), also while the watch only reads


def add_hooks(session, allow, folder, file=None):
    """The hooks that `allow` needs, for this session alone, and those that note when it waits for the person, for every
    watch. A running session takes them up about a second later."""
    hook = {"type": "command", "command": sys.executable}
    noted = {**hook, "args": [HOOK, "waits", str(folder), session], "timeout": 10}
    wanted = {"PermissionRequest": noted, "Notification": noted} if can_lock() else {}
    if set(allow) & set(CONTROL):
        wanted["PreToolUse"] = {**hook, "args": [HOOK, "act", str(folder), session], "timeout": 40 * 60}
    if set(allow) & set(WRITE):
        wanted["UserPromptSubmit"] = {
            **hook,
            "args": [HOOK, "wait", str(folder), session],
            "asyncRewake": True,
            "timeout": DAY,
        }
    if not wanted and not can_lock():
        return  # nothing to put in, and nothing of ours can be there
    set_hooks(file or settings_file(), wanted, folder, session)


def remove_hooks(session, folder, file=None):
    set_hooks(file or settings_file(), {}, folder, session)


def done(path):
    pass


class Held:
    """What a watch knows of the session's waits, kept while it follows the session, also while swint can't be
    reached: the folder of the notes (None: no notes for it), the open waits by agent, the times of each agent's
    latest lines, and the notes read but not yet sent."""

    def __init__(self, folder=None):
        self.folder, self.waiting, self.lines, self.read, self.closing = folder, {}, {}, set(), {}
        self.reader = None  # which reader this watch is (reads.lock): notes for another are not its own
        try:
            self.reader = folder and json.loads((folder / "reads.lock").read_text()).get("reader")
        except (OSError, ValueError, AttributeError):
            pass


@contextmanager
def held(session, capture="redacted"):
    """For a watch's whole time: it reads the notes of `session`, and keeps them, its reads.lock and what it knows of
    the waits while it tries again to reach swint, so that no note and no end of a wait is lost then, and no other
    session's watch takes its hooks away."""
    with _reading(session, capture) as folder:
        yield Held(folder)


def sync(
    path, transport, capture="redacted", role="agent", follow=False, offsets=None, swarm=None, swarm_name=None, **more
):
    """Send one session with its subagents, in the order things happened. `more`: see stream.stream."""
    path = Path(path)
    kept = more.pop("held", None)
    if kept is not None:  # the watch holds them over retries
        s = Session(
            capture, role, swarm=swarm, swarm_name=swarm_name, reach=reach(path.stem) if follow else None, waits=kept
        )
        return _sync(path, s, transport, follow, offsets, more)
    # not for a dry run (`once`), which must leave a running watch's notes alone
    with _reading(path.stem if follow and not more.get("once") else None, capture) as waits:
        s = Session(
            capture, role, swarm=swarm, swarm_name=swarm_name, reach=reach(path.stem) if follow else None, waits=waits
        )
        return _sync(path, s, transport, follow, offsets, more)


def _sync(path, s, transport, follow, offsets, more):
    def subagents(known):
        for p, meta in _subagents(path):
            if str(p) not in known:
                s.subagent(p.stem[len("agent-") :], meta)
                yield p, s.line

    return stream(path, s, subagents, transport, follow=follow, offsets=offsets, **more)


@contextmanager
def _reading(session, capture="redacted"):
    """While a watch follows the session: the folder where hook.py notes that it waits, and a lock in it, which tells
    hook.py that somebody reads the notes and at which capture level. Only the one that holds the lock touches the
    notes: it drops those an earlier watch left (what they said is over), and at its end those left unread. A note
    still being written (.part) stays, unless it is older than a minute. Nothing where files can't be locked so."""
    from .control import FOLDER

    folder = FOLDER / session if session and SESSION.fullmatch(session) and can_lock() else None
    lock = None
    if folder:
        import fcntl

        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = open(os.open(folder / "reads.lock", os.O_RDWR | os.O_CREAT, 0o600), "r+")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock.truncate(0)
            lock.write(json.dumps({"capture": capture, "reader": os.urandom(8).hex()}))  # a new one each time
            lock.flush()
            (folder / "waiting").mkdir(mode=0o700, exist_ok=True)
            _clear(folder / "waiting")
        except OSError:  # another watch follows it too, or the folder can't be had: no notes for this one
            if lock:
                lock.close()
            folder, lock = None, None
    try:
        yield folder
    finally:
        if lock:
            try:
                lock.truncate(0)  # the hook writes no more notes, and what is left unread goes
                _clear(folder / "waiting")
            except OSError:
                pass
            lock.close()


def _clear(place):
    for f in place.iterdir():
        try:
            if f.suffix == ".json" or time.time() - f.stat().st_mtime > 60:
                f.unlink()
        except OSError:
            pass
