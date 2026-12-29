"""Running a whole transaction again after PostgreSQL gave it up to another one (deadlock, serialization failure).

Only a unit that opens its own transaction, changes nothing outside the database and can start over belongs here. A
lock or statement timeout, a lost connection and an unknown commit outcome are never run again."""
from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from typing import TypeVar

log = logging.getLogger("spoolwarden.enterprise.store.retry")  # names each repeated run

RETRYABLE_SQLSTATES = frozenset({"40001", "40P01"})  # serialization failure, deadlock: PostgreSQL rolled all back
ATTEMPTS = 3                                         # runs of one unit at most, the first included
PAUSE = 0.05                                         # seconds, times the runs so far, plus as much again at random

T = TypeVar("T")                                     # what a unit returns


def is_retryable(exc: BaseException) -> bool:
    """True when the failed transaction may run again. `external_effect` marks one that already wrote outside the
    database."""
    return getattr(exc, "sqlstate", None) in RETRYABLE_SQLSTATES and not getattr(exc, "external_effect", False)


def run(unit: Callable[[], T]) -> T:
    """`unit()`, run again up to ATTEMPTS times in all while it fails as `is_retryable`; the last error surfaces."""
    attempt = 1
    while True:
        try:
            return unit()
        except Exception as exc:
            if attempt >= ATTEMPTS or not is_retryable(exc):
                raise
            log.info("transaction run %d of %d lost to another (%s); running it again",
                     attempt, ATTEMPTS, getattr(exc, "sqlstate", None))
        time.sleep(PAUSE * attempt * (1 + random.random()))
        attempt += 1
