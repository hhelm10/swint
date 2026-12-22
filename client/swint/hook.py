"""What Claude Code runs: `python hook.py act FOLDER SESSION` before each tool call, `python hook.py wait FOLDER
SESSION` in the background after each prompt. They do nothing in any other session, and nothing once the `swint watch`
that added them is gone. Both read only files that it wrote in FOLDER/SESSION, never the network. Any failure here lets
the agent go on.

For Codex it is `python hook.py hold FOLDER`, the same for every session, since a person has to trust each hook there by
its text.

For Antigravity CLI it is `python hook.py agy FOLDER`, also the same for every conversation.

act: denies the call and ends the turn while a stop is in force, and holds the call during a pause.
hold: the same for Codex, where a hook can only deny the call. The agent is told why, and its turn goes on without
tools.
agy: the same again, and before each call of the model it gives the messages that wait. Nothing can wake an idle
conversation there.
waits: notes that the session waits for the person at its terminal: for a permission, an answer or a plan
(PermissionRequest), or for the next prompt (Notification). It answers nothing and prints nothing, so Claude Code asks
the person as it would without it; the watch sends that it waits. For every watch, also one that only reads.
wait: exits with status 2 when the operator, or an agent that a person connected, sends a message, which wakes the
session and shows it the message. Where the session runs in tmux, the watch writes the operator's messages into its
prompt instead, and this gives only those of other agents, and an operator's message that found the prompt busy for a
minute (control.py, FREE), which the watch then hands to it."""

import json
import os
import re
import sys
import time

# Claude Code puts 'Stop hook blocking error from command "UserPromptSubmit": ' before it
NOT_AN_ERROR = "This is not an error: swint delivers a message through this hook.\n"
HOLD = 30 * 60  # seconds a paused call waits before it is denied
SESSION = re.compile(r"[0-9A-Za-z-]{1,64}")


UNREAD = object()  # what watch() gave, where it wasn't asked yet


def watch(folder):
    """What the watch beside the session wrote in its lock file, read once and checked, or None if no watch holds the
    lock now. It holds it for as long as it lives, however it ends."""
    import fcntl

    try:
        with open(os.path.join(folder, "watch.lock")) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return None  # nobody holds it
            except BlockingIOError:
                d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("allow"), list):
        return None
    if not all(isinstance(a, str) for a in d["allow"]):
        return None
    return {"allow": d["allow"], "pushes": d.get("pushes")}


def allowed(folder, op, seen=UNREAD):
    """Whether a `swint watch` runs beside the session now and may do `op`. `seen`: what watch() gave."""
    w = watch(folder) if seen is UNREAD else seen
    return bool(w) and op in w["allow"]


def can_lock():
    """Whether this system locks files as swint does (fcntl, as on Linux and macOS). Where it doesn't, nothing notes
    that a session waits."""
    try:
        import fcntl  # noqa: F401
    except ImportError:
        return False
    return True


CAPTURES = ("redacted", "full", "metadata")


def reader(folder):
    """The capture level of the watch that follows the session now and reads what `waits` notes (claude_code._reading
    holds reads.lock and writes it there), or None if none does."""
    d = _held(folder)
    return d and d["capture"]


def _held(folder):
    """What the watch that holds reads.lock wrote in it: its capture level, and which reader it is (a new one each
    time a watch begins to read), or None if no watch holds it."""
    import fcntl

    try:
        with open(os.path.join(folder, "reads.lock")) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return None  # nobody holds it
            except BlockingIOError:
                d = json.load(f)
    except (OSError, ValueError):
        return None
    c = d.get("capture") if isinstance(d, dict) else None
    return {"capture": c, "reader": d.get("reader")} if c in CAPTURES else None


def watching(folder):
    """Whether a watch follows the session now (hookfile.py keeps its hooks)."""
    return reader(folder) is not None


WAITS, ABOUT = 50, 200  # notes that may wait for the watch at most; characters kept of what a wait is about
FIELDS = ("command", "file_path", "path", "url", "pattern")  # what a permission is about, the first one there


def about(tool, given):
    """What a wait is about, from the tool's input: the question asked, or for a permission the command, path or URL.
    Only that field is taken, before anything is cut, and nothing else of the input."""
    if not isinstance(given, dict) or tool == "ExitPlanMode":
        return None
    if tool == "AskUserQuestion":
        qs = given.get("questions")
        q = qs[0].get("question") if isinstance(qs, list) and qs and isinstance(qs[0], dict) else None
        return q if isinstance(q, str) else None
    return next((given[k] for k in FIELDS if isinstance(given.get(k), str)), None)


def shaped(text, capture):
    """`text` as the watch's capture level sends it: only its length with `metadata`, else cut, and redacted unless
    `full`."""
    if text is None or not text.strip():
        return None
    if capture == "metadata":
        return {"chars": len(text)}
    if capture == "full":
        return text[:ABOUT]
    sys.path[0] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    from swint.redact import redact_text

    return redact_text(text[: ABOUT * 4])[:ABOUT]


def waits(folder, d):
    """Notes for the watch what the session waits for: the hook's event, the tool, the subagent if it is one, and what
    it is about, shaped as the watch's capture level wants it, in a file of its own that only the person can read.
    Nothing if no watch follows the session."""
    held = _held(folder)
    if held is None:
        return
    capture = held["capture"]
    place = os.path.join(folder, "waiting")
    os.makedirs(place, mode=0o700, exist_ok=True)
    if len(os.listdir(place)) >= WAITS:  # the watch is behind: what is there says enough
        return
    tool = str(d.get("tool_name") or "")[:100]
    note = {
        "at": time.time(),
        "event": str(d.get("hook_event_name") or "")[:40],
        "tool": tool,
        "what": shaped(about(tool, d.get("tool_input")), capture),
        "type": str(d.get("notification_type") or "")[:40],
        "agent": str(d.get("agent_id") or "")[:64],  # set where a subagent asks
        "reader": held["reader"],  # the watch it is for
    }
    name = os.path.join(place, f"{time.time_ns()}-{os.getpid()}")
    fd = os.open(name + ".part", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(note, f)
    os.replace(name + ".part", name + ".json")
    # the watch may have stopped while this was written, after it removed what it left unread: then nobody reads it.
    # It empties reads.lock before it removes them, so either that removal or this one finds the note
    now = _held(folder)
    if not now or now["reader"] != held["reader"]:
        try:
            os.unlink(name + ".json")
        except OSError:
            pass


def may_tell(folder, seen=UNREAD):
    """What the watch beside the session lets others write to it. An older watch knows only the operator, so `message`
    never stands for other agents."""
    w = watch(folder) if seen is UNREAD else seen
    if not w or w["pushes"] is True:  # the watch gives the session its messages itself
        return []
    return [op for right, op in (("message", "message"), ("connect", "agent-message")) if right in w["allow"]]


def pasted(folder, seen=UNREAD):
    """The messages that the watch writes into the prompt itself (control.py), as a list of operations."""
    w = watch(folder) if seen is UNREAD else seen
    return w["pushes"] if w and isinstance(w["pushes"], list) else []


def _state(folder):
    try:
        with open(os.path.join(folder, "state.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"op": "resume"}


def _note(folder, command, what="applied"):
    """Tell the watcher that a command took effect, or that a message was handed to Claude Code."""
    try:
        os.close(os.open(os.path.join(folder, what + "." + command["id"]), os.O_CREAT | os.O_WRONLY, 0o600))
    except OSError:
        pass


def act(folder, hold=HOLD, poll=0.5):
    s, end = _state(folder), time.monotonic() + hold
    while s["op"] == "pause" and allowed(folder, "pause") and time.monotonic() < end:
        _note(folder, s)
        time.sleep(poll)
        s = _state(folder)
    if s["op"] not in ("stop", "pause") or not allowed(folder, s["op"]):
        return None
    _note(folder, s)
    why = ("Stopped" if s["op"] == "stop" else "Paused for too long") + f" by the operator ({s['by'][:100]})"
    why += (f": {s['reason'][:500]}" if s["reason"] else "") + ". Tool calls stay off until the operator resumes."
    # for the person, not the agent
    return {
        "continue": False,
        "stopReason": why + " You can also run `swint resume SESSION` in another terminal.",
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": why,
        },
    }


def wait(folder, poll=1.0):
    import fcntl

    sys.path[0] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    from swint.commands import take

    os.makedirs(folder, mode=0o700, exist_ok=True)
    lock, parent = open(os.path.join(folder, "waiter.lock"), "a"), os.getppid()
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # an earlier prompt's waiter is still there: one is enough
    except OSError:
        return None
    _note(folder, {"id": "hook"}, "waits")  # the watch learns from this that the hooks work in this session
    while os.getppid() == parent:  # the session is gone once we have another parent
        seen = watch(folder)  # once for each look: what it may give, and what the watch pastes itself, agree
        ops = may_tell(folder, seen)
        if not ops:
            return None
        # one at a time: Claude Code's transcript then shows each message with its own sender (claude_code._hooked)
        found = take(folder, ops, pasted=pasted(folder, seen), label=True, one=True)
        if found:
            for c in found:
                if not c["more"]:  # the waiter after this one gives the next part
                    _note(folder, c)
            # Claude Code shows this as a hook's error, and tells the agent that it is not the user's input: so the
            # operator's words say who sent them (take's `label`), and another agent's come after the line that says it
            # isn't one
            text = "\n\n".join(c["given"] for c in found)
            return NOT_AN_ERROR + text if any(c.get("op") == "agent-message" for c in found) else text
        time.sleep(poll)
    return None


def hold(folder):
    if allowed(folder, "stop") or allowed(folder, "pause"):
        _note(folder, {"id": "hook"}, "acts")  # the watch learns from this that the person trusts the hook
    out = act(folder)
    # Codex lets a call go on if the answer holds anything else
    return out and {"hookSpecificOutput": out["hookSpecificOutput"]}


def give(folder):
    """The messages that wait for an Antigravity conversation, as steps before the next call of its model. They stand
    there as from the system, not the person."""
    sys.path[0] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    from swint.commands import take

    ops = may_tell(folder)
    if not ops:
        return {}
    _note(folder, {"id": "hook"}, "waits")  # the watch learns from this that the hooks work in this session
    found = take(folder, ops, label=True)
    for c in found:
        if not c["more"]:  # the next part goes with the next call of the model
            _note(folder, c)
    return {"injectSteps": [{"systemMessage": {"systemMessage": c["given"]}} for c in found]} if found else {}


def agy(root, d):
    """What Antigravity CLI does next. `{}` leaves everything as it is, also the question whether a command may run."""
    # a subagent has its own id, and stops with the session
    session, own, event = d["rootConversationId"], d["conversationId"], d["hookEventName"]
    if not SESSION.fullmatch(session) or not SESSION.fullmatch(own):
        return {}
    folder = os.path.join(root, session)
    denied = os.path.join(folder, "denied." + own)
    if event == "PreInvocation":
        if os.path.exists(denied):  # the person interrupted the turn before it could be ended
            os.unlink(denied)
        return give(folder) if own == session else {}
    if event == "PreToolUse":
        out = act(folder)
        if out:
            _note(folder, {"id": own}, "denied")
            return {"decision": "deny", "reason": out["hookSpecificOutput"]["permissionDecisionReason"]}
    if event == "PostInvocation" and os.path.exists(denied):
        os.unlink(denied)
        return {"terminationBehavior": "terminate"}  # else the model would go on and try the next tool
    return {}


def noted(argv):
    """`waits`, which must never change what Claude Code does: whatever happens, it ends at once, with status 0 and
    nothing printed."""
    try:
        d = json.load(sys.stdin)
        if len(argv) == 3 and d.get("session_id") == argv[2] and SESSION.fullmatch(argv[2]):
            waits(os.path.join(argv[1], argv[2]), d)
    except Exception:  # only a note: the session goes on as it would without it
        pass
    return 0


def main(argv):
    if argv and argv[0] == "waits":
        return noted(argv)
    if len(argv) == 2 and argv[0] == "agy":
        print(json.dumps(agy(argv[1], json.load(sys.stdin))))
        return 0
    if len(argv) == 2 and argv[0] == "hold":
        session = json.load(sys.stdin)["session_id"]
        out = hold(os.path.join(argv[1], session)) if SESSION.fullmatch(session) else None
        if out:
            print(json.dumps(out))
        return 0
    if len(argv) != 3:  # put there by an earlier version, for every session
        return 0
    what, root, watched = argv
    d = json.load(sys.stdin)
    session = d["session_id"]
    if session != watched or not SESSION.fullmatch(session):
        return 0
    folder = os.path.join(root, session)
    if what == "act":
        out = act(folder)
        if out:
            print(json.dumps(out))
    elif what == "wait":
        text = wait(folder)
        if text:
            sys.stdout.reconfigure(encoding="utf-8")
            # not stderr: there, words such as "No such file" in a message can make Claude Code take it for a broken
            # hook
            sys.stdout.write(text)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
