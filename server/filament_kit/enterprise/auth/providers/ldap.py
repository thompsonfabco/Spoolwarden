"""Built-in LDAP / Active Directory AuthenticatorProvider (kit-verified; no local factors per R10)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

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


class LdapProvider:
    """LDAP / Active Directory first-factor provider (`amr=('pwd',)`; carries no local second factors)."""

    id: str = "ldap"
    kind: Kind = Kind.KNOWLEDGE
    roles: frozenset[FactorRole] = frozenset({"first"})
    phishing_resistant: bool = False
    verifier: VerifierLocation = "kit"
    credential_type: str | None = None
    events: EventSpec = EventSpec(
        login_kind="auth.login",
        fail_kind="auth.login_failed",
        enrol_kind="auth.factor_enrolled",
        revoke_kind="auth.factor_revoked",
        fail_reasons=frozenset(
            {"invalid_credentials", "directory_error", "admins_local_only", "jit_disabled", "rate_limited"}
        ),
    )
    ui: UiDescriptor = UiDescriptor(
        label_key="ent_auth_provider_ldap_label",
        prompt_key="ent_auth_provider_ldap_prompt",
        input_kind="password",
        surfaces=frozenset({"hub", "api", "web_intake", "web_relay", "client_browser"}),
        fields=("username", "password"),
    )

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        _ = client
        toggles = (policy or {}).get("toggles") or {}
        if not toggles.get("ldap_sso"):
            return False
        ldap_cfg = (policy or {}).get("ldap") or {}
        if not str(ldap_cfg.get("url") or "").strip():
            return False
        if account is not None:
            return account.source == "ldap" and account.active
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
        _ = (pending, client)
        from ... import ldap_auth
        from ...store import get as get_store
        from ...store.repos import users as users_repo

        username = str(proof.get("username") or (account.username if account is not None else "")).strip()
        password = str(proof.get("password") or "")
        ldap_cfg = (policy or {}).get("ldap") or {}

        if "bind_pw" in proof or "ca_pem" in proof:
            bind_pw = str(proof.get("bind_pw") or "")
            ca_pem = str(proof.get("ca_pem") or "")
        else:
            bind_pw, ca_pem = ldap_auth.get_ldap_secrets()

        info = ldap_auth.authenticate_ldap(
            username,
            password,
            ldap_cfg,
            bind_pw=bind_pw,
            ca_pem=ca_pem,
            before_bind=proof.get("before_bind"),
        )
        groups = tuple(info.get("groups") or ())
        issuer = str(info.get("issuer") or "")
        subject = str(info.get("subject") or "")

        account_id: str | None = account.id if account is not None else None
        if not proof.get("_skip_upsert"):
            st = get_store("service")
            if st.write is not None:
                with st.write.task("signin") as tx:
                    upserted = users_repo.upsert_federated(
                        tx,
                        source="ldap",
                        issuer=issuer,
                        subject=subject,
                        username=str(info.get("username") or username),
                        display_name=str(info.get("display_name") or ""),
                        email=str(info.get("email") or ""),
                        groups=groups,
                    )
                    account_id = upserted.user_id

        return FactorResult(
            provider_id=self.id,
            kind=self.kind,
            amr=("pwd",),
            phishing_resistant=False,
            credential_id=None,
            verified_by="kit",
            auth_time=datetime.now(timezone.utc),
            account_id=account_id,
            external_issuer=issuer,
            external_subject=subject,
            groups=groups,
        )

    def enrol_begin(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        policy: dict[str, Any],
    ) -> EnrolChallenge:
        _ = (account, ctx, policy)
        raise HelperRefused(400, "LDAP accounts do not support local credentials", code="factor_not_applicable")

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        policy: dict[str, Any],
    ) -> CredentialMeta:
        _ = (account, ctx, proof, policy)
        raise HelperRefused(400, "LDAP accounts do not support local credentials", code="factor_not_applicable")

    def revoke(self, account: AccountRef, credential_id: str, policy: dict[str, Any]) -> None:
        _ = (account, credential_id, policy)
        raise HelperRefused(400, "LDAP accounts do not support local credentials", code="factor_not_applicable")
