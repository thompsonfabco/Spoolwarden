"""Names a test that runs long, with the stack of every thread; the test keeps running (conftest.py takes these hooks).

pytest's own option for this, `faulthandler_timeout`, must stay off: its thread walks the frames of the other threads
without the interpreter lock, while they run. On Python 3.12 that ends the process with signal 11, and xdist reports a
crashed worker. The thread here holds the lock while it reads. It cannot report a test that never gives the lock back.
"""
from __future__ import annotations

import os
import sys
import threading
import traceback

import pytest

LIMIT = 300.0       # seconds one test may run before it is reported
_out: int | None = None     # a copy of the run's stderr, taken while pytest does not capture it


def pytest_configure(config):
    global _out
    _out = os.dup(sys.__stderr__.fileno())


def pytest_unconfigure(config):
    global _out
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

    watcher = threading.Thread(target=watch, name="late-report", daemon=True)
    watcher.start()
    try:
        return (yield)
    finally:
        done.set()
        watcher.join()
