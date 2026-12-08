"""Tests for Stage 3 gateway qualification schema, version pins, drift invalidation, and AT-040/044/054/055/057/098."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from spoolwarden.plugins.print_management import service
from spoolwarden.plugins.print_management.gateway import qualification

ALL_PASS_FEATURES = {k: "pass" for k in qualification.REQUIRED_FEATURES}  # Valid 10-key feature result map.


def _valid_manifest(**overrides) -> dict:
    base = {
        "profile_id": "orca-sw-agent",
        "profile_revision": 1,
        "slicer_build": "OrcaSlicer-2.5.2",
        "slicer_sha256": "a" * 64,
        "source_commit": "0123456789abcdef0123456789abcdef01234567",
        "gateway_version": "1.0.0",
        "auth_mode": "service_account_mtls",
        "tls_mode": "strict_mtls",
        "acl_revision": "vlan-acl-v3",
        "preserves_admission_context": True,
        "status": "pass",
        "evidence_level": "R",
        "feature_results": dict(ALL_PASS_FEATURES),
        "evidence_refs": [{"kind": "vlan_pcap", "ref": "lab-run-01"}],
        "reviewer": "usr_admin1",
        "approved_at": "2026-12-06T00:00:00Z",
    }
    base.update(overrides)
    return base


def test_at040_unsupported_profile_returns_honest_unavailable():
    """AT-040: Unsupported native profile returns unavailable with companion_native=False."""
    res = qualification.handle_unsupported_profile("bambu-native")
    assert res["status"] == "unavailable"
    assert res["companion_supported"] is True
    assert res["companion_native"] is False


def test_at044_rolling_branch_and_missing_sha256_rejected_for_release():
    """AT-044: Rolling branch names and null/invalid slicer_sha256 are rejected for R approval."""
    errs_branch = qualification.validate_qualification_record(_valid_manifest(source_commit="main"))
    assert any("rolling" in e for e in errs_branch)

    errs_sha = qualification.validate_qualification_record(_valid_manifest(slicer_sha256=None))
    assert any("slicer_sha256" in e for e in errs_sha)

    assert qualification.validate_qualification_record(_valid_manifest()) == []


def test_at054_bambu_native_requires_vendor_authorized_evidence():
    """AT-054: bambu-native cannot be marked pass/R without vendor_authorized evidence_refs."""
    errs = qualification.validate_qualification_record(
        _valid_manifest(profile_id="bambu-native", evidence_refs=[{"kind": "lab_guess"}])
    )
    assert any("bambu-native" in e for e in errs)

    ok_errs = qualification.validate_qualification_record(
        _valid_manifest(profile_id="bambu-native", evidence_refs=[{"vendor_authorized": True, "ref": "bambu-doc"}])
    )
    assert ok_errs == []


def test_at055_release_manifest_requires_acl_revision_and_strict_tls():
    """AT-055: Release-approved (R) manifest requires acl_revision and strict_ca/strict_mtls."""
    errs_acl = qualification.validate_qualification_record(_valid_manifest(acl_revision=None))
    assert any("acl_revision" in e for e in errs_acl)

    errs_tls = qualification.validate_qualification_record(_valid_manifest(tls_mode="unverified_rejected"))
    assert any("strict_ca" in e for e in errs_tls)


def test_at057_drift_invalidation_migration_triggers_present():
    """AT-057: 0027 migration defines drift-invalidation triggers disabling native_enabled on version/printer drift."""
    from pathlib import Path

    sql_path = Path(__file__).resolve().parents[1] / "spoolwarden" / "enterprise" / "store" / "migrations" / "0027_production_gateway_and_companion.sql"
    sql_text = sql_path.read_text(encoding="utf-8")
    assert "invalidate_protocol_profile_drift" in sql_text
    assert "disable_native_on_profile_invalidation" in sql_text
    assert "invalidate_native_on_printer_drift" in sql_text


def test_at098_qualification_handle_returns_404_when_disabled(monkeypatch):
    """AT-098: qualification.handle returns 404 not_found when native_slicer capability is disabled."""
    monkeypatch.setattr(service, "capability_enabled", lambda _cap: False, raising=False)
    req = SimpleNamespace(
        state=SimpleNamespace(token="tok", user={"id": "usr_1", "type": "user"}),
        headers={},
    )
    resp = asyncio.run(qualification.handle(req))
    assert resp.status_code == 404
    assert resp.body == b'{"error":"not_found"}'


def test_s3_pg_qualification_cli_drift_triggers_and_restore(
    pg_cluster, pg_db, pg_role_conn, pg_store, tmp_path
):
    """S3-#5 & S3-#10: Real PG 0027 test for filtered record_qualification, drift triggers, and same-host restore."""
    from uuid import uuid4
    from spoolwarden.enterprise.store import restore
    from spoolwarden.enterprise.store.repos import production_gateway_qualification
    from test_print_management_ownership import _login

    manifest = _valid_manifest(profile_id="orca-host", firmware_version="1.0.0")
    filtered = {k: v for k, v in manifest.items() if k in qualification.RECORD_QUALIFICATION_KEYS}
    with pg_store["helper"].write.helper() as wtx:
        rec = production_gateway_qualification.record_qualification(wtx, **filtered)
        assert rec["outcome"] == "ok"
    with pg_store["helper"].read.helper() as rtx:
        rows = production_gateway_qualification.list_qualifications(rtx) or []
        assert any(r.get("profile_id") == "orca-host" and r.get("status") == "pass" for r in rows)
    with pg_store["service"].read.task("production_gateway") as rtx:
        svc_rows = production_gateway_qualification.list_qualifications(rtx) or []
        assert any(r.get("profile_id") == "orca-host" and r.get("status") == "pass" for r in svc_rows)

    owner = pg_role_conn("sw_owner", autocommit=True)
    ep_id = str(uuid4())
    with owner.transaction(), owner.cursor() as cur:
        owner_id, _ = _login(cur, "s3-qual-owner", "administrator")
        cur.execute(
            "INSERT INTO production.printer_profile(printer_id, owner_id, pool_id, registry_generation, revision, config_digest) "
            "VALUES('s3-qual-prn', %s, 's3-qual-pool', 1, 1, %s)",
            (owner_id, "d" * 64),
        )
        cur.execute(
            "INSERT INTO production.endpoint_binding(endpoint_id, printer_id, owner_id, revision, enabled) "
            "VALUES(%s::uuid, 's3-qual-prn', %s, 1, true)",
            (ep_id, owner_id),
        )
        cur.execute(
            "INSERT INTO production.gateway_endpoint("
            "endpoint_id, owner_id, slug, display_name, kind, physical_binding_id, revision, enabled, native_enabled) "
            "VALUES(%s::uuid, %s, 's3-qual-ep', 'S3 Qual Ep', 'physical', %s::uuid, 1, true, true)",
            (ep_id, owner_id, ep_id),
        )
        cur.execute(
            "INSERT INTO production.gateway_endpoint_profile(endpoint_id, profile_id, profile_revision, allow_status) "
            "VALUES(%s::uuid, 'orca-host', 1, true)",
            (ep_id,),
        )
        # Drift firmware_version -> trigger invalidates profile and disables native_enabled
        cur.execute(
            "UPDATE production.gateway_protocol_profile SET firmware_version = '2.0.0' "
            "WHERE profile_id = 'orca-host' AND profile_revision = 1"
        )
        cur.execute(
            "SELECT status FROM production.gateway_protocol_profile WHERE profile_id = 'orca-host' AND profile_revision = 1"
        )
        assert cur.fetchone()[0] == "invalidated"
        cur.execute("SELECT native_enabled, revision FROM production.gateway_endpoint WHERE endpoint_id = %s::uuid", (ep_id,))
        native_en, rev = cur.fetchone()
        assert native_en is False
        assert rev >= 2

    # Same-host restore captures and applies gateway_protocol_profiles
    ci = restore.make_conninfo(host=pg_cluster.connect_host, port=pg_cluster.port, dbname=pg_db, user="sw_owner")
    live_xml = tmp_path / "live_qual.xml"
    assert restore._capture_live_state(ci, live_xml) == "same_host"
    live = restore._read_live_state(live_xml)
    assert "gateway_protocol_profiles" in live
    with owner.transaction(), owner.cursor() as cur:
        restore._apply_never_wider(cur, live, allow_wider=False)
