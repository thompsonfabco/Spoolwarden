"""Shared bounded HTTP request-body readers so no JSON/body route buffers an unbounded payload."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
from starlette.requests import Request

DEFAULT_JSON_CAP = 65536     # 64 KiB: covers all Kit API, Setup Page, and Web App JSON payloads
VOICE_JSON_CAP = 16384       # 16 KiB: voice settings PATCH / test payloads
SMALL_JSON_CAP = 4096        # 4 KiB: reader /reader/scan and /api/alerts/test tiny control payloads

_STRINGS_PATH = Path(__file__).resolve().parents[2] / "strings" / "en.json"    # the English catalogue
_TOO_LARGE_CACHE: str | None = None    # the 413 sentence, read once


class BodyTooLarge(Exception):
    """Raised before reading past `cap` bytes."""

    def __init__(self, cap: int):
        self.cap = cap
        super().__init__(too_large_text())


class BodyIdle(Exception):
    """Raised when the client sent nothing for `seconds` while the body was being read."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        super().__init__(f"no body bytes for {seconds:.0f} s")


class BodyStopped(Exception):
    """Raised when the service began to stop before the client had sent the whole body."""


class BadBody(Exception):
    """Raised when the body is not valid JSON or not the expected JSON shape."""


def too_large_text() -> str:
    """Catalogue sentence for HTTP 413 (`common_request_too_large`)."""
    global _TOO_LARGE_CACHE
    if _TOO_LARGE_CACHE is None:
        try:
            _TOO_LARGE_CACHE = json.loads(_STRINGS_PATH.read_text(encoding="utf-8")).get(
                "common_request_too_large", "Request too large."
            )
        except OSError:
            _TOO_LARGE_CACHE = "Request too large."
    return _TOO_LARGE_CACHE


async def read_bytes(request: Request, cap: int, *, stop=None) -> bytes:
    """Stream `request` up to `cap` bytes; raise `BodyTooLarge` as soon as `cap` is exceeded, `BodyStopped` when `stop`
    (an event with `wait()`) is set before the whole body came."""
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > cap:
                raise BodyTooLarge(cap)
        except ValueError:
            pass
    async def whole() -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > cap:
                raise BodyTooLarge(cap)
            chunks.append(chunk)
        return b"".join(chunks)

    if stop is None:
        return await whole()
    came: list[bytes] = []    # the whole body, once it is here
    failed: list[Exception] = []    # what reading it raised: carried out of the group, which would wrap it
    async with anyio.create_task_group() as group:
        async def read():
            try:
                came.append(await whole())
            except Exception as exc:
                failed.append(exc)
            group.cancel_scope.cancel()

        async def stopping():
            await stop.wait()
            group.cancel_scope.cancel()

        group.start_soon(read)    # first: a body that is already complete is read before a stop that is already set
        group.start_soon(stopping)
    if failed:
        raise failed[0]
    if came:
        return came[0]
    raise BodyStopped()


async def iter_bytes(request: Request, cap: int, *, idle_seconds: float | None = None) -> AsyncIterator[bytes]:
    """The chunks of `request` as they arrive, for a body too large to hold in memory: `BodyTooLarge` as soon as more
    than `cap` bytes came (or the declared length is over it), `BodyIdle` when `idle_seconds` pass with no chunk."""
    cl = request.headers.get("content-length")
    if cl is not None and cl.isdigit() and int(cl) > cap:
        raise BodyTooLarge(cap)
    chunks = request.stream().__aiter__()
    total = 0
    while True:
        with anyio.move_on_after(idle_seconds if idle_seconds is not None else float("inf")) as idle:
            try:
                chunk = await chunks.__anext__()
            except StopAsyncIteration:
                return
        if idle.cancelled_caught:
            raise BodyIdle(idle_seconds or 0.0)
        total += len(chunk)
        if total > cap:
            raise BodyTooLarge(cap)
        yield chunk


async def read_json_object(request: Request, cap: int = DEFAULT_JSON_CAP, *, allow_empty: bool = False,
                           stop=None) -> dict:
    """Stream a JSON object up to `cap` bytes; raise `BodyTooLarge`, `BadBody` or, with `stop`, `BodyStopped`."""
    raw = await read_bytes(request, cap, stop=stop)
    if not raw and allow_empty:
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise BadBody("the request body must be JSON") from None
    if not isinstance(body, dict):
        raise BadBody("the request body must be a JSON object")
    return body


async def read_json_any(request: Request, cap: int = DEFAULT_JSON_CAP, *, default=None):
    """Stream JSON up to `cap` bytes, returning `default` if invalid JSON (for callers with custom validation)."""
    raw = await read_bytes(request, cap)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default
