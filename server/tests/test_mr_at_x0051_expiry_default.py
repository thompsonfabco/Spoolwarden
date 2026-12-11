"""MR-AT-X0051 (rework 1): what the Hub really does with a service account expiry, so the page's field text can be checked
against it. An absent expiry makes a 90-day token; 0 is refused. There is no "never". Drives the helper op `_sa_create`
itself; only its storage (the PostgreSQL write and the clock) is replaced, so the request handling is the real code."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden.helper import ops_enterprise_secrets as ops
from spoolwarden.helper.protocol import Refused

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)      # the fixed clock of these tests


class _Stored(Exception):
    """Raised by the fake store with the values the op would have written."""


class _Accounts:
    def create_account(self, tx, **kw):
        raise _Stored(kw)


class _Repos:
    service_accounts = _Accounts()      # the fake service-account store that records the write


@pytest.fixture
def op(monkeypatch):
    @contextmanager
    def tx():
        yield object()
    monkeypatch.setattr(ops, "_helper_write_tx", tx)
    monkeypatch.setattr(ops, "_repos", lambda: _Repos())
    monkeypatch.setattr(ops, "_utc_now", lambda: NOW)
    monkeypatch.setattr(ops, "_multiuser_on", lambda: False)
    monkeypatch.setattr(ops, "_CALLER", {})

    def run(**req):
        with pytest.raises(_Stored) as got:
            ops._sa_create({"name": "ci-bot", "role": "viewer", **req})
        return got.value.args[0]
    return run


def test_an_absent_expiry_makes_a_90_day_token(op):
    assert op()["expires_at"] == NOW + timedelta(days=90)


def test_an_expiry_of_days_is_kept(op):
    assert op(expires_days=7)["expires_at"] == NOW + timedelta(days=7)


@pytest.mark.parametrize("bad", [0, 3651])
def test_zero_or_over_the_cap_is_refused(op, bad):
    with pytest.raises(Refused):
        op(expires_days=bad)
