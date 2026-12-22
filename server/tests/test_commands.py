"""Commands: signed by a control key, stored as sent, handed only to the runs they are for."""

import base64
import json
import time
import uuid
from pathlib import Path

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from fastapi.testclient import TestClient

from swint_server import admin, db
from swint_server.app import app
from swint_server.commands import PREFIX, PUBLIC, check, parse_key

from test_api import H, batch, key, ulid

# the client's tests check it too
VECTOR = json.loads((Path(__file__).parents[2] / "client/tests/vectors/command_v2.json").read_text())


def b64(b):
    return base64.b64encode(b).decode()


class Signer:
    def __init__(self):
        self.ed, self.ml = Ed25519PrivateKey.generate(), MLDSA65PrivateKey.generate()
        self.text = PUBLIC + b64(self.ed.public_key().public_bytes_raw() + self.ml.public_key().public_bytes_raw())
        self.id = parse_key(self.text)[0]

    def sign(self, m):
        return {"ed25519": b64(self.ed.sign(m)), "ml-dsa-65": b64(self.ml.sign(m))}

    def __call__(self, project, raw=None, **kw):
        now = int(time.time() * 1000)
        c = {
            "id": ulid(0),
            "project": project,
            "run": "r1",
            "op": "stop",
            "args": {},
            "by": "op@example.com",
            "reason": "test",
            "issued": now,
            "expires": now + 60_000,
            **kw,
        }
        p = json.dumps(c).encode() if raw is None else raw
        return {"v": 2, "key": self.id, "payload": b64(p), "sigs": self.sign(PREFIX + p)}


@pytest.fixture(scope="module")
def env():
    tag, out = uuid.uuid4().hex[:8], {}
    for o in ("a", "b"):
        name, s = f"cmd-{o}-{tag}", Signer()
        admin.main(["create-org", name])
        for p in ("p1", "p2"):
            admin.main(["create-project", name, p])
        admin.main(["add-control-key", name, "p1", "panel", s.text])
        with db.owner_conn() as c:
            pid = {
                r["name"]: str(r["id"])
                for r in c.execute(
                    "select p.name, p.id from projects p join orgs o on o.id = p.org_id where o.name = %s", (name,)
                )
            }
        out[o] = {
            "org": name,
            "sign": s,
            "pid": pid,
            **{k: key(name, k, "--scopes", k, "--project", "p1") for k in ("control", "listen", "ingest", "read")},
            "p2": key(name, "p2", "--scopes", "control,listen", "--project", "p2"),
            "wide": key(name, "w", "--scopes", "control,listen"),
        }
    with TestClient(app) as c:
        for run in ("relay", "elsewhere", "scoped", "bad", "bad2", "brief", "aud", "r1"):
            watch(c, out["a"], run, "stop", "pause")
        yield c, out["a"], out["b"]


def watch(c, a, run, *ops, **kw):
    r = c.post("/v1/ingest", json={"run": {"id": run}, "heartbeat": True, "allows": ops, **kw}, headers=H(a["ingest"]))
    assert r.status_code == 200 and "ignored" not in r.json(), r.text


def post(c, k, e):
    return c.post("/v1/commands", json=e, headers=H(k))


def got(c, k, run, after=0):
    r = c.get("/v1/commands", params={"run": run, "after": after}, headers=H(k))
    assert r.status_code == 200, r.text
    return r.json()


def own(c, k, run):
    """Commands sent to this run by name; the ones other tests sent to * arrive as well."""
    return [e for e in got(c, k, run)["commands"] if json.loads(base64.b64decode(e["payload"]))["run"] == run]


def test_the_shared_example():
    e, (kid, public) = VECTOR["envelope"], parse_key(VECTOR["public"])
    assert kid == e["key"]
    check(
        public,
        PREFIX + base64.b64decode(e["payload"]),
        *(base64.b64decode(e["sigs"][k]) for k in ("ed25519", "ml-dsa-65")),
    )


def test_public_keys_are_offered_to_listeners(env):
    c, a, b = env
    r = c.get("/v1/control-keys", headers=H(a["listen"]))
    assert r.status_code == 200 and {"id": a["sign"].id, "public": a["sign"].text} in r.json()["keys"]
    assert b["sign"].id not in r.text and c.get("/v1/control-keys", headers=H(a["p2"])).json() == {
        "project": a["pid"]["p2"],
        "keys": [],
    }
    for k in ("ingest", "read", "control"):
        assert c.get("/v1/control-keys", headers=H(a[k])).status_code == 403


def test_relays_the_exact_bytes(env):
    c, a, _ = env
    one, everyone, other = (a["sign"](a["pid"]["p1"], run=r) for r in ("relay", "*", "elsewhere"))
    for e in (one, everyone, other):
        assert post(c, a["control"], e).json()["new"] is True
    assert post(c, a["control"], one).json()["new"] is False  # sending twice is harmless
    r = got(c, a["listen"], "relay")
    assert r["commands"] == [one, everyone] and got(c, a["listen"], "relay", r["next"]) == {
        "commands": [],
        "next": r["next"],
    }


def test_scopes_and_projects(env):
    c, a, b = env
    e = a["sign"](a["pid"]["p1"], run="scoped")
    for k in ("listen", "ingest", "read"):
        assert post(c, a[k], e).status_code == 403
    for k in ("control", "ingest", "read"):
        assert c.get("/v1/commands?run=scoped", headers=H(a[k])).status_code == 403
    assert (
        c.get("/v1/runs", headers=H(a["listen"])).status_code == 403
        and c.post("/v1/ingest", json=batch(), headers=H(a["listen"])).status_code == 403
    )
    assert c.get("/v1/commands?run=x").status_code == 401 and post(c, a["wide"], e).status_code == 400
    # their project doesn't know this key
    assert post(c, a["p2"], e).status_code == post(c, b["control"], e).status_code == 403
    assert post(c, a["control"], a["sign"](a["pid"]["p2"])).status_code == 403  # right key, command for another project
    assert post(c, a["control"], e).status_code == 200
    assert got(c, a["p2"], "scoped")["commands"] == got(c, b["listen"], "scoped")["commands"] == []


def test_refuses_bad_ones(env):
    c, a, _ = env
    p, s, now = a["pid"]["p1"], a["sign"], int(time.time() * 1000)
    good = s(p, run="bad")
    stranger = Signer()
    assert post(c, a["control"], stranger(p)).status_code == 403
    assert post(c, a["control"], {**stranger(p), "key": s.id}).status_code == 403
    assert post(c, a["control"], {**good, "payload": s(p)["payload"]}).status_code == 403
    for kw in (
        {"op": "exec"},
        {"expires": now - 1},
        {"expires": now + 8 * 86_400_000},
        {"expires": 10**40},
        {"issued": now + 200_000},
        {"id": "x"},
        {"run": "a b"},
        {"run": ""},
        {"by": ""},
        {"by": "a\x00b"},
        {"extra": 1},
        {"args": []},
        {"issued": "1"},
    ):
        assert post(c, a["control"], s(p, **{"run": "bad", **kw})).status_code == 422, kw
    for kw in (
        {"args": {"x": 1}},
        {"op": "message", "args": {"text": "hi", "more": 1}},
        {"op": "message", "args": {"text": "hi", "to": "a"}},
        {"op": "approve", "run": "*", "args": {"request": ulid(1), "shown": "a" * 64}},
        {"op": "disconnect", "args": {"connection": "x"}},
    ):
        # as a watch would refuse it, with the rules of client/tests/vectors/args.json
        r = post(c, a["control"], s(p, **{"run": "bad", **kw}))
        assert r.status_code == 422 and r.json()["detail"].startswith("not a valid "), kw
    for raw in (b"", b"[]", b"\xff", b"[" * 5000):
        assert post(c, a["control"], s(p, raw=raw)).status_code == 422, raw[:5]
    for name in good["sigs"]:  # one right signature is not enough
        assert (
            post(c, a["control"], {**good, "sigs": {**good["sigs"], name: stranger(p)["sigs"][name]}}).status_code
            == 403
        )
        assert (
            post(c, a["control"], {**good, "sigs": {k: v for k, v in good["sigs"].items() if k != name}}).status_code
            == 422
        )
    for e in (
        {**good, "sigs": "!"},
        {**good, "sigs": {**good["sigs"], "ed25519": "!"}},
        {**good, "v": 1},
        {**good, "key": "x"},
        {},
    ):
        assert post(c, a["control"], e).status_code == 422
    cid = ulid(0)
    assert post(c, a["control"], s(p, id=cid, run="bad2")).status_code == 200
    assert post(c, a["control"], s(p, id=cid, run="bad2", op="pause")).status_code == 409
    assert own(c, a["listen"], "bad") == []


def test_expired_commands_are_not_handed_out(env):
    c, a, _ = env
    now = int(time.time() * 1000)
    assert post(c, a["control"], a["sign"](a["pid"]["p1"], run="brief", expires=now + 1500)).status_code == 200
    assert len(own(c, a["listen"], "brief")) == 1
    time.sleep(1.6)
    assert own(c, a["listen"], "brief") == []


def test_audit_and_append_only(env):
    c, a, b = env
    cid = ulid(0)
    e = a["sign"](a["pid"]["p1"], id=cid, run="aud", reason="why not")
    assert [post(c, a["control"], e).json()["new"] for _ in range(2)] == [True, False]  # and one audit row, below
    with db.owner_conn() as o:
        rows = o.execute(
            "select actor, op, target, detail, org_id from audit where detail->>'id' = %s", (cid,)
        ).fetchall()
    assert (
        len(rows) == 1
        and rows[0]["actor"] == "op@example.com"
        and rows[0]["op"] == "command:stop"
        and rows[0]["detail"]["reason"] == "why not"
    )
    with db.tenant(rows[0]["org_id"]) as t:
        assert t.execute("select count(*) as n from commands where id = %s", (cid,)).fetchone()["n"] == 1
    for q in (
        "update commands set op = 'resume'",
        "delete from commands",
        "insert into control_keys select * from control_keys",
        "update control_keys set revoked_at = null",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.tenant(rows[0]["org_id"]) as t:
            t.execute(q)
    with db.anon() as t:
        assert t.execute("select count(*) as n from commands").fetchone()["n"] == 0


def test_revoked_control_key(env):
    c, a, _ = env
    s = Signer()
    admin.main(["add-control-key", a["org"], "p1", "old", s.text])
    assert post(c, a["control"], s(a["pid"]["p1"])).status_code == 200
    admin.main(["revoke-control-key", a["org"], "p1", s.id])
    assert post(c, a["control"], s(a["pid"]["p1"])).status_code == 403
    assert s.id not in c.get("/v1/control-keys", headers=H(a["listen"])).text
    for args in (
        ["add-control-key", a["org"], "p1", "x", s.text],
        ["add-control-key", a["org"], "p1", "x", "ed25519:" + b64(bytes(32))],
        ["revoke-control-key", a["org"], "p1", s.id],
    ):
        with pytest.raises(SystemExit):
            admin.main(args)


def test_only_what_the_watch_allows(env):
    c, a, _ = env
    n, answer = 0, {"request": ulid(1), "shown": "0" * 64}
    # of their form, so a refusal is for what the watch allows
    valid = {"message": {"text": "x"}, "approve": answer, "deny": answer}

    def may(op, run="w1"):
        nonlocal n
        n += 1
        r = post(c, a["control"], a["sign"](a["pid"]["p1"], id=ulid(500 + n), run=run, op=op, args=valid.get(op, {})))
        assert r.status_code in (200, 409), r.text
        assert r.status_code == 200 or f"{op} is not allowed for this session" in r.json()["detail"]
        return r.status_code == 200

    def shown(run="w1"):
        rows = {r["id"]: r for r in c.get("/v1/runs", params={"limit": 500}, headers=H(a["read"])).json()["runs"]}
        one = c.get(f"/v1/runs/{run}", headers=H(a["read"])).json()["run"]
        assert rows[run]["allows"] == one["allows"]
        return one["allows"]

    c.post("/v1/ingest", json={"run": {"id": "w1"}, "heartbeat": True}, headers=H(a["ingest"]))
    ops = ("message", "pause", "resume", "stop")
    assert shown() == [] and not any(may(op) for op in ops) and not may("stop", "never-seen")
    watch(c, a, "w1", "message", "approve", "inject", "constructor")  # an unknown word is left out, not stored
    assert shown() == ["message"] and [may(op) for op in (*ops, "approve", "deny")] == [True] + [False] * 5
    c.post("/v1/ingest", json=batch("w1"), headers=H(a["ingest"]))  # receipts, or a second watch that only reads
    c.post("/v1/ingest", json={"run": {"id": "w1"}, "heartbeat": True}, headers=H(a["ingest"]))
    assert may("message") and len(own(c, a["listen"], "w1")) == 2  # nothing of what was refused was kept
    with db.owner_conn() as o:
        o.execute(
            "update runs set allows_at = now() - interval '91 seconds' where id = 'w1' and project_id = %s",
            (a["pid"]["p1"],),
        )
    assert shown() == [] and not may("message")  # the watch is gone, although a heartbeat came just now
    watch(c, a, "w1", *ops)
    assert all(may(op) for op in ops)
    answer = c.get("/v1/runs/w1/messages", headers=H(a["read"])).json()
    assert (
        answer["control"]["op"] == "stop"
        and answer["control"]["receipts"] == []
        and answer["control"]["text"] is None
        and all(m["op"] == "message" for m in answer["messages"])
    )
    e = {
        "id": ulid(900),
        "ts": "2026-12-19T10:00:00Z",
        "kind": "action_receipt",
        "agent_id": None,
        "payload": {"command": answer["control"]["command"], "status": "applied", "reason": None},
    }
    c.post("/v1/ingest", json={"run": {"id": "w1"}, "events": [e]}, headers=H(a["ingest"]))
    assert [r["status"] for r in c.get("/v1/runs/w1/messages", headers=H(a["read"])).json()["control"]["receipts"]] == [
        "applied"
    ]
    watch(c, a, "w1")  # it ended
    assert shown() == [] and not any(may(op) for op in ops)
