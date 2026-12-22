"""The read endpoints behind the run pages."""

from datetime import datetime, timedelta, timezone

import pytest
from test_api import H, env, ulid  # noqa: F401

from swint_server import db, prices

T0 = datetime(2026, 12, 17, 10, tzinfo=timezone.utc)


def send(c, key, run, events, agents=(), **more):
    """events: (seconds after T0, kind, agent, payload)"""
    b = {
        "run": {"id": run, "name": run, **more},
        "agents": list(agents),
        "events": [
            {"id": ulid(i), "ts": (T0 + timedelta(seconds=s)).isoformat(), "kind": k, "agent_id": a, "payload": p}
            for i, (s, k, a, p) in enumerate(events)
        ],
    }
    r = c.post("/v1/ingest", json=b, headers=H(key))
    assert r.status_code == 200, r.text


def call(model="claude-opus-5-5", **t):
    return {"model": model, **t}


def test_prices():
    t = {
        **{
            k: 0
            for k in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "cache_write_1h_tokens",
                "web_searches",
            )
        }
    }
    m = {**t, "input_tokens": 1e6}
    assert prices.cost("claude-opus-5-5", m) == 4 and prices.cost("claude-opus-5-5[1m]", m) == 4
    assert prices.cost("claude-opus-5-5", m, fast=True) == 8 and prices.cost(
        "claude-opus-5-5", m, us=True
    ) == pytest.approx(4.4)
    assert prices.cost("claude-haiku-4-5-20251001", m, us=True) == 1  # no such option on older models
    assert prices.cost("claude-haiku-5-5", m, long=True) == 0.5 and prices.cost("claude-haiku-5-5", m) == 0.1
    assert prices.cost("claude-opus-5-5", {**t, "cache_write_tokens": 2e6, "cache_write_1h_tokens": 1e6}) == 13
    assert (
        prices.cost("gpt-4o-mini-2024-07-18", m) == 0.15
        and prices.cost("gpt-4.1-mini", {**t, "output_tokens": 1e6}) == 1.6
    )
    assert prices.cost("deepseek/deepseek-v4.1-flash", m) is None  # each host has its own price
    assert (
        prices.cost("gpt-6.2-sol", {**m, "cache_write_tokens": 2e6, "cache_write_1h_tokens": 1e6}) == 9.5
        and prices.cost("gpt-6.2-sol", m, long=True) == 4
    )
    assert all(n in prices.PRICES and limit >= 100_000 for n, (limit, _) in prices.LONG_PRICES.items())
    assert prices.cost("gpt-x", m) is None and prices.cost("claude-sonnet-5", m, fast=True) is None
    assert prices.cost("text-embedding-3-small", m) == pytest.approx(0.02 * m["input_tokens"] / 1e6)
    assert prices.cost("<synthetic>", t) == 0 and prices.cost(None, m) is None
    out = {**t, "output_tokens": 1e6}
    assert (
        prices.cost("gemini-4-carbon", m) == 4
        and prices.cost("gemini-4-carbon", out) == 20
        and prices.cost("gemini-2.5-flash-lite", m) == pytest.approx(0.10)
    )
    assert prices.cost("gemini-3.1-pro-preview", m) == 2 and prices.cost("gemini-3.1-pro-preview", out, long=True) == 18
    assert prices.cost("gemini-3.8-flash", m) == 0.75 and prices.cost("gemini-3.8-flash", m, later=True) == 1.5
    assert (
        prices.cost("gemini-4-neon", {**t, "cache_write_tokens": 1e6}) == 3
        and prices.cost("gemini-4-neon", {**t, "cache_write_tokens": 1e6}, later=True) == 3.75
    )
    assert prices.cost("gemini-helium", {**t, "cache_read_tokens": 1e6}) == pytest.approx(0.075)
    for unknown in ("gemini-3.7-flash", "gemini-2.5-pro", "gemini-2.5-flash", "gemini-3.1-pro-low", "gemini-3.1-pro"):
        # not on Google's page, or a name that agy reports: no cost rather than a wrong one
        assert prices.cost(unknown, m) is None
    assert set(prices.LATER) <= set(prices.PRICES) and not set(prices.LATER) & set(prices.LONG_PRICES)


def test_agents_know_their_parent(env):
    c, k = env
    send(
        c,
        k["a"]["ingest"],
        "tree",
        [(0, "output", "main", {}), (1, "tool_call", "x", {}), (2, "tool_result", "x", {"is_error": True})],
        [{"id": "main"}, {"id": "x", "parent_id": "main", "task": "look", "spawned_by": "t1"}],
    )
    send(c, k["a"]["ingest"], "tree", [(3, "output", "x", {})], [{"id": "x"}])  # a later batch does not clear it
    r = c.get("/v1/runs/tree", headers=H(k["a"]["read"])).json()
    x = next(a for a in r["agents"] if a["id"] == "x")
    assert (x["parent_id"], x["task"], x["spawned_by"]) == ("main", "look", "t1")
    assert {"agent_id": "x", "events": 3, "tool_calls": 1, "failed": 1} in r["activity"]


def test_usage_over_time(env):
    c, k = env
    send(
        c,
        k["a"]["ingest"],
        "use",
        [
            (0, "model_call", "main", call(input_tokens=1_000_000, output_tokens=100_000)),
            # long prompt: the higher price
            (10, "model_call", "x", call("claude-haiku-5-5", cache_read_tokens=150_000)),
            (11, "model_call", "x", call("claude-haiku-5-5", cache_read_tokens=50_000)),
            (7200, "model_call", "main", call("mystery", input_tokens=10)),
            (7201, "model_call", "main", call(input_tokens="lots", output_tokens=-5, cache_read_tokens=None)),
        ],
    )
    u = c.get("/v1/runs/use/usage?points=10", headers=H(k["a"]["read"])).json()
    assert u["step_seconds"] == 900 and len(u["series"]) == 2
    first, last = u["series"]
    assert (
        first["calls"] == 3 and first["cost_usd"] == pytest.approx(6 + 0.0075 + 0.0005) and first["unpriced_calls"] == 0
    )
    assert (
        last["input_tokens"] == 10
        and last["output_tokens"] == 0
        and last["cost_usd"] == 0
        and last["unpriced_calls"] == 1
    )
    assert [(a["agent_id"], a["model"]) for a in u["agents"]][:2] == [
        ("main", "claude-opus-5-5"),
        ("x", "claude-haiku-5-5"),
    ]
    only = c.get("/v1/runs/use/usage?agent=x", headers=H(k["a"]["read"])).json()
    assert sum(s["calls"] for s in only["series"]) == 2
    runs = c.get("/v1/runs?q=use", headers=H(k["a"]["read"])).json()["runs"]
    assert next(r for r in runs if r["id"] == "use")["usage"]["cost_usd"] == pytest.approx(6.008)
    days = c.get("/v1/usage?days=366", headers=H(k["a"]["read"])).json()["days"]
    assert [d["calls"] for d in days if d["day"] == "2026-12-17"] == [5]
    assert [d["silent_calls"] for d in days if d["day"] == "2026-12-17"] == [1]
    send(c, k["a"]["ingest"], "quiet", [(0, "output", "main", {})])
    assert c.get("/v1/runs/quiet/usage", headers=H(k["a"]["read"])).json()["series"] == []


def test_cost_the_provider_reported(env):
    c, k = env
    paid = lambda usd, source="provider", model="deepseek/some-host", **more: call(
        model, input_tokens=1_000_000, cost_usd=usd, cost_source=source, **more
    )
    send(
        c,
        k["a"]["ingest"],
        "paid",
        [
            # it wins over the list price
            (0, "model_call", "main", paid(0.25)),
            (1, "model_call", "main", paid(0.5, model="claude-opus-5-5")),
            (2, "model_call", "free", paid(0)),
            (3, "model_call", "own", paid(9, "client")),
            (4, "model_call", "own", paid(9, None)),
            (5, "model_call", "odd", paid(-1)),
            (6, "model_call", "odd", paid("7")),
            (7, "model_call", "odd", paid(1e300)),
            (8, "model_call", "odd", paid(None)),
            (9, "model_call", "list", call(input_tokens=1_000_000)),
        ],
    )
    by = {}
    for u in c.get("/v1/runs/paid", headers=H(k["a"]["read"])).json()["usage"]:
        o = by.setdefault(u["agent_id"], [0, 0, 0, 0, 0])
        for i, f in enumerate(("calls", "cost_usd", "reported_usd", "reported_calls", "unpriced_calls")):
            o[i] += u[f]
    assert by == {
        "main": [2, 0.75, 0.75, 2, 0],
        "free": [1, 0, 0, 1, 0],
        "own": [2, 0, 0, 0, 2],
        "odd": [4, 0, 0, 0, 4],
        "list": [1, 4, 0, 0, 0],
    }
    u = c.get("/v1/runs/paid/usage", headers=H(k["a"]["read"])).json()["series"]
    assert sum(x["cost_usd"] for x in u) == pytest.approx(4.75) and sum(x["reported_usd"] for x in u) == pytest.approx(
        0.75
    )
    steps = c.get("/v1/runs/paid/activity", headers=H(k["a"]["read"])).json()["steps"]
    assert sum(x["reported_calls"] for x in steps) == 3


def test_calls_without_token_numbers(env):
    c, k = env
    send(
        c,
        k["a"]["ingest"],
        "silent",
        [
            (0, "model_call", "main", call()),
            (1, "model_call", "main", call("mystery")),
            (2, "model_call", "main", call(input_tokens="lots", output_tokens=-1)),
            (3, "model_call", "main", call(cost_usd=0.5, cost_source="provider")),
            (4, "model_call", "main", call("mystery", input_tokens=5)),
            (5, "model_call", "main", call(output_tokens=1_000_000)),
        ],
    )
    want = {"calls": 6, "silent_calls": 4, "costless_calls": 3, "unpriced_calls": 1, "reported_calls": 1}
    total = lambda L: {f: sum(x[f] for x in L) for f in want}
    assert total(c.get("/v1/runs/silent", headers=H(k["a"]["read"])).json()["usage"]) == want
    assert total(c.get("/v1/runs/silent/usage", headers=H(k["a"]["read"])).json()["series"]) == want
    assert total(c.get("/v1/runs/silent/activity", headers=H(k["a"]["read"])).json()["steps"]) == want


def test_activity_by_agent_and_time(env):
    c, k = env
    send(
        c,
        k["a"]["ingest"],
        "act",
        [
            (0, "tool_call", "main", {"call_id": "1", "tool": "Bash"}),
            (1, "tool_result", "main", {"call_id": "1", "is_error": True}),
            (2, "model_call", "main", call(input_tokens=1_000_000)),
            (3, "output", "x", {}),
            (4, "output", None, {}),
            (7200, "tool_result", "x", {"is_error": "true"}),
            (7201, "model_call", "x", call("mystery", output_tokens=7)),
        ],
    )
    a = c.get("/v1/runs/act/activity?points=10", headers=H(k["a"]["read"])).json()
    assert a["step_seconds"] == 900 and [
        (s["agent_id"], s["events"], s["tool_calls"], s["failed"], s["calls"]) for s in a["steps"]
    ] == [("main", 3, 1, 1, 1), ("x", 1, 0, 0, 0), (None, 1, 0, 0, 0), ("x", 2, 0, 0, 1)]
    assert a["steps"][0]["cost_usd"] == pytest.approx(4) and a["steps"][1]["cost_usd"] == 0
    assert a["steps"][3]["output_tokens"] == 7 and a["steps"][3]["unpriced_calls"] == 1
    assert c.get("/v1/runs/none/activity", headers=H(k["a"]["read"])).status_code == 404


def test_tool_calls_with_results(env):
    c, k = env
    long = "c" * 10_000  # longer than an index entry may be
    send(
        c,
        k["a"]["ingest"],
        "tools",
        [
            (0, "tool_call", "main", {"tool": "Bash", "call_id": "a", "input": {"command": "ls"}}),
            (2, "tool_result", "main", {"call_id": "a", "is_error": False, "output": "x" * 1000}),
            (3, "tool_call", "main", {"tool": "Bash", "call_id": long}),
            (4, "tool_result", "main", {"call_id": long, "is_error": True, "output": "no"}),
            (5, "tool_result", "main", {"call_id": "a", "is_error": True, "output": "a second answer is ignored"}),
            (6, "tool_call", "x", {"tool": "Read", "call_id": "b"}),
            (7, "tool_call", "x", {"tool": {"odd": 1}}),
        ],
    )
    send(c, k["a"]["ingest"], "other", [(0, "tool_result", "main", {"call_id": "b", "output": "another run's"})])

    def get(q=""):
        r = c.get(f"/v1/runs/tools/tools?{q}", headers=H(k["a"]["read"]))
        assert r.status_code == 200, r.text
        return r.json()

    r = get()
    assert [x["tool"] for x in r["calls"]] == ['{"odd": 1}', "Read", "Bash", "Bash"] and r["next"] is None
    ok = r["calls"][3]
    assert (
        ok["duration_ms"] == 2000
        and not ok["failed"]
        and len(ok["output"]) == 400
        and ok["input"] == '{"command": "ls"}'
    )
    assert r["calls"][2]["failed"] and r["calls"][1]["result_seq"] is None and r["calls"][1]["duration_ms"] is None
    bash = r["tools"][0]
    assert (bash["tool"], bash["calls"], bash["failed"], bash["unanswered"], bash["median_ms"], bash["max_ms"]) == (
        "Bash",
        2,
        1,
        0,
        1500,
        2000,
    )
    assert (
        len(get("failed=true")["calls"]) == 1
        and len(get("tool=Read")["calls"]) == 1
        and len(get("agent=x")["calls"]) == 2
    )
    page = get("limit=3")
    rest = get(f"limit=3&before={page['next']}")
    assert len(page["calls"]) == 3 and len(rest["calls"]) == 1 and rest["next"] is None and rest["tools"] is None


def test_runs_pages_and_filters(env):
    c, k = env
    for i in range(5):
        # with ties
        send(c, k["b"]["ingest"], f"page-{i}", [(i // 2, "output", "main", {})], swarm="s" if i % 2 else None)

    def get(q, code=200):
        r = c.get("/v1/runs", params=q, headers=H(k["b"]["read"]))
        assert r.status_code == code, r.text
        return r.json()

    seen, before = [], None
    while True:
        r = get({"q": "PAGE-", "limit": 2, **({"before": before} if before else {})})
        seen += [x["id"] for x in r["runs"]]
        before = r["next"]
        if not before:
            break
    assert seen == ["page-4", "page-3", "page-2", "page-1", "page-0"]
    assert [x["id"] for x in get({"swarm": "s"})["runs"]] == ["page-3", "page-1"]
    assert [x["id"] for x in get({"since": (T0 + timedelta(seconds=2)).isoformat(), "q": "page-"})["runs"]] == [
        "page-4"
    ]
    assert get({"q": "100%_"})["runs"] == [] and get({"status": "failed"})["runs"] == []
    get({"before": "yesterday"}, 422)
    get({"q": "nul\x00"})


def test_heartbeats_say_whether_the_watcher_is_there(env):
    c, k = env

    def beat(run, events=(), **more):
        r = c.post(
            "/v1/ingest",
            json={"run": {"id": run}, "events": list(events), "heartbeat": True, **more},
            headers=H(k["b"]["ingest"]),
        )
        assert r.status_code == 200, r.text

    def health(run):
        one = c.get(f"/v1/runs/{run}", headers=H(k["b"]["read"])).json()["run"]
        listed = next(
            x for x in c.get("/v1/runs", params={"q": run}, headers=H(k["b"]["read"])).json()["runs"] if x["id"] == run
        )
        assert one["health"] == listed["health"] and one["last_heartbeat_at"] == listed["last_heartbeat_at"]
        return one

    def output(at, kind="output", payload={}):
        return {"id": ulid(0), "ts": at.isoformat(), "kind": kind, "agent_id": "main", "payload": payload}

    now = datetime.now(timezone.utc)
    send(c, k["b"]["ingest"], "beat-none", [(0, "output", "main", {})])
    # never had a watcher
    assert health("beat-none")["health"] is None and health("beat-none")["last_heartbeat_at"] is None
    send(c, k["b"]["ingest"], "beat-1", [(0, "output", "main", {})])
    beat("beat-1")
    r = health("beat-1")
    assert r["health"] == "idle" and datetime.fromisoformat(r["last_event_at"]) == T0  # a heartbeat is not activity
    assert c.get("/v1/runs/beat-1", headers=H(k["b"]["read"])).json()["kinds"] == {"output": 1}  # nor an event
    order = [x["id"] for x in c.get("/v1/runs", params={"q": "beat-"}, headers=H(k["b"]["read"])).json()["runs"]]
    beat("beat-2", [output(now)])
    assert health("beat-2")["health"] == "live"
    assert [x["id"] for x in c.get("/v1/runs", params={"q": "beat-"}, headers=H(k["b"]["read"])).json()["runs"]] == [
        "beat-2",
        *order,
    ]
    for seconds, want in ((80, "live"), (100, "disconnected")):
        with db.owner_conn() as o:
            o.execute(
                "update runs set last_heartbeat_at = now() - make_interval(secs => %s) where id = 'beat-2'", (seconds,)
            )
        assert health("beat-2")["health"] == want
    send(c, k["b"]["ingest"], "beat-2", [(9, "output", "main", {})])  # an import moves no heartbeat
    assert health("beat-2")["health"] == "disconnected"
    beat("beat-2")
    assert health("beat-2")["health"] == "live"
    beat("beat-2", [{**output(now, "state", {"state": "finished"}), "agent_id": None}])
    assert health("beat-2")["health"] is None and health("beat-2")["status"] == "finished"
    assert (
        c.post("/v1/ingest", json={"run": {"id": "beat-1"}, "heartbeat": True}, headers=H(k["b"]["read"])).status_code
        == 403
    )


def test_events_from_a_time(env):
    c, k = env
    send(c, k["a"]["ingest"], "at", [(s, "output", "main", {"i": s}) for s in range(5)])

    def get(at):
        r = c.get("/v1/runs/at/events", params={"at": at, "limit": 2}, headers=H(k["a"]["read"])).json()
        return [e["payload"]["i"] for e in r["events"]]

    assert (
        get("2026-12-17T10:00:02Z") == [2, 3]
        and get("2026-12-17T10:00:02") == [2, 3]
        and get("2027-01-01T00:00:00Z") == []
    )


def test_new_reads_are_scoped(env):
    c, k = env
    send(c, k["a"]["ingest"], "mine", [(0, "model_call", "main", call(input_tokens=5))])
    for path in ("/v1/runs/mine/usage", "/v1/runs/mine/tools", "/v1/runs/mine/activity"):
        assert c.get(path, headers=H(k["a"]["read"])).status_code == 200
        assert c.get(path, headers=H(k["b"]["read"])).status_code == 404
        assert c.get(path, headers=H(k["a"]["p2_read"])).status_code == 404
        assert c.get(path, headers=H(k["a"]["ingest"])).status_code == 403
        assert c.get(path).status_code == 401
    assert c.get("/v1/project", headers=H(k["a"]["read"])).json()["name"] == "p1"
    assert c.get("/v1/usage", headers=H(k["a"]["p2_read"])).json()["days"] == []


def test_each_model_has_its_own_limit_for_long_prompts(env):
    c, k = env
    sizes = {
        "claude-haiku-5-5": (100_000, 100_001),
        "gpt-6.2-sol": (272_000, 272_001),
        "gpt-6.2-sol-2026-12-01": (272_000, 272_001),
        "claude-opus-5-5": (900_000,),
        "gpt-x": (900_000,),
    }
    calls = [call(m, cache_read_tokens=1000, input_tokens=n - 1000) for m, L in sizes.items() for n in L]
    send(c, k["a"]["ingest"], "long", [(i, "model_call", "main", x) for i, x in enumerate(calls)])
    u = c.get("/v1/runs/long/usage", headers=H(k["a"]["read"])).json()
    usd = lambda n, p: ((n - 1000) * p[0] + 1000 * p[3]) / 1e6  # noqa: E731
    P, L = prices.PRICES, prices.LONG_PRICES
    want = sum(
        usd(a, P[m]) + usd(b, L[m][1])
        for m, (a, b) in (("claude-haiku-5-5", (100_000, 100_001)), *[("gpt-6.2-sol", (272_000, 272_001))] * 2)
    )
    assert sum(x["cost_usd"] for x in u["series"]) == pytest.approx(want + usd(900_000, P["claude-opus-5-5"]))
    assert sum(x["unpriced_calls"] for x in u["series"]) == 1


def test_a_call_is_priced_by_when_it_was_made(env):
    c, k = env
    days = {
        "dec": datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc),
        "jan": datetime(2027, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
    }
    for name, at in days.items():
        b = {
            "run": {"id": f"flash-{name}", "name": name},
            "agents": [],
            "events": [
                {
                    "id": ulid(1),
                    "ts": at.isoformat(),
                    "kind": "model_call",
                    "agent_id": "main",
                    "payload": call("gemini-3.8-flash", input_tokens=1_000_000),
                }
            ],
        }
        assert c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"])).status_code == 200
    usd = {
        n: sum(x["cost_usd"] for x in c.get(f"/v1/runs/flash-{n}/usage", headers=H(k["a"]["read"])).json()["series"])
        for n in days
    }
    assert usd == {"dec": pytest.approx(0.75), "jan": pytest.approx(1.5)}
