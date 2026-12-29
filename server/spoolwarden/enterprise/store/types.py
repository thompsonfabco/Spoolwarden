"""Shared immutable row records and type aliases for the Enterprise PostgreSQL store."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID

ProcessName = Literal["service", "web", "helper", "owner", "backup", "inventory"]  # processes with database logins
Consistency = Literal["fresh", "lagging"]
DeviceKind = Literal[
    "legacy_role",
    "web_role",
    "intake_role",
    "station_role",
    "cli_role",
    "ha_role",
    "reader_role",
]


def require_utc(value: datetime, name: str = "datetime") -> datetime:
    """Validate that a datetime is timezone-aware and normalize it to UTC."""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware UTC datetime")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class PublicPolicyRow:
    version: int
    toggles_on: frozenset[str]
    admins_local_only: bool
    active_admin_exists: bool


@dataclass(frozen=True)
class UserRow:
    session_id: str
    user_id: str
    username: str
    source: Literal["local", "ldap", "saml", "oidc", "scim"]
    role_id: str
    role_admin_class: bool
    kind: Literal["browser", "client"]
    client_type: str
    auth_method: Literal["local", "ldap", "saml", "oidc"]
    amr: tuple[str, ...]
    aal: int
    phishing_resistant: bool
    auth_time: datetime
    expires_at: datetime
    abs_expires_at: datetime
    has_second_factor: bool
    sealed: bool
    restrictions: tuple[str, ...]
    policy_version: int


@dataclass(frozen=True)
class ServiceAccountAuthRow:
    service_account_id: str
    role_id: str


@dataclass(frozen=True)
class UserRecord:
    id: str
    username: str
    display_name: str
    email: str
    source: Literal["local", "ldap", "saml", "oidc", "scim"]
    issuer: str | None
    subject: str | None
    role_id: str
    admin_class: bool
    active: bool
    must_change_password: bool
    created_at: datetime
    updated_at: datetime
    last_login_at: datetime | None
    disabled_at: datetime | None
    disabled_by: str
    scim_managed: bool = False      # SCIM is the account's only role source (the directory sync leaves its role)


@dataclass(frozen=True)
class SessionRecord:
    id: str
    user_id: str
    kind: Literal["browser", "client"]
    client_type: str
    auth_method: Literal["local", "ldap", "saml", "oidc"]
    amr: tuple[str, ...]
    aal: int
    phishing_resistant: bool
    auth_time: datetime
    idp_acr: str
    client_ip: str | None
    user_agent: str
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    abs_expires_at: datetime
    idle_s: int
    sliding_s: int
    saml_name_id: str
    saml_session_index: str
    oidc_sid: str


@dataclass(frozen=True)
class PkceExchangeResult:
    status: Literal["ok", "helper_required", "invalid"]
    session_id: str | None = None
    user_id: str | None = None
    auth_method: Literal["local", "ldap", "saml", "oidc"] | None = None
    amr: tuple[str, ...] = ()
    aal: int | None = None
    phishing_resistant: bool = False
    auth_time: datetime | None = None
    client_type: str = ""


@dataclass(frozen=True)
class UpsertFederatedResult:
    user_id: str
    created: bool
    role_id: str


@dataclass(frozen=True)
class AttemptReserveResult:
    reservation: UUID | None
    recent: int


@dataclass(frozen=True)
class PendingRow:
    user_id: str | None
    client_kind: Literal["browser", "client"]
    client_type: str
    client_ip: str | None
    network: str
    pkce_challenge: str
    redirect_uri: str
    first_method: str | None
    amr: tuple[str, ...]
    phishing_resistant: bool
    satisfied: tuple[str, ...]
    fails: int
    created_at: datetime
    expires_at: datetime
    reauth: bool = False
    reauth_min_aal: int | None = None
    reauth_requested_at: datetime | None = None


@dataclass(frozen=True)
class SigninProofRow:
    ref_hash: bytes
    user_id: str
    satisfied: tuple[str, ...]
    amr: tuple[str, ...]
    credential_ids: tuple[str, ...]
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class SamlRequestRow:
    client: str
    network: str
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class OidcFlowRow:
    nonce: str
    code_verifier: str
    redirect_uri: str
    client: str
    network: str
    pending_ref: bytes | None
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class RoleRecord:
    id: str
    name: str
    builtin: bool
    device: bool
    admin_class: bool
    sections: dict[str, int]
    functions: dict[str, int]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class PolicyDocumentRecord:
    version: int
    created_at: datetime
    written_by: str
    actor_type: str
    actor_id: str
    actor_name: str
    reason: str
    document: str
    document_sha256: bytes
    toggles_on: tuple[str, ...]
    admins_local_only: bool
    password_max_age_days: int
    browser_idle_s: int
    browser_abs_s: int
    client_sliding_s: int
    client_abs_s: int
    sso_client_sliding_s: int
    sso_client_abs_s: int
    max_sessions_per_user: int
    manager_min_aal: int
    admin_min_aal: int
    audit_keep_days: int
    auditor_min_aal: int = 1
    sso_mfa_contexts: tuple[str, ...] = ()
    step_up_directory_exempt: bool = False
    step_up_service_accounts_exempt: bool = True
    service_accounts_delegated_max_days: int = 90


@dataclass(frozen=True)
class ServiceAccountRecord:
    id: str
    name: str
    role_id: str
    owner_id: str | None
    created_by: str
    created_at: datetime
    expires_at: datetime | None
    active: bool
    last_used_at: datetime | None
    allowed_cidrs: tuple[str, ...]
    disabled_reason: str | None


@dataclass(frozen=True)
class AcmeAccountRow:
    directory_url: str
    account_url: str
    key_enc: str
    created_at: datetime


@dataclass(frozen=True)
class EventRecord:
    id: int
    stored_at: datetime
    at: datetime
    kind: str
    severity: str
    subject_type: str
    subject_id: str
    subject_name: str
    actor_type: str
    actor_id: str
    actor_name: str
    actor_user_id: str | None
    condition_key: str | None
    condition_state: Literal["raised", "cleared", "clear_refused"] | None
    undo_of: int | None
    security: bool
    values: dict[str, str]
    chain_version: int
    prev_hash: bytes | None
    hash: bytes | None
    written_by: str | None = None       # the login role that wrote the row (not hashed; None where not readable)


@dataclass(frozen=True)
class ConditionRecord:
    key: str
    state: Literal["raised", "cleared"]
    event_id: int
    event_at: datetime
    event_kind: str
    event_severity: str
    subject_type: str
    subject_id: str
    subject_name: str
    actor_type: str
    actor_id: str
    actor_name: str
    values: dict[str, str]


@dataclass(frozen=True)
class ChainHeadRecord:
    last_id: int
    chain_id: int
    chain_hash: bytes
    pruned_below: int
    pruned_anchor_hash: bytes | None


@dataclass(frozen=True)
class SiemTargetRecord:
    target: Literal["syslog", "webhook"]
    last_id: int
    failures: int
    gaps: int
    anchored_at: datetime | None
    anchor_event_id: int | None
    retry_at: datetime | None
    stuck_id: int | None
    stuck_n: int
    last_error: str
    updated_at: datetime


@dataclass(frozen=True)
class BackupSpec:
    schemas: tuple[str, ...]
    exclude_table_data: tuple[str, ...]


@dataclass(frozen=True)
class DumpManifest:
    sha256: str
    pg_major: int
    schema_version: int
    compatible_from: int
    row_counts: dict[str, int]
    chain_head: ChainHeadRecord
    partition_ranges: dict[str, tuple[str | None, str | None]]
    artifact_blobs: tuple[tuple[str, int], ...] = ()  # Distinct (digest, byte_length) pairs from production.artifact.
    mode: str = ""  # Datastore mode the dump was taken in; "" in an older archive or on Windows.
    cutover_id: str = ""  # The installation's cutover the dump belongs to; "" before cutover.
    epoch: int = 0  # Dataset epoch read in the dump's snapshot; 0 before cutover.
    migrations: tuple[tuple[int, str, str], ...] = ()  # Applied (version, name, SHA-256 hex) in version order.
    source_package: str = ""  # Release that took the dump.
    database_name: str = ""  # Database the dump was taken from.
    system_identifier_sha256: str = ""  # Hash of its cluster's system identifier; "" when not readable.
    table_digests: dict[str, str] = field(default_factory=dict)  # schema.table -> canonical digest of its rows.
    last_stored_at: str = ""  # When the chain head's last event, of any kind, was stored; "" in an older archive.
    key_fingerprint: str = ""  # secrets_store.key_fingerprint of the source Hub; "" when it had none or in an older archive.


@dataclass(frozen=True)
class RestoreResult:
    ok: bool
    mode: Literal["same_host", "disaster", "abandoned"]
    restore_id: str
    removed_accounts: tuple[str, ...] = ()
    role_changes: tuple[str, ...] = ()
    kept_live_keys: tuple[str, ...] = ()
    policy_carried: bool = False
    held_artifact_blobs: tuple[tuple[str, str], ...] = ()  # (digest, reason) pairs placed on hold during restore.
    details: str = ""
    note: str = ""  # what the owner must be told besides success, such as a gap left in the ids


@dataclass(frozen=True)
class DrillResult:
    ok: bool
    at: datetime
    duration_s: float
    failures_in_a_row: int
    removed_by_never_wider: dict[str, int]
    reason: str = ""


@dataclass(frozen=True)
class MaintenanceReport:
    spool_drained: int
    spool_broken: int
    partitions_dropped: tuple[str, ...]
    flows_cleaned: int
    bloat_percent: float
    disk_percent: float
    analyzed: bool
    drill: DrillResult | None = None


@dataclass(frozen=True)
class ClusterInfo:
    major: int
    name: str
    socket_dir: Path
    port: int
    data_dir: Path
    running: bool
    installed_by_kit: bool


@dataclass(frozen=True)
class WebAuthnCredentialRecord:
    """Stored WebAuthn passkey / security key row joined with its parent credential metadata."""

    credential_id: str                  # primary key of the parent identity.credential row
    user_id: str                        # owning user account id
    name: str                           # user-visible passkey label
    state: str                          # credential lifecycle state ('active', 'pending', 'previous')
    cred_id: bytes                      # raw WebAuthn credential ID bytes
    public_key: bytes                   # COSE-encoded public key bytes
    sign_count: int                     # last verified signature counter
    rp_id: str                          # Relying Party ID the credential is bound to
    aaguid: bytes | None                # optional 16-byte authenticator AAGUID
    transports: tuple[str, ...]         # reported authenticator transport hints
    uv: bool                            # whether user verification was performed at registration
    backup_eligible: bool               # WebAuthn BE flag recorded at registration
    backup_state: bool                  # latest observed WebAuthn BS flag
    created_at: datetime                # UTC timestamp when the credential was created
    last_used_at: datetime | None       # UTC timestamp of the most recent assertion, if any


@dataclass(frozen=True)
class AuthChallengeRecord:
    """Single-use WebAuthn challenge stored in auth.challenge."""

    id_hash: bytes                      # SHA-256 hash of the opaque challenge token
    purpose: str                        # challenge purpose ('webauthn_get', 'webauthn_create', 'step_up')
    pending_ref: bytes | None           # optional SHA-256 hash of the associated pending sign-in
    user_id: str | None                 # optional target user account id
    rp_id: str                          # Relying Party ID bound to the challenge
    uv_required: bool                   # whether user verification is required for this ceremony
    challenge: bytes                    # raw 32-byte WebAuthn challenge
    created_at: datetime                # UTC timestamp when the challenge was issued
    expires_at: datetime                # UTC timestamp when the challenge expires


__all__ = [
    "ProcessName",
    "Consistency",
    "DeviceKind",
    "require_utc",
    "PublicPolicyRow",
    "UserRow",
    "ServiceAccountAuthRow",
    "UserRecord",
    "SessionRecord",
    "PkceExchangeResult",
    "UpsertFederatedResult",
    "AttemptReserveResult",
    "PendingRow",
    "SigninProofRow",
    "SamlRequestRow",
    "OidcFlowRow",
    "RoleRecord",
    "PolicyDocumentRecord",
    "ServiceAccountRecord",
    "AcmeAccountRow",
    "EventRecord",
    "ConditionRecord",
    "ChainHeadRecord",
    "SiemTargetRecord",
    "BackupSpec",
    "DumpManifest",
    "RestoreResult",
    "DrillResult",
    "MaintenanceReport",
    "ClusterInfo",
    "WebAuthnCredentialRecord",
    "AuthChallengeRecord",
]
