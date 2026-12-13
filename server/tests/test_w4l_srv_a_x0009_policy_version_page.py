"""RTA-X0009, page half: the Enterprise overview says which policy version its form shows (`policy_version`), and the
toggles save passes a `policy_version` it is given to the helper (refused there when the policy moved on), and names
the version it saved."""
from __future__ import annotations

from types import SimpleNamespace

import anyio
import pytest

from spoolwarden import demo
from spoolwarden.enterprise import policy
from spoolwarden.setup_console.enterprise import routes_policy
from spoolwarden.setup_page import Refused


class _Page:
    def __init__(self):
        self.sent = []      # the helper requests the route made

    async def _helper(self, req):
        self.sent.append(req)
        return {"ok": True, "policy": {"toggles": {}}, "policy_version": 8}

    def audit(self, *_a):
        pass


def _ctx(page):
    return SimpleNamespace(page=page, emit=lambda *a, **k: None)


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(demo, "stop", lambda: None)
    monkeypatch.setattr(policy, "load_policy", lambda **kw: {"toggles": {}})

    async def no_audit(*_a):
        return None
    monkeypatch.setattr(routes_policy, "_before_audit_change", no_audit)


def _save(page, body):
    request = SimpleNamespace(state=SimpleNamespace())
    return anyio.run(routes_policy.set_toggles, _ctx(page), request, body)


def test_x0009_the_save_passes_the_version_and_names_the_saved_one(quiet):
    page = _Page()
    out = _save(page, {"toggles": {"mfa_enabled": True}, "policy_version": 7})
    assert page.sent[0]["policy_version"] == 7
    assert out["policy_version"] == 8


def test_x0009_a_save_without_a_version_sends_none(quiet):
    page = _Page()
    _save(page, {"toggles": {"mfa_enabled": True}})
    assert "policy_version" not in page.sent[0]


@pytest.mark.parametrize("bad", ["7", True, -1, 1.5])
def test_x0009_a_version_that_is_not_a_whole_number_is_refused_by_the_page(quiet, bad):
    with pytest.raises(Refused) as got:
        _save(_Page(), {"toggles": {"mfa_enabled": True}, "policy_version": bad})
    assert got.value.status == 400 and got.value.extra.get("field") == "policy_version"


def test_x0009_the_overview_names_the_version_it_read_first(monkeypatch):
    order = []

    def public_policy(**_kw):
        order.append("version")
        return SimpleNamespace(version=5)

    def load(**_kw):
        order.append("policy")
        return {"toggles": {}}
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(policy, "public_policy", public_policy)
    monkeypatch.setattr(policy, "load_policy", load)
    monkeypatch.setattr(policy, "get_toggles", lambda **kw: {"multiuser_login": True})
    monkeypatch.setattr(routes_policy.config, "load", lambda *a, **k: {})
    monkeypatch.setattr(routes_policy.modules, "enabled", lambda cfg: frozenset({"server", "enterprise"}))
    monkeypatch.setattr(routes_policy, "_db_panel_summary", lambda: None)
    monkeypatch.setattr(routes_policy.redact, "known_values", lambda: set())

    class Page(_Page):
        async def _helper(self, req):
            return {"users": [], "roles": [], "sessions": []}

    request = SimpleNamespace(state=SimpleNamespace(), headers={})
    out = anyio.run(routes_policy.overview, _ctx(Page()), request, {})
    assert out["policy_version"] == 5
    assert order.index("version") < order.index("policy")      # a save between the two reads is refused, not missed
