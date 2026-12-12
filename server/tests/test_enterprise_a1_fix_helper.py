"""The Kit API, the root helper and the web unit on three open cases of the floors and connector approval:

- A1-12: a service account's key short of a floor is answered 403 `step_up_unavailable` by the Kit API's own
  step-up check, before the route runs, as a user's session short of a floor is.
- A1-17: a grant's floorless re-check is answered only for an approval the account made: the helper stamps an
  approval that passed the floor at approval time, the grant keeps the stamp, and a re-check without the stamp the
  helper gave for that account and time is refused.
- A1-11: the helper's refusal of a write on another account names `admin_min_aal`, the floor that governs it.

Each test names in its docstring what it saw before the change."""
from __future__ import annotations

import time

import enterprise_seal
from starlette.testclient import TestClient
from test_enterprise_a1_helper_items import (  # noqa: F401  (env is a fixture)
    ADMIN_PW,
    _pairer,
    _policy,
    env,
)

from spoolwarden import api, pairing
from spoolwarden.helper import _access_floors, _auth_scim
from spoolwarden.enterprise import rbac, service_accounts, users
from spoolwarden.enterprise.auth import policy_eval
from spoolwarden.inventory_client import InventoryClient

# ---------------------------------------------------------------- A1-12: the Kit API's step-up check for a key


def test_a1_12_a_key_short_of_a_floor_gets_step_up_unavailable_from_the_kit_api(env, spoolman_url):
    """Before: the Kit API asked `step_up_requirement` only for a user's session; a key holding devices.paired RW
    reached the route (DELETE /api/pair answered 200) though `step_up.service_accounts_exempt` was off and the
    administrator floor was 2."""
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    client = TestClient(api.create_app(sm=sm), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    rbac.create_role("pairkey", "Pair key", sections={}, functions={"devices.paired": rbac.RW})
    key, _ = service_accounts.create_service_account("pairer-key", "pairkey", expires_in_days=30)

    def unpair():
        return client.delete("/api/pair", headers={"Authorization": f"Bearer {key}"})

    # the route runs when the key is not stopped: a key is no paired device, so it answers 409 (X0243's truthful reply)
    r = unpair()                                                 # exempt (the default): the route runs
    assert r.status_code == 409 and r.json()["error"] == "not_a_paired_device", r.text
    _policy(step_up={"service_accounts_exempt": False}, sessions_={"admin_min_aal": 2})
    r = unpair()
    assert r.status_code == 403, r.text
    body = r.json()
    assert body["error"] == body["code"] == "step_up_unavailable", body
    assert body["options"] == [] and body["required_aal"] == 2, body
    assert r.headers.get("cache-control") == "no-store"
    _policy(sessions_={"admin_min_aal": 1})                      # no floor above 1: not short
    assert unpair().status_code == 409


# ---------------------------------------------------------------- A1-17: a floorless re-check needs an approval


def test_a1_17_a_recheck_needs_the_helpers_stamp_of_an_approval_this_account_made(env):
    """Before: `recheck: true` alone made the helper apply the approver rule without a floor and without a session,
    for any account, whether or not it had ever approved a grant."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pairer = _pairer()
    other = users.create_user("pw2", "pairer", password="Op-long-pass-4421-x")
    _policy(sessions_={"admin_min_aal": 2})
    check = _auth_scim._enterprise_approver_check
    at = time.time()
    # no prior approval: refused, with or without a made-up stamp
    assert check({"user_id": pairer["id"], "recheck": True}) == {"approver": False}
    assert check({"user_id": pairer["id"], "recheck": True, "approved_at": at,
                  "approval": "0" * 64}) == {"approver": False}
    # the approval itself, on the approval session at the floor: the helper's stamp comes back
    tok2, _ = enterprise_seal.mint_test_session(pairer, aal=2, amr=("pwd", "otp"))
    got = check({"user_id": pairer["id"], "token": tok2, "approved_at": at})
    assert got["approver"] is True and isinstance(got.get("approval"), str) and len(got["approval"]) == 64, got
    stamp = got["approval"]
    # the grant's re-check: no session, no floor, with that stamp
    assert check({"user_id": pairer["id"], "recheck": True, "approved_at": at,
                  "approval": stamp}) == {"approver": True}
    _policy(sessions_={"admin_min_aal": 3})
    assert check({"user_id": pairer["id"], "recheck": True, "approved_at": at,
                  "approval": stamp}) == {"approver": True}          # assurance is the approval act's
    # the stamp is this account's, for this approval only
    assert check({"user_id": other["id"], "recheck": True, "approved_at": at,
                  "approval": stamp}) == {"approver": False}
    assert check({"user_id": pairer["id"], "recheck": True, "approved_at": at + 60,
                  "approval": stamp}) == {"approver": False}
    # an approval refused at the floor gives no stamp
    tok1, _ = enterprise_seal.mint_test_session(pairer, aal=1)
    assert check({"user_id": pairer["id"], "token": tok1, "approved_at": at}) == {"approver": False}
    # the rule still applies on a re-check: a demoted approver is refused with its stamp
    _policy(sessions_={"admin_min_aal": 2})
    users.update_user(pairer["id"], role="viewer")
    assert check({"user_id": pairer["id"], "recheck": True, "approved_at": at,
                  "approval": stamp}) == {"approver": False}


def test_a1_17_the_kit_route_and_the_web_unit_carry_the_stamp(env, spoolman_url, monkeypatch):
    """Before: the route forwarded a bare `recheck` and the web unit's re-check sent no proof of an approval."""
    import json
    from types import SimpleNamespace

    from spoolwarden.web import app as web_app
    from spoolwarden.web import slots

    users.create_user("boss", "administrator", password=ADMIN_PW)
    pairer = _pairer()
    _policy(sessions_={"admin_min_aal": 2})
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    client = TestClient(api.create_app(sm=sm), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    web = pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)
    at = time.time()

    def ask(**body) -> dict:
        r = client.post("/api/auth/approver", headers={"Authorization": f"Bearer {web}"},
                        json={"user_id": pairer["id"], "approved_at": at, **body})
        assert r.status_code == 200, r.text
        return r.json()

    assert ask(recheck=True) == {"approver": False}
    tok2, _ = enterprise_seal.mint_test_session(pairer, aal=2, amr=("pwd", "otp"))
    got = ask(token=tok2)
    assert got["approver"] is True and got.get("approval"), got
    assert ask(recheck=True, approval=got["approval"]) == {"approver": True}
    assert ask(recheck=True, approval="f" * 64) == {"approver": False}

    # the web unit's own calls, answered by the same Kit API
    def through_client(req, timeout, ctx):
        r = client.post(req.full_url.split("8710", 1)[1], headers={"Authorization": req.get_header("Authorization")},
                        json=json.loads(req.data.decode("utf-8")))
        return r.json()

    monkeypatch.setattr(slots, "_http_json", through_client)
    kit = SimpleNamespace(base="https://workshop-hub:8710", _token=lambda: web, _ctx=lambda: None)
    assert web_app.hub_approver_ok(lambda: kit, pairer["id"], at, got["approval"]) is True
    assert web_app.hub_approver_ok(lambda: kit, pairer["id"], at) is False             # no stamp, no re-check
    tok3, _ = enterprise_seal.mint_test_session(pairer, aal=2, amr=("pwd", "otp"))
    stamp = web_app.hub_approval(lambda: kit, pairer["id"], at + 5, tok3)
    assert stamp and web_app.hub_approver_ok(lambda: kit, pairer["id"], at + 5, stamp) is True
    tok1, _ = enterprise_seal.mint_test_session(pairer, aal=1)
    assert web_app.hub_approval(lambda: kit, pairer["id"], at + 9, tok1) is None        # below the floor


# ---------------------------------------------------------------- A1-11: the refusal names the governing floor


def test_a1_11_the_helpers_manage_refusal_names_admin_min_aal(monkeypatch):
    """Before: a write on a non-administrator-class account refused by the `manage` floor was explained with
    `manager_min_aal`, a floor that no longer governs such writes."""
    pol = {"sessions": {"manager_min_aal": 2, "admin_min_aal": 3}}
    monkeypatch.setattr(_access_floors, "_target_roles", lambda op, req: ["viewer"])
    monkeypatch.setattr(_access_floors, "_pg_load_policy", lambda tx=None: pol)
    monkeypatch.setattr(_access_floors, "_row_principal", lambda row: {"kind": "user", "aal": 2})
    monkeypatch.setattr(_access_floors, "_pg_role_is_admin", lambda role_id: False)
    monkeypatch.setattr(policy_eval, "floor_ok", lambda who, floor, p, **kw: floor != "manage")
    got = _access_floors._manage_floor_violation("enterprise_user_op", {}, object())
    assert got == "this needs a sign-in at assurance level 3 (admin_min_aal)", got
