"""The root LDAP sync unit has the kit service's egress limit (I8): the unit denies every address but loopback and the
home network, and apply's drop-in adds the directory's resolved addresses (and a remote database's pinned one) only,
never another endpoint of the policy and never every address."""
from __future__ import annotations

import configparser
from pathlib import Path

import pytest

from spoolwarden import apply, config, event_sink
from spoolwarden.enterprise import policy
from spoolwarden.apply import egress as apply_egress, systemd_units as apply_systemd_units

ROOT = Path(__file__).resolve().parents[2]
UNITS = ROOT / "install" / "systemd"
DIR = {"dc.corp.example": ["198.51.100.7"], "login.example.com": ["203.0.113.1"], "acme.example.org": ["203.0.113.2"]}
REMOTE_HELPER = apply_systemd_units.ENTERPRISE_DB_REMOTE_DROPIN.format(unit="filament-kit-setup@.service")


def _unit(name: str) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read_string((UNITS / name).read_text(encoding="utf-8"))
    return cp


def _pol(**toggles) -> dict:
    pol = policy._normalize_policy({})
    pol["toggles"].update(toggles)
    pol["ldap"]["url"] = "ldaps://dc.corp.example:636"
    pol["oidc"]["issuer_url"] = "https://login.example.com"
    pol["acme"]["directory_url"] = "https://acme.example.org/dir"
    return pol


@pytest.fixture
def writer(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(event_sink, "emit_stored", lambda *a, **k: None)
    box = {"pol": _pol(ldap_sso=True, oidc_sso=True, acme_enabled=True)}
    monkeypatch.setattr(policy, "load_policy", lambda *a, **k: box["pol"])
    root = tmp_path / "root"
    root.mkdir()
    ex = apply._Exec(lambda cmd: None, tmp_path, root)
    monkeypatch.setattr(ex, "dry", False)
    return ex, box, root / "etc/systemd/system/filament-kit-ldap-sync.service.d/20-enterprise-egress.conf"


def test_the_ldap_sync_unit_denies_every_address_but_loopback_and_the_home_network():
    """Before: the root unit had no IPAddressDeny, so it reached any address while the kit service could not."""
    svc = _unit("filament-kit-ldap-sync.service")["Service"]
    kit = _unit("filament-kit.service")["Service"]
    assert svc["IPAddressDeny"] == "any"
    allowed = svc["IPAddressAllow"].split()
    assert "localhost" in allowed and set(allowed) <= set(kit["IPAddressAllow"].split())
    assert not {"0.0.0.0/0", "::/0", "any"} & set(allowed)


def test_the_drop_in_allows_the_directory_and_nothing_else(writer):
    ex, _box, dropin = writer
    assert apply_egress._write_ldap_sync_egress(ex, True, resolve=lambda h: DIR[h]) is True
    assert apply_egress.egress_allowed(dropin.read_text(encoding="utf-8")) == ["198.51.100.7"]   # not the OIDC or ACME hosts
    assert apply_egress._write_ldap_sync_egress(ex, True, resolve=lambda h: DIR[h]) is False     # the same: no rewrite


def test_a_remote_database_address_is_allowed_beside_the_directory(writer):
    ex, _box, dropin = writer
    remote = ex.root / REMOTE_HELPER.lstrip("/")
    remote.parent.mkdir(parents=True)
    remote.write_text("[Service]\nPrivateNetwork=no\nIPAddressDeny=any\nIPAddressAllow=10.20.0.15/32\n",
                      encoding="utf-8")
    apply_egress._write_ldap_sync_egress(ex, True, resolve=lambda h: DIR[h])
    assert apply_egress.egress_allowed(dropin.read_text(encoding="utf-8")) == ["198.51.100.7", "10.20.0.15/32"]


def test_a_refused_directory_address_is_never_allowed(writer):
    ex, _box, dropin = writer
    apply_egress._write_ldap_sync_egress(ex, True, resolve=lambda h: ["169.254.169.254", "127.0.0.1"])
    assert not dropin.exists()


def test_the_drop_in_goes_when_ldap_or_enterprise_is_off_or_the_policy_cannot_be_read(writer, monkeypatch):
    ex, box, dropin = writer
    apply_egress._write_ldap_sync_egress(ex, True, resolve=lambda h: DIR[h])
    assert dropin.exists()
    assert apply_egress._write_ldap_sync_egress(ex, False, resolve=lambda h: DIR[h]) is True and not dropin.exists()
    apply_egress._write_ldap_sync_egress(ex, True, resolve=lambda h: DIR[h])
    box["pol"] = _pol(ldap_sso=False, oidc_sso=True)
    apply_egress._write_ldap_sync_egress(ex, True, resolve=lambda h: DIR[h])
    assert not dropin.exists()
    box["pol"] = _pol(ldap_sso=True)
    apply_egress._write_ldap_sync_egress(ex, True, resolve=lambda h: DIR[h])

    def unreadable(*a, **k):
        raise policy.PolicyError("unreadable")
    monkeypatch.setattr(policy, "load_policy", unreadable)
    apply_egress._write_ldap_sync_egress(ex, True, resolve=lambda h: DIR[h])
    assert not dropin.exists()                                  # fail closed: the unit's own rules stay


def test_the_apply_step_writes_or_removes_it(writer, monkeypatch):
    ex, _box, _dropin = writer
    calls: list[bool] = []
    monkeypatch.setattr(apply_egress, "_write_enterprise_egress", lambda ex, on, **k: False)
    monkeypatch.setattr(apply_egress, "_write_ldap_sync_egress", lambda ex, on, **k: calls.append(on) or False)
    apply._enterprise_egress_dropin(ex, "on")
    apply._enterprise_egress_dropin(ex, "off")
    assert calls == [True, False]


def test_the_hourly_refresh_writes_it(writer):
    ex, _box, dropin = writer
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    cmds: list[list[str]] = []
    apply.refresh_enterprise_egress(run=cmds.append, root=ex.root, resolve=lambda h: DIR[h], restart=False,
                                    discover=False)
    assert apply_egress.egress_allowed(dropin.read_text(encoding="utf-8")) == ["198.51.100.7"]
    assert ["systemctl", "daemon-reload"] in cmds
