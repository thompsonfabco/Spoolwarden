"""One login or MFA verification at a time per account, waited for asynchronously, in lanes per client network.

Every login path (kit API and Setup Console, local and LDAP) and both MFA verify routes pass through `account_gate`
before any worker thread is used: a try waits here on the event loop, not in the shared thread pool, so tries aimed at
one account can never hold the threads every other request needs. Only the verification itself runs in a thread.

The cheap refusals (per-address rate limit, the network's own administrator delay, a locked account) are decided
before the gate (`users.login_precheck`), so a try that would be refused never takes a place in the queue.

The queue is capped per (account, client network): at most `MAX_WAITING_PER_NETWORK` tries of one network wait; one
more from that network gets the same answer as a wrong secret at once. A try from a network with no recent failures
for the account is "clean": it goes in the priority lane, served before every waiting try of a network with failures,
so another network's queue never refuses it and it waits at most for the verification already in progress (and any
other clean network's try ahead of it). An administrator's account-wide slow-down is slept inside the gate
(`slow_down`), on the event loop.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import threading
from collections.abc import AsyncIterator

import anyio

MAX_WAITING_PER_NETWORK = 3

_GUARD = threading.Lock()
_GATES: dict[tuple[int, str], dict] = {}   # (event loop, account name) -> gate state


class GateFull(Exception):
    """Too many tries of this network already wait for this account: answer as for a wrong secret."""


def _gate(key: tuple[int, str]) -> dict:
    gate = _GATES.get(key)
    if gate is None:
        gate = {"busy": False, "clean": collections.deque(), "dirty": collections.deque(),
                "waiting": collections.Counter()}
        _GATES[key] = gate
    return gate


def _idle(gate: dict) -> bool:
    return not gate["busy"] and not gate["clean"] and not gate["dirty"]


@contextlib.asynccontextmanager
async def account_gate(name: str, network: str = "", *, clean: bool = False) -> AsyncIterator[None]:
    key = (id(asyncio.get_running_loop()), (name or "").strip().lower())
    turn: anyio.Event | None = None
    with _GUARD:
        gate = _gate(key)
        if gate["busy"] or gate["clean"] or gate["dirty"]:
            if gate["waiting"][network] >= MAX_WAITING_PER_NETWORK:
                raise GateFull(name)
            turn = anyio.Event()
            gate["waiting"][network] += 1
            gate["clean" if clean else "dirty"].append(turn)
        else:
            gate["busy"] = True
    if turn is not None:
        try:
            await turn.wait()
        except BaseException:
            with _GUARD:
                gate["waiting"][network] -= 1
                for lane in ("clean", "dirty"):
                    if turn in gate[lane]:
                        gate[lane].remove(turn)
                        break
                else:
                    _hand_on(gate)          # the turn was already handed to this try: pass it on
                if _idle(gate) and _GATES.get(key) is gate:
                    del _GATES[key]
            raise
        with _GUARD:
            gate["waiting"][network] -= 1
    try:
        yield
    finally:
        with _GUARD:
            _hand_on(gate)
            if _idle(gate) and _GATES.get(key) is gate:
                del _GATES[key]


def _hand_on(gate: dict) -> None:
    """The verification in progress is done: the next clean try goes first, then the next waiting one."""
    for lane in ("clean", "dirty"):
        if gate[lane]:
            gate[lane].popleft().set()
            return
    gate["busy"] = False


def queued(name: str) -> int:
    """How many tries wait for `name` on this event loop (diagnostics and tests)."""
    key = (id(asyncio.get_running_loop()), (name or "").strip().lower())
    with _GUARD:
        gate = _GATES.get(key)
        return 0 if gate is None else len(gate["clean"]) + len(gate["dirty"])


async def slow_down(name: str, seconds: float) -> None:
    """Sleep an administrator's account-wide slow-down on the event loop (inside the account's gate)."""
    if seconds > 0:
        await anyio.sleep(seconds)
