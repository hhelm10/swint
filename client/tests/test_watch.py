import json
import io
import os
import signal
import subprocess
import sys
import urllib.error

import pytest

from swint import claude_code, cli, commands, control, hook, offsets, watch

A = "aaaa1111-0000-4000-8000-000000000001"
B = "bbbb2222-0000-4000-8000-000000000002"
C = "cccc3333-0000-4000-8000-000000000003"

WAITS = {"PermissionRequest", "Notification"}


def write(root, sid, *titles, mtime):
    p = root / "projects" / "-w" / f"{sid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"type": k, ("customTitle" if k == "custom-title" else "aiTitle"): v, "sessionId": sid} for k, v in titles]
    rows.append(
        {
            "type": "user",
            "uuid": sid,
            "sessionId": sid,
            "timestamp": "2026-12-17T10:00:00Z",
            "message": {"content": "hello"},
        }
    )
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    os.utime(p, (mtime, mtime))
    return p


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(offsets, "OFFSETS", tmp_path / "offsets.json")
    write(
        tmp_path, A, ("ai-title", "Fix the deploy"), ("custom-title", "orchestrator"), ("ai-title", "Later"), mtime=100
    )
    write(tmp_path, B, ("ai-title", "orchestrator notes"), mtime=300)
    write(tmp_path, C, ("ai-title", "Evil \x1b[31mname"), mtime=200)
    (tmp_path / "projects" / "-w" / "agent-123.jsonl").write_text("{}\n")
    return tmp_path


def ids(q):
    return [p.stem for p in claude_code.find(q, claude_code.sessions())]


def test_find(home):
    assert [p.stem for p in claude_code.sessions()] == [B, C, A]  # newest first, no subagent files
    assert ids(A) == [A] and ids("bbbb") == [B]
    assert ids("Orchestrator") == [A]  # an exact name beats a partial one
    assert ids("notes") == [B] and ids("orch") == [B, A]
    assert ids("Later") == []  # the user's name wins over a generated one
    assert ids("nope") == [] and ids(" ") == []


def test_never_guesses_and_sends_nothing(home, monkeypatch, capsys):
    monkeypatch.setattr(watch, "transport", lambda: pytest.fail("must not connect"))
    cli.main(["-t", "claude"])
    out = capsys.readouterr().out
    assert "orchestrator notes" in out and "\x1b" not in out
    for q in ("orch", "nope"):
        with pytest.raises(SystemExit) as e:
            cli.main(["-t", "claude", q])
        assert e.value.code not in (0, None)
    with pytest.raises(SystemExit):
        cli.main(["-t", "unknown", "x"])


@pytest.fixture
def watched(home, monkeypatch):
    """Runs `swint watch` up to where it would stream, and gives what was allowed and in the settings at that moment."""
    pytest.importorskip("cryptography")
    from test_commands import S
    from test_control import Api

    api, seen = Api(S), {}
    monkeypatch.setattr(control, "FOLDER", home / "control")
    monkeypatch.setattr(control, "SETUP", home / "control.json")
    monkeypatch.setattr(
        control, "get", lambda path, run=None, after=0: api(path) if run is None else {"commands": [], "next": 0}
    )
    monkeypatch.setattr(
        watch,
        "transport",
        lambda: type(
            "T",
            (),
            {
                "url": "https://x",
                "failed": [],
                "send": lambda self, b: {},
                "ask": lambda self, path, b: {"ids": [b["name"].lower().replace(" ", "-")]},
            },
        )(),
    )
    monkeypatch.setattr(cli.sys, "stdin", type("Tty", (), {"isatty": lambda self: True})())
    monkeypatch.setattr("builtins.input", lambda q: seen.setdefault("asked", []).append(q) or seen.get("answer", "yes"))

    def sync(path, *a, **kw):
        f = home / "settings.json"
        seen.update(
            path=path.stem,
            swarm=kw["swarm"],
            said=set(kw.get("allows", ())),
            key=kw.get("watch_key"),
            hooks=set(json.loads(f.read_text()).get("hooks", {})) if f.exists() else set(),
            allow={op for op in commands.OPS if hook.allowed(str(control.FOLDER / path.stem), op)},
        )
        raise seen.get("raises", KeyboardInterrupt)

    monkeypatch.setattr(claude_code, "sync", sync)

    def run(*args):
        for k in ("path", "allow", "hooks", "swarm"):
            seen.pop(k, None)
        cli.main([*args, "--foreground"])
        # nothing stays behind
        assert not (home / "settings.json").exists() or json.loads((home / "settings.json").read_text()) == {}
        return seen

    run.api, run.seen = api, seen
    return run


WRITE = {"message", "connect"}
ALL = WRITE | {"pause", "resume", "stop"}


@pytest.mark.parametrize(
    "line, allow",
    [
        ("orchestrator", set()),
        ("-r orchestrator", set()),
        ("orchestrator -r", set()),
        ("-w orchestrator", WRITE),
        ("-w orchestrator -s fleet", WRITE),
        ("-s fleet -w orchestrator", WRITE),
        ("orchestrator -s fleet --write", WRITE),
        ("-x orchestrator", ALL - WRITE),
        ("-rwx orchestrator", ALL),
        ("-r orchestrator -xw", ALL),
        ("-r orchestrator --allow pause", {"pause"}),
        ("--allow pause,resume orchestrator", {"pause", "resume"}),
        ("-w orchestrator --allow stop --allow pause", WRITE | {"stop", "pause"}),
        ("-t claude -w orchestrator", WRITE),
        ("orchestrator -t claude-code", set()),
    ],
)
def test_permissions(watched, capsys, line, allow):
    seen = watched(*line.split())
    out = capsys.readouterr().out
    assert (
        seen["path"] == A
        and seen["allow"] == seen["said"] == allow
        and seen["swarm"] == ("fleet" if "fleet" in line else None)
    )
    assert seen["hooks"] == WAITS | {
        e for e, ops in (("UserPromptSubmit", WRITE), ("PreToolUse", ALL - WRITE)) if allow & ops
    }  # those that note when the session waits for the person, for every watch
    assert ("Compare this key with the console's" in out) == ("connect" in allow) == (seen["key"] is not None)
    assert len(seen.get("asked", [])) == bool(allow)  # no key matters to a watch that takes no commands
    (may,) = (x for x in out.splitlines() if x.startswith("The console can: "))
    assert (
        may.startswith("The console can: read")
        and ("they approve nothing" in may) == ("message" in allow)
        and ("stop it" in may) == ("stop" in allow)
    )
    assert ("The console can't resume it" in out) == ("pause" in allow and "resume" not in allow)
    assert "Watching orchestrator (aaaa1111)" in out and out.endswith("Stopped watching.\n")


@pytest.mark.parametrize("op", ["approve", "deny", "inject", "all", "*", "", "message,approve"])
def test_what_can_never_be_allowed(watched, capsys, op):
    with pytest.raises(SystemExit, match="cannot be allowed"):
        watched("orchestrator", "--allow", op)
    assert "path" not in watched.seen


def test_does_not_watch_with_less_than_was_asked_for(watched, home, monkeypatch, capsys):
    def refused(match, *args):
        with pytest.raises(SystemExit, match=match):
            watched(*args)
        assert "path" not in watched.seen and not (home / "settings.json").exists()

    watched.seen["answer"] = "no"
    refused("Not confirmed", "-w", "orchestrator")
    watched.seen["answer"] = "yes"
    monkeypatch.setattr(
        claude_code,
        "add_hooks",
        lambda *a: (_ for _ in ()).throw(ValueError("settings.json is not valid JSON; nothing was changed")),
    )
    refused("not valid JSON", "-w", "orchestrator")
    refused("not valid JSON", "-w", "orchestrator")  # and not "another watch": the first gave its lock back
    for code, why in ((403, "swint login"), (500, "HTTP 500")):
        watched.api.down = urllib.error.HTTPError("u", code, "", {}, None)
        refused(why, "-x", "orchestrator")
    assert watched("-r", "orchestrator")["allow"] == set()  # reading needs none of this


@pytest.mark.parametrize("sig", [getattr(signal, s) for s in ("SIGTERM", "SIGHUP") if hasattr(signal, s)])
def test_a_closed_terminal_takes_the_hooks_out(watched, monkeypatch, sig):
    real, before = claude_code.sync, signal.getsignal(sig)

    def sync(*a, **kw):
        with pytest.raises(KeyboardInterrupt):
            real(*a, **kw)
        os.kill(os.getpid(), sig)
        raise AssertionError("went on")

    monkeypatch.setattr(claude_code, "sync", sync)
    assert watched("-w", "orchestrator")["hooks"] == WAITS | {"UserPromptSubmit"} and signal.getsignal(sig) == before


def test_the_hooks_go_when_the_watch_fails(watched, home):
    watched.seen["raises"] = RuntimeError("swint rejected a batch")
    with pytest.raises(SystemExit, match="rejected"):
        watched("-wx", "orchestrator")
    assert (
        watched.seen["hooks"] == WAITS | {"PreToolUse", "UserPromptSubmit"}
        and json.loads((home / "settings.json").read_text()) == {}
    )


def test_uninstall(home, monkeypatch, capsys):
    monkeypatch.setattr(control, "FOLDER", home / "control")
    monkeypatch.setattr(control, "SETUP", home / "control.json")
    control.SETUP.write_text("{}")
    claude_code.add_hooks(A, ["message"], control.FOLDER)
    for _ in range(2):
        cli.main(["uninstall", "claude-code"])
        assert json.loads((home / "settings.json").read_text()) == {} and not control.SETUP.exists()


def test_survives_an_outage_and_resumes(home, monkeypatch):
    path = home / "projects" / "-w" / f"{A}.jsonl"
    sent = []

    class T:
        url, failed, down = "https://x", [], True

        def send(self, body):
            if self.down:
                raise ConnectionError
            sent.append([e["kind"] for e in body["events"]])
            return {}

    t = T()
    ticks = []

    def sleep(s):
        ticks.append(s)
        if s == 15:
            t.down = False
        elif sent and len(sent) == 1:
            with path.open("a") as f:
                f.write(
                    json.dumps(
                        {
                            "type": "user",
                            "uuid": "u2",
                            "sessionId": A,
                            "timestamp": "2026-12-17T10:00:05Z",
                            "message": {"content": "more"},
                        }
                    )
                    + "\n"
                )
        elif len(sent) == 2:
            raise KeyboardInterrupt
        assert len(ticks) < 50

    monkeypatch.setattr(watch, "transport", lambda: t)
    monkeypatch.setattr("time.sleep", sleep)
    cli.main(["-t", "claude", "orchestrator", "--foreground"])
    assert ticks.count(15) == 1
    assert sent == [["message"], ["message"]]  # the backlog once, then only the new line
    assert json.loads((home / "offsets.json").read_text()) == {str(path): path.stat().st_size}


def test_offsets_from_two_watchers_are_merged(home):
    one, two = offsets.Offsets(), offsets.Offsets()
    one["a"] = 1
    two["b"] = 2
    one["a"] = 3
    assert json.loads((home / "offsets.json").read_text()) == {"a": 3, "b": 2}


def test_offsets_are_for_this_user_only(home):
    """They name every session file that is watched. They were written with the umask, so often readable by everyone."""
    old = os.umask(0o022)
    try:
        leftover = home / f"offsets.json.{os.getpid()}"  # from a watch that died between writing and renaming
        leftover.write_text("{}")
        leftover.chmod(0o644)
        offsets.Offsets()["a"] = 1
    finally:
        os.umask(old)
    assert (home / "offsets.json").stat().st_mode & 0o777 == 0o600 and json.loads(
        (home / "offsets.json").read_text()
    ) == {"a": 1}


@pytest.fixture
def asked(monkeypatch, tmp_path):
    """What reaches the watch from a command line, on a machine with one Claude Code session called "my session"."""
    home = tmp_path / "claude" / "projects" / "p"
    home.mkdir(parents=True)
    (home / "abcd1234-0000-4000-8000-000000000000.jsonl").write_text(
        '{"type": "custom-title", "customTitle": "my session"}\n'
    )
    for name, at in (("CLAUDE_CONFIG_DIR", "claude"), ("CODEX_HOME", "none"), ("SWINT_STATE", "state")):
        monkeypatch.setenv(name, str(tmp_path / at))
    for h in watch.HARNESSES.values():
        if h is not claude_code:
            monkeypatch.setattr(h, "sessions", lambda root=None: [])
    got = []
    monkeypatch.setattr(
        cli, "cmd_watch", lambda a: got.append({k: v for k, v in vars(a).items() if k not in ("cmd", "rest", "fn")})
    )
    monkeypatch.setattr(watch, "transport", lambda: pytest.fail("nothing may be sent"))
    return got


@pytest.mark.parametrize(
    "line",
    [
        [],
        ["my session"],
        ["abcd1234"],
        ["-w", "my session", "-s", "fleet"],
        ["-wx", "my session"],
        ["my session", "-xw"],
        ["-s", "fleet", "-rwx", "my session"],
        ["-t", "claude", "my session", "--allow", "pause"],
        ["-t", "claude"],
    ],
)
def test_what_reaches_the_watch(asked, line):
    cli.main(line)
    assert len(asked) == 1 and asked[0]["session"] == next((x for x in line if x in ("my session", "abcd1234")), None)


class Asked:
    """swint's side of the question which swarm is meant."""

    def __init__(self, *says):
        self.says, self.got = list(says), []

    def ask(self, path, body):
        self.got.append((path, body))
        said = self.says.pop(0)
        if isinstance(said, Exception):
            raise said
        return said


def http(code):
    return urllib.error.HTTPError("https://x", code, "", {}, io.BytesIO())


@pytest.mark.parametrize(
    "text, said, gives, prints",
    [
        ("Orchestrator fleet", {"ids": ["orchestrator-fleet"]}, ("orchestrator-fleet", "Orchestrator fleet"), ""),
        ("my-fleet", {"ids": ["my-fleet"]}, ("my-fleet", None), ""),
        (
            "My flete",
            {"ids": [], "new": "my-flete"},
            ("my-flete", "My flete"),
            "New swarm: My flete (id my-flete).\n",
        ),
        (
            "my-flete",
            {"ids": [], "new": "my-flete"},
            ("my-flete", None),
            "New swarm: my-flete.\n",
        ),
    ],
)
def test_a_swarm_by_its_name(capsys, text, said, gives, prints):
    t = Asked(said)
    assert (
        watch.find_swarm(t, text) == gives
        and capsys.readouterr().out == prints
        and t.got == [("/v1/swarms/find", {"name": text})]
    )


@pytest.mark.parametrize(
    "said, why",
    [
        ({"ids": ["a-1", "a-2"]}, "2 swarms are called The fleet.*\n  -s a-1\n  -s a-2"),
        ({"ids": [], "taken": "the-fleet"}, "Use `-s the-fleet` for that swarm"),
        ({"ids": [], "new": ""}, "--swarm-name"),
        ({"ids": ["a\x1b[31m"]}, "not understood"),
        (http(404), "can't look up"),
        (http(401), "Run `swint`"),
        (http(403), "HTTP 403"),
    ],
)
def test_never_guesses_a_swarm(said, why):
    with pytest.raises(SystemExit, match=why):
        watch.find_swarm(Asked(said), "The fleet")


def test_the_swarm_is_asked_for_until_swint_answers(monkeypatch, capsys):
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)
    assert (
        watch.find_swarm(Asked(http(502), urllib.error.URLError(OSError()), http(429), {"ids": ["x"]}), "x")
        == ("x", None)
        and waits == [15] * 3
    )
    assert watch.find_swarm(Asked(http(404)), "my-fleet") == ("my-fleet", None)  # an older server takes ids


def test_the_whole_line(watched, monkeypatch):
    """swint -t TYPE -wx SESSION -s SWARM, with names as a person writes them."""
    seen = watched("-t", "claude", "-wx", "Orchestrator", "-s", "Fleet one")
    assert (seen["path"], seen["allow"], seen["swarm"]) == (A, ALL, "fleet-one")
    with pytest.raises(SystemExit, match="the swarm's id"):
        watched("orchestrator", "-s", "Fleet one", "--swarm-name", "Fleet one")
    t = Asked({"ids": ["a", "b"]})
    t.url = "https://x"
    monkeypatch.setattr(watch, "transport", lambda: t)
    with pytest.raises(SystemExit, match="2 swarms"):
        watched("-wx", "orchestrator", "-s", "Fleet one")
    assert "path" not in watched.seen


KEY = "sk-" + "k" * 30


@pytest.mark.parametrize(
    "line",
    [
        ["kye", "add", KEY],
        ["kye", KEY],
        [KEY],
        ["kye", "--add", KEY],
        ["kye", f"--add={KEY}"],
        ["kye", "-t", KEY],
        ["kye", "--allow", KEY],
        ["kye", "-s", KEY + " "],
        ["-w", "kye", KEY],
        ["my session", KEY],
        ["--key", KEY],
        ["kye", "--capture", KEY],
    ],
)
def test_what_is_not_understood_is_not_repeated(asked, line, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(line)
    out = capsys.readouterr()
    assert (
        KEY not in out.out + out.err + str(e.value)
        and "kye" not in out.out + out.err + str(e.value)
        and e.value.code not in (0, None)
        and asked == []
    )


def test_a_first_word_that_is_neither(asked, capsys):
    with pytest.raises(SystemExit):
        cli.main(["logn"])
    out = capsys.readouterr().out
    assert "not a command, nor a session" in out and "login" in out and "my session" in out


def test_commands_win(asked, monkeypatch):
    for line in (["-w", "status"], ["-wx", "login"], ["-r", "ls"]):
        with pytest.raises(SystemExit, match="give its id"):
            cli.main(line)
    assert asked == []


def test_help(asked, capsys):
    for flag in ("-h", "--help"):
        with pytest.raises(SystemExit) as e:
            cli.main([flag])
        text = capsys.readouterr().out
        assert e.value.code == 0 and text.index("swint -t SESSION_TYPE -w SESSION_NAME -s SWARM_NAME") < text.index(
            "swint ls"
        )
    for c in (
        "ls",
        "stop",
        "disconnect",
        "login",
        "status",
        "import-claude-code",
        "flush",
        "uninstall",
        "contacts",
        "resume",
        "mcp",
        "key",
        "runner",
    ):
        assert f"swint {c}" in text
    for line in (["my session", "-h"], ["-w", "--help"]):
        with pytest.raises(SystemExit) as e:
            cli.main(line)
        assert e.value.code == 0 and "--allow" in capsys.readouterr().out
    cli.main(["--help-watch"])
    assert "--foreground" in capsys.readouterr().out


def test_help_loads_neither_the_runner_nor_the_mcp_server():
    code = "import sys\nfrom swint import cli\ntry: cli.main(['--help'])\nexcept SystemExit: pass\n"
    code += "print(sorted({'swint.runner', 'swint.mcp'} & set(sys.modules)), file=sys.stderr)"
    seen = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True)
    assert seen.stderr.strip() == "[]"
