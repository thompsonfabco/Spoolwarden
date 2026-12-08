"""RFC 4226 Appendix D (HOTP) and RFC 6238 Appendix B (SHA-1 TOTP) test vectors for `enterprise.mfa`."""
from __future__ import annotations

import base64

import pytest

from spoolwarden.enterprise import mfa

# Standard 20-byte ASCII test secret from RFC 4226 Appendix D and RFC 6238 Appendix B (SHA-1).
RFC_SECRET_BYTES = b"12345678901234567890"
RFC_SECRET_B32 = base64.b32encode(RFC_SECRET_BYTES).decode("ascii")  # "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

# RFC 4226 Appendix D: HOTP-SHA1-6 values for counters 0..9 with secret "12345678901234567890".
RFC4226_VECTORS: tuple[tuple[int, str], ...] = (
    (0, "755224"),
    (1, "287082"),
    (2, "359152"),
    (3, "969429"),
    (4, "338314"),
    (5, "254676"),
    (6, "287922"),
    (7, "162583"),
    (8, "399871"),
    (9, "520489"),
)

# RFC 6238 Appendix B: TOTP-SHA1 (T0=0, X=30) test table.
# The RFC table publishes 8-digit codes; 6-digit TOTP is the last 6 decimal digits (code mod 10^6).
# Tuple: (unix_time, expected_step, rfc_8_digit, expected_6_digit).
RFC6238_SHA1_VECTORS: tuple[tuple[int, int, str, str], ...] = (
    (59, 1, "94287082", "287082"),
    (1111111109, 37037036, "07081804", "081804"),
    (1111111111, 37037037, "14050471", "050471"),
    (1234567890, 41152263, "89005924", "005924"),
    (2000000000, 66666666, "69279037", "279037"),
    (20000000000, 666666666, "65353130", "353130"),
)


def test_rfc_secret_base32_encoding():
    assert RFC_SECRET_B32 == "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert mfa._decode_b32(RFC_SECRET_B32) == RFC_SECRET_BYTES
    # Lowercase and whitespace are normalized identically on the 20-byte (32-char) RFC secret.
    assert mfa._decode_b32("gezd gnbv gy3t qojq gezd gnbv gy3t qojq") == RFC_SECRET_BYTES
    # Valid RFC 4648 padding and unpadded forms decode identically.
    assert mfa._decode_b32("mzxw6===") == b"foo"
    assert mfa._decode_b32("mzxw6") == b"foo"


@pytest.mark.parametrize("counter,expected", RFC4226_VECTORS)
def test_rfc4226_appendix_d_hotp_vectors(counter: int, expected: str):
    """Every counter 0..9 in RFC 4226 Appendix D matches both `_hotp` and `totp_code(for_time=counter*30)`."""
    assert mfa._hotp(RFC_SECRET_BYTES, counter) == expected
    assert mfa.totp_code(RFC_SECRET_B32, for_time=float(counter * 30)) == expected

    # Verify through verify_totp using last_step strictly below the target counter.
    ok, matched_step = mfa.verify_totp(
        RFC_SECRET_B32,
        expected,
        last_step=counter - 1,
        now=float(counter * 30),
    )
    assert ok is True
    assert matched_step == counter


@pytest.mark.parametrize("unix_time,expected_step,rfc_8_digit,expected_6_digit", RFC6238_SHA1_VECTORS)
def test_rfc6238_appendix_b_sha1_totp_vectors(
    unix_time: int,
    expected_step: int,
    rfc_8_digit: str,
    expected_6_digit: str,
):
    """Every SHA-1 timestamp in RFC 6238 Appendix B produces the exact 6-digit truncation and step."""
    assert rfc_8_digit[-6:] == expected_6_digit
    assert unix_time // 30 == expected_step

    code = mfa.totp_code(RFC_SECRET_B32, for_time=float(unix_time))
    assert code == expected_6_digit

    ok, matched_step = mfa.verify_totp(RFC_SECRET_B32, expected_6_digit, last_step=0, now=float(unix_time))
    assert ok is True
    assert matched_step == expected_step

    # Replaying the matched step (or any earlier step) is rejected.
    assert mfa.verify_totp(RFC_SECRET_B32, expected_6_digit, last_step=matched_step, now=float(unix_time)) == (False, 0)


def test_rfc6238_adjacent_boundary_skew_and_outside_window():
    """RFC 6238 timestamps 1111111109 (step 37037036) and 1111111111 (step 37037037) verify across +/-1 skew."""
    code_prev = "081804"  # step 37037036 (t=1111111109)
    code_next = "050471"  # step 37037037 (t=1111111111)

    # -1 skew: code from step 37037036 verifies at t=1111111111 as step 37037036.
    assert mfa.verify_totp(RFC_SECRET_B32, code_prev, last_step=0, now=1111111111.0) == (True, 37037036)
    # +1 skew: code from step 37037037 verifies at t=1111111109 as step 37037037.
    assert mfa.verify_totp(RFC_SECRET_B32, code_next, last_step=0, now=1111111109.0) == (True, 37037037)
    # After accepting step 37037037, the older -1 skew code (37037036) is rejected.
    assert mfa.verify_totp(RFC_SECRET_B32, code_prev, last_step=37037037, now=1111111111.0) == (False, 0)
    # +/-2 steps away is outside the skew window.
    assert mfa.verify_totp(RFC_SECRET_B32, code_prev, last_step=0, now=1111111109.0 + 60.0) == (False, 0)
    assert mfa.verify_totp(RFC_SECRET_B32, code_next, last_step=0, now=1111111111.0 - 60.0) == (False, 0)


def test_totp_edge_cases_step_zero_non_ascii_and_provisioning_uri():
    """Edge cases: step 0 vs default last_step=0, non-ASCII digits, malformed secrets, and otpauth URI."""
    # With default last_step=0, step 0 satisfies step <= last_step and is rejected unless last_step < 0.
    assert mfa.verify_totp(RFC_SECRET_B32, "755224", now=0.0) == (False, 0)
    assert mfa.verify_totp(RFC_SECRET_B32, "755224", last_step=-1, now=0.0) == (True, 0)

    # Non-ASCII digits, wrong lengths, and invalid secrets fail cleanly without raising.
    assert mfa.verify_totp(RFC_SECRET_B32, "\u0662\u0668\u0667\u0660\u0668\u0662", now=59.0) == (False, 0)
    assert mfa.verify_totp(RFC_SECRET_B32, "28708", now=59.0) == (False, 0)
    assert mfa.verify_totp(RFC_SECRET_B32, "94287082", now=59.0) == (False, 0)
    assert mfa.verify_totp("", "287082", now=59.0) == (False, 0)
    assert mfa.verify_totp("NOT!VALID!BASE32", "287082", now=59.0) == (False, 0)

    # Provisioning URI matches RFC 6238 SHA-1 / 6-digit / 30-second parameters.
    uri = mfa.provisioning_uri(RFC_SECRET_B32 + "====", "alice@example.test", issuer="Spoolwarden Hub")
    assert uri == (
        "otpauth://totp/Spoolwarden%20Hub:alice%40example.test"
        f"?secret={RFC_SECRET_B32}&issuer=Spoolwarden%20Hub&algorithm=SHA1&digits=6&period=30"
    )
