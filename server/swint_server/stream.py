"""Live events over server-sent events. Ingest notifies through Postgres, so it works with any number of API
processes."""

import asyncio
import json
import logging
import os
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from typing import Optional

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse

from . import db, reads
from .auth import Ctx, need, parse, project_of
from .body import Shallow

router = APIRouter(route_class=Shallow)
log = logging.getLogger("uvicorn.error")

CHANNEL = "swint_events"
BEAT = 15  # seconds between signs of life, and between checks of the key
LIFE = 300  # then the stream ends and the reader connects again
PAGE = 200
PER_KEY = 50
MAX_SEQ = 2**63 - 1


def notify(c, project_id, run_id):
    """Sent when the transaction commits, so whoever is woken can read the events."""
    c.execute("select pg_notify(%s, %s)", (CHANNEL, f"{project_id}:{run_id}"))


class Hub:
    """One database connection that listens, waking the streams of the run that changed."""

    def __init__(self):
        self.waiting, self.open, self.thread, self.loop = defaultdict(set), Counter(), None, None

    def _wake(self, run=None):
        for k in [run] if run else list(self.waiting):
            for e in self.waiting.get(k, ()):
                e.set()

    def _listen(self, loop):
        while not loop.is_closed():
            try:
                with psycopg.connect(os.environ["SWINT_APP_DSN"], autocommit=True) as c:
                    c.execute(f"listen {CHANNEL}")
                    loop.call_soon_threadsafe(self._wake)  # something may have come while nobody listened
                    while not loop.is_closed():
                        for n in c.notifies(timeout=5):
                            loop.call_soon_threadsafe(self._wake, n.payload)
            except psycopg.Error as e:
                log.warning("live events: lost the database (%s), trying again", type(e).__name__)
                time.sleep(2)
            except RuntimeError:  # the loop closed in between
                return

    @contextmanager
    def watch(self, key_id, run):
        loop = asyncio.get_running_loop()
        if self.loop is not loop:
            self.loop, self.thread = loop, threading.Thread(target=self._listen, args=(loop,), daemon=True)
            self.thread.start()
        e = asyncio.Event()
        self.waiting[run].add(e)
        self.open[key_id] += 1
        try:
            yield e
        finally:
            self.waiting[run].discard(e)
            if not self.waiting[run]:
                del self.waiting[run]
            self.open[key_id] -= 1


hub = Hub()


def target(run_id: str, project: Optional[str] = None, ctx: Ctx = Depends(need("read"))):
    pid = project_of(ctx, project)
    with db.tenant(ctx.org_id) as c:
        if not c.execute("select 1 from runs where project_id = %s and id = %s", (pid, run_id)).fetchone():
            raise HTTPException(404, "no such run")
    return ctx, pid


def newer(ctx, pid, run_id, after, kind, agent, text):
    some, args = reads.only(kind, agent)
    with db.tenant(ctx.org_id) as c:
        rows = c.execute(
            reads.capped(f"""select seq, id, agent_id, ts, kind, parent_id, payload, refs from events
                                          where project_id = %s and run_id = %s and seq > %s{some} order by seq
                                              limit {PAGE}"""),
            [pid, run_id, after, *args],
        ).fetchall()
    reads.more(rows)  # the next page is asked for anyway while there are rows
    return reads.shorten_all(rows, text)


def allowed(authorization):
    try:
        return "read" in parse(authorization).scopes
    except HTTPException as e:
        return e.status_code == 429  # busy is not revoked


@router.get("/v1/runs/{run_id}/stream")
async def stream(
    run_id: str,
    after: int = Query(0, ge=0, le=MAX_SEQ),
    kind: Optional[str] = Query(None, max_length=500),
    agent: Optional[str] = Query(None, max_length=128),
    text: Optional[int] = Query(None, ge=0, le=100_000),
    last_event_id: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    at=Depends(target),
):
    """Events after `after` (or the Last-Event-ID header) as they arrive. Each `events` message holds {events, next};
    `kind` and `text` are as for `/events`. `beat` says that the stream is alive. It ends after five minutes, or within
    seconds of the key being revoked."""
    ctx, pid = at
    if last_event_id and last_event_id.isascii() and last_event_id.isdigit() and int(last_event_id) <= MAX_SEQ:
        after = int(last_event_id)
    if hub.open[ctx.key_id] >= PER_KEY:
        # one ends within seconds of its tab closing
        raise HTTPException(429, "too many open streams", headers={"Retry-After": "5"})

    async def send(after=after):
        end, checked = time.monotonic() + LIFE, time.monotonic()
        with hub.watch(ctx.key_id, f"{pid}:{run_id}") as woke:
            yield "retry: 2000\nevent: beat\ndata:\n\n"
            while time.monotonic() < end:
                woke.clear()  # before reading, so nothing that comes meanwhile is missed
                rows = await run_in_threadpool(newer, ctx, pid, run_id, after, kind, agent, text)
                if rows:
                    after = rows[-1]["seq"]
                    data = json.dumps({"events": jsonable_encoder(rows), "next": after}, separators=(",", ":"))
                    yield f"id: {after}\nevent: events\ndata: {data}\n\n"
                if time.monotonic() - checked >= BEAT:
                    checked = time.monotonic()
                    if not await run_in_threadpool(allowed, authorization):
                        return
                if rows:  # there may be more: a page also ends at reads.PAGE_BYTES
                    continue
                try:
                    await asyncio.wait_for(woke.wait(), BEAT)
                except asyncio.TimeoutError:
                    yield "event: beat\ndata:\n\n"

    return StreamingResponse(send(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
