"""Admin CLI, run on the server with the owner DSN:
  python -m swint_server.admin create-org NAME
  python -m swint_server.admin create-project ORG NAME [--capture metadata|redacted|full]
  python -m swint_server.admin positions ORG PROJECT on|off          may the positions worker read this project's texts and add positions?
  python -m swint_server.admin create-key ORG NAME --scopes ingest,read [--project PROJECT]
  python -m swint_server.admin create-key ORG NAME --scopes read --project PROJECT --public PREFIX:SHA256
  python -m swint_server.admin list-keys ORG
  python -m swint_server.admin revoke-key PREFIX
  python -m swint_server.admin add-control-key ORG PROJECT NAME swint-control-v2-public:KEYS
  python -m swint_server.admin revoke-control-key ORG PROJECT ID
  python -m swint_server.admin allow EMAIL [--org NAME]    may sign in, into a workspace of their own or an org that exists
  python -m swint_server.admin disallow EMAIL              may not any more, from the next request on. Their data stays
  python -m swint_server.admin end-sessions EMAIL|--all    everyone concerned has to sign in again
  python -m swint_server.admin people [--log]              who may sign in, or what happened
  python -m swint_server.admin keep ORG [--swarm ID] [--days N|never|default]   how long things are kept after the last sign of life
  python -m swint_server.admin inactive                    what would be deleted now. It deletes nothing
  python -m swint_server.admin deletion on|off|show        switches it on for good: what is deleted can't be brought back
create-key prints the key once, on stdout and nothing else, so it can be redirected straight into a file.
With --public it registers a key made elsewhere (scripts/new-key.py), so the key itself never comes here."""

import argparse
import re
import sys

from psycopg.types.json import Jsonb

from . import db, deletion
from .auth import SCOPES, new_key
from .commands import parse_key


def org_id(c, name):
    row = c.execute("select id from orgs where name = %s", (name,)).fetchone()
    if not row:
        sys.exit(f"no org named {name}")
    return row["id"]


def project_id(c, org, name):
    row = c.execute("select id from projects where org_id = %s and name = %s", (org, name)).fetchone()
    if not row:
        sys.exit(f"no project named {name}")
    return row["id"]


def audit(c, org, op, target):
    c.execute(
        "insert into audit (org_id, actor, op, target) values (%s, 'admin-cli', %s, %s)", (org, op, Jsonb(target))
    )


def people(c, a):
    """The sign-in list. Takes the same lock as a sign-in, so the two never cross."""
    c.execute("select pg_advisory_xact_lock(7236404)")
    email = (getattr(a, "email", None) or "").strip().lower()

    def noted(op, person=None, org=None, why=None):
        c.execute(
            "insert into people_log (op, email, person_id, org_id, why) values (%s, %s, %s, %s, %s)",
            (op, email or None, person, org, why),
        )

    def ended(where, *args):
        live = "ended_at is null and expires_at > now()"
        return c.execute(f"update web_sessions set ended_at = now() where {live} {where}", args).rowcount

    if a.cmd == "allow":
        if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
            sys.exit("that is not an email address")
        o = org_id(c, a.org) if a.org else None
        taken = "select 1 from members where org_id = %s union all select 1 from may_sign_in where org_id = %s"
        if o and c.execute(taken, (o, o)).fetchone():
            sys.exit(f"{a.org} is somebody's workspace already")
        if not c.execute(
            "insert into may_sign_in (email, org_id) values (%s, %s) on conflict do nothing", (email, o)
        ).rowcount:
            sys.exit("that address is on the list already")
        noted("allowed", org=o)
        print("may sign in now, into " + (f"the org {a.org}" if o else "a workspace of their own"), file=sys.stderr)
    elif a.cmd == "disallow":
        r = c.execute("delete from may_sign_in where email = %s returning person_id", (email,)).fetchone()
        if not r:
            sys.exit("that address is not on the list")
        n = ended("and person_id = %s", r["person_id"])
        noted("disallowed", r["person_id"])
        print(f"may not sign in any more; ended {n} sessions", file=sys.stderr)
    elif a.cmd == "end-sessions":
        if a.all:
            n = ended("")
        else:
            r = c.execute("select person_id from may_sign_in where email = %s", (email,)).fetchone()
            if not r:
                sys.exit("that address is not on the list")
            n = ended("and person_id = %s", r["person_id"])
        noted("all sessions ended", why=f"{n} sessions, {'of everyone' if a.all else 'of one person'}")
        print(f"ended {n} sessions", file=sys.stderr)
    elif a.log:
        for r in c.execute("""select l.*, o.name as org from people_log l left join orgs o on o.id = l.org_id
                              order by l.id desc limit 200"""):
            at = r["at"].strftime("%Y-%m-%d %H:%M:%S")
            print(at, r["op"], r["email"] or "-", r["org"] or "-", r["why"] or "", sep="  ")
    else:
        for r in c.execute("""select m.email, p.signed_in_at, coalesce(o.name, w.name) as org
                              from may_sign_in m
                              left join people p on p.id = m.person_id
                              left join members x on x.person_id = p.id
                              left join orgs o on o.id = x.org_id
                              left join orgs w on w.id = m.org_id
                              order by m.added_at"""):
            last = r["signed_in_at"]
            print(
                r["email"],
                r["org"] or "no workspace yet",
                last.strftime("last sign-in %Y-%m-%d %H:%M") if last else "has not signed in",
                sep="  ",
            )


def main(argv=None):
    p = argparse.ArgumentParser(prog="swint-admin")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("create-org")
    s.add_argument("name")
    s = sub.add_parser("create-project")
    s.add_argument("org")
    s.add_argument("name")
    s.add_argument("--capture", default="redacted", choices=["metadata", "redacted", "full"])
    s = sub.add_parser("positions")
    s.add_argument("org")
    s.add_argument("project")
    s.add_argument("to", choices=["on", "off"])
    s = sub.add_parser("create-key")
    s.add_argument("org")
    s.add_argument("name")
    s.add_argument("--scopes", required=True)
    s.add_argument("--project")
    s.add_argument("--public")
    s = sub.add_parser("list-keys")
    s.add_argument("org")
    s = sub.add_parser("revoke-key")
    s.add_argument("prefix")
    s = sub.add_parser("add-control-key")
    s.add_argument("org")
    s.add_argument("project")
    s.add_argument("name")
    s.add_argument("public")
    s = sub.add_parser("revoke-control-key")
    s.add_argument("org")
    s.add_argument("project")
    s.add_argument("id")
    s = sub.add_parser("allow")
    s.add_argument("email")
    s.add_argument("--org")
    s = sub.add_parser("disallow")
    s.add_argument("email")
    s = sub.add_parser("end-sessions").add_mutually_exclusive_group(required=True)
    s.add_argument("email", nargs="?")
    s.add_argument("--all", action="store_true")
    s = sub.add_parser("people")
    s.add_argument("--log", action="store_true")
    deletion.arguments(sub)
    a = p.parse_args(argv)
    db.migrate()
    with db.owner_conn() as c:
        if a.cmd == "create-org":
            row = c.execute(
                """insert into orgs (name) values (%s)
                   on conflict (name) do update set name = excluded.name returning id""",
                (a.name,),
            ).fetchone()
            print(row["id"], file=sys.stderr)
        elif a.cmd == "create-project":
            o = org_id(c, a.org)
            row = c.execute(
                """insert into projects (org_id, name, capture) values (%s, %s, %s)
                               on conflict (org_id, name) do update set capture = excluded.capture returning id""",
                (o, a.name, a.capture),
            ).fetchone()
            audit(c, o, "create-project", {"project": a.name})
            print(row["id"], file=sys.stderr)
        elif a.cmd == "positions":
            o = org_id(c, a.org)
            c.execute("update projects set positions = %s where id = %s", (a.to == "on", project_id(c, o, a.project)))
            audit(c, o, "positions", {"project": a.project, "to": a.to})
            print(f"the positions worker is {a.to} for project {a.project}", file=sys.stderr)
        elif a.cmd == "create-key":
            o = org_id(c, a.org)
            scopes = sorted(set(a.scopes.split(",")))
            if not set(scopes) <= SCOPES:
                sys.exit(f"scopes must be among {sorted(SCOPES)}")
            pid = project_id(c, o, a.project) if a.project else None
            if a.public:
                m = re.fullmatch(r"([0-9a-f]{8}):([0-9a-f]{64})", a.public)
                if not m:
                    sys.exit("--public is PREFIX:SHA256, as printed by scripts/new-key.py")
                key, prefix, h = None, m[1], bytes.fromhex(m[2])
                old = c.execute("select hash, name from api_keys where prefix = %s", (prefix,)).fetchone()
                if old:
                    sys.exit(
                        "that key is already registered"
                        if bytes(old["hash"]) == h
                        else "that prefix is taken; make another key"
                    )
            else:
                key, prefix, h = new_key()
            c.execute(
                "insert into api_keys (org_id, project_id, name, prefix, hash, scopes) values (%s, %s, %s, %s, %s, %s)",
                (o, pid, a.name, prefix, h, scopes),
            )
            audit(c, o, "create-key", {"prefix": prefix, "name": a.name, "scopes": scopes, "project": a.project})
            print(f"created key {a.name} (prefix {prefix}, scopes {','.join(scopes)})", file=sys.stderr)
            if key:
                print(key)
        elif a.cmd == "list-keys":
            o = org_id(c, a.org)
            for r in c.execute(
                """select k.prefix, k.name, k.scopes, p.name as project, k.created_at, k.revoked_at
                                  from api_keys k left join projects p on p.id = k.project_id where k.org_id = %s
                                      order by k.created_at""",
                (o,),
            ):
                print(
                    r["prefix"],
                    r["name"],
                    ",".join(r["scopes"]),
                    r["project"] or "*",
                    r["created_at"].date(),
                    "revoked" if r["revoked_at"] else "active",
                )
        elif a.cmd == "revoke-key":
            row = c.execute(
                "update api_keys set revoked_at = now() where prefix = %s and revoked_at is null returning org_id",
                (a.prefix,),
            ).fetchone()
            if not row:
                sys.exit("no active key with that prefix")
            audit(c, row["org_id"], "revoke-key", {"prefix": a.prefix})
            print("revoked", file=sys.stderr)
        elif a.cmd == "add-control-key":
            o = org_id(c, a.org)
            pid = project_id(c, o, a.project)
            try:
                kid, raw = parse_key(a.public)
            except ValueError as e:
                sys.exit(str(e))
            if not c.execute(
                """insert into control_keys (project_id, id, org_id, name, public) values (%s, %s, %s, %s, %s)
                                on conflict do nothing returning id""",
                (pid, kid, o, a.name, raw),
            ).fetchone():
                sys.exit("that control key was already added")
            audit(c, o, "add-control-key", {"project": a.project, "id": kid, "name": a.name})
            print(f"added control key {a.name} (id {kid}) to project {pid}", file=sys.stderr)
        elif a.cmd in ("allow", "disallow", "end-sessions", "people"):
            people(c, a)
        elif a.cmd in deletion.COMMANDS:
            deletion.run(c, a)
        elif a.cmd == "revoke-control-key":
            o = org_id(c, a.org)
            if not c.execute(
                """update control_keys set revoked_at = now() where project_id = %s and id = %s and revoked_at is null
                    returning id""",
                (project_id(c, o, a.project), a.id),
            ).fetchone():
                sys.exit("no active control key with that id")
            audit(c, o, "revoke-control-key", {"project": a.project, "id": a.id})
            print("revoked; clients that pinned it must unpin it too", file=sys.stderr)
        c.commit()


if __name__ == "__main__":
    main()
