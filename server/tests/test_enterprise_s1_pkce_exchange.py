"""Server wave 1, auth group: the PKCE exchange reply states the session restrictions like password login does
(RTA-X0148 and RTA-X0040, server half)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from spoolwarden.api import routes_enterprise


def _outcome(restrictions):
    """A signed-in outcome with the given restriction tuple."""
    principal = SimpleNamespace(id="usr_1", username="ada", role_id="operator", permissions={"inventory": 2},
                                restrictions=tuple(restrictions))
    return SimpleNamespace(session=None, principal=principal, restrictions=tuple(restrictions),
                           session_token="tok", device_marker="")


def _body(exchange_shape, restrictions):
    resp = routes_enterprise._format_session_outcome(_outcome(restrictions), client_type="android",
                                                     exchange_shape=exchange_shape)
    return json.loads(resp.body)


@pytest.mark.parametrize("restrictions", [("enrol_phr",), ("change_password", "enrol_phr"), ("enrol_factor",),
                                          ("change_password",)])
def test_x0148_exchange_carries_the_same_restriction_fields_as_password_login(restrictions):
    """Every restriction field the password login reply carries is in the exchange reply too."""
    login, exchange = _body(False, restrictions), _body(True, restrictions)
    for key in ("phr_enroll_required", "restrictions", "mfa_enroll_required", "must_change_password"):
        if key in login:
            assert exchange.get(key) == login[key], (key, login, exchange)


def test_x0148_exchange_of_an_unrestricted_session_adds_no_restriction_fields():
    exchange = _body(True, ())
    assert "restrictions" not in exchange and "phr_enroll_required" not in exchange
    assert "mfa_enroll_required" not in exchange and exchange["must_change_password"] is False
