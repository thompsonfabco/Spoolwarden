"""Tests for Stage 3 gateway protocol adapters (AT-015, AT-047, AT-048, AT-049, AT-052, AT-053)."""
from __future__ import annotations

from uuid import uuid4

import json
import pytest

from spoolwarden.plugins.print_management.gateway.parser import parse_json_rpc, parse_profile_request
from spoolwarden.plugins.print_management.gateway.protocols import get_adapter
from spoolwarden.plugins.print_management.gateway.protocols.base import (
    ProtocolError,
    is_valid_virtual_alias,
)
from spoolwarden.plugins.print_management.gateway.protocols.moonraker import ALLOWED_OBJECTS

VALID_ALIAS = f"sw-{'a' * 32}.gcode"  # Valid owned virtual file alias for Moonraker tests.


def test_at015_print_host_version_header_gate():
    """AT-015: Unsupported client version header is rejected with 422 unsupported_client_version."""
    adapter = get_adapter("orca-host")
    ok_req = parse_profile_request(adapter.spec, "GET", "/api/version", headers={"x-slicer-version": "2.5.2"})
    code, body = adapter.handle_request({}, ok_req)
    assert code == 200
    assert body["profile_id"] == "orca-host"

    bad_req = parse_profile_request(adapter.spec, "GET", "/api/version", headers={"x-slicer-version": "0.0.1-untrusted"})
    with pytest.raises(ProtocolError) as exc:
        adapter.handle_request({}, bad_req)
    assert exc.value.status_code == 422
    assert exc.value.error_code == "unsupported_client_version"


def test_at047_print_host_quarantine_vs_admitted_retry_and_approval_hold():
    """AT-047: Stock upload without context is quarantine-only; epoch-bound retry yields single receipt; start held."""
    stock_adapter = get_adapter("orca-host", preserves_admission_context=False)
    req = parse_profile_request(
        stock_adapter.spec,
        "POST",
        "/api/files/local",
        body_bytes=b"; gcode\nG28\n",
        headers={"x-file-name": "../../secret/part.gcode"},
    )
    code, body = stock_adapter.handle_request(
        {"store_upload": lambda **_kw: {"artifact_id": str(uuid4())}},
        req,
    )
    assert code == 201
    assert body["quarantine_only"] is True
    assert is_valid_virtual_alias(body["alias"])

    # Qualified adapter with epoch provenance admits idempotently
    qual_adapter = get_adapter("orca-host", preserves_admission_context=True)
    receipt_id = str(uuid4())
    job_id = str(uuid4())
    prov_headers = {
        "x-file-name": "benchy.gcode",
        "x-spoolwarden-epoch": str(uuid4()),
        "x-spoolwarden-context": str(uuid4()),
        "x-spoolwarden-key": str(uuid4()),
    }
    req2 = parse_profile_request(qual_adapter.spec, "POST", "/api/files/local", body_bytes=b"G28\n", headers=prov_headers)
    code2, body2 = qual_adapter.handle_request(
        {
            "store_upload": lambda **_kw: {"artifact_id": str(uuid4())},
            "submit_admitted": lambda **_kw: {
                "outcome": "existing",
                "job_id": job_id,
                "receipt_id": receipt_id,
                "state": "awaiting_approval",
            },
        },
        req2,
    )
    assert code2 == 201
    assert body2["outcome"] == "admitted"
    assert body2["approval_required"] is True
    assert body2["receipt_id"] == receipt_id

    # Approval-required start never reports started
    start_req = parse_profile_request(
        qual_adapter.spec,
        "POST",
        "/api/job",
        body_bytes=b'{"command":"start"}',
    )
    with pytest.raises(ProtocolError) as exc:
        qual_adapter.handle_request({"dispatch_command": lambda **_kw: {"outcome": "approval_required"}}, start_req)
    assert exc.value.status_code == 409
    assert exc.value.error_code == "approval_required"


def test_at048_moonraker_gcode_script_denied_by_default_and_typed_alias_only():
    """AT-048: Moonraker /printer/gcode/script denied by default; only single typed SDCARD_PRINT_FILE alias allowed when qualified."""
    adapter = get_adapter("orca-moonraker")
    upstream_calls = []
    req = parse_profile_request(
        adapter.spec,
        "POST",
        "/printer/gcode/script",
        body_bytes=f'{{"script":"SDCARD_PRINT_FILE FILENAME=\\"{VALID_ALIAS}\\""}}'.encode(),
    )
    with pytest.raises(ProtocolError) as exc:
        adapter.handle_request({"dispatch_command": lambda **_kw: upstream_calls.append(1)}, req)
    assert exc.value.status_code == 403
    assert exc.value.error_code == "raw_gcode_denied"
    assert upstream_calls == []

    # Even with allow_typed_gcode_start=True, multi-line / macro / forged alias are rejected
    ep_profile = {"allow_typed_gcode_start": True}
    for bad_script in (
        "M104 S220",
        f"SDCARD_PRINT_FILE FILENAME=\"{VALID_ALIAS}\"\nM117 pwn",
        "SDCARD_PRINT_FILE FILENAME=\"/etc/passwd\"",
    ):
        bad_req = parse_profile_request(
            adapter.spec,
            "POST",
            "/printer/gcode/script",
            body_bytes=json.dumps({"script": bad_script}).encode(),
        )
        with pytest.raises(ProtocolError):
            adapter.handle_request(
                {
                    "endpoint_profile": ep_profile,
                    "virtual_files": [{"alias": VALID_ALIAS}],
                    "dispatch_command": lambda **_kw: upstream_calls.append(1) or {"outcome": "queued"},
                },
                bad_req,
            )
    assert upstream_calls == []

    # Valid single-line typed SDCARD_PRINT_FILE for owned alias translates to typed start
    good_code, good_body = adapter.handle_request(
        {
            "endpoint_profile": ep_profile,
            "virtual_files": [{"alias": VALID_ALIAS}],
            "dispatch_command": lambda **kw: upstream_calls.append(kw["action"]) or {"outcome": "queued"},
        },
        req,
    )
    assert good_code == 200
    assert good_body["result"] == "ok"
    assert upstream_calls == ["start"]


def test_at049_moonraker_objects_bounded_and_database_denied():
    """AT-049: Moonraker objects bounded to ALLOWED_OBJECTS; /server/database/item denied by default."""
    adapter = get_adapter("orca-moonraker")
    list_req = parse_profile_request(adapter.spec, "GET", "/printer/objects/list")
    code, body = adapter.handle_request({}, list_req)
    assert code == 200
    assert set(body["result"]["objects"]) == ALLOWED_OBJECTS

    bad_rpc = parse_json_rpc(
        adapter.spec,
        b'{"jsonrpc":"2.0","id":1,"method":"printer.objects.query","params":{"objects":{"configfile":null}}}',
    )
    with pytest.raises(ProtocolError) as exc:
        adapter.handle_rpc(
            {"snapshot": {"connection_state": "connected", "printer_state": "printing", "progress_percent": 42}},
            bad_rpc,
        )
    assert exc.value.status_code == 403

    db_req = parse_profile_request(adapter.spec, "GET", "/server/database/item")
    with pytest.raises(ProtocolError) as db_exc:
        adapter.handle_request({}, db_req)
    assert db_exc.value.status_code == 403


def test_at052_cura_adapter_independent_status_flag():
    """AT-052: CuraAdapter gates /sockjs/* independently via allow_status."""
    adapter = get_adapter("cura-octo")
    req = parse_profile_request(adapter.spec, "GET", "/sockjs/001/abc/xhr")
    with pytest.raises(ProtocolError) as exc:
        adapter.handle_request({"endpoint_profile": {"allow_status": False}}, req)
    assert exc.value.status_code == 403

    code, body = adapter.handle_request(
        {
            "endpoint_profile": {"allow_status": True},
            "snapshot": {"connection_state": "connected", "printer_state": "printing", "progress_percent": 55},
        },
        req,
    )
    assert code == 200
    assert body["current"]["progress"]["completion"] == 55


def test_at053_prusalink_dialect_separation_and_bgcode_validation():
    """AT-053: PrusaLink enforces v1 vs legacy dialect separation, Digest refusal, and BGCODE magic."""
    v1 = get_adapter("prusa-link", dialect="v1")
    legacy_req = parse_profile_request(v1.spec, "GET", "/api/job")
    with pytest.raises(ProtocolError) as exc:
        v1.handle_request({}, legacy_req)
    assert exc.value.status_code == 422
    assert exc.value.error_code == "dialect_mismatch"

    digest_req = parse_profile_request(
        v1.spec,
        "GET",
        "/api/v1/status",
        headers={"authorization": 'Digest username="maker"'},
    )
    with pytest.raises(ProtocolError) as auth_exc:
        v1.handle_request({}, digest_req)
    assert auth_exc.value.status_code == 401

    bad_bgcode = parse_profile_request(v1.spec, "PUT", "/api/v1/files/usb/part.bgcode", body_bytes=b"NOT_BGCODE")
    with pytest.raises(ProtocolError) as bg_exc:
        v1.handle_request({}, bad_bgcode)
    assert bg_exc.value.status_code == 415

    good_bgcode = parse_profile_request(v1.spec, "PUT", "/api/v1/files/usb/part.bgcode", body_bytes=b"GCDE\x01\x00")
    code, body = v1.handle_request({"store_upload": lambda **_kw: {"artifact_id": str(uuid4())}}, good_bgcode)
    assert code == 201
    assert body["quarantine_only"] is True


def test_s3_protocol_adapter_fixes():
    """S3-#6: Moonraker RPC print.start ownership, PrintHost gated_flag, and Cura preserves_admission_context."""
    # Moonraker JSON-RPC printer.print.start must enforce owned alias
    mr = get_adapter("orca-moonraker")
    rpc_start = parse_json_rpc(
        mr.spec,
        json.dumps({"jsonrpc": "2.0", "id": 7, "method": "printer.print.start", "params": {"filename": VALID_ALIAS}}).encode(),
    )
    with pytest.raises(ProtocolError) as exc:
        mr.handle_rpc({"virtual_files": []}, rpc_start)
    assert exc.value.status_code == 404
    assert exc.value.error_code == "virtual_file_not_found"

    calls = []
    rpc_res = mr.handle_rpc(
        {
            "virtual_files": [{"alias": VALID_ALIAS}],
            "dispatch_command": lambda **kw: calls.append((kw["action"], kw["payload"])) or {"outcome": "queued"},
        },
        rpc_start,
    )
    assert rpc_res["result"] == "ok"
    assert calls == [("start", {"alias": VALID_ALIAS})]

    # PrintHostAdapter must enforce gated_flag='allow_status' via ProtocolAdapter.handle_request
    ph = get_adapter("orca-host")
    settings_req = parse_profile_request(ph.spec, "GET", "/api/settings")
    with pytest.raises(ProtocolError) as gated_exc:
        ph.handle_request({"endpoint_profile": {"allow_status": False}}, settings_req)
    assert gated_exc.value.status_code == 403
    assert gated_exc.value.error_code == "route_disabled"

    ok_code, _ = ph.handle_request({"endpoint_profile": {"allow_status": True}}, settings_req)
    assert ok_code == 200

    # CuraAdapter must preserve preserves_admission_context
    cura_admitted = get_adapter("cura-octo", preserves_admission_context=True)
    assert cura_admitted.spec.preserves_admission_context is True
