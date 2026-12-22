"""`swint` as a person meets it: choosing in menus, watches in the background, `swint ls`, `swint stop`, `swint
disconnect`, and a watch that the operator ends in the console."""

import argparse
import json
import os
import re
import time

import pytest

from swint import cli, client, control, login, menu, watch, watches

A = "aaaa1111-0000-4000-8000-000000000001"


def test_keys_in_what_the_terminal_gives():
    assert menu.presses(b"\x1b[A\x1b[Bj k\r") == ["up", "down", "j", "space", "k", "enter"]
    assert menu.presses(b"\x1bOA\x1b[1;5C x\x03") == ["up", "space", "x", "ctrl-c"]  # Ctrl-arrow means nothing
    assert menu.presses(b"\x1b") == ["escape"] and menu.presses(b"\x07\xff") == []


def test_what_a_row_shows():
    assert menu.plain("a\x1b[31mb\nc") == "a[31mbc" and menu.plain("x" * 100, 10) == "x" * 10 + "…"
    assert menu.plain("日本語のなまえ", 6) == "日本語…"  # each of these takes two columns


def test_numbers_where_no_single_key_can_be_read(monkeypatch, capsys):
    said = iter(["", "x", "9", "2 1 2"])
    monkeypatch.setattr("builtins.input", lambda q: next(said))
    assert menu.Menu("Swarm", [("a", "one"), ("b", "two")]).pick() == "a"  # Enter takes the first
    assert menu.Menu("Agents", [("a", "one"), ("b", "two")], many=True).pick() == ["b", "a"]
    assert "1. one" in capsys.readouterr().out


def test_ages():
    assert [watch.age(s) for s in (5, 119, 600, 7200, 3 * 86400)] == [
        "active now",
        "active now",
        "10m ago",
        "2h ago",
        "3d ago",
    ]


def test_the_operator_ends_a_watch():
    class T:
        url, failed, replies = "https://x", [], []

        def send(self, body):
            self.sent = body
            return self.replies.pop(0)

    t, ready = T(), []
    w = watch.Watching(t, ready=lambda: ready.append(1))
    t.replies = [None, {"accepted": 0}, {"accepted": 0, "over": True}]
    assert w.send({"run": {"id": "r"}}) is None and not ready  # refused: not ready yet
    assert w.send({"run": {"id": "r"}}) == {"accepted": 0} and ready == [1] and t.sent["watch"] == w.watch
    with pytest.raises(watch.Over):
        w.send({"run": {"id": "r"}})
    t.replies = [{"over": True}]
    w2 = watch.Watching(t)
    assert w2.quietly({"run": {"id": "r"}}) == {"over": True}  # the thread that takes commands goes on
    with pytest.raises(watch.Over):
        w2.send({"run": {"id": "r"}})  # and the watch ends at its next batch
    assert isinstance(watch.Over(), KeyboardInterrupt) and watch.Watching(t).watch != w.watch
    assert not w.deleted and not w2.deleted
    t.replies = [{"accepted": 0, "inserted": 0, "over": True, "deleted": True}]
    w3 = watch.Watching(t)
    with pytest.raises(watch.Over):
        w3.send({"run": {"id": "r"}})  # its session was deleted in the console
    assert w3.deleted


@pytest.mark.parametrize("key, level", [("swint_mabc_secret", 1), ("swint_0123_secret", 0), ("", 0)])
def test_what_the_console_may_do_where_nobody_said(monkeypatch, key, level):
    monkeypatch.setenv("SWINT_API_KEY", key)
    assert watch.default_level() == level


def test_in_words():
    assert watch.can_say([]) == "read" and watch.can_say(["message", "connect"]) == "read and message"
    assert watch.can_say(["message", "connect", "pause", "resume", "stop"]) == "read, message, pause and stop"
    assert watch.can_say(["stop"]) == "read, stop"


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A machine with one Claude Code session, whose watches keep their state in tmp_path, also in another process."""
    home = tmp_path / "home"
    folder = home / ".claude" / "projects" / "-w"
    folder.mkdir(parents=True)
    rows = [
        {"type": "custom-title", "customTitle": "reviewer", "sessionId": A},
        {
            "type": "user",
            "uuid": "u1",
            "sessionId": A,
            "timestamp": "2026-12-20T10:00:00Z",
            "message": {"content": "hi"},
        },
    ]
    (folder / f"{A}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    for k, v in {
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CODEX_HOME": str(home / "none"),
        "SWINT_STATE": str(tmp_path / "state"),
        "SWINT_OFFSETS": str(tmp_path / "offsets.json"),
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(watches, "FOLDER", tmp_path / "state" / "watches")
    monkeypatch.setattr(control, "FOLDER", tmp_path / "state" / "control")
    for h in watch.HARNESSES.values():
        if h.RUN != "cc-":
            monkeypatch.setattr(h, "sessions", lambda root=None: [])
    return tmp_path


def test_a_watch_in_the_background(machine, monkeypatch, capsys):
    """A real process, which can't reach swint: it says so, goes on trying, shows in `swint ls`, and `swint stop` ends
    it."""
    monkeypatch.setattr(watches, "READY", 12)
    cli.main(["-t", "claude", "reviewer"])
    out = capsys.readouterr().out
    assert "✓ reviewer" not in out and "swint stop" in out  # it is not watched until swint answers
    assert re.search(
        r"^○ reviewer \(read\): swint is unreachable.*\. `swint ls` shows when it's live$",
        out,
        re.M,
    )
    ((d, pid),) = watches.every()
    assert pid and pid > 0 and d["run"] == f"cc-{A}" and d["name"] == "reviewer" and d["allow"] == []
    assert watches.state(d, pid).startswith("swint is unreachable")
    assert (watches.FOLDER.stat().st_mode & 0o777) == 0o700 and (
        watches.paths(d["run"])[2].stat().st_mode & 0o777
    ) == 0o600
    cli.main(["ls"])
    out = capsys.readouterr().out
    assert out.startswith("swarms: none\n\nagents:\n  NAME")
    assert "reviewer" in out and "Claude Code" in out and "unreachable" in out
    cli.main(["ls", "reviewer"])
    assert f"session {A}" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="Add -f"):
        cli.main(["stop", "reviewer"])  # nobody is there to answer
    cli.main(["-f", "stop", "Reviewer"])
    assert "Stopped watching reviewer" in capsys.readouterr().out and watches.every() == []
    for _ in range(50):  # here the watch is a child of the tests, so it is reaped here
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("the watch is still running")


def test_one_watch_for_each_session(machine):
    held = watches.Held(f"cc-{A}")
    try:
        with pytest.raises(ValueError, match="already watched"):
            watches.Held(f"cc-{A}")
        assert watches.pid_of(f"cc-{A}") == os.getpid()
    finally:
        held.close()
    assert watches.pid_of(f"cc-{A}") is None
    with pytest.raises(ValueError):
        watches.paths("../x")


def test_after_a_restart(machine, monkeypatch, capsys):
    """A record whose watch is gone: offered again, or forgotten with what it may have left in the settings."""
    d = {"run": f"cc-{A}", "kind": "claude-code", "session": A, "name": "reviewer", "allow": ["message"], "at": 1}
    watches.folder()
    from swint.commands import _write

    _write(watches.paths(d["run"])[0], d)
    assert watches.state(d, None) == "not running"
    monkeypatch.setattr("builtins.input", lambda q: "n")
    assert watch.resume_offer() is False and watches.every() == []
    _write(watches.paths(d["run"])[0], d)
    started = []
    monkeypatch.setattr("builtins.input", lambda q: "")
    monkeypatch.setattr(watch, "in_background", lambda job: started.append(job) or True)
    assert watch.resume_offer() is True and [x["run"] for x in started] == [d["run"]]
    assert "Watch them again?" not in capsys.readouterr().err


@pytest.mark.parametrize("key, can", [("swint_mabc_secret", "read and message"), ("swint_0123_secret", "read")])
def test_choosing_in_the_terminal(machine, monkeypatch, capsys, key, can):
    """`swint` with nothing more: the swarm, then the agents, and read and message where a person connected it; with a
    key made by hand, read only, as `swint SESSION` would."""
    monkeypatch.setenv("SWINT_API_KEY", key)
    monkeypatch.setattr(menu, "interactive", lambda: True)
    monkeypatch.setattr(
        watch, "connected", lambda: [{"id": "swint-dev", "name": "swint-dev"}, {"id": "x\n", "name": "bad"}]
    )
    monkeypatch.setattr(watch, "transport", lambda: None)
    monkeypatch.setattr(watch, "trusted", lambda pins: None)
    shown = []

    def pick(self):
        shown.append((self.title, [t for _, t in self.rows], self.note))
        return self.rows[0][0] if not self.many else [self.rows[0][0]]

    monkeypatch.setattr(menu.Menu, "pick", pick)
    started = []
    monkeypatch.setattr(watch, "in_background", lambda d: started.append(d) or True)
    cli.main([])
    (swarm, (title, agents, note)) = shown
    assert swarm == ("Swarm", ["swint-dev", "New swarm"], None)  # an id that is no id is not offered
    assert title == "Agents to add to swint-dev" and "reviewer" in agents[0] and note == f"The console can: {can}"
    ((d),) = started
    allow = {"message", "connect"} if can != "read" else set()
    assert d["swarm"] == "swint-dev" and set(d["allow"]) == allow and d["name"] == "reviewer"
    assert "Running in the background" in capsys.readouterr().out


def test_disconnect(machine, monkeypatch, capsys):
    monkeypatch.delenv("SWINT_API_KEY")
    monkeypatch.delenv("SWINT_URL")
    cfg = machine / "cfg.json"
    monkeypatch.setattr(client, "CONFIG", cfg)
    monkeypatch.setattr("swint.cli.CONFIG", cfg)
    cfg.write_text(
        json.dumps({"url": "https://swint.example/api", "key": "swint_mabc_s", "account": "ada", "project": "p"})
    )
    calls = []
    monkeypatch.setattr(login, "call", lambda url, path, body, key=None, ca=None: calls.append((path, key)) or {})
    control.SETUP.parent.mkdir(parents=True, exist_ok=True)
    control.SETUP.write_text("{}")
    cli.main(["disconnect", "-f"])
    kept = json.loads(cfg.read_text())
    assert calls == [("/v1/machine/end", "swint_mabc_s")] and "key" not in kept and kept["was"] == "swint_mabc_s"
    assert not control.SETUP.exists() and "Disconnected. Run `swint`" in capsys.readouterr().out
    assert client.settings()[1] is None  # not connected any more
    cli.main(["disconnect"])
    assert "not connected" in capsys.readouterr().out


def test_ls_names_the_swarms_first(monkeypatch, capsys):
    one = {"run": "cc-1", "name": "reviewer", "kind": "claude-code", "swarm_shown": "swint-dev", "allow": ["message"]}
    records = [
        (one, 11),
        ({**one, "run": "cc-2", "name": "fixer"}, 12),
        ({**one, "run": "cc-3", "swarm_shown": ""}, 13),
    ]
    monkeypatch.setattr(watches, "every", lambda: records)
    monkeypatch.setattr(watches, "state", lambda d, pid: "live")
    cli.main(["ls"])
    out = capsys.readouterr().out.splitlines()
    assert out[:3] == ["swarms: swint-dev", "", "agents:"] and out[3].split() == [
        "NAME",
        "AGENT",
        "SWARM",
        "THE",
        "CONSOLE",
        "CAN",
        "STATUS",
    ]
    assert out[4].split()[:3] == ["reviewer", "Claude", "Code"] and len(out) == 7


def test_the_list_at_the_end(monkeypatch, capsys):
    """What is done, and what the person still has to do: here trust Codex's hook."""
    monkeypatch.setattr(watches, "pid_of", lambda run: None)
    monkeypatch.setattr(watches, "start", lambda d: (5, None))
    monkeypatch.setattr(watch, "console_link", lambda swarm: "https://themarc.ai/console/s/k7mq-3xtp")
    d = {"run": "cx-1", "kind": "codex", "session": "01a2", "name": "rev", "swarm_shown": "swint-dev", "allow": []}
    assert watch.in_background({**d, "allow": ["connect", "message", "pause", "resume", "stop"]})
    watch.finish("orchestrator-fleet", 1)
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "✓ rev is in swint-dev. The console can: read, message, pause and stop",
        "○ Restart your Codex session so swint can pause and stop it. Quit it with /quit, then run",
        "      codex resume 01a2",
        '○ Codex asks you to review the hook: choose "Review hooks" and trust the one whose command names'
        " swint's hook.py. It asks once for each place swint is installed.",
        "✓ View the swarm in the console:",
        "  https://themarc.ai/console/s/k7mq-3xtp",
        "✓ Running in the background. `swint ls` lists your swarms and agents.",
        "✓ `swint stop` stops watching. `swint disconnect` disconnects this machine.",
    ]
    assert watch.in_background({**d, "allow": ["connect", "message"]})  # nothing to trust without pause and stop
    assert capsys.readouterr().out == "✓ rev is in swint-dev. The console can: read and message\n"


def test_where_swint_cannot_list_the_swarms_a_name_joins_one(monkeypatch):
    asked = []
    monkeypatch.setattr("builtins.input", lambda q: asked.append(q) or "swint-dev")
    monkeypatch.setattr(watch, "find_swarm", lambda t, name: ("orchestrator-fleet", name))
    assert watch.choose_swarm(None, None) == ("orchestrator-fleet", "swint-dev")  # a key made by hand lists nothing
    assert watch.choose_swarm(None, []) == ("orchestrator-fleet", "swint-dev")  # there is none yet
    assert asked == ["Name of the swarm to join, or of a new one: ", "Name of the new swarm: "]


def test_a_key_made_by_hand_is_kept_as_the_one_it_was(machine, monkeypatch, capsys):
    """So that connecting in the browser afterwards brings the sessions that it sent along."""
    monkeypatch.delenv("SWINT_API_KEY")
    monkeypatch.delenv("SWINT_URL")
    cfg = machine / "cfg.json"
    monkeypatch.setattr(client, "CONFIG", cfg)
    monkeypatch.setattr("swint.cli.CONFIG", cfg)
    cfg.write_text(json.dumps({"url": "https://swint.example/api", "key": "swint_3abc_s"}))
    monkeypatch.setattr(login, "call", lambda *a, **k: pytest.fail("a key made by hand is not ended from here"))
    cli.main(["disconnect", "-f"])
    kept = json.loads(cfg.read_text())
    assert "key" not in kept and kept["was"] == "swint_3abc_s" and "made by hand" in capsys.readouterr().out


def test_where_nothing_was_noted_all_sessions_are_named(monkeypatch, tmp_path):
    from swint import connect

    class H:
        RUN = "cc-"

        @staticmethod
        def sessions():
            return [tmp_path / "a.jsonl", tmp_path / "b.jsonl"]

        @staticmethod
        def session_of(p):
            return p.stem

    monkeypatch.setattr(connect, "HARNESSES", {"claude-code": H})
    assert connect.sent_before({}) == ["cc-a", "cc-b"]
    assert connect.sent_before({str(tmp_path / "b.jsonl"): 1}) == ["cc-b"]


def test_the_link_to_a_swarm_is_its_address(monkeypatch):
    monkeypatch.setattr(watch, "settings", lambda: ("https://themarc.ai/api", "k", None))
    mine = {"swarms": [{"id": "orchestrator-fleet", "name": "swint-dev", "code": "k7mq-3xtp"}]}
    monkeypatch.setattr(control, "get", lambda path: mine)
    assert watch.console_link("orchestrator-fleet") == "https://themarc.ai/console/s/k7mq-3xtp"
    assert watch.console_link("other") == "https://themarc.ai/console/swarms/other"  # its id leads there too
    mine["swarms"][0]["code"] = "<b>"
    assert watch.console_link("orchestrator-fleet") == "https://themarc.ai/console/swarms/orchestrator-fleet"


def test_a_swarm_given_by_its_id_is_shown_by_its_name():
    said = {"ids": ["orchestrator-fleet"], "name": "swint-dev", "code": "k7mq-3xtp"}
    assert watch.chosen("orchestrator-fleet", said) == ("orchestrator-fleet", "swint-dev")
    assert watch.chosen("k7mq-3xtp", said) == ("orchestrator-fleet", "swint-dev")
    assert watch.chosen("bare", {"ids": ["bare"], "name": None}) == ("bare", None)


def test_the_first_watch_on_a_machine_says_what_is_sent(monkeypatch, capsys):
    """On each machine until a watch has started there, and not for a dry run. Noting it never stops a start."""
    monkeypatch.setattr(watch, "guided", lambda a: None)
    monkeypatch.setattr(watch.menu, "interactive", lambda: True)
    monkeypatch.setattr(watch, "dry_run", lambda *x: None)
    monkeypatch.setattr(watch, "pick", lambda a: ("claude-code", "x"))
    a = lambda **k: argparse.Namespace(
        **{
            "session": None,
            "dry_run": False,
            "capture": None,
            "read": False,
            "write": False,
            "control": False,
            "allow": [],
            **k,
        }
    )  # noqa: E731
    watch.cmd_watch(a(session="x", dry_run=True))
    assert "Before your first watch" not in capsys.readouterr().out
    watch.cmd_watch(a())
    out = capsys.readouterr().out
    assert out.startswith("Before your first watch") and "-r limits what the console can do" in out
    watch.cmd_watch(a())  # nothing has started yet, as when the first one failed at once
    assert capsys.readouterr().out.startswith("Before your first watch")
    folder = watch._told().parent
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o500)
    try:
        watch.noticed()  # where it can't be noted, the watch goes on
    finally:
        folder.chmod(0o700)
    watch.noticed()  # the first batch was taken
    watch.cmd_watch(a())
    assert "Before your first watch" not in capsys.readouterr().out
