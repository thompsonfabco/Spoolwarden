"""Built-in LDAP / Active Directory AuthenticatorProvider (kit-verified; no local second factors)."""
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
    FactorError,
    FactorResult,
    FactorRole,
    Kind,
    UiDescriptor,
    VerifierLocation,
)


def _reserve_dn(
    user_dn: str, ldap_cfg: dict[str, Any], policy: dict[str, Any], client: ClientContext,
    account: AccountRef | None = None,
) -> tuple[str, Any]:
    """Count one try on the directory entry `user_dn` (`users.lockout_key_for_dn`) before its password is tried, as
    an administrator's tiers when the entry is an administrator's account. Refused while that entry is locked: the
    wrong-password answer. `account` is the directory account the engine found by the typed name; a `signin` task
    reads accounts only through `api.signin_account_lookup` (by id or name), so the entry's own row is looked up only
    when the name found none."""
    from ... import ldap_auth, users
    from ...store import get as get_store
    from ...store.repos import users as users_repo

    dn_key = users.lockout_key_for_dn(user_dn)
    with get_store("service").write.task("signin") as tx:
        acct_id, admin = None, False
        if (
            account is not None and account.source == "ldap"
            and (not account.subject or str(account.subject).strip().casefold() == user_dn.strip().casefold())
        ):
            acct_id, admin = account.id, bool(account.admin_class)
        else:
            rec = users_repo.get_by_federated(tx, "ldap", ldap_auth.server_identity(ldap_cfg), user_dn)
            if rec is not None:
                acct_id, admin = rec.id, bool(rec.admin_class)
        try:
            # an administrator's entry keeps its account's known addresses and devices (they are under its id)
            reservation = users.reserve_attempt(
                dn_key, admin=admin, policy=policy, client=client.client_ip,
                sleep=False, device=client.device_marker, count_account=False, acct=acct_id, tx=tx,
            )
        except users.AuthError as exc:
            raise FactorError(
                "Invalid username or password", code="invalid_credentials", reason="locked", http_status=401,
            ) from exc
    if reservation == ():
        raise FactorError("Invalid username or password", code="invalid_credentials", reason="locked", http_status=401)
    return dn_key, reservation


def _refund_dn(dn_key: str, reservation: Any) -> None:
    from ... import users
    from ...store import get as get_store

    with get_store("service").write.task("signin") as tx:
        users.refund_attempt(dn_key, reservation, clear=True, tx=tx)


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
        from ...store.errors import ConstraintViolation, PermissionDenied
        from ...store.repos import users as users_repo

        proof_map = proof if isinstance(proof, dict) else {}
        username = str(proof_map.get("username") or (account.username if account is not None else "")).strip()
        password = str(proof_map.get("password") or "")
        if not username or not password:
            raise FactorError(
                "Username and password are required",
                code="invalid_credentials",
                reason="invalid_credentials",
                http_status=401,
            )
        ldap_cfg = (policy or {}).get("ldap") or {}
        bind_pw, ca_pem = ldap_auth.get_ldap_secrets()
        dn_held: list[tuple[str, Any]] = []

        def _before_bind(user_dn: str) -> None:
            # every name that resolves to one directory entry (alice, alice@corp, CORPlice) shares that entry's
            # lockout: the try is counted on its DN before the password is sent, and refused while the DN is locked
            dn_held.append(_reserve_dn(user_dn, ldap_cfg, policy, client, account))

        try:
            info = ldap_auth.authenticate_ldap(
                username,
                password,
                ldap_cfg,
                bind_pw=bind_pw,
                ca_pem=ca_pem,
                before_bind=_before_bind,
            )
        except ldap_auth.LdapError as exc:
            msg = str(exc).lower()
            code = "invalid_credentials" if ("invalid username or password" in msg or "required" in msg) else "directory_error"
            raise FactorError(str(exc), code=code, reason=code, http_status=401) from exc
        for dn_key, reservation in dn_held:      # the directory took the password: no failure on that entry
            _refund_dn(dn_key, reservation)

        groups = tuple(info.get("groups") or ())
        issuer = str(info.get("issuer") or "")
        subject = str(info.get("subject") or "")
        verified_username = str(info.get("username") or username).strip()
        verified_display_name = str(info.get("display_name") or "").strip()
        verified_email = str(info.get("email") or "").strip()

        account_id: str | None = account.id if account is not None else None
        st = get_store("service")
        if st.write is not None:
            try:
                with st.write.task("signin") as tx:
                    upserted = users_repo.upsert_federated(
                        tx,
                        source="ldap",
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
                    code="invalid_credentials",
                    reason="invalid_credentials",
                    http_status=400,
                ) from exc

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
