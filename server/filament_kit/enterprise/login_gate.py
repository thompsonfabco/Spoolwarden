"""One login or MFA verification at a time per account, waited for asynchronously, in lanes by how well the client's
network is known for that account.

Every login path (kit API and Setup Console, local and LDAP) and both MFA verify routes pass through `account_gate`
before any worker thread is used: a try waits here on the event loop, not in the shared thread pool, so tries aimed at
one account can never hold the threads every other request needs. Only the verification itself runs in a thread.

The cheap refusals (per-address rate limit, the network's own administrator delay, a locked account) are decided
before the gate (`users.login_precheck`), which also names the lane:

- "proven": the network had a successful login for this account within `users.KNOWN_NETWORK_TTL_S`. Served first; it
  waits only for the verification in progress (and other proven tries), and is never refused by another network's
  queue. No account-wide slow-down is slept for it.
- "known": inside the admin allow-list or the configured `web.lan`. Served after proven tries, before unknown ones;
  never refused by another network's queue.
- "unknown": every other network. One queue per account, at most `MAX_UNKNOWN_WAITING` waiting in total; one more gets
  the wrong-secret answer at once. These tries carry the account-wide slow-down.

Proven and known tries are capped per (account, client network) at `MAX_WAITING_PER_NETWORK`.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import threading
from collections.abc import AsyncIterator

import anyio

MAX_WAITING_PER_NETWORK = 3
MAX_UNKNOWN_WAITING = 3
LANES = ("proven", "known", "unknown")

_GUARD = threading.Lock()
_GATES: dict[tuple[int, str], dict] = {}   # (event loop, account name) -> gate state


class GateFull(Exception):
    """Too many tries already wait in this try's place: answer as for a wrong secret."""


def _gate(key: tuple[int, str]) -> dict:
    gate = _GATES.get(key)
    if gate is None:
        gate = {"busy": False, "waiting": collections.Counter(), **{lane: collections.deque() for lane in LANES}}
        _GATES[key] = gate
    return gate


def _idle(gate: dict) -> bool:
    return not gate["busy"] and not any(gate[lane] for lane in LANES)


@contextlib.asynccontextmanager
async def account_gate(name: str, network: str = "", *, lane: str = "unknown") -> AsyncIterator[None]:
    if lane not in LANES:
        lane = "unknown"
    key = (id(asyncio.get_running_loop()), (name or "").strip().lower())
    place = "*unknown*" if lane == "unknown" else network
    cap = MAX_UNKNOWN_WAITING if lane == "unknown" else MAX_WAITING_PER_NETWORK
    turn: anyio.Event | None = None
    with _GUARD:
        gate = _gate(key)
        if not _idle(gate):
            if gate["waiting"][place] >= cap:
                raise GateFull(name)
            turn = anyio.Event()
            gate["waiting"][place] += 1
            gate[lane].append(turn)
        else:
            gate["busy"] = True
    if turn is not None:
        try:
            await turn.wait()
        except BaseException:
            with _GUARD:
                gate["waiting"][place] -= 1
                if turn in gate[lane]:
                    gate[lane].remove(turn)
                else:
                    _hand_on(gate)          # the turn was already handed to this try: pass it on
                if _idle(gate) and _GATES.get(key) is gate:
                    del _GATES[key]
            raise
        with _GUARD:
            gate["waiting"][place] -= 1
    try:
        yield
    finally:
        with _GUARD:
            _hand_on(gate)
            if _idle(gate) and _GATES.get(key) is gate:
                del _GATES[key]


def _hand_on(gate: dict) -> None:
    """The verification in progress is done: proven tries go first, then known, then the unknown queue."""
    for lane in LANES:
        if gate[lane]:
            gate[lane].popleft().set()
            return
    gate["busy"] = False


def queued(name: str) -> int:
    """How many tries wait for `name` on this event loop (diagnostics and tests)."""
    key = (id(asyncio.get_running_loop()), (name or "").strip().lower())
    with _GUARD:
        gate = _GATES.get(key)
        return 0 if gate is None else sum(len(gate[lane]) for lane in LANES)


async def slow_down(name: str, seconds: float) -> None:
    """Sleep an administrator's account-wide slow-down on the event loop (inside the account's gate)."""
    if seconds > 0:
        await anyio.sleep(seconds)
