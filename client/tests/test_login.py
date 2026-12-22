"""`swint login`: the link, the click, and that the terminal believes only the page it opened."""

import hashlib
import io
import json
import re
import urllib.error
from pathlib import Path

import pytest

from swint import cli, client, connect, control, login, offsets, watch

V = json.loads((Path(__file__).parent / "vectors" / "connect.json").read_text())
PIN = "swint-control-v2:" + "ab" * 32


def test_the_shared_example():
    a = login.Attempt()
    a.k, a.code, a.prefix, a.sha256 = login.unb64u(V["K"]), V["code"], V["prefix"], V["sha256"]
    t, p = V["terminal"], V["page"]
    assert (
        login.message("swint-connect-v1 terminal", a.code, a.prefix, a.sha256, t["machine"], t["user"]).hex()
        == t["message"]
    )
    assert (
        login.message("swint-connect-v1 page", a.code, a.prefix, a.sha256, login.unb64u(p["said"])).hex()
        == p["message"]
    )
    assert a.body(t["machine"], t["user"])["proof"] == t["proof"] and a.link("https://themarc.ai/console") == V["link"]
    assert a.check(p)["account"] == "ada@example.com"
    for wrong in (
        {**p, "proof": t["proof"]},
        {**p, "said": p["said"][:-4] + "AAAA"},
        {**p, "proof": ""},
        {},
        {**p, "proof": None},
        {**p, "said": "!"},
    ):
        with pytest.raises(login.Failed, match="didn't come from the page"):
            a.check(wrong)


@pytest.mark.parametrize("field", ["code", "prefix", "sha256", "k"])
def test_an_answer_for_another_attempt_does_not_count(field):
    a = login.Attempt()
    a.k, a.code, a.prefix, a.sha256 = login.unb64u(V["K"]), V["code"], V["prefix"], V["sha256"]
    setattr(a, field, getattr(login.Attempt(), field))
    with pytest.raises(login.Failed):
        a.check(V["page"])


class Swint:
    """An API and the page of a person who clicks, as far as a terminal can tell."""

    def __init__(self, m):
        self.calls, self.then, self.account, self.project, self.pins, self.links, self.forge, self.codes = (
            [],
            "connected",
            "ada@example.com",
            "p-1",
            [PIN],
            [],
            False,
            [],
        )
        self.by = {}  # where swint's own word about who confirmed differs from the page's. None: an older swint
        m.setattr(login, "call", self)
        m.setattr(login.time, "sleep", lambda s: None)
        m.setattr(login, "browse", lambda link: False)
        shown = login.show
        m.setattr(login, "show", lambda link, *a: self.links.append(link) or shown(link, *a))

    def __call__(self, url, path, body, key=None, ca=None):
        self.calls.append((url, path, body, key))
        if path == "/v1/connect":
            if self.codes:
                raise urllib.error.HTTPError(url, self.codes.pop(0), "", {}, io.BytesIO())
            self.asked = body
            return {"expires_in": 300}
        if path == "/v1/machine/end":
            return {}
        if self.then != "connected":
            then, self.then = self.then, "connected"
            if isinstance(then, Exception):
                raise then
            return {"state": then}
        code, k = self.links[-1].split("#")[1].split(".")
        said = json.dumps({"v": 1, "account": self.account, "project": self.project, "pins": self.pins}).encode()
        key = b"x" * 16 if self.forge else login.unb64u(k)
        by = {} if self.by is None else {"by": {"account": self.account, "project": self.project, **self.by}}
        return {
            "state": "connected",
            "said": login.b64u(said),
            "proof": login.proof(key, "swint-connect-v1 page", code, self.asked["prefix"], self.asked["sha256"], said),
            **by,
        }

    def ended(self):
        return [key for _, path, _, key in self.calls if path == "/v1/machine/end"]


class Person(io.StringIO):
    """Someone at a terminal, with these answers."""

    def isatty(self):
        return True


@pytest.fixture
def at(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg" / "config.json"
    monkeypatch.setattr(client, "CONFIG", cfg)
    monkeypatch.setattr(connect, "CONFIG", cfg)
    monkeypatch.setattr(control, "SETUP", tmp_path / "cfg" / "control.json")
    monkeypatch.setattr(offsets, "OFFSETS", tmp_path / "offsets.json")
    monkeypatch.setattr(connect, "SPOOL", tmp_path / "spool")
    for v in ("SWINT_URL", "SWINT_API_KEY", "SWINT_CA", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(v, raising=False)

    def answers(*lines):
        monkeypatch.setattr("sys.stdin", Person("".join(x + "\n" for x in lines)))

    answers("")
    return type("At", (), {"cfg": cfg, "answers": staticmethod(answers), "swint": Swint(monkeypatch)})


def test_one_question_and_one_click(at, capsys):
    cli.main(["login"])
    out = capsys.readouterr().out
    kept = json.loads(at.cfg.read_text())
    (link,) = at.swint.links
    assert (
        re.fullmatch(
            r"https://themarc\.ai/console/connect#[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}\.[A-Za-z0-9_-]{22}", link
        )
        and link in out
    )
    assert "[Y/n]" not in out and out.index("Open this link in your browser to sign in:") < out.index(link) < out.index(
        "Connected as ada@example.com"
    )
    assert f"\n\n{link}\n\n" in out  # alone on its line, to be selected and clicked
    assert "the link works for 5 minutes" in out and "copy" not in out and at.cfg.stat().st_mode & 0o777 == 0o600
    assert (kept["url"], kept["account"], kept["project"]) == (login.URL, "ada@example.com", "p-1")
    assert control._pins() == {"p-1": [PIN]}  # so the first -w asks nothing
    secret, k = kept["key"].split("_", 2)[2], link.split(".")[-1]
    assert at.swint.asked["sha256"] == hashlib.sha256(secret.encode()).hexdigest()
    assert secret not in out and secret not in json.dumps(at.swint.asked) and secret not in link
    assert k not in json.dumps([c[:3] for c in at.swint.calls])  # swint never gets the secret of the link


def test_saying_no_sends_nothing(at):
    cli.main(["login"])  # not connected yet: nothing to say no to, as the link connects nothing by itself
    before, kept = len(at.swint.calls), at.cfg.read_text()
    for no in ("n", "no", "what?"):
        at.answers(no)
        with pytest.raises(SystemExit, match="Nothing was sent"):
            cli.main(["login"])
    at.answers()  # the terminal was closed
    with pytest.raises(SystemExit):
        cli.main(["login"])
    assert len(at.swint.calls) == before and at.cfg.read_text() == kept


def test_a_forged_answer_saves_nothing_and_keeps_the_old_login(at):
    cli.main(["login"])
    old = at.cfg.read_text()
    at.swint.forge = True
    at.answers("y")
    with pytest.raises(SystemExit, match="didn't come from the page"):
        cli.main(["login"])
    assert at.cfg.read_text() == old and at.swint.ended() and at.swint.ended()[0] != json.loads(old)["key"]


@pytest.mark.parametrize(
    "by, why",
    [
        ({"account": "mallory@example.com", "project": "p-9"}, "another account or workspace"),
        ({"project": "p-9"}, "another account or workspace"),
        ({"account": "mallory@example.com"}, "another account or workspace"),
        (None, "too old for this client"),
    ],
)
def test_a_page_that_names_somebody_else_saves_nothing(at, by, why):
    """Somebody saw the link, clicked first in their own workspace, and signed the person's name with the link's
    secret."""
    cli.main(["login"])
    old, pins = at.cfg.read_text(), control._pins()
    at.swint.by, at.swint.pins = by, ["swint-control-v2:" + "cd" * 32]
    at.answers("y")
    with pytest.raises(SystemExit, match=why):
        cli.main(["login"])
    assert at.cfg.read_text() == old and control._pins() == pins
    assert len(at.swint.ended()) == 1 and at.swint.ended()[0] != json.loads(old)["key"]


@pytest.mark.parametrize(
    "then, why",
    [
        ("cancelled", "Cancelled. Nothing was connected"),
        (urllib.error.HTTPError("", 403, "", {}, io.BytesIO()), "HTTP 403"),
    ],
)
def test_when_it_does_not_come_to_it(at, then, why):
    at.swint.then = then
    with pytest.raises(SystemExit, match=why):
        cli.main(["login"])
    assert not at.cfg.exists()


@pytest.mark.parametrize(
    "then",
    [
        urllib.error.HTTPError("", 429, "", {}, io.BytesIO()),
        urllib.error.HTTPError("", 502, "", {}, io.BytesIO()),
        ConnectionResetError(),
        "waiting",
    ],
)
def test_a_moment_without_swint_ends_nothing(at, then):
    at.swint.then = then
    cli.main(["login"])
    assert at.cfg.exists()


@pytest.mark.parametrize(
    "asked", [[], {}, {"expires_in": "300"}, {"expires_in": float("nan")}, {"expires_in": -1}, {"expires_in": True}]
)
def test_an_answer_of_another_shape_is_said_not_thrown(at, asked, monkeypatch):
    """It ended in a traceback: a list has no "expires_in", and nan or a text is no time."""
    real = at.swint.__call__
    monkeypatch.setattr(
        login,
        "call",
        lambda url, path, body, key=None, ca=None: asked if path == "/v1/connect" else real(url, path, body, key, ca),
    )
    with pytest.raises(SystemExit, match="wasn't understood"):
        cli.main(["login"])
    assert not at.cfg.exists()


def test_a_wait_answered_with_something_else_waits_on(at, monkeypatch):
    real, odd = at.swint.__call__, [[], "x", 5]
    monkeypatch.setattr(
        login,
        "call",
        lambda url, path, body, key=None, ca=None: (
            odd.pop() if path == "/v1/connect/wait" and odd else real(url, path, body, key, ca)
        ),
    )
    cli.main(["login"])
    assert at.cfg.exists() and not odd


def test_a_link_that_ran_out_ends_it(at, capsys):
    at.swint.then = "gone"
    with pytest.raises(SystemExit, match="This link has expired. Nothing was connected.\nRun swint to get a new one."):
        cli.main(["login"])
    assert len(at.swint.links) == 1 and not at.cfg.exists()


def test_a_code_that_is_taken_and_too_many_attempts(at):
    at.swint.codes = [409, 409]
    cli.main(["login"])
    at.answers("y")
    at.swint.codes = [429]
    with pytest.raises(SystemExit, match="Too many attempts"):
        cli.main(["login"])


def test_connecting_again(at, capsys):
    cli.main(["login"])
    first = json.loads(at.cfg.read_text())["key"]
    offsets.OFFSETS.write_text('{"x": 1}')
    with pytest.raises(SystemExit):  # here Enter means no
        at.answers("")
        cli.main(["login"])
    at.answers("y")
    cli.main(["login"])
    # the click ended the old one
    assert at.swint.calls[-2][1] == "/v1/connect" and at.swint.calls[-2][3] == first and at.swint.ended() == []
    assert "connected already, as ada@example.com" in capsys.readouterr().out and offsets.OFFSETS.exists()
    second = json.loads(at.cfg.read_text())["key"]
    at.swint.project, at.swint.account = "p-2", "bob@example.com"
    at.answers("y")
    cli.main(["login"])
    # to another workspace: sessions are sent there from their beginning
    assert at.swint.ended() == [second] and not offsets.OFFSETS.exists()


def test_the_old_key_only_goes_to_the_swint_it_is_of(at):
    cli.main(["login"])
    at.answers("y")
    cli.main(["login", "--url", "https://other.example/api"])
    assert [c[3] for c in at.swint.calls if c[1] == "/v1/connect"] == [None, None]
    assert at.swint.links[-1].startswith("https://other.example/console/connect#")
    at.answers("y")
    with pytest.raises(SystemExit, match="--console"):
        cli.main(["login", "--url", "https://api.example"])
    at.answers("y")
    cli.main(["login", "--url", "https://api.example", "--console", "https://panel.example/"])
    assert at.swint.links[-1].startswith("https://panel.example/connect#")


def test_a_private_ca_that_is_set_already_is_used_and_kept(at, tmp_path, monkeypatch):
    ca = tmp_path / "ca.crt"
    ca.write_text("made up")
    monkeypatch.setenv("SWINT_CA", str(ca))
    given = []
    monkeypatch.setattr(
        login, "call", lambda url, path, body, key=None, ca=None: given.append(ca) or at.swint(url, path, body, key)
    )
    cli.main(["login"])
    assert set(given) == {"made up"} and json.loads(at.cfg.read_text())["ca"] == "made up"


def test_names_are_only_what_can_be_shown(monkeypatch):
    monkeypatch.setattr(login.socket, "gethostname", lambda: "a\x1b[2J\u202eb" + "c" * 99)
    monkeypatch.setattr(login.getpass, "getuser", lambda: "\n")
    machine, user = login.who()
    assert machine.isprintable() and len(machine) == 64 and user == "unnamed"

    def none():
        raise KeyError

    monkeypatch.setattr(login.getpass, "getuser", none)
    assert login.who()[1].startswith("user ")


def test_the_browser_opens_only_in_front_of_the_person(monkeypatch):
    opened = []
    monkeypatch.setattr(login.webbrowser, "open", lambda link: opened.append(link) or True)
    monkeypatch.setattr(login.sys, "platform", "linux")
    for v in ("SSH_CONNECTION", "SSH_TTY", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(v, raising=False)
    assert not login.browse("x")
    monkeypatch.setenv("DISPLAY", ":0")
    assert login.browse("y")
    monkeypatch.setenv("SSH_CONNECTION", "1")
    assert not login.browse("z") and opened == ["y"]


# ---------- together with a watch


@pytest.fixture
def session(tmp_path, monkeypatch):
    from swint import claude_code

    folder = tmp_path / "projects" / "-w"
    folder.mkdir(parents=True)
    sid = "0123abcd-0000-4000-8000-000000000001"
    rows = [
        {
            "type": "user",
            "uuid": f"u{i}",
            "sessionId": sid,
            "timestamp": "2026-12-19T10:00:00Z",
            "cwd": "/w",
            "message": {"content": x},
        }
        for i, x in enumerate(("hello \x1b[2J", "password=hunter2222"))
    ]
    (folder / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(claude_code, "sessions", lambda *_: [folder / f"{sid}.jsonl"])
    return folder / f"{sid}.jsonl"


def test_a_watch_connects_the_machine_first(at, session, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    watched = []
    monkeypatch.setattr(watch.HARNESSES["claude-code"], "sync", lambda *a, **k: watched.append(a))
    cli.main(["-r", "0123abcd", "--foreground"])
    assert watched and "Connected as ada@example.com" in capsys.readouterr().out
    cli.main(["-r", "0123abcd", "--foreground"])
    assert len(watched) == 2 and len(at.swint.links) == 1  # asked once


def test_without_a_terminal_it_never_asks(at, session, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    with pytest.raises(SystemExit, match="Run `swint` in a terminal"):
        cli.main(["0123abcd"])
    assert not at.swint.calls


def test_why_swint_takes_nothing_more(at):
    class T:
        failed = []

    for code, why in ((401, "Run `swint`"), (404, "another machine"), (422, "as it was")):
        T.failed = [(code, "")]
        assert why in watch.refused(T, RuntimeError("as it was"))


def test_a_dry_run(at, session, capsys, monkeypatch):
    monkeypatch.setattr(client.Transport, "__init__", None)  # nothing is ever opened
    cli.main(["0123abcd", "--dry-run"])
    out, err = capsys.readouterr()
    body = json.loads(out)
    assert "--capture redacted" in err and body["run"]["id"].startswith("cc-0123abcd") and len(body["events"]) == 2
    assert "hunter2222" not in out and "\x1b" not in out
    assert not at.swint.calls and not offsets.OFFSETS.exists() and not at.cfg.exists()
    cli.main(["0123abcd", "--dry-run", "--capture", "metadata"])
    out, err = capsys.readouterr()
    assert "--capture metadata" in err and "hello" not in out
    with pytest.raises(SystemExit, match="Leave out"):
        cli.main(["-w", "0123abcd", "--dry-run"])
