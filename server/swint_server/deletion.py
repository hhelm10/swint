"""Deletes sessions and assets for which nothing has arrived for some days (docs/deletion.md). What is due,
and whether it is switched on at all, is decided in the database, by swint_delete_inactive() in migration 019."""

import logging
import sys
import threading
from datetime import timedelta

import psycopg
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from . import db

log = logging.getLogger("swint.deletion")
EVERY = 3600  # seconds from one round to the next
ROWS, PAUSE = 2000, 0.05  # rows in one step, and the rest after it, so that nobody has to wait for this
GONE = (
    "swint deleted this session, as nothing had arrived for it for a long time; send it from its beginning. "
    "If your watch ends with this, swint on your machine is too old: update it"
)
COMMANDS = ("keep", "inactive", "deletion")


# ---------- for the API
def check(c, pid, run, machine, again):
    """Stops a batch for a run that was deleted, unless it brings the whole session back."""
    said = c.execute("select swint_run_again(%s, %s, %s, %s) as said", (pid, run, machine, again)).fetchone()["said"]
    if said == "other":
        raise HTTPException(404, "no such run for this machine")
    if said:
        raise HTTPException(410, GONE)


def by_person(c, pid, run, watch):
    """Whether a person deleted this run in the console while this watch streamed it (migration 023)."""
    return c.execute("select swint_run_deleted(%s, %s, %s) as x", (pid, run, watch)).fetchone()["x"]


def unless_hidden(c, sql, args):
    """Writes a run, and returns how many rows that was. A run that is being deleted is hidden from this role, so
    Postgres refuses to touch it."""
    try:
        return c.execute(sql, args).rowcount
    except psycopg.errors.InsufficientPrivilege:
        raise HTTPException(410, GONE) from None


def step():
    with db.anon() as c:
        return c.execute("select swint_delete_inactive(%s) as said", (ROWS,)).fetchone()["said"]


def sweep(stop):
    """Until nothing more is due. After an error the next round goes on where this one was."""
    try:
        while not stop.is_set() and step() == "more":
            stop.wait(PAUSE)
    except Exception as e:
        log.warning("deleting stopped for now: %s", type(e).__name__)


WAKE = threading.Event()  # a person deleted something: the next round starts now, not within the hour


def soon():
    WAKE.set()


def start():
    stop = threading.Event()

    def forever():
        while not stop.is_set():
            WAKE.wait(EVERY)
            WAKE.clear()
            sweep(stop)

    threading.Thread(target=forever, name="swint-deletion", daemon=True).start()
    return stop


# ---------- for the admin
def arguments(sub):
    s = sub.add_parser("keep", help="show or set after how many days without a sign of life things are deleted")
    s.add_argument("org")
    s.add_argument("--swarm", metavar="ID", help="only for this swarm or asset")
    s.add_argument("--project", help="needed with --swarm if the org has several")
    s.add_argument("--days", type=days, metavar="N|never|default", help="without it, shows what holds")
    sub.add_parser("inactive", help="list what would be deleted now, and delete nothing")
    sub.add_parser("deletion", help="switch the deletion on or off").add_argument("to", choices=["on", "off", "show"])


def days(v):
    """As the database keeps it: None for the default, 0 for never."""
    if v in ("default", "never"):
        return v
    n = int(v)
    if not 1 <= n <= 36500:
        raise ValueError
    return n


def shown(v):
    return "default" if v is None else "never" if v == 0 else f"{v} days"


def run(c, a):
    {"keep": keep, "inactive": inactive, "deletion": switch}[a.cmd](c, a)


def keep(c, a):
    org = c.execute("select id, keep_days from orgs where name = %s", (a.org,)).fetchone()
    if not org:
        sys.exit("no such org")
    swarms = c.execute(
        """select s.project_id, s.id, s.keep_days, p.name as project from swarms s join projects p
                          on p.id = s.project_id
                          where s.org_id = %s order by p.name, s.id""",
        (org["id"],),
    ).fetchall()
    if a.swarm:
        swarms = [s for s in swarms if s["id"] == a.swarm and a.project in (None, s["project"])]
        if len(swarms) != 1:
            sys.exit("several projects have that swarm: say which with --project" if swarms else "no such swarm")
    if a.days is None:
        if not a.swarm:
            print(f"{a.org}: {shown(org['keep_days'])}" + (" (14 days)" if org["keep_days"] is None else ""))
        for s in swarms:
            if a.swarm or s["keep_days"] is not None:
                print(f"{s['project']} / {plain(s['id'])}: {shown(s['keep_days'])}")
        return
    v = {"default": None, "never": 0}.get(a.days, a.days)
    if a.swarm:
        c.execute(
            "update swarms set keep_days = %s where project_id = %s and id = %s", (v, swarms[0]["project_id"], a.swarm)
        )
    else:
        c.execute("update orgs set keep_days = %s where id = %s", (v, org["id"]))
    c.execute(
        """insert into audit (org_id, project_id, actor, op, target, detail)
            values (%s, %s, 'admin-cli', 'keep-days', %s, %s)""",
        (
            org["id"],
            swarms[0]["project_id"] if a.swarm else None,
            Jsonb({"swarm": a.swarm} if a.swarm else {}),
            Jsonb({"days": a.days}),
        ),
    )
    print(f"set to {shown(v)}", file=sys.stderr)


def switch(c, a):
    if a.to != "show":
        c.execute("update deletion set on_since = case when %s then coalesce(on_since, now()) end", (a.to == "on",))
    on = c.execute("select on_since from deletion").fetchone()["on_since"]
    print(f"on since {on:%Y-%m-%d %H:%M} UTC" if on else "off")


def plain(v):
    """Names come from machines: nothing in them may steer a terminal."""
    return "".join(x if x.isprintable() else "?" for x in str(v))[:80]


WOULD_GO = """select a.*, o.name as org, p.name as project, s.name as swarm_name,
    (select count(*) from events e where e.project_id = a.project_id and e.run_id = a.id) as events,
    (select count(*) from agents g where g.project_id = a.project_id and g.run_id = a.id) as agents,
    (select count(*) from agent_messages m join connections n on n.project_id = m.project_id and n.id = m.connection
      where n.project_id = a.project_id and a.id in (n.a_run, n.b_run)) as messages
  from run_ages a join orgs o on o.id = a.org_id join projects p on p.id = a.project_id
    left join swarms s on s.project_id = a.project_id and s.id = a.swarm
  where a.due < now() order by o.name, p.name, a.asset, a.swarm nulls last, a.arrived_at"""

SWARMS_THAT_GO = """select a.project_id, a.swarm, count(*) as runs from run_ages a where a.swarm is not null
  group by a.project_id, a.swarm having bool_and(coalesce(a.due < now(), false))"""


def inactive(c, a):
    """What would go, by workspace, swarm and name, with counts and nothing of the content. Assets are a group of their
    own."""
    rows = c.execute(WOULD_GO).fetchall()
    gone = {(r["project_id"], r["swarm"]) for r in c.execute(SWARMS_THAT_GO)}
    for title, some in (("sessions", [r for r in rows if not r["asset"]]), ("assets", [r for r in rows if r["asset"]])):
        print(
            f"{title}: {len(some)} to delete, with {sum(r['events'] for r in some)} events, "
            f"{sum(r['agents'] for r in some)} agents and {sum(r['messages'] for r in some)} messages between agents"
        )
        last = None
        for r in some:
            place = (r["org"], r["project"], r["swarm"])
            if place != last:
                last = place
                swarm = f"{plain(r['swarm_name'] or r['swarm'])}" if r["swarm"] else "no swarm"
                print(
                    f"\n  {plain(r['org'])} / {plain(r['project'])} / {swarm}"
                    + ("  (disappears altogether)" if (r["project_id"], r["swarm"]) in gone else "")
                )
            print(
                f"    {r['arrived_at']:%Y-%m-%d %H:%M}  {plain(r['name'] or '')}  {plain(r['id'])}  "
                f"{r['events']} events, {r['agents']} agents, {r['messages']} messages"
            )
        print()
    soon = c.execute(
        "select count(*) as n from run_ages where due >= now() and due < now() + %s", (timedelta(days=7),)
    ).fetchone()["n"]
    print(f"{soon} more within the next 7 days, if nothing arrives for them")
    half = c.execute("select count(*) as n from deleted_runs where done_at is null").fetchone()["n"]
    if half:
        print(f"{half} are being deleted right now")
