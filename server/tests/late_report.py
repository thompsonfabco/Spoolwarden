"""Names a test that runs long, with the stack of every thread; the test keeps running (conftest.py takes these hooks).

pytest's own option for this, `faulthandler_timeout`, must stay off: its thread walks the frames of the other threads
without the interpreter lock, while they run. On Python 3.12 that ends the process with signal 11, and xdist reports a
crashed worker. The thread here holds the lock while it reads. A test that never gives the lock back (a C call, a
catastrophic regular expression) cannot be reported by it; for that case faulthandler's timer is armed GRACE seconds
later, and the thread here cancels it as soon as it has reported, so it fires only when the lock was held.
"""
from __future__ import annotations

import faulthandler
import os
import sys
import threading
import traceback

import pytest

DEFAULT_LIMIT = 300.0       # seconds one test may run before it is reported, unless the environment names another
LIMIT_ENV = "SPOOLWARDEN_LATE_REPORT_S"     # environment variable that sets the limit (a runner with its own timeout sets it lower)


def _limit(raw: str | None) -> float:
    """The limit `raw` names (seconds, above 0), else the default: a missing, unreadable or non-positive value never turns the report off."""
    try:
        value = float(raw) if raw else DEFAULT_LIMIT
    except ValueError:
        return DEFAULT_LIMIT
    return value if value > 0 and value == value and value != float("inf") else DEFAULT_LIMIT


LIMIT = _limit(os.environ.get(LIMIT_ENV))       # seconds one test may run before it is reported
GRACE = 10.0        # seconds more until faulthandler reports a test whose report did not come (the lock was held)
_out: int | None = None     # a copy of the run's stderr, taken while pytest does not capture it
_sink = None        # a file object on that copy, for faulthandler


def _stderr_fd() -> int:
    """The run's real stderr as pytest's faulthandler finds it: the descriptor of sys.stderr (execnet's Windows worker points
    fd 2 at NUL and keeps the real one only there), else fd 2."""
    try:
        fd = sys.stderr.fileno()
        if fd != -1:
            return fd
    except (AttributeError, ValueError, OSError):
        pass
    return sys.__stderr__.fileno()


def pytest_configure(config):
    global _out, _sink
    try:
        _out = os.dup(_stderr_fd())
        _sink = open(_out, "w", closefd=False)
    except (AttributeError, ValueError, OSError):     # no stderr at all: nothing to report to
        _out = _sink = None


def pytest_unconfigure(config):
    global _out, _sink
    if _sink is not None:
        _sink.close()
        _sink = None
    if _out is not None:
        os.close(_out)
        _out = None


def report(nodeid: str) -> str:
    """What every thread but the caller is doing now."""
    names = {t.ident: t.name for t in threading.enumerate()}
    stacks = [f"Thread {names.get(ident, ident)}\n{''.join(traceback.format_stack(frame))}"
              for ident, frame in sys._current_frames().items() if ident != threading.get_ident()]
    return f"\n{nodeid} has run for over {LIMIT:g} s\n{''.join(stacks)}"


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_protocol(item):
    done = threading.Event()

    def watch():
        if not done.wait(LIMIT) and _out is not None:
            os.write(_out, report(item.nodeid).encode("utf-8", "replace"))
            faulthandler.cancel_dump_traceback_later()      # reported: the lock was free

    watcher = threading.Thread(target=watch, name="late-report", daemon=True)
    watcher.start()
    if _sink is not None:
        faulthandler.dump_traceback_later(LIMIT + GRACE, file=_sink)
    try:
        return (yield)
    finally:
        done.set()
        watcher.join()
        faulthandler.cancel_dump_traceback_later()
