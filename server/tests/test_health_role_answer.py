"""The answer about the other database login roles: a good one is kept a short time, a refusal or an error never."""
import contextlib
import time
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise.store import refused
from spoolwarden.enterprise.store.errors import RoleCheckError
from spoolwarden.enterprise.store.health import probes

DB = {"mode": "local", "server": {"database": "one"}, "roles": {"web_r": "sw_web_r"}}  # database.xml as read


@pytest.fixture
def asked(monkeypatch):
    """The answers the server gives, the next first; the returned list counts what was asked."""
    calls, answers = [], []
    monkeypatch.setattr(probes, "_roles_good", None)

    def ask(cur, roles):
        calls.append(roles)
        answer = answers.pop(0) if answers else None
        if isinstance(answer, OSError):
            raise answer
        return answer

    monkeypatch.setattr(refused, "login_role_refused", ask)
    return calls, answers


def _store():
    return SimpleNamespace(read=SimpleNamespace(task=lambda _n: contextlib.nullcontext(SimpleNamespace(cur=None)),
                                                helper=lambda: contextlib.nullcontext(SimpleNamespace(cur=None))))


def test_a_good_answer_serves_for_60_s(asked, monkeypatch):
    calls, _ = asked
    moved, real = [0.0], time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + moved[0])
    store = _store()
    assert probes._login_role_refused(store, DB) is None and probes._login_role_refused(store, DB) is None
    assert probes.ROLES_KEEP_S == 60 and len(calls) == 1
    moved[0] = probes.ROLES_KEEP_S
    assert probes._login_role_refused(store, DB) is None and len(calls) == 2


def test_a_refusal_and_an_error_are_never_kept(asked):
    calls, answers = asked
    bad = RoleCheckError("role sw_web_r is not permitted to log in", check="login_off")
    answers += [OSError("gone"), bad, bad]
    store = _store()
    assert probes._login_role_refused(store, DB) is None            # the error
    assert probes._login_role_refused(store, DB) is bad and probes._login_role_refused(store, DB) is bad
    assert probes._login_role_refused(store, DB) is None and len(calls) == 4        # mended: seen at once


def test_a_good_answer_older_than_a_refusal_is_not_kept(asked, monkeypatch):
    calls, answers = asked
    bad = RoleCheckError("role sw_web_r is not permitted to log in", check="login_off")
    store, ask, inner = _store(), refused.login_role_refused, []

    def slow(cur, roles):
        answer = ask(cur, roles)
        if len(calls) == 1:      # the role breaks and a second check sees it before this one ends
            answers.append(bad)
            inner.append(probes._login_role_refused(store, DB))
        return answer

    monkeypatch.setattr(refused, "login_role_refused", slow)
    assert probes._login_role_refused(store, DB) is None and inner == [bad]
    probes._login_role_refused(store, DB)
    assert len(calls) == 3


@pytest.mark.parametrize("change", [{"server": {"database": "two"}}, {"roles": {"web_r": "other"}}, None])
def test_another_database_role_or_store_is_asked_again(asked, change):
    calls, _ = asked
    store = _store()
    probes._login_role_refused(store, DB)
    probes._login_role_refused(_store() if change is None else store, {**DB, **(change or {})})
    assert len(calls) == 2
