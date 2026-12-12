"""Server wave 2, auth group: a long `client` label cannot pass the password and then fail at the helper (RTA-X0299)."""
from __future__ import annotations

from starlette.requests import Request

from spoolwarden.api import routes_enterprise
from spoolwarden.helper.dispatch import OP_REGISTRY

HELPER_LIMIT = 32   # the helper schema's limit for client_type (enterprise_session_create_local)


def _request():
    return Request({"type": "http", "method": "POST", "path": "/api/auth/login", "headers": [],
                    "client": ("203.0.113.9", 5000), "query_string": b""})


def test_long_client_label_is_clipped_to_what_the_helper_accepts():
    ctx = routes_enterprise._client_ctx(_request(), client_type="x" * 200)
    assert len(ctx.client_type) <= HELPER_LIMIT


def test_clipped_label_passes_the_helper_schema():
    ctx = routes_enterprise._client_ctx(_request(), client_type="android-" + "y" * 100)
    OP_REGISTRY["enterprise_session_create_local"].schema["client_type"]("client_type", ctx.client_type)   # raises when the helper would refuse it


def test_short_and_empty_labels_are_unchanged():
    assert routes_enterprise._client_ctx(_request(), client_type="android").client_type == "android"
    assert routes_enterprise._client_ctx(_request(), client_type="").client_type == "api"
