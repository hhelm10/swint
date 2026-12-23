"""Alerts in groups, and a person's own dismissals: open is one thing everywhere, a dismissal is theirs alone and only
in workspaces they can read, a new alert of the group opens it again, and Undo cannot undo a newer dismissal."""

import secrets
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from test_api import H, ulid
from test_connect import Home, owner, someone
from test_people import allowed, env, run_admin  # noqa: F401

from swint_server import db, findings


def alert(text=None, about="w-1", severity="warning", **more):
    return {"type": "alert", "about": about, "severity": severity, **({"summary": text} if text else {}), **more}


def send(c, ingest, run, payloads, swarm=None, ts=None):
    """Alerts (or any annotations) in one batch; their ids."""
    ts = ts or datetime.now(timezone.utc)
    ids = [ulid(secrets.randbits(60)) for _ in payloads]
    b = {
        "run": {"id": run, "name": run, **({"swarm": swarm, "swarm_name": swarm} if swarm else {})},
        "agents": [{"id": "monitor"}],
        "events": [
            {"id": i, "ts": ts.isoformat(), "kind": "annotation", "agent_id": "monitor", "payload": p}
            for i, p in zip(ids, payloads)
        ],
    }
    r = c.post("/v1/ingest", json=b, headers=H(ingest))
    assert r.status_code == 200, r.text
    return ids


def decide(c, ingest, run, parent):
    e = {"type": "decision", "action": "continue", "reason": "fine"}
    b = {
        "run": {"id": run, "name": run},
        "events": [
            {
                "id": ulid(secrets.randbits(60)),
                "ts": datetime.now(timezone.utc).isoformat(),
                "kind": "annotation",
                "agent_id": "gate",
                "parent_id": parent,
                "payload": e,
            }
        ],
    }
    assert c.post("/v1/ingest", json=b, headers=H(ingest)).status_code == 200


def opened(c, k, code=200, project=None, **params):
    h = {**H(k), **({"Swint-Project": project} if project else {})}
    r = c.get("/v1/alerts/open", params=params, headers=h)
    assert r.status_code == code, r.text
    return r.json()


def post(c, k, what, code=200, project=None, **body):
    h = {**H(k), **({"Swint-Project": project} if project else {})}
    r = c.post(f"/v1/alerts/{what}", json=body, headers=h)
    assert r.status_code == code, r.text
    return r.json()


def by_cause(d):
    return {g["cause"]: g for g in d["groups"]}


class Place:
    """A person with a session in a workspace of their own, and a key that sends there."""

    def __init__(self, env):
        self.c = env[0]
        self.p = someone(env)
        self.home = Home(self.c, self.p)
        self.ingest = self.home.key("ingest")
        self.run = "cc-" + uuid.uuid4().hex[:8]


@pytest.fixture
def place(env):
    return Place(env)


def test_dismiss_then_a_new_one_opens_it_and_undo(place):
    c, k, run = place.c, place.p.key, place.run
    send(c, place.ingest, run, [alert(f"watcher silent for {n} minutes") for n in (14, 15, 16)], swarm="fleet")
    send(c, place.ingest, run, [alert("loops", plugins=["b.loop", "a.dead-end", "b.loop", 7])])
    send(c, place.ingest, run, [alert("fyi", severity="info"), alert("no severity", severity=None)])
    d = opened(c, k)
    g = by_cause(d)
    silent = g["watcher silent for <duration>"]
    assert silent["count"] == 3 and silent["open"] == 3 and silent["waiting"] == 3 and silent["state"] == "open"
    assert g["a.dead-end, b.loop"]["open"] == 1 and g["fyi"]["state"] == "info" and g["no severity"]["open"] == 1
    assert d["totals"] == {
        "open_groups": 3,
        "open_events": 5,
        "alarm_groups": 0,
        "waiting": 6,
        "pending": 5,
        "dismissed_groups": 0,
        "decided_groups": 0,
        "info_groups": 1,
    }
    assert d["swarms"]["fleet"]["open_groups"] == 3 and d["runs"][run]["open_events"] == 5
    said = post(c, k, "dismiss", run_id=run, seq=silent["latest"]["seq"])
    assert said == {"group": silent["group"], "through_seq": silent["latest"]["seq"]}
    # an older alert of the group does not take the watermark back
    older = post(c, k, "dismiss", run_id=run, seq=silent["latest"]["seq"] - 2)
    assert older["through_seq"] == silent["latest"]["seq"]
    s = by_cause(opened(c, k))["watcher silent for <duration>"]
    assert s["state"] == "dismissed" and s["open"] == 0 and s["waiting"] == 3  # still waiting for a decision
    assert s["dismissed"]["through_seq"] == said["through_seq"]
    assert opened(c, k)["totals"]["open_groups"] == 2 and opened(c, k)["totals"]["dismissed_groups"] == 1
    # the same thing again, later: open again, with only the new one
    send(c, place.ingest, run, [alert("Watcher silent for 1 hour")])
    s = by_cause(opened(c, k))["watcher silent for <duration>"]
    assert s["state"] == "open" and s["open"] == 1 and s["waiting"] == 4 and s["count"] == 4
    # dismissed again; a page still holding the first watermark cannot undo the newer dismissal
    again = post(c, k, "dismiss", run_id=run, seq=s["latest"]["seq"])
    post(c, k, "undismiss", 409, run_id=run, group=s["group"], through_seq=said["through_seq"])
    assert by_cause(opened(c, k))["watcher silent for <duration>"]["state"] == "dismissed"
    assert post(c, k, "undismiss", run_id=run, group=s["group"], through_seq=again["through_seq"]) == {"undone": True}
    assert post(c, k, "undismiss", run_id=run, group=s["group"], through_seq=again["through_seq"]) == {"undone": False}
    assert by_cause(opened(c, k))["watcher silent for <duration>"]["open"] == 4


def test_what_makes_a_group(place):
    """Times and durations do not split a group; other numbers do. A stable detector and rule win over the text, and
    plugins over the text."""
    c, k, run = place.c, place.p.key, place.run
    send(
        c,
        place.ingest,
        run,
        [
            alert("silent for 14 minutes"),
            alert("Silent for 15 min"),
            alert("silent for 90s"),
            alert("no answer since 2026-12-22T10:00:00Z"),
            alert("no answer since 2026-12-22 11:30"),
            alert("no answer since 10:45 pm"),
            alert("3 agents stuck"),
            alert("4 agents stuck"),
            alert("first words", detector="marc.watch", rule="R7"),
            alert("other words entirely", detector="marc.watch", rule="R7"),
            alert("same rule, another agent", about="w-2", detector="marc.watch", rule="R7"),
            alert("x", plugins=["p.b", "p.a"]),
            alert("y", plugins=["p.a", "p.b", "p.a"]),
            alert("silent for 14 minutes", about="w-2"),
        ],
    )
    gs = opened(c, k)["groups"]
    n = lambda cause, about="w-1": [g["count"] for g in gs if g["cause"] == cause and g["about"] == about]
    assert n("silent for <duration>") == [3] and n("no answer since <time>") == [3]
    assert n("3 agents stuck") == [1] and n("4 agents stuck") == [1]
    assert (
        n("R7") == [2] and n("R7", "w-2") == [1] and n("p.a, p.b") == [2] and n("silent for <duration>", "w-2") == [1]
    )
    assert len({g["group"] for g in gs}) == len(gs) == 8


def test_another_person_in_the_same_workspace_sees_their_own(env, place):
    """Two people in one workspace, which today needs one rule of the database set aside."""
    c, p, run = place.c, place.p, place.run
    q = someone(env)
    try:
        owner("alter table members drop constraint one_person_each")
        owner("update members set org_id = %s where person_id = %s", place.home.org, q_person(q))
        owner(
            "update web_sessions set org_id = %s, project_id = %s where person_id = %s",
            place.home.org,
            place.home.id,
            q_person(q),
        )
        send(c, place.ingest, run, [alert("disk full"), alert("loop", plugins=["x"])])
        mine = by_cause(opened(c, p.key))
        assert by_cause(opened(c, q.key))["disk full"]["group"] == mine["disk full"]["group"]
        post(c, p.key, "dismiss", run_id=run, seq=mine["disk full"]["latest"]["seq"])
        assert opened(c, p.key)["totals"]["open_groups"] == 1
        theirs = opened(c, q.key)
        assert theirs["totals"]["open_groups"] == 2 and by_cause(theirs)["disk full"]["dismissed"] is None
        # their undo of the same group changes nothing of mine
        g, through = mine["disk full"]["group"], mine["disk full"]["latest"]["seq"]
        assert post(c, q.key, "undismiss", run_id=run, group=g, through_seq=through) == {"undone": False}
        assert by_cause(opened(c, p.key))["disk full"]["state"] == "dismissed"
        post(c, q.key, "dismiss", run_id=run, seq=mine["x"]["latest"]["seq"])
        assert by_cause(opened(c, p.key))["x"]["state"] == "open"
        assert owner("select count(*) as n from alert_dismissals where run_id = %s", run)[0]["n"] == 2
    finally:
        owner("delete from alert_dismissals where person_id = %s", q_person(q))
        owner("update web_sessions set ended_at = now() where person_id = %s", q_person(q))
        owner("update members set org_id = %s where person_id = %s", q.at["workspace"], q_person(q))
        owner("alter table members add constraint one_person_each unique (org_id)")


def q_person(q):
    return owner("select id from people where google_sub = %s", q.sub)[0]["id"]


def test_two_sessions_of_one_person(place):
    c, p, run = place.c, place.p, place.run
    first = p.key
    p.sign_in()
    assert p.key != first
    send(c, place.ingest, run, [alert("disk full")])
    g = opened(c, first)["groups"][0]
    said = post(c, first, "dismiss", run_id=run, seq=g["latest"]["seq"])
    assert opened(c, p.key)["groups"][0]["state"] == "dismissed"
    assert post(c, p.key, "undismiss", run_id=run, group=g["group"], through_seq=said["through_seq"])["undone"]
    assert opened(c, first)["groups"][0]["state"] == "open"


def test_separate_projects_of_one_workspace(env):
    c, org = env[0], f"two-{uuid.uuid4().hex[:8]}"
    for x in (("create-org", org), ("create-project", org, "zeta"), ("create-project", org, "alpha")):
        run_admin(*x)
    p = allowed(env, "--org", org)
    p.sign_in()
    zeta, alpha = (x["id"] for x in p.get("/v1/session").json()["projects"])
    from test_api import key

    for name in ("zeta", "alpha"):
        send(c, key(org, "i", "--scopes", "ingest", "--project", name), f"in-{name}", [alert(f"trouble in {name}")])
    a = opened(c, p.key, project=alpha)["groups"]
    assert [g["cause"] for g in a] == ["trouble in alpha"]
    assert [g["cause"] for g in opened(c, p.key, project=zeta)["groups"]] == ["trouble in zeta"]
    # alpha's alert, named in zeta: no such alert there
    post(c, p.key, "dismiss", 404, project=zeta, run_id="in-alpha", seq=a[0]["latest"]["seq"])
    said = post(c, p.key, "dismiss", project=alpha, run_id="in-alpha", seq=a[0]["latest"]["seq"])
    assert opened(c, p.key, project=zeta)["totals"]["dismissed_groups"] == 0
    assert opened(c, p.key, project=alpha)["totals"]["dismissed_groups"] == 1
    g = {"run_id": "in-alpha", "group": said["group"], "through_seq": said["through_seq"]}
    assert post(c, p.key, "undismiss", project=zeta, **g) == {"undone": False}
    assert post(c, p.key, "undismiss", project=alpha, **g) == {"undone": True}


def test_another_workspace_is_refused(env, place):
    c, run = place.c, place.run
    send(c, place.ingest, run, [alert("disk full")])
    g = opened(c, place.p.key)["groups"][0]
    q = someone(env)
    post(c, q.key, "dismiss", 404, run_id=run, seq=g["latest"]["seq"])
    assert post(c, q.key, "undismiss", run_id=run, group=g["group"], through_seq=g["latest"]["seq"])["undone"] is False
    assert opened(c, q.key)["groups"] == [] and opened(c, q.key, project=place.home.id, code=404)
    assert not owner("select 1 from alert_dismissals where run_id = %s", run)


def test_only_the_key_of_a_session_dismisses(place):
    c, run = place.c, place.run
    send(c, place.ingest, run, [alert("disk full")])
    g = opened(c, place.p.key)["groups"][0]
    post(c, place.p.key, "dismiss", run_id=run, seq=g["latest"]["seq"])
    read = place.home.key("read")
    # any other key reads every alert as not dismissed
    assert opened(c, read)["groups"][0]["state"] == "open"
    for k in (read, place.home.key("operate"), place.home.key("control"), place.ingest):
        post(c, k, "dismiss", 403, run_id=run, seq=g["latest"]["seq"])
        post(c, k, "undismiss", 403, run_id=run, group=g["group"], through_seq=g["latest"]["seq"])
    for bad in ({"run_id": run, "seq": -1}, {"run_id": run, "seq": 1, "by": "x"}, {"run_id": "", "seq": 1}):
        post(c, place.p.key, "dismiss", 422, **bad)
    post(c, place.p.key, "undismiss", 422, run_id=run, group="nope", through_seq=1)
    post(c, place.p.key, "dismiss", 404, run_id=run, seq=g["latest"]["seq"] + 10_000_000)


def test_a_decided_alert_is_not_open(place):
    c, k, run = place.c, place.p.key, place.run
    ids = send(c, place.ingest, run, [alert("disk full", severity="alarm"), alert("disk full", severity="alarm")])
    decide(c, place.ingest, run, ids[0])
    g = opened(c, k)["groups"][0]
    assert g["open"] == 1 and g["waiting"] == 1 and g["open_severity"] == "alarm"
    assert opened(c, k)["totals"]["alarm_groups"] == 1
    decide(c, place.ingest, run, ids[1])
    g = opened(c, k)["groups"][0]
    assert g["state"] == "decided" and g["open"] == 0 and g["waiting"] == 0
    post(c, k, "dismiss", run_id=run, seq=g["latest"]["seq"])
    assert opened(c, k)["groups"][0]["state"] == "decided"  # decided wins over dismissed
    t = opened(c, k)["totals"]
    assert t["decided_groups"] == 1 and t["dismissed_groups"] == 0 and t["open_groups"] == 0


def test_counts_come_before_the_page(place):
    c, k, run = place.c, place.p.key, place.run
    send(
        c,
        place.ingest,
        run,
        [alert(f"trouble number {i}", severity="alarm" if i == 3 else "warning") for i in range(5)],
    )
    first = opened(c, k, limit=2)
    assert len(first["groups"]) == 2 and first["totals"]["open_groups"] == 5 and first["next"] == "2"
    assert first["groups"][0]["cause"] == "trouble number 3"  # the most severe first, then the newest
    assert [g["cause"] for g in first["groups"]][1] == "trouble number 4"
    rest = opened(c, k, limit=2, cursor="2")
    last = opened(c, k, limit=2, cursor="4")
    assert len(rest["groups"]) == 2 and len(last["groups"]) == 1 and last["next"] is None
    assert len({g["group"] for g in first["groups"] + rest["groups"] + last["groups"]}) == 5
    post(c, k, "dismiss", run_id=run, seq=first["groups"][1]["latest"]["seq"])
    d = opened(c, k, state="dismissed", limit=1)
    assert [g["cause"] for g in d["groups"]] == ["trouble number 4"] and d["totals"]["open_groups"] == 4
    assert [g["state"] for g in opened(c, k, state="open")["groups"]] == ["open"] * 4
    # a run or a swarm counts the same way
    assert opened(c, k, run=run)["totals"] == d["totals"] and opened(c, k, run="other")["totals"]["open_groups"] == 0
    opened(c, k, 422, cursor="x")
    opened(c, k, 422, limit=201)


def test_an_open_group_tells_of_its_open_alert(place):
    """A newer alert of the group that is only information neither hides the open alarm's text nor waits for anyone."""
    c, k, run = place.c, place.p.key, place.run
    rule = {"detector": "disk", "rule": "full"}
    send(c, place.ingest, run, [alert("disk 99% full", severity="alarm", **rule)])
    send(c, place.ingest, run, [alert("disk checked", severity="info", **rule)])
    (g,) = opened(c, k)["groups"]
    assert g["state"] == "open" and g["count"] == 2 and g["latest"]["text"] == "disk checked"
    assert g["latest_open"]["text"] == "disk 99% full" and g["latest_open"]["severity"] == "alarm"
    assert g["waiting"] == 2 and g["pending"] == 1
    t = opened(c, k)["totals"]
    assert t["waiting"] == 2 and t["pending"] == 1


def test_the_latest_alert_of_a_group_is_its_newest_by_seq(place):
    """Dismissal goes by seq, so the latest alert does too, even when an older one was received later."""
    c, k, run = place.c, place.p.key, place.run
    rule = {"detector": "disk", "rule": "full"}
    first, second = send(c, place.ingest, run, [alert("disk 98% full", **rule), alert("disk 99% full", **rule)])
    now = datetime.now(timezone.utc)
    for i, at in ((first, now), (second, now - timedelta(minutes=1))):
        owner("update events set received_at = %s where project_id = %s and id = %s", at, place.home.id, i)
    (g,) = opened(c, k)["groups"]
    assert g["open"] == 2 and g["latest"]["text"] == g["latest_open"]["text"] == "disk 99% full"
    post(c, k, "dismiss", run_id=run, seq=g["latest_open"]["seq"])
    (g,) = opened(c, k)["groups"]
    assert g["state"] == "dismissed" and g["open"] == 0


def test_counts_say_when_there_were_too_many_alerts(place):
    """At most 20,000 alerts of a window are looked at, the newest: the answer says so when there were more."""
    c, k, run = place.c, place.p.key, place.run
    (first,) = send(c, place.ingest, run, [alert("flood")], swarm="fleet")
    send(c, place.ingest, "cc-quiet", [alert("one thing")], swarm="calm")
    owner(
        """insert into events (project_id, id, org_id, run_id, agent_id, ts, kind, payload)
           select project_id, id || '-' || n, org_id, run_id, agent_id, ts, kind, payload
             from events, generate_series(1, 20000) n where project_id = %s and id = %s""",
        place.home.id,
        first,
    )
    every = opened(c, k, limit=5)
    assert every["incomplete"] is True and every["totals"]["open_events"] == 20_000
    assert opened(c, k, swarm="fleet")["incomplete"] is True
    calm = opened(c, k, swarm="calm")
    assert calm["incomplete"] is False and calm["totals"]["open_events"] == 1


def test_the_last_seven_days_by_when_swint_received_them(place, monkeypatch):
    c, k, run = place.c, place.p.key, place.run
    as_of = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=1)
    monkeypatch.setattr(findings, "clock", lambda: as_of)
    # a late arrival: sent long ago by its own clock, received now, so it counts
    send(c, place.ingest, run, [alert("late")], ts=as_of - timedelta(days=30))
    ids = send(c, place.ingest, run, [alert("at the edge"), alert("just before"), alert("too new")])
    for i, at in zip(ids, (as_of - timedelta(days=7), as_of - timedelta(days=7, microseconds=1), as_of)):
        owner("update events set received_at = %s where project_id = %s and id = %s", at, place.home.id, i)
    d = opened(c, k)
    assert sorted(g["cause"] for g in d["groups"]) == ["at the edge", "late"]
    assert d["as_of"].startswith(as_of.isoformat()[:19]) and d["totals"]["open_groups"] == 2
    # the swarm's findings say which ones are outside, and never that they are dismissed
    send(c, place.ingest, run, [], swarm="fleet")
    f = c.get("/v1/swarm/findings", params={"id": "fleet"}, headers=H(k)).json()
    by = {a["summary"]: a for a in f["alerts"]}
    assert by["just before"]["in_window"] is False and by["just before"]["open"] is False
    assert by["just before"]["dismissed"] is False and by["late"]["open"] is True and by["at the edge"]["open"]


def test_findings_and_recent_name_the_same_groups(place):
    c, k, run = place.c, place.p.key, place.run
    send(c, place.ingest, run, [alert("disk full"), alert("silent for 3 minutes")], swarm="fleet")
    groups = {g["cause"]: g["group"] for g in opened(c, k)["groups"]}
    f = c.get("/v1/swarm/findings", params={"id": "fleet"}, headers=H(k)).json()
    assert {a["summary"]: a["group"] for a in f["alerts"]} == {
        "disk full": groups["disk full"],
        "silent for 3 minutes": groups["silent for <duration>"],
    }
    r = c.get("/v1/recent", headers=H(k)).json()
    assert {i["group"] for i in r["items"] if i["kind"] == "alert"} == set(groups.values())
    post(c, k, "dismiss", run_id=run, seq=opened(c, k)["groups"][0]["latest"]["seq"])
    f = c.get("/v1/swarm/findings", params={"id": "fleet"}, headers=H(k)).json()
    assert sorted(a["open"] for a in f["alerts"]) == [False, True]
    assert f["totals"]["waiting"] == 2  # a dismissal decides nothing


def test_swarms_are_counted_before_the_page(place):
    c, k = place.c, place.p.key
    now = datetime.now(timezone.utc)
    send(c, place.ingest, "busy-1", [alert("x")], swarm="busy", ts=now)
    send(c, place.ingest, "old-1", [alert("x")], swarm="old", ts=now - timedelta(days=3))
    send(c, place.ingest, "loose-1", [alert("x")], ts=now)
    send(c, place.ingest, "loose-2", [alert("x")], ts=now - timedelta(days=3))
    d = c.get("/v1/swarms", headers=H(k)).json()
    assert {s["id"]: s["active"] for s in d["swarms"]} == {"busy": 1, "old": 0}
    assert d["counts"] == {
        "swarms": {"active": 1, "inactive": 1},
        "assets": {"active": 0, "inactive": 0},
        "loose": {"sessions": 2, "active": 1},
    }


def test_a_run_that_goes_takes_its_dismissals(place):
    c, k, run = place.c, place.p.key, place.run
    send(c, place.ingest, run, [alert("disk full")])
    post(c, k, "dismiss", run_id=run, seq=opened(c, k)["groups"][0]["latest"]["seq"])
    owner("delete from events where project_id = %s and run_id = %s", place.home.id, run)
    owner("delete from agents where project_id = %s and run_id = %s", place.home.id, run)
    owner("delete from runs where project_id = %s and id = %s", place.home.id, run)
    assert not owner("select 1 from alert_dismissals where run_id = %s", run)


def test_the_database_refuses_other_workspaces(env, place):
    """With the API out of the way: the functions and the table, called for another org."""
    c, p, run = place.c, place.p, place.run
    send(c, place.ingest, run, [alert("disk full")])
    g = opened(c, p.key)["groups"][0]
    q = someone(env)
    (mine,) = owner("select id from web_sessions where prefix = %s", p.key.split("_")[1])
    with db.tenant(Home(c, q).org) as x:
        assert x.execute("select swint_person(%s) as p", (mine["id"],)).fetchone()["p"] is None
        args = (mine["id"], place.home.id, run, g["group"], g["latest"]["seq"])
        assert x.execute("select swint_dismiss(%s, %s, %s, %s, %s) as x", args).fetchone()["x"] is None
    post(c, p.key, "dismiss", run_id=run, seq=g["latest"]["seq"])
    with db.tenant(Home(c, q).org) as x:
        assert x.execute("select * from alert_dismissals where run_id = %s", (run,)).fetchall() == []
        assert x.execute("select swint_undismiss(%s, %s, %s, %s, %s) as x", args).fetchone()["x"] == "none"
    # their own org, but another workspace's session: nobody
    (theirs,) = owner("select id from web_sessions where prefix = %s", q.key.split("_")[1])
    with db.tenant(place.home.org) as x:
        assert x.execute("select swint_person(%s) as p", (theirs["id"],)).fetchone()["p"] is None
        assert (
            x.execute("select swint_dismiss(%s, %s, %s, %s, %s) as x", (theirs["id"], *args[1:])).fetchone()["x"]
            is None
        )
    for sql in (
        "insert into alert_dismissals (org_id, project_id, person_id, run_id, group_key, through_seq) "
        "select org_id, project_id, person_id, run_id, group_key, 0 from alert_dismissals limit 1",
        "update alert_dismissals set through_seq = 0",
        "delete from alert_dismissals",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.tenant(place.home.org) as x:
            x.execute(sql)
    assert owner("select count(*) as n from alert_dismissals where run_id = %s", run)[0]["n"] == 1
