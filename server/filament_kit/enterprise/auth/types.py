"""Core authentication domain types and the pluggable authenticator protocol."""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .pending import PendingSignIn


class Kind(str, Enum):
    """Authentication factor category (NIST SP 800-63B / RFC 8176 alignment)."""

    KNOWLEDGE = "knowledge"
    POSSESSION = "possession"
    INHERENCE = "inherence"
    FEDERATED = "federated"


FactorRole = Literal["first", "second"]
VerifierLocation = Literal["helper", "kit"]
ClientKind = Literal["browser", "client"]
PrincipalType = Literal["user", "service", "device", "setup_code"]
DeviceKind = Literal[
    "legacy_role",
    "web_role",
    "intake_role",
    "station_role",
    "cli_role",
    "ha_role",
    "reader_role",
]
UiSurface = Literal["hub", "api", "web_intake", "web_relay", "client_browser"]
ClientSurface = Literal["hub", "api", "web_intake", "web_relay", "pkce"]

_ADMIN_PERM_PREFIXES = ("enterprise.", "system.")
_ADMIN_PERM_EXACT = frozenset({"devices.paired"})
_ADMIN_MIN_LEVEL = 2


class FactorError(ValueError):
    """Structured authentication or credential lifecycle refusal raised by core or providers."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_credentials",
        reason: str = "",
        http_status: int = 401,
        retry_after_s: int = 0,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason or code
        self.http_status = int(http_status)
        self.retry_after_s = max(0, int(retry_after_s))

    @property
    def status(self) -> int:
        """The HTTP status, under the name the surfaces' generic error mapping reads (as on HelperRefused)."""
        return self.http_status


class FactorSecretUnusable(FactorError):
    """A provider's stored secret for the account cannot be opened (its key is missing or the ciphertext was changed).
    The proof is refused as a wrong one would be (`message`), and the root helper writes an audit event (`detail`)."""

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message, code="invalid_credentials", reason="secret_unusable", http_status=401)
        self.detail = str(detail or "")


def _utc_dt(value: datetime | float | int | None) -> datetime:
    """Coerce a timestamp or aware datetime to UTC; naive datetimes are rejected."""
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("datetime must be timezone-aware (UTC)")
        return value.astimezone(timezone.utc)
    return datetime.fromtimestamp(float(value), tz=timezone.utc)


def _perms_are_admin(role_id: str, perms: dict[str, int]) -> bool:
    if (role_id or "").strip().lower() == "administrator":
        return True
    for fn_key, lvl in perms.items():
        if int(lvl) >= _ADMIN_MIN_LEVEL and (
            fn_key in _ADMIN_PERM_EXACT or fn_key.startswith(_ADMIN_PERM_PREFIXES)
        ):
            return True
    return False


def _clamp_aal(raw: Any) -> Literal[1, 2, 3]:
    val = int(raw or 1)
    if val >= 3:
        return 3
    if val == 2:
        return 2
    return 1


@dataclass(frozen=True)
class EventSpec:
    """Audit event kinds emitted by a provider through the core engine."""

    login_kind: str = "auth.login"
    fail_kind: str = "auth.login_failed"
    enrol_kind: str = "auth.factor_enrolled"
    revoke_kind: str = "auth.factor_revoked"
    fail_reasons: frozenset[str] = frozenset()
    # the reason a failure event records when the helper refuses the proof itself (a wrong password or code)
    wrong_proof_reason: str = "bad_credentials"


@dataclass(frozen=True)
class UiDescriptor:
    """Surface-agnostic UI metadata supplied by a provider."""

    label_key: str
    prompt_key: str
    input_kind: str
    surfaces: frozenset[UiSurface]
    fields: tuple[str, ...] = ()
    challenge_first: bool = False


@dataclass(frozen=True)
class AccountRef:
    """Immutable view of an Enterprise user account used by policy and providers."""

    id: str
    username: str
    display_name: str
    email: str
    source: str
    issuer: str | None
    subject: str | None
    role_id: str
    active: bool
    must_change_password: bool
    admin_class: bool
    credential_types: frozenset[str]


@dataclass(frozen=True)
class ClientContext:
    """Normalized request origin and client metadata supplied by surface adapters."""

    kind: ClientKind
    surface: ClientSurface
    client_type: str
    client_ip: str
    user_agent: str = ""
    network: str = ""
    device_marker: str = ""
    origin: str = ""

    @property
    def address(self) -> str | None:
        """The client host as an address for an inet column, or None when it is no address (a name such as a test
        client's host): such a host is never stored as an address."""
        return inet_or_none(self.client_ip)


def inet_or_none(raw: object) -> str | None:
    """Return `raw` as a canonical IP address (an IPv4-mapped IPv6 address as IPv4, a zone id dropped), or None."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        addr = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


@dataclass(frozen=True)
class Challenge:
    """Challenge returned when a provider requires client interaction before verification."""

    provider_id: str
    input_kind: str
    data: dict[str, Any] = field(default_factory=dict)
    expires_at: datetime | None = None


@dataclass(frozen=True)
class EnrolChallenge:
    """Challenge returned when starting enrolment for a credential provider."""

    provider_id: str
    credential_id: str | None
    data: dict[str, Any] = field(default_factory=dict)
    expires_at: datetime | None = None


@dataclass(frozen=True)
class FactorResult:
    """Verified factor outcome returned by an AuthenticatorProvider."""

    provider_id: str
    kind: Kind
    amr: tuple[str, ...]
    phishing_resistant: bool
    credential_id: str | None = None
    verified_by: VerifierLocation = "helper"
    auth_time: datetime | None = None
    account_id: str | None = None
    external_issuer: str = ""
    external_subject: str = ""
    groups: tuple[str, ...] = ()
    idp_amr: tuple[str, ...] = ()
    idp_acr: str = ""
    saml_name_id: str = ""
    saml_session_index: str = ""
    oidc_sid: str = ""
    needs_rehash: bool = False
    username: str = ""
    display_name: str = ""
    email: str = ""
    # lockout reservations the provider took on other keys for this proof, as (key, reservation): the engine gives
    # them back with its own, clearing their keys only once the session is minted
    held_reservations: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class CredentialMeta:
    """Non-secret metadata for a single stored user credential."""

    id: str
    user_id: str
    type: str
    state: Literal["active", "pending", "previous"]
    name: str
    created_at: datetime
    changed_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None


@dataclass(frozen=True)
class Assurance:
    """Authentication assurance recorded on a session or principal."""

    amr: tuple[str, ...]
    aal: Literal[1, 2, 3]
    phishing_resistant: bool
    auth_time: datetime
    idp_acr: str = ""
    idp_amr: tuple[str, ...] = ()


@dataclass(frozen=True)
class Principal:
    """Unified caller identity for RBAC, step-up, and audit across interactive and non-interactive paths."""

    type: PrincipalType
    id: str
    username: str
    role_id: str
    admin_class: bool
    assurance: Assurance
    session_id: str | None = None
    source: str = ""
    auth_method: str = ""
    restrictions: tuple[str, ...] = ()
    sealed: bool = False
    permissions: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_session(cls, row: Any, perms: dict[str, int] | None = None) -> Principal:
        """Build a user Principal from a `UserRow` returned by `ctx.begin_user` or a SessionDict."""
        perm_map = dict(perms) if perms is not None else {}
        if isinstance(row, dict):
            session_id = str(row.get("id") or row.get("session_id") or "")
            user_id = str(row.get("user_id") or "")
            username = str(row.get("username") or "")
            source = str(row.get("source") or "")
            role_id = str(row.get("role") or row.get("role_id") or "")
            admin_class = bool(row.get("role_admin_class", _perms_are_admin(role_id, perm_map)))
            auth_method = str(row.get("auth_method") or "")
            amr = tuple(str(x) for x in (row.get("amr") or ()))
            aal = _clamp_aal(row.get("aal", 1))
            phr = bool(row.get("phishing_resistant", False))
            auth_time = _utc_dt(row.get("auth_time"))
            restrictions = tuple(str(x) for x in (row.get("restrictions") or ()))
            sealed = bool(row.get("sealed", False))
        else:
            session_id = str(row.session_id)
            user_id = str(row.user_id)
            username = str(row.username)
            source = str(row.source)
            role_id = str(row.role_id)
            admin_class = bool(row.role_admin_class)
            auth_method = str(row.auth_method)
            amr = tuple(str(x) for x in (row.amr or ()))
            aal = _clamp_aal(row.aal)
            phr = bool(row.phishing_resistant)
            auth_time = _utc_dt(row.auth_time)
            restrictions = tuple(str(x) for x in (row.restrictions or ()))
            sealed = bool(row.sealed)

        return cls(
            type="user",
            id=user_id,
            username=username,
            role_id=role_id,
            admin_class=admin_class,
            assurance=Assurance(
                amr=amr,
                aal=aal,
                phishing_resistant=phr,
                auth_time=auth_time,
            ),
            session_id=session_id or None,
            source=source,
            auth_method=auth_method,
            restrictions=restrictions,
            sealed=sealed,
            permissions=perm_map,
        )

    @classmethod
    def from_service_account(
        cls,
        sa_id: str,
        role_id: str,
        perms: dict[str, int],
        *,
        name: str = "",
        admin_class: bool | None = None,
    ) -> Principal:
        """Build a non-interactive service-account Principal (`fka_` bearer token)."""
        perm_map = dict(perms)
        is_admin = _perms_are_admin(role_id, perm_map) if admin_class is None else bool(admin_class)
        return cls(
            type="service",
            id=str(sa_id),
            username=str(name or sa_id),
            role_id=str(role_id),
            admin_class=is_admin,
            assurance=Assurance(
                amr=("token",),
                aal=1,
                phishing_resistant=False,
                auth_time=datetime.now(timezone.utc),
            ),
            session_id=None,
            source="service",
            auth_method="token",
            restrictions=(),
            sealed=False,
            permissions=perm_map,
        )

    @classmethod
    def from_device(
        cls,
        kind: DeviceKind,
        role_id: str,
        perms: dict[str, int],
        *,
        device_id: str = "",
    ) -> Principal:
        """Build a non-interactive paired-device Principal (never admin-class)."""
        perm_map = dict(perms)
        ident = str(device_id or kind)
        return cls(
            type="device",
            id=ident,
            username=ident,
            role_id=str(role_id),
            admin_class=False,
            assurance=Assurance(
                amr=("token",),
                aal=1,
                phishing_resistant=False,
                auth_time=datetime.now(timezone.utc),
            ),
            session_id=None,
            source="device",
            auth_method="token",
            restrictions=(),
            sealed=False,
            permissions=perm_map,
        )

    @classmethod
    def from_setup_code(cls, admin_level: bool, perms: dict[str, int]) -> Principal:
        """Build a break-glass setup-code / trusted-browser Principal."""
        perm_map = dict(perms)
        is_admin = bool(admin_level)
        return cls(
            type="setup_code",
            id="setup_code",
            username="setup_code",
            role_id="administrator" if is_admin else "",
            admin_class=is_admin,
            assurance=Assurance(
                amr=("setup_code",),
                aal=1,
                phishing_resistant=False,
                auth_time=datetime.now(timezone.utc),
            ),
            session_id=None,
            source="setup_code",
            auth_method="setup_code",
            restrictions=(),
            sealed=False,
            permissions=perm_map,
        )


@runtime_checkable
class AuthenticatorProvider(Protocol):
    """Pluggable authentication factor provider interface."""

    id: str
    kind: Kind
    roles: frozenset[FactorRole]
    phishing_resistant: bool
    verifier: VerifierLocation
    credential_type: str | None
    events: EventSpec
    ui: UiDescriptor

    def applicable(
        self,
        account: AccountRef | None,
        policy: dict[str, Any],
        client: ClientContext,
    ) -> bool: ...

    def begin(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        policy: dict[str, Any],
        client: ClientContext,
    ) -> Challenge: ...

    def verify(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        proof: dict[str, Any],
        policy: dict[str, Any],
        client: ClientContext,
    ) -> FactorResult: ...

    def enrol_begin(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        policy: dict[str, Any],
    ) -> EnrolChallenge: ...

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        policy: dict[str, Any],
    ) -> CredentialMeta: ...

    def revoke(
        self,
        account: AccountRef,
        credential_id: str,
        policy: dict[str, Any],
    ) -> None: ...
