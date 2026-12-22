"""`swint edge`: which swarm, the console's link with the edge filled in, and waiting for a watch on this machine."""

import json
import urllib.parse

import pytest
from swint import cli, control, edge, watches

LINK = "https://themarc.ai/console/s/k7mq-3xtp"


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(edge, "WAIT", 0.01)


def rec(name, run, swarm="fleet", allow=("read", "message", "connect"), key="ab12 cd34"):
    return {
        "name": name,
        "run": run,
        "kind": "claude-code",
        "session": run[3:],
        "swarm": swarm,
        "allow": list(allow),
        "key": key,
    }


@pytest.fixture
def here(monkeypatch):
    records = [(rec("Orchestrator", "cc-o1"), 10)]
    monkeypatch.setattr(watches, "every", lambda: records)
    monkeypatch.setattr(edge, "console_link", lambda swarm: LINK if swarm == "fleet" else f"x/swarms/{swarm}")
    monkeypatch.setattr(edge.login, "at_a_screen", lambda: False)
    return records


def asked(out):
    url = next(x for x in out.splitlines() if x.startswith("https://"))
    assert url.startswith(LINK + "?")
    return dict(urllib.parse.parse_qsl(url.split("?", 1)[1]))


def links(session, now):
    (control.FOLDER / session).mkdir(parents=True, exist_ok=True)
    (control.FOLDER / session / "links.json").write_text(json.dumps({"links": now}))


def test_an_edge_with_one_side_here_waits_for_its_watch(here, monkeypatch, capsys):
    links("o1", [])
    reads = []

    def later(seconds):  # the console connects the two while the person is on the page
        reads.append(seconds)
        links("o1", [{"run": "cc-r1", "name": "Reviewer", "in": True, "out": True}])
        return ""

    monkeypatch.setattr(edge.terminal.Keys, "read", lambda self, s: later(s))
    cli.main(["edge", "Orchestrator", "Reviewer"])
    out = capsys.readouterr().out
    assert asked(out) == {"edge": "add", "from": "Orchestrator", "to": "Reviewer", "ways": "both"}
    assert "Add the edge Orchestrator ↔ Reviewer" in out and "Orchestrator's key: ab12 cd34" in out
    assert out.rstrip().endswith("✓ Connected") and reads


def test_one_way_and_removing(here, monkeypatch, no_wait, capsys):
    links("o1", [{"run": "cc-r1", "name": "Reviewer", "in": False, "out": True}])
    monkeypatch.setattr(edge.tools, "steps", lambda kind, session: (["Added swint's tools"], ["Restart it"]))
    cli.main(["edge", "-o", "orchestrator", "Reviewer"])  # it is there already
    out = capsys.readouterr().out
    assert "orchestrator and Reviewer are already connected." in out
    assert "✓ Orchestrator: Added swint's tools\n○ Orchestrator: Restart it" in out  # but it may lack the tools
    cli.main(["edge", "Orchestrator", "Reviewer"])  # both ways is more than there is
    out = capsys.readouterr().out
    assert asked(out)["ways"] == "both" and "○ Not confirmed yet" in out


def test_removing_through_the_watch_here(here, monkeypatch, capsys):
    """Taking an edge away needs no console: the watch here is asked, and removes it at swint too."""
    links("o1", [{"run": "cc-r1", "name": "Reviewer", "in": True, "out": True}])
    asked_for = []

    def watch(seconds):  # the watch takes the request and removes the edge
        f = control.FOLDER / "o1" / "leave.json"
        if f.exists():
            asked_for.append(json.loads(f.read_text()))
            f.unlink()
            links("o1", [])

    monkeypatch.setattr(edge.time, "sleep", watch)
    monkeypatch.setattr(edge, "swarm_of", lambda a, here: pytest.fail("swint is not asked"))
    cli.main(["edge", "-r", "Reviewer", "Orchestrator"])  # the watch here is the target
    out = capsys.readouterr().out
    assert asked_for == [{"run": "cc-r1"}] and out == "✓ Removed the edge between Reviewer and Orchestrator\n"
    cli.main(["edge", "-r", "Orchestrator", "Reviewer"])
    assert capsys.readouterr().out == "Orchestrator and Reviewer are not connected.\n"
    links("o1", [{"run": "cc-r1", "name": "Reviewer", "in": True, "out": True}])
    monkeypatch.setattr(edge, "LEAVE", 0.01)
    monkeypatch.setattr(edge.time, "sleep", lambda s: None)  # a watch that doesn't take it
    cli.main(["edge", "-r", "Orchestrator", "Reviewer"])
    assert "○ Orchestrator's watch hasn't removed it yet" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="Leave out -o"):
        cli.main(["edge", "-r", "-o", "a", "b"])


def test_which_swarm(here, monkeypatch, no_wait, capsys):
    here.append((rec("Elsewhere", "cc-e1", swarm="other"), 11))
    with pytest.raises(SystemExit, match="different swarms"):
        cli.main(["edge", "Orchestrator", "Elsewhere"])
    asks = []

    class T:
        def ask(self, path, body):
            asks.append(body["name"])
            return {"ids": ["fleet"]} if body["name"] in ("Fleet", "k7mq-3xtp") else {"ids": [], "new": "x"}

    monkeypatch.setattr(edge, "transport", T)
    cli.main(["edge", "-s", "k7mq-3xtp", "Orchestrator", "Reviewer"])  # it agrees with the watch here
    assert asks == ["k7mq-3xtp"] and asked(capsys.readouterr().out)["to"] == "Reviewer"
    with pytest.raises(SystemExit, match="Orchestrator isn't in Mine"):
        monkeypatch.setattr(T, "ask", lambda self, p, b: {"ids": ["mine"]})
        cli.main(["edge", "-s", "Mine", "Orchestrator", "Reviewer"])
    monkeypatch.setattr(T, "ask", lambda self, p, b: {"ids": [], "new": "nope"})
    with pytest.raises(SystemExit, match="No single swarm is called Nope"):
        cli.main(["edge", "-s", "Nope", "A", "B"])  # never a new one
    monkeypatch.setattr(edge, "connected", lambda: [{"id": "fleet", "name": "Fleet"}])
    cli.main(["edge", "A", "B"])  # neither is here, and the machine knows one swarm
    assert asked(capsys.readouterr().out)["from"] == "A"
    monkeypatch.setattr(edge, "connected", lambda: [{"id": "fleet"}, {"id": "other"}])
    monkeypatch.setattr(edge.menu, "interactive", lambda: False)
    with pytest.raises(SystemExit, match="Give the swarm with -s SWARM_NAME"):
        cli.main(["edge", "A", "B"])


def test_what_can_not_be_connected(here, no_wait):
    here.append((rec("Reader", "cc-x1", allow=("read",)), 12))
    with pytest.raises(SystemExit, match="Reader's watch doesn't allow connections. Start it again with -w."):
        cli.main(["edge", "Orchestrator", "Reader"])
    with pytest.raises(SystemExit, match="can't be connected with itself"):
        cli.main(["edge", "Orchestrator", "cc-o1"])
    here.append((rec("Loose", "cc-l1", swarm=None), 13))
    with pytest.raises(SystemExit, match="Loose isn't in a swarm"):
        cli.main(["edge", "Loose", "Orchestrator"])
