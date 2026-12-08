"""Proving tests for OWASP PHC scrypt password hashing and legacy verification."""
from __future__ import annotations

import hashlib
import secrets

import pytest

from spoolwarden.enterprise.auth import password_hash


def _make_legacy_hash(secret: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        secret.encode("utf-8"),
        salt=salt,
        n=password_hash.LEGACY_N,
        r=password_hash.LEGACY_R,
        p=password_hash.LEGACY_P,
        maxmem=password_hash.LEGACY_MAXMEM,
    )
    return f"{salt.hex()} {dk.hex()}"


def test_phc_default_owasp_parameters_roundtrip():
    """Default hash uses OWASP PHC $scrypt$ln=17,r=8,p=1$ and verifies cleanly."""
    stored = password_hash.hash_password("correct-horse-battery-staple-99!")
    assert stored.startswith("$scrypt$ln=17,r=8,p=1$")
    parts = stored.split("$")
    assert len(parts) == 5
    assert "=" not in parts[3]
    assert "=" not in parts[4]

    parsed = password_hash.parse_phc(stored)
    assert parsed is not None
    assert (parsed.ln, parsed.r, parsed.p) == (17, 8, 1)
    assert len(parsed.salt) == password_hash.DEFAULT_SALT_LEN
    assert len(parsed.dk) == password_hash.DEFAULT_DKLEN

    assert password_hash.verify_password("correct-horse-battery-staple-99!", stored) is True
    assert password_hash.verify_password("wrong-secret-0000", stored) is False
    assert password_hash.needs_rehash(stored) is False

    ok, rehash = password_hash.verify_and_check_rehash("correct-horse-battery-staple-99!", stored)
    assert (ok, rehash) == (True, False)


def test_phc_unique_salts_and_unicode():
    """Hashing the same secret twice produces distinct salts; unicode secrets round-trip."""
    h1 = password_hash.hash_password("SpoolWarden-ÄÖÜ-🔒", ln=10, r=8, p=1)
    h2 = password_hash.hash_password("SpoolWarden-ÄÖÜ-🔒", ln=10, r=8, p=1)
    assert h1 != h2
    assert password_hash.verify_password("SpoolWarden-ÄÖÜ-🔒", h1) is True
    assert password_hash.verify_password("SpoolWarden-ÄÖÜ-🔒", h2) is True
    assert password_hash.verify_password("SpoolWarden-AOU-🔒", h1) is False


def test_legacy_format_verifies_and_flags_needs_rehash():
    """Legacy '<salt_hex> <digest_hex>' hashes verify accurately and always require rehash."""
    legacy = _make_legacy_hash("legacy-account-secret-42")
    assert password_hash.parse_phc(legacy) is None
    assert password_hash.verify_password("legacy-account-secret-42", legacy) is True
    assert password_hash.verify_password("legacy-account-secret-43", legacy) is False
    assert password_hash.needs_rehash(legacy) is True

    ok, rehash = password_hash.verify_and_check_rehash("legacy-account-secret-42", legacy)
    assert (ok, rehash) == (True, True)
    ok_bad, rehash_bad = password_hash.verify_and_check_rehash("wrong", legacy)
    assert (ok_bad, rehash_bad) == (False, False)


def test_needs_rehash_detects_weak_work_factor_or_short_salt():
    """PHC hashes below default ln/r/p, salt length, or dklen trigger needs_rehash."""
    weak_ln = password_hash.hash_password("secret-12345678", ln=12, r=8, p=1)
    assert password_hash.verify_password("secret-12345678", weak_ln) is True
    assert password_hash.needs_rehash(weak_ln) is True
    assert password_hash.needs_rehash(weak_ln, ln=12, r=8, p=1) is False

    short_salt = password_hash.hash_password("secret-12345678", ln=12, r=8, p=1, salt_len=8)
    assert password_hash.needs_rehash(short_salt, ln=12, r=8, p=1) is True

    short_dk = password_hash.hash_password("secret-12345678", ln=12, r=8, p=1, dklen=32)
    assert password_hash.needs_rehash(short_dk, ln=12, r=8, p=1) is True
    assert password_hash.needs_rehash(short_dk, ln=12, r=8, p=1, dklen=32) is False


@pytest.mark.parametrize(
    "bad_hash",
    [
        "",
        "not-a-hash",
        "deadbeef",
        "zzzzzzzzzzzzzzzz deadbeef",
        "$scrypt$ln=10,r=8$salt$dk",
        "$scrypt$ln=10,r=8,p=1,x=2$c2FsdHNhbHRzYWx0c2FsdA$ZGtkZGtkZGtkZGtkZGtkZGtk",
        "$scrypt$ln=30,r=8,p=1$c2FsdHNhbHRzYWx0c2FsdA$ZGtkZGtkZGtkZGtkZGtkZGtk",
        "$scrypt$ln=2,r=8,p=1$c2FsdHNhbHRzYWx0c2FsdA$ZGtkZGtkZGtkZGtkZGtkZGtk",
        "$scrypt$ln=10,r=8,p=1$not!valid!b64$ZGtkZGtkZGtkZGtkZGtkZGtk",
        "$scrypt$ln=10,r=8,p=1$c2FsdA$ZGtkZGtkZGtkZGtkZGtkZGtk",
        "$argon2id$v=19$m=65536,t=3,p=1$salt$dk",
    ],
)
def test_malformed_and_dos_hashes_fail_closed(bad_hash: str):
    """Malformed, unsupported, or excessive-memory PHC strings never verify or crash."""
    assert password_hash.parse_phc(bad_hash) is None
    assert password_hash.verify_password("anything", bad_hash) is False
    assert password_hash.needs_rehash(bad_hash) is True


def test_parameter_bounds_enforced_on_hash_creation():
    with pytest.raises(ValueError):
        password_hash.hash_password("secret", ln=25)
    with pytest.raises(ValueError):
        password_hash.hash_password("secret", ln=5)
    with pytest.raises(ValueError):
        password_hash.hash_password("secret", salt_len=4)
    with pytest.raises(ValueError):
        password_hash.hash_password("secret", dklen=8)
    with pytest.raises(TypeError):
        password_hash.hash_password(b"bytes-not-allowed")  # type: ignore[arg-type]


def test_dummy_verify_runs_cleanly():
    password_hash.dummy_verify("probe-input")
    password_hash.dummy_verify("")


def test_the_dummy_verifications_cost_the_same_as_a_real_password_hash():
    """The refusal paths spend one dummy verification so a refused try looks like a wrong password. Both dummy hashes
    must use the shipped default cost (ln=17, r=8, p=1), the same as a stored password; no configuration or
    environment lowers it. Tests that make thousands of tries may swap the dummy call in their own fixture only."""
    from spoolwarden.enterprise.users import passwords as users_passwords

    password_hash.dummy_verify("probe")
    assert password_hash._DUMMY_HASH is not None
    assert password_hash._DUMMY_HASH.startswith("$scrypt$ln=17,r=8,p=1$")
    assert password_hash.hash_password("x").split("$")[2] == password_hash._DUMMY_HASH.split("$")[2]
    assert users_passwords._get_dummy_hash().startswith("$scrypt$ln=17,r=8,p=1$")
    assert (password_hash.DEFAULT_LN, password_hash.DEFAULT_R, password_hash.DEFAULT_P) == (17, 8, 1)
