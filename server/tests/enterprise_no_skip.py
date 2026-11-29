"""A skip in server/tests/test_enterprise_*.py that hides a missing module fails the run (conftest.py takes these hooks).

A skipped test does not fail tools/testenv.sh, so a missing signxml once let the SAML signature tests pass unseen. In
those files a skip fails when it comes from a missing module or library (importorskip, an ImportError or
ModuleNotFoundError, a reason naming the enterprise extra's libraries or "not installed"), when it is raised while an
ImportError or ModuleNotFoundError is being handled (`except ImportError: pytest.skip("any words")`), when its reason
is not a platform reason (F-083: a test that caught an import error earlier and skips later with words of its own),
and on Linux any skip of a SAML or LDAP test fails whatever its reason. Only a platform skip stays a skip: on Linux a
reason naming another platform (Windows, macOS), elsewhere one naming Windows, POSIX, Linux, macOS or root. An xfail
or xpass there always fails. Silent passes behind a caught import error are found by a scan of the files
(test_enterprise_c2_g_net.py, test_no_enterprise_test_swallows_an_import_error).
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
# E8c: on Linux (where CI and the test boxes run) a skip stays a skip only when its reason names another platform
NON_LINUX = re.compile(r"\b(?:windows|win32|macos|darwin)\b", re.I)
LINUX_WORDS = re.compile(r"\b(?:posix|linux|root|non-root)\b", re.I)   # never a reason on Linux
PLATFORM = re.compile(r"\b(?:windows|win32|posix|linux|macos|darwin|root|non-root)\b", re.I)


def guarded(path) -> bool:
    name = Path(str(path or "")).name
    return name.startswith("test_enterprise_") and name.endswith(".py")


def _why(rep) -> str:
    if getattr(rep, "wasxfail", None) is not None:
        return f"xfail: {rep.wasxfail}"
    lr = rep.longrepr
    return str(lr[2]) if isinstance(lr, tuple) and len(lr) == 3 else str(lr)


def _import_error_context(exc: BaseException | None) -> bool:
    """`exc` was raised while an ImportError (ModuleNotFoundError is one) was being handled, or from one."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        nxt = exc.__cause__ or exc.__context__
        if isinstance(nxt, ImportError):
            return True
        exc = nxt
    return False


def must_fail(why: str, nodeid: str, *, platform: str = sys.platform, exc: BaseException | None = None) -> bool:
    """The rule for one skip: a missing module always fails, and so does a skip raised while an import error was being
    handled (`exc`, the skip exception) or one whose reason is not a platform reason; on Linux a SAML or LDAP test may
    not skip at all, and any other skip there stays a skip only when its reason names another platform (Windows,
    macOS: a POSIX, Linux or root reason does not hold on Linux). Only a platform skip elsewhere is allowed."""
    if MISSING.search(why) or _import_error_context(exc):
        return True
    if platform.startswith("linux"):
        return bool(SSO.search(nodeid)) or not NON_LINUX.search(why) or bool(LINUX_WORDS.search(why))
    return not PLATFORM.search(why)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if not guarded(getattr(item, "path", None)):
        return
    exc = call.excinfo.value if call.excinfo is not None else None
    if hasattr(rep, "wasxfail") or (rep.skipped and must_fail(_why(rep), item.nodeid, exc=exc)):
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
