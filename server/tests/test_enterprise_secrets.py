"""Tests for enterprise AES-256-GCM secrets store, legacy migration, KEK rotation, and env override."""
from __future__ import annotations

import secrets

import pytest

from filament_kit import config, pairing
from filament_kit.enterprise import secrets_store, users
from filament_kit.enterprise.secrets_store import SecretsError


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    """Isolate config/state/opt dirs and enable the enterprise module."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})


def test_encrypt_decrypt_roundtrip_and_aad_mismatch():
    ct = secrets_store.encrypt_secret("ldap_bind_pw", "super-secret-pw")
    assert ct.startswith(secrets_store.ENC_PREFIX)
    assert "super-secret-pw" not in ct
    assert secrets_store.decrypt_secret("ldap_bind_pw", ct) == "super-secret-pw"

    # AAD mismatch (tampered key_name) must fail authentication
    with pytest.raises(SecretsError, match="Failed to decrypt"):
        secrets_store.decrypt_secret("siem_webhook_secret", ct)


def test_legacy_plaintext_read_and_upgrade_on_write():
    # Write a legacy plaintext secrets.xml directly
    path = users._secrets_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<enterprise-secrets version="1">\n'
        '  <secret key="siem_webhook_secret">legacy-plain-secret</secret>\n'
        "</enterprise-secrets>\n",
        encoding="utf-8",
    )

    # Transparent backward-compatible read returns plaintext
    assert users.get_secret("siem_webhook_secret") == "legacy-plain-secret"

    # Writing upgrades stored representation to enc:v1:
    users.set_secret("siem_webhook_secret", "upgraded-secret")
    raw_xml = path.read_text(encoding="utf-8")
    assert "upgraded-secret" not in raw_xml
    assert secrets_store.ENC_PREFIX in raw_xml
    assert users.get_secret("siem_webhook_secret") == "upgraded-secret"


def test_rotate_master_key_and_users_rotate_secrets_master_key():
    users.set_secret("ldap_bind_pw", "bind-pw-1")
    users.set_secret("siem_webhook_secret", "whsec-2")
    key_path = secrets_store._master_key_path()
    old_kek_text = key_path.read_text(encoding="utf-8")
    old_xml = users._secrets_path().read_text(encoding="utf-8")

    # Direct secrets_store.rotate_master_key()
    d = {"k1": secrets_store.encrypt_secret("k1", "v1")}
    rotated_d = secrets_store.rotate_master_key(d)
    assert rotated_d["k1"].startswith(secrets_store.ENC_PREFIX)
    assert rotated_d["k1"] != d["k1"]
    assert secrets_store.decrypt_secret("k1", rotated_d["k1"]) == "v1"

    # users.rotate_secrets_master_key() re-encrypts all stored secrets
    # Re-write the two secrets under current KEK, then rotate
    users.set_secret("ldap_bind_pw", "bind-pw-1")
    users.set_secret("siem_webhook_secret", "whsec-2")
    before_rotate_xml = users._secrets_path().read_text(encoding="utf-8")
    before_kek = key_path.read_text(encoding="utf-8")

    count = users.rotate_secrets_master_key()
    assert count == 2
    assert key_path.read_text(encoding="utf-8") != before_kek
    assert key_path.read_text(encoding="utf-8") != old_kek_text
    assert users._secrets_path().read_text(encoding="utf-8") != before_rotate_xml
    assert users._secrets_path().read_text(encoding="utf-8") != old_xml
    assert users.get_secret("ldap_bind_pw") == "bind-pw-1"
    assert users.get_secret("siem_webhook_secret") == "whsec-2"


def test_spoolwarden_secrets_key_env_override(monkeypatch):
    hex_key = secrets.token_hex(32)
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", hex_key)

    ct = secrets_store.encrypt_secret("oidc_client_secret", "oidc-val")
    assert ct.startswith(secrets_store.ENC_PREFIX)
    assert secrets_store.decrypt_secret("oidc_client_secret", ct) == "oidc-val"
    # Env override does not create master.key on disk
    assert not secrets_store._master_key_path().exists()

    # Rotation is blocked while SPOOLWARDEN_SECRETS_KEY is set
    with pytest.raises(SecretsError, match="SPOOLWARDEN_SECRETS_KEY"):
        secrets_store.rotate_master_key({"oidc_client_secret": ct})

    # Different env key fails to decrypt
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", secrets.token_hex(32))
    with pytest.raises(SecretsError, match="Failed to decrypt"):
        secrets_store.decrypt_secret("oidc_client_secret", ct)
