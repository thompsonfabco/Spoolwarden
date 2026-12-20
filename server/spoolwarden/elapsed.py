"""The clock for ages: how long ago something happened, whatever the computer's date and time are set to."""
from __future__ import annotations

import time

_BOOT_CLOCK = getattr(time, "CLOCK_BOOTTIME", None)     # Linux: also runs while the computer sleeps; None elsewhere


def seconds() -> float:
    """Seconds on a clock that no setting moves. Only a difference of two values in one run of the computer means
    anything. Windows has no boot clock here; its monotonic clock runs on while the computer sleeps."""
    return time.clock_gettime(_BOOT_CLOCK) if _BOOT_CLOCK is not None else time.monotonic()
