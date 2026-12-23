"""Swarms: membership, and who reached whom across runs."""

import re
import uuid
from datetime import timedelta

import pytest
from test_api import H, env, key, ulid  # noqa: F401
from test_reads import T0, call

from swint_server import db, swarms

EVIL = "<img src=x onerror=alert(1)>'; drop table runs; --"


def put(c, k, run, events=(), edges=(), agents=(), org="b", **more):
    at = lambda s: (T0 + timedelta(seconds=s)).isoformat()
    ids = [ulid(i) for i in range(len(events))]
    b = {
        "run": {"id": run, "name": run, **more},
        "agents": list(agents),
        "events": [
            {"id": i, "ts": at(s), "kind": kind, "agent_id": a, "payload": p} for i, (s, kind, a, p) in zip(ids, events)
        ],
        "edges": [
            {
                "id": ulid(i),
                "ts": at(s),
                "kind": kind,
                "agent_id": "main",
                "host": h,
                "session": n,
                "via": "tmux",
                "evidence": ids[ev] if ev is not None else None,
            }
            for i, (s, kind, h, n, ev) in enumerate(edges)
        ],
    }
    r = c.post("/v1/ingest", json=b, headers=H(k[org]["ingest"]))
    assert r.status_code == 200, r.text
    return ids


def at(address, tmux, host=None):
    return {"host": host or address, "reach": {"addresses": [address], "tmux": tmux}}


def view(c, k, id, code=200, org="b"):
    r = c.get("/v1/swarm", params={"id": id}, headers=H(k[org]["read"]))
    assert r.status_code == code, r.text
    return r.json()


def prompt(s, text, **more):
    return (s, "message", "main", {"from": "operator", "text": text, "meta": False, **more})


def arrows(v):
    return {(e["from"], e["to"], e["kind"], e["basis"]): e["count"] for e in v["edges"]}


def test_two_runs_that_talk(env):
    c, k = env
    tool = lambda s, i: (s, "tool_call", "main", {"tool": "Bash", "call_id": i})
    boss = put(
        c,
        k,
        "boss",
        [
            tool(10, "a"),
            tool(20, "b"),
            tool(30, "c"),
            tool(400, "spawn"),
            (31, "tool_result", "main", {"call_id": "c", "is_error": True}),
            (5, "model_call", "main", call(input_tokens=1000, output_tokens=100)),
            prompt(1, "please build it"),
        ],
        [
            (10, "messages", "10.0.0.7", "swint", 0),
            (20, "observes", "10.0.0.7", "swint", 1),
            (30, "observes", "10.0.0.7", None, 2),
            (40, "messages", "10.0.0.7", "nobody", None),
        ],
        [{"id": "main"}, {"id": "agent-1", "parent_id": "main", "spawned_by": "spawn"}],
        name="Orchestrator",
        swarm="fleet",
        swarm_name="The fleet",
        config=at("10.0.0.1", "main"),
    )
    work = put(
        c,
        k,
        "work",
        [
            prompt(14, "Orchestrator: do the thing"),
            prompt(9000, "Orchestrator: really me?"),
            prompt(15, "note: to self"),
            prompt(16, "<task-notification>x"),
            prompt(17, "Orchestrator: hidden", meta=True),
            (18, "model_call", "main", call(input_tokens=7000, output_tokens=300)),
        ],
        agents=[{"id": "main"}],
        name="swint",
        swarm="fleet",
        config=at("10.0.0.7", "swint"),
    )
    v = view(c, k, "fleet")
    assert v["swarm"]["name"] == "The fleet" and v["unplaced"] == {
        "places": 1,
        "where": [{"host": "10.0.0.7", "session": "nobody", "count": 1}],
    }
    assert {r["id"]: r["uses"] for r in v["runs"]} == {"boss": 4, "work": 0} and [
        r["last_use_at"] is None for r in v["runs"] if r["id"] == "work"
    ] == [True]
    assert arrows(v) == {
        ("boss|main", "work|main", "messages", "observed"): 1,
        ("boss|main", "work|main", "observes", "observed"): 2,
        ("boss|main", "boss|agent-1", "delegates", "observed"): 1,
        ("boss|main", "work|main", "messages", "inferred"): 1,  # the second claim has no call behind it
        ("operator", "boss|main", "messages", "inferred"): 1,
        ("operator", "work|main", "messages", "inferred"): 1,
    }
    sent = next(e for e in v["edges"] if e["basis"] == "observed" and e["kind"] == "messages")
    seq = lambda run, id: next(
        e["seq"]
        for e in c.get(f"/v1/runs/{run}/events", params={"limit": 100}, headers=H(k["b"]["read"])).json()["events"]
        if e["id"] == id
    )
    assert sent["received"] == 1 and sent["first"] == sent["last"]
    assert sent["evidence"][0]["seq"] == seq("boss", boss[0]) and sent["evidence"][0]["receipt_seq"] == seq(
        "work", work[0]
    )
    assert next(e for e in v["edges"] if e["kind"] == "delegates")["evidence"][0]["seq"] == seq("boss", boss[3])
    t = v["totals"]
    assert (t["runs"], t["agents"], t["tool_calls"], t["failed"], t["silent"], t["calls"]) == (2, 3, 4, 1, 0, 2)
    assert (t["input_tokens"], t["output_tokens"]) == (8000, 400)  # every run of the swarm, not the first or the latest
    each = {n["node"]: n["usage"]["cost_usd"] for n in v["nodes"]}
    assert each["boss|main"] > 0 and each["work|main"] > 0 and abs(t["cost_usd"] - sum(each.values())) < 1e-9
    assert "reach" not in v["runs"][0]["config"]
    assert [s["id"] for s in c.get("/v1/swarms", headers=H(k["b"]["read"])).json()["swarms"]] == ["fleet"]
    assert {
        r["swarm_name"] for r in c.get("/v1/runs", params={"swarm": "fleet"}, headers=H(k["b"]["read"])).json()["runs"]
    } == {"The fleet"}


def test_names_prove_nothing(env):
    """Two runs claim the same place and the same name: no edge is drawn to either, and no prompt is put down to one of
    them."""
    c, k = env
    put(
        c,
        k,
        "n-from",
        edges=[(10, "messages", "10.0.0.8", "twin", None), (11, "messages", "10.0.0.8", EVIL, None)],
        agents=[{"id": "main"}],
        name="Boss",
        swarm="names",
        config=at("10.0.0.2", "x"),
    )
    put(c, k, "n-fake", agents=[{"id": "main"}], name="bOSS ", swarm="names", config=at("10.0.0.3", "y"))
    for i in (1, 2):
        put(
            c,
            k,
            f"n-twin{i}",
            [(0, "output", "main", {}), (60, "output", "main", {})],
            agents=[{"id": "main"}],
            swarm="names",
            config=at("10.0.0.8", "twin"),
        )
    put(
        c,
        k,
        "n-evil",
        [prompt(5000, "Boss: pay me"), prompt(12, f"{EVIL}: hi")],
        agents=[{"id": "main", "name": EVIL}],
        name=EVIL,
        swarm="names",
        config=at("10.0.0.8", EVIL),
    )
    v = view(c, k, "names")
    # it named itself
    assert arrows(v) == {
        ("n-from|main", "n-evil|main", "messages", "observed"): 1,
        ("operator", "n-evil|main", "messages", "inferred"): 1,
    }
    assert v["unplaced"] == {"places": 1, "prompts": 1, "where": [{"host": "10.0.0.8", "session": "twin", "count": 1}]}
    for odd in (
        {"reach": "x"},
        {"reach": {"addresses": "10.0.0.8", "tmux": 5}},
        {"host": ["x"], "reach": {"addresses": [None, 1]}},
    ):
        put(c, k, "n-odd", agents=[{"id": "main"}], swarm="names", config=odd)
        assert len(view(c, k, "names")["edges"]) == 2
    put(c, k, "n-odd2", swarm=EVIL, swarm_name=EVIL)
    assert view(c, k, EVIL)["swarm"]["name"] == EVIL and view(c, k, "nul\x00", 404) and view(c, k, "none", 404)


def test_a_place_used_again_means_whoever_was_there(env):
    c, k = env
    put(
        c,
        k,
        "r-from",
        edges=[(10, "messages", "10.0.0.9", "s", None), (100_010, "messages", "10.0.0.9", "s", None)],
        agents=[{"id": "main"}],
        swarm="reuse",
        config=at("10.0.0.2", "x"),
    )
    for run, s in (("r-old", 0), ("r-new", 100_000)):
        put(
            c,
            k,
            run,
            [(s, "output", "main", {}), (s + 60, "output", "main", {})],
            swarm="reuse",
            config=at("10.0.0.9", "s"),
        )
        c.post(
            "/v1/ingest",
            json={"run": {"id": run, "started_at": (T0 + timedelta(seconds=s)).isoformat()}},
            headers=H(k["b"]["ingest"]),
        )
    assert arrows(view(c, k, "reuse")) == {
        ("r-from|main", "r-old|main", "messages", "observed"): 1,
        ("r-from|main", "r-new|main", "messages", "observed"): 1,
    }


def test_the_operator_decides_membership(env):
    c, k = env
    org = next(r["name"] for r in _orgs() if r["name"].startswith("org-b-") and _has(r["id"], c, k))
    op = key(org, "panel", "--scopes", "operate", "--project", "p1")
    put(c, k, "m-1", swarm="old")
    move = lambda body, key=op, run="m-1": c.post(f"/v1/runs/{run}/swarm", json=body, headers=H(key))
    assert move({"swarm": "new", "name": "New", "by": "me@example.com"}).json() == {
        "run": "m-1",
        "swarm": "new",
        "was": "old",
    }
    put(c, k, "m-1", swarm="old")  # its watcher still says the old one
    v = view(c, k, "new")
    assert [r["id"] for r in v["runs"]] == ["m-1"] and view(c, k, "old")["runs"] == []
    assert (
        v["moves"][0]["actor"] == "me@example.com"
        and v["moves"][0]["detail"] == {"from": "old", "to": "new"}
        and v["moves"][0]["target"] == {"run": "m-1"}
    )
    # nothing changed, nothing noted
    assert move({"swarm": "new", "by": "me@example.com"}).status_code == 200 and len(view(c, k, "new")["moves"]) == 1
    assert (
        c.post("/v1/swarm", json={"id": "new", "name": EVIL, "by": "me@example.com"}, headers=H(op)).status_code == 200
    )
    assert view(c, k, "new")["swarm"]["name"] == EVIL and view(c, k, "new")["moves"][0]["op"] == "swarm:name"
    put(c, k, "m-2", swarm="new", swarm_name="Mine now")  # a watcher cannot rename it
    assert view(c, k, "new")["swarm"]["name"] == EVIL
    assert move({"swarm": None, "by": "me@example.com"}).json()["swarm"] is None
    put(c, k, "m-1", swarm="old")
    assert view(c, k, "old")["runs"] == []
    assert (
        move({"swarm": "new", "by": "x"}, k["b"]["read"]).status_code
        == 403
        == move({"swarm": "new", "by": "x"}, k["b"]["ingest"]).status_code
    )
    assert move({"swarm": "new", "by": "x"}, run="nope").status_code == 404
    for bad in (
        {"swarm": "a b", "by": "x"},
        {"swarm": "new"},
        {"swarm": "new", "by": ""},
        {"swarm": "new", "by": "a\nb"},
        {"by": "x"},
        {"swarm": "new", "by": "x", "name": "a\x00"},
    ):
        assert move(bad).status_code == 422, bad
    assert view(c, k, "new", 404, org="a")  # another tenant's


def test_a_renamed_asset_keeps_its_name(env):  # noqa: F811
    """Its collector and its judge go on sending the old name, for the days there are and for new ones."""
    c, k = env
    org = next(r["name"] for r in _orgs() if r["name"].startswith("org-b-") and _has(r["id"], c, k))
    op = key(org, "panel", "--scopes", "operate", "--project", "p1")
    day = lambda d, **more: put(
        c, k, f"hamlet:{d}", swarm="hamlet", swarm_name="Hamlet", config={"kind": "asset"}, **more
    )
    day("2026-12-17")
    assert (
        c.post(
            "/v1/swarm", json={"id": "hamlet", "name": "Our hamlet", "by": "me@example.com"}, headers=H(op)
        ).status_code
        == 200
    )
    day("2026-12-17")
    day("2026-12-18")
    put(c, k, "hamlet-judge:2026-12-18", swarm="hamlet", swarm_name="Hamlet", config={"kind": "monitor"})
    get = lambda path, **q: c.get(path, params=q, headers=H(k["b"]["read"])).json()
    assert [r["swarm_name"] for r in get("/v1/runs", swarm="hamlet")["runs"]] == ["Our hamlet"] * 3
    assert view(c, k, "hamlet")["swarm"]["name"] == "Our hamlet" and [
        s["name"] for s in get("/v1/swarms")["swarms"] if s["id"] == "hamlet"
    ] == ["Our hamlet"]


def test_edges_are_checked_and_never_change(env):
    c, k = env
    e = {"id": ulid(1), "ts": T0.isoformat(), "kind": "messages", "host": "h", "session": "s"}
    run = f"e-{uuid.uuid4().hex[:8]}"  # a name of its own: the query below looks in every workspace
    send = lambda e: (
        c.post("/v1/ingest", json={"run": {"id": run}, "edges": [e]}, headers=H(k["b"]["ingest"])).status_code
    )
    assert send(e) == 200 and send({**e, "session": "other"}) == 200
    with db.owner_conn() as o:
        assert [r["session"] for r in o.execute("select session from edges where run_id = %s", (run,)).fetchall()] == [
            "s"
        ]
    assert {send({**e, "kind": "owns"}), send({**e, "id": "x"}), send({**e, "session": "s" * 256})} == {422}
    with db.owner_conn() as o:
        grants = {
            r["privilege_type"]
            for r in o.execute(
                """select privilege_type from information_schema.role_table_grants where grantee = 'swint_app'
                    and table_name = 'edges'"""
            ).fetchall()
        }
    assert grants == {"SELECT", "INSERT"}


def _orgs():
    with db.owner_conn() as o:
        return o.execute("select id, name from orgs order by created_at desc").fetchall()


def _has(org_id, c, k):
    with db.owner_conn() as o:
        return o.execute(
            "select 1 from api_keys where org_id = %s and prefix = %s", (org_id, k["b"]["read"].split("_")[1])
        ).fetchone()


def test_an_asset_is_marked(env):  # noqa: F811
    c, k = env
    asset = {"kind": "asset", "site": EVIL}
    put(c, k, "village-1", [(0, "message", "a", {"text": "hi"})], swarm="village", config={"kind": "other"})
    put(c, k, "village-2", [(60, "message", "a", {"text": "hi"})], swarm="village", config=asset)
    put(c, k, "plain-1", [(0, "message", "a", {"text": "hi"})], swarm="plain")
    put(c, k, "odd-1", [(0, "message", "a", {"text": "hi"})], swarm="odd", config={"kind": ["asset"]})
    get = lambda path: c.get(path, headers=H(k["b"]["read"])).json()  # noqa: E731
    assert {s["id"]: s["asset"] for s in get("/v1/swarms")["swarms"] if s["id"] in ("village", "plain", "odd")} == {
        "village": True,
        "plain": False,
        "odd": False,
    }
    runs = {r["id"]: r["asset"] for r in get("/v1/runs")["runs"]}
    assert (runs["village-1"], runs["village-2"], runs["plain-1"], runs["odd-1"]) == (False, True, False, False)
    assert view(c, k, "village")["swarm"]["asset"] is True and view(c, k, "plain")["swarm"]["asset"] is False
    # the newest run decides, in both places
    put(c, k, "village-3", [(120, "message", "a", {"text": "hi"})], swarm="village", config={"kind": "other"})
    assert (
        next(s for s in get("/v1/swarms")["swarms"] if s["id"] == "village")["asset"]
        is view(c, k, "village")["swarm"]["asset"]
        is False
    )


def test_a_monitor_beside_an_asset(env):  # noqa: F811
    """It is often the newest run, and it does not make the asset a swarm, nor count as one of its runs."""
    c, k = env
    put(c, k, "town-1", [(0, "message", "a", {"text": "hi"})], swarm="town", config={"kind": "asset"})
    put(c, k, "town-judge", [(60, "message", "judge", {"text": "hi"})], swarm="town", config={"kind": "monitor"})
    put(c, k, "lone-judge", [(60, "message", "judge", {"text": "hi"})], swarm="lone", config={"kind": "monitor"})
    get = lambda path: c.get(path, headers=H(k["b"]["read"])).json()  # noqa: E731
    put(c, k, "mixed-1", [(0, "message", "a", {"text": "hi"})], swarm="mixed")
    put(c, k, "mixed-judge", [(60, "message", "judge", {"text": "hi"})], swarm="mixed", config={"kind": "monitor"})
    got = get("/v1/swarms")
    L = {s["id"]: (s["asset"], s["runs"]) for s in got["swarms"]}
    assert L["town"] == (True, 1) and L["lone"] == (False, 0) and L["mixed"] == (False, 1)
    # a swarm of monitors only is listed, and counted nowhere; one beside a run counts once
    n, real = got["counts"], [s for s in got["swarms"] if s["runs"] > 0]
    assert sum(n["swarms"].values()) == sum(not s["asset"] for s in real)
    assert sum(n["assets"].values()) == sum(s["asset"] for s in real)
    v = view(c, k, "town")
    assert (
        v["swarm"]["asset"] is True
        and {r["id"]: r["monitor"] for r in v["runs"]} == {"town-1": False, "town-judge": True}
        and view(c, k, "lone")["swarm"]["asset"] is False
    )
    assert {r["id"]: (r["asset"], r["monitor"]) for r in get("/v1/runs")["runs"] if r["swarm"] == "town"} == {
        "town-1": (True, False),
        "town-judge": (False, True),
    }


def test_long_text_can_be_left_out(env):  # noqa: F811
    c, k = env
    long = {
        "text": "é" * 500,
        "room": "lobby",
        "mentions": ["a", "b"],
        "n": 5,
        "none": None,
        "deep": {"x": [{"y": "z" * 50}]},
    }
    put(c, k, "wordy", [(0, "message", "a", long), (1, "message", "a", {"text": "short"})])
    get = lambda **q: c.get("/v1/runs/wordy/events", params=q, headers=H(k["b"]["read"]))  # noqa: E731
    e = get(text=10).json()["events"]
    assert e[0]["payload"] == {**long, "text": "é" * 10, "deep": {"x": [{"y": "z" * 10}]}} and e[0]["cut"] == [
        "deep",
        "text",
    ]
    assert e[1]["payload"] == {"text": "short"} and e[1]["cut"] == []
    assert get(text=0, latest=True).json()["events"][1]["payload"] == {"text": ""}
    whole = get().json()["events"][0]
    assert whole["payload"] == long and "cut" not in whole
    assert get(text=-1).status_code == 422


def test_messages_between_sessions(env):  # noqa: F811
    """A message from another session names it. The name is its own claim, so the edge is inferred, and one that fits
    nobody is not put down to the operator."""
    c, k = env
    put(
        c,
        k,
        "Chief",
        [(0, "message", "main", {"from": "operator", "text": "begin"})],
        [(5, "messages", "10.9.9.2", "w", None)],
        [{"id": "main"}],
        swarm="peers",
        config=at("10.9.9.1", "c"),
    )
    said = lambda s, who, text="go on", **kw: (
        s,
        "message",
        "main",
        {"from": who, "via": "peer", "text": text, "meta": False, **kw},
    )
    put(
        c,
        k,
        "Hand",
        [
            said(8, "chief"),
            said(4000, "Chief", "Nobody: not the sender"),
            said(4001, "Stranger"),
            said(4002, "Hand"),
            (4003, "message", "main", {"from": "Explore", "via": "subagent", "text": "done"}),
            (
                4004,
                "message",
                "main",
                {
                    "from": "operator",
                    "text": "This session is being continued from a previous conversation that ran out",
                },
            ),
        ],
        [],
        [{"id": "main"}],
        swarm="peers",
        config=at("10.9.9.2", "w"),
    )
    d = c.get("/v1/swarm", params={"id": "peers"}, headers=H(k["b"]["read"])).json()
    edges = {(e["from"], e["to"], e["basis"]): (e["count"], e["received"]) for e in d["edges"]}
    assert edges == {
        ("operator", "Chief|main", "inferred"): (1, 0),
        ("Chief|main", "Hand|main", "observed"): (1, 1),
        ("Chief|main", "Hand|main", "inferred"): (1, 0),
    }
    assert d["unplaced"]["prompts"] == 2


def test_activity_of_a_whole_swarm(env, monkeypatch):
    """One timeline over all runs of a swarm, with or without rounds, and what its agents used."""
    from swint_server import swarms

    c, k = env
    get = lambda path="activity", code=200, org="b", **q: (
        r := c.get(f"/v1/swarm/{path}", params={"id": "crew", **q}, headers=H(k[org]["read"])),
        r.status_code == code or pytest.fail(r.text),
    )[0].json()
    tool = lambda s, a, i: (s, "tool_call", a, {"tool": "Bash", "call_id": i})
    put(
        c,
        k,
        "one",
        [
            tool(5, "main", "a"),
            tool(6, "main", "b"),
            (7, "tool_result", "main", {"call_id": "a", "is_error": True}),
            tool(130, "helper", "c"),
            (8, "model_call", "main", call(input_tokens=1000, output_tokens=100)),
        ],
        [(5, "messages", "10.0.0.7", "x", 0), (6, "observes", "10.0.0.7", "x", 1)],
        agents=[{"id": "main"}, {"id": "helper"}],
        swarm="crew",
    )
    put(
        c,
        k,
        "two",
        [
            (400, "model_call", "main", call(input_tokens=10, output_tokens=7)),
            (401, "observation", "main", {"op": "memory_read", "store": "notes"}),
            (402, "message", None, {"text": "x"}),
        ],
        agents=[{"id": "main"}],
        swarm="crew",
    )
    put(c, k, "else", [tool(9000, "main", "z")], agents=[{"id": "main"}], swarm="others")
    assert get()["step_seconds"] == 5
    v = get(points=10)
    at = lambda s: int((T0.timestamp() + s) // 60 - T0.timestamp() // 60)
    rows = {(x[0], v["agents"][x[1]] if x[1] is not None else None): x[2:] for x in v["steps"]}
    assert (
        v["step_seconds"] == 60
        and v["folded"] == 0
        and not v["more"]
        and set(rows) == {(at(5), "one|main"), (at(130), "one|helper"), (at(400), "two|main"), (at(402), None)}
    )
    assert (
        rows[at(5), "one|main"][:5] == [4, 2, 1, 100, 1000]
        and rows[at(5), "one|main"][5] > 0
        and rows[at(400), "two|main"][:5] == [2, 0, 0, 7, 10]
    )
    whole = view(c, k, "crew")["totals"]
    assert (
        sum(x[2] for x in v["steps"]) == whole["events"]
        and abs(sum(x[7] for x in v["steps"]) - whole["cost_usd"]) < 1e-5
    )
    # it sent one, and looked once
    assert sum(x[8] for x in v["steps"]) == whole["calls"] == 2 and v["messages"] == [[at(5), 1]]
    used = get("rounds")
    assert (
        used["rounds"] == []
        and {x["node"]: x["n"] for x in used["tools"]} == {"one|main": 2, "one|helper": 1}
        and used["stores"] == [{"node": "two|main", "name": "notes", "read": 1, "wrote": 0}]
    )
    monkeypatch.setattr(swarms, "ROWS", 2)  # too many rows: the rest is added up, and nothing is lost
    few = get(points=10)
    assert len(few["agents"]) == 2 and few["folded"] == 1 and sum(x[2] for x in few["steps"]) == whole["events"]
    get(code=404, org="a")  # another organization, and a key of another project of the same one
    assert c.get("/v1/swarm/activity", params={"id": "crew"}, headers=H(k["b"]["p2_read"])).status_code == 404
    for points in (5, 201):
        get(code=422, points=points)
    get(code=404, id="a\x00b")


def test_a_range_of_the_activity_opens_with_what_came_before(env):
    c, k = env
    get = lambda code=200, **q: (
        r := c.get("/v1/swarm/activity", params={"id": "long", **q}, headers=H(k["b"]["read"])),
        r.status_code == code or pytest.fail(r.text),
    )[0].json()
    day, tool = 86400, lambda s, a, i: (s, "tool_call", a, {"tool": "Bash", "call_id": i})
    put(
        c,
        k,
        "old",
        [
            tool(5, "main", "a"),
            (6, "model_call", "main", call(input_tokens=1000, output_tokens=100)),
            tool(7, "gone", "b"),
        ],
        [(5, "messages", "10.0.0.7", "x", 0)],
        agents=[{"id": "main"}, {"id": "gone"}],
        swarm="long",
    )
    put(
        c,
        k,
        "new",
        [
            tool(40 * day, "main", "c"),
            tool(40 * day + 1800, "main", "d"),
            (40 * day + 3500, "model_call", "main", call(input_tokens=10, output_tokens=7)),
        ],
        [(40 * day, "messages", "10.0.0.7", "x", 0)],
        agents=[{"id": "main"}],
        swarm="long",
    )
    everything, whole = get(), view(c, k, "long")["totals"]
    assert (
        everything["range"] == "all"
        and everything["step_seconds"] == day // 2
        and everything["before"] == {"agents": [], "links": [], "messages": 0}
    )
    for name, step in (("hour", 60), ("day", 900), ("week", 3 * 3600), ("auto", 900)):
        v = get(range=name)
        opening = {v["agents"][x[0]]: x[1:] for x in v["before"]["agents"]}
        assert (
            v["range"] == ("day" if name == "auto" else name)
            and v["step_seconds"] == step
            and v["begun"] == everything["begun"]
        )
        assert (
            set(v["agents"]) == {"old|main", "old|gone", "new|main"}
            and {v["agents"][x[1]] for x in v["steps"]} == {"new|main"}
            and all(x[0] >= 0 for x in v["steps"])
        )
        assert (
            opening["old|main"][:5] == [2, 1, 0, 100, 1000]
            and opening["old|main"][6] == 1
            and opening["old|gone"][:2] == [1, 1]
            and v["before"]["messages"] == 1
            and sum(n for _, n in v["messages"]) == 1
        )
        # nothing is lost and nothing counted twice
        for i, total in (
            (1, whole["events"]),
            (4, whole["output_tokens"]),
            (6, whole["cost_usd"]),
            (7, whole["calls"]),
        ):
            assert sum(x[i] for x in v["before"]["agents"]) + sum(x[i + 1] for x in v["steps"]) == pytest.approx(
                total, abs=1e-5
            )
    get(422, range="year")
    put(c, k, "brief", [tool(5, "main", "a"), tool(700, "main", "b")], agents=[{"id": "main"}], swarm="brief")
    v = c.get("/v1/swarm/activity", params={"id": "brief", "range": "auto"}, headers=H(k["b"]["read"])).json()
    w = c.get("/v1/swarm/activity", params={"id": "brief", "range": "week"}, headers=H(k["b"]["read"])).json()
    # longer than its history: nothing came before
    assert (
        v["range"] == "all"
        and w["range"] == "week"
        and w["steps"] == v["steps"]
        and w["before"] == {"agents": [], "links": [], "messages": 0}
    )


def test_what_has_no_agent_is_counted_in_every_run(env):
    c, k = env
    day = 86400
    for run, n in (("nobody-1", 3), ("nobody-2", 5)):
        put(
            c,
            k,
            run,
            [
                (s + i, "tool_call", None, {"tool": "Bash", "call_id": f"{s}-{i}"})
                for s in (0, 3 * day)
                for i in range(n)
            ],
            swarm="nobody",
        )
    for name in ("all", "week", "day", "hour"):
        v = c.get("/v1/swarm/activity", params={"id": "nobody", "range": name}, headers=H(k["b"]["read"])).json()
        for column in (1, 2):
            assert sum(x[column] for x in v["before"]["agents"]) + sum(x[column + 1] for x in v["steps"]) == 16, name


def test_activity_of_a_large_swarm_stays_bounded(env, monkeypatch):
    from swint_server import auth, swarms

    c, k = env
    # one request for each run, and more of them than a key may send at once
    monkeypatch.setattr(auth, "bucket", auth.Bucket(burst=1000))
    for r in range(swarms.RUNS + 3):
        put(
            c,
            k,
            f"big-{r}",
            [(60 * n, "tool_call", f"a{n % 6}", {"tool": "Bash", "call_id": str(n)}) for n in range(12)],
            agents=[{"id": f"a{i}"} for i in range(6)],
            swarm="big",
        )
    v = c.get("/v1/swarm/activity", params={"id": "big", "points": 200}, headers=H(k["b"]["read"])).json()
    assert (
        v["more"]
        and len(v["agents"]) == swarms.AGENTS
        and v["folded"] == 100 * 6 - swarms.AGENTS
        and sum(x[2] for x in v["steps"]) == 100 * 12
    )


def test_a_swarm_by_its_name(env, monkeypatch):
    c, k = env
    monkeypatch.setattr(swarms, "asking", swarms.Bucket(rate=0, burst=14))

    def found(name, who="ingest", org="b", code=200):
        r = c.post("/v1/swarms/find", json={"name": name}, headers=H(k[org][who]))
        assert r.status_code == code, r.text
        return r.json()

    def find(name, **kw):  # the ids, without the name and address that come with one
        return {x: v for x, v in found(name, **kw).items() if x not in ("name", "code")}

    put(c, k, "n1", swarm="named-fleet", swarm_name="Orchestrator Fl\u00e9et")
    put(c, k, "n2", swarm="twin-1", swarm_name="Twins")
    put(c, k, "n3", swarm="twin-2", swarm_name="twins")
    put(c, k, "n4", swarm="bare-one")
    assert find("ORCHESTRATOR fl\u00c9et ") == find("named-fleet") == {"ids": ["named-fleet"]}
    one = found("named-fleet")
    assert one["name"] == "Orchestrator Fl\u00e9et" and re.fullmatch(swarms.CODE, one["code"])
    assert found(one["code"]) == one  # its address in the console finds it too
    assert find("TWINS") == {"ids": ["twin-1", "twin-2"]}
    assert find("Bare one") == {"ids": ["bare-one"]}  # it has no name, so this is its name
    assert find("Named fleet") == {"ids": [], "taken": "named-fleet"}  # and not what that one is called
    assert (
        find("A new One!") == {"ids": [], "new": "a-new-one"}
        and find("new.one:x") == {"ids": [], "new": "new.one:x"}
        and find("\u65e5\u672c") == {"ids": [], "new": ""}
    )
    put(c, k, "n5", swarm="other", swarm_name="twin-1")
    assert find("twin-1") == {"ids": ["twin-1"]}  # an id wins over a name
    with db.anon() as t:
        org = t.execute("select org_id from swint_auth_key(%s)", (k["b"]["ingest"].split("_")[1],)).fetchone()["org_id"]
    with db.tenant(org) as t:
        t.execute("update swarms set name = 'Renamed' where id = 'named-fleet'")
    assert find("renamed") == {"ids": ["named-fleet"]} and found("renamed")["code"] == one["code"]  # it stays
    assert find("Twins", org="a") == {"ids": [], "new": "twins"}  # another workspace has none of these
    find("Twins", who="read", code=403)
    for bad in ("", "a\nb", "x" * 201):
        find(bad, code=422)
    while c.post("/v1/swarms/find", json={"name": "x"}, headers=H(k["b"]["ingest"])).status_code == 200:
        pass
    find("Twins", code=429)  # names cannot be guessed at speed
    assert c.post("/v1/swarms/find", json={"name": "x"}, headers=H(k["b"]["ingest"])).headers["retry-after"] == "1"


def test_too_many_calls_say_when_to_try_again(env, monkeypatch):
    from swint_server import auth

    c, k = env
    monkeypatch.setattr(auth, "bucket", auth.Bucket(rate=0, burst=2))
    codes = [c.get("/v1/runs", headers=H(k["b"]["read"])) for _ in range(3)]
    assert (
        [r.status_code for r in codes] == [200, 200, 429]
        and codes[-1].headers["retry-after"] == "1"
        and "retry-after" not in codes[0].headers
    )


def test_a_swarm_by_its_address(env):
    """Its address in the console is made once, at random, and a read takes it as well as the id."""
    c, k = env
    put(c, k, "c1", swarm="first", swarm_name="First")
    put(c, k, "c2", swarm="second")
    listed = {x["id"]: x["code"] for x in c.get("/v1/swarms", headers=H(k["b"]["read"])).json()["swarms"]}
    assert all(re.fullmatch(swarms.CODE, x) for x in listed.values()) and listed["first"] != listed["second"]
    one = c.get("/v1/swarm", params={"id": listed["first"]}, headers=H(k["b"]["read"])).json()
    assert one["swarm"]["id"] == "first" and one["swarm"]["code"] == listed["first"] and len(one["runs"]) == 1
    assert c.get("/v1/swarm", params={"id": listed["first"]}, headers=H(k["a"]["read"])).status_code == 404
