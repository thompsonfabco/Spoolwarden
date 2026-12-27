"""A reverse proxy on this machine that is not a trusted proxy (F-110).

Loopback always counts as the home network (lan.is_lan), so a proxy on the Hub itself that is not in
network.trusted_proxies makes every client it forwards look local to the setup, sign-in and SCIM gates. The Hub's own
port has nothing in front of it (__main__.py), so a request from loopback that carries X-Forwarded-For comes from such
a proxy. setup_page._effective_client_ip notes each one in PostgreSQL (`ops.note`, at most once per NOTE_EVERY_S);
status.rows() turns a note of the last SEEN_FOR_S into one warning row while loopback is still not a trusted proxy:
`spoolwarden status`, the Hub's Overview, the apps' checks and the health history.
"""
from __future__ import annotations

import ipaddress
import os
import time
from datetime import datetime, timezone

from .. import config

NOTE_NAME = "forwarded_loopback"
NOTE_EVERY_S = 600              # one write per ten minutes at most, whatever the request rate
SEEN_FOR_S = 7 * 24 * 3600      # the status row stays a week after the last such request
_last_note = 0.0


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def note(peer: str) -> None:
    """Record that a request from the loopback address `peer` carried X-Forwarded-For while it is not a trusted proxy.
    Never raises: the request goes on whatever happens here."""
    global _last_note
    now = time.monotonic()
    if _last_note and now - _last_note < NOTE_EVERY_S:
        return
    try:
        from .. import modules
        if "enterprise" not in modules.enabled(config.load_bootstrap()):
            return                      # module off: nothing changes (trusted_proxies is an Enterprise setting)
        from . import store
        from .store.repos import ops as ops_repo

        with store.get("service").write.task("maintenance") as tx:
            ops_repo.note_set(tx, NOTE_NAME, str(peer)[:45])
        _last_note = now
    except Exception:  # noqa: BLE001 - a note that cannot be written leaves the request alone
        pass


def last_seen() -> datetime | None:
    """When the last such request was noted, or None (none, or the note cannot be read)."""
    try:
        from .. import modules
        if "enterprise" not in modules.enabled(config.load_bootstrap()):
            return None
        from . import store
        from .store.repos import ops as ops_repo

        if _is_root():
            with store.get("helper").read.helper() as tx:
                row = ops_repo.note_get(tx, NOTE_NAME)
        else:
            from .. import moved_store
            with moved_store.task_read(store.get("service"), "status") as tx:
                row = ops_repo.note_get(tx, NOTE_NAME)
        if row is None:
            return None
        updated_at = row[0]
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        return updated_at
    except Exception:  # noqa: BLE001 - unreadable: nothing to warn about from here
        return None


def loopback_trusted(trusted_proxies) -> bool:
    """Whether network.trusted_proxies holds 127.0.0.1 or ::1."""
    nets = []
    for cidr in trusted_proxies or ():
        try:
            nets.append(ipaddress.ip_network(str(cidr).strip(), strict=False))
        except ValueError:
            continue
    loops = (ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1"))
    return any(ip in net for net in nets for ip in loops if ip.version == net.version)


def warning_due(now: datetime | None = None) -> bool:
    """The status row's condition: such a request within SEEN_FOR_S, and loopback still not a trusted proxy."""
    seen = last_seen()
    if seen is None:
        return False
    now = now or datetime.now(timezone.utc)
    if (now - seen).total_seconds() > SEEN_FOR_S:
        return False
    try:
        from . import policy
        trusted = (policy.load_policy().get("network") or {}).get("trusted_proxies") or []
    except Exception:  # noqa: BLE001 - an unreadable policy trusts no proxy (setup_page does the same)
        trusted = []
    return not loopback_trusted(trusted)
