"""How much one answer may hold. An event may be almost 4 MiB, so a page of 1,000 could be gigabytes, read into the
API's memory at once."""

from datetime import datetime, timedelta, timezone

from test_api import H, env, key, ulid  # noqa: F401

from swint_server import reads

T0 = datetime(2026, 12, 19, tzinfo=timezone.utc)
BIG = 3_500_000


def test_a_page_of_events_holds_a_few_mebibytes_at_most(env):
    c, k = env
    for i in range(6):
        b = {
            "run": {"id": "big"},
            "events": [
                {
                    "id": ulid(i),
                    "ts": (T0 + timedelta(seconds=i)).isoformat(),
                    "kind": "output",
                    "agent_id": "a",
                    "payload": {"text": str(i) * BIG},
                }
            ],
        }
        assert c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"])).status_code == 200
    seen, after, pages = [], 0, 0
    while True:
        r = c.get("/v1/runs/big/events", params={"after": after, "limit": 1000}, headers=H(k["a"]["read"]))
        d = r.json()
        if not d["events"]:
            break
        # the one that crosses the line still comes whole
        assert len(r.content) < reads.PAGE_BYTES + 2 * BIG, len(r.content)
        seen += [e["payload"]["text"][0] for e in d["events"]]
        after, pages = d["next"], pages + 1
    assert seen == list("012345") and pages >= 2
    back = c.get("/v1/runs/big/events", params={"latest": True, "limit": 1000}, headers=H(k["a"]["read"])).json()
    assert [e["payload"]["text"][0] for e in back["events"]] == list("012345")[-len(back["events"]) :] and len(
        back["events"]
    ) < 6
    one = c.get("/v1/runs/big/events", params={"after": 0, "limit": 1, "text": 10}, headers=H(k["a"]["read"])).json()
    assert [e["payload"]["text"] for e in one["events"]] == ["0" * 10]


def test_the_stream_sends_them_all_in_pages(env, monkeypatch):
    import json

    from swint_server import stream

    c, k = env
    # so that it ends by itself after the last. The test client gives nothing before the end
    monkeypatch.setattr(stream, "LIFE", 4)
    got = []
    with c.stream("GET", "/v1/runs/big/stream", headers=H(k["a"]["read"])) as r:
        for line in r.iter_lines():
            if line.startswith("data: {"):
                d = json.loads(line[6:])
                assert len(d["events"]) < 6
                got += [e["payload"]["text"][0] for e in d["events"]]
    assert got == list("012345")


def walk(c, k, run, back, limit):
    """Every event of a run, page by page in one direction, while `more` says there are more. Also the pages'
    lengths."""
    seen, lengths, at = [], [], {}
    while True:
        p = c.get(
            f"/v1/runs/{run}/events",
            params={**at, "limit": limit, **({"latest": True} if back and not at else {})},
            headers=H(k["a"]["read"]),
        ).json()
        lengths.append(len(p["events"]))
        seen += [e["id"] for e in (reversed(p["events"]) if back else p["events"])]
        if not p["more"]:
            return seen, lengths
        assert p["events"]
        at = {"before": p["prev"]} if back else {"after": p["next"]}


def test_more_says_whether_a_page_leaves_events_out(env):
    c, k = env
    small = [
        {
            "id": ulid(100 + i),
            "ts": (T0 + timedelta(seconds=i)).isoformat(),
            "kind": "output",
            "agent_id": "a",
            "payload": {"text": "x"},
        }
        for i in range(5)
    ]
    assert (
        c.post("/v1/ingest", json={"run": {"id": "five"}, "events": small}, headers=H(k["a"]["ingest"])).status_code
        == 200
    )
    ids = [e["id"] for e in small]

    def page(run, **p):
        return c.get(f"/v1/runs/{run}/events", params=p, headers=H(k["a"]["read"])).json()

    assert page("five", limit=2)["more"] is True  # full by limit
    assert page("five", limit=5)["more"] is False  # exactly the rest: the last page
    assert page("five", limit=3, after=page("five", limit=2)["next"])["more"] is False
    assert page("five", latest=True, limit=2)["more"] is True and page("five", latest=True, limit=9)["more"] is False
    last = page("five", latest=True, limit=2)
    assert page("five", before=last["prev"], limit=3)["more"] is False
    assert page("five", before=last["prev"], limit=2)["more"] is True
    end = page("five", limit=9)
    empty = page("five", after=end["next"])
    assert empty["events"] == [] and empty["more"] is False  # an empty page
    assert page("five", before=end["events"][0]["seq"])["more"] is False
    assert page("none-such", limit=3)["more"] is False
    for limit in (1, 2, 3, 5, 9):
        assert walk(c, k, "five", False, limit)[0] == ids
        assert walk(c, k, "five", True, limit)[0] == ids[::-1]
    for back in (False, True):  # cut by bytes: the six big events of the first test
        seen, lengths = walk(c, k, "big", back, 1000)
        # pages shorter than limit, and still every event once
        assert len(seen) == len(set(seen)) == 6 and len(lengths) >= 2 and lengths[0] < 6
        first = c.get(
            "/v1/runs/big/events",
            params={"limit": 1000, **({"latest": True} if back else {})},
            headers=H(k["a"]["read"]),
        ).json()
        assert first["more"] is True and len(first["events"]) < 1000
