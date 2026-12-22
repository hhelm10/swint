"""Providers' keys that swint stores (docs/stored-keys.md). They are in the key service, a service of its own
that alone can open them. This only passes on what the console signed and what the service sealed, and keeps the audit
log. Nothing here could read a key."""

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import Field

from . import db
from .auth import Ctx, need, project_key, project_of
from .body import Shallow
from .commands import read
from .runners import NAME, RunId, Strict, launch_of
from .signed import PUBLIC, Envelope

router = APIRouter(route_class=Shallow)
B64 = r"^[A-Za-z0-9+/]+={0,2}$"
ULID = r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$"


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """The key service is called at one address and answers there, or not at all."""

    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects)


def service():
    """(address, token) of the key service, or None where there is none."""
    url, token = os.environ.get("SWINT_KEYS_URL", "").rstrip("/"), os.environ.get("SWINT_KEYS_TOKEN", "")
    if not url or not token:
        return None
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" and not (
        u.scheme == "http"
        and (u.hostname in ("127.0.0.1", "localhost") or (u.hostname or "").endswith(".railway.internal"))
    ):
        raise RuntimeError("SWINT_KEYS_URL must be https, or stay inside the private network")
    return url, token


def call(path, body):
    """What the key service answers. Its refusals are in words that are meant for the person."""
    at = service()
    if not at:
        raise HTTPException(409, "this swint stores no keys")
    req = urllib.request.Request(
        at[0] + path,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {at[1]}", "Content-Type": "application/json"},
    )
    try:
        with opener.open(req, timeout=25) as r:
            return json.loads(r.read(4 * 1024 * 1024))
    except urllib.error.HTTPError as e:
        try:
            why = str(json.loads(e.read(10_000))["detail"])[:300] if e.code == 409 else None
        except (ValueError, KeyError, TypeError):
            why = None
        raise HTTPException(409 if why else 502, why or f"the key service answered HTTP {e.code}") from None
    except (OSError, ValueError):
        raise HTTPException(502, "the key service cannot be reached") from None


def audit(c, ctx, pid, by, op, id, detail):
    c.execute(
        "insert into audit (org_id, project_id, actor, op, target, detail) values (%s, %s, %s, %s, %s, %s)",
        (ctx.org_id, pid, by, f"stored-key:{op}", Jsonb({"key": id}), Jsonb(detail)),
    )


class Change(Strict):
    command: Envelope
    sealed: Optional[str] = Field(None, max_length=8000, pattern=B64)


class Ask(Strict):
    provider: str = Field(max_length=64, pattern=NAME)


class Cost(Strict):
    key: str = Field(pattern=ULID)
    usd: str = Field(max_length=40, pattern=r"^[0-9.e+-]+$")
    mac: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.get("/v1/stored-keys")
def stored(project: Optional[str] = None, ctx: Ctx = Depends(need("read"))):
    """The stored keys of a project: what may be shown of them. `public` is what the console's page seals a new one
    for, once the console has compared it with its pin."""
    pid = project_of(ctx, project)
    if not service():
        return {"on": False, "keys": [], "runners": [], "providers": []}
    return {"on": True, **call("/list", {"project": pid})}


@router.post("/v1/stored-keys")
def change(d: Change, ctx: Ctx = Depends(need("control"))):
    """Add, replace, change or remove a key, as a person signed it. The service checks the signature itself."""
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        cmd = read(c, pid, d.command)
        public = c.execute(
            "select public from control_keys where project_id = %s and id = %s", (pid, d.command.key)
        ).fetchone()["public"]
    if cmd.op != "stored-key":
        raise HTTPException(422, "only for stored keys")
    out = call(
        "/change",
        {
            "command": d.command.model_dump(by_alias=True),
            "control_key": PUBLIC + base64.b64encode(bytes(public)).decode(),
            "sealed": d.sealed,
        },
    )
    a = cmd.args
    with db.tenant(ctx.org_id) as c:
        audit(
            c,
            ctx,
            pid,
            cmd.by,
            a["do"],
            a["id"],
            {
                "command": cmd.id,
                "control_key": d.command.key,
                "api_key": ctx.key_id,
                **{k: a[k] for k in ("provider", "label", "runners", "usd") if k in a},
            },
        )
    return out


@router.post("/v1/runner/runs/{run}/stored-key")
def deliver(run: RunId, d: Ask, ctx: Ctx = Depends(need("runner"))):
    """The stored key of a provider for a live run that this runner has just accepted, sealed for that machine."""
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        r = launch_of(c, pid, ctx, run)
        if r["mode"] != "live" or r["state"] != "accepted":
            raise HTTPException(409, "a stored key is for a live run that was just accepted")
        e = c.execute(
            "select key_id, payload, sigs from commands where project_id = %s and id = %s", (pid, r["command_id"])
        ).fetchone()
        k = c.execute(
            "select public from control_keys where project_id = %s and id = %s and revoked_at is null",
            (pid, e["key_id"]),
        ).fetchone()
        if not k:
            raise HTTPException(409, "the key that signed this launch was revoked")
        design = (
            c.execute(
                "select text from designs where project_id = %s and sha256 = %s", (pid, r["design_sha256"])
            ).fetchone()
            if r["design_sha256"]
            else None
        )
        about = c.execute(
            "select about from runners where project_id = %s and name = %s", (pid, r["runner"])
        ).fetchone()["about"]
    out = call(
        "/deliver",
        {
            "command": {"v": 2, "key": e["key_id"], "payload": e["payload"], "sigs": e["sigs"]},
            "control_key": PUBLIC + base64.b64encode(bytes(k["public"])).decode(),
            "provider": d.provider,
            "design": design and design["text"],
            "runner_key": about.get("seal_key"),
        },
    )
    with db.tenant(ctx.org_id) as c:
        audit(
            c,
            ctx,
            pid,
            f"runner:{r['runner']}",
            "deliver",
            out["id"],
            {"run": run, "provider": d.provider, "launched_by": r["by"]},
        )
    return {k: out[k] for k in ("id", "label", "sealed")}


@router.post("/v1/runner/runs/{run}/stored-key/spent")
def spent(run: RunId, d: Cost, ctx: Ctx = Depends(need("runner"))):
    """What the run has cost, in a form that only the runner which got the key can have made."""
    pid = project_key(ctx)
    with db.tenant(ctx.org_id) as c:
        launch_of(c, pid, ctx, run)
    return call("/spent", {"project": pid, "run": run, **d.model_dump()})
