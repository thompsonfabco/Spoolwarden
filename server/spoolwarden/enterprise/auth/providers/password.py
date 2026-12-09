"""Built-in local password AuthenticatorProvider (OWASP PHC scrypt; helper-verified)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .. import helper_client, password_hash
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
from . import in_helper_context, parse_credential_meta

_ALLOWED_PROOF_FIELDS = ("username", "password", "new_password")


def _clean_proof(proof: Any) -> dict[str, Any]:
    if not isinstance(proof, dict):
        return {}
    return {k: proof[k] for k in _ALLOWED_PROOF_FIELDS if k in proof}


def _hash_phc_scrypt(
    password: str,
    *,
    ln: int = password_hash.DEFAULT_LN,
    r: int = password_hash.DEFAULT_R,
    p: int = password_hash.DEFAULT_P,
) -> str:
    """Delegate PHC scrypt hashing to `enterprise.auth.password_hash`."""
    return password_hash.hash_password(password, ln=ln, r=r, p=p)


class PasswordProvider:
    """Local username + password first-factor provider."""

    id: str = "password"
    kind: Kind = Kind.KNOWLEDGE
    roles: frozenset[FactorRole] = frozenset({"first"})
    phishing_resistant: bool = False
    verifier: VerifierLocation = "helper"
    credential_type: str | None = "password"
    events: EventSpec = EventSpec(
        login_kind="auth.login",
        fail_kind="auth.login_failed",
        enrol_kind="auth.factor_enrolled",
        revoke_kind="auth.factor_revoked",
        fail_reasons=frozenset({"invalid_credentials", "account_disabled", "password_expired", "rate_limited"}),
        wrong_proof_reason="bad_password",
    )
    ui: UiDescriptor = UiDescriptor(
        label_key="ent_auth_provider_password_label",
        prompt_key="ent_auth_provider_password_prompt",
        input_kind="password",
        surfaces=frozenset({"hub", "api", "web_intake", "web_relay", "client_browser"}),
        fields=("username", "password"),
    )

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        _ = client
        toggles = (policy or {}).get("toggles") or {}
        if not toggles.get("local_accounts", True):
            return False
        if account is not None:
            return account.source == "local" and account.active
        return True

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
            data={"fields": list(self.ui.fields)},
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
        clean_proof = _clean_proof(proof)
        username = str(clean_proof.get("username") or (account.username if account is not None else "")).strip()
        password = str(clean_proof.get("password") or "")
        if in_helper_context():
            return self._verify_in_helper(account, password)
        if not password or (not username and (account is None or not account.id)):
            raise HelperRefused(401, "Invalid username or password", code="invalid_credentials")

        if not in_helper_context():
            fields: dict[str, Any] = {
                "pending_ref": pending.ref,
                "provider": self.id,
                "proof": {"username": username, "password": password},
                "client_ip": client.client_ip,
            }
            if username:
                fields["username"] = username
            if account is not None and account.id:
                fields["user_id"] = account.id
            reply = helper_client.call("enterprise_factor_verify", fields, client=client.client_ip)
            if not reply.get("verified"):
                raise HelperRefused(401, "Invalid username or password", code="invalid_credentials")
            return FactorResult(
                provider_id=self.id,
                kind=self.kind,
                amr=tuple(reply.get("amr") or ("pwd",)),
                phishing_resistant=bool(reply.get("phishing_resistant", False)),
                credential_id=reply.get("credential_id"),
                verified_by="helper",
                auth_time=datetime.now(timezone.utc),
                account_id=reply.get("user_id") or (account.id if account is not None else None),
                needs_rehash=bool(reply.get("needs_rehash", False)),
                username=str(reply.get("username") or username),
                display_name=str(account.display_name if account is not None else ""),
                email=str(account.email if account is not None else ""),
            )
        return self._verify_in_helper(account, password)

    def verify_ip_denied_dummy(
        self,
        pending: PendingSignIn,
        proof: dict[str, Any],
        policy: dict[str, Any],
        client: ClientContext,
    ) -> None:
        clean_proof = _clean_proof(proof)
        if not str(clean_proof.get("password") or ""):
            return
        try:
            self.verify(pending, None, {"username": "__admin_ip_denied_dummy__", "password": "dummy"}, policy, client)
        except Exception:
            pass

    def _verify_in_helper(self, account: AccountRef | None, password: str) -> FactorResult:
        """The root helper's password check, on the account the helper resolved (`None`: one it cannot verify, which
        costs the same scrypt work). It looks no account up by name; the helper's failure gate stands in front."""
        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo
        from ...store.repos import users as users_repo

        if not password:
            raise HelperRefused(400, "password is required", code="bad_request")
        st = get_store("helper")
        user = phc_row = None
        if account is not None and account.id and account.source == "local" and account.active:
            with st.read.helper() as tx:
                user = users_repo.get_by_id(tx, account.id)
                phc_row = (
                    creds_repo.get_password_phc(tx, user.id)
                    if (user is not None and user.source == "local" and user.active)
                    else None
                )

        if user is None or phc_row is None:
            password_hash.dummy_verify(password)
            raise HelperRefused(401, "Invalid username or password", code="invalid_credentials")

        cred_id, stored_phc, _changed_at = phc_row
        matched, needs_rehash = password_hash.verify_and_check_rehash(password, stored_phc)
        if not matched:
            raise HelperRefused(401, "Invalid username or password", code="invalid_credentials")

        if needs_rehash and st.write is not None:
            new_phc = password_hash.hash_password(password)
            with st.write.helper() as wtx:
                cred_id = creds_repo.set_password(wtx, user.id, new_phc, clear_must_change=False)

        return FactorResult(
            provider_id=self.id,
            kind=self.kind,
            amr=("pwd",),
            phishing_resistant=False,
            credential_id=cred_id,
            verified_by="helper",
            auth_time=datetime.now(timezone.utc),
            account_id=user.id,
            needs_rehash=needs_rehash,
            username=user.username,
            display_name=user.display_name,
            email=user.email,
        )

    def enrol_begin(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        policy: dict[str, Any],
    ) -> EnrolChallenge:
        _ = (ctx, policy)
        if account.source != "local":
            raise HelperRefused(400, "Local credentials are not allowed for non-local accounts", code="factor_not_applicable")
        return EnrolChallenge(
            provider_id=self.id,
            credential_id=None,
            data={"fields": ["password"]},
        )

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        policy: dict[str, Any],
    ) -> CredentialMeta:
        if account.source != "local":
            raise HelperRefused(400, "Local credentials are not allowed for non-local accounts", code="factor_not_applicable")
        clean_proof = _clean_proof(proof)
        new_password = str(clean_proof.get("password") or clean_proof.get("new_password") or "")
        if not new_password:
            raise HelperRefused(400, "Password is required", code="bad_request")

        if not in_helper_context():
            client_ip = str(ctx.get("client_ip") or (getattr(ctx.get("client"), "client_ip", "") if ctx.get("client") is not None else "") or "")
            reply = helper_client.call(
                "enterprise_factor_enrol_confirm",
                {
                    "provider": self.id,
                    "user_id": account.id,
                    "proof": {"password": new_password},
                },
                client=client_ip,
                enterprise_session=str(ctx.get("enterprise_session") or ""),
            )
            return parse_credential_meta(reply["credential"])

        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo

        pw_cfg = (policy or {}).get("password") or {}
        history_keep = max(0, int(pw_cfg.get("history_count", 5)))
        clear_must_change = bool(ctx.get("clear_must_change", True))

        st = get_store("helper")
        if st.write is None:
            raise HelperRefused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")

        with st.read.helper() as rtx:
            prior = creds_repo.get_password_history(rtx, account.id, limit=max(1, history_keep)) if history_keep else []
        for old_phc in prior:
            if password_hash.verify_password(new_password, old_phc):
                raise HelperRefused(400, "Password was used recently", code="bad_request")

        new_phc = password_hash.hash_password(new_password)
        with st.write.helper() as wtx:
            cred_id = creds_repo.set_password(
                wtx,
                account.id,
                new_phc,
                history_keep=history_keep,
                clear_must_change=clear_must_change,
            )
            metas = creds_repo.list_meta(wtx, account.id, cred_type="password", state="active")
        for meta in metas:
            if meta.id == cred_id:
                return meta
        now = datetime.now(timezone.utc)
        return CredentialMeta(
            id=cred_id,
            user_id=account.id,
            type="password",
            state="active",
            name="",
            created_at=now,
            changed_at=now,
            last_used_at=None,
            expires_at=None,
        )

    def revoke(self, account: AccountRef, credential_id: str, policy: dict[str, Any]) -> None:
        _ = (account, credential_id, policy)
        raise HelperRefused(409, "Password credential cannot be revoked directly", code="last_factor_required")
