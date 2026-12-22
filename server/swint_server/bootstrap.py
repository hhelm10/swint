"""Prepare the database, then hand over to the API. The container runs this first, on every start:

  python -m swint_server.bootstrap COMMAND...

1. With SWINT_SUPERUSER_DSN set: create (or update) the owner role and the database named in SWINT_OWNER_DSN.
   Needed once, for a new database server. Remove the variable afterwards.
2. Apply pending migrations as the owner.
3. Replace itself with COMMAND, whose environment has SWINT_APP_DSN and no other database credentials, so the API only
   ever holds swint_app, which row-level security applies to."""

import os
import sys
import time

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from . import db

LOCK = 7_236_401  # any constant: two containers must not bootstrap at once


KEPT = (
    "SWINT_APP_DSN",
    # these reach the key service, which checks for itself what it is asked
    "SWINT_KEYS_URL",
    "SWINT_KEYS_TOKEN",
    # whose word counts for a caller's address, see net.py
    "SWINT_PROXY",
    "SWINT_IP_HEADER",
)


def unprivileged(env):
    return {
        k: v
        for k, v in env.items()
        if k in KEPT or not (k.startswith(("SWINT_", "PG", "POSTGRES")) or k.endswith("DATABASE_URL"))
    }


def create_owner(superuser_dsn, owner_dsn):
    o = conninfo_to_dict(owner_dsn)
    user, name, password = o.get("user"), o.get("dbname"), o.get("password")
    if not (user and name and password):
        sys.exit("SWINT_OWNER_DSN needs a user, a password and a database name")
    with psycopg.connect(superuser_dsn, autocommit=True) as c:
        if user == c.info.user:
            sys.exit("SWINT_OWNER_DSN must not be the superuser")
        c.execute("select pg_advisory_lock(%s)", (LOCK,))
        # the owner creates swint_app, and bypasses row-level security for key lookup and the admin CLI
        verb = "alter" if c.execute("select 1 from pg_roles where rolname = %s", (user,)).fetchone() else "create"
        c.execute(
            sql.SQL(verb + " role {} login createrole bypassrls nosuperuser password {}").format(
                sql.Identifier(user), sql.Literal(password)
            )
        )
        for role in c.execute(
            "select rolname from pg_roles where rolname in ('swint_app', 'swint_positions')"
        ).fetchall():
            # left by an earlier owner role: since Postgres 16 only its creator could otherwise set its password
            c.execute(sql.SQL("grant {} to {} with admin option").format(sql.Identifier(role[0]), sql.Identifier(user)))
        if not c.execute("select 1 from pg_database where datname = %s", (name,)).fetchone():
            c.execute(sql.SQL("create database {} owner {}").format(sql.Identifier(name), sql.Identifier(user)))


def wait(dsn, seconds=60):
    """The database's address may not resolve for a moment after a container starts."""
    end = time.monotonic() + seconds
    while True:
        try:
            return psycopg.connect(dsn, connect_timeout=5).close()
        except psycopg.OperationalError as e:
            if time.monotonic() > end or "authentication failed" in str(e) or "does not exist" in str(e):
                raise
            time.sleep(1)


def main(argv=None):
    cmd = sys.argv[1:] if argv is None else argv
    env = os.environ
    if env.get("SWINT_SUPERUSER_DSN"):
        wait(env["SWINT_SUPERUSER_DSN"])
        create_owner(env["SWINT_SUPERUSER_DSN"], env["SWINT_OWNER_DSN"])
        print("owner role and database are ready; now remove SWINT_SUPERUSER_DSN", file=sys.stderr, flush=True)
    wait(env["SWINT_OWNER_DSN"])
    db.migrate()
    print("database is up to date", file=sys.stderr, flush=True)
    if cmd:
        os.execvpe(cmd[0], cmd, unprivileged(env))


if __name__ == "__main__":
    main()
