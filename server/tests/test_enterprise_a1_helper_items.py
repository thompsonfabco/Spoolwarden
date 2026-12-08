"""The root helper, the Kit API and the restore on the open cases: a service account never holds the administrator
role, a write on another account needs the administrator floor even where the manager floor is lower, a key short of
a floor is answered 403 `step_up_unavailable`, the restore's step 4 makes the forecast of the check before step 2
again, and connector approval reads the approval session's assurance in the helper itself.

Each test names in its docstring what it saw before the change."""
from __future__ import annotations

import time

import enterprise_seal
import pytest
from starlette.testclient import TestClient
from test_enterprise_pg_backup_restore import _conninfo
from test_enterprise_r12_rw1_last_admin import _newboss_live_oldboss_in_dump, _users

from spoolwarden import api, config, helper as setup_helper, pairing, setup_code
from spoolwarden.helper import _auth_scim
from spoolwarden.enterprise import policy, rbac, service_accounts, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import restore
from spoolwarden.enterprise.store.errors import PermissionDenied, StoreError
from spoolwarden.inventory_client import InventoryClient

CODE = "13572468"
ADMIN_PW = "Tq7-zebra-lantern-91"
OPS_PW = "Op-long-pass-4421-x"


@pytest.fixture
def env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    setup_code.write(CODE)
    sessions.clear_rate_limits()
    helper_client.set_transport(setup_helper.handle)
    try:
        yield pg_store
    finally:
        helper_client.set_transport(None)


def _call(op: str, tok: str = "", **fields) -> dict:
    return setup_helper.handle({"op": op, "client": "loopback", **({"enterprise_session": tok} if tok else {}),
                                **fields})


def _policy(toggles: dict | None = None, sessions_: dict | None = None, step_up: dict | None = None) -> None:
    pol = policy.load_policy()
    pol["toggles"].update(toggles or {})
    pol["sessions"].update(sessions_ or {})
    pol["step_up"].update(step_up or {})
    policy.save_policy(pol)


def _multiuser() -> None:
    _policy({"multiuser_login": True, "rbac": True, "local_accounts": True})


# ---------------------------------------------------------------- A1-4: a key never holds administrator


def test_a1_4_a_service_account_is_never_made_with_the_administrator_role(env):
    """Before: the built-in administrator made a key holding `administrator` (ok, with its token)."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("enterprise_service_account_op", tok, action="create", name="adminkey", role="administrator")
    assert r.get("ok") is False and r["status"] == 403 and "administrator" in r.get("error", ""), r
    assert "token" not in r
    assert not [a for a in service_accounts.list_service_accounts() if a.get("name") == "adminkey"]
    # there is no other way to give a key a role: an update is no action of the op
    r = _call("enterprise_service_account_op", tok, action="update", name="adminkey", role="administrator")
    assert r.get("ok") is False and r["status"] == 400, r
    # another role is still made
    r = _call("enterprise_service_account_op", tok, action="create", name="viewkey", role="viewer")
    assert r.get("ok") is True and r.get("token"), r


# ---------------------------------------------------------------- A1-11: the stricter floor governs


def test_a1_11_a_delegated_caller_is_refused_a_user_op_below_the_admin_floor(env):
    """The manager floor does not govern a write on another account: it needs enterprise.users RW, an admin-class
    function, so the administrator floor governs. With manager floor 1 and administrator floor 2 an aal-1 delegated
    session is refused (the helper takes no session below aal 2 under multi-user login); one step up, with manager
    floor 2 and administrator floor 3, a sealed aal-2 delegated session is refused by the administrator floor, and
    passes once that floor is 2."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    rbac.create_role("deleg", "Delegated", sections={},
                     functions={"enterprise.users": rbac.RW, "enterprise.toggles": rbac.RO})
    dana = users.create_user("dana", "deleg", password=OPS_PW)
    rbac.create_role("togglesro", "Toggles read", sections={}, functions={"enterprise.toggles": rbac.RO})
    assert not rbac.is_admin_role("togglesro")                  # a target of the manager class
    peer = users.create_user("peer", "togglesro", password=OPS_PW)
    _policy(sessions_={"manager_min_aal": 1, "admin_min_aal": 2})
    tok1, _ = enterprise_seal.mint_test_session(dana, aal=1)
    r = _call("enterprise_user_op", tok1, action="update", user_id=peer["id"], active=False)
    assert r.get("ok") is False and r["status"] in (401, 403), r
    assert users.get_user(peer["id"])["active"] is True
    tok, _ = enterprise_seal.seal_local_browser_session("dana", OPS_PW)
    assert sessions.validate_session(tok, touch=False)["aal"] == 2
    _policy(sessions_={"manager_min_aal": 2, "admin_min_aal": 3})
    r = _call("enterprise_user_op", tok, action="set_password", user_id=peer["id"], password="Peer-new-passw0rd-77")
    assert r.get("ok") is False and r["status"] == 403 and "admin_min_aal" in r.get("error", ""), r
    r = _call("enterprise_user_op", tok, action="update", user_id=peer["id"], active=False)
    assert r.get("ok") is False and r["status"] == 403 and "admin_min_aal" in r.get("error", ""), r
    assert users.get_user(peer["id"])["active"] is True
    _policy(sessions_={"admin_min_aal": 2})
    r = _call("enterprise_user_op", tok, action="set_password", user_id=peer["id"], password="Peer-new-passw0rd-77")
    assert r.get("ok") is True, r


# ---------------------------------------------------------------- A1-12: a key short of a floor


def test_a1_12_a_database_refusal_of_a_key_short_of_a_floor_is_step_up_unavailable(env, spoolman_url, monkeypatch):
    """Before: a key's database refusal (42501) was answered 401 `session_expired` whatever the floors, as if a
    session had ended. Now, with `step_up.service_accounts_exempt` off and a floor above 1, 403
    `step_up_unavailable`; the request is refused either way."""
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    client = TestClient(api.create_app(sm=sm), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    key, _ = service_accounts.create_service_account("reader", "viewer", expires_in_days=30)

    def refused(*_a, **_k):
        raise PermissionDenied("permission denied for function", sqlstate="42501")
    from spoolwarden import alerts_api
    monkeypatch.setattr(alerts_api, "events_answer", refused)

    def ask():
        return client.get("/api/events", headers={"Authorization": f"Bearer {key}"})

    r = ask()                                                    # exempt (the default): the plain mapping
    assert r.status_code == 401 and r.json()["error"] == "session_expired", r.text
    _policy(step_up={"service_accounts_exempt": False}, sessions_={"admin_min_aal": 1, "manager_min_aal": 1,
                                                                  "auditor_min_aal": 1})
    r = ask()                                                    # not exempt, but no floor above 1: not short
    assert r.status_code == 401 and r.json()["error"] == "session_expired", r.text
    _policy(sessions_={"admin_min_aal": 2})
    r = ask()
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "step_up_unavailable" and r.json()["code"] == "step_up_unavailable"


# ---------------------------------------------------------------- A1-16: step 4 makes the forecast again


def test_a1_16_a_step_4_disagreement_leaves_the_store_closed_at_loaded_and_abandon_works(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch
):
    """Before: step 4 checked the rows it wrote rather than the forecast's own function on the same inputs, and its
    refusal offered only --abandon."""
    from spoolwarden.enterprise.store.restore import never_wider as restore_never_wider
    dump = _newboss_live_oldboss_in_dump(pg_role_conn, tmp_path)
    ci = _conninfo(pg_cluster, pg_db, "sw_owner")
    marker = tmp_path / "restore-pending.xml"
    real = restore_never_wider._accounts_after_never_wider
    seen: list[tuple] = []

    def forecast(dump_accounts, live, *, allow_wider):
        seen.append((list(dump_accounts), live, allow_wider))
        if len(seen) == 1:                                      # before step 2: someone could still sign in
            return [{"id": "usr_x", "source": "local", "active": True, "role": "administrator"}]
        return real(dump_accounts, live, allow_wider=allow_wider)
    monkeypatch.setattr(restore_never_wider, "_accounts_after_never_wider", forecast)
    with pytest.raises(StoreError) as err:
        restore.run(dump, target_conninfo=ci, live_conninfo=ci, marker_path=marker, work_dir=tmp_path / "work")
    assert "step 4 was rolled back" in str(err.value)
    assert "--abandon" in str(err.value) and "--disaster" in str(err.value)
    assert len(seen) == 2 and seen[0][0] == seen[1][0] and seen[0][0] and seen[0][2] == seen[1][2]
    assert seen[0][1]["users"] == seen[1][1]["users"]            # the same live state, read before step 2
    assert restore.pending_marker(marker)["step"] == "loaded"
    assert restore._has_restore_pending_row(ci)                 # the store stays closed
    res = restore.run(None, abandon=True, target_conninfo=ci, live_conninfo=ci, marker_path=marker)
    assert res.ok is True and res.mode == "abandoned"
    assert not marker.exists() and not restore._has_restore_pending_row(ci)
    assert _users(pg_role_conn) == ["newboss"]


# ---------------------------------------------------------------- A1-17: the helper reads the approval session


def _pairer() -> dict:
    web_role = policy.load_policy()["devices"]["web_role"]
    fns = {fn: lvl for fn, lvl in rbac.effective_permissions(web_role).items() if lvl}
    fns["devices.paired"] = rbac.RW
    rbac.create_role("pairer", "Pairer", sections={}, functions=fns)
    return users.create_user("pw1", "pairer", password=OPS_PW)


def test_a1_17_the_approver_check_reads_the_approval_session_itself(env):
    """Before: the helper took the `aal` the web unit sent; a forged `aal: 2` without any session was an approver,
    and a request with neither was an approver too."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pairer = _pairer()
    other = users.create_user("pw2", "pairer", password=OPS_PW)
    _policy(sessions_={"admin_min_aal": 2})
    check = _auth_scim._enterprise_approver_check
    assert check({"user_id": pairer["id"], "aal": 2, "auth_method": "local"}) == {"approver": False}
    assert check({"user_id": pairer["id"]}) == {"approver": False}
    r = _call("enterprise_approver_check", user_id=pairer["id"], aal=2, auth_method="local")
    assert r.get("ok") is False and r["status"] == 400, r       # the fields are gone
    tok1, _ = enterprise_seal.mint_test_session(pairer, aal=1)
    tok2, _ = enterprise_seal.mint_test_session(pairer, aal=2, amr=("pwd", "otp"))
    tok_other, _ = enterprise_seal.mint_test_session(other, aal=2, amr=("pwd", "otp"))
    assert check({"user_id": pairer["id"], "token": tok1}) == {"approver": False}
    assert check({"user_id": pairer["id"], "token": tok2}) == {"approver": True}
    assert check({"user_id": pairer["id"], "token": tok_other}) == {"approver": False}   # another account's session
    assert check({"user_id": pairer["id"], "token": "not-a-session"}) == {"approver": False}
    # a grant's later re-check: the approver rule without a session and without a floor, for an approval the helper
    # stamped
    assert check({"user_id": pairer["id"], "recheck": True, "approved_at": 1.0,
                  "approval": _auth_scim._approval_stamp(pairer["id"], 1.0)}) == {"approver": True}
    r = _call("enterprise_approver_check", user_id=pairer["id"], token=tok2)
    assert r.get("ok") is True and r.get("approver") is True, r


def test_a1_17_the_kit_route_never_passes_an_assurance_level(env, spoolman_url):
    """Before: the route passed the web unit's `aal` and `auth_method` on to the helper."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pairer = _pairer()
    _policy(sessions_={"admin_min_aal": 2})
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    client = TestClient(api.create_app(sm=sm), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    web = pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)

    def ask(**extra) -> object:
        r = client.post("/api/auth/approver", headers={"Authorization": f"Bearer {web}"},
                        json={"user_id": pairer["id"], "approved_at": time.time(), **extra})
        assert r.status_code == 200, r.text
        return r.json().get("approver")

    tok1, _ = enterprise_seal.mint_test_session(pairer, aal=1)
    tok2, _ = enterprise_seal.mint_test_session(pairer, aal=2, amr=("pwd", "otp"))
    assert ask(aal=2, auth_method="local") is False
    assert ask(token=tok2, aal=2, auth_method="local") is False
    assert ask() is False
    assert ask(token=tok1) is False
    assert ask(token=tok2) is True
    at = time.time()
    assert ask(recheck=True, approved_at=at, approval=_auth_scim._approval_stamp(pairer["id"], at)) is True
