"""Codex sessions (~/.codex/sessions/<year>/<month>/<day>/rollout-<time>-<thread id>.jsonl) as swint events.

Each session is a run "cx-<thread id>". The main agent is "main". A subagent is a thread with a file of its own, which
names the thread that all of them belong to, and is "agent-<thread id>". Reasoning is never sent.

Codex calls this format unstable. There are two kinds so far, which the first line tells apart as `history_mode`:
  legacy      messages as events of their own (user_message, agent_message), tokens in token_count
  paginated   messages and results as item_completed, tokens in token_usage_record
In both, what the model asked for and got back is in response_item. A file that does not look like one of these stops
the watch with the reason, since wrong numbers are worse than none."""

import json
import os
import re
import shlex
import socket
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import codex_queue, edges, media
from .commands import CONTROL, PEER
from .hook import allowed
from .hookfile import HOOK, share_hook, unshare_hooks
from .redact import redact_text, shape
from .stream import event_id, stream

TITLE, RUN = "Codex", "cx-"  # what harnesses.py asks of every harness
CAPTURES, TAKES = ("redacted", "metadata", "full"), ("message", "connect", "pause", "resume", "stop")
ARRIVES = (
    "Messages arrive through Codex's own queue: within 10 seconds if the session is idle, otherwise at the end of "
    "its turn.\n"
    "In Codex, a message from the operator or another agent appears as if you had typed it. Only the lines swint puts "
    "around it say who it is from."
)
HOLDS = (
    "Pause and stop work through a hook, which Codex only runs once you trust it. Open the session now, or close it "
    "and open it again with\n"
    "    codex resume {session}\n"
    'Codex then says a hook needs review. Choose "Review hooks" and trust the one whose command names swint\'s '
    "hook.py. It asks once, not each time."
)
# the same, as steps for the list that `swint` shows when a watch starts in the background
TODO = (
    "Restart your Codex session so swint can pause and stop it. Quit it with /quit, then run\n"
    "    codex resume {session}",
    'Codex asks you to review the hook: choose "Review hooks" and trust the one whose command names '
    "swint's hook.py. It asks once for each place swint is installed.",
)
FIRST, LAST = (0, 145, 0), (0, 179, 0)  # the versions this was tested with, the oldest and the newest
NOTE = (
    "Read from Codex's own session files, whose format may change. Tested with Codex 0.145.0 to 0.179.0 on Linux; "
    "macOS and Windows are untested."
)

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# a second id: the thread was taken back to an earlier point
FILE = re.compile(rf"rollout-\d{{4}}-\d\d-\d\dT\d\d-\d\d-\d\d-({UUID})(?:_{UUID})?\.jsonl")
LOOK = 5  # seconds between looks for new subagents

# What a line can be. These are left out on purpose; anything that is neither here nor handled below is reported once.
QUIET = {
    "line": {
        "session_meta",
        "world_state",
        "dynamic_tools_updated",
        "retained_context",
        "security_risk_score",
        "realtime_item",
        "inter_agent_communication",
        "inter_agent_communication_metadata",
    },
    "event": {
        "thread_settings_applied",
        "thread_goal_updated",
        "agent_reasoning",
        "agent_reasoning_raw_content",
        "raw_response_completed",
        "entered_review_mode",
        "exited_review_mode",
        "web_search_end",
        "image_generation_end",
        "context_compacted",
        "sub_agent_activity",
        "task_started",
        "turn_started",
    },
    "item": {
        "Reasoning",
        "Plan",
        "HookPrompt",
        "FunctionCallOutput",
        "SubAgentActivity",
        "WebSearch",
        "ImageView",
        "Extension",
        "ImageGeneration",
        "EnteredReviewMode",
        "ExitedReviewMode",
        "ContextCompaction",
    },
    "response": {
        "message",
        "reasoning",
        "additional_tools",
        "configuration_update",
        "compaction",
        "context_compaction",
        "compaction_summary",
    },
}
SHELLS = ("exec_command", "shell_command", "shell", "local_shell")


class Unknown(RuntimeError):
    """This session cannot be read, with the reason in plain words."""


def home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


# ---------- which sessions there are


def session_of(path):
    """The thread's id in the file's name. It becomes the name of a folder, so nothing else may come out."""
    m = FILE.fullmatch(Path(path).name)
    if not m:
        raise ValueError("not a session file of Codex")
    return m.group(1)


def meta(path):
    """What the first line says about the thread, or None if it is not written yet or not one of Codex."""
    try:
        with open(path, "rb") as f:
            line = f.readline()
        d = json.loads(line) if line.endswith(b"\n") else None
    except (OSError, ValueError):
        return None
    m = d.get("payload") if isinstance(d, dict) and d.get("type") == "session_meta" else None
    return m if isinstance(m, dict) else None


def place():
    return home() / "sessions"


def sessions(root=None):
    """Those that a person started, most recently active first. Codex packs files that were not used for a week;
    resuming the session in Codex unpacks them."""
    files = [p for p in Path(root or place()).glob("*/*/*/rollout-*.jsonl") if FILE.fullmatch(p.name)]
    found, ids = [], set()
    for p in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True):
        m = meta(p)
        if m and not m.get("parent_thread_id") and not isinstance(m.get("source"), dict) and session_of(p) not in ids:
            ids.add(session_of(p))
            found.append(p)
    return found


def names():
    """Thread id -> the name a person gave it. Codex keeps them in its database; older versions in a file."""
    out = {}
    try:
        with open(home() / "session_index.jsonl", encoding="utf-8") as f:
            for line in f:
                d = json.loads(line)
                out[d["id"]] = d["thread_name"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    dbs = sorted(home().glob("state_*.sqlite"), key=lambda p: [int(n) for n in re.findall(r"\d+", p.name)])
    if dbs:
        try:
            db = sqlite3.connect(f"{dbs[-1].absolute().as_uri()}?mode=ro", uri=True, timeout=1)
            try:
                out.update(db.execute("select id, name from threads where name is not null and name <> ''").fetchall())
            finally:
                db.close()
        except sqlite3.Error:  # an older layout, or busy: the name is a convenience
            pass
    return {k: v for k, v in out.items() if isinstance(v, str) and v.strip()}


def asked(path):
    """The first line of the first prompt, which is what Codex shows for a session without a name."""
    try:
        with open(path, "rb") as f:
            for line in f:
                if b"user_message" in line or b"UserMessage" in line:
                    d = json.loads(line)
                    text = _prompt(d["payload"].get("item") or d["payload"])
                    if text and text.strip():
                        return text.strip().splitlines()[0][:80]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def title(path):
    return names().get(session_of(path)) or asked(path)


def find(query, paths):
    """By id, the start of one or a name; the closest kind of match wins. All that tie are returned, so the caller can
    refuse to guess."""
    q = query.strip().lower()
    by_id = [p for p in paths if session_of(p) == q] or [
        p for p in paths if len(q) >= 4 and session_of(p).startswith(q)
    ]
    if by_id or not q:
        return by_id
    known = names()
    called = [(p, (known.get(session_of(p)) or asked(p) or "").lower()) for p in paths]
    return [p for p, n in called if n == q] or [p for p, n in called if q in n]


# ---------- whether it can be read


def check(m, log):
    """Stops for a file that this was not made for. For a newer Codex it says so and goes on: each line is still checked
    as it is read."""
    version = re.match(r"(\d+)\.(\d+)\.(\d+)", str(m.get("cli_version") or ""))
    if not version or m.get("history_mode") not in (None, "legacy", "paginated"):
        raise Unknown("swint doesn't know this Codex session's format, so none of it is sent.")
    v = tuple(int(x) for x in version.groups())
    if v < FIRST:
        raise Unknown(
            f"This session was started with Codex {version.group()}; swint reads sessions from "
            f"{'.'.join(map(str, FIRST))} on. Update Codex and start a new session."
        )
    if v > LAST:
        log(
            f"Codex {version.group()} is newer than what swint was tested with ({'.'.join(map(str, LAST))}). "
            "Watching continues as long as the session looks as expected."
        )


# ---------- one line


def _text(content):
    if isinstance(content, str):
        return content
    return "\n".join(b["text"] for b in content or [] if isinstance(b, dict) and isinstance(b.get("text"), str))


def _media(items):
    """Placeholders for the images and sounds in a list of Codex's items: of what a person gave (UserInput) and of what
    a tool gave back. A local file is known by the ending of its name only; its path is never sent."""
    out = []
    for b in items if isinstance(items, list) else []:
        t = b.get("type") if isinstance(b, dict) else None
        kind = "image/*" if t in ("image", "input_image", "local_image") else "audio/*"
        if t in ("image", "input_image", "audio", "input_audio"):
            url = b.get("image_url" if kind == "image/*" else "audio_url")
            m = media.from_url(url) if url else media.item(kind)  # else a file id
            out.append(m if m["mime"] != media.UNKNOWN else media.item(kind))
        elif t in ("local_image", "local_audio"):
            out.append(media.by_name(b.get("path"), kind))
    return out


def _given(p):
    """Placeholders for what a user_message event lists beside its text: images as data: URLs, local images by their
    paths, and files by their ids."""
    images = p.get("images") if isinstance(p.get("images"), list) else []
    local = p.get("local_images") if isinstance(p.get("local_images"), list) else []
    ids = p.get("file_ids") if isinstance(p.get("file_ids"), list) else []
    return (
        [media.from_url(u) for u in images]
        + [media.by_name(x, "image/*") for x in local]
        + [media.item("image/*") for _ in ids]
    )


def _prompt(p):
    """What a person wrote: the text of a UserMessage item, or of a user_message event."""
    return _text(p["content"]) if "content" in p else p.get("message") or ""


def _arguments(p):
    """What a tool was called with. Most arguments come as JSON in a string."""
    raw = p.get("arguments", p.get("input", p.get("action")))
    if isinstance(raw, str) and "arguments" in p:
        try:
            return json.loads(raw)
        except ValueError:
            pass
    return raw


def _tool(p, given):
    """The tool's name and input. A shell is always "shell" with a `command`, whichever of its names this version
    uses."""
    name, space = p.get("name") or p["type"].replace("_call", ""), p.get("namespace") or ""
    if name in SHELLS and not space:
        rest = dict(given) if isinstance(given, dict) else {"command": given}
        command = rest.pop("cmd", None) or rest.pop("command", None)
        if isinstance(command, list):  # ["bash", "-lc", "ls"]
            command = command[-1] if len(command) == 3 and command[1] in ("-lc", "-c") else " ".join(map(str, command))
        return "shell", {"command": command, **rest}
    return f"{space}__{name}" if space.startswith("mcp__") else name, given


def _failed(output):
    """Whether a result says itself that the command failed, for versions that do not note it beside."""
    m = re.search(r"^(?:Process exited with code|Exit code:) (-?\d+)", output[:2000], re.M)
    return bool(m and m.group(1) != "0")


class Thread:
    """One file: the session's own, or a subagent's."""

    def __init__(self, session, agent_id, m):
        self.session, self.aid, self.id = session, agent_id, m["id"]
        self.own = not m.get("forked_from_id")  # a fork starts with a copy of the other thread's history
        self.paginated = m.get("history_mode") == "paginated"
        self.model, self.total, self.calling = None, None, False
        # by call id: whether it failed, which results were sent, who it reached
        self.ended, self.given, self.reached = {}, set(), {}

    def line(self, d):
        """Events for one parsed line (possibly none)."""
        try:
            return self._line(d)
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            raise Unknown(
                f"A line of this Codex session ({d.get('type')}) doesn't look as swint expects, so watching stops "
                "here rather than show something wrong. Please report it with your version of Codex "
                f"({type(e).__name__})"
            ) from e

    def _line(self, d):
        t = d.get("type")
        if t is None:  # damaged, or not JSON
            return []
        p = d["payload"]
        if not self.own:  # ids carry the time they were made, so the copied turns have smaller ones
            self.own = t == "event_msg" and p["type"] in ("task_started", "turn_started") and p["turn_id"] > self.id
            return []
        ts, uid, out = (
            datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")),
            f"{self.id}:{json.dumps(d, sort_keys=True)}",
            [],
        )

        def ev(kind, payload, part=0):
            out.append(
                {
                    "id": event_id(ts, uid, part),
                    "ts": ts.isoformat(),
                    "kind": kind,
                    "agent_id": self.aid,
                    "parent_id": None,
                    "payload": payload,
                    "refs": None,
                }
            )
            return out[-1]["id"]

        if t == "turn_context":
            self.model = p["model"]
            self.session.agents[self.aid]["model"] = self.model
        elif t == "token_usage_record":
            self._tokens(ev, p["usage"], p.get("model"))
        elif t == "compacted":
            ev("annotation", {"subtype": "compact_summary", "text": self._shape(p.get("message") or "")})
        elif t == "response_item":
            self._response(ev, ts, p)
        elif t == "event_msg":
            self._event(ev, p)
        elif t not in QUIET["line"]:
            self.session.strange(t)
        return out

    def _shape(self, value):
        return shape(value, self.session.capture)

    def _event(self, ev, p):
        t = p["type"]
        if t == "item_completed":
            self._item(ev, p["item"])
        elif t == "user_message":
            self._asked(ev, p)
        elif t == "agent_message":
            ev("output", {"text": self._shape(p["message"])})
        elif t == "token_count":
            total = not self.paginated and p.get("info") and p["info"]["total_token_usage"]
            if total and total != self.total:  # it is repeated when nothing was used, such as at the start of a turn
                self.total = total
                self._tokens(ev, p["info"]["last_token_usage"], self.model)
        elif t == "mcp_tool_call_end":
            r = p["result"]
            self._ends(ev, p["call_id"], "Err" in r or bool(r["Ok"].get("isError", r["Ok"].get("is_error"))))
        elif t == "patch_apply_end":
            self._ends(ev, p["call_id"], not p["success"])
        elif t == "turn_aborted":
            ev("annotation", {"subtype": "turn_aborted", "text": str(p.get("reason") or "")[:100]})
        elif t in ("task_complete", "turn_complete"):
            ev("annotation", {"subtype": "turn_duration", "duration_ms": p.get("duration_ms")})
        elif t == "thread_rolled_back":
            ev("annotation", {"subtype": "rolled_back", "text": f"{int(p['num_turns'])} turns taken back"})
        elif t not in QUIET["event"]:
            self.session.strange(t)

    def _item(self, ev, i):
        t = i["type"]
        if t == "UserMessage":
            self._asked(ev, i)
        elif t == "AgentMessage":
            ev("output", {"text": self._shape(_text(i["content"]))})
        elif t in ("CommandExecution", "McpToolCall", "FileChange", "DynamicToolCall", "CollabAgentToolCall"):
            if t == "CollabAgentToolCall" and i["tool"] == "spawn_agent":
                for x in i["receiver_thread_ids"]:
                    self.session.started[x] = {"spawned_by": i["id"], "task": i.get("prompt")}
            self._ends(ev, i["id"], i.get("status") in ("failed", "declined"), i.get("aggregated_output"))
        elif t not in QUIET["item"]:
            self.session.strange(t)

    def _asked(self, ev, p):
        text, got = _prompt(p), _media(p["content"]) if "content" in p else _given(p)
        more = {"media": got} if got else {}
        if text and _ours(p):  # put into the queue by swint, known by the id that it gave it. Not typed here
            ev("message", {**_delivered(text), "text": self._shape(text)})
        elif text or got:
            ev(
                "message",
                {
                    "from": "operator" if self.aid == "main" else "agent",
                    "meta": False,
                    "text": self._shape(media.joined(text, got)),
                    **more,
                },
            )

    def _response(self, ev, ts, p):
        """What the model asked for, and what it got."""
        t = p["type"]
        if t in (
            "function_call",
            "custom_tool_call",
            "local_shell_call",
            "tool_search_call",
            "web_search_call",
            "image_generation_call",
        ):
            call = p.get("call_id") or p.get("id")
            tool, given = _tool(p, _arguments(p))
            # those two run at OpenAI, within the answer
            self.calling = self.calling or t not in ("web_search_call", "image_generation_call")
            eid = ev("tool_call", {"tool": tool, "call_id": call, "input": self._shape(given)})
            if tool == "shell" and self.session.capture != "metadata" and isinstance(given.get("command"), str):
                self.reached[call] = self.session.reaches(given["command"], ts, self.aid, f"{self.id}:{call}", eid)
            if t in ("web_search_call", "image_generation_call"):
                # the image that was made comes as base64, without its type; what it was saved as is not sent
                got = [media.from_base64(media.UNKNOWN, p["result"])] if p.get("result") else []
                ev(
                    "tool_result",
                    {
                        "call_id": call,
                        "is_error": p.get("status") == "failed",
                        "output": self._shape(media.label(got)),
                        **({"media": got} if got else {}),
                    },
                    1,
                )
        elif t in ("function_call_output", "custom_tool_call_output", "tool_search_output"):
            call, text = p.get("call_id"), _text(p.get("output") if "output" in p else json.dumps(p.get("tools")))
            failed = self.ended.get(call, _failed(text))
            self.given.add(call)
            self.session.edges += [{**e, "failed": failed} for e in self.reached.pop(call, ())]
            got = _media(p.get("output"))  # such as what view_image gives back
            ev(
                "tool_result",
                {
                    "call_id": call,
                    "is_error": failed,
                    "output": self._shape(media.joined(text, got)),
                    **({"media": got} if got else {}),
                },
            )
        elif t == "agent_message":
            self._told(ev, p)
        elif t not in QUIET["response"]:
            self.session.strange(t)

    def _ends(self, ev, call, failed, output=None):
        """How a call ended. Codex notes it before the result is given back, except for a command that went on in the
        background: if that fails later, the failure is sent as a second result."""
        self.ended[call] = failed
        if failed and call in self.given:
            ev("tool_result", {"call_id": call, "is_error": True, "output": self._shape(output or "")}, 1)

    def _told(self, ev, p):
        """A message between an agent and its subagents. What OpenAI encrypts is not readable on this machine either."""
        author, text = str(p["author"]), _text(p["content"])
        text = text.split("Payload:\n", 1)[-1]
        if not text.strip() and any(b.get("type") == "encrypted_content" for b in p["content"]):
            text = "(encrypted by OpenAI, so it cannot be shown)"
        above = str(p["recipient"]).startswith(author.rstrip("/") + "/")
        who = (
            {"from": "agent"}
            if above
            else {"from": redact_text(author.rstrip("/").split("/")[-1])[:200] or "subagent", "via": "subagent"}
        )
        if who["from"].strip().lower() == "operator":  # that word means the person
            who["from"] = "agent named operator"
        ev("message", {**who, "meta": False, "text": self._shape(text)})

    def _tokens(self, ev, u, model):
        """One answer of the model. Codex counts what came from the cache as part of the input; swint counts it
        apart."""
        read, wrote = u.get("cached_input_tokens") or 0, u.get("cache_write_input_tokens") or 0
        ev(
            "model_call",
            {
                "model": model,
                "input_tokens": max(0, u["input_tokens"] - read - wrote),
                "output_tokens": u["output_tokens"],
                "cache_read_tokens": read,
                "cache_write_tokens": wrote,
                "stop_reason": "tool_use" if self.calling else "end_turn",
            },
        )
        self.calling = False


# ---------- messages from the console (codex_queue.py)

OURS = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")  # how swint's ids look
# what swint writes into the session itself: another agent's message (commands.PEER), or a note of its own
OWN = "swint: "


def _ours(p):
    """The id of a message that swint put into the queue, or None. Without the tag (earlier versions of swint), a
    client of Codex may have given one a person typed an id of the same form, so the text has to be swint's too."""
    id = p.get("client_id")
    if not isinstance(id, str):
        return None
    if id.startswith(codex_queue.TAG):
        id = id[len(codex_queue.TAG) :]
        return id if OURS.fullmatch(id) else None
    text = _prompt(p)
    return id if OURS.fullmatch(id) and (PEER.match(text) or text.startswith(OWN)) else None


def _delivered(text):
    """Who a message that swint put into the queue is from. The operator's is exactly what they wrote in the console;
    another agent's names it, and is only its claim."""
    m = PEER.match(text)
    if m:
        name = m[1]
        if name.strip().lower() in ("operator", "agent"):  # those words mean the person and the parent
            name = f"session named {name}"
        return {"from": name, "via": "peer", "meta": False}
    if text.startswith(OWN):
        return {"from": "swint", "meta": True}
    return {"from": "operator", "via": "console", "meta": False}


def _asking(d):
    """What a line notes of a message to the session, or {}."""
    p = d.get("payload")
    if d.get("type") != "event_msg" or not isinstance(p, dict):
        return {}
    i = p.get("item") if p.get("type") == "item_completed" else p if p.get("type") == "user_message" else None
    return i if isinstance(i, dict) and i.get("type") in ("UserMessage", "user_message") else {}


def given(d):
    """The id of the message from swint that the session was given with this line, or None."""
    return _ours(_asking(d))


def typed(d):
    return bool(_asking(d)) and not given(d)


def rests(d):
    """Whether the person interrupted the session with this line, so that its queue waits until they write there again.
    False if a turn begins, else None."""
    p = d.get("payload")
    kind = p.get("type") if d.get("type") == "event_msg" and isinstance(p, dict) else None
    return True if kind == "turn_aborted" else False if kind in ("task_started", "turn_started") else None


push, withdraw = codex_queue.push, codex_queue.withdraw


def acts(d):
    """Whether the agent runs a command with this line. Codex asks the hooks before each of those."""
    p = d.get("payload")
    return (
        d.get("type") == "response_item"
        and isinstance(p, dict)
        and p.get("type") == "function_call"
        and p.get("name") in ("exec_command", "shell_command", "shell")
    )


def settings_file():
    return home() / "hooks.json"


def add_hooks(session, allow, folder, file=None):
    """Messages need no hook. Pause and stop need one, the same for all sessions."""
    codex_queue.program()
    if set(allow) & set(CONTROL):
        command = shlex.join([sys.executable, HOOK, "hold", str(folder)])
        share_hook(
            file or settings_file(), "PreToolUse", {"type": "command", "command": command, "timeout": 40 * 60}, folder
        )


def remove_hooks(session, folder, file=None):
    def used():
        return session is not None and any(
            allowed(str(f), op) for f in folder.glob("*-*") if f.name != session and _is_codex(f) for op in CONTROL
        )

    unshare_hooks(file or settings_file(), folder, used)


def _is_codex(folder):
    try:
        return json.loads((folder / "watch.lock").read_text()).get("run", "").startswith(RUN)
    except (OSError, ValueError):
        return False


# ---------- the session


class Session:
    """What all threads of one session share: the run, its agents, and the edges to other agents."""

    def __init__(
        self, m, capture="redacted", role="agent", swarm=None, swarm_name=None, reach=None, name=None, log=print
    ):
        git = m.get("git") if isinstance(m.get("git"), dict) else {}
        config = {
            "host": socket.gethostname(),
            "harness": "codex",
            "harness_version": m.get("cli_version"),
            "cwd": m.get("cwd"),
            "git_branch": git.get("branch"),
            "reach": reach,
        }
        self.run = {
            "id": RUN + m["id"],
            "name": name,
            "config": {k: v for k, v in config.items() if v},
            **({"swarm": swarm, "swarm_name": swarm_name} if swarm else {}),
        }
        self.run = {k: v for k, v in self.run.items() if v is not None or k == "name"}
        self.id, self.capture, self.log, self.known = m["id"], capture, log, None
        self.agents = {
            "main": {"id": "main", "name": "codex", "role": role, "harness": "codex", "capabilities": {"actions": []}}
        }
        self.started, self.edges, self.odd = {}, [], set()  # thread id -> how it was started

    def thread(self, m):
        """The reader for one more file of this session."""
        if m["id"] == self.id:
            return Thread(self, "main", m)
        aid, up = f"agent-{m['id']}", m.get("parent_thread_id")
        path = str(m.get("agent_path") or "").rstrip("/").split("/")[-1]
        name = path or m.get("agent_nickname") or m.get("agent_role") or "subagent"
        self.agents[aid] = {
            "id": aid,
            "name": redact_text(str(name))[:200],
            "role": "subagent",
            "harness": "codex",
            "capabilities": {"actions": []},
            "parent_id": "main" if up in (None, self.id) else f"agent-{up}",
        }
        return Thread(self, aid, m)

    def strange(self, kind):
        if kind not in self.odd:
            self.odd.add(kind)
            self.log(
                f"this Codex writes something that swint does not know ({redact_text(str(kind))[:60]}); it is left out"
            )

    def reaches(self, command, ts, aid, seed, evidence):
        if self.known is None:
            self.known = edges.aliases()
        return edges.reached(command, self.known, ts, aid, seed, evidence)

    def _agent(self, a):
        if a["id"] == "main":
            return {**a, "name": str(self.run["name"])[:200]} if self.run.get("name") else a
        how = self.started.get(a["id"][len("agent-") :])
        if not how:
            return a
        task = how["task"] and shape(str(how["task"]), self.capture, 900)
        return {**a, "spawned_by": str(how["spawned_by"])[:200], **({"task": task} if isinstance(task, str) else {})}

    def body(self, events):
        ids = {e["agent_id"] for e in events}
        return {
            "run": dict(self.run),
            "agents": [self._agent(a) for a in self.agents.values() if a["id"] in ids],
            "events": events,
        }


def _files(root, since):
    """Session files in the folders of `since` (year, month, day) and the days after."""
    for day in root.glob("*/*/*"):
        if day.parts[-3:] >= since:
            yield from (p for p in day.glob("rollout-*.jsonl") if FILE.fullmatch(p.name))


def _since(session_id):
    """The folder of the day before the thread was made, as its id has the time. Codex names folders by local time."""
    made = datetime.fromtimestamp(int(session_id.replace("-", "")[:12], 16) / 1000, timezone.utc) - timedelta(days=1)
    return tuple(made.strftime("%Y %m %d").split())


def called(path, capture):
    """The run's name: the one a person gave it, else how its first prompt starts, unless text is not to be sent."""
    name = names().get(session_of(path)) or (None if capture == "metadata" else asked(path))
    return name and redact_text(name)[:200]


def done(path):
    pass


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
    **more,
):
    """Send one session with its subagents, in the order things happened. `more`: see stream.stream."""
    path = Path(path)
    m = meta(path)
    if not m or m.get("id") != session_of(path):
        raise Unknown("This file doesn't start like a Codex session, so none of it is sent.")
    check(m, log)
    s = Session(
        m,
        capture,
        role,
        swarm,
        swarm_name,
        {"addresses": edges.addresses()} if follow else None,
        called(path, capture),
        log,
    )
    root, since, others, looked = path.parents[3], _since(m["id"]), {path}, None

    def more_files(known):
        """Subagents, and further files of this thread, which Codex starts when it is taken back to an earlier point."""
        nonlocal looked
        if looked is not None and time.monotonic() - looked < LOOK:
            return
        looked = time.monotonic()
        s.run["name"] = called(path, capture)
        for p in sorted(set(_files(root, since)) - others):
            about = meta(p)
            if about is None:  # not written yet
                continue
            others.add(p)
            if about.get("id") and (about.get("session_id") == s.id or about["id"] == s.id):
                yield p, s.thread(about).line

    s.line = s.thread(m).line
    return stream(path, s, more_files, transport, follow=follow, offsets=offsets, log=log, **more)
