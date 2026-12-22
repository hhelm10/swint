"""Messages from the operator to the agents of a run (PROTOCOL.md, section 9.5): what was sent, from the signed
commands, and the receipts that came back."""

import base64
import json
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from . import db, reads
from .auth import Ctx, need, project_of
from .body import Shallow
from .signed import MAX_MESSAGE

router = APIRouter(route_class=Shallow)


# of one command, in /v1/runs/ID/messages: one for each agent that a message to a whole type reaches. Any key that
# reports the run can send them
RECEIPTS = 2000
RECEIPT_TEXT = 1000  # characters of a receipt's reason there


def signed(payload):
    """What a stored command says. It was checked when it came in."""
    return json.loads(base64.b64decode(payload))


def injected(c, pid, run, edges):
    """Every edge that claims a command is the one which that command signed. Raises 422 otherwise."""
    wanted = {e.command: e for e in edges if e.command}
    rows = (
        c.execute(
            "select id, payload from commands where project_id = %s and run_id = %s and op = 'inject' and id = any(%s)",
            (pid, run, list(wanted)),
        ).fetchall()
        if wanted
        else []
    )
    args = {r["id"]: signed(r["payload"])["args"] for r in rows}
    for e in edges:
        a = args.get(e.command)
        if e.command and (not a or (a["from"], a["to"]) != (e.from_agent, e.to_agent)):
            raise HTTPException(422, "an edge names a command that did not sign it")


@router.get("/v1/runs/{run}/messages")
def messages(
    run: Annotated[str, Path(min_length=1, max_length=200)],
    limit: int = Query(100, ge=1, le=200),
    text: int = Query(MAX_MESSAGE, ge=0, le=MAX_MESSAGE),
    project: Optional[str] = None,
    ctx: Ctx = Depends(need("read")),
):
    """What people sent to the agents of a run, newest first, from the signed commands, with what its runner
    and program reported of each. `text`: how many characters of each message to give at most; `length` says how many
    it has.
    `control` is the last pause, resume or stop sent to it, whether or not anything came of it.
    A page ends after `limit` messages, or sooner once their signed texts pass about 8 MiB; `more` says whether older
    ones were left out. Each gives its first 2,000 receipts, with reasons of at most 1,000 characters, and all of them
    together about 8 MiB; `more_receipts` says whether there were more."""
    pid = project_of(ctx, project)
    if "\x00" in run:
        raise HTTPException(404, "no such run")
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(
            f"""select id, op, payload, received_at, expires_at, over, seen from (
                               select *, sum(octet_length(payload)) over (order by seq desc) - octet_length(payload)
                                   as before,
                                      row_number() over (order by seq desc) as n, count(*) over () as seen from (
                                 select seq, id, op, payload, received_at, expires_at, expires_at < now() as over
                                     from commands
                                 where project_id = %s and run_id = %s and op in ('message', 'inject')
                                     order by seq desc limit %s) q) q
                             where before < {reads.PAGE_BYTES} and n <= %s order by seq desc""",
            (pid, run, limit + 1, limit),
        ).fetchall()
        more = reads.more(rows)
        last = c.execute(
            """select id, op, payload, received_at, expires_at, expires_at < now() as over from commands
                            where project_id = %s and run_id = %s and op in ('pause', 'resume', 'stop')
                                order by seq desc limit 1""",
            (pid, run),
        ).fetchall()
        said = (
            c.execute(
                f"""select command, status, reason, agent, ts, of from (
                              select *, sum(200 + octet_length(coalesce(reason, ''))) over (order by n, seq) as size
                                  from (
                               select payload->>'command' as command, left(payload->>'status', 40) as status,
                                   left(payload->>'reason', {RECEIPT_TEXT}) as reason,
                                      left(payload->>'agent', 128) as agent, ts, seq,
                                          row_number() over (partition by payload->>'command' order by seq) as n,
                                      count(*) over (partition by payload->>'command') as of from events
                               where project_id = %s and run_id = %s and kind = 'action_receipt'
                                   and payload->>'command' = any(%s)) q
                              where n <= {RECEIPTS}) q
                             where size < {reads.PAGE_BYTES} order by seq""",
                (pid, run, [r["id"] for r in rows + last]),
            ).fetchall()
            if rows or last
            else []
        )

    def told(r):
        m = signed(r["payload"])
        words = m["args"].get("text")
        mine = [{k: s[k] for k in ("agent", "status", "reason", "ts")} for s in said if s["command"] == r["id"]]
        of = next((s["of"] for s in said if s["command"] == r["id"]), 0)
        return {
            "command": r["id"],
            "op": r["op"],
            "by": m["by"],
            "reason": m["reason"],
            "from": m["args"].get("from"),
            "to": m["args"].get("to"),
            "text": words and words[:text],
            "length": len(words or ""),
            "sent_at": r["received_at"],
            "expires_at": r["expires_at"],
            "expired": r["over"] and not mine,
            "receipts": mine,
            "more_receipts": of > len(mine),
        }

    return {"messages": [told(r) for r in rows], "control": told(last[0]) if last else None, "more": more}
