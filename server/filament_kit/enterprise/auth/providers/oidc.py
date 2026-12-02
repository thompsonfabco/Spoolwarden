"""Built-in OpenID Connect (OIDC) AuthenticatorProvider (kit-verified via PyJWT; no local second factors)."""
from __future__ import annotations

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


class OidcProvider:
    """OpenID Connect federated first-factor provider."""

    id: str = "oidc"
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
        fail_reasons=frozenset({"invalid_token", "invalid_state", "admins_local_only", "jit_disabled", "pending_limit"}),
    )
    ui: UiDescriptor = UiDescriptor(
        label_key="ent_auth_provider_oidc_label",
        prompt_key="ent_auth_provider_oidc_prompt",
        input_kind="redirect",
        surfaces=frozenset({"hub", "client_browser"}),
        fields=("code", "state"),
        challenge_first=True,
    )

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        if client.surface not in self.ui.surfaces:
            return False
        toggles = (policy or {}).get("toggles") or {}
        if not toggles.get("oidc_sso"):
            return False
        oidc_cfg = (policy or {}).get("oidc") or {}
        if not str(oidc_cfg.get("client_id") or "").strip():
            return False
        if not (str(oidc_cfg.get("issuer_url") or "").strip() or str(oidc_cfg.get("authorization_endpoint") or "").strip()):
            return False
        if account is not None:
            return account.source == "oidc" and account.active
        return True

    def begin(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        policy: dict[str, Any],
        client: ClientContext,
    ) -> Challenge:
        _ = account
        from ... import oidc_auth

        oidc_cfg = (policy or {}).get("oidc") or {}
        _, ca_pem = oidc_auth.get_oidc_secrets()
        # the provider answers the Hub's own callback only: a client's PKCE redirect is never the IdP's redirect
        redirect_uri = str(oidc_cfg.get("redirect_uri") or "").strip()
        try:
            auth_url, meta = oidc_auth.build_auth_url(
                oidc_cfg,
                redirect_uri,
                ca_pem=ca_pem,
                client=client.client_ip,
                pending_ref=pending.ref_hash,
            )
        except oidc_auth.PendingLimit as exc:
            raise FactorError(
                str(exc),
                code="pending_limit",
                reason="pending_limit",
                http_status=429,
            ) from exc
        except oidc_auth.OidcError as exc:
            raise FactorError(
                str(exc),
                code="invalid_state",
                reason="invalid_state",
                http_status=400,
            ) from exc
        return Challenge(
            provider_id=self.id,
            input_kind=self.ui.input_kind,
            data={"redirect_url": auth_url, "state": meta["state"]},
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
        _ = client
        from ... import oidc_auth
        from ...store import get as get_store
        from ...store.errors import ConstraintViolation, PermissionDenied
        from ...store.repos import users as users_repo

        proof_map = proof if isinstance(proof, dict) else {}
        oidc_cfg = (policy or {}).get("oidc") or {}
        code = str(proof_map.get("code") or "").strip()
        state = str(proof_map.get("state") or "").strip()
        if not code or not state:
            raise FactorError(
                "Missing OIDC authorization code or state",
                code="invalid_state",
                reason="invalid_state",
                http_status=401,
            )

        client_secret, ca_pem = oidc_auth.get_oidc_secrets()
        try:
            info = oidc_auth.exchange_and_verify(
                code,
                state,
                oidc_cfg,
                client_secret=client_secret,
                redirect_uri=str(oidc_cfg.get("redirect_uri") or "").strip(),
                ca_pem=ca_pem,
                pending_ref=pending.ref_hash,
            )
        except oidc_auth.PendingLimit as exc:
            raise FactorError(
                str(exc),
                code="pending_limit",
                reason="pending_limit",
                http_status=429,
            ) from exc
        except oidc_auth.OidcError as exc:
            reason = "invalid_state" if "state" in str(exc).lower() else "invalid_token"
            raise FactorError(
                str(exc),
                code=reason,
                reason=reason,
                http_status=401,
            ) from exc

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
                        source="oidc",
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
                    err_code = "jit_disabled"
                elif "disabled" in msg:
                    err_code = "account_disabled"
                else:
                    err_code = "forbidden"
                raise FactorError(str(exc), code=err_code, reason=err_code, http_status=403) from exc
            except ConstraintViolation as exc:
                raise FactorError(
                    str(exc),
                    code="invalid_token",
                    reason="invalid_token",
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
            oidc_sid=str(info.get("sid") or ""),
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
        raise HelperRefused(400, "OIDC accounts do not support local credentials", code="factor_not_applicable")

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        policy: dict[str, Any],
    ) -> CredentialMeta:
        _ = (account, ctx, proof, policy)
        raise HelperRefused(400, "OIDC accounts do not support local credentials", code="factor_not_applicable")

    def revoke(self, account: AccountRef, credential_id: str, policy: dict[str, Any]) -> None:
        _ = (account, credential_id, policy)
        raise HelperRefused(400, "OIDC accounts do not support local credentials", code="factor_not_applicable")
