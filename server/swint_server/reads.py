"""Read endpoints behind the console's run pages: usage and cost over time, tool calls with their results."""

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from . import db, prices
from .auth import Ctx, need, project_of
from .body import Shallow
from .db import clean

router = APIRouter(route_class=Shallow)

MAX_SEQ = 2**63 - 1
# of payloads in one page of events. An event may have almost 4 MiB, so 1,000 of them could be gigabytes
PAGE_BYTES = 8 * 1024 * 1024
TOKENS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cache_write_1h_tokens",
    "web_searches",
)
FREE = {
    "cost_usd": 0.0,
    "unpriced_calls": 0,
    "reported_usd": 0.0,
    "reported_calls": 0,
    "measured_calls": 0,
    "silent_calls": 0,
    "costless_calls": 0,
}
STEPS = [60, 300, 900, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 7 * 86400, 30 * 86400, 365 * 86400]

# Whether a run's watcher is there and its agents are at work. Null once the run has ended, and for a run that never had
# a heartbeat (an import, the Python client, or a watcher from before heartbeats), where silence proves nothing.
HEALTH = """case when r.status <> 'running' or r.last_heartbeat_at is null then null
                 when r.last_heartbeat_at < now() - interval '90 seconds' then 'disconnected'
                 when coalesce(r.last_event_at, r.started_at) < now() - interval '5 minutes' then 'idle'
                 else 'live' end"""


# What the console may do with a watched session. It ends with the watch, which repeats it every 30 seconds: one that
# only reads says nothing.
ALLOWS = "case when r.allows_at >= now() - interval '90 seconds' then r.allows else '{}' end"

# Something watched from outside, such as a public site, and not a swarm of ours: its collector says so in the run's
# config.
ASSET = "coalesce(r.config->>'kind' = 'asset', false)"
# What swint itself, or another watcher, says about a swarm or an asset, in a run of its own beside theirs. It decides
# nothing about what they are.
MONITOR = "coalesce(r.config->>'kind' = 'monitor', false)"
# A session that still goes on, as the console has it: running, and live or idle by its heartbeats; without heartbeats,
# an event in the last 5 minutes
OPEN = f"""(r.status = 'running' and (({HEALTH}) in ('live', 'idle') or (r.last_heartbeat_at is null
             and coalesce(r.last_event_at, r.started_at) >= now() - interval '5 minutes')))"""


def number(key):
    """A count from an untrusted payload: anything but a sane number is 0."""
    return (
        f"case when jsonb_typeof(payload->'{key}') = 'number' "
        f"then greatest(0, least(1e12, (payload->>'{key}')::numeric)) else 0 end"
    )


# What the provider said a call cost, or null. A cost without that source may be the sender's own sum, so it is not
# used.
REPORTED = """case when payload->>'cost_source' = 'provider' and jsonb_typeof(payload->'cost_usd') = 'number'
                        and (payload->>'cost_usd')::numeric between 0 and 10000
                   then (payload->>'cost_usd')::numeric end"""

# Every model call, once: what a runner's gateway measured for the runs that have one, and what was sent as an event for
# all others.
CALLS = f"""select * from (
            select project_id, run_id, agent_id, ts, {REPORTED} as reported, false as measured,
                left(payload->>'model', 128) as model, payload->>'speed' = 'fast' as fast,
                   payload->>'geo' = 'us' as us, {", ".join(f"{number(k)} as {k}" for k in TOKENS)}
            from events where kind = 'model_call'
                and (project_id, run_id) not in (select project_id, run_id from launches where measured)
            union all
            select project_id, run_id, agent_id, ts, cost_usd::numeric, true, model, false, false, input_tokens,
                output_tokens, cache_read_tokens, cache_write_tokens, 0, 0
            from gateway_calls) calls where project_id = %s"""


def usage(c, pid, by, where="", args=()):
    """Model calls added up by the SQL expressions in `by` (name -> expression), with their cost: what the provider
    reported where it did (`reported_usd`, from `reported_calls`), the list price for the rest. `measured_calls` went
    through a runner's gateway, which says itself what they cost; they are among the reported ones.
    `silent_calls` came without any token numbers: some programs don't say. Those of them without a reported cost are
    `costless_calls`, not `unpriced_calls`, and what they cost is unknown, not nothing.
    Rows with a price that depends on the call are added up apart, then folded together."""
    names = ", ".join(f"{e} as {n}" for n, e in by.items())
    rows = c.execute(
        f"""select {names + "," if names else ""} model as _model, coalesce(fast, false) as _fast,
            coalesce(us, false) as _us,
                   {prices.is_long("model", "(input_tokens + cache_read_tokens + cache_write_tokens)")} as _long,
                       {prices.is_later("model", "ts")} as _later,
                   reported is not null as _reported, measured as _measured, {" + ".join(TOKENS)} = 0 as _silent,
                       coalesce(sum(reported), 0) as _usd, count(*) as calls,
                       {", ".join(f"sum({k}) as {k}" for k in TOKENS)}
            from ({CALLS} {where}) m group by {", ".join(str(i + 1) for i in range(len(by) + 8))}""",
        (pid, *args),
    ).fetchall()
    out = {}
    for r in rows:
        key = tuple(r[n] for n in by)
        o = out.setdefault(key, {**{n: r[n] for n in by}, "calls": 0, **{k: 0 for k in TOKENS}, **FREE})
        t = {k: float(r[k]) for k in TOKENS}
        usd = (
            float(r["_usd"])
            if r["_reported"]
            else prices.cost(r["_model"], t, r["_long"], r["_fast"], r["_us"], r["_later"])
        )
        if r["_reported"]:
            o["reported_usd"] += usd
            o["reported_calls"] += r["calls"]
        if r["_silent"]:
            o["silent_calls"] += r["calls"]
        if r["_measured"]:
            o["measured_calls"] += r["calls"]
        o["calls"] += r["calls"]
        for k in TOKENS:
            o[k] += t[k]
        if r["_silent"] and not r["_reported"]:
            o["costless_calls"] += r["calls"]
        elif usd is None:
            o["unpriced_calls"] += r["calls"]
        else:
            o["cost_usd"] += usd
    return list(out.values())


def shorten(payload, most):
    """The payload with every text cut to `most` characters, and the names of the fields where something was cut."""
    cut = set()

    def walk(v, top):
        if isinstance(v, str) and len(v) > most:
            cut.add(top)
            return v[:most]
        if isinstance(v, dict):
            return {k: walk(x, top) for k, x in v.items()}
        return [walk(x, top) for x in v] if isinstance(v, list) else v

    return {k: walk(v, k) for k, v in (payload or {}).items()}, sorted(cut)


def shorten_all(rows, most):
    """The same for events, if `most` is given. Each then says in `cut` where."""
    if most is not None:
        for r in rows:
            r["payload"], r["cut"] = shorten(r["payload"], most)
    return rows


def capped(query, back=False, limit=None):
    """`query` selects events in the order of a page, with its limit. This keeps the first of them until their payloads
    pass PAGE_BYTES, and one at least. With `limit`, the query should ask for one more than that: the rows then carry
    `seen`, how many it found, which tells whether there is more."""
    way = "desc" if back else "asc"
    most = f" and n <= {int(limit)}" if limit else ""
    return f"""select seq, id, agent_id, ts, kind, parent_id, payload, refs, seen from (
                 select *, sum(octet_length(payload::text)) over (order by seq {way}) - octet_length(payload::text)
                     as before,
                        row_number() over (order by seq {way}) as n, count(*) over () as seen from ({query}) q) q
               where before < {PAGE_BYTES}{most} order by seq {way}"""


def more(rows):
    """Whether `rows` from `capped` with a limit leave events out, and takes `seen` off them."""
    seen = rows[0]["seen"] if rows else 0
    for r in rows:
        del r["seen"]
    return seen > len(rows)


def only(kind, agent):
    """The condition for events of some kinds, as in `output,message`, and of one agent, with its arguments."""
    q, args = "", []
    if kind:
        q, args = " and kind = any(%s)", [kind.split(",")]
    if agent:
        q, args = q + " and agent_id = %s", [*args, agent]
    return q, args


def found(c, pid, run_id):
    r = c.execute(
        "select id, started_at, last_event_at from runs where project_id = %s and id = %s", (pid, run_id)
    ).fetchone()
    if not r:
        raise HTTPException(404, "no such run")
    return r


def utc(t):
    return t if t is None or t.tzinfo else t.replace(tzinfo=timezone.utc)


@router.get("/v1/project")
def project(project: Optional[str] = None, ctx: Ctx = Depends(need("read"))):
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        return c.execute(
            "select id, org_id as workspace, name, capture, created_at from projects where id = %s", (pid,)
        ).fetchone()


@router.get("/v1/usage")
def project_usage(project: Optional[str] = None, days: int = Query(14, ge=1, le=366), ctx: Ctx = Depends(need("read"))):
    """Tokens and cost of the whole project per day (UTC). Days without calls are left out, and so are dry runs
    and replays."""
    pid = project_of(ctx, project)
    since = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    with db.tenant(ctx.org_id) as c:
        rows = usage(
            c,
            pid,
            {"day": "(ts at time zone 'UTC')::date"},
            "and ts >= %s and run_id not in (select id from runs where project_id = %s and mode <> 'live')",
            (since, pid),
        )
    return {"since": since, "days": sorted(rows, key=lambda r: r["day"]), "prices_as_of": prices.AS_OF}


@router.get("/v1/runs/{run_id}/usage")
def run_usage(
    run_id: str,
    project: Optional[str] = None,
    agent: Optional[str] = None,
    points: int = Query(60, ge=10, le=200),
    ctx: Ctx = Depends(need("read")),
):
    """Tokens and cost over time, in at most `points` equal steps, and in total by agent and model."""
    pid = project_of(ctx, project)
    where, args = "and run_id = %s", [run_id]
    if agent:
        where += " and agent_id = %s"
        args.append(agent)
    with db.tenant(ctx.org_id) as c:
        found(c, pid, run_id)
        span = c.execute(f"select min(ts) as lo, max(ts) as hi from ({CALLS} {where}) m", (pid, *args)).fetchone()
        if not span["lo"]:
            return {
                "start": None,
                "end": None,
                "step_seconds": None,
                "series": [],
                "agents": [],
                "prices_as_of": prices.AS_OF,
            }
        length = (span["hi"] - span["lo"]).total_seconds()
        step = next((s for s in STEPS if length / s <= points - 1), STEPS[-1])
        series = usage(c, pid, {"t": f"to_timestamp(floor(extract(epoch from ts) / {step}) * {step})"}, where, args)
        agents = usage(c, pid, {"agent_id": "agent_id", "model": "model"}, where, args)
    return {
        "start": span["lo"],
        "end": span["hi"],
        "step_seconds": step,
        "series": sorted(series, key=lambda r: r["t"]),
        "agents": sorted(agents, key=lambda r: -r["cost_usd"]),
        "prices_as_of": prices.AS_OF,
    }


@router.get("/v1/runs/{run_id}/activity")
def activity(
    run_id: str, project: Optional[str] = None, points: int = Query(60, ge=10, le=200), ctx: Ctx = Depends(need("read"))
):
    """What each agent did in each of at most `points` equal steps: events, tool calls, failures, tokens and cost.
    Steps in which an agent did nothing are left out. A failure counts when its result came."""
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        found(c, pid, run_id)
        span = c.execute(
            "select min(ts) as lo, max(ts) as hi from events where project_id = %s and run_id = %s", (pid, run_id)
        ).fetchone()
        if not span["lo"]:
            return {"start": None, "end": None, "step_seconds": None, "steps": [], "prices_as_of": prices.AS_OF}
        length = (span["hi"] - span["lo"]).total_seconds()
        step = next((s for s in STEPS if length / s <= points - 1), STEPS[-1])
        at = f"to_timestamp(floor(extract(epoch from ts) / {step}) * {step})"
        rows = c.execute(
            f"""select {at} as t, agent_id, count(*) as events,
                             count(*) filter (where kind = 'tool_call') as tool_calls,
                                    count(*) filter (where kind = 'tool_result'
                                        and payload->'is_error' = 'true'::jsonb) as failed
                             from events where project_id = %s and run_id = %s group by 1, 2 order by 1, 2""",
            (pid, run_id),
        ).fetchall()
        used = {
            (u["t"], u["agent_id"]): u
            for u in usage(c, pid, {"t": at, "agent_id": "agent_id"}, "and run_id = %s", (run_id,))
        }
    none, still = {"calls": 0, **{k: 0 for k in TOKENS}, **FREE}, {"events": 0, "tool_calls": 0, "failed": 0}
    steps = [{**none, **used.pop((r["t"], r["agent_id"]), {}), **r} for r in rows]
    # calls that only the gateway knows of
    steps = sorted(
        steps + [{**still, **u} for u in used.values()], key=lambda s: (s["t"], s["agent_id"] is None, s["agent_id"])
    )
    return {"start": span["lo"], "end": span["hi"], "step_seconds": step, "steps": steps, "prices_as_of": prices.AS_OF}


# Calls with the first result that names each. Call ids are the agent's own, so only the same run can match.
# Joined as whole sets: row-level security keeps Postgres from looking payload fields up in an index.
def joined(calls, output="null"):
    return f"""with c as materialized (select seq, agent_id, ts, payload, md5(payload->>'call_id') as call from events c
                                       where project_id = %s and run_id = %s and kind = 'tool_call' {calls}),
                    r as materialized (select distinct on (1) md5(payload->>'call_id') as call, seq, ts,
                                              payload->'is_error' = 'true'::jsonb as failed, {output} as output
                                       from events where project_id = %s and run_id = %s and kind = 'tool_result'
                                         and seq > (select min(seq) from c) order by 1, seq)"""


JOIN = "from c left join r on r.call = c.call and r.seq > c.seq"
FAILED = "coalesce(r.failed, false)"
MS = "case when r.ts is not null then greatest(0, round(extract(epoch from r.ts - c.ts) * 1000))::bigint end"


@router.get("/v1/runs/{run_id}/tools")
def tools(
    run_id: str,
    project: Optional[str] = None,
    agent: Optional[str] = Query(None, max_length=128),
    tool: Optional[str] = Query(None, max_length=200),
    failed: bool = False,
    before: Optional[int] = Query(None, ge=0, le=MAX_SEQ),
    limit: int = Query(50, ge=1, le=200),
    ctx: Ctx = Depends(need("read")),
):
    """Tool calls with their results, newest first; pass `next` as `before` for older ones. Inputs and outputs are
    previews, the events hold the whole. The first page also has totals per tool."""
    pid = project_of(ctx, project)
    where, args = "", [pid, run_id]
    if agent:
        where += " and agent_id = %s"
        args.append(agent)
    with db.tenant(ctx.org_id) as c:
        found(c, pid, run_id)
        totals = None
        if before is None:
            totals = c.execute(
                f"""{joined(where)}
                    select left(c.payload->>'tool', 200) as tool, count(*) as calls,
                           count(*) filter (where {FAILED}) as failed,
                           count(*) filter (where r.seq is null) as unanswered,
                           (percentile_cont(0.5) within group (order by {MS}))::bigint as median_ms, max({MS}) as max_ms
                    {JOIN} group by 1 order by 2 desc, 1 limit 200""",
                (*args, pid, run_id),
            ).fetchall()
        if tool:
            where += " and left(payload->>'tool', 200) = %s"
            args.append(tool)
        if before is not None:
            where += " and seq < %s"
            args.append(before)
        if not failed:  # whether a call failed is known only after the join
            where += " order by seq desc limit %s"
            args.append(limit + 1)
        rows = c.execute(
            f"""{joined(where, "left(payload->>'output', 400)")}
                select c.seq, c.agent_id, c.ts, left(c.payload->>'tool', 200) as tool,
                       left(c.payload->>'input', 400) as input,
                       r.seq as result_seq, r.output, {FAILED} as failed, {MS} as duration_ms
                {JOIN} {"where " + FAILED if failed else ""} order by c.seq desc limit %s""",
            (*args, pid, run_id, limit + 1),
        ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return {"calls": rows, "next": rows[-1]["seq"] if more else None, "tools": totals}


@router.get("/v1/runs")
def runs(
    project: Optional[str] = None,
    limit: int = Query(50, ge=1, le=500),
    q: Optional[str] = Query(None, max_length=200),
    swarm: Optional[str] = Query(None, max_length=200),
    status: Optional[str] = Query(None, max_length=32),
    since: Optional[datetime] = None,
    before: Optional[str] = Query(None, max_length=200),
    ctx: Ctx = Depends(need("read")),
):
    """Runs, most recently active first, each with its tokens and cost. `q` looks in names and ids, `since` keeps runs
    active after a time, and `next` passed as `before` gives the next page."""
    pid = project_of(ctx, project)
    where, args = "", [pid]
    if q:
        where += " and (strpos(lower(r.name), lower(%s)) > 0 or strpos(lower(r.id), lower(%s)) > 0)"
        args += [clean(q)] * 2
    for column, value in (("swarm", swarm), ("status", status)):
        if value:
            where += f" and r.{column} = %s"
            args.append(clean(value))
    if since:
        where += " and coalesce(r.last_event_at, r.started_at) >= %s"
        args.append(utc(since))
    if before:
        at, _, rid = before.partition("|")
        try:
            at = utc(datetime.fromisoformat(at))
        except ValueError:
            raise HTTPException(422, "before: pass the `next` of an earlier page") from None
        where += " and (coalesce(r.last_event_at, r.started_at), r.id) < (%s, %s)"
        args += [at, clean(rid)]
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(
            f"""select r.id, r.name, r.swarm,
                (select s.name from swarms s where s.project_id = r.project_id and s.id = r.swarm) as swarm_name,
                (select s.code from swarms s where s.project_id = r.project_id and s.id = r.swarm) as swarm_code,
                r.status, r.mode, r.replay_of, r.started_at, r.last_event_at, r.ended_at, r.last_heartbeat_at,
                {HEALTH} as health, {ALLOWS} as allows, {ASSET} as asset, {MONITOR} as monitor,
                       (select count(*) from agents a where a.project_id = r.project_id and a.run_id = r.id) as agents
                from runs r where r.project_id = %s {where}
                order by coalesce(r.last_event_at, r.started_at) desc, r.id desc limit %s""",
            (*args, limit + 1),
        ).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        used = {
            u.pop("run_id"): u
            for u in usage(c, pid, {"run_id": "run_id"}, "and run_id = any(%s)", ([r["id"] for r in rows],))
        }
    last = rows[-1] if rows else None
    return {
        "runs": [{**r, "usage": used.get(r["id"])} for r in rows],
        "next": f"{(last['last_event_at'] or last['started_at']).isoformat()}|{last['id']}" if more else None,
    }


@router.get("/v1/runs/{run_id}")
def run(run_id: str, project: Optional[str] = None, ctx: Ctx = Depends(need("read"))):
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        r = c.execute(
            f"select r.*, {HEALTH} as health, {ALLOWS} as allows from runs r where project_id = %s and id = %s",
            (pid, run_id),
        ).fetchone()
        if not r:
            raise HTTPException(404, "no such run")
        agents = c.execute(
            "select * from agents where project_id = %s and run_id = %s order by first_seen", (pid, run_id)
        ).fetchall()
        kinds = c.execute(
            "select kind, count(*) as n from events where project_id = %s and run_id = %s group by kind", (pid, run_id)
        ).fetchall()
        activity = c.execute(
            """select agent_id, count(*) as events, count(*) filter (where kind = 'tool_call') as tool_calls,
                      count(*) filter (where kind = 'tool_result' and payload->'is_error' = 'true'::jsonb) as failed
               from events where project_id = %s and run_id = %s group by agent_id""",
            (pid, run_id),
        ).fetchall()
        used = usage(c, pid, {"agent_id": "agent_id", "model": "model"}, "and run_id = %s", (run_id,))
    return {
        "run": r,
        "agents": agents,
        "kinds": {k["kind"]: k["n"] for k in kinds},
        "activity": activity,
        "usage": used,
    }


@router.get("/v1/runs/{run_id}/events")
def events(
    run_id: str,
    project: Optional[str] = None,
    after: int = Query(0, ge=0, le=MAX_SEQ),
    before: Optional[int] = Query(None, ge=0, le=MAX_SEQ),
    latest: bool = False,
    limit: int = Query(200, ge=1, le=1000),
    kind: Optional[str] = None,
    agent: Optional[str] = None,
    at: Optional[datetime] = None,
    text: Optional[int] = Query(None, ge=0, le=100_000),
    ctx: Ctx = Depends(need("read")),
):
    """Events in the order they arrived. `after` pages forward; `latest` gives the newest page and `before`
    the page that ends just before a seq. Pass `next` as `after` to follow a run, `prev` as `before` to go back.
    `kind` takes one kind or several, as in `output,message`. `at` starts from the first event at or after a time.
    `text` cuts every text in a payload to that many characters, and `cut` names the fields where it did.
    A page ends after `limit` events, or sooner once its payloads pass about 8 MiB. `more` says whether there are
    events beyond it in its direction: older ones for `before` and `latest`, newer ones otherwise. So go on while
    `more` is true, not while a page is full."""
    pid = project_of(ctx, project)
    some, args = only(kind, agent)
    q = f"""select seq, id, agent_id, ts, kind, parent_id, payload, refs from events where project_id = %s
        and run_id = %s and seq > %s{some}"""
    args = [pid, run_id, after, *args]
    if at:
        q += """ and seq >= coalesce((select min(seq) from events
                                      where project_id = %s and run_id = %s and ts >= %s), %s)"""
        args += [pid, run_id, utc(at), MAX_SEQ]
    if before is not None:
        q += " and seq < %s"
        args.append(before)
    back = latest or before is not None
    q += f" order by seq {'desc' if back else 'asc'} limit %s"
    args.append(limit + 1)
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(capped(q, back, limit), args).fetchall()
    beyond = more(rows)
    if back:
        rows.reverse()
    shorten_all(rows, text)
    return {
        "events": rows,
        "next": rows[-1]["seq"] if rows else after,
        "prev": rows[0]["seq"] if rows else None,
        "more": beyond,
    }
