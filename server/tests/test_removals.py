"""A person deletes a session, or a swarm with its sessions, in the console: only with the key of their own session,
all of it, also while automatic deletion is off, and a watch that streamed it ends."""

import time
import uuid

import pytest
from swint_server import db, deletion
from test_api import H, ulid
from test_connect import Home, connected, owner, someone
from test_deletion import KEEPS_THE_ID, mentions, there
from test_people import env as people  # noqa: F401


def sweep():
    """Until nothing is half done. The API's own thread may be at it too."""
    for _ in range(2000):
        said = deletion.step()
        if said in ("idle", "off"):
            return said
        if said == "busy":
            time.sleep(0.02)
    raise AssertionError("it does not end")


def delete(p, what, code=200, **kw):
    r = p.c.post(f"/v1/{what}/delete", json={"by": p.email, **kw}, headers=H(p.key))
    assert r.status_code == code, r.text
    return r.json()


@pytest.fixture
def off():
    was = owner("select on_since from deletion")[0]["on_since"]
    owner("update deletion set on_since = null")
    yield
    owner("update deletion set on_since = %s", was)


def test_a_session_goes_whole_and_its_watch_ends(people, off):
    p, t = connected(people)
    pid = Home(people[0], p).id
    run, watch = "cc-" + uuid.uuid4().hex[:8], ulid(7)
    t.send(run, n=3, swarm=(f"s-{run}", "Mine"), watch=watch, heartbeat=True)
    said = delete(p, f"runs/{run}", dry=True)
    assert said == {"sessions": 1, "watched": 1, "launched": 0, "agents": 1, "deleted": []}
    assert there(pid, run) == [True] and p.get(f"/v1/runs/{run}").status_code == 200
    assert delete(p, f"runs/{run}")["deleted"] == [run]
    # gone for every reader at once
    assert p.get(f"/v1/runs/{run}").status_code == 404 and run not in p.get("/v1/runs").text
    # the watch that streamed it hears so, and nothing of what it sends is written
    r = t.send(run, n=2, watch=watch)
    assert r["over"] and r["deleted"] and r["accepted"] == 0
    assert sweep() == "off" and there(pid, run) == [False]
    assert mentions(run, f"s-{run}") <= KEEPS_THE_ID
    assert t.send(run, n=2, watch=watch, again=True)["deleted"]  # the old watch stays ended
    log = owner(
        "select actor, detail from audit where project_id = %s and op = 'delete-run' and target->>'run' = %s", pid, run
    )
    assert log == [{"actor": p.email, "detail": {"by": "person"}}]
    # a watch the person starts again sends it whole, and it is back
    t.send(run, 410, watch=ulid(8))
    t.send(run, n=1, watch=ulid(8), again=True)
    assert p.get(f"/v1/runs/{run}").status_code == 200


def test_a_swarm_goes_with_every_session_in_it(people, off):
    p, t = connected(people)
    pid, tag = Home(people[0], p).id, uuid.uuid4().hex[:8]
    runs = [f"{tag}-{i}" for i in range(3)]
    for r in runs[:2]:
        t.send(r, n=2, swarm=(f"s-{tag}", "Fleet"))
    t.send(runs[2], n=1)  # in no swarm
    (code,) = owner("select code from swarms where project_id = %s and id = %s", pid, f"s-{tag}")
    said = delete(p, f"swarms/{code['code']}")  # by its address in the console
    assert said["swarm"] == f"s-{tag}" and sorted(said["deleted"]) == runs[:2] and said["sessions"] == 2
    assert f"s-{tag}" not in p.get("/v1/swarms").text
    sweep()
    assert there(pid, *runs) == [False, False, True]
    assert not owner("select 1 from swarms where project_id = %s and id = %s", pid, f"s-{tag}")
    delete(p, f"swarms/s-{tag}", 404)


def test_only_the_person_whose_workspace_it_is(people, off):
    p, t = connected(people)
    home, run = Home(people[0], p), "cc-" + uuid.uuid4().hex[:8]
    t.send(run, n=1, swarm=(f"s-{run}", None))
    for scopes in ("operate", "read", "control", "ingest"):
        k = home.key(scopes)
        for what in (f"runs/{run}", f"swarms/s-{run}"):
            r = people[0].post(f"/v1/{what}/delete", json={"by": "x"}, headers=H(k))
            assert r.status_code == 403, (scopes, r.text)
    r = people[0].post(f"/v1/runs/{run}/delete", json={"by": "x"}, headers=H(t.key))  # the machine itself
    assert r.status_code == 403
    q = someone(people)  # another person, another workspace
    delete(q, f"runs/{run}", 404)
    delete(q, f"swarms/s-{run}", 404)
    assert p.get(f"/v1/runs/{run}").status_code == 200
    # the database function alone deletes nothing of another workspace either
    with db.tenant(Home(people[0], q).org) as c:
        assert c.execute("select swint_delete_runs(%s, %s, 'x') as x", (home.id, [run])).fetchone()["x"] == []
    assert p.get(f"/v1/runs/{run}").status_code == 200


def test_a_launched_run_that_still_runs_is_stopped_first(people, off):
    p, t = connected(people)
    home, run = Home(people[0], p), "cc-" + uuid.uuid4().hex[:8]
    t.send(run, n=1, swarm=(f"s-{run}", None))
    home.key("runner")
    tag = uuid.uuid4().hex[:8]  # a runner and the command that launched it, as rows: no runner needs to run
    owner(
        "insert into control_keys (project_id, id, org_id, name, public) values (%s, %s, %s, 'k', %s)",
        home.id,
        f"k-{tag}",
        home.org,
        bytes(1984),
    )
    owner(
        """insert into commands (project_id, id, org_id, run_id, op, key_id, payload, sigs, expires_at)
             values (%s, %s, %s, %s, 'launch', %s, 'e30=', '{}', now() + interval '1 hour')""",
        home.id,
        f"c-{tag}",
        home.org,
        run,
        f"k-{tag}",
    )
    owner(
        """insert into runners (project_id, name, org_id, key_id, about)
             select %s, %s, %s, id, '{}' from api_keys where org_id = %s limit 1""",
        home.id,
        f"r-{tag}",
        home.org,
        home.org,
    )
    owner(
        """insert into launches (project_id, run_id, org_id, command_id, runner, template, template_sha256, name,
             mode, minutes, by, expires_at, state)
           values (%s, %s, %s, %s, %s, 't', 'x', 'n', 'dry-run', 1, 'b', now() + interval '1 hour', 'running')""",
        home.id,
        run,
        home.org,
        f"c-{tag}",
        f"r-{tag}",
    )
    assert "stop it first" in str(delete(p, f"runs/{run}", 409)) and delete(p, f"swarms/s-{run}", 409)
    assert p.get(f"/v1/runs/{run}").status_code == 200
    owner("update launches set state = 'stopped' where project_id = %s and run_id = %s", home.id, run)
    assert delete(p, f"runs/{run}")["deleted"] == [run]


def test_an_empty_swarm_goes_too(people, off):
    p, t = connected(people)
    home, tag = Home(people[0], p), uuid.uuid4().hex[:8]
    run, swarm = f"{tag}-1", f"s-{tag}"
    t.send(run, n=1, swarm=(swarm, "Emptied"))
    moved = people[0].post(f"/v1/runs/{run}/swarm", json={"swarm": None, "by": "x"}, headers=H(home.key("operate")))
    assert moved.status_code == 200 and owner("select 1 from swarms where project_id = %s and id = %s", home.id, swarm)
    delete(someone(people), f"swarms/{swarm}", 404)  # not another person's
    said = delete(p, f"swarms/{swarm}", dry=True)
    assert said == {"swarm": swarm, "sessions": 0, "watched": 0, "launched": 0, "agents": 0, "deleted": []}
    assert owner("select 1 from swarms where project_id = %s and id = %s", home.id, swarm)
    delete(p, f"swarms/{swarm}")
    assert not owner("select 1 from swarms where project_id = %s and id = %s", home.id, swarm)
    assert p.get(f"/v1/runs/{run}").status_code == 200  # the session that was moved out stays
    log = owner("select actor, target from audit where project_id = %s and op = 'delete-swarm'", home.id)
    assert log == [{"actor": p.email, "target": {"swarm": swarm}}]
    delete(p, f"swarms/{swarm}", 404)
    # the database function alone deletes no swarm that a session is in
    t.send(f"{tag}-2", n=1, swarm=(f"{swarm}-full", None))
    with db.tenant(home.org) as c:
        assert not c.execute(
            "select swint_delete_empty_swarm(%s, %s, 'x') as x", (home.id, f"{swarm}-full")
        ).fetchone()["x"]
