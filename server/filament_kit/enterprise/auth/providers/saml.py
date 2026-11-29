"""Built-in SAML 2.0 AuthenticatorProvider (kit-verified; no local factors per R10)."""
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


class SamlProvider:
    """SAML 2.0 federated first-factor provider."""

    id: str = "saml"
    kind: Kind = Kind.FEDERATED
    roles: frozenset[FactorRole] = frozenset({"first"})
    phishing_resistant: bool = False
    verifier: VerifierLocation = "kit"
    credential_type: str | None = None
    events: EventSpec = EventSpec(
        login_kind="auth.login",
        fail_kind="auth.login_failed",
        enrol_kind="auth.factor_enrolled",
        revoke_kind="auth.factor_revoked",
        fail_reasons=frozenset({"invalid_assertion", "replay", "admins_local_only", "jit_disabled", "pending_limit"}),
    )
    ui: UiDescriptor = UiDescriptor(
        label_key="ent_auth_provider_saml_label",
        prompt_key="ent_auth_provider_saml_prompt",
        input_kind="redirect",
        surfaces=frozenset({"hub", "client_browser"}),
        fields=("SAMLResponse",),
    )

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        _ = client
        toggles = (policy or {}).get("toggles") or {}
        if not toggles.get("saml_sso"):
            return False
        saml_cfg = (policy or {}).get("saml") or {}
        if not str(saml_cfg.get("idp_sso_url") or "").strip():
            return False
        if not str(saml_cfg.get("sp_base_url") or "").strip():
            return False
        if account is not None:
            return account.source == "saml" and account.active
        return True

    def begin(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        policy: dict[str, Any],
        client: ClientContext,
    ) -> Challenge:
        _ = account
        from ... import saml_auth

        saml_cfg = (policy or {}).get("saml") or {}
        redirect_url, req_id = saml_auth.build_authn_request(
            saml_cfg,
            relay_state=pending.ref,
            client=client.client_ip,
        )
        return Challenge(
            provider_id=self.id,
            input_kind=self.ui.input_kind,
            data={"redirect_url": redirect_url, "request_id": req_id},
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
        from ... import oidc_auth, saml_auth
        from ...store import get as get_store
        from ...store.repos import users as users_repo

        saml_cfg = (policy or {}).get("saml") or {}
        saml_response = str(proof.get("saml_response") or proof.get("SAMLResponse") or "").strip()
        if not saml_response:
            raise saml_auth.SamlError("SAMLResponse is required")

        info = saml_auth.process_acs_response(saml_response, saml_cfg)
        idp_amr = oidc_auth.filter_rfc8176_amr(info.get("idp_amr") or ())
        amr = ("fed", *idp_amr)
        idp_acr = str(info.get("idp_acr") or "").strip()[:256]
        auth_time = info.get("auth_time") or datetime.now(timezone.utc)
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
                        source="saml",
                        issuer=issuer,
                        subject=subject,
                        username=str(info.get("username") or subject),
                        display_name=str(info.get("display_name") or ""),
                        email=str(info.get("email") or ""),
                        groups=groups,
                    )
                    account_id = upserted.user_id

        return FactorResult(
            provider_id=self.id,
            kind=self.kind,
            amr=amr,
            phishing_resistant=False,
            credential_id=None,
            verified_by="kit",
            auth_time=auth_time,
            account_id=account_id,
            external_issuer=issuer,
            external_subject=subject,
            groups=groups,
            idp_amr=idp_amr,
            idp_acr=idp_acr,
            saml_name_id=str(info.get("name_id") or subject),
            saml_session_index=str(info.get("session_index") or ""),
        )

    def enrol_begin(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        policy: dict[str, Any],
    ) -> EnrolChallenge:
        _ = (account, ctx, policy)
        raise HelperRefused(400, "SAML accounts do not support local credentials", code="factor_not_applicable")

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        policy: dict[str, Any],
    ) -> CredentialMeta:
        _ = (account, ctx, proof, policy)
        raise HelperRefused(400, "SAML accounts do not support local credentials", code="factor_not_applicable")

    def revoke(self, account: AccountRef, credential_id: str, policy: dict[str, Any]) -> None:
        _ = (account, credential_id, policy)
        raise HelperRefused(400, "SAML accounts do not support local credentials", code="factor_not_applicable")
