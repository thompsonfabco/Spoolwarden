"""With multi-user login a new setup code needs what trusting a browser needs (test_enterprise_c2_refute_fixes.py, RC-6)."""
from __future__ import annotations

import pytest

from spoolwarden import setup_code
from spoolwarden.enterprise import policy, users
from test_enterprise_c2_refute_fixes import ADMIN_PW, CODE, _call, _multiuser, enterprise_env, enterprise_seal  # noqa: F401

# the two halves of "Make a new setup code", each with the fields it takes
OPS = (("setup_code_new", {}), ("setup_code_use", {"new": "8765-4321", "expires": 2_000_000_000, "proof": "0" * 64}))


def _admins_without_mfa(**extra) -> None:
    _multiuser()
    pol = policy.load_policy()
    pol["toggles"].update({"mfa_require_admins": False, "mfa_require_all_local": False, **extra})
    policy.save_policy(pol)


def test_a_local_browser_admin_with_the_code_may_make_and_use_one(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _admins_without_mfa()
    tok, _ = enterprise_seal.mint_test_session(boss, kind="browser", auth_method="local", seal=False)
    offer = _call("setup_code_new", tok, code=CODE)
    assert offer.get("ok") is True, offer
    r = _call("setup_code_use", tok, code=CODE, new=offer["new"], expires=offer["expires"], proof=offer["proof"])
    assert r.get("ok") is True, r
    assert setup_code.read() == setup_code.normalize(offer["new"])


@pytest.mark.parametrize("who", ["nobody", "federated"])
def test_others_are_refused_as_for_trust(enterprise_env, who):
    _admins_without_mfa(admins_local_only=False)
    tok = ""
    if who == "nobody":                          # an administrator exists, so the code alone is not enough
        users.create_user("boss", "administrator", password=ADMIN_PW)
    else:
        boss = users.create_user("boss", "administrator", source="ldap", external_id="ext_ldap")
        tok, _ = enterprise_seal.mint_test_session(boss, kind="browser", auth_method="ldap", seal=False)
    for op, fields in OPS:
        r = _call(op, tok, code=CODE, **fields)
        assert r.get("ok") is False and r["status"] in (401, 403), (op, r)
    assert setup_code.read() == CODE
