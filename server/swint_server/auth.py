"""API keys: swint_<prefix>_<secret>. The server stores sha256(secret) and looks keys up by prefix."""

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass, replace
from typing import Optional

from fastapi import Header, HTTPException

from . import db

# a key made earlier with `admin` keeps working; that scope gave nothing
SCOPES = {"ingest", "listen", "read", "operate", "control", "broker", "runner", "signin"}
# operate: an operator's changes inside swint, which no agent sees. broker: beside ingest, may report exact edges.
# runner: starts launched runs on its own machine, see runners.py. The key of one such run has `run` set below
# signin: a console hands in Google's proof that somebody signed in, and nothing else. What that gives has the scope
# `session`, which no other key can have (people.py)


def new_key(kind=""):
    """Returns (key, prefix, hash). The key is shown once and never stored."""
    prefix = kind + secrets.token_hex(4)
    secret = secrets.token_urlsafe(32)
    return f"swint_{prefix}_{secret}", prefix, hashlib.sha256(secret.encode()).digest()


@dataclass
class Ctx:
    key_id: str
    org_id: str
    project_id: Optional[str]
    scopes: frozenset
    run: Optional[str] = None  # the only run this key may report
    machine: Optional[str] = None  # the machine this key belongs to: it may only touch runs of its own


class Bucket:
    """Per-key token bucket: `rate` requests a second, bursts up to `burst`. A key whose bucket has been full for
    `forget` seconds is forgotten: it would start full again anyway. Never more than `size` keys: then those that are
    full now go, and if that isn't enough, a key it doesn't know waits until one is. A key that has used some of its
    burst is never forgotten, so forgetting gives nobody a fresh allowance."""

    def __init__(self, rate=50, burst=100, size=100_000, forget=60):
        self.rate, self.burst, self.size, self.forget, self.state, self.lock = (
            rate,
            burst,
            size,
            forget,
            {},
            threading.Lock(),
        )
        self.swept = self.pressed = time.monotonic()

    def _sweep(self, now, age):
        """Forgets the keys whose buckets have been full for `age` seconds."""

        def full_at(t, last):
            return last + (self.burst - t) / self.rate if self.rate else last if t >= self.burst else float("inf")

        self.state = {k: (t, last) for k, (t, last) in self.state.items() if now - full_at(t, last) < age}

    def take(self, k):
        now = time.monotonic()
        with self.lock:
            if now - self.swept >= self.forget:
                self.swept = now
                self._sweep(now, self.forget)
            if k not in self.state and len(self.state) >= self.size:
                if now - self.pressed >= 1:  # at most once a second, so that many new keys don't each go through all
                    self.pressed = now
                    self._sweep(now, 0)
                if len(self.state) >= self.size:
                    return False
            tokens, last = self.state.get(k, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens < 1:
                self.state[k] = (tokens, now)
                return False
            self.state[k] = (tokens - 1, now)
            return True


bucket = Bucket()


def split(authorization: Optional[str]):
    """(prefix, secret) of a bearer key."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer key")
    parts = authorization[7:].strip().split("_", 2)
    if len(parts) != 3 or parts[0] != "swint":
        raise HTTPException(401, "malformed key")
    return parts[1], parts[2]


def named(ctx: Ctx, project: str) -> Ctx:
    """The key of a session, for the one project of its workspace that the request names. Row-level security hides all
    others."""
    if "session" not in ctx.scopes:
        raise HTTPException(400, "only the key of a session can name a project in Swint-Project")
    with db.tenant(ctx.org_id) as c:
        row = c.execute("select id from projects where id::text = %s", (project,)).fetchone()
    if not row:
        raise HTTPException(404, "no such project")
    return replace(ctx, project_id=str(row["id"]))


def parse(authorization: Optional[str], project: Optional[str] = None) -> Ctx:
    """What a key may do. `project`: the header Swint-Project, if there is one."""
    prefix, secret = split(authorization)
    machine = prefix.startswith("m")  # those of other keys are hex, or begin with an r or an s
    with db.anon() as c:
        row = c.execute(
            f"select * from {'swint_machine_key' if machine else 'swint_auth_key'}(%s)", (prefix,)
        ).fetchone()
    if (
        not row
        or (machine and not row["live"])
        or not hmac.compare_digest(bytes(row["hash"]), hashlib.sha256(secret.encode()).digest())
    ):
        raise HTTPException(401, "invalid key")
    if not bucket.take(prefix):
        # a bucket that fills by 1 a second or faster has room again by then
        raise HTTPException(429, "rate limited", headers={"Retry-After": "1"})
    if machine:
        ctx = Ctx(
            str(row["id"]),
            str(row["org_id"]),
            str(row["project_id"]),
            frozenset({"ingest", "listen"}),
            machine=str(row["id"]),
        )
    else:
        ctx = Ctx(
            str(row["id"]),
            str(row["org_id"]),
            row["project_id"] and str(row["project_id"]),
            frozenset(row["scopes"]),
            row["run_id"],
        )
    return ctx if project is None else named(ctx, project)


def need(*scopes):
    """Any one of these scopes will do."""

    def dep(
        authorization: Optional[str] = Header(None), swint_project: Optional[str] = Header(None, max_length=100)
    ) -> Ctx:
        ctx = parse(authorization, swint_project)
        if not ctx.scopes & set(scopes):
            raise HTTPException(403, f"key lacks the {' or '.join(scopes)} scope")
        return ctx

    return dep


def project_key(ctx):
    if not ctx.project_id:
        raise HTTPException(400, "this needs a key scoped to a project")
    return ctx.project_id


def owns(c, ctx, pid, run):
    """Whether this key may take what is addressed to a run, or write from it. Only the keys of machines are held to
    their own."""
    return not ctx.machine or bool(
        c.execute(
            "select 1 from runs where project_id = %s and id = %s and machine_id = %s", (pid, run, ctx.machine)
        ).fetchone()
    )


def project_of(ctx: Ctx, project: Optional[str]):
    """A project-scoped key always means its own project; an org key names one with ?project=."""
    if ctx.project_id:
        if project and project != ctx.project_id:
            raise HTTPException(403, "key is scoped to another project")
        return ctx.project_id
    if not project:
        raise HTTPException(400, "project is required for an org-wide key")
    with db.tenant(ctx.org_id) as c:
        row = c.execute("select id from projects where id::text = %s or name = %s", (project, project)).fetchone()
    if not row:
        raise HTTPException(404, "no such project")
    return str(row["id"])
