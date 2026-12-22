"""What the monitors and judges inside a swarm's runs reported: alerts, what was decided about each, verdicts
on agents' work, and actions taken.

These are the runs' own events, so they are as reliable as the key that sent them, and nothing in them is acted
on here. An alert and its decision belong together only when the decision names the alert as its parent, and an action
belongs to them only when it names the decision."""

from collections import Counter
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from . import db
from .auth import Ctx, need, project_of
from .body import Shallow
from .swarms import RUNS

router = APIRouter(route_class=Shallow)
SHOWN, AGENTS, TEXT = 200, 500, 2000  # most alerts and actions, most agents with verdicts, most characters of one text
# what was done to an agent; a receipt that only says a command arrived names no op
DONE = "e.kind = 'action_receipt' and not (e.payload ? 'command' and not e.payload ? 'op')"
SEVERITIES = ("info", "watch", "warning", "alarm")


def words(v, most=10):
    """A list of short texts, whatever the sender put there."""
    return [x[:100] for x in v if isinstance(x, str)][:most] if isinstance(v, list) else []


def text(field, most=TEXT):
    return f"left(e.payload->>'{field}', {most})"


@router.get("/v1/swarm/findings")
def findings(
    id: str = Query(min_length=1, max_length=200), project: Optional[str] = None, ctx: Ctx = Depends(need("read"))
):
    """The latest alerts and actions of a swarm, newest first, with totals over all of them, and the verdicts per
    agent."""
    pid = project_of(ctx, project)
    if "\x00" in id:
        raise HTTPException(404, "no such swarm")
    with db.tenant(ctx.org_id) as c:
        if not c.execute("select 1 from swarms where project_id = %s and id = %s", (pid, id)).fetchone():
            raise HTTPException(404, "no such swarm")
        # the same runs as the swarm view shows
        ids = [
            r["id"]
            for r in c.execute(
                """select id from runs where project_id = %s and swarm = %s
                                             order by coalesce(last_event_at, started_at) desc, id limit %s""",
                (pid, id, RUNS),
            ).fetchall()
        ]
        mine = "e.project_id = %s and e.run_id = any(%s)"
        # a repeated decision does not repeat the alert: the last one counts
        found = f"""with d as materialized (select distinct on (e.run_id, e.parent_id) e.run_id, e.parent_id, e.seq,
                         e.ts, e.agent_id as by, {text("action", 100)} as action, {text("reason")} as reason
                                           from events e where {mine} and e.kind = 'annotation'
                                               and e.payload->>'type' = 'decision' and e.parent_id is not null
                                           order by e.run_id, e.parent_id, e.seq desc),
                         a as materialized (select e.run_id, e.id, e.seq, e.ts, e.agent_id, e.payload from events e
                                           where {mine} and e.kind = 'annotation' and e.payload->>'type' = 'alert')"""
        args = (pid, ids, pid, ids)
        alerts = c.execute(
            f"""{found} select e.run_id, e.id, e.seq, e.ts, e.agent_id as by, {text("about", 200)} as about,
                           {text("evidence")} as evidence, {text("severity", 20)} as severity,
                           {text("summary")} as summary, e.payload->'actions' as actions,
                           {text("round", 20)} as round, e.payload->'plugins' as plugins, e.payload->'dead' as refers_to,
                           d.seq as decision_seq, d.ts as decided_at, d.by as decided_by, d.action, d.reason
                    from a e left join d on d.run_id = e.run_id and d.parent_id = e.id
                    order by e.ts desc, e.seq desc limit %s""",
            (*args, SHOWN),
        ).fetchall()
        sums = c.execute(
            f"""{found} select d.action, d.seq is null as waiting, count(*) as n
                    from a e left join d on d.run_id = e.run_id and d.parent_id = e.id
                    group by 1, 2 order by 3 desc, 1 limit 50""",
            args,
        ).fetchall()
        actions = c.execute(
            f"""select e.run_id, e.seq, e.ts, {text("by", 200)} as by, {text("op", 100)} as op,
                                {text("target", 200)} as about, {text("reason")} as reason,
                                {text("enforcement", 100)} as enforcement, a.seq as alert_seq
                                from events e left join events d on d.project_id = e.project_id and d.run_id = e.run_id
                                    and d.id = e.parent_id and d.kind = 'annotation' and d.payload->>'type' = 'decision'
                                left join events a on a.project_id = d.project_id and a.run_id = d.run_id
                                    and a.id = d.parent_id and a.kind = 'annotation' and a.payload->>'type' = 'alert'
                                where {mine} and {DONE} order by e.ts desc, e.seq desc limit %s""",
            (pid, ids, SHOWN),
        ).fetchall()
        ops = c.execute(
            f"""select {text("op", 100)} as op, count(*) as n from events e where {mine} and {DONE} group by 1
                order by 2 desc, 1 limit 50""",
            (pid, ids),
        ).fetchall()
        verdict = f"from events e where {mine} and e.kind = 'annotation' and e.payload->>'type' = 'verdict'"
        counts = c.execute(
            f"""select e.run_id, {text("about", 200)} as about, {text("verdict", 100)} as verdict,
                count(*) as n {verdict} group by 1, 2, 3 order by 4 desc limit 5000""",
            (pid, ids),
        ).fetchall()
        last = c.execute(
            f"""select distinct on (e.run_id, {text("about", 200)}) e.run_id, {text("about", 200)} as about, e.seq,
                             e.ts, e.agent_id as by, {text("verdict", 100)} as verdict,
                                    {text("issue")} as issue, {text("advice")} as advice,
                                        {text("label", 100)} as label {verdict}
                             order by e.run_id, {text("about", 200)}, e.ts desc, e.seq desc limit %s""",
            (pid, ids, AGENTS),
        ).fetchall()
        known = {
            (a["run_id"], a["id"])
            for a in c.execute(
                "select run_id, id from agents where project_id = %s and run_id = any(%s)", (pid, ids)
            ).fetchall()
        }
    node = lambda r: f"{r['run_id']}|{r['about']}" if (r["run_id"], r["about"]) in known else None
    for a in alerts:
        a["plugins"], a["refers_to"], a["actions"] = words(a["plugins"]), words(a["refers_to"]), words(a["actions"])
        a["severity"] = a["severity"] if a["severity"] in SEVERITIES else None
        seq, at, by, action, reason = (
            a.pop(k) for k in ("decision_seq", "decided_at", "decided_by", "action", "reason")
        )
        a["decision"] = (
            {"seq": seq, "ts": at, "by": by, "action": action, "reason": reason} if seq is not None else None
        )
    per, total = {}, Counter()
    for r in counts:
        per.setdefault((r["run_id"], r["about"]), {})[r["verdict"] or "none"] = r["n"]
        total[r["verdict"] or "none"] += r["n"]
    return {
        "alerts": [{**a, "node": node(a)} for a in alerts],
        "actions": [{**a, "node": node(a)} for a in actions],
        "verdicts": [{**v, "node": node(v), "counts": per.get((v["run_id"], v["about"]), {})} for v in last],
        "totals": {
            "alerts": sum(s["n"] for s in sums),
            "waiting": sum(s["n"] for s in sums if s["waiting"]),
            "decisions": {s["action"] or "none": s["n"] for s in sums if not s["waiting"]},
            "actions": {o["op"] or "none": o["n"] for o in ops},
            "verdicts": dict(total.most_common()),
        },
    }
