"""What agents did, counted from events: for swarms with and without rounds, and only where the source can tell."""

import threading
from concurrent.futures import ThreadPoolExecutor

from test_api import H, env, key, ulid  # noqa: F401
from test_swarms import EVIL, put

N, C, I, S, F, L, Q = 1, 2, 4, 8, 16, 32, 64
LONG = "All of the tests pass and the branch is pushed now, run 41"
say = lambda s, a, text, **p: (s, "output", a, {"text": text, **p})
ask = lambda s, a, text="go on", **p: (s, "message", a, {"from": "operator", "text": text, **p})
end = lambda s, a, why="end_turn", **p: (
    s,
    "model_call",
    a,
    {"model": "m", "input_tokens": 1, "output_tokens": 5, "stop_reason": why, **p},
)
tool = lambda s, a, i, name="Bash", cmd="pytest -q", **p: (
    s,
    "tool_call",
    a,
    {"tool": name, "call_id": i, "input": {"command": cmd} if cmd else {"chars": 9}, **p},
)
done = lambda s, a, i, bad=False: (s, "tool_result", a, {"call_id": i, "is_error": bad})


def look(c, k, id, path="activity", **q):
    r = c.get(f"/v1/swarm/{path}", params={"id": id, "behavior": True, **q}, headers=H(k["b"]["read"]))
    assert r.status_code == 200, r.text
    b = r.json()["behavior"]
    return b and {
        **b,
        "by": {a["node"]: a for a in b["agents"]},
        "bits": sorted((b["agents"][a]["node"], k, bits) for k, a, _, bits in b["turns"]),
    }


def test_a_coding_session_by_its_turns(env):
    c, k = env
    put(
        c,
        k,
        "code-1",
        [
            ask(0, "main"),
            end(5, "main", "tool_use"),
            tool(5, "main", "a"),
            ask(6, "main", "and hurry"),
            done(9, "main", "a", True),
            tool(10, "main", "b", cmd="pytest -x"),
            done(12, "main", "b", True),
            tool(13, "main", "c", cmd="git status"),
            done(14, "main", "c"),
            # one turn: it was still at work at 6. The last failed test was not run again
            end(20, "main"),
            say(20, "main", LONG),
            # word for word
            ask(100, "main"),
            end(110, "main"),
            say(110, "main", LONG.upper().replace("IS PUSHED", "is   pushed")),
            ask(200, "main"),
            end(210, "main"),
            say(210, "main", LONG.replace("41", "42")),
            # cut off, and nothing came of it
            ask(300, "main"),
            end(310, "main", "max_tokens"),
            # too short to say anything
            ask(400, "main"),
            end(410, "main"),
            say(410, "main", "Yes."),
            ask(500, "main"),
            end(510, "main"),
            say(510, "main", "Yes."),
            ask(600, "main"),  # not over yet
            say(30, "sub", "A report of the subagent, which had no message before it"),
        ],
        agents=[{"id": "main", "harness": "claude-code"}, {"id": "sub"}],
        swarm="code",
    )
    b = look(c, k, "code", points=200)
    at = {s: s // 5 for s in (0, 100, 200, 300)}
    assert b["bits"] == [
        ("code-1|main", at[0], L),
        ("code-1|main", at[100], S),
        ("code-1|main", at[200], F),
        ("code-1|main", at[300], N + C),
    ]
    m, s = b["by"]["code-1|main"], b["by"]["code-1|sub"]
    assert (
        m["turns"],
        m["no_output"],
        m["cut_off"],
        m["no_output_cut_off"],
        m["cut_off_inferred"],
        m["same_text"],
        m["same_form"],
        m["not_retried"],
    ) == (7, 1, 1, 1, 0, 1, 1, 1)
    assert (
        m["silent"] is None
        and m["not_reported"] == ["silent"]
        and m["silence"] == "silent"
        and sum(n for _, _, n in b["began"]) == 8
    )
    assert s["not_reported"] == ["cut_off", "not_retried", "silent"] and s["same_text"] == 0 and s["cut_off"] is None
    assert (
        look(c, k, "code", "rounds") is None
        and "behavior" not in c.get("/v1/swarm/activity", params={"id": "code"}, headers=H(k["b"]["read"])).json()
    )


def test_what_a_source_cannot_tell_is_not_zero(env):
    c, k = env
    put(
        c,
        k,
        "meta-1",
        [
            ask(0, "main", {"chars": 4}),
            tool(1, "main", "a", cmd=None),
            done(2, "main", "a", True),
            tool(3, "main", "b", "Read", None),
            done(4, "main", "b", True),
            say(5, "main", {"chars": 300}),
            ask(9, "main", {"chars": 4}),
            say(10, "main", {"chars": 300}),
        ],
        agents=[{"id": "main", "harness": "claude-code"}],
        swarm="dark",
    )
    put(
        c,
        k,
        "oc-1",
        [
            ask(0, "main", {"length": "1-50"}),
            (1, "model_call", "main", {"model": "m"}),
            tool(2, "main", "a", "web", None),
            done(2, "main", "a", True),
            ask(9, "main", {"length": "1-50"}),
            (10, "model_call", "main", {"model": "m"}),
            say(10, "main", {"length": "51-200"}),
            ask(20, "main"),
        ],
        agents=[{"id": "main", "harness": "openclaw"}],
        swarm="dark",
    )
    goal = lambda s, a, g: (s, "annotation", a, {"type": "goal", "goal": g})
    put(
        c,
        k,
        "zoo-1",
        [
            goal(0, "x", "one"),
            goal(5, "x", "one"),
            goal(9, "x", "two"),
            (10, "message", "x", {"text": EVIL}),
            goal(20, "x", "three"),
            tool(21, "x", "q", "web", None),
            done(22, "x", "q", True),
        ],
        agents=[{"id": "x"}],
        swarm="dark",
        config={"kind": "asset"},
    )
    put(
        c,
        k,
        "eye-1",
        [say(0, "judge", LONG), say(1, "judge", LONG)],
        agents=[{"id": "judge"}],
        swarm="dark",
        config={"kind": "monitor"},
    )
    b = look(c, k, "dark")
    d, o, z = b["by"]["meta-1|main"], b["by"]["oc-1|main"], b["by"]["zoo-1|x"]
    assert set(b["by"]) == {"meta-1|main", "oc-1|main", "zoo-1|x"}
    assert d["not_reported"] == ["cut_off", "same_text", "same_form", "silent"] and (
        d["no_output"],
        d["not_retried"],
        d["failed_unknown"],
        d["same_text"],
    ) == (0, 1, 1, None)
    assert (
        o["not_reported"] == ["no_output", "cut_off", "same_text", "same_form", "silent"]
        and o["silence"] == "nothing reported"
        and o["not_retried"] == 1
    )
    assert (
        z["not_reported"] == ["no_output", "cut_off", "not_retried", "silent"]
        and z["turns"] == 3
        and z["silence"] == "nothing reported"
    )


def test_silence_while_others_work(env):
    c, k = env
    M = 60
    steady = lambda a, until: [(s, "output", a, {"text": f"{a} step {s}"}) for s in range(30, until, 240)]
    # its own gaps: ten seconds
    quiet = [ask(0, "q"), *((10 + 10 * n, "output", "q", {"text": "x"}) for n in range(22))]
    # waiting for a tool
    quiet += [
        ask(1000, "q"),
        tool(1001, "q", "t"),
        done(1001 + 15 * M, "q", "t"),
        say(1902, "q", "a long test"),
        # silent
        ask(2000, "q"),
        say(2000 + 12 * M, "q", "back"),
        ask(3000, "q"),
        (3001, "annotation", "q", {"type": "pause", "seconds": 1200}),
        say(4300, "q", "as announced"),
        # longer, but the others have left: not a silence of its own
        ask(4400, "q"),
        say(9000, "q", "after a night"),
    ]
    put(
        c,
        k,
        "si-1",
        quiet + steady("w1", 4400) + steady("w2", 4400) + [ask(0, "w1"), ask(0, "w2")],
        agents=[{"id": a} for a in ("q", "w1", "w2")],
        swarm="hush",
    )
    b = look(c, k, "hush", points=200)
    assert (
        b["by"]["si-1|q"]["silent"] == 1
        and [x for x in b["bits"] if x[2] & Q] == [("si-1|q", 2000 // 60, Q)]
        and b["swarm_silent"] == []
    )
    stuck = [
        x
        for a in ("a", "b", "c")
        for x in (ask(0, a), say(5, a, "start"), ask(60, a), say(1500 if a != "c" else 70, a, "and on"))
    ]
    put(c, k, "st-1", stuck, agents=[{"id": a} for a in "abc"], swarm="stall")
    b = look(c, k, "stall")
    assert [(x[2], x[3]) for x in b["swarm_silent"]] == [(2, 3)]  # the third was done soon after
    assert all(a["silent"] is None for a in b["agents"])


def test_by_round(env):
    c, k = env
    out = lambda s, a, n, text: (s, "output", a, {"round": n, "title": "t", "text": text})
    mc = lambda s, a, n, tokens, **p: (
        s,
        "model_call",
        a,
        {"model": "m", "input_tokens": 1, "output_tokens": tokens, "round": n, **p},
    )
    put(
        c,
        k,
        "ro-1",
        [
            mc(1, "a", 1, 4096),
            out(1, "a", 1, ""),
            mc(2, "b", 1, 50),
            out(2, "b", 1, "Round 1: no action. The stop order remains in force today."),
            mc(11, "a", 3, 70, finish_reason="stop"),
            out(11, "a", 3, "Here is what I found"),
            mc(12, "b", 3, 60),
            out(12, "b", 3, "Round 3: no action. The stop order remains in force today."),
            ask(20, "a", "from a person", round=4),
            out(21, "a", 4, " "),
        ],
        agents=[{"id": "a"}, {"id": "b"}],
        swarm="ro",
    )
    b = look(c, k, "ro", "rounds")
    # round 4 may still go on
    assert (
        b["bits"] == [("ro-1|a", 0, N + C + I), ("ro-1|b", 1, F)]
        and b["by"]["ro-1|a"]["cut_off_inferred"] == 1
        and b["by"]["ro-1|b"]["cut_off"] is None
    )
    assert b["by"]["ro-1|a"]["turns"] == 3 and len(look(c, k, "ro")["turns"]) == 2  # the same turns by time
    put(c, k, "ro-1", [(30, "state", None, {"state": "finished"})], swarm="ro")
    assert look(c, k, "ro", "rounds")["by"]["ro-1|a"]["no_output"] == 2


def test_the_swarm_programs_own_events_of_finishing(env):
    """It says so in round 25 and is woken in round 40. The rounds between took ten minutes each, and it did nothing
    in them."""
    c, k = env
    at = lambda n: 60 * n if n <= 25 else 1500 + 700 * (n - 25)
    out = lambda n, a, late=0: (at(n) + late, "output", a, {"round": n, "title": "t", "text": f"{a} {n}"})
    state = lambda n, **p: (at(n) + 2, "state", "q", {"round": n, **p})
    rows = [out(n, a, i) for n in range(1, 45) for i, a in enumerate(("w1", "w2"))] + [
        out(n, "q", 1) for n in [*range(1, 26), 40, 41]
    ]
    rows += [
        state(25, state="finished", why="Nothing left.", by="agent"),
        state(40, state="running", why="a message came", by="program"),
    ]
    put(c, k, "own-1", rows, agents=[{"id": a} for a in ("q", "w1", "w2")], swarm="owns")
    b = look(c, k, "owns", "rounds")
    q = b["by"]["own-1|q"]
    assert (
        (q["turns"], q["silent"], q["no_output"]) == (27, 0, 0)
        and not [x for x in b["bits"] if x[0] == "own-1|q"]
        and b["swarm_silent"] == []
    )
    got = [
        (s["state"], s["k"])
        for s in c.get("/v1/swarm/rounds", params={"id": "owns"}, headers=H(k["b"]["read"])).json()["states"]
    ]
    assert got == [("finished", 24), ("running", 39)]


def test_a_range_keeps_what_came_before_apart(env):
    c, k = env
    put(
        c,
        k,
        "ra-1",
        [x for n in range(4) for x in (ask(3000 * n, "main"), say(3000 * n + 1, "main", LONG))],
        agents=[{"id": "main"}],
        swarm="ranged",
    )
    whole, hour = look(c, k, "ranged"), look(c, k, "ranged", range="hour")
    assert whole["before"] == [] and [x[3] for x in whole["turns"]] == [S, S, S] and len(whole["began"]) == 4
    assert (
        [x[3] for x in hour["turns"]] == [S, S]
        and len(hour["began"]) == 2
        and hour["before"] == [[0, 2, 0, 0, 0, 1, 0, 0, 0]]
        and hour["agents"] == whole["agents"]
    )
    assert all(x[0] >= 0 for x in hour["turns"] + hour["began"])


def test_a_slow_start_of_a_round_is_a_gap_too(env):
    c, k = env
    out = lambda s, a, n: (s, "output", a, {"round": n, "title": "t", "text": f"{a} in {n}"})
    ev = [
        x
        for n in range(1, 26)
        for x in (
            out(2000 * n, "a", n),
            out(2000 * n + 5, "c", n),
            *(out(2000 * n + s, "d", n) for s in (300, 700)),
            out(2000 * n + (900 if n == 25 else 9), "b", n),
        )
    ]
    put(c, k, "sl-1", ev, agents=[{"id": x} for x in "abcd"], swarm="slow")
    b = look(c, k, "slow", "rounds")
    assert [x for x in b["bits"] if x[2] & Q] == [("sl-1|b", 24, Q)]  # c and d went on, a was done at once
    put(c, k, "sl-2", [x for x in ev if x[2] in "ab"], agents=[{"id": x} for x in "ab"], swarm="slow2")
    assert [x for x in look(c, k, "slow2", "rounds")["bits"] if x[2] & Q] == []  # nobody was active to compare with


def test_it_stays_bounded(env, monkeypatch):
    from swint_server import behavior

    c, k = env
    put(
        c,
        k,
        "bo-1",
        [x for n in range(30) for x in (ask(10 * n, "main"), say(10 * n + 1, "main", LONG))],
        agents=[{"id": "main"}],
        swarm="bound",
    )
    b = look(c, k, "bound")
    assert b["by"]["bo-1|main"]["same_text"] == 29 and not b["more"]
    monkeypatch.setattr(behavior, "TURNS", 5)
    b = look(c, k, "bound")
    assert len(b["turns"]) == 5 and b["more"] and b["by"]["bo-1|main"]["same_text"] == 29  # the sums hold all of them
    monkeypatch.setattr(behavior, "EVENTS", 20)
    b = look(c, k, "bound")
    assert b["more"] and b["since"] and b["by"]["bo-1|main"]["turns"] == 10
    assert (
        c.get("/v1/swarm/activity", params={"id": "bound", "behavior": True}, headers=H(k["a"]["read"])).status_code
        == 404
    )


def test_one_count_at_a_time_and_the_others_go_on(env, monkeypatch):
    from swint_server import behavior

    c, k = env
    put(
        c,
        k,
        "bu-1",
        [(10 * n, "output", "main", {"round": n, "title": "t", "text": LONG}) for n in range(1, 4)],
        agents=[{"id": "main"}],
        swarm="busy",
    )
    get = lambda path="activity", **q: c.get(f"/v1/swarm/{path}", params={"id": "busy", **q}, headers=H(k["b"]["read"]))
    plain, real = {p: get(p).json() for p in ("activity", "rounds")}, behavior.turns_query
    began, go = threading.Event(), threading.Event()

    def slow(*a):  # it keeps its connection and its transaction until the others have had their answers
        began.set()
        assert go.wait(40)
        return real(*a)

    monkeypatch.setattr(behavior, "turns_query", slow)
    monkeypatch.setattr(behavior, "LIMIT", 60)
    with ThreadPoolExecutor(21) as pool:
        first = pool.submit(get, behavior=True)
        try:
            assert began.wait(10)
            # more than there are connections
            asked = [(p, pool.submit(get, p, behavior=True)) for p in ("activity", "rounds") * 10]
            for p, r in asked:
                r = r.result(15)
                assert r.status_code == 200 and r.json() == {**plain[p], "behavior": None, "behavior_reason": "busy"}
            assert pool.submit(get).result(15).json() == plain["activity"]
            pool.submit(put, c, k, "bu-2", [say(50, "main", LONG)], agents=[{"id": "main"}], swarm="busy").result(15)
            assert not first.done()
        finally:
            go.set()
        r = first.result(15).json()
    assert r["behavior"]["agents"] and r["behavior_reason"] is None
    assert get(behavior=True).json()["behavior_reason"] is None  # and free again


def test_a_count_that_takes_too_long_is_given_up(env, monkeypatch):
    from swint_server import behavior

    c, k = env
    put(
        c,
        k,
        "to-1",
        [(10 * n, "output", "main", {"round": n, "title": "t", "text": LONG}) for n in range(1, 4)],
        agents=[{"id": "main"}],
        swarm="long",
    )
    get = lambda path, **q: c.get(f"/v1/swarm/{path}", params={"id": "long", **q}, headers=H(k["b"]["read"]))
    with monkeypatch.context() as m:
        m.setattr(behavior, "LIMIT", 0.3)
        m.setattr(behavior, "turns_query", lambda *a: "select pg_sleep(20)")
        for p in ("activity", "rounds"):
            r = get(p, behavior=True)
            assert r.status_code == 200 and r.json() == {
                **get(p).json(),
                "behavior": None,
                "behavior_reason": "timeout",
            }
    assert get("rounds", behavior=True).json()["behavior"]["agents"]  # it isn't taken for busy afterwards


def test_the_time_limit_holds_for_the_counts_only(env, monkeypatch):
    from swint_server import behavior, db

    limit, seen = lambda c: c.execute("show statement_timeout").fetchone()["statement_timeout"], []
    monkeypatch.setattr(behavior, "count", lambda c, *a: seen.append(limit(c)))
    with db.tenant("00000000-0000-0000-0000-000000000000") as c:
        was = limit(c)
        behavior.answer(c, None, [], None)
        assert limit(c) == was and seen[0] != was


def test_nothing_to_count_has_a_reason_of_its_own(env):
    c, k = env
    put(c, k, "nr-1", [say(1, "main", "no round here")], agents=[{"id": "main"}], swarm="norounds")
    r = c.get("/v1/swarm/rounds", params={"id": "norounds", "behavior": True}, headers=H(k["b"]["read"])).json()
    assert r["behavior"] is None and r["behavior_reason"] == "no rounds"


def test_one_that_has_finished_is_not_silent(env):
    c, k = env
    out = lambda s, a, n: (s, "output", a, {"round": n, "title": "t", "text": f"{a} in {n}"})
    state = lambda s, a, state, by, n: (s, "state", a, {"state": state, "why": "w", "by": by, "round": n})
    T = lambda n: 2000 * n
    early = [
        x for n in range(1, 25) for x in (out(T(n), "a", n), *(out(T(n) + i + 1, a, n) for i, a in enumerate("bcdef")))
    ]
    # b is silent while c goes on, and d, e and f do nothing
    late = [out(T(25), "a", 25), out(T(25) + 300, "c", 25), out(T(25) + 900, "b", 25)]
    stay = [(T(26), "output", a, {"round": 26, "title": "t", "text": a}) for a in "abcdef"]
    flagged = lambda id: [x for x in look(c, k, id, "rounds")["bits"] if x[2] & Q]
    put(c, k, "fi-1", early + late + stay, agents=[{"id": x} for x in "abcdef"], swarm="fi1")
    assert flagged("fi1") == []  # only c of five went on
    gone = [state(T(24) + 50, a, "finished", "agent", 24) for a in "def"] + [
        state(T(25) + 1990, a, "running", "program", 26) for a in "def"
    ]
    put(
        c,
        k,
        "fi-2",
        sorted(early + late + stay + gone, key=lambda e: e[0]),
        agents=[{"id": x} for x in "abcdef"],
        swarm="fi2",
    )
    assert flagged("fi2") == [("fi-2|b", 24, Q)]  # three had finished: one of the two others went on

    def woken(id, *events):  # b starts round 25 late, while all the others go on
        busy = [
            out(T(25), "a", 25),
            *(out(T(25) + 400 + i, a, 25) for i, a in enumerate("acdef")),
            out(T(25) + 900, "b", 25),
        ]
        put(
            c,
            k,
            id,
            sorted([*early, *busy, *events], key=lambda e: e[0]),
            agents=[{"id": x} for x in "abcdef"],
            swarm=id,
        )
        return flagged(id)

    finished = state(T(24) + 50, "b", "finished", "agent", 24)
    assert woken("wo-1") == [("wo-1|b", 24, Q)]
    assert woken("wo-2", finished, state(T(25) + 880, "b", "running", "program", 25)) == []  # it was woken just before
    assert woken("wo-3", finished) == []  # nothing says when, so it was away until it wrote
    # woken, and then silent
    assert woken("wo-4", finished, state(T(25) + 1, "b", "running", "program", 25)) == [("wo-4|b", 24, Q)]


def test_the_end_of_the_last_stretch_away():
    from swint_server.behavior import until

    L = [(10, 20), (30, 40), (50, float("inf"))]
    assert [
        until(L, a, b)
        for a, b in ((0, 5), (0, 10), (5, 15), (12, 14), (20, 30), (15, 35), (41, 49), (45, 55), (30, 30.1))
    ] == [0, 0, 20, 20, 20, 40, 41, float("inf"), 40] and until([], 3, 4) == 3


def test_finishing_again_and_again_is_one_stretch(env):
    c, k = env
    say_so = [
        (50 + n, "state", "a", {"state": x, "by": "agent", "round": 1})
        for n, x in enumerate(("finished", "finished", "reading", "stopped", "finished"))
    ]
    out = lambda s, a, n: (s, "output", a, {"round": n, "title": "t", "text": a})
    ev = [out(1, "a", 1), out(2, "b", 1), *say_so, out(1000, "b", 2), out(3000, "b", 2), out(3000, "a", 2)]
    put(c, k, "ag-1", ev, agents=[{"id": "a"}, {"id": "b"}], swarm="again")
    # b alone is quiet from 1000 to 3000: a was away all that time
    assert look(c, k, "again", "rounds")["swarm_silent"] == []
    put(c, k, "ag-2", [e for e in ev if e[1] != "state"], agents=[{"id": "a"}, {"id": "b"}], swarm="again2")
    assert len(look(c, k, "again2", "rounds")["swarm_silent"]) == 1


def test_saying_that_it_has_finished_is_an_answer(env):
    c, k = env
    model = lambda s, a, n: (
        s,
        "model_call",
        a,
        {"round": n, "model": "m", "input_tokens": 1, "output_tokens": 5, "finish_reason": "stop"},
    )
    ev = [
        (1, "output", "a", {"round": 1, "title": "t", "text": "x"}),
        model(10, "a", 2),
        model(10, "b", 2),
        model(10, "d", 2),
        (11, "state", "a", {"state": "finished", "by": "agent", "round": 2}),
        (11, "state", "d", {"state": "finished", "by": "program", "why": "its limit of turns", "round": 2}),
        (20, "output", "c", {"round": 3, "title": "t", "text": "y"}),
    ]
    put(c, k, "sf-1", ev, agents=[{"id": x} for x in "abcd"], swarm="saidso")
    b = look(c, k, "saidso", "rounds")
    assert [b["by"][f"sf-1|{x}"]["no_output"] for x in "abcd"] == [0, 1, 0, 1]
