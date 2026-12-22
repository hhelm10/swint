"""Edges inside a run, as a broker reports them."""

from datetime import timedelta

import psycopg
import pytest
from test_api import H, env, key, ulid  # noqa: F401
from test_reads import T0, call
from test_swarms import EVIL, view

from swint_server import db


@pytest.fixture(scope="module")
def broker(env):  # noqa: F811
    c, k = env
    with db.owner_conn() as o:
        name = o.execute("select name from orgs where name like 'org-b-%' order by created_at desc limit 1").fetchone()[
            "name"
        ]
    return (
        c,
        k,
        key(name, "brk", "--scopes", "ingest,broker", "--project", "p1"),
        key(name, "half", "--scopes", "broker", "--project", "p1"),
    )


def edge(kind="messages", a="a", b="b", **more):
    return {"id": ulid(1), "ts": T0.isoformat(), "kind": kind, "from": a, "to": b, **more}


def send(c, k, run, edges, events=(), agents=("a", "b", "c"), **more):
    return c.post(
        "/v1/ingest",
        headers=H(k),
        json={
            "run": {"id": run, "swarm": run, **more},
            "agents": [{"id": a} for a in agents],
            "events": list(events),
            "exact_edges": edges,
        },
    )


def test_exact_edges(broker):
    c, k, key, _ = broker
    ev = [
        {"id": ulid(i), "ts": T0.isoformat(), "kind": kind, "agent_id": a, "payload": p}
        for i, (kind, a, p) in enumerate(
            [
                ("message", "a", {"to": "b", "text": "hi"}),
                ("message", "b", {"from": "a", "text": "hi"}),
                ("memory_write", "a", {"store": "notes", "key": "k", "version": "1"}),
                ("memory_read", "c", {"store": "notes", "key": "k", "version": "1"}),
            ]
        )
    ]
    E = [
        edge(evidence=ev[0]["id"], receipt=ev[1]["id"]),
        edge(evidence=ev[0]["id"], b="nobody", refused="no channel"),
        edge(refused="no channel", b="c"),
        edge("shares-store", "a", "c", store="notes", key=EVIL, version="1", evidence=ev[2]["id"], receipt=ev[3]["id"]),
        edge("forks", "a", "late"),
    ]
    for _ in range(2):  # sent again, nothing is counted twice
        r = send(c, key, "x1", E, ev)
        assert r.status_code == 200, r.text
    v = view(c, k, "x1")
    got = {(e["from"], e["to"], e["kind"], e["basis"]): e for e in v["edges"] if e["basis"] == "exact"}
    assert {n: (e["count"], e["failed"], e["received"]) for n, e in got.items()} == {
        ("x1|a", "x1|b", "messages", "exact"): (1, 0, 1),
        ("x1|a", "x1|c", "messages", "exact"): (1, 1, 0),
        ("x1|a", "x1|c", "shares-store", "exact"): (1, 0, 1),
        ("x1|a", "x1|late", "forks", "exact"): (1, 0, 0),
    }
    # refused, and to no one we know
    assert v["unplaced"]["agents"] == 1 and "x1|nobody" not in {n["node"] for n in v["nodes"]}
    assert got["x1|a", "x1|c", "messages", "exact"]["evidence"][0]["refused"] == "no channel"
    proof = got["x1|a", "x1|c", "shares-store", "exact"]["evidence"][0]
    assert (
        (proof["store"], proof["key"], proof["version"]) == ("notes", EVIL, "1")
        and proof["seq"]
        and proof["receipt_seq"]
    )
    kinds = c.get("/v1/runs/x1", headers=H(k["b"]["read"])).json()["kinds"]
    assert kinds == {"message": 2, "memory_write": 1, "memory_read": 1}
    assert view(c, k, "x1", 404, org="a")  # another organization sees nothing


def test_only_a_broker_is_exact(broker):
    c, k, key, half = broker
    r = send(c, k["b"]["ingest"], "x2", [edge()])
    assert r.status_code == 403 and view(c, k, "x2", 404)  # nothing of it was kept
    assert send(c, half, "x2", [edge()]).status_code == 403  # the scope alone does not let a key write
    assert send(c, k["b"]["ingest"], "x2", []).status_code == 200


def test_malformed_edges_are_refused(broker):
    c, k, key, _ = broker
    S = {"store": "notes", "key": "k", "version": "1"}
    for bad in (
        edge(b="a"),
        edge("observes"),
        edge("delegates"),
        edge(**S),
        edge("shares-store"),
        edge("shares-store", store="notes"),
        edge("shares-store", **S, refused="no"),
        edge(refused="no", receipt=ulid(2)),
        edge(evidence="x"),
        edge(a=""),
        edge(refused=""),
        edge(basis="exact"),
        edge(host="h"),
    ):
        assert send(c, key, "x3", [bad]).status_code == 422, bad


def test_the_table_is_append_only_and_by_tenant(broker):
    c, k, key, _ = broker
    assert send(c, key, "x4", [edge()]).status_code == 200
    with db.anon() as q:
        assert q.execute("select count(*) as n from exact_edges").fetchone()["n"] == 0
    for sql in ("update exact_edges set kind = 'forks'", "delete from exact_edges"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.anon() as q:
            q.execute(sql)


def test_nothing_is_dropped_in_silence(broker):
    """An edge between two agents, put among the edges of sessions, used to be taken and lost."""
    c, k, key, _ = broker
    wrong = {
        "run": {"id": "x5"},
        "edges": [{"id": ulid(1), "ts": T0.isoformat(), "kind": "messages", "from": "a", "to": "b"}],
    }
    assert c.post("/v1/ingest", headers=H(key), json=wrong).status_code == 422
    r = c.post("/v1/ingest", headers=H(key), json={"run": {"id": "x5"}, "links": [1], EVIL: 2})
    assert r.status_code == 200 and r.json()["ignored"] == sorted([EVIL[:64], "links"])
    assert "ignored" not in send(c, key, "x5", []).json()
    ev = {"id": ulid(2), "ts": T0.isoformat(), "kind": "output", "agent_id": "a", "payload": {"text": "kept"}, "seq": 7}
    r = c.post(
        "/v1/ingest",
        headers=H(key),
        json={
            "run": {"id": "x5", "colour": "red"},
            "agents": [{"id": "a", "mood": 1}, {"id": "b", "mood": 2}],
            "events": [ev],
            "links": [1],
        },
    )
    # taken all the same
    assert (
        r.status_code == 200
        and r.json()["ignored"] == ["links", "run.colour", "agents[].mood", "events[].seq"]
        and r.json()["inserted"] == 1
    )
    many = {"run": {"id": "x5"}, "events": [{**ev, "id": ulid(3), **{f"k{i:02d}": i for i in range(30)}}]}
    assert c.post("/v1/ingest", headers=H(key), json=many).json()["ignored"] == [
        f"events[].k{i:02d}" for i in range(20)
    ]


def test_a_replay_is_not_spending(broker):
    c, k, key, _ = broker
    R = H(k["b"]["read"])
    spent = lambda: sum(d["cost_usd"] for d in c.get("/v1/usage?days=366", headers=R).json()["days"])
    ev = lambda: [
        {
            "id": ulid(1),
            "ts": T0.isoformat(),
            "kind": "model_call",
            "agent_id": "a",
            "payload": call("gpt-4o-mini", input_tokens=1_000_000),
        }
    ]
    before = spent()
    assert send(c, key, "m1", [], ev()).status_code == 200
    assert spent() == pytest.approx(before + 0.15)
    # said later, as for a run that is already here
    assert send(c, key, "m1", [], mode="replay", replay_of="rec").status_code == 200
    assert send(c, key, "m1", []).status_code == 200  # and it stays so
    assert spent() == pytest.approx(before)
    v, run = view(c, k, "m1"), c.get("/v1/runs/m1", headers=R).json()["run"]
    assert (run["mode"], run["replay_of"], v["runs"][0]["mode"]) == ("replay", "rec", "replay")
    assert v["totals"]["cost_usd"] == v["totals"]["not_spent_usd"] == pytest.approx(0.15)
    assert next(r for r in c.get("/v1/runs?q=m1", headers=R).json()["runs"] if r["id"] == "m1")["mode"] == "replay"
    assert (
        send(c, key, "m2", [], mode="pretend").status_code == 422 and view(c, k, "x1")["totals"]["not_spent_usd"] == 0
    )


def test_messages_along_each_channel_by_round(broker):
    """How a map at a moment knows who had written to whom. An edge belongs to the round its event names, or else to
    the one under way."""
    c, k, key, _ = broker
    at = lambda s: (T0 + timedelta(seconds=s)).isoformat()  # noqa: E731
    ev = [
        {"id": ulid(i), "ts": at(s), "kind": kind, "agent_id": a, "payload": p}
        for i, (s, kind, a, p) in enumerate(
            [
                (1, "message", "a", {"to": "b", "text": "x", "round": 1}),
                (2, "output", "a", {"round": 1, "title": "t"}),
                (3, "message", "a", {"to": "b", "text": "x", "round": 2}),
                (9, "output", "a", {"round": 2, "title": "t"}),
            ]
        )
    ]
    E = [
        {**edge(evidence=ev[0]["id"]), "ts": at(1)},
        {**edge(evidence=ev[2]["id"]), "ts": at(3)},
        {**edge(evidence=ev[2]["id"]), "ts": at(3)},
        {**edge(a="b", b="c"), "ts": at(10)},
        {**edge("forks", "a", "c"), "ts": at(3)},
    ]
    assert send(c, key, "r1", E, ev).status_code == 200
    v = c.get("/v1/swarm/rounds", params={"id": "r1"}, headers=H(k["b"]["read"])).json()
    assert sorted(v["links"]) == [[0, "r1|a", "r1|b", 1, 0], [1, "r1|a", "r1|b", 2, 0], [1, "r1|b", "r1|c", 1, 0]]
    w = c.get("/v1/swarm/activity", params={"id": "r1"}, headers=H(k["b"]["read"])).json()
    # the same in steps of time
    assert {
        way: sum(x[3] for x in w["links"] if (x[1], x[2]) == way) for way in {(x[1], x[2]) for x in w["links"]}
    } == {("r1|a", "r1|b"): 3, ("r1|b", "r1|c"): 1}
    assert sum(n for _, n in w["messages"]) == 4
    late = {**edge(evidence=ulid(90)), "ts": at(90000)}
    assert (
        send(
            c,
            key,
            "r1",
            [late],
            [
                {
                    "id": ulid(90),
                    "ts": at(90000),
                    "kind": "message",
                    "agent_id": "a",
                    "payload": {"to": "b", "text": "x"},
                }
            ],
        ).status_code
        == 200
    )
    w = c.get("/v1/swarm/activity", params={"id": "r1", "range": "hour"}, headers=H(k["b"]["read"])).json()
    assert (
        [x[1:] for x in w["links"]] == [["r1|a", "r1|b", 1, 0]]
        and sorted(w["before"]["links"]) == [["r1|a", "r1|b", 3, 0], ["r1|b", "r1|c", 1, 0]]
        and w["before"]["messages"] == 4
    )
