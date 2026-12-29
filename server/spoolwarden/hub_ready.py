"""After a restore, wait for the Hub services, API, database mode and inventory to be ready (RTA-X0033).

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
# These checks and the service rows determine whether the restored Hub is ready.
CORE_KEYS = ("hub.api", "hub.datastore-mode", "hub.inventory", "hub.inventory-unfinished")


def _core(key: str) -> bool:
    """A restore check covers Hub services, the API, database mode or inventory."""
    return key.startswith("hub.service") or key in CORE_KEYS


def failing(cfg: dict | None = None) -> list:
    """Collect core failures in order, skipping ignored emergency files and stopping before slower groups."""
    from . import status
    bad = []
    with status.as_found():    # a restore or move asks under its own lock, and its stopped services are the answer
        for row in status.rows(cfg, live_key=False):
            if row.key == "hub.ignored-emergency-files":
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
