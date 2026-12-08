"""A skip in server/tests/test_enterprise_*.py that hides a missing module fails the run (conftest.py takes these hooks).

A skipped test does not fail tools/testenv.sh, so a missing signxml once let the SAML signature tests pass unseen. In
those files a skip fails when it comes from a missing module or library (importorskip, an ImportError or
ModuleNotFoundError, a reason naming the enterprise extra's libraries or "not installed"), when it is raised while an
ImportError or ModuleNotFoundError is being handled (`except ImportError: pytest.skip("any words")`), when its reason
is not a platform reason (F-083: a test that caught an import error earlier and skips later with words of its own),
and on Linux any skip of a SAML or LDAP test fails whatever its reason. Only a platform skip stays a skip: on Linux a
reason naming another platform (Windows, macOS), elsewhere one naming Windows, POSIX, Linux, macOS or root. An xfail
or xpass there always fails. Silent passes behind a caught import error are found by a scan of the files
(test_enterprise_c2_g_net.py, test_no_enterprise_test_swallows_an_import_error) and, on Linux, at run time: a test
that passes after an import it made raised ImportError fails (pytest_runtest_call, E19).
"""
from __future__ import annotations

import builtins
import importlib
import re
import sys
from pathlib import Path

import pytest

TEXT = "an Enterprise test may not skip or xfail ({why}); install the enterprise extra or fix the test"
MISSING = re.compile(r"could not import|no module named|importerror|modulenotfounderror|not installed|"
                     r"\b(?:signxml|lxml|ldap3|pyasn1|psycopg|postgresql|pyjwt)\b", re.I)
WIN_PG_SKIP = "Windows: the Enterprise store needs PostgreSQL on Linux"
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
    macOS: a POSIX, Linux or root reason does not hold on Linux). On Windows without PostgreSQL, the exact platform
    skip reason `WIN_PG_SKIP` is allowed unless raised from an import error. Only a platform skip elsewhere is allowed."""
    if _import_error_context(exc):
        return True
    reason = re.sub(r"^Skipped:\s*", "", why.strip())
    if not platform.startswith("linux") and reason == WIN_PG_SKIP:
        return False
    if MISSING.search(why):
        return True
    if platform.startswith("linux"):
        return bool(SSO.search(nodeid)) or not NON_LINUX.search(why) or bool(LINUX_WORDS.search(why))
    return not PLATFORM.search(why)


RUNTIME_TEXT = ("an Enterprise test passed after an import in it failed ({what}): it returned without testing; install "
                "the enterprise extra or fix the test")
_SELF_FILE = Path(__file__).resolve()


def _watch_imports(test_file: str, seen: list):
    """builtins.__import__ and importlib.import_module that record an ImportError raised for an import written in
    `test_file` or any helper module under its test directory (F-083), then re-raise it: product code is not watched."""
    real_import, real_module = builtins.__import__, importlib.import_module
    test_path = Path(test_file).resolve()
    test_dir = test_path.parent

    def asked_from_test(depth: int) -> bool:
        try:
            f = sys._getframe(depth)
        except ValueError:
            return False
        filename = f.f_code.co_filename
        if not filename or filename.startswith("<"):
            return False
        try:
            resolved = Path(filename).resolve()
        except OSError:
            return False
        if resolved == _SELF_FILE:
            return False
        return resolved == test_path or test_dir in resolved.parents

    def watched_import(name, *args, **kwargs):
        try:
            return real_import(name, *args, **kwargs)
        except ImportError:
            if asked_from_test(2):
                seen.append(name)
            raise

    def watched_module(name, *args, **kwargs):
        try:
            return real_module(name, *args, **kwargs)
        except ImportError:
            if asked_from_test(2):
                seen.append(name)
            raise
    return (real_import, real_module), (watched_import, watched_module)


def _should_watch(item) -> bool:
    expected = getattr(getattr(item, "function", None), "_fk_expects_import_error", False)
    return not expected and guarded(getattr(item, "path", None)) and sys.platform.startswith("linux")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item):
    """F-083: watch test-directory helper/fixture imports during setup on Linux as well as call."""
    if not _should_watch(item):
        yield
        return
    seen: list = getattr(item, "_fk_import_failures", None)
    if seen is None:
        seen = []
        item._fk_import_failures = seen
    real, watched = _watch_imports(str(item.path), seen)
    builtins.__import__, importlib.import_module = watched
    try:
        yield
    finally:
        builtins.__import__, importlib.import_module = real


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    """E19 / F-083, at run time: on Linux, while a test_enterprise_*.py test runs, an ImportError of an import in the
    test or a helper under its test directory is recorded; a test that then passes is failed in makereport."""
    if not _should_watch(item):
        yield
        return
    seen: list = getattr(item, "_fk_import_failures", None)
    if seen is None:
        seen = []
        item._fk_import_failures = seen
    real, watched = _watch_imports(str(item.path), seen)
    builtins.__import__, importlib.import_module = watched
    try:
        yield
    finally:
        builtins.__import__, importlib.import_module = real


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if not guarded(getattr(item, "path", None)):
        return
    failures = getattr(item, "_fk_import_failures", None)
    if call.when == "call" and rep.passed and failures:
        rep.longrepr = RUNTIME_TEXT.format(what=", ".join(sorted(set(failures)))[:200])
        rep.outcome = "failed"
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
