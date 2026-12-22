"""Everything here is made up: no text from the village, and no request leaves the machine."""

import io
import json
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collector as c  # noqa: E402

A, B, R = (
    "aaaaaaaa-0000-4000-8000-000000000001",
    "aaaaaaaa-0000-4000-8000-000000000002",
    "bbbbbbbb-0000-4000-8000-000000000001",
)
AGENTS = {
    A: {"name": "Maker-V4-Pro", "model": "maker-v4"},
    B: {"name": "Other Opus 4.8", "model": "opus"},
    "c1": {"name": "Other Opus 4", "model": "opus"},
    "c2": {"name": "Third-V4-Max", "model": "x"},
}
T0 = datetime(2026, 12, 17, 17, 0, tzinfo=timezone.utc)


def ev(n, action, at=None, **data):
    t = (at or T0 + timedelta(seconds=n)).isoformat().replace("+00:00", "Z")
    return {
        "id": f"dddddddd-0000-4000-8000-{n:012d}",
        "eventIndex": n,
        "createdAt": t,
        "data": {"actionType": action, **data},
    }


def talk(n, content="hello", who=A, **more):
    return ev(
        n,
        "AGENT_TALK",
        speakerId=who,
        content=content,
        roomId=R,
        cost=1,
        inputTokens=5,
        outputTokens=7,
        output={"thinking": "private plan"},
        **more,
    )


class Village:
    """Stands in for c.Source, on top of days of events."""

    def __init__(self, days):
        self.by, self.asked, self.down = days, [], None

    def events(self, date=None, sinceEventIndex=None):
        self.asked.append(date or sinceEventIndex)
        if self.down:
            raise self.down
        day = date or max(self.by)
        got = [e for e in self.by[day] if sinceEventIndex is None or e["eventIndex"] > sinceEventIndex]
        return day, got, max([e["eventIndex"] for e in self.by[day]], default=None)

    def days(self):
        return sorted(self.by)

    def agents(self):
        return AGENTS


class Swint:
    def __init__(self, refuse=None):
        self.bodies, self.refuse = [], refuse

    def __call__(self, body):
        body = json.loads(json.dumps(body))
        assert {x["kind"] for x in body["agents"]} <= {"instrumented", "observed"}  # swint takes no other
        why = self.refuse and self.refuse(body)
        if not why:
            self.bodies.append(body)
        return why

    def events(self, kind=None):
        return [e for b in self.bodies for e in b["events"] if kind in (None, e["kind"])]


def mapper(**kw):
    m = c.Mapper("00" * 16, {}, **kw)
    m.know(AGENTS)
    return m


def collect(village, swint, path, now=T0 + timedelta(minutes=5), **kw):
    state = c.State(path)
    return c.Collector(village, swint, state, c.Mapper(state.v["salt"], state.v["rooms"], **kw), now=lambda: now)


def test_what_the_events_become():
    m = mapper()
    events = [
        talk(1, "@V4-Pro and @other opus 4.8: look"),
        ev(2, "ENTER_ROOM", agentId=A, roomId=R, roomName="lab", currentRooms="#lab: x"),
        ev(
            3,
            "CONSOLIDATE",
            agentId=A,
            nextSessionGoal="long",
            nextShortDisplayedSessionGoal="short",
            computerUseSessionId="s-1",
        ),
        ev(4, "PAUSE", agentId=B, seconds=90),
        ev(
            5,
            "SEARCH_HISTORY",
            agentId=A,
            query="q",
            startDate="2026-12-01",
            endDate="2026-12-02",
            answerToQuery="found",
        ),
    ]
    m.learn(events)
    out = [x for e in events for x in m.map(e)]
    assert [x["kind"] for x in out] == ["message", "annotation", "annotation", "annotation", "tool_call", "tool_result"]
    p = [x["payload"] for x in out]
    # its own name is not a mention, and the room's name came later
    assert p[0]["room"] == "lab" and p[0]["mentions"] == [B]
    assert (
        p[0]["source_cost"] == {"value": 1, "unit": "unknown"}
        and "cost_usd" not in json.dumps(p)
        and "thinking" not in json.dumps(p)
    )
    assert (p[1]["type"], p[2]["type"], p[2]["text"], p[2]["goal"], p[3]["seconds"]) == (
        "room",
        "goal",
        "short",
        "long",
        90,
    )
    assert p[4]["call_id"] == p[5]["call_id"] and p[5]["output"] == "found"
    assert len({x["id"] for x in out}) == 6 and [x["id"] for x in m.map(events[4])] == [x["id"] for x in out[4:]]
    assert mapper(thinking=True).map(talk(1))[0]["payload"]["thinking"] == "private plan"


def test_mentions():
    find = mapper().mentions
    assert find("@Other Opus 4.8 and @other opus 4, @Opus 4.8!") == [B, "c1"]
    assert find("@Other Opus 4.9 @V4-Project mail@V4-Pro @nobody @V4") == []
    assert find("@V4-Max. Thanks") == ["c2"]
    assert c.Names({})("@x") == []


def test_viewers_are_not_named():
    m = mapper(capture="full")
    events = [
        ev(1, "USER_TALK", speakerName="Dana Q", content="Dana Q here, hi @V4-Pro"),
        talk(2, "thanks dana q!"),
        ev(3, "USER_TALK", speakerName="operator", content="x"),
        ev(4, "BRAND_NEW", speakerName="Dana Q", words="Dana Q"),
    ]
    m.learn(events)
    out = [x for e in events for x in m.map(e)]
    assert "dana" not in json.dumps(out).lower()
    assert out[0]["payload"]["from"].startswith("viewer-") and out[0]["payload"]["from"] in out[1]["payload"]["text"]
    assert out[0]["agent_id"] is None and out[0]["payload"]["mentions"] == [A]
    assert out[2]["payload"]["from"].startswith("viewer-")  # never "operator", which swint reads as its own
    assert out[3]["payload"]["type"] == "other" and out[3]["payload"]["action"] == "BRAND_NEW"


def test_hostile_and_broken_events():
    m = mapper()
    key = "sk-ant-" + "a" * 30
    assert key not in json.dumps(m.map(talk(1, f"my key is {key}")))
    out = m.map(talk(2, "\x00\ud800" + "x" * 300_000, roomName=5, seconds="no"))
    assert len(json.dumps(out)) < 110_000 and "\\u0000" not in json.dumps(out)
    for bad in (
        None,
        {},
        {**talk(1), "id": "../x"},
        {**talk(1), "createdAt": "soon"},
        {**talk(1), "data": []},
        {**talk(1), "eventIndex": True},
    ):
        assert not c.usable(bad)
    for action in ("AGENT_TALK", "USER_TALK", "CONSOLIDATE", "PAUSE", "ENTER_ROOM", "SEARCH_HISTORY", "?"):
        for v in (None, 5, [], {"a": 1}):
            fields = (
                "agentId",
                "speakerId",
                "speakerName",
                "content",
                "roomId",
                "seconds",
                "query",
                "cost",
                "output",
                "nextSessionGoal",
                "currentRooms",
            )
            e = ev(1, action, **{k: v for k in fields})
            m.learn([e])
            assert m.map(e)


def test_a_day_live(tmp_path):
    v, s = Village({"2026-12-17": [talk(1), talk(2, who=B)]}), Swint()
    k = collect(v, s, tmp_path / "s.json")
    assert k.poll() == c.EVERY
    b = s.bodies[0]
    assert (
        b["run"]["id"] == "ai-village:2026-12-17"
        and b["run"]["swarm"] == "ai-village"
        and b["run"]["config"]["kind"] == "asset"
        and "mode" not in b["run"]
    )
    assert (
        b["heartbeat"] is True
        and {a["id"] for a in b["agents"]} == {A, B}
        and {a["kind"] for a in b["agents"]} == {"observed"}
    )
    k.poll()
    assert s.bodies[1]["events"] == [] and s.bodies[1]["agents"] == [] and v.asked == [None, 2]  # only a sign of life
    v.by["2026-12-17"].append(talk(3))
    k.poll()
    assert [e["agent_id"] for e in s.bodies[2]["events"]] == [A] and [a["id"] for a in s.bodies[2]["agents"]] == [A]
    k.now = lambda: T0 + timedelta(hours=4)
    assert k.poll() == c.IDLE
    end, alive = s.bodies[-2:]
    assert end["events"][0]["payload"] == {"state": "finished"} and end["heartbeat"] is False
    assert end["events"][0]["ts"] == (T0 + timedelta(seconds=3)).isoformat()
    n = len(s.bodies)
    assert k.poll() == c.IDLE and s.bodies[n:] == [alive]  # nothing is said but that somebody still looks
    assert alive["events"] == [] and alive["heartbeat"] is True and alive["run"] == b["run"]


def test_it_counts_as_watched_while_the_village_is_away(tmp_path):
    v, s = Village({"2026-12-17": [talk(1)]}), Swint()
    k = collect(v, s, tmp_path / "s.json")
    k.poll()
    n, v.down = len(s.bodies), c.SourceError("down")

    def sleep(_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        c.forever(k, sleep=sleep)
    assert [(b["run"]["id"], b["run"]["config"]["kind"], b["events"], b["heartbeat"]) for b in s.bodies[n:]] == [
        ("ai-village:2026-12-17", "asset", [], True),
    ]
    k.send = lambda body: (_ for _ in ()).throw(ConnectionError("swint is away too"))
    with pytest.raises(KeyboardInterrupt):
        c.forever(k, sleep=sleep)


def test_a_day_that_swint_deleted_comes_back_whole(tmp_path):
    v, gone = Village({"2026-12-17": [talk(1), talk(2)]}), [True]
    collect(v, Swint(), tmp_path / "s.json").poll()
    s = Swint(lambda body: 410 if gone[0] and not body.get("again") else gone.clear() or gone.append(False))
    collect(v, s, tmp_path / "s.json").poll()  # started again after a long time
    assert s.bodies[0]["again"] is True and len(s.events()) == 2
    with pytest.raises(ConnectionError):
        collect(v, Swint(lambda body: 410), tmp_path / "s.json").poll()


def test_the_next_day_first_completes_the_last(tmp_path):
    v, s = Village({"2026-12-17": [talk(1)]}), Swint()
    k = collect(v, s, tmp_path / "s.json")
    k.poll()
    v.by["2026-12-17"].append(talk(2, "late"))
    v.by["2026-12-18"] = [talk(3, at=None)]
    k.poll()
    runs = [
        (b["run"]["id"][-2:], [e["payload"].get("text", e["payload"].get("state")) for e in b["events"]])
        for b in s.bodies[1:]
    ]
    assert runs == [("17", ["hello", "late"]), ("17", ["finished"]), ("18", ["hello"])]
    assert k.state.v["day"] == "2026-12-18" and k.state.v["done"] == ["2026-12-17"]


def test_backfill_goes_oldest_first_and_continues(tmp_path):
    days = {f"2026-12-{d}": [talk(int(d))] for d in ("01", "14", "15", "16", "17")}
    v, s = Village(days), Swint()
    collect(v, s, tmp_path / "s.json").backfill(5)
    # not the latest, which is read live, nor what is too old
    assert v.asked == ["2026-12-14", "2026-12-15", "2026-12-16"]
    assert all("backfilled_at" in b["run"]["config"] and not b["heartbeat"] for b in s.bodies)
    assert [e["payload"].get("state") for e in s.events()] == [None, "finished"] * 3
    collect(v, s, tmp_path / "s.json").backfill(5)
    assert len(v.asked) == 3
    assert (tmp_path / "s.json").stat().st_mode & 0o777 == 0o600


def test_nothing_is_lost_when_swint_is_down(tmp_path):
    v, s = Village({"2026-12-17": [talk(1)]}), Swint()
    k = collect(v, s, tmp_path / "s.json")

    def down(body):
        raise ConnectionError("down")

    k.send = down
    with pytest.raises(ConnectionError):
        k.poll()
    assert k.state.v["since"] is None
    k.send = s
    k.poll()
    again = collect(v, s, tmp_path / "s.json")  # a restart reads the day again, under the same ids
    again.poll()
    ids = [e["id"] for e in s.events()]
    assert len(ids) == 2 and len(set(ids)) == 1


def test_one_bad_event_does_not_hold_up_the_rest(tmp_path):
    v = Village({"2026-12-17": [talk(n, "bad" if n == 5 else "good") for n in range(1, 12)]})
    s = Swint(lambda b: 422 if any(e["payload"].get("text") == "bad" for e in b["events"]) else None)
    collect(v, s, tmp_path / "s.json").poll()
    assert len(s.events("message")) == 10
    with pytest.raises(c.Refused):
        collect(v, Swint(lambda b: 401), tmp_path / "t.json").poll()


def test_batches_stay_small(tmp_path):
    v, s = Village({"2026-12-17": [talk(n, "é" * 20_000) for n in range(1, 101)]}), Swint()
    collect(v, s, tmp_path / "s.json").poll()
    assert len(s.events()) == 100 and len(s.bodies) > 5 and max(len(json.dumps(b)) for b in s.bodies) < 2_000_000


def test_trouble_slows_it_down(tmp_path):
    v, waits = Village({"2026-12-17": [talk(1)]}), []

    def sleep(s):
        waits.append(s)
        if len(waits) == 3:
            v.down = c.SourceError("busy", 5000)
        if len(waits) == 4:
            v.down = None
        if len(waits) == 5:
            raise KeyboardInterrupt

    v.down = c.SourceError("down")
    with pytest.raises(KeyboardInterrupt):
        c.forever(collect(v, Swint(), tmp_path / "s.json"), sleep=sleep)
    assert waits == [120, 240, 480, 5000, 60]


class Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def test_requests_are_spaced_and_say_who_asks():
    asked, slept, clock = [], [], [100.0]
    pages = [
        {"events": [talk(2), "junk"], "hasMore": True, "lastEventIndex": 2, "windowDate": "2026-12-17"},
        {"events": [talk(1)], "hasMore": False},
    ]

    def opened(req, timeout):
        asked.append((req.get_method(), req.full_url, req.get_header("User-agent")))
        return Answer(json.dumps(pages[len(asked) - 1]).encode())

    s = c.Source("me/1", open=opened, sleep=slept.append, clock=lambda: clock[0])
    day, events, last = s.events(date="2026-12-17")
    assert (day, [e["eventIndex"] for e in events], last, slept) == ("2026-12-17", [1, 2], 2, [60.0])
    assert (
        all(
            a[0] == "GET" and a[1].startswith("https://theaidigest.org/village/api/events?") and a[2] == "me/1"
            for a in asked
        )
        and "page=2" in asked[1][1]
    )

    def busy(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 429, "", {"Retry-After": "120"}, None)

    with pytest.raises(c.SourceError) as e:
        c.Source("me/1", open=busy).events()
    assert e.value.wait == 120
    for raw in (b"<html>", b"[]", b"{}"):
        with pytest.raises(c.SourceError):
            c.Source("me/1", open=lambda req, timeout: Answer(raw)).events()


def test_the_command_line(tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.write_text("k\n")
    key.chmod(0o644)
    with pytest.raises(SystemExit):
        c.read_key(key)
    key.chmod(0o600)
    assert c.read_key(key) == "k"
    for args in ([], ["--user-agent", "x"]):
        with pytest.raises(SystemExit):
            c.main(args)
    v = Village({"2026-12-17": [talk(1)]})
    monkeypatch.setattr(c, "Source", lambda agent: v)
    c.main(["--user-agent", "x", "--dry-run", "--once", "--state", str(tmp_path / "state.json")])
    assert v.asked == [None] and not (tmp_path / "state.json").exists()
