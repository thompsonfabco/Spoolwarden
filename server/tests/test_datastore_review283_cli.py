"""Root recovery flags cannot create an HTTP login or network override."""
from __future__ import annotations

import json

import pytest

from spoolwarden import cli, config, datastore_mode
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store import break_glass


@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize("command", [
    ["disable-login"],
    ["setup-code-fallback", "on"],
    ["break-glass", "--network-open"],
])
def test_retired_flags_refuse_and_name_root_recovery(monkeypatch, capsys, command, forced):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(datastore_mode, "enterprise_auth_forced", lambda: forced)
    monkeypatch.setattr(config, "load", lambda: {"modules": {"enterprise": not forced}})
    monkeypatch.setattr(break_glass, "set_login_off", lambda **kw: pytest.fail("wrote an override"))
    monkeypatch.setattr(policy, "set_setup_code_fallback_break_glass", lambda on: pytest.fail("wrote a fallback"))
    assert cli.main(["enterprise", *command, "--yes", "--json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is False
    assert "sudo spoolwarden enterprise reset-password <username>" in doc["error"]
    assert "sudo spoolwarden enterprise create-admin <username>" in doc["error"]
    if "--network-open" in command:
        assert "clear-allowlist" in doc["error"]
