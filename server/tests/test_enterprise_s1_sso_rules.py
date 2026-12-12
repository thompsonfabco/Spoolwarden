"""Server wave 1, auth group: SSO group rules over the Setup Console routes (RTA-X0046, RTA-X0253)."""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise import policy
from spoolwarden.setup_console.enterprise import routes_sso
from spoolwarden.setup_console.enterprise.context import _redacted_sso
from spoolwarden.setup_page import Refused

# one valid stored rule list, as the policy keeps it
STORED_RULES = [{"group": "ops", "role": "operator"}, {"group": "ro", "role": "viewer"}]

# malformed group_rules bodies that must be refused, never stored as an empty list
BAD_RULES = (
    {"group": "ops", "role": "operator"},   # an object, not a list
    "bad",                                   # a string
    7,                                       # a number
    ["ops"],                                 # an item that is not an object
    [{"group": "ops"}],                      # no role
    [{"group": "ops", "role": 5}],           # a role that is not a string
    [{"group": 3, "role": "operator"}],      # a group that is not a string
)


class _Page:
    """A page stand-in: any helper call is recorded, so a refusal can be shown to have made none."""

    def __init__(self):
        self.helper_calls = []   # the requests that reached the helper

    async def _helper(self, req):
        self.helper_calls.append(req)
        return {}

    def audit(self, *_a, **_k):
        return None


def _call(handler, body):
    ctx = SimpleNamespace(page=_Page(), emit=lambda *a, **k: None)
    request = SimpleNamespace(state=SimpleNamespace(enterprise_user=None),
                              url=SimpleNamespace(scheme="https", netloc="hub.example"))
    try:
        return asyncio.run(handler(ctx, request, body)), ctx
    except Refused as exc:
        return exc, ctx


@pytest.mark.parametrize("section", ["ldap", "saml", "oidc"])
def test_x0046_sso_get_returns_stored_group_rules(section):
    """GET /setup/api/enterprise/sso carries each section's group_rules, so the form posts them back, not []."""
    pol = copy.deepcopy(policy.DEFAULTS)
    pol[section]["group_rules"] = copy.deepcopy(STORED_RULES)
    out = _redacted_sso(pol, scim_token_set=None, include_secrets=False)
    assert out[section]["group_rules"] == STORED_RULES


@pytest.mark.parametrize("section", ["ldap", "saml", "oidc"])
def test_x0046_sso_get_group_rules_default_is_an_empty_list(section):
    out = _redacted_sso(copy.deepcopy(policy.DEFAULTS), scim_token_set=None, include_secrets=False)
    assert out[section]["group_rules"] == []


@pytest.mark.parametrize("handler_name,body_extra", [
    ("saml_save", {"idp_entity_id": "https://idp.example/meta"}),
    ("oidc_save", {"issuer_url": "https://idp.example"}),
    ("ldap_save", {"url": "ldaps://ldap.example"}),
])
@pytest.mark.parametrize("bad", BAD_RULES)
def test_x0253_malformed_group_rules_are_refused_without_a_write(handler_name, body_extra, bad):
    """A non-list or malformed group_rules is a typed 400 on field group_rules and reaches no helper call."""
    res, ctx = _call(getattr(routes_sso, handler_name), {**body_extra, "group_rules": bad, "bind_password": "x"})
    assert isinstance(res, Refused), res
    assert res.status == 400 and res.extra.get("field") == "group_rules"
    assert ctx.page.helper_calls == []


@pytest.mark.parametrize("handler_name,body_extra,section", [
    ("saml_save", {"idp_entity_id": "https://idp.example/meta"}, "saml"),
    ("oidc_save", {"issuer_url": "https://idp.example"}, "oidc"),
])
def test_x0253_valid_and_explicit_empty_group_rules_reach_the_helper(handler_name, body_extra, section, monkeypatch):
    """A list of {group, role} strings is stored as given; an explicit [] is the authorised clear."""
    monkeypatch.setattr(routes_sso.policy, "load_policy", lambda: copy.deepcopy(policy.DEFAULTS))   # the stored settings
    for rules in (STORED_RULES, []):
        res, ctx = _call(getattr(routes_sso, handler_name), {**body_extra, "group_rules": rules})
        assert isinstance(res, dict) and res["ok"] is True, res
        assert ctx.page.helper_calls[0][section]["group_rules"] == rules
