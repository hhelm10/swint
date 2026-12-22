"""Launches (docs/runner.md): an operator launches a swarm with a signed command, and decides on its alerts and writes
to its agents the same way. Here the args of those commands are read and the launch is recorded; the console lists
launches and stores designs to launch."""

import hashlib
import re
from typing import Annotated, Any, Dict, Literal, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import Field, model_validator

from . import db
from .auth import Ctx, need, project_key, project_of
from .body import Shallow
from .runners import NAME, RUN, SHA256, SILENT, Amount, Strict
from .signed import MAX_MESSAGE

router = APIRouter(route_class=Shallow)


def _check_launch(self):
    """A live run has a spend cap, a dry run has none, and the name can be printed."""
    if not self.name.isprintable() or (self.usd is None) == (self.mode == "live"):
        raise ValueError("a live run has a spend cap, a dry run has none")
    return self


class Launch(Strict):
    """The args of a launch, which the server reads but does not judge."""

    runner: str = Field(max_length=64, pattern=NAME)
    template: str = Field(max_length=64, pattern=NAME)
    template_sha256: str = Field(pattern=SHA256)
    name: str = Field(min_length=1, max_length=200)
    fields: Dict[str, Any]
    change: Dict[str, Any]
    mode: Literal["dry-run", "live"]
    usd: Optional[Amount]
    minutes: Amount

    _whole = model_validator(mode="after")(_check_launch)


class LaunchDesign(Strict):
    """A whole design instead of a template. Its text was stored before, and only the hash is signed."""

    runner: str = Field(max_length=64, pattern=NAME)
    design_sha256: str = Field(pattern=SHA256)
    name: str = Field(min_length=1, max_length=200)
    mode: Literal["dry-run", "live"]
    usd: Optional[Amount]
    minutes: Amount
    _whole = model_validator(mode="after")(_check_launch)


class Decide(Strict):
    alert: str = Field(pattern=r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
    action: Literal["allow", "refuse", "stop", "pause", "message", "reassign"]
    agent: str = Field(min_length=1, max_length=128)
    text: Optional[str] = Field(min_length=1, max_length=MAX_MESSAGE)
    shown: str = Field(pattern=SHA256)

    @model_validator(mode="after")
    def _whole(self):
        if (self.text is None) == (self.action in ("message", "reassign")):
            raise ValueError("a text goes with message and reassign")
        return self


AgentId = Annotated[str, Field(min_length=1, max_length=128)]


class ToAgent(Strict):
    agent: AgentId


class ToType(Strict):
    type: AgentId


class Message(Strict):
    """The operator's own words, for one agent or all of a type (PROTOCOL.md, section 9.5)."""

    to: Union[ToAgent, ToType]
    text: str = Field(min_length=1, max_length=MAX_MESSAGE, pattern=r"\S")


class Inject(Strict):
    """Words that the recipient reads as another agent's."""

    from_agent: AgentId = Field(alias="from")
    to: AgentId
    text: str = Field(min_length=1, max_length=MAX_MESSAGE, pattern=r"\S")
    # shared by the same text sent along several edges at once
    batch: Optional[str] = Field(None, pattern=r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")

    @model_validator(mode="after")
    def _two(self):
        if self.from_agent == self.to:
            raise ValueError("from one agent to another")
        return self


# and how long each may wait
ARGS = {"launch": (Launch, 10 * 60 * 1000), "decide": (Decide, 3600 * 1000), "inject": (Inject, 3600 * 1000)}


def launched(c, pid, cmd):
    """Is this message for a launched run? One for a watched session names no recipient."""
    return (
        "to" in cmd.args
        or c.execute("select 1 from launches where project_id = %s and run_id = %s", (pid, cmd.run)).fetchone()
        is not None
    )


def submitted(c, pid, org, cmd):
    """A new launch or decision, signed and stored in this same transaction."""
    model, life = ARGS.get(cmd.op) or (Message, 3600 * 1000)
    design = cmd.op == "launch" and "design_sha256" in cmd.args
    model = LaunchDesign if design else model
    try:
        args = model.model_validate(cmd.args)
    except ValueError:
        raise HTTPException(422, f"not a valid {cmd.op}") from None
    if not re.match(RUN, cmd.run) or cmd.expires - cmd.issued > life:
        raise HTTPException(422, f"a {cmd.op} is for one run, and waits at most {life // 60000} minutes")
    if cmd.op in ("message", "inject"):
        r = c.execute(
            "select state, takes from launches where project_id = %s and run_id = %s", (pid, cmd.run)
        ).fetchone()
        if not r or r["state"] != "running":
            raise HTTPException(409, "no runner is running that")
        if cmd.op not in r["takes"]:
            raise HTTPException(409, "that run does not take these messages")
        return
    if cmd.op == "decide":
        if not c.execute(
            "select 1 from launches where project_id = %s and run_id = %s and state in ('accepted', 'running')",
            (pid, cmd.run),
        ).fetchone():
            raise HTTPException(409, "no runner is running that")
        return
    r = c.execute("select about from runners where project_id = %s and name = %s", (pid, args.runner)).fetchone()
    if design:
        if not r or not r["about"].get("designs"):
            raise HTTPException(409, "that runner does not take designs")
        if not c.execute(
            "select 1 from designs where project_id = %s and sha256 = %s", (pid, args.design_sha256)
        ).fetchone():
            raise HTTPException(409, "that design is not stored here")
    else:
        t = next((t for t in r["about"]["templates"] if t["id"] == args.template), None) if r else None
        if not t:
            raise HTTPException(409, "that runner does not list that template")
        if t["sha256"] != args.template_sha256:
            raise HTTPException(409, "the template has changed: look at it again")
    if not r["about"]["trust_console_launches"]:
        raise HTTPException(409, "that runner does not take launches from the console")
    if c.execute(
        """select 1 from runs where project_id = %s and id = %s union all select 1 from launches where project_id = %s
            and run_id = %s""",
        (pid, cmd.run) * 2,
    ).fetchone():
        raise HTTPException(409, "that run id is already used")
    c.execute(
        """insert into launches (project_id, run_id, org_id, command_id, runner, template, template_sha256,
                 design_sha256, name, mode, usd, minutes, by, expires_at)
                 values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s))""",
        (
            pid,
            cmd.run,
            org,
            cmd.id,
            args.runner,
            *((None, None, args.design_sha256) if design else (args.template, args.template_sha256, None)),
            args.name,
            args.mode,
            args.usd,
            args.minutes,
            cmd.by,
            cmd.expires / 1000,
        ),
    )


class Text(Strict):
    text: str = Field(min_length=2, max_length=512 * 1024)


@router.post("/v1/designs")
def store(d: Text, ctx: Ctx = Depends(need("control"))):
    """Keeps a design, so that a launch can name it by its hash. It is not judged here: the runner does that."""
    pid = project_key(ctx)
    try:
        raw = d.text.encode()
    except UnicodeEncodeError:
        raw = b""
    if not raw or len(raw) > 512 * 1024 or b"\x00" in raw:
        raise HTTPException(422, "a design is at most 512 KB of text")
    sha = hashlib.sha256(raw).hexdigest()
    with db.tenant(ctx.org_id) as c:
        c.execute(
            "insert into designs (project_id, sha256, org_id, text) values (%s, %s, %s, %s) on conflict do nothing",
            (pid, sha, ctx.org_id, d.text),
        )
    return {"sha256": sha}


@router.get("/v1/designs/{sha256}")
def design(
    sha256: Annotated[str, Path(pattern=SHA256)], project: Optional[str] = None, ctx: Ctx = Depends(need("read"))
):
    """The text of a design that was launched, so that it can be launched again. One that was only stored is not given
    out."""
    with db.tenant(ctx.org_id) as c:
        r = c.execute(
            """select text from designs d where project_id = %s and sha256 = %s
                         and exists (select 1 from launches l where l.project_id = d.project_id
                             and l.design_sha256 = d.sha256)""",
            (project_of(ctx, project), sha256),
        ).fetchone()
    if not r:
        raise HTTPException(404, "no such design")
    return {"text": r["text"]}


@router.get("/v1/launches")
def launches(
    run: Optional[str] = Query(None, pattern=RUN),
    limit: int = Query(50, ge=1, le=200),
    project: Optional[str] = None,
    ctx: Ctx = Depends(need("read")),
):
    """Launches, newest first. `expired` is one that no runner took in time."""
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(
            """select l.run_id as run, l.command_id as command, l.runner, l.template, l.template_sha256,
                            l.design_sha256, l.name, l.mode, l.usd, l.minutes, l.by,
                                   case when l.state = 'requested' and l.expires_at < now() then 'expired'
                                       else l.state end as state, l.why, l.spent, l.estimated, l.measured, l.takes,
                                   l.requested_at, l.expires_at, l.accepted_at, l.running_at, l.ended_at,
                                       r.seen_at as runner_seen_at,
                                       r.seen_at < now() - make_interval(secs => %s) as runner_silent
                            from launches l join runners r on r.project_id = l.project_id and r.name = l.runner
                            where l.project_id = %s and (%s::text is null or l.run_id = %s)
                                order by l.requested_at desc, l.run_id limit %s""",
            (SILENT, project_of(ctx, project), run, run, limit),
        ).fetchall()
    return {"launches": rows}
