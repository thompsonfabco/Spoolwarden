"""Built-in SAML 2.0 AuthenticatorProvider (kit-verified; no local second factors)."""
from __future__ import annotations

import hmac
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
    FactorError,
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
        challenge_first=True,
    )

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        if client.surface not in self.ui.surfaces:
            return False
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
        try:
            redirect_url, req_id = saml_auth.build_authn_request(
                saml_cfg,
                relay_state=saml_auth.relay_state_for(pending.ref),
                client=client.client_ip,
                request_id=saml_auth.request_id_for(pending.ref),
            )
        except saml_auth.PendingLimit as exc:
            raise FactorError(
                str(exc),
                code="pending_limit",
                reason="pending_limit",
                http_status=429,
            ) from exc
        except saml_auth.SamlError as exc:
            raise FactorError(
                str(exc),
                code="invalid_assertion",
                reason="invalid_assertion",
                http_status=400,
            ) from exc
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
        from ... import oidc_auth, saml_auth
        from ...store import get as get_store
        from ...store.errors import ConstraintViolation, PermissionDenied
        from ...store.repos import users as users_repo

        _ = client
        proof_map = proof if isinstance(proof, dict) else {}
        # the request this pending sign-in sent, worked out on the server from the reference its client holds: a
        # response answers only that one, whoever presents it (nothing the client sends names the expected id)
        try:
            expected_request_id = saml_auth.request_id_for(pending.ref)
        except saml_auth.SamlError as exc:
            raise FactorError(
                "SAML request nonce missing",
                code="nonce_missing",
                reason="nonce_missing",
                http_status=401,
            ) from exc

        saml_cfg = (policy or {}).get("saml") or {}
        saml_response = str(proof_map.get("saml_response") or proof_map.get("SAMLResponse") or "").strip()
        if not saml_response:
            raise FactorError(
                "SAMLResponse is required",
                code="invalid_assertion",
                reason="invalid_assertion",
                http_status=401,
            )

        try:
            info = saml_auth.process_acs_response(saml_response, saml_cfg)
        except saml_auth.PendingLimit as exc:
            raise FactorError(
                str(exc),
                code="pending_limit",
                reason="pending_limit",
                http_status=429,
            ) from exc
        except saml_auth.SamlError as exc:
            reason = "replay" if "replay" in str(exc).lower() else "invalid_assertion"
            raise FactorError(
                str(exc),
                code=reason,
                reason=reason,
                http_status=401,
            ) from exc

        in_response_to = str(info.get("in_response_to") or "").strip()
        if not in_response_to or not hmac.compare_digest(expected_request_id, in_response_to):
            raise FactorError(
                "SAML InResponseTo does not match this sign-in",
                code="nonce_mismatch",
                reason="nonce_mismatch",
                http_status=401,
            )

        idp_amr = oidc_auth.filter_rfc8176_amr(info.get("idp_amr") or ())
        amr = ("fed", *idp_amr)
        idp_acr = str(info.get("idp_acr") or "").strip()[:256]
        # an answer that names no sign-in time never counts as a fresh sign-in
        auth_time = info.get("auth_time") or oidc_auth.no_auth_time()
        groups = tuple(info.get("groups") or ())
        issuer = str(info.get("issuer") or "")
        subject = str(info.get("subject") or "")
        verified_username = str(info.get("username") or subject).strip()
        verified_display_name = str(info.get("display_name") or "").strip()
        verified_email = str(info.get("email") or "").strip()

        account_id: str | None = account.id if account is not None else None
        st = get_store("service")
        if st.write is not None:
            try:
                with st.write.task("signin") as tx:
                    upserted = users_repo.upsert_federated(
                        tx,
                        source="saml",
                        issuer=issuer,
                        subject=subject,
                        username=verified_username,
                        display_name=verified_display_name,
                        email=verified_email,
                        groups=groups,
                    )
                    account_id = upserted.user_id
            except PermissionDenied as exc:
                msg = str(exc).lower()
                if "jit" in msg:
                    code = "jit_disabled"
                elif "disabled" in msg:
                    code = "account_disabled"
                else:
                    code = "forbidden"
                raise FactorError(str(exc), code=code, reason=code, http_status=403) from exc
            except ConstraintViolation as exc:
                raise FactorError(
                    str(exc),
                    code="invalid_assertion",
                    reason="invalid_assertion",
                    http_status=400,
                ) from exc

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
            username=verified_username,
            display_name=verified_display_name,
            email=verified_email,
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
