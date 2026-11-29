"""AES-256-GCM envelope encryption for enterprise secrets (`etc/enterprise/master.key`)."""
from __future__ import annotations

import base64
import binascii
import logging
import os
import secrets
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .. import config, demo
from .policy import _locked_file, _read_nofollow, _write_atomic

log = logging.getLogger("filament_kit.enterprise.secrets_store")

ENC_PREFIX = "enc:v1:"
_NONCE_LEN = 12
_KEY_LEN = 32


class SecretsError(ValueError):
    """Raised when master key loading, encryption, decryption, or rotation fails."""


def _master_key_path() -> Path:
    return demo.where(config.paths().etc / "enterprise" / "master.key", "enterprise/master.key")


def acme_account_key_path() -> Path:
    """The kit server's ACME account key, encrypted with the master key (acme_client: secrets.xml is root's)."""
    return config.paths().state / "enterprise" / "acme_account.key"


# Blobs kept outside secrets.xml and the MFA state but encrypted with the master key: (key name, path). A rotation
# re-encrypts each of them before the new key replaces the old one (commit_new_kek), so none is stranded (F-059(c)).
ENCRYPTED_FILES = (("acme_account_key", acme_account_key_path),)


def _new_master_key_path() -> Path:
    path = _master_key_path()
    return path.with_name(f"{path.name}.new")


def _check_rotatable() -> None:
    if os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip():
        raise SecretsError("Cannot rotate master key while SPOOLWARDEN_SECRETS_KEY is set")
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir and (Path(cred_dir) / "enterprise_master_key").is_file():
        raise SecretsError("Cannot rotate master key while systemd credential enterprise_master_key is active")


def _parse_kek_text(raw_text: str, source: str) -> bytes:
    text = raw_text.strip()
    if not text:
        raise SecretsError(f"Empty master key in {source}")
    if len(text) == _KEY_LEN * 2:
        try:
            key = bytes.fromhex(text)
            if len(key) == _KEY_LEN:
                return key
        except ValueError:
            pass
    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            key = decoder(padded.encode("ascii"))
            if len(key) == _KEY_LEN:
                return key
        except (binascii.Error, ValueError, UnicodeEncodeError):
            continue
    raise SecretsError(f"Invalid 32-byte master key in {source}")


def _parse_kek_bytes(raw: bytes, source: str) -> bytes:
    if len(raw) == _KEY_LEN:
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretsError(f"Invalid master key encoding in {source}") from exc
    return _parse_kek_text(text, source)


def _load_or_create_kek(*, create: bool = True) -> bytes:
    env_key = os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip()
    if env_key:
        return _parse_kek_text(env_key, "SPOOLWARDEN_SECRETS_KEY")

    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        cred_path = Path(cred_dir) / "enterprise_master_key"
        if cred_path.is_file():
            return _parse_kek_bytes(cred_path.read_bytes(), str(cred_path))

    path = _master_key_path()
    with _locked_file(path, readonly=True):
        raw = _read_nofollow(path)
    if raw.strip():
        return _parse_kek_bytes(raw, str(path))
    if not create:
        raise SecretsError("Enterprise master key not found")
    with _locked_file(path, readonly=False):
        raw = _read_nofollow(path)
        if raw.strip():
            return _parse_kek_bytes(raw, str(path))
        kek = secrets.token_bytes(_KEY_LEN)
        encoded = base64.b64encode(kek) + b"\n"
        _write_atomic(path, encoded, 0o640)
        return kek


def _encrypt_with_kek(kek: bytes, key_name: str, plaintext: str) -> str:
    nonce = secrets.token_bytes(_NONCE_LEN)
    aes = AESGCM(kek)
    ct = aes.encrypt(nonce, str(plaintext).encode("utf-8"), key_name.encode("utf-8"))
    token = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def encrypt_secret(key_name: str, plaintext: str, *, kek: bytes | None = None) -> str:
    """Encrypt `plaintext` with AES-256-GCM bound to `key_name` as AAD."""
    active_kek = kek if kek is not None else _load_or_create_kek()
    return _encrypt_with_kek(active_kek, key_name, plaintext)


def decrypt_secret(key_name: str, stored: str) -> str:
    """Decrypt an `enc:v1:` secret, or return legacy plaintext as-is."""
    if not isinstance(stored, str) or not stored.startswith(ENC_PREFIX):
        if isinstance(stored, str) and stored:
            log.warning("Reading unencrypted plaintext secret for %r", key_name)
        return stored
    payload = stored[len(ENC_PREFIX) :]
    padded = payload + ("=" * ((4 - len(payload) % 4) % 4))
    try:
        blob = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise SecretsError(f"Malformed encrypted secret for {key_name!r}") from exc
    if len(blob) < _NONCE_LEN + 16:
        raise SecretsError(f"Truncated encrypted secret for {key_name!r}")
    nonce, ct = blob[:_NONCE_LEN], blob[_NONCE_LEN:]
    aad = key_name.encode("utf-8")
    kek = _load_or_create_kek(create=False)
    try:
        pt = AESGCM(kek).decrypt(nonce, ct, aad)
    except InvalidTag as exc:
        new_path = _new_master_key_path()
        if new_path.is_file():
            try:
                fallback_raw = _read_nofollow(new_path)
                if fallback_raw.strip():
                    fallback_kek = _parse_kek_bytes(fallback_raw, str(new_path))
                    pt = AESGCM(fallback_kek).decrypt(nonce, ct, aad)
                    return pt.decode("utf-8")
            except (InvalidTag, SecretsError):
                pass
        raise SecretsError(f"Failed to decrypt secret {key_name!r}") from exc
    return pt.decode("utf-8")


def prepare_new_kek() -> tuple[bytes, Path]:
    """Generate a new 32-byte KEK and write it atomically to `master.key.new`."""
    _check_rotatable()
    new_kek = secrets.token_bytes(_KEY_LEN)
    new_path = _new_master_key_path()
    _write_atomic(new_path, base64.b64encode(new_kek) + b"\n", 0o640)
    return new_kek, new_path


def _read_encrypted_files() -> list[tuple[str, Path, str]]:
    """(name, path, plaintext) of every ENCRYPTED_FILES blob the current master key opens."""
    out = []
    for name, where in ENCRYPTED_FILES:
        dest = where()
        try:
            stored = _read_nofollow(dest).decode("ascii", "replace").strip()
        except OSError:
            continue
        if not stored.startswith(ENC_PREFIX):
            continue
        try:
            out.append((name, dest, decrypt_secret(name, stored)))
        except SecretsError:
            log.warning("Encrypted %s could not be read before the master key rotation; left as it is", name)
    return out


def commit_new_kek(new_path: Path) -> None:
    """Atomically promote `new_path` to `master.key`, after the blobs of ENCRYPTED_FILES are re-encrypted with it
    (read with the old key first: decrypt_secret takes the master key's lock itself)."""
    path = _master_key_path()
    plain = _read_encrypted_files()
    with _locked_file(path):
        new_kek = _parse_kek_bytes(_read_nofollow(new_path), str(new_path))
        for name, dest, text in plain:
            _write_atomic(dest, (_encrypt_with_kek(new_kek, name, text) + "\n").encode("ascii"), 0o600)
        from .. import perms, safe_fs
        if perms.supported() and safe_fs.supported():
            perms.fix(new_path, perms.key_of(path))     # root-only while it waits; master.key's entry as it becomes it
        os.replace(new_path, path)


def rotate_master_key(secrets_dict: dict[str, str]) -> dict[str, str]:
    """Generate a new 32-byte KEK in `master.key` and re-encrypt all secrets."""
    _check_rotatable()
    plaintext_map = {k: decrypt_secret(k, v) for k, v in secrets_dict.items()}
    new_kek, new_path = prepare_new_kek()
    commit_new_kek(new_path)
    return {k: _encrypt_with_kek(new_kek, k, pt) for k, pt in plaintext_map.items()}
