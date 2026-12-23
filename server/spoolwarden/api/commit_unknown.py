"""ASGI middleware: a request whose database commit got no answer is told that the change may have been stored, never
that it was refused. It covers every route's own way of answering a StoreError."""
from __future__ import annotations

import json

from starlette.responses import JSONResponse

from ..enterprise.store.errors import unconfirmed_commits

CODE = "ent_db_unconfirmed"  # `error` and `code` of the answer
TEXT = "The database did not confirm the change. It may have been stored: check before you try again."  # its English message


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

        async def tell(message):
            if message["type"] == "http.response.start" and noted and message["status"] >= 400:
                held.update(message)
                return
            if not held:
                await send(message)
                return
            body.extend(message.get("body", b""))
            if not message.get("more_body"):
                await _unconfirmed(bytes(body), held["headers"])(scope, receive, send)

        token = unconfirmed_commits.set(noted)
        try:
            await self.app(scope, receive, tell)
        finally:
            unconfirmed_commits.reset(token)


def _unconfirmed(body: bytes, headers) -> JSONResponse:
    from ..station.page import catalogue_text

    try:
        fields = json.loads(body)
    except ValueError:
        fields = None
    fields = fields if isinstance(fields, dict) else {}
    fields.pop("reason", None)
    reply = JSONResponse({**fields, "error": CODE, "code": CODE, "message": catalogue_text(CODE, TEXT)}, status_code=500,
                         headers={"Cache-Control": "no-store"})
    reply.raw_headers.extend((name, value) for name, value in headers if name.lower() not in
                             (b"content-type", b"content-length", b"cache-control", b"retry-after"))
    return reply
