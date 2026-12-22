"""`swint send`: which watched session writes, and what it says."""

import json

import pytest
from swint import cli, control, links, watches


def rec(name, session, allow=("read", "connect")):
    return {"name": name, "run": f"cx-{session}", "session": session, "kind": "codex", "allow": list(allow)}


def linked(session, *names):
    (control.FOLDER / session).mkdir(parents=True, exist_ok=True)
    now = [{"run": f"cc-{n}", "name": n, "in": True, "out": True} for n in names]
    (control.FOLDER / session / "links.json").write_text(json.dumps({"links": now}))


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(
        links, "ask", lambda folder, to, text: out.append((folder.name, to, text)) or ("Sent to " + to, True)
    )
    for v in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(v, raising=False)
    return out


def test_the_session_that_can_write_there_sends_it(monkeypatch, sent, capsys):
    monkeypatch.setattr(watches, "every", lambda: [(rec("Reviewer", "r1"), 5), (rec("Other", "o1"), 6)])
    linked("r1", "Orchestrator")
    linked("o1")
    cli.main(["send", "orchestrator", "the", "review"])
    assert sent == [("r1", "orchestrator", "the review")] and "Sent to orchestrator" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("from stdin\n"))
    cli.main(["send", "Orchestrator"])
    assert sent[-1] == ("r1", "Orchestrator", "from stdin\n")


def test_the_session_it_runs_in_wins(monkeypatch, sent):
    monkeypatch.setattr(watches, "every", lambda: [(rec("Reviewer", "r1"), 5), (rec("Other", "o1"), 6)])
    linked("r1", "Orchestrator")
    linked("o1", "Orchestrator")
    with pytest.raises(SystemExit, match="Add --from with one of: Reviewer, Other"):
        cli.main(["send", "Orchestrator", "hi"])
    monkeypatch.setenv("CODEX_THREAD_ID", "o1")
    cli.main(["send", "Orchestrator", "hi"])
    monkeypatch.delenv("CODEX_THREAD_ID")
    cli.main(["send", "--from", "reviewer", "Orchestrator", "hi"])
    assert [s[0] for s in sent] == ["o1", "r1"]


def test_when_it_cannot_be_sent(monkeypatch, sent):
    monkeypatch.setattr(
        watches, "every", lambda: [(rec("Reviewer", "r1", allow=("read",)), 5), (rec("Gone", "g1"), None)]
    )
    linked("r1", "Orchestrator")
    linked("g1", "Orchestrator")
    with pytest.raises(SystemExit, match="No session watched here is connected to Orchestrator"):
        cli.main(["send", "Orchestrator", "hi"])
    monkeypatch.setattr(links, "ask", lambda folder, to, text: ("Not sent: not connected", False))
    monkeypatch.setattr(watches, "every", lambda: [(rec("Reviewer", "r1"), 5)])
    with pytest.raises(SystemExit):
        cli.main(["send", "Orchestrator", "hi"])
    with pytest.raises(SystemExit, match="Nothing to send"):
        cli.main(["send", "Orchestrator", " "])
