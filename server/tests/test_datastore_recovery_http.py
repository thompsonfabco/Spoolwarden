"""Lingering emergency files cannot authorize network requests, including on pre-cutover Hubs."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
import os

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.api import middleware
from spoolwarden.enterprise import policy, store
from spoolwarden.enterprise.auth import registry
from spoolwarden.enterprise.store import break_glass
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.helper import tx
from spoolwarden.setup_page import auth_gate


posix_only = pytest.mark.skipif(os.name == "nt", reason="needs os.O_NOFOLLOW: the Linux record reader of datastore_mode")    # it pretends to be a Linux Hub


@pytest.fixture(params=[dm.HOME, dm.LEGACY_SPLIT])
def lingering_files(request, tmp_path, monkeypatch):
    etc = tmp_path / "etc"
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    monkeypatch.setattr(dm, "windows", lambda: False)
    monkeypatch.setattr(dm, "read_mode", lambda: SimpleNamespace(mode=request.param))
    folder = etc / "enterprise"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "break-glass.xml").write_text(
        '<break-glass version="1" login="off" network="open"/>', encoding="utf-8")
    (folder / "setup_code_fallback").write_text("on", encoding="ascii")
    assert break_glass.read_state()["network"] == "open"
    assert policy.setup_code_fallback_break_glass() is True


@posix_only
def test_sign_in_and_network_controls_stay_on(lingering_files, monkeypatch):
    pub = SimpleNamespace(toggles_on={"multiuser_login", "rbac"}, admins_local_only=True)
    read = SimpleNamespace(public_policy=Mock(return_value=pub))
    monkeypatch.setattr(store, "get", lambda role: SimpleNamespace(read=read))
    monkeypatch.setattr(policy, "load_policy", lambda: {})
    monkeypatch.setattr(registry, "ensure_builtins_loaded", lambda: None)
    monkeypatch.setattr(registry, "first_factors", lambda policy, client: [])
    assert not break_glass.is_active() and not break_glass.network_open()
    assert not tx._break_glass_active()
    assert auth_gate._toggles_from_public(pub)["rbac"]
    enabled = frozenset({"enterprise"})
    assert middleware._enterprise_info({}, enabled)["login_required"]
    read.public_policy.side_effect = StoreUnavailable("down")
    with pytest.raises(StoreUnavailable):
        middleware._enterprise_info({}, enabled)
    with pytest.raises(StoreUnavailable):
        auth_gate._public_policy()
    monkeypatch.setattr("spoolwarden.enterprise.is_enabled", lambda: True)
    hint = auth_gate._root_recovery_hint()
    assert "sudo spoolwarden datastore verify" in hint
    assert "sudo spoolwarden enterprise reset-password <username>" in hint
    assert "sudo spoolwarden enterprise create-admin <username>" in hint


@pytest.mark.parametrize("admins, enabled, allowed", [(1, True, False), (0, True, True), (0, False, False)])
def test_only_bootstrap_can_use_the_setup_code(lingering_files, monkeypatch, admins, enabled, allowed):
    toggles = {"setup_code_fallback": enabled}
    users = SimpleNamespace(count_active_admins=Mock(return_value=admins))
    read = SimpleNamespace(helper=lambda: nullcontext(object()))
    monkeypatch.setattr(tx, "_store", lambda: SimpleNamespace(read=read))
    monkeypatch.setattr(tx, "_repos", lambda: SimpleNamespace(users=users))
    pub = SimpleNamespace(active_admin_exists=bool(admins))
    assert auth_gate._fallback_effective_from_public(pub, toggles) is allowed
    assert tx._pg_setup_code_fallback_effective(toggles) is allowed
    assert policy.setup_code_fallback_effective(toggles, [{"role": "administrator"}] * admins) is allowed
