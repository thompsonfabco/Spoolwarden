"""Built-in WebAuthn / Passkeys AuthenticatorProvider (local accounts only; helper-verified)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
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

_CHALLENGE_TTL_S = 120  # single-use WebAuthn challenge lifetime in seconds (matches auth.challenge cap)
_ALLOWED_TRANSPORTS = frozenset({"usb", "nfc", "ble", "internal", "hybrid", "smart-card"})  # valid WebAuthn transports
_ALLOWED_PROOF_FIELDS = ("challenge_id", "credential")  # proof keys forwarded to helper for WebAuthn assertion
_ALLOWED_ENROL_PROOF_FIELDS = ("challenge_id", "credential", "name", "transports")  # proof keys forwarded on enrolment
_DEFAULT_PASSKEY_NAME = "Passkey"  # fallback label when the caller omits or strips a passkey name
_TAKE_IN_TX = object()  # helper_enrol_finish default: no challenge taken beforehand, so take it in the caller's transaction


class _CounterRegression(Exception):
    """Internal control-flow signal so the verification tx rolls back before auditing counter regression."""

    def __init__(self, user: Any, cred: Any, stored: int, received: int) -> None:
        super().__init__("passkey signature counter regression")
        self.user = user
        self.cred = cred
        self.stored = stored
        self.received = received


def _sha256(value: str) -> bytes:
    """Return the raw 32-byte SHA-256 digest of a UTF-8 string."""
    return hashlib.sha256(value.encode("utf-8")).digest()


def _b64url_encode(raw: bytes) -> str:
    """Encode raw bytes as unpadded base64url ASCII."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: Any, *, field: str) -> bytes:
    """Decode an unpadded or padded base64url string into bytes, raising helper Refused on error."""
    from spoolwarden.helper.protocol import Refused

    if not isinstance(raw, str) or not raw.strip():
        raise Refused(400, f"{field} is required", code="bad_request")
    text = raw.strip()
    pad = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text + pad)
    except Exception:
        raise Refused(400, f"invalid base64url in {field}", code="bad_request") from None


def _clean_proof(proof: Any) -> dict[str, Any]:
    """Filter a WebAuthn assertion proof dict to the allowed fields."""
    if not isinstance(proof, dict):
        return {}
    return {k: proof[k] for k in _ALLOWED_PROOF_FIELDS if k in proof}


def _clean_enrol_proof(proof: Any) -> dict[str, Any]:
    """Filter a WebAuthn registration proof dict to the allowed fields."""
    if not isinstance(proof, dict):
        return {}
    return {k: proof[k] for k in _ALLOWED_ENROL_PROOF_FIELDS if k in proof}


def _sanitize_passkey_name(raw: Any) -> str:
    """Normalize a user-supplied passkey label (<=64 printable chars, defaulting to 'Passkey')."""
    if not isinstance(raw, str):
        return _DEFAULT_PASSKEY_NAME
    cleaned = "".join(ch for ch in raw if ord(ch) >= 0x20 and ord(ch) != 0x7F).strip()[:64]
    return cleaned or _DEFAULT_PASSKEY_NAME


def _sanitize_transports(raw: Any) -> tuple[str, ...]:
    """Normalize reported WebAuthn authenticator transport hints into a deduplicated tuple."""
    if not isinstance(raw, (list, tuple)):
        return ()
    seen: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        t = item.strip().lower()
        if t in _ALLOWED_TRANSPORTS and t not in seen:
            seen.append(t)
    return tuple(seen)


def _policy_webauthn(policy: dict[str, Any]) -> tuple[str, str, list[str], str, str, str, bool, bool, set[str]]:
    """Extract normalized WebAuthn settings from an enterprise policy mapping."""
    wa = (policy.get("webauthn") or {}) if isinstance(policy, dict) else {}
    rp_id = str(wa.get("rp_id") or "").strip()
    rp_name = str(wa.get("rp_name") or "Spoolwarden").strip() or "Spoolwarden"
    raw_origins = wa.get("allowed_origins") or []
    allowed_origins = [str(o).strip() for o in raw_origins if isinstance(o, str) and o.strip()]
    user_verification = str(wa.get("user_verification") or "preferred").strip()
    attachment = str(wa.get("attachment") or "any").strip()
    attestation = str(wa.get("attestation") or "none").strip()
    allow_synced = bool(wa.get("allow_synced", True))
    allow_passwordless = bool(wa.get("allow_passwordless", True))
    raw_roles = wa.get("device_bound_roles") or []
    device_bound_roles = {str(r).strip() for r in raw_roles if isinstance(r, str) and r.strip()}
    return (
        rp_id,
        rp_name,
        allowed_origins,
        user_verification,
        attachment,
        attestation,
        allow_synced,
        allow_passwordless,
        device_bound_roles,
    )


def _verify_client_data(
    client_data_bytes: bytes,
    *,
    expected_type: str,
    expected_challenge: bytes,
    allowed_origins: list[str],
) -> dict[str, Any]:
    """Parse and validate WebAuthn clientDataJSON fields against expected ceremony parameters."""
    from spoolwarden.helper.protocol import Refused

    try:
        client_data = json.loads(client_data_bytes.decode("utf-8"))
    except Exception:
        raise Refused(401, "invalid passkey clientDataJSON", code="invalid_credentials") from None
    if not isinstance(client_data, dict):
        raise Refused(401, "invalid passkey clientDataJSON", code="invalid_credentials")
    if client_data.get("type") != expected_type:
        raise Refused(401, "invalid passkey ceremony type", code="invalid_credentials")
    got_challenge = client_data.get("challenge")
    expected_b64 = _b64url_encode(expected_challenge)
    if not isinstance(got_challenge, str) or not hmac.compare_digest(got_challenge, expected_b64):
        raise Refused(401, "passkey challenge mismatch", code="invalid_challenge")
    origin = client_data.get("origin")
    if not isinstance(origin, str) or origin not in allowed_origins:
        raise Refused(401, "passkey origin not allowed", code="invalid_origin")
    if client_data.get("crossOrigin") is True:
        raise Refused(401, "cross-origin passkey ceremonies are not allowed", code="invalid_origin")
    return client_data


def _cred_descriptor(cred: Any) -> dict[str, Any]:
    """Build a PublicKeyCredentialDescriptor dict from a WebAuthnCredentialRecord."""
    desc: dict[str, Any] = {"type": "public-key", "id": _b64url_encode(cred.cred_id)}
    if getattr(cred, "transports", ()):
        desc["transports"] = list(cred.transports)
    return desc


class WebAuthnProvider:
    """FIDO2 / WebAuthn passkey provider for local accounts (first or second factor; helper-verified)."""

    id: str = "webauthn"  # unique provider identifier registered in auth.registry
    kind: Kind = Kind.POSSESSION  # NIST SP 800-63B possession factor category
    roles: frozenset[FactorRole] = frozenset({"first", "second"})  # usable as primary or second factor
    phishing_resistant: bool = True  # origin-bound WebAuthn satisfies AAL3 phishing resistance
    verifier: VerifierLocation = "helper"  # private-key signature verification runs only in root helper
    credential_type: str | None = "webauthn"  # corresponding identity.credential.type value
    events: EventSpec = EventSpec()  # standard login/failure/enrol/revoke audit event kinds
    # UI metadata describing passkey prompt, challenge-first flow, and supported browser surfaces
    ui: UiDescriptor = UiDescriptor(
        label_key="ent_auth_provider_webauthn_label",
        prompt_key="ent_auth_provider_webauthn_prompt",
        input_kind="webauthn",
        surfaces=frozenset({"hub", "api", "web_intake", "client_browser"}),
        fields=("challenge_id", "credential"),
        challenge_first=True,
    )

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        """Return True when WebAuthn is configured, allowed by policy, and applicable to the surface/account."""
        if client.surface not in self.ui.surfaces:
            return False
        if not bool((policy.get("toggles") or {}).get("local_accounts", True)):
            return False
        rp_id, _rp_name, allowed_origins, *_rest, allow_passwordless, _roles = _policy_webauthn(policy)
        if not rp_id or not allowed_origins:
            return False
        if account is None:
            return bool(allow_passwordless)
        return account.source == "local" and account.active

    def begin(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        policy: dict[str, Any],
        client: ClientContext,
    ) -> Challenge:
        """Issue a WebAuthn assertion challenge via helper (or directly inside helper context)."""
        if in_helper_context():
            purpose = "webauthn_step_up" if getattr(client, "surface", "") == "step_up" else "webauthn_get"
            return self.helper_begin(pending, account, policy, client, purpose=purpose)

        purpose = "webauthn_step_up" if bool(pending.first_method and not pending.satisfied) else "webauthn_get"
        reply = helper_client.call(
            "enterprise_factor_begin",
            {
                "provider": self.id,
                "pending_ref": pending.ref,
                "user_id": account.id if account else "",
                "username": account.username if account else "",
                "purpose": purpose,
                "client_ip": client.client_ip,
            },
            client=client.client_ip,
        )
        ch_payload = reply.get("challenge") if isinstance(reply.get("challenge"), dict) else reply
        data = dict(ch_payload.get("data") or reply.get("data") or {})
        raw_exp = ch_payload.get("expires_at") if "expires_at" in ch_payload else reply.get("expires_at")
        return Challenge(
            provider_id=self.id,
            input_kind="webauthn",
            data=data,
            expires_at=parse_utc_datetime(raw_exp),
        )

    def helper_begin(
        self,
        pending: PendingSignIn | None,
        account: AccountRef | None,
        policy: dict[str, Any],
        client: ClientContext,
        *,
        purpose: str = "webauthn_get",
    ) -> Challenge:
        """Helper-side WebAuthn assertion challenge generation and auth.challenge persistence."""
        _ = client
        from spoolwarden.helper.protocol import Refused

        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo

        (
            rp_id,
            _rp_name,
            allowed_origins,
            user_verification,
            _attachment,
            _attestation,
            _allow_synced,
            allow_passwordless,
            _device_bound_roles,
        ) = _policy_webauthn(policy)
        if not rp_id or not allowed_origins:
            raise Refused(400, "passkeys are not configured", code="factor_not_applicable")

        st = get_store("helper")
        if st.read is None or st.write is None:
            raise Refused(503, "Helper store is unavailable", code="ent_db_unavailable")

        uv_required = (account is None) or (user_verification == "required")
        allow_credentials: list[dict[str, Any]] = []
        if account is None:
            if not allow_passwordless:
                raise Refused(400, "passwordless passkeys are disabled", code="factor_not_applicable")
        else:
            if account.source != "local" or not account.active:
                raise Refused(400, "passkeys are only applicable to active local accounts", code="factor_not_applicable")
            with st.read.helper() as rtx:
                creds = creds_repo.list_webauthn_credentials(rtx, account.id, rp_id=rp_id)
            if not creds:
                raise Refused(400, "no passkey enrolled for this account", code="factor_not_applicable")
            allow_credentials = [_cred_descriptor(c) for c in creds]

        challenge = secrets.token_bytes(32)
        challenge_id = secrets.token_urlsafe(32)
        pending_ref_hash = _sha256(pending.ref) if pending is not None and pending.ref else None
        with st.write.helper() as tx:
            rec = creds_repo.challenge_put(
                tx,
                _sha256(challenge_id),
                purpose=purpose,
                pending_ref=pending_ref_hash,
                user_id=account.id if account is not None else None,
                rp_id=rp_id,
                uv_required=uv_required,
                challenge=challenge,
                ttl_s=_CHALLENGE_TTL_S,
            )

        public_key: dict[str, Any] = {
            "challenge": _b64url_encode(challenge),
            "rpId": rp_id,
            "timeout": _CHALLENGE_TTL_S * 1000,
            "userVerification": "required" if uv_required else user_verification,
            "allowCredentials": allow_credentials,
        }
        return Challenge(
            provider_id=self.id,
            input_kind="webauthn",
            data={"challenge_id": challenge_id, "publicKey": public_key},
            expires_at=rec.expires_at,
        )

    def verify(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        proof: dict[str, Any],
        policy: dict[str, Any],
        client: ClientContext,
    ) -> FactorResult:
        """Verify a WebAuthn assertion via helper (or directly inside helper context)."""
        if in_helper_context():
            purpose = "webauthn_step_up" if getattr(client, "surface", "") == "step_up" else "webauthn_get"
            return self.helper_verify(pending, account, proof, policy, client, purpose=purpose)

        reply = helper_client.call(
            "enterprise_factor_verify",
            {
                "provider": self.id,
                "pending_ref": pending.ref,
                "user_id": account.id if account else "",
                "username": account.username if account else "",
                "proof": _clean_proof(proof),
                "client_ip": client.client_ip,
            },
            client=client.client_ip,
        )
        return FactorResult(
            provider_id=self.id,
            kind=self.kind,
            amr=tuple(reply.get("amr") or ()),
            phishing_resistant=True,
            credential_id=reply.get("credential_id"),
            verified_by="helper",
            auth_time=parse_utc_datetime(reply.get("auth_time")),
            account_id=str(reply.get("user_id") or (account.id if account else "")),
        )

    def helper_verify(
        self,
        pending: PendingSignIn | None,
        account: AccountRef | None,
        proof: dict[str, Any],
        policy: dict[str, Any],
        client: ClientContext,
        *,
        purpose: str = "webauthn_get",
    ) -> FactorResult:
        """Helper-side WebAuthn assertion verification, policy enforcement, and counter update."""
        from fido2 import cbor
        from fido2.cose import CoseKey
        from fido2.webauthn import AuthenticatorData

        from spoolwarden.helper.protocol import Refused

        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo, events as events_repo, users as users_repo

        if not isinstance(proof, dict):
            raise Refused(400, "proof must be an object", code="bad_request")
        challenge_id = proof.get("challenge_id")
        credential = proof.get("credential")
        if not isinstance(challenge_id, str) or not challenge_id.strip() or not isinstance(credential, dict):
            raise Refused(400, "challenge_id and credential are required", code="bad_request")

        response = credential.get("response")
        if not isinstance(response, dict):
            raise Refused(400, "credential.response must be an object", code="bad_request")

        cred_id_raw = credential.get("rawId") or credential.get("id")
        cred_id_bytes = _b64url_decode(cred_id_raw, field="credential.id")
        client_data_bytes = _b64url_decode(response.get("clientDataJSON"), field="clientDataJSON")
        auth_data_bytes = _b64url_decode(response.get("authenticatorData"), field="authenticatorData")
        signature_bytes = _b64url_decode(response.get("signature"), field="signature")
        raw_user_handle = response.get("userHandle")
        user_handle_bytes = (
            _b64url_decode(raw_user_handle, field="userHandle")
            if isinstance(raw_user_handle, str) and raw_user_handle.strip()
            else None
        )

        (
            rp_id,
            _rp_name,
            allowed_origins,
            _user_verification,
            _attachment,
            _attestation,
            allow_synced,
            _allow_passwordless,
            device_bound_roles,
        ) = _policy_webauthn(policy)
        if not rp_id or not allowed_origins:
            raise Refused(400, "passkeys are not configured", code="factor_not_applicable")

        st = get_store("helper")
        if st.write is None:
            raise Refused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")

        # The challenge is single-use: it is taken in a transaction of its own that commits before anything is checked,
        # so a refused answer (a bad signature, origin or counter) cannot roll the deletion back and leave it to retry.
        with st.write.helper() as take_tx:
            rec = creds_repo.challenge_take(take_tx, _sha256(challenge_id.strip()), purpose=purpose)
        if rec is None or rec.rp_id != rp_id:
            raise Refused(401, "invalid or expired passkey challenge", code="invalid_challenge")
        if pending is not None and pending.ref and rec.pending_ref != _sha256(pending.ref):
            raise Refused(401, "invalid or expired passkey challenge", code="invalid_challenge")
        if account is not None and rec.user_id != account.id:
            raise Refused(401, "invalid or expired passkey challenge", code="invalid_challenge")

        try:
            with st.write.helper() as tx:
                _verify_client_data(
                    client_data_bytes,
                    expected_type="webauthn.get",
                    expected_challenge=rec.challenge,
                    allowed_origins=allowed_origins,
                )

                cred = creds_repo.get_webauthn_by_cred_id_for_update(tx, rp_id, cred_id_bytes)
                if cred is None:
                    raise Refused(401, "invalid passkey", code="invalid_credentials")
                if account is not None and cred.user_id != account.id:
                    raise Refused(401, "invalid passkey", code="invalid_credentials")

                user = users_repo.get_by_id(tx, cred.user_id)
                if user is None or not user.active or user.source != "local":
                    raise Refused(401, "invalid passkey", code="invalid_credentials")

                if user_handle_bytes is not None:
                    expected_handle = creds_repo.get_webauthn_handle(tx, user.id)
                    if expected_handle is None or not hmac.compare_digest(user_handle_bytes, expected_handle):
                        raise Refused(401, "invalid passkey", code="invalid_credentials")

                try:
                    auth_data = AuthenticatorData(auth_data_bytes)
                except Exception:
                    raise Refused(401, "invalid passkey authenticatorData", code="invalid_credentials") from None

                expected_rp_hash = _sha256(rp_id)
                if not hmac.compare_digest(auth_data.rp_id_hash, expected_rp_hash):
                    raise Refused(401, "passkey RP ID mismatch", code="invalid_credentials")
                if not auth_data.is_user_present():
                    raise Refused(401, "passkey user presence required", code="invalid_credentials")
                if rec.uv_required and not auth_data.is_user_verified():
                    raise Refused(401, "passkey user verification required", code="invalid_credentials")

                try:
                    cose_key = CoseKey.parse(cbor.decode(cred.public_key))
                    signed_data = auth_data_bytes + hashlib.sha256(client_data_bytes).digest()
                    cose_key.verify(signed_data, signature_bytes)
                except Exception:
                    raise Refused(401, "invalid passkey signature", code="invalid_credentials") from None

                role_requires_device_bound = user.role_id in device_bound_roles
                is_synced = bool(cred.backup_eligible or auth_data.is_backup_eligible())
                if (not allow_synced or role_requires_device_bound) and is_synced:
                    code = "device_bound_passkey_required" if role_requires_device_bound else "synced_passkey_not_allowed"
                    raise Refused(403, "device-bound passkey required", code=code)

                stored = int(cred.sign_count)
                received = int(auth_data.counter)
                if stored > 0 and received <= stored:
                    raise _CounterRegression(user, cred, stored, received)

                creds_repo.update_webauthn_usage(
                    tx,
                    cred.credential_id,
                    sign_count=max(stored, received),
                    backup_state=bool(auth_data.is_backed_up()),
                )

                amr = ("swk" if cred.backup_eligible else "hwk",) + (("uv",) if auth_data.is_user_verified() else ())
                return FactorResult(
                    provider_id=self.id,
                    kind=self.kind,
                    amr=amr,
                    phishing_resistant=True,
                    credential_id=cred.credential_id,
                    verified_by="helper",
                    auth_time=datetime.now(timezone.utc),
                    account_id=user.id,
                )
        except _CounterRegression as reg:
            # Emit in a separate committed transaction so the rolled-back verification tx does not drop the alert.
            with st.write.helper() as audit_tx:
                events_repo.append_via_api(
                    audit_tx,
                    at=datetime.now(timezone.utc),
                    kind="auth.passkey_cloned",
                    severity="bad",
                    subject=("user", reg.user.id, reg.user.username),
                    actor=("user", reg.user.id, reg.user.username),
                    data={
                        "username": reg.user.username,
                        "credential_id": reg.cred.credential_id,
                        "stored_count": str(reg.stored),
                        "received_count": str(reg.received),
                        "ip": str(client.client_ip or ""),
                        "rp_id": rp_id,
                    },
                )
            raise Refused(401, "passkey signature counter regression detected", code="counter_regression") from None

    def enrol_begin(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        policy: dict[str, Any],
    ) -> EnrolChallenge:
        """Start passkey registration via helper (or directly inside helper context)."""
        if account.source != "local":
            raise HelperRefused(400, "Passkey enrolment is only allowed for local accounts", code="factor_not_applicable")

        ctx_map = ctx if isinstance(ctx, dict) else {}
        if not in_helper_context():
            client_ip = str(
                ctx_map.get("client_ip")
                or (getattr(ctx_map.get("client"), "client_ip", "") if ctx_map.get("client") is not None else "")
                or ""
            )
            enterprise_session = str(ctx_map.get("enterprise_session") or "")
            reply = helper_client.call(
                "enterprise_factor_enrol_begin",
                {
                    "provider": self.id,
                    "enterprise_session": enterprise_session,
                    "enrol_code": str(ctx_map.get("enrol_code") or "").strip(),
                    "step_up_proof": ctx_map.get("step_up_proof"),
                },
                client=client_ip,
                enterprise_session=enterprise_session,
            )
            return EnrolChallenge(
                provider_id=self.id,
                credential_id=str(reply.get("credential_id") or ""),
                data=dict(reply.get("data") or {}),
                expires_at=parse_utc_datetime(reply.get("expires_at")),
            )

        from spoolwarden.helper.protocol import Refused

        from ...store import get as get_store
        from ...store.repos import users as users_repo

        st = get_store("helper")
        if st.write is None:
            raise Refused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")
        with st.write.helper() as tx:
            user = users_repo.get_by_id(tx, account.id)
            if user is None or not user.active or user.source != "local":
                raise Refused(400, "Passkey enrolment is only allowed for active local accounts", code="factor_not_applicable")
            return self.helper_enrol_begin(tx, user, policy)

    def helper_enrol_begin(
        self,
        tx: Any,
        user: Any,
        policy: dict[str, Any],
    ) -> EnrolChallenge:
        """Helper-side WebAuthn registration challenge generation and auth.challenge persistence."""
        from spoolwarden.helper.protocol import Refused

        from ...store.repos import credentials as creds_repo

        (
            rp_id,
            rp_name,
            allowed_origins,
            user_verification,
            attachment,
            attestation,
            _allow_synced,
            _allow_passwordless,
            _device_bound_roles,
        ) = _policy_webauthn(policy)
        if not rp_id or not allowed_origins:
            raise Refused(400, "passkeys are not configured", code="factor_not_applicable")

        user_handle = creds_repo.ensure_webauthn_handle(tx, user.id)
        existing = creds_repo.list_webauthn_credentials(tx, user.id, rp_id=rp_id, active_only=True)
        exclude_credentials = [_cred_descriptor(c) for c in existing]

        challenge = secrets.token_bytes(32)
        challenge_id = secrets.token_urlsafe(32)
        uv_required = user_verification == "required"
        rec = creds_repo.challenge_put(
            tx,
            _sha256(challenge_id),
            purpose="webauthn_create",
            pending_ref=None,
            user_id=user.id,
            rp_id=rp_id,
            uv_required=uv_required,
            challenge=challenge,
            ttl_s=_CHALLENGE_TTL_S,
        )

        auth_selection: dict[str, Any] = {
            "residentKey": "preferred",
            "requireResidentKey": False,
            "userVerification": user_verification,
        }
        if attachment in ("platform", "cross-platform"):
            auth_selection["authenticatorAttachment"] = attachment

        public_key: dict[str, Any] = {
            "rp": {"id": rp_id, "name": rp_name},
            "user": {
                "id": _b64url_encode(user_handle),
                "name": user.username,
                "displayName": user.display_name or user.username,
            },
            "challenge": _b64url_encode(challenge),
            "pubKeyCredParams": [
                {"type": "public-key", "alg": -7},
                {"type": "public-key", "alg": -257},
            ],
            "timeout": _CHALLENGE_TTL_S * 1000,
            "excludeCredentials": exclude_credentials,
            "authenticatorSelection": auth_selection,
            "attestation": attestation,
        }
        return EnrolChallenge(
            provider_id=self.id,
            credential_id="",
            data={"challenge_id": challenge_id, "publicKey": public_key},
            expires_at=rec.expires_at,
        )

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        policy: dict[str, Any],
    ) -> CredentialMeta:
        """Complete passkey registration via helper (or directly inside helper context)."""
        if account.source != "local":
            raise HelperRefused(400, "Passkey enrolment is only allowed for local accounts", code="factor_not_applicable")

        ctx_map = ctx if isinstance(ctx, dict) else {}
        if not in_helper_context():
            client_ip = str(
                ctx_map.get("client_ip")
                or (getattr(ctx_map.get("client"), "client_ip", "") if ctx_map.get("client") is not None else "")
                or ""
            )
            enterprise_session = str(ctx_map.get("enterprise_session") or "")
            reply = helper_client.call(
                "enterprise_factor_enrol_confirm",
                {
                    "provider": self.id,
                    "enterprise_session": enterprise_session,
                    "session_id": str(ctx_map.get("session_id") or ""),
                    "proof": _clean_enrol_proof(proof),
                },
                client=client_ip,
                enterprise_session=enterprise_session,
            )
            if isinstance(ctx, dict) and reply.get("recovery_codes"):
                ctx["recovery_codes"] = list(reply["recovery_codes"])
            return parse_credential_meta(reply["credential"])

        from spoolwarden.helper.protocol import Refused

        from ...store import get as get_store
        from ...store.repos import users as users_repo

        st = get_store("helper")
        if st.write is None:
            raise Refused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")
        taken = self.helper_enrol_take_challenge(proof)     # single-use: spent before the registration is checked
        with st.write.helper() as tx:
            user = users_repo.get_by_id(tx, account.id)
            if user is None or not user.active or user.source != "local":
                raise Refused(400, "Passkey enrolment is only allowed for active local accounts", code="factor_not_applicable")
            return self.helper_enrol_finish(tx, user, proof, policy, challenge=taken)

    def helper_enrol_take_challenge(self, proof: dict[str, Any]) -> Any:
        """The enrolment challenge `proof` names, taken in a transaction of its own that commits at once: the challenge
        is single-use, so a refusal of the registration (which rolls the caller's transaction back) cannot give it back.
        None when there is none to take. Pass the result to `helper_enrol_finish` as `challenge`."""
        if not in_helper_context():     # the helper role is root's: the Hub's server forwards enrolment to the helper
            raise RuntimeError("the passkey enrolment challenge is taken only in the setup helper")
        from ...store import get as get_store
        from ...store.repos import credentials as creds_repo

        challenge_id = proof.get("challenge_id") if isinstance(proof, dict) else None
        if not isinstance(challenge_id, str) or not challenge_id.strip():
            return None
        st = get_store("helper")
        if st.write is None:
            return None
        with st.write.helper() as take_tx:
            return creds_repo.challenge_take(take_tx, _sha256(challenge_id.strip()), purpose="webauthn_create")

    def helper_enrol_finish(
        self,
        tx: Any,
        user: Any,
        proof: dict[str, Any],
        policy: dict[str, Any],
        challenge: Any = _TAKE_IN_TX,
    ) -> CredentialMeta:
        """Helper-side WebAuthn attestation verification and credential persistence. `challenge` is what
        `helper_enrol_take_challenge` returned; left out, the challenge is taken in `tx`."""
        from fido2 import cbor
        from fido2.server import Fido2Server
        from fido2.webauthn import PublicKeyCredentialRpEntity

        from spoolwarden.helper.protocol import Refused

        from ...store.errors import ConstraintViolation
        from ...store.repos import credentials as creds_repo

        if not isinstance(proof, dict):
            raise Refused(400, "proof must be an object", code="bad_request")
        challenge_id = proof.get("challenge_id")
        credential = proof.get("credential")
        if not isinstance(challenge_id, str) or not challenge_id.strip() or not isinstance(credential, dict):
            raise Refused(400, "challenge_id and credential are required", code="bad_request")
        response = credential.get("response")
        if not isinstance(response, dict):
            raise Refused(400, "credential.response must be an object", code="bad_request")

        client_data_bytes = _b64url_decode(response.get("clientDataJSON"), field="clientDataJSON")

        (
            rp_id,
            rp_name,
            allowed_origins,
            _user_verification,
            _attachment,
            attestation,
            allow_synced,
            _allow_passwordless,
            device_bound_roles,
        ) = _policy_webauthn(policy)
        if not rp_id or not allowed_origins:
            raise Refused(400, "passkeys are not configured", code="factor_not_applicable")

        rec = (
            creds_repo.challenge_take(tx, _sha256(challenge_id.strip()), purpose="webauthn_create")
            if challenge is _TAKE_IN_TX else challenge
        )
        if rec is None or rec.user_id != user.id or rec.rp_id != rp_id:
            raise Refused(401, "invalid or expired passkey challenge", code="invalid_challenge")

        _verify_client_data(
            client_data_bytes,
            expected_type="webauthn.create",
            expected_challenge=rec.challenge,
            allowed_origins=allowed_origins,
        )

        server = Fido2Server(
            PublicKeyCredentialRpEntity(id=rp_id, name=rp_name),
            attestation=attestation,
            verify_origin=lambda origin: origin in allowed_origins,
        )
        state = {
            "challenge": _b64url_encode(rec.challenge),
            "user_verification": "required" if rec.uv_required else "preferred",
        }
        try:
            auth_data = server.register_complete(state, credential)
        except Exception:
            raise Refused(401, "invalid passkey attestation", code="invalid_credentials") from None

        if not hmac.compare_digest(auth_data.rp_id_hash, _sha256(rp_id)):
            raise Refused(401, "passkey RP ID mismatch", code="invalid_credentials")
        if not auth_data.is_user_present():
            raise Refused(401, "passkey user presence required", code="invalid_credentials")
        if rec.uv_required and not auth_data.is_user_verified():
            raise Refused(401, "passkey user verification required", code="invalid_credentials")

        cred_data = getattr(auth_data, "credential_data", None)
        if cred_data is None:
            raise Refused(401, "missing attested credential data", code="invalid_credentials")

        backup_eligible = bool(auth_data.is_backup_eligible())
        backup_state = bool(auth_data.is_backed_up())
        role_requires_device_bound = user.role_id in device_bound_roles
        if (not allow_synced or role_requires_device_bound) and backup_eligible:
            code = "device_bound_passkey_required" if role_requires_device_bound else "synced_passkey_not_allowed"
            raise Refused(403, "device-bound passkey required", code=code)

        cred_id = bytes(cred_data.credential_id)
        public_key_cbor = bytes(cbor.encode(cred_data.public_key))
        raw_aaguid = getattr(cred_data, "aaguid", None)
        aaguid = bytes(raw_aaguid) if raw_aaguid is not None else None
        sign_count = int(auth_data.counter)

        clean_name = _sanitize_passkey_name(proof.get("name"))
        raw_transports = proof.get("transports") if "transports" in proof else response.get("transports")
        clean_transports = _sanitize_transports(raw_transports)

        try:
            return creds_repo.create_webauthn_credential(
                tx,
                user.id,
                name=clean_name,
                cred_id=cred_id,
                public_key=public_key_cbor,
                sign_count=sign_count,
                rp_id=rp_id,
                aaguid=aaguid,
                transports=clean_transports,
                uv=bool(auth_data.is_user_verified()),
                backup_eligible=backup_eligible,
                backup_state=backup_state,
            )
        except ConstraintViolation:
            raise Refused(409, "this passkey is already registered", code="passkey_already_registered") from None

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
        """Revoke a passkey credential via helper (or directly inside helper context)."""
        _ = policy
        if account.source != "local":
            raise HelperRefused(400, "Passkeys are only applicable to local accounts", code="factor_not_applicable")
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
        from ...store.repos import credentials as creds_repo, users as users_repo

        st = get_store("helper")
        if st.write is None:
            raise HelperRefused(503, "Helper store write handle is unavailable", code="ent_db_unavailable")
        with st.write.helper() as tx:
            users_repo.lock_credentials(tx, account.id)     # two revocations of one account take turns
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
