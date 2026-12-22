"""Who an agent's shell commands reached, and what the watcher says about the session's swarm."""

import json

import pytest
from test_claude_code import Sent, said, session, write

from swint import cli, claude_code
from swint.claude_code import Session, sync
from swint.edges import aliases, of_command

A = "11111111-2222-3333-4444-555555555555"
SEND = (
    """ssh -o BatchMode=yes me@10.0.0.17 'tmux send-keys -t "=swint:" -l "hello"; sleep 1; """
    """tmux send-keys -t "=swint:" Enter'"""
)


@pytest.mark.parametrize(
    "command,want",
    [
        (SEND, [("messages", "10.0.0.17", "swint", "tmux send-keys")]),  # the Enter is not a second message
        (
            'H=10.0.0.7; ssh u@$H "tmux capture-pane -p -t swint:0.0 | tail"',
            [("observes", "10.0.0.7", "swint", "tmux capture-pane")],
        ),
        ("X=$(timeout 10 ssh box tmux capturep -pt swint)", [("observes", "box", "swint", "tmux capturep")]),
        (
            "cat note | ssh box 'tmux load-buffer - && tmux paste-buffer -t swint'",
            [("messages", "box", "swint", "tmux paste-buffer")],
        ),
        (
            "ssh box 'bash -s' <<'EOF'\ntmux send-keys -t swint 'it is'\nEOF",
            [("messages", "box", "swint", "tmux send-keys")],
        ),
        ("ssh box uptime", [("observes", "box", None, "ssh")]),
        ("ssh alias -p 22 uptime", [("observes", "10.0.0.9", None, "ssh")]),
        (
            "tmux send-keys -t other hi; tmux capture-pane -p -t other",
            [("messages", None, "other", "tmux send-keys"), ("observes", None, "other", "tmux capture-pane")],
        ),
        # nothing reached, or nothing sure
        ("for s in a b; do tmux capture-pane -p -t $s; done", []),
        ("tmux send-keys -t %3 hi", []),
        ("tmux send-keys -t swint Enter", []),
        ("ssh -O exit box", []),
        ("cat > note <<EOF\ntmux send-keys -t swint hi\nEOF", []),
        ("echo tmux send-keys -t swint hi", []),
        ("# ssh box uptime", []),
        ("ssh box 'unclosed", []),
        ("ssh $(cat hosts) uptime", []),
        ("ssh " * 5000, None),
        ("$(" * 3000 + "ssh box", None),
        ("tmux " + "'" * 9999, None),
        (None, []),
        ({"a": "tmux"}, []),
        ("ssh", []),
        ("tmux", []),
    ],
)
def test_commands(command, want):
    got = of_command(command, {"alias": "10.0.0.9"})
    assert want is None or got == want


@pytest.mark.parametrize(
    "name",
    [
        "<img src=x onerror=alert(1)>",
        "a b",
        "'; drop table runs; --",
        "\u202egnp",
        "x" * 5000,
        "../../etc",
        "{{7*7}}",
        "名前",
        "=",
        "-t",
    ],
)
def test_hostile_session_names_are_only_text(name):
    quoted = "'" + name.replace("'", "'\\''") + "'"
    got = of_command(f"tmux send-keys -t {quoted} hi", {})
    assert len(got) <= 1 and all(g[2] and len(g[2]) <= 200 and g[2] in name for g in got)


def test_many_targets_are_capped():
    assert len(of_command(";".join(f"tmux send-keys -t s{i} hi" for i in range(500)), {})) == 20


def test_ssh_aliases(tmp_path):
    f = tmp_path / "config"
    f.write_text(
        'Host worker w1\n  HostName 10.0.0.9\nHost *\n  HostName nowhere\nMatch exec "touch /tmp/x"\n  HostName evil\n'
    )
    assert aliases(f) == {"worker": "10.0.0.9", "w1": "10.0.0.9"} and aliases(tmp_path / "none") == {}


def bash(i, command, call, agent=None):
    d = said(f"b{i}", i, "x", agent=agent) if agent else said(f"b{i}", i, "x")
    d.update(
        type="assistant",
        message={
            "id": f"m{i}",
            "model": "m",
            "content": [{"type": "tool_use", "id": call, "name": "Bash", "input": {"command": command}}],
        },
    )
    return d


def result(i, call, error=False):
    return {
        **said(f"r{i}", i, "x"),
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": "ok", "is_error": error}]},
    }


def test_edges_come_with_their_evidence_and_again_after_a_restart(tmp_path):
    main, _ = session(tmp_path)
    write(
        main,
        bash(40, SEND, "c1"),
        result(41, "c1"),
        bash(42, "ssh box uptime", "c2"),
        result(43, "c2", True),
        bash(44, SEND, "c3"),
    )
    offsets, t = {}, Sent()
    sync(main, t, offsets=offsets, log=str)
    edges = [e for b in t.bodies for e in b.get("edges", [])]
    # c3 has no result yet
    assert [(e["kind"], e["host"], e["session"], e["failed"]) for e in edges] == [
        ("messages", "10.0.0.17", "swint", False),
        ("observes", "box", None, True),
    ]
    calls = {e["id"] for e in t.events if e["kind"] == "tool_call"}
    assert all(e["evidence"] in calls and e["agent_id"] == "main" for e in edges)
    again = Sent()
    sync(main, again, offsets=offsets, log=str)
    assert again.events == [] and [e["id"] for b in again.bodies for e in b["edges"]] == [e["id"] for e in edges]
    quiet = Sent()
    sync(main, quiet, capture="metadata", log=str)
    assert quiet.events and not any(b.get("edges") for b in quiet.bodies)  # only lengths may leave


def test_a_secret_in_a_target_is_redacted():
    s, key = Session(host="h"), "ghp_" + "a" * 36
    s.line(bash(1, f"tmux send-keys -t {key} hi", "c"))
    s.line(result(2, "c"))
    assert len(s.edges) == 1 and key not in json.dumps(s.edges)


def test_reach(tmp_path):
    (tmp_path / "1.json").write_text(json.dumps({"sessionId": A, "tmux": "swint:@0.%0"}))
    (tmp_path / "2.json").write_text("[broken")
    (tmp_path / "3.json").write_text(json.dumps({"sessionId": "other", "tmux": "no:@1.%1"}))
    r = claude_code.reach(A, tmp_path)
    assert r["tmux"] == "swint" and all(not a.startswith("127.") for a in r["addresses"])
    assert "tmux" not in claude_code.reach("none", tmp_path)


def test_swarm_goes_with_the_run(tmp_path):
    main, _ = session(tmp_path)
    t = Sent()
    sync(main, t, log=str, swarm="orchestrator-fleet", swarm_name="Orchestrator fleet")
    assert (
        t.bodies[0]["run"]["swarm"] == "orchestrator-fleet" and t.bodies[0]["run"]["swarm_name"] == "Orchestrator fleet"
    )
    t = Sent()
    sync(main, t, log=str)
    assert "swarm" not in t.bodies[0]["run"]
    for bad in ("", "  ", "a\nb", "x" * 201):
        with pytest.raises(SystemExit):
            cli.main(["-t", "claude", "x", "--swarm", bad])
