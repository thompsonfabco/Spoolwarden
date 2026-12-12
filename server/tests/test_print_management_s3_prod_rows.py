"""Server wave 3, group prod: native uploads, camera relay pauses, HEAD reads, native PUT permission, receipt retention
and the gateway client enrol command (RTA-X0102, X0122, X0159, X0191, X0259, X0321, X0377)."""
from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.datastructures import QueryParams

from spoolwarden.plugins.print_management import permissions, service, usage_api, webhooks, webhooks_api
from spoolwarden.plugins.print_management.companion import identity
from spoolwarden.plugins.print_management.companion.auth import PrincipalProof
from spoolwarden.plugins.print_management.gateway import listener, media_relay
from spoolwarden.plugins.print_management.gateway.parser import parse_profile_request
from spoolwarden.plugins.print_management.gateway.protocols import get_adapter
from spoolwarden.plugins.print_management.gateway.protocols.base import ProtocolError

_ENDPOINT = str(uuid4())  # endpoint id the native requests name


def _native(profile, method, path, body, headers=None):
    """One native request through the full ingress checks, with no upload store from the Hub."""
    return listener.dispatch_native_request(
        profile_id=profile, method=method, path=path, body_bytes=body,
        headers={"host": "gw.example.test", **(headers or {})},
        principal=PrincipalProof(b"a" * 32, "service_account", "sa_1", "usr_1", "127.0.0.1", True),
        endpoint_id=_ENDPOINT, allowed_host="gw.example.test",
        binding_meta={"allowed_operations": ["submit"], "allowed_endpoints": [_ENDPOINT]},
    )


@pytest.mark.parametrize("profile,method,path,body,headers", [
    ("orca-host", "POST", "/api/files/local", b"G28\n", {"x-file-name": "part.gcode"}),
    ("orca-moonraker", "POST", "/server/files/upload", b"G28\n", {"x-file-name": "part.gcode"}),
    ("prusa-link", "PUT", "/api/v1/files/usb/part.bgcode", b"GCDE\x01\x00", {}),
])
def test_x0102_a_native_upload_without_an_upload_store_is_refused(profile, method, path, body, headers):
    status, payload = _native(profile, method, path, body, headers)
    assert status == 503
    assert payload["error"] == "upload_unavailable"
    assert "artifact_id" not in payload


def test_x0102_a_legacy_prusalink_upload_without_a_store_is_refused_and_a_stored_one_is_kept():
    adapter = get_adapter("prusa-link", dialect="legacy")
    req = parse_profile_request(adapter.spec, "POST", "/api/files/local", body_bytes=b"G28\n",
                                headers={"x-file-name": "part.gcode"})
    with pytest.raises(ProtocolError) as exc:
        adapter.handle_request({}, req)
    assert (exc.value.status_code, exc.value.error_code) == (503, "upload_unavailable")
    artifact = str(uuid4())
    code, body = adapter.handle_request({"store_upload": lambda **_kw: {"artifact_id": artifact}}, req)
    assert code == 201 and body["artifact_id"] == artifact
