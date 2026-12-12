"""Server wave 3, auth group: Hub page actions with Enterprise on and multi-user login off, where the setup code is the
administrator's credential (RTA-X0167, RTA-X0244)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from spoolwarden.setup_console import alerts_tab, kiosk
from spoolwarden.setup_page import Refused


class _Page:
    """A page stand-in: guard hands back the route function, audit records nothing."""

    def __init__(self):
        self.overview_cache = SimpleNamespace(clear=lambda: None)   # the Checks cache the alerts save clears

    def guard(self, fn, write=False, raw=False, body_limit=None):
        return fn

    def audit(self, *_a, **_k):
        return None

    @staticmethod
    def _rbac_allowed(user, method, path):
        return True


def _request(*, user=None, multiuser=False):
    state = SimpleNamespace(enterprise_on=True, enterprise_user=user, multiuser_login=multiuser, principal=None)
    return SimpleNamespace(state=state, cookies={})


def _route(table, path, method="POST"):
    return next(fn for p, fn, m in table if (p, m) == (path, method))


def _save_alerts(monkeypatch, request):
    seen = {}   # the administrator flag the save was given

    def save(change, *, hub=True, administrator=True):
        seen["administrator"] = administrator
        return {"ok": True}

    monkeypatch.setattr(alerts_tab.enterprise, "is_enabled", lambda: True)
    monkeypatch.setattr(alerts_tab.alerts_api, "save", save)
    fn = _route(alerts_tab.routes(_Page()), "/settings/alerts")
    asyncio.run(fn(request, {"code": "x", "types": {"ext": True}}))
    return seen["administrator"]


def test_x0167_the_setup_code_holder_is_the_administrator_when_multi_user_login_is_off(monkeypatch):
    assert _save_alerts(monkeypatch, _request()) is True


def test_x0167_multi_user_login_still_needs_the_administrator_role(monkeypatch):
    assert _save_alerts(monkeypatch, _request(multiuser=True)) is False
    assert _save_alerts(monkeypatch, _request(user={"role": "operator"}, multiuser=True)) is False
    assert _save_alerts(monkeypatch, _request(user={"role": "administrator"}, multiuser=True)) is True


def _issue(monkeypatch, request):
    monkeypatch.setattr(kiosk, "_scope", lambda cfg: ("inv", True, False))
    monkeypatch.setattr(kiosk.config, "load", lambda: {})
    fn = _route(kiosk.control_routes(_Page()), "/kiosk/issue")
    return asyncio.run(fn(request, {"code": "x"}))


def test_x0244_a_display_pairs_with_the_setup_code_when_multi_user_login_is_off(monkeypatch):
    assert _issue(monkeypatch, _request())["pairing_code"]


def test_x0244_multi_user_login_still_needs_a_sign_in_to_pair_a_display(monkeypatch):
    with pytest.raises(Refused) as e:
        _issue(monkeypatch, _request(multiuser=True))
    assert e.value.status == 403
