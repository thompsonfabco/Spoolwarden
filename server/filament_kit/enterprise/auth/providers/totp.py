"""Built-in TOTP (RFC 6238) AuthenticatorProvider (local accounts only; helper-verified)."""
from __future__ import annotations

import base64
import secrets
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
from . import get_revoke_context, in_helper_context, parse_credential_meta, parse_utc_datetime

_TOTP_ENC_PREFIX = "enc:v2:"
_ALLOWED_PROOF_FIELDS = ("code", "totp_code", "recovery_code")
# the code fields the root helper takes (the kit sends `code`; older callers name it otherwise)
_HELPER_CODE_FIELDS = ("code", "mfa_code", "totp", "totp_code", "recovery_code")
_WRONG_CODE = "invalid MFA code"
_NO_ROOT_FACTOR = ("the Hub holds no second factor for this account: enrol the authenticator again to reach root "
                   "operations")


def _clean_proof(proof: Any, *, extra: tuple[str, ...] = ()) -> dict[str, Any]:
    if not isinstance(proof, dict):
        return {}
    allowed = (*_ALLOWED_PROOF_FIELDS, *extra)
    return {k: proof[k] for k in allowed if k in proof}


def _encrypt_totp_seed(user_id: str, secret_b32: str, credential_id: str = "") -> str:
    """Encrypt a TOTP seed under the root-only MFA key (`enc:v2:<base64>`, AES-256-GCM)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from ... import root_mfa

    key = root_mfa._key(create=True)
    nonce = secrets.token_bytes(12)
    aad = f"sw:totp:{credential_id}:{user_id}".encode("utf-8") if credential_id else f"sw:totp:{user_id}".encode("utf-8")
    ct = AESGCM(key).encrypt(nonce, secret_b32.encode("utf-8"), aad)
    return _TOTP_ENC_PREFIX + base64.b64encode(nonce + ct).decode("ascii")


def _decrypt_totp_seed(user_id: str, seed_enc: str, credential_id: str = "") -> str:
    """Decrypt a stored `enc:v2:` (or legacy `rk1:` / `enc:v1:`) TOTP seed."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from ... import root_mfa, secrets_store

    if not isinstance(seed_enc, str) or not seed_enc:
        raise ValueError("Empty TOTP seed ciphertext")
    if seed_enc.startswith(_TOTP_ENC_PREFIX):
        raw = base64.b64decode(seed_enc[len(_TOTP_ENC_PREFIX) :], validate=True)
        if len(raw) < 28:
            raise ValueError("Truncated TOTP seed ciphertext")
        nonce, ct = raw[:12], raw[12:]
        key = root_mfa._key(create=False)
        aads = []
        if credential_id:
            aads.append(f"sw:totp:{credential_id}:{user_id}".encode("utf-8"))
        aads.append(f"sw:totp:{user_id}".encode("utf-8"))
        for aad in aads:
            try:
                return AESGCM(key).decrypt(nonce, ct, aad).decode("utf-8")
            except InvalidTag:
                continue
        raise ValueError("Failed to decrypt TOTP seed")
    if seed_enc.startswith("rk1:"):
        raw = base64.b64decode(seed_enc[4:], validate=True)
        nonce, ct = raw[:12], raw[12:]
        key = root_mfa._key(create=False)
        return AESGCM(key).decrypt(nonce, ct, f"root-mfa:{user_id}".encode("utf-8")).decode("utf-8")
    return secrets_store.decrypt_secret(f"mfa:{user_id}", seed_enc)


class TotpProvider:
    """RFC 6238 TOTP second-factor provider for local accounts (M0 EventSpec parity)."""

    id: str = "totp"
    kind: Kind = Kind.POSSESSION
    roles: frozenset[FactorRole] = frozenset({"second"})
    phishing_resistant: bool = False
    verifier: VerifierLocation = "helper"
    credential_type: str | None = "totp"
    events: EventSpec = EventSpec(
        login_kind="auth.login",
        fail_kind="auth.mfa_failed",
        enrol_kind="auth.mfa_enrolled",
        revoke_kind="auth.factor_revoked",
        fail_reasons=frozenset({"invalid_code", "replayed_code", "not_enrolled", "rate_limited"}),
        wrong_proof_reason="bad_code",
    )
    ui: UiDescriptor = UiDescriptor(
        label_key="ent_auth_provider_totp_label",
        prompt_key="ent_auth_provider_totp_prompt",
        input_kind="code",
        surfaces=frozenset({"hub", "api", "web_intake", "web_relay", "client_browser"}),
        fields=("code",),
    )

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        _ = (policy, client)
        if account is None:
            return False
        # Local accounts only; non-local directory/federated accounts carry no local second factors. Holding a TOTP
        # credential is not part of it: an account without one must be able to enrol its first; the engine checks
        # the credential before it offers or verifies the factor at sign-in.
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
            data={"digits": 6, "period": 30},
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
            raise HelperRefused(400, "TOTP is only applicable to active local accounts", code="factor_not_applicable")
        clean_proof = _clean_proof(proof)
        code = str(clean_proof.get("code") or clean_proof.get("totp_code") or "").strip()
        if not code:
            raise HelperRefused(401, "Verification code is required", code="invalid_credentials")

        if not in_helper_context():
            reply = helper_client.call(
                "enterprise_factor_verify",
                {
                    "pending_ref": pending.ref,
                    "provider": self.id,
                    "user_id": account.id,
                    "proof": {"code": code},
                    "client_ip": client.client_ip,
                },
                client=client.client_ip,
            )
            if not reply.get("verified"):
                raise HelperRefused(401, "Invalid verification code", code="invalid_credentials")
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
        """The root helper's TOTP check, on the account the helper resolved (`None`: one it cannot verify). The
        helper's failure gate stands in front; a seed that cannot be opened is `FactorSecretUnusable`."""
        from ... import mfa, root_mfa
        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo
        from ..types import FactorSecretUnusable

        raw = proof if isinstance(proof, dict) else {}
        code = next((raw[k] for k in _HELPER_CODE_FIELDS if raw.get(k)), "")
        if not isinstance(code, str) or not code.strip():
            raise HelperRefused(400, "code is required", code="bad_request")
        if account is None or account.source != "local" or not account.active:
            raise HelperRefused(401, _WRONG_CODE, code="invalid_credentials")
        st = get_store("helper")
        if st.write is None:
            raise HelperRefused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")
        with st.write.helper() as tx:
            row = creds_repo.get_totp_for_update(tx, account.id)
            if row is None:
                raise HelperRefused(400, _NO_ROOT_FACTOR, code="factor_not_applicable")
            credential_id, seed_enc, last_step = row
            try:
                if credential_id:
                    secret_b32 = root_mfa.decrypt_seed(account.id, seed_enc, credential_id=credential_id)
                else:
                    secret_b32 = root_mfa.decrypt_seed(account.id, seed_enc)
            except root_mfa.RootMfaError as exc:
                raise FactorSecretUnusable(_WRONG_CODE, detail=str(exc)) from None
            ok, matched_step = mfa.verify_totp(secret_b32, code.strip(), last_step=last_step)
            if not ok:
                raise HelperRefused(401, _WRONG_CODE, code="invalid_credentials")
            creds_repo.update_totp_step(tx, credential_id, matched_step)
            return FactorResult(
                provider_id=self.id,
                kind=self.kind,
                amr=("otp",),
                phishing_resistant=False,
                credential_id=credential_id,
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
        _ = policy
        if account.source != "local":
            raise HelperRefused(400, "TOTP enrolment is only allowed for local accounts", code="factor_not_applicable")

        ctx_map = ctx if isinstance(ctx, dict) else {}
        req_fallback = ctx_map.get("req") if isinstance(ctx_map.get("req"), dict) else {}
        name = str(ctx_map.get("name") if "name" in ctx_map else (req_fallback.get("name") or ""))[:64]
        enrol_code = str(ctx_map.get("enrol_code") if "enrol_code" in ctx_map else (req_fallback.get("enrol_code") or "")).strip()
        step_up_proof = (
            ctx_map.get("step_up_proof")
            if ctx_map.get("step_up_proof") is not None
            else req_fallback.get("step_up_proof")
        )
        if step_up_proof is None:
            current_code = ctx_map.get("current_code") or req_fallback.get("current_code")
            if current_code:
                step_up_proof = {"current_code": str(current_code)}
        client_ip = str(
            ctx_map.get("client_ip")
            or (getattr(ctx_map.get("client"), "client_ip", "") if ctx_map.get("client") is not None else "")
            or ""
        )
        enterprise_session = str(ctx_map.get("enterprise_session") or req_fallback.get("enterprise_session") or "")

        if not in_helper_context():
            fields: dict[str, Any] = {
                "provider": self.id,
                "user_id": account.id,
                "name": name,
            }
            if enrol_code:
                fields["enrol_code"] = enrol_code
            if step_up_proof is not None:
                fields["step_up_proof"] = step_up_proof
            reply = helper_client.call(
                "enterprise_factor_enrol_begin",
                fields,
                client=client_ip,
                enterprise_session=enterprise_session,
            )
            return EnrolChallenge(
                provider_id=self.id,
                credential_id=reply.get("credential_id"),
                data=dict(reply.get("data") or {}),
                expires_at=parse_utc_datetime(reply.get("expires_at")),
            )

        from ... import mfa
        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo

        secret_b32 = mfa.generate_totp_secret()
        uri = mfa.provisioning_uri(secret_b32, account.username)
        svg = mfa.qr_svg(uri)
        seed_enc = _encrypt_totp_seed(account.id, secret_b32)

        st = get_store("helper")
        if st.write is None:
            raise HelperRefused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")
        with st.write.helper() as tx:
            cred_id, expires_at = creds_repo.begin_pending_totp(tx, account.id, seed_enc, name=name, ttl_s=600)
            bound_enc = _encrypt_totp_seed(account.id, secret_b32, cred_id)
            creds_repo.update_pending_totp_seed(tx, cred_id, bound_enc)
        return EnrolChallenge(
            provider_id=self.id,
            credential_id=cred_id,
            data={"secret": secret_b32, "uri": uri, "qr_svg": svg},
            expires_at=expires_at,
        )

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        policy: dict[str, Any],
    ) -> CredentialMeta:
        _ = policy
        if account.source != "local":
            raise HelperRefused(400, "TOTP enrolment is only allowed for local accounts", code="factor_not_applicable")
        clean_proof = _clean_proof(proof, extra=("credential_id",))
        code = str(clean_proof.get("code") or clean_proof.get("totp_code") or "").strip()
        cred_id = str(clean_proof.get("credential_id") or ctx.get("credential_id") or "").strip()
        if not code:
            raise HelperRefused(400, "Verification code is required", code="bad_request")

        if not in_helper_context():
            client_ip = str(
                ctx.get("client_ip")
                or (getattr(ctx.get("client"), "client_ip", "") if ctx.get("client") is not None else "")
                or ""
            )
            reply = helper_client.call(
                "enterprise_factor_enrol_confirm",
                {
                    "provider": self.id,
                    "user_id": account.id,
                    "credential_id": cred_id or None,
                    "proof": {"code": code},
                    "session_id": str(ctx.get("session_id") or ""),
                },
                client=client_ip,
                enterprise_session=str(ctx.get("enterprise_session") or ""),
            )
            return parse_credential_meta(reply["credential"])

        from ... import mfa
        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo

        st = get_store("helper")
        if st.write is None:
            raise HelperRefused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")

        with st.write.helper() as tx:
            row = creds_repo.get_pending_totp(tx, account.id, credential_id=cred_id or None)
            if row is None:
                raise HelperRefused(400, "No active pending TOTP enrolment found", code="bad_request")
            target_cred_id, seed_enc = str(row[0]), str(row[1])
            try:
                secret_b32 = _decrypt_totp_seed(account.id, seed_enc, target_cred_id)
            except Exception as exc:
                raise HelperRefused(503, f"Unable to decrypt pending TOTP seed: {exc}", code="ent_db_unavailable") from exc
            ok, matched_step = mfa.verify_totp(secret_b32, code, last_step=0)
            if not ok:
                raise HelperRefused(401, "Invalid verification code", code="invalid_credentials")
            plain_codes, recovery_hashes = mfa.generate_recovery_codes()
            totp_meta, _rec_id = creds_repo.confirm_pending_totp(
                tx,
                account.id,
                target_cred_id,
                matched_step,
                recovery_hashes,
            )
        if isinstance(ctx, dict):
            ctx["recovery_codes"] = plain_codes
        return totp_meta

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
            raise HelperRefused(400, "TOTP is only applicable to local accounts", code="factor_not_applicable")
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
            if creds_repo.second_factor_required(tx, account.id):
                active_creds = creds_repo.list_meta(tx, account.id, state="active")
                remaining_second = [
                    c
                    for c in active_creds
                    if c.id != credential_id and c.type not in ("password", "recovery_codes")
                ]
                if not remaining_second:
                    raise HelperRefused(
                        409,
                        "Cannot revoke the last required second factor",
                        code="last_factor_required",
                    )
            revoked = creds_repo.revoke_credential(tx, account.id, credential_id)
            if not revoked:
                raise HelperRefused(404, "Credential not found", code="not_found")
