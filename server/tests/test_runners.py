"""Runners: who may launch what where, the key of one run, and the client's runner against this API."""

import hashlib
import io
import json
import sys
import time
import urllib.error
import uuid
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from swint_server import admin, db
from swint_server.app import app

from test_api import H, batch, key, ulid
from test_commands import Signer

TEXT = json.dumps(
    {
        "template": "swint.template/1",
        "id": "survey",
        "version": "1",
        "name": "Survey",
        "fields": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"topic": {"type": "string", "maxLength": 50, "default": "tides"}},
        },
        "swarm": {
            "runner": {"kind": "none"},
            "types": [{"id": "researcher", "n": 3, "prompt": "Study {{topic}} <b>é"}],
        },
    },
    ensure_ascii=False,
)
SHA = hashlib.sha256(TEXT.encode()).hexdigest()
SHOWN = "a" * 64


def about(name="x", **kw):
    return {
        "name": name,
        "protocol": 1,
        "trust_console_launches": True,
        "max_running": 2,
        "max_usd_per_day": 5,
        "templates": [
            {
                "id": "survey",
                "version": "1",
                "name": "Survey",
                "sha256": SHA,
                "text": TEXT,
                "live": True,
                "max_usd": 1,
                "max_minutes": 60,
                "change": {"types.researcher.n": {"min": 2, "max": 8}},
            }
        ],
        **kw,
    }


@pytest.fixture(scope="module")
def env():
    tag, out = uuid.uuid4().hex[:8], {}
    for o in ("a", "b"):
        name, s = f"run-{o}-{tag}", Signer()
        admin.main(["create-org", name])
        admin.main(["create-project", name, "p1"])
        admin.main(["add-control-key", name, "p1", "panel", s.text])
        with db.owner_conn() as c:
            pid = str(
                c.execute(
                    "select p.id from projects p join orgs o on o.id = p.org_id where o.name = %s", (name,)
                ).fetchone()["id"]
            )
        out[o] = {
            "org": name,
            "sign": s,
            "pid": pid,
            "wide": key(name, "w", "--scopes", "runner"),
            **{
                k: key(name, k, "--scopes", k.strip("2"), "--project", "p1")
                for k in ("control", "runner", "runner2", "read", "ingest", "listen")
            },
        }
    with TestClient(app) as c:
        assert c.put("/v1/runner", json=about("lab"), headers=H(out["a"]["runner"])).status_code == 200
        yield c, out["a"], out["b"]


N = iter(range(1, 10**6))


def send(c, a, op, args, run, life=60_000, **kw):
    now = int(time.time() * 1000)
    return c.post(
        "/v1/commands",
        json=a["sign"](a["pid"], id=ulid(next(N)), op=op, args=args, run=run, issued=now, expires=now + life, **kw),
        headers=H(a["control"]),
    )


def launch(c, a, run, life=60_000, **kw):
    return send(
        c,
        a,
        "launch",
        {
            "runner": "lab",
            "template": "survey",
            "template_sha256": SHA,
            "name": "Night <shift>",
            "fields": {},
            "change": {},
            "mode": "dry-run",
            "usd": None,
            "minutes": 5,
            **kw,
        },
        run,
        life,
    )


def step(c, a, run, state, who="runner", **kw):
    return c.post(
        f"/v1/runner/runs/{run}/state",
        json={"state": state, **({"spec": {"spec": "swint.swarm/1"}} if state == "accepted" else {}), **kw},
        headers=H(a[who]),
    )


def record(c, a, run):
    return c.get("/v1/launches", params={"run": run}, headers=H(a["read"])).json()["launches"][0]


def waiting(c, a, who="runner", after=0):
    import base64

    r = c.get("/v1/runner/commands", params={"after": after}, headers=H(a[who])).json()
    return [(m["op"], m["run"]) for m in (json.loads(base64.b64decode(e["payload"])) for e in r["commands"])]


def test_registering(env):
    c, a, b = env
    put = lambda k, body: c.put("/v1/runner", json=body, headers=H(k)).status_code  # noqa: E731
    assert put(a["runner2"], about("lab")) == 409 and put(a["runner"], about("other")) == 409  # its name, its key
    for k in ("read", "ingest", "control", "listen"):
        assert put(a[k], about("x")) == 403
    # another org has names of its own
    assert put(a["wide"], about("x")) == 400 and put(b["runner"], about("lab")) == 200
    t = about("x")["templates"][0]
    for bad in (
        {"name": "A b"},
        {"odd": 1},
        {"max_running": 0},
        {"max_usd_per_day": "5"},
        {"templates": [t, t]},
        {"templates": [{**t, "sha256": "0" * 64}]},
        {"templates": [{**t, "text": "\ud800"}]},
        {"templates": [{**t, "max_usd": -1}]},
    ):
        assert (
            c.put(
                "/v1/runner",
                content=json.dumps(about(**bad)),
                headers={**H(a["runner2"]), "Content-Type": "application/json"},
            ).status_code
            == 422
        ), bad
    r = c.get("/v1/runners", headers=H(a["read"]))
    lab = next(x for x in r.json()["runners"] if x["name"] == "lab")
    assert (
        lab["silent"] is False
        and lab["trust_console_launches"] is True
        and lab["templates"][0]["max_usd"] == 1
        and "text" not in lab["templates"][0]
        and "key_id" not in lab
    )
    got = c.get("/v1/runners/lab/templates/survey", headers=H(a["read"])).json()
    assert got["text"] == TEXT and c.get("/v1/runners/lab/templates/none", headers=H(a["read"])).status_code == 404
    assert c.get("/v1/runners", headers=H(a["runner"])).status_code == 403


def test_a_name_is_free_once_its_key_is_revoked(env):
    c, a, _ = env
    old, new = (key(a["org"], k, "--scopes", "runner", "--project", "p1") for k in ("old", "new"))
    assert c.put("/v1/runner", json=about("moved"), headers=H(old)).status_code == 200
    assert c.put("/v1/runner", json=about("moved"), headers=H(new)).status_code == 409
    admin.main(["revoke-key", old.split("_")[1]])
    assert c.put("/v1/runner", json=about("moved"), headers=H(new)).status_code == 200


def test_launches_that_cannot_be_right(env):
    c, a, b = env
    for kw, code in (
        ({"runner": "nobody"}, 409),
        ({"template": "other"}, 409),
        ({"template_sha256": "0" * 64}, 409),
        ({"mode": "live"}, 422),
        ({"usd": 1.0}, 422),
        ({"minutes": 0}, 422),
        ({"minutes": True}, 422),
        ({"name": "a\nb"}, 422),
        ({"command": "sh"}, 422),
        ({"fields": []}, 422),
        ({"life": 11 * 60_000}, 422),
    ):
        r = launch(c, a, "bad", **kw)
        assert r.status_code == code, (kw, r.text)
    for run in ("*", "a.b", "..", "-x", "x" * 65):
        assert launch(c, a, run).status_code == 422, run
    assert launch(c, a, "once").status_code == 200 and launch(c, a, "once").status_code == 409
    c.post("/v1/ingest", json=batch("watched"), headers=H(a["ingest"]))
    assert launch(c, a, "watched").status_code == 409
    c.put("/v1/runner", json=about("careful", trust_console_launches=False), headers=H(a["runner2"]))
    assert launch(c, a, "untrusted", runner="careful").status_code == 409
    assert c.get("/v1/launches", params={"run": "bad"}, headers=H(a["read"])).json() == {"launches": []}
    with db.owner_conn() as o:
        n = o.execute(
            "select count(*) as n from commands where project_id = %s and run_id = 'bad'", (a["pid"],)
        ).fetchone()["n"]
    assert n == 0  # nothing of a refused one is kept


def test_only_its_runner_hears_of_it(env):
    c, a, b = env
    c.put("/v1/runner", json=about("careful"), headers=H(a["runner2"]))
    c.put("/v1/runner", json=about("lab"), headers=H(b["runner"]))
    assert launch(c, a, "heard").status_code == 200
    assert ("launch", "heard") in waiting(c, a) and ("launch", "heard") not in waiting(c, a, "runner2") + waiting(c, b)
    assert c.get("/v1/commands?run=heard", headers=H(a["listen"])).json()["commands"] == []  # nor a watcher
    for who, where in (("runner2", a), ("runner", b)):
        assert (
            step(c, where, "heard", "accepted", who).status_code == 404
            and c.post("/v1/runner/runs/heard/key", headers=H(where[who]), json={}).status_code == 404
        )
    decide = {"alert": ulid(1), "action": "allow", "agent": "x", "text": None, "shown": SHOWN}
    assert send(c, a, "decide", decide, "heard").status_code == 409  # it isn't running yet
    assert step(c, a, "heard", "accepted").status_code == 200
    for bad in ({"action": "cut"}, {"text": "x"}, {"action": "message"}, {"shown": "x"}, {"agent": ""}):
        assert send(c, a, "decide", {**decide, **bad}, "heard").status_code == 422, bad
    assert (
        send(c, a, "decide", decide, "heard").status_code
        == send(c, a, "stop", {}, "heard").status_code
        == send(c, a, "stop", {}, "*").status_code
        == 200
    )
    assert waiting(c, a)[-3:] == [("decide", "heard"), ("stop", "heard"), ("stop", "*")] and waiting(c, a, "runner2")[
        -1:
    ] == [("stop", "*")]


def test_states_only_go_forward(env):
    c, a, _ = env
    launch(c, a, "steps", mode="live", usd=0.5)
    assert record(c, a, "steps")["state"] == "requested"
    assert (
        step(c, a, "steps", "running").status_code == 409
        and step(c, a, "steps", "accepted", spec=None).status_code == 422
    )
    assert (
        step(c, a, "steps", "accepted").json()["new"] is True and step(c, a, "steps", "accepted").json()["new"] is False
    )
    run = lambda: c.get("/v1/runs/steps", headers=H(a["read"])).json()["run"]  # noqa: E731
    assert (
        run()["config"] == {"spec": "swint.swarm/1"}
        and run()["mode"] == "live"
        and run()["swarm"] == "steps"
        and run()["name"] == "Night <shift>"
    )
    assert step(c, a, "steps", "running").status_code == 200 and step(c, a, "steps", "refused").status_code == 409
    beat = lambda spent: (
        c.post(
            "/v1/runner/heartbeat",
            json={
                "runs": [
                    {"run": "steps", "spent": spent, "estimated": False},
                    {"run": "once", "spent": 9, "estimated": False},
                ]
            },
            headers=H(a["runner"]),
        ).status_code
    )  # noqa: E731
    assert (
        beat(0.2) == 200
        and beat(0.1) == 200
        and beat(-1) == 422
        and record(c, a, "steps")["spent"] == 0.2
        and run()["health"] == "live"
    )
    assert step(c, a, "steps", "stopped", why="reached its spend cap\x00", spent=0.6, estimated=True).status_code == 200
    r = record(c, a, "steps")
    assert (
        (r["state"], r["why"], r["spent"], r["estimated"], r["by"])
        == ("stopped", "reached its spend cap\ufffd", 0.6, True, "op@example.com")
        and r["ended_at"]
        and run()["status"] == "stopped"
    )
    for s in ("finished", "running", "failed"):
        assert step(c, a, "steps", s).status_code == 409
    launch(c, a, "late")
    with db.owner_conn() as o:
        o.execute("update launches set expires_at = now() - interval '1 second' where run_id = 'late'")
        o.execute("update runners set seen_at = now() - interval '2 minutes' where name = 'lab'")
        o.commit()
    assert record(c, a, "late")["state"] == "expired" and record(c, a, "late")["runner_silent"] is True


def test_a_run_key_is_for_its_run(env):
    c, a, _ = env
    launch(c, a, "keyed", mode="live", usd=1)
    give = lambda: c.post("/v1/runner/runs/keyed/key", json={}, headers=H(a["runner"]))  # noqa: E731
    assert give().status_code == 409  # not before it is accepted
    step(c, a, "keyed", "accepted")
    k = give().json()["key"]
    assert give().status_code == 409  # and only once
    b = batch("keyed", 2)
    b["run"].update(name="Mine", swarm="fleet", config={"x": 1}, mode="dry-run")
    b["events"].append({"id": ulid(5), "ts": b["events"][0]["ts"], "kind": "state", "payload": {"state": "finished"}})
    assert c.post("/v1/ingest", json=b, headers=H(k)).json()["inserted"] == 3
    r = c.get("/v1/runs/keyed", headers=H(a["read"])).json()["run"]
    # not its to say
    assert (r["name"], r["swarm"], r["mode"], r["config"], r["status"]) == (
        "Night <shift>",
        "keyed",
        "live",
        {"spec": "swint.swarm/1"},
        "running",
    )
    edge = {"id": ulid(6), "ts": b["events"][0]["ts"], "from": "main", "to": "two", "kind": "messages"}
    assert c.post("/v1/ingest", json={"run": {"id": "keyed"}, "exact_edges": [edge]}, headers=H(k)).status_code == 200
    assert c.post("/v1/ingest", json=batch("heard"), headers=H(k)).status_code == 403
    for path in ("/v1/runs", "/v1/launches", "/v1/runner/commands", "/v1/commands?run=keyed", "/v1/control-keys"):
        assert c.get(path, headers=H(k)).status_code == 403, path
    step(c, a, "keyed", "finished")
    assert c.post("/v1/ingest", json=batch("keyed"), headers=H(k)).status_code == 401
    timed = f"timed-{uuid.uuid4().hex[:8]}"  # a name of its own: the queries below look in every workspace
    launch(c, a, timed)
    step(c, a, timed, "accepted")
    k = c.post(f"/v1/runner/runs/{timed}/key", json={}, headers=H(a["runner"])).json()["key"]
    with db.owner_conn() as o:
        left = o.execute(
            "select extract(epoch from expires_at - now()) as s from run_keys where run_id = %s", (timed,)
        ).fetchone()["s"]
        o.execute("update run_keys set expires_at = now() where run_id = %s", (timed,))
        o.commit()
    assert 15 * 60 - 30 < left < 17 * 60 and c.post("/v1/ingest", json=batch(timed), headers=H(k)).status_code == 401


def test_the_app_cannot_read_run_keys_or_rewrite_launches(env):
    _, a, b = env
    with db.owner_conn() as o:
        orgs = {
            x["name"]: x["id"]
            for x in o.execute("select id, name from orgs where name in (%s, %s)", (a["org"], b["org"]))
        }
    for q in (
        "select hash from run_keys",
        "update launches set usd = 1000",
        "update launches set template = 'x'",
        "delete from launches",
        "update run_keys set expires_at = now()",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.tenant(orgs[a["org"]]) as c:
            c.execute(q)
    with db.tenant(orgs[b["org"]]) as c:
        assert c.execute("select count(*) as n from launches").fetchone()["n"] == 0


PROGRAM = (
    f"#!{sys.executable}"
    + """
import json, sys
out = lambda o: print(json.dumps(o), flush=True)
start = json.loads(sys.stdin.readline())
out({"type": "ready"})
out({"type": "spend", "usd": 0.01})
out({"type": "alert", "id": "01JFABCDEFGHJKMNPQRSTVWXYZ", "agent": "researcher-1", "summary": "Same", "actions": ["allow"]})
assert json.loads(sys.stdin.readline())["action"] == "allow"
out({"type": "done"})
"""
)


def test_the_real_runner(env, tmp_path, monkeypatch):
    """The client's own code: it registers, takes a launch and a decision, and reports until the end."""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "client"))
    from swint import runner
    from swint.commands import pin_of, shown
    from swint_server.commands import parse_key

    c, _, b = env
    tmp_path.chmod(0o700)
    for name, text in (("run.py", PROGRAM), ("t.json", TEXT)):
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o700)
    setup = runner.Setup(
        {
            "name": "lab",
            "project": b["pid"],
            "pins": [pin_of(parse_key(b["sign"].text)[1])],
            "trust_console_launches": True,
            "max_running": 1,
            "max_usd_per_day": 1,
            "templates": [
                {
                    "file": str(tmp_path / "t.json"),
                    "command": [str(tmp_path / "run.py")],
                    "cwd": str(tmp_path),
                    "live": True,
                    "max_usd": 0.5,
                    "max_minutes": 5,
                    "change": {"types.researcher.n": {"min": 2, "max": 8}},
                }
            ],
        }
    )

    class Api:
        url, ca = "https://swint.test", None

        def __call__(self, method, path, body=None, key=None, **params):
            r = c.request(method, path, json=body, params=params, headers=H(key or b["runner"]))
            if r.status_code >= 400:
                raise urllib.error.HTTPError(path, r.status_code, r.text, {}, io.BytesIO(r.content))
            return r.json()

    api = Api()
    api("PUT", "/v1/runner", setup.public())
    (tmp_path / "state" / "runs" / "earlier").mkdir(parents=True)
    # live needs one first
    (tmp_path / "state" / "runs" / "earlier" / "record.json").write_text(
        json.dumps({"run": "earlier", "mode": "dry-run", "state": "finished", "told": "finished", "sha256": SHA})
    )
    r = runner.Runner(setup, api, tmp_path / "state", lambda m: None)

    def until(state):
        end = time.monotonic() + 20
        while record(c, b, "real")["state"] != state:
            assert time.monotonic() < end, (record(c, b, "real"), r.records)
            r.guard()
            r.tick()
            time.sleep(0.02)

    try:
        assert (
            launch(
                c, b, "real", mode="live", usd=0.5, change={"types.researcher.n": 5}, fields={"topic": "waves"}
            ).status_code
            == 200
        )
        until("running")
        alert = "01JFABCDEFGHJKMNPQRSTVWXYZ"
        while alert not in r.children["real"].alerts:
            time.sleep(0.02)
        d = {
            "alert": alert,
            "action": "allow",
            "agent": "researcher-1",
            "text": None,
            "shown": shown(alert, "researcher-1", "Same", ["allow"]),
        }
        assert send(c, b, "decide", d, "real").status_code == 200
        until("finished")
    finally:
        for child in r.children.values():
            child.p.kill()
        r.held.close()
    assert record(c, b, "real")["spent"] == 0.01
    got = c.get("/v1/runs/real", headers=H(b["read"])).json()["run"]
    assert got["status"] == "finished" and got["config"]["types"][0] == {
        "id": "researcher",
        "n": 5,
        "prompt": "Study waves <b>é",
    }
    e = c.get("/v1/runs/real/events?kind=action_receipt", headers=H(b["read"])).json()["events"]
    assert [x["payload"]["status"] for x in e] == ["delivered"]


DESIGNS = {
    "live": True,
    "max_usd": 1,
    "max_minutes": 60,
    "max_agents": 5,
    "harnesses": ["messages-loop"],
    "sources": [],
    "operator": ["message"],
    "connections": ["openrouter"],
    "providers": {"openrouter": "openrouter"},
    "models": {"openrouter:lab/small": {"input": 1, "output": 2, "max_output": 64000}},
    "gateway": True,
    "task": True,
}


def launch_design(c, a, run, sha, **kw):
    return send(
        c,
        a,
        "launch",
        {"runner": "lab", "design_sha256": sha, "name": "Night", "mode": "dry-run", "usd": None, "minutes": 5, **kw},
        run,
    )


def test_designs(env):
    c, a, b = env
    text = '{"types": "é"}'
    put = lambda t, k="control", w=a: c.post(
        "/v1/designs", content=json.dumps({"text": t}), headers={**H(w[k]), "Content-Type": "application/json"}
    )  # noqa: E731
    sha = put(text).json()["sha256"]
    assert sha == hashlib.sha256(text.encode()).hexdigest() and put(text).json()["sha256"] == sha
    assert [put(text, k).status_code for k in ("read", "ingest", "runner", "listen")] == [403] * 4
    assert [put(t).status_code for t in ("", "\ud800x", "a\x00b", "é" * 300_000, "x" * 600_000)] == [422] * 5
    c.put("/v1/runner", json=about("lab"), headers=H(a["runner"]))
    assert launch_design(c, a, "early", sha).status_code == 409  # it does not take any
    for bad in ({"max_agents": 0}, {"models": {"m": {"input": 1}}}, {"connections": ["sk-ant X"]}, {"env_file": "/x"}):
        assert (
            c.put("/v1/runner", json=about("lab", designs={**DESIGNS, **bad}), headers=H(a["runner"])).status_code
            == 422
        ), bad
    assert (
        c.put("/v1/runner", json=about("lab", designs=DESIGNS, templates=[]), headers=H(a["runner"])).status_code == 200
    )
    assert (
        next(x for x in c.get("/v1/runners", headers=H(a["read"])).json()["runners"] if x["name"] == "lab")["designs"]
        == DESIGNS
    )
    get = lambda k="runner", w=a: c.get(f"/v1/runner/designs/{sha}", headers=H(w[k])).status_code  # noqa: E731
    read = lambda k="read", w=a, s=sha: c.get(f"/v1/designs/{s}", headers=H(w[k]))  # noqa: E731
    assert get() == 404 and read().status_code == 404  # nobody has launched it there yet
    for sha_, kw, code in (
        ("0" * 64, {}, 409),
        (sha, {"mode": "live"}, 422),
        (sha, {"template": "survey"}, 422),
        (sha, {"fields": {}}, 422),
        (sha, {"name": "a\nb"}, 422),
    ):
        assert launch_design(c, a, "bad-design", sha_, **kw).status_code == code, kw
    assert launch_design(c, a, "designed", sha).status_code == 200 and ("launch", "designed") in waiting(c, a)
    c.put("/v1/runner", json=about("careful"), headers=H(a["runner2"]))
    c.put("/v1/runner", json=about("lab"), headers=H(b["runner"]))
    assert (get(), get("runner2"), get("runner", b), get("read")) == (200, 404, 404, 403)
    assert read().json() == {"text": text} and [
        read("read", b).status_code,
        read("runner").status_code,
        read("ingest").status_code,
        read(s="0" * 64).status_code,
        read(s="x").status_code,
    ] == [404, 403, 403, 404, 422]
    assert c.get(f"/v1/runner/designs/{sha}", headers=H(a["runner"])).json() == {"text": text}
    r = record(c, a, "designed")
    assert (r["design_sha256"], r["template"], r["template_sha256"]) == (sha, None, None)
    c.put("/v1/runner", json=about("lab"), headers=H(a["runner"]))


def test_messages_to_a_launched_run(env):
    c, a, b = env
    msg = lambda run="talks", **kw: (
        send(c, a, "message", {"to": {"agent": "researcher-1"}, "text": "look again", **kw}, run).status_code
    )  # noqa: E731
    inject = lambda run="talks", **kw: send(
        c, a, "inject", {"from": "critic", "to": "researcher-1", "text": "I agree", **kw}, run
    )  # noqa: E731
    assert (msg("cc-watched"), inject("cc-watched").status_code) == (409, 409)  # nobody launched that
    assert send(c, a, "message", {"text": "as before"}, "cc-watched").status_code == 409  # its watch does not allow it
    assert (
        c.post(
            "/v1/ingest",
            json={"run": {"id": "cc-watched"}, "heartbeat": True, "allows": ["message"]},
            headers=H(a["ingest"]),
        ).status_code
        == 200
    )
    assert send(c, a, "message", {"text": "as before"}, "cc-watched").status_code == 200
    launch(c, a, "talks")
    step(c, a, "talks", "accepted")
    lab = lambda: next(x for x in c.get("/v1/runners", headers=H(a["read"])).json()["runners"] if x["name"] == "lab")  # noqa: E731
    for kw in ({"allow_inject": True, "batches": True}, {}):  # an earlier runner does not say
        assert c.put("/v1/runner", json=about("lab", **kw), headers=H(a["runner"])).status_code == 200 and bool(
            lab().get("batches")
        ) is bool(kw)
    k = c.post("/v1/runner/runs/talks/key", json={}, headers=H(a["runner"])).json()["key"]
    assert msg() == 409  # not running yet
    assert step(c, a, "talks", "running", takes=["message", "inject"]).status_code == 200 and record(c, a, "talks")[
        "takes"
    ] == ["inject", "message"]
    for bad in (
        {"to": "researcher-1"},
        {"to": {"agent": "x", "type": "y"}},
        {"to": {}},
        {"text": " "},
        {"from": "critic"},
    ):
        assert msg(**bad) == 422, bad
    for run, args in (("talks", {"to": {"agent": "researcher-1"}}), ("cc-watched", {})):
        r = send(c, a, "message", {**args, "text": "x" * 50_001}, run)
        assert (r.status_code, r.json()["detail"]) == (422, "50,001 characters, and a message has at most 50,000")
    assert send(c, a, "message", {"text": "\U0001f600" * 50_000}, "cc-watched").status_code == 200
    long, _ = c.get("/v1/runs/cc-watched/messages", params={"text": 2000}, headers=H(a["read"])).json()["messages"]
    assert (long["text"], long["length"]) == ("\U0001f600" * 2000, 50_000)
    assert send(c, a, "message", {"text": "to whom?"}, "talks").status_code == 422
    assert (inject(to="critic").status_code, inject(**{"from": ""}).status_code, inject("*").status_code) == (
        422,
        422,
        422,
    )
    assert msg() == 200 and msg(to={"type": "researcher"}) == 200
    for bad in ("x", 5, "", ulid(1).lower()):
        assert inject(batch=bad).status_code == 422, bad
    assert msg(batch=ulid(1)) == 422
    id = inject(batch=ulid(1)).json()["id"]
    assert [x for x in waiting(c, a) if x[1] == "talks"][-3:] == [
        ("message", "talks"),
        ("message", "talks"),
        ("inject", "talks"),
    ]

    def edge(n, run="talks", key=k, code=200, **kw):
        e = {
            "id": ulid(n),
            "ts": "2026-12-18T10:00:00Z",
            "from": "critic",
            "to": "researcher-1",
            "kind": "messages",
            "command": id,
            **kw,
        }
        assert (
            c.post(
                "/v1/ingest",
                json={"run": {"id": run}, "agents": [{"id": "critic"}, {"id": "researcher-1"}], "exact_edges": [e]},
                headers=H(key),
            ).status_code
            == code
        ), kw

    for n, kw in enumerate(
        (
            {"from": "researcher-1", "to": "critic"},
            {"to": "researcher-2"},
            {"command": ulid(1)},
            {"kind": "forks"},
            {"refused": "no"},
        ),
        900_000,
    ):
        edge(n, code=422, **kw)
    edge(900_010)
    edge(900_011)  # the same command again adds nothing
    edge(900_012, command=None)  # a real one beside it
    (e,) = c.get("/v1/swarm", params={"id": "talks"}, headers=H(a["read"])).json()["edges"]
    assert (e["count"], e["injected"]) == (2, 1) and [
        (x.get("command"), x["via"]) for x in e["evidence"] if "command" in x
    ] == [(id, "operator")]
    c.post(
        "/v1/ingest",
        json={
            "run": {"id": "talks"},
            "events": [
                {
                    "id": ulid(900_030),
                    "ts": "2026-12-18T10:00:00Z",
                    "kind": "output",
                    "agent_id": "critic",
                    "payload": {"round": 1, "title": "t"},
                }
            ],
        },
        headers=H(k),
    )
    # one of the two is a person's
    assert c.get("/v1/swarm/rounds", params={"id": "talks"}, headers=H(a["read"])).json()["links"] == [
        [0, "talks|critic", "talks|researcher-1", 2, 1]
    ]
    said = [
        {
            "id": ulid(900_020 + i),
            "ts": "2026-12-18T10:00:00Z",
            "kind": "action_receipt",
            "payload": {"command": id, "reason": None, **p},
        }
        for i, p in enumerate(({"status": "taken"}, {"status": "delivered", "agent": "researcher-1"}))
    ]
    c.post("/v1/ingest", json={"run": {"id": "talks"}, "events": said}, headers=H(k))
    got = c.get("/v1/runs/talks/messages", headers=H(a["read"]))
    assert got.status_code == 200, got.text
    got = got.json()["messages"]
    assert [(m["op"], m["from"], m["to"], m["text"]) for m in got] == [
        ("inject", "critic", "researcher-1", "I agree"),
        ("message", None, {"type": "researcher"}, "look again"),
        ("message", None, {"agent": "researcher-1"}, "look again"),
    ]
    assert (
        [(x["status"], x["agent"]) for x in got[0]["receipts"]] == [("taken", None), ("delivered", "researcher-1")]
        and not got[0]["expired"]
        and got[1]["receipts"] == []
    )
    assert (
        c.get("/v1/runs/talks/messages", headers=H(b["read"])).json()
        == {"messages": [], "control": None, "more": False}
        and c.get("/v1/runs/talks/messages", headers=H(k)).status_code == 403
    )
    step(c, a, "talks", "finished")
    assert msg() == 409


def test_what_the_messages_of_a_run_read_is_bounded(env, monkeypatch):
    """Receipts may come from any key that reports the run, as many and as long as it likes, and signed texts may have
    880 KB each."""
    from swint_server import messages, reads

    c, a, _ = env
    get = lambda **p: c.get("/v1/runs/cc-watched/messages", params=p, headers=H(a["read"])).json()  # noqa: E731
    first = get()
    n = len(first["messages"])
    assert n >= 2 and first["more"] is False and get(limit=n)["more"] is False and get(limit=n - 1)["more"] is True
    newest = first["messages"][0]["command"]
    said = [
        {
            "id": ulid(910_000 + i),
            "ts": "2026-12-18T10:00:00Z",
            "kind": "action_receipt",
            "payload": {"command": newest, "status": "taken" * 20, "reason": "r" * 5000, "agent": f"researcher-{i}"},
        }
        for i in range(300)
    ]
    assert (
        c.post("/v1/ingest", json={"run": {"id": "cc-watched"}, "events": said}, headers=H(a["ingest"])).status_code
        == 200
    )
    m = get()["messages"][0]  # a message to a whole type has a receipt of each agent
    assert len({x["agent"] for x in m["receipts"]}) == 300 and m["more_receipts"] is False
    monkeypatch.setattr(messages, "RECEIPTS", 20)
    m = get()["messages"][0]
    assert (
        len(m["receipts"]) == 20
        and m["more_receipts"] is True
        and {(len(x["reason"]), len(x["status"])) for x in m["receipts"]} == {(1000, 40)}
    )
    assert get()["messages"][1]["more_receipts"] is False
    monkeypatch.setattr(messages, "RECEIPTS", 2000)
    monkeypatch.setattr(reads, "PAGE_BYTES", 100_000)  # all receipts together are bounded too
    assert (
        0 < len(get(limit=1)["messages"][0]["receipts"]) < 100 and get(limit=1)["messages"][0]["more_receipts"] is True
    )
    monkeypatch.setattr(reads, "PAGE_BYTES", 1)  # every signed text is more than that: one a page, and more says so
    cut = get()
    assert [x["command"] for x in cut["messages"]] == [newest] and cut["more"] is True


def test_a_design_on_the_real_runner(env, tmp_path, monkeypatch):
    """Stored, launched, fetched, checked against the machine's own list, and refused there for what it does
    not allow."""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "client"))
    from swint import runner
    from swint.commands import pin_of
    from swint_server.commands import parse_key

    c, _, b = env
    tmp_path.chmod(0o700)
    setup = runner.Setup(
        {
            "name": "lab",
            "project": b["pid"],
            "pins": [pin_of(parse_key(b["sign"].text)[1])],
            "trust_console_launches": True,
            "max_running": 2,
            "max_usd_per_day": 1,
            "designs": {
                k: v
                for k, v in {**DESIGNS, "connections": {}}.items()
                if k not in ("harnesses", "providers", "sources", "operator", "gateway", "task")
            },
        }
    )

    class Api:
        url, ca = "https://127.0.0.1:1", None  # so its program reports to nobody, and sets its events aside

        def __call__(self, method, path, body=None, key=None, **params):
            r = c.request(method, path, json=body, params=params, headers=H(key or b["runner"]))
            if r.status_code >= 400:
                raise urllib.error.HTTPError(path, r.status_code, r.text, {}, io.BytesIO(r.content))
            return r.json()

    api = Api()
    api("PUT", "/v1/runner", setup.public())
    r = runner.Runner(setup, api, tmp_path / "state", lambda m: None)
    model = {"provider": "openrouter", "id": "lab/small", "connection": "openrouter"}
    d = {
        "spec": "swint.swarm/1",
        "id": "x",
        "name": "x",
        "types": [{"id": "worker", "n": 2, "model": model, "harness": "messages-loop"}],
        "topology": {"preset": "all"},
        "schedule": {"mode": "rounds", "rounds": 1, "order": "together"},
        "gate": {"mode": "observe"},
        "runner": {"kind": "none"},
    }
    setup.designs.command = ["/bin/sh", "-c", 'read start; echo \'{"type": "ready"}\'; echo \'{"type": "done"}\'']
    try:
        for run, design in (("drawn", d), ("too-many", {**d, "types": [{**d["types"][0], "n": 50}]})):
            sha = c.post("/v1/designs", json={"text": json.dumps(design)}, headers=H(b["control"])).json()["sha256"]
            assert launch_design(c, b, run, sha).status_code == 200
        end = time.monotonic() + 20
        while {record(c, b, x)["state"] for x in ("drawn", "too-many")} != {"finished", "refused"}:
            assert time.monotonic() < end, (record(c, b, "drawn"), record(c, b, "too-many"))
            r.tick()
            r.guard()
            time.sleep(0.02)
    finally:
        for child in r.children.values():
            child.p.kill()
        r.held.close()
    assert record(c, b, "too-many")["why"] == "50 agents, but this machine allows 5"
    config = c.get("/v1/runs/drawn", headers=H(b["read"])).json()["run"]["config"]
    assert config["types"] == d["types"] and config["runner"] == {"kind": "dry-run"} and config["id"] == "drawn"


def test_what_a_gateway_measured(env):
    """Its calls are the only ones that count for the run, and only its runner can send them."""
    c, a, b = env
    call = lambda i, usd, **kw: {
        "id": ulid(next(N)),
        "ts": f"2026-12-19T10:0{i}:00Z",
        "agent": "researcher-1",
        "provider": "openrouter",
        "model": "lab/small",
        "input_tokens": 100,
        "output_tokens": 10,
        "cache_read_tokens": 5,
        "cache_write_tokens": 0,
        "cost_usd": usd,
        "cost_source": "provider",
        **kw,
    }
    post = lambda calls, run="gated", who="runner", org=b: c.post(
        f"/v1/runner/runs/{run}/calls", json={"calls": calls}, headers=H(org[who])
    )
    assert c.put("/v1/runner", json=about("lab"), headers=H(b["runner"])).status_code == 200
    assert launch(c, b, "gated", mode="live", usd=1).status_code == 200
    assert post([call(1, 0.1)]).status_code == 409  # not yet accepted
    assert step(c, b, "gated", "accepted").status_code == 200
    k = c.post("/v1/runner/runs/gated/key", json={}, headers=H(b["runner"])).json()["key"]
    own = [
        {
            "id": ulid(next(N)),
            "ts": "2026-12-19T10:01:00Z",
            "kind": "model_call",
            "agent_id": "researcher-1",
            "payload": {
                "model": "lab/small",
                "input_tokens": 9,
                "output_tokens": 9,
                "cost_usd": usd,
                "cost_source": "provider",
            },
        }
        for usd in (0.1, 0.3)
    ]
    assert (
        c.post(
            "/v1/ingest", json={"run": {"id": "gated"}, "agents": [{"id": "researcher-1"}], "events": own}, headers=H(k)
        ).status_code
        == 200
    )
    total = lambda: {
        k: round(sum(u[k] for u in c.get("/v1/runs/gated", headers=H(b["read"])).json()["usage"]), 6)
        for k in ("calls", "cost_usd", "measured_calls", "input_tokens")
    }
    assert total() == {"calls": 2, "cost_usd": 0.4, "measured_calls": 0, "input_tokens": 18}
    assert step(c, b, "gated", "running", measured=True).status_code == 200
    # what the program says no longer counts, also before the first call
    assert total()["calls"] == 0 and record(c, b, "gated")["measured"] is True
    first = call(1, 0.1)
    # sent again: kept as it was
    assert (
        post([first, call(2, 0.15, agent=None, cost_source="estimate")]).status_code == 200
        and post([{**first, "cost_usd": 9}]).status_code == 200
    )
    assert total() == {"calls": 2, "cost_usd": 0.25, "measured_calls": 2, "input_tokens": 200}
    days = c.get("/v1/usage", params={"days": 366}, headers=H(b["read"])).json()["days"]
    day = next(d for d in days if d["day"] == "2026-12-19")
    assert day["measured_calls"] == 2 and round(day["cost_usd"], 6) >= 0.25
    u = c.get("/v1/runs/gated/usage", headers=H(b["read"])).json()
    assert (
        u["start"].startswith("2026-12-19T10:01")
        and u["end"].startswith("2026-12-19T10:02")
        and {x["agent_id"] for x in u["agents"]} == {"researcher-1", None}
    )
    steps = c.get("/v1/runs/gated/activity", headers=H(b["read"])).json()["steps"]
    assert round(sum(s["cost_usd"] for s in steps), 6) == 0.25 and all(
        {"events", "calls", "failed"} <= set(s) for s in steps
    )
    for who, org, run, code in (
        ("runner2", b, "gated", 409),
        ("runner", a, "gated", 404),
        ("ingest", b, "gated", 403),
        ("read", b, "gated", 403),
        ("control", b, "gated", 403),
    ):
        assert post([call(3, 1)], run, who, org).status_code == code, who
    # the program's own key
    assert c.post("/v1/runner/runs/gated/calls", json={"calls": [call(3, 1)]}, headers=H(k)).status_code in (401, 403)
    assert post([call(7, 0.0, finish_reason="length", reasoning_tokens=4096)]).status_code == 200
    for bad in (
        {"finish_reason": "<b>"},
        {"reasoning_tokens": -1},
        {"cost_usd": -1},
        {"cost_usd": "NaN"},
        {"input_tokens": -1},
        {"id": "x"},
        {"ts": "2026-12-19T10:00:00"},
        {"cost_source": "measured"},
        {"odd": 1},
        {"agent": "x" * 129},
    ):
        assert post([call(3, 1, **bad)]).status_code == 422, bad
    assert post([call(3, 0.05, model="nul\x00")]).status_code == 200
    # late ones still arrive
    assert (
        step(c, b, "gated", "finished", spent=0.3, measured=True).status_code == 200
        and post([call(4, 0.05)]).status_code == 200
    )
    assert (
        launch(c, b, "dryer").status_code == 200
        and step(c, b, "dryer", "accepted").status_code == 200
        and post([call(1, 1)], "dryer").status_code == 409
    )
