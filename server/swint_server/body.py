"""What a request may send, checked before anything walks it.

Validation, storing and answering all go through nested JSON by calling themselves. How deep that can go depends on the
Python they run on, so a body that is nested too deeply is refused here, right after parsing, by a loop that does
not."""

import re

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

MAX_DEPTH = 100
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def too_deep(v, most=MAX_DEPTH):
    level = [v]
    for _ in range(most + 1):
        level = [
            x
            for c in level
            if isinstance(c, (dict, list))
            for x in (c.values() if isinstance(c, dict) else c)
            if isinstance(x, (dict, list))
        ]
        if not level:
            return False
    return True


class _Checked(Request):
    async def json(self):
        try:
            v = await super().json()
            deep = too_deep(v)
        except RecursionError:
            deep = True
        if deep:
            raise HTTPException(422, f"nested more than {MAX_DEPTH} levels deep")
        return v


class Shallow(APIRoute):
    """The class of every route, see `test_every_route_checks_the_depth`."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def checked(request):
            return await handle(_Checked(request.scope, request.receive))

        return checked


async def refused(request, exc):
    """Says what is wrong and where, without sending back what was sent: it may be large, secret, or text that cannot
    be encoded."""
    said = [
        {
            "type": e["type"],
            "loc": [UNSTORABLE.sub("\ufffd", x)[:200] if isinstance(x, str) else x for x in e["loc"]][:20],
            "msg": UNSTORABLE.sub("\ufffd", e["msg"])[:500],
        }
        for e in exc.errors()[:20]
    ]
    return JSONResponse({"detail": said}, 422)
