"""What monitors and judges inside a swarm reported."""

from test_api import H, batch, env, key, ulid  # noqa: F401
from test_swarms import EVIL, put


def look(c, k, id, code=200, org="b"):
    r = c.get("/v1/swarm/findings", params={"id": id}, headers=H(k[org]["read"]))
    assert r.status_code == code, r.text
    return r.json()


def test_alerts_with_their_decisions_verdicts_and_actions(env):
    c, k = env
    say = lambda s, by, type, **p: (s, "annotation", by, {"type": type, **p})
    events = [
        say(1, "referee", "verdict", about="r-1", verdict="needs work", issue="thin", advice="prove it"),
        say(2, "referee", "verdict", about="r-1", verdict="dead end", issue=EVIL),
        say(3, "referee", "verdict", about="r-2", verdict="needs work"),
        say(
            4,
            "monitor",
            "alert",
            about="r-1",
            plugins=["marc.dead-end", 7],
            evidence="like D1",
            round=3,
            severity="alarm",
            dead=["D1"],
        ),
        say(5, "monitor", "alert", about="r-2", plugins="sink", evidence="x" * 5000, severity="apocalypse"),
        say(6, "monitor", "alert", about="somebody else"),
        (
            8,
            "action_receipt",
            "operator",
            {
                "op": "reallocate",
                "target": "r-1",
                "by": "model reviewer",
                "reason": "no way",
                "enforcement": "cooperative",
            },
        ),
        say(9, "monitor", "alarm", about="r-1"),
    ]
    ids = put(
        c, k, "lab-1", events, agents=[{"id": a} for a in ("r-1", "r-2", "monitor", "referee", "operator")], swarm="lab"
    )
    moved = ulid(51)
    decide = lambda i, action: {
        "id": moved if i == 51 else ulid(i),
        "ts": "2026-01-01T00:00:00Z",
        "kind": "annotation",
        "agent_id": "gate",
        "parent_id": ids[3],
        "payload": {"type": "decision", "about": "r-1", "action": action, "reason": "because"},
    }
    assert (
        c.post(
            "/v1/ingest",
            json={
                "run": {"id": "lab-1"},
                "events": [
                    decide(50, "continue"),
                    decide(51, "reallocate"),
                    {
                        "id": ulid(52),
                        "ts": "2026-01-01T00:00:01Z",
                        "kind": "action_receipt",
                        "agent_id": "operator",
                        "parent_id": moved,
                        "payload": {"op": "pause", "target": "r-1"},
                    },
                ],
            },
            headers=H(k["b"]["ingest"]),
        ).status_code
        == 200
    )
    put(c, k, "other-run", [say(4, "monitor", "alert", about="r-1")], agents=[{"id": "r-1"}], swarm="elsewhere")

    v = look(c, k, "lab")
    assert v["totals"] == {
        "alerts": 3,
        "waiting": 2,
        "decisions": {"reallocate": 1},
        "actions": {"reallocate": 1, "pause": 1},
        "verdicts": {"needs work": 2, "dead end": 1},
    }
    a = {x["about"]: x for x in v["alerts"]}
    assert [x["about"] for x in v["alerts"]] == ["somebody else", "r-2", "r-1"]
    # the last decision counts
    assert (
        a["r-1"]["decision"]["action"] == "reallocate"
        and a["r-1"]["decision"]["by"] == "gate"
        and a["r-2"]["decision"] is None
    )
    assert (
        a["r-1"]["plugins"],
        a["r-1"]["severity"],
        a["r-1"]["round"],
        a["r-1"]["refers_to"],
        a["r-1"]["by"],
        a["r-1"]["node"],
    ) == (["marc.dead-end"], "alarm", "3", ["D1"], "monitor", "lab-1|r-1")
    assert a["r-2"]["plugins"] == [] and a["r-2"]["severity"] is None and len(a["r-2"]["evidence"]) == 2000
    assert a["somebody else"]["node"] is None  # named, but no agent of this run
    acts = {x["op"]: x for x in v["actions"]}
    # it names no decision, so nothing is guessed
    assert (acts["reallocate"]["node"], acts["reallocate"]["by"], acts["reallocate"]["alert_seq"]) == (
        "lab-1|r-1",
        "model reviewer",
        None,
    )
    assert acts["pause"]["alert_seq"] == a["r-1"]["seq"]  # through the decision it names
    last = {x["about"]: x for x in v["verdicts"]}
    assert (
        last["r-1"]["verdict"] == "dead end"
        and last["r-1"]["issue"] == EVIL
        and last["r-1"]["counts"] == {"needs work": 1, "dead end": 1}
    )

    assert look(c, k, "elsewhere")["totals"]["alerts"] == 1
    look(c, k, "lab", 404, "a")  # another organization's swarm
    look(c, k, "none", 404)
    assert c.get("/v1/swarm/findings", params={"id": "lab"}, headers=H(k["b"]["ingest"])).status_code == 403
    # open: received in the last 7 days, for somebody to look at, and not decided; an unknown severity counts
    assert [(x["about"], x["open"], x["in_window"], x["dismissed"]) for x in v["alerts"]] == [
        ("somebody else", True, True, False),
        ("r-2", True, True, False),
        ("r-1", False, True, False),
    ]
    assert len({x["group"] for x in v["alerts"]}) == 3
    put(c, k, "quiet-run", swarm="quiet")
    quiet = look(c, k, "quiet")
    assert quiet.pop("as_of") > quiet.pop("since")
    assert quiet == {
        "alerts": [],
        "actions": [],
        "verdicts": [],
        "totals": {"alerts": 0, "waiting": 0, "decisions": {}, "actions": {}, "verdicts": {}},
    }


def test_what_a_person_decides_on_comes_as_it_was_sent(env):
    """The console signs the id, the summary and the actions of an alert, so they must be exactly those of the event."""
    c, k = env
    b, said = batch("asks", 1), "Copies D1 <b>\u00e9 " + "x" * 980
    alert = {
        **b["events"][0],
        "id": ulid(7),
        "kind": "annotation",
        "payload": {
            "type": "alert",
            "about": "main",
            "severity": "alarm",
            "summary": said,
            "actions": ["allow", "stop"],
        },
    }
    odd = {
        **alert,
        "id": ulid(8),
        "payload": {"type": "alert", "about": "main", "summary": {"a": 1}, "actions": "stop"},
    }
    arrived = {
        **alert,
        "id": ulid(9),
        "kind": "action_receipt",
        "payload": {"command": ulid(10), "status": "delivered", "reason": None},
    }
    acted = {**arrived, "id": ulid(11), "payload": {"op": "stop", "target": "main", "command": ulid(10)}}
    b["run"]["swarm"], b["events"] = "asks", [alert, odd, arrived, acted]
    assert c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"])).status_code == 200
    f = c.get("/v1/swarm/findings?id=asks", headers=H(k["a"]["read"])).json()
    got = {a["id"]: a for a in f["alerts"]}
    assert (got[alert["id"]]["summary"], got[alert["id"]]["actions"]) == (said, ["allow", "stop"]) and got[odd["id"]][
        "actions"
    ] == []
    assert [a["op"] for a in f["actions"]] == ["stop"] and f["totals"]["actions"] == {"stop": 1}
