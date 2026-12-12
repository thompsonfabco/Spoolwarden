"""Gaps left once the floor, helper, sign-in and policy changes met: the manifest and render lists naming the ctx
helpers 0002 creates, the Hub step-up deciding its floors only through `policy_eval.floor_ok`, the LDAP sync's
last-built-in-administrator count taken under the helper's row locks, and a same-host restore carrying the live
step-up and SSO policy columns."""
from __future__ import annotations

import datetime as dt
import inspect
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import enterprise_seal
import pytest

from spoolwarden import config, pairing, helper as setup_helper
from spoolwarden.enterprise import policy, scheduler, users
from spoolwarden.enterprise.auth import helper_client, policy_eval, signin
from spoolwarden.enterprise.auth.types import Assurance
from spoolwarden.enterprise.store import render

from floor_vectors import VECTORS

ADMIN_PW = "Tq7-zebra-lantern-91"
OPS_PW = "Op-long-pass-4421-x"
MANIFEST = Path(__file__).resolve().parents[1] / "spoolwarden" / "enterprise" / "store" / "manifest.xml"
_LDAP_CFG = {"url": "ldaps://dir.example.test:636", "bind_dn": "cn=svc,dc=example,dc=test",
             "base_dn": "dc=example,dc=test"}


@pytest.fixture
def env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    try:
        yield tmp_path
    finally:
        helper_client.set_transport(None)


# ---------------------------------------------------------------- manifest and render: the ctx helpers of 0002


def _manifest_functions() -> dict[tuple[str, str], ET.Element]:
    root = ET.parse(MANIFEST).getroot()
    return {(f.get("schema"), f.get("name")): f for f in root.iter("function")}


def test_w04_the_manifest_and_render_list_the_floor_and_own_account_helpers():
    """Before: both still named ctx._ldap_exempt_p, which 0002 no longer creates, and neither named the two new
    internal helpers or ctx.own_account."""
    from spoolwarden.enterprise.store.render import roles as render_roles
    funcs = _manifest_functions()
    assert ("ctx", "_ldap_exempt_p") not in funcs
    assert ("ctx", "_ldap_exempt_p") not in render_roles._INTERNAL_CTX_FUNCS
    for name, args in (("_floor_ok_p", "text[], text, boolean"), ("_own_account_p", "text[]")):
        f = funcs[("ctx", name)]
        assert (f.get("args"), f.get("owner"), f.get("execute")) == (args, "sw_ctx", ""), name
        assert ("ctx", name) in render_roles._INTERNAL_CTX_FUNCS, name
    own = funcs[("ctx", "own_account")]
    assert (own.get("args"), own.get("owner"), own.get("execute")) == ("", "sw_ctx", "sw_api")
    assert ("ctx", "own_account") not in render_roles._INTERNAL_CTX_FUNCS


def test_w04_every_ctx_function_in_the_database_is_in_the_manifest_with_its_grants(pg_role_conn):
    funcs = _manifest_functions()
    conn = pg_role_conn("postgres", autocommit=True)
    rows = conn.execute(
        "SELECT p.proname::text, pg_catalog.pg_get_function_identity_arguments(p.oid), p.oid "
        "  FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
        " WHERE n.nspname = 'ctx'").fetchall()
    in_db = {name for name, _args, _oid in rows}
    in_manifest = {name for (schema, name) in funcs if schema == "ctx"}
    assert in_db - in_manifest == set()
    assert in_manifest - in_db == set()
    roles = ("sw_service_r", "sw_service_w", "sw_web_r", "sw_helper_r", "sw_helper_w", "sw_owner", "sw_backup",
             "sw_views", "sw_api", "sw_mint")
    for name, _args, oid in rows:
        if name not in ("_floor_ok_p", "_own_account_p", "own_account"):
            continue
        allowed = set((funcs[("ctx", name)].get("execute") or "").split())
        got = {r for r in roles
               if conn.execute("SELECT pg_catalog.has_function_privilege(%s, %s::oid, 'EXECUTE')", (r, oid))
               .fetchone()[0]}
        assert got == allowed, (name, got)


# ---------------------------------------------------------------- the Hub step-up: floors only through floor_ok


_STEP_UP_FLOORS = {"admin_function": ("system.logs", 2), "none": ("spools.inventory", 2),
                   "auditor": ("enterprise.audit", 1)}


def _principal(source: str, aal: int):
    return SimpleNamespace(type="user", source=source, auth_method=source,
                           assurance=Assurance(amr=("pwd",), aal=aal, phishing_resistant=False,
                                               auth_time=dt.datetime.now(dt.timezone.utc)))


def _vector_policy(p: dict) -> dict:
    return policy._normalize_policy({
        "sessions": {"manager_min_aal": p["manager_min_aal"], "auditor_min_aal": p["auditor_min_aal"],
                     "admin_min_aal": p["admin_min_aal"]},
        "step_up": {"directory_exempt": p["directory_exempt"], "service_accounts_exempt": p["sa_exempt"]},
    })


@pytest.mark.parametrize("row", [v for v in VECTORS if v["kind"] == "user" and v["floor"] in _STEP_UP_FLOORS],
                         ids=lambda v: f'{v["floor"]}-aal{v["aal"]}-{"ldap" if v["ldap"] else "local"}')
def test_w04_the_hub_step_up_agrees_with_the_floor_vectors(row):
    fn_key, level = _STEP_UP_FLOORS[row["floor"]]
    got = signin.step_up_requirement(fn_key, level, _principal("ldap" if row["ldap"] else "local", row["aal"]),
                                     _vector_policy(row["policy"]))
    if row["expected"]:
        assert got is None, got
    else:
        # X0135 (MR-AT-X0135): no step-up answer lifts a session above STEP_UP_MAX_AAL, so a floor above it that the
        # session is below offers nothing (step_up_unavailable) instead of factors that cannot meet it
        from spoolwarden.enterprise.auth.signin.step_up import STEP_UP_MAX_AAL
        assert got is not None
        unreachable = got["required_aal"] > STEP_UP_MAX_AAL and row["aal"] < got["required_aal"]
        assert got["error"] == ("step_up_unavailable" if row["ldap"] or unreachable else "step_up_required"), got


def test_w04_the_hub_step_up_decides_floors_only_through_floor_ok(monkeypatch):
    """Before: step_up_requirement compared the session's aal with the *_min_aal values itself, so floor_ok's answer
    changed nothing."""
    pol = policy._normalize_policy({"sessions": {"admin_min_aal": 2}})
    monkeypatch.setattr(policy_eval, "floor_ok", lambda *a, **k: False)
    got = signin.step_up_requirement("system.logs", 2, _principal("local", 3), pol)
    assert got is not None and got["error"] == "step_up_required" and got["required_aal"] == 2, got
    monkeypatch.setattr(policy_eval, "floor_ok", lambda *a, **k: True)
    assert signin.step_up_requirement("system.logs", 2, _principal("local", 1), pol) is None
    assert "min_aal" not in inspect.getsource(signin.step_up_requirement)


@pytest.mark.parametrize("source", ["local", "ldap"])
def test_w04_an_everyday_write_has_no_floor_and_an_admin_class_write_meets_admin_min_aal(source):
    """Before: every RW write met manager_min_aal, so a spools write at aal 1 under manager_min_aal 2 was asked to
    step up."""
    pol = policy._normalize_policy({"sessions": {"manager_min_aal": 2, "admin_min_aal": 2}})
    assert signin.step_up_requirement("spools.inventory", 2, _principal(source, 1), pol) is None
    got = signin.step_up_requirement("enterprise.users", 2, _principal(source, 1), pol)
    want = "step_up_required" if source == "local" else "step_up_unavailable"
    assert got is not None and got["error"] == want and got["required_aal"] == 2, got
    assert signin.step_up_requirement("enterprise.users", 2, _principal(source, 2), pol) is None


def test_w04_the_step_up_shapes_stay_the_same():
    pol = policy._normalize_policy({"sessions": {"admin_min_aal": 2, "auditor_min_aal": 3}})
    got = signin.step_up_requirement("system.logs", 2, _principal("local", 1), pol)
    assert got is not None and got["error"] == "step_up_required" and got["required_aal"] == 2
    assert got["options"] and got["pending_ref"] == "" and got["max_age_s"] == 0
    got = signin.step_up_requirement("enterprise.audit", 1, _principal("ldap", 2), pol)
    assert got is not None and got["error"] == "step_up_unavailable" and got["required_aal"] == 3
    assert got["options"] == []
    assert signin.step_up_requirement("system.logs", 1, _principal("local", 1), pol) is None
    assert policy_eval.floor_aal("none", pol) == 1 and policy_eval.floor_aal("nonsense", pol) == 3
    assert policy_eval.floor_aal("manage", pol, target_admin=True) == 2


# ---------------------------------------------------------------- the LDAP sync and the last built-in administrator


def _ldap_admin(name: str) -> dict:
    u = users.upsert_external_user("ldap", f"uid={name},dc=example,dc=test", name, "viewer")
    users.update_user(u["id"], role="administrator")
    return u


def _wait_for_lock_wait(pg_role_conn, deadline_s: float = 20.0) -> None:
    conn = pg_role_conn("postgres", autocommit=True)
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        n = conn.execute("SELECT count(*) FROM pg_catalog.pg_stat_activity "
                         " WHERE datname = current_database() AND wait_event_type = 'Lock'").fetchone()[0]
        if n:
            return
        time.sleep(0.05)
    raise AssertionError("the LDAP sync never waited on a lock")


def test_w10_a_sync_deactivation_and_a_concurrent_admin_removal_cannot_both_pass(env, pg_role_conn):
    """Two active built-in administrators. The helper's own update holds the built-in administrators' row locks and
    disables one; the sync deactivating the other must wait and then count what is left. Before: the sync read the
    count before its update, outside any lock, saw two, and deactivated the last one once the lock was released."""
    pol = policy.load_policy()
    pol["toggles"].update({"admins_local_only": False, "ldap_sso": True})
    pol["ldap"].update(_LDAP_CFG)
    policy.save_policy(pol)
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    lea = _ldap_admin("lea")

    result: dict = {}
    started = threading.Event()

    def _sync() -> None:
        started.set()
        try:
            result.update(scheduler.apply_ldap_changes(policy.load_policy(),
                                                       [{"user_id": lea["id"], "deactivate": True}]))
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            result["error"] = exc

    worker = threading.Thread(target=_sync, daemon=True)
    # another process's change (the helper's update of boss, or root's own pass): its own connection, the same
    # FOR UPDATE on the active built-in administrators that lock_active_builtin_admins takes
    other = pg_role_conn("postgres")
    try:
        other.execute("SET session_replication_role = replica")       # the account row alone, no trigger work
        locked = other.execute("SELECT id FROM identity.app_user WHERE active AND role_id = 'administrator' "
                               "ORDER BY id FOR UPDATE").fetchall()
        assert len(locked) == 2
        other.execute("UPDATE identity.app_user SET active = false WHERE id = %s", (boss["id"],))
        worker.start()
        assert started.wait(10)
        _wait_for_lock_wait(pg_role_conn)
        other.commit()
    finally:
        other.close()
    worker.join(30)
    assert not worker.is_alive()
    assert "error" not in result, result
    assert result[lea["id"]]["result"] == "admin_refused", result
    assert users.get_user(lea["id"])["active"] is True
    assert users.get_user(boss["id"])["active"] is False


def test_w10_the_locked_count_still_lets_a_sync_deactivate_one_of_two(env):
    pol = policy.load_policy()
    pol["toggles"].update({"admins_local_only": False, "ldap_sso": True})
    pol["ldap"].update(_LDAP_CFG)
    policy.save_policy(pol)
    users.create_user("boss", "administrator", password=ADMIN_PW)
    lea = _ldap_admin("lea")
    leo = _ldap_admin("leo")
    got = scheduler.apply_ldap_changes(policy.load_policy(), [{"user_id": lea["id"], "deactivate": True},
                                                              {"user_id": leo["id"], "deactivate": True}])
    assert got[lea["id"]]["result"] == "deactivated", got
    assert got[leo["id"]]["result"] == "deactivated", got
    with pytest.raises(users.LastBuiltinAdministrator):
        users.update_user(users.get_by_username("boss")["id"], active=False, keep_builtin_admin=True)
    assert users.get_by_username("boss")["active"] is True


# ---------------------------------------------------------------- a same-host restore and the new policy columns


def test_a_same_host_restore_carries_the_live_step_up_and_sso_columns(env, pg_cluster, pg_db, pg_role_conn,
                                                                     tmp_path):
    from spoolwarden.enterprise.store import restore

    users.create_user("boss", "administrator", password=ADMIN_PW)
    live_contexts = ["urn:example:mfa-one", "urn:example:mfa-two"]
    pol = policy.load_policy()
    pol["step_up"].update({"directory_exempt": True, "service_accounts_exempt": False})
    pol["sso"]["mfa_contexts"] = list(live_contexts)
    policy.save_policy(pol)

    ci = restore.make_conninfo(host=pg_cluster.connect_host, port=pg_cluster.port, dbname=pg_db, user="sw_owner")
    live_xml = tmp_path / "live.xml"
    assert restore._capture_live_state(ci, live_xml) == "same_host"
    live = restore._read_live_state(live_xml)
    doc = live["policy"]["document"]
    assert (doc["step_up_directory_exempt"], doc["step_up_service_accounts_exempt"]) == (True, False)
    assert list(doc["sso_mfa_contexts"]) == live_contexts

    # the dump's policy: the shipped values
    policy.save_policy(policy._normalize_policy({}))
    cols = "step_up_directory_exempt, step_up_service_accounts_exempt, sso_mfa_contexts"
    conn = pg_role_conn("sw_owner")
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {cols} FROM policy.document ORDER BY version DESC LIMIT 1")
            assert cur.fetchone()[:2] == (False, True)
            *_rest, carried = restore._apply_never_wider(cur, live, allow_wider=False)
            assert carried is True
            cur.execute(f"SELECT {cols} FROM policy.document ORDER BY version DESC LIMIT 1")
            got = cur.fetchone()
        assert (got[0], got[1], list(got[2])) == (True, False, live_contexts)
    finally:
        conn.rollback()
