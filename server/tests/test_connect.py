"""Connecting a machine by a click: the code gives nothing by itself, the click decides the workspace, and a machine's
key reaches only its own."""

import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from test_api import H, batch, key, ulid
from test_commands import Signer
from test_people import env, person, run_admin  # noqa: F401

from swint_server import bootstrap, connect, db, net

VECTORS = json.loads((Path(__file__).parents[2] / "client" / "tests" / "vectors" / "connect.json").read_text())
SIGNS = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
SERVER = Path(bootstrap.__file__).parent
# named in db.py, which the migrations use too
NOT_FOR_THE_API = {"SWINT_OWNER_DSN", "SWINT_APP_PASSWORD", "SWINT_POSITIONS_PASSWORD"}
UNNAMED = net.unnamed
P43, GONE = "p" * 43, {"detail": "this link no longer works"}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(connect, "asking", net.Limiter(1000, 1))
    monkeypatch.setattr(connect, "waiting", net.Limiter(1000, 1))
    monkeypatch.setattr(connect, "waiting_there", net.Limiter(1000, 1))
    monkeypatch.setattr(net, "unnamed", lambda place: secrets.token_hex(8))  # all tests come from one address


def owner(sql, *args):
    with db.owner_conn() as c:
        c.execute("set local row_security = off")
        r = c.execute(sql, args)
        return r.fetchall() if r.description else None


class Terminal:
    def __init__(self, c, name="ada-laptop", old=None, runs=(), **kw):
        self.c, secret = c, secrets.token_urlsafe(32)
        self.prefix, self.sha = "m" + secrets.token_hex(8), hashlib.sha256(secret.encode()).hexdigest()
        self.code = "-".join("".join(secrets.choice(SIGNS) for _ in range(4)) for _ in range(2))
        self.key = f"swint_{self.prefix}_{secret}"
        self.body = {
            "machine": name,
            "user": "ada",
            "client": "0.1.0",
            "code": self.code,
            "prefix": self.prefix,
            "sha256": self.sha,
            "proof": P43,
            **({"runs": list(runs)} if runs else {}),
            **kw,
        }
        self.old = old

    def ask(self, status=200, **kw):
        r = self.c.post("/v1/connect", json={**self.body, **kw}, headers=H(self.old) if self.old else {})
        assert r.status_code == status, r.text
        return self if status == 200 else r

    def wait(self, key=None):
        r = self.c.post("/v1/connect/wait", json={}, headers=H(key or self.key))
        assert r.status_code == 200, r.text
        return r.json()

    def send(self, run, code=200, n=1, swarm=None, **kw):
        b = batch(run, 0)
        if swarm:
            b["run"].update(swarm=swarm[0], swarm_name=swarm[1])
        b["events"] = [
            {
                "id": ulid(secrets.randbits(60)),
                "ts": "2026-12-19T10:00:00Z",
                "kind": "state",
                "agent_id": "main",
                "payload": {},
            }
            for _ in range(n)
        ]
        r = self.c.post("/v1/ingest", json={**b, **kw}, headers=H(self.key))
        assert r.status_code == code, r.text
        return r.json()


class Home:
    """The workspace of a person, as its operator sees it: with keys made by hand, and a control key."""

    def __init__(self, c, p):
        (r,) = owner(
            """select o.name, pr.name as project, pr.id, o.id as org from web_sessions s join orgs o on o.id = s.org_id
                      join projects pr on pr.id = s.project_id where s.prefix = %s""",
            p.key.split("_")[1],
        )
        self.c, self.name, self.project, self.id, self.org = c, r["name"], r["project"], str(r["id"]), r["org"]

    def key(self, scopes):
        return key(self.name, scopes, "--scopes", scopes, "--project", self.project)

    def stop(self, run):
        """A signed command for a run, and its id."""
        signer = Signer()
        run_admin("add-control-key", self.name, self.project, "test", signer.text)
        e, id = signer(self.id, run=run, id=(i := ulid(secrets.randbits(60)))), i
        r = self.c.post("/v1/commands", json=e, headers=H(self.key("control")))
        assert r.status_code == 200, r.text
        return id


def click(p, what, status=200, key=None, **body):
    r = p.c.post(f"/v1/connect/{what}", json=body, headers=H(key or p.key))
    assert r.status_code == status, r.text
    return r.json()


def confirm(p, t, status=200):
    return click(p, "confirm", status, code=t.code, said="c2FpZA", proof=P43)


def someone(env):
    p = person(env)
    run_admin("allow", p.email)
    p.sign_in()
    return p


def connected(env, p=None, **kw):
    p = p or someone(env)
    t = Terminal(env[0], **kw).ask()
    t.id = confirm(p, t)["id"]
    return p, t


def ran(p, run):
    return p.get(f"/v1/runs/{run}").status_code


def test_from_asking_to_sending(env):
    c, _ = env
    p, t = someone(env), Terminal(c)
    assert c.post("/v1/connect", json=t.body).json() == {"expires_in": 300}
    assert t.wait() == {"state": "waiting"}
    t.send("early", code=401)  # the key is nothing before the click
    said = click(p, "look", code=t.code)
    assert said == {
        "machine": "ada-laptop",
        "user": "ada",
        "prefix": t.prefix,
        "sha256": t.sha,
        "proof": P43,
        "asked": said["asked"],
        "known": None,
        "runs": 0,
    }
    assert 0 <= said["asked"] < 60 and t.wait() == {"state": "waiting"}  # looking connects nothing
    id = confirm(p, t)["id"]
    by = {"account": p.email, "project": Home(c, p).id}
    assert t.wait() == {"state": "connected", "said": "c2FpZA", "proof": P43, "by": by} == t.wait()
    (m,) = p.get("/v1/machines").json()["machines"]
    # never used, and can be removed all the same
    assert (m["id"], m["name"], m["user"], m["last_used_at"]) == (id, "ada-laptop", "ada", None)
    t.send("first", heartbeat=True)
    assert ran(p, "first") == 200 and p.get("/v1/machines").json()["machines"][0]["last_used_at"]
    assert c.get("/v1/runs", headers=H(t.key)).status_code == 403  # it reads nothing


def test_nothing_secret_is_kept_or_said(env, caplog):
    p, t = connected(env)
    secret = t.key.split("_", 2)[2]
    kept = json.dumps(
        [
            owner("select * from machines where prefix = %s", t.prefix),
            owner("select * from connect_requests where prefix = %s", t.prefix),
            owner("select * from audit"),
        ],
        default=str,
    )
    assert secret not in kept and secret.encode().hex() not in kept
    r = Terminal(env[0]).ask(422, sha256="zz" + secret)
    assert secret not in r.text and secret not in caplog.text and t.code not in caplog.text


def test_a_code_works_once_and_every_other_answer_is_the_same(env):
    p, other = someone(env), someone(env)
    used, late, off = (Terminal(env[0]).ask() for _ in range(3))
    confirm(p, used)
    owner("update connect_requests set expires_at = now() - interval '1 second' where prefix = %s", late.prefix)
    click(p, "cancel", code=off.code)
    assert off.wait() == {"state": "cancelled"} and late.wait() == {"state": "gone"}
    for q in (p, other):
        for code in (used.code, late.code, off.code, "KQXT-7M2P", "' or 1=1 --"):
            what = ("look", "cancel", "confirm")[len(code) % 3]
            extra = {"said": "c2FpZA", "proof": P43} if what == "confirm" else {}
            assert click(q, what, 404, code=code, **extra) == GONE
    assert used.wait()["state"] == "connected"  # cancelling afterwards changed nothing


def test_it_ends_after_five_minutes(env):
    t = Terminal(env[0]).ask()
    (r,) = owner(
        "select extract(epoch from expires_at - requested_at) as s from connect_requests where prefix = %s", t.prefix
    )
    assert r["s"] == 300
    confirm(someone(env), t)
    (r,) = owner("select extract(epoch from expires_at - now()) as s from connect_requests where prefix = %s", t.prefix)
    assert 290 < r["s"] <= 300
    owner("update connect_requests set expires_at = now() where prefix = %s", t.prefix)
    assert t.wait() == {"state": "gone"}
    t.send("after")  # only the answer is gone, not the key


def test_codes_cannot_be_guessed(env):
    p, q, t = someone(env), someone(env), Terminal(env[0]).ask()
    for i in range(10):
        click(p, "look", 404, code=f"AAAA-AA{i % 8 + 2}B")
    assert "wait" in click(p, "look", 429, code=t.code)["detail"]  # also the right one now
    click(p, "confirm", 429, code=t.code, said="c2FpZA", proof=P43)
    click(q, "look", code=t.code)  # someone else is not held up
    owner("update connect_misses set at = now() - interval '11 minutes'")
    click(p, "look", code=t.code)


def test_many_guesses_at_once_count_too(env):
    p = someone(env)
    with ThreadPoolExecutor(8) as pool:
        codes = list(
            pool.map(
                lambda i: (
                    p.c.post("/v1/connect/look", json={"code": f"BBBB-BB{i % 8 + 2}C"}, headers=H(p.key)).status_code
                ),
                range(24),
            )
        )
    assert codes.count(404) == 10 and codes.count(429) == 14


def test_the_code_alone_gives_nothing_to_a_terminal(env):
    t = Terminal(env[0]).ask()
    wrong = t.key[:-3] + "xyz"
    assert t.wait(wrong) == {"state": "gone"} == t.wait(f"swint_m{'0' * 16}_{'x' * 43}")
    confirm(someone(env), t)
    assert t.wait(wrong) == {"state": "gone"}  # nor the proof once it is there


def test_only_a_person_confirms(env):
    c, keys = env
    p, t = connected(env)
    u = Terminal(c).ask()
    for other in (keys["read"], keys["ingest"], keys["console"], t.key):
        click(p, "look", 403, key=other, code=u.code)
        click(p, "confirm", 403, key=other, code=u.code, said="c2FpZA", proof=P43)
        assert c.get("/v1/machines", headers=H(other)).status_code == 403
        assert c.post(f"/v1/machines/{t.id}/remove", json={}, headers=H(other)).status_code == 403
    r = c.post(
        "/v1/connect/confirm",
        headers=H(p.key),
        json={"code": u.code, "said": "c2FpZA", "proof": P43, "workspace": str(uuid.uuid4())},
    )
    assert r.status_code == 422  # no field says in which workspace it goes
    run_admin("disallow", p.email)
    assert c.post(
        "/v1/connect/confirm", headers=H(p.key), json={"code": u.code, "said": "c2FpZA", "proof": P43}
    ).status_code in (401, 403)
    t.send("x", code=401)  # and their machines end with them


def test_two_people_at_once_and_only_one_gets_it(env):
    t, people = Terminal(env[0]).ask(), [someone(env) for _ in range(4)]
    body = {"code": t.code, "said": "c2FpZA", "proof": P43}
    with ThreadPoolExecutor(4) as pool:
        codes = list(
            pool.map(lambda p: p.c.post("/v1/connect/confirm", json=body, headers=H(p.key)).status_code, people)
        )
    assert sorted(codes) == [200, 404, 404, 404]
    assert [len(p.get("/v1/machines").json()["machines"]) for p in people] == [int(x == 200) for x in codes]


def test_who_confirmed_comes_from_the_session_and_not_from_the_page(env):
    """Somebody who saw the link names the person's own account in `said`, with a right proof. swint can't read that,
    and says whose click it was."""
    victim, mallory, t = someone(env), someone(env), Terminal(env[0]).ask()
    said = json.dumps({"v": 1, "account": victim.email, "project": Home(env[0], victim).id, "pins": []}).encode()
    click(mallory, "confirm", code=t.code, said=base64.urlsafe_b64encode(said).rstrip(b"=").decode(), proof=P43)
    assert t.wait()["by"] == {"account": mallory.email, "project": Home(env[0], mallory).id}
    assert t.wait(t.key[:-3] + "xyz") == {"state": "gone"}  # and nobody else learns who it was


def test_the_header_and_the_body_name_one_project(env):
    """Swint-Project counts here as everywhere. Two different ones are refused instead of one being ignored."""
    c, p = env[0], someone(env)
    one = Home(c, p).id
    two = str(
        owner("insert into projects (org_id, name) values (%s, 'second') returning id", p.at["workspace"])[0]["id"]
    )

    def ask(what, t, header, **body):
        extra = {"said": "c2FpZA", "proof": P43} if what == "confirm" else {}
        return c.post(
            f"/v1/connect/{what}", json={"code": t.code, **extra, **body}, headers={**H(p.key), "Swint-Project": header}
        ).status_code

    t = Terminal(c).ask()
    for what in ("look", "confirm"):
        assert ask(what, t, one, project=two) == 422 and ask(what, t, str(uuid.uuid4())) == 404
    assert t.wait() == {"state": "waiting"}
    assert ask("look", t, two) == 200 and ask("confirm", t, two) == 200 and t.wait()["by"]["project"] == two
    u = Terminal(c).ask()
    assert ask("confirm", u, one, project=one) == 200 and u.wait()["by"]["project"] == one


def test_a_workspace_with_several_projects(env):
    c, keys = env
    p, t = person(env), Terminal(c).ask()
    run_admin("allow", p.email, "--org", keys["home"])
    p.sign_in()
    assert p.at["project"] is None and "which project" in confirm(p, t, 409)["detail"]
    own = [str(r["id"]) for r in owner("select id from projects where org_id = %s order by name", p.at["workspace"])]
    body = {"code": t.code, "said": "c2FpZA", "proof": P43}
    for other in (Home(c, someone(env)).id, str(uuid.uuid4())):  # of another workspace, or of none
        assert click(p, "confirm", 409, **body, project=other)["detail"] == "which project of this workspace?"
    assert t.wait() == {"state": "waiting"}
    click(p, "confirm", **body, project=own[1])
    assert str(owner("select project_id from machines where prefix = %s", t.prefix)[0]["project_id"]) == own[1]


def test_what_is_refused_when_asking(env, monkeypatch):
    c, _ = env
    for field, bad in (
        ("machine", ""),
        ("machine", "x" * 65),
        ("machine", "a\nb"),
        ("machine", "a\u202eb"),
        ("machine", "a\x00"),
        ("user", " "),
        ("code", "KQXT7M2P"),
        ("code", "KQXT-7M20"),
        ("prefix", "0" * 8),
        ("prefix", "s" + "0" * 16),
        ("sha256", "A" * 64),
        ("proof", "p" * 42),
        ("proof", "p" * 42 + "="),
        ("client", "a b"),
        ("extra", 1),
    ):
        Terminal(c).ask(422, **{field: bad})
    Terminal(c).ask(422, runs=["cc-1"])  # without the key that sent them
    Terminal(c, old="swint_00000000_" + "x" * 43).ask(422, runs=["r"] * 1001)
    Terminal(c, old="swint_00000000_" + "x" * 43).ask(422, runs=["a b"])
    Terminal(c, name="Адas «Läptop»").ask()
    t = Terminal(c).ask()
    u = Terminal(c)
    assert u.ask(409, code=t.code).json() == u.ask(409, prefix=t.prefix).json()
    confirm(someone(env), t)
    owner("delete from connect_requests where prefix = %s", t.prefix)
    u.ask(409, prefix=t.prefix)  # also that of a machine


def test_the_limits_of_asking(env, monkeypatch):
    c, _ = env
    monkeypatch.setattr(connect, "asking", net.Limiter(10, 60))
    monkeypatch.setenv("SWINT_PROXY", "10.0.0.0/8")
    monkeypatch.setattr(net, "caller", lambda r, real=net.caller: net._ip(r.headers.get("X-Test-From", "192.0.2.1")))

    def ask(ip):
        return c.post("/v1/connect", json=Terminal(c).body, headers={"X-Test-From": ip}).status_code

    assert [ask("192.0.2.1") for _ in range(11)] == [200] * 10 + [429] and ask("192.0.2.2") == 200
    # one /64 is one address
    assert [ask(f"2001:db8::{i:x}") for i in range(1, 12)][-1] == 429 and ask("2001:db8:0:1::1") == 200
    monkeypatch.setattr(connect, "asking", net.Limiter(1000, 1))
    owner(
        """insert into connect_requests (code, prefix, hash, name, login, client, asked_proof)
            select 'fill' || i, 'mfill' || i, '', 'x', 'x', 'x', 'x' from generate_series(1, 1000) i"""
    )
    try:
        Terminal(c).ask(503)
    finally:
        owner("delete from connect_requests where code like 'fill%%'")
    Terminal(c).ask()


def test_one_address_cannot_take_all_the_room(env, monkeypatch):
    c, _ = env
    monkeypatch.setattr(net, "unnamed", UNNAMED)
    monkeypatch.setattr(net, "caller", lambda r: net._ip(r.headers["X-Test-From"]))

    def ask(ip):
        t = Terminal(c)
        r = c.post("/v1/connect", json=t.body, headers={"X-Test-From": ip})
        assert r.status_code == 200 or r.headers["Retry-After"] == "60"
        return r.status_code, t

    first, *rest = [ask("192.0.2.1") for _ in range(21)]
    assert [x for x, _ in (first, *rest)] == [200] * 20 + [429]
    assert ask("192.0.2.2")[0] == 200  # nobody else is held up
    click(someone(env), "cancel", code=first[1].code)
    assert [ask("192.0.2.1")[0] for _ in range(2)] == [200, 429]  # only those count that still wait
    assert [ask(f"2001:db8:1:{i:x}::1")[0] for i in range(21)] == [200] * 20 + [429]  # one /48 counts as one
    assert ask("2001:db8:2::1")[0] == 200
    assert "192.0.2" not in json.dumps(owner("select * from connect_requests"), default=str)


def test_one_address_waits_only_so_often(env, monkeypatch):
    monkeypatch.setattr(connect, "waiting_there", net.Limiter(5, 5))
    monkeypatch.setattr(net, "caller", lambda r: net._ip(r.headers["X-Test-From"]))

    def wait(ip):
        made_up = f"swint_m{secrets.token_hex(8)}_{'x' * 43}"
        return env[0].post("/v1/connect/wait", json={}, headers={**H(made_up), "X-Test-From": ip}).status_code

    codes = [wait("192.0.2.1") for _ in range(7)]
    assert codes[:5] == [200] * 5 and codes[-1] == 429 and wait("192.0.2.2") == 200


def test_waiting_too_fast(env, monkeypatch):
    monkeypatch.setattr(connect, "waiting", net.Limiter(5, 5))
    t, u = Terminal(env[0]).ask(), Terminal(env[0]).ask()
    codes = [env[0].post("/v1/connect/wait", json={}, headers=H(t.key)).status_code for _ in range(7)]
    assert codes[:5] == [200] * 5 and codes[-1] == 429 and u.wait() == {"state": "waiting"}


class Req:
    def __init__(self, peer, *said):
        self.client, self.headers = (
            type("C", (), {"host": peer}),
            type("H", (), {"getlist": lambda _, k: list(said) if k == "X-Real-IP" else []})(),
        )


def test_whose_address_is_believed(monkeypatch):
    monkeypatch.delenv("SWINT_PROXY", raising=False)
    assert str(net.caller(Req("10.1.1.1", "192.0.2.9"))) == "10.1.1.1"  # nobody's, unless it is set
    monkeypatch.setenv("SWINT_PROXY", "10.0.0.0/8, fd00::/8")
    monkeypatch.setenv("SWINT_IP_HEADER", "X-Real-IP")
    assert (
        str(net.caller(Req("10.1.1.1", "192.0.2.9")))
        == "192.0.2.9"
        == str(net.caller(Req("::ffff:10.1.1.1", "192.0.2.9")))
    )
    assert str(net.caller(Req("192.0.2.5", "192.0.2.9"))) == "192.0.2.5"
    for said in ((), ("no",), ("192.0.2.9", "192.0.2.8"), ("192.0.2.9, 192.0.2.8",)):
        assert str(net.caller(Req("10.1.1.1", *said))) == "10.1.1.1"
    assert net.of_address(None) == "None"


def test_the_api_gets_to_see_whose_address_to_believe():
    """Its process starts with what bootstrap.py leaves of the environment. So everything that its code reads has to be
    on that list."""
    env = {
        "SWINT_PROXY": "10.0.0.0/8",
        "SWINT_IP_HEADER": "X-Real-IP",
        "SWINT_OWNER_DSN": "x",
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(SERVER.parent),
    }
    code = (
        "from swint_server import net\n"
        "class R:\n client = type('C', (), {'host': '10.1.1.1'})\n headers = type('H', (), {'getlist': lambda _, k: ['192.0.2.9'] if k == 'X-Real-IP' else []})()\n"
        "print(net.caller(R()))"
    )
    said = subprocess.run([sys.executable, "-c", code], env=bootstrap.unprivileged(env), capture_output=True, text=True)
    assert said.stdout.strip() == "192.0.2.9", said.stderr
    read = {
        name
        for f in SERVER.glob("*.py")
        if f.name not in ("bootstrap.py", "admin.py")
        for name in re.findall(r"SWINT_[A-Z_]+", f.read_text())
    }
    assert read - set(bootstrap.KEPT) == NOT_FOR_THE_API


def test_a_machine_reaches_only_its_own_runs(env):
    c, _ = env
    p, a = connected(env)
    _, b = connected(env, p)
    a.send("of-a"), b.send("of-b")
    before = p.get("/v1/runs/of-b").json()
    missing = a.send("of-b", code=404, heartbeat=True, agents=[{"id": "main", "name": "mine now"}])
    assert missing == {"detail": "no such run for this machine"} and p.get("/v1/runs/of-b").json() == before
    home = Home(c, p)
    owner("insert into runs (project_id, org_id, id, started_at) values (%s, %s, 'nobodys', now())", home.id, home.org)
    a.send("nobodys", code=404)  # also one without an owner is not taken over
    b.send("of-b", heartbeat=True, allows=["stop"])
    home.stop("of-b")
    seen = {
        t.prefix: c.get("/v1/commands", params={"run": "of-b"}, headers=H(t.key)).json()["commands"] for t in (a, b)
    }
    assert len(seen[b.prefix]) == 1 and seen[a.prefix] == []
    assert (
        c.get("/v1/agent-messages", params={"run": "of-b"}, headers=H(a.key)).json()
        == {"messages": [], "next": 0}
        == c.get("/v1/agent-messages", params={"run": "not-there"}, headers=H(a.key)).json()
    )


def test_a_new_run_in_two_batches_at_once_has_one_owner(env):
    p, a = connected(env)
    _, b = connected(env, p)

    def one(t):
        return t.c.post("/v1/ingest", json=batch("raced", 0), headers=H(t.key)).status_code

    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(one, [a, b] * 8))
    assert sorted([set(codes[::2]), set(codes[1::2])], key=min) == [{200}, {404}]


def test_a_launched_run_is_its_runners(env):
    p, a = connected(env)
    home = Home(env[0], p)
    a.send("mine", heartbeat=True, allows=["stop"])
    command = home.stop("mine")
    home.key("runner")
    owner(
        """insert into runners (project_id, name, org_id, key_id, about)
             select %s, 'lab', %s, id, '{}' from api_keys where org_id = %s and scopes = '{runner}'""",
        home.id,
        home.org,
        home.org,
    )
    owner(
        """insert into launches (project_id, run_id, org_id, command_id, runner, template, template_sha256, name, mode,
             minutes, by, expires_at)
             values (%s, 'launched', %s, %s, 'lab', 't', 'x', 'n', 'dry-run', 1, 'x', now())""",
        home.id,
        home.org,
        command,
    )
    a.send("launched", code=404)  # not even before the runner has said anything of it
    assert ran(p, "launched") == 404
    hand = home.key("ingest")
    env[0].post("/v1/ingest", json=batch("launched", 0), headers=H(hand)).raise_for_status()
    t = Terminal(env[0], old=hand, runs=["launched"]).ask()
    assert click(p, "look", code=t.code)["runs"] == 0


def test_other_workspaces_neither_see_nor_remove_it(env):
    p, t = connected(env)
    q = someone(env)
    assert q.get("/v1/machines").json() == {"machines": []}
    for id in (t.id, str(uuid.uuid4()), "nonsense"):
        r = env[0].post(f"/v1/machines/{id}/remove", json={}, headers=H(q.key))
        assert (r.status_code, r.json()) == (404, {"detail": "no such machine"})
    t.send("still")


def test_removing_and_ending(env):
    c, _ = env
    p, t = connected(env)
    t.send("kept")
    assert c.post(f"/v1/machines/{t.id}/remove", json={}, headers=H(p.key)).status_code == 200
    t.send("kept", code=401)  # at once
    assert p.get("/v1/machines").json() == {"machines": []} and ran(p, "kept") == 200
    assert c.post(f"/v1/machines/{t.id}/remove", json={}, headers=H(p.key)).status_code == 404
    _, u = connected(env, p)
    assert c.post("/v1/machine/end", json={}, headers=H(u.key)).status_code == 200
    u.send("x", code=401)
    assert c.post("/v1/machine/end", json={}, headers=H(env[1]["ingest"])).status_code == 403
    ops = [r["op"] for r in owner("select op from audit where target->>'machine' = any(%s) order by id", [t.id, u.id])]
    assert ops == ["connect-machine", "remove-machine", "connect-machine", "end-machine"]


def test_connecting_again(env):
    """The same machine, with a new key. Also after it was removed, which the page then says."""
    p, t = connected(env)
    t.send("one"), t.send("two")
    u = Terminal(env[0], name="renamed", old=t.key).ask()
    said = click(p, "look", code=u.code)
    assert said["known"]["removed_at"] is None and said["runs"] == 2
    assert confirm(p, u)["id"] == t.id
    t.send("one", code=401), u.send("one")
    env[0].post(f"/v1/machines/{t.id}/remove", json={}, headers=H(p.key)).raise_for_status()
    v = Terminal(env[0], old=u.key).ask()
    said = click(p, "look", code=v.code)
    assert said["known"]["removed_at"] and said["known"]["connected_at"] and said["runs"] == 2
    assert confirm(p, v)["id"] == t.id
    v.send("two"), u.send("two", code=401)
    old = Terminal(env[0], old=t.key).ask()  # two keys ago: not known any more
    assert click(p, "look", code=old.code)["known"] is None


def test_a_terminal_that_died_after_the_click(env):
    """The click replaced the key, and the new one was never written down. The old one opens nothing, and still says
    which machine this is."""
    p, t = connected(env)
    t.send("mine")
    for _ in range(3):  # however often
        lost = Terminal(env[0], old=t.key).ask()
        assert confirm(p, lost)["id"] == t.id
        t.send("mine", code=401)
        assert env[0].get("/v1/commands", params={"run": "mine"}, headers=H(t.key)).status_code == 401
    u = Terminal(env[0], old=t.key).ask()
    said = click(p, "look", code=u.code)
    assert said["known"]["removed_at"] is None and said["runs"] == 1
    assert confirm(p, u)["id"] == t.id
    u.send("mine"), lost.send("mine", code=401)
    Terminal(env[0]).ask(409, prefix=t.prefix)
    wrong = Terminal(env[0], old=t.key[:-3] + "xyz").ask()  # the prefix alone says nothing
    assert click(p, "look", code=wrong.code)["known"] is None


def test_somebody_elses_machine_connects_as_a_new_one(env):
    p, t = connected(env)
    t.send("ps")
    q, u = someone(env), Terminal(env[0], old=t.key).ask()
    said = click(q, "look", code=u.code)
    assert said["known"] is None and said["runs"] == 0  # nor that it was anywhere else
    assert confirm(q, u)["id"] != t.id
    t.send("ps"), u.send("qs")
    assert ran(q, "ps") == 404 and ran(p, "qs") == 404


def test_the_runs_of_a_key_made_by_hand(env):
    c, keys = env
    p = someone(env)
    home = Home(c, p)
    hand, read = home.key("ingest,listen"), home.key("read")
    for run in ("h1", "h2", "h3"):
        c.post("/v1/ingest", json=batch(run, 0), headers=H(hand)).raise_for_status()
    _, other = connected(env, p)
    other.send("others")
    names = ["h1", "h2", "others", "homes-run", "not-there"]
    # may not write to them, is for another project, or is nothing
    for old in (read, keys["ingest"], "swint_00000000_" + "x" * 43):
        t = Terminal(c, old=old, runs=names).ask()
        assert click(p, "look", code=t.code)["runs"] == 0
        click(p, "cancel", code=t.code)
    t = Terminal(c, old=hand, runs=names).ask()
    assert click(p, "look", code=t.code)["runs"] == 2
    _, quick = connected(env, p, old=hand, runs=["h2"])  # takes one of them meanwhile
    confirm(p, t)
    t.send("h1"), quick.send("h2"), other.send("others")
    for run in ("h2", "h3", "others"):
        t.send(run, code=404)
    c.post("/v1/ingest", json=batch("h1", 0), headers=H(hand)).raise_for_status()  # keys made by hand stay as they are


def test_the_app_role_reaches_no_table(env):
    p, t = connected(env)
    (org,) = owner("select org_id from machines where id = %s", t.id)
    for sql in (
        "select * from machines",
        "select * from connect_requests",
        "select * from connect_misses",
        "update machines set hash = ''",
        "select * from swint_connect_person(gen_random_uuid(), null)",
        "select * from swint_connect_runs('x', gen_random_uuid())",
        "select swint_connect_code(gen_random_uuid(), 'x')",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.tenant(org["org_id"]) as c:
            c.execute(sql)


def test_the_shared_example(env):
    """What PROTOCOL.md gives as an example is taken by the API as it stands."""
    v = VECTORS
    assert hashlib.sha256(v["secret"].encode()).hexdigest() == v["sha256"]
    body = {
        "machine": v["terminal"]["machine"],
        "user": v["terminal"]["user"],
        "client": "0.1.0",
        "code": v["code"],
        "prefix": v["prefix"],
        "sha256": v["sha256"],
        "proof": v["terminal"]["proof"],
    }
    # Its code and prefix are fixed, so they were taken if the tests ran before on this database: the earlier machine
    # moves aside
    owner("delete from connect_requests where code = %s or prefix = %s", v["code"], v["prefix"])
    owner(
        """update machines set prefix = 'm' || md5(random()::text), removed_at = coalesce(removed_at, now())
            where prefix = %s""",
        v["prefix"],
    )
    assert env[0].post("/v1/connect", json=body).status_code == 200
    p = someone(env)
    assert click(p, "look", code=v["code"])["proof"] == v["terminal"]["proof"]
    click(p, "confirm", code=v["code"], said=v["page"]["said"], proof=v["page"]["proof"])
    by = {"account": p.email, "project": Home(env[0], p).id}
    said = {"state": "connected", "said": v["page"]["said"], "proof": v["page"]["proof"], "by": by}
    assert env[0].post("/v1/connect/wait", json={}, headers=H(v["key"])).json() == said


def test_the_swarms_a_machine_can_join(env):
    """`swint` offers the swarms of the person's workspace, whatever key the machine has, and never assets or launches."""
    c, _ = env
    p, t = connected(env)
    home = Home(c, p)
    t.send("quiet", swarm=("old-fleet", "Old fleet"))
    t.send("busy", swarm=("new-fleet", "New fleet"))
    owner("update runs set last_event_at = now() - interval '1 day' where id = 'quiet'")
    owner("update runs set last_event_at = now() where id = 'busy'")
    owner(
        """insert into runs (project_id, org_id, id, started_at, swarm, config) values
             (%s, %s, 'village', now(), 'asset-place', '{"kind": "asset"}')""",
        home.id,
        home.org,
    )
    owner("insert into swarms (project_id, id, org_id) values (%s, 'asset-place', %s)", home.id, home.org)
    said = c.get("/v1/swarms/mine", headers=H(t.key))
    assert said.status_code == 200 and [{x: v for x, v in s.items() if x != "code"} for s in said.json()["swarms"]] == [
        {"id": "new-fleet", "name": "New fleet"},
        {"id": "old-fleet", "name": "Old fleet"},
    ]
    assert all(re.fullmatch(r"[2-9a-hjkmnp-z]{4}-[2-9a-hjkmnp-z]{4}", s["code"]) for s in said.json()["swarms"])
    assert c.get("/v1/swarms/mine", headers=H(home.key("ingest"))).json() == said.json()  # a key made by hand too
    _, other = connected(env)  # somebody else's workspace has none of these
    assert c.get("/v1/swarms/mine", headers=H(other.key)).json() == {"swarms": []}


def test_the_operator_ends_a_watch(env):
    c, _ = env
    p, t = connected(env)
    home, one, two = Home(c, p), ulid(1), ulid(2)
    op = H(home.key("operate"))
    assert "over" not in t.send("w", heartbeat=True, allows=["message", "stop"], watch=one)
    end = lambda run="w": c.post(f"/v1/runs/{run}/unwatch", json={"by": "ada"}, headers=op).status_code
    stop = lambda: end() == 200
    assert stop() and p.get("/v1/runs/w").json()["run"]["allows"] == []
    assert t.send("w", heartbeat=True, allows=["message", "stop"], watch=one)["over"] is True
    assert p.get("/v1/runs/w").json()["run"]["allows"] == []  # what it says it allows counts for nothing any more
    assert "over" not in t.send("w", heartbeat=True, allows=["message"], watch=two)  # a new watch goes on
    assert p.get("/v1/runs/w").json()["run"]["allows"] == ["message"]
    assert stop() and t.send("w", watch=two)["over"] is True and stop()  # twice is fine
    t.send("old")  # a watch of an older client has no id
    assert end("old") == 409 and end("none") == 404
    assert c.post("/v1/runs/w/unwatch", json={"by": "ada"}, headers=H(t.key)).status_code == 403
    assert t.send("w", watch="not-a-ulid", code=422)
    (row,) = owner("select count(*) as n from audit where op = 'run:unwatch'")
    assert row["n"] == 2


def test_a_session_that_did_nothing_yet_is_on_the_map(env):
    """Its watch runs, so the operator can write to it, before the session itself has done anything."""
    c, _ = env
    p, t = connected(env)
    home = Home(c, p)
    b = batch("idle", 0)
    b["run"].update(swarm="fleet", swarm_name="Fleet", name="reviewer", config={"harness": "codex"})
    b["agents"] = []
    assert c.post("/v1/ingest", json={**b, "heartbeat": True}, headers=H(t.key)).status_code == 200
    t.send("busy", swarm=("fleet", "Fleet"))
    nodes = c.get("/v1/swarm", params={"id": "fleet"}, headers=H(home.key("read"))).json()["nodes"]
    idle = [n for n in nodes if n["node"] == "idle|main"]
    assert len(idle) == 1 and idle[0]["name"] == "reviewer" and idle[0]["harness"] == "codex" and idle[0]["events"] == 0
    assert [n["node"] for n in nodes if n["node"].startswith("busy|")] == ["busy|main"]  # only its own agents
