"""Connections between two watched sessions, and the messages they send each other (PROTOCOL.md, section 8).

A person connects them with a signed command for each side. The watches sign what their agents write and check what
arrives against the key in that command, so nothing here could make up either. What is checked here only keeps junk
out, and tells the sender at once why something does not go through."""

import json
import re
import time
from datetime import datetime, timezone
from typing import List, Literal

from cryptography.exceptions import InvalidSignature
from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import commands, db
from .auth import Ctx, need, owns, project_key
from .body import Shallow
from .reads import ALLOWS
from .signed import MAX_MESSAGE, PUBLIC, Envelope, check, key_id, page, raw, too_long
from .signed import parse_key as control_key

PREFIX = b"swint-agent-message-v1\n"
KEY = "swint-watch-v1-public:"  # then both public keys, Ed25519 first, in base64, as for a control key
ULID, RUN, SHOWN = r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$", r"^[A-Za-z0-9._:@-]{1,128}$", r"^[^\x00-\x1f\x7f]+$"
HOUR = 3600 * 1000
MINUTE = 10  # messages that one agent may send in any 60 seconds, to all others together
# answers in 5 minutes from which two agents are said to go back and forth fast: one every 30 seconds, all that time
FAST = 10
router = APIRouter(route_class=Shallow)

# The connection x with its two runs and the control key k that its commands were signed with
JOINED = """connections x
            join runs a on a.project_id = x.project_id and a.id = x.a_run
            join runs b on b.project_id = x.project_id and b.id = x.b_run
            join commands y on y.project_id = x.project_id and y.id = x.a_command
            join control_keys k on k.project_id = y.project_id and k.id = y.key_id"""
MAY_A, MAY_B = (f"'connect' = any({ALLOWS.replace('r.', s)})" for s in ("a.", "b."))
STATE = f"""case when x.ended_at is not null then 'removed'
                 when x.expires_at <= now() then 'expired'
                 when k.revoked_at is not null then 'revoked'
                 when 'rejected' in (x.a_said, x.b_said) then 'rejected'
                 when a.watch_key is distinct from x.a_key or b.watch_key is distinct from x.b_key then 'restarted'
                 when x.a_said is null or x.b_said is null then 'waiting'
                 when not ({MAY_A} and {MAY_B}) then 'silent'
                 else 'on' end"""
LIVE = "('waiting', 'silent', 'on')"  # in any other state nothing goes along it, ever again


def parse_key(text):
    """The 1,984 bytes of a watch's public key."""
    if not text.startswith(KEY):
        raise ValueError(f"a watch's public key looks like {KEY}<base64>")
    return control_key(PUBLIC + text[len(KEY) :])[1]


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Side(Strict):
    run: str = Field(pattern=RUN)
    name: str = Field(min_length=1, max_length=200, pattern=SHOWN)  # as the other agent will read it
    key: str = Field(max_length=2700)


class Connect(Strict):
    connection: str = Field(pattern=ULID)
    a: Side
    b: Side
    ways: Literal["both", "a-to-b"]


class Disconnect(Strict):
    connection: str = Field(pattern=ULID)


class Pair(BaseModel):
    """The same command for both sides. Both are stored, or neither."""

    model_config = ConfigDict(extra="forbid")
    commands: List[Envelope] = Field(min_length=2, max_length=2)


class Message(Strict):
    id: str = Field(pattern=ULID)
    project: str
    connection: str = Field(pattern=ULID)
    from_run: str = Field(alias="from", pattern=RUN)
    to: str = Field(pattern=RUN)
    text: str = Field(min_length=1, max_length=MAX_MESSAGE, pattern=r"\S")
    issued: int
    expires: int


def at(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


@router.post("/v1/connections")
def change(pair: Pair, ctx: Ctx = Depends(need("control"))):
    """Connects two sessions, or ends their connection."""
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        one, two = cmds = [commands.read(c, pid, e) for e in pair.commands]
        if (
            (one.op, one.args, one.by, one.expires) != (two.op, two.args, two.by, two.expires)
            or one.op not in ("connect", "disconnect")
            or one.id == two.id
        ):
            raise HTTPException(422, "two commands that say the same, one for each side")
        try:
            args = (Connect if one.op == "connect" else Disconnect).model_validate(one.args)
        except ValidationError:
            raise HTTPException(422, f"not a valid {one.op}") from None
        new = commands.store(c, ctx, pid, pair.commands, cmds)
        if not any(new):
            return {"id": args.connection, "new": False}
        if not all(new):
            raise HTTPException(409, "one of these commands was sent before")
        (_connect if one.op == "connect" else _disconnect)(c, ctx, pid, args, cmds)
    return {"id": args.connection, "new": True}


def _connect(c, ctx, pid, args, cmds):
    sides = {s.run: s for s in (args.a, args.b)}
    if len(sides) != 2 or {x.run for x in cmds} != set(sides):
        raise HTTPException(422, "a connection joins two sessions, with a command for each")
    rows = {
        r["id"]: r
        for r in c.execute(
            f"""select r.id, r.swarm, r.watch_key, {ALLOWS} as allows from runs r
                                              where r.project_id = %s and r.id = any(%s)""",
            (pid, list(sides)),
        ).fetchall()
    }
    for run, s in sides.items():
        if run not in rows or "connect" not in rows[run]["allows"]:
            raise HTTPException(409, f"{s.name} cannot be connected: its watch does not allow it, or is not running")
        if rows[run]["watch_key"] != s.key:
            raise HTTPException(409, f"the watch of {s.name} was started again in the meantime: compare its key again")
    if len({r["swarm"] for r in rows.values()}) != 1 or not rows[args.a.run]["swarm"]:
        raise HTTPException(409, "only sessions of the same swarm can be connected")
    if c.execute("select 1 from connections where project_id = %s and id = %s", (pid, args.connection)).fetchone():
        raise HTTPException(409, "that connection id is already used")
    if c.execute(
        f"""select 1 from {JOINED} where x.project_id = %s and x.a_run = any(%s) and x.b_run = any(%s)
            and {STATE} in {LIVE}""",
        (pid, list(sides), list(sides)),
    ).fetchone():
        raise HTTPException(409, "they are connected already: remove that connection first")
    ids = {x.run: x.id for x in cmds}
    c.execute(
        """insert into connections (project_id, id, org_id, a_run, b_run, a_name, b_name, a_key, b_key, both_ways,
                 a_command, b_command, by, expires_at)
                 values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            pid,
            args.connection,
            ctx.org_id,
            args.a.run,
            args.b.run,
            args.a.name,
            args.b.name,
            args.a.key,
            args.b.key,
            args.ways == "both",
            ids[args.a.run],
            ids[args.b.run],
            cmds[0].by,
            at(cmds[0].expires),
        ),
    )


def _disconnect(c, ctx, pid, args, cmds):
    r = c.execute(
        "select a_run, b_run, expires_at, ended_at from connections where project_id = %s and id = %s for update",
        (pid, args.connection),
    ).fetchone()
    if not r:
        raise HTTPException(404, "no such connection")
    if {x.run for x in cmds} != {r["a_run"], r["b_run"]}:
        raise HTTPException(422, "a command for each side of that connection")
    if r["ended_at"]:
        raise HTTPException(409, "it was removed already")
    if at(cmds[0].expires) < r["expires_at"]:  # a watch that is cut off for a while must still find it
        raise HTTPException(422, "a removal has to last at least as long as the connection would")
    c.execute(
        "update connections set ended_at = now(), ended_by = %s where project_id = %s and id = %s",
        (cmds[0].by, pid, args.connection),
    )


@router.post("/v1/agent-messages")
def send(e: Envelope, ctx: Ctx = Depends(need("listen"))):
    """A message that one agent wrote to another, signed by its watch. What is refused for its sender to know comes
    back as `refused`, and is counted."""
    pid, now = project_key(ctx), int(time.time() * 1000)
    payload, sigs = raw(e)
    try:
        m = Message.model_validate(json.loads(payload))
    except (ValidationError, ValueError, RecursionError) as e:
        long = isinstance(e, ValidationError) and next(
            (too_long(x["input"]) for x in e.errors() if x["loc"] == ("text",)), None
        )
        raise HTTPException(422, long or "not a valid message") from None
    if m.project != pid:
        raise HTTPException(403, "signed for another project")
    if (
        not now < m.expires <= now + HOUR + commands.SKEW
        or m.issued > now + commands.SKEW
        or m.expires - m.issued > HOUR
    ):
        raise HTTPException(422, "expired, waits longer than an hour, or is from the future")
    if re.search("[\x00\ud800-\udfff]", m.text):
        raise HTTPException(422, "not a valid message")
    with db.tenant(ctx.org_id) as c:
        x = (
            owns(c, ctx, pid, m.from_run)
            and c.execute(
                f"""select x.*, {STATE} as state, case when x.a_run = %s then {MAY_A} else {MAY_B} end as there
                          from {JOINED}
                          where x.project_id = %s and x.id = %s""",
                (m.to, pid, m.connection),
            ).fetchone()
        )
        if not x or {m.from_run, m.to} != {x["a_run"], x["b_run"]}:
            raise HTTPException(404, "no such connection")
        side, other = ("a", "b") if m.from_run == x["a_run"] else ("b", "a")
        try:
            public = parse_key(x[f"{side}_key"])
            if e.key != key_id(public):
                raise InvalidSignature
            check(public, PREFIX + payload, *sigs)
        except InvalidSignature:
            raise HTTPException(403, "not signed by the watch that was connected") from None
        # one at a time per project: a watch that pages by seq misses none, and two messages cannot both be the last one
        # that is allowed
        c.execute("select pg_advisory_xact_lock(7236405, hashtext(%s))", (pid,))
        old = c.execute("select payload from agent_messages where project_id = %s and id = %s", (pid, m.id)).fetchone()
        if old:
            if old["payload"] != e.payload:
                raise HTTPException(409, "that message id is already used")
            return {"id": m.id, "new": False, "refused": None}
        # over all its connections, also those from before its watch was started again: when the one leaves the minute
        # that makes room for another
        full = c.execute(
            """select ceil(extract(epoch from received_at + interval '1 minute' - now()))::int as again
                            from agent_messages
                            where project_id = %s and from_run = %s and received_at > now() - interval '1 minute'
                                order by received_at desc offset %s limit 1""",
            (pid, m.from_run, MINUTE - 1),
        ).fetchone()
        name = x[f"{other}_name"]
        why = {
            "removed": "the connection was removed",
            "expired": "the connection has ended",
            "revoked": "the key that signed the connection was revoked",
            "rejected": "a watch refused the connection",
            "restarted": f"a watch was started again. A person has to connect you and {name} again",
        }.get(x["state"]) or (
            f"the connection only goes from {x['a_name']} to {name if side == 'a' else x['b_name']}"
            if side == "b" and not x["both_ways"]
            else f"{name} isn't being watched right now"
            if not x["there"]
            else f"over {MINUTE} messages a minute"
            if full
            else None
        )
        if why:
            c.execute(
                f"""update connections set {side}_refused = {side}_refused + 1, {side}_refused_why = %s,
                    {side}_refused_at = now() where project_id = %s and id = %s""",
                (why, pid, x["id"]),
            )
            wait = (
                ", the most you can send to all agents together. "
                f"You can write again in {max(1, full['again'])} seconds"
                if full and why.startswith("over ")
                else ""
            )
            # `ended` says why, where nothing goes along it any more: the sender's watch then forgets the connection
            ended = x["state"] if x["state"] not in ("waiting", "silent", "on") else None
            return {"id": m.id, "new": False, "refused": why + wait, "ended": ended}
        c.execute(
            """insert into agent_messages (project_id, id, org_id, connection,
                from_run, to_run, payload, sigs, expires_at) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                pid,
                m.id,
                ctx.org_id,
                x["id"],
                m.from_run,
                m.to,
                e.payload,
                Jsonb(e.sigs.model_dump(by_alias=True)),
                at(m.expires),
            ),
        )
    return {"id": m.id, "new": True, "refused": None}


@router.get("/v1/agent-messages")
def waiting(
    run: str = Query(pattern=RUN), after: int = Query(0, ge=0, le=2**63 - 1), ctx: Ctx = Depends(need("listen"))
):
    """What other agents wrote to this run, oldest first, as their watches signed it. Pass `next` as `after` to ask for
    newer ones."""
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        if not owns(c, ctx, pid, run):
            return {"messages": [], "next": after}
        rows = c.execute(
            *page(
                f"""select m.seq, case when m.from_run = x.a_run then x.a_key else x.b_key end as key, m.payload, m.sigs
                            from {JOINED} join agent_messages m on x.project_id = m.project_id and x.id = m.connection
                            where m.project_id = %s and m.to_run = %s and m.seq > %s and m.expires_at > now()
                                and {STATE} in {LIVE}""",
                (pid, run, after),
            )
        ).fetchall()
        # every connection of this run that nothing goes along any more, whatever ended it: removed, expired, revoked,
        # rejected, or a watch that was started again. A watch forgets them, so that they can be made anew
        ended = c.execute(
            f"""select x.id, {STATE} as state from {JOINED}
                   where x.project_id = %s and %s in (x.a_run, x.b_run) and {STATE} not in {LIVE}
                       and coalesce(x.ended_at, least(x.expires_at, now())) > now() - interval '8 days'
                   order by coalesce(x.ended_at, least(x.expires_at, now())) desc limit 100""",
            (pid, run),
        ).fetchall()
    return {
        "ended": [r["id"] for r in ended],
        "why": {r["id"]: r["state"] for r in ended},
        "messages": [
            {"v": 2, "key": key_id(parse_key(r["key"])), "payload": r["payload"], "sigs": r["sigs"]} for r in rows
        ],
        "next": rows[-1]["seq"] if rows else after,
    }


def receipts(c, pid, run, events):
    """Notes what a watch says in its receipts about a connection, or about a message to its session. A message's last
    word stays, and so does a refusal."""
    for e in events:
        p = e.payload
        if e.kind != "action_receipt" or not isinstance(p.get("status"), str):
            continue
        status, reason = p["status"], p.get("reason") if isinstance(p.get("reason"), str) else None
        if isinstance(p.get("agent_message"), str) and status in ("taken", "delivered", "undelivered", "rejected"):
            c.execute(
                """update agent_messages set status = %s, reason = %s, receipt = %s where project_id = %s and id = %s
                           and to_run = %s
                           and (status is null or status = 'taken' and %s <> 'taken')""",
                (status, reason and reason[:200], e.id, pid, p["agent_message"], run, status),
            )
        elif isinstance(p.get("connection"), str) and status == "removed":
            # either side's watch may end a connection by itself: that only takes away
            c.execute(
                """update connections set ended_at = now(),
                       ended_by = coalesce((select r.name from runs r where r.project_id = %s and r.id = %s), %s)
                                  || '''s watch'
                       where project_id = %s and id = %s and %s in (a_run, b_run) and ended_at is null""",
                (pid, run, run, pid, p["connection"], run),
            )
        elif isinstance(p.get("command"), str) and status in ("applied", "rejected"):
            for side in "ab":
                c.execute(
                    f"""update connections set {side}_said = %s where project_id = %s and {side}_run = %s
                        and {side}_command = %s and {side}_said is distinct from 'rejected'""",
                    (status, pid, run, p["command"]),
                )


def of_runs(c, pid, runs):
    """The connections of these runs, the newest first, each with its state, and the messages that went along them."""
    rows = c.execute(
        f"""select x.id, x.a_run, x.b_run, x.a_name, x.b_name, x.both_ways, x.by, x.created_at, x.expires_at,
                         x.ended_at, x.ended_by,
                                x.a_refused, x.a_refused_why, x.a_refused_at, x.b_refused, x.b_refused_why,
                                    x.b_refused_at,
                                {STATE} as state from {JOINED}
                         where x.project_id = %s and (x.a_run = any(%s) or x.b_run = any(%s))
                             order by x.created_at desc, x.id limit 200""",
        (pid, runs, runs),
    ).fetchall()
    live = [r["id"] for r in rows if r["state"] in ("waiting", "silent", "on")]
    back = (
        {
            r["connection"]: r["n"]
            for r in c.execute(
                """
        select connection, count(*) as n from (select connection, from_run, lag(from_run) over (partition by connection
            order by seq) as before from agent_messages
                                               where project_id = %s and from_run = any(%s) and connection = any(%s)
                                                   and received_at > now() - interval '5 minutes') m
        where before <> from_run group by connection""",
                (pid, [x for r in rows for x in (r["a_run"], r["b_run"])], live),
            ).fetchall()
        }
        if live
        else {}
    )
    out = []
    for r in rows:
        refused = {
            s: {"count": r.pop(f"{s}_refused"), "why": r.pop(f"{s}_refused_why"), "last": r.pop(f"{s}_refused_at")}
            for s in "ab"
        }
        out.append(
            {
                **{k: v for k, v in r.items() if k[:2] not in ("a_", "b_")},
                # how often they answered each other in the last 5 minutes
                "fast": back[r["id"]] if back.get(r["id"], 0) >= FAST else None,
                **{s: {"run": r[f"{s}_run"], "name": r[f"{s}_name"], "refused": refused[s]} for s in "ab"},
            }
        )
    return out
