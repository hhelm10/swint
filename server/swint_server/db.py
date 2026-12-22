"""Database access. Two connections strings:
SWINT_OWNER_DSN  - schema owner; used only for migrations and the admin CLI. The API runs without it in a container.
SWINT_APP_DSN    - swint_app, subject to row-level security; used by the API for everything else."""

import math
import os
import re
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

MIGRATIONS = Path(__file__).parent / "migrations"
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def clean(v):
    """Make any JSON value storable in Postgres: NUL and unpaired surrogates become U+FFFD, in keys too, and
    numbers too large for a float (1e999 parses as infinity) become null."""
    if isinstance(v, str):
        return UNSTORABLE.sub("\ufffd", v)
    if isinstance(v, dict):
        return {clean(k): clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [clean(x) for x in v]
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def owner_conn():
    return psycopg.connect(os.environ["SWINT_OWNER_DSN"], row_factory=dict_row)


def migrate():
    """Apply pending migrations in order, then make sure swint_app, and the positions worker if it has a password, can
    log in."""
    with owner_conn() as c:
        c.execute("select pg_advisory_xact_lock(7236402)")  # one migration at a time, however many servers start
        c.execute("create table if not exists schema_migrations (name text primary key, at timestamptz default now())")
        done = {r["name"] for r in c.execute("select name from schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            with c.transaction():
                c.execute(f.read_text())
                c.execute("insert into schema_migrations (name) values (%s)", (f.name,))
        # the second only where the positions worker runs
        for role, name in (("swint_app", "SWINT_APP_PASSWORD"), ("swint_positions", "SWINT_POSITIONS_PASSWORD")):
            if pw := os.environ.get(name):
                c.execute(sql.SQL("alter role {} login password {}").format(sql.Identifier(role), sql.Literal(pw)))
        c.commit()


def check_app_role():
    """Refuse to serve as a role that row-level security does not apply to."""
    with pool().connection() as c:
        r = c.execute("""select rolsuper or rolbypassrls or exists (select 1 from pg_tables
                           where schemaname = 'public' and pg_has_role(current_user, tableowner, 'member')) as bad
                         from pg_roles where rolname = current_user""").fetchone()
    if r["bad"]:
        raise RuntimeError("SWINT_APP_DSN must be swint_app: this role is not bound by row-level security")


_pool = None


def pool():
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            os.environ["SWINT_APP_DSN"], min_size=1, max_size=10, kwargs={"row_factory": dict_row}, open=True
        )
    return _pool


@contextmanager
def tenant(org_id):
    """A transaction scoped to one org: row-level security sees only that org's rows."""
    with pool().connection() as c:
        with c.transaction():
            c.execute("select set_config('app.org_id', %s, true)", (str(org_id),))
            yield c


@contextmanager
def anon():
    """A transaction with no org set: only security-definer functions return anything."""
    with pool().connection() as c:
        with c.transaction():
            yield c
