"""Remote PostgreSQL server validation, systemd drop-in rendering, and DBA scripts (spec §7.5).

Single authoritative validator for organisation-hosted PostgreSQL servers, called by
`enterprise.store.conninfo` and by the drop-in and DBA script renderers. Every refusal
raises `RoleCheckError` naming the specific §7.5 violation.
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .conninfo import MISSING_CREDENTIAL
from .errors import RoleCheckError

MIN_SERVER_VERSION_NUM = 160000
REQUIRED_ENCODING = "UTF8"
REQUIRED_SSLMODE = "verify-full"

ALLOWED_AUTH = frozenset({"cert", "scram-sha-256"})
FORBIDDEN_AUTH = frozenset({"password", "md5", "trust", "gss", "sspi", "any"})
ALLOWED_MIN_TLS = frozenset({"TLSv1.2", "TLSv1.3"})

DEFAULT_CRED_DIR = "/etc/filament-kit/enterprise/db"
DEFAULT_SYSTEMD_DIR = "/etc/systemd/system"
DROPIN_FILENAME = "41-enterprise-db-remote.conf"
DEFAULT_DBNAME = "spoolwarden"

LOGIN_ROLE_KEYS: tuple[str, ...] = (    # roles a process logs in as
    "service_r",
    "service_w",
    "web_r",
    "helper_r",
    "helper_w",
    "owner",
    "backup",
    "inventory_r",
    "inventory_w",
)
RUNTIME_ROLE_KEYS: tuple[str, ...] = (    # login roles without the owner: each gets CONNECT
    "service_r",
    "service_w",
    "web_r",
    "helper_r",
    "helper_w",
    "backup",
    "inventory_r",
    "inventory_w",
)
DEFINER_ROLE_KEYS: tuple[str, ...] = ("views", "ctx", "mint", "api")
ALL_ROLE_KEYS: tuple[str, ...] = (    # every role, in the order the administrator script creates them
    "owner",
    "views",
    "ctx",
    "mint",
    "api",
    "service_r",
    "service_w",
    "web_r",
    "helper_r",
    "helper_w",
    "backup",
    "inventory_r",
    "inventory_w",
)

DEFAULT_ROLES: dict[str, str] = {    # role key -> role name where database.xml names none
    "owner": "sw_owner",
    "views": "sw_views",
    "ctx": "sw_ctx",
    "mint": "sw_mint",
    "api": "sw_api",
    "service_r": "sw_service_r",
    "service_w": "sw_service_w",
    "web_r": "sw_web_r",
    "helper_r": "sw_helper_r",
    "helper_w": "sw_helper_w",
    "backup": "sw_backup",
    "inventory_r": "sw_inventory_r",
    "inventory_w": "sw_inventory_w",
}

ROLE_LIMITS: dict[str, int] = {    # CONNECTION LIMIT per login role key
    "owner": 2,
    "service_r": 12,
    "service_w": 8,
    "web_r": 4,
    "helper_r": 4,
    "helper_w": 8,
    "backup": 2,
    "inventory_r": 4,
    "inventory_w": 4,
}

# Per-role timeouts, read-only defaults, and search_path from storage spec §6.5 & §7.4.
ROLE_SETTINGS: dict[str, tuple[tuple[str, str], ...]] = {
    "service_r": (
        ("statement_timeout", "'3s'"),
        ("lock_timeout", "'1s'"),
        ("idle_in_transaction_session_timeout", "'10s'"),
        ("default_transaction_read_only", "on"),
        ("search_path", "pg_catalog"),
    ),
    "service_w": (
        ("statement_timeout", "'5s'"),
        ("lock_timeout", "'2s'"),
        ("idle_in_transaction_session_timeout", "'15s'"),
        ("search_path", "pg_catalog"),
    ),
    "web_r": (
        ("statement_timeout", "'3s'"),
        ("lock_timeout", "'1s'"),
        ("idle_in_transaction_session_timeout", "'10s'"),
        ("default_transaction_read_only", "on"),
        ("search_path", "pg_catalog"),
    ),
    "helper_r": (
        ("statement_timeout", "'10s'"),
        ("lock_timeout", "'3s'"),
        ("idle_in_transaction_session_timeout", "'30s'"),
        ("default_transaction_read_only", "on"),
        ("search_path", "pg_catalog"),
    ),
    "helper_w": (
        ("statement_timeout", "'10s'"),
        ("lock_timeout", "'3s'"),
        ("idle_in_transaction_session_timeout", "'30s'"),
        ("search_path", "pg_catalog"),
    ),
    "owner": (
        ("lock_timeout", "'10s'"),
        ("idle_in_transaction_session_timeout", "'60s'"),
    ),
    "backup": (
        ("default_transaction_read_only", "on"),
        ("search_path", "pg_catalog"),
    ),
    "inventory_r": (
        ("statement_timeout", "'3s'"),
        ("lock_timeout", "'1s'"),
        ("idle_in_transaction_session_timeout", "'10s'"),
        ("default_transaction_read_only", "on"),
        ("search_path", "pg_catalog"),
    ),
    "inventory_w": (
        ("statement_timeout", "'5s'"),
        ("lock_timeout", "'2s'"),
        ("idle_in_transaction_session_timeout", "'15s'"),
        ("search_path", "pg_catalog"),
    ),
}

# Catalogue functions whose PUBLIC EXECUTE the Enterprise database revokes (render_catalog_acl: bootstrap.sql and the
# DBA script; render.check_rls_gate refuses a database where a login role still holds one). With them a login role
# could hold the advisory lock a sign-in function takes, a hard lock on chosen accounts or networks, or fill the disk
# with large objects.
CATALOG_REVOKED_FUNCTIONS: tuple[str, ...] = (
    "pg_advisory_lock", "pg_advisory_lock_shared", "pg_advisory_unlock", "pg_advisory_unlock_shared",
    "pg_advisory_unlock_all", "pg_advisory_xact_lock", "pg_advisory_xact_lock_shared",
    "pg_try_advisory_lock", "pg_try_advisory_lock_shared", "pg_try_advisory_xact_lock",
    "pg_try_advisory_xact_lock_shared",
    "lo_open", "lo_close", "loread", "lowrite", "lo_lseek", "lo_lseek64", "lo_tell", "lo_tell64",
    "lo_truncate", "lo_truncate64", "lo_creat", "lo_create", "lo_unlink", "lo_import", "lo_export",
    "lo_from_bytea", "lo_get", "lo_put",
    # the function forms of NOTIFY and of a WAL message; the NOTIFY command itself takes no privilege and is
    # bounded by cluster.CLUSTER_CONFIG_SINCE (max_notify_queue_pages)
    "pg_notify", "pg_logical_emit_message",
)
# The one given back: a transaction-scoped lock, for auth.session_mint (sw_mint), the api.* functions (sw_api), the
# helper's attempt reservation (sw_helper_w), and identity.trg_user_role_ends_sessions, which takes the account's mint
# lock as whoever updates the account: the helper, sw_api, and the owner (restore's never-wider step). It ends with the
# transaction, so it is never a hard lock. No other role may take it.
XACT_LOCK_FUNCTION = "pg_catalog.pg_advisory_xact_lock(bigint)"
XACT_LOCK_ROLE_KEYS: tuple[str, ...] = ("mint", "api", "helper_w", "owner")

_PRIVILEGED_ROLE_ATTRS: tuple[str, ...] = (
    "rolsuper",
    "rolcreaterole",
    "rolcreatedb",
    "rolreplication",
    "rolbypassrls",
)

_SINGLE_ROLE_ATTR_KEYS: frozenset[str] = frozenset({
    "rolname",
    "role",
    "process",
    "expected_role",
    "configured_role",
    "current_user",
    "session_user",
    "rolsuper",
    "rolcreaterole",
    "rolcreatedb",
    "rolreplication",
    "rolbypassrls",
    "rolcanlogin",
    "rolinherit",
    "owns_objects",
    "owned_objects",
    "owned_count",
    "member_of",
    "memberships",
    "is_member_of_configured_role",
    "is_runtime",
    "is_definer",
    "is_owner",
})

_PG_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9._:-]{1,253}$")
_UNIT_LINE_RE = re.compile(r"^[\x20-\x7e]*$")

_RESERVED_PG_WORDS: frozenset[str] = frozenset({
    "all", "analyse", "analyze", "and", "any", "array", "as", "asc", "asymmetric",
    "authorization", "both", "case", "cast", "check", "collate", "column",
    "constraint", "create", "current_catalog", "current_date", "current_role",
    "current_schema", "current_time", "current_timestamp", "current_user",
    "default", "deferrable", "desc", "distinct", "do", "else", "end", "except",
    "false", "fetch", "for", "foreign", "from", "grant", "group", "having", "in",
    "initially", "intersect", "into", "lateral", "leading", "limit", "localtime",
    "localtimestamp", "none", "not", "null", "offset", "on", "only", "or",
    "order", "placing", "postgres", "primary", "public", "references",
    "returning", "select", "session_user", "some", "symmetric", "table", "then",
    "to", "trailing", "true", "union", "unique", "user", "using", "variadic",
    "when", "where", "window", "with",
})


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _check_pg_ident(value: Any, label: str, *, allow_pg_prefix: bool = False) -> str:
    if not isinstance(value, str) or not _PG_IDENT_RE.fullmatch(value):
        raise RoleCheckError(
            f"remote database {label} must be a lowercase PostgreSQL identifier ([a-z_][a-z0-9_]*), got {value!r}"
        )
    if value in _RESERVED_PG_WORDS:
        raise RoleCheckError(f"remote database {label} uses reserved PostgreSQL name {value!r}")
    if not allow_pg_prefix and value.startswith("pg_"):
        raise RoleCheckError(f"remote database {label} must not start with reserved prefix 'pg_': {value!r}")
    return value


def _check_unit_text(text: str) -> str:
    for line in text.split("\n"):
        if not _UNIT_LINE_RE.fullmatch(line):
            raise RoleCheckError(f"refused to render systemd drop-in line with control characters: {line[:60]!r}")
    return text


def _normalize_cfg(cfg: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """Accept either flat `{mode, host, ..., roles: {...}}` or nested `{server: {...}, roles: {...}}`."""
    if not isinstance(cfg, Mapping):
        raise RoleCheckError("remote database configuration must be a mapping")

    server: dict[str, Any] = {}
    nested_server = cfg.get("server")
    if nested_server is not None:
        if not isinstance(nested_server, Mapping):
            raise RoleCheckError("remote database 'server' section must be a mapping")
        server.update(nested_server)
    for k, v in cfg.items():
        if k not in ("server", "roles"):
            server[k] = v

    raw_roles = cfg.get("roles")
    if raw_roles is not None and not isinstance(raw_roles, Mapping):
        raise RoleCheckError("remote database 'roles' section must be a mapping")

    roles: dict[str, str] = dict(DEFAULT_ROLES)
    if raw_roles:
        for role_key, role_name in raw_roles.items():
            if not isinstance(role_key, str) or not role_key.strip():
                raise RoleCheckError(f"invalid role key in remote database config: {role_key!r}")
            roles[role_key] = _check_pg_ident(role_name, f"role '{role_key}'")

    # Validate every role identifier and reject any shared role between processes or definers.
    seen: dict[str, str] = {}
    for role_key, role_name in roles.items():
        ident = _check_pg_ident(role_name, f"role '{role_key}'")
        prev = seen.get(ident)
        if prev is not None:
            raise RoleCheckError(
                f"remote database processes/roles {prev!r} and {role_key!r} must not share PostgreSQL role {ident!r}"
            )
        seen[ident] = role_key

    return server, roles


def _parse_pinned_ip(server: Mapping[str, Any]) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    raw = server.get("hostaddr")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = server.get("pinned_ip")
    if not isinstance(raw, str) or not raw.strip():
        raise RoleCheckError("remote database requires a pinned IP address ('hostaddr') for the helper drop-in")
    candidate = raw.strip()
    if "/" in candidate or "%" in candidate or _has_control_chars(candidate):
        raise RoleCheckError(
            f"remote database hostaddr must be a single pinned IP address without prefix or zone, got {raw!r}"
        )
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError as exc:
        raise RoleCheckError(f"remote database hostaddr is not a valid IP address: {raw!r}") from exc
    if ip.is_unspecified or ip.is_multicast:
        raise RoleCheckError(f"remote database hostaddr must be a unicast host address, got {raw!r}")
    return ip


def _validate_auth(server: Mapping[str, Any]) -> str:
    """Validate `auth`, `require_auth`, `channel_binding`, and `gssencmode`, returning 'cert' or 'scram-sha-256'."""
    auth = server.get("auth")
    require_auth = server.get("require_auth")
    channel_binding = server.get("channel_binding")
    gssencmode = server.get("gssencmode")

    if gssencmode is not None and gssencmode != "disable":
        raise RoleCheckError(f"remote database gssencmode must be 'disable', got {gssencmode!r}")

    effective_auth: str | None = None
    if auth is not None:
        if not isinstance(auth, str) or auth not in ALLOWED_AUTH:
            raise RoleCheckError(
                f"remote database auth must be 'scram-sha-256' or 'cert', got {auth!r}"
            )
        effective_auth = auth

    if require_auth is not None:
        if not isinstance(require_auth, str) or not require_auth.strip():
            raise RoleCheckError(f"remote database require_auth is invalid: {require_auth!r}")
        tokens = [tok.strip().lower() for tok in require_auth.split(",")]
        if any(not tok for tok in tokens):
            raise RoleCheckError(f"remote database require_auth contains empty method: {require_auth!r}")
        for tok in tokens:
            if tok.startswith("!"):
                raise RoleCheckError(
                    f"remote database require_auth negation {require_auth!r} is refused; "
                    "pin an explicit method ('scram-sha-256' or 'none' with auth='cert')"
                )
            if tok in FORBIDDEN_AUTH:
                raise RoleCheckError(f"remote database require_auth refuses {tok!r} authentication")

        if effective_auth == "cert":
            if tokens not in (["none"], ["cert"]):
                raise RoleCheckError(
                    f"remote database cert auth requires require_auth='none', got {require_auth!r}"
                )
        elif effective_auth == "scram-sha-256":
            if tokens != ["scram-sha-256"]:
                raise RoleCheckError(
                    f"remote database scram-sha-256 auth requires require_auth='scram-sha-256', got {require_auth!r}"
                )
        else:
            if tokens == ["scram-sha-256"]:
                effective_auth = "scram-sha-256"
            elif tokens == ["cert"]:
                effective_auth = "cert"
            else:
                raise RoleCheckError(
                    f"remote database require_auth must be 'scram-sha-256' (or auth='cert'), got {require_auth!r}"
                )

    if effective_auth is None:
        raise RoleCheckError("remote database auth is required ('scram-sha-256' or 'cert')")

    if channel_binding is not None:
        if not isinstance(channel_binding, str):
            raise RoleCheckError(f"remote database channel_binding must be a string, got {channel_binding!r}")
        if effective_auth == "scram-sha-256" and channel_binding != "require":
            raise RoleCheckError(
                f"remote database scram-sha-256 auth requires channel_binding='require', got {channel_binding!r}"
            )
        if channel_binding not in ("require", "prefer", "disable"):
            raise RoleCheckError(f"remote database channel_binding is invalid: {channel_binding!r}")

    return effective_auth


def _validate_tls(server: Mapping[str, Any]) -> None:
    sslmode = server.get("sslmode")
    if sslmode != REQUIRED_SSLMODE:
        raise RoleCheckError(f"remote database requires sslmode='verify-full', got {sslmode!r}")

    sslrootcert = server.get("sslrootcert")
    if not isinstance(sslrootcert, str) or not sslrootcert.strip():
        raise RoleCheckError("remote database requires an explicit sslrootcert CA bundle path")
    if _has_control_chars(sslrootcert) or sslrootcert != sslrootcert.strip():
        raise RoleCheckError(f"remote database sslrootcert contains invalid characters: {sslrootcert!r}")
    if sslrootcert.lower() == "system":
        raise RoleCheckError("remote database sslrootcert='system' is refused; pin an explicit CA bundle path")
    if not (sslrootcert.startswith("/") or Path(sslrootcert).is_absolute()):
        raise RoleCheckError(f"remote database sslrootcert must be an absolute path, got {sslrootcert!r}")

    min_tls = server.get("min_tls")
    ssl_min = server.get("ssl_min_protocol_version")
    if min_tls is not None and ssl_min is not None and min_tls != ssl_min:
        raise RoleCheckError(
            f"remote database min_tls ({min_tls!r}) conflicts with ssl_min_protocol_version ({ssl_min!r})"
        )
    chosen_tls = min_tls if min_tls is not None else ssl_min
    if chosen_tls is not None:
        if not isinstance(chosen_tls, str) or chosen_tls not in ALLOWED_MIN_TLS:
            raise RoleCheckError(
                f"remote database minimum TLS version must be 'TLSv1.2' or 'TLSv1.3', got {chosen_tls!r}"
            )


def _iter_members(raw: Any) -> Iterable[str]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (raw,)
    if isinstance(raw, Iterable):
        return tuple(str(item) for item in raw)
    raise RoleCheckError(f"invalid role membership list: {raw!r}")


def _validate_role_attrs(role_attrs: Mapping[str, Any], roles: Mapping[str, str]) -> None:
    if not isinstance(role_attrs, Mapping):
        raise RoleCheckError("role_attrs must be a mapping")
    if not role_attrs:
        return

    name_to_key = {v.lower(): k for k, v in roles.items()}
    configured_names_lower = set(name_to_key.keys())
    login_names_lower = {roles[k].lower() for k in LOGIN_ROLE_KEYS if k in roles}

    # Support either a single-role dict (e.g. from one pool connection self-check)
    # or a mapping of {role_name_or_key: attrs_dict} across multiple roles.
    is_single = any(k in _SINGLE_ROLE_ATTR_KEYS for k in role_attrs) or not all(
        isinstance(v, Mapping) for v in role_attrs.values()
    )
    if is_single:
        label = (
            role_attrs.get("rolname")
            or role_attrs.get("role")
            or role_attrs.get("expected_role")
            or role_attrs.get("configured_role")
            or role_attrs.get("process")
            or role_attrs.get("current_user")
            or "<role>"
        )
        entries: list[tuple[str, Mapping[str, Any]]] = [(str(label), role_attrs)]
    else:
        entries = [(str(k), v) for k, v in role_attrs.items()]

    for label, attrs in entries:
        process_hint = attrs.get("process")
        logical_key: str | None = None
        if isinstance(process_hint, str) and process_hint in roles:
            logical_key = process_hint
        elif label in roles:
            logical_key = label
        elif label.lower() in name_to_key:
            logical_key = name_to_key[label.lower()]
        elif isinstance(attrs.get("rolname"), str) and attrs["rolname"].lower() in name_to_key:
            logical_key = name_to_key[attrs["rolname"].lower()]

        if logical_key is not None:
            role_name = roles[logical_key]
        elif isinstance(attrs.get("rolname"), str) and attrs["rolname"]:
            role_name = attrs["rolname"]
        else:
            role_name = label

        # 1. Every configured role (runtime, owner, backup, and definers) must lack super/admin flags.
        for flag in _PRIVILEGED_ROLE_ATTRS:
            if bool(attrs.get(flag)):
                raise RoleCheckError(f"remote PostgreSQL role {role_name!r} must not have {flag}")

        is_owner = (logical_key == "owner") or bool(attrs.get("is_owner"))
        is_definer = (logical_key in DEFINER_ROLE_KEYS) or bool(attrs.get("is_definer"))
        if "is_runtime" in attrs:
            is_runtime = bool(attrs["is_runtime"])
        else:
            is_runtime = not is_owner and not is_definer

        # 2. Definer roles must be NOLOGIN.
        if is_definer and "rolcanlogin" in attrs and bool(attrs["rolcanlogin"]):
            raise RoleCheckError(f"remote definer role {role_name!r} must be NOLOGIN")

        # 3. Runtime roles must never own any object.
        if is_runtime:
            owns_flag = bool(attrs.get("owns_objects"))
            owned_objs = attrs.get("owned_objects")
            owned_count = attrs.get("owned_count")
            if owns_flag or bool(owned_objs) or (owned_count is not None and int(owned_count) > 0):
                raise RoleCheckError(f"remote runtime role {role_name!r} must not own any database objects")

        # 4. Runtime roles must never be members of another configured role or privileged pg_* role.
        if is_runtime:
            if bool(attrs.get("is_member_of_configured_role")):
                raise RoleCheckError(f"remote runtime role {role_name!r} must not be a member of another configured role")
            raw_members = attrs.get("member_of") if "member_of" in attrs else attrs.get("memberships")
            allowed_predefined = {"pg_use_reserved_connections"} if logical_key == "helper_w" else set()
            for member in _iter_members(raw_members):
                m_low = member.strip().lower()
                if not m_low or m_low == role_name.lower():
                    continue
                if m_low in configured_names_lower:
                    raise RoleCheckError(
                        f"remote runtime role {role_name!r} must not be a member of configured role {member!r}"
                    )
                if m_low.startswith("pg_") and m_low not in allowed_predefined:
                    raise RoleCheckError(
                        f"remote runtime role {role_name!r} must not be a member of predefined role {member!r}"
                    )

        # 5. current_user and session_user must match the configured role for this process.
        expected = attrs.get("expected_role") or attrs.get("configured_role")
        if not expected and logical_key is not None:
            expected = roles[logical_key]
        elif not expected and isinstance(attrs.get("rolname"), str) and attrs["rolname"]:
            expected = attrs["rolname"]

        cur_user = attrs.get("current_user")
        ses_user = attrs.get("session_user")
        if cur_user is not None:
            if not isinstance(cur_user, str) or not cur_user:
                raise RoleCheckError(f"invalid current_user value: {cur_user!r}")
            if expected and cur_user != expected:
                raise RoleCheckError(
                    f"remote database current_user {cur_user!r} differs from configured role {expected!r}"
                )
            if cur_user.lower() not in login_names_lower:
                raise RoleCheckError(
                    f"remote database current_user {cur_user!r} is not a configured login role"
                )
        if ses_user is not None:
            if not isinstance(ses_user, str) or not ses_user:
                raise RoleCheckError(f"invalid session_user value: {ses_user!r}")
            if cur_user is not None and ses_user != cur_user:
                raise RoleCheckError(
                    f"remote database session_user {ses_user!r} differs from current_user {cur_user!r}"
                )
            if expected and ses_user != expected:
                raise RoleCheckError(
                    f"remote database session_user {ses_user!r} differs from configured role {expected!r}"
                )


def validate_remote_config(
    cfg: dict[str, Any],
    *,
    server_version_num: int | None = None,
    server_encoding: str | None = None,
    role_attrs: dict[str, Any] | None = None,
) -> None:
    """Authoritative §7.5 validator for remote PostgreSQL server configuration and live server checks.

    Raises `RoleCheckError` on any violation.
    """
    server, roles = _normalize_cfg(cfg)

    mode = server.get("mode")
    if mode not in (None, "", "remote"):
        raise RoleCheckError(f"validate_remote_config requires mode='remote', got {mode!r}")

    host = server.get("host")
    if not isinstance(host, str) or not host.strip() or not _HOST_RE.fullmatch(host.strip()):
        raise RoleCheckError(f"remote database requires a valid hostname ('host'), got {host!r}")

    _parse_pinned_ip(server)

    port = server.get("port")
    if port is not None and port != "":
        if isinstance(port, bool):
            raise RoleCheckError(f"remote database port must be an integer 1..65535, got {port!r}")
        try:
            port_int = int(port)
        except (TypeError, ValueError) as exc:
            raise RoleCheckError(f"remote database port must be an integer 1..65535, got {port!r}") from exc
        if not (1 <= port_int <= 65535):
            raise RoleCheckError(f"remote database port must be in 1..65535, got {port_int}")

    if "dbname" in server and server["dbname"] is not None:
        _check_pg_ident(server["dbname"], "dbname", allow_pg_prefix=False)

    _validate_tls(server)
    _validate_auth(server)

    if server_version_num is not None:
        if isinstance(server_version_num, bool) or not isinstance(server_version_num, int):
            raise RoleCheckError(f"remote PostgreSQL server_version_num must be an int, got {server_version_num!r}")
        if server_version_num < MIN_SERVER_VERSION_NUM:
            raise RoleCheckError(
                f"remote PostgreSQL server version {server_version_num} is older than 16 "
                f"(minimum {MIN_SERVER_VERSION_NUM})"
            )

    if server_encoding is not None:
        if not isinstance(server_encoding, str) or server_encoding.strip().upper() != REQUIRED_ENCODING:
            raise RoleCheckError(
                f"remote PostgreSQL server_encoding must be {REQUIRED_ENCODING}, got {server_encoding!r}"
            )

    if role_attrs is not None:
        _validate_role_attrs(role_attrs, roles)


def _cred_dir(server: Mapping[str, Any]) -> str:
    raw = server.get("credentials_dir")
    if raw is None or raw == "":
        if "cred_dir" in server:
            raw = server["cred_dir"]
        else:
            raw = DEFAULT_CRED_DIR
    if not isinstance(raw, str) or not raw.strip():
        raise RoleCheckError(f"remote database credentials_dir/cred_dir must be a non-empty path, got {raw!r}")
    path = raw.strip().rstrip("/")
    if not path.startswith("/") or ":" in path or any(ch.isspace() for ch in path) or _has_control_chars(path):
        raise RoleCheckError(f"remote database credentials_dir/cred_dir contains invalid characters: {raw!r}")
    return path


def render_remote_dropins(cfg: dict[str, Any]) -> dict[Path, str]:
    """Render per-unit `41-enterprise-db-remote.conf` systemd drop-ins for remote PostgreSQL (§7.5).

    - `filament-kit.service`: `LoadCredential=` for `service_r` and `service_w` only + pinned `IPAddressAllow=`.
    - `filament-kit-web.service`: `LoadCredential=` for `web_r` only + pinned `IPAddressAllow=`.
    - `filament-kit-setup@.service`: network drop-in opening access strictly to `<pinned>/<prefixlen>`
      (root reads `helper_*`, `owner.*`, and `backup.*` credentials directly from `/etc/filament-kit/enterprise/db/`).
    """
    validate_remote_config(cfg)
    server, _roles = _normalize_cfg(cfg)

    auth = _validate_auth(server)
    pinned_ip = _parse_pinned_ip(server)
    pinned_cidr = f"{pinned_ip}/{pinned_ip.max_prefixlen}"
    cred_dir = _cred_dir(server)
    systemd_dir = Path(str(server.get("systemd_dir") or DEFAULT_SYSTEMD_DIR))

    kit_lines = [
        "# Written by spoolwarden modules apply: remote enterprise database credentials and address",
        "[Service]",
    ]
    web_lines = [
        "# Written by spoolwarden modules apply: remote enterprise database credentials and address",
        "[Service]",
    ]

    if auth == "cert":
        kit_lines.extend([
            f"LoadCredential=db_r.crt:{cred_dir}/service_r.crt",
            f"LoadCredential=db_r.key:{cred_dir}/service_r.key",
            f"LoadCredential=db_w.crt:{cred_dir}/service_w.crt",
            f"LoadCredential=db_w.key:{cred_dir}/service_w.key",
        ])
        web_lines.extend([
            f"LoadCredential=db_r.crt:{cred_dir}/web_r.crt",
            f"LoadCredential=db_r.key:{cred_dir}/web_r.key",
        ])
    else:
        kit_lines.extend([
            f"LoadCredential=db_r.pass:{cred_dir}/service_r.pass",
            f"LoadCredential=db_w.pass:{cred_dir}/service_w.pass",
        ])
        web_lines.append(f"LoadCredential=db_r.pass:{cred_dir}/web_r.pass")

    kit_lines.append(f"IPAddressAllow={pinned_cidr}")
    web_lines.append(f"IPAddressAllow={pinned_cidr}")

    helper_lines = [
        "# Written by spoolwarden modules apply: remote enterprise database network access for root helper",
        "[Service]",
        "PrivateNetwork=no",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "IPAddressDeny=any",
        f"IPAddressAllow={pinned_cidr}",
    ]

    return {
        systemd_dir / "filament-kit.service.d" / DROPIN_FILENAME: _check_unit_text("\n".join(kit_lines) + "\n"),
        systemd_dir / "filament-kit-web.service.d" / DROPIN_FILENAME: _check_unit_text("\n".join(web_lines) + "\n"),
        systemd_dir / "filament-kit-setup@.service.d" / DROPIN_FILENAME: _check_unit_text("\n".join(helper_lines) + "\n"),
    }


def render_inventory_dropins(cfg: dict[str, Any], units: Iterable[str],
                             source_exists: Callable[[str], bool]) -> dict[Path, str]:
    """`41-enterprise-db-remote.conf` for each inventory unit: its two roles' credentials and the pinned address.

    A `LoadCredential=` line is written only when its source exists, with a default beside it: a source that goes
    missing later never stops the inventory, which uses its own file until the move to PostgreSQL."""
    validate_remote_config(cfg)
    server, _roles = _normalize_cfg(cfg)
    suffixes = ("crt", "key") if _validate_auth(server) == "cert" else ("pass",)
    pinned_ip = _parse_pinned_ip(server)
    cred_dir = _cred_dir(server)
    lines = [
        "# Written by spoolwarden modules apply: remote enterprise database credentials and address",
        "[Service]",
    ]
    for key in ("inventory_r", "inventory_w"):
        for suffix in suffixes:
            lines.extend(inventory_credential_lines(f"{key}.{suffix}", f"{cred_dir}/{key}.{suffix}", source_exists))
    lines.append(f"IPAddressAllow={pinned_ip}/{pinned_ip.max_prefixlen}")
    text = _check_unit_text("\n".join(lines) + "\n")
    systemd_dir = Path(str(server.get("systemd_dir") or DEFAULT_SYSTEMD_DIR))
    return {systemd_dir / f"{unit}.d" / DROPIN_FILENAME: text for unit in units}


def inventory_credential_lines(name: str, source: str, source_exists: Callable[[str], bool]) -> list[str]:
    """The unit lines that load one inventory credential with its "missing" default; none without a source file."""
    if not source_exists(source):
        return []
    return [f"LoadCredential={name}:{source}", f"SetCredential={name}:{MISSING_CREDENTIAL}"]


DATASTORE_CHECK_UNIT = "spoolwarden-datastore-check.service"   # the root mode check oneshot


def render_check_remote_dropin(cfg: dict[str, Any]) -> dict[Path, str]:
    """The mode check's `41-enterprise-db-remote.conf`: `[Unit]` network lines only, so the boot
    check waits for the network only where the database is remote. Written beside render_remote_dropins' three and
    removed with them in the local and off branches."""
    server, _roles = _normalize_cfg(cfg)
    systemd_dir = Path(str(server.get("systemd_dir") or DEFAULT_SYSTEMD_DIR))
    text = ("# Written by spoolwarden modules apply: the database mode check waits for the network (remote database)\n"
            "[Unit]\nWants=network-online.target\nAfter=network-online.target\n")
    return {systemd_dir / f"{DATASTORE_CHECK_UNIT}.d" / DROPIN_FILENAME: _check_unit_text(text)}


def _client_cidr(server: Mapping[str, Any]) -> str:
    raw_cidr = server.get("client_cidr")
    if isinstance(raw_cidr, str) and raw_cidr.strip():
        try:
            net = ipaddress.ip_network(raw_cidr.strip(), strict=False)
        except ValueError as exc:
            raise RoleCheckError(f"remote database client_cidr is invalid: {raw_cidr!r}") from exc
        return str(net)
    raw_hub_ip = server.get("hub_ip")
    if isinstance(raw_hub_ip, str) and raw_hub_ip.strip():
        try:
            ip = ipaddress.ip_address(raw_hub_ip.strip())
        except ValueError as exc:
            raise RoleCheckError(f"remote database hub_ip is invalid: {raw_hub_ip!r}") from exc
        return f"{ip}/{ip.max_prefixlen}"
    return "<hub-ip>/32"


def render_catalog_acl(roles: Mapping[str, str]) -> list[str]:
    """The SQL lines, run as a superuser connected to the Enterprise database, that revoke PUBLIC EXECUTE on every
    overload of CATALOG_REVOKED_FUNCTIONS and give XACT_LOCK_FUNCTION back to XACT_LOCK_ROLE_KEYS' roles.
    bootstrap.sql carries these lines for the default role names."""
    names = list(CATALOG_REVOKED_FUNCTIONS)
    name_lines = [
        "         " + ", ".join(f"'{n}'" for n in names[i:i + 4]) + ("," if i + 4 < len(names) else "")
        for i in range(0, len(names), 4)
    ]
    grantees = ", ".join(roles[k] for k in XACT_LOCK_ROLE_KEYS)
    return [
        "DO $$",
        "DECLARE",
        "  f regprocedure;",
        "BEGIN",
        "  FOR f IN",
        "    SELECT p.oid::regprocedure",
        "      FROM pg_catalog.pg_proc p",
        "     WHERE p.pronamespace = 'pg_catalog'::regnamespace",
        "       AND p.proname IN (",
        *name_lines,
        "       )",
        "  LOOP",
        "    EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', f);",
        "  END LOOP;",
        "END $$;",
        f"GRANT EXECUTE ON FUNCTION {XACT_LOCK_FUNCTION} TO {grantees};",
    ]


def render_dba_script(cfg: dict[str, Any]) -> str:
    """Render the complete PostgreSQL 16+ DBA setup script for a remote Enterprise database (§7.5).

    Creates all 13 roles (including `mint` and `pg_use_reserved_connections WITH INHERIT TRUE`),
    the UTF-8 UTC database, per-role timeouts/read-only/search_path settings, and the exact
    `hostssl` `pg_hba.conf` entry as a trailing comment block. Like bootstrap.sql it can be run again: it creates
    only what is absent and then sets every attribute. It contains no secret.
    """
    validate_remote_config(cfg)
    server, roles = _normalize_cfg(cfg)

    auth = _validate_auth(server)
    raw_dbname = server.get("dbname")
    dbname = _check_pg_ident(DEFAULT_DBNAME if raw_dbname is None else raw_dbname, "dbname")
    client_cidr = _client_cidr(server)

    owner = roles["owner"]
    views = roles["views"]
    ctx = roles["ctx"]
    mint = roles["mint"]
    api = roles["api"]
    helper_w = roles["helper_w"]
    connect_roles = ", ".join(roles[key] for key in RUNTIME_ROLE_KEYS)

    lines: list[str] = [
        "-- Spoolwarden Enterprise remote PostgreSQL 16+ DBA setup script (spec §7.5)",
        "-- Run with psql as a database superuser against the 'postgres' database (autocommit mode);",
        "-- its last step connects to the Enterprise database. It is safe to run again: after an update, run the new",
        "-- script to add the roles that are missing. Existing roles keep their passwords.",
        "\\set ON_ERROR_STOP on",
        "",
    ]

    for key in ALL_ROLE_KEYS:
        role = roles[key]
        lines.append(f"SELECT 'CREATE ROLE {role}' WHERE NOT EXISTS "
                     f"(SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{role}') \\gexec")
        if key in DEFINER_ROLE_KEYS:
            lines.append(
                f"ALTER ROLE {role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOREPLICATION NOBYPASSRLS NOINHERIT;"
            )
        else:
            limit = ROLE_LIMITS[key]
            lines.append(
                f"ALTER ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                f"NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT {limit};"
            )

    lines.append("")
    if auth == "cert":
        lines.append("-- Certificate auth: issue one client certificate per login role with CN = role name.")
    else:
        lines.append(f"-- SCRAM-SHA-256 auth: run \\password <role> for each of the {len(LOGIN_ROLE_KEYS)} login roles.")

    lines.extend([
        "",
        f"GRANT {views} TO {owner} WITH INHERIT FALSE, SET TRUE;",
        f"GRANT {ctx} TO {owner} WITH INHERIT FALSE, SET TRUE;",
        f"GRANT {mint} TO {owner} WITH INHERIT FALSE, SET TRUE;",
        f"GRANT {api} TO {owner} WITH INHERIT FALSE, SET TRUE;",
        f"GRANT pg_use_reserved_connections TO {helper_w}, {owner} WITH INHERIT TRUE;",
        "",
        f"SELECT 'CREATE DATABASE {dbname} OWNER {owner} ENCODING ''UTF8'' LC_COLLATE ''C'' LC_CTYPE ''C'' "
        "TEMPLATE template0'",
        f" WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_database WHERE datname = '{dbname}') \\gexec",
        f"ALTER DATABASE {dbname} SET timezone = 'UTC';",
        f"REVOKE ALL ON DATABASE {dbname} FROM PUBLIC;",
        f"GRANT CONNECT ON DATABASE {dbname} TO {connect_roles};",
        "",
    ])

    for key in LOGIN_ROLE_KEYS:
        role = roles[key]
        for setting, value in ROLE_SETTINGS[key]:
            lines.append(f"ALTER ROLE {role} SET {setting} = {value};")

    lines.extend([
        "",
        "-- In the Enterprise database itself (psql): no login role may take advisory locks or write large objects.",
        f"\\connect {dbname}",
        *render_catalog_acl(roles),
    ])

    login_roles_csv = ",".join(roles[k] for k in LOGIN_ROLE_KEYS)
    lines.extend([
        "",
        "-- Add this TLS-only entry to pg_hba.conf (one Hub source address) and reload PostgreSQL:",
        f"-- hostssl  {dbname}  {login_roles_csv}  {client_cidr}  {auth}",
    ])

    return "\n".join(lines) + "\n"


def render_dba_drop_script(cfg: dict[str, Any]) -> str:
    """Render the PostgreSQL 16+ DBA uninstall script dropping the database and all 13 roles (§15.3)."""
    server, roles = _normalize_cfg(cfg)

    raw_dbname = server.get("dbname")
    dbname = _check_pg_ident(DEFAULT_DBNAME if raw_dbname is None else raw_dbname, "dbname")

    drop_order: tuple[str, ...] = (
        "service_r",
        "service_w",
        "web_r",
        "helper_r",
        "helper_w",
        "backup",
        "inventory_r",
        "inventory_w",
        "owner",
        "views",
        "ctx",
        "mint",
        "api",
    )

    lines: list[str] = [
        "-- Spoolwarden Enterprise remote PostgreSQL uninstall script (spec §15.3)",
        "-- Run as a database superuser against the 'postgres' database (autocommit mode).",
        "",
        f"DROP DATABASE IF EXISTS {dbname} WITH (FORCE);",
        "",
    ]
    for key in drop_order:
        lines.append(f"DROP ROLE IF EXISTS {roles[key]};")

    lines.extend([
        "",
        f"-- Remove the hostssl pg_hba.conf entry for database '{dbname}' and reload PostgreSQL.",
    ])

    return "\n".join(lines) + "\n"
