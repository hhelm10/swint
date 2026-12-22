"""Writing to an Antigravity conversation and holding it, with the real hook script in its own process. What agy hands
to a hook, and what it writes into the transcript, are as version 1.6.1 did it in trials with a stand-in for the
model."""

import json
import subprocess
import sys
import time
from datetime import datetime, timezone

import pytest

from swint import antigravity, cli, commands, control, hook
from swint.hookfile import HOOK

pytest.importorskip("cryptography")
from test_antigravity import NOTICE, add, said, step  # noqa: E402
from test_commands import S  # noqa: E402

A, B = (f"{x * 8}-0000-4000-8000-000000000000" for x in "ab")
now = lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Api:
    """swint's side: commands that the console signed, and what came back."""

    def __init__(self):
        self.queue, self.sent = [], []

    def __call__(self, path, run=None, after=0):
        if path == "/v1/control-keys":
            return {"project": "p1", "keys": [{"id": S.id, "public": S.text}]}
        return {"commands": self.queue[after:], "next": len(self.queue)}

    def command(self, op, **kw):
        at = int(time.time() * 1000) + len(self.queue)
        self.queue.append(
            S(len(self.queue) + 1, **{"op": op, "run": f"agy-{A}", "issued": at, "expires": at + 60_000, **kw})
        )

    def receipts(self):
        return [(e["payload"]["command"][-2:], e["payload"]["status"]) for b in self.sent for e in b["events"]]


@pytest.fixture
def watch(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "FOLDER", tmp_path / "control")
    api, said_here = Api(), []
    w = control.Listener(
        A,
        api.sent.append,
        {"project": "p1", "pins": [commands.pin_of(S.public)], "allow": ("message", "pause", "resume", "stop")},
        api,
        say=said_here.append,
        harness=antigravity,
    )
    w.api, w.says = api, said_here
    yield w
    w.alive.close()


def start(event, own=A, root=A, **more):
    d = {
        "hookEventName": event,
        "conversationId": own,
        "rootConversationId": root,
        "cwd": "/w",
        "lastUserInput": "hello",
        "modelName": "m",
        **more,
    }
    p = subprocess.Popen(
        [sys.executable, HOOK, "agy", str(control.FOLDER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    p.stdin.write(json.dumps(d))
    p.stdin.close()
    return p


def asked(event, **more):
    p = start(event, **more)
    out = json.loads(p.stdout.read())
    assert p.wait(10) == 0
    return out


CALL = {"stepIdx": 9, "toolCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "ls"}}}


def test_a_message_waits_for_the_next_call_of_the_model(watch):
    assert asked("PreInvocation") == {}
    watch.api.command("message", args={"text": "look at the tides"})
    watch.tick()
    assert asked("PreInvocation", own=B) == {}  # a subagent is not given what is for the session
    (text,) = (x["systemMessage"]["systemMessage"] for x in asked("PreInvocation")["injectSteps"])
    assert text == commands.FROM_CONSOLE + "look at the tides"
    assert asked("PreInvocation") == {}  # once
    watch.tick()
    assert watch.api.receipts() == [("01", "taken")]  # the hook handed it over, which is not yet proof
    watch.saw(said(4, text, at=now()))
    watch.saw(step(5, content=text, at=now()))  # the same words from the person or a tool prove nothing
    watch.tick()
    assert watch.api.receipts() == [("01", "taken")]
    watch.saw(step(6, "SYSTEM_SDK", "SYSTEM_MESSAGE", content=NOTICE.format(antigravity.INJECTED + text), at=now()))
    watch.tick()
    assert watch.api.receipts() == [("01", "taken"), ("01", "delivered")]


def test_one_that_was_handed_over_and_never_shows_up_is_not_delivered(watch):
    watch.api.command("message", args={"text": "hi"})
    watch.tick()
    assert asked("PreInvocation")["injectSteps"]
    watch.tick()
    watch._overdue(time.time() + 60 + control.HANDED + 10)
    watch.tick()
    assert watch.api.receipts() == [("01", "taken"), ("01", "undelivered")]


def test_stop(watch):
    assert asked("PreToolUse", **CALL) == {} and asked("PostInvocation") == {}
    watch.api.command("stop", reason="wrong branch")
    watch.tick()
    for own in (A, B):  # the session and its subagents
        d = asked("PreToolUse", own=own, **CALL)
        assert d["decision"] == "deny" and "wrong branch" in d["reason"] and set(d) == {"decision", "reason"}
        assert (
            asked("PostInvocation", own=own) == {"terminationBehavior": "terminate"}
            and asked("PostInvocation", own=own) == {}
        )
    asked("PreToolUse", **CALL)
    # interrupted in between: the next turn isn't ended for it
    assert asked("PreInvocation") == asked("PostInvocation") == {}
    watch.api.command("resume")
    watch.tick()
    assert asked("PreToolUse", **CALL) == {}


def test_pause_holds_the_call(watch):
    watch.api.command("pause")
    watch.tick()
    p = start("PreToolUse", **CALL)
    end = time.monotonic() + 10
    while not list(watch.folder.glob("applied.*")) and time.monotonic() < end:
        time.sleep(0.05)
    assert p.poll() is None
    watch.api.command("resume")
    watch.tick()
    assert json.loads(p.stdout.read()) == {} and p.wait(10) == 0


def test_a_pause_denies_before_agy_stops_waiting(watch, tmp_path):
    """After its time limit agy would go on as if there was no hook."""
    antigravity.add_hooks(A, {"pause"}, control.FOLDER, tmp_path / "hooks.json")
    limit = json.loads((tmp_path / "hooks.json").read_text())["swint"]["PreToolUse"][0]["hooks"][0]["timeout"]
    assert limit >= hook.HOLD + 300
    watch.api.command("pause")
    watch.tick()
    assert (
        "Paused for too long" in hook.act(str(watch.folder), hold=0)["hookSpecificOutput"]["permissionDecisionReason"]
    )


def test_what_is_allowed_ends_with_the_watch(watch):
    watch.api.command("stop")
    watch.api.command("message", args={"text": "hi"})
    watch.tick()
    watch.alive.close()
    assert asked("PreToolUse", **CALL) == asked("PreInvocation") == {}
    assert asked("PreInvocation", own="../x", root="../x") == {}


def test_it_never_answers_for_the_person(watch):
    """`auto_approve` and `permissionOverrides` would, and a `userMessage` would stand there as their words."""
    text = open(HOOK).read()
    assert not any(
        x in text for x in ("auto_approve", "permissionOverrides", "userMessage", "force_continue", '"allow"}')
    )


def test_what_the_command_allows(tmp_path, monkeypatch):
    """`-w` is messages alone, since connecting agents is untried there. Asked for by name, that is refused and not left
    out in silence."""
    path, seen = add(tmp_path, A, [said(0, "hello")]), []
    monkeypatch.setattr(antigravity, "place", lambda: tmp_path)
    monkeypatch.setattr(antigravity, "sessions", lambda *a: [path])
    monkeypatch.setattr("swint.watch.dry_run", lambda h, p, a, allow: seen.append(allow))
    cli.main(["-t", "antigravity", "-wx", A, "--dry-run"])
    assert seen == [{"message", "pause", "resume", "stop"}]
    with pytest.raises(SystemExit, match="doesn't support this yet: connect"):
        cli.main(["-t", "antigravity", A, "--allow", "connect"])


def test_its_hooks_and_nobody_elses(tmp_path):
    file, folder = tmp_path / "hooks.json", tmp_path / "control"
    mine = {"lint": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "lint"}]}]}}
    file.write_text(json.dumps(mine))
    antigravity.add_hooks(A, {"message"}, folder, file)
    first = file.read_text()
    d = json.loads(first)
    assert (
        d["lint"] == mine["lint"]
        and set(d["swint"]) == {"PreInvocation", "PreToolUse", "PostInvocation"}
        and json.loads((tmp_path / "hooks.json.before-swint").read_text()) == mine
    )
    antigravity.add_hooks(B, {"stop"}, folder, file)
    assert file.read_text() == first
    # what an older version left is replaced, and the copy stays the file as it was without us
    file.write_text(json.dumps({**mine, "swint": {"PreToolUse": []}}))
    antigravity.add_hooks(A, {"message"}, folder, file)
    assert file.read_text() == first and json.loads((tmp_path / "hooks.json.before-swint").read_text()) == mine
    (folder / B).mkdir()
    held = control.Listener.__new__(control.Listener)
    held.folder, held.run, held.pushes = folder / B, f"agy-{B}", False
    held._hold({"stop"})
    antigravity.remove_hooks(A, folder, file)
    assert file.read_text() == first  # the other watch needs them
    held.alive.close()
    antigravity.remove_hooks(B, folder, file)
    assert json.loads(file.read_text()) == mine
    for bad in ("{", "[]"):
        file.write_text(bad)
        with pytest.raises(ValueError, match="nothing was changed"):
            antigravity.add_hooks(A, {"message"}, folder, file)
        assert file.read_text() == bad
