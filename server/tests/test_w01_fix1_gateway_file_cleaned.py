"""A job submitted through the print-host gateway for a file whose bytes were cleaned up is told so (409), as the page's
own route tells it, and not to try again later (503)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise import store
from spoolwarden.plugins.print_management.gateway import listener

ENDPOINT_ID = "11111111-1111-4111-8111-111111111111"    # the endpoint submitted to


@pytest.mark.parametrize("constraint, status, error", [
    ("production_file_cleaned", 409, "file_cleaned"),
    ("job_some_other_rule", 503, "unavailable"),
])
def test_a_submit_for_a_cleaned_file_is_answered_409(monkeypatch, constraint, status, error):
    def refuse(*_args, **_kwargs):      # as the database's trigger on a new job does
        raise store.ConstraintViolation("refused", sqlstate="23514", constraint=constraint)

    monkeypatch.setattr(listener, "_capability_enabled", lambda name: True)
    monkeypatch.setattr(listener.companion_auth, "proof",
                        lambda request: SimpleNamespace(principal_kind="user", principal_id="u1"))
    monkeypatch.setattr(listener, "get_adapter", lambda name: SimpleNamespace(spec=None))
    monkeypatch.setattr(listener, "parse_profile_request", lambda *a, **k: SimpleNamespace(json_body={}))
    monkeypatch.setattr(listener.admission_anchor, "read", lambda: "epoch")
    monkeypatch.setattr(listener.companion_auth, "scoped_write_tx", refuse)

    async def body():
        return b"{}"

    request = SimpleNamespace(path_params={"id": ENDPOINT_ID}, headers={}, body=body, stream=None)
    monkeypatch.setattr(listener.http_body, "read_bytes", lambda request, limit: body())
    reply = asyncio.run(listener.handle_submit(request))
    assert (reply.status_code, json.loads(reply.body)) == (status, {"error": error})
