"""Starting on a database server that has only a superuser, as on a hosted Postgres. Runs when SWINT_TEST_SUPERUSER_DSN
names a throwaway one."""

import hashlib
import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

SUPER = os.environ.get("SWINT_TEST_SUPERUSER_DSN")
SERVER = Path(__file__).parents[1]
pytestmark = pytest.mark.skipif(not SUPER, reason="SWINT_TEST_SUPERUSER_DSN is not set")


MADE = []  # tags of the databases db_TAG and owners own_TAG that these tests make


def fresh():
    MADE.append(uuid.uuid4().hex[:8])
    return MADE[-1]


@pytest.fixture(scope="module")
def env():
    """A database and an owner of its own, which go again at the end. The roles of the app and the positions worker are
    the server's, for all its databases: what the tests change about them is put back, so that the tests can run
    again."""
    tag = fresh()
    e = {
        "PATH": os.environ["PATH"],
        "SWINT_SUPERUSER_DSN": SUPER,
        "SWINT_APP_PASSWORD": "a" + tag,
        "SWINT_OWNER_DSN": make_conninfo(SUPER, user=f"own_{tag}", password="o" + tag, dbname=f"db_{tag}"),
        "SWINT_APP_DSN": make_conninfo(SUPER, user="swint_app", password="a" + tag, dbname=f"db_{tag}"),
    }
    with psycopg.connect(SUPER, autocommit=True) as c:
        was = {
            r[0]: r[1:]
            for r in c.execute(
                """select rolname, rolcanlogin, rolpassword from pg_authid
                    where rolname in ('swint_app', 'swint_positions')"""
            )
        }
    try:
        assert run(e).returncode == 0
        yield e
    finally:
        with psycopg.connect(SUPER, autocommit=True) as c:
            for t in MADE:
                c.execute(f"drop database if exists db_{t} with (force)")
            for t in MADE:
                c.execute(f"drop role if exists own_{t}")
            for role in ("swint_app", "swint_positions"):
                if role not in was:
                    continue
                login, password = was[role]
                c.execute(
                    sql.SQL("alter role {} {} password {}").format(
                        sql.Identifier(role),
                        sql.SQL("login" if login else "nologin"),
                        sql.Literal(password) if password else sql.SQL("null"),
                    )
                )


def run(env, *cmd, module="swint_server.bootstrap", **kw):
    return subprocess.run(
        [sys.executable, "-m", module, *cmd], env=env, cwd=SERVER, capture_output=True, text=True, timeout=90, **kw
    )


def test_roles(env):
    with psycopg.connect(env["SWINT_OWNER_DSN"]) as c:
        rows = {r[0]: r[1:] for r in c.execute("select rolname, rolsuper, rolbypassrls, rolcreatedb from pg_roles")}
        assert rows[c.info.user] == (False, True, False) and rows["swint_app"] == (False, False, False)
        c.execute("insert into orgs (name) values ('o')")
        c.execute("insert into projects (org_id, name) select id, 'p' from orgs")
    with psycopg.connect(env["SWINT_APP_DSN"]) as c:
        assert c.execute("select count(*) from projects").fetchone() == (0,)  # no org set, so nothing shows
        for q in (
            "select * from api_keys",
            "create table t (i int)",
            "delete from events",
            "alter role swint_app bypassrls",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute(q)


def test_server_process_gets_only_the_app_role(env):
    show = "import os; print(sorted(k for k in os.environ if k not in ('LC_CTYPE', 'PATH')))"
    more = {"SWINT_OWNER_PASSWORD": "x", "DATABASE_URL": "x", "PGPASSWORD": "x", "PORT": "1"}
    r = run({**env, **more}, sys.executable, "-c", show)  # also: running it again is harmless
    assert r.returncode == 0 and r.stdout.strip() == "['PORT', 'SWINT_APP_DSN']"
    assert "remove SWINT_SUPERUSER_DSN" in r.stderr and not any(
        env[k] in r.stderr for k in env if k.startswith("SWINT")
    )


def test_later_starts_do_not_need_the_superuser(env):
    r = run({k: v for k, v in env.items() if k != "SWINT_SUPERUSER_DSN"}, sys.executable, "-c", "print('up')")
    assert r.stdout.strip() == "up" and "SUPERUSER" not in r.stderr


def test_simultaneous_starts(env):
    tag = fresh()
    e = {**env, "SWINT_OWNER_DSN": make_conninfo(env["SWINT_OWNER_DSN"], dbname=f"db_{tag}")}
    ps = [
        subprocess.Popen(
            [sys.executable, "-m", "swint_server.bootstrap"], env=e, cwd=SERVER, stderr=subprocess.PIPE, text=True
        )
        for _ in range(3)
    ]
    assert [(p.communicate(timeout=90)[1][-300:], p.returncode) for p in ps if p.returncode] == []


def test_api_refuses_privileged_roles(env):
    start = "from swint_server import db; db.check_app_role(); print('serving')"
    for dsn, ok in (
        (env["SWINT_APP_DSN"], True),
        (env["SWINT_OWNER_DSN"], False),
        (make_conninfo(SUPER, dbname="postgres"), False),
    ):
        r = subprocess.run(
            [sys.executable, "-c", start],
            env={**env, "SWINT_APP_DSN": dsn},
            cwd=SERVER,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert (r.stdout.strip() == "serving") is ok, r.stderr[-300:]
        assert ok or "row-level security" in r.stderr


def test_a_new_owner_can_take_over(env):
    tag = fresh()
    r = run({**env, "SWINT_OWNER_DSN": make_conninfo(SUPER, user=f"own_{tag}", password="x" + tag, dbname=f"db_{tag}")})
    assert r.returncode == 0, r.stderr[-300:]


def test_owner_must_not_be_the_superuser(env):
    r = run({**env, "SWINT_OWNER_DSN": SUPER})
    assert r.returncode != 0 and "must not be the superuser" in r.stderr


def test_key_made_elsewhere(env, tmp_path):
    script = SERVER.parent / "scripts" / "new-key.py"
    if not script.exists():
        pytest.skip("needs the whole checkout")
    f = tmp_path / "k"
    pub = subprocess.run([sys.executable, str(script), str(f)], capture_output=True, text=True).stdout.strip()
    key = f.read_text().strip()
    assert (
        f.stat().st_mode & 0o777 == 0o600
        and hashlib.sha256(key.split("_", 2)[2].encode()).hexdigest() == pub.split(":")[1]
    )
    args = ("create-key", "o", "panel", "--scopes", "read", "--project", "p", "--public")
    r = run(env, *args, pub, module="swint_server.admin")
    assert r.returncode == 0 and r.stdout == "" and key not in r.stderr, r.stderr
    again = run(env, *args, pub, module="swint_server.admin")
    assert again.returncode != 0 and "already registered" in again.stderr
    assert run(env, *args, key, module="swint_server.admin").returncode != 0  # the key itself is refused
    check = "import sys\nfrom swint_server.auth import parse\nprint(sorted(parse('Bearer ' + sys.stdin.read().strip()).scopes))"
    r = subprocess.run(
        [sys.executable, "-c", check], env=env, cwd=SERVER, input=key, capture_output=True, text=True, timeout=60
    )
    assert r.stdout.strip() == "['read']", r.stderr[-300:]


def test_the_positions_worker_gets_its_password_and_a_project_its_switch(env):
    dsn = make_conninfo(env["SWINT_OWNER_DSN"], user="swint_positions", password="p1")
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(dsn)  # no password given, no login
    more = {k: v for k, v in env.items() if k != "SWINT_SUPERUSER_DSN"} | {"SWINT_POSITIONS_PASSWORD": "p1"}
    r = run(more, sys.executable, "-c", "import os; print('SWINT_POSITIONS_PASSWORD' in os.environ)")
    assert r.returncode == 0 and r.stdout.strip() == "False", r.stderr
    count = lambda: psycopg.connect(dsn).execute("select count(*) from projects").fetchone()[0]
    assert (
        run(more, "create-org", "pos", module="swint_server.admin").returncode == 0
        and run(more, "create-project", "pos", "p", module="swint_server.admin").returncode == 0
    )
    assert count() == 0  # off unless switched on
    assert run(more, "positions", "pos", "p", "on", module="swint_server.admin").returncode == 0 and count() == 1
    assert run(more, "positions", "pos", "p", "off", module="swint_server.admin").returncode == 0 and count() == 0
    assert run(more, "positions", "pos", "none", "on", module="swint_server.admin").returncode != 0
