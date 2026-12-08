"""Unit and mounted-route tests for Gateway Device Status UI and Moonraker /server/files/roots."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

from starlette.testclient import TestClient

from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.enterprise import sessions, store
from spoolwarden.enterprise.store.repos import production_gateway_status
from spoolwarden.plugins.print_management import gateway_status_api, service
from spoolwarden.plugins.print_management.gateway.device_ui import (
    clamp_text,
    format_size,
    render_device_status_html,
)
from spoolwarden.plugins.print_management.gateway.parser import parse_profile_request
from spoolwarden.plugins.print_management.gateway.protocols.moonraker import MoonrakerAdapter


def test_clamp_text_and_format_size_units():
    assert clamp_text(None, 10) == ""
    assert clamp_text("short.gcode", 42) == "short.gcode"
    clamped = clamp_text("a" * 50, 10)
    assert len(clamped) == 10
    assert clamped.endswith("…")
    assert clamp_text("abc", 1) == "…"
    assert clamp_text("abc", 0) == ""

    assert format_size(None) == "0 B"
    assert format_size(float("inf")) == "0 B"
    assert format_size(float("-inf")) == "0 B"
    assert format_size(float("nan")) == "0 B"
    assert format_size(512) == "512 B"
    assert format_size(1536) == "1.5 KB"
    assert format_size(2 * 1024 * 1024) == "2.00 MB"
    assert format_size(3 * 1024 * 1024 * 1024) == "3.00 GB"


def test_render_device_status_html_escapes_and_protects_overflow():
    endpoint_id = 'ep-<script>"alert(1)"</script>'
    title = 'Gateway <img src=x onerror="alert(1)">'
    html_doc = render_device_status_html(endpoint_id, title=title)

    assert "<script>\"alert(1)\"</script>" not in html_doc
    assert "&lt;script&gt;&quot;alert(1)&quot;&lt;/script&gt;" in html_doc
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in html_doc
    assert 'cache: "no-store"' in html_doc
    assert ".card {" in html_doc and "min-width: 0; overflow: hidden;" in html_doc
    assert "text-overflow: ellipsis; white-space: nowrap;" in html_doc
    assert "table-layout: fixed;" in html_doc
    assert "function clampText(" in html_doc
    assert "function formatSize(" in html_doc
    assert "el.title = s;" in html_doc
    for field_id in ("pstate", "kstate", "bed", "bedTgt", "ext", "extTgt", "prog", "fname"):
        assert f'id="{field_id}"' in html_doc


def test_render_device_status_html_blocks_script_breakout_and_placeholder_reentry():
    html_doc = render_device_status_html(
        "ep-</script><script>alert(1)</script>",
        status_url="/s</script><script>alert(1)</script>",
        title="__STATUS_URL_JSON__",
    )

    assert html_doc.lower().count("</script>") == 1
    assert r"\u003c/script\u003e" in html_doc
    assert 'title="__STATUS_URL_JSON__ — ep-&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;">__STATUS_URL_JSON__ — ep-&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;</div>' in html_doc
    html_default = render_device_status_html("ep-</script><script>alert(1)</script>")
    assert "ep-%3C%2Fscript%3E%3Cscript%3Ealert%281%29%3C%2Fscript%3E" in html_default


def test_moonraker_server_files_roots():
    adapter = MoonrakerAdapter()
    parsed = parse_profile_request(adapter.spec, "GET", "/server/files/roots")
    assert parsed.route.operation == "status"
    assert parsed.route.handler_name == "files_roots"
    code, body = adapter.handle_request({}, parsed)
    assert code == 200
    assert body == {"result": [{"name": "gcodes", "path": "/virtual/gcodes", "permissions": "rw"}]}


def test_mounted_gateway_device_ui_auth_scope_and_headers(tmp_path, monkeypatch):
    owner_ep = uuid4()
    foreign_ep = uuid4()
    owner_token = b"owner-session-token-bytes"
    foreign_token = b"foreign-session-token-bytes"

    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setattr(
        config,
        "load",
        lambda: {**config.DEFAULTS, "modules": {"server": True, "enterprise": True, "print_management": True}, "print_management": {"profile": "manual_core"}},
    )
    monkeypatch.setattr(service, "require_capability", lambda *a, **kw: None)

    @contextmanager
    def _fake_read_user(token_bytes, consistency="fresh"):
        del consistency
        if token_bytes == owner_token:
            yield object(), SimpleNamespace(user_id="user-owner", restrictions=(), role_id="operator", policy_version=1)
        elif token_bytes == foreign_token:
            yield object(), SimpleNamespace(user_id="user-foreign", restrictions=(), role_id="foreign_role", policy_version=1)
        else:
            yield object(), None

    monkeypatch.setattr(store, "get", lambda _name: SimpleNamespace(read=SimpleNamespace(user=_fake_read_user)))
    monkeypatch.setattr(
        sessions,
        "user_row_to_session_dict",
        lambda row: {
            "id": f"sess-{row.user_id}",
            "user_id": row.user_id,
            "username": row.user_id,
            "role": row.role_id,
            "role_id": row.role_id,
            "policy_version": row.policy_version,
            "aal": 1,
            "restrictions": (),
        },
    )
    monkeypatch.setattr(gateway_status_api, "_step_up_denied", lambda *_a, **_kw: None)

    def _fake_resolve(_tx, endpoint_uuid: UUID, scope):
        if endpoint_uuid == owner_ep and scope == ("operator", 1):
            return SimpleNamespace(endpoint=str(owner_ep), revision=1, reason="assigned", scope="owner")
        return None

    monkeypatch.setattr(production_gateway_status, "resolve", _fake_resolve)
    from spoolwarden.api import middleware as api_middleware
    from spoolwarden.enterprise import rbac

    monkeypatch.setattr(
        sessions,
        "validate_session",
        lambda token, **_kw: (
            {"id": "sess-owner", "user_id": "user-owner", "username": "owner", "role": "operator", "restrictions": (), "aal": 1}
            if token == "owner"
            else (
                {"id": "sess-foreign", "user_id": "user-foreign", "username": "foreign", "role": "operator", "restrictions": (), "aal": 1}
                if token == "foreign"
                else None
            )
        ),
    )
    monkeypatch.setattr(rbac, "effective_permissions", lambda _role, **_kw: {})
    monkeypatch.setattr(rbac, "is_admin_role", lambda _role, **_kw: False)
    monkeypatch.setattr(api_middleware, "_rbac_denied", lambda *_a, **_kw: None)
    monkeypatch.setattr(api_middleware, "_step_up_denied", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        gateway_status_api,
        "_proof",
        lambda req: (
            (owner_token, "user-owner")
            if req.headers.get("authorization") == "Bearer owner"
            else ((foreign_token, "user-foreign") if req.headers.get("authorization") == "Bearer foreign" else None)
        ),
    )

    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **kw: {}))) as client:
        anon = client.get(f"/api/production/v1/gateway/endpoints/{owner_ep}/device")
        assert anon.status_code == 401

        foreign = client.get(
            f"/api/production/v1/gateway/endpoints/{owner_ep}/device",
            headers={"Authorization": "Bearer foreign"},
        )
        assert foreign.status_code == 404

        missing = client.get(
            f"/api/production/v1/gateway/endpoints/{foreign_ep}/device",
            headers={"Authorization": "Bearer owner"},
        )
        assert missing.status_code == 404

        ok = client.get(
            f"/api/production/v1/gateway/endpoints/{owner_ep}/device",
            headers={"Authorization": "Bearer owner"},
        )
        assert ok.status_code == 200
        assert ok.headers["cache-control"] == "private, no-store"
        csp = ok.headers["content-security-policy"]
        assert "default-src 'none'" in csp
        assert "connect-src 'self'" in csp
        assert "frame-ancestors 'self'" in csp
        assert str(owner_ep) in ok.text
        assert f"/api/production/v1/gateway/endpoints/{owner_ep}/status" in ok.text
