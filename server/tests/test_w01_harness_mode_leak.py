"""A test cannot leave its datastore mode behind for the tests after it (datastore_harness/leak_guard.py)."""
from __future__ import annotations

import pytest

import conftest
from datastore_harness import leak_guard
from spoolwarden import datastore_mode as dm

# the harness's own record patch is not set, so that a check made inside a test finds only what the test patched
pytestmark = pytest.mark.datastore_record


def _enterprise(path=None):
    return dm.ModeState(dm.ENTERPRISE_PG)


def test_the_harness_runs_the_check_after_every_test():
    assert conftest.pytest_runtest_teardown is leak_guard.pytest_runtest_teardown


def test_two_patches_undone_in_the_wrong_order_are_found_and_put_back():
    real = dm.read_mode
    first, second = pytest.MonkeyPatch(), pytest.MonkeyPatch()
    first.setattr(dm, "read_mode", _enterprise)
    second.setattr(dm, "read_mode", _enterprise)
    first.undo()
    second.undo()    # puts the first patch back
    assert dm.read_mode is _enterprise
    assert leak_guard.restore() == ["read_mode"]
    assert dm.read_mode is real and leak_guard.restore() == []


def test_the_test_that_left_the_mode_patched_fails():
    teardown = leak_guard.pytest_runtest_teardown(item=None)
    next(teardown)    # every fixture of the test is torn down here
    dm.read_mode = _enterprise
    with pytest.raises(pytest.fail.Exception, match="read_mode"):
        teardown.send(None)
    assert dm.read_mode is not _enterprise
