"""The clock for ages: how long ago something happened, whatever the computer's date and time are set to."""
from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
import time

_BOOT_CLOCK = getattr(time, "CLOCK_BOOTTIME", None)     # Linux: also runs while the computer sleeps; None elsewhere


def seconds() -> float:
    """Seconds on a clock that no setting moves. Only a difference of two values in one run of the computer means
    anything. Windows has no boot clock here; its monotonic clock runs on while the computer sleeps."""
    return time.clock_gettime(_BOOT_CLOCK) if _BOOT_CLOCK is not None else time.monotonic()


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]  # struct timespec of the C library


class _Itimerspec(ctypes.Structure):
    _fields_ = [("it_interval", _Timespec), ("it_value", _Timespec)]  # struct itimerspec: no repeat, one expiry


_TFD_TIMER_ABSTIME = 1          # the expiry is a date, not a delay
_TFD_TIMER_CANCEL_ON_SET = 2    # the kernel cancels the timer whenever the date and time are set
_FAR = 2**31 - 1                # expiry in 2038, the largest date a 32-bit time_t holds


def _arm(libc, fd) -> bool:
    spec = _Itimerspec(_Timespec(0, 0), _Timespec(_FAR, 0))
    return libc.timerfd_settime(fd, _TFD_TIMER_ABSTIME | _TFD_TIMER_CANCEL_ON_SET, ctypes.byref(spec), None) == 0


def _open_notice():
    """A Linux timer on the date and time that the kernel cancels when they are set, as (C library, descriptor); None
    where there is none. Opened when this module is first imported, before any printer report can arrive."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.timerfd_create(0, os.O_NONBLOCK | os.O_CLOEXEC)       # 0: CLOCK_REALTIME
        if fd < 0:
            return None
        if not _arm(libc, fd):
            os.close(fd)
            return None
        return libc, fd
    except (OSError, AttributeError):
        return None


_NOTICE = _open_notice()        # (C library, descriptor) of the timer above, None where the system offers none
_NOTICE_LOCK = threading.Lock()  # one reader of the timer at a time
_set_seen = -math.inf           # `seconds()` at the last look that found the date and time set


def last_set() -> float:
    """`seconds()` at or after the latest setting of the computer's date and time that the system has reported, -inf for
    none since this module was imported. The system tells only that a setting happened, not when: the time of the look
    that found it stands for it, so everything before the look counts as before the setting. Only Linux reports
    settings; elsewhere this stays -inf and callers compare the two clocks themselves, which misses a setting that is
    undone before they look."""
    global _set_seen
    if _NOTICE is None:
        return _set_seen
    libc, fd = _NOTICE
    with _NOTICE_LOCK:
        try:
            os.read(fd, 8)
            found = True                # the timer expired: the date passed 2038 or was set there
        except BlockingIOError:
            found = False
        except OSError:                 # ECANCELED: set; any other failure counts as set too, which only refuses more
            found = True
        if found:
            _set_seen = seconds()
            _arm(libc, fd)
        return _set_seen
