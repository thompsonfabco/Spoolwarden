"""Setup refusal guidance follows the effective sign-in policy."""
import json

import pytest

from spoolwarden import datastore_mode as dm, enterprise
from spoolwarden.setup_page import auth_gate


@pytest.mark.parametrize("forced, enabled", [(False, False), (False, True), (True, False)])
def test_recovery_guidance_requires_enterprise_sign_in(monkeypatch, forced, enabled):
    monkeypatch.setattr(dm, "enterprise_auth_forced", lambda: forced)
    monkeypatch.setattr(enterprise, "is_enabled", lambda: enabled)
    refused = dm.DatastoreRefused("sealed_source", mode=dm.RECOVERY_REQUIRED if forced else dm.HOME)
    response = auth_gate._store_error_json(refused)
    body = json.loads(response.body)
    assert response.status_code == 503
    if forced or enabled:
        assert "sudo spoolwarden enterprise reset-password" in body["error"]
    else:
        assert body == {"error": dm.REASONS[refused.reason], **dm.refusal_fields(refused)}
