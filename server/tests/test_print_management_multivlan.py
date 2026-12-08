"""Isolated Linux 3-VLAN multi-mode tests for Print Management boundary and dispatch guarantees."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.bridge import registry
from spoolwarden.bridge.family import Printers
from spoolwarden.enterprise import policy
from spoolwarden.plugins.print_management import admission_anchor
from pm_multivlan_driver import (
    CANONICAL_BACKEND,
    CANONICAL_SETTINGS,
    KLIPPER_VERSION,
    MOONRAKER_VERSION,
)
from test_print_management_control_gate import _activate_pm
from test_print_management_dispatch import _seed_dispatch_station
from test_print_management_ownership import _login


_SKIP_REASON = "requires Linux and FK_PM_MULTIVLAN=1"  # Gate Linux-only namespace tests.
_DRIVER = Path(__file__).resolve().with_name("pm_multivlan_driver.py")  # 3-VLAN namespace driver path.
_WORKER = Path(__file__).resolve().with_name("pm_multivlan_worker.py")  # Hub/Client worker path.
_GCODE_PAYLOAD = b"; mvlan isolated dispatch gcode\nG28\nM84\n"  # Deterministic G-code payload for AT-034.


def _private_file(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(data)


def _tls(root: Path) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "MVLAN temporary root")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
        .sign(ca_key, hashes.SHA256())
    )
    (root / "ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hub.pm109.test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("hub.pm109.test"),
                x509.IPAddress(ipaddress.ip_address("192.0.2.2")),
                x509.IPAddress(ipaddress.ip_address("fd00:109:1::2")),
            ]),
            False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _private_file(
        root / "key.pem",
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
    )
    (root / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def _failure(result: subprocess.CompletedProcess[str]) -> str:
    details = []
    for line in (result.stderr + "\n" + result.stdout).splitlines():
        line = line.strip()
        if line.startswith("MVLAN_PROCESS_ERROR "):
            details.append(line)
        elif match := re.fullmatch(r'File "[^"]*[/\\]([\w.-]+\.py)", line (\d+), in ([\w.<>]+)', line):
            details.append(f"{match[1]}:{match[2]} {match[3]}")
        elif match := re.match(r"^([\w.]+(?:Error|Exception|Timeout)):", line):
            details.append(match[1])
        elif re.fullmatch(r"Fixture command failed at [\w]+:\d+ \(exit -?\d+\)", line):
            details.append(line)
        elif line.startswith(("RTNETLINK answers:", "Error:", "Cannot ", "Command ")) or "Operation not permitted" in line:
            details.append(line[:120])
    if not details and result.stderr.strip():
        details.append(result.stderr.strip().splitlines()[-1][:160])
    return "multivlan harness exited " + str(result.returncode) + "; " + " | ".join(dict.fromkeys(details))


def _run_driver(tmp_path: Path, mode: str, context_data: dict) -> dict:
    root = tmp_path / f"mvlan-{mode}"
    root.mkdir(mode=0o700, exist_ok=True)
    context = root / "client.json"
    _private_file(context, json.dumps(context_data).encode("utf-8"))
    (root / "parent-namespace").write_text(str(os.stat("/proc/self/ns/net").st_ino))
    _tls(root)
    args = [
        sys.executable,
        str(_DRIVER),
        "--mode",
        mode,
        "--hub-argv",
        json.dumps([sys.executable, str(_WORKER), "hub", mode, str(context)]),
        "--client-argv",
        json.dumps([sys.executable, str(_WORKER), "client", mode, str(context)]),
    ]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(_WORKER.parents[1]), str(_WORKER.parent), env.get("PYTHONPATH", "")])
    result = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=170)
    if result.returncode:
        pytest.fail(_failure(result), pytrace=False)
    return json.loads(result.stdout.strip().splitlines()[-1])


def _canonical_config_digest() -> str:
    canonical = json.dumps(
        {
            "settings": CANONICAL_SETTINGS,
            "backend": CANONICAL_BACKEND,
            "klipper_version": KLIPPER_VERSION,
            "moonraker_version": MOONRAKER_VERSION,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")
    return hashlib.sha256(canonical).hexdigest()


@pytest.mark.skipif(sys.platform != "linux" or os.environ.get("FK_PM_MULTIVLAN") != "1", reason=_SKIP_REASON)
def test_multivlan_at033_reverify_schema_head_30(pg_role_conn, pg_store, tmp_path, monkeypatch):
    """Re-verify read-only Hub /status & /events SSE over dual-stack TLS at schema head 30."""
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, token = _login(cur, "mvlan-at033-owner", "administrator")
        _, foreign = _login(cur, "mvlan-at033-other", "administrator")
    monkeypatch.setenv("FK_STATE", str(tmp_path / "at033-state"))
    config.save({"modules": {"server": True, "enterprise": True, "klipper": True, "print_management": True}})
    device = "pm109-fixture"
    registry.upsert(registry.Printer(serial=device, name="Fixture", family="klipper", host="198.51.100.2", configured=True))
    owner.execute(
        "INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision,config_digest) "
        "VALUES(%s,%s,1,1,%s)",
        (device, uid, "3" * 64),
    )
    route = "/api/production/v1/gateway/endpoints"
    headers = {"Authorization": "Bearer " + token}
    with TestClient(create_app(sm=object(), printers=Printers(), mapper=object())) as app:
        review = app.post(route, headers=headers, json={"review": True, "printer_id": device})
        assert review.status_code == 200
        endpoint = app.post(
            route,
            headers=headers,
            json={"slug": "mvlan-at033", "display_name": "MVLAN AT033", "printer_id": device,
                  "binding_digest": review.json()["binding_digest"]},
        )
        assert endpoint.status_code == 201
    evidence = _run_driver(tmp_path, "at033", {"endpoint": endpoint.json()["id"], "token": token, "foreign": foreign})
    assert evidence["client"]["hub_tls_verified"]
    assert {c["family"] for c in evidence["client"]["gateway"]} == {"ipv4", "ipv6"}
    assert all((c["status"], c["stream"], c["anonymous"], c["foreign"]) == (200, 200, 401, 404)
               for c in evidence["client"]["gateway"])


def _activate_pm_with_db(tmp_path: Path, monkeypatch, *, profile: str = "full_production") -> dict:
    src_db_xml = config.paths().etc / "enterprise" / "database.xml"
    cfg = _activate_pm(tmp_path, monkeypatch, profile=profile)
    dst_db_xml = config.paths().etc / "enterprise" / "database.xml"
    if src_db_xml.exists() and not dst_db_xml.exists():
        dst_db_xml.parent.mkdir(parents=True, exist_ok=True)
        dst_db_xml.write_bytes(src_db_xml.read_bytes())
    return cfg


@pytest.mark.skipif(sys.platform != "linux" or os.environ.get("FK_PM_MULTIVLAN") != "1", reason=_SKIP_REASON)
def test_multivlan_at034_isolated_manual_dispatch(pg_role_conn, pg_store, tmp_path, monkeypatch):
    """Exercise isolated manual dispatch (upload, stage SHA-256 readback, start, cancel) across v102->v101->v103."""
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm_with_db(tmp_path, monkeypatch, profile="full_production")
    cfg_digest = _canonical_config_digest()
    monkeypatch.setattr("test_print_management_dispatch._CONFIG_DIGEST", cfg_digest)
    from spoolwarden.plugins.print_management.fleet import PhysicalSnapshot as _PhysicalSnapshot

    monkeypatch.setattr(
        "test_print_management_dispatch.PhysicalSnapshot",
        lambda tool, slot, mapping, _cfg, phys: _PhysicalSnapshot(tool, slot, mapping, cfg_digest, phys),
    )
    _, operator, _, _, plate, attempt, printer, circuit, _, epoch = _seed_dispatch_station(
        db, pg_store, initial_phase="not_started", artifact_bytes=_GCODE_PAYLOAD
    )
    monkeypatch.setattr(admission_anchor, "_trusted_owner", lambda: os.geteuid())
    etc_dir = Path(os.environ["FK_ETC"])
    etc_dir.chmod(0o750)
    _private_file(etc_dir / config.PRINT_ADMISSION_ANCHOR, f"{epoch}\n".encode("ascii"))
    digest = hashlib.sha256(_GCODE_PAYLOAD).hexdigest()
    artifacts_dir = Path(os.environ["FK_STATE"]) / "production" / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.parent.chmod(0o700)
    artifacts_dir.chmod(0o700)
    (artifacts_dir / digest).write_bytes(_GCODE_PAYLOAD)

    rdy_id = uuid4()
    enr, owner_id, project_key, plate_rev, qual_id, idle_epoch = db.execute(
        "SELECT t.generation, pl.owner_id, pl.project_key, pl.revision, a.qualification_id, g.idle_epoch "
        "FROM production.endpoint_target_revision t "
        "JOIN production.plate pl ON pl.plate_id=%s "
        "JOIN production.attempt a ON a.attempt_id=%s "
        "JOIN production.printer_guard g ON g.printer_id=t.target_id "
        "WHERE t.kind='physical' AND t.target_id=%s",
        (plate, attempt, printer),
    ).fetchone()
    snap_json = json.dumps({
        "configuration": cfg_digest,
        "tool": "nozzle-1",
        "slot": "feed-0",
        "mapping": "mapping-1",
        "physical_revision": "physical-1",
    })
    db.execute(
        "UPDATE production.printer_guard SET ready_report=now(), ready_enrollment=%s, ready_snapshot=%s::jsonb "
        "WHERE printer_id=%s",
        (enr, snap_json, printer),
    )
    db.execute(
        "INSERT INTO production.readiness("
        "readiness_id, printer_id, plate_id, owner_id, project_key, checker_id, "
        "idle_generation, configuration_revision, circuit_id, circuit_revision, tool_slot, "
        "checked_at, expires_at, snapshot, plate_revision, qualification_id, checklist) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s, 1, 'nozzle-1', "
        "now(), now() + interval '10 minutes', %s::jsonb, %s, %s, "
        "'{\"bed_cleared\":true,\"plate_checked\":true,\"tool_checked\":true,"
        "\"filament_checked\":true,\"area_safe\":true}'::jsonb)",
        (rdy_id, printer, plate, owner_id, project_key, owner_id, idle_epoch, circuit, snap_json, plate_rev, qual_id),
    )
    # Remap fixture printer id in DB to pm109-fixture if needed by KlipperDispatchPort.
    registry.upsert(registry.Printer(serial=printer, name="Fixture", family="klipper", host="198.51.100.2", configured=True))
    job_id, event_epoch = db.execute(
        "SELECT pl.job_id, c.event_epoch FROM production.attempt a "
        "JOIN production.plate pl ON pl.plate_id=a.plate_id CROSS JOIN production.control c "
        "WHERE a.attempt_id=%s AND c.singleton",
        (attempt,),
    ).fetchone()
    evidence = _run_driver(
        tmp_path,
        "at034",
        {
            "token": operator,
            "owner_dsn": db.info.dsn,
            "printer_id": printer,
            "job_id": str(job_id),
            "plate_id": str(plate),
            "attempt_id": str(attempt),
            "circuit_id": str(circuit),
            "readiness_id": str(rdy_id),
            "digest": digest,
            "cfg_digest": cfg_digest,
            "enrollment": int(enr),
            "event_epoch": str(event_epoch),
            "gcode": _GCODE_PAYLOAD.decode("utf-8"),
        },
    )
    assert evidence["client"]["hub_tls_verified"]
    assert evidence["client"]["stage_state"] in ("confirmed", "acknowledged")
    assert evidence["client"]["start_state"] in ("acknowledged", "confirmed")
    assert evidence["client"]["cancel_state"] in ("acknowledged", "confirmed")
    assert evidence["counters"]["adapter4"] >= 1


@pytest.mark.skipif(sys.platform != "linux" or os.environ.get("FK_PM_MULTIVLAN") != "1", reason=_SKIP_REASON)
def test_multivlan_at055_isolated_native_gateway_and_camera_relay(pg_role_conn, pg_store, tmp_path, monkeypatch):
    """Exercise native gateway submit quarantine, unapproved start refusal, camera relay, <=5s revoke, and 409 reset."""
    from spoolwarden.enterprise.store.repos import production_gateway_qualification
    from test_print_management_gateway_qualification import ALL_PASS_FEATURES

    _activate_pm_with_db(tmp_path, monkeypatch, profile="full_production")
    monkeypatch.setattr(admission_anchor, "_trusted_owner", lambda: os.geteuid())
    Path(os.environ["FK_ETC"]).chmod(0o750)
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)
        qual_res = production_gateway_qualification.record_qualification(
            tx,
            profile_id="orca-host",
            profile_revision=1,
            slicer_build="OrcaSlicer-2.5.2",
            slicer_sha256="a" * 64,
            source_commit="0123456789abcdef0123456789abcdef01234567",
            printer_family="klipper",
            firmware_version="1.0.0",
            gateway_version="1.0.0",
            auth_mode="service_account_mtls",
            tls_mode="strict_ca",
            acl_revision="vlan-acl-v3",
            preserves_admission_context=True,
            status="pass",
            evidence_level="R",
            feature_results=dict(ALL_PASS_FEATURES),
            evidence_refs=[{"kind": "vlan_pcap", "ref": "lab-run-01"}],
        )
        assert qual_res.get("outcome") == "ok"
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, token = _login(cur, "mvlan-at055-owner", "administrator")
        admission_anchor.open_intake(cur)
    device = "pm109-fixture"
    registry.upsert(registry.Printer(serial=device, name="Fixture", family="klipper", host="198.51.100.2", configured=True))
    owner.execute(
        "INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision,config_digest) "
        "VALUES(%s,%s,1,1,%s)",
        (device, uid, "3" * 64),
    )
    route = "/api/production/v1/gateway/endpoints"
    headers = {"Authorization": "Bearer " + token}
    with TestClient(create_app(sm=object(), printers=Printers(), mapper=object())) as app:
        review = app.post(route, headers=headers, json={"review": True, "printer_id": device})
        assert review.status_code == 200
        endpoint = app.post(
            route,
            headers=headers,
            json={"slug": "mvlan-at055", "display_name": "MVLAN AT055", "printer_id": device,
                  "binding_digest": review.json()["binding_digest"]},
        )
        assert endpoint.status_code == 201
    ep_id = endpoint.json()["id"]
    owner.execute("UPDATE production.endpoint_binding SET enabled=true WHERE endpoint_id=%s", (ep_id,))
    owner.execute("UPDATE production.gateway_endpoint SET enabled=true, native_enabled=true WHERE endpoint_id=%s", (ep_id,))
    owner.execute(
        "INSERT INTO production.gateway_endpoint_profile(endpoint_id, profile_id, profile_revision, allow_status) "
        "VALUES(%s::uuid, 'orca-host', 1, true)",
        (ep_id,),
    )
    # Seed a real unapproved job + attempt so POST /commands exercises strict approval refusal (403/409, never 404).
    digest = hashlib.sha256(_GCODE_PAYLOAD).hexdigest()
    cfg_digest = _canonical_config_digest()
    art_id = owner.execute(
        "INSERT INTO production.artifact(owner_id,project_key,byte_length,digest) VALUES(%s,'',%s,%s) RETURNING artifact_id",
        (uid, len(_GCODE_PAYLOAD), digest),
    ).fetchone()[0]
    ref_id = owner.execute(
        "INSERT INTO production.artifact_reference(artifact_id,owner_id,project_key,parser_revision,policy_revision,"
        "manifest_digest,quarantined) VALUES(%s,%s,'','p1','v1',%s,false) RETURNING reference_id",
        (art_id, uid, digest),
    ).fetchone()[0]
    approval_id = owner.execute(
        "INSERT INTO production.artifact_approval(reference_id,artifact_id,owner_id,project_key,reviewer_id,"
        "configuration_digest,configuration_revision,policy_revision,expires_at) "
        "VALUES(%s,%s,%s,'',%s,%s,1,'v1',now()+interval '1 hour') RETURNING approval_id",
        (ref_id, art_id, uid, uid, cfg_digest),
    ).fetchone()[0]
    qual_id = owner.execute(
        "INSERT INTO production.profile_qualification(printer_id,registration_generation,profile_revision,"
        "configuration_revision,configuration_digest,evidence_digest,reviewer_id) "
        "VALUES(%s,1,1,1,%s,%s,%s) RETURNING qualification_id",
        (device, cfg_digest, cfg_digest, uid),
    ).fetchone()[0]
    job_id = owner.execute(
        "INSERT INTO production.job(owner_id,project_key,artifact_id,destination) VALUES(%s,'',%s,'hub') RETURNING job_id",
        (uid, art_id),
    ).fetchone()[0]
    plate_id = owner.execute(
        "INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal,state) "
        "VALUES(%s,%s,%s,'',0,'assigned') RETURNING plate_id",
        (job_id, art_id, uid),
    ).fetchone()[0]
    unapproved_attempt = uuid4()
    owner.execute(
        "INSERT INTO production.cost_basis_snapshot("
        "attempt_id,plate_id,owner_id,project_key,authority_id,source_spool_id,registration_marker,"
        "missing_reason,usage_input_id,rate_evidence,retain_until) "
        "VALUES(%s,%s,%s,'','spool','7','birth','not_reported','ch0',"
        "'{\"tariff\":{\"missing_reason\":\"not_configured\"},\"labor\":{\"missing_reason\":\"not_configured\"},"
        "\"machine\":{\"missing_reason\":\"not_configured\"},\"overhead\":{\"missing_reason\":\"not_configured\"}}'::jsonb,"
        "now()+interval '14 months')",
        (unapproved_attempt, plate_id, uid),
    )
    owner.execute(
        "INSERT INTO production.attempt("
        "attempt_id,plate_id,artifact_id,approval_id,owner_id,project_key,printer_id,"
        "qualification_id,configuration_digest,configuration_revision,state,revision) "
        "VALUES(%s,%s,%s,%s,%s,'',%s,%s,%s,1,'not_started',1)",
        (unapproved_attempt, plate_id, art_id, approval_id, uid, device, qual_id, cfg_digest),
    )

    evidence = _run_driver(
        tmp_path,
        "at055",
        {
            "endpoint": ep_id,
            "token": token,
            "unapproved_attempt_id": str(unapproved_attempt),
            "unapproved_attempt_revision": 1,
        },
    )
    assert evidence["client"]["hub_tls_verified"]
    assert all(
        f["server_info"] == 200
        and f["objects_query"] == 200
        and f["files_roots"] == 200
        and f["files_upload"] in (201, 202)
        and f["device_html"] == 200
        and f["start_refused"] in (403, 409)
        for f in evidence["client"]["families"]
    )
    assert evidence["client"]["revision_reset_status"] == 409
    assert evidence["client"]["revision_reset_error"] == "snapshot_required"
    assert evidence["client"]["camera_revoked_close_s"] <= 5.0
    assert evidence["counters"]["cam4"] >= 1


@pytest.mark.skipif(sys.platform != "linux" or os.environ.get("FK_PM_MULTIVLAN") != "1", reason=_SKIP_REASON)
def test_multivlan_at042_isolated_external_path_exclusion(pg_role_conn, pg_store, tmp_path, monkeypatch):
    """Verify client->device ports 7125/8080/8883 are dropped by nft and dispatch.execute_command aborts on external activity."""
    from psycopg.types.json import Jsonb
    from spoolwarden.enterprise.store.repos import production_automation
    from spoolwarden.plugins.print_management.fleet import PhysicalSnapshot as _PhysicalSnapshot

    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm_with_db(tmp_path, monkeypatch, profile="full_production")
    cfg_digest = _canonical_config_digest()
    monkeypatch.setattr("test_print_management_dispatch._CONFIG_DIGEST", cfg_digest)
    monkeypatch.setattr(
        "test_print_management_dispatch.PhysicalSnapshot",
        lambda tool, slot, mapping, _cfg, phys: _PhysicalSnapshot(tool, slot, mapping, cfg_digest, phys),
    )
    uid, operator, _, _, plate_pre, attempt_pre, printer, circuit, _, epoch = _seed_dispatch_station(
        db, pg_store, initial_phase="staged", artifact_bytes=_GCODE_PAYLOAD
    )
    monkeypatch.setattr(admission_anchor, "_trusted_owner", lambda: os.geteuid())
    etc_dir = Path(os.environ["FK_ETC"])
    etc_dir.chmod(0o750)
    _private_file(etc_dir / config.PRINT_ADMISSION_ANCHOR, f"{epoch}\n".encode("ascii"))
    digest = hashlib.sha256(_GCODE_PAYLOAD).hexdigest()
    artifacts_dir = Path(os.environ["FK_STATE"]) / "production" / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.parent.chmod(0o700)
    artifacts_dir.chmod(0o700)
    (artifacts_dir / digest).write_bytes(_GCODE_PAYLOAD)

    registry.upsert(registry.Printer(serial=printer, name="Fixture", family="klipper", host="198.51.100.2", configured=True))
    enr, owner_id, project_key, plate_rev, qual_id, idle_epoch, job_id, art_id, approval_id = db.execute(
        "SELECT t.generation, pl.owner_id, pl.project_key, pl.revision, a.qualification_id, "
        "g.idle_epoch, pl.job_id, pl.artifact_id, a.approval_id "
        "FROM production.endpoint_target_revision t "
        "JOIN production.plate pl ON pl.plate_id=%s "
        "JOIN production.attempt a ON a.attempt_id=%s "
        "JOIN production.printer_guard g ON g.printer_id=t.target_id "
        "WHERE t.kind='physical' AND t.target_id=%s",
        (plate_pre, attempt_pre, printer),
    ).fetchone()
    snap_json = json.dumps({
        "configuration": cfg_digest,
        "tool": "nozzle-1",
        "slot": "feed-0",
        "mapping": "mapping-1",
        "physical_revision": "physical-1",
    })
    db.execute(
        "UPDATE production.printer_guard SET ready_report=now(), ready_enrollment=%s, ready_snapshot=%s::jsonb "
        "WHERE printer_id=%s",
        (enr, snap_json, printer),
    )
    rdy_pre = db.execute(
        "UPDATE production.readiness SET expires_at = now() + interval '10 minutes', "
        "snapshot = %s::jsonb, idle_generation = %s WHERE plate_id = %s RETURNING readiness_id",
        (snap_json, idle_epoch, plate_pre),
    ).fetchone()[0]

    # Seed second staged/ready attempt on a separate un-payloaded job for post-external-start guard abort.
    job_post = db.execute(
        "INSERT INTO production.job(owner_id,project_key,artifact_id,destination) "
        "VALUES(%s,%s,%s,'hub') RETURNING job_id",
        (owner_id, project_key, art_id),
    ).fetchone()[0]
    plate_post = db.execute(
        "INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal,state) "
        "VALUES(%s,%s,%s,%s,1,'assigned') RETURNING plate_id",
        (job_post, art_id, owner_id, project_key),
    ).fetchone()[0]
    attempt_post = uuid4()
    db.execute(
        "INSERT INTO production.cost_basis_snapshot("
        "attempt_id,plate_id,owner_id,project_key,authority_id,source_spool_id,registration_marker,"
        "missing_reason,usage_input_id,rate_evidence,retain_until) "
        "VALUES(%s,%s,%s,%s,'spool','7','birth','not_reported','ch0',"
        "'{\"tariff\":{\"missing_reason\":\"not_configured\"},\"labor\":{\"missing_reason\":\"not_configured\"},"
        "\"machine\":{\"missing_reason\":\"not_configured\"},\"overhead\":{\"missing_reason\":\"not_configured\"}}'::jsonb,"
        "now()+interval '14 months')",
        (attempt_post, plate_post, owner_id, project_key),
    )
    db.execute(
        "INSERT INTO production.attempt("
        "attempt_id,plate_id,artifact_id,approval_id,owner_id,project_key,printer_id,"
        "qualification_id,configuration_digest,configuration_revision,state,revision) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,1,'staged',1)",
        (attempt_post, plate_post, art_id, approval_id, owner_id, project_key, printer, qual_id, cfg_digest),
    )
    db.execute(
        "INSERT INTO production.operator_task("
        "owner_id, project_key, pool_id, printer_id, task_kind, state, "
        "printer_generation, idle_epoch, config_revision, evidence, completed_by, completed_at) "
        "SELECT %s, %s, pp.pool_id, %s, 'bed_clearance', 'completed', pg.generation, pg.idle_epoch, 1, "
        "'{\"clear\": true}'::jsonb, %s, now() "
        "FROM production.printer_guard pg "
        "JOIN production.printer_profile pp ON pp.printer_id = pg.printer_id "
        "WHERE pg.printer_id=%s",
        (owner_id, project_key, printer, owner_id, printer),
    )

    excl_id = uuid4()
    db.execute(
        "INSERT INTO production.external_exclusion_qualification("
        "exclusion_id, printer_id, qualification_id, mode, resident_queue_verified, "
        "startup_macro_verified, delayed_action_verified, alternate_paths_inventory, "
        "residual_limits, evidence_digest, reviewer_id) "
        "VALUES(%s, %s, %s, 'conditional_device_guard', true, true, true, '{}'::jsonb, 'local estop', %s, %s)",
        (excl_id, printer, qual_id, cfg_digest, uid),
    )
    now = datetime.now(timezone.utc)
    with pg_store["service"].write.user(hashlib.sha256(operator.encode("utf-8")).digest(), expected_user_id=uid) as (tx, _):
        armed = production_automation.arm(
            tx,
            scope_kind="printer",
            scope_id=printer,
            actions=["stage", "start"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=1,
            qualification_id=qual_id,
            exclusion_id=excl_id,
        )
    assert armed["outcome"] == "ok"

    att_pre_rev = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt_pre,)).fetchone()[0]
    att_post_rev = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (attempt_post,)).fetchone()[0]
    with pg_store["service"].write.task("production_automation") as tx:
        enq_pre = production_automation.enqueue_automated_command(
            tx,
            attempt_id=attempt_pre,
            action="start",
            attempt_revision=att_pre_rev,
            operation_key=uuid4(),
            epoch=epoch,
            readiness_id=rdy_pre,
            circuit_id=circuit,
            circuit_revision=1,
            config_revision=1,
            grant_id=armed["grant_id"],
            latch_generation=armed["latch_generation"],
        )
    assert enq_pre["outcome"] in ("queued", "ok")

    evidence = _run_driver(
        tmp_path,
        "at042",
        {
            "token": operator,
            "owner_dsn": db.info.dsn,
            "printer_id": printer,
            "attempt_pre": str(attempt_pre),
            "attempt_post": str(attempt_post),
            "attempt_post_rev": int(att_post_rev),
            "plate_post": str(plate_post),
            "qual_id": str(qual_id),
            "idle_epoch": int(idle_epoch),
            "snap_json": snap_json,
            "circuit_id": str(circuit),
            "epoch": str(epoch),
            "grant_id": str(armed["grant_id"]),
            "latch_generation": int(armed["latch_generation"]),
            "digest": digest,
            "gcode": _GCODE_PAYLOAD.decode("utf-8"),
            "cmd_pre": str(enq_pre["command_id"]),
        },
    )
    assert evidence["client"]["pre"]["hub_tls_verified"]
    assert evidence["client"]["pre"]["command_state"] in ("acknowledged", "confirmed")
    assert evidence["client"]["post"]["hub_tls_verified"]
    assert evidence["client"]["post"]["command_state"] == "rejected"
    for af in ("4", "6"):
        for port in (7125, 8080, 8883):
            assert evidence["counters"][f"deny{af}_{port}"] >= 1
    assert evidence["counters"]["adapter4"] >= 1
