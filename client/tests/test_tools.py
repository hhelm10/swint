"""swint's MCP server, added to Codex when an agent may be connected with others."""

import shlex
import subprocess

import pytest
from swint import tools


@pytest.fixture(autouse=True)
def the_real_steps(monkeypatch):
    monkeypatch.setattr(tools, "steps", STEPS)


STEPS = tools.steps


def fake(monkeypatch, there=False, works=True):
    ran = []

    def run(args, **k):
        ran.append(args)
        ok = there if args[1:3] == ["mcp", "get"] else works
        return subprocess.CompletedProcess(args, 0 if ok else 1)

    monkeypatch.setattr(tools.subprocess, "run", run)
    monkeypatch.setattr(tools, "which", lambda program: f"/bin/{program}")
    return ran


def test_codex(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    ran = fake(monkeypatch)
    done, todo = tools.steps("codex", "t-1")
    assert done == ["Added swint's tools to Codex, so it can write to other agents."]
    assert ran[-1][:4] == ["/bin/codex", "mcp", "add", "swint"] and "codex resume t-1" in todo[0]
    (tmp_path / "config.toml").write_text('model = "x"\n\n[mcp_servers.swint]\ncommand = "swint"\n')
    ran = fake(monkeypatch)
    assert tools.steps("codex", "t-1") == ([], []) and ran == []


def test_by_hand_and_others(monkeypatch):
    monkeypatch.setattr(tools, "which", lambda program: None)
    said = tools.steps("codex", "t-1")
    (todo,) = said[1]
    assert said[0] == [] and todo.startswith("To let it write") and "codex mcp add swint -- " in todo
    fake(monkeypatch, works=False)  # it was refused
    assert "codex mcp add" in tools.steps("codex", "t-1")[1][0]
    for other in ("claude-code", "antigravity"):  # these use swint send
        assert tools.steps(other, "x") == ([], [])


def test_a_path_with_spaces_stays_one_word(monkeypatch, tmp_path):
    place = tmp_path / "My Tools" / "bin"
    place.mkdir(parents=True)
    (place / "swint").write_text("")
    monkeypatch.setattr(tools.sys, "executable", str(place / "python"))
    monkeypatch.setattr(tools, "which", lambda program: None)
    _, line = tools.add_for("codex")
    assert shlex.split(line)[-2:] == [str(place / "swint"), "mcp"]
