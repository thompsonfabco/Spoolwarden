"""No test may leave its own datastore mode behind for the tests after it.

`pytest_runtest_teardown` runs after every fixture of a test is gone, so it sees what the order of two MonkeyPatches
left: one that patched `read_mode`, a second one over it, and the first one undone first, puts the first patch back.
What it finds it puts back, and it fails the test that left it."""
from __future__ import annotations

import pytest

from spoolwarden import datastore_mode

_WATCHED = ("read_mode", "record_path", "windows", "_WINDOWS_STATE")  # how the mode is read; tests patch these
_REAL = {name: getattr(datastore_mode, name) for name in _WATCHED}    # as the program has them, before any test


def restore() -> list[str]:
    """Put back every watched name a patch was left on, and give those names."""
    left = [name for name, real in _REAL.items() if getattr(datastore_mode, name) is not real]
    for name in left:
        setattr(datastore_mode, name, _REAL[name])
    if left:
        datastore_mode.forget_cache()
    return left


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item):
    result = yield
    left = restore()
    if left:
        pytest.fail("this test left datastore_mode patched for the tests after it: " + ", ".join(left), pytrace=False)
    return result
