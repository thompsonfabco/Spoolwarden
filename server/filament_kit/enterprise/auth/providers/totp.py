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
from . import in_helper_context, parse_credential_meta, parse_utc_datetime

_TOTP_ENC_PREFIX = "enc:v2:"
_HELPER_ATTEMPT_WINDOW_S = 300
_HELPER_ATTEMPT_MAX = 10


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
        # R10: local accounts only; LDAP/SAML/OIDC carry no local second factors.
        return account.source == "local" and account.active and "totp" in account.credential_types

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
        if account is None or account.source != "local" or not account.active:
            raise HelperRefused(400, "TOTP is only applicable to active local accounts", code="factor_not_applicable")
        code = str(proof.get("code") or "").strip()
        if not code:
            raise HelperRefused(401, "Verification code is required", code="invalid_credentials")

        if not in_helper_context(proof):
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

        return self._verify_in_helper(account, code, proof)

    def _verify_in_helper(self, account: AccountRef, code: str, proof: dict[str, Any]) -> FactorResult:
        from ... import mfa
        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo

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
            row = creds_repo.get_totp_for_update(tx, account.id)
            if row is None:
                raise HelperRefused(401, "TOTP is not enrolled", code="invalid_credentials")
            credential_id, seed_enc, last_step = row
            try:
                secret_b32 = _decrypt_totp_seed(account.id, seed_enc, credential_id)
            except Exception as exc:
                raise HelperRefused(503, f"Unable to decrypt TOTP seed: {exc}", code="ent_db_unavailable") from exc
            ok, matched_step = mfa.verify_totp(secret_b32, code, last_step=last_step)
            if not ok:
                raise HelperRefused(401, "Invalid verification code", code="invalid_credentials")
            creds_repo.update_totp_step(tx, credential_id, matched_step)
            creds_repo.helper_attempt_refund(tx, attempt_id)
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
        _ = policy
        if account.source != "local":
            raise HelperRefused(400, "TOTP enrolment is only allowed for local accounts", code="factor_not_applicable")

        if not in_helper_context(ctx):
            fields: dict[str, Any] = {
                "provider": self.id,
                "user_id": account.id,
                "name": str(ctx.get("name") or ""),
            }
            if ctx.get("enrol_code"):
                fields["enrol_code"] = str(ctx["enrol_code"])
            if ctx.get("step_up_proof") is not None:
                fields["step_up_proof"] = ctx["step_up_proof"]
            reply = helper_client.call(
                "enterprise_factor_enrol_begin",
                fields,
                client=str(ctx.get("client_ip") or ""),
                enterprise_session=str(ctx.get("enterprise_session") or ""),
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
        name = str(ctx.get("name") or "")[:64]

        st = get_store("helper")
        if st.write is None:
            raise HelperRefused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")
        with st.write.helper() as tx:
            cred_id, expires_at = creds_repo.begin_pending_totp(tx, account.id, seed_enc, name=name, ttl_s=600)
            bound_enc = _encrypt_totp_seed(account.id, secret_b32, cred_id)
            tx.cur.execute(
                "UPDATE identity.credential_totp SET seed_enc = %s WHERE credential_id = %s",
                (bound_enc, cred_id),
            )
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
        code = str(proof.get("code") or "").strip()
        cred_id = str(proof.get("credential_id") or ctx.get("credential_id") or "").strip()
        if not code:
            raise HelperRefused(400, "Verification code is required", code="bad_request")

        if not in_helper_context(ctx):
            reply = helper_client.call(
                "enterprise_factor_enrol_confirm",
                {
                    "provider": self.id,
                    "user_id": account.id,
                    "credential_id": cred_id or None,
                    "proof": {"code": code},
                    "session_id": str(ctx.get("session_id") or ""),
                },
                client=str(ctx.get("client_ip") or ""),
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
            if cred_id:
                tx.cur.execute(
                    "SELECT c.id, t.seed_enc FROM identity.credential c "
                    "JOIN identity.credential_totp t ON t.credential_id = c.id "
                    "WHERE c.user_id = %s AND c.id = %s AND c.type = 'totp' AND c.state = 'pending' "
                    "AND c.expires_at > now() FOR UPDATE",
                    (account.id, cred_id),
                )
            else:
                tx.cur.execute(
                    "SELECT c.id, t.seed_enc FROM identity.credential c "
                    "JOIN identity.credential_totp t ON t.credential_id = c.id "
                    "WHERE c.user_id = %s AND c.type = 'totp' AND c.state = 'pending' "
                    "AND c.expires_at > now() ORDER BY c.created_at DESC LIMIT 1 FOR UPDATE",
                    (account.id,),
                )
            row = tx.cur.fetchone()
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

    def revoke(self, account: AccountRef, credential_id: str, policy: dict[str, Any]) -> None:
        _ = policy
        if account.source != "local":
            raise HelperRefused(400, "TOTP is only applicable to local accounts", code="factor_not_applicable")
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
