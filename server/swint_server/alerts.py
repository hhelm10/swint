"""Alerts in groups, and which of them are open for the person whose session asks: the one count of alerts that every
page of the console shows. A person can dismiss a group for themselves; a later alert of it opens it again
(docs/swarms.md, "Alert groups and dismissals").

An alert is open when swint received it in the last 7 days, it is for somebody to look at (warning, alarm, or no known
severity), no decision names it, and it is newer than the person's dismissal of its group. `waiting` counts the alerts
that no decision names, of any severity, and `pending` those of them for somebody to look at: a dismissal changes
neither. Order is by `seq`, which swint gives in the order it receives. At most MOST alerts of a window are looked at,
the newest; `incomplete` says when there were more, and then every count is of those only."""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from . import db, findings
from .auth import Ctx, need, project_of
from .body import Shallow
from .findings import CAUSE, GROUP, RANK, SEVERITIES, WINDOW, person, text

router = APIRouter(route_class=Shallow)
MOST = 20_000  # most alerts of a window that are looked at
STATES = ("open", "dismissed", "decided", "info")
KEY = r"^g[0-9a-f]{20}$"


def alert(c, pid, run, seq):
    """The group of one alert, or 404."""
    r = c.execute(
        f"""select {GROUP} as g from events e where e.project_id = %s and e.run_id = %s and e.seq = %s
              and e.kind = 'annotation' and e.payload->>'type' = 'alert'""",
        (pid, run, seq),
    ).fetchone()
    if not r:
        raise HTTPException(404, "no such alert")
    return r["g"]


def groups(c, pid, who, as_of, swarm=None, run=None):
    """Every group with alerts received in [as_of - 7 days, as_of), each with its counts and state, and whether
    there were more than MOST alerts to look at."""
    where, args = "", []
    if swarm is not None:
        where, args = where + " and r.swarm = %s", [*args, swarm]
    if run is not None:
        where, args = where + " and e.run_id = %s", [*args, run]
    rows = c.execute(
        f"""with a as materialized (
                  select e.project_id, e.run_id, e.id, e.seq, e.ts, e.received_at, r.swarm, {GROUP} as g,
                         {text("about", 200)} as about, {CAUSE} as cause, {RANK} as rank,
                         {text("severity", 20)} as severity,
                         coalesce(nullif({text("summary", 200)}, ''), {text("evidence", 200)}) as text
                    from events e join runs r on r.project_id = e.project_id and r.id = e.run_id
                    where e.project_id = %s and e.kind = 'annotation' and e.payload->>'type' = 'alert'
                      and e.received_at >= %s and e.received_at < %s {where}
                    order by e.received_at desc, e.seq desc limit {MOST + 1}),
                n as (select count(*) > {MOST} as over from a),
                x as (select a.*, exists (select 1 from events d where d.project_id = a.project_id
                                            and d.run_id = a.run_id and d.parent_id = a.id and d.kind = 'annotation'
                                            and d.payload->>'type' = 'decision') as decided,
                             m.through_seq, m.dismissed_at
                        from (select * from a order by a.received_at desc, a.seq desc limit {MOST}) a
                        left join alert_dismissals m on m.project_id = a.project_id and m.person_id = %s
                                                            and m.run_id = a.run_id and m.group_key = a.g),
                y as (select x.*, x.rank >= 2 and not x.decided as waits,
                             x.rank >= 2 and not x.decided and x.seq > coalesce(x.through_seq, -1) as open from x)
            select y.run_id, y.g, min(y.swarm) as swarm, min(y.about) as about, min(y.cause) as cause,
                   count(*) as count, count(*) filter (where not y.decided) as waiting,
                   count(*) filter (where y.waits) as pending,
                   count(*) filter (where y.open) as open, max(y.rank) as top,
                   max(y.rank) filter (where y.open) as top_open, bool_or(y.rank >= 2) as needs,
                   (array_agg(json_build_object('seq', y.seq, 'ts', y.ts, 'received_at', y.received_at,
                       'severity', y.severity, 'text', y.text) order by y.seq desc))[1] as latest,
                   (array_agg(json_build_object('seq', y.seq, 'ts', y.ts, 'received_at', y.received_at,
                       'severity', y.severity, 'text', y.text)
                       order by y.seq desc) filter (where y.open))[1] as latest_open,
                   max(y.through_seq) as through_seq, max(y.dismissed_at) as dismissed_at, bool_or(n.over) as over
              from y cross join n group by y.run_id, y.g""",
        (pid, as_of - WINDOW, as_of, *args, who),
    ).fetchall()
    out, over = [], any(r["over"] for r in rows)
    for r in rows:
        state = (
            "open"
            if r["open"]
            else "dismissed"
            if r["pending"] and r["through_seq"] is not None
            else "decided"
            if r["needs"]
            else "info"
        )
        latest, at = dict(r["latest"]), dict(r["latest_open"]) if r["latest_open"] else None
        for x in (latest, at) if at else (latest,):
            x["severity"] = x["severity"] if x["severity"] in SEVERITIES else None
        out.append(
            {
                "group": r["g"],
                "run_id": r["run_id"],
                "swarm": r["swarm"],
                "about": r["about"],
                "cause": r["cause"],
                "state": state,
                "severity": SEVERITIES[r["top"]],
                "open_severity": SEVERITIES[r["top_open"]] if r["top_open"] is not None else None,
                "count": r["count"],
                "open": r["open"],
                "waiting": r["waiting"],
                "pending": r["pending"],
                "latest": latest,
                "latest_open": at,
                "dismissed": (
                    {"at": r["dismissed_at"], "through_seq": r["through_seq"]} if r["through_seq"] is not None else None
                ),
            }
        )
    return out, over


def ranked(gs):
    """Open groups first, by their highest open severity, then their latest open alert; then the others, newest
    first."""
    opened = sorted(
        (g for g in gs if g["state"] == "open"),
        key=lambda g: (SEVERITIES.index(g["open_severity"]), g["latest_open"]["seq"]),
        reverse=True,
    )
    rest = sorted((g for g in gs if g["state"] != "open"), key=lambda g: g["latest"]["seq"], reverse=True)
    return opened + rest


def counted(gs):
    """The same counts for a project, a swarm or a run."""
    opened = [g for g in gs if g["state"] == "open"]
    return {
        "open_groups": len(opened),
        "open_events": sum(g["open"] for g in opened),
        "alarm_groups": sum(g["open_severity"] == "alarm" for g in opened),
        "waiting": sum(g["waiting"] for g in gs),
        "pending": sum(g["pending"] for g in gs),
        **{f"{s}_groups": sum(g["state"] == s for g in gs) for s in STATES[1:]},
    }


@router.get("/v1/alerts/open")
def open_alerts(
    swarm: Optional[str] = Query(None, min_length=1, max_length=200),
    run: Optional[str] = Query(None, min_length=1, max_length=200),
    state: Literal["open", "dismissed", "decided", "info", "all"] = "all",
    cursor: Optional[str] = Query(None, pattern=r"^[0-9]{1,6}$"),
    limit: int = Query(50, ge=1, le=200),
    project: Optional[str] = None,
    ctx: Ctx = Depends(need("read")),
):
    """The groups of alerts received in the last 7 days. Every count is over all of them, with the same `swarm` and
    `run`, before `state`, `cursor` and `limit` choose which groups are listed."""
    pid, as_of = project_of(ctx, project), findings.clock()
    if any("\x00" in (x or "") for x in (swarm, run)):
        raise HTTPException(404, "no such swarm or run")
    with db.tenant(ctx.org_id) as c:
        gs, over = groups(c, pid, person(c, ctx), as_of, swarm, run)
    by_swarm, by_run = {}, {}
    for g in gs:
        by_run.setdefault(g["run_id"], []).append(g)
        if g["swarm"] is not None:
            by_swarm.setdefault(g["swarm"], []).append(g)
    chosen = [g for g in ranked(gs) if state == "all" or g["state"] == state]
    start = int(cursor or 0)
    page = chosen[start : start + limit]
    return {
        "as_of": as_of,
        "since": as_of - WINDOW,
        "groups": page,
        "next": str(start + limit) if start + limit < len(chosen) else None,
        "incomplete": over,
        "totals": counted(gs),
        "swarms": {k: counted(v) for k, v in by_swarm.items()},
        "runs": {k: counted(v) for k, v in by_run.items()},
    }


class Dismiss(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1, max_length=200)
    seq: int = Field(ge=0, description="the newest alert of the group that the person saw")


class Undismiss(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1, max_length=200)
    group: str = Field(pattern=KEY)
    through_seq: int = Field(ge=0, description="the watermark that dismiss answered")


@router.post("/v1/alerts/dismiss")
def dismiss(m: Dismiss, project: Optional[str] = None, ctx: Ctx = Depends(need("session"))):
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        g = alert(c, pid, m.run_id, m.seq)
        through = c.execute(
            "select swint_dismiss(%s::uuid, %s::uuid, %s, %s, %s) as x", (ctx.key_id, pid, m.run_id, g, m.seq)
        ).fetchone()["x"]
    if through is None:
        raise HTTPException(404, "no such alert")
    return {"group": g, "through_seq": through}


@router.post("/v1/alerts/undismiss")
def undismiss(m: Undismiss, project: Optional[str] = None, ctx: Ctx = Depends(need("session"))):
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        said = c.execute(
            "select swint_undismiss(%s::uuid, %s::uuid, %s, %s, %s) as x",
            (ctx.key_id, pid, m.run_id, m.group, m.through_seq),
        ).fetchone()["x"]
    if said == "changed":
        raise HTTPException(409, "dismissed again since: look again")
    return {"undone": said == "undone"}
