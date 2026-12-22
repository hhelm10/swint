"""Runners (docs/runner.md): `swint runner`, on its owner's machine, says what it can run, takes the launches meant for
it, and reports how they go. The console reads the list of runners and their templates here. Launches themselves are
in launches.py.

Nothing here is trusted by the runner, which checks every command itself. The checks here keep junk out and the record
straight."""

import base64
import hashlib
from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import db, stream, swarms
from .auth import Ctx, need, new_key, project_key, project_of
from .body import Shallow
from .db import clean
from .signed import page

SILENT = 60  # seconds without a heartbeat; the runner sends one every 15
KEY_AFTER = 10  # minutes a run key outlives the run's own limit
RUN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"  # it names a folder on the runner's machine
NAME = r"^[a-z0-9]+(-[a-z0-9]+)*$"
SHA256 = r"^[0-9a-f]{64}$"
OVER = ("finished", "stopped", "failed", "refused")
STEPS = {
    "requested": ("accepted", "refused", "stopped", "failed"),
    "accepted": ("running",) + OVER,
    "running": ("finished", "stopped", "failed"),
}
router = APIRouter(route_class=Shallow)

Amount = Annotated[float, Field(gt=0, lt=1e9, allow_inf_nan=False)]
Spent = Annotated[float, Field(ge=0, lt=1e9, allow_inf_nan=False)]
RunId = Annotated[str, Path(pattern=RUN)]


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


# ---------- for the runner


class Template(Strict):
    id: str = Field(max_length=64, pattern=NAME)
    version: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    sha256: str = Field(pattern=SHA256)
    text: str = Field(max_length=512 * 1024)
    live: bool
    max_usd: Amount
    max_minutes: Amount
    change: Dict[str, Any] = Field(max_length=200)
    gateway: bool = False  # its model calls go through the runner, which measures what they cost

    @model_validator(mode="after")
    def _same(self):
        try:
            same = "\x00" not in self.text and hashlib.sha256(self.text.encode()).hexdigest() == self.sha256
        except UnicodeEncodeError:
            same = False
        if not same:
            raise ValueError("sha256 is not that of text")
        return self


class Price(Strict):
    input: Amount
    output: Amount
    max_output: Optional[int] = Field(None, ge=1, le=10**9)  # tokens: the longest answer the model can write


class Designs(Strict):
    """What a design may use on that machine. The console offers this; the runner is who holds to it."""

    live: bool
    max_usd: Amount
    max_minutes: Amount
    max_agents: int = Field(ge=1, le=500)
    harnesses: List[Annotated[str, Field(max_length=64, pattern=NAME)]] = Field(max_length=50)
    sources: List[Annotated[str, Field(max_length=64, pattern=NAME)]] = Field(max_length=50)
    connections: List[Annotated[str, Field(max_length=64, pattern=NAME)]] = Field(max_length=50)
    # for each connection with a key there, whose it is. An earlier runner does not say
    providers: Optional[
        Dict[Annotated[str, Field(max_length=64, pattern=NAME)], Annotated[str, Field(max_length=64, pattern=NAME)]]
    ] = Field(None, max_length=50)
    # what a type may let the operator do
    operator: List[Annotated[str, Field(max_length=32, pattern=NAME)]] = Field(default=[], max_length=20)
    models: Dict[Annotated[str, Field(max_length=300)], Price] = Field(max_length=200)
    gateway: bool = False
    task: bool = False  # it gives agents their task as a first message. An earlier runner refuses a design that has one


class About(Strict):
    name: str = Field(max_length=64, pattern=NAME)
    protocol: int = Field(ge=1, le=1000)
    trust_console_launches: bool
    max_running: int = Field(ge=1, le=100)
    max_usd_per_day: Amount
    templates: List[Template] = Field(max_length=50)
    designs: Optional[Designs] = None
    allow_inject: bool = False  # may the operator send a message as one agent to another there?
    # for whose models there is a key on the machine. Never more than the names
    providers: Optional[List[Annotated[str, Field(max_length=64, pattern=NAME)]]] = Field(None, max_length=50)
    # for whom its owner takes keys that swint stores
    stored_keys: Optional[List[Annotated[str, Field(max_length=64, pattern=NAME)]]] = Field(None, max_length=50)
    # what such a key is sealed for
    seal_key: Optional[str] = Field(None, max_length=1700, pattern=r"^swint-runner-v1-public:[A-Za-z0-9+/]+={0,2}$")
    stored_connections: Optional[
        Dict[Annotated[str, Field(max_length=64, pattern=NAME)], Annotated[str, Field(max_length=64, pattern=NAME)]]
    ] = Field(None, max_length=50)
    """What a design there calls the connections that such a key may serve, and whose they are."""
    batches: bool = False  # and along several edges at once, as one?

    @field_validator("templates")
    @classmethod
    def _ids(cls, v):
        if len({t.id for t in v}) < len(v):
            raise ValueError("two templates have the same id")
        return v


class Running(Strict):
    run: str = Field(pattern=RUN)
    spent: Spent
    estimated: bool


class Beat(Strict):
    runs: List[Running] = Field(max_length=100)


class State(Strict):
    state: Literal["accepted", "running", "finished", "stopped", "failed", "refused"]
    why: Optional[str] = Field(None, max_length=1000)
    spent: Spent = 0
    estimated: bool = False
    measured: bool = False  # by the runner's gateway, not told by the program
    spec: Optional[Dict[str, Any]] = None
    takes: List[Annotated[str, Field(max_length=32, pattern=NAME)]] = Field(default=[], max_length=20)


def mine(c, pid, ctx):
    r = c.execute("select name from runners where project_id = %s and key_id = %s", (pid, ctx.key_id)).fetchone()
    if not r:
        raise HTTPException(409, "register this runner first")
    return r["name"]


def launch_of(c, pid, ctx, run):
    """The launch, locked, if it is for this runner. Otherwise it might as well not exist."""
    r = c.execute(
        "select * from launches where project_id = %s and run_id = %s and runner = %s for update",
        (pid, run, mine(c, pid, ctx)),
    ).fetchone()
    if not r:
        raise HTTPException(404, "no such launch for this runner")
    return r


@router.put("/v1/runner")
def register(a: About, ctx: Ctx = Depends(need("runner"))):
    """A runner says what it can run. Sending it again replaces that."""

    pid = project_key(ctx)
    about = a.model_dump(exclude_none=True)
    about = {**clean({**about, "templates": [{**t, "text": ""} for t in about["templates"]]})}
    for t, sent in zip(about["templates"], a.templates):
        t["text"] = sent.text  # exactly as it was hashed
    with db.tenant(ctx.org_id) as c:
        c.execute("select pg_advisory_xact_lock(7236404, hashtext(%s))", (pid,))
        rows = c.execute(
            """select name, key_id::text as key_id, swint_key_works(key_id) as works from runners where project_id = %s
                and (name = %s or key_id = %s)""",
            (pid, a.name, ctx.key_id),
        ).fetchall()
        if any(r["name"] != a.name for r in rows):
            raise HTTPException(409, "this key already belongs to a runner with another name")
        if any(r["key_id"] != ctx.key_id and r["works"] for r in rows):
            raise HTTPException(409, "another key uses this name")
        c.execute(
            """insert into runners (project_id, name, org_id, key_id, about) values (%s, %s, %s, %s, %s)
                     on conflict (project_id, name) do update
                         set key_id = excluded.key_id, about = excluded.about, registered_at = now(),
                         seen_at = now()""",
            (pid, a.name, ctx.org_id, ctx.key_id, Jsonb(about)),
        )
        if not rows or rows[0]["key_id"] != ctx.key_id:
            c.execute(
                """insert into audit (org_id, project_id, actor, op, target, detail)
                    values (%s, %s, %s, 'runner:register', %s, %s)""",
                (
                    ctx.org_id,
                    pid,
                    f"runner:{a.name}",
                    Jsonb({"runner": a.name}),
                    Jsonb({"api_key": ctx.key_id, "instead_of": rows[0]["key_id"] if rows else None}),
                ),
            )
    return {"name": a.name}


@router.post("/v1/runner/heartbeat")
def heartbeat(b: Beat, ctx: Ctx = Depends(need("runner"))):
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        name = mine(c, pid, ctx)
        c.execute("update runners set seen_at = now() where project_id = %s and name = %s", (pid, name))
        for r in sorted(b.runs, key=lambda r: r.run):
            if c.execute(
                """update launches set spent = greatest(spent, %s), estimated = estimated or %s
                            where project_id = %s and run_id = %s and runner = %s and state in ('accepted', 'running')
                                returning 1""",
                (r.spent, r.estimated, pid, r.run, name),
            ).fetchone():
                c.execute(
                    "update runs set last_heartbeat_at = now(), arrived_at = now() where project_id = %s and id = %s",
                    (pid, r.run),
                )
    return {"ok": True}


@router.get("/v1/runner/commands")
def commands_for(after: int = Query(0, ge=0, le=2**63 - 1), ctx: Ctx = Depends(need("runner"))):
    """Launches for this runner, and decisions and stops for its runs. Like GET /v1/commands."""
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(
            *page(
                """select c.seq, 2 as v, c.key_id as key, c.payload, c.sigs from commands c
                            where c.project_id = %s and c.seq > %s and c.expires_at > now()
                                and (c.run_id = '*' and c.op = 'stop'
                                or c.op in ('launch', 'decide', 'stop', 'message', 'inject')
                              and exists (select 1 from launches l where l.project_id = c.project_id
                                  and l.run_id = c.run_id and l.runner = %s))""",
                (pid, after, mine(c, pid, ctx)),
            )
        ).fetchall()
    return {
        "commands": [{k: r[k] for k in ("v", "key", "payload", "sigs")} for r in rows],
        "next": rows[-1]["seq"] if rows else after,
    }


@router.get("/v1/runner/designs/{sha256}")
def design_for(sha256: Annotated[str, Path(pattern=SHA256)], ctx: Ctx = Depends(need("runner"))):
    """The text of a design that was launched on this runner."""
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        r = c.execute(
            """select text from designs d where project_id = %s and sha256 = %s
                         and exists (select 1 from launches l where l.project_id = d.project_id
                             and l.design_sha256 = d.sha256 and l.runner = %s)""",
            (pid, sha256, mine(c, pid, ctx)),
        ).fetchone()
    if not r:
        raise HTTPException(404, "no such design for this runner")
    return r


@router.post("/v1/runner/runs/{run}/key")
def run_key(run: RunId, ctx: Ctx = Depends(need("runner"))):
    """A key that may report events and exact edges for this run only. Given once, and it ends with the run."""
    pid = project_key(ctx)
    k, prefix, h = new_key("r")
    with db.tenant(ctx.org_id) as c:
        if launch_of(c, pid, ctx, run)["state"] != "accepted":
            raise HTTPException(409, "a key is for a run that was just accepted")
        if not c.execute(
            """insert into run_keys (project_id, run_id, org_id, prefix, hash, expires_at)
                            select project_id, run_id, org_id, %s, %s,
                                now() + make_interval(mins => least(minutes, 1e6)::int + %s) from launches
                                where project_id = %s and run_id = %s
                            on conflict (project_id, run_id) do nothing returning run_id""",
            (prefix, h, KEY_AFTER + 1, pid, run),
        ).fetchone():
            raise HTTPException(409, "the key of that run was already given")
    return {"key": k}


@router.post("/v1/runner/runs/{run}/state")
def step(run: RunId, s: State, ctx: Ctx = Depends(need("runner"))):
    """One step forward. The same step twice is harmless; the first report of an end stands."""

    pid, why = project_key(ctx), clean(s.why)
    with db.tenant(ctx.org_id) as c:
        was = launch_of(c, pid, ctx, run)
        if was["state"] == s.state:
            return {"state": s.state, "new": False}
        if s.state not in STEPS.get(was["state"], ()):
            raise HTTPException(409, f"that launch is already {was['state']}")
        if (s.spec is None) == (s.state == "accepted"):
            raise HTTPException(422, "the spec comes with accepted, and only then")
        over = s.state in OVER
        if s.state == "accepted":
            swarms.upsert(c, pid, ctx.org_id, run, was["name"])
            if not c.execute(
                """insert into runs (project_id, id, org_id, name, swarm, config, started_at, last_heartbeat_at, mode)
                                values (%s, %s, %s, %s, %s, %s, now(), now(), %s)
                                on conflict (project_id, id) do nothing returning id""",
                (pid, run, ctx.org_id, was["name"], run, Jsonb(clean(s.spec)), was["mode"]),
            ).fetchone():
                raise HTTPException(409, "that run id is already used")
        c.execute(
            f"""update launches set state = %s, why = %s, spent = greatest(spent, %s), estimated = estimated
                      or %s, measured = measured or %s, takes = case when %s then %s
                      else takes end, {"ended_at" if over else s.state + "_at"} = now()
                      where project_id = %s and run_id = %s""",
            (s.state, why, s.spent, s.estimated, s.measured, s.state == "running", sorted(set(s.takes)), pid, run),
        )
        if over:
            c.execute(
                "update run_keys set ended_at = now() where project_id = %s and run_id = %s and ended_at is null",
                (pid, run),
            )
            c.execute(
                "update runs set status = %s, ended_at = now() where project_id = %s and id = %s and %s",
                # before that, the run was never its own
                ("failed" if s.state == "refused" else s.state, pid, run, was["state"] != "requested"),
            )
        stream.notify(c, pid, run)
    return {"state": s.state, "new": True}


Count = Annotated[int, Field(ge=0, le=10**12)]


class Call(Strict):
    id: str = Field(pattern=r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
    ts: Annotated[datetime, Field(strict=False)]  # JSON has it as text
    agent: Optional[str] = Field(None, min_length=1, max_length=128)
    provider: str = Field(max_length=64, pattern=NAME)
    model: str = Field(min_length=1, max_length=128)
    input_tokens: Count
    output_tokens: Count
    cache_read_tokens: Count
    cache_write_tokens: Count
    cost_usd: Spent
    cost_source: Literal["provider", "estimate"]
    finish_reason: Optional[str] = Field(None, pattern=r"^[A-Za-z_]{1,40}$")
    reasoning_tokens: Optional[Count] = None

    @field_validator("ts")
    @classmethod
    def _zone(cls, v):
        if not v.tzinfo:
            raise ValueError("ts needs a time zone")
        return v


class Calls(Strict):
    calls: List[Call] = Field(min_length=1, max_length=500)


@router.post("/v1/runner/runs/{run}/calls")
def calls(run: str, b: Calls, ctx: Ctx = Depends(need("runner"))):
    """What the runner's gateway measured. A call that came before is kept as it was."""

    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        was = launch_of(c, pid, ctx, run)
        if was["mode"] != "live" or was["state"] in ("requested", "refused"):
            raise HTTPException(409, "that run makes no model calls")
        for x in b.calls:
            c.execute(
                """insert into gateway_calls (project_id, run_id, id, org_id, agent_id, ts, provider, model,
                         input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, cost_source,
                         finish_reason, reasoning_tokens)
                         values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                             on conflict do nothing""",
                (
                    pid,
                    run,
                    x.id,
                    ctx.org_id,
                    clean(x.agent),
                    x.ts,
                    x.provider,
                    clean(x.model),
                    x.input_tokens,
                    x.output_tokens,
                    x.cache_read_tokens,
                    x.cache_write_tokens,
                    x.cost_usd,
                    x.cost_source,
                    x.finish_reason,
                    x.reasoning_tokens,
                ),
            )
        c.execute(
            "update launches set measured = true where project_id = %s and run_id = %s and not measured", (pid, run)
        )
        stream.notify(c, pid, run)
    return {"ok": True}


# ---------- for the console


@router.get("/v1/runners")
def runners(project: Optional[str] = None, ctx: Ctx = Depends(need("read"))):
    """Every runner with its limits and templates, without the templates' text."""
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(
            """select name, about, registered_at, seen_at, seen_at < now() - make_interval(secs => %s) as silent,
                            swint_key_works(key_id) as key_works,
                                   (select count(*) from launches l where l.project_id = r.project_id
                                       and l.runner = r.name and l.state in ('accepted', 'running')) as running
                            from runners r where project_id = %s order by name""",
            (SILENT, project_of(ctx, project)),
        ).fetchall()
    for r in rows:
        about = r.pop("about")
        if about.get("seal_key"):  # only what a person compares
            about["seal_key"] = hashlib.sha256(base64.b64decode(about["seal_key"].partition(":")[2] + "==")).hexdigest()
        r.update(
            {k: v for k, v in about.items() if k != "name"},
            templates=[{k: v for k, v in t.items() if k != "text"} for t in about["templates"]],
        )
    return {"runners": rows}


@router.get("/v1/runners/{name}/templates/{template}")
def template(
    name: str = Path(max_length=64, pattern=NAME),
    template: str = Path(max_length=64, pattern=NAME),
    project: Optional[str] = None,
    ctx: Ctx = Depends(need("read")),
):
    """One template with its text. Whoever launches it signs the hash of this text."""
    with db.tenant(ctx.org_id) as c:
        r = c.execute(
            "select about from runners where project_id = %s and name = %s", (project_of(ctx, project), name)
        ).fetchone()
    for t in r["about"]["templates"] if r else ():
        if t["id"] == template:
            return t
    raise HTTPException(404, "no such template on that runner")
