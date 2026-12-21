"""The maintenance window of the inventory's write gate (inventory.write_gate), taken by root for an update or a
rollback. Writers in progress finish first; new ones get 503 until it is released or runs out. A window lasts
`LEASE` and is renewed while its holder lives; one that ran out is never revived."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import secrets
import socket
import threading

from spoolwarden import moved_store
from spoolwarden.enterprise.store.errors import StoreError

LEASE = "60 seconds"    # how long a window lasts without a renewal
RENEW = 20              # seconds between renewals
log = logging.getLogger(__name__)    # the window's logger


class Busy(StoreError):
    """Another holder has a live window, or writers did not finish in time."""

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason     # the refusal's word, "maintenance"


class Lost(StoreError):
    """The window is no longer this holder's."""

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason     # the refusal's word, "maintenance"


def acquire(cursor, holder: str) -> str:
    """Take the window; its new token."""
    token = secrets.token_hex(16)
    cursor.execute("SELECT state FROM inventory.write_gate FOR UPDATE")
    row = cursor.fetchone()
    if row is None:
        raise Busy("the inventory write gate is missing", reason="maintenance")
    # the clock is read after the lock; a window without an end is not over
    cursor.execute("SELECT state = 'idle' OR expires <= clock_timestamp() FROM inventory.write_gate")
    if cursor.fetchone()[0] is not True:
        raise Busy("the inventory is in maintenance", reason="maintenance")
    cursor.execute("UPDATE inventory.write_gate SET state = 'maintenance', holder = %s, token = %s,"
                   " started = clock_timestamp(), expires = clock_timestamp() + %s::interval", (holder, token, LEASE))
    return token


def renew(cursor, token: str) -> None:
    """Extend the window while it is this token's and has not run out."""
    cursor.execute("SELECT 1 FROM inventory.write_gate FOR UPDATE")
    cursor.execute("UPDATE inventory.write_gate SET expires = clock_timestamp() + %s::interval"
                   " WHERE token = %s AND state = 'maintenance' AND expires > clock_timestamp()", (LEASE, token))
    if cursor.rowcount != 1:
        raise Lost("the maintenance window ran out or was taken over", reason="maintenance")


def release(cursor, token: str) -> None:
    """End the window if it is still this token's; a successor's stays."""
    cursor.execute("UPDATE inventory.write_gate SET state = 'idle', holder = NULL, token = NULL, started = NULL,"
                   " expires = NULL WHERE token = %s", (token,))


@contextmanager
def maintenance(purpose: str):
    """Hold the window for the block, as root. Gives `check()`, which raises `Lost` when the window is not certainly
    held; the block's end raises it too."""
    with moved_store.write("helper") as tx:
        token = acquire(tx.cur, f"{purpose}@{socket.gethostname()}")
    done = threading.Event()

    def check():
        with moved_store.write("helper") as tx:
            renew(tx.cur, token)

    def keep():
        while not done.wait(RENEW):
            try:
                check()
            except Exception as exc:    # the next check, or the block's end, decides
                log.warning("the inventory maintenance window was not renewed (%s)", type(exc).__name__)

    thread = threading.Thread(target=keep, name="inventory-window", daemon=True)
    thread.start()
    try:
        yield check
        check()
    finally:
        done.set()
        thread.join(timeout=10)
        try:
            with moved_store.write("helper") as tx:
                release(tx.cur, token)
        except Exception as exc:    # it runs out by itself
            log.warning("the inventory maintenance window was not released (%s)", type(exc).__name__)
