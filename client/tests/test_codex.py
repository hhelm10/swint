"""Codex. The sessions in codex/ were written by Codex itself, with a stand-in for the model: new/ by 0.179.0 and old/
by 0.145.0. Left out of them: the instructions that Codex gives the model, and this machine's paths."""

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from test_claude_code import Sent

from swint import cli, codex, control, offsets, watch

HERE = Path(__file__).with_name("codex")
NEW = {
    "talk": "01a28f94-4869-7372-848e-e6d292642028",
    "fails": "01a28f94-9569-7222-8ab2-8b8db5001665",
    "tool": "01a28f94-dcf0-7961-b244-425a99c7befe",
    "fork": "01a28f95-671a-7ff2-b62b-4d2d825c7d4a",
    "team": "01a28f97-41d9-7690-8f85-b95c34aee716",
}
OLD = {
    "talk": "01a28f96-5cb3-7963-848b-290504f52d5c",
    "team": "01a28f96-7970-7c93-ab14-40d787737a77",
    "tool": "01a28f96-879a-75e0-970b-1f617326969e",
}


@pytest.fixture(params=["new"])
def home(tmp_path, monkeypatch, request):
    shutil.copytree(HERE / request.param, tmp_path / "codex")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    return tmp_path / "codex"


old = pytest.mark.parametrize("home", ["old"], indirect=True)


def path_of(home, id):
    return next(home.glob(f"sessions/*/*/*/*-{id}.jsonl"))


def sent(home, id, **more):
    t = Sent()
    codex.sync(path_of(home, id), t, log=lambda m: None, **more)
    return t


def kinds(t, agent="main"):
    return [e["kind"] for e in t.events if e["agent_id"] == agent]


def change(path, n, f):
    """Rewrites one line of a session."""
    lines = path.read_text().splitlines()
    d = json.loads(lines[n])
    f(d)
    lines[n] = json.dumps(d)
    path.write_text("\n".join(lines) + "\n")


TURN = ["message", "output", "tool_call", "model_call", "tool_result", "output", "model_call", "annotation"]
# the older format has the tokens after the result
EARLIER = ["message", "output", "tool_call", "tool_result", "model_call", "output", "model_call", "annotation"]


def test_a_session(home):
    t = sent(home, NEW["talk"])
    assert kinds(t) == [*TURN, "message", "output", "model_call", "annotation"]  # resumed once
    run, agent = t.bodies[0]["run"], t.agents["main"]
    assert (
        run["id"] == "cx-" + NEW["talk"]
        and run["config"]["harness_version"] == "0.179.0"
        and run["config"]["cwd"] == "/w"
    )
    assert (
        run["name"] == agent["name"] == "RUN echo hello from the shell"
        and agent["model"] == "gpt-stand-in"
        and agent["harness"] == "codex"
    )
    ask, _, call, used, result, *_ = [e["payload"] for e in t.events]
    assert ask == {"from": "operator", "meta": False, "text": "RUN echo hello from the shell"}
    assert (
        call["tool"] == "shell"
        and call["input"] == {"command": "echo hello from the shell"}
        and call["call_id"] == result["call_id"]
        and not result["is_error"]
    )
    # 1001, of which 400 cached
    assert (used["input_tokens"], used["cache_read_tokens"], used["output_tokens"], used["stop_reason"]) == (
        601,
        400,
        50,
        "tool_use",
    )
    assert (
        "HIDDEN" not in json.dumps(t.bodies)
        and "ENC" not in json.dumps(t.bodies)
        and "environment_context" not in json.dumps(t.bodies)
    )


@old
def test_the_older_format_gives_the_same(home):
    t = sent(home, OLD["talk"])
    assert kinds(t) == [*EARLIER, "message", "output", "model_call", "annotation"]
    calls = [e["payload"] for e in t.events if e["kind"] == "model_call"]
    assert (
        [c["stop_reason"] for c in calls] == ["tool_use", "end_turn", "end_turn"]
        and {c["model"] for c in calls} == {"gpt-stand-in"}
        and all(c["cache_read_tokens"] == 400 for c in calls)
    )
    # exit 3, which is only in the text here
    assert next(e["payload"]["is_error"] for e in t.events if e["kind"] == "tool_result")
    assert "HIDDEN" not in json.dumps(t.bodies)
    team = sent(home, OLD["team"])
    (child,) = [a for a in team.agents if a != "main"]
    assert team.agents[child]["parent_id"] == "main" and kinds(team, child) == EARLIER
    (tool,) = [e["payload"] for e in sent(home, OLD["tool"]).events if e["kind"] == "tool_result"]
    assert tool["is_error"]


def test_failures(home):
    for id, name in ((NEW["fails"], "shell"), (NEW["tool"], "mcp__toy__echo")):
        t = sent(home, id)
        assert [e["payload"]["tool"] for e in t.events if e["kind"] == "tool_call"] == [name] and [
            e["payload"]["is_error"] for e in t.events if e["kind"] == "tool_result"
        ] == [True]


def test_a_command_that_fails_after_its_result_was_given(home):
    p = path_of(home, NEW["fails"])
    lines = p.read_text().splitlines()
    i = next(i for i, x in enumerate(lines) if '"CommandExecution"' in x)
    lines.insert(i + 1, lines.pop(i))
    p.write_text("\n".join(lines) + "\n")
    change(p, i, lambda d: d["payload"].update(output="Process running with session ID 4"))
    got = [e["payload"] for e in sent(home, NEW["fails"]).events if e["kind"] == "tool_result"]
    assert (
        [x["is_error"] for x in got] == [False, True]
        and got[0]["call_id"] == got[1]["call_id"]
        and "No such file" in got[1]["output"]
    )


def test_subagents(home):
    t = sent(home, NEW["fork"])
    (child,) = [a for a in t.agents if a != "main"]
    a = t.agents[child]
    assert (
        child == "agent-01a28f95-67ba-71e3-99bf-a0fe9181c56b"
        and (a["name"], a["parent_id"], a["task"]) == ("Feynman", "main", "RUN echo from the fork")
        and a["spawned_by"]
    )
    assert kinds(t, child) == TURN  # its file begins with a copy of what its parent had done
    assert next(e["payload"]["from"] for e in t.events if e["agent_id"] == child) == "agent"
    assert [p for p in codex.sessions() if "67ba" in p.name] == []

    t = sent(home, NEW["team"])  # the newer way, where agents have names and write to each other
    (child,) = [a for a in t.agents if a != "main"]
    first = next(e["payload"] for e in t.events if e["agent_id"] == child)
    back = [e["payload"] for e in t.events if e["agent_id"] == "main" and e["kind"] == "message"][1]
    assert (
        t.agents[child]["name"] == "check_one" and first["from"] == "agent" and "encrypted by OpenAI" in first["text"]
    )
    assert (back["from"], back["via"]) == ("check_one", "subagent") and back["text"].startswith("Answer to")


def test_reading_twice_sends_nothing_twice(home):
    one, two = sent(home, NEW["fork"]), sent(home, NEW["fork"])
    ids = [e["id"] for e in one.events]
    assert ids == [e["id"] for e in two.events] and len(set(ids)) == len(ids)
    offsets = {}
    assert sent(home, NEW["talk"], offsets=offsets).events and not sent(home, NEW["talk"], offsets=offsets).events


def test_metadata(home):
    t = sent(home, NEW["talk"], capture="metadata")
    assert kinds(t)[0] == "message" and "hello" not in json.dumps(t.bodies) and t.bodies[0]["run"]["name"] is None


def test_names(home):
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("create table threads (id text, name text)")
        db.executemany("insert into threads values (?, ?)", [(NEW["talk"], "Tides"), (NEW["fails"], None)])
    db.close()
    with open(home / "session_index.jsonl", "w") as f:
        f.writelines(
            json.dumps({"id": NEW[k], "thread_name": n}) + "\n" for k, n in (("talk", "before"), ("tool", "Echo"))
        )
    paths = codex.sessions()
    assert {codex.session_of(p) for p in paths} == set(NEW.values())
    assert codex.title(path_of(home, NEW["talk"])) == "Tides" and codex.title(path_of(home, NEW["fails"])).startswith(
        "RUN ls"
    )
    for q, k in (("tides", "talk"), ("ECHO", "tool"), (NEW["fails"], "fails"), ("01a28f95", "fork")):
        assert [codex.session_of(p) for p in codex.find(q, paths)] == [NEW[k]]
    assert len(codex.find("01a28f94", paths)) == 3  # no guessing


def test_only_ids_come_out_of_file_names(home):
    day = path_of(home, NEW["talk"]).parent
    for name in (
        "rollout-2026-12-19T18-33-09-...jsonl",
        f"rollout-2026-12-19T18-33-09-..{NEW['talk']}.jsonl",
        f"rollout-{NEW['talk']}.jsonl",
    ):
        (day / name).write_text("{}\n")
        with pytest.raises(ValueError):
            codex.session_of(day / name)
    assert {codex.session_of(p) for p in codex.sessions()} == set(NEW.values())


def test_a_file_that_says_it_is_another_thread(home):
    change(path_of(home, NEW["talk"]), 0, lambda d: d["payload"].update(id="../../x"))
    with pytest.raises(codex.Unknown):
        sent(home, NEW["talk"])


@pytest.mark.parametrize(
    "more, says",
    [
        ({"cli_version": "0.130.0"}, "from 0.145.0 on"),
        ({"cli_version": "next"}, "doesn't know"),
        ({"history_mode": "sliced"}, "doesn't know"),
        ({"cli_version": None}, "doesn't know"),
    ],
)
def test_versions_it_cannot_read(home, more, says):
    change(path_of(home, NEW["talk"]), 0, lambda d: d["payload"].update(more))
    t = Sent()
    with pytest.raises(codex.Unknown, match=says):
        codex.sync(path_of(home, NEW["talk"]), t)
    assert t.bodies == []


def test_a_newer_version_is_read_as_long_as_it_looks_as_expected(home):
    p, said, t = path_of(home, NEW["talk"]), [], Sent()
    change(p, 0, lambda d: d["payload"].update(cli_version="0.181.2"))
    with open(p, "a") as f:
        f.writelines(
            json.dumps({"timestamp": "2026-12-19T19:00:00.000Z", "type": "brand_new", "payload": {}}) + "\n"
            for _ in range(2)
        )
        f.write("not json\n")
    codex.sync(p, t, log=said.append)
    assert len(t.events) == 12 and "0.181.2 is newer" in said[0] and [x for x in said if "brand_new" in x] == [said[1]]
    i = next(i for i, x in enumerate(p.read_text().splitlines()) if '"token_usage_record"' in x)
    change(p, i, lambda d: d["payload"].update(usage={"input": 5}))
    with pytest.raises(codex.Unknown, match="doesn't look as swint expects"):
        codex.sync(p, Sent(), log=said.append)


def test_a_thread_that_was_taken_back(home):
    """Codex then goes on in a new file of the same thread, which says where it left the old one."""
    p = path_of(home, NEW["talk"])
    lines = p.read_text().splitlines()
    cut = next(i for i, x in enumerate(lines) if "And a second question" in x)
    further = p.with_name(p.name.replace(".jsonl", "_01a28f99-0000-7000-8000-000000000000.jsonl"))
    further.write_text("\n".join([lines[0], *lines[cut:]]) + "\n")
    p.write_text("\n".join(lines[:cut]) + "\n")
    assert len([x for x in codex.sessions() if codex.session_of(x) == NEW["talk"]]) == 1
    t = sent(home, NEW["talk"])
    assert [e["payload"]["text"] for e in t.events if e["kind"] == "message"] == [
        "RUN echo hello from the shell",
        "And a second question",
    ] and set(t.agents) == {"main"}


def test_the_command(home, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(offsets, "OFFSETS", tmp_path / "offsets.json")
    t = Sent()
    t.url = "https://swint.example"
    monkeypatch.setattr(watch, "transport", lambda: t)
    cli.main(["-t", "codex"])
    assert "RUN echo hello" in capsys.readouterr().out
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(control, "FOLDER", tmp_path / "control")
    monkeypatch.setattr(control, "trust", lambda *a: {"project": "p", "pins": []})
    monkeypatch.setattr(control, "get", lambda *a, **k: {"commands": [], "next": 0})
    with pytest.raises(SystemExit, match="wasn't found"):  # messages need the program itself
        cli.main(["-t", "codex", NEW["talk"], "-w", "--foreground"])
    change(path_of(home, NEW["talk"]), 0, lambda d: d["payload"].update(cli_version="0.130.0"))
    with pytest.raises(SystemExit) as e:
        cli.main([NEW["talk"], "--foreground"])
    assert "Update Codex" in str(e.value) and "macOS and Windows are untested" in capsys.readouterr().out


def test_where_it_looked(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "elsewhere"))
    cli.main(["-t", "codex"])
    assert f"none of Codex, looked in {tmp_path / 'elsewhere' / 'sessions'}" in capsys.readouterr().out
