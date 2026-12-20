"""ASGI middleware for the fake services (tests only): the whole request body is read before the fake answers anything.

A fake that answers earlier (404, 401, a route it does not have) ends the connection while the client still sends its
body. The client then meets a closed connection and reports the service as unreachable instead of its answer."""
from __future__ import annotations


class WholeBody:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        early = []      # what came in before the app was asked, handed on to it in the same order
        while not early or early[-1]["type"] == "http.request" and early[-1].get("more_body"):
            early.append(await receive())

        async def again():
            return early.pop(0) if early else await receive()
        await self.app(scope, again, send)
