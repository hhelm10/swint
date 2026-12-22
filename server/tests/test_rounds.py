"""A swarm that works in rounds."""

from test_api import H, env, key, ulid  # noqa: F401
from test_swarms import EVIL, put


def look(c, k, id, code=200, org="b"):
    r = c.get("/v1/swarm/rounds", params={"id": id}, headers=H(k[org]["read"]))
    assert r.status_code == code, r.text
    return r.json()


def test_rounds_of_a_swarm(env):
    c, k = env
    out = lambda s, who, n, title: (s, "output", who, {"round": n, "title": title})
    say = lambda s, by, type, **p: (s, "annotation", by, {"type": type, **p})
    at = lambda s, who, **p: (s, "observation", "prober", {"about": who, "feature": "position", **p})
    frame = lambda s, space, axes: (
        s,
        "observation",
        "prober",
        {"feature": "position-frame", "space": space, "axes": axes},
    )
    put(
        c,
        k,
        "lab-1",
        [
            (
                12,
                "observation",
                "prober",
                {"about": "r-1", "feature": "probe-answers", "answers": ["x"], "position": [9, 9]},
            ),
            (0, "state", "r-1", {"state": "running"}),
            out(10, "r-1", 4, "first"),
            out(11, "r-2", 4, EVIL),
            say(12, "referee", "verdict", about="r-1", verdict="needs work"),
            at(13, "r-1", position=[1, 2.123456789, 3], space="pca"),
            frame(13, "pca", ["old"]),
            frame(14, "pca", ["a", "b", 7]),
            frame(15, "other", ["z"]),
            at(13, "r-2", position=[1, "x"]),
            at(13, "r-2"),
            say(14, "monitor", "alert", about="r-1", plugins=["sink", 4]),
            (15, "state", "r-1", {"state": "reallocated", "angle": "another way"}),
            (15, "action_receipt", "operator", {"op": "reallocate", "target": "r-1"}),
            (16, "metric", None, {"name": "spend", "round": 4, "value": 0.5}),
            (16, "metric", None, {"name": "spend", "round": 4, "value": "much"}),
            (16, "metric", None, {"name": "late", "value": 3}),
            out(20, "r-1", 6, "draft"),
            out(21, "r-1", 6, "second"),
            say(22, "referee", "verdict", about="r-1", verdict="dead end"),
            say(23, "monitor", "alert", about="r-2", round=4, severity="alarm"),
            say(23, "monitor", "alert", about="nobody", round="x"),
            (24, "metric", None, {"name": "spend", "round": 6, "value": 0.75}),
            out(25, "r-1", "soon", "not a round"),
            out(26, None, 9, "nobody's"),
            (30, "tool_call", "r-1", {"tool": "search", "call_id": "1", "input": {}}),
            (31, "tool_call", "r-1", {"tool": "search", "call_id": "2", "input": {}}),
            (32, "observation", "r-2", {"op": "memory_read", "store": "leads", "key": "x"}),
            (33, "memory_write", "referee", {"store": "leads", "key": "x", "author": "r-1", "value": "v"}),
        ],
        agents=[{"id": a} for a in ("r-1", "r-2", "referee", "monitor", "operator", "prober")],
        swarm="lab",
    )
    v = look(c, k, "lab")
    assert (
        [r["round"] for r in v["rounds"]] == [4, 6]
        and v["rounds"][0]["start"] < v["rounds"][1]["start"]
        and v["more"] is False
    )
    a = {x["node"]: x for x in v["agents"]}
    # the last output of a round, judged by time
    assert [(t[0], t[1], t[3]) for t in a["lab-1|r-1"]["turns"]] == [(0, "first", 0), (1, "second", 1)] and v[
        "verdicts"
    ] == ["needs work", "dead end"]
    assert a["lab-1|r-2"]["turns"][0][1] == EVIL and a["lab-1|r-2"]["turns"][0][3] is None
    # text is never made into a position
    assert (
        a["lab-1|r-1"]["positions"] == [[0, 1.0, 2.1235, 3.0]]
        and a["lab-1|r-2"]["positions"] == []
        and v["unplaced"] == 2
        and v["axes"] == ["a", "b"]
    )
    # the round it names, else the one under way
    assert [(x["node"], x["k"], x["severity"], x["plugins"]) for x in v["alerts"]] == [
        ("lab-1|r-1", 0, None, ["sink"]),
        ("lab-1|r-2", 0, "alarm", []),
        ("lab-1|nobody", 1, None, []),
    ]
    assert [(x["k"], x["state"], x["text"]) for x in v["states"]] == [
        (0, "running", None),
        (0, "reallocated", "another way"),
    ] and [(x["k"], x["op"]) for x in v["actions"]] == [(0, "reallocate")]
    assert {m["name"]: m["points"] for m in v["metrics"]} == {"spend": [[0, 0.5], [1, 0.75]], "late": [[0, 3.0]]}
    assert v["tools"] == [{"node": "lab-1|r-1", "name": "search", "n": 2}]
    assert sorted((s["node"], s["read"], s["wrote"]) for s in v["stores"]) == [("lab-1|r-1", 0, 1), ("lab-1|r-2", 1, 0)]

    put(c, k, "talk-1", [(1, "output", "main", {"text": "hello"})], agents=[{"id": "main"}], swarm="talk")
    assert look(c, k, "talk")["rounds"] == []  # agents that do not work in rounds
    look(c, k, "lab", 404, "a")  # another organization's swarm
    look(c, k, "none", 404)
    assert c.get("/v1/swarm/rounds", params={"id": "lab"}, headers=H(k["b"]["ingest"])).status_code == 403


def test_what_the_rounds_hold_and_several_maps(env):
    c, k = env
    out = lambda s, who, n, **p: (s, "output", who, {"round": n, "title": "t", **p})
    call = lambda s, n, tokens, **p: (
        s,
        "model_call",
        "r-1",
        {"model": "m", "input_tokens": 1, "output_tokens": tokens, **({"round": n} if n else {}), **p},
    )
    say = lambda s, n, **p: (s, "message", "r-1", {"to": "r-2", "text": "hi", "round": n, **p})
    at = lambda s, who, n, p, **more: (
        s,
        "observation",
        None,
        {"feature": "position", "about": who, "round": n, "position": p, **more},
    )
    frame = lambda s, space, **p: (s, "observation", None, {"feature": "position-frame", "space": space, **p})
    long = "Nothing to report. " + "word " * 150
    put(
        c,
        k,
        "two-1",
        [
            out(1, "r-1", 1, text="", cut_off=True),
            out(1, "r-2", 1, text=" \n"),
            out(2, "r-1", 2, text="I remain IDLE."),
            out(2, "r-2", 2, text={"chars": 12}),
            out(3, "r-1", 3, text=long),
            out(3, "r-2", 3, text={"chars": 0}),
            out(4, "r-1", 4, text="x" * 300 + " idle"),
            out(4, "r-2", 4),
            out(5, "r-1", 5, text="The idler wheel, nothing newer."),
            out(5, "r-2", 5, text="Cut off at the token limit", cut_off=True),
            (5, "annotation", "referee", {"type": "verdict", "about": "r-2", "verdict": "bad"}),
            call(1, 1, 4096),
            call(1, 1, 4095),
            call(1, 1, 4096, finish_reason="stop"),
            call(2, 2, 10, finish_reason="length", max_output_tokens=10),
            call(2, 2, 10, max_output_tokens=10),
            call(2, 2, 4096, max_output_tokens=32000),
            call(3, 3, "many"),
            call(3, 3, 5, max_output_tokens=0),
            call(5, 5, 9, finish_reason="max_tokens"),
            call(5, 5, 9, finish_reason="MAX_TOKENS"),
            call(5, 5, 4096, finish_reason="end_turn"),
            call(4.5, None, 1),
            say(1, 1),
            say(2, 2),
            say(2, 2, refused="not connected"),
            say(2, 2, command="01", injected=True),
            (2, "message", None, {"to": "r-1", "text": "x", "round": 2}),
            (2, "message", "r-1", {"text": "to nobody", "round": 2}),
            at(9, "r-1", 1, [1, 2, 3], space="swint.plain.1"),
            at(9, "r-2", 2, [4, 5, 6], space="swint.plain.1"),
            frame(
                9, "swint.plain.1", axes=["a", "b", "c"], agreement=0.94, texts=151, without_match="many", shown=True
            ),
            at(9, "r-1", 1, [7, 8, 9], space="swint.pkps.1"),
            frame(9, "swint.pkps.1", axes=["d", "e", "f"], agreement=None, texts=9),
        ],
        agents=[{"id": a} for a in ("r-1", "r-2", "referee")],
        swarm="two",
    )
    v = look(c, k, "two")
    turns = {x["node"][-3:]: x["turns"] for x in v["agents"]}
    # the words count in short texts and near their start
    assert (
        [t[5] for t in turns["r-1"]] == [3, 4, 0, 0, 0]
        and [t[5] for t in turns["r-2"]] == [2, 8, 2, 8, 3]
        and turns["r-2"][4][3] == 0
    )
    assert v["counts"] == [[0, 3, 1, 1, 1], [1, 3, 2, 1, 1], [2, 2, 0, 0, 0], [3, 1, 0, 0, 0], [4, 3, 2, 0, 0]]
    assert v["spaces"] == [
        {
            "id": "swint.plain.1",
            "axes": ["a", "b", "c"],
            "agreement": 0.94,
            "texts": 151.0,
            "without_match": None,
            "shown": None,
        },
        {
            "id": "swint.pkps.1",
            "axes": ["d", "e", "f"],
            "agreement": None,
            "texts": 9.0,
            "without_match": None,
            "shown": None,
        },
    ]
    a = {x["node"][-3:]: x for x in v["agents"]}
    assert a["r-1"]["placed"] == {"swint.plain.1": [[0, 1.0, 2.0, 3.0]], "swint.pkps.1": [[0, 7.0, 8.0, 9.0]]} and a[
        "r-2"
    ]["placed"] == {"swint.plain.1": [[1, 4.0, 5.0, 6.0]]}
    # a reader that knows one map gets one, not a mixture
    assert (
        a["r-1"]["positions"] == [[0, 7.0, 8.0, 9.0]] and a["r-2"]["positions"] == [] and v["axes"] == ["d", "e", "f"]
    )

    put(
        c,
        k,
        "why-1",
        [
            out(1, "r-1", 1, text="x"),
            *(
                call(1, 1, t, **p)
                for t, p in (
                    # said, said, said, inferred
                    (9, {"stop_reason": "max_tokens"}),
                    (9, {"stop_reason": "end_turn"}),
                    (4096, {"stop_reason": "tool_use"}),
                    (4096, {"stop_reason": None}),
                    (9, {"finish_reason": "stop", "stop_reason": "max_tokens"}),
                    (9, {"finish_reason": None, "stop_reason": "max_tokens"}),
                    (9, {"stop_reason": ["max_tokens"]}),
                    (9, {"finish_reason": {"a": "length"}}),
                )
            ),
        ],
        agents=[{"id": "r-1"}],
        swarm="why",
    )
    assert look(c, k, "why")["counts"] == [[0, 8, 3, 0, 1]]

    put(
        c,
        k,
        "bare-1",
        [out(1, "r-1", 1, text="x"), at(1, "r-1", 1, [1]), *(at(2, "r-1", 1, [i], space=f"s{i}") for i in range(20))],
        agents=[{"id": "r-1"}],
        swarm="bare",
    )
    v = look(c, k, "bare")
    assert (
        v["counts"] == []
        and [s["id"] for s in v["spaces"]] == ["default", *(f"s{i}" for i in range(7))]
        and v["more"] is True
    )
    assert v["agents"][0]["placed"]["default"] == [[0, 1.0]]
