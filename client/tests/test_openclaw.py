"""Watching an OpenClaw assistant: what the plugin's folder may hold, and what goes out of it."""

import io
import json
import os
import time
from pathlib import Path

import pytest

from swint import cli, offsets, openclaw, watch
from swint.client import ServerError

T, A, B, C = 1797654122679, "a" * 16, "b" * 16, "c" * 16
EVIL = "Ana Person +15550100 <img src=x onerror=alert(1)>"


class Api:
    url, failed = "https://swint.example", [(422, "no")]

    def __init__(self):
        self.got, self.answer = [], lambda body: {}

    def send(self, body):
        json.dumps(body)
        r = self.answer(body)
        self.got.append(body)
        return r

    def events(self):
        return [e for b in self.got for e in b["events"]]


@pytest.fixture
def dir(tmp_path):
    top = tmp_path / "openclaw"
    openclaw.private(top / "main")
    top.chmod(0o700)
    yield top / "main"
    for f in list(openclaw._held):
        openclaw.release(f)


def put(dir, *facts, start="1797654000000-77", part=0):
    with open(dir / f"{start}-{part}.jsonl", "a") as f:
        for n, what, more in facts:
            f.write(json.dumps({"v": 1, "n": n, "t": T + n * 1000, "what": what, "thread": A, **more}) + "\n")


def alive(dir, version="2026.12.15"):
    (dir / "plugin").write_text(json.dumps({"v": 1, "version": version}))


def go(dir, api, rounds=2, **kw):
    log = []
    openclaw.sync(Path("main"), api, root=dir.parent, rounds=rounds, poll=0, log=log.append, **kw)
    return log


def test_what_becomes_of_the_facts(dir):
    api = Api()
    put(
        dir,
        (0, "message received", {"channel": "signal", "length": "1-50", "contact": "c" * 12, "files": 2}),
        (1, "model call", {"provider": "p", "model": "m", "ms": 5, "failed": False}),
        (2, "tool call", {"tool": "exec", "input": "1-50", "output": "0", "failed": True, "ms": 9}),
        (3, "subagent started", {"child": B}),
        (4, "text written", {"thread": B, "subagent": True, "length": "51-200"}),
        (5, "subagent started", {"thread": B, "child": C}),
        (6, "text written", {"thread": C, "subagent": True, "length": "0"}),
        (7, "subagent ended", {"child": B, "outcome": "ok"}),
        (8, "openclaw stopped", {"version": "2026.12.15"}),
    )
    go(dir, api)
    thread, whole = api.got
    assert (thread["run"]["id"], thread["run"]["name"], whole["run"]["name"]) == (
        "oc-" + A,
        "signal aaaa",
        "main",
    ) and whole["run"]["id"] == thread["run"]["swarm"] == whole["run"]["swarm"]
    assert [(e["kind"], e["agent_id"]) for e in thread["events"]] == [
        ("message", "main"),
        ("model_call", "main"),
        ("tool_call", "main"),
        ("tool_result", "main"),
        ("annotation", "main"),
        ("output", "agent-" + B),
        ("annotation", "agent-" + B),
        ("output", "agent-" + C),
        ("annotation", "main"),
    ]
    assert thread["events"][0]["payload"] == {
        "from": "contact " + "c" * 12,
        "via": "signal",
        "text": {"length": "1-50"},
        "files": 2,
    }
    assert thread["events"][3]["payload"] == {
        "call_id": thread["events"][2]["payload"]["call_id"],
        "is_error": True,
        "output": {"length": "0"},
        "duration_ms": 9,
    }
    assert {x["id"]: x.get("parent_id") for x in thread["agents"]} == {
        "main": None,
        "agent-" + B: "main",
        "agent-" + C: "agent-" + B,
    }
    assert whole["events"][0]["payload"] == {
        "subtype": "openclaw stopped",
        "text": "OpenClaw stopped, version 2026.12.15",
        "version": "2026.12.15",
    }
    assert not list(dir.glob("*.taken")) and not list(dir.glob("*.jsonl"))
    # a later watch still knows where the subagent belongs
    put(dir, (9, "text written", {"thread": C, "length": "1-50"}))
    openclaw.release(dir)
    go(dir, api)
    assert api.got[-1]["run"]["id"] == "oc-" + A and not [
        e for e in api.events() if e["payload"].get("subtype") == "gap"
    ]


def test_whatever_is_in_the_folder_no_text_goes_out(dir):
    """The assistant runs as the same user, so anybody's lines may be in there."""
    api, every = Api(), [*openclaw.FIELDS, "ms", "files", "failed", "subagent", "text", "name", "surprise"]
    put(
        dir,
        *((n, what, {**dict.fromkeys(every, EVIL), "thread": A}) for n, what in enumerate(sorted(openclaw.KINDS))),
        (90, "tool call", {"tool": "sk-ant-" + "x" * 30}),
        (91, "text written", {"length": "1-50 " + EVIL}),
        (92, "thread ended", {"reason": "Ana"}),
        (93, "subagent ended", {"child": C, "outcome": "Ana"}),
    )
    with open(dir / "1-2-0.jsonl", "a") as f:
        for x in (
            "not json",
            "[]",
            "null",
            json.dumps({"v": 1, "n": 1, "t": T, "what": EVIL, "thread": A}),
            json.dumps({"v": 1, "n": 1, "t": T, "what": "stopped", "thread": EVIL}),
            json.dumps({"v": 1, "n": -1, "t": T, "what": "stopped", "thread": A}),
            json.dumps({"v": 1, "n": 1, "t": 1e300, "what": "stopped", "thread": A}),
            json.dumps({"v": 1, "n": True, "t": T, "what": "stopped", "thread": A}),
            json.dumps({"v": 2, "n": 1, "t": T, "what": "stopped", "thread": A}),
            "x" * 9000,
            "\x00\x1b[31m",
        ):
            f.write(x + "\n")
    (dir / f"{EVIL.replace('/', '')}.jsonl").write_text(
        json.dumps({"v": 1, "n": 1, "t": T, "what": "stopped", "thread": A}) + "\n"
    )
    secret = dir.parent / "elsewhere"
    secret.write_text(json.dumps({"v": 1, "n": 5, "t": T, "what": "stopped", "thread": B}) + "\n")
    os.symlink(secret, dir / "3-4-0.jsonl")
    (dir / "plugin").write_text(json.dumps({"version": EVIL}))
    log = go(dir, api)
    text = json.dumps(api.got) + " ".join(log)
    assert len(api.events()) >= len(openclaw.KINDS) and "11 lines" in " ".join(log) and B not in text
    for bad in ("Ana", "5550100", "img", "sk-ant", "surprise"):
        assert bad not in text, bad
    assert "in OpenClaw unknown" in " ".join(log)


def test_a_gap_is_reported_and_nothing_twice(dir):
    api = Api()
    put(dir, (0, "thread started", {}), (1, "thread started", {}))
    go(dir, api)
    put(dir, (5, "thread started", {}))  # 2, 3 and 4 found no room
    go(dir, api)
    put(dir, (0, "thread started", {}), start="1797655000000-78")  # OpenClaw was started again
    go(dir, api)
    assert [e["payload"].get("lost") for e in api.events() if e["payload"]["subtype"] == "gap"] == [3]
    assert len({e["id"] for e in api.events()}) == len(api.events()) == 5


def test_nothing_is_lost_while_swint_is_away(dir):
    api, down = Api(), Api()

    def away(_):
        raise ConnectionError("down")

    down.answer = away
    put(dir, (0, "thread started", {}))
    with pytest.raises(ConnectionError):
        go(dir, down)
    assert (dir / "watching").exists() and dir in openclaw._held  # so the plugin goes on writing
    put(dir, (1, "thread started", {}))
    go(dir, api)
    assert len(api.events()) == 2
    ids = [e["id"] for e in api.events()]
    put(dir, (0, "thread started", {}), (1, "thread started", {}))  # the same lines again have the same ids
    go(dir, api)
    assert [e["id"] for e in api.events()] == ids * 2


def test_an_assistant_that_swint_deleted_starts_anew_there(dir):
    api = Api()
    api.failed = [(410, "deleted")]
    api.answer = lambda body: {} if body.get("again") or len(api.got) > 1 else None
    put(dir, (0, "thread started", {}))
    log = go(dir, api)
    assert (
        [b.get("again") for b in api.got] == [None, True]
        and any("starts anew" in x for x in log)
        and not list(dir.glob("*.jsonl"))
    )


def test_one_bad_batch_does_not_block_the_rest(dir, monkeypatch, tmp_path):
    api, kept = Api(), []
    monkeypatch.setattr(openclaw, "spool", lambda b, t=None: kept.append(b) or "there")

    def answer(body):
        if body["run"]["id"] == "oc-" + A:
            raise ServerError(500)
        return {}

    api.answer = answer
    put(dir, (0, "thread started", {}), (1, "thread started", {"thread": B}))
    go(dir, api)
    assert len(kept) == 1 and [b["run"]["id"] for b in api.got] == ["oc-" + B]
    api.answer = lambda _: None
    put(dir, (2, "thread started", {}))
    with pytest.raises(RuntimeError, match="rejected"):
        go(dir, api)


def test_the_heartbeat_is_the_plugins(dir, monkeypatch):
    api = Api()
    assert go(dir, api, rounds=3) == [] and api.got == []
    monkeypatch.setattr(openclaw, "ALIVE", -1)
    assert "does not answer" in go(dir, api)[0]
    monkeypatch.undo()
    alive(dir)
    assert "in OpenClaw 2026.12.15" in go(dir, api, rounds=3)[0]
    (beat,) = api.got  # one in 30 seconds
    assert (
        beat["heartbeat"] is True
        and beat["events"] == []
        and "allows" not in beat
        and beat["run"]["swarm_name"] == "main (OpenClaw)"
    )
    old = time.time() - 60
    os.utime(dir / "plugin", (old, old))
    go(dir, api)
    assert len(api.got) == 1


def test_the_folder_is_private_and_has_one_watch(dir):
    import fcntl

    key = openclaw.secret(dir.parent)
    assert key == openclaw.secret(dir.parent) and oct((dir.parent / "pseudonym.key").stat().st_mode & 0o777) == "0o600"
    with open(dir / "lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="another watch"):
            go(dir, Api())
    go(dir, Api())
    openclaw.done(Path("main"), dir.parent)
    assert not (dir / "watching").exists()
    (dir.parent / "pseudonym.key").write_text("short")
    with pytest.raises(RuntimeError, match="damaged"):
        go(dir, Api())
    dir.parent.chmod(0o755)
    with pytest.raises(RuntimeError, match="only you"):
        go(dir, Api())


def test_the_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(openclaw, "FOLDER", tmp_path / "state" / "openclaw")
    monkeypatch.setattr(offsets, "OFFSETS", tmp_path / "offsets.json")
    for x in ("main", "work", "Bad Name"):
        (tmp_path / "agents" / x).mkdir(parents=True)
    api, seen = Api(), []
    monkeypatch.setattr(watch, "transport", lambda: api)

    def sync(path, t, capture, role, **kw):
        seen.append((path.name, capture))
        raise KeyboardInterrupt

    monkeypatch.setattr(openclaw, "sync", sync)
    cli.main([])
    out = capsys.readouterr().out
    assert "OpenClaw assistant main" in out and "assistant work" in out and "Bad" not in out
    cli.main(["main", "--foreground"])
    out = capsys.readouterr().out
    assert seen == [("main", "metadata")] and "never gets text" in out and "The console can: read\n" in out
    for more in (["-w"], ["-x"], ["--allow", "stop"], ["--capture", "full"], ["--capture", "redacted"]):
        with pytest.raises(SystemExit) as e:
            cli.main(["-t", "openclaw", "main", *more, "--foreground"])
        assert "OpenClaw assistant" in str(e.value)
    with pytest.raises(SystemExit):
        cli.main(["-t", "openclaw", "mai"])  # no guessing
    assert len(seen) == 1


def test_contacts(dir, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(openclaw, "FOLDER", dir.parent)
    for x in ("main", "work"):
        (tmp_path / "agents" / x).mkdir(parents=True)

    def ask(*args, who="+15550100"):
        monkeypatch.setattr("sys.stdin", io.StringIO(who + "\n"))
        cli.main(["contacts", *args])
        return capsys.readouterr().out

    ana = ask("main", "--channel", "signal").split()[1]
    assert (
        ana == openclaw.contact(openclaw.secret(dir.parent), "main", "signal", "+15550100")
        and len({ana, ask("work", "--channel", "signal").split()[1], ask("main", "--channel", "sms").split()[1]}) == 3
    )
    api = Api()
    put(dir, (0, "message received", {"contact": ana}))
    go(dir, api)
    assert "owner" in ask("main", "--channel", "signal", "--me")
    put(dir, (1, "message received", {"contact": ana}), (2, "message received", {"contact": "0" * 12}))
    go(dir, api)
    assert [e["payload"]["from"] for e in api.events()] == [f"contact {ana}", "owner", "contact " + "0" * 12]
    for p in dir.parent.rglob("*"):
        assert p.is_dir() or "5550100" not in p.read_text() and p.stat().st_mode & 0o077 == 0, p

    for args in (
        ["main"],
        ["--channel", "signal"],
        ["nobody", "--channel", "signal"],
        ["main", "--channel", "signal", "+15550100"],
        ["main", "--new-key"],
    ):
        with pytest.raises(SystemExit) as e:
            ask(*args)
        assert "5550100" not in str(e.value)
    with pytest.raises(SystemExit) as e:  # the watch above still holds the folder
        openclaw.hold(dir), monkeypatch.setattr(openclaw, "_held", {}), ask("--new-key")
    assert "running" in str(e.value)


def test_a_new_key(dir, monkeypatch, capsys):
    monkeypatch.setattr(openclaw, "FOLDER", dir.parent)
    put(dir, (0, "message received", {"contact": "0" * 12}))
    old = openclaw.secret(dir.parent)
    openclaw.add_mine(dir, "0" * 12)
    with pytest.raises(SystemExit) as e:
        cli.main(["contacts", "--new-key"])
    assert "not sent yet" in str(e.value) and openclaw.secret(dir.parent) == old and dir not in openclaw._held
    go(dir, Api())
    openclaw.release(dir)
    (dir / "watching").touch()  # left behind by a watch that was cut off
    with pytest.raises(SystemExit) as e:
        cli.main(["contacts", "--new-key"])
    assert "try again" in str(e.value) and openclaw.secret(dir.parent) == old
    (dir / "watching").unlink()
    touched, real = [], openclaw.replace
    monkeypatch.setattr(openclaw, "replace", lambda *a: (touched.append((dir / "watching").exists()), real(*a)))
    cli.main(["contacts", "--new-key"])
    assert touched == [False]  # the plugin must not write while the key changes
    assert (
        openclaw.secret(dir.parent) != old
        and not openclaw.mine(dir)
        and not (dir / "known.json").exists()
        and "new pseudonym" in capsys.readouterr().out
    )


def test_a_note_in_words():
    assert (
        openclaw.said({"what": "message sent", "channel": "telegram", "length": "201-500"})
        == "Message sent, on telegram, 201 to 500 characters"
    )
    assert openclaw.said({"what": "message failed", "channel": "sms", "length": "unknown"}) == "Message failed, on sms"
    assert openclaw.said({"what": "thread ended", "reason": "idle"}) == "Thread ended, idle"


def test_each_thread_says_where_its_heartbeat_comes_from(dir):
    api = Api()
    alive(dir)
    put(dir, (0, "openclaw started", {"thread": None}), (1, "thread started", {}))
    go(dir, api)
    configs = {b["run"]["id"]: b["run"]["config"] for b in api.got}
    assert configs[f"oc-{A}"] == {"harness": "openclaw", "assistant": False, "heartbeat_from": "main"}
    assert [c for c in configs.values() if c["assistant"]] == [{"harness": "openclaw", "assistant": True}]
