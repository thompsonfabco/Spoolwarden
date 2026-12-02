"""The caps on pending sign-ins, SAML requests, and OIDC flows enforced by the PostgreSQL store.

A pending sign-in counts against the client's exact address first (MAX_PENDING_PER_CLIENT) and, for IPv6, against
its /64 as a second, larger limit (MAX_PENDING_PER_NETWORK): one host can hold a whole /64 of addresses, and the
PostgreSQL write functions refuse new entries at the cap rather than evicting another client's live sign-in.
"""
from __future__ import annotations

import ipaddress

MAX_PENDING_PER_CLIENT = 20     # pending sign-ins one client address may hold
MAX_PENDING_PER_NETWORK = 100   # pending sign-ins one IPv6 /64 may hold across all its addresses


class Full(Exception):
    """Every slot the caller could take is held by other clients' live sign-ins: refuse, never evict theirs."""


def check_cap(client_count: int, network_count: int = 0, *, has_network: bool = False) -> None:
    """Refuse with `Full` when a client or its IPv6 /64 has reached its pending sign-in limit."""
    if client_count >= MAX_PENDING_PER_CLIENT:
        raise Full("too many sign-ins from this address are in progress")
    if has_network and network_count >= MAX_PENDING_PER_NETWORK:
        raise Full("too many sign-ins from this network are in progress")


def map_cap_error(exc: Exception) -> Full | None:
    """Translate a PostgreSQL pending-cap refusal into `Full`, or return None if unrelated."""
    msg = str(exc or "").lower()
    if "pending" in msg and ("limit" in msg or "cap" in msg or "full" in msg or "too many" in msg):
        return Full(str(exc))
    return None


def network_of(client: str) -> str:
    """The /64 of an IPv6 client address ("" for IPv4, loopback names and anything that is not an address)."""
    try:
        addr = ipaddress.ip_address((client or "").strip())
    except ValueError:
        return ""
    if addr.version != 6 or addr.ipv4_mapped is not None:
        return ""
    return str(ipaddress.ip_network(f"{addr}/64", strict=False))


def pending_victim(aged: list[tuple[float, str, str]], client: str) -> str | None:
    """A full pending-sign-in store must still let a new client in: the key to evict is the oldest entry of the client
    holding the most entries (`aged` is (age, key, owner)); None when only the caller itself holds that many (the
    caller is then refused). A flood from many addresses so costs the flooders their own entries, never a newcomer."""
    counts: dict[str, int] = {}
    for _, _, owner in aged:
        counts[owner] = counts.get(owner, 0) + 1
    if not counts:
        return None
    top = max(counts.values())
    for _, key, owner in sorted(aged):
        if counts[owner] == top and owner != client:
            return key
    return None


def drops_for(aged: list[tuple[float, str, str]], client: str, store_limit: int) -> list[str]:
    """The keys to drop so one more of `client`'s entries fits (`aged` = (age, key, owner) of the live entries):
    first the client's own oldest beyond MAX_PENDING_PER_CLIENT; then, when its /64 is at MAX_PENDING_PER_NETWORK,
    the oldest of the biggest holder inside that /64, but only an address holding more than the caller will hold with
    this entry (so many addresses of one host never push out a neighbour's single login); otherwise the caller's own
    oldest, and a caller with none is refused (Full). Then, while the store is at `store_limit`, the oldest of the
    biggest holder overall; Full when the caller itself is the holder that would have to pay."""
    live = sorted(aged)
    drop: list[str] = []
    mine = [e for e in live if e[2] == client]
    while len(mine) >= MAX_PENDING_PER_CLIENT:
        drop.append(mine.pop(0)[1])
    live = [e for e in live if e[1] not in drop]
    net = network_of(client)
    if net:
        same_net = [e for e in live if network_of(e[2]) == net]
        while len(same_net) >= MAX_PENDING_PER_NETWORK:
            counts: dict[str, int] = {}
            for _, _, owner in same_net:
                counts[owner] = counts.get(owner, 0) + 1
            mine_n = counts.pop(client, 0)
            top = max(counts.values(), default=0)
            if top > mine_n + 1:
                victim = next(key for _, key, owner in same_net if owner != client and counts[owner] == top)
            elif mine_n:
                victim = next(key for _, key, owner in same_net if owner == client)
            else:
                raise Full("too many sign-ins from this network are in progress")
            drop.append(victim)
            same_net = [e for e in same_net if e[1] != victim]
            live = [e for e in live if e[1] != victim]
    while len(live) >= store_limit:
        victim = pending_victim(live, client)
        if victim is None:
            raise Full("too many sign-ins are in progress")
        drop.append(victim)
        live = [e for e in live if e[1] != victim]
    return drop
