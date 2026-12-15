"""After a restore: wait, for a bounded time, until the Hub's own services, its API and its inventory answer (RTA-X0033).

Only those rows say whether the restore brought the Hub back. The rest of `spoolwarden status` (a Weigh Station that is
off, an AI key that is missing, devices or printers to update) is about things a restore does not bring back. The
restore runs this as `python -I -m spoolwarden.hub_ready` through its runner. Exit 0 when the rows answer,
1 when one still does not once the time is up (each one is named).
"""
from __future__ import annotations

import sys
import time

WAIT_SECONDS = 90.0     # how long a restore waits for the restarted Hub (its units are Type=simple: started is not ready)
POLL_SECONDS = 3.0      # the pause between two looks
COMMAND = [sys.executable, "-I", "-m", "spoolwarden.hub_ready"]   # how a restore runs this; -I: root imports nothing from its folder
CORE_KEYS = ("hub.api", "hub.inventory", "hub.inventory-unfinished")   # with the service rows, the rows that judge it


def _core(key: str) -> bool:
    """A row the restore is judged by: a Hub service (or the note that they are not checked), the API, the inventory."""
    return key.startswith("hub.service") or key in CORE_KEYS


def failing(cfg: dict | None = None) -> list:
    """Check the core rows, skipping the diagnostics between API and inventory. Stop before the slower groups."""
    from . import status
    bad = []
    for row in status.rows(cfg, live_key=False):
        if row.key in ("hub.datastore-mode", "hub.ignored-emergency-files"):
            continue
        if not _core(row.key):
            break
        if row.state == status.FAIL:
            bad.append(row)
    return bad


def wait(cfg: dict | None = None, *, clock=time.monotonic, sleep=time.sleep) -> list:
    """Look until the Hub's own rows all answer or WAIT_SECONDS have passed; the rows still failing at the end."""
    deadline = clock() + WAIT_SECONDS
    while True:
        bad = failing(cfg)
        if not bad or clock() >= deadline:
            return bad
        sleep(POLL_SECONDS)


def main() -> int:
    bad = wait(clock=time.monotonic, sleep=time.sleep)
    for row in bad:
        print(f"not answering after {WAIT_SECONDS:.0f} s: {row.text}" + (f"\n  Fix: {row.fix}" if row.fix else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
