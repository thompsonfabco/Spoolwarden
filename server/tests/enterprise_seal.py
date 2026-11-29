"""Test helper: the second sign-in step the root helper itself checks (I15, DECISIONS E11). No session is sealed on a
password alone, so a test that needs a sealed session gives its account a factor root holds, enrolled as the helper's
own enrolment makes it, and passes a code from it to the helper after the password step."""
from __future__ import annotations

from filament_kit import setup_helper
from filament_kit.enterprise import mfa, root_mfa

_FACTORS: dict[str, tuple[str, list[str]]] = {}


def root_factor(user_id: str) -> tuple[str, list[str]]:
    """The account's root-held factor (seed, unused recovery codes); enrolled on first use."""
    known = _FACTORS.get(user_id)
    if known is None or not root_mfa.enrolled(user_id):
        secret, codes = root_mfa.begin(user_id)
        assert root_mfa.confirm(user_id, mfa.totp_code(secret))
        known = _FACTORS[user_id] = (secret, list(codes))
    return known


def second_step(user_id: str) -> None:
    """What the kit's MFA step asks the helper after the password step (a fresh recovery code: never a replay)."""
    _, codes = root_factor(user_id)
    r = setup_helper.handle({"op": "enterprise_auth_mfa", "user_id": user_id, "mfa_code": codes.pop(),
                             "client": "loopback"})
    assert r.get("ok"), r
