"""Ingest: a client sends a run, its agents, events and edges in one batch. Everything in it is untrusted text."""

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import (
    commands,
    connections,
    db,
    deletion,
    messages,
    stream,
    swarms,
)
from .auth import Ctx, need
from .body import Shallow
from .db import clean

router = APIRouter(route_class=Shallow)
KINDS = (
    "model_call",
    "tool_call",
    "tool_result",
    "message",
    "memory_write",
    "memory_read",
    "output",
    "state",
    "observation",
    "metric",
    "annotation",
    "action_receipt",
)
ULID = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")  # 128 bits: a first digit above 7 would be more
RUN_ID = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")

CLIENT = "0.1.0"  # the newest client (client/swint/__init__.py), so that an older one can say so


class RunIn(BaseModel):
    model_config = ConfigDict(extra="allow")  # kept only to be named in `ignored`, as for the agents and events
    id: str
    name: Optional[str] = Field(None, max_length=200)
    swarm: Optional[str] = Field(None, max_length=200)
    swarm_name: Optional[str] = Field(None, max_length=200)
    config: Optional[Dict[str, Any]] = None
    started_at: Optional[datetime] = None
    mode: Optional[Literal["live", "dry-run", "replay"]] = None  # left out: as it was, and live for a new run
    replay_of: Optional[str] = Field(None, max_length=200)

    @field_validator("id")
    @classmethod
    def _id(cls, v):
        if not RUN_ID.match(v):
            raise ValueError("run id: 1-128 of letters, digits and ._:@-")
        return v


class AgentIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str = Field(..., min_length=1, max_length=128)
    name: Optional[str] = Field(None, max_length=200)
    role: Optional[str] = Field(None, max_length=64)
    model: Optional[str] = Field(None, max_length=128)
    harness: Optional[str] = Field(None, max_length=64)
    kind: Literal["instrumented", "observed"] = "instrumented"
    capabilities: Optional[Dict[str, Any]] = None
    parent_id: Optional[str] = Field(None, max_length=128)  # the agent that started this one
    task: Optional[str] = Field(None, max_length=1000)  # what it was started for
    spawned_by: Optional[str] = Field(None, max_length=200)  # the tool call that started it


class EventIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    ts: datetime
    kind: Literal[KINDS]
    agent_id: Optional[str] = Field(None, max_length=128)
    parent_id: Optional[str] = Field(None, max_length=128)
    payload: Dict[str, Any] = {}
    refs: Optional[Dict[str, Any]] = None

    @field_validator("id")
    @classmethod
    def _id(cls, v):
        if not ULID.match(v):
            raise ValueError("event id must be a ULID")
        return v


class EdgeIn(BaseModel):
    """A use of another agent's session, read by the client from one of the agent's own tool calls."""

    model_config = ConfigDict(extra="forbid")  # an edge between two agents of the run belongs in exact_edges
    id: str
    ts: datetime
    kind: Literal[swarms.KINDS]
    agent_id: Optional[str] = Field(None, max_length=128)
    host: Optional[str] = Field(None, max_length=255)
    session: Optional[str] = Field(None, max_length=255)
    via: Optional[str] = Field(None, max_length=64)
    evidence: Optional[str] = Field(None, max_length=26)
    failed: bool = False
    _id = field_validator("id")(EventIn._id.__func__)


class ExactEdge(BaseModel):
    """What a broker saw pass from one agent of the run to another. A store edge goes from who wrote a version to who
    read it."""

    model_config = ConfigDict(extra="forbid")
    id: str
    ts: datetime
    from_agent: str = Field(alias="from", min_length=1, max_length=128)
    to_agent: str = Field(alias="to", min_length=1, max_length=128)
    kind: Literal[swarms.EXACT]
    store: Optional[str] = Field(None, min_length=1, max_length=128)
    key: Optional[str] = Field(None, max_length=1000)
    version: Optional[str] = Field(None, min_length=1, max_length=128)
    evidence: Optional[str] = Field(None, pattern=ULID.pattern)
    receipt: Optional[str] = Field(None, pattern=ULID.pattern)
    refused: Optional[str] = Field(None, min_length=1, max_length=200)
    # the signed command of a person who sent it in the name of `from`
    command: Optional[str] = Field(None, pattern=ULID.pattern)
    _id = field_validator("id")(EventIn._id.__func__)

    @model_validator(mode="after")
    def _whole(self):
        if self.from_agent == self.to_agent:
            raise ValueError("an edge joins two agents")
        if self.kind == "shares-store":
            if not self.store or not self.version or self.refused:
                raise ValueError(
                    "a store edge names the store and the version that was read; a refused use is only an event"
                )
        elif self.store or self.key is not None or self.version:
            raise ValueError("only a store edge names a store")
        if self.refused and self.receipt:
            raise ValueError("what was refused did not arrive")
        if self.command and (self.kind != "messages" or self.refused):
            raise ValueError("a command sends a message, and what was refused was not sent")
        return self


class Batch(BaseModel):
    model_config = ConfigDict(extra="allow")  # a newer client may send more: the answer names what was ignored
    run: RunIn
    agents: List[AgentIn] = Field(default_factory=list, max_length=500)
    events: List[EventIn] = Field(default_factory=list, max_length=2000)
    edges: List[EdgeIn] = Field(default_factory=list, max_length=2000)
    exact_edges: List[ExactEdge] = Field(default_factory=list, max_length=2000)
    heartbeat: bool = False  # the sender is still watching; kept as a time on the run, not as an event
    # what its person lets the console do; the watch repeats it with each heartbeat
    allows: Optional[List[str]] = Field(None, max_length=50)

    again: bool = False  # this is the whole session from its beginning, as swint said that it was deleted
    # sent with `allows`: what this watch signs its agent's messages with
    watch_key: Optional[str] = Field(None, max_length=2700)
    # which start of a watch this is, so that the operator can end that one (POST /v1/runs/{id}/unwatch)
    watch: Optional[str] = Field(None, pattern=ULID.pattern)

    @field_validator("watch_key")
    @classmethod
    def _key(cls, v):
        if v is not None:
            connections.parse_key(v)
        return v

    @model_validator(mode="before")
    @classmethod
    def _storable(cls, v):
        try:
            return clean(v)
        except RecursionError:
            raise ValueError("nested too deeply") from None


def dropped(b):
    """The fields that a batch sends and swint doesn't know, which it drops: at most 20 names, those of the batch
    first, then `run.x`,
    `agents[].x` and `events[].x`. A newer client can tell from them what this swint left out. Edges with an unknown
    field are refused instead."""
    out = sorted(k[:64] for k in b.model_extra or {})
    for where, items in (("run.", [b.run]), ("agents[].", b.agents), ("events[].", b.events)):
        if len(out) >= 20:
            break
        out += sorted({where + k[:64] for x in items for k in x.model_extra or {}})
    return out[:20]


@router.post("/v1/ingest")
def ingest(b: Batch, ctx: Ctx = Depends(need("ingest"))):
    if not ctx.project_id:
        raise HTTPException(400, "ingest keys must be scoped to a project")
    if b.exact_edges and "broker" not in ctx.scopes:
        raise HTTPException(403, "exact edges need a key with the broker scope")
    ignored = dropped(b)
    if ctx.run:  # a launched run: what it is and how it ended are the runner's to say
        if b.run.id != ctx.run:
            raise HTTPException(403, "this key is for another run")
        b.run = RunIn(id=ctx.run)
    pid, org = ctx.project_id, ctx.org_id
    now = datetime.now(timezone.utc)
    first = min([e.ts for e in b.events], default=now)
    last = max([e.ts for e in b.events], default=None)
    # only the run's own state ends it: with an agent_id it is about that agent, and the others may go on
    ended = [
        e
        for e in b.events
        if not ctx.run
        and e.agent_id is None
        and e.kind == "state"
        and e.payload.get("state") in ("finished", "failed", "stopped")
    ]
    with db.tenant(org) as c:
        # a person deleted it in the console while this watch streamed it: the watch ends, and nothing is written
        if b.watch and not ctx.run and deletion.by_person(c, pid, b.run.id, b.watch):
            return {"accepted": 0, "inserted": 0, "client": CLIENT, "over": True, "deleted": True}
        if b.run.swarm:
            swarms.upsert(c, pid, org, b.run.swarm, b.run.swarm_name)
        mine = deletion.unless_hidden(
            c,
            # a machine's key never gets a run that is there already
            """insert into runs (project_id, id, org_id, name, swarm, config, started_at, last_event_at,
                last_heartbeat_at, mode, replay_of, machine_id)
               values (%s, %s, %s, %s, %s, %s, %s, %s, case when %s then now() end, coalesce(%s, 'live'), %s, %s)
               on conflict (project_id, id) do update set
                 name = coalesce(excluded.name, runs.name), swarm =
                     case when runs.swarm_by is null then coalesce(excluded.swarm, runs.swarm) else runs.swarm end,
                 config = coalesce(excluded.config, runs.config), mode = coalesce(%s, runs.mode),
                     replay_of = coalesce(excluded.replay_of, runs.replay_of),
                 started_at = least(runs.started_at, excluded.started_at),
                 last_event_at = greatest(runs.last_event_at, excluded.last_event_at),
                 last_heartbeat_at = greatest(runs.last_heartbeat_at, excluded.last_heartbeat_at), arrived_at = now()
               where not runs.deleting and (excluded.machine_id is null or runs.machine_id = excluded.machine_id)""",
            (
                pid,
                b.run.id,
                org,
                b.run.name,
                b.run.swarm,
                Jsonb(b.run.config) if b.run.config else None,
                b.run.started_at or first,
                last,
                b.heartbeat,
                b.run.mode,
                b.run.replay_of,
                ctx.machine,
                b.run.mode,
            ),
        )
        deletion.check(c, pid, b.run.id, ctx.machine, b.again)
        if (
            not mine
            or ctx.machine
            and c.execute("select 1 from launches where project_id = %s and run_id = %s", (pid, b.run.id)).fetchone()
        ):
            raise HTTPException(404, "no such run for this machine")
        over = False
        if b.watch and not ctx.run:
            over = (
                c.execute(
                    """update runs set watch_id = %s where project_id = %s and id = %s
                        returning watch_over is not distinct from watch_id as over""",
                    (b.watch, pid, b.run.id),
                ).fetchone()["over"]
                or False
            )
        if b.allows is not None and not ctx.run and not over:  # an ended watch allows nothing, whatever it says
            c.execute(
                """update runs set allows = %s, allows_at = now(), watch_key = coalesce(%s, watch_key)
                    where project_id = %s and id = %s""",
                (sorted(commands.WATCH & set(b.allows)), b.watch_key, pid, b.run.id),
            )
        if ended:
            e = max(ended, key=lambda e: e.ts)
            c.execute(
                "update runs set status = %s, ended_at = %s where project_id = %s and id = %s",
                (e.payload["state"], e.ts, pid, b.run.id),
            )
        seen = {}
        at = [(e.agent_id, e.ts) for e in b.events if e.agent_id]
        for e in b.exact_edges:  # whom a refused one was meant for may not exist
            at += [(e.from_agent, e.ts)] + ([] if e.refused else [(e.to_agent, e.ts)])
        for agent, ts in at:
            lo, hi = seen.get(agent, (ts, ts))
            seen[agent] = (min(lo, ts), max(hi, ts))
        declared = {a.id: a for a in b.agents}
        for aid in set(declared) | set(seen):
            a = declared.get(aid) or AgentIn(id=aid)
            lo, hi = seen.get(aid, (now, now))
            c.execute(
                """insert into agents (project_id, run_id, id, org_id, name, role, model, harness, kind, capabilities,
                    parent_id, task, spawned_by,
                                       first_seen, last_seen)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   on conflict (project_id, run_id, id) do update set
                     name = coalesce(excluded.name, agents.name), role = coalesce(excluded.role, agents.role),
                     model = coalesce(excluded.model, agents.model),
                         harness = coalesce(excluded.harness, agents.harness),
                     capabilities = coalesce(excluded.capabilities, agents.capabilities),
                     parent_id = coalesce(excluded.parent_id, agents.parent_id),
                         task = coalesce(excluded.task, agents.task),
                     spawned_by = coalesce(excluded.spawned_by, agents.spawned_by),
                     first_seen = least(agents.first_seen, excluded.first_seen),
                     last_seen = greatest(agents.last_seen, excluded.last_seen)""",
                (
                    pid,
                    b.run.id,
                    aid,
                    org,
                    a.name,
                    a.role,
                    a.model,
                    a.harness,
                    a.kind,
                    Jsonb(a.capabilities) if a.capabilities else None,
                    a.parent_id,
                    a.task,
                    a.spawned_by,
                    lo,
                    hi,
                ),
            )
        inserted = 0
        if b.events:
            with c.cursor() as cur:
                cur.executemany(
                    """insert into events (project_id, id, org_id, run_id, agent_id, ts, kind, parent_id, payload, refs)
                       values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (project_id, id) do nothing""",
                    [
                        (
                            pid,
                            e.id,
                            org,
                            b.run.id,
                            e.agent_id,
                            e.ts,
                            e.kind,
                            e.parent_id,
                            Jsonb(e.payload),
                            Jsonb(e.refs) if e.refs else None,
                        )
                        for e in b.events
                    ],
                )
                inserted = cur.rowcount
            connections.receipts(c, pid, b.run.id, b.events)
            if inserted:
                stream.notify(c, pid, b.run.id)
        if b.edges:
            with c.cursor() as cur:
                cur.executemany(
                    """insert into edges (project_id, id, org_id, run_id, agent_id, ts, kind, host, session, via,
                                   evidence, failed)
                                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                       on conflict (project_id, id) do nothing""",
                    [
                        (
                            pid,
                            e.id,
                            org,
                            b.run.id,
                            e.agent_id,
                            e.ts,
                            e.kind,
                            e.host,
                            e.session,
                            e.via,
                            e.evidence,
                            e.failed,
                        )
                        for e in b.edges
                    ],
                )
        if b.exact_edges:
            messages.injected(c, pid, b.run.id, b.exact_edges)
            with c.cursor() as cur:
                cur.executemany(
                    """insert into exact_edges (project_id, id, org_id, run_id, ts,
                                   from_agent, to_agent, kind, store, key, version, evidence, receipt, refused, command)
                                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                       on conflict do nothing""",
                    [
                        (
                            pid,
                            e.id,
                            org,
                            b.run.id,
                            e.ts,
                            e.from_agent,
                            e.to_agent,
                            e.kind,
                            e.store,
                            e.key,
                            e.version,
                            e.evidence,
                            e.receipt,
                            e.refused,
                            e.command,
                        )
                        for e in b.exact_edges
                    ],
                )
    more = {"ignored": ignored} if ignored else {}
    if over:
        more["over"] = True  # the operator ended this watch: it stops
    return {"accepted": len(b.events), "inserted": inserted, "client": CLIENT, **more}
