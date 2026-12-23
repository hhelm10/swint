"""What happened lately in all runs of a project, for an activity feed: alerts, messages, tasks given to other agents,
and rounds that ended.

Only short texts, only a few of each sort from each run, so a busy run does not crowd out the others. Everything here
was said by the runs themselves and is untrusted."""

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Query

from . import db
from .auth import Ctx, need, project_of
from .body import Shallow
from .findings import GROUP, SEVERITIES, text
from .network import NOISE
from .reads import ASSET, MONITOR
from .rounds import NUMBER

router = APIRouter(route_class=Shallow)
RUNS, EACH, SHORT = 100, 20, 200  # most runs looked at, most of one sort from one run, characters of a text
SOON = timedelta(minutes=5)  # clocks differ, but what claims to be from next year must not stay on top


@router.get("/v1/recent")
def recent(
    hours: int = Query(24, ge=1, le=168),
    limit: int = Query(50, ge=1, le=100),
    project: Optional[str] = None,
    ctx: Ctx = Depends(need("read")),
):
    """The latest things of each sort, newest first, at most `limit` of one sort; the runs they are from; and all
    alerts in that time, counted by run and severity."""
    pid, now = project_of(ctx, project), datetime.now(timezone.utc)
    since, until = now - timedelta(hours=hours), now + SOON
    with db.tenant(ctx.org_id) as c:
        runs = {
            r["id"]: r
            for r in c.execute(
                f"""select r.id, left(r.name, {SHORT}) as name, r.swarm,
                                                  (select left(s.name, {SHORT}) from swarms s
                                                  where s.project_id = r.project_id and s.id = r.swarm) as swarm_name,
                                                  (select s.code from swarms s
                                                  where s.project_id = r.project_id and s.id = r.swarm) as swarm_code,
                                                         r.mode, r.status, {ASSET} as asset, {MONITOR} as monitor
                                                             from runs r
                                                  where r.project_id = %s
                                                      and coalesce(r.last_event_at, r.started_at) >= %s
                                                  order by coalesce(r.last_event_at, r.started_at) desc, r.id
                                                      limit {RUNS}""",
                (pid, since),
            ).fetchall()
        }
        ids = list(runs)

        def each(what, kind, more="", args=()):
            """A few from each run. The index on (project, run, kind, time) is read backwards, so a long run costs no
            more than a short one."""
            return c.execute(
                f"""select x.* from unnest(%s::text[]) as u(id) cross join lateral
                                 (select e.run_id, e.seq, e.ts, e.agent_id, {what} from events e
                                     where e.project_id = %s and e.run_id = u.id and e.kind = '{kind}'
                                     and e.ts between %s and %s {more}
                                  order by e.ts desc, e.seq desc limit {EACH}) x order by x.ts desc, x.seq desc
                                      limit %s""",
                (ids, pid, since, until, *args, limit),
            ).fetchall()

        alert = "and e.payload->>'type' = 'alert'"
        alerts = each(
            f"{text('severity', 20)} as severity, {text('about', 200)} as about, "
            f"coalesce(nullif({text('summary', SHORT)}, ''), {text('evidence', SHORT)}) as text, {GROUP} as g",
            "annotation",
            alert,
        )
        counts = c.execute(
            f"""select e.run_id, {text("severity", 20)} as severity, count(*) as n from events e
                               where e.project_id = %s and e.run_id = any(%s) and e.kind = 'annotation'
                                   and e.ts between %s and %s {alert} group by 1, 2""",
            (pid, ids, since, until),
        ).fetchall()
        said = each(
            f"""coalesce({text("as", 200)}, {text("from", 200)}, {text("sender", 200)}) as by,
                {text("to", 200)} as "to", {text("text", SHORT)} as text""",
            "message",
            "and e.payload->>'meta' is distinct from 'true' "
            "and not coalesce(ltrim(left(e.payload->>'text', 60)) like any(%s), false)",
            ([f"{n}%" for n in NOISE],),
        )
        tasks = c.execute(
            f"""select x.* from unnest(%s::text[]) as u(id) cross join lateral
                              (select a.run_id, a.first_seen as ts, a.parent_id as "from", a.id as "to",
                                  left(a.task, {SHORT}) as text from agents a
                               where a.project_id = %s and a.run_id = u.id and a.parent_id is not null
                                   and a.parent_id <> a.id and a.first_seen between %s and %s
                               order by a.first_seen desc, a.id limit {EACH}) x order by x.ts desc, x."to" limit %s""",
            (ids, pid, since, until, limit),
        ).fetchall()
        # a round is over once a later one has begun, or the run has ended
        rounds = c.execute(
            f"""with o as (select e.run_id, (e.payload->>'round')::int as round, max(e.ts) as ts,
                               count(distinct e.agent_id) as agents from events e
                                          where e.project_id = %s and e.run_id = any(%s) and e.kind = 'output'
                                              and e.ts between %s and %s and {NUMBER} group by 1, 2),
                                    n as (select o.*, row_number() over (partition by o.run_id
                                        order by o.round desc) as place from o)
                               select n.run_id, n.round, n.ts, n.agents from n join runs r on r.project_id = %s
                                   and r.id = n.run_id
                               where (n.place > 1 or r.status <> 'running') and n.place <= {EACH}
                                   order by n.ts desc, n.round desc limit %s""",
            (pid, ids, since, until, pid, limit),
        ).fetchall()
        named = sorted(
            {
                (r["run_id"], a)
                for r in (*alerts, *said, *tasks)
                for a in (r.get("agent_id"), r.get("from"), r.get("to"), r.get("about"))
                if a
            }
        )
        names = (
            {
                (a["run_id"], a["id"]): a["name"]
                for a in c.execute(
                    f"""select a.run_id, a.id, left(a.name, {SHORT}) as name
                                                                         from unnest(%s::text[], %s::text[]) as w(run,
                                                                         agent)
                                                                         join agents a on a.project_id = %s
                                                                             and a.run_id = w.run and a.id = w.agent
                                                                             where a.name is not null""",
                    ([r for r, _ in named], [a for _, a in named], pid),
                ).fetchall()
            }
            if named
            else {}
        )
    call = lambda r, a: names.get((r["run_id"], a), a and a[:SHORT])
    items = [
        {
            "kind": "alert",
            "run_id": r["run_id"],
            "seq": r["seq"],
            "ts": r["ts"],
            "severity": r["severity"] if r["severity"] in SEVERITIES else None,
            "about": call(r, r["about"]),
            "text": r["text"],
            "group": r["g"],
        }
        for r in alerts
    ]
    # it is logged by whoever sent it, which then says to whom, or by whoever read it, which then says from whom
    for r in said:
        items.append(
            {
                "kind": "message",
                "run_id": r["run_id"],
                "seq": r["seq"],
                "ts": r["ts"],
                "from": call(r, r["by"] or r["agent_id"]),
                "to": call(r, r["to"] or (r["agent_id"] if r["by"] else None)),
                "text": r["text"],
            }
        )
    items += [
        {
            "kind": "task",
            "run_id": r["run_id"],
            "ts": r["ts"],
            "from": call(r, r["from"]),
            "to": call(r, r["to"]),
            "text": r["text"],
        }
        for r in tasks
    ]
    items += [{"kind": "round", **r} for r in rounds]
    totals = {}
    for r in counts:
        s = r["severity"] if r["severity"] in SEVERITIES else "unknown"
        totals.setdefault(r["run_id"], {})[s] = totals.get(r["run_id"], {}).get(s, 0) + r["n"]
    return {
        "since": since,
        "items": sorted(items, key=lambda x: x["ts"], reverse=True),
        "alerts": totals,
        "runs": {i: runs[i] for i in runs if i in totals or any(x["run_id"] == i for x in items)},
    }
