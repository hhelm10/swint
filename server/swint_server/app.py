"""swint API: the app, with every router, and what holds for every request."""

import os

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import (
    alerts,
    commands,
    connect,
    connections,
    db,
    deletion,
    findings,
    ingest,
    launches,
    messages,
    people,
    reads,
    recent,
    rounds,
    runners,
    removals,
    stored,
    stream,
    swarms,
)
from .body import Shallow, refused
from .errors import Errors

MAX_BODY = 4 * 1024 * 1024
app = FastAPI(title="swint", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)
app.router.route_class = Shallow
app.add_exception_handler(RequestValidationError, refused)
app.include_router(ingest.router)
app.include_router(commands.router)
app.include_router(connections.router)
app.include_router(connect.router)
app.include_router(people.router)
app.include_router(reads.router)
app.include_router(stream.router)
app.include_router(swarms.router)
app.include_router(findings.router)
app.include_router(alerts.router)
app.include_router(recent.router)
app.include_router(rounds.router)
app.include_router(runners.router)
app.include_router(launches.router)
app.include_router(messages.router)
app.include_router(stored.router)
app.include_router(removals.router)


@app.on_event("startup")
def startup():
    if os.environ.get("SWINT_OWNER_DSN"):  # in a container, bootstrap.py has already done this
        db.migrate()
    db.check_app_role()
    deletion.start()


@app.middleware("http")
async def limit_body(request: Request, call_next):
    n = request.headers.get("content-length")
    if n is not None and (not n.isdigit() or int(n) > MAX_BODY):
        return JSONResponse({"detail": "body too large"}, status_code=413)
    if n is None and request.method == "POST":
        return JSONResponse({"detail": "content-length required"}, status_code=411)
    return await call_next(request)


app.add_middleware(Errors, service="swint-api")  # added last, so it is around everything above


@app.get("/healthz")
def healthz():
    with db.anon() as c:
        c.execute("select 1")
    return {"ok": True}
