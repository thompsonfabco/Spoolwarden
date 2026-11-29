"""A skip in server/tests/test_enterprise_*.py that hides a missing module fails the run (conftest.py takes these hooks).

A skipped test does not fail tools/testenv.sh, so a missing signxml once let the SAML signature tests pass unseen. In
those files a skip fails when it comes from a missing module or library (importorskip, an ImportError or
ModuleNotFoundError, a reason naming the enterprise extra's libraries or "not installed"), and on Linux any skip of a
SAML or LDAP test fails. A platform skip (a reason naming Windows, POSIX, Linux, macOS or root) stays a skip. An xfail
or xpass there always fails.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

TEXT = "an Enterprise test may not skip or xfail ({why}); install the enterprise extra or fix the test"
MISSING = re.compile(r"could not import|no module named|importerror|modulenotfounderror|not installed|"
                     r"\b(?:signxml|lxml|ldap3|pyasn1)\b", re.I)
SSO = re.compile(r"saml|ldap", re.I)


def guarded(path) -> bool:
    name = Path(str(path or "")).name
    return name.startswith("test_enterprise_") and name.endswith(".py")


def _why(rep) -> str:
    if getattr(rep, "wasxfail", None) is not None:
        return f"xfail: {rep.wasxfail}"
    lr = rep.longrepr
    return str(lr[2]) if isinstance(lr, tuple) and len(lr) == 3 else str(lr)


def must_fail(why: str, nodeid: str, *, platform: str = sys.platform) -> bool:
    """The rule for one skip: a missing module always fails; on Linux a SAML or LDAP test may not skip at all; a
    platform skip elsewhere is allowed (and so is any other reason)."""
    if MISSING.search(why):
        return True
    if platform.startswith("linux") and SSO.search(nodeid):
        return True
    return False


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if not guarded(getattr(item, "path", None)):
        return
    if hasattr(rep, "wasxfail") or (rep.skipped and must_fail(_why(rep), item.nodeid)):
        rep.longrepr = TEXT.format(why=_why(rep))
        if hasattr(rep, "wasxfail"):
            del rep.wasxfail
        rep.outcome = "failed"


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    outcome = yield
    rep = outcome.get_result()
    if rep.skipped and guarded(getattr(collector, "path", None)) and must_fail(_why(rep), collector.nodeid):
        rep.longrepr = TEXT.format(why=_why(rep))
        rep.outcome = "failed"
