"""PM-703 (AT-028 & AT-080) backup snapshot and never-wider recovery tests."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from starlette.testclient import TestClient

from spoolwarden import backup, backup_crypt, cli, config, modules
from spoolwarden.api import create_app
from spoolwarden.bridge import family, registry
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import restore
from spoolwarden.enterprise.store.errors import RestorePendingError
from spoolwarden.enterprise.store.repos import production_dispatch
from spoolwarden.plugins.print_management import admission_anchor, service, usage_cutover
from test_enterprise_pg_restore_scope import _ci, _release
from test_print_management_admission_anchor import host  # noqa: F401 -- POSIX admission anchor fixture.
from test_print_management_ownership import _login
from test_print_management_recovery_pm211 import _seed_send_admitted, _seed_valid_policy, _setup_backup_env


_DEAD_LIVE_CI = restore.make_conninfo(host="/nonexistent-pg-socket", port=1, dbname="spoolwarden", user="sw_backup")  # Unreachable live DB conninfo for disaster-mode tests.


class _InjectedCrash(RuntimeError):
    """Simulated crash during restore step hook."""


def _dump_pg(pg_role_conn, dump_path) -> None:
    """Create a logical Enterprise PostgreSQL dump as sw_backup."""
    backup_conn = pg_role_conn("sw_backup", autocommit=True)
    try:
        restore.dump_to_file(dump_path, conn=backup_conn)
    finally:
        _release(backup_conn)


def _admit_job(client: TestClient, token: str, tag: str) -> dict:
    """Upload, finalize, create admission context, and admit a production job."""
    data = f"; {tag} artifact\n".encode("utf-8")
    decl = {"filename": f"{tag}.gcode", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    hdrs = {"Authorization": f"Bearer {token}"}
    up_r = client.post("/api/production/v1/uploads", headers=hdrs, json=decl)
    assert up_r.status_code == 201, up_r.text
    upload_id = up_r.json()["upload_id"]
    chunk_r = client.put(
        f"/api/production/v1/uploads/{upload_id}/chunks",
        headers={**hdrs, "Upload-Offset": "0"},
        content=data,
    )
    assert chunk_r.status_code == 200, chunk_r.text
    fin_r = client.post(f"/api/production/v1/uploads/{upload_id}/finalize", headers=hdrs)
    assert fin_r.status_code == 200, fin_r.text
    order = {"schema_version": 2, "artifact_id": fin_r.json()["artifact_id"], "plates": [{"plate_index": 1, "copies": 1}]}
    ctx_r = client.post("/api/production/v1/admission-contexts", headers=hdrs, json=order)
    assert ctx_r.status_code in (200, 201), ctx_r.text
    payload = {**order, **{k: ctx_r.json()[k] for k in ("admission_context_id", "admission_epoch", "idempotency_key")}}
    admit_r = client.post("/api/production/v1/jobs", headers=hdrs, json=payload)
    assert admit_r.status_code == 201, admit_r.text
    return payload


def test_pm703_never_wider_production_grants_disaster_sa_disable_and_marker_refusal(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    """AT-028/AT-080: narrowed production.* grants stay narrowed, --disaster disables SAs, and marker blocks widening."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    manual_cfg = _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        _, _ = _login(cur, "pm703-admin", "administrator")
        uid_demoted, _ = _login(cur, "pm703-demoted", "administrator")
        cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES ('custom_pm', 'Custom PM', false, false)")
        cur.execute(
            "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES "
            "('custom_pm', 'function', 'production.jobs__submit', 2), "
            "('custom_pm', 'function', 'production.execution__start', 2)"
        )
        _login(cur, "pm703-custom", "custom_pm")
        cur.execute(
            "INSERT INTO identity.service_account (id, name, role_id, token_hash, active, expires_at, created_by) "
            "VALUES ('sa_pm70300000001', 'sa-pm703', 'operator', %s, true, now() + interval '30 days', 'usr_admin')",
            (hashlib.sha256(b"pm703-sa-secret").digest(),),
        )
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    dump_path = tmp_path / "pm703-grants.dump"
    _dump_pg(pg_role_conn, dump_path)

    # Narrow custom_pm production.* grants and demote built-in administrator -> viewer live.
    with owner.transaction(), owner.cursor() as cur:
        cur.execute(
            "UPDATE policy.role_grant SET level = 1 WHERE role_id = 'custom_pm' AND name = 'production.jobs__submit'"
        )
        cur.execute(
            "UPDATE policy.role_grant SET level = 0 WHERE role_id = 'custom_pm' AND name = 'production.execution__start'"
        )
        cur.execute("UPDATE identity.app_user SET role_id = 'viewer' WHERE id = %s", (uid_demoted,))
    _release(owner)

    target_ci = _ci(pg_cluster, pg_db, "sw_owner")
    same_res = restore.run(
        dump_path,
        target_conninfo=target_ci,
        live_conninfo=target_ci,
        marker_path=tmp_path / "m-same.xml",
        work_dir=tmp_path / "w-same",
    )
    assert same_res.ok is True and same_res.mode == "same_host"

    check = pg_role_conn("sw_owner", autocommit=True)
    with check.cursor() as cur:
        cur.execute(
            "SELECT name, level FROM policy.role_grant WHERE role_id = 'custom_pm' AND name LIKE 'production.%' ORDER BY name"
        )
        assert cur.fetchall() == [("production.execution__start", 0), ("production.jobs__submit", 1)]
        cur.execute("SELECT role_id FROM identity.app_user WHERE id = %s", (uid_demoted,))
        assert cur.fetchone()[0] == "viewer"
        cur.execute(
            "SELECT level FROM policy.role_grant WHERE role_id = 'viewer' AND name = 'production.jobs__submit'"
        )
        assert int(cur.fetchone()[0]) == 0
    _release(check)

    # --disaster disables service accounts.
    dis_res = restore.run(
        dump_path,
        disaster=True,
        target_conninfo=target_ci,
        live_conninfo=_DEAD_LIVE_CI,
        marker_path=tmp_path / "m-dis.xml",
        work_dir=tmp_path / "w-dis",
    )
    assert dis_res.ok is True and dis_res.mode == "disaster"
    check = pg_role_conn("sw_owner", autocommit=True)
    with check.cursor() as cur:
        cur.execute("SELECT active FROM identity.service_account WHERE id = 'sa_pm70300000001'")
        assert bool(cur.fetchone()[0]) is False
        cur.execute(
            "SELECT count(*) FROM identity.service_account_disable WHERE service_account_id = 'sa_pm70300000001'"
        )
        assert int(cur.fetchone()[0]) == 1
    _release(check)

    # Restoring a manual_core config.json onto an observe_only or PM-off host is refused by PRINT_MANAGEMENT_MARKER.
    manual_archive = backup.create()
    marker_path = tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER

    for host_mode in ("observe_only", "pm_off"):
        if host_mode == "observe_only":
            obs_cfg = {**manual_cfg, "print_management": {"profile": "observe_only", "draining": False}}
            marker_path.write_bytes(service.policy_record(obs_cfg))
        elif marker_path.exists():
            marker_path.unlink()

        assert backup.restore(manual_archive, yes=True, run=lambda cmd: 0) == 0
        assert config.load()["print_management"]["profile"] == "manual_core"
        with pytest.raises(modules.ModuleError, match="unavailable"):
            service.require_capability("manual_execution")
        with pytest.raises(modules.ModuleError, match="unavailable"):
            service.require_capability("core")
        with pytest.raises(modules.ModuleError, match="unavailable"):
            service.status()
        if host_mode == "observe_only":
            marker_path.write_bytes(service.policy_record(obs_cfg))
            with pytest.raises(modules.ModuleError, match="local print management policy differs"):
                config.save({**manual_cfg, "print_management": {"profile": "manual_core", "draining": True}})
        else:
            # With no local marker (pm_off), saving cannot enroll the host; capability remains unavailable.
            config.save(manual_cfg)
            assert not marker_path.exists()
            with pytest.raises(modules.ModuleError, match="unavailable"):
                service.require_capability("manual_execution")


def test_pm703_interrupted_restore_resume_and_abandon_leave_store_closed_and_disarmed(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    """AT-028: interrupted restore (--resume / --abandon) leaves store closed while interrupted and disarmed on resume."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        _login(cur, "pm703-int", "administrator")
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)
    dump_path = tmp_path / "pm703-int.dump"
    _dump_pg(pg_role_conn, dump_path)
    _release(owner)

    target_ci = _ci(pg_cluster, pg_db, "sw_owner")
    marker_resume = tmp_path / "restore-resume.xml"

    def _boom(step_num: int, _rid: str) -> None:
        if step_num == 2:
            raise _InjectedCrash("crash after step 2")

    monkeypatch.setattr(restore.models, "_after_step_hook", _boom)
    with pytest.raises(_InjectedCrash):
        restore.run(
            dump_path,
            target_conninfo=target_ci,
            live_conninfo=target_ci,
            marker_path=marker_resume,
            work_dir=tmp_path / "w-resume",
        )
    monkeypatch.setattr(restore.models, "_after_step_hook", None)
    assert restore._has_restore_pending_row(target_ci)
    with pytest.raises(RestorePendingError):
        store.get("service").read.public_policy()

    resumed = restore.run(None, resume=True, target_conninfo=target_ci, live_conninfo=target_ci, marker_path=marker_resume)
    assert resumed.ok is True
    assert not restore._has_restore_pending_row(target_ci)
    check = pg_role_conn("sw_owner", autocommit=True)
    adm_open, rec_hold = check.execute("SELECT admission_open, recovery_hold FROM production.control WHERE singleton").fetchone()
    assert adm_open is False and rec_hold is True
    _release(check)

    # Interrupted disaster restore + --abandon keeps restore_pending row closed.
    marker_abandon = tmp_path / "restore-abandon.xml"
    monkeypatch.setattr(restore.models, "_after_step_hook", _boom)
    with pytest.raises(_InjectedCrash):
        restore.run(
            dump_path,
            disaster=True,
            target_conninfo=target_ci,
            live_conninfo=_DEAD_LIVE_CI,
            marker_path=marker_abandon,
            work_dir=tmp_path / "w-abandon",
        )
    monkeypatch.setattr(restore.models, "_after_step_hook", None)
    abandoned = restore.run(
        None, abandon=True, target_conninfo=target_ci, live_conninfo=_DEAD_LIVE_CI, marker_path=marker_abandon
    )
    assert abandoned.ok is True and abandoned.mode == "abandoned"
    assert not marker_abandon.exists()
    assert restore._has_restore_pending_row(target_ci)
    with pytest.raises(RestorePendingError):
        store.get("service").read.public_policy()


def test_pm703_inventory_backends_quiesce_preserve_snapshots_and_at084_retry(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    """AT-028/AT-080/AT-084: the native inventory quiesces and restores without writer re-enable or duplicate debits; snapshots intact."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    cfg = _setup_backup_env(tmp_path, monkeypatch, pg_store, backend="native")
    selected = cfg["inventory_backend"]
    from spoolwarden import inventory_identity

    authority = inventory_identity.authority_id(cfg)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        uid, operator = _login(cur, "pm703-native", "administrator")
        assert usage_cutover.activate(
            cur,
            0,
            selected,
            authority,
            "a" * 64,
            "d" * 64,
            "pm703 custody",
        ) == 1
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)
    initial_gen = owner.execute("SELECT generation FROM production.inventory_authority WHERE singleton").fetchone()[0]

    _, _, attempt_id, printer_id, _, cmd_id, _ = _seed_send_admitted(owner, pg_store, uid, operator, write_blob=True)
    cost_before = owner.execute(
        "SELECT attempt_id, authority_id, source_spool_id, registration_marker, source_price "
        "FROM production.cost_basis_snapshot WHERE attempt_id = %s",
        (attempt_id,),
    ).fetchone()
    circuit_before = owner.execute(
        "SELECT p.circuit_id, p.revision, p.usable_budget_w, b.member_id, b.printer_id, b.active, b.max_input_w "
        "FROM production.circuit_profile p JOIN production.circuit_binding b USING (circuit_id, revision) "
        "WHERE b.printer_id = %s",
        (printer_id,),
    ).fetchone()
    resv_count_before = owner.execute("SELECT count(*) FROM production.material_reservation").fetchone()[0]
    assert cost_before is not None and circuit_before is not None

    # Backup B before K is admitted.
    backup_b = backup.create()

    # Admit K after Backup B.
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        k_payload = _admit_job(client, operator, "pm703-native")

    _release(owner)
    assert backup.restore(backup_b, yes=True, run=lambda cmd: 0) == 0
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(config.load()))

    owner = pg_role_conn("sw_owner", autocommit=True)
    gen_after, verified_after = owner.execute(
        "SELECT generation, verified FROM production.inventory_authority WHERE singleton"
    ).fetchone()
    assert gen_after > initial_gen and verified_after is False
    assert owner.execute(
        "SELECT attempt_id, authority_id, source_spool_id, registration_marker, source_price "
        "FROM production.cost_basis_snapshot WHERE attempt_id = %s",
        (attempt_id,),
    ).fetchone() == cost_before
    with pytest.raises(psycopg.errors.CheckViolation):
        owner.execute("UPDATE production.cost_basis_snapshot SET source_price = 999 WHERE attempt_id = %s", (attempt_id,))
    assert owner.execute(
        "SELECT p.circuit_id, p.revision, p.usable_budget_w, b.member_id, b.printer_id, b.active, b.max_input_w "
        "FROM production.circuit_profile p JOIN production.circuit_binding b USING (circuit_id, revision) "
        "WHERE b.printer_id = %s",
        (printer_id,),
    ).fetchone() == circuit_before
    assert owner.execute("SELECT count(*) FROM production.material_reservation").fetchone()[0] == resv_count_before

    # Rotate anchor; --clear-recovery-hold refuses while uncertain rows exist, then succeeds after reconciliation.
    assert cli.main(["print-management", "admission-anchor", "--recover"]) == 0
    assert cli.main(["print-management", "admission-anchor", "--clear-recovery-hold", "--evidence", "premature"]) != 0

    tok_after = f"fks_{uuid4().hex}"
    fresh_digest = hashlib.sha256(tok_after.encode()).digest()
    owner.execute(
        "INSERT INTO auth.session(token_hash,user_id,kind,client_type,auth_method,amr,aal,phishing_resistant,"
        "auth_time,expires_at,abs_expires_at,idle_s,sliding_s) "
        "VALUES (sha256(%s),%s,'browser','web','local',ARRAY['pwd'],1,false,now(),"
        "now()+interval '1 hour',now()+interval '8 hours',1800,0)",
        (fresh_digest, uid),
    )
    rev = owner.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt_id,)).fetchone()[0]
    with store.get("service").write.user(fresh_digest, expected_user_id=uid) as (tx, _):
        rec = production_dispatch.reconcile_attempt(
            tx,
            attempt_id,
            rev,
            "not_started",
            None,
            "verified no start on printer",
            command_id=cmd_id,
            command_outcome="rejected",
        )
    assert rec["outcome"] == "ok", rec

    assert cli.main(["print-management", "admission-anchor", "--clear-recovery-hold", "--evidence", "pm703-ok"]) == 0
    assert cli.main(["print-management", "admission-anchor", "--open-intake"]) == 0

    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **k: {}), camera_hub=object())) as client:
        retry = client.post("/api/production/v1/jobs", headers={"Authorization": f"Bearer {tok_after}"}, json=k_payload)
        assert retry.status_code == 409 and retry.json()["error"] == "submission_reconciliation_required"


def test_pm703_future_printer_family_roundtrip_and_older_kit_refusal(pg_store, tmp_path, monkeypatch):
    """AT-028: extension-family printers.xml survives backup/restore, printers.json excludes it, and older kit refuses."""
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    state_dir = config.paths().state
    printer = registry.Printer(serial="future", family="future", host="example", port=1234)
    (state_dir / "printers.xml").write_bytes(registry._to_xml({"future": printer}))
    assert json.loads(registry._to_json({"future": printer})) == {}

    archive = backup.create()
    plain_archive = tmp_path / (archive.name + ".plain")
    backup_crypt.decrypt_file(archive, plain_archive, backup.read_password())
    manifest = backup.verifier.verify(plain_archive)
    names = {i.path for i in manifest.files if i.root == "var/lib/filament-kit"}
    assert "printers.xml" in names and "printers.json" not in names

    (state_dir / "printers.xml").unlink()
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) == 0

    restored = registry._from_xml((state_dir / "printers.xml").read_bytes(), "pm703")
    assert restored["future"].family == "future"
    assert restored["future"].port == 1234
    assert json.loads(registry._to_json(restored)) == {}
    assert family.Printers(bambu=object()).provider_for("future") is None

    monkeypatch.setattr(backup.verifier, "__version__", "0.0.1")
    reason = backup.verifier.refusal(manifest)
    assert reason is not None and "newer than" in reason
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) != 0
