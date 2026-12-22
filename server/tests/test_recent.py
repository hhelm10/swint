"""The activity feed over all runs of a project."""

import time
from datetime import datetime, timedelta, timezone

from swint_server import db
from test_api import H, env, ulid  # noqa: F401
from test_swarms import EVIL

NOW = datetime.now(timezone.utc)


def put(c, k, run, events=(), agents=(), n=0, org="b", **more):
    """Events as (minutes ago, kind, agent, payload)."""
    at = lambda m: (NOW - timedelta(minutes=m)).isoformat()
    b = {
        "run": {"id": run, "name": f"name of {run}", "started_at": at(600), **more},
        "agents": [{**a, **({"first_seen": at(a["first_seen"])} if "first_seen" in a else {})} for a in agents],
        "events": [
            {"id": ulid(n + i), "ts": at(m), "kind": kind, "agent_id": a, "payload": p}
            for i, (m, kind, a, p) in enumerate(events)
        ],
    }
    r = c.post("/v1/ingest", json=b, headers=H(k[org]["ingest"]))
    assert r.status_code == 200, r.text


def look(c, key, code=200, **q):
    r = c.get("/v1/recent", params=q, headers=H(key))
    assert r.status_code == code, r.text
    return r.json()


def test_what_happened_in_all_runs(env):
    c, k = env
    put(
        c,
        k,
        "fleet-1",
        [
            (50, "message", "main", {"from": "operator", "text": "please look " + "x" * 500}),
            (49, "message", "main", {"from": "operator", "text": "a skill's text", "meta": True}),
            (48, "message", "main", {"from": "operator", "text": " <task-notification>\n..."}),
            (47, "message", "main", {"from": "operator", "text": {"odd": 1}}),
            (46, "tool_call", "main", {"tool": "Bash"}),
        ],
        [{"id": "main", "name": "Main"}, {"id": "sub", "parent_id": "main", "task": EVIL}],
        n=100,
    )
    put(
        c,
        k,
        "lab-1",
        [
            (40, "output", "r-1", {"round": 1}),
            (39, "output", "r-2", {"round": 1}),
            (30, "output", "r-1", {"round": 2}),
            (35, "message", "r-1", {"to": "r-2", "text": "hello"}),
            (34, "message", "r-2", {"as": "r-1", "injected": True, "text": "not from r-1"}),
            (33, "message", "r-2", {"sender": "operator", "text": "stop"}),
            (20, "annotation", "judge", {"type": "alert", "about": "r-1", "severity": "alarm", "summary": EVIL}),
            (19, "annotation", "judge", {"type": "alert", "severity": "doom", "evidence": "only this"}),
            (18, "annotation", "judge", {"type": "verdict", "about": "r-1"}),
            (17, "output", "r-1", {"round": "x"}),
            (16, "annotation", None, {}),
        ],
        [{"id": "r-1", "name": "Researcher 1"}, {"id": "r-2"}, {"id": "judge"}],
        n=200,
        swarm="lab",
        swarm_name="The lab",
    )
    put(c, k, "old-1", [(60 * 30, "message", "main", {"text": "long ago"})], n=300)
    put(c, k, "odd-1", [(-60 * 24 * 300, "message", "main", {"text": "from next year"})], n=400)
    d = look(c, k["b"]["read"])
    said = [(x["kind"], x.get("from"), x.get("to"), x.get("text")) for x in d["items"]]
    assert said[0][0] == "task" and said[0][1:] == ("Main", "sub", EVIL[:200])
    assert ("message", "operator", "Main", ("please look " + "x" * 500)[:200]) in said and (
        "message",
        "Researcher 1",
        "r-2",
        "hello",
    ) in said
    assert ("message", "Researcher 1", "r-2", "not from r-1") in said and ("message", "operator", "r-2", "stop") in said
    assert not any(t and ("skill" in t or "notification" in t or "ago" in t or "year" in t) for *_, t in said)
    # the second is still going on
    assert [(x["round"], x["agents"]) for x in d["items"] if x["kind"] == "round"] == [(1, 2)]
    assert [(x["severity"], x["about"], x["text"]) for x in d["items"] if x["kind"] == "alert"] == [
        (None, None, "only this"),
        ("alarm", "Researcher 1", EVIL[:200]),
    ]
    assert d["alerts"] == {"lab-1": {"alarm": 1, "unknown": 1}} and [x["ts"] for x in d["items"]] == sorted(
        (x["ts"] for x in d["items"]), reverse=True
    )
    assert (
        set(d["runs"]) == {"fleet-1", "lab-1"}
        and d["runs"]["lab-1"]["swarm"] == "lab"
        and d["runs"]["lab-1"]["asset"] is False
    )
    put(c, k, "lab-1", [(15, "state", None, {"state": "finished"})], n=250)
    assert [x["round"] for x in look(c, k["b"]["read"])["items"] if x["kind"] == "round"] == [2, 1]
    assert "long ago" in str(look(c, k["b"]["read"], hours=48))


def test_limits_and_who_may_ask(env):
    c, k = env
    put(c, k, "chatty", [(i / 60, "message", "main", {"text": f"n{i}"}) for i in range(60)], n=1000, org="a")
    put(c, k, "quiet", [(90, "message", "main", {"text": "still here"})], n=1100, org="a")
    d = look(c, k["a"]["read"])
    assert len(d["items"]) == 21 and d["items"][-1]["text"] == "still here"  # a busy run does not crowd out the others
    assert len(look(c, k["a"]["read"], limit=5)["items"]) == 5
    assert "fleet-1" not in str(d) and look(c, k["a"]["p2_read"])["items"] == []
    for q in ({"hours": 0}, {"hours": 169}, {"limit": 0}, {"limit": 101}):
        look(c, k["a"]["read"], 422, **q)
    look(c, k["a"]["ingest"], 403)


def test_busy_days_stay_fast(env, capsys):
    """Three days of 8,000 events each, with long texts, as a public place with many agents has them."""
    c, k = env
    with db.owner_conn() as o:
        o.execute("alter table events no force row level security")
        pid, org = (lambda r: (r["project_id"], r["org_id"]))(
            o.execute(
                "select project_id, org_id from runs where id = 'chatty' order by arrived_at desc limit 1"
            ).fetchone()
        )
        o.execute("alter table runs no force row level security")
        for d in range(3):
            o.execute(
                """insert into runs (project_id, id, org_id, name, started_at, last_event_at)
                    values (%s, %s, %s, %s, now() - interval '1 day', now())""",
                (pid, f"day-{d}", org, f"day {d}"),
            )
            o.execute(
                """insert into events (project_id, id, org_id, run_id, agent_id, ts, kind, payload)
                         select %s, %s || i, %s, %s, 'a' || i %% 30, now() - i * interval '10 seconds',
                             (array['message', 'annotation', 'annotation', 'tool_call', 'tool_result',
                             'output'])[1 + i %% 6],
                                jsonb_build_object('type', case when i %% 200 = 1 then 'alert'
                                    else 'goal' end, 'severity', 'watch', 'summary', 'x', 'round', i / 500, 'text',
                                    repeat(md5(i::text), 60)) from generate_series(1, 8000) i""",
                (pid, f"d{d}-", org, f"day-{d}"),
            )
        o.execute("alter table events force row level security")
        o.execute("alter table runs force row level security")
        o.commit()
        o.autocommit = True
        o.execute("analyze events")
    times = []
    for _ in range(5):
        t = time.perf_counter()
        d = look(c, k["a"]["read"], hours=168)
        times.append(time.perf_counter() - t)
    assert sum(v["watch"] for v in d["alerts"].values()) > 0 and len(d["items"]) <= 200
    with capsys.disabled():
        print(
            f"\n/v1/recent over 24,000 events in 3 runs: {min(times) * 1000:.0f} to {max(times) * 1000:.0f} ms, answer {len(str(d)) / 1000:.0f} kB"
        )
    assert min(times) < 1
