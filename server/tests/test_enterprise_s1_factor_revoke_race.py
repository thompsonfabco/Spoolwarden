"""Server wave 1, auth group: two second factors cannot both be revoked at once when policy needs one (RTA-X0104).
Runs on PostgreSQL through the fixtures of test_enterprise_helper_pg."""
from __future__ import annotations

import secrets
import threading

from test_enterprise_helper_pg import (  # noqa: F401  (pg_helper_env is that module's PostgreSQL fixture)
    USER_PW,
    _call,
    _mint_sealed_browser,
    _seed_local_user,
    _seed_totp,
    _set_policy_toggles,
    pg_helper_env,
)

from spoolwarden.enterprise.store import repos
from spoolwarden.helper import _auth_enrol

# seconds each of the two revokes waits for the other to reach its write transaction
BARRIER_WAIT_S = 30


def _seed_passkey(pg_store, user_id: str) -> str:
    """A second factor of another kind next to the TOTP (a user holds one TOTP at a time): a stored passkey row."""
    with pg_store["helper"].write.helper() as tx:
        meta = repos.credentials.create_webauthn_credential(
            tx, user_id, name="Key", cred_id=secrets.token_bytes(32), public_key=b"\xa0", sign_count=0,
            rp_id="hub.example.test", aaguid=None, transports=(), uv=True, backup_eligible=False, backup_state=False)
        return meta.id


def _active_second_factors(pg_store, user_id: str) -> list[str]:
    with pg_store["helper"].read.helper() as tx:
        return [c.id for c in repos.credentials.list_meta(tx, user_id, state="active")
                if c.type not in ("password", "recovery_codes")]


def test_x0104_concurrent_self_revokes_leave_one_second_factor(pg_helper_env, monkeypatch):
    """Both requests pass the last-factor check against two factors, then write: only one removal may commit."""
    uid = _seed_local_user(pg_helper_env, "racer", USER_PW, "viewer")
    first_id, secret, _ = _seed_totp(pg_helper_env, uid)
    second_id = _seed_passkey(pg_helper_env, uid)
    _set_policy_toggles(pg_helper_env, multiuser_login=True, rbac=True, local_accounts=True, mfa_require_all_local=True)
    sess = _mint_sealed_browser("racer", USER_PW, secret)
    assert sorted(_active_second_factors(pg_helper_env, uid)) == sorted([first_id, second_id])

    barrier = threading.Barrier(2, timeout=BARRIER_WAIT_S)   # holds both requests between the check and the write
    real_step_up = _auth_enrol._verify_self_revoke_step_up

    def gated(*args, **kwargs):
        out = real_step_up(*args, **kwargs)
        barrier.wait()
        return out

    monkeypatch.setattr(_auth_enrol, "_verify_self_revoke_step_up", gated)
    replies: list[dict] = []   # one reply per revoke request
    lock = threading.Lock()    # guards `replies`

    def revoke(credential_id: str) -> None:
        reply = _call("enterprise_factor_revoke", tok=sess["token"], user_id=uid, credential_id=credential_id)
        with lock:
            replies.append(reply)

    threads = [threading.Thread(target=revoke, args=(cid,)) for cid in (first_id, second_id)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(BARRIER_WAIT_S * 2)
    assert len(replies) == 2, replies
    assert sum(1 for r in replies if r.get("ok") is True) == 1, replies
    refused = [r for r in replies if r.get("ok") is not True]
    assert refused[0]["status"] == 409 and refused[0].get("code") == "last_factor_required", refused
    assert len(_active_second_factors(pg_helper_env, uid)) == 1
