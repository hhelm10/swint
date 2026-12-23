"""Swarms: which runs belong together, the swarm view and its timeline. Who reached whom is worked out in network.py.

Everything a run says about itself (its names, addresses, prompts) is untrusted. Inside a run, a broker that everything
passes through reports `exact` edges, with a key of its own scope."""

import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import behavior as counts
from . import connections, db, prices, reads
from .auth import Bucket, Ctx, need, project_key, project_of
from .body import Shallow
from .network import network

router = APIRouter(route_class=Shallow)
KINDS = ("delegates", "messages", "observes", "shares-store")
EXACT = ("messages", "shares-store", "forks")
ID = r"^[A-Za-z0-9._:@-]{1,128}$"
CODE = r"^[2-9a-hjkmnp-z]{4}-[2-9a-hjkmnp-z]{4}$"  # a swarm's address in the console (migration 022)
RUNS, AGENTS, EDGES = 100, 500, 20_000  # most runs, agents and rows read
STEPS = [1, 5, 15, 30, *reads.STEPS]  # rounds can take seconds
# of the timeline, back from the last event. "auto" is everything while that has steps of at most FINE seconds, or else
# a day
RANGES = {"hour": 3600, "day": 86400, "week": 7 * 86400}
FINE = 300
ROWS = 20_000  # most rows of activity sent: the quietest agents are added up beyond that


def upsert(c, pid, org, id, name=None):
    """Creates the swarm, or names one that has no name yet. Renaming is the operator's."""
    c.execute(
        """insert into swarms (project_id, id, org_id, name) values (%s, %s, %s, %s)
                 on conflict (project_id, id) do update set name = excluded.name where swarms.name is null
                     and excluded.name is not null""",
        (pid, id, org, name),
    )


class Operator(BaseModel):
    model_config = ConfigDict(extra="forbid")
    by: str = Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f]+$")


class Move(Operator):
    swarm: Optional[str] = Field(pattern=ID)  # null: out of any swarm
    # for a swarm without a name
    name: Optional[str] = Field(None, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f]+$")


class Rename(Operator):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f]+$")


class Named(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f]+$")


# for each key: enough for a person who starts watches, and slow for a program that guesses names
asking = Bucket(rate=1, burst=20)


def id_from(name):
    """The id of a new swarm of that name, as the console makes it (idFrom in swarms.ts). Empty if the name has no
    letters for one."""
    return re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", name).lower()).strip("-")[:64]


def same_name(name):
    return unicodedata.normalize("NFC", name).strip().casefold()


@router.post("/v1/swarms/find")
def find(n: Named, ctx: Ctx = Depends(need("ingest"))):
    """Which swarm a watch means by an id or a name. It answers for this one text, with ids only: what else there
    is stays unsaid.

    `ids` has one id, or several if swarms share the name. Without any, `new` is the id that a swarm of this name would
    get. `taken` is that id if a swarm with another name has it, so that nobody lands in a swarm that they didn't
    mean."""
    if ctx.run:
        raise HTTPException(403, "the key of a launched run has its swarm already")
    pid, name = project_key(ctx), n.name.strip()
    if not asking.take(ctx.key_id):
        raise HTTPException(429, "rate limited", headers={"Retry-After": "1"})
    with db.tenant(ctx.org_id) as c:
        rows = c.execute("select id, name, code from swarms where project_id = %s", (pid,)).fetchall()
    names, by = {r["id"]: r["name"] for r in rows}, {r["id"]: r for r in rows}

    def one(id):  # with its name and its address, which say nothing that the person did not give
        return {"ids": [id], "name": by[id]["name"], "code": by[id]["code"]}

    if name in names:
        return one(name)
    coded = re.match(CODE, name) and next((r["id"] for r in rows if r["code"] == name), None)
    if coded:
        return one(coded)
    ids = sorted(k for k, v in names.items() if v and same_name(v) == same_name(name))
    if len(ids) == 1:
        return one(ids[0])
    if ids:
        return {"ids": ids[:20]}
    new = name if re.match(ID, name) and name == name.lower() else id_from(name)
    if new not in names:
        return {"ids": [], "new": new}
    return {"ids": [], "taken": new} if names[new] else {"ids": [new]}


@router.get("/v1/swarms/mine")
def mine(ctx: Ctx = Depends(need("ingest"))):
    """The swarms that a person can add an agent to, for `swint` on their machine to offer: id and name, the most recently
    active first. For any key of the workspace that may send, so that starting is the same however the machine got its
    key; a run key gets nothing, since its swarm is set. Swarms of assets and of launches are not offered."""
    if ctx.run:
        raise HTTPException(403, "a run key belongs to one swarm")
    if not asking.take(ctx.key_id):
        raise HTTPException(429, "rate limited", headers={"Retry-After": "1"})
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(
            f"""select s.id, s.name, s.code from swarms s join runs r on r.project_id = s.project_id and r.swarm = s.id
                 where s.project_id = %s
                 group by s.id, s.name, s.code
                 having not bool_or({reads.ASSET} or {reads.MONITOR}) and not bool_or(exists (
                     select 1 from launches l where l.project_id = r.project_id and l.run_id = r.id))
                 order by max(coalesce(r.last_event_at, r.started_at)) desc, s.id limit 100""",
            (pid,),
        ).fetchall()
    return {"swarms": rows}


def audit(c, ctx, pid, by, op, target, detail):
    c.execute(
        "insert into audit (org_id, project_id, actor, op, target, detail) values (%s, %s, %s, %s, %s, %s)",
        (ctx.org_id, pid, by, op, Jsonb(target), Jsonb({**detail, "api_key": ctx.key_id})),
    )


@router.post("/v1/runs/{run_id}/swarm")
def move(run_id: str, m: Move, project: Optional[str] = None, ctx: Ctx = Depends(need("operate"))):
    """The operator puts a run into a swarm, or takes it out. It stays there whatever its watcher says afterwards."""
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        r = c.execute(
            "select swarm, swarm_by from runs where project_id = %s and id = %s for update", (pid, run_id)
        ).fetchone()
        if not r:
            raise HTTPException(404, "no such run")
        if m.swarm:
            upsert(c, pid, ctx.org_id, m.swarm, m.name)
        c.execute(
            "update runs set swarm = %s, swarm_by = %s where project_id = %s and id = %s", (m.swarm, m.by, pid, run_id)
        )
        if r["swarm"] != m.swarm or not r["swarm_by"]:
            audit(c, ctx, pid, m.by, "run:swarm", {"run": run_id}, {"from": r["swarm"], "to": m.swarm})
    return {"run": run_id, "swarm": m.swarm, "was": r["swarm"]}


@router.post("/v1/runs/{run_id}/unwatch")
def unwatch(run_id: str, m: Operator, project: Optional[str] = None, ctx: Ctx = Depends(need("operate"))):
    """The operator ends the watch that streams this session now. Its next batch hears so, and it ends itself with what
    it allowed. It only takes away, so it needs no signature: an API that was taken over could stop any watch
    anyway, by refusing what it sends. A watch of an older client has no id, and can't be ended from here."""
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        r = c.execute(
            "select watch_id, watch_over from runs where project_id = %s and id = %s for update", (pid, run_id)
        ).fetchone()
        if not r:
            raise HTTPException(404, "no such run")
        if not r["watch_id"]:
            raise HTTPException(409, "this session is watched by an older swint, which can only be stopped there")
        if r["watch_over"] != r["watch_id"]:
            c.execute(
                "update runs set watch_over = watch_id, allows = '{}' where project_id = %s and id = %s",
                (pid, run_id),
            )
            audit(c, ctx, pid, m.by, "run:unwatch", {"run": run_id}, {"watch": r["watch_id"]})
    return {"run": run_id, "watch": r["watch_id"]}


@router.post("/v1/swarm")
def rename(m: Rename, project: Optional[str] = None, ctx: Ctx = Depends(need("operate"))):
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        r = c.execute("select name from swarms where project_id = %s and id = %s for update", (pid, m.id)).fetchone()
        if not r:
            raise HTTPException(404, "no such swarm")
        c.execute("update swarms set name = %s where project_id = %s and id = %s", (m.name, pid, m.id))
        if r["name"] != m.name:
            audit(c, ctx, pid, m.by, "swarm:name", {"swarm": m.id}, {"from": r["name"], "to": m.name})
    return {"id": m.id, "name": m.name}


@router.get("/v1/swarms")
def swarms(project: Optional[str] = None, ctx: Ctx = Depends(need("read"))):
    """Every swarm with at least one run, the most recently active first, at most 500. `counts` is over all of them,
    and the sessions in no swarm: how many go on (`reads.OPEN`) and how many do not. Monitors count in neither `runs`,
    `active`, `asset` nor `counts`, so a swarm of monitors only is listed with no runs and counted nowhere."""
    pid = project_of(ctx, project)
    each = f"""select s.id, s.name, s.code, count(*) filter (where not {reads.MONITOR}) as runs,
                      max(coalesce(r.last_event_at, r.started_at)) as last_event_at,
                      count(*) filter (where {reads.HEALTH} = 'disconnected') as disconnected,
                      count(*) filter (where {reads.OPEN} and not {reads.MONITOR}) as active,
                      coalesce((array_agg({reads.ASSET} order by coalesce(r.last_event_at, r.started_at) desc, r.id)
                                filter (where not {reads.MONITOR}))[1], false) as asset
               from swarms s join runs r on r.project_id = s.project_id and r.swarm = s.id
               where s.project_id = %s group by s.id, s.name, s.code"""
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(f"{each} order by 5 desc, s.id limit 500", (pid,)).fetchall()
        n = c.execute(
            f"""with w as ({each})
                select count(*) filter (where not w.asset and w.active > 0) as swarms_active,
                       count(*) filter (where not w.asset and w.active = 0) as swarms_inactive,
                       count(*) filter (where w.asset and w.active > 0) as assets_active,
                       count(*) filter (where w.asset and w.active = 0) as assets_inactive,
                       (select count(*) from runs r where r.project_id = %s and r.swarm is null
                          and not {reads.ASSET} and not {reads.MONITOR}) as loose,
                       (select count(*) from runs r where r.project_id = %s and r.swarm is null
                          and not {reads.ASSET} and not {reads.MONITOR} and {reads.OPEN}) as loose_active
                from w where w.runs > 0""",
            (pid, pid, pid),
        ).fetchone()
    counts = {
        "swarms": {"active": n["swarms_active"], "inactive": n["swarms_inactive"]},
        "assets": {"active": n["assets_active"], "inactive": n["assets_inactive"]},
        "loose": {"sessions": n["loose"], "active": n["loose_active"]},
    }
    return {"swarms": rows, "counts": counts}


@router.get("/v1/swarm")
def swarm(
    id: str = Query(min_length=1, max_length=200), project: Optional[str] = None, ctx: Ctx = Depends(need("read"))
):
    """One swarm: its runs and agents with their cost and failures, the edges between them with their evidence, and the
    totals."""
    pid = project_of(ctx, project)
    if "\x00" in id:
        raise HTTPException(404, "no such swarm")
    with db.tenant(ctx.org_id) as c:
        # by its id, or by its address in the console; an id wins
        s = c.execute(
            """select id, name, code, created_at from swarms where project_id = %s and (id = %s or code = %s)
                 order by id = %s desc limit 1""",
            (pid, id, id, id),
        ).fetchone()
        if not s:
            raise HTTPException(404, "no such swarm")
        id = s["id"]
        runs = c.execute(
            f"""select r.id, r.name, r.status, r.mode, r.replay_of, r.config, r.started_at, r.last_event_at,
                             r.ended_at, r.last_heartbeat_at, r.swarm_by,
                                    {reads.HEALTH} as health, {reads.ALLOWS} as allows from runs r
                                        where r.project_id = %s and r.swarm = %s
                             order by coalesce(r.last_event_at, r.started_at) desc, r.id limit %s""",
            (pid, id, RUNS + 1),
        ).fetchall()
        more, runs = len(runs) > RUNS, runs[:RUNS]
        ids = [r["id"] for r in runs]
        agents = c.execute(
            """select run_id, id, name, role, model, harness, kind, parent_id, task, spawned_by, first_seen, last_seen
                              from agents
                              where project_id = %s and run_id = any(%s)
                                  order by parent_id is not null, last_seen desc, id limit %s""",
            (pid, ids, AGENTS + 1),
        ).fetchall()
        more, agents = more or len(agents) > AGENTS, agents[:AGENTS]
        # a session that did nothing yet since its watch started is on the map too, so that it can be written to
        have = {a["run_id"] for a in agents}
        agents += [
            {
                "run_id": r["id"],
                "id": "main",
                "name": r["name"],
                "role": "agent",
                "model": None,
                "harness": (r["config"] or {}).get("harness"),
                "kind": None,
                "parent_id": None,
                "task": None,
                "spawned_by": None,
                "first_seen": r["started_at"],
                "last_seen": r["last_heartbeat_at"] or r["started_at"],
            }
            for r in runs
            if r["id"] not in have and r["last_heartbeat_at"] and not r["ended_at"]
        ][: max(0, AGENTS - len(agents))]
        did = {
            (a.pop("run_id"), a.pop("agent_id")): a
            for a in c.execute(
                """select run_id, agent_id, count(*) as events,
                    count(*) filter (where kind = 'tool_call') as tool_calls,
                      count(*) filter (where kind = 'tool_result' and payload->'is_error' = 'true'::jsonb) as failed
               from events where project_id = %s and run_id = any(%s) group by run_id, agent_id""",
                (pid, ids),
            ).fetchall()
        }
        used = {
            (u.pop("run_id"), u.pop("agent_id")): u
            for u in reads.usage(c, pid, {"run_id": "run_id", "agent_id": "agent_id"}, "and run_id = any(%s)", (ids,))
        }
        sent = c.execute(
            """select run_id, agent_id, ts, kind, host, session, via, evidence, failed from edges
                            where project_id = %s and run_id = any(%s) order by ts desc, id limit %s""",
            (pid, ids, EDGES + 1),
        ).fetchall()
        exact = c.execute(
            """select run_id, ts, from_agent, to_agent, kind, store, key, version, evidence, receipt, refused, command
                             from exact_edges
                             where project_id = %s and run_id = any(%s) order by ts desc, id limit %s""",
            (pid, ids, EDGES + 1),
        ).fetchall()
        prompts = c.execute(
            """select run_id, agent_id, id, ts, left(payload->>'text', 300) as text,
                               case when payload->>'via' = 'peer' then left(payload->>'from', 200) end as peer
                               from events
                               where project_id = %s and run_id = any(%s) and kind = 'message'
                                   and (payload->>'from' = 'operator' or payload->>'via' = 'peer')
                                 and payload->'meta' is distinct from 'true'::jsonb order by ts desc, id limit %s""",
            (pid, ids, EDGES + 1),
        ).fetchall()
        written = c.execute(
            f"""select m.id, m.received_at as ts, m.from_run, m.to_run, m.reason, m.receipt,
                                      case when m.status is null
                                          and (m.expires_at <= now()
                                          or {connections.STATE} not in {connections.LIVE}) then 'undelivered'
                                          else m.status end as status
                               from {connections.JOINED} join agent_messages m on x.project_id = m.project_id
                                   and x.id = m.connection
                               where m.project_id = %s and (m.from_run = any(%s) or m.to_run = any(%s))
                                   order by m.received_at desc, m.id limit %s""",
            (pid, ids, ids, EDGES + 1),
        ).fetchall()
        joined = connections.of_runs(c, pid, ids)
        more = more or max(len(sent), len(prompts), len(exact), len(written)) > EDGES
        calls = [a["spawned_by"] for a in agents if a["spawned_by"]]
        spawns = (
            {
                (e["run_id"], e["call_id"]): e["id"]
                for e in c.execute(
                    """select run_id, id, payload->>'call_id' as call_id from events
               where project_id = %s and run_id = any(%s) and kind = 'tool_call' and payload->>'call_id' = any(%s)""",
                    (pid, ids, calls),
                ).fetchall()
            }
            if calls
            else {}
        )
        reported = {
            r["run_id"]: r
            for r in c.execute(
                """select run_id, count(*) as uses, max(ts) as last from edges
                                                         where project_id = %s and run_id = any(%s) group by run_id""",
                (pid, ids),
            ).fetchall()
        }
        edges, lost, nowhere = network(
            runs, agents, sent[:EDGES], prompts[:EDGES], spawns, exact[:EDGES], written[:EDGES], joined
        )
        wanted = [x for e in edges for v in e["evidence"] for x in (v["event"], v.get("receipt")) if x]
        seqs = (
            {
                (e["run_id"], e["id"]): e["seq"]
                for e in c.execute(
                    "select run_id, id, seq from events where project_id = %s and id = any(%s)", (pid, wanted)
                ).fetchall()
            }
            if wanted
            else {}
        )
        moves = c.execute(
            """select actor, op, target, detail - 'api_key' as detail, at from audit where project_id = %s
                             and ((op = 'run:swarm' and (detail->>'to' = %s or detail->>'from' = %s))
                                 or (op = 'swarm:name' and target->>'swarm' = %s))
                             order by id desc limit 20""",
            (pid, id, id, id),
        ).fetchall()
    for e in edges:
        for v in e["evidence"]:
            v["seq"] = seqs.get((v["run"], v.pop("event")))
            if "receipt" in v:
                v["receipt_seq"] = seqs.get((v["receipt_run"], v.pop("receipt")))
    none = {"calls": 0, **{k: 0 for k in reads.TOKENS}, **reads.FREE}
    idle = {"events": 0, "tool_calls": 0, "failed": 0}
    total = {k: sum(u[k] for u in used.values()) for k in none}
    real = {r["id"] for r in runs if r["mode"] == "live"}
    # the part of cost_usd in dry runs and replays
    total["not_spent_usd"] = sum(u["cost_usd"] for (run, _), u in used.items() if run not in real)
    kinds = {r["id"]: (r["config"] or {}).get("kind") for r in runs}
    # as in the list: its newest run says, monitors aside
    s["asset"] = next((kinds[r["id"]] == "asset" for r in runs if kinds[r["id"]] != "monitor"), False)
    return {
        "swarm": s,
        "runs": [
            {
                **r,
                "config": {
                    k: v for k, v in (r["config"] or {}).items() if k in ("host", "cwd", "git_branch", "heartbeat_from")
                },
                "monitor": kinds[r["id"]] == "monitor",
                "uses": reported.get(r["id"], {}).get("uses", 0),
                "last_use_at": reported.get(r["id"], {}).get("last"),
            }
            for r in runs
        ],
        "nodes": [
            {
                **a,
                "node": f"{a['run_id']}|{a['id']}",
                "usage": used.get((a["run_id"], a["id"]), none),
                **did.get((a["run_id"], a["id"]), idle),
            }
            for a in agents
        ],
        "edges": edges,
        "unplaced": {**lost, "where": nowhere},
        "connections": joined,
        "moves": moves,
        "more": more,
        "prices_as_of": prices.AS_OF,
        "totals": {
            **total,
            **{k: sum(d[k] for d in did.values()) for k in idle},
            "runs": len(runs),
            "agents": len(agents),
            "silent": sum(r["health"] == "disconnected" for r in runs),
        },
    }


@router.get("/v1/swarm/activity")
def activity(
    id: str = Query(min_length=1, max_length=200),
    project: Optional[str] = None,
    points: int = Query(120, ge=10, le=200),
    range: Literal["all", "hour", "day", "week", "auto"] = "all",
    behavior: bool = False,
    ctx: Ctx = Depends(need("read")),
):
    """What each agent of a swarm did in each of at most `points` equal steps, and how many messages went along each
    channel. For a timeline over all its runs, also of a swarm that has no rounds. `k` counts the steps from `start`;
    steps in which nothing happened are left out.
    `range` ends at the last event. What came before it is added up in `before`, so that sums up to a moment stay right.
    With `behavior`, also what behavior.py counts, each turn in the step in which it began."""
    pid = project_of(ctx, project)
    if "\x00" in id:
        raise HTTPException(404, "no such swarm")
    with db.tenant(ctx.org_id) as c:
        if not c.execute("select 1 from swarms where project_id = %s and id = %s", (pid, id)).fetchone():
            raise HTTPException(404, "no such swarm")
        ids = [
            r["id"]
            for r in c.execute(
                """select id from runs where project_id = %s and swarm = %s
                                             order by coalesce(last_event_at, started_at) desc, id limit %s""",
                (pid, id, RUNS + 1),
            ).fetchall()
        ]
        more, ids = len(ids) > RUNS, ids[:RUNS]
        none = {
            "start": None,
            "end": None,
            "step_seconds": None,
            "agents": [],
            "steps": [],
            "links": [],
            "messages": [],
            "folded": 0,
            "more": more,
            "prices_as_of": prices.AS_OF,
            "range": "all",
            "begun": None,
            "before": {"agents": [], "links": [], "messages": 0},
            **({"behavior": None, "behavior_reason": "no events"} if behavior else {}),
        }
        span = c.execute(
            "select min(ts) as lo, max(ts) as hi from events where project_id = %s and run_id = any(%s)", (pid, ids)
        ).fetchone()
        if not span["lo"]:
            return none

        def length(lo):  # more agents, longer steps: otherwise most rows would be read only to be added up
            many = c.execute(
                "select count(*) as n from agents where project_id = %s and run_id = any(%s) and last_seen >= %s",
                (pid, ids, lo),
            ).fetchone()["n"]
            most = min(points, max(10, ROWS // max(1, many)))
            return next((s for s in STEPS if (span["hi"] - lo).total_seconds() / s <= most - 1), STEPS[-1])

        step = length(span["lo"]) if range in ("all", "auto") else 0
        if range == "auto":
            range = "all" if step <= FINE else "day"
        at, first = "floor(date_part('epoch', ts) / {})::bigint", None
        if range != "all":
            lo = max(span["lo"], span["hi"] - timedelta(seconds=RANGES[range]))
            step = length(lo)
            first = int(lo.timestamp() // step)
            # everything before the range is one step, which is taken out again below
            at = f"greatest({at}, {first - 1})"
        at = at.format(step)
        c.execute("set local work_mem = '32MB'")
        rows = c.execute(
            f"""select {at} as t, run_id, agent_id, count(*) as events,
                             count(*) filter (where kind = 'tool_call') as tool_calls,
                                    count(*) filter (where kind = 'tool_result'
                                        and payload->'is_error' = 'true'::jsonb) as failed
                             from events where project_id = %s and run_id = any(%s) group by 1, 2, 3""",
            (pid, ids),
        ).fetchall()
        used = reads.usage(
            c, pid, {"t": at, "run_id": "run_id", "agent_id": "agent_id"}, "and run_id = any(%s)", (ids,)
        )
        sent = c.execute(
            f"""select {at} as t, run_id, from_agent as a, to_agent as b, count(*) as n, count(command) as injected
                             from exact_edges
                             where project_id = %s and run_id = any(%s) and kind = 'messages' group by 1, 2, 3, 4
                                 order by 1 desc, 2, 3, 4 limit %s""",
            (pid, ids, ROWS + 1),
        ).fetchall()
        wrote = c.execute(
            f"""select {at.replace("ts", "received_at", 1)} as t, from_run, to_run, count(*) as n from agent_messages
                              where project_id = %s and from_run = any(%s) and to_run = any(%s) group by 1, 2, 3
                                  order by 1 desc, 2, 3 limit %s""",
            (pid, ids, ids, ROWS + 1),
        ).fetchall()
        main = (
            {
                r["run_id"]: r["id"]
                for r in c.execute(
                    """select distinct on (run_id) run_id, id from agents where project_id = %s and run_id = any(%s)
                                                           order by run_id, parent_id is not null, first_seen, id""",
                    (pid, ids),
                ).fetchall()
            }
            if wrote
            else {}
        )
        # what agents sent to others: as a broker reported it, without what it refused or a person sent, or as a watched
        # session's own calls show it
        spoke = c.execute(
            f"""select t, sum(n)::bigint as n from (
                                 select {at} as t, count(*) as n from exact_edges where project_id = %s
                                     and run_id = any(%s) and kind = 'messages' and refused is null and command is null
                                     group by 1
                                 union all select {at}, count(*) from edges where project_id = %s and run_id = any(%s)
                                     and kind = 'messages' and failed is not true group by 1) x group by 1
                                     order by 1""",
            (pid, ids, pid, ids),
        ).fetchall()
        counted = counts.answer(c, pid, ids, lambda run, n, t: int(t.timestamp() // step)) if behavior else None
    # events, tool calls, failed calls, tokens written, tokens read with the cache, cost, model calls
    cells = defaultdict(lambda: [0] * 7)
    node = lambda r: f"{r['run_id']}|{r['agent_id']}" if r["agent_id"] is not None else None
    for r in rows:
        x = cells[r["t"], node(r)]  # added, not set: what has no agent comes once for each run
        x[:3] = [a + b for a, b in zip(x, (r["events"], r["tool_calls"], r["failed"]))]
    for u in used:  # also calls that only the gateway knows of
        x = cells[u["t"], node(u)]
        x[3:] = (
            x[3] + u["output_tokens"],
            x[4] + u["input_tokens"] + u["cache_read_tokens"] + u["cache_write_tokens"],
            x[5] + u["cost_usd"],
            x[6] + u["calls"],
        )
    early = {n: cells.pop((t, n)) for t, n in list(cells) if first is not None and t < first}
    busy, kept, total = Counter(n for _, n in cells if n), [], 0
    busy.update({n: 0 for n in early if n})  # one that was only there before the range is in it too, as a quiet one
    for n, steps in sorted(busy.items(), key=lambda x: (-x[1], x[0])):
        if len(kept) < AGENTS and total + steps <= ROWS:
            kept.append(n)
            total += steps
    index, out = {n: i for i, n in enumerate(kept)}, defaultdict(lambda: [0] * 7)
    if first is None:
        first = min(int(span["lo"].timestamp() // step), *(t for t, _ in cells))
    opening = defaultdict(lambda: [0] * 7)
    for n, x in early.items():
        opening[index.get(n)] = [a + b for a, b in zip(opening[index.get(n)], x)]
    way = lambda r: (
        (f"{r['run_id']}|{r['a']}", f"{r['run_id']}|{r['b']}", r["n"], r["injected"])
        if "a" in r
        else (
            f"{r['from_run']}|{main.get(r['from_run'], 'main')}",
            f"{r['to_run']}|{main.get(r['to_run'], 'main')}",
            r["n"],
            0,
        )
    )
    sent, spoke = sorted([*sent, *wrote], key=lambda r: -r["t"]), [*spoke, *wrote]
    spoke = (
        [{"t": t, "n": sum(r["n"] for r in spoke if r["t"] == t)} for t in sorted({r["t"] for r in spoke})]
        if wrote
        else spoke
    )
    flat = lambda x: [*x[:5], round(x[5], 6), x[6]]
    for (t, n), x in cells.items():
        y = out[t - first, index.get(n)]
        y[:] = [a + b for a, b in zip(y, x)]
    return {
        **none,
        "start": datetime.fromtimestamp(first * step, timezone.utc),
        "end": span["hi"],
        "step_seconds": step,
        "agents": kept,
        "folded": len(busy) - len(kept),
        "range": range,
        "begun": span["lo"],
        "steps": [
            [k, a, *flat(x)] for (k, a), x in sorted(out.items(), key=lambda x: (x[0][0], x[0][1] is None, x[0][1]))
        ],
        "links": [[max(0, r["t"] - first), *way(r)] for r in sent[:ROWS][::-1] if r["t"] >= first or range == "all"],
        "messages": [[max(0, r["t"] - first), r["n"]] for r in spoke if r["t"] >= first or range == "all"],
        "more": more or len(sent) > ROWS,
        "before": {
            "agents": [[a, *flat(x)] for a, x in sorted(opening.items(), key=lambda x: (x[0] is None, x[0]))],
            "links": [list(way(r)) for r in sent[:ROWS] if r["t"] < first and range != "all"],
            "messages": sum(r["n"] for r in spoke if r["t"] < first and range != "all"),
        },
        **(counts.since(counted, first) if behavior else {}),
    }
