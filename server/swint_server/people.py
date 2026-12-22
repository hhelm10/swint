"""Signing in to a console, and the sessions that follow from it (docs/workspaces.md).

A console may only hand in Google's proof that somebody signed in, together with the hash of a key it made for that
session. If the person is on the list, that key then reads and acts in their own workspace until the session ends.
No key of the console's can name a workspace."""

import hashlib
import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import db, google
from .auth import Ctx, need, parse, project_key
from .body import Shallow
from .commands import parse_key

router = APIRouter(route_class=Shallow)
LIFE = timedelta(hours=12)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SignIn(Strict):
    id_token: str = Field(min_length=20, max_length=8000, repr=False)
    nonce: str = Field(min_length=20, max_length=200, repr=False)
    prefix: str = Field(pattern=r"^s[0-9a-f]{16}$")  # of the new session's key, swint_<prefix>_<secret>
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)  # of its secret


class FirstKey(Strict):
    session: str = Field(max_length=200, repr=False)
    public: str = Field(max_length=4000)


@router.post("/v1/sign-in")
def sign_in(s: SignIn, ctx: Ctx = Depends(need("signin"))):
    try:
        claims = google.check(s.id_token, os.environ.get("GOOGLE_CLIENT_ID", "").strip(), s.nonce)
    except google.Unreachable:
        raise HTTPException(503, "Google's keys could not be fetched: nobody can sign in just now") from None
    except google.Invalid as e:
        raise HTTPException(403, f"not a valid sign-in: {e}") from None
    email = claims["email"].strip().lower()
    token_hash = hashlib.sha256(s.id_token.encode()).digest()
    token_until = datetime.fromtimestamp(claims["exp"] + google.SKEW, timezone.utc)
    with db.anon() as c:
        r = c.execute(
            "select * from swint_sign_in(%s, %s, %s, %s, %s, %s, %s)",
            (claims["sub"], email, token_hash, token_until, s.prefix, bytes.fromhex(s.sha256), LIFE),
        ).fetchone()
    if r["refused"]:
        raise HTTPException(403, "refused: " + r["refused"])
    return {"workspace": r["workspace"], "project": r["project"], "created": r["made"]}


@router.get("/v1/session")
def session(ctx: Ctx = Depends(need("session"))):
    """Whose session this key is. `age` and `left` in seconds. `projects`: those of the workspace, the oldest first."""
    with db.anon() as c:
        r = c.execute("select * from swint_session(%s)", (ctx.key_id,)).fetchone()
    if not r:
        raise HTTPException(401, "invalid key")  # it ended since the key was looked at
    with db.tenant(ctx.org_id) as c:
        projects = c.execute("select id, name from projects order by created_at, id").fetchall()
    return {
        "email": r["email"],
        "workspace": r["workspace"],
        "project": r["project"],
        "age": r["age"],
        "left": r["left_for"],
        "projects": projects,
    }


@router.post("/v1/session/end")
def end(ctx: Ctx = Depends(need("session"))):
    with db.anon() as c:
        c.execute("select swint_end_session(%s)", (ctx.key_id,))
    return {"ended": True}


@router.post("/v1/sign-in/control-key")
def control_key(k: FirstKey, ctx: Ctx = Depends(need("signin"))):
    """Registers the key that this console signs with in a new workspace.

    It takes the console's own key and a live session of that workspace, and only the first one counts."""
    whose = parse("Bearer " + k.session)
    if "session" not in whose.scopes:
        raise HTTPException(403, "not a session")
    pid = project_key(whose)
    try:
        kid, raw = parse_key(k.public)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    with db.anon() as c:
        there = c.execute(
            "select swint_first_control_key(%s, %s, %s, %s) as id", (whose.org_id, pid, kid, raw)
        ).fetchone()["id"]
    if there != kid:
        raise HTTPException(409, "this workspace has another control key")
    return {"id": kid}
