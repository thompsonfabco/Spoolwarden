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
from . import get_revoke_context, in_helper_context

_RECOVERY_CLEAN_RE = re.compile(r"[\s-]+")
_ALLOWED_PROOF_FIELDS = ("code", "totp_code", "recovery_code")
# the code fields the root helper takes (the kit sends `recovery_code`; older callers name it otherwise)
_HELPER_CODE_FIELDS = ("code", "mfa_code", "totp", "totp_code", "recovery_code")
_WRONG_CODE = "invalid recovery code"


def _clean_proof(proof: Any) -> dict[str, Any]:
    if not isinstance(proof, dict):
        return {}
    return {k: proof[k] for k in _ALLOWED_PROOF_FIELDS if k in proof}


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
        wrong_proof_reason="bad_code",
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
        # Local accounts only; non-local directory/federated accounts carry no local second factors. Holding codes is
        # not part of it (an account without any must be able to get its first set); the engine checks the
        # credential before it offers or verifies the factor at sign-in.
        return account.source == "local" and account.active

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
        if in_helper_context():
            return self._verify_in_helper(account, proof)
        if account is None or account.source != "local" or not account.active:
            raise HelperRefused(
                400,
                "Recovery codes are only applicable to active local accounts",
                code="factor_not_applicable",
            )
        clean_proof = _clean_proof(proof)
        code = str(
            clean_proof.get("recovery_code")
            or clean_proof.get("code")
            or clean_proof.get("totp_code")
            or ""
        ).strip()
        if not code:
            raise HelperRefused(401, "Recovery code is required", code="invalid_credentials")

        if not in_helper_context():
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

        return self._verify_in_helper(account, proof)

    def _verify_in_helper(self, account: AccountRef | None, proof: dict[str, Any]) -> FactorResult:
        """The root helper's recovery-code check, on the account the helper resolved (`None`: one it cannot verify);
        a matching code is spent. The helper's failure gate stands in front."""
        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo

        raw = proof if isinstance(proof, dict) else {}
        code = next((raw[k] for k in _HELPER_CODE_FIELDS if raw.get(k)), "")
        if not isinstance(code, str) or not code.strip():
            raise HelperRefused(400, "code is required", code="bad_request")
        if account is None or account.source != "local" or not account.active:
            raise HelperRefused(401, _WRONG_CODE, code="invalid_credentials")
        norm_code = _normalize_recovery_code(code)

        st = get_store("helper")
        if st.write is None:
            raise HelperRefused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")
        with st.write.helper() as tx:
            cred_id = creds_repo.consume_recovery_code(
                tx,
                account.id,
                lambda stored_hash: _matches_salted_recovery_hash(norm_code, stored_hash),
            )
            if cred_id is None:
                raise HelperRefused(401, _WRONG_CODE, code="invalid_credentials")
            return FactorResult(
                provider_id=self.id,
                kind=self.kind,
                amr=("recovery",),
                phishing_resistant=False,
                credential_id=cred_id,
                verified_by="helper",
                auth_time=datetime.now(timezone.utc),
                account_id=account.id,
            )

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

    def revoke(
        self,
        account: AccountRef,
        credential_id: str,
        policy: dict[str, Any],
        *,
        enterprise_session: str = "",
        step_up_proof: dict[str, Any] | None = None,
        client_ip: str = "",
    ) -> None:
        _ = policy
        if account.source != "local":
            raise HelperRefused(
                400,
                "Recovery codes are only applicable to local accounts",
                code="factor_not_applicable",
            )
        if not in_helper_context():
            rctx = get_revoke_context()
            sess = str(enterprise_session or rctx.get("enterprise_session") or "")
            proof = step_up_proof if step_up_proof is not None else rctx.get("step_up_proof")
            cip = str(client_ip or rctx.get("client_ip") or "")
            fields: dict[str, Any] = {"user_id": account.id, "credential_id": credential_id}
            if isinstance(proof, dict):
                fields["step_up_proof"] = proof
            helper_client.call(
                "enterprise_factor_revoke",
                fields,
                client=cip,
                enterprise_session=sess,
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
