"""Built-in local password AuthenticatorProvider (OWASP PHC scrypt; helper-verified)."""
from __future__ import annotations

import base64
import hashlib
import hmac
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
from . import in_helper_context, parse_credential_meta

_TARGET_LN = 17
_TARGET_R = 8
_TARGET_P = 1
_TARGET_DKLEN = 32
_SCRYPT_MAXMEM = 256 * 1024 * 1024
_DUMMY_SALT = b"spoolwarden-dummy-salt"


def _b64_std_encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii").rstrip("=")


def _b64_decode_flex(text: str) -> bytes:
    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    if "-" in text or "_" in text:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    return base64.b64decode(padded.encode("ascii"))


def _hash_phc_scrypt(password: str, *, ln: int = _TARGET_LN, r: int = _TARGET_R, p: int = _TARGET_P) -> str:
    """Produce a PHC scrypt string matching `identity.credential_password.phc` CHECK constraint."""
    salt = secrets.token_bytes(16)
    n = 1 << ln
    maxmem = max(_SCRYPT_MAXMEM, 128 * r * n * 2)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=maxmem,
        dklen=_TARGET_DKLEN,
    )
    return f"$scrypt$ln={ln:02d},r={r},p={p}${_b64_std_encode(salt)}${_b64_std_encode(digest)}"


def _verify_phc_scrypt(password: str, stored: str) -> tuple[bool, bool]:
    """Verify `password` against a PHC `$scrypt$...` (or legacy `salt digest`) hash.

    Returns `(matched, needs_rehash)`.
    """
    if not isinstance(stored, str) or not stored:
        return False, False

    if stored.startswith("$scrypt$"):
        parts = stored.split("$")
        if len(parts) != 5 or parts[1] != "scrypt":
            return False, False
        params: dict[str, int] = {}
        try:
            for item in parts[2].split(","):
                k, v = item.split("=", 1)
                params[k.strip()] = int(v.strip())
            if "ln" in params:
                ln = params["ln"]
                if ln < 8 or ln > 22:
                    return False, False
                n = 1 << ln
            elif "n" in params:
                n = params["n"]
                ln = n.bit_length() - 1
            else:
                return False, False
            r = params.get("r", 8)
            p = params.get("p", 1)
            salt = _b64_decode_flex(parts[3])
            expected = _b64_decode_flex(parts[4])
        except (ValueError, TypeError):
            return False, False
        if not salt or not expected:
            return False, False
        maxmem = max(_SCRYPT_MAXMEM, 128 * r * n * 2)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=maxmem,
            dklen=len(expected),
        )
        matched = hmac.compare_digest(derived, expected)
        needs_rehash = matched and (ln < _TARGET_LN or r < _TARGET_R or p < _TARGET_P)
        return matched, needs_rehash

    if " " in stored:
        salt_hex, digest_hex = stored.split(" ", 1)
        try:
            salt = bytes.fromhex(salt_hex)
            expected = bytes.fromhex(digest_hex)
        except ValueError:
            return False, False
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=1 << 15,
            r=8,
            p=1,
            maxmem=2 ** 26,
            dklen=len(expected),
        )
        matched = hmac.compare_digest(derived, expected)
        return matched, matched

    return False, False


def _dummy_scrypt(password: str) -> None:
    """Equalize timing when an unknown or inactive account is checked inside the helper."""
    hashlib.scrypt(
        password.encode("utf-8"),
        salt=_DUMMY_SALT,
        n=1 << 14,
        r=8,
        p=1,
        maxmem=2 ** 25,
        dklen=32,
    )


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
        username = str(proof.get("username") or (account.username if account is not None else "")).strip()
        password = str(proof.get("password") or "")
        if not password or (not username and (account is None or not account.id)):
            raise HelperRefused(401, "Invalid username or password", code="invalid_credentials")

        if not in_helper_context(proof):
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
            )

        return self._verify_in_helper(account, username, password, proof)

    def _verify_in_helper(
        self,
        account: AccountRef | None,
        username: str,
        password: str,
        proof: dict[str, Any],
    ) -> FactorResult:
        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo
        from ...store.repos import users as users_repo

        injected_tx = proof.get("_helper_tx")
        if injected_tx is not None:
            user = (
                users_repo.get_by_id(injected_tx, account.id)
                if account is not None and account.id
                else users_repo.get_by_username(injected_tx, username)
            )
            phc_row = creds_repo.get_password_phc(injected_tx, user.id) if (user and user.source == "local" and user.active) else None
        else:
            st = get_store("helper")
            with st.read.helper() as tx:
                user = (
                    users_repo.get_by_id(tx, account.id)
                    if account is not None and account.id
                    else users_repo.get_by_username(tx, username)
                )
                phc_row = (
                    creds_repo.get_password_phc(tx, user.id)
                    if (user is not None and user.source == "local" and user.active)
                    else None
                )

        if user is None or user.source != "local" or not user.active or phc_row is None:
            _dummy_scrypt(password)
            raise HelperRefused(401, "Invalid username or password", code="invalid_credentials")

        cred_id, stored_phc, _changed_at = phc_row
        matched, needs_rehash = _verify_phc_scrypt(password, stored_phc)
        if not matched:
            raise HelperRefused(401, "Invalid username or password", code="invalid_credentials")

        if needs_rehash and injected_tx is None:
            st = get_store("helper")
            if st.write is not None:
                new_phc = _hash_phc_scrypt(password)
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
        new_password = str(proof.get("password") or proof.get("new_password") or "")
        if not new_password:
            raise HelperRefused(400, "Password is required", code="bad_request")

        if not in_helper_context(ctx):
            reply = helper_client.call(
                "enterprise_factor_enrol_confirm",
                {
                    "provider": self.id,
                    "user_id": account.id,
                    "proof": {"password": new_password},
                },
                client=str(ctx.get("client_ip") or ""),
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
            if _verify_phc_scrypt(new_password, old_phc)[0]:
                raise HelperRefused(400, "Password was used recently", code="bad_request")

        new_phc = _hash_phc_scrypt(new_password)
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
