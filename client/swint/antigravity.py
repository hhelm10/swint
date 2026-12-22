"""Conversations of Google's Antigravity CLI (`agy`) as swint events.

Each conversation is a run "agy-<conversation id>". `agy` writes one JSON object a line for each step, in
brain/<conversation id>/.system_generated/logs/transcript_full.jsonl, and a subagent has a conversation of its own.
Titles, folders and who started whom are in conversation_summaries.db. Google documents where the transcript is but not
what is in it: this is what version 1.6.1 wrote. The model's reasoning is in there too and is never sent."""

import hashlib
import json
import re
import shlex
import socket
import sqlite3
import sys
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from urllib.parse import unquote, urlparse

from .client import ulid
from .commands import CONTROL, FROM_CONSOLE, PEER
from .hook import allowed
from .hookfile import HOOK, named_hooks
from .redact import redact_text, shape
from .stream import stream

TITLE, RUN, NOTE = "Antigravity CLI", "agy-", None  # what harnesses.py asks of every harness
# not "connect": whether agents can write to each other there is untried
CAPTURES, TAKES = ("redacted", "metadata", "full"), ("message", *CONTROL)
ARRIVES = (
    "Nothing can wake an idle conversation in Antigravity CLI. A message arrives with its model's next call: after "
    "the person there writes again, or while\n"
    "it is at work. It appears as a message from the system."
)
ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
LOG = Path(".system_generated/logs/transcript_full.jsonl")
TIMES = re.compile(r"Created At: \S+\nCompleted At: (\S+)\n")
NOTICE = re.compile(r".*?\n<SYSTEM_MESSAGE>\n(.*)\n</SYSTEM_MESSAGE>\s*", re.S)
# what agy puts before what a hook gives
INJECTED = "The following system message was injected by a PreInvocation hook:\n"
FROM_AGENT = re.compile(r"\[Message\] timestamp=\S+ sender=(\S+) priority=\S+ content=(.*)", re.S)
STARTED = re.compile(r'"conversationId": "([0-9a-f-]{36})"')


def home():
    return Path.home() / ".gemini" / "antigravity-cli"


def summaries(root):
    """What agy notes about its conversations, by id. Empty if it cannot be read now."""
    try:
        db = sqlite3.connect(f"{(root / 'conversation_summaries.db').absolute().as_uri()}?mode=ro", uri=True, timeout=1)
        try:
            rows = db.execute(
                "select conversation_id, title, preview, workspace_uris, agent_name, parent_conversation_id from "
                "conversation_summaries"
            ).fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    return {
        r[0]: dict(zip(("title", "preview", "folders", "agent", "parent"), r[1:]))
        for r in rows
        if isinstance(r[0], str) and ID.fullmatch(r[0])
    }


def root_of(path):
    return Path(path).parents[4]


def session_of(path):
    """The name of the conversation's folder. Our own folder gets it too, so nothing but an id may come out."""
    id = Path(path).parents[2].name
    if not ID.fullmatch(id):
        raise ValueError("not a conversation of Antigravity CLI")
    return id


def place():
    return home() / "brain"


def sessions(root=None):
    """Transcripts on this machine, most recently active first, without those of subagents."""
    root = Path(root or home())
    known = summaries(root)
    found = [
        p
        for p in root.glob(f"brain/*/{LOG}")
        if ID.fullmatch(p.parents[2].name) and not known.get(session_of(p), {}).get("parent")
    ]
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def title(path):
    """The conversation's title, else how its last prompt began. For this machine only: a prompt is not a name to
    send."""
    s = summaries(root_of(path)).get(session_of(path), {})
    return s.get("title") or s.get("preview") or None


def find(query, paths):
    """Transcripts matching a conversation's id, the start of one or a title; the closest kind of match wins, and all
    that tie are returned."""
    q = query.strip().lower()
    by_id = [p for p in paths if session_of(p) == q] or [
        p for p in paths if len(q) >= 4 and session_of(p).startswith(q)
    ]
    if by_id or not q:
        return by_id
    names = [(p, (title(p) or "").lower()) for p in paths]
    return [p for p, n in names if n == q] or [p for p, n in names if q in n]


def done(path):
    pass


def typed(d):
    return d.get("source") == "USER_EXPLICIT" and d.get("type") == "USER_INPUT"


def given(d):
    """What our hook gave the conversation. Only agy writes lines from this source."""
    if d.get("source") != "SYSTEM_SDK" or d.get("type") != "SYSTEM_MESSAGE":
        return None
    notice = NOTICE.fullmatch(_text(d.get("content")))
    return notice[1][len(INJECTED) :] if notice and notice[1].startswith(INJECTED) else None


# ---------- the hooks


def settings_file():
    return Path.home() / ".gemini" / "config" / "hooks.json"


def add_hooks(session, allow, folder, file=None):
    """The same hooks for all conversations. A running one takes them up at its next turn. They fail open: the time
    limit is well beyond the longest hold."""
    hook = {"type": "command", "command": shlex.join([sys.executable, HOOK, "agy", str(folder)]), "timeout": 40 * 60}
    named_hooks(
        file or settings_file(),
        {"PreInvocation": [hook], "PreToolUse": [{"matcher": "*", "hooks": [hook]}], "PostInvocation": [hook]},
        folder,
    )


def remove_hooks(session, folder, file=None):
    def used():
        return session is not None and any(
            allowed(str(f), op) for f in folder.glob("*-*") if f.name != session and _is_agy(f) for op in TAKES
        )

    named_hooks(file or settings_file(), None, folder, used)


def _is_agy(folder):
    try:
        return json.loads((folder / "watch.lock").read_text()).get("run", "").startswith(RUN)
    except (OSError, ValueError):
        return False


def _text(v):
    return v if isinstance(v, str) else ""


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


class Session:
    """Turns transcript lines into (run, agents, events) for one conversation and its subagents."""

    def __init__(self, session, capture="redacted", role="agent", host=None, swarm=None, swarm_name=None):
        self.session, self.capture = session, capture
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
                "name": "antigravity",
                "role": role,
                "harness": "antigravity",
                "capabilities": {"actions": []},
            }
        }
        self.edges, self.calls = [], {}  # (conversation, step of the result) -> the call's id and its tool

    def agent_of(self, conversation):
        return "main" if conversation == self.session else f"agent-{conversation}"

    def about(self, s):
        """What agy noted about this conversation."""
        if s.get("title"):
            self.run["name"] = redact_text(s["title"])[:200]
        try:
            folder = urlparse(json.loads(s.get("folders") or "[]")[0])
        except (ValueError, IndexError, KeyError, TypeError, AttributeError):
            return
        if folder.scheme == "file":
            self.run["config"]["cwd"] = unquote(folder.path)

    def subagent(self, conversation, s):
        a = self.agents.setdefault(
            self.agent_of(conversation),
            {
                "id": self.agent_of(conversation),
                "role": "subagent",
                "harness": "antigravity",
                "capabilities": {"actions": []},
            },
        )
        a["name"], a["parent_id"] = redact_text(_text(s.get("agent")) or "subagent")[:200], self.agent_of(s["parent"])

    def line(self, d, conversation=None):
        """Events for one parsed transcript line (possibly none)."""
        conversation = conversation or self.session
        step, source, kind, at = d.get("step_index"), d.get("source"), d.get("type"), d.get("created_at")
        if type(step) is not int or not all(isinstance(x, str) for x in (source, kind, at)):
            return []
        aid, text, out = self.agent_of(conversation), _text(d.get("content")), []
        agent = self.agents[aid]
        ended = TIMES.match(text) if source == "MODEL" and kind != "PLANNER_RESPONSE" else None
        try:
            ts = datetime.fromisoformat((ended[1] if ended else at).replace("Z", "+00:00"))
        except ValueError:
            return []
        ts += timedelta(milliseconds=step % 1000)  # times are whole seconds, and the steps in one must keep their order

        def ev(part, kind, payload):
            h = int(hashlib.sha256(f"{conversation}:{step}:{at}:{part}".encode()).hexdigest()[:20], 16)
            t = ts + timedelta(microseconds=len(out))
            out.append(
                {
                    "id": ulid(t.timestamp(), h),
                    "ts": t.isoformat(),
                    "kind": kind,
                    "agent_id": aid,
                    "parent_id": None,
                    "payload": payload,
                    "refs": None,
                }
            )

        if source == "USER_EXPLICIT":
            # after it come notes by agy, such as the time
            if text.startswith("<USER_REQUEST>\n") and "\n</USER_REQUEST>" in text:
                text = text[len("<USER_REQUEST>\n") : text.rindex("\n</USER_REQUEST>")]
            ev("message", "message", {"from": "operator", "meta": False, "text": shape(text, self.capture)})
        elif source == "MODEL" and kind == "PLANNER_RESPONSE":
            model = redact_text(_text(d.get("model")))[:200] or None
            if model:
                agent["model"] = model
            if any(k in d for k in ("input_tokens", "output_tokens", "cache_read_tokens")):
                ev(
                    "usage",
                    "model_call",
                    {
                        "model": model,
                        **{k: _count(d.get(k)) for k in ("input_tokens", "output_tokens", "cache_read_tokens")},
                        "cache_write_tokens": 0,
                    },
                )
            if text:
                ev("text", "output", {"text": shape(text, self.capture)})
            calls = d.get("tool_calls")
            for i, c in enumerate(calls if isinstance(calls, list) else []):
                if not isinstance(c, dict):
                    continue
                call, tool = f"{conversation}:{step}:{i}", redact_text(_text(c.get("name")) or "unknown")[:200]
                self.calls[conversation, step + 1 + i] = call, tool  # the results follow in the order of the calls
                ev(i, "tool_call", {"tool": tool, "call_id": call, "input": shape(c.get("args"), self.capture)})
        elif source == "MODEL":
            call, tool = self.calls.pop((conversation, step), (None, None))
            text = text[ended.end() :] if ended else text
            if not call:
                ev("note", "annotation", {"subtype": redact_text(kind.lower())[:80], "text": shape(text, self.capture)})
                return out
            if tool == "invoke_subagent":
                for child in STARTED.findall(text):
                    if f"agent-{child}" in self.agents:
                        self.agents[f"agent-{child}"]["spawned_by"] = call
            failed = d.get("status") != "DONE" or bool(d.get("exit_code"))
            ev("result", "tool_result", {"call_id": call, "is_error": failed, "output": shape(text, self.capture)})
        elif kind == "CHECKPOINT":  # agy shortened a long conversation
            ev("note", "annotation", {"subtype": "compact_summary", "text": shape(text, self.capture)})
        else:
            notice = NOTICE.fullmatch(text)
            text = notice[1] if notice else text
            # what a hook adds has another source, and may say anything
            m = FROM_AGENT.fullmatch(text) if source == "SYSTEM" else None
            ours = text[len(INJECTED) :] if source == "SYSTEM_SDK" and text.startswith(INJECTED) else ""  # hook.py give
            peer = PEER.match(ours)
            sender = self.agents.get(self.agent_of(m[1])) if m and ID.fullmatch(m[1]) else None
            if sender and sender["id"] == agent.get("parent_id"):
                task = shape(m[2], self.capture, 900)
                if isinstance(task, str):
                    agent.setdefault("task", task)
                who = {"from": "agent", "meta": False}
            elif sender:
                who = {"from": f"subagent {sender['name']}"[:200], "via": "subagent", "meta": False}
            elif ours.startswith(FROM_CONSOLE):
                who, text = {"from": "operator", "via": "console", "meta": False}, ours[len(FROM_CONSOLE) :]
            elif peer:
                name = redact_text(peer[1])[:200]
                name = f"session named {name}" if name.strip().lower() in ("operator", "agent") else name
                who, text = {"from": name, "via": "peer", "meta": False}, ours
            else:  # agy itself, or another hook
                who = {"from": "antigravity", "meta": True}
            ev("message", "message", {**who, "text": shape(m[2] if sender else text, self.capture)})
        return out

    def body(self, events):
        ids = {e["agent_id"] for e in events}
        named = lambda a: {**a, "name": self.run["name"]} if a["id"] == "main" and self.run["name"] else a
        return {"run": self.run, "agents": [named(a) for a in self.agents.values() if a["id"] in ids], "events": events}


def check(path):
    """Refuses a transcript in a form that this version does not know."""
    with open(path, "rb") as f:
        line = f.readline()
    try:
        d = json.loads(line) if line.endswith(b"\n") else None
    except ValueError:
        d = {}
    if d is not None and not (
        isinstance(d, dict)
        and type(d.get("step_index")) is int
        and all(isinstance(d.get(k), str) for k in ("source", "type", "created_at"))
    ):
        raise RuntimeError("This version of Antigravity CLI writes transcripts in a form swint doesn't know yet.")


def sync(
    path, transport, capture="redacted", role="agent", follow=False, offsets=None, swarm=None, swarm_name=None, **more
):
    """Send one conversation with its subagents, in the order things happened. `more`: see stream.stream."""
    path = Path(path)
    check(path)
    root, s = root_of(path), Session(session_of(path), capture, role, swarm=swarm, swarm_name=swarm_name)

    def subagents(known):
        noted = summaries(root)
        s.about(noted.get(s.session, {}))
        family, found = {s.session}, True
        while found:  # subagents can start their own
            found = [c for c, x in noted.items() if x["parent"] in family and c not in family]
            for c in found:
                family.add(c)
                s.subagent(c, noted[c])
                p = root / "brain" / c / LOG
                if str(p) not in known and p.is_file():
                    yield p, partial(s.line, conversation=c)

    return stream(path, s, subagents, transport, follow=follow, offsets=offsets, **more)
