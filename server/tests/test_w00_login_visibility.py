"""X0353. Login and token exchange only advertise usable Production grants."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from spoolwarden.api.routes_enterprise import _format_session_outcome, auth_me
from spoolwarden.enterprise import rbac
from test_w00_role_visibility import profile  # noqa: F401


@pytest.mark.parametrize("exchange", [False, True])
@pytest.mark.parametrize("from_role", [False, True])
def test_login_visibility(profile, monkeypatch, exchange, from_role):
    grants = {"production.fleet.view": 1, "production.meters.view": 2,
              "production.analytics.view": 0, "printers.manage": 1}
    original = grants.copy()
    monkeypatch.setattr(rbac, "effective_permissions", lambda role: grants)
    principal = SimpleNamespace(id="123", username="operator", role_id="custom", permissions=grants, restrictions=())
    outcome = SimpleNamespace(session={"role": "custom", "username": "operator", "user_id": "123"},
                              principal=None if from_role else principal, restrictions=(), session_token="fixture",
                              device_marker=None)

    def advertised():
        reply = _format_session_outcome(outcome, client_type="api", exchange_shape=exchange)
        assert reply.headers["cache-control"] == "no-store"
        return json.loads(reply.body)["permissions"]

    profile["modules"]["print_management"] = False
    assert advertised() == ["printers.manage"]
    profile["modules"]["print_management"] = True
    assert advertised() == ["production.fleet.view", "printers.manage"]
    profile["print_management"]["profile"] = "full_production"
    assert advertised() == ["production.fleet.view", "production.meters.view", "printers.manage"]
    assert grants == original


def test_me_uses_the_same_visibility_without_changing_session(profile):
    permissions = ["production.meters.manage", "printers.manage", "production.gateway.status"]
    user = {"id": "123", "permissions": permissions.copy()}
    request = SimpleNamespace(state=SimpleNamespace(user=user))
    response = asyncio.run(auth_me(request))
    assert json.loads(response.body)["permissions"] == permissions[1:]
    profile["modules"]["print_management"] = False
    assert json.loads(asyncio.run(auth_me(request)).body)["permissions"] == ["printers.manage"]
    assert user["permissions"] == permissions
