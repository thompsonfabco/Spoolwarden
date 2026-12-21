"""Regression tests for Stage 5 hardening and PostgreSQL store invariants.

Covers:
1. Local provider proof sanitization and helper-context isolation (ignoring untrusted `_in_helper` / `_helper_tx` hints).
2. Default `admin_min_aal == 1` in `policy.DEFAULTS` and normalized policies.
3. `RoleCheckError` and `SchemaIncompatibleError` inheriting from `StoreUnavailable` and mapping to HTTP 503.
4. Fail-closed `policy.load_policy` and `setup_helper._pg_load_policy` when `policy.document` is empty.
5. `break_glass.is_active()` overlay on `policy.public_policy()` when PostgreSQL is unavailable.
6. `backup.EXCLUDE` omitting `enterprise/break-glass.xml` and `enterprise/setup_code_fallback`.
7. `scim.patch_user_from_scim` preserving Hub/admin `disabled_by` attribution across re-deactivation and profile edits.
8. `password_hash.parse_phc` rejecting Unicode superscript and non-ASCII digits cleanly.
9. Removal of `pass_continues` bypass and exclusion of `recovery_codes` from `remaining_second` during self-revocation.
10. `render.ensure_partitions` and `manifest.xml` / `0001` / `0002` / `0003` / `0004` SQL and manifest invariants.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from spoolwarden import backup, config, helper as setup_helper
from spoolwarden.helper import _auth_enrol, _auth_factors, server as helper_server, tx as helper_tx
from spoolwarden.enterprise import policy, scim
from spoolwarden.enterprise.auth import helper_client, password_hash, providers as auth_providers
from spoolwarden.enterprise.auth.providers import (
    password as password_provider,
    recovery as recovery_provider,
    totp as totp_provider,
)
from spoolwarden.enterprise.auth.pending import PendingSignIn, hash_ref
from spoolwarden.enterprise.auth.types import AccountRef, ClientContext, CredentialMeta
from spoolwarden.enterprise.store import break_glass, render
from spoolwarden.enterprise.store.errors import (
    RestorePendingError,
    RoleCheckError,
    SchemaIncompatibleError,
    StoreUnavailable,
)
from spoolwarden.enterprise.store.types import UserRecord

STORE_DIR = Path(render.__file__).resolve().parent.parent
MANIFEST_PATH = STORE_DIR / "manifest.xml"
MIGRATIONS_DIR = STORE_DIR / "migrations"


def _sample_account(*, active: bool = True) -> AccountRef:
    return AccountRef(
        id="usr_stage5test000001",
        username="alice",
        display_name="Alice",
        email="alice@example.test",
        source="local",
        issuer=None,
        subject=None,
        role_id="operator",
        active=active,
        must_change_password=False,
        admin_class=False,
        credential_types=frozenset({"password", "totp", "recovery_codes"}),
    )


def _sample_pending() -> PendingSignIn:
    now = datetime.now(timezone.utc)
    ref = "pend_stage5test000001"
    return PendingSignIn(
        ref=ref,
        ref_hash=hash_ref(ref),
        user_id="usr_stage5test000001",
        client_kind="browser",
        client_type="hub",
        client_ip="192.0.2.10",
        network="",
        pkce_challenge="",
        redirect_uri="",
        first_method=None,
        amr=(),
        phishing_resistant=False,
        satisfied=(),
        fails=0,
        created_at=now,
        expires_at=now,
    )


def _sample_client() -> ClientContext:
    return ClientContext(kind="browser", surface="hub", client_type="hub", client_ip="192.0.2.10")


# ---------------------------------------------------------------------------
# 1. Raw proof sanitization & in_helper_context ignoring _in_helper
# ---------------------------------------------------------------------------


def test_in_helper_context_ignores_dict_hints_and_uses_explicit_contextvar(monkeypatch):
    monkeypatch.delenv("FK_PROCESS", raising=False)
    monkeypatch.delenv("SPOOLWARDEN_PROCESS", raising=False)
    assert auth_providers.in_helper_context(None) is False
    assert auth_providers.in_helper_context({"_in_helper": True, "_helper_tx": object()}) is False

    with auth_providers.helper_execution(True):
        assert auth_providers.in_helper_context({"_in_helper": False}) is True
        with auth_providers.helper_execution(False):
            assert auth_providers.in_helper_context({"_in_helper": True}) is False
    assert auth_providers.in_helper_context({"_in_helper": True}) is False


def test_providers_sanitize_raw_proof_before_forwarding_to_helper(monkeypatch):
    monkeypatch.delenv("FK_PROCESS", raising=False)
    monkeypatch.delenv("SPOOLWARDEN_PROCESS", raising=False)
    forwarded: list[tuple[str, dict]] = []

    def fake_call(op, fields=None, **kw):
        forwarded.append((op, dict(fields or {})))
        if op == "enterprise_factor_enrol_confirm":
            return {
                "ok": True,
                "credential": {
                    "id": "crd_1",
                    "user_id": "usr_stage5test000001",
                    "type": "password",
                    "state": "active",
                    "name": "Password",
                },
            }
        return {"ok": True, "verified": True, "user_id": "usr_stage5test000001", "amr": ["pwd"], "credential_id": "crd_1"}

    monkeypatch.setattr(helper_client, "call", fake_call)
    acct = _sample_account()
    pending = _sample_pending()
    client = _sample_client()

    password_provider.PasswordProvider().verify(
        pending,
        acct,
        {"username": "alice", "password": "secret-pw-123", "_in_helper": True, "_helper_tx": "forged", "extra": 1},
        {},
        client,
    )
    password_provider.PasswordProvider().enrol_finish(
        acct,
        {"client_ip": "192.0.2.10"},
        {"password": "new-secret-pw-123", "_in_helper": True, "_helper_tx": "forged", "extra": 2},
        {},
    )
    totp_provider.TotpProvider().verify(
        pending,
        acct,
        {"code": "123456", "_in_helper": True, "_helper_tx": "forged", "extra": 3},
        {},
        client,
    )
    recovery_provider.RecoveryProvider().verify(
        pending,
        acct,
        {"recovery_code": "AAAA-BBBB-CCCC-DDDD", "_in_helper": True, "_helper_tx": "forged", "extra": 4},
        {},
        client,
    )

    assert len(forwarded) == 4
    expected_proof_keys = [
        {"username", "password"},
        {"password"},
        {"code"},
        {"recovery_code"},
    ]
    for (_op, payload), expected_keys in zip(forwarded, expected_proof_keys, strict=True):
        proof_sent = payload["proof"]
        assert set(proof_sent.keys()) == expected_keys
        assert "_in_helper" not in proof_sent and "_helper_tx" not in proof_sent and "extra" not in proof_sent


# ---------------------------------------------------------------------------
# 2. Policy defaults: admin_min_aal == 1
# ---------------------------------------------------------------------------


def test_policy_defaults_admin_min_aal_is_one():
    assert policy.DEFAULTS["sessions"]["admin_min_aal"] == 1
    assert policy._normalize_policy({})["sessions"]["admin_min_aal"] == 1


# ---------------------------------------------------------------------------
# 3. RoleCheckError & SchemaIncompatibleError subclass StoreUnavailable
# ---------------------------------------------------------------------------


def test_role_check_and_schema_incompatible_subclass_store_unavailable():
    assert issubclass(RestorePendingError, StoreUnavailable)
    assert issubclass(RoleCheckError, StoreUnavailable)
    assert issubclass(SchemaIncompatibleError, StoreUnavailable)

    rc = RoleCheckError("bad role check", check="rls_gate")
    assert isinstance(rc, StoreUnavailable) and rc.reason == "rls_gate"
    ref_rc = helper_server._translate_store_error(rc)
    assert ref_rc is not None and ref_rc.status == 503 and ref_rc.extra.get("code") == "ent_db_unavailable"

    si = SchemaIncompatibleError("too old", actual=1, required=4, compatible_from=4)
    assert isinstance(si, StoreUnavailable) and si.reason == "schema_incompatible"
    ref_si = helper_server._translate_store_error(si)
    assert ref_si is not None and ref_si.status == 503 and ref_si.extra.get("code") == "schema_incompatible"


# ---------------------------------------------------------------------------
# 4. Fail-closed load_policy & _pg_load_policy on empty policy.document
# ---------------------------------------------------------------------------


def test_load_policy_and_helper_pg_load_policy_fail_closed_when_document_empty(monkeypatch):
    from spoolwarden.enterprise.store.repos import policy as policy_repo

    fake_tx = SimpleNamespace(kind="helper", read_only=True)
    monkeypatch.setattr(policy_repo, "current", lambda tx: None)
    with pytest.raises(StoreUnavailable, match="policy document missing"):
        policy.load_policy(tx=fake_tx)

    # Explicit opt-in still returns defaults when requested
    pol = policy.load_policy(tx=fake_tx, allow_empty=True, apply_break_glass=False)
    assert pol["sessions"]["admin_min_aal"] == 1

    monkeypatch.setattr(helper_tx, "_repos", lambda: SimpleNamespace(policy=SimpleNamespace(current=lambda tx: None)))
    with pytest.raises(StoreUnavailable, match="policy document missing"):
        helper_tx._pg_load_policy(tx=fake_tx)


@pytest.mark.parametrize("document", ["", " ", "\n\t \n"], ids=["empty", "blank", "lines"])
def test_a_blank_document_is_missing_and_not_the_default_policy(monkeypatch, document):
    from spoolwarden.enterprise.store.repos import policy as policy_repo

    fake_tx = SimpleNamespace(kind="helper", read_only=True)
    stored = SimpleNamespace(document=document, admins_local_only=True)
    monkeypatch.setattr(policy_repo, "current", lambda tx: stored)
    monkeypatch.setattr(helper_tx, "_repos", lambda: SimpleNamespace(policy=policy_repo))
    for load in (policy.load_policy, helper_tx._pg_load_policy):
        with pytest.raises(StoreUnavailable, match="policy document missing"):
            load(tx=fake_tx)
    with pytest.raises(policy.PolicyError):
        policy._parse_xml(document)
    saved = policy._render_xml(policy._normalize_policy({}))    # what a save without any setting stores
    stored.document = saved.decode("utf-8")
    assert policy.load_policy(tx=fake_tx, apply_break_glass=False)["network"]["admin_allowlist"] == []


@pytest.mark.parametrize("document", [
    "<enterprise-policy/>", '<enterprise-policy version="1"></enterprise-policy>', "<enterprise-policy>\n  <!-- none -->\n</enterprise-policy>",
    "<enterprise-policy><x/></enterprise-policy>", '<enterprise-policy><x a="1"><y/></x></enterprise-policy>',
    "<enterprise-policy><toggles/></enterprise-policy>", "<enterprise-policy><toggles/><password/></enterprise-policy>",
    "<enterprise-policy><toggles><unknown/></toggles></enterprise-policy>", '<enterprise-policy><sessions foo="1"/></enterprise-policy>',
    "<enterprise-policy><network><egress_proxy/></network></enterprise-policy>",
    '<enterprise-policy><toggles><toggle name="rbac"/></toggles></enterprise-policy>',
    '<enterprise-policy><password min_length=""/></enterprise-policy>',
], ids=["bare", "empty element", "comment only", "unknown element", "unknown with content", "empty section",
        "empty sections", "section with an unknown child", "section with an unknown attribute", "empty egress proxy",
        "toggle without a value", "empty attribute alone"])
def test_a_document_without_settings_is_damage_and_not_the_defaults(monkeypatch, document):
    from spoolwarden.enterprise.store.repos import policy as policy_repo

    with pytest.raises(policy.PolicyError, match="no settings"):
        policy._parse_xml(document)
    fake_tx = SimpleNamespace(kind="helper", read_only=True)
    monkeypatch.setattr(policy_repo, "current", lambda tx: SimpleNamespace(document=document, admins_local_only=True))
    monkeypatch.setattr(helper_tx, "_repos", lambda: SimpleNamespace(policy=policy_repo))
    with pytest.raises(policy.PolicyError):
        policy.load_policy(tx=fake_tx, apply_break_glass=False)
    with pytest.raises(policy.PolicyError):
        helper_tx._pg_load_policy(tx=fake_tx)


# ---------------------------------------------------------------------------
# 5. break_glass.is_active() overlay when DB is down
# ---------------------------------------------------------------------------


def test_public_policy_refuses_even_with_break_glass_file_when_db_unavailable(tmp_path, monkeypatch):
    from spoolwarden.enterprise.store.repos import policy as policy_repo

    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setattr(
        policy_repo,
        "public_policy",
        lambda read: (_ for _ in ()).throw(StoreUnavailable("database down")),
    )
    fake_read = object()

    # Inactive break-glass propagates StoreUnavailable
    assert break_glass.is_active() is False
    with pytest.raises(StoreUnavailable):
        policy.public_policy(read=fake_read)

    # a legacy marker cannot supply a login-disabled public policy during an outage.
    break_glass.set_login_off(reason="db outage recovery", actor="root")
    assert break_glass.is_active() is False
    with pytest.raises(StoreUnavailable, match="database down"):
        policy.public_policy(read=fake_read)


# ---------------------------------------------------------------------------
# 6. backup.EXCLUDE covers break-glass.xml & setup_code_fallback
# ---------------------------------------------------------------------------


def test_backup_exclude_covers_break_glass_and_setup_code_fallback():
    etc_excl = backup.EXCLUDE["etc/filament-kit"]
    assert "enterprise/break-glass.xml" in etc_excl
    assert "enterprise/setup_code_fallback" in etc_excl
    assert backup._excluded("etc/filament-kit", "enterprise/break-glass.xml") is True
    assert backup._excluded("etc/filament-kit", "enterprise/setup_code_fallback") is True


# ---------------------------------------------------------------------------
# 7. SCIM PATCH preserves "admin" / "hub" disabled_by
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("prior_disabled_by", ["admin", "hub"])
def test_scim_patch_preserves_hub_or_admin_disabled_by(monkeypatch, prior_disabled_by):
    from spoolwarden.enterprise.store.repos import roles as roles_repo, users as users_repo

    now = datetime.now(timezone.utc)
    existing = UserRecord(
        id="usr_scim0000000001",
        username="ext-bob",
        display_name="Bob",
        email="bob@example.test",
        source="saml",
        issuer="https://idp.example.test/meta",
        subject="ext-bob",
        role_id="viewer",
        admin_class=False,
        active=False,
        must_change_password=False,
        created_at=now,
        updated_at=now,
        last_login_at=None,
        disabled_at=now,
        disabled_by=prior_disabled_by,
    )
    recorded_updates: list[dict] = []
    queued_events: list[tuple] = []

    class _FakeWrite:
        @contextmanager
        def helper(self):
            # the helper transaction's interface SCIM uses: the change's audit event is queued in it (Tx.event)
            yield SimpleNamespace(kind="helper", read_only=False,
                                  event=lambda kind, subject, actor, data=None, **kw: queued_events.append(
                                      (kind, dict(data or {}))))

    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(scim, "_helper_store", lambda what="SCIM": SimpleNamespace(write=_FakeWrite()))
    monkeypatch.setattr(users_repo, "get_by_id", lambda tx, uid: existing)
    monkeypatch.setattr(
        roles_repo,
        "get_role",
        lambda tx, rid: SimpleNamespace(id=rid, admin_class=(rid == "administrator")),
    )

    def fake_update(tx, uid, **kw):
        recorded_updates.append(dict(kw))
        return UserRecord(
            id=existing.id,
            username=existing.username,
            display_name=kw.get("display_name") or existing.display_name,
            email=existing.email,
            source=existing.source,
            issuer=existing.issuer,
            subject=existing.subject,
            role_id=existing.role_id,
            admin_class=False,
            active=existing.active,
            must_change_password=False,
            created_at=now,
            updated_at=now,
            last_login_at=None,
            disabled_at=existing.disabled_at,
            disabled_by=existing.disabled_by if kw.get("disabled_by") is None else kw["disabled_by"],
        )

    monkeypatch.setattr(users_repo, "update_user", fake_update)

    # Sending active=False for an already Hub/admin-disabled account must NOT overwrite disabled_by with "scim"
    scim.patch_user_from_scim(
        existing.id,
        {"schemas": [scim.SCIM_PATCH_SCHEMA], "Operations": [{"op": "replace", "value": {"active": False, "displayName": "Bob B"}}]},
    )
    assert recorded_updates and recorded_updates[-1]["disabled_by"] is None
    assert [(k, d.get("action")) for k, d in queued_events] == [("enterprise.user_changed", "scim_updated")]

    # Re-activating via SCIM must be refused while disabled_by != "scim"
    with pytest.raises(scim.ScimError, match="disabled on the Hub"):
        scim.patch_user_from_scim(
            existing.id,
            {"schemas": [scim.SCIM_PATCH_SCHEMA], "Operations": [{"op": "replace", "value": {"active": True}}]},
        )


# ---------------------------------------------------------------------------
# 8. password_hash.parse_phc rejects Unicode superscript / non-ASCII digits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_phc",
    [
        "$scrypt$ln=1\u00b2,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        "$scrypt$ln=17,r=\u00b8,p=1$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        "$scrypt$ln=17,r=8,p=\u00b9$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        "$scrypt$ln=\u0661\u0667,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        "$scrypt$ln=\uff11\uff17,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    ],
)
def test_parse_phc_rejects_non_ascii_and_superscript_digits(bad_phc):
    assert password_hash.parse_phc(bad_phc) is None


# ---------------------------------------------------------------------------
# 9. pass_continues removed & recovery_codes excluded from remaining_second
# ---------------------------------------------------------------------------


def test_setup_helper_removed_pass_continues_bypass():
    schema = setup_helper._SCHEMAS["enterprise_ldap_sync_op"]
    assert "pass_continues" not in schema
    assert "grant_ref" in schema
    assert not hasattr(setup_helper, "_code_use_on_record")


def test_enterprise_factor_revoke_excludes_recovery_codes_from_remaining_second(monkeypatch):
    now = datetime.now(timezone.utc)
    caller_row = SimpleNamespace(
        user_id="usr_rev000000000001",
        username="carol",
        role_id="operator",
        session_id="ses_rev000000000001",
        sealed=True,
        role_admin_class=False,
        restrictions=(),
    )
    creds = [
        CredentialMeta(id="crd_pw", user_id=caller_row.user_id, type="password", state="active", name="Password",
                       created_at=now, changed_at=now, last_used_at=None, expires_at=None),
        CredentialMeta(id="crd_totp", user_id=caller_row.user_id, type="totp", state="active", name="Authenticator",
                       created_at=now, changed_at=now, last_used_at=None, expires_at=None),
        CredentialMeta(id="crd_rec", user_id=caller_row.user_id, type="recovery_codes", state="active", name="Recovery codes",
                       created_at=now, changed_at=now, last_used_at=None, expires_at=None),
    ]

    class _FakeStore:
        class _Read:
            @contextmanager
            def helper(self):
                yield SimpleNamespace(kind="helper", read_only=True)

        read = _Read()

    target_user = UserRecord(
        id=caller_row.user_id,
        username="carol",
        display_name="Carol",
        email="carol@example.test",
        source="local",
        issuer=None,
        subject=None,
        role_id="operator",
        admin_class=False,
        active=True,
        must_change_password=False,
        created_at=now,
        updated_at=now,
        last_login_at=None,
        disabled_at=None,
        disabled_by="",
    )
    fake_repos = SimpleNamespace(
        credentials=SimpleNamespace(
            list_meta=lambda tx, uid, state="active": list(creds),
            second_factor_required=lambda tx, uid: True,
        ),
        policy=SimpleNamespace(
            current=lambda tx: SimpleNamespace(document=policy._render_xml(policy._normalize_policy(None)).decode("utf-8"),
                                               admins_local_only=True),
        ),
    )
    for mod in (helper_tx, _auth_enrol, _auth_factors):
        monkeypatch.setattr(mod, "_store", lambda: _FakeStore())
        monkeypatch.setattr(mod, "_repos", lambda: fake_repos)
        monkeypatch.setattr(mod, "_pg_get_user", lambda uid, tx=None: target_user)
    monkeypatch.setitem(helper_tx._CALLER, "row", caller_row)
    monkeypatch.setitem(helper_tx._CALLER, "self_revoke", True)
    try:
        with pytest.raises(setup_helper.Refused) as exc_info:
            _auth_enrol._enterprise_factor_revoke({"credential_id": "crd_totp"})
        assert exc_info.value.status == 409
        assert exc_info.value.extra.get("code") == "last_factor_required"
    finally:
        helper_tx._CALLER.clear()


# ---------------------------------------------------------------------------
# 10. render.ensure_partitions & manifest.xml / 0001 / 0002 / 0003 / 0004 invariants
# ---------------------------------------------------------------------------


def test_manifest_and_migrations_stage5_invariants():
    manifest_text = MANIFEST_PATH.read_text(encoding="utf-8")
    root = ET.fromstring(manifest_text)

    # partition_ensure removed from SQL & manifest; handled by render.ensure_partitions
    funcs = {(el.attrib["schema"], el.attrib["name"]): el.attrib for el in root.findall("./functions/function")}
    assert ("ops", "partition_ensure") not in funcs
    sql_0004 = (MIGRATIONS_DIR / "0004_api_audit.sql").read_text(encoding="utf-8")
    assert "partition_ensure" not in sql_0004

    # ctx.session_id defined & granted in manifest and 0002_ctx_rls.sql
    assert ("ctx", "session_id") in funcs
    assert "sw_views" in funcs[("ctx", "session_id")]["execute"]
    assert "sw_api" in funcs[("ctx", "session_id")]["execute"]
    for internal in ("_mac", "_set", "_get"):
        assert funcs[("ctx", internal)]["execute"] == ""

    # Manifest table ACL updates: ops.note, identity.credential, identity.service_account, auth.network_marker
    tables = {(el.attrib["schema"], el.attrib["name"]): el for el in root.findall("./table")}
    note_el = tables[("ops", "note")]
    assert any(w.attrib.get("role") == "helper_w" and w.attrib.get("access") == "direct" for w in note_el.findall("./write"))
    assert any(r.attrib.get("role") == "service_r" and "self" in r.attrib.get("levels", "") for r in note_el.findall("./read"))

    cred_el = tables[("identity", "credential")]
    assert any(
        d.attrib.get("role") == "sw_api" and d.attrib.get("ops") == "select(user_id,type,state)"
        for d in cred_el.findall("./definer")
    )

    sa_el = tables[("identity", "service_account")]
    assert not any("sa_use_note" in w.attrib.get("functions", "") for w in sa_el.findall("./write"))

    # sw_api writes auth.network_marker through api.marker_set (an upsert) and deletes through
    # marker_delete_prefix and cleanup_expired_flows (storage design 4.2, function list); the helper deletes directly
    nm_el = tables[("auth", "network_marker")]
    assert any(
        d.attrib.get("role") == "sw_api" and d.attrib.get("ops") == "select insert update delete"
        for d in nm_el.findall("./definer")
    )
    assert any(
        w.attrib.get("role") == "helper_w" and w.attrib.get("ops") == "select delete"
        for w in nm_el.findall("./write")
    )

    # 0001_base.sql: ops.note limit 200 (storage design 3, ops.note; the LDAP gone-snapshot that needed more has its
    # own typed table, ops.ldap_sync_snapshot) & admins_local_only_policy_guard trigger
    sql_0001 = (MIGRATIONS_DIR / "0001_base.sql").read_text(encoding="utf-8")
    assert "length(value) <= 200" in sql_0001
    assert "length(value) <= 65536" not in sql_0001
    assert "CREATE TABLE ops.ldap_sync_snapshot" in sql_0001
    assert "admins_local_only_policy_guard" in sql_0001

    # 0002_ctx_rls.sql: ctx.session_id, enrol_phr, admins_local_only guard, second_factor_required granted to sw_api
    sql_0002 = (MIGRATIONS_DIR / "0002_ctx_rls.sql").read_text(encoding="utf-8")
    assert "CREATE FUNCTION ctx.session_id()" in sql_0002
    assert "enrol_phr" in sql_0002
    assert "IF d.admins_local_only AND r.admin_class AND u.source <> 'local' THEN" in sql_0002
    assert "TO sw_ctx, sw_api, sw_helper_r, sw_helper_w" in sql_0002

    # 0003_api_core.sql: session_touch session binding + idle check, attempt_reserve pruning,
    # attempt_count + signin_account_lookup granted to sw_service_w only, code_grant cleanup
    sql_0003 = (MIGRATIONS_DIR / "0003_api_core.sql").read_text(encoding="utf-8")
    assert "s.id = (SELECT ctx.session_id())" in sql_0003
    assert "s.last_seen_at + make_interval(secs => s.idle_s)" in sql_0003
    assert "OFFSET greatest(64, p_max)" in sql_0003
    assert "CREATE FUNCTION api.attempt_count(" in sql_0003
    assert "CREATE FUNCTION api.signin_account_lookup(" in sql_0003
    assert "GRANT EXECUTE ON FUNCTION api.signin_account_lookup(text, text) TO sw_service_w" in sql_0003
    assert "GRANT EXECUTE ON FUNCTION api.attempt_count(text, integer) TO sw_service_w" in sql_0003
    assert "DELETE FROM auth.code_grant" in sql_0003


def test_render_ensure_partitions_creates_current_plus_3_months_with_strict_acls(pg_role_conn):
    now_utc = datetime.now(timezone.utc)
    expected_months = []
    for offset in range(4):
        m0 = (now_utc.month - 1) + offset
        y = now_utc.year + m0 // 12
        m = (m0 % 12) + 1
        expected_months.append(f"y{y:04d}m{m:02d}")

    with pg_role_conn("sw_owner") as conn:
        render.ensure_partitions(conn)
        conn.commit()
        with conn.cursor() as cur:
            # both parents are backup="data": sw_backup reads every backed-up table (storage design 5.3), and
            # pg_dump reads a partitioned table's rows from its partitions
            for schema_name, parent, allowed in (
                ("audit", "event", ("sw_owner", "sw_backup")),
                ("identity", "service_account_use", ("sw_owner", "sw_backup")),
            ):
                for suffix in expected_months:
                    part = f"{parent}_{suffix}"
                    cur.execute(
                        "SELECT c.relacl::text[] "
                        "FROM pg_catalog.pg_class c "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = %s AND c.relname = %s",
                        (schema_name, part),
                    )
                    row = cur.fetchone()
                    assert row is not None, f"missing partition {schema_name}.{part}"
                    acl = row[0] or []
                    for entry in acl:
                        grantee = entry.split("=", 1)[0]
                        assert grantee in allowed, (schema_name, part, acl)
