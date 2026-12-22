"""Connecting a machine with one click: `swint login`. PROTOCOL.md, section 1, describes every call here to the byte.

The terminal makes its key and gives only the hash. A person confirms in the console, and that alone decides into which
workspace the machine goes. Both sign what they say with a secret that this API never gets, so it can pass their words
on but not change them."""

import hashlib
import hmac
import re
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import db, net
from .auth import Ctx, need, parse, split
from .body import Shallow

router = APIRouter(route_class=Shallow)
asking, waiting = net.Limiter(10, 60), net.Limiter(5, 5)
waiting_there = net.Limiter(100, 5)  # for one address: 20 terminals may wait there, each looks every 2 seconds
CODE = r"^[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}$"
PROOF = r"^[A-Za-z0-9_-]{43}$"
RUN = r"^[A-Za-z0-9._:@-]{1,128}$"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Ask(Strict):
    machine: str = Field(min_length=1, max_length=64)
    user: str = Field(min_length=1, max_length=64)
    client: str = Field(pattern=r"^[0-9A-Za-z.+-]{1,32}$")
    code: str = Field(pattern=CODE, repr=False)
    prefix: str = Field(pattern=r"^m[0-9a-f]{16}$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    proof: str = Field(pattern=PROOF, repr=False)
    runs: List[str] = Field(default_factory=list, max_length=1000)

    @field_validator("machine", "user")
    @classmethod
    def _shown(cls, v):
        if not v.isprintable() or not v.strip():  # also no characters that turn the direction of text
            raise ValueError("printable characters only")
        return v

    @field_validator("runs")
    @classmethod
    def _ids(cls, v):
        if not all(re.fullmatch(RUN, x) for x in v):
            raise ValueError("ids of runs only")
        return v


class Code(Strict):
    code: str = Field(min_length=1, max_length=20, repr=False)  # any wrong form is just a wrong code


class Look(Code):
    project: Optional[uuid.UUID] = None  # where the workspace has several


class Confirm(Look):
    said: str = Field(pattern=r"^[A-Za-z0-9_-]{1,2700}$", repr=False)
    proof: str = Field(pattern=PROOF, repr=False)


def slow(seconds):
    return HTTPException(429, "too many attempts: wait a little", headers={"Retry-After": str(seconds)})


def before(authorization):
    """(machine, its prefix, project) that the key this terminal had says something about. A key that doesn't count any
    more gives no error."""
    try:
        prefix, secret = split(authorization)
        if prefix.startswith("m"):
            with db.anon() as c:
                row = c.execute("select * from swint_machine_key(%s)", (prefix,)).fetchone()
            ok = row and hmac.compare_digest(bytes(row["hash"]), hashlib.sha256(secret.encode()).digest())
            return (row["id"], prefix, None) if ok else (None, None, None)
        key = parse(authorization)
    except HTTPException:
        return None, None, None
    return None, None, key.project_id if "ingest" in key.scopes and not key.run else None


@router.post("/v1/connect")
def ask(a: Ask, request: Request, authorization: Optional[str] = Header(None)):
    caller = net.caller(request)
    if not asking.take(net.of_address(caller)):
        raise slow(60)
    if a.runs and not authorization:
        raise HTTPException(422, "runs need the key that sent them")
    machine, by, project = before(authorization) if authorization else (None, None, None)
    with db.anon() as c:
        no = c.execute(
            "select swint_connect_ask(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) as no",
            (
                a.code,
                a.prefix,
                bytes.fromhex(a.sha256),
                a.machine,
                a.user,
                a.client,
                a.proof,
                machine,
                by,
                project,
                a.runs if project else [],
                net.unnamed(net.of_site(caller)),
            ),
        ).fetchone()["no"]
    if no == "many":
        raise slow(60)
    if no == "full":
        raise HTTPException(503, "too many machines are waiting to be connected: try again later")
    if no:
        raise HTTPException(409, "taken: make a new code and key")
    return {"expires_in": 300}


@router.post("/v1/connect/wait")
def wait(request: Request, authorization: Optional[str] = Header(None)):
    if not waiting_there.take(net.of_site(net.caller(request))):
        raise slow(2)
    prefix, secret = split(authorization)
    if not prefix.startswith("m"):
        raise HTTPException(403, "only for the key of a machine")
    if not waiting.take(prefix):
        raise slow(2)
    with db.anon() as c:
        r = c.execute("select * from swint_connect_wait(%s)", (prefix,)).fetchone()
    if not r or not hmac.compare_digest(bytes(r["hash"]), hashlib.sha256(secret.encode()).digest()):
        return {"state": "gone"}
    if r["state"] != "connected":
        return {"state": r["state"]}
    return {
        "state": "connected",
        "said": r["said"],
        "proof": r["proof"],
        "by": {"account": r["account"], "project": str(r["project_id"])},
    }


def found(state):
    """One answer for every code that doesn't wait, whatever the reason."""
    if state == "slow":
        raise slow(600)
    if state == "which":
        raise HTTPException(409, "which project of this workspace?")
    if state != "ok":
        raise HTTPException(404, "this link no longer works")


def chosen(a, ctx, header):
    """The project that the request names: in its body, in the header that every call of a session may have, or in both
    alike."""
    if header is None:
        return a.project
    if a.project and str(a.project) != ctx.project_id:
        raise HTTPException(422, "Swint-Project and the body name two different projects")
    return ctx.project_id


@router.post("/v1/connect/look")
def look(a: Look, ctx: Ctx = Depends(need("session")), swint_project: Optional[str] = Header(None)):
    project = chosen(a, ctx, swint_project)
    with db.anon() as c:
        r = c.execute("select * from swint_connect_look(%s, %s, %s)", (ctx.key_id, a.code, project)).fetchone()
    found(r["found"])
    known = {"connected_at": r["connected_at"], "removed_at": r["removed_at"]} if r["connected_at"] else None
    return {
        "machine": r["name"],
        "user": r["login"],
        "prefix": r["prefix"],
        "sha256": bytes(r["hash"]).hex(),
        "proof": r["proof"],
        "asked": int(r["asked"]),
        "known": known,
        "runs": r["runs"],
    }


@router.post("/v1/connect/confirm")
def confirm(a: Confirm, ctx: Ctx = Depends(need("session")), swint_project: Optional[str] = Header(None)):
    project = chosen(a, ctx, swint_project)
    with db.anon() as c:
        r = c.execute(
            "select * from swint_connect_confirm(%s, %s, %s, %s, %s)", (ctx.key_id, a.code, a.said, a.proof, project)
        ).fetchone()
    found(r["found"])
    return {"id": str(r["machine"])}


@router.post("/v1/connect/cancel")
def cancel(a: Code, ctx: Ctx = Depends(need("session"))):
    with db.anon() as c:
        state = c.execute("select swint_connect_cancel(%s, %s) as x", (ctx.key_id, a.code)).fetchone()["x"]
    found(state)
    return {}


@router.get("/v1/machines")
def machines(ctx: Ctx = Depends(need("session"))):
    with db.anon() as c:
        rows = c.execute("select * from swint_machines(%s)", (ctx.key_id,)).fetchall()
    return {
        "machines": [
            {
                "id": str(r["id"]),
                "name": r["name"],
                "user": r["login"],
                "connected_at": r["connected_at"],
                "last_used_at": r["last_used_at"],
            }
            for r in rows
        ]
    }


@router.post("/v1/machines/{machine}/remove")
def remove(machine: str, ctx: Ctx = Depends(need("session"))):
    try:
        id = uuid.UUID(machine)
    except ValueError:
        raise HTTPException(404, "no such machine") from None
    with db.anon() as c:
        if not c.execute("select swint_remove_machine(%s, %s) as x", (ctx.key_id, id)).fetchone()["x"]:
            raise HTTPException(404, "no such machine")
    return {}


@router.post("/v1/machine/end")
def end(ctx: Ctx = Depends(need("listen"))):
    if not ctx.machine:
        raise HTTPException(403, "only for the key of a machine")
    with db.anon() as c:
        c.execute("select swint_end_machine(%s)", (ctx.machine,))
    return {}
