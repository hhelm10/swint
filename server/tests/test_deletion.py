"""Deleting sessions and assets for which nothing arrived for days: all of it or nothing, only when switched on,
and never half of one back."""

import json
import re
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event

import psycopg
import pytest
from test_api import H, batch, ulid
from test_commands import env as watched  # noqa: F401
from test_connect import connected, owner
from test_connections import pair
from test_connections import send as write
from test_people import env as people  # noqa: F401
from test_runners import DESIGNS, about, launch_design, record, step
from test_runners import env as launched  # noqa: F401

from swint_server import admin, db, deletion

# Every table, and why it is safe. A new one has to be added here, after thinking about what it keeps of a run.
EMPTIED = {
    "agent_messages",
    "alert_dismissals",
    "agents",
    "commands",
    "connections",
    "designs",
    "edges",
    "events",
    "exact_edges",
    "gateway_calls",
    "launches",
    "run_keys",
    "runs",
    "swarms",
}
# that it was deleted; and for an hour, what a terminal said that it had sent
KEEPS_THE_ID = {"audit", "deleted_runs", "connect_requests"}
NOT_ABOUT_RUNS = {
    "api_keys",
    "connect_misses",
    "control_keys",
    "deletion",
    "machines",
    "may_sign_in",
    "members",
    "orgs",
    "people",
    "people_log",
    "projects",
    "runners",
    "schema_migrations",
    "used_sign_ins",
    "web_sessions",
}


@pytest.fixture(autouse=True)
def on():
    owner("update deletion set on_since = now()")
    yield
    owner("update deletion set on_since = null")


def age(pid, days, *runs):
    owner(
        "update runs set arrived_at = now() - make_interval(days => %s) where project_id = %s and id = any(%s)",
        days,
        pid,
        list(runs),
    )


def sweep(limit=500):
    for n in range(limit):
        said = deletion.step()
        if said != "more":
            return said
    raise AssertionError("it does not end")


def there(pid, *runs):
    return [bool(owner("select 1 from runs where project_id = %s and id = %s", pid, r)) for r in runs]


def mentions(*marks):
    """The tables where any row still holds one of these texts."""
    tables = [r["t"] for r in owner("select tablename as t from pg_tables where schemaname = 'public'")]
    return {
        t
        for t in tables
        for m in marks
        if owner(f"select 1 from {t} x where strpos(to_jsonb(x)::text, %s) > 0 limit 1", m)
    }


def post(c, k, run, code=200, n=3, **kw):
    b = batch(run, n)
    b["run"].update(kw.pop("about", {}))
    r = c.post("/v1/ingest", json={**b, **kw}, headers=H(k))
    assert r.status_code == code, r.text
    return r.json()


def test_every_table_is_accounted_for():
    tables = {r["t"] for r in owner("select tablename as t from pg_tables where schemaname = 'public'")}
    assert tables == EMPTIED | KEEPS_THE_ID | NOT_ABOUT_RUNS


def test_nothing_is_left_of_a_session_that_others_wrote_to(watched):
    c, a, _ = watched
    pid, tag = a["pid"]["p1"], uuid.uuid4().hex[:10]
    x, y, args = pair(c, a, tag, swarm=f"swarm-{tag}")
    secret = f"words-{tag}"
    write(c, a, x.write(pid, y.run, args["connection"], secret))
    post(
        c,
        a["ingest"],
        x.run,
        events=[
            {
                "id": ulid(1),
                "ts": "2026-12-17T00:00:00Z",
                "kind": "message",
                "agent_id": "main",
                "payload": {"text": secret},
            }
        ],
        edges=[
            {"id": ulid(2), "ts": "2026-12-17T00:00:00Z", "kind": "messages", "session": "other", "agent_id": "main"}
        ],
    )
    post(c, a["ingest"], f"{tag}-replay", about={"replay_of": x.run, "mode": "replay"})
    assert {"agent_messages", "connections", "commands", "events", "edges", "agents", "runs"} <= mentions(x.run)
    age(pid, 15, x.run)
    assert sweep() == "idle"
    assert there(pid, x.run, y.run, f"{tag}-replay") == [False, True, True]
    assert mentions(x.run) <= KEEPS_THE_ID and not mentions(secret)
    assert (
        owner("select replay_of from runs where project_id = %s and id = %s", pid, f"{tag}-replay")[0]["replay_of"]
        is None
    )
    log = owner("select actor, op, target, detail from audit where project_id = %s and op = 'delete-run'", pid)
    assert log == [{"actor": "swint", "op": "delete-run", "target": {"run": x.run}, "detail": None}]
    # the swarm stays with its last session, and goes with it
    assert owner("select 1 from swarms where id = %s", f"swarm-{tag}")
    age(pid, 15, y.run)
    sweep()
    assert mentions(y.run, f"swarm-{tag}") <= KEEPS_THE_ID


def test_nothing_is_left_of_a_launched_run(launched):
    c, a, _ = launched
    mark = uuid.uuid4().hex[:10]
    text = json.dumps({"types": mark})
    sha = c.post("/v1/designs", json={"text": text}, headers=H(a["control"])).json()["sha256"]
    assert c.put("/v1/runner", json=about("lab", designs=DESIGNS), headers=H(a["runner"])).status_code == 200
    one, two = f"{mark}-1", f"{mark}-2"
    for run in (one, two):
        assert launch_design(c, a, run, sha, mode="live", usd=1).status_code == 200
        assert step(c, a, run, "accepted").status_code == 200
        k = c.post(f"/v1/runner/runs/{run}/key", json={}, headers=H(a["runner"])).json()["key"]
        edge = {"id": ulid(1), "ts": "2026-12-17T00:00:00Z", "from": "main", "to": "b", "kind": "messages"}
        post(c, k, run, agents=[{"id": "main"}, {"id": "b"}], exact_edges=[edge])
        assert step(c, a, run, "running", measured=True).status_code == 200
        call = {
            "id": ulid(2),
            "ts": "2026-12-19T10:00:00Z",
            "agent": "main",
            "provider": "openrouter",
            "model": "m",
            "input_tokens": 1,
            "output_tokens": 1,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost_usd": 0.1,
            "cost_source": "provider",
        }
        assert c.post(f"/v1/runner/runs/{run}/calls", json={"calls": [call]}, headers=H(a["runner"])).status_code == 200
    assert {"launches", "run_keys", "gateway_calls", "exact_edges", "commands"} <= mentions(one)
    age(a["pid"], 400, one, two)
    sweep()
    assert there(a["pid"], one, two) == [True, True]  # neither has ended, as far as anybody said
    assert step(c, a, one, "finished", spent=0.1).status_code == 200
    age(a["pid"], 15, one)
    sweep()
    assert there(a["pid"], one, two) == [False, True] and mentions(one) <= KEEPS_THE_ID
    # the other one uses it
    assert owner("select 1 from designs where sha256 = %s", sha) and record(c, a, two)["design_sha256"] == sha
    assert step(c, a, two, "stopped").status_code == 200
    age(a["pid"], 15, two)
    sweep()
    assert mentions(mark, sha) <= KEEPS_THE_ID


def test_what_counts_is_when_something_arrived(watched):
    c, a, _ = watched
    pid, k, t = a["pid"]["p1"], a["ingest"], uuid.uuid4().hex[:6]
    old, quiet, beating, just = (f"{t}-{x}" for x in ("import", "quiet", "beating", "just"))
    post(c, k, old, about={"started_at": "2026-01-01T00:00:00Z"})  # its events are from long ago, and it came today
    for run in (quiet, beating):
        post(c, k, run)
    age(pid, 15, quiet, beating)
    post(c, k, just)
    age(pid, 13, just)
    assert c.post("/v1/ingest", json={"run": {"id": beating}, "heartbeat": True}, headers=H(k)).status_code == 200
    sweep()
    assert there(pid, old, quiet, beating, just) == [True, False, True, True]


def test_the_column_for_runs_that_were_there_before(watched):
    c, a, _ = watched
    pid, k, t = a["pid"]["p1"], a["ingest"], uuid.uuid4().hex[:6]
    sql = re.search(
        r"update runs r set arrived_at.*?;", (Path(db.MIGRATIONS) / "019_delete_inactive.sql").read_text(), re.S
    )[0]
    post(c, k, f"{t}-imported", about={"started_at": "2026-01-01T00:00:00Z"})
    post(c, k, f"{t}-wrong-clock", about={"started_at": "2199-01-01T00:00:00Z"})
    post(c, k, f"{t}-beat", heartbeat=True)
    owner(
        "update events set received_at = now() - interval '20 days' where project_id = %s and run_id = any(%s)",
        pid,
        [f"{t}-wrong-clock", f"{t}-beat"],
    )
    owner(
        "update runs set last_heartbeat_at = now() - interval '3 days' where project_id = %s and id = %s",
        pid,
        f"{t}-beat",
    )
    owner(sql)
    ages = {
        r["id"][7:]: r["d"]
        for r in owner(
            """select id, round(date_part('epoch', now() - arrived_at) / 86400)::int as d from runs
                where project_id = %s and strpos(id, %s) = 1""",
            pid,
            t,
        )
    }
    assert ages == {"imported": 0, "wrong-clock": 0, "beat": 3}


def test_the_days_of_a_swarm_count_before_those_of_the_workspace(watched, capsys):
    c, a, _ = watched
    pid, k, t = a["pid"]["p1"], a["ingest"], uuid.uuid4().hex[:6]
    for s in ("short", "never", "plain"):
        post(c, k, f"{t}-{s}", about={"swarm": f"{t}-{s}"})
    post(c, k, f"{t}-alone")
    runs = [f"{t}-{x}" for x in ("short", "never", "plain", "alone")]
    said = lambda *args: (capsys.readouterr(), admin.main(["keep", a["org"], *args]), capsys.readouterr().out)[2]  # noqa: E731
    assert said() == f"{a['org']}: default (14 days)\n"
    said("--swarm", f"{t}-short", "--days", "2")
    said("--swarm", f"{t}-never", "--days", "never")
    said("--days", "30")
    assert (
        said() == f"{a['org']}: 30 days\np1 / {t}-never: never\np1 / {t}-short: 2 days\n"
        and said("--swarm", f"{t}-plain") == f"p1 / {t}-plain: default\n"
    )
    age(pid, 3, *runs)
    sweep()
    assert there(pid, *runs) == [False, True, True, True]
    age(pid, 29, *runs)
    sweep()
    assert there(pid, *runs) == [False, True, True, True]
    age(pid, 3000, *runs)
    sweep()
    assert there(pid, *runs) == [False, True, False, False]
    said("--days", "default")
    for bad in (["--days", "0"], ["--days", "-1"], ["--days", "x"], ["--swarm", "none-such"]):
        with pytest.raises(SystemExit):
            admin.main(["keep", a["org"], *bad])
    assert [
        r["detail"]["days"]
        for r in owner(
            """select detail from audit where org_id = (select id from orgs where name = %s) and op = 'keep-days'
                order by id""",
            a["org"],
        )
    ] == [2, "never", 30, "default"]


def test_an_asset_goes_as_a_whole(watched):
    c, a, _ = watched
    pid, k, t = a["pid"]["p1"], a["ingest"], uuid.uuid4().hex[:6]
    days = [f"{t}:{d}" for d in ("01", "02")]
    for d in days:
        post(c, k, d, about={"swarm": t, "config": {"kind": "asset"}})
        post(c, k, f"judge-{d}", about={"swarm": t, "config": {"kind": "monitor", "watches": d}})
    all_ = [*days, *(f"judge-{d}" for d in days)]
    age(pid, 100, *all_[:3])  # only the judge of the last day still says something
    sweep()
    assert there(pid, *all_) == [True] * 4
    age(pid, 100, *all_)
    sweep()
    assert there(pid, *all_) == [False] * 4 and not owner("select 1 from swarms where id = %s", t)
    # without an asset, a monitor still goes only with what it watches
    post(c, k, f"{t}-s")
    post(c, k, f"{t}-m", about={"config": {"kind": "monitor", "watches": f"{t}-s"}})
    age(pid, 100, f"{t}-s")
    sweep()
    assert there(pid, f"{t}-s", f"{t}-m") == [True, True]


def test_switched_off_nobody_deletes(watched, capsys):
    c, a, _ = watched
    pid, run = a["pid"]["p1"], uuid.uuid4().hex[:8]
    post(c, a["ingest"], run)
    age(pid, 100, run)
    admin.main(["deletion", "off"])
    assert deletion.step() == "off" and there(pid, run) == [True]
    # not even the owner
    assert owner("select swint_delete_inactive(100) as said")[0]["said"] == "off" and there(pid, run) == [True]
    for sql in (
        "update deletion set on_since = now()",
        "select * from deletion",
        "delete from runs",
        "delete from events",
        "select * from deleted_runs",
        "select * from run_ages",
        "update swarms set keep_days = 1",
        "insert into swarms (project_id, id, org_id, keep_days) select id, 'x', org_id, 1 from projects",
        "update orgs set keep_days = 1",
    ):
        with (
            pytest.raises(psycopg.errors.InsufficientPrivilege),
            db.tenant(owner("select org_id from projects where id = %s", pid)[0]["org_id"]) as x,
        ):
            x.execute(sql)
    admin.main(["deletion", "on"])
    admin.main(["deletion", "show"])
    assert capsys.readouterr().out.count("on since") == 2 and sweep() == "idle" and there(pid, run) == [False]


def test_an_interrupted_one_goes_on_and_is_hidden_meanwhile(watched, monkeypatch):
    c, a, _ = watched
    pid, run = a["pid"]["p1"], uuid.uuid4().hex[:8]
    post(c, a["ingest"], run, n=25)
    age(pid, 15, run)
    monkeypatch.setattr(deletion, "ROWS", 10)
    assert [deletion.step(), deletion.step()] == ["more", "more"]
    count = lambda: owner("select count(*) as n from events where project_id = %s and run_id = %s", pid, run)[0]["n"]  # noqa: E731
    assert count() == 15
    read = lambda path, **q: c.get(path, params=q, headers=H(a["read"]))  # noqa: E731
    assert run not in json.dumps(read("/v1/runs", limit=500).json()) and read(f"/v1/runs/{run}").status_code == 404
    for again in (False, True):  # it can come back only once all of it is gone
        post(c, a["ingest"], run, 410, again=again)
    assert (
        count() == 15 and owner("select deleting from runs where project_id = %s and id = %s", pid, run)[0]["deleting"]
    )
    with db.owner_conn() as x:  # another process is at it
        x.execute("select pg_advisory_xact_lock(7236408)")
        assert deletion.step() == "busy" and count() == 15
    assert (
        sweep() == "idle"
        and there(pid, run) == [False]
        and owner("select done_at from deleted_runs where project_id = %s and id = %s", pid, run)[0]["done_at"]
    )


def test_something_that_arrives_at_the_last_moment_keeps_it(watched):
    c, a, _ = watched
    pid, run = a["pid"]["p1"], uuid.uuid4().hex[:8]
    post(c, a["ingest"], run)
    age(pid, 15, run)
    with ThreadPoolExecutor(1) as pool, db.owner_conn() as x:
        x.execute("set local row_security = off")
        # a batch that is being written
        x.execute("update runs set arrived_at = now() where project_id = %s and id = %s", (pid, run))
        later = pool.submit(deletion.step)
        assert not wait([later], 0.5).done  # it waits for the batch
        x.commit()
        assert later.result(10) == "more"
    assert sweep() == "idle" and there(pid, run) == [True]


def test_it_comes_back_whole_or_not_at_all_and_to_the_same_machine(people):
    c = people[0]
    _, t = connected(people)
    run = "cc-" + uuid.uuid4().hex[:8]
    t.send(run, n=3)
    (was,) = owner("select project_id, org_id, machine_id from runs where id = %s", run)
    age(was["project_id"], 15, run)
    sweep()
    t.send(run, 410)
    r = c.post("/v1/ingest", json={"run": {"id": run}, "heartbeat": True}, headers=H(t.key))
    assert (
        r.status_code == 410
        and "from its beginning" in r.json()["detail"]
        and "select" not in r.text
        and there(was["project_id"], run) == [False]
    )
    second = str(uuid.uuid4())  # another machine of the same project
    owner(
        """insert into machines (id, org_id, project_id, person_id, name, login, prefix, hash)
             select %s, org_id, project_id, person_id, 'x', 'x', %s, hash from machines where id = %s""",
        second,
        "m" + uuid.uuid4().hex[:16],
        was["machine_id"],
    )
    with db.tenant(was["org_id"]) as x:
        assert (
            x.execute("select swint_run_again(%s, %s, %s, true) as s", (was["project_id"], run, second)).fetchone()["s"]
            == "other"
        )
    t.send(run, n=3, again=True)
    assert owner("select machine_id from runs where id = %s", run) == [{"machine_id": was["machine_id"]}] and not owner(
        "select 1 from deleted_runs where id = %s", run
    )
    t.send(run, n=1)
    assert owner("select count(*) as n from events where run_id = %s", run) == [{"n": 4}]


def test_the_real_watch_brings_all_of_it_back(watched, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "client"))
    from swint.claude_code import sync

    c, a, _ = watched
    pid, session, offsets = a["pid"]["p1"], str(uuid.uuid4()), {}
    path, run = tmp_path / f"{session}.jsonl", f"cc-{session}"

    class Wire:
        failed = []

        def send(self, body):
            r = c.post("/v1/ingest", json=body, headers=H(a["ingest"]))
            if r.status_code == 200:
                assert "ignored" not in r.json()
                return r.json()
            self.failed.append((r.status_code, r.text))

    def say(*words):
        with open(path, "a") as f:
            for w in words:
                f.write(
                    json.dumps(
                        {
                            "type": "user",
                            "uuid": w,
                            "sessionId": session,
                            "timestamp": "2026-12-17T10:00:00Z",
                            "message": {"content": w},
                        }
                    )
                    + "\n"
                )

    def kept():
        return [
            r["t"]
            for r in owner(
                "select payload->>'text' as t from events where project_id = %s and run_id = %s order by seq", pid, run
            )
        ]

    say("one", "two")
    sync(path, Wire(), offsets=offsets, log=str)
    assert kept() == ["one", "two"]
    age(pid, 15, run)
    sweep()
    say("three")
    with pytest.raises(ConnectionError, match="from its beginning"):
        sync(path, Wire(), offsets=offsets, log=str)
    assert kept() == []
    sync(path, Wire(), offsets=offsets, log=str)
    assert kept() == ["one", "two", "three"]


def test_the_list_says_what_would_go_and_nothing_of_what_was_said(watched, capsys):
    c, a, _ = watched
    pid, k, t = a["pid"]["p1"], a["ingest"], uuid.uuid4().hex[:6]
    post(c, k, f"{t}-a", about={"swarm": f"{t}-w", "swarm_name": "Night\x1b[31m work", "name": "first"})
    post(c, k, f"{t}-b", about={"swarm": f"{t}-k", "name": "goes"})
    post(c, k, f"{t}-c", about={"swarm": f"{t}-k", "name": "stays"})
    post(c, k, f"{t}-d", about={"swarm": f"{t}-v", "config": {"kind": "asset"}, "name": "a day"})
    post(c, k, f"{t}-e", about={"name": "soon"})
    age(pid, 15, f"{t}-a", f"{t}-b", f"{t}-d")
    age(pid, 10, f"{t}-e")
    before = there(pid, *(f"{t}-{x}" for x in "abcde"))
    capsys.readouterr()
    admin.main(["inactive"])
    out = capsys.readouterr().out
    sessions, assets = out.split("assets: ")
    assert sessions.startswith("sessions: 2 to delete, with 6 events, 2 agents and 0 messages") and assets.startswith(
        "1 to delete, with 3 events"
    )
    assert re.search(r"Night\?\[31m work  \(disappears altogether\)\n.*  first  ", sessions) and re.search(
        rf"{t}-k\n.*  goes  {t}-b  3 events, 1 agents", sessions
    )
    assert (
        "stays" not in out
        and "a day" in assets
        and f"{t}-v  (disappears" in assets
        and "Bash" not in out
        and "\x1b" not in out
    )
    assert "1 more within the next 7 days" in out
    assert there(pid, *(f"{t}-{x}" for x in "abcde")) == before == [True] * 5
    sweep()


def test_a_round_ends_quietly_when_the_database_does_not_answer(monkeypatch, caplog):
    def broken():
        raise psycopg.OperationalError("password for host x")

    monkeypatch.setattr(deletion, "step", broken)
    deletion.sweep(Event())
    assert "OperationalError" in caplog.text and "password" not in caplog.text
