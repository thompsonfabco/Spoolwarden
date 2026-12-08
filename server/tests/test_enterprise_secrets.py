"""Tests for enterprise AES-256-GCM secrets store, PostgreSQL ciphertext storage, KEK rotation, and env override."""
from __future__ import annotations

import secrets

import pytest

from spoolwarden import config, pairing
from spoolwarden.enterprise import secrets_store, users
from spoolwarden.enterprise.secrets_store import SecretsError
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import secrets as secret_repos


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    """Isolate config/state/opt dirs, attach throwaway PostgreSQL store, and enable enterprise."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    yield tmp_path


def _raw_pg_secret(name: str) -> str | None:
    st = get_store("helper")
    with st.read.helper() as tx:
        return secret_repos.get_config_secret(tx, name)


def test_encrypt_decrypt_roundtrip_and_aad_mismatch():
    ct = secrets_store.encrypt_secret("ldap_bind_pw", "super-secret-pw")
    assert ct.startswith(secrets_store.ENC_PREFIX)
    assert "super-secret-pw" not in ct
    assert secrets_store.decrypt_secret("ldap_bind_pw", ct) == "super-secret-pw"

    # AAD mismatch (tampered key_name) must fail authentication
    with pytest.raises(SecretsError, match="Failed to decrypt"):
        secrets_store.decrypt_secret("siem_webhook_secret", ct)


def test_secrets_stored_encrypted_in_postgres_without_xml_file(enterprise_env):
    users.set_secret("siem_webhook_secret", "upgraded-secret")

    raw_enc = _raw_pg_secret("siem_webhook_secret")
    assert raw_enc is not None
    assert "upgraded-secret" not in raw_enc
    assert raw_enc.startswith(secrets_store.ENC_PREFIX)
    assert users.get_secret("siem_webhook_secret") == "upgraded-secret"

    # No legacy secrets.xml is created on disk when Enterprise is ON
    assert not (enterprise_env / "etc" / "enterprise" / "secrets.xml").exists()


def test_rotate_master_key_and_users_rotate_secrets_master_key():
    users.set_secret("ldap_bind_pw", "bind-pw-1")
    users.set_secret("siem_webhook_secret", "whsec-2")
    key_path = secrets_store._master_key_path()
    old_kek_text = key_path.read_text(encoding="utf-8")
    old_ldap_enc = _raw_pg_secret("ldap_bind_pw")
    old_siem_enc = _raw_pg_secret("siem_webhook_secret")

    # Direct secrets_store.rotate_master_key()
    d = {"k1": secrets_store.encrypt_secret("k1", "v1")}
    rotated_d = secrets_store.rotate_master_key(d)
    assert rotated_d["k1"].startswith(secrets_store.ENC_PREFIX)
    assert rotated_d["k1"] != d["k1"]
    assert secrets_store.decrypt_secret("k1", rotated_d["k1"]) == "v1"

    # Re-write the two secrets under current KEK, then rotate all encrypted secrets in PostgreSQL
    users.set_secret("ldap_bind_pw", "bind-pw-1")
    users.set_secret("siem_webhook_secret", "whsec-2")
    before_ldap_enc = _raw_pg_secret("ldap_bind_pw")
    before_siem_enc = _raw_pg_secret("siem_webhook_secret")
    before_kek = key_path.read_text(encoding="utf-8")

    count = users.rotate_secrets_master_key()
    assert count >= 2
    assert key_path.read_text(encoding="utf-8") != before_kek
    assert key_path.read_text(encoding="utf-8") != old_kek_text
    assert _raw_pg_secret("ldap_bind_pw") not in (before_ldap_enc, old_ldap_enc)
    assert _raw_pg_secret("siem_webhook_secret") not in (before_siem_enc, old_siem_enc)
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
