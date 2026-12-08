"""Enterprise command-line commands on a base install (RG-045): `break-glass --network-open`, `break-glass clear`,
`setup-code-fallback` and `ldap-sync` (not `--scheduled`) refuse with Enterprise off and change nothing."""
from __future__ import annotations

import pytest

from spoolwarden import cli, config
from spoolwarden.enterprise import policy, scheduler
from spoolwarden.enterprise.store import break_glass


@pytest.fixture
def base_install(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    config.save({"placement": {"box_count": 2}, "modules": {"server": True}})
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    return tmp_path


def test_rg045_break_glass_network_open_refuses_on_a_base_install(base_install, capsys):
    """Before: it wrote break-glass.xml (and spooled its event) on a base install."""
    assert cli.main(["enterprise", "break-glass", "--network-open", "--yes"]) == 1
    assert "Enterprise is off" in capsys.readouterr().err
    assert break_glass.read_state() is None
    assert not (base_install / "etc" / "enterprise").exists()


def test_rg045_break_glass_clear_refuses_on_a_base_install(base_install, capsys):
    """Before: it removed the file and wrote an event on a base install."""
    path = break_glass.break_glass_path()
    path.parent.mkdir(parents=True)
    path.write_text('<break-glass version="1" login="off"/>', encoding="utf-8")
    assert cli.main(["enterprise", "break-glass", "clear", "--yes"]) == 1
    assert "Enterprise is off" in capsys.readouterr().err
    assert path.is_file()


def test_rg045_setup_code_fallback_refuses_on_a_base_install(base_install, capsys):
    """Before: it wrote the setup-code fallback switch on a base install."""
    assert cli.main(["enterprise", "setup-code-fallback", "on", "--yes"]) == 1
    assert "Enterprise is off" in capsys.readouterr().err
    assert policy.setup_code_fallback_break_glass() is None
    assert not (base_install / "etc" / "enterprise").exists()


def test_rg045_ldap_sync_refuses_on_a_base_install(base_install, monkeypatch, capsys):
    """Before: an operator's `ldap-sync` ran the sync pass on a base install."""
    runs: list[int] = []
    monkeypatch.setattr(policy, "load_policy", lambda *a, **k: policy._normalize_policy({}))
    monkeypatch.setattr(scheduler, "ldap_sync_pass", lambda *a, **k: runs.append(1) or {})
    assert cli.main(["enterprise", "ldap-sync"]) == 1
    assert "Enterprise is off" in capsys.readouterr().err
    assert runs == []


def test_rg045_the_scheduled_ldap_sync_stays_a_silent_no_op(base_install, monkeypatch):
    runs: list[int] = []
    monkeypatch.setattr(scheduler, "_sync_ldap_users", lambda *a, **k: runs.append(1) or 0)
    assert cli.main(["enterprise", "ldap-sync", "--scheduled"]) == 0
    assert runs == []
