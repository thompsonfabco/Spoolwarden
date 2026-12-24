"""Keep one process's memory and `/proc` entries from the other processes of its account (F120 review, findings 1
and 4). The Hub and the catalog update run as the same account, and the update is open to the internet: without this it
could read the Hub's master key through `/proc/<Hub pid>/root`, and a crash of either left a report holding secrets."""
from __future__ import annotations

import ctypes
import logging
import sys

log = logging.getLogger(__name__)  # says when the kernel did not take it

PR_SET_DUMPABLE = 4     # <linux/prctl.h>


def close_to_account() -> None:
    """Make this process non-dumpable: only root may trace it or open its `/proc/<pid>/root`, `environ`, `mem` and
    `fd`, and its crash leaves no core. A program it starts is dumpable again. Nothing happens off Linux."""
    if not sys.platform.startswith("linux"):
        return
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        log.warning("this process stays readable by its account: errno %s", ctypes.get_errno())
