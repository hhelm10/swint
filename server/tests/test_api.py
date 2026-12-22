"""API tests against the real Postgres in the compose stack:
docker compose run --rm api pytest -q tests"""

import io
import json
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from swint_server import admin, db
from swint_server.app import app
from swint_server.ingest import CLIENT

CROCK = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid(i):
    n = (1_800_000_000_000 << 80) | (uuid.uuid4().int >> 48) | i
    return "".join(CROCK[(n >> (5 * k)) & 31] for k in range(25, -1, -1))


def key(*args):
    out = io.StringIO()
    with redirect_stdout(out):
        admin.main(["create-key", *args])
    return out.getvalue().strip()


@pytest.fixture(scope="module")
def env():
    tag = uuid.uuid4().hex[:8]
    orgs = {}
    for o in ("a", "b"):
        name = f"org-{o}-{tag}"
        admin.main(["create-org", name])
        admin.main(["create-project", name, "p1"])
        admin.main(["create-project", name, "p2"])
        orgs[o] = {
            "ingest": key(name, "ing", "--scopes", "ingest", "--project", "p1"),
            "read": key(name, "rd", "--scopes", "read", "--project", "p1"),
            "org_read": key(name, "ord", "--scopes", "read"),
            "p2_read": key(name, "rd2", "--scopes", "read", "--project", "p2"),
        }
    with TestClient(app) as c:
        yield c, orgs


def H(k):
    return {"Authorization": f"Bearer {k}"}


def batch(run="r1", n=3, t0=None):
    t0 = t0 or datetime(2026, 12, 17, tzinfo=timezone.utc)
    return {
        "run": {"id": run, "name": "test run"},
        "agents": [{"id": "main", "role": "orchestrator", "model": "claude-opus-5-5"}],
        "events": [
            {
                "id": ulid(i),
                "ts": (t0 + timedelta(seconds=i)).isoformat(),
                "kind": "tool_call",
                "agent_id": "main",
                "payload": {"tool": "Bash", "i": i},
            }
            for i in range(n)
        ],
    }


def test_ingest_and_read(env):
    c, k = env
    b = batch()
    r = c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"]))
    assert r.status_code == 200 and r.json() == {"accepted": 3, "inserted": 3, "client": CLIENT}
    assert c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"])).json()["inserted"] == 0  # idempotent
    runs = c.get("/v1/runs", headers=H(k["a"]["read"])).json()["runs"]
    assert [r["id"] for r in runs] == ["r1"] and runs[0]["agents"] == 1
    ev = c.get("/v1/runs/r1/events", headers=H(k["a"]["read"])).json()
    assert [e["payload"]["i"] for e in ev["events"]] == [0, 1, 2]
    page = c.get(f"/v1/runs/r1/events?after={ev['events'][0]['seq']}", headers=H(k["a"]["read"])).json()
    assert len(page["events"]) == 2
    detail = c.get("/v1/runs/r1", headers=H(k["a"]["read"])).json()
    assert detail["kinds"] == {"tool_call": 3} and detail["agents"][0]["model"] == "claude-opus-5-5"


def test_tenants_are_isolated(env):
    c, k = env
    c.post("/v1/ingest", json=batch("only-a"), headers=H(k["a"]["ingest"]))
    assert c.get("/v1/runs", headers=H(k["b"]["read"])).json()["runs"] == []
    assert c.get("/v1/runs/only-a", headers=H(k["b"]["read"])).status_code == 404
    assert c.get("/v1/runs/only-a/events", headers=H(k["b"]["read"])).json()["events"] == []
    # an org key cannot name another org's project, even by id
    pid_a = c.get("/v1/runs/only-a", headers=H(k["a"]["read"])).json()["run"]["project_id"]
    assert c.get(f"/v1/runs?project={pid_a}", headers=H(k["b"]["org_read"])).status_code == 404
    # nor can a key for another project in the same org
    assert c.get("/v1/runs", headers=H(k["a"]["p2_read"])).json()["runs"] == []


def test_rls_holds_without_app_filters(env):
    """Even a query with no WHERE clause sees only the org set for the transaction."""
    c, k = env
    c.post("/v1/ingest", json=batch("rls-a"), headers=H(k["b"]["ingest"]))
    with db.owner_conn() as oc:
        b_org = oc.execute("select org_id from runs where id = 'rls-a'").fetchone()["org_id"]
    with db.tenant(b_org) as t:
        orgs = {r["org_id"] for r in t.execute("select distinct org_id from events")}
    assert orgs == {b_org}
    with db.anon() as t:
        assert t.execute("select count(*) as n from events").fetchone()["n"] == 0


def test_events_are_append_only(env):
    import psycopg

    with db.tenant(uuid.uuid4()) as t:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            t.execute("delete from events")


def test_auth_and_scopes(env):
    c, k = env
    assert c.get("/v1/runs").status_code == 401
    assert c.get("/v1/runs", headers=H("swint_deadbeef_nope")).status_code == 401
    bad = k["a"]["read"][:-3] + "xyz"
    assert c.get("/v1/runs", headers=H(bad)).status_code == 401
    assert c.post("/v1/ingest", json=batch(), headers=H(k["a"]["read"])).status_code == 403
    assert c.get("/v1/runs", headers=H(k["a"]["ingest"])).status_code == 403
    assert c.get("/v1/runs", headers=H(k["a"]["org_read"])).status_code == 400


def test_validation(env):
    c, k = env
    b = batch()
    b["events"][0]["id"] = "not-a-ulid"
    assert c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"])).status_code == 422
    for first, status in (("8", 422), ("Z", 422), ("7", 200)):  # 26 digits of base32 hold 130 bits, a ULID 128
        b = batch(run="first-digit", n=1)
        b["events"][0]["id"] = first + "ZZZZZZZZZZZZZZZZZZZZZZZZZ"
        assert c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"])).status_code == status, first
    b = batch()
    b["events"][0]["kind"] = "exec"
    assert c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"])).status_code == 422
    b = batch(run="bad run id!")
    assert c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"])).status_code == 422
    big = batch()
    big["events"][0]["payload"] = {"x": "y" * (5 * 1024 * 1024)}
    assert c.post("/v1/ingest", json=big, headers=H(k["a"]["ingest"])).status_code == 413


def test_finish_marks_run(env):
    c, k = env
    b = batch("fin", 1)
    b["events"].append(
        {"id": ulid(99), "ts": "2026-12-17T01:00:00+00:00", "kind": "state", "payload": {"state": "finished"}}
    )
    c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"]))
    r = c.get("/v1/runs/fin", headers=H(k["a"]["read"])).json()["run"]
    assert r["status"] == "finished" and r["ended_at"]


def test_any_valid_json_is_stored(env):
    """Text Postgres cannot hold is replaced, wherever it appears, and never causes a 500."""
    c, k = env
    b = batch("odd", 1)
    b["run"]["name"] = "n\x00ame"
    b["run"]["config"] = {"c\x00": "\ud800"}
    b["agents"][0]["name"] = "a\x00"
    b["events"][0].update(
        payload={
            "nul": "a\x00b",
            "k\x00ey": ["\udc00", {"deep": "\x00"}],
            "emoji": "\U0001f600",
            "literal": "\\u0000",
            "big": "BIG",
        },
        refs={"to": "x\x00"},
        agent_id="ag\x00ent",
        parent_id="p\x00",
    )
    body = json.dumps(b).replace('"BIG"', "1e999")
    r = c.post("/v1/ingest", content=body, headers={**H(k["a"]["ingest"]), "Content-Type": "application/json"})
    assert r.status_code == 200 and r.json()["inserted"] == 1
    e = c.get("/v1/runs/odd/events", headers=H(k["a"]["read"])).json()["events"][0]
    assert e["payload"] == {
        "nul": "a\ufffdb",
        "k\ufffdey": ["\ufffd", {"deep": "\ufffd"}],
        "emoji": "\U0001f600",
        "literal": "\\u0000",
        "big": None,
    }
    assert e["refs"] == {"to": "x\ufffd"} and e["agent_id"] == "ag\ufffdent" and e["parent_id"] == "p\ufffd"
    assert c.get("/v1/runs/odd", headers=H(k["a"]["read"])).json()["run"]["name"] == "n\ufffdame"


# which of these broke the encoder depended on the machine's Python
DEEP = (101, 200, 300, 400, 480, 600, 900, 5000, 100_000)


def test_deep_json_is_refused_before_anything_walks_it(env):
    c, k = env
    json_ = {"Content-Type": "application/json"}
    for depth in DEEP:
        for inside in ("[" * depth + "]" * depth, '{"a":' * depth + "1" + "}" * depth):
            body = json.dumps(batch("deep", 1)).replace('"i": 0', '"i": ' + inside)
            for content in (body, inside):
                r = c.post("/v1/ingest", content=content, headers={**H(k["a"]["ingest"]), **json_})
                assert r.status_code == 422 and len(r.content) < 500, (depth, r.status_code)
            for path in ("/v1/ingest", "/v1/commands"):
                # without a key too
                assert c.post(path, content=inside, headers=json_).status_code in (401, 422), (path, depth)
    assert c.get("/v1/runs/deep", headers=H(k["a"]["read"])).status_code == 404  # nothing was stored
    fits = json.dumps(batch("fits", 1)).replace('"i": 0', '"i": ' + "[" * 90 + "]" * 90)
    assert c.post("/v1/ingest", content=fits, headers={**H(k["a"]["ingest"]), **json_}).status_code == 200
    assert c.get("/v1/runs/fits/events", headers=H(k["a"]["read"])).status_code == 200


def test_a_refused_body_is_not_sent_back(env):
    c, k = env
    b = batch("echo", 1)
    for content, kind in (
        (json.dumps({**b, "events": [{**b["events"][0], "kind": "SECRET-KIND"}]}), "application/json"),
        (b"\xff\xfeSECRET", "text/plain"),
        (json.dumps({**b, "edges": [{"\ud800": "SECRET"}]}), "application/json"),
        ("[" * 50, "application/json"),
        ('{"SECRET": ', "application/json"),
    ):
        r = c.post("/v1/ingest", content=content, headers={**H(k["a"]["ingest"]), "Content-Type": kind})
        assert r.status_code == 422 and r.json()["detail"] and "SECRET" not in r.text, (r.status_code, r.text[:200])


def test_every_route_checks_the_depth():
    from fastapi.routing import APIRoute
    from swint_server.body import Shallow

    assert [r.path for r in app.routes if isinstance(r, APIRoute) and not isinstance(r, Shallow)] == []


def test_reading_backwards(env):
    c, k = env
    c.post("/v1/ingest", json=batch("back", 10), headers=H(k["a"]["ingest"]))

    def get(q):
        r = c.get(f"/v1/runs/back/events?{q}", headers=H(k["a"]["read"]))
        assert r.status_code == 200
        return [e["payload"]["i"] for e in r.json()["events"]], r.json()

    newest, r = get("latest=true&limit=4")
    assert newest == [6, 7, 8, 9]
    assert get(f"after={r['next']}")[0] == []  # nothing newer: following starts from here
    older, r = get(f"before={r['prev']}&limit=4")
    assert older == [2, 3, 4, 5]
    oldest, r = get(f"before={r['prev']}&limit=4")
    assert oldest == [0, 1]
    assert get(f"before={r['prev']}")[1]["prev"] is None
    assert get("limit=3")[0] == [0, 1, 2]
    for bad in ("before=-1", "after=99999999999999999999", "before=99999999999999999999"):
        assert c.get(f"/v1/runs/back/events?{bad}", headers=H(k["a"]["read"])).status_code == 422


def test_odd_token_counts_do_not_break_a_run(env):
    c, k = env
    b = batch("usage", 3)
    for e, n in zip(b["events"], (5, "many", 2.5)):
        e.update(kind="model_call", payload={"model": "m", "input_tokens": n, "output_tokens": None})
    c.post("/v1/ingest", json=b, headers=H(k["a"]["ingest"]))
    r = c.get("/v1/runs/usage", headers=H(k["a"]["read"]))
    assert r.status_code == 200 and r.json()["usage"][0]["input_tokens"] == 7.5 and r.json()["usage"][0]["calls"] == 3


@pytest.mark.parametrize("state", ["finished", "failed", "stopped"])
def test_only_the_runs_own_state_ends_it(env, state):
    """What an agent says about itself, such as that it has finished, is not the end of the run."""
    c, k = env
    run, me = f"ends-{state}", H(k["a"]["ingest"])
    own = lambda i, **kw: {
        "id": ulid(i),
        "ts": f"2026-12-17T01:00:{i:02}+00:00",
        "kind": "state",
        "payload": {"state": state},
        **kw,
    }
    get = lambda: c.get(f"/v1/runs/{run}", headers=H(k["a"]["read"])).json()["run"]
    b = batch(run, 1)
    b["agents"].append({"id": "other"})
    b["events"].append(own(10, agent_id="main"))
    assert c.post("/v1/ingest", json=b, headers=me).status_code == 200 and (get()["status"], get()["ended_at"]) == (
        "running",
        None,
    )
    b["events"] = [
        {
            "id": ulid(20),
            "ts": "2026-12-17T01:00:20+00:00",
            "kind": "output",
            "agent_id": "other",
            "payload": {"text": "going on"},
        },
        own(30),
        own(40, agent_id="other"),
    ]
    assert c.post("/v1/ingest", json=b, headers=me).status_code == 200
    # its own, not the agent's that came later
    assert get()["status"] == state and get()["ended_at"].startswith("2026-12-17T01:00:30")


def test_the_api_names_the_client_of_this_repository():
    from pathlib import Path

    at = Path(__file__).resolve().parents[2] / "client" / "swint" / "__init__.py"
    if not at.exists():
        pytest.skip("only the server is here")
    assert f'__version__ = "{CLIENT}"' in at.read_text()
