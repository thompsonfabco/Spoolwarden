"""One login or MFA verification at a time per account, waited for asynchronously.

Every login path (kit API and Setup Console, local and LDAP) and both MFA verify routes pass through `account_gate`
before any worker thread is used: a try waits here on the event loop, not in the shared thread pool, so tries aimed at
one account can never hold the threads every other request needs. Only the verification itself runs in a thread.
At most `MAX_WAITING_PER_ACCOUNT` tries wait per account; one more gets the same answer as a wrong password at once.
An administrator's account-wide slow-down is slept here too (`slow_down`), inside the gate, on the event loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator

import anyio

MAX_WAITING_PER_ACCOUNT = 3

_GUARD = threading.Lock()
_GATES: dict[tuple[int, str], list] = {}   # (event loop, account name) -> [lock, number waiting]


class GateFull(Exception):
    """Too many tries already wait for this account: answer as for a wrong password."""


@contextlib.asynccontextmanager
async def account_gate(name: str) -> AsyncIterator[None]:
    key = (id(asyncio.get_running_loop()), (name or "").strip().lower())
    with _GUARD:
        gate = _GATES.get(key)
        if gate is None:
            gate = [anyio.Lock(), 0]
            _GATES[key] = gate
        lock = gate[0]
        if lock.locked() and gate[1] >= MAX_WAITING_PER_ACCOUNT:
            raise GateFull(name)
        gate[1] += 1
    acquired = False
    try:
        await lock.acquire()
        acquired = True
    finally:
        with _GUARD:
            gate[1] -= 1
            if not acquired and not lock.locked() and gate[1] == 0 and _GATES.get(key) is gate:
                del _GATES[key]
    try:
        yield
    finally:
        lock.release()
        with _GUARD:
            if not lock.locked() and gate[1] == 0 and _GATES.get(key) is gate:
                del _GATES[key]


async def slow_down(name: str, seconds: float) -> None:
    """Sleep an administrator's account-wide slow-down on the event loop (inside the account's gate)."""
    if seconds > 0:
        await anyio.sleep(seconds)
