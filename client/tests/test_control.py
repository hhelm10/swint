"""From a signed command to what Claude Code is told, with the real hook script in its own process."""

import json
import os
import subprocess
import sys
import time
import urllib.error
from datetime import datetime, timezone

import pytest

from swint import claude_code, commands, control, hookfile
from swint.hook import NOT_AN_ERROR
from swint.hookfile import HOOK

pytest.importorskip("cryptography")
from test_commands import S, Signer  # noqa: E402

SID = "0123abcd-0000-4000-8000-000000000001"


@pytest.fixture
def here(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "FOLDER", tmp_path / "control")
    monkeypatch.setattr(control, "SETUP", tmp_path / "control.json")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))  # never this machine's own settings
    yield tmp_path
    while LIVE:
        LIVE.pop().alive.close()


class Api:
    def __init__(self, signer=S):
        self.sent, self.queue, self.signer, self.n, self.down = [], [], signer, 0, None

    def __call__(self, path, run=None, after=0):
        if self.down:
            raise self.down
        if path == "/v1/control-keys":
            return {"project": "p1", "keys": [{"id": self.signer.id, "public": self.signer.text}]}
        assert run == f"cc-{SID}"
        return {"commands": self.queue[after:], "next": len(self.queue)}

    def command(self, op, signer=None, **kw):
        self.n += 1
        now = int(time.time() * 1000) + self.n
        self.queue.append(
            (signer or self.signer)(
                self.n, **{"op": op, "run": f"cc-{SID}", "issued": now, "expires": now + 60_000, **kw}
            )
        )

    def receipts(self):
        return [(e["payload"]["command"][-2:], e["payload"]["status"]) for b in self.sent for e in b["events"]]


LIVE = []


def listener(api, allow=("stop", "pause", "resume", "message")):
    """A new watch. One before it is gone as if it was killed: its lock goes, and it tidies nothing up."""
    while LIVE:
        LIVE.pop().alive.close()
    LIVE.append(
        control.Listener(
            SID,
            api.sent.append,
            {"project": "p1", "pins": [commands.pin_of(S.public)], "allow": allow},
            api,
            say=lambda m: None,
        )
    )
    return LIVE[-1]


def start(what, **kw):
    p = subprocess.Popen(
        [sys.executable, HOOK, what, str(control.FOLDER), SID],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p.stdin.write(json.dumps({"session_id": SID, **kw}))
    p.stdin.close()
    return p


def hook(what, **kw):
    p = start(what, **kw)
    out, err = p.stdout.read(), p.stderr.read()
    return p.wait(30), out, err


def test_stop_and_resume(here):
    api = Api()
    w = listener(api)
    assert hook("act") == (0, "", "")
    api.command("stop", reason="wrong branch")
    w.tick()
    for _ in range(2):  # every later call too
        code, out, _ = hook("act")
        d = json.loads(out)
        assert (
            code == 0
            and d["continue"] is False
            and d["hookSpecificOutput"]["permissionDecision"] == "deny"
            and "wrong branch" in d["stopReason"]
        )
        assert (
            "swint resume" in d["stopReason"]
            and "swint resume" not in d["hookSpecificOutput"]["permissionDecisionReason"]
        )
    w.tick()
    assert listener(api).box.seen["ids"] and hook("act")[1]  # still stopped after the watcher restarts
    api.command("resume")
    w.tick()
    assert hook("act") == (0, "", "")
    assert api.receipts() == [("01", "delivered"), ("01", "applied"), ("02", "delivered"), ("02", "applied")]
    assert control.resume_here(SID) is False


def test_pause_holds_the_call_until_resume(here):
    api = Api()
    w = listener(api)
    api.command("pause")
    w.tick()
    p = start("act")
    with pytest.raises(subprocess.TimeoutExpired):
        p.wait(1.5)
    assert control.resume_here(SID) is True
    assert p.wait(10) == 0 and p.stdout.read() == ""
    from swint import hook as h

    api.command("pause")
    w.tick()
    assert "Paused for too long" in h.act(str(control.FOLDER / SID), hold=0.05, poll=0.01)["stopReason"]


def test_message_wakes_one_waiter_even_after_a_stop(here):
    api = Api()
    w = listener(api)
    first = start("wait")
    lock = control.FOLDER / SID / "waiter.lock"
    for _ in range(200):
        if lock.exists():
            break
        time.sleep(0.02)
    time.sleep(0.2)
    assert hook("wait")[0] == 0  # a second prompt: the first waiter is enough
    api.command("stop")
    api.command("message", args={"text": "use the other branch\u2713"})
    w.tick()
    assert (
        first.wait(10) == 2
        # exactly as the operator wrote it, after the line that says who sent it
        and first.stdout.read() == commands.FROM_CONSOLE + "use the other branch\u2713"
        and first.stderr.read() == ""
    )
    assert json.loads(hook("act")[1])["continue"] is False  # a message does not lift a stop
    w.tick()
    # handed to Claude Code, which is not yet to the agent
    assert ("02", "taken") in api.receipts() and ("02", "applied") not in api.receipts()


def told(text, kind="user", at=0, **kw):
    """A line of the transcript as Claude Code writes it when a hook wakes an idle session, or when it tells a busy
    one."""
    whole = (
        "<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>\n<system-reminder>\nStop "
        f'hook blocking error from command "UserPromptSubmit": {text}\n</system-reminder>'
    )
    line = {
        "user": {
            "type": "user",
            "origin": {"kind": "task-notification"},
            "message": {"role": "user", "content": whole},
        },
        "busy": {
            "type": "attachment",
            "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": whole},
        },
        "queue": {"type": "queue-operation", "operation": "enqueue", "content": whole},
        "tool": {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": whole}]}},
        "typed": {"type": "user", "message": {"role": "user", "content": whole}},
        "said": {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": whole}]}},
    }[kind]
    return {
        **line,
        "timestamp": datetime.fromtimestamp(time.time() + at, timezone.utc).isoformat().replace("+00:00", "Z"),
        **kw,
    }


OP = commands.FROM_CONSOLE  # what comes before the operator's words


@pytest.mark.parametrize("kind", ["user", "busy"])
def test_a_message_counts_as_delivered_once_the_session_shows_it(here, kind):
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "go on"})
    api.command("message", args={"text": "go on with the second part\n"})
    w.tick()
    assert api.receipts() == [("01", "taken"), ("02", "taken")]
    gave(w)
    for other in ("queue", "tool", "typed", "said"):
        w.saw(told(OP + "go on", other))
    w.saw(told(OP + "go on", kind, isSidechain=True))  # a subagent was told, not the session
    w.saw(told(OP + "go on", kind, at=-60))  # the same words, a minute before this message
    w.tick()
    assert len(api.receipts()) == 2
    w.saw(told(OP + "go on with the second part", kind))  # the first is the start of the second, and has not come yet
    if kind == "busy":  # the watcher dies before it could say so, and reads the transcript again
        w = listener(api)
        gave(w)
        w.saw(told(OP + "go on with the second part", kind))
    w.saw(told(OP + "go on", kind))
    w.saw(told(OP + "go on", kind))
    w.tick()
    assert sorted(api.receipts()[2:]) == [("01", "delivered"), ("02", "delivered")]
    assert not list((control.FOLDER / SID / "sent").iterdir())


def test_the_same_message_twice_is_delivered_twice(here):
    api = Api()
    w = listener(api)
    for _ in range(3):
        api.command("message", args={"text": "go on"})
    w.tick()
    gave(w)
    w.saw(told(OP + "go on"))
    w.tick()
    assert api.receipts()[3:] == [("01", "delivered")]
    w.saw(told(f"{OP}go on\n\n{OP}go on"))  # an older hook that gave two at once: neither is taken for it
    w.tick()
    assert api.receipts()[4:] == []
    w.saw(told(OP + "go on"))  # one hook item, one message
    w.tick()
    w.saw(told(OP + "go on"))
    w.tick()
    assert api.receipts()[4:] == [("02", "delivered"), ("03", "delivered")]


def test_a_message_that_never_arrives_is_said_to_be_undelivered(here):
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "nobody is there"})
    api.command("message", args={"text": "handed over and lost"})
    w.tick()
    two = next(i for i in w.sent if i.endswith("02"))
    w.sent[two]["handed"] = True
    w._overdue(time.time() + 120)
    w.tick()
    assert api.receipts()[2:] == [("01", "undelivered")] and "in time" in api.sent[-1]["events"][0]["payload"]["reason"]
    w._overdue(time.time() + 2 * 3600)
    w.tick()
    w.tick()
    assert (
        api.receipts()[3:] == [("02", "undelivered")]
        and "never showed up" in api.sent[-1]["events"][0]["payload"]["reason"]
    )


def test_a_crash_right_after_accepting_a_message(here):
    api = Api()
    api.command("message", args={"text": "still counts"})
    w = listener(api)
    w.box.keys = {S.id: S.public}
    w.box.accept(api.queue[0])
    w = listener(api)
    w.tick()
    assert api.receipts() == [("01", "taken")]


def test_the_watcher_shows_every_line_of_the_session_to_the_listener(here):
    f, lines = here / f"{SID}.jsonl", [{**told(OP + "go on"), "sessionId": SID, "uuid": str(i)} for i in range(2)]
    f.write_text(json.dumps(lines[0]) + "\n")
    seen, offsets = [], {}
    send = type("T", (), {"send": lambda self, b: {}, "failed": []})()
    claude_code.sync(f, send, offsets=offsets, seen=seen.append)
    with f.open("a") as out:
        out.write(json.dumps(lines[1]) + "\n")
    claude_code.sync(f, send, offsets=offsets, seen=seen.append)
    # after a restart the earlier lines come again: a message may have arrived meanwhile
    assert [d["uuid"] for d in seen] == ["0", "0", "1"]


def test_the_waiter_ends_with_the_session(here):
    listener(Api())
    code = (
        f"import subprocess,sys;p=subprocess.Popen([sys.executable,{HOOK!r},'wait',{str(control.FOLDER)!r},{SID!r}],"
        "stdin=subprocess.PIPE,text=True);"
        f"p.stdin.write('{json.dumps({'session_id': SID})}');p.stdin.close();print(p.pid);import time;time.sleep(1)"
    )
    pid = int(subprocess.run([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, timeout=30).stdout)
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    raise AssertionError("still waiting")


def test_refused_commands_change_nothing(here):
    api = Api()
    w = listener(api, allow=("stop", "pause", "resume"))
    api.command("stop", signer=Signer(b"\x02" * 32))
    api.command("message", args={"text": "x"})
    api.command("stop", project="p2")
    w.tick()
    assert hook("act") == (0, "", "") and api.receipts() == [("02", "rejected"), ("03", "rejected")]
    api.signer = Signer(b"\x02" * 32)  # the API offers its own key: the pin does not match
    w2 = listener(api)
    api.command("stop")
    w2.tick()
    assert hook("act") == (0, "", "")


def test_a_crash_between_accepting_and_applying(here):
    api = Api()
    api.command("stop")
    w = listener(api)
    w.box.keys = {S.id: S.public}
    w.box.accept(api.queue[0])  # accepted, then the watcher died
    listener(api)
    assert json.loads(hook("act")[1])["continue"] is False


def test_outages(here):
    class Stop:
        def __init__(self, n):
            self.n = n

        def wait(self, _):
            self.n -= 1
            return self.n < 0

    api, said = Api(), []
    w = listener(api)
    w.say = said.append
    api.down = urllib.error.URLError("x")
    w.loop(Stop(5))
    assert said == ["Can't fetch commands (URLError). Still trying."]
    api.down = urllib.error.HTTPError("u", 403, "", {}, None)
    w.loop(Stop(5))
    assert len(said) == 2 and said[1].startswith("NOT taking commands")
    api.down = None
    api.command("stop")
    good, w.send = w.send, lambda b: (_ for _ in ()).throw(ConnectionError())
    w.loop(Stop(1))
    assert hook("act")[1] and not api.sent  # in force although the receipt could not be sent
    w.send = good
    w.loop(Stop(1))
    assert ("01", "delivered") in api.receipts()


def test_an_answer_of_another_shape_does_not_end_the_watch(here):
    """A list, or JSON nested deeper than Python reads, used to end the thread that takes commands, without a word,
    while the watch went on."""

    class Stop:
        def __init__(self, n):
            self.n = n

        def wait(self, _):
            self.n -= 1
            return self.n < 0

    class Odd(Api):
        def __call__(self, path, run=None, after=0):
            if self.odd:
                return self.odd()
            return super().__call__(path, run, after)

    api, said = Odd(), []
    w = listener(api)
    w.say = said.append
    for odd in (
        lambda: [],
        lambda: {"commands": 5},
        lambda: {"commands": [5], "next": 1},
        lambda: json.loads("[" * 100_000 + "]" * 100_000),
    ):
        api.odd = odd
        w.loop(Stop(2))
    assert said and all(s.startswith("Can't fetch commands (") and s.endswith("). Still trying.") for s in said)
    api.odd = None
    api.command("stop")
    w.loop(Stop(1))
    assert ("01", "delivered") in api.receipts()


def test_what_is_allowed_ends_with_the_watch(here):
    api = Api()
    w = listener(api)
    api.command("pause")
    w.tick()
    held, waiter = start("act"), start("wait")
    for _ in range(200):
        if (control.FOLDER / SID / "waits.hook").exists():
            break
        time.sleep(0.05)
    assert held.poll() is None and waiter.poll() is None
    with pytest.raises(ValueError, match="Another watch already"):
        control.Listener(SID, api.sent.append, {"project": "p1", "pins": [], "allow": ["message"]}, api)
    w.alive.close()  # killed: nothing was tidied up
    assert held.wait(10) == 0 and held.stdout.read() == "" and waiter.wait(10) == 0 and hook("act") == (0, "", "")
    listener(api, allow=("message",))
    assert hook("act") == (0, "", "")  # this one may not pause, so the old pause holds nobody
    assert control.in_force(SID) == "pause"


def test_hooks_are_for_one_session(here):
    api = Api()
    w = listener(api)
    api.command("stop")
    w.tick()
    other = subprocess.run(
        [sys.executable, HOOK, "act", str(control.FOLDER), SID],
        input=json.dumps({"session_id": SID.replace("0123", "9999")}),
        capture_output=True,
        text=True,
    )
    old = subprocess.run(
        [sys.executable, HOOK, "act", str(control.FOLDER)],
        input=json.dumps({"session_id": SID}),
        capture_output=True,
        text=True,
    )
    assert [(p.returncode, p.stdout, p.stderr) for p in (other, old)] == [(0, "", "")] * 2 and hook("act")[1]


def test_a_message_nobody_took_is_undelivered_when_the_watch_ends(here):
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "too late"})
    w.tick()
    api.command("stop")
    w.tick()
    assert hook("act")[1]  # took effect after the last round
    w.close()
    assert api.sent[-1] == {"run": {"id": f"cc-{SID}"}, "agents": [], "events": [], "allows": []}
    api.command("message", args={"text": "after the end"})
    w.tick()
    assert ("02", "applied") in api.receipts() and not any(r[0] == "03" for r in api.receipts())
    last = api.sent[-2]["events"][-1]["payload"]
    assert (last["status"], last["reason"]) == ("undelivered", "the watch ended first") and not list(
        (control.FOLDER / SID / "new").iterdir()
    )
    api.queue.pop()
    w = listener(api)
    w.tick()  # swint still lists the command; it is used up
    assert api.receipts().count(("01", "undelivered")) == 1 and commands.take(control.FOLDER / SID, ["message"]) == []


def gave(w):
    """As if a hook had given every message that waits, whole (for tests that write the transcript line themselves)."""
    for id, m in w.sent.items():
        m["handed"] = True


def given():
    """What the next waiter hands to Claude Code, as one text."""
    code, out, err = hook("wait")
    assert code == 2 and err == "" and commands._units(out) < 99_000
    return out.removeprefix(NOT_AN_ERROR)


def test_many_messages_come_in_order_and_none_is_cut(here):
    api = Api()
    w = listener(api)
    texts = [f"{i} " + "word " * 9000 for i in range(5)] + ["short"] * 120  # at once, and more than any limit there was
    for t in texts:
        api.command("message", args={"text": t})
    w.tick()
    assert [s for _, s in api.receipts()] == ["taken"] * 125
    got = []
    while len(got) < 125:
        text = given()
        w.saw(told(text))
        got += [x.strip().removeprefix(commands.FROM_CONSOLE) for x in text.split("\n\n")]
    w.tick()
    assert got == [t.strip() for t in texts] and [s for _, s in api.receipts()].count("delivered") == 125


def test_one_that_is_too_long_says_by_how_much(here):
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "\U0001f600" * 50_000})  # characters, however many bytes
    api.command("message", args={"text": "x" * 50_001})
    w.tick()
    assert (
        api.receipts() == [("01", "taken"), ("02", "rejected")]
        and api.sent[-1]["events"][1]["payload"]["reason"] == "50,001 characters, and a message has at most 50,000"
    )


@pytest.mark.parametrize(
    "text",
    ["\U0001f600" * 50_000, "x" + "\U0001f600\n" * 24_999 + "x", "\n" * 25_000 + "a\n" * 12_500],
    ids=["emoji", "short lines", "empty lines"],
)
def test_one_that_does_not_fit_comes_in_parts(here, text):
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "first"})
    api.command("message", args={"text": text})
    api.command("message", args={"text": "last"})
    w.tick()
    quoted = {"op": commands.FROM_AGENT, "name": "beta", "args": {"text": text}}
    parts = commands.pieces(quoted)
    assert (
        all(commands._units(x) <= commands.GIVEN for x in parts)
        and "(part 1 of 2)" in parts[0]
        and "(part 2 of 2). It is not from a person" in parts[1]
    )
    lines = [x for part in parts for x in part.split("\n")[1:]]
    assert "".join(x[2:] for x in lines) == text.replace("\n", "") and all(x.startswith(">") for x in lines)
    got, lines = [], []
    n = len(commands.pieces({"op": "message", "args": {"text": text}}, commands._units(commands.FROM_CONSOLE)))
    while "last" not in "".join(got):
        # one at a time: first, then each part of the second, then last
        assert len(got) > n or ("02", "delivered") not in api.receipts()
        got.append(given())
        assert commands._units(got[-1]) <= commands.GIVEN  # with the label before it
        w.tick()
        lines.append(told(got[-1]))
        w.saw(lines[-1])
        if len(got) == 1:  # the watch is killed between two parts, and reads the transcript again
            w = listener(api)
            w.saw(lines[0])
        w.tick()
    assert sorted(x for x in api.receipts() if x[1] != "taken") == [
        ("01", "delivered"),
        ("02", "delivered"),
        ("03", "delivered"),
    ]
    whole = "".join(got)
    assert (
        whole.count("\U0001f600") == text.count("\U0001f600")
        and whole.count("\na") == text.count("a\n")
        and whole.index("first") < whole.index("last")
    )


def test_one_of_which_only_a_part_was_taken(here):
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "\U0001f600" * 50_000})
    w.tick()
    w.saw(told(given()))
    w._overdue(time.time() + 120)
    w.tick()
    assert api.sent[-1]["events"][-1]["payload"] | {"command": ""} == {
        "command": "",
        "status": "undelivered",
        "reason": "the session got only a part of it",
    }
    assert not list((control.FOLDER / SID / "new").iterdir())


def test_says_when_no_hook_answers(here):
    w, said = listener(Api()), []
    w.say = said.append
    typed = {
        "type": "user",
        "promptSource": "typed",
        "timestamp": datetime.fromtimestamp(time.time() + 6, timezone.utc).isoformat(),
    }
    w.saw(typed)
    w.prompted -= 30
    w.tick(), w.tick()
    assert len(said) == 1 and "No hook answered" in said[0]


SETTINGS = {
    "model": "opus",
    "hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "x"}]}],
    },
}


def test_hooks_leave_other_settings_alone(here):
    f, other = here / "settings.json", SID.replace("0123", "9999")
    f.write_text(json.dumps(SETTINGS))
    f.chmod(0o600)
    for allow, events in (
        ([], set()),
        (["message"], {"UserPromptSubmit"}),
        (["pause"], {"PreToolUse"}),
        (["message", "stop"], {"UserPromptSubmit", "PreToolUse"}),
    ):
        events |= {"PermissionRequest", "Notification"}  # for every watch: they note that the session waits
        claude_code.add_hooks(SID, allow, control.FOLDER, f)  # each in place of the one before
        d = json.loads(f.read_text())
        ours = {e: [h for g in groups for h in g["hooks"] if hookfile.ours(h, SID)] for e, groups in d["hooks"].items()}
        assert {e for e, hs in ours.items() if hs} == events and all(len(hs) <= 1 for hs in ours.values())
        assert d["model"] == "opus" and d["hooks"]["PreToolUse"][0] == SETTINGS["hooks"]["PreToolUse"][0]
    assert (
        f.stat().st_mode & 0o777 == 0o600 and json.loads((here / "settings.json.before-swint").read_text()) == SETTINGS
    )
    claude_code.add_hooks(other, ["stop"], control.FOLDER, f)  # no watch runs beside the first, so its hooks go
    assert SID not in f.read_text() and other in f.read_text()
    listener(Api())
    claude_code.add_hooks(SID, ["stop"], control.FOLDER, f)
    claude_code.add_hooks(other, ["stop"], control.FOLDER, f)  # now one does
    assert SID in f.read_text() and other in f.read_text()
    claude_code.remove_hooks(other, control.FOLDER, f)
    assert SID in f.read_text() and other not in f.read_text()
    claude_code.remove_hooks(None, control.FOLDER, f)
    assert json.loads(f.read_text()) == SETTINGS
    assert {p.name for p in here.iterdir() if p.name.startswith((".", "settings"))} == {
        "settings.json",
        "settings.json.before-swint",
    }
    for bad in ("{", "[]", '{"hooks": {"Stop": "x"}}'):
        f.write_text(bad)
        with pytest.raises(ValueError, match="nothing was changed"):
            claude_code.add_hooks(SID, ["stop"], control.FOLDER, f)
        assert f.read_text() == bad


def test_settings_are_never_readable_by_others_on_the_way(here, monkeypatch):
    f, modes = here / "settings.json", []
    monkeypatch.setattr(hookfile.shutil, "copymode", lambda src, dst: modes.append(os.stat(dst).st_mode & 0o777))
    old = os.umask(0)
    try:
        f.write_text(json.dumps({**SETTINGS, "env": {"TOKEN": "x"}}))
        claude_code.add_hooks(SID, ["stop"], control.FOLDER, f)
        claude_code.add_hooks(SID, ["stop"], control.FOLDER, here / "new.json")
    finally:
        os.umask(old)
    assert modes == [0o600, 0o600] and (here / "new.json").stat().st_mode & 0o777 == 0o600


def test_which_key_to_trust(here):
    api, pin, asked = Api(), commands.pin_of(S.public), []

    def ask(answer):
        return lambda p: asked.append(p) or answer

    with pytest.raises(ValueError, match="No one is here"):
        control.trust(fetch=api)
    with pytest.raises(ValueError, match="Not confirmed"):
        control.trust(ask=ask(False), fetch=api)
    assert not control.SETUP.exists()
    assert control.trust(ask=ask(True), fetch=api) == {"project": "p1", "pins": [pin]} and asked == [pin, pin]
    assert control.SETUP.stat().st_mode & 0o777 == 0o600
    assert control.trust(ask=ask(False), fetch=api)["pins"] == [pin] and len(asked) == 2  # asked once only
    api.signer = Signer(b"\x02" * 32)  # the API offers another key
    with pytest.raises(ValueError, match="a different control key"):
        control.trust(ask=ask(True), fetch=api)
    with pytest.raises(ValueError, match="matches that pin"):
        control.trust([pin], fetch=api)
    assert len(asked) == 2
    assert control.trust([commands.pin_of(api.signer.public)], fetch=api)["pins"] != [pin]  # the person said so
    control.SETUP.write_text(json.dumps({"project": "p1", "pins": [pin], "allow": ["stop"]}))  # from `swint install`
    api.signer = S
    assert control.trust(fetch=api)["pins"] == [pin]


def test_in_tmux_the_watch_pastes_the_operators_messages_and_the_hook_gives_the_rest(here, monkeypatch):
    """The person's messages go into the prompt, as if typed there. One that waits too long for a free prompt goes to
    the hook after all, and those after it with it, in their order."""
    monkeypatch.setattr(claude_code, "pane", lambda session: "%9")
    pasted, answer = [], {"now": "sent"}
    monkeypatch.setattr(claude_code, "paste", lambda pane, text: pasted.append((pane, text)) or answer["now"])
    said = []
    api = Api()
    w = listener(api)
    w.say = said.append
    assert w.arrives == control.PASTED.format(title="Claude Code")
    lock = json.loads((control.FOLDER / SID / "watch.lock").read_text())
    assert lock["pushes"] == ["message"]
    api.command("message", args={"text": "go on\r\nwith  the\ttests"})
    w.tick()
    assert pasted == [("%9", "go on\r\nwith  the\ttests")] and not list((control.FOLDER / SID / "new").iterdir())
    # Claude Code notes it as the person's prompt, with its own ends of lines
    w.saw(
        told("x", "typed")
        | {"origin": {"kind": "human"}, "message": {"role": "user", "content": "go on\nwith the tests"}}
    )
    w.tick()
    assert ("01", "delivered") in api.receipts()

    answer["now"] = "waits"  # the person writes something there, and doesn't send it
    api.command("message", args={"text": "second"})
    api.command("message", args={"text": "third"})
    w.tick()
    w.tick()
    assert [t for _, t in pasted[1:]] == ["second", "second"]  # the third waits behind it
    for m in w.sent.values():
        m["at"] -= control.FREE + 1
    w.tick()
    assert any("goes through the hook" in s for s in said)
    hooked = [json.loads(f.read_text()) for f in (control.FOLDER / SID / "new").glob("*.json")]
    assert sorted(c["args"]["text"] for c in hooked) == ["second", "third"] and all(c["hook"] for c in hooked)
    found = commands.take(control.FOLDER / SID, ["message"], pasted=lock["pushes"], label=True)
    assert [c["given"] for c in found] == [commands.FROM_CONSOLE + "second", commands.FROM_CONSOLE + "third"]
    w.saw(told(commands.FROM_CONSOLE + "second"))
    w.saw(told(commands.FROM_CONSOLE + "third"))
    w.tick()
    assert ("02", "delivered") in api.receipts() and ("03", "delivered") in api.receipts()


def human(text, at=0):
    """A prompt that a person sent, as Claude Code notes it: also what the watch pasted in tmux."""
    return told("x", "typed", at) | {"origin": {"kind": "human"}, "message": {"role": "user", "content": text}}


def tmux(monkeypatch, *answers):
    """A session in tmux whose pastes come out as `answers` say, one after another, the last one from then on. An
    answer may be a function of the text, or an exception to raise."""
    monkeypatch.setattr(claude_code, "pane", lambda session: "%9")
    pasted, left = [], list(answers)

    def paste(pane, text):
        pasted.append(text)
        a = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(a, BaseException):
            raise a
        return a(text) if callable(a) else a

    monkeypatch.setattr(claude_code, "paste", paste)
    return pasted


def nothing_for_the_hook():
    lock = json.loads((control.FOLDER / SID / "watch.lock").read_text())
    return commands.take(control.FOLDER / SID, ["message"], pasted=lock["pushes"], label=True) == []


@pytest.mark.parametrize("outcome", ["unsent", "unsure"])
def test_a_paste_that_may_stand_in_the_prompt_is_never_given_again(here, monkeypatch, outcome):
    """It may be there, or have been sent: neither the hook nor another paste gives it, and the console hears what the
    person may do. If they send it themselves, it counts as delivered."""
    pasted = tmux(monkeypatch, outcome, "sent")
    said, api = [], Api()
    w = listener(api)
    w.say = said.append
    api.command("message", args={"text": "go on"})
    w.tick()
    w.tick()
    for m in w.sent.values():
        m["at"] -= control.FREE + 1  # however long it waits
    w.tick()
    assert pasted == ["go on"] and nothing_for_the_hook() and not list((control.FOLDER / SID / "new").iterdir())
    assert any("won't send it again" in x for x in said)
    reasons = [e["payload"]["reason"] for b in api.sent for e in b.get("events", []) if e["kind"] == "action_receipt"]
    assert any(r and control.UNSURE[outcome] in r and "send it there with Enter, or delete it" in r for r in reasons)
    w.saw(human("go on"))  # the person pressed Enter
    w.tick()
    assert ("01", "delivered") in api.receipts()


def test_a_draft_sent_with_the_paste_is_not_taken_for_it(here, monkeypatch):
    """The person had begun to write, and pressed Enter on their words with ours: that is not the message as it was
    sent, so it is not marked delivered, and nothing gives it again. In time it is undelivered, with the reason."""
    tmux(monkeypatch, "unsent")
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "go on"})
    w.tick()
    w.saw(human("my own words go on"))
    w.tick()
    assert ("01", "delivered") not in api.receipts() and nothing_for_the_hook()
    w._overdue(time.time() + 10 * control.DAY)
    w.tick()
    reasons = [e["payload"]["reason"] for b in api.sent for e in b.get("events", []) if e["kind"] == "action_receipt"]
    assert ("01", "undelivered") in api.receipts() and any(r and "may stand unsent" in r for r in reasons)


def test_tmux_that_takes_no_text_is_tried_again(here, monkeypatch):
    """Nothing was written: the same paste again in the next round."""
    pasted = tmux(monkeypatch, OSError("tmux did not take the message"), "sent")
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "go on"})
    w.tick()
    assert not any(m.get("trying") or m["handed"] for m in w.sent.values())
    w.tick()
    w.saw(human("go on"))
    w.tick()
    assert pasted == ["go on", "go on"] and ("01", "delivered") in api.receipts()


class Died(BaseException):
    """The watch is killed while tmux pastes."""


@pytest.mark.parametrize("ends", ["killed", "closed"])
def test_a_paste_begun_before_a_restart_is_never_made_again(here, monkeypatch, ends):
    pasted = tmux(monkeypatch, Died(), "sent")
    said, api = [], Api()
    w = listener(api)
    api.command("message", args={"text": "go on"})
    with pytest.raises(Died):
        w.tick()
    if ends == "killed":
        w.alive.close()  # the lock goes with the process
    else:
        w.close()
    assert ("01", "undelivered") not in api.receipts()
    w = listener(api)
    w.say = said.append
    w.tick()
    w.tick()
    assert pasted == ["go on"] and nothing_for_the_hook()
    reasons = [e["payload"]["reason"] for b in api.sent for e in b.get("events", []) if e["kind"] == "action_receipt"]
    assert any(r and "ended while it was being pasted" in r for r in reasons)
    w.saw(human("go on"))
    w.tick()
    assert ("01", "delivered") in api.receipts()


def test_only_a_paste_that_was_made_counts_and_each_line_once(here, monkeypatch):
    """Two messages alike: the line of the first paste is the first's alone. The second, not pasted yet as the prompt
    is busy, isn't delivered by what the person writes there, alike or not."""
    tmux(monkeypatch, "sent", "waits")
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "ok"})
    api.command("message", args={"text": "ok"})
    w.tick()
    w.saw(human("looks ok"))
    assert ("01", "delivered") not in api.receipts()
    w.saw(human("ok"))
    w.tick()
    w.saw(human("ok"))  # the person's own, while the second waits for a free prompt
    w.tick()
    assert ("01", "delivered") in api.receipts() and ("02", "delivered") not in api.receipts()


@pytest.mark.parametrize("outcome, delivered", [("sent", True), ("waits", False)])
def test_a_line_seen_while_tmux_pastes_waits_for_what_came_of_it(here, monkeypatch, outcome, delivered):
    """Claude Code may note the prompt before paste() returns. It counts only if the paste was made: with "waits" it
    was the person's own."""
    api, w = Api(), {}
    tmux(monkeypatch, lambda text: w["w"].saw(human(text)) or outcome)
    w["w"] = listener(api)
    api.command("message", args={"text": "go on"})
    w["w"].tick()
    assert (("01", "delivered") in api.receipts()) == delivered


def test_a_long_paste_is_found_in_its_wrapping(here, monkeypatch):
    tmux(monkeypatch, "sent")
    api = Api()
    w = listener(api)
    long = "Read this.\n\n" + "A long message from the console. " * 80
    api.command("message", args={"text": long})
    w.tick()
    w.saw(human(f'\n\n<pasted_content id="d324">\n{long}\n</pasted_content id="d324">\n'))
    w.tick()
    assert ("01", "delivered") in api.receipts()


def test_outside_tmux_the_watch_says_how_messages_arrive(here, monkeypatch):
    monkeypatch.setattr(claude_code, "pane", lambda session: None)
    w = listener(Api())
    assert "which tmux pane" in w.arrives and "/proc" in w.arrives
    assert json.loads((control.FOLDER / SID / "watch.lock").read_text())["pushes"] is False


@pytest.mark.parametrize("path", ["hook", "fallback"])
def test_what_a_person_types_never_counts_for_a_hooks_message(here, monkeypatch, path):
    """Two queued "ok", outside tmux or after the timed fallback: the person's own "looks ok", and even "ok", deliver
    neither. Only what the hook gave counts, one line for one message."""
    if path == "fallback":
        tmux(monkeypatch, "waits")
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "ok"})
    api.command("message", args={"text": "ok"})
    w.tick()
    if path == "fallback":
        for m in w.sent.values():
            m["at"] -= control.FREE + 1
        w.tick()
        assert all(not m.get("paste") for m in w.sent.values())
    for typed in ("looks ok", "ok"):
        w.saw(human(typed))
        w.tick()
    assert not any(s == "delivered" for _, s in api.receipts())
    w.saw(told(given()))  # the hook gives the first
    w.tick()
    assert ("01", "delivered") in api.receipts() and ("02", "delivered") not in api.receipts()
    w.saw(told(given()))
    w.tick()
    assert ("02", "delivered") in api.receipts()


@pytest.mark.parametrize("n", [44_969, 44_970, 44_975, 45_000, 45_100])
@pytest.mark.parametrize("path", ["hook", "fallback"])
def test_a_message_near_the_limit_is_delivered_in_the_parts_it_was_given_in(here, monkeypatch, path, n):
    """The parts the hook gives (with the operator's label) are the parts the watch waits for: once all came, it is
    delivered, and none was longer than GIVEN."""
    if path == "fallback":
        tmux(monkeypatch, "waits")
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "\U0001f600" * n})
    w.tick()
    if path == "fallback":
        for m in w.sent.values():
            m["at"] -= control.FREE + 1
        w.tick()
    got = []
    while ("01", "delivered") not in api.receipts():
        assert len(got) < 4
        got.append(given())
        assert commands._units(got[-1]) <= commands.GIVEN
        w.saw(told(got[-1]))
        w.tick()
    assert sum(g.count("\U0001f600") for g in got) == n


@pytest.mark.parametrize("outcome", ["sent", "unsure"])
def test_a_paste_interrupted_after_its_outcome_is_never_given_by_the_hook(here, monkeypatch, outcome):
    """The watch dies after it noted what came of the paste, before it tidied up, and comes back outside tmux, where
    the hook gives the operator's messages: that one is not among them."""
    tmux(monkeypatch, outcome)
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "go on"})
    folder = control.FOLDER / SID
    queued = {}
    real = control.Listener._paste

    def keep(self):
        queued.update({f.name: f.read_text() for f in (folder / "new").glob("*.json")})
        return real(self)

    monkeypatch.setattr(control.Listener, "_paste", keep)
    w.tick()
    ((name, command),) = queued.items()
    # as if the last step had not happened: the command is still where the paste put it, out of the hooks' sight
    (folder / "pasting" / name).write_text(command)
    w.alive.close()  # killed
    monkeypatch.setattr(claude_code, "pane", lambda session: None)
    w = listener(api)
    assert json.loads((folder / "watch.lock").read_text())["pushes"] is False  # the hook gives everything now
    w.tick()
    assert commands.take(folder, ["message"], label=True) == [] and not list((folder / "pasting").iterdir())
    assert ("01", "undelivered") not in api.receipts()
    w.saw(human("go on"))
    w.tick()
    assert ("01", "delivered") in api.receipts()


def test_while_tmux_pastes_no_hook_can_take_it(here, monkeypatch):
    api, seen = Api(), {}

    def look(text):
        seen["took"] = commands.take(control.FOLDER / SID, ["message"], label=True)  # as a hook outside tmux would
        return "waits"

    tmux(monkeypatch, look)
    w = listener(api)
    api.command("message", args={"text": "go on"})
    w.tick()
    assert seen["took"] == [] and len(list((control.FOLDER / SID / "new").glob("*.json"))) == 1  # back: no write


@pytest.mark.parametrize("kind", ["user", "busy"])
@pytest.mark.parametrize("path", ["hook", "fallback"])
@pytest.mark.parametrize("second", ["console", "you", "go"])
def test_what_one_hook_gave_delivers_that_one_only(here, monkeypatch, kind, path, second):
    """The operator's label and the words of another message are never taken for that one: after one hook call, the
    second stays queued, and is delivered when it comes."""
    if path == "fallback":
        tmux(monkeypatch, "waits")
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "go on"})
    api.command("message", args={"text": second})
    w.tick()
    if path == "fallback":
        for m in w.sent.values():
            m["at"] -= control.FREE + 1
        w.tick()
    first = given()
    assert first == OP + "go on"
    w.saw(told(first, kind))
    w.tick()
    assert ("01", "delivered") in api.receipts() and ("02", "delivered") not in api.receipts()
    assert len(list((control.FOLDER / SID / "new").glob("*.json"))) == 1  # still queued
    w.saw(told(given(), kind))
    w.tick()
    assert ("02", "delivered") in api.receipts()


def two_alike(api, second="ok"):
    w = listener(api)
    api.command("message", args={"text": "ok"})
    api.command("message", args={"text": second})
    w.tick()
    out = given()  # one hook call: the first
    assert out == OP + "ok"
    return w, told(out, uuid="11111111-2222-4333-8444-555555555555", sessionId=SID)


@pytest.mark.parametrize("second", ["ok", "other"])
@pytest.mark.parametrize("drop", [1, 2])
def test_a_line_read_again_after_a_reconnect_delivers_once(here, monkeypatch, second, drop):
    """swint can't be reached at the first batch, or a later one: the stream reads the transcript again from where it
    was sent, and the line that delivered the first "ok" doesn't deliver the second."""
    import argparse

    from swint import stream, watch
    from swint.offsets import Offsets

    api = Api()
    w, line = two_alike(api, second)
    p = here / f"{SID}.jsonl"
    p.write_text(json.dumps(line) + "\n")
    calls, state = [], {}

    class T:
        failed = ()

        def send(self, body):
            calls.append(len(body["events"]))
            if len(calls) == drop:
                w.tick()
                state["before"] = [r for r in api.receipts() if r[1] == "delivered"]
                raise ConnectionError("swint can't be reached")
            if len(calls) > drop + 2:
                raise KeyboardInterrupt
            return {"accepted": len(body["events"])}

    monkeypatch.setattr(stream, "BEAT", 0)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    a = argparse.Namespace(capture="redacted", role="agent", swarm=None, swarm_name=None)
    with pytest.raises(KeyboardInterrupt):
        watch.follow(claude_code, p, a, T(), 0, Offsets(), {"message"}, w)
    w.tick()
    assert state["before"] == [("01", "delivered")]
    assert [r for r in api.receipts() if r[1] == "delivered"] == [("01", "delivered")]
    assert len(list((control.FOLDER / SID / "new").glob("*.json"))) == 1  # the second still waits
    w.saw(told(given(), uuid="66666666-2222-4333-8444-555555555555"))  # its own hook call, its own line
    w.tick()
    assert ("02", "delivered") in api.receipts()


def test_a_line_read_again_after_a_restart_delivers_once(here):
    api = Api()
    w, line = two_alike(api)
    w.saw(line)
    w.tick()
    assert [r for r in api.receipts() if r[1] == "delivered"] == [("01", "delivered")]
    w = listener(api)  # killed and started again: it reads the transcript from where it was sent, or from the start
    w.saw(line)
    w.tick()
    assert [r for r in api.receipts() if r[1] == "delivered"] == [("01", "delivered")]
    assert len(list((control.FOLDER / SID / "new").glob("*.json"))) == 1


def test_two_lines_deliver_two_alike(here):
    api = Api()
    w, line = two_alike(api)
    w.saw(line)
    w.saw(told(given(), uuid="77777777-2222-4333-8444-555555555555"))
    w.tick()
    assert sorted(r for r in api.receipts() if r[1] == "delivered") == [("01", "delivered"), ("02", "delivered")]


def test_a_line_delivers_no_part_that_no_hook_gave(here):
    """Two alike, and the hook gave only the first: the same words, in a line of their own, deliver nothing more."""
    api = Api()
    w, line = two_alike(api)
    w.saw(line)
    w.saw(told(OP + "ok", uuid="88888888-2222-4333-8444-555555555555"))
    w.tick()
    assert [r for r in api.receipts() if r[1] == "delivered"] == [("01", "delivered")]


def statuses(api, n="01"):
    return [s for c, s in api.receipts() if c == n]


def ids_of(api, status, n="01"):
    return [
        e["id"]
        for b in api.sent
        for e in b["events"]
        if e["payload"].get("command", "")[-2:] == n and e["payload"]["status"] == status
    ]


@pytest.mark.parametrize("lost", ["before", "after"])
def test_a_receipt_survives_a_crash_and_stays_final(here, lost):
    """A hook gave "ok", the line shows it, and swint never got the receipt (`before`), or got it and the answer was
    lost (`after`). The watch is killed and reads the line again: the same receipt goes, and never an undelivered."""
    api = Api()
    w, line = two_alike(api, "other")
    w.tick()
    w.saw(line)

    def down(body):
        if lost == "after":
            api.sent.append(body)
        raise ConnectionError("swint can't be reached")

    w.send = down
    with pytest.raises(ConnectionError):
        w.tick()
    w = listener(api)  # killed and started again
    w.saw(line)
    w.tick()
    assert ("02", "delivered") not in api.receipts() and len(list((control.FOLDER / SID / "new").glob("*.json"))) == 1
    w.saw(told(given(), uuid="99999999-2222-4333-8444-555555555555"))
    w.tick()
    w._overdue(time.time() + 3600)
    w.tick()
    assert "undelivered" not in statuses(api) and "delivered" in statuses(api)
    assert len(set(ids_of(api, "delivered"))) == 1  # the same receipt, however often it went
    assert statuses(api, "02") == ["taken", "delivered"]


def test_two_alike_across_a_crash_keep_their_own_lines(here):
    api = Api()
    w, line = two_alike(api)
    w.saw(line)
    w.send = lambda body: (_ for _ in ()).throw(ConnectionError("down"))
    with pytest.raises(ConnectionError):
        w.tick()
    w = listener(api)
    second = told(given(), uuid="aaaaaaaa-2222-4333-8444-555555555555")
    w.saw(line)  # read again: it delivered the first, and nothing else
    w.saw(second)
    w.tick()
    w._overdue(time.time() + 3600)
    w.tick()
    assert sorted(set(api.receipts()) - {("01", "taken"), ("02", "taken")}) == [
        ("01", "delivered"),
        ("02", "delivered"),
    ]


def test_the_parts_of_one_across_a_crash(here):
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "\U0001f600" * 50_000})
    w.tick()
    first = told(given(), uuid="bbbbbbbb-2222-4333-8444-555555555555")
    w.saw(first)
    w = listener(api)  # killed after the first part showed
    w.saw(first)
    w.saw(told(given(), uuid="cccccccc-2222-4333-8444-555555555555"))
    w.tick()
    w._overdue(time.time() + 3600)
    w.tick()
    assert statuses(api) == ["taken", "delivered"]


def test_a_line_before_the_hooks_mark_is_read_says_delivered_and_nothing_else(here):
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "ok"})
    w.tick()
    w.saw(told(given(), uuid="dddddddd-2222-4333-8444-555555555555"))  # before report() read applied.<id>
    w.tick()
    w.tick()
    assert statuses(api) == ["taken", "delivered"]


def test_old_claims_go_from_the_disk(here, monkeypatch):
    api = Api()
    w = listener(api)
    folder = control.FOLDER / SID
    old = "eeeeeeee-2222-4333-8444-555555555555"
    (folder / "claimed.json").write_text(json.dumps({old: {"at": time.time() - 3 * 86400, "id": "x"}}))
    w = listener(api)  # a restart rewrites the file without it
    assert old not in json.loads((folder / "claimed.json").read_text())
    (folder / "claimed.json").write_text(json.dumps({old: {"at": time.time(), "id": "x"}}))
    w = listener(api)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3 * 86400)
    api.command("message", args={"text": "ok"})
    w.tick()
    w.saw(told(given(), uuid="ffffffff-2222-4333-8444-555555555555", at=3 * 86400))
    w.tick()
    on_disk = json.loads((folder / "claimed.json").read_text())
    assert old not in on_disk and "ffffffff-2222-4333-8444-555555555555" in on_disk


@pytest.mark.parametrize("outcome", ["sent", "unsure", "waits"])
def test_a_line_seen_while_tmux_pastes_and_a_crash_before_the_receipt(here, monkeypatch, outcome):
    """Claude Code notes the prompt before paste() returns; the watch writes what came of the paste and is killed
    before the receipt. Started again, it reads the line again: delivered for a paste that wrote, never undelivered;
    with "waits" the line was the person's own and delivers nothing."""
    api, w = Api(), {}
    line = human("go on") | {"uuid": "abababab-2222-4333-8444-555555555555"}
    tmux(monkeypatch, lambda text: w["w"].saw(line) or outcome)
    w["w"] = listener(api)
    real = control.Listener._done

    def killed(self, id, status, reason=None):
        raise Died

    monkeypatch.setattr(control.Listener, "_done", killed)
    api.command("message", args={"text": "go on"})
    if outcome == "waits":
        w["w"].tick()
    else:
        with pytest.raises(Died):
            w["w"].tick()
    monkeypatch.setattr(control.Listener, "_done", real)
    monkeypatch.setattr(claude_code, "pane", lambda session: None)
    w["w"] = listener(api)
    w["w"].saw(line)
    w["w"].tick()
    w["w"]._overdue(time.time() + 3600)
    w["w"].tick()
    got = [s for c, s in api.receipts() if c == "01"]
    if outcome == "waits":
        assert "delivered" not in got
    else:
        assert "delivered" in got and "undelivered" not in got


@pytest.mark.parametrize("then", ["sent", "unsure"])
@pytest.mark.parametrize("again", ["reconnect", "restart"])
def test_a_persons_line_during_a_paste_that_wrote_nothing_never_counts(here, monkeypatch, then, again):
    """The person sends "go on" while tmux pastes it, and the paste wrote nothing (waits); the next paste goes. The
    person's line, read again, doesn't deliver the message: only the paste's own line does."""
    api, w = Api(), {}
    own = human("go on") | {"uuid": "cdcdcdcd-2222-4333-8444-555555555555"}
    tmux(monkeypatch, lambda text: w["w"].saw(own) or "waits", then)
    w["w"] = listener(api)
    api.command("message", args={"text": "go on"})
    w["w"].tick()
    w["w"].tick()  # the paste again: it wrote
    if again == "restart":
        w["w"] = listener(api)
    w["w"].saw(own)  # read again from the saved offsets
    w["w"].tick()
    assert ("01", "delivered") not in api.receipts()
    w["w"].saw(human("go on", at=1) | {"uuid": "efefefef-2222-4333-8444-555555555555"})
    w["w"].tick()
    assert ("01", "delivered") in api.receipts() and ("01", "undelivered") not in api.receipts()


def test_a_message_back_in_the_queue_goes_by_the_hook_after_a_restart_outside_tmux(here, monkeypatch):
    tmux(monkeypatch, "waits")
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "go on"})
    w.tick()
    assert len(list((control.FOLDER / SID / "new").glob("*.json"))) == 1  # nothing was written: it waits again
    monkeypatch.setattr(claude_code, "pane", lambda session: None)
    w = listener(api)
    w.tick()
    w.saw(told(given(), uuid="12121212-2222-4333-8444-555555555555"))
    w.tick()
    w._overdue(time.time() + 3600)
    w.tick()
    assert [s for c, s in api.receipts() if c == "01"] == ["taken", "delivered"]


def test_an_unsure_paste_is_not_given_by_the_hook_after_a_restart_outside_tmux(here, monkeypatch):
    tmux(monkeypatch, "unsure")
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "go on"})
    w.tick()
    monkeypatch.setattr(claude_code, "pane", lambda session: None)
    w = listener(api)
    w.tick()
    assert commands.take(control.FOLDER / SID, ["message"], label=True) == []


@pytest.mark.parametrize("then", ["sent", "unsure"])
def test_a_persons_line_replayed_by_the_stream_after_a_paste_that_wrote_nothing(here, monkeypatch, then):
    """As above, with the transcript read again by watch.follow from the start (no offsets saved yet), unchanged: no
    delivered receipt until a line with a fresh uuid comes."""
    import argparse

    from swint import stream, watch
    from swint.offsets import Offsets

    api, w = Api(), {}
    p = here / f"{SID}.jsonl"
    own = human("go on") | {"uuid": "cdcdcdcd-2222-4333-8444-555555555555", "sessionId": SID}

    def meanwhile(text):
        p.write_text(json.dumps(own) + "\n")
        w["w"].saw(own)
        return "waits"

    tmux(monkeypatch, meanwhile, then)
    w["w"] = listener(api)
    api.command("message", args={"text": "go on"})
    w["w"].tick()
    w["w"].tick()  # the retry wrote, with no new line
    calls = []

    class T:
        failed = ()

        def send(self, body):
            calls.append(body)
            if len(calls) > 2:
                raise KeyboardInterrupt
            return {"accepted": len(body["events"])}

    monkeypatch.setattr(stream, "BEAT", 0)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    a = argparse.Namespace(capture="redacted", role="agent", swarm=None, swarm_name=None)
    with pytest.raises(KeyboardInterrupt):
        watch.follow(claude_code, p, a, T(), 0, Offsets(), {"message"}, w["w"])
    w["w"].tick()
    assert ("01", "delivered") not in api.receipts()
    w["w"].saw(human("go on", at=1) | {"uuid": "efefefef-2222-4333-8444-555555555555"})
    w["w"].tick()
    w["w"]._overdue(time.time() + 3600)
    w["w"].tick()
    got = [s for c, s in api.receipts() if c == "01"]
    assert got.count("delivered") == 1 and "undelivered" not in got


@pytest.mark.parametrize("first_seen", ["before", "after"])
def test_the_rest_of_a_message_the_hook_began_goes_by_the_hook_after_a_restart_in_tmux(here, monkeypatch, first_seen):
    """Outside tmux the hook gives the first part of a long message; the watch starts again in tmux. Nothing goes into
    the prompt: the hook gives the rest, once, and the message is delivered once."""
    monkeypatch.setattr(claude_code, "pane", lambda session: None)
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "\U0001f600" * 50_000})
    w.tick()
    first = given()
    one = told(first, uuid="13131313-2222-4333-8444-555555555555")
    if first_seen == "before":
        w.saw(one)
    pasted = tmux(monkeypatch, "sent")
    w = listener(api)
    w.tick()
    w.tick()
    if first_seen == "after":
        w.saw(one)
    assert pasted == []  # nothing went into the prompt
    second = given()
    assert first.count("\U0001f600") + second.count("\U0001f600") == 50_000 and second.count("\U0001f600") < 25_000
    w.saw(told(second, uuid="14141414-2222-4333-8444-555555555555"))
    w.tick()
    w._overdue(time.time() + 3600)
    w.tick()
    got = [s for c, s in api.receipts() if c == "01"]
    assert got.count("delivered") == 1 and "undelivered" not in got and pasted == []


def legacy(text, part, seen=0, hook=False):
    """The folder as 0.1.0.dev3 leaves it with `text` queued: split by its pieces(), which left no room for the label,
    `part` of them given by its hook, `seen` of those in the transcript; with `hook`, after its tmux fallback. Returns
    what its hook gave. (test_upgrade_queue.py runs that version itself.)"""
    folder = control.FOLDER / SID
    (f,) = (folder / "new").glob("*.json")
    c = json.loads(f.read_text())
    for k in ("hook", "split"):
        c.pop(k, None)
    old = commands.pieces(c)  # its boundaries
    f.write_text(json.dumps({**c, **({"part": part} if part else {}), **({"hook": True} if hook else {})}))
    for g in folder.glob("gave.*"):
        g.unlink()
    (folder / "claimed.json").unlink(missing_ok=True)
    (s,) = (folder / "sent").glob("*.json")
    m = json.loads(s.read_text())
    for k in ("parts", "lines", "receipt", "final", "wrote", "split"):
        m.pop(k, None)
    m["left"] = [p.strip() for p in old][seen:]
    if seen:
        m["begun"] = True
    s.write_text(json.dumps(m))
    return [OP + p for p in old[:part]]


def queued_outside_tmux(monkeypatch, text):
    monkeypatch.setattr(claude_code, "pane", lambda session: None)
    api = Api()
    w = listener(api)
    api.command("message", args={"text": text})
    w.tick()
    LIVE.pop().alive.close()  # killed: then upgraded
    return api


TEXTS = ["\U0001f600" * 50_000, "\U0001f600" * 44_480 + "\n" + "\U0001f603" * 5_519]


@pytest.mark.parametrize("text", TEXTS, ids=["even", "uneven"])
@pytest.mark.parametrize("first_seen", ["before", "after"])
@pytest.mark.parametrize("restart", ["tmux", "no tmux"])
@pytest.mark.parametrize("fallback", [False, True], ids=["hook", "fallback"])
def test_a_message_half_given_by_an_older_version_is_finished_as_it_split_it(
    here, monkeypatch, text, first_seen, restart, fallback
):
    """0.1.0.dev3's hook gave the start, split as it split it; then swint is upgraded. The rest goes by the hook as
    that version split it: no character twice or missing, nothing pasted, delivered once."""
    api = queued_outside_tmux(monkeypatch, text)
    (first,) = legacy(text, 1, seen=1 if first_seen == "before" else 0, hook=fallback)
    pasted = tmux(monkeypatch, "sent") if restart == "tmux" else []
    w = listener(api)
    w.tick()
    w.tick()
    if first_seen == "after":
        w.saw(told(first, uuid="17171717-2222-4333-8444-555555555555"))
    assert pasted == []
    rest = []
    while list((control.FOLDER / SID / "new").glob("*.json")):
        assert len(rest) < 3
        rest.append(given())
        w.saw(told(rest[-1], uuid=f"1717171{len(rest)}-2222-4333-8444-555555555555"))
        w.tick()
    assert first.removeprefix(OP) + "".join(g.removeprefix(OP) for g in rest) == text and pasted == []
    w._overdue(time.time() + 2 * control.HANDED)
    w.tick()
    assert statuses(api) == ["taken", "delivered"]


def test_a_message_half_given_that_disagrees_with_its_note_is_undelivered(here, monkeypatch):
    """What 0.1.0.dev3 noted doesn't fit its own split: the rest is not given, and the receipt says to look first."""
    text = "\U0001f600" * 50_000
    api = queued_outside_tmux(monkeypatch, text)
    legacy(text, 1)
    (s,) = (control.FOLDER / SID / "sent").glob("*.json")
    s.write_text(json.dumps({**json.loads(s.read_text()), "left": ["something else"]}))
    w = listener(api)
    w.tick()
    assert commands.take(control.FOLDER / SID, ["message"], label=True) == []
    assert statuses(api) == ["taken", "undelivered"]
    (last,) = [e["payload"] for b in api.sent for e in b["events"] if e["payload"]["status"] == "undelivered"]
    assert last["reason"] == control.UPGRADED


@pytest.mark.parametrize("both", [True, False])
def test_an_untouched_message_of_an_older_version_is_split_again(here, monkeypatch, both):
    """Queued by an older version, which split it into one part; nothing given yet. After the upgrade it is split as
    now, and every part must come: the second alone doesn't deliver it."""
    text = "\U0001f600" * 44_990
    api = queued_outside_tmux(monkeypatch, text)
    legacy(text, 0)
    w = listener(api)
    w.tick()
    got = []
    while list((control.FOLDER / SID / "new").glob("*.json")):
        got.append(given())
    assert len(got) == 2 and sum(g.count("\U0001f600") for g in got) == 44_990
    for i, g in enumerate(got):
        if both or i == 1:
            w.saw(told(g, uuid=f"1818181{i}-2222-4333-8444-555555555555"))
    w.tick()
    w._overdue(time.time() + 2 * control.HANDED)
    w.tick()
    assert statuses(api) == (["taken", "delivered"] if both else ["taken", "undelivered"])
