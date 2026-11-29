"""A skip, skipif or xfail inside server/tests/test_enterprise_*.py fails the run (conftest.py takes these hooks).

A skipped test does not fail tools/testenv.sh, so a missing signxml once let the SAML signature tests pass unseen. The
Enterprise tests must run everywhere they are collected: a test that cannot, fails and says why.
"""
from __future__ import annotations

from pathlib import Path

import pytest

TEXT = "an Enterprise test may not skip or xfail ({why}); install the enterprise extra or fix the test"


def guarded(path) -> bool:
    name = Path(str(path or "")).name
    return name.startswith("test_enterprise_") and name.endswith(".py")


def _why(rep) -> str:
    if getattr(rep, "wasxfail", None) is not None:
        return f"xfail: {rep.wasxfail}"
    lr = rep.longrepr
    return str(lr[2]) if isinstance(lr, tuple) and len(lr) == 3 else str(lr)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if guarded(getattr(item, "path", None)) and (rep.skipped or hasattr(rep, "wasxfail")):
        rep.longrepr = TEXT.format(why=_why(rep))
        if hasattr(rep, "wasxfail"):
            del rep.wasxfail
        rep.outcome = "failed"


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    outcome = yield
    rep = outcome.get_result()
    if rep.skipped and guarded(getattr(collector, "path", None)):
        rep.longrepr = TEXT.format(why=_why(rep))
        rep.outcome = "failed"
