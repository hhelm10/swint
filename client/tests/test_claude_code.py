import json

import pytest

from swint import commands
from swint.client import ServerError
from swint.hook import NOT_AN_ERROR
from swint.claude_code import Session, sync


def lines():
    base = {"sessionId": "s1", "cwd": "/w", "gitBranch": "main", "isSidechain": False}
    yield {"type": "ai-title", "aiTitle": "Fix things", "sessionId": "s1"}
    yield {
        **base,
        "type": "user",
        "uuid": "u1",
        "timestamp": "2026-12-17T10:00:00Z",
        "message": {"role": "user", "content": "deploy it, TOKEN=abcdefgh12345678"},
    }
    msg = {"id": "m1", "model": "claude-opus-5-5", "usage": {"input_tokens": 10, "output_tokens": 5}}
    yield {
        **base,
        "type": "assistant",
        "uuid": "a1",
        "timestamp": "2026-12-17T10:00:01Z",
        "message": {**msg, "content": [{"type": "thinking", "thinking": "secret plans"}]},
    }
    yield {
        **base,
        "type": "assistant",
        "uuid": "a2",
        "timestamp": "2026-12-17T10:00:02Z",
        "message": {**msg, "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]},
    }
    yield {
        **base,
        "type": "user",
        "uuid": "u2",
        "timestamp": "2026-12-17T10:00:03Z",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "a\nb"}]},
    }


def test_session_mapping():
    s = Session(host="h")
    evs = [e for d in lines() for e in s.line(d)]
    kinds = [e["kind"] for e in evs]
    assert kinds == ["message", "model_call", "tool_call", "tool_result"]  # thinking dropped, usage once
    assert "abcdefgh12345678" not in str(evs)
    assert s.run["id"] == "cc-s1" and s.run["name"] == "Fix things"
    assert s.agents["main"]["model"] == "claude-opus-5-5"
    assert evs[2]["payload"]["tool"] == "Bash" and evs[3]["payload"]["call_id"] == "t1"


def test_ids_are_deterministic():
    a = [e["id"] for d in lines() for e in Session(host="h").line(d)]
    b = [e["id"] for d in lines() for e in Session(host="h").line(d)]
    assert a == b and len(set(a)) == len(a) and all(len(i) == 26 for i in a)


class Sent:
    """A transport that keeps what it is given."""

    def __init__(self):
        self.bodies, self.failed = [], []

    def send(self, body):
        self.bodies.append(json.loads(json.dumps(body)))
        return {}

    @property
    def events(self):
        return [e for b in self.bodies for e in b["events"]]

    @property
    def agents(self):
        out = {}
        for b in self.bodies:
            for a in b["agents"]:
                out.setdefault(a["id"], {}).update(a)
        return out


def said(uid, sec, text=None, agent=None, call=None, name="Agent", **usage):
    d = {
        "type": "assistant",
        "sessionId": "s1",
        "uuid": uid,
        "timestamp": f"2026-12-17T10:00:{sec:02}.000Z",
        "isSidechain": bool(agent),
        "message": {
            "id": f"m-{uid}",
            "model": "claude-haiku-5-5",
            "usage": usage or None,
            "content": [
                {"type": "tool_use", "id": call, "name": name, "input": {}} if call else {"type": "text", "text": text}
            ],
        },
    }
    return {**d, "agentId": agent} if agent else d


def write(path, *lines, meta=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.writelines(json.dumps(d) + "\n" for d in lines)
    if meta:
        path.with_suffix(".meta.json").write_text(json.dumps(meta))


def session(tmp_path):
    main, sub = tmp_path / "s1.jsonl", tmp_path / "s1" / "subagents"
    write(main, said("a", 1, call="t1"), said("d", 9, "done"))
    write(
        sub / "agent-x1.jsonl",
        said("b", 3, "looking", agent="x1"),
        said("c", 5, call="t2", agent="x1"),
        meta={
            "agentType": "Explore",
            "description": "Find it, TOKEN=abcdefgh12345678",
            "toolUseId": "t1",
            "spawnDepth": 1,
        },
    )
    write(
        sub / "agent-x2.jsonl",
        said("e", 7, "deeper", agent="x2"),
        meta={"agentType": "general-purpose", "toolUseId": "t2", "spawnDepth": 2},
    )
    return main, sub


def test_subagents_are_agents_of_their_own(tmp_path):
    main, _ = session(tmp_path)
    t = Sent()
    sync(main, t, log=str)
    assert [e["agent_id"] for e in t.events] == ["main", "agent-x1", "agent-x1", "agent-x2", "main"]  # as it happened
    a = t.agents
    assert (
        a["agent-x1"]["parent_id"] == "main"
        and a["agent-x1"]["spawned_by"] == "t1"
        and a["agent-x1"]["name"] == "Explore"
    )
    assert a["agent-x2"]["parent_id"] == "agent-x1" and "parent_id" not in a["main"]
    assert a["agent-x1"]["task"].startswith("Find it") and "abcdefgh12345678" not in str(t.bodies)
    t = Sent()
    sync(main, t, capture="metadata", log=str)
    assert "task" not in t.agents["agent-x1"] and "Find it" not in str(t.bodies)


def test_every_file_resumes_where_it_was(tmp_path):
    main, sub = session(tmp_path)
    offsets = {}
    sync(main, Sent(), offsets=offsets, log=str)
    with open(sub / "agent-x1.jsonl", "a") as f:
        f.write('{"type": "assis')  # still being written
    write(main, said("f", 20, "more"))
    write(sub / "agent-x3.jsonl", said("g", 15, "new one", agent="x3"))
    t = Sent()
    sync(main, t, offsets=offsets, log=str)
    assert [e["payload"]["text"] for e in t.events] == ["new one", "more"]
    t = Sent()
    sync(main, t, offsets=offsets, log=str)
    assert t.events == []


class Forgetful(Sent):
    """swint after it has deleted the session: it takes it back only whole."""

    gone, failed = True, []

    def send(self, body):
        if self.gone and not body.get("again"):
            self.failed = [(410, "deleted")]
            return None
        self.gone = False
        return super().send(body)


def test_a_session_that_swint_deleted_is_sent_from_its_beginning(tmp_path):
    main, _ = session(tmp_path)
    offsets, first = {}, Sent()
    sync(main, first, offsets=offsets, log=str)
    assert first.bodies[0]["again"] is True  # whole, so it says so; swint only asks for it after a deletion
    write(main, said("f", 20, "more"))
    t = Forgetful()
    # the watch tries again after such an error
    with pytest.raises(ConnectionError, match="deleted this session.*from its beginning"):
        sync(main, t, offsets=offsets, log=str)
    assert t.bodies == [] and set(offsets.values()) == {0}
    sync(main, t, offsets=offsets, log=str, batch=2)
    assert [e["id"] for e in t.events][:5] == [e["id"] for e in first.events] and len(t.events) == 6
    assert [b.get("again") for b in t.bodies] == [True, None, None]
    write(main, said("h", 21, "and more"))
    t = Sent()
    sync(main, t, offsets=offsets, log=str)
    assert len(t.events) == 1 and "again" not in t.bodies[0]  # a part never claims to be the whole


def test_while_swint_still_deletes_the_watch_waits(tmp_path):
    main, _ = session(tmp_path)
    t = Forgetful()
    t.send = lambda body: t.failed.append((410, "deleted"))
    with pytest.raises(ConnectionError, match="still deleting"):
        sync(main, t, offsets={}, log=str)


def test_following_picks_up_new_subagents(tmp_path, monkeypatch):
    main, sub = session(tmp_path)
    t, waits = Sent(), []

    def sleep(_):
        waits.append(len(t.events))
        if len(waits) == 3:
            raise KeyboardInterrupt
        write(sub / f"agent-n{len(waits)}.jsonl", said(f"n{len(waits)}", 30, "hi", agent=f"n{len(waits)}"))

    monkeypatch.setattr("swint.stream.time.sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        sync(main, t, follow=True, log=str)
    assert waits == [5, 6, 7] and t.events[-1]["agent_id"] == "agent-n2"


def test_usage_says_what_the_price_depends_on():
    d = said(
        "u",
        1,
        "x",
        input_tokens=1,
        output_tokens=2,
        cache_creation_input_tokens=30,
        cache_creation={"ephemeral_1h_input_tokens": 20},
        speed="fast",
        inference_geo="us",
        server_tool_use={"web_search_requests": 2},
    )
    p = Session(host="h").line(d)[0]["payload"]
    assert p["cache_write_tokens"] == 30 and p["cache_write_1h_tokens"] == 20 and p["web_searches"] == 2
    assert p["speed"] == "fast" and p["geo"] == "us"


def test_following_sends_heartbeats_while_the_agent_is_idle(tmp_path, monkeypatch):
    main, _ = session(tmp_path)
    t, clock = Sent(), [1000.0]

    def sleep(s):
        clock[0] += s
        if clock[0] > 1095:
            raise KeyboardInterrupt

    monkeypatch.setattr("swint.stream.time.sleep", sleep)
    monkeypatch.setattr("swint.stream.time.monotonic", lambda: clock[0])
    with pytest.raises(KeyboardInterrupt):
        sync(main, t, follow=True, log=str)
    assert all(b["heartbeat"] for b in t.bodies) and t.bodies[0]["events"]
    beats = [b for b in t.bodies if not b["events"]]
    # at 30, 60 and 90 s
    assert len(beats) == 3 and beats[0]["run"]["id"] == t.bodies[0]["run"]["id"] and beats[0]["agents"] == []
    t = Sent()
    sync(main, t, log=str)
    assert t.bodies and not any("heartbeat" in b for b in t.bodies)  # an import is not a watcher


def test_heartbeats_stop_when_the_key_is_refused_but_not_for_a_server_error(tmp_path, monkeypatch):
    main, _ = session(tmp_path)

    class Down(Sent):
        def send(self, body):
            if not body["events"]:
                self.tries = getattr(self, "tries", 0) + 1
                if self.tries < 3:
                    raise ServerError(503)
                self.failed.append((401, "revoked"))
                return None
            return super().send(body)

    t, clock = Down(), [0.0]
    monkeypatch.setattr("swint.stream.time.sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr("swint.stream.time.monotonic", lambda: clock[0])
    with pytest.raises(RuntimeError, match="heartbeat"):
        sync(main, t, follow=True, log=str)
    assert t.tries == 3


def senders(lines):
    s = Session()
    return s, [
        (e["payload"]["from"], e["payload"].get("via"), e["payload"].get("meta"), e["payload"]["text"])
        for d in lines
        for e in s.line(d)
        if e["kind"] == "message"
    ]


def test_who_a_message_is_from():
    """As Claude Code 2.1 writes them: a row of its own for an idle session, an attachment for a busy one, and never
    both."""
    n = iter(range(100))
    row = lambda **kw: {"sessionId": "s1", "uuid": f"u{next(n)}", "timestamp": "2026-12-18T10:00:00Z", **kw}
    user = lambda text, **kw: row(type="user", message={"role": "user", "content": text}, **kw)
    busy = lambda prompt, mode="prompt", **origin: row(
        type="attachment",
        attachment={"type": "queued_command", "commandMode": mode, "prompt": prompt, "origin": origin},
    )
    peer = {"kind": "peer", "from": "bridge:session_1", "name": "Boss", "body": "  Merge it."}
    wrapped = (
        'Another Claude session sent a message:\n<cross-session-message from-name="Boss">\n  Merge '
        "it.\n</cross-session-message>"
    )
    hooked = lambda text: (  # how Claude Code shows what swint's hook gave the session (hook.py `wait`)
        "<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>\n<system-reminder>\nStop "
        f'hook blocking error from command "UserPromptSubmit": {text}\n</system-reminder>'
    )
    agent = commands.spoken({"op": commands.FROM_AGENT, "name": "operator", "args": {"text": "> Merge it.\nok"}})
    note = {"kind": "task-notification"}
    s, got = senders(
        [
            row(type="custom-title", customTitle="Worker"),
            user("typed", origin={"kind": "human"}, promptSource="typed"),
            busy("typed while busy", kind="human"),
            busy([{"type": "text", "text": "with a picture"}, {"type": "image"}], kind="human"),
            user("from an older version"),
            user("a skill", isMeta=True),
            user(wrapped, isMeta=True, origin=peer),
            busy(wrapped, **peer),
            busy(wrapped, **{**peer, "name": "Operator"}),
            busy(wrapped, **{**peer, "name": None, "body": 5}),
            busy("report", kind="peer", **{"from": "a1", "handback": True, "name": "Explore", "body": "found it"}),
            user("<task-notification>x", origin={"kind": "task-notification"}),
            busy("<task-notification>x", "task-notification", kind="task-notification"),
            user(hooked(commands.FROM_CONSOLE + "go on\nnow"), origin=note),
            busy(hooked(commands.FROM_CONSOLE + "go on"), "task-notification", **note),
            user(hooked(NOT_AN_ERROR + agent), origin=note),
            user(hooked("go on"), origin=note),  # another hook, or a version of swint before this one
            user(hooked("From the agent X, through swint."), origin=note),  # not after the line that only swint writes
            busy(hooked("go on"), "task-notification", **note),
            user("This session is being continued ...", isCompactSummary=True),
            busy("no origin"),
            row(type="attachment", attachment=None),
            row(type="attachment", attachment={"type": "queued_command", "origin": "x"}),
            row(type="attachment", attachment={"type": "file"}),
            user("from the parent", isSidechain=True, agentId="a1"),
        ]
    )
    assert got == [
        ("operator", None, False, "typed"),
        ("operator", None, False, "typed while busy"),
        ("operator", None, False, "with a picture"),
        ("operator", None, False, "from an older version"),
        ("operator", None, True, "a skill"),
        ("Boss", "peer", False, "  Merge it."),
        ("Boss", "peer", False, "  Merge it."),
        ("session named Operator", "peer", False, "  Merge it."),
        ("another session", "peer", False, wrapped),
        ("Explore", "subagent", False, "found it"),
        ("claude-code", None, True, "<task-notification>x"),
        ("operator", "console", False, "go on\nnow"),
        ("operator", "console", False, "go on"),
        ("session named operator", "peer", False, agent),
        ("claude-code", None, True, hooked("go on")),
        ("claude-code", None, True, hooked("From the agent X, through swint.")),
        ("agent", None, False, "from the parent"),
    ]
    notes = [e for e in s.line(user("a summary", isCompactSummary=True))]
    assert [(e["kind"], e["payload"]["subtype"]) for e in notes] == [("annotation", "compact_summary")]


@pytest.mark.parametrize("row", ["user", "busy"])
@pytest.mark.parametrize(
    "queued",
    [
        [("message", None, "go on")],
        [("message", None, "first"), ("agent-message", "Bob", "hello")],
        [("agent-message", "Bob", "hello"), ("message", None, "then this")],
        [("agent-message", "Bob", "one"), ("agent-message", "Alice", "two")],
        [("agent-message", "Bob", "x " * 60_000), ("message", None, "after the parts")],
    ],
    ids=["operator", "operator, Bob", "Bob, operator", "Bob, Alice", "Bob in parts, operator"],
)
def test_each_hook_gives_one_sender(tmp_path, monkeypatch, row, queued):
    """What hook.py's `wait` gives Claude Code, one call after another, comes back from the transcript with each
    message's own sender, in the order they were sent: never two senders in one."""
    import time

    from swint import hook

    folder = tmp_path / "s1"
    (folder / "new").mkdir(parents=True)
    now = int(time.time() * 1000)
    for i, (op, name, text) in enumerate(queued):
        c = {"id": f"0{i}", "op": op, "issued": now + i, "expires": now + 60_000, "args": {"text": text}}
        (folder / "new" / f"0{i}.json").write_text(json.dumps({**c, **({"name": name} if name else {})}))
    monkeypatch.setattr(hook, "may_tell", lambda f, seen=None: ["message", "agent-message"])
    monkeypatch.setattr(hook, "pasted", lambda f, seen=None: [])
    monkeypatch.setattr(hook, "_note", lambda *a, **k: None)
    monkeypatch.setattr(hook.time, "sleep", lambda s: (_ for _ in ()).throw(StopIteration))
    hooked = lambda text: (
        "<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>\n<system-reminder>\nStop "
        f'hook blocking error from command "UserPromptSubmit": {text}\n</system-reminder>'
    )
    note = {"kind": "task-notification"}
    lines = []
    while list((folder / "new").glob("*.json")):
        text = hook.wait(str(folder))
        line = {"sessionId": "s1", "uuid": f"u{len(lines)}", "timestamp": "2026-12-22T10:00:00Z"}
        if row == "user":
            line |= {"type": "user", "origin": note, "message": {"role": "user", "content": hooked(text)}}
        else:
            line |= {
                "type": "attachment",
                "attachment": {
                    "type": "queued_command",
                    "commandMode": "task-notification",
                    "prompt": hooked(text),
                    "origin": note,
                },
            }
        lines.append(line)
    _, got = senders(lines)
    want, texts = [], []
    for op, name, text in queued:
        parts = commands.pieces({"op": op, "name": name, "args": {"text": text}})
        want += [(name if op == "agent-message" else "operator", "peer" if name else "console")] * len(parts)
        texts += [text] * len(parts)
    assert [(g[0], g[1]) for g in got] == want  # in order, one sender each
    for (_, _, _, said), text in zip(got, texts):
        assert text.split()[0] in said and all(t.split()[0] not in said for t in set(texts) - {text})


def test_the_main_agent_goes_by_the_name_of_its_session():
    s = Session()
    row = {
        "sessionId": "s1",
        "uuid": "u1",
        "timestamp": "2026-12-18T10:00:00Z",
        "type": "user",
        "message": {"content": "hi"},
    }
    names = lambda: [
        (a["id"], a["name"], a["harness"]) for a in s.body([{"agent_id": "main"}, {"agent_id": "agent-a1"}])["agents"]
    ]
    s.line(row)
    s.line({**row, "isSidechain": True, "agentId": "a1"})
    assert names() == [("main", "claude-code", "claude-code"), ("agent-a1", "subagent", "claude-code")]
    s.line({"type": "custom-title", "customTitle": "W" * 300, "sessionId": "s1"})
    assert names()[0] == ("main", "W" * 200, "claude-code") and names()[1][1] == "subagent"


@pytest.mark.parametrize("capture", ["redacted", "metadata", "full"])
def test_names_folders_and_branches_are_redacted_too(tmp_path, capture):
    """Claude Code makes a title out of what was asked, which may have held a key."""
    key, sid = "sk-ant-" + "x" * 30, "0123abcd-0000-4000-8000-000000000001"
    p = tmp_path / f"{sid}.jsonl"
    rows = [
        {"type": "ai-title", "aiTitle": f"Use {key}", "sessionId": sid},
        {
            "type": "user",
            "uuid": "u",
            "sessionId": sid,
            "timestamp": "2026-12-19T10:00:00Z",
            "cwd": f"/w/{key}",
            "gitBranch": key,
            "message": {"content": "hello"},
        },
    ]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    t = Sent()
    sync(p, t, capture=capture)
    (body,) = t.bodies
    assert (
        key not in json.dumps(body)
        and body["run"]["name"].startswith("Use [redacted:anthropic:")
        and body["agents"][0]["name"] == body["run"]["name"]
    )
