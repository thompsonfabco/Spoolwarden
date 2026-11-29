"""Built-in single-use recovery code AuthenticatorProvider (local accounts only; helper-verified)."""
from __future__ import annotations

import hashlib
import hmac
import re
from datetime import datetime, timezone
from typing import Any

from .. import helper_client
from ..helper_client import HelperRefused
from ..pending import PendingSignIn
from ..types import (
    AccountRef,
    Challenge,
    ClientContext,
    CredentialMeta,
    EnrolChallenge,
    EventSpec,
    FactorResult,
    FactorRole,
    Kind,
    UiDescriptor,
    VerifierLocation,
)
from . import in_helper_context

_RECOVERY_CLEAN_RE = re.compile(r"[\s-]+")
_HELPER_ATTEMPT_WINDOW_S = 300
_HELPER_ATTEMPT_MAX = 10


def _normalize_recovery_code(code: str) -> str:
    return _RECOVERY_CLEAN_RE.sub("", str(code or "")).upper()


def _matches_salted_recovery_hash(norm_code: str, stored_hash: str) -> bool:
    """Verify `norm_code` strictly against `$s1$<salt>$<sha256>` (no legacy unsalted branch)."""
    if not norm_code or not isinstance(stored_hash, str) or not stored_hash.startswith("$s1$"):
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or not parts[2] or not parts[3]:
        return False
    salt = parts[2]
    digest = hashlib.sha256(f"{salt}:{norm_code}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(stored_hash, f"$s1${salt}${digest}")


class RecoveryProvider:
    """Single-use recovery code second-factor provider for local accounts (M0 EventSpec parity)."""

    id: str = "recovery"
    kind: Kind = Kind.POSSESSION
    roles: frozenset[FactorRole] = frozenset({"second"})
    phishing_resistant: bool = False
    verifier: VerifierLocation = "helper"
    credential_type: str | None = "recovery_codes"
    events: EventSpec = EventSpec(
        login_kind="auth.login",
        fail_kind="auth.mfa_failed",
        enrol_kind="auth.mfa_enrolled",
        revoke_kind="auth.factor_revoked",
        fail_reasons=frozenset({"invalid_code", "not_enrolled", "rate_limited"}),
    )
    ui: UiDescriptor = UiDescriptor(
        label_key="ent_auth_provider_recovery_label",
        prompt_key="ent_auth_provider_recovery_prompt",
        input_kind="code",
        surfaces=frozenset({"hub", "api", "web_intake", "web_relay", "client_browser"}),
        fields=("recovery_code",),
    )

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        _ = (policy, client)
        if account is None:
            return False
        # R10: local accounts only; LDAP/SAML/OIDC carry no local second factors.
        return account.source == "local" and account.active and "recovery_codes" in account.credential_types

    def begin(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        policy: dict[str, Any],
        client: ClientContext,
    ) -> Challenge:
        _ = (account, policy, client)
        return Challenge(
            provider_id=self.id,
            input_kind=self.ui.input_kind,
            data={"format": "XXXX-XXXX-XXXX-XXXX"},
            expires_at=pending.expires_at,
        )

    def verify(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        proof: dict[str, Any],
        policy: dict[str, Any],
        client: ClientContext,
    ) -> FactorResult:
        _ = policy
        if account is None or account.source != "local" or not account.active:
            raise HelperRefused(
                400,
                "Recovery codes are only applicable to active local accounts",
                code="factor_not_applicable",
            )
        code = str(proof.get("recovery_code") or proof.get("code") or "").strip()
        if not code:
            raise HelperRefused(401, "Recovery code is required", code="invalid_credentials")

        if not in_helper_context(proof):
            reply = helper_client.call(
                "enterprise_factor_verify",
                {
                    "pending_ref": pending.ref,
                    "provider": self.id,
                    "user_id": account.id,
                    "proof": {"recovery_code": code},
                    "client_ip": client.client_ip,
                },
                client=client.client_ip,
            )
            if not reply.get("verified"):
                raise HelperRefused(401, "Invalid recovery code", code="invalid_credentials")
            return FactorResult(
                provider_id=self.id,
                kind=self.kind,
                amr=tuple(reply.get("amr") or ("otp",)),
                phishing_resistant=False,
                credential_id=reply.get("credential_id"),
                verified_by="helper",
                auth_time=datetime.now(timezone.utc),
                account_id=reply.get("user_id") or account.id,
            )

        return self._verify_in_helper(account, code, proof)

    def _verify_in_helper(self, account: AccountRef, code: str, proof: dict[str, Any]) -> FactorResult:
        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo

        norm_code = _normalize_recovery_code(code)

        def _run(tx: Any) -> FactorResult:
            attempt_id, _recent = creds_repo.helper_attempt_reserve(
                tx, account.id, _HELPER_ATTEMPT_WINDOW_S, _HELPER_ATTEMPT_MAX
            )
            if attempt_id is None:
                raise HelperRefused(
                    429,
                    "Too many verification attempts",
                    code="rate_limited",
                    extra={"wait_s": 60},
                )
            cred_id = creds_repo.consume_recovery_code(
                tx,
                account.id,
                lambda stored_hash: _matches_salted_recovery_hash(norm_code, stored_hash),
            )
            if cred_id is None:
                raise HelperRefused(401, "Invalid recovery code", code="invalid_credentials")
            creds_repo.helper_attempt_refund(tx, attempt_id)
            return FactorResult(
                provider_id=self.id,
                kind=self.kind,
                amr=("otp",),
                phishing_resistant=False,
                credential_id=cred_id,
                verified_by="helper",
                auth_time=datetime.now(timezone.utc),
                account_id=account.id,
            )

        injected_tx = proof.get("_helper_tx")
        if injected_tx is not None:
            return _run(injected_tx)

        st = get_store("helper")
        if st.write is None:
            raise HelperRefused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")
        with st.write.helper() as tx:
            return _run(tx)

    def enrol_begin(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        policy: dict[str, Any],
    ) -> EnrolChallenge:
        _ = (ctx, policy)
        if account.source != "local":
            raise HelperRefused(
                400,
                "Recovery codes are only applicable to local accounts",
                code="factor_not_applicable",
            )
        raise HelperRefused(
            400,
            "Recovery codes are issued during second-factor enrolment",
            code="factor_not_applicable",
        )

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        policy: dict[str, Any],
    ) -> CredentialMeta:
        _ = (ctx, proof, policy)
        if account.source != "local":
            raise HelperRefused(
                400,
                "Recovery codes are only applicable to local accounts",
                code="factor_not_applicable",
            )
        raise HelperRefused(
            400,
            "Recovery codes are issued during second-factor enrolment",
            code="factor_not_applicable",
        )

    def revoke(self, account: AccountRef, credential_id: str, policy: dict[str, Any]) -> None:
        _ = policy
        if account.source != "local":
            raise HelperRefused(
                400,
                "Recovery codes are only applicable to local accounts",
                code="factor_not_applicable",
            )
        if not in_helper_context():
            helper_client.call(
                "enterprise_factor_revoke",
                {"user_id": account.id, "credential_id": credential_id},
            )
            return

        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo

        st = get_store("helper")
        if st.write is None:
            raise HelperRefused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")
        with st.write.helper() as tx:
            revoked = creds_repo.revoke_credential(tx, account.id, credential_id)
            if not revoked:
                raise HelperRefused(404, "Credential not found", code="not_found")
