"""Server wave 1, auth group: Forget Hub, DELETE /api/pair, tells the truth and works for the device itself
(RTA-X0243, server half)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from spoolwarden import pairing
from spoolwarden.api import middleware, routes_spools
from spoolwarden.enterprise import policy


def _multiuser(monkeypatch):
    monkeypatch.setattr(policy, "get_toggles", lambda: {"multiuser_login": True, "rbac": True})


def test_x0243_device_forget_under_rbac_is_still_held_to_devices_paired(monkeypatch):
    """Pinned, not changed: test_enterprise_fix_g3_kitapi holds every device role to `no administration`, so a phone
    token still gets 403 on DELETE /api/pair under RBAC. Whether Forget Hub may be exempt is the owner's ruling."""
    _multiuser(monkeypatch)
    device = {"type": "device", "role": "viewer", "kind": "phone", "id": "dev_1"}
    assert middleware._rbac_denied(device, "DELETE", "/api/pair") == "devices.paired"
    user = {"type": "user", "role": "viewer", "id": "usr_1"}
    assert middleware._rbac_denied(user, "DELETE", "/api/pair") == "devices.paired"


def _unpair(monkeypatch, device_id, revoke_result):
    seen = []   # the device ids pairing.revoke was asked for
    monkeypatch.setattr(pairing, "revoke", lambda d: seen.append(d) or revoke_result)
    request = SimpleNamespace(state=SimpleNamespace(device=device_id))
    resp = asyncio.run(routes_spools.unpair(request))
    return resp.status_code, json.loads(resp.body), seen


def test_x0243_unpair_of_a_paired_device_says_revoked(monkeypatch):
    status, body, seen = _unpair(monkeypatch, "dev_1", True)
    assert (status, body["revoked"], seen) == (200, True, ["dev_1"])


def test_x0243_unpair_by_a_user_session_does_not_claim_a_revocation(monkeypatch):
    """A user or service session is not a paired device: nothing is revoked, so the reply must not say it was."""
    for caller in ("user:usr_1", "service:sa_1"):
        status, body, seen = _unpair(monkeypatch, caller, False)
        assert status == 409 and body.get("revoked") is False and body.get("error") == "not_a_paired_device", body
        assert seen == []


def test_x0243_unpair_of_an_already_gone_device_stays_ok(monkeypatch):
    """The device row is gone (revoked twice): the Hub has nothing left to forget, which is the asked-for state."""
    status, body, _ = _unpair(monkeypatch, "dev_gone", False)
    assert status == 200 and body["revoked"] is True
