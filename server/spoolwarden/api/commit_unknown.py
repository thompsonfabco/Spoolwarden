"""ASGI middleware: a request whose database commit got no answer is told that the change may have been stored, never
that it was refused. It covers every route's own way of answering a StoreError."""
from __future__ import annotations

import json

from starlette.responses import JSONResponse

from ..enterprise.auth.helper_client import READ_REQUEST
from ..enterprise.store.errors import UNCONFIRMED_CODE as CODE, unconfirmed_commits


class TellUnconfirmed:
    """Rewrite a refusing answer of a request that had a commit without an answer: 500, which no client of the Hub
    reads as proof that nothing changed, with the refusal's other fields kept."""

    def __init__(self, app):
        self.app = app    # the application whose answers are rewritten

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        noted: list = []        # the store appends to it for each commit without an answer
        held: dict = {}         # the refusal's start message while it is being replaced
        body = bytearray()      # the refusal's body

        begun = False           # whether an answer has started to go out

        async def tell(message):
            nonlocal begun
            if message["type"] == "http.response.start" and noted and message["status"] >= 400:
                held.update(message)
                return
            if not held:
                begun = begun or message["type"] == "http.response.start"
                await send(message)
                return
            body.extend(message.get("body", b""))
            if not message.get("more_body"):
                await _unconfirmed(bytes(body), held["headers"])(scope, receive, send)

        token = unconfirmed_commits.set(noted)
        reading = READ_REQUEST.set(scope.get("method") in ("GET", "HEAD"))
        try:
            await self.app(scope, receive, tell)
        except Exception:
            # nobody caught it: the server's own answer would say nothing about the commit. It is raised on for the log.
            if noted and not begun:
                await _unconfirmed(b"", ())(scope, receive, send)
            raise
        finally:
            unconfirmed_commits.reset(token)
            READ_REQUEST.reset(reading)


def _unconfirmed(body: bytes, headers) -> JSONResponse:
    from ..station.page import catalogue_text

    try:
        fields = json.loads(body)
    except ValueError:
        fields = None
    fields = fields if isinstance(fields, dict) else {}
    fields.pop("reason", None)
    if fields.get("save_state") == "open":      # a save with an id: sending it again is what is safe
        message = catalogue_text("save_unconfirmed",
                                 "The database did not confirm the change. Send it again: it will not add the spools "
                                 "twice.")
    else:
        message = catalogue_text("ent_db_unconfirmed",        # literals: the catalogue rule reads them here
                                 "The database did not confirm the change. It may have been stored: check before you "
                                 "try again.")
    reply = JSONResponse({**fields, "error": CODE, "code": CODE, "message": message}, status_code=500,
                         headers={"Cache-Control": "no-store"})
    reply.raw_headers.extend((name, value) for name, value in headers if name.lower() not in
                             (b"content-type", b"content-length", b"cache-control", b"retry-after"))
    return reply
