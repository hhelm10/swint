"""Signing in: whose proof counts, who gets which workspace, and that nobody ever gets another one's."""

import base64
import hashlib
import io
import json
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.hashes import SHA256
from fastapi.testclient import TestClient
from test_api import H, batch, key
from test_commands import Signer

from swint_server import admin, db, google, stream
from swint_server.app import app

CLIENT = "this-console.apps.googleusercontent.com"
OURS, THEIRS = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))


def b64(x):
    return base64.urlsafe_b64encode(x).rstrip(b"=").decode()


def token(sub, email, by=OURS, head=None, **claims):
    now = int(time.time())
    c = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT,
        "sub": sub,
        "email": email,
        "email_verified": True,
        "iat": now,
        "exp": now + 3600,
        "nonce": "n" * 30,
        "jti": secrets.token_hex(8),
        **claims,
    }
    said = (
        b64(json.dumps({"alg": "RS256", "kid": "k1", **(head or {})}).encode())
        + "."
        + b64(json.dumps({k: v for k, v in c.items() if v is not None}).encode())
    )
    return said + "." + b64(by.sign(said.encode(), PKCS1v15(), SHA256()))


def run_admin(*args):
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(out):
        admin.main(list(args))
    return out.getvalue()


class Person:
    def __init__(self, c, console, email=None, sub=None):
        self.c, self.console, self.sub, self.email = (
            c,
            console,
            sub or secrets.token_hex(10),
            email or f"{uuid.uuid4().hex[:10]}@example.com",
        )

    def sign_in(self, code=200, tok=None, nonce="n" * 30, key=None, **claims):
        prefix, secret = "s" + secrets.token_hex(8), secrets.token_urlsafe(32)
        self.token = tok or token(self.sub, self.email, **claims)
        r = self.c.post(
            "/v1/sign-in",
            headers=H(key or self.console),
            json={
                "id_token": self.token,
                "nonce": nonce,
                "prefix": prefix,
                "sha256": hashlib.sha256(secret.encode()).hexdigest(),
            },
        )
        assert r.status_code == code, r.text
        assert self.token not in r.text and secret not in r.text
        if code == 200:
            self.key, self.at = f"swint_{prefix}_{secret}", r.json()
        return r.json()

    def get(self, path, key=None):
        return self.c.get(path, headers=H(key or self.key))


@pytest.fixture(scope="module")
def env():
    home = f"home-{uuid.uuid4().hex[:8]}"
    for x in (("create-org", home), ("create-project", home, "one"), ("create-project", home, "two")):
        run_admin(*x)
    keys = {
        "home": home,
        "console": key(home, "console", "--scopes", "signin"),
        "ingest": key(home, "i", "--scopes", "ingest", "--project", "one"),
        "read": key(home, "r", "--scopes", "read", "--project", "one"),
    }
    with pytest.MonkeyPatch.context() as m, TestClient(app) as c:
        m.setenv("GOOGLE_CLIENT_ID", CLIENT)
        m.setattr(google, "known", google.Keys())
        m.setattr(google, "fetch", lambda: ({"k1": OURS.public_key()}, 3600))
        c.post("/v1/ingest", json=batch("homes-run"), headers=H(keys["ingest"])).raise_for_status()
        yield c, keys


def person(env, **kw):
    return Person(env[0], env[1]["console"], **kw)


def allowed(env, *more, **kw):
    p = person(env, **kw)
    run_admin("allow", p.email, *more)
    return p


def rows(q, *args):
    with db.owner_conn() as c:
        return c.execute(q, args).fetchall()


def test_the_first_sign_in_makes_a_workspace_and_later_ones_find_it(env):
    p = allowed(env)
    p.sign_in()
    first, at = p.key, p.at
    assert at["created"] and at["project"] and p.get("/v1/project").json()["workspace"] == at["workspace"]
    assert p.get("/v1/runs").json()["runs"] == [] and p.get("/v1/runs/homes-run").status_code == 404
    me = p.get("/v1/session").json()
    assert (
        (me["email"], me["workspace"]) == (p.email, at["workspace"])
        and 0 <= me["age"] < 60
        and 11.9 * 3600 < me["left"] <= 12 * 3600
    )
    p.sign_in()
    assert p.at == {**at, "created": False} and p.get("/v1/session", first).status_code == 200  # two devices
    p.email = "new-" + p.email  # the account is the same, only its address has changed
    p.sign_in()
    assert p.at["workspace"] == at["workspace"] and p.get("/v1/session").json()["email"] == p.email


def test_two_people_cannot_reach_each_other(env):
    c = env[0]
    a, b = allowed(env), allowed(env)
    a.sign_in(), b.sign_in()
    assert a.at["workspace"] != b.at["workspace"] and a.at["project"] != b.at["project"]
    org = rows("select name from orgs where id = %s", a.at["workspace"])[0]["name"]
    c.post(
        "/v1/ingest", json=batch("as-run"), headers=H(key(org, "i", "--scopes", "ingest", "--project", "main"))
    ).raise_for_status()
    assert [r["id"] for r in a.get("/v1/runs").json()["runs"]] == ["as-run"] and b.get("/v1/runs").json()["runs"] == []
    assert (
        b.get("/v1/runs/as-run").status_code == 404 and b.get(f"/v1/runs?project={a.at['project']}").status_code == 403
    )
    assert c.post("/v1/runs/as-run/swarm", json={"swarm": "x", "by": "b"}, headers=H(b.key)).status_code == 404


def test_a_session_names_one_project_of_its_workspace(env):
    """A workspace with several projects: a request says which one it is about, and no other workspace's can be
    named."""
    c, org = env[0], f"two-{uuid.uuid4().hex[:8]}"
    # the older one comes last by name
    for x in (("create-org", org), ("create-project", org, "zeta"), ("create-project", org, "alpha")):
        run_admin(*x)
    p, b = allowed(env, "--org", org), allowed(env)
    p.sign_in(), b.sign_in()
    for name in ("zeta", "alpha"):
        c.post(
            "/v1/ingest", json=batch(f"in-{name}"), headers=H(key(org, "i", "--scopes", "ingest", "--project", name))
        ).raise_for_status()
    theirs = p.get("/v1/session").json()["projects"]
    assert [x["name"] for x in theirs] == ["zeta", "alpha"] and p.at["project"] is None
    assert [x["id"] for x in b.get("/v1/session").json()["projects"]] == [b.at["project"]]
    zeta, alpha = (x["id"] for x in theirs)

    def at(project, path, who=p.key, body=None):
        h = {**H(who), **({} if project is None else {"Swint-Project": project})}
        return c.get(path, headers=h) if body is None else c.post(path, headers=h, json=body)

    for pid, name, other in ((zeta, "zeta", "alpha"), (alpha, "alpha", "zeta")):
        assert at(pid, "/v1/project").json()["id"] == pid
        assert [r["id"] for r in at(pid, "/v1/runs").json()["runs"]] == [f"in-{name}"] and at(
            pid, f"/v1/runs/in-{other}"
        ).status_code == 404
        assert at(pid, f"/v1/runs/in-{other}/swarm", body={"swarm": "x", "by": "p"}).status_code == 404
        assert at(pid, f"/v1/runs/in-{name}/swarm", body={"swarm": "x", "by": "p"}).status_code == 200
        assert (
            at(pid, "/v1/runners").status_code == 200
            and at(pid, f"/v1/runs?project={zeta if pid == alpha else alpha}").status_code == 403
        )
    s = Signer()
    run_admin("add-control-key", org, "alpha", "console", s.text)
    # a command counts in its own project
    said = [at(pid, "/v1/commands", body=s(alpha, run="*")).status_code for pid in (alpha, zeta, None)]
    assert said[0] == 200 and said[1] in (403, 409, 422) and said[2] == 400, said
    for bad in (b.at["project"], str(uuid.uuid4()), "alpha", "", "x" * 99, f"{alpha} "[:-1] + "'"):
        assert at(bad, "/v1/runs").status_code == 404, bad
    assert at("x" * 101, "/v1/runs").status_code == 422
    assert at(alpha, "/v1/runs", who=b.key).status_code == 404
    # no other key is moved by it
    for k in (env[1]["read"], env[1]["ingest"], env[1]["console"], key(org, "r", "--scopes", "read")):
        r = at(alpha, "/v1/runs", who=k)
        assert r.status_code == 400 and "session" in r.json()["detail"]
    run_admin("disallow", p.email)
    assert at(alpha, "/v1/runs").status_code == 401


def test_at_the_same_moment(env):
    p = allowed(env)
    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(lambda _: Person(p.c, p.console, p.email, p.sub).sign_in(), range(8)))
    assert len({g["workspace"] for g in got}) == 1 and sum(g["created"] for g in got) == 1
    assert len(rows("select 1 from orgs where name like 'workspace-%%' and id = %s", got[0]["workspace"])) == 1
    assert [
        len(rows(f"select 1 from {t} where {x} = (select id from people where google_sub = %s)", p.sub))
        for t, x in (("people", "id"), ("members", "person_id"))
    ] == [1, 1]


def test_the_existing_org_is_for_one_person_only(env):
    """Only who was allowed into it gets it, whoever comes first."""
    home = env[1]["home"]
    other, op = allowed(env), allowed(env, "--org", home)
    there = env[0].get("/v1/project", headers=H(env[1]["read"])).json()["workspace"]
    other.sign_in()
    stranger = person(env, email=op.email.replace("@", "@x."))
    stranger.sign_in(403)
    assert other.at["created"] and other.at["workspace"] != there and other.get("/v1/runs/homes-run").status_code == 404
    op.sign_in()
    assert op.at == {"workspace": there, "project": None, "created": False}  # two projects: the key has to say which
    assert (
        op.get("/v1/runs/homes-run?project=one").status_code == 200 and op.get("/v1/runs/homes-run").status_code == 400
    )
    again = person(env)
    for org in (home, rows("select name from orgs where id = %s", other.at["workspace"])[0]["name"]):
        with pytest.raises(SystemExit, match="somebody's workspace already"):
            run_admin("allow", again.email, "--org", org)
    again.sign_in(403)
    fake = person(env, email=op.email)  # the address, with another account
    assert "another account" in fake.sign_in(403)["detail"]


def test_one_person_is_never_in_two_workspaces(env):
    p = allowed(env)
    p.sign_in()
    org = f"second-{uuid.uuid4().hex[:8]}"
    run_admin("create-org", org), run_admin("disallow", p.email), run_admin("allow", p.email, "--org", org)
    assert "another workspace" in p.sign_in(403)["detail"]
    for q, args in (
        (
            """insert into members (org_id, person_id) select (select id from orgs where name = %s), id from people
                where google_sub = %s""",
            (org, p.sub),
        ),
        (
            "insert into members (org_id, person_id) select %s, id from people where google_sub <> %s limit 1",
            (p.at["workspace"], p.sub),
        ),
    ):
        with pytest.raises(psycopg.errors.UniqueViolation):
            with db.owner_conn() as c:
                c.execute(q, args)


def test_taken_off_the_list(env):
    c = env[0]
    p, other = allowed(env), allowed(env)
    p.sign_in(), other.sign_in()
    first, was = p.key, p.at["workspace"]
    p.sign_in()
    assert "ended 2 sessions" in run_admin("disallow", p.email.upper())
    for k in (first, p.key):
        assert [p.get(x, k).status_code for x in ("/v1/runs", "/v1/session", "/v1/project")] == [401] * 3
        assert c.post("/v1/session/end", headers=H(k)).status_code == 401
    assert "not on the list" in p.sign_in(403)["detail"] and other.get("/v1/runs").status_code == 200
    run_admin("allow", p.email)  # their things are still there, and the old sessions stay ended
    p.sign_in()
    assert p.at["workspace"] == was and not p.at["created"] and p.get("/v1/runs", first).status_code == 401
    run_admin("disallow", p.email), run_admin("allow", p.email)
    heir = person(env, email=p.email)  # the address was given to somebody else meanwhile
    heir.sign_in()
    assert heir.at["created"] and heir.at["workspace"] != was
    assert "another account" in p.sign_in(403)["detail"]


def test_signing_out_ends_the_key(env):
    c = env[0]
    p = allowed(env)
    p.sign_in()
    old = p.key
    p.sign_in()
    assert (
        c.post("/v1/session/end", headers=H(old)).status_code == 200
        and p.get("/v1/runs", old).status_code == 401
        and p.get("/v1/runs").status_code == 200
    )
    with db.owner_conn() as x:
        x.execute("update web_sessions set expires_at = now() where prefix = %s", (p.key.split("_")[1],))
    assert p.get("/v1/runs").status_code == 401
    p.sign_in()
    run_admin("end-sessions", p.email)
    assert p.get("/v1/runs").status_code == 401
    p.sign_in(), run_admin("end-sessions", "--all")
    assert p.get("/v1/runs").status_code == 401


def test_a_stream_ends_with_the_session(env, monkeypatch):
    monkeypatch.setattr(stream, "BEAT", 0.2)
    p = allowed(env)
    p.sign_in()
    org = rows("select name from orgs where id = %s", p.at["workspace"])[0]["name"]
    p.c.post(
        "/v1/ingest", json=batch("live"), headers=H(key(org, "i", "--scopes", "ingest", "--project", "main"))
    ).raise_for_status()
    with ThreadPoolExecutor(1) as pool:
        t = time.monotonic()
        r = pool.submit(p.get, "/v1/runs/live/stream")
        time.sleep(0.6)
        assert not r.done()
        run_admin("disallow", p.email)
        assert r.result(10).status_code == 200 and time.monotonic() - t < 8


def test_only_google_s_word_for_this_console_counts(env):
    p = allowed(env)
    now = int(time.time())
    for why, tok in {
        "unknown key": token(p.sub, p.email, head={"kid": "k2"}),
        "not signed by Google": token(p.sub, p.email, by=THEIRS),
        "not signed as Google does": token(p.sub, p.email, head={"alg": "none"}),
        "another issuer": token(p.sub, p.email, iss="https://evil.test"),
        "another client": token(p.sub, p.email, aud="other"),
        "another sign-in": token(p.sub, p.email, nonce="m" * 30),
        "expired": token(p.sub, p.email, exp=now - 1),
        "verified": token(p.sub, p.email, email_verified="true"),
        "no account": token(7, p.email),
        "not a token for": token(p.sub, p.email, exp=None),
        "not a token": "x" * 40,
    }.items():
        assert why in p.sign_in(403, tok=tok)["detail"], why
    (
        p.sign_in(403, tok=token(p.sub, p.email, email_verified=None)),
        p.sign_in(403, tok=token(p.sub, p.email, iat=now + 900, exp=now + 4500)),
        p.sign_in(403, tok=token(p.sub, p.email, head={"alg": "HS256"})),
    )
    good = token(p.sub, p.email)
    head, body, sig = good.split(".")
    other = b64(json.dumps({**json.loads(google.from_base64url(body)), "email": "x@example.com"}).encode())
    p.sign_in(403, tok=f"{head}.{other}.{sig}")
    assert rows("select 1 from people where google_sub = %s", p.sub) == []
    p.sign_in(tok=good)
    assert "used before" in p.sign_in(403, tok=good)["detail"]  # with a key of somebody else's, say
    assert "used before" in Person(p.c, p.console).sign_in(403, tok=good)["detail"]


def test_without_google_s_keys_nobody_new_gets_in(env, monkeypatch):
    p = allowed(env)
    p.sign_in()

    def gone():
        raise OSError

    monkeypatch.setattr(google, "known", google.Keys())
    monkeypatch.setattr(google, "fetch", gone)
    p.sign_in(503)
    assert p.get("/v1/runs").status_code == 200
    monkeypatch.setattr(google, "known", google.Keys())
    monkeypatch.setattr(google, "fetch", lambda: ({"k1": OURS.public_key()}, 3600))
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")  # not set up: no token is for this console, not even one for nobody
    p.sign_in(403, aud="")


def test_google_s_keys_are_kept_and_looked_for_again(monkeypatch):
    asked, now = [], [1000.0]
    monkeypatch.setattr(google.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(google, "fetch", lambda: (asked.append(1), ({f"k{len(asked)}": len(asked)}, 600))[1])
    k = google.Keys()
    assert [k.get("k1"), k.get("k1"), k.get("new")] == [1, 1, None] and len(asked) == 1
    now[0] += google.AGAIN  # Google changed its keys early
    assert k.get("k2") == 2 and k.get("k1") is None and len(asked) == 2
    now[0] += 601
    assert k.get("k3") == 3


def test_what_the_console_s_own_key_can_do(env):
    c, k = env
    p = allowed(env)
    p.sign_in()
    for r in app.routes:
        for m in r.methods:
            path = r.path.replace("{run_id}", "homes-run")
            if path not in ("/healthz", "/v1/sign-in", "/v1/sign-in/control-key"):
                got = c.request(m, path, headers=H(k["console"]), **({"json": {}} if m == "POST" else {}))
                assert got.status_code in (403, 422), (m, path, got.status_code)
                assert got.status_code == 403 or m == "POST", (m, path)
    for other in (k["read"], k["ingest"], p.key):
        p2 = allowed(env)
        p2.sign_in(403, key=other)
    for scope in ("session", "admin"):  # no key can be made that passes for a session; `admin` gave nothing and is gone
        with pytest.raises(SystemExit):
            key(k["home"], "x", "--scopes", scope)
    with psycopg.connect(__import__("os").environ["SWINT_APP_DSN"]) as x:
        for t in ("people", "may_sign_in", "members", "web_sessions", "used_sign_ins", "people_log"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                x.execute(f"select * from {t}")
            x.rollback()


def test_the_first_control_key_of_a_workspace(env):
    c, k = env
    p, s, other = allowed(env), Signer(), Signer()
    p.sign_in()

    def put(signer, session=None, by=None):
        return c.post(
            "/v1/sign-in/control-key",
            headers=H(by or k["console"]),
            json={"session": session or p.key, "public": signer.text},
        )

    assert (
        put(s, by=p.key).status_code == 403
        and put(s, session=k["read"]).status_code == 403
        and put(s, session=p.key[:-1] + "!").status_code == 401
    )
    assert put(s).json() == {"id": s.id} and put(s).status_code == 200 and put(other).status_code == 409
    assert [r["id"] for r in rows("select id from control_keys where project_id = %s", p.at["project"])] == [s.id]


def test_what_is_written_down(env):
    p = allowed(env)
    p.sign_in()
    used = p.token
    person(env, email="who@example.com").sign_in(403)
    p.c.post("/v1/session/end", headers=H(p.key))
    run_admin("end-sessions", p.email), run_admin("disallow", p.email)
    mine = [r["op"] for r in rows("select op from people_log where email = %s order by id", p.email)]
    assert mine == ["allowed", "workspace created", "signed in", "signed out", "all sessions ended", "disallowed"]
    assert rows("select why from people_log where email = 'who@example.com'")[-1]["why"] == "not on the list"
    said, secret = (
        run_admin("people", "--log")
        + json.dumps(rows("select * from people_log"), default=str)
        + json.dumps(rows("select * from audit"), default=str),
        p.key.split("_", 2)[2],
    )
    for x in (
        used,
        used.split(".")[2],
        secret,
        p.key.split("_")[1],
        hashlib.sha256(used.encode()).hexdigest(),
        hashlib.sha256(secret.encode()).hexdigest(),
    ):
        assert x not in said
    assert p.email not in run_admin("people") and "not a" in str(
        pytest.raises(SystemExit, run_admin, "allow", "nobody").value
    )
