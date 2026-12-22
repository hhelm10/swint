"""A person deletes a session, or a swarm with all its sessions, in the console (docs/deletion.md). Only the key of a
session may: the person whose workspace it is, never an operator's key or a machine. What goes, goes as automatic
deletion takes it (migration 023): hidden from every reader at once, then removed in small steps. A watch that streams
it hears at its next batch that it is over; the agent keeps running."""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from . import db, deletion, reads
from .auth import Ctx, need, project_of
from .body import Shallow
from .swarms import Operator

router = APIRouter(route_class=Shallow)
OPEN = ("requested", "accepted", "running")  # a launch in these states is stopped first


class Delete(Operator):
    dry: bool = Field(False, description="only say what would go")


def what(c, pid, runs):
    """What a delete of these runs takes, for the person to confirm: counts only."""
    r = c.execute(
        f"""select count(*) as sessions,
                count(*) filter (where ({reads.HEALTH}) in ('live', 'idle')) as watched,
                count(*) filter (where exists (select 1 from launches l where l.project_id = r.project_id
                                   and l.run_id = r.id and l.state = any(%s))) as launched,
                (select count(*) from agents a where a.project_id = %s and a.run_id = any(%s)) as agents
              from runs r where r.project_id = %s and r.id = any(%s)""",
        (list(OPEN), pid, runs, pid, runs),
    ).fetchone()
    return dict(r)


def delete(c, pid, runs, m):
    said = what(c, pid, runs)
    if said["launched"]:
        raise HTTPException(409, "a launched run is still running here: stop it first")
    if m.dry:
        return {**said, "deleted": []}
    gone = c.execute("select swint_delete_runs(%s, %s, %s) as x", (pid, runs, m.by)).fetchone()["x"]
    deletion.soon()
    return {**said, "deleted": gone}


@router.post("/v1/runs/{run_id}/delete")
def run(run_id: str, m: Delete, project: Optional[str] = None, ctx: Ctx = Depends(need("session"))):
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        if not c.execute("select 1 from runs where project_id = %s and id = %s", (pid, run_id)).fetchone():
            raise HTTPException(404, "no such run")
        return delete(c, pid, [run_id], m)


@router.post("/v1/swarms/{swarm}/delete")
def swarm(swarm: str, m: Delete, project: Optional[str] = None, ctx: Ctx = Depends(need("session"))):
    """A swarm by its id or its address in the console, with every session in it. An asset is its swarm."""
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        s = c.execute(
            """select id from swarms where project_id = %s and (id = %s or code = %s)
                 order by id = %s desc limit 1""",
            (pid, swarm, swarm, swarm),
        ).fetchone()
        if not s:
            raise HTTPException(404, "no such swarm")
        runs = [r["id"] for r in c.execute("select id from runs where project_id = %s and swarm = %s", (pid, s["id"]))]
        if not runs:  # an empty swarm: only its row goes
            said = {"sessions": 0, "watched": 0, "launched": 0, "agents": 0, "deleted": []}
            if (
                not m.dry
                and not c.execute("select swint_delete_empty_swarm(%s, %s, %s) as x", (pid, s["id"], m.by)).fetchone()[
                    "x"
                ]
            ):
                raise HTTPException(409, "a session arrived in this swarm meanwhile: look again")
            return {"swarm": s["id"], **said}
        return {"swarm": s["id"], **delete(c, pid, runs, m)}
