"""A request whose decoded path holds a control character reaches no route. The access checks compare the exact path,
while a route's pattern can match more (up to Starlette 1.11.0 also the path plus one line feed), so such a path is
answered as an unknown one before the router and the checks see it."""
from __future__ import annotations

import re

from starlette.exceptions import HTTPException
from starlette.requests import Request

from .middleware import _http_error, _peer, log

CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")    # every control character (C0, DEL, C1)
LOGGED_PATH = 200                                # characters of a refused path that the log line holds


class RefuseControlPaths:
    """ASGI middleware for `create_app`: see the module's text."""

    def __init__(self, app):
        self.app = app    # the application behind this check

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or not CONTROL.search(scope["path"]):
            await self.app(scope, receive, send)
            return
        # ascii() escapes every control character, so the line stays one line
        log.warning("refused a path with a control character from %s: %s %s", _peer(Request({**scope, "type": "http"})),
                    scope.get("method", "?"), ascii(scope["path"][:LOGGED_PATH]))
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await _http_error(HTTPException(404))(scope, receive, send)
