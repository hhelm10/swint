"""One log line for each unhandled error: where it happened, never what the message said. A database error can quote
the text it choked on, and that text may be somebody's transcript."""

import json
import logging
import secrets
import traceback
from pathlib import PurePath

log = logging.getLogger("uvicorn.error")


def places(e):
    """The last few frames as file:line function."""
    return [f"{PurePath(f.filename).name}:{f.lineno} {f.name}" for f in traceback.extract_tb(e.__traceback__)[-6:]]


class Errors:
    """Outermost middleware. Answers 500 with an id that is also in the log, and keeps the traceback out of it."""

    def __init__(self, app, service):
        self.app, self.service = app, service

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False

        async def sending(m):
            nonlocal started
            started = started or m["type"] == "http.response.start"
            await send(m)

        try:
            await self.app(scope, receive, sending)
        except Exception as e:
            # a group made by a task group
            while isinstance(getattr(e, "exceptions", None), tuple) and len(e.exceptions) == 1:
                e = e.exceptions[0]
            ref, route = secrets.token_hex(6), getattr(scope.get("route"), "path", None)  # the pattern, not the address
            log.error(
                json.dumps(
                    {
                        "level": "error",
                        "message": "unhandled error",
                        "service": self.service,
                        "id": ref,
                        "type": type(e).__name__,
                        "code": getattr(e, "sqlstate", None),
                        "method": scope["method"],
                        "route": route,
                        "at": places(e),
                    }
                )
            )
            if started:  # too late for an answer: the server closes the connection
                return
            body = json.dumps({"detail": "internal error", "id": ref}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"cache-control", b"no-store"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
