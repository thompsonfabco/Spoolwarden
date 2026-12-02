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
    subject: str, ldap_cfg: dict[str, Any], policy: dict[str, Any], client: ClientContext,
) -> tuple[str, Any]:
    """Count one try on the directory entry the search resolved, before its password is tried, as an administrator's
    tiers when the entry is an administrator's account. Refused while that entry is locked: the wrong-password answer.

    `subject` is what the entry's account is keyed on (`ldap_auth.entry_subject`: its stable id, or its DN when
    `id_attribute` is `dn`), taken from the service's own directory search. Its key is `users.lockout_key_for_dn` of
    that subject, the one an unlock clears; the account is found by that subject (`api.signin_account_by_subject`),
    never by the typed name, so every alias of an administrator's entry counts on the administrator's tiers."""
    from ... import ldap_auth, users
    from ...store import get as get_store
    from ...store.repos import signin as signin_repo

    dn_key = users.lockout_key_for_dn(subject)
    with get_store("service").write.task("signin") as tx:
        acct_id, admin = None, False
        found = signin_repo.lookup_account_by_subject(tx, "ldap", ldap_auth.server_identity(ldap_cfg), subject)
        if found is not None:
            acct_id, admin = found["id"], bool(found["admin_class"])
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
    """Give back one entry try whose proof went no further. Never clears the entry's count: only a sign-in that
    minted a session does (the engine, with `FactorResult.held_reservations`)."""
    from ... import users
    from ...store import get as get_store

    with get_store("service").write.task("signin") as tx:
        users.refund_attempt(dn_key, reservation, clear=False, tx=tx)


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

    def gate_entry(self, username: str, policy: dict[str, Any]) -> tuple[str, str] | None:
        """For the login gate, before any proof: the entry the typed name finds by the service bind and the name
        search (`ldap_auth.resolve_subject`), as `(issuer, subject)`, so every alias of one entry waits in one gate.
        None while LDAP sign-in is off or no single entry answers."""
        toggles = (policy or {}).get("toggles") or {}
        ldap_cfg = (policy or {}).get("ldap") or {}
        if not toggles.get("ldap_sso") or not str(ldap_cfg.get("url") or "").strip():
            return None
        from ... import ldap_auth

        bind_pw, ca_pem = ldap_auth.get_ldap_secrets()
        subject = ldap_auth.resolve_subject(username, ldap_cfg, bind_pw=bind_pw, ca_pem=ca_pem)
        return (ldap_auth.server_identity(ldap_cfg), subject) if subject else None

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

        def _before_bind(user_dn: str, subject: str = "") -> None:
            # every name that resolves to one directory entry (alice, alice@corp, CORPlice) shares that entry's
            # lockout: the try is counted on the entry before the password is sent, and refused while it is locked
            dn_held.append(_reserve_dn(subject or user_dn, ldap_cfg, policy, client))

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
            reason = "invalid_credentials" if ("invalid username or password" in msg or "required" in msg) else "directory_error"
            # the client gets the wrong-password answer whatever the directory said (an entry without a stable id
            # tells no name apart); `directory_error` goes into the failure event only
            raise FactorError(str(exc), code="invalid_credentials", reason=reason, http_status=401) from exc
        # the directory took the password: the entry's tries go back with the sign-in's own reservation, and its count
        # is cleared only once a session is minted (`held_reservations`)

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
                for dn_key, reservation in dn_held:
                    _refund_dn(dn_key, reservation)
                msg = str(exc).lower()
                if "jit" in msg:
                    code = "jit_disabled"
                elif "disabled" in msg:
                    code = "account_disabled"
                else:
                    code = "forbidden"
                raise FactorError(str(exc), code=code, reason=code, http_status=403) from exc
            except ConstraintViolation as exc:
                for dn_key, reservation in dn_held:
                    _refund_dn(dn_key, reservation)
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
            held_reservations=tuple(dn_held),
        )

    def verify_ip_denied_dummy(
        self,
        pending: PendingSignIn,
        proof: dict[str, Any],
        policy: dict[str, Any],
        client: ClientContext,
    ) -> None:
        _ = pending, client
        from ... import ldap_auth

        username = str((proof or {}).get("username") or "").strip()
        password = str((proof or {}).get("password") or "")
        if not username or not password:
            return

        def _never_bind(_user_dn: str, _subject: str = "") -> None:
            raise ldap_auth.LdapError("Invalid username or password")

        try:
            bind_pw, ca_pem = ldap_auth.get_ldap_secrets()
            ldap_auth.authenticate_ldap(
                "__admin_ip_denied_dummy__",
                "dummy",
                (policy or {}).get("ldap") or {},
                bind_pw=bind_pw,
                ca_pem=ca_pem,
                before_bind=_never_bind,
            )
        except Exception:
            pass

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
