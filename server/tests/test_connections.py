"""Connections between two watched sessions: only a person makes one, only the watches write along it, and what
is refused is told and counted."""

import base64
import json
import time
from pathlib import Path

import psycopg
import pytest
from test_api import H, ulid
from test_commands import Signer, b64, env, got  # noqa: F401

from swint_server import admin, connections, db

HOUR = 3600 * 1000


class Watch(Signer):
    """A watch's own key pair, and the messages it signs."""

    def __init__(self, run, name=None):
        super().__init__()
        self.run, self.name, self.key = run, name or run, connections.KEY + self.text.split(":", 1)[1]
        self.side = {"run": run, "name": self.name, "key": self.key}

    def write(self, project, to, connection, text="hello", by=None, **kw):
        now = int(time.time() * 1000)
        p = json.dumps(
            {
                "id": ulid(0),
                "project": project,
                "connection": connection,
                "from": self.run,
                "to": to,
                "text": text,
                "issued": now,
                "expires": now + HOUR,
                **kw,
            }
        ).encode()
        by = by or self
        return {"v": 2, "key": by.id, "payload": b64(p), "sigs": by.sign(connections.PREFIX + p)}


def beat(c, a, w, *allows, swarm="pair", events=(), **kw):
    r = c.post(
        "/v1/ingest",
        headers=H(a["ingest"]),
        json={
            "run": {"id": w.run, "name": w.name, "swarm": swarm},
            "agents": [{"id": "main"}],
            "heartbeat": True,
            "allows": allows or ("message", "connect"),
            "watch_key": w.key,
            "events": list(events),
            **kw,
        },
    )
    assert r.status_code == 200 and "ignored" not in r.json(), r.text


def both(a, op, args, runs, **kw):
    expires = kw.pop("expires", int(time.time() * 1000) + 24 * HOUR)
    return [a["sign"](a["pid"]["p1"], op=op, args=args, run=r, id=ulid(0), expires=expires, **kw) for r in runs]


def change(c, a, cmds, code=200, k="control"):
    r = c.post("/v1/connections", json={"commands": cmds}, headers=H(a[k]))
    assert r.status_code == code, r.text
    return r.json()


def pair(c, a, tag, ways="both", swarm="pair", connect=True):
    """Two watches, connected."""
    x, y = Watch(f"{tag}-x"), Watch(f"{tag}-y")
    for w in (x, y):
        beat(c, a, w, swarm=swarm)
    args = {"connection": ulid(0), "a": x.side, "b": y.side, "ways": ways}
    if connect:
        change(c, a, both(a, "connect", args, (x.run, y.run)))
    return x, y, args


def send(c, a, e, code=200, k="listen"):
    r = c.post("/v1/agent-messages", json=e, headers=H(a[k]))
    assert r.status_code == code, r.text
    return r.json()


def inbox(c, a, run, after=0):
    r = c.get("/v1/agent-messages", params={"run": run, "after": after}, headers=H(a["listen"]))
    assert r.status_code == 200, r.text
    return r.json()


def view(c, a, swarm):
    r = c.get("/v1/swarm", params={"id": swarm}, headers=H(a["read"]))
    assert r.status_code == 200, r.text
    return r.json()


def age(a, seconds):
    """As if every message had come that much earlier."""
    with db.owner_conn() as o:
        o.execute(
            "update agent_messages set received_at = received_at - make_interval(secs => %s) where project_id = %s",
            (seconds, a["pid"]["p1"]),
        )


def receipt(status, **p):
    return {
        "id": ulid(0),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "kind": "action_receipt",
        "payload": {"status": status, "reason": None, **p},
    }


def test_from_connecting_to_the_map(env):
    c, a, _ = env
    p = a["pid"]["p1"]
    x, y, args = pair(c, a, "whole", swarm="whole")
    cmds = {
        w.run: [json.loads(base64.b64decode(e["payload"])) for e in got(c, a["listen"], w.run)["commands"]]
        for w in (x, y)
    }
    cmds = {run: next(m for m in L if m["op"] == "connect") for run, L in cmds.items()}
    # each watch learns the other's key from what the person signed
    assert all(m["args"] == args for m in cmds.values())
    state = lambda: view(c, a, "whole")["connections"][0]["state"]
    assert state() == "waiting"
    for w in (x, y):
        beat(c, a, w, swarm="whole", events=[receipt("applied", command=cmds[w.run]["id"])])
    assert state() == "on" and view(c, a, "whole")["edges"] == []
    m = x.write(p, y.run, args["connection"], "what did you find?")
    told = send(c, a, m)
    assert told["new"] and told["refused"] is None and send(c, a, m) == {**told, "new": False}
    assert inbox(c, a, y.run)["messages"] == [m] and inbox(c, a, x.run)["messages"] == []
    assert inbox(c, a, y.run, inbox(c, a, y.run)["next"])["messages"] == []
    (e,) = view(c, a, "whole")["edges"]
    assert (e["from"], e["to"], e["basis"], e["count"], e["received"]) == (
        f"{x.run}|main",
        f"{y.run}|main",
        "exact",
        1,
        0,
    ) and e["evidence"][0]["via"] == "connection"
    beat(
        c,
        a,
        x,
        swarm="whole",
        events=[
            {
                "id": told["id"],
                "ts": "2026-12-01T00:00:00Z",
                "kind": "message",
                "agent_id": "main",
                "payload": {"text": "what did you find?"},
            }
        ],
    )
    beat(
        c,
        a,
        y,
        swarm="whole",
        events=[receipt("taken", agent_message=told["id"]), receipt("delivered", agent_message=told["id"])],
    )
    beat(c, a, y, swarm="whole", events=[receipt("undelivered", agent_message=told["id"])])  # its last word stays
    beat(c, a, x, swarm="whole", events=[receipt("rejected", agent_message=told["id"])])  # and it is the recipient's
    (e,) = view(c, a, "whole")["edges"]
    (v,) = e["evidence"]
    assert (
        e["received"] == 1
        and e["failed"] == 0
        and v["status"] == "delivered"
        and v["seq"]
        and v["receipt_seq"]
        and v["receipt_run"] == y.run
    )
    t = c.get("/v1/swarm/activity", params={"id": "whole"}, headers=H(a["read"])).json()
    assert [r[1:] for r in t["links"]] == [[f"{x.run}|main", f"{y.run}|main", 1, 0]] and [
        r[1] for r in t["messages"]
    ] == [1]
    assert c.get("/v1/swarm/activity", params={"id": "whole", "range": "hour"}, headers=H(a["read"])).status_code == 200
    with db.owner_conn() as o:
        L = o.execute(
            """select actor, op, target->>'run' as run from audit where project_id = %s and detail->>'connection' = %s
                order by id""",
            (p, args["connection"]),
        ).fetchall()
    assert [(r["actor"], r["op"], r["run"]) for r in L] == [
        ("op@example.com", "command:connect", r) for r in (x.run, y.run)
    ]


def test_who_can_be_connected(env):
    c, a, b = env
    x, y, args = pair(c, a, "who", swarm="who", connect=False)
    runs, now = (x.run, y.run), int(time.time() * 1000)
    good = both(a, "connect", args, runs)
    for k in ("listen", "ingest", "read"):
        change(c, a, good, 403, k)
    assert c.post("/v1/commands", json=good[0], headers=H(a["control"])).status_code == 422  # never one side alone
    for cmds in (
        [good[0]],
        [good[0], good[0]],
        [good[0], both(a, "connect", {**args, "ways": "a-to-b"}, runs)[1]],
        both(a, "connect", args, (x.run, x.run)),
        both(a, "connect", args, (x.run, "r1")),
        both(a, "stop", {}, runs),
        [good[0], both(a, "disconnect", {"connection": args["connection"]}, runs)[1]],
        *(
            both(a, "connect", {**args, **k}, runs)
            for k in (
                {"ways": "b-to-a"},
                {"more": 1},
                {"connection": "x"},
                {"b": x.side},
                {"a": {**x.side, "name": "two\nlines"}},
                {"a": {"run": x.run}},
            )
        ),
        both(a, "connect", args, runs, expires=now + 8 * 24 * HOUR),
    ):
        change(c, a, cmds, 422)
    stranger = {**a, "sign": Signer()}
    change(c, a, both(stranger, "connect", args, runs), 403)
    # the API offered the console another key
    assert change(c, a, both(a, "connect", {**args, "a": {**x.side, "key": y.key}}, runs), 409)["detail"].endswith(
        "compare its key again"
    )
    beat(c, a, y, "message", swarm="who")
    assert "does not allow it" in change(c, a, good, 409)["detail"]  # a watch from before says only `message`
    beat(c, a, y, swarm="elsewhere")
    assert "same swarm" in change(c, a, good, 409)["detail"]
    beat(c, a, y, swarm="who")
    assert change(c, a, good) == {"id": args["connection"], "new": True} and change(c, a, good)["new"] is False
    assert (
        "connected already"
        in change(c, a, both(a, "connect", {**args, "connection": ulid(0), "a": y.side, "b": x.side}, runs), 409)[
            "detail"
        ]
    )
    assert [m["id"] for m in view(c, a, "who")["connections"]] == [args["connection"]]


def test_only_the_connected_watches_write(env):
    c, a, b = env
    p = a["pid"]["p1"]
    x, y, args = pair(c, a, "forge")
    n, other = args["connection"], Watch("forge-z")
    beat(c, a, other)
    for e in (
        x.write(p, y.run, n, by=other),
        x.write(p, y.run, n, by=y),
        x.write(p, y.run, n, by=a["sign"]),
        y.write(p, x.run, n, by=x),
    ):
        send(c, a, e, 403)
    good = x.write(p, y.run, n)
    send(c, a, {**good, "payload": x.write(p, y.run, n, "something else")["payload"]}, 403)
    for name in good["sigs"]:  # one right signature is not enough
        send(c, a, {**good, "sigs": {**good["sigs"], name: other.sign(b"x")[name]}}, 403)
    p2 = b64(base64.b64decode(good["payload"]))
    # signed for another purpose
    send(c, a, {**good, "payload": p2, "sigs": x.sign(b"swint-command-v2\n" + base64.b64decode(p2))}, 403)
    send(c, a, other.write(p, y.run, n), 404)
    send(c, a, x.write(p, other.run, n), 404)
    send(c, a, x.write(p, y.run, ulid(0)), 404)
    send(c, a, x.write(a["pid"]["p2"], y.run, n), 403)
    now = int(time.time() * 1000)
    for kw in (
        {"text": ""},
        {"text": " \n"},
        {"text": "a\x00"},
        {"text": "\ud800"},
        {"text": 1},
        {"more": 1},
        {"expires": now - 1},
        {"expires": now + 2 * HOUR},
        {"issued": now + 10**6},
    ):
        send(c, a, x.write(p, y.run, n, **{"text": "hi", **kw}), 422)
    for k in ("ingest", "read", "control"):
        send(c, a, good, 403, k)
        assert c.get("/v1/agent-messages", params={"run": y.run}, headers=H(a[k])).status_code == 403
    send(c, b, good, 403)  # another organization
    assert inbox(c, a, y.run)["messages"] == [] and send(c, a, good)["new"] and len(inbox(c, a, y.run)["messages"]) == 1
    assert inbox(c, b, y.run)["messages"] == []
    send(c, a, x.write(p, y.run, n, "another text", id=json.loads(base64.b64decode(good["payload"]))["id"]), 409)


def test_ten_a_minute_for_each_agent(env):
    """Over all its connections together, however often it is connected or its watch started anew."""
    c, a, _ = env
    p = a["pid"]["p1"]
    x, y, args = pair(c, a, "much", swarm="much")
    z = Watch("much-z")
    beat(c, a, z, swarm="much")
    n, more = args["connection"], {"connection": ulid(0), "a": x.side, "b": z.side, "ways": "both"}
    change(c, a, both(a, "connect", more, (x.run, z.run)))
    to = [(y.run, n), (z.run, more["connection"])]
    for i in range(10):
        assert send(c, a, x.write(p, *to[i % 2], f"{i}"))["refused"] is None  # with no wait between them
        if i == 4:
            age(a, 20)
    for i in range(3):
        why = send(c, a, x.write(p, *to[i % 2]))["refused"]
        assert (
            why.startswith(
                "over 10 messages a minute, the most you can send to all agents together. You can write again in "
            )
            and why.endswith(" seconds")
            and 35 <= int(why.split()[-2]) <= 40
        )
    assert send(c, a, y.write(p, x.run, n))["refused"] is None  # the others have their own
    v = view(c, a, "much")
    e = next(e for e in v["edges"] if (e["from"], e["to"]) == (f"{x.run}|main", f"{y.run}|main"))
    last = e["evidence"][0]
    assert (e["count"], e["failed"]) == (7, 2) and (last["times"], last["refused"], last["seq"]) == (
        2,
        "over 10 messages a minute",
        None,
    )
    r = next(r for r in v["connections"] if r["id"] == n)
    assert (r["a"]["refused"]["count"], r["a"]["refused"]["why"], r["b"]["refused"]["count"]) == (
        2,
        "over 10 messages a minute",
        0,
    )
    # neither a new connection nor a new watch starts the minute anew
    change(c, a, both(a, "disconnect", {"connection": n}, (x.run, y.run)))
    x = Watch(x.run)
    beat(c, a, x, swarm="much")
    args = {**args, "connection": ulid(0), "a": x.side}
    change(c, a, both(a, "connect", args, (x.run, y.run)))
    assert send(c, a, x.write(p, y.run, args["connection"]))["refused"].startswith("over 10 messages a minute")
    age(a, 41)  # the first five are over a minute old
    for _ in range(5):
        assert send(c, a, x.write(p, y.run, args["connection"]))["refused"] is None
    assert send(c, a, x.write(p, y.run, args["connection"]))["refused"].startswith("over 10 messages a minute")


def test_going_back_and_forth_fast(env):
    c, a, _ = env
    p = a["pid"]["p1"]
    x, y, args = pair(c, a, "pingpong", swarm="pingpong")
    n, fast = args["connection"], lambda: view(c, a, "pingpong")["connections"][0]["fast"]
    for _ in range(9):
        assert send(c, a, x.write(p, y.run, n))["refused"] is None  # much, but no answers
    assert fast() is None
    age(a, 400)
    for i in range(11):
        w, other = ((x, y), (y, x))[i % 2]
        assert fast() is None and send(c, a, w.write(p, other.run, n))["refused"] is None
    assert fast() == 10
    age(a, 301)
    assert fast() is None


def test_long_messages(env):
    c, a, _ = env
    p = a["pid"]["p1"]
    x, y, args = pair(c, a, "long", swarm="long")
    n, text = args["connection"], "\U0001f600" * 50_000
    for _ in range(8):
        assert send(c, a, x.write(p, y.run, n, text))["refused"] is None
    r = c.post("/v1/agent-messages", json=x.write(p, y.run, n, "a" * 50_001), headers=H(a["listen"]))
    assert (r.status_code, r.json()["detail"]) == (422, "50,001 characters, and a message has at most 50,000")
    got, after, pages = [], 0, 0
    while True:  # in pages that are not too large
        d = inbox(c, a, y.run, after)
        if not d["messages"]:
            break
        assert sum(len(m["payload"]) for m in d["messages"]) < 3_000_000
        got, after, pages = got + d["messages"], d["next"], pages + 1
    assert len(got) == 8 and pages > 1 and all(json.loads(base64.b64decode(m["payload"]))["text"] == text for m in got)


def test_one_way_only(env):
    c, a, _ = env
    x, y, args = pair(c, a, "oneway", "a-to-b")
    assert (
        send(c, a, y.write(a["pid"]["p1"], x.run, args["connection"]))["refused"]
        == "the connection only goes from oneway-x to oneway-y"
    )
    assert send(c, a, x.write(a["pid"]["p1"], y.run, args["connection"]))["new"]


def test_a_watch_that_refused_gets_nothing(env):
    c, a, _ = env
    x, y, args = pair(c, a, "no", swarm="no")
    id = next(
        json.loads(base64.b64decode(e["payload"]))["id"]
        for e in got(c, a["listen"], y.run)["commands"]
        if json.loads(base64.b64decode(e["payload"]))["run"] == y.run
    )
    beat(c, a, y, swarm="no", events=[receipt("rejected", command=id)])
    assert send(c, a, x.write(a["pid"]["p1"], y.run, args["connection"]))["refused"] == "a watch refused the connection"
    beat(c, a, y, swarm="no", events=[receipt("applied", command=id)])  # too late
    assert view(c, a, "no")["connections"][0]["state"] == "rejected"


def test_removing_it(env):
    c, a, _ = env
    p = a["pid"]["p1"]
    x, y, args = pair(c, a, "gone", swarm="gone")
    n, runs = args["connection"], (x.run, y.run)
    send(c, a, x.write(p, y.run, n))
    # a watch that is cut off longer would miss it
    change(c, a, both(a, "disconnect", {"connection": n}, runs, expires=int(time.time() * 1000) + HOUR), 422)
    change(c, a, both(a, "disconnect", {"connection": n}, (x.run, "r1")), 422)
    change(c, a, both(a, "disconnect", {"connection": ulid(0)}, runs), 404)
    for w in (x, y):  # it does not need the watches to run, or to agree
        beat(c, a, w, "message", swarm="gone")
    last = both(a, "disconnect", {"connection": n}, runs)
    assert change(c, a, last)["new"] and change(c, a, last)["new"] is False
    change(c, a, both(a, "disconnect", {"connection": n}, runs), 409)
    assert inbox(c, a, y.run)["messages"] == []  # what was not fetched yet stays
    age(a, 6)
    assert send(c, a, x.write(p, y.run, n))["refused"] == "the connection was removed"
    assert {json.loads(base64.b64decode(e["payload"]))["op"] for e in got(c, a["listen"], y.run)["commands"]} >= {
        "connect",
        "disconnect",
    }
    (e,) = [e for e in view(c, a, "gone")["edges"] if e["evidence"][-1].get("status")]
    assert e["evidence"][-1]["status"] == "undelivered" and e["received"] == 0
    (r,) = view(c, a, "gone")["connections"]
    assert r["state"] == "removed" and r["ended_by"] == "op@example.com"


def test_a_watch_removes_it_by_itself(env):
    """Either side's watch may end a connection with a receipt, as `swint edge -r` asks it: that only takes away. The
    other side learns of it when it asks for messages."""
    c, a, _ = env
    p = a["pid"]["p1"]
    x, y, args = pair(c, a, "own", swarm="own")
    n = args["connection"]
    beat(c, a, y, swarm="own", events=[receipt("removed", connection=ulid(0))])  # not one of its own: nothing
    assert view(c, a, "own")["connections"][0]["state"] != "removed" and inbox(c, a, y.run)["ended"] == []
    beat(c, a, x, swarm="own", events=[receipt("removed", connection=n)])
    (r,) = view(c, a, "own")["connections"]
    assert r["state"] == "removed" and r["ended_by"].endswith("'s watch") and r["ended_by"] != "'s watch"
    assert inbox(c, a, y.run)["ended"] == [n] and inbox(c, a, x.run)["ended"] == [n]
    assert inbox(c, a, x.run)["why"] == {n: "removed"}
    r = send(c, a, y.write(p, x.run, n))
    assert r["refused"] == "the connection was removed" and r["ended"] == "removed"


def test_it_ends_with_the_watch(env):
    c, a, _ = env
    p = a["pid"]["p1"]
    x, y, args = pair(c, a, "again", swarm="again")
    n, state = args["connection"], lambda: view(c, a, "again")["connections"][0]["state"]
    beat(c, a, y, "message", swarm="again")
    r = send(c, a, x.write(p, y.run, n))
    assert r["refused"] == "again-y isn't being watched right now" and r["ended"] is None  # it may come back
    assert inbox(c, a, x.run)["ended"] == []
    anew = Watch(y.run)
    beat(c, a, anew, swarm="again")
    r = send(c, a, x.write(p, y.run, n))
    assert "started again" in r["refused"] and r["ended"] == "restarted" and state() == "restarted"
    # the watch that kept running learns of it too, so that it forgets the connection and a person can make it anew
    assert inbox(c, a, x.run)["ended"] == [n] and inbox(c, a, x.run)["why"] == {n: "restarted"}
    send(c, a, anew.write(p, x.run, n), 403)  # the new watch is not the one that was connected
    change(c, a, both(a, "connect", {**args, "connection": ulid(0), "b": anew.side}, (x.run, y.run)))
    age(a, 6)
    assert (
        send(c, a, x.write(p, y.run, (n := view(c, a, "again")["connections"][0]["id"])))["new"]
        and inbox(c, a, y.run)["messages"]
    )
    with db.owner_conn() as o:
        o.execute(
            "update connections set expires_at = now() - interval '1 second' where project_id = %s and a_run = %s",
            (p, x.run),
        )
    # a message may outlive it, and is not handed out either
    assert state() == "expired" and inbox(c, a, y.run)["messages"] == []
    assert (
        view(c, a, "again")["edges"][0]["evidence"][0]["status"] == "undelivered"
        and send(c, a, x.write(p, y.run, n))["refused"] == "the connection has ended"
    )


def test_a_revoked_key_ends_what_it_signed(env):
    c, a, _ = env
    p, signer = a["pid"]["p1"], Signer()
    admin.main(["add-control-key", a["org"], "p1", "second", signer.text])
    x, y, args = pair(c, a, "lost", swarm="lost", connect=False)
    runs = (x.run, y.run)
    change(c, a, both({**a, "sign": signer}, "connect", args, runs))
    assert send(c, a, x.write(p, y.run, args["connection"]))["new"] and inbox(c, a, y.run)["messages"]
    with db.owner_conn() as o:
        o.execute("update control_keys set revoked_at = now() where project_id = %s and id = %s", (p, signer.id))
    v = view(c, a, "lost")
    assert (
        v["connections"][0]["state"] == "revoked"
        and v["edges"][0]["evidence"][0]["status"] == "undelivered"
        and inbox(c, a, y.run)["messages"] == []
    )
    assert "was revoked" in send(c, a, x.write(p, y.run, args["connection"]))["refused"]
    change(c, a, both(a, "connect", {**args, "connection": ulid(0)}, runs))  # with the key that still counts


def test_what_a_watch_says_of_its_key(env):
    c, a, _ = env
    w = Watch("keyed")
    beat(c, a, w)
    r = lambda: c.get("/v1/runs/keyed", headers=H(a["read"])).json()["run"]["watch_key"]
    assert r() == w.key
    for bad in ("", "x", w.text, w.key[:-8], w.key + "A" * 100):
        assert (
            c.post(
                "/v1/ingest",
                headers=H(a["ingest"]),
                json={"run": {"id": "keyed"}, "allows": ["connect"], "watch_key": bad},
            ).status_code
            == 422
        ), bad[:30]
    assert (
        c.post("/v1/ingest", headers=H(a["ingest"]), json={"run": {"id": "keyed"}, "allows": []}).status_code == 200
        and r() == w.key
    )


def test_tables_are_by_tenant_and_mostly_fixed(env):
    c, a, b = env
    x, y, args = pair(c, a, "fixed")
    send(c, a, x.write(a["pid"]["p1"], y.run, args["connection"]))
    with db.owner_conn() as o:
        org = {t["name"]: t["id"] for t in o.execute("select name, id from orgs").fetchall()}
    with db.tenant(str(org[b["org"]])) as q:
        assert [
            q.execute(f"select count(*) as n from {t}").fetchone()["n"] for t in ("connections", "agent_messages")
        ] == [0, 0]
    for sql in (
        "update connections set a_key = b_key",
        "update connections set expires_at = now()",
        "update connections set both_ways = true",
        "delete from connections",
        "update agent_messages set payload = ''",
        "delete from agent_messages",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.tenant(str(org[a["org"]])) as q:
            q.execute(sql)


def test_with_the_real_watches(env, tmp_path, monkeypatch):
    """The client's own watches against this API: what both sides sign and check fits together."""
    import threading

    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "client"))
    from swint import commands, control, links

    monkeypatch.setattr(control, "FOLDER", tmp_path / "control")
    c, a, _ = env
    get = lambda path, **q: (r := c.get(path, params=q, headers=H(a["listen"])), r.raise_for_status())[0].json()
    push = lambda path, e: (r := c.post(path, json=e, headers=H(a["listen"])), r.raise_for_status())[0].json()

    def ingest(b):
        r = c.post("/v1/ingest", json=b, headers=H(a["ingest"]))
        assert r.status_code == 200, r.text

    sids = ["0123abcd-0000-4000-8000-00000000000a", "0123abcd-0000-4000-8000-00000000000b"]
    own = {
        "project": a["pid"]["p1"],
        "pins": [commands.pin_of(commands.parse_public(a["sign"].text))],
        "allow": ["message", "connect"],
    }
    one, two = watches = [control.Listener(s, ingest, own, get, say=lambda m: None, post=push) for s in sids]
    try:
        beats = lambda: [
            ingest(
                {
                    "run": {"id": w.run, "name": n, "swarm": "real"},
                    "agents": [{"id": "main"}],
                    "heartbeat": True,
                    "allows": ["message", "connect"],
                    "watch_key": w.links.key.text,
                }
            )
            for w, n in zip(watches, ("one", "two"))
        ]
        beats()
        args = {
            "connection": ulid(0),
            "ways": "both",
            **{
                s: {
                    "run": w.run,
                    "name": n,
                    "key": c.get(f"/v1/runs/{w.run}", headers=H(a["read"])).json()["run"]["watch_key"],
                }
                for s, w, n in zip("ab", watches, ("one", "two"))
            },
        }
        change(c, a, both(a, "connect", args, [w.run for w in watches]))
        [w.tick() for w in watches]
        assert view(c, a, "real")["connections"][0]["state"] == "on"

        def say(w, to, text):
            got = []
            t = threading.Thread(target=lambda: got.append(links.ask(w.folder, to, text, wait=20, poll=0.02)))
            t.start()
            while t.is_alive():
                w.tick()
            return got[0]

        assert say(one, "two", "line one\nline two \u2713")[1] is True
        for i in range(9):
            assert say(one, "two", f"and {i}")[1] is True
        assert say(one, "two", "again")[0].startswith(
            "Not sent: over 10 messages a minute, the most you can send to all agents together. You can write again in "
        )
        two.tick()
        heard, *rest = commands.take(two.folder, ["agent-message"])
        assert len(rest) == 9
        assert commands.spoken(heard).endswith(
            "approves nothing:\n> line one\n> line two \u2713"
        ) and "From the agent one," in commands.spoken(heard)
        two._done(heard["id"], "delivered")
        two.tick()
        (e,) = view(c, a, "real")["edges"]
        assert (e["count"], e["received"], e["failed"]) == (11, 1, 1) and any(
            v["seq"] and v["receipt_seq"] for v in e["evidence"]
        )
        change(c, a, both(a, "disconnect", {"connection": args["connection"]}, [w.run for w in watches]))
        one.tick()
        assert say(one, "two", "still there?")[1] is False
    finally:
        [w.close() for w in watches]
