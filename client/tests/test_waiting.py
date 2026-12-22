"""The session waits for the person at its terminal: hook.py notes it, and the watch sends it (claude_code.Session)."""

import argparse
import io
import json
import sys
import time
from datetime import datetime, timezone

import pytest

from swint import claude_code, hook, stream

SID = "0123abcd-0000-4000-8000-000000000002"
SECRET = "sk-ant-api03-" + "a" * 40


@pytest.fixture
def folder(tmp_path):
    return tmp_path / SID


def read(folder, capture="redacted"):
    """Hold the lock a following watch holds, with its capture level in it (claude_code._reading)."""
    fcntl = pytest.importorskip("fcntl")  # where files can't be locked so, nothing notes a wait
    folder.mkdir(parents=True, exist_ok=True)
    f = open(folder / "reads.lock", "w")
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    f.write(json.dumps({"capture": capture}))
    f.flush()
    return f


def run_hook(monkeypatch, capsys, folder, d):
    monkeypatch.setattr(sys, "stdin", io.StringIO(d if isinstance(d, str) else json.dumps(d)))
    code = hook.main(["waits", str(folder.parent), SID])
    out = capsys.readouterr()
    assert code == 0 and out.out == "" and out.err == ""  # never answers, never complains


def asked(tool, given, **more):
    return {"session_id": SID, "hook_event_name": "PermissionRequest", "tool_name": tool, "tool_input": given, **more}


def test_hook_notes_only_while_a_watch_reads(monkeypatch, capsys, folder):
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "ls"}))
    assert not (folder / "waiting").exists()
    lock = read(folder)
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "ls"}))
    (note,) = (folder / "waiting").glob("*.json")
    assert note.stat().st_mode & 0o777 == 0o600 and json.loads(note.read_text())["tool"] == "Bash"
    lock.close()
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "ls"}))
    assert len(list((folder / "waiting").glob("*.json"))) == 1


@pytest.mark.parametrize(
    "d",
    [
        "{",
        "[]",
        json.dumps({"session_id": "other"}),
        json.dumps({"session_id": "../x"}),
        json.dumps({"session_id": SID, "tool_input": 1}),
    ],
)
def test_hook_is_silent_whatever_comes(monkeypatch, capsys, folder, d):
    lock = read(folder)
    run_hook(monkeypatch, capsys, folder, d)
    lock.close()


def test_hook_is_silent_when_it_cannot_write(monkeypatch, capsys, folder):
    lock = read(folder)
    (folder / "waiting").write_text("not a folder")
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "ls"}))
    lock.close()


def test_hook_keeps_few_notes_and_only_what_a_wait_is_about(monkeypatch, capsys, folder):
    """Of a large input, only the path: nothing else of it is written, also on this machine, and nothing is lost to a
    cut."""
    lock = read(folder)
    for _ in range(hook.WAITS + 5):
        run_hook(monkeypatch, capsys, folder, asked("Edit", {"file_path": "/srv/a.py", "new_string": "x" * 6000}))
    notes = [json.loads(n.read_text()) for n in (folder / "waiting").glob("*.json")]
    assert len(notes) == hook.WAITS and all(n["what"] == "/srv/a.py" for n in notes)
    assert all(set(n) == {"at", "event", "tool", "what", "type", "agent", "reader"} for n in notes)
    assert "xxxx" not in "".join(n.read_text() for n in (folder / "waiting").iterdir())
    lock.close()


@pytest.mark.parametrize(
    "capture, what",
    [("metadata", {"chars": 12}), ("redacted", "rm -rf build"), ("full", "rm -rf build")],
)
def test_the_hook_shapes_what_it_writes_by_the_watchs_capture(monkeypatch, capsys, folder, capture, what):
    lock = read(folder, capture)
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "rm -rf build", "description": "clean up"}))
    (n,) = [json.loads(f.read_text()) for f in (folder / "waiting").glob("*.json")]
    assert n["what"] == what and "clean up" not in json.dumps(n)
    lock.close()


def test_the_hook_redacts_before_it_writes(monkeypatch, capsys, folder):
    lock = read(folder)
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": f"curl -H 'k: {SECRET}' x"}))
    assert SECRET not in "".join(f.read_text() for f in (folder / "waiting").iterdir())
    lock.close()


def session(folder):
    s = claude_code.Session(host="h", waits=folder)
    s.line({"type": "user", "sessionId": SID, "timestamp": "2026-12-22T10:00:00Z", "message": {"content": "hi"}})
    return s


def note(monkeypatch, capsys, folder, d, capture="redacted"):
    lock = read(folder, capture)
    run_hook(monkeypatch, capsys, folder, d)
    lock.close()


def line(ts, sidechain=False):
    """A line of the main transcript, or with `sidechain` the id of the subagent whose line it is."""
    return {
        "type": "assistant",
        "sessionId": SID,
        "timestamp": ts,
        "isSidechain": bool(sidechain),
        **({"agentId": sidechain} if isinstance(sidechain, str) else {}),
        "message": {"content": [{"type": "text", "text": "ok"}]},
    }


def test_permission_waits_until_the_next_line(monkeypatch, capsys, folder):
    s = session(folder)
    monkeypatch.setattr(hook.time, "time", lambda: 1_797_933_600.0)  # 2026-12-22T10:00:00Z
    note(monkeypatch, capsys, folder, asked("Bash", {"command": f"curl -H 'x-api-key: {SECRET}' example.com"}))
    note(
        monkeypatch,
        capsys,
        folder,
        {"session_id": SID, "hook_event_name": "Notification", "notification_type": "permission_prompt"},
    )
    (e,) = s.polled()  # the notice adds nothing to the request before it
    p = e["payload"]
    assert e["kind"] == "annotation" and e["agent_id"] == "main" and p["subtype"] == "waiting"
    assert p["why"] == "permission" and p["tool"] == "Bash" and p["text"] == "Waiting for you: permission to run Bash"
    assert "curl" in p["what"] and SECRET not in json.dumps(e)
    assert len(list((folder / "waiting").iterdir())) == 2  # until what they gave is sent
    s.settled()
    assert not list((folder / "waiting").iterdir()) and s.polled() == []
    assert s.line(line("2026-12-22T09:59:59Z"))[0]["payload"].get("subtype") != "waiting_over"  # from before
    assert all(x["payload"].get("subtype") != "waiting_over" for x in s.line(line("2026-12-22T10:00:30Z", True)))
    over = s.line(line("2026-12-22T10:00:40Z"))
    assert over[0]["payload"] == {
        "subtype": "waiting_over",
        "why": "permission",
        "duration_ms": 40_000,
        "text": "No longer waiting for you",
    }
    assert over[0]["id"] != e["id"] and len(over) == 2
    assert all(x["payload"].get("subtype") != "waiting_over" for x in s.line(line("2026-12-22T10:00:50Z")))


@pytest.mark.parametrize(
    "d, why, text, what",
    [
        (
            asked("AskUserQuestion", {"questions": [{"question": "Tea or coffee?", "options": []}]}),
            "question",
            "an answer",
            "Tea or coffee?",
        ),
        (asked("ExitPlanMode", {"plan": "1. Do nothing."}), "plan", "approval of a plan", None),
        (
            asked("Edit", {"file_path": "/srv/app.py", "old_string": "a"}),
            "permission",
            "permission to run Edit",
            "/srv/app.py",
        ),
        (
            {"session_id": SID, "hook_event_name": "Notification", "notification_type": "idle_prompt"},
            "input",
            "the next prompt",
            None,
        ),
        (
            {"session_id": SID, "hook_event_name": "Notification", "notification_type": "elicitation_dialog"},
            "question",
            "an answer",
            None,
        ),
    ],
)
def test_what_it_waits_for(monkeypatch, capsys, folder, d, why, text, what):
    s = session(folder)
    note(monkeypatch, capsys, folder, d)
    (e,) = s.polled()
    assert e["payload"]["why"] == why and e["payload"]["text"] == "Waiting for you: " + text
    assert e["payload"].get("what") == what


def test_a_subagent_wait_ends_with_its_own_lines(monkeypatch, capsys, folder):
    s = session(folder)
    monkeypatch.setattr(hook.time, "time", lambda: 1_797_933_600.0)
    note(monkeypatch, capsys, folder, asked("Bash", {"command": "ls"}, agent_id="a1"))
    note(monkeypatch, capsys, folder, asked("Bash", {"command": "pwd"}, agent_id="a2"))
    one, two = s.polled()
    assert (one["agent_id"], two["agent_id"]) == ("agent-a1", "agent-a2")
    over = lambda evs: [e for e in evs if e["payload"].get("subtype") == "waiting_over"]
    assert over(s.line(line("2026-12-22T10:00:03Z"))) == []  # the main agent's line ends neither
    (ended,) = over(s.line(line("2026-12-22T10:00:05Z", "a2")))  # the sibling's ends its own wait only
    assert ended["agent_id"] == "agent-a2"
    assert over(s.line(line("2026-12-22T10:00:06Z", "a2"))) == []
    (ended,) = over(s.line(line("2026-12-22T10:00:07Z", "a1")))
    assert ended["agent_id"] == "agent-a1"


def test_metadata_capture_keeps_no_command(monkeypatch, capsys, folder):
    s = claude_code.Session(capture="metadata", host="h", waits=folder)
    s.line({"type": "user", "sessionId": SID, "timestamp": "2026-12-22T10:00:00Z", "message": {"content": "hi"}})
    note(monkeypatch, capsys, folder, asked("Bash", {"command": "rm -rf build"}), "metadata")
    (e,) = s.polled()
    assert "rm -rf" not in json.dumps(e) and e["payload"]["what"] == {"chars": 12} and e["payload"]["tool"] == "Bash"


def test_add_hooks_for_a_watch_that_only_reads(tmp_path):
    pytest.importorskip("fcntl")  # without it there are no such hooks (test_without_file_locks_nothing_notes_a_wait)
    f = tmp_path / "settings.json"
    claude_code.add_hooks(SID, set(), tmp_path / "control", f)
    d = json.loads(f.read_text())["hooks"]
    assert set(d) == {"PermissionRequest", "Notification"}
    (h,) = d["PermissionRequest"][0]["hooks"]
    assert h["args"][1:] == ["waits", str(tmp_path / "control"), SID] and h["timeout"] == 10
    assert "asyncRewake" not in h


def test_stream_asks_for_polled_events_while_following(tmp_path):
    p = tmp_path / f"{SID}.jsonl"
    p.write_text(json.dumps({"type": "user", "sessionId": SID, "timestamp": "2026-12-22T10:00:00Z"}) + "\n")
    asked_for, sent = [], []

    class S:
        run, edges = {"id": "r"}, []

        def line(self, d):
            return []

        def body(self, events):
            return {"run": self.run, "agents": [], "events": events}

        def polled(self):
            asked_for.append(1)
            if len(asked_for) > 2:
                raise KeyboardInterrupt
            return [{"id": "w", "payload": {"subtype": "waiting"}}]

    class T:
        def send(self, body):
            sent.append(body)
            return {"accepted": len(body["events"])}

    with pytest.raises(KeyboardInterrupt):
        stream.stream(p, S(), lambda known: [], T(), follow=True, poll=0, log=lambda *a: None)
    assert [e["id"] for b in sent for e in b["events"]] == ["w", "w"]
    stream.stream(p, S(), lambda known: [], T(), follow=False, log=lambda *a: None)
    assert len(asked_for) == 3  # not when only sending what is there


def following(monkeypatch, tmp_path):
    from swint import control

    monkeypatch.setattr(control, "FOLDER", tmp_path / "control")
    return tmp_path / "control" / SID


def test_one_reader_and_a_dry_run_leave_the_notes_alone(monkeypatch, capsys, tmp_path):
    """A watch follows the session and has a note waiting. A second watch of it, and a dry run, neither take the lock
    nor touch the note: the first still sends it."""
    pytest.importorskip("fcntl")
    folder = following(monkeypatch, tmp_path)
    with claude_code._reading(SID, "redacted") as mine:
        assert mine == folder
        s = session(folder)
        run_hook(
            monkeypatch,
            capsys,
            folder,
            {"session_id": SID, "hook_event_name": "Notification", "notification_type": "idle_prompt"},
        )
        (folder / "waiting" / "1-2.part").write_text("{")  # a hook writing at this moment
        with claude_code._reading(SID, "full") as other:
            assert other is None
        p = tmp_path / f"{SID}.jsonl"
        p.write_text(
            json.dumps(
                {"type": "user", "sessionId": SID, "timestamp": "2026-12-22T10:00:00Z", "message": {"content": "hi"}}
            )
            + "\n"
        )

        class Shown:
            failed = ()

            def send(self, body):
                return {"accepted": len(body["events"])}

        claude_code.sync(p, Shown(), follow=True, once=True, log=lambda *a: None)  # as `swint --dry-run`
        assert len(list((folder / "waiting").glob("*.json"))) == 1 and (folder / "waiting" / "1-2.part").exists()
        (e,) = s.polled()
        assert e["payload"]["why"] == "input"
        run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "ls"}))
    # the watch ended: what it didn't read is gone, and the hook writes no more
    assert not list((folder / "waiting").glob("*.json"))
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "ls"}))
    assert not list((folder / "waiting").glob("*.json"))


def test_without_file_locks_nothing_notes_a_wait(monkeypatch, tmp_path):
    """As on a system without fcntl: no hooks for it, no lock, and a dry run works."""
    monkeypatch.setitem(sys.modules, "fcntl", None)
    folder = following(monkeypatch, tmp_path)
    assert not hook.can_lock()
    f = tmp_path / "settings.json"
    claude_code.add_hooks(SID, set(), tmp_path / "control", f)
    assert not f.exists()
    with claude_code._reading(SID) as mine:
        assert mine is None and not folder.exists()
    p = tmp_path / f"{SID}.jsonl"
    p.write_text(
        json.dumps(
            {"type": "user", "sessionId": SID, "timestamp": "2026-12-22T10:00:00Z", "message": {"content": "hi"}}
        )
        + "\n"
    )

    class Shown:
        failed = ()

        def send(self, body):
            return {"accepted": len(body["events"])}

    assert claude_code.sync(p, Shown(), follow=True, once=True, log=lambda *a: None) >= 1


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def said(t, text="hi"):
    return json.dumps({"type": "user", "sessionId": SID, "timestamp": stamp(t), "message": {"content": text}}) + "\n"


class Dropping:
    """swint, reached through a transport that runs `script[i]` at its i-th call: it may raise ConnectionError (the
    connection dropped) or KeyboardInterrupt (the watch ends), or do something first."""

    def __init__(self, script):
        self.script, self.calls, self.got = script, 0, []
        self.failed = ()

    def send(self, body):
        self.calls += 1
        self.got.append(body)
        step = self.script.get(self.calls)
        if step:
            step(body)
        return {"accepted": len(body["events"])}


def subtypes(t):
    return [e["payload"].get("subtype") for b in t.got for e in b["events"] if e["kind"] == "annotation"]


def watching_with(monkeypatch, tmp_path, script, beat=0):
    from swint import watch

    pytest.importorskip("fcntl")
    folder = following(monkeypatch, tmp_path)
    monkeypatch.setattr(stream, "BEAT", beat)
    p = tmp_path / f"{SID}.jsonl"
    p.write_text(said(time.time() - 60))
    t = Dropping(script)
    a = argparse.Namespace(capture="redacted", role="agent", swarm=None, swarm_name=None)
    from swint.offsets import Offsets

    with pytest.raises(KeyboardInterrupt):
        watch.follow(claude_code, p, a, t, 0, Offsets(), set(), None)
    return folder, p, t


def drop(body):
    raise ConnectionError("swint can't be reached")


def end(body):
    raise KeyboardInterrupt


def test_a_drop_while_a_wait_is_sent_loses_nothing(monkeypatch, capsys, tmp_path):
    """The note is read and its batch doesn't arrive: it stays, and goes with the next try. The reply then ends it."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    paths = {}

    def asks(body):
        run_hook(monkeypatch, capsys, tmp_path / "control" / SID, asked("Bash", {"command": "ls"}))

    def replies(body):
        assert [e["payload"].get("subtype") for e in body["events"]] == ["waiting"]
        with open(paths["p"], "a") as f:
            f.write(said(time.time() + 5, "yes"))

    def drop_wait(body):
        assert [e["payload"].get("subtype") for e in body["events"]] == ["waiting"]
        drop(body)

    p = tmp_path / f"{SID}.jsonl"
    paths["p"] = p
    folder, p, t = watching_with(monkeypatch, tmp_path, {1: asks, 2: drop_wait, 3: replies, 4: end}, beat=10**9)
    assert subtypes(t) == ["waiting", "waiting", "waiting_over"]  # the second try sends it again, with the same id
    assert t.got[1]["events"][0]["id"] == t.got[2]["events"][0]["id"]
    assert not list((folder / "waiting").iterdir())


def test_a_drop_on_a_heartbeat_keeps_the_wait(monkeypatch, capsys, tmp_path):
    """The wait was accepted; a heartbeat fails, and the reply comes while the watch tries again: after the reconnect
    the reply ends the wait. Meanwhile another session's watch sets its hooks, and this one's stay."""
    from swint import control

    monkeypatch.setattr(time, "sleep", lambda s: None)
    settings = tmp_path / "settings.json"
    claude_code.add_hooks(SID, set(), tmp_path / "control", settings)
    p = tmp_path / f"{SID}.jsonl"

    def asks(body):
        run_hook(monkeypatch, capsys, tmp_path / "control" / SID, asked("Bash", {"command": "ls"}))

    def beat_drops(body):
        assert body["events"] == []
        with open(p, "a") as f:
            f.write(said(time.time() + 5, "yes"))
        other = "0123abcd-0000-4000-8000-0000000000ff"
        claude_code.add_hooks(other, set(), control.FOLDER, settings)  # another session's watch, meanwhile
        drop(body)

    folder, p, t = watching_with(monkeypatch, tmp_path, {1: asks, 4: beat_drops, 5: end})
    assert [len(b["events"]) for b in t.got] == [1, 0, 1, 0, 2]  # hi, beat, the wait, the beat that drops, reply + end
    assert subtypes(t) == ["waiting", "waiting_over"]
    hooks = json.loads(settings.read_text())["hooks"]["PermissionRequest"]
    assert any(SID in h["args"] for x in hooks for h in x["hooks"])


def test_a_note_read_after_the_reply_is_over_at_once(monkeypatch, capsys, folder):
    """The hook writes just after the watch looked, and the reply is read before it looks again: the wait is over."""
    lock = read(folder)
    s = session(folder)
    assert s.polled() == []
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "ls"}))
    s.line(line(stamp(time.time() + 5)))
    got = s.polled()
    assert [e["payload"]["subtype"] for e in got] == ["waiting", "waiting_over"]
    assert s.waiting == {} and got[1]["payload"]["duration_ms"] >= 0
    lock.close()


@pytest.mark.parametrize("then", ["stops", "another"])
def test_a_note_written_across_the_end_of_its_reader_is_not_left(monkeypatch, capsys, tmp_path, then):
    """The hook checks for a reader, the watch ends (or another begins), the hook finishes writing: the note goes."""
    import os

    pytest.importorskip("fcntl")
    folder = following(monkeypatch, tmp_path)
    first = claude_code._reading(SID, "full")
    assert first.__enter__() == folder
    later = []
    real = os.replace

    def slow(a, b):
        first.__exit__(None, None, None)
        if then == "another":
            later.append(claude_code._reading(SID, "metadata"))
            later[0].__enter__()
        real(a, b)

    monkeypatch.setattr(hook.os, "replace", slow)
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "rm -rf /tmp/x"}))
    monkeypatch.setattr(hook.os, "replace", real)
    assert not list((folder / "waiting").glob("*.json"))
    for x in later:
        x.__exit__(None, None, None)


@pytest.mark.parametrize("another", [False, True])
def test_a_drop_of_the_batch_that_ends_a_wait_keeps_its_end(monkeypatch, capsys, tmp_path, another):
    """The wait was accepted; the reply comes, and the batch with it and the wait's end doesn't arrive: the retry sends
    both again, the end with the same id. Also while another session's watch sets its hooks meanwhile."""
    from swint import control

    monkeypatch.setattr(time, "sleep", lambda s: None)
    settings = tmp_path / "settings.json"
    p = tmp_path / f"{SID}.jsonl"

    def asks(body):
        run_hook(monkeypatch, capsys, tmp_path / "control" / SID, asked("Bash", {"command": "ls"}))

    def replies(body):
        assert [e["payload"].get("subtype") for e in body["events"]] == ["waiting"]
        with open(p, "a") as f:
            f.write(said(time.time() + 5, "yes"))

    def drop_end(body):
        assert "waiting_over" in [e["payload"].get("subtype") for e in body["events"]]
        if another:
            claude_code.add_hooks("0123abcd-0000-4000-8000-0000000000ff", set(), control.FOLDER, settings)
        drop(body)

    folder, p, t = watching_with(monkeypatch, tmp_path, {1: asks, 2: replies, 3: drop_end, 4: end}, beat=10**9)
    assert subtypes(t) == ["waiting", "waiting_over", "waiting_over"]
    over = [e["id"] for b in t.got[2:] for e in b["events"] if e["payload"].get("subtype") == "waiting_over"]
    assert len(over) == 2 and over[0] == over[1] and len(t.got[3]["events"]) == 2  # the reply too


def test_a_note_for_a_reader_that_stopped_is_not_sent_by_the_next(monkeypatch, capsys, tmp_path):
    """A full-mode watch stops while the hook writes; another watch begins and looks before the hook checked again:
    it sends nothing of the note, and the note goes."""
    import os

    pytest.importorskip("fcntl")
    folder = following(monkeypatch, tmp_path)
    first = claude_code._reading(SID, "full")
    first.__enter__()
    real, sent = os.replace, {}

    def slow(a, b):
        first.__exit__(None, None, None)
        with claude_code.held(SID, "metadata") as h:  # the next watch, between the rename and the check
            real(a, b)
            s = session(folder)
            s.held = h
            s.waits, s.waiting = h.folder, h.waiting
            sent["events"] = s.polled()
            s.settled()
            sent["left"] = list((folder / "waiting").glob("*.json"))

    monkeypatch.setattr(hook.os, "replace", slow)
    run_hook(monkeypatch, capsys, folder, asked("Bash", {"command": "cat /home/someone/notes.txt"}))
    monkeypatch.setattr(hook.os, "replace", real)
    assert sent["events"] == [] and sent["left"] == []
    assert not list((folder / "waiting").glob("*.json"))
