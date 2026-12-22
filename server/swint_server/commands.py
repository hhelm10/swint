"""Operator commands: accept signed ones, hand them to the watchers they are for (PROTOCOL.md, section 5).

Checking the signature here only keeps junk out. Clients check it again against keys they pinned, and trust nothing this
server says about a command."""

import base64
import json
import time
from datetime import datetime, timezone
from typing import Literal

from cryptography.exceptions import InvalidSignature
from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import args as forms
from . import db, launches
from .auth import Ctx, need, owns, project_key
from .body import Shallow
from .reads import ALLOWS
from .signed import PUBLIC, Envelope, check, key_id, page, parse_key, raw, too_long  # noqa: F401

PREFIX = b"swint-command-v2\n"
MAX_LIFE = 7 * 24 * 3600 * 1000
SKEW = 2 * 60 * 1000
RUN = r"^([A-Za-z0-9._:@-]{1,128}|\*)$"
WATCH = {"message", "connect", "pause", "resume", "stop"}  # what a watch can allow
PAIRED = {"connect", "disconnect"}  # one for each side, see connections.py
router = APIRouter(route_class=Shallow)


class Command(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str = Field(pattern=r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
    project: str
    run: str = Field(pattern=RUN)
    op: Literal[
        "stop",
        "pause",
        "resume",
        "message",
        "approve",
        "deny",
        "launch",
        "decide",
        "inject",
        "connect",
        "disconnect",
        "stored-key",
    ]
    args: dict
    by: str = Field(min_length=1, max_length=200)
    reason: str = Field(max_length=1000)
    issued: int
    expires: int


def watched(c, pid, cmd):
    """Whether the run takes this: a launched one by its runner, a watched session only what its watch says now. The
    machine itself checks again."""
    return (
        c.execute(
            f"""select 1 where exists (select 1 from launches where project_id = %s and run_id = %s)
                         or %s = any((select {ALLOWS} from runs r where r.project_id = %s and r.id = %s)::text[])""",
            (pid, cmd.run, cmd.op, pid, cmd.run),
        ).fetchone()
        is not None
    )


def read(c, pid, e):
    """The command in an envelope, once its signatures, its project and its time are known to be right."""
    (payload, sigs), now = raw(e), int(time.time() * 1000)
    key = c.execute(
        "select public from control_keys where project_id = %s and id = %s and revoked_at is null", (pid, e.key)
    ).fetchone()
    try:
        if not key:
            raise InvalidSignature
        check(bytes(key["public"]), PREFIX + payload, *sigs)
    except InvalidSignature:
        raise HTTPException(403, "not signed by a control key of this project") from None
    try:
        cmd = Command.model_validate(json.loads(payload))
    except (ValidationError, ValueError, RecursionError):
        raise HTTPException(422, "not a valid command") from None
    if cmd.project != pid:
        raise HTTPException(403, "signed for another project")
    if not now < cmd.expires <= now + MAX_LIFE or cmd.issued > now + SKEW or "\x00" in cmd.by + cmd.reason:
        raise HTTPException(422, "expired, too long-lived or from the future")
    if too_long(cmd.args.get("text")):
        raise HTTPException(422, too_long(cmd.args["text"]))
    if not forms.ok(cmd.op, cmd.args, cmd.run):  # as the machine that takes it will check them
        raise HTTPException(422, f"not a valid {cmd.op}: its args are not of their form, or it cannot be for every run")
    return cmd


def store(c, ctx, pid, envelopes, cmds):
    """Stores commands with their audit rows, as long as this transaction holds. Whether each is new: one that is sent
    twice is kept once."""
    # one at a time per project, so that seq order is also the order they become visible and a watcher paging by seq
    # misses none
    c.execute("select pg_advisory_xact_lock(7236403, hashtext(%s))", (pid,))
    new = []
    for e, cmd in zip(envelopes, cmds):
        row = c.execute(
            """insert into commands (project_id, id, org_id, run_id, op, key_id, payload, sigs, expires_at)
                           values (%s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (project_id, id) do nothing
                               returning seq""",
            (
                pid,
                cmd.id,
                ctx.org_id,
                cmd.run,
                cmd.op,
                e.key,
                e.payload,
                Jsonb(e.sigs.model_dump(by_alias=True)),
                datetime.fromtimestamp(cmd.expires / 1000, timezone.utc),
            ),
        ).fetchone()
        if row:
            c.execute(
                "insert into audit (org_id, project_id, actor, op, target, detail) values (%s, %s, %s, %s, %s, %s)",
                (
                    ctx.org_id,
                    pid,
                    cmd.by,
                    f"command:{cmd.op}",
                    Jsonb({"run": cmd.run}),
                    Jsonb(
                        {
                            "id": cmd.id,
                            "reason": cmd.reason,
                            "control_key": e.key,
                            "api_key": ctx.key_id,
                            **({"connection": cmd.args["connection"]} if cmd.op in PAIRED else {}),
                        }
                    ),
                ),
            )
        elif (
            c.execute("select payload from commands where project_id = %s and id = %s", (pid, cmd.id)).fetchone()[
                "payload"
            ]
            != e.payload
        ):
            raise HTTPException(409, "that command id is already used")
        new.append(bool(row))
    return new


@router.post("/v1/commands")
def submit(e: Envelope, ctx: Ctx = Depends(need("control"))):
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        cmd = read(c, pid, e)
        if cmd.op in PAIRED:
            raise HTTPException(422, "send the commands for both sides together, to /v1/connections")
        if cmd.op == "stored-key":
            raise HTTPException(422, "send it to /v1/stored-keys")
        (new,) = store(c, ctx, pid, [e], [cmd])
        if new and (cmd.op in launches.ARGS or cmd.op == "message" and launches.launched(c, pid, cmd)):
            launches.submitted(c, pid, ctx.org_id, cmd)
        elif new and cmd.run != "*" and not watched(c, pid, cmd):
            raise HTTPException(
                409, f"{cmd.op} is not allowed for this session: its watch does not allow it, or is not running"
            )
    return {"id": cmd.id, "new": new}


@router.get("/v1/commands")
def waiting(
    run: str = Query(pattern=r"^[A-Za-z0-9._:@-]{1,128}$"),
    after: int = Query(0, ge=0, le=2**63 - 1),
    ctx: Ctx = Depends(need("listen")),
):
    """Commands for one run that have not expired, oldest first. Pass `next` as `after` to ask for newer ones."""
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        run = run if owns(c, ctx, pid, run) else "*"  # as for a run that isn't there: only what goes to all
        rows = c.execute(
            *page(
                """select seq, 2 as v, key_id as key, payload, sigs from commands
                                  where project_id = %s and run_id in (%s, '*') and op not in ('launch', 'decide')
                                      and seq > %s and expires_at > now()""",
                (pid, run, after),
            )
        ).fetchall()
    return {
        "commands": [{k: r[k] for k in ("v", "key", "payload", "sigs")} for r in rows],
        "next": rows[-1]["seq"] if rows else after,
    }


@router.get("/v1/control-keys")
def control_keys(ctx: Ctx = Depends(need("listen", "runner"))):
    """The public keys commands may be signed with. Clients use only those that match a pin they were given
    elsewhere."""
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(
            "select id, public from control_keys where project_id = %s and revoked_at is null order by created_at",
            (pid,),
        ).fetchall()
    return {
        "project": pid,
        "keys": [{"id": r["id"], "public": PUBLIC + base64.b64encode(bytes(r["public"])).decode()} for r in rows],
    }
