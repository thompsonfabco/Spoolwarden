"""Parse /etc/filament-kit/enterprise/database.xml and build libpq connection parameters."""
from __future__ import annotations

import logging
import os
import stat
import threading
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from ... import config, modules
from . import server_ca
from .errors import RoleCheckError, StoreUnavailable
from .types import ProcessName

log = logging.getLogger("spoolwarden.enterprise.store.conninfo")

DEFAULT_ROLES: dict[str, str] = {    # role key -> role name where database.xml names none
    "service_r": "sw_service_r",
    "service_w": "sw_service_w",
    "web_r": "sw_web_r",
    "helper_r": "sw_helper_r",
    "helper_w": "sw_helper_w",
    "owner": "sw_owner",
    "backup": "sw_backup",
    "inventory_r": "sw_inventory_r",
    "inventory_w": "sw_inventory_w",
    "views": "sw_views",
    "ctx": "sw_ctx",
    "mint": "sw_mint",
    "api": "sw_api",
}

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

# Absent on a remote database until its administrator runs the role script of this version; nothing is rendered for them.
OPTIONAL_ROLE_KEYS: tuple[str, ...] = ("inventory_r", "inventory_w")
READ_ONLY_LOGIN_KEYS: tuple[str, ...] = ("service_r", "web_r", "helper_r", "backup", "inventory_r")  # read-only sessions
DEFINER_ROLE_KEYS: tuple[str, ...] = ("views", "ctx", "mint", "api")
ALL_ROLE_KEYS: tuple[str, ...] = LOGIN_ROLE_KEYS + DEFINER_ROLE_KEYS

PROCESS_ROLE_MAP: dict[ProcessName, tuple[str, str | None]] = {    # process -> (read role key, write role key)
    "service": ("service_r", "service_w"),
    "web": ("web_r", None),
    "helper": ("helper_r", "helper_w"),
    "owner": ("owner", "owner"),
    "backup": ("backup", None),
    "inventory": ("inventory_r", "inventory_w"),
}

_SYSTEMD_CRED_PREFIX: dict[str, tuple[str, ...]] = {    # role key -> names its unit credentials may have
    "service_r": ("db_r", "service_r"),
    "service_w": ("db_w", "service_w"),
    "web_r": ("web_r", "db_r"),
    "helper_r": ("helper_r",),
    "helper_w": ("helper_w",),
    "owner": ("owner",),
    "backup": ("backup",),
    "inventory_r": ("inventory_r",),
    "inventory_w": ("inventory_w",),
}

DATABASE_XML_CREDENTIAL = "database.xml"    # the unit credential that carries database.xml to the inventory account
# The SetCredential= default of every inventory credential: systemd passes it when the source file is gone, so the
# unit still starts. A credential with this content counts as missing.
MISSING_CREDENTIAL = "spoolwarden-missing"

DEFAULT_PREPARE_THRESHOLD: int = 5
_UNSET = object()


def database_xml_path() -> Path:
    """Return the path to database.xml (respecting FK_ETC)."""
    return config.paths().etc / "enterprise" / "database.xml"


def restore_pending_path() -> Path:
    """Return the path to the host restore-pending.xml marker (respecting FK_ETC)."""
    return config.paths().etc / "enterprise" / "restore-pending.xml"


def credentials_dir_path() -> Path:
    """Return the default directory holding remote PostgreSQL client credentials."""
    return config.paths().etc / "enterprise" / "db"


def read_restore_pending_file(path: Path | None = None) -> tuple[str, str] | None:
    """Return (restore_id, step) if restore-pending.xml exists, else None.

    Fails closed: if the file exists (including a symlink or unreadable/corrupt file),
    returns ("", "unknown") rather than None so the store stays closed.
    """
    target = path if path is not None else restore_pending_path()
    # lstat, not Path.exists: from Python 3.13 that answers False for a path it may not search (EACCES), so only
    # "no such file" counts as absent
    try:
        os.lstat(target)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return ("", "unknown")
    try:
        text = target.read_text(encoding="utf-8")
        root = DET.fromstring(text)
        restore_id = (root.attrib.get("restore_id") or "").strip()
        step = (root.attrib.get("step") or "unknown").strip() or "unknown"
        return (restore_id, step)
    except (OSError, DefusedXmlException, ET.ParseError, ValueError):
        return ("", "unknown")


def _parse_prepare_threshold(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return DEFAULT_PREPARE_THRESHOLD
    norm = raw.strip().lower()
    if norm in ("none", "off", "disabled", "false"):
        return None
    try:
        val = int(norm)
    except ValueError as exc:
        raise RoleCheckError(
            f"invalid prepare_threshold in database.xml: {raw!r}",
            check="prepare_threshold",
        ) from exc
    if val < 0:
        raise RoleCheckError(
            f"prepare_threshold must be >= 0 or 'none', got {val}",
            check="prepare_threshold",
        )
    return val


def _parse_port(raw: str | None, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        port = int(raw.strip())
    except ValueError as exc:
        raise RoleCheckError(f"invalid port in database.xml: {raw!r}", check="port") from exc
    if not (1 <= port <= 65535):
        raise RoleCheckError(f"port out of range in database.xml: {port}", check="port")
    return port


def _parse_optional_int(raw: str | None, name: str) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise RoleCheckError(f"invalid {name} in database.xml: {raw!r}", check=name) from exc


def _validate_remote_delegate(
    cfg_dict: dict[str, Any],
    *,
    server_version_num: int | None = None,
    server_encoding: str | None = None,
    role_attrs: dict[str, Any] | None = None,
) -> None:
    """Delegate all §7.5 remote-mode security refusals to remote.validate_remote_config."""
    try:
        from . import remote
    except ImportError as exc:
        raise RoleCheckError(
            "remote PostgreSQL validator (enterprise.store.remote) is not available",
            check="remote_validator",
        ) from exc
    remote.validate_remote_config(
        cfg_dict,
        server_version_num=server_version_num,
        server_encoding=server_encoding,
        role_attrs=role_attrs,
    )


@dataclass(frozen=True)
class DatabaseConfig:
    mode: Literal["local", "remote"]
    dbname: str
    port: int
    roles: dict[str, str]
    cluster: str = "spoolwarden"
    major: int | None = None
    socket_dir: str = "/run/spoolwarden-db"
    host: str = ""
    hostaddr: str = ""
    sslmode: str = ""
    sslrootcert: str = ""
    auth: str = ""
    require_auth: str = ""
    min_tls: str = "TLSv1.2"
    credentials_dir: str = ""
    prepare_threshold: int | None = DEFAULT_PREPARE_THRESHOLD
    raw: dict[str, Any] = field(default_factory=dict)


def parse_database_xml(xml_text: str) -> DatabaseConfig:
    """Parse database.xml text into a validated DatabaseConfig."""
    try:
        root = DET.fromstring(xml_text)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise RoleCheckError(f"invalid database.xml: {exc}", check="database_xml") from exc

    if root.tag != "enterprise-database":
        raise RoleCheckError(
            f"unexpected database.xml root element: {root.tag!r}",
            check="database_xml",
        )

    server_el = root.find("server")
    if server_el is None:
        raise RoleCheckError("database.xml missing <server> element", check="database_xml")

    mode_raw = (server_el.attrib.get("mode") or "").strip().lower()
    if mode_raw not in ("local", "remote"):
        raise RoleCheckError(
            f"database.xml <server mode> must be 'local' or 'remote', got {mode_raw!r}",
            check="mode",
        )
    mode: Literal["local", "remote"] = "local" if mode_raw == "local" else "remote"

    dbname = (server_el.attrib.get("dbname") or "spoolwarden").strip()
    if not dbname:
        raise RoleCheckError("database.xml dbname must not be empty", check="dbname")

    default_port = 5433 if mode == "local" else 5432
    port = _parse_port(server_el.attrib.get("port"), default_port)

    pool_el = root.find("pool")
    prep_raw = server_el.attrib.get("prepare_threshold")
    if prep_raw is None and pool_el is not None:
        prep_raw = pool_el.attrib.get("prepare_threshold")
    prepare_threshold = _parse_prepare_threshold(prep_raw)

    roles = dict(DEFAULT_ROLES)
    roles_el = root.find("roles")
    if roles_el is not None:
        for key in ALL_ROLE_KEYS:
            if key in roles_el.attrib:
                val = (roles_el.attrib.get(key) or "").strip()
                if not val:
                    raise RoleCheckError(
                        f"database.xml role {key!r} must not be empty",
                        check="roles",
                    )
                roles[key] = val

    seen_roles: dict[str, str] = {}
    for key in ALL_ROLE_KEYS:
        rname = roles[key]
        if rname in seen_roles:
            raise RoleCheckError(
                f"duplicate role {rname!r} shared by {seen_roles[rname]!r} and {key!r}",
                check="shared_role",
            )
        seen_roles[rname] = key

    if mode == "local":
        cluster = (server_el.attrib.get("cluster") or "spoolwarden").strip()
        major = _parse_optional_int(server_el.attrib.get("major"), "major")
        socket_dir = (server_el.attrib.get("socket_dir") or "/run/spoolwarden-db").strip()
        if not socket_dir:
            raise RoleCheckError("database.xml local socket_dir must not be empty", check="socket_dir")
        local_host = (server_el.attrib.get("host") or "").strip()
        raw_cfg: dict[str, Any] = {
            "mode": "local",
            "cluster": cluster,
            "major": major,
            "socket_dir": socket_dir,
            "host": local_host,
            "port": port,
            "dbname": dbname,
            "roles": dict(roles),
            "prepare_threshold": prepare_threshold,
        }
        return DatabaseConfig(
            mode="local",
            dbname=dbname,
            port=port,
            roles=roles,
            cluster=cluster,
            major=major,
            socket_dir=socket_dir,
            host=local_host,
            prepare_threshold=prepare_threshold,
            raw=raw_cfg,
        )

    host = (server_el.attrib.get("host") or "").strip()
    hostaddr = (server_el.attrib.get("hostaddr") or "").strip()
    sslmode = (server_el.attrib.get("sslmode") or "").strip()
    sslrootcert = (server_el.attrib.get("sslrootcert") or "").strip()
    auth = (server_el.attrib.get("auth") or "").strip().lower()
    min_tls = (server_el.attrib.get("min_tls") or "TLSv1.2").strip()
    credentials_dir = (server_el.attrib.get("credentials_dir") or "").strip()

    explicit_require_auth = (server_el.attrib.get("require_auth") or "").strip().lower()
    if explicit_require_auth:
        require_auth = explicit_require_auth
    elif auth == "cert":
        require_auth = "none"
    elif auth in ("scram", "scram-sha-256"):
        require_auth = "scram-sha-256"
    else:
        require_auth = auth

    raw_cfg = dict(server_el.attrib)
    raw_cfg.update({
        "mode": "remote",
        "host": host,
        "hostaddr": hostaddr,
        "port": port,
        "dbname": dbname,
        "sslmode": sslmode,
        "sslrootcert": sslrootcert,
        "auth": auth,
        "require_auth": require_auth,
        "min_tls": min_tls,
        "credentials_dir": credentials_dir,
        "roles": dict(roles),
        "prepare_threshold": prepare_threshold,
    })

    _validate_remote_delegate(raw_cfg)

    return DatabaseConfig(
        mode="remote",
        dbname=dbname,
        port=port,
        roles=roles,
        host=host,
        hostaddr=hostaddr,
        sslmode=sslmode,
        sslrootcert=sslrootcert,
        auth=auth,
        require_auth=require_auth,
        min_tls=min_tls,
        credentials_dir=credentials_dir,
        prepare_threshold=prepare_threshold,
        raw=raw_cfg,
    )


def _database_xml_credential() -> Path | None:
    """The unit credential that carries database.xml (the inventory units, whose account cannot read the file)."""
    folder = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    credential = Path(folder) / DATABASE_XML_CREDENTIAL if folder else None
    return credential if credential is not None and credential.is_file() else None


def inventory_credential_lines(name: str, source: str, source_exists: Callable[[str], bool]) -> list[str]:
    """The unit lines that load one inventory credential with its "missing" default; none without a source file."""
    if not source_exists(source):
        return []
    return [f"LoadCredential={name}:{source}", f"SetCredential={name}:{MISSING_CREDENTIAL}"]


def _is_missing_credential(path: Path) -> bool:
    """The credential is absent, or systemd passed the default because its source file is gone."""
    try:
        with path.open("rb") as fh:
            return fh.read(len(MISSING_CREDENTIAL) + 2).strip() == MISSING_CREDENTIAL.encode("ascii")
    except FileNotFoundError:
        return True
    except OSError:
        return False    # there, but unreadable: the connection reports it


def server_is_remote() -> bool:
    """Whether database.xml names another machine's server, which no command here starts or restarts. False when it
    cannot be read."""
    try:
        return load_config().mode == "remote"
    except Exception:  # noqa: BLE001 - the words for the Hub's own cluster then
        return False


def load_config(path: Path | None = None) -> DatabaseConfig:
    """Read and parse /etc/filament-kit/enterprise/database.xml, or the unit credential that carries it."""
    target = path if path is not None else database_xml_path()
    if target == database_xml_path():
        target = _database_xml_credential() or target
    try:
        xml_text = target.read_text(encoding="utf-8")
        if xml_text.strip() == MISSING_CREDENTIAL:
            raise FileNotFoundError(target)
    except FileNotFoundError as exc:
        raise StoreUnavailable(
            f"Enterprise database configuration not found: {target}",
            reason="config_missing",
        ) from exc
    except OSError as exc:
        raise StoreUnavailable(
            f"Cannot read Enterprise database configuration {target}: {exc}",
            reason="config_unreadable",
        ) from exc
    return parse_database_xml(xml_text)


# The database.xml paths whose absence this process has already reported (one event per path until it is back).
_MISSING_REPORTED: set[str] = set()
_MISSING_LOCK = threading.Lock()
_PASSFILES: dict[tuple[str, int, int, int], int] = {}    # a credential as first seen -> the memory copy's descriptor
_PASSFILES_LOCK = threading.Lock()                        # guards _PASSFILES


def _enterprise_on() -> bool:
    """The module is enabled. Only then is the refusal also spooled; with it off (or its state unknown) nothing is
    written, no event, no spool file and no folder, as the base install without Enterprise."""
    from ... import datastore_mode

    try:
        return datastore_mode.enterprise_auth_forced() or "enterprise" in modules.enabled(config.load_bootstrap())
    except Exception:  # noqa: BLE001 - not shown to be on: the refusal stands, nothing is spooled
        return False


def _report_config_missing(target: Path, process: str) -> None:
    """Write the `enterprise.db_config_missing` event to the audit spool: without database.xml no database can be
    reached, so the spool is the only place it can go. Once per path per process, and only with the module enabled;
    never raises."""
    if not _enterprise_on():
        return
    from ... import datastore_mode
    if datastore_mode.read_mode().mode == datastore_mode.HOME:
        return          # no database was ever set up here (a first install, before `enterprise_db`): nothing is missing
    key = str(target)
    with _MISSING_LOCK:
        if key in _MISSING_REPORTED:
            return
        _MISSING_REPORTED.add(key)
    try:
        from . import audit_spool

        root = getattr(os, "geteuid", lambda: -1)() == 0
        audit_spool.spool_event(
            kind="enterprise.db_config_missing",
            severity="bad",
            subject={"type": "hub", "id": "enterprise", "name": "Enterprise"},
            actor={"type": "service", "id": process or "store", "name": process or "store"},
            data={"process": process or "store", "path": key, "reason": "config_missing"},
            source="root" if root else "service",
        )
    except Exception as exc:  # noqa: BLE001 - the refusal stands whether or not the event could be written
        log.error("enterprise.db_config_missing could not be spooled: %s", exc)


def require_config(path: Path | None = None, *, process: str = "") -> DatabaseConfig:
    """`load_config` for a path that is about to connect. A missing database.xml fails closed: StoreUnavailable
    with reason `config_missing` and one `enterprise.db_config_missing` audit event. There is no fallback: no host
    cluster is looked up (pg_lsclusters) and no default socket or port is tried."""
    target = path if path is not None else database_xml_path()
    try:
        cfg = load_config(target)
    except StoreUnavailable as exc:
        if getattr(exc, "reason", "") == "config_missing":
            _report_config_missing(target, process)
        raise
    with _MISSING_LOCK:
        _MISSING_REPORTED.discard(str(target))
    return cfg


def config_missing_refusal(path: Path | None = None, *, process: str = "") -> StoreUnavailable:
    """The refusal `require_config` raises, for a caller that found database.xml absent by its own reader."""
    target = path if path is not None else database_xml_path()
    _report_config_missing(target, process)
    return StoreUnavailable(f"Enterprise database configuration not found: {target}", reason="config_missing")


def _resolve_credential_file(cfg: DatabaseConfig, role_key: str, suffix: str) -> str:
    """Locate a per-role remote credential in systemd CREDENTIALS_DIRECTORY or etc/enterprise/db/."""
    cred_dir_env = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir_env:
        cred_base = Path(cred_dir_env)
        for prefix in _SYSTEMD_CRED_PREFIX.get(role_key, (role_key,)):
            candidate = cred_base / f"{prefix}.{suffix}"
            if not _is_missing_credential(candidate):
                return _private_passfile(candidate) if suffix == "pass" else str(candidate)
    base_dir = Path(cfg.credentials_dir) if cfg.credentials_dir else credentials_dir_path()
    path = base_dir / f"{role_key}.{suffix}"
    try:
        os.stat(path)
    except PermissionError as exc:      # root's folder, and no credential: libpq would only say that the login failed
        raise StoreUnavailable(f"This process was not given the database file {path}",
                               reason="credential_unreadable") from exc
    except OSError:
        pass                            # not there: the connection reports it
    return str(path)


def _private_passfile(path: Path) -> str:
    """The password file of a unit's credential in a form libpq takes. systemd hands a service that is not root's a
    root file with an ACL for the service, so the mode shows a group read bit, and libpq refuses such a password file.
    Its content is then handed to libpq in a memory file (any process of the same account can open it). Only a file of
    root's or the service's with no group write or run bit and no bit for others is taken so (a group read bit is not
    told apart from the ACL's, whatever the group); any other is left to libpq."""
    try:
        info = os.stat(path)
        mode = stat.S_IMODE(info.st_mode)
        if not mode & 0o077 or mode & 0o037 or info.st_uid not in (0, os.geteuid()):
            return str(path)
        seen = (str(path), info.st_dev, info.st_ino, info.st_mtime_ns)
        with _PASSFILES_LOCK:
            if seen not in _PASSFILES:
                content = path.read_bytes()
                fd = os.memfd_create("passfile", os.MFD_CLOEXEC)    # never on a disk; gone with the process
                os.write(fd, content)
                os.fchmod(fd, 0o400)
                _PASSFILES[seen] = fd
            return f"/proc/self/fd/{_PASSFILES[seen]}"
    except (OSError, AttributeError):    # not Linux, or unreadable: libpq says what it finds
        return str(path)


def resolve_prepare_threshold(
    cfg: DatabaseConfig,
    override: int | None | object = _UNSET,
) -> int | None:
    """Return effective psycopg prepare_threshold (None disables prepared statements for PgBouncer)."""
    if override is not _UNSET:
        if override is not None and (not isinstance(override, int) or isinstance(override, bool) or override < 0):
            raise ValueError(f"prepare_threshold must be a non-negative int or None, got {override!r}")
        return override  # type: ignore[return-value]
    return cfg.prepare_threshold


def _local_host(cfg: DatabaseConfig) -> str:
    """Return the libpq host for a local-mode cluster: the Unix socket directory, or TCP loopback.

    An explicit ``host`` wins. Where the socket directory is not an absolute POSIX path (Windows has no
    Unix socket directory), libpq must never see it as a host, so the connection goes over 127.0.0.1.
    """
    if cfg.host:
        return cfg.host
    if not cfg.socket_dir.startswith("/"):
        return "127.0.0.1"
    return cfg.socket_dir


def build_conninfo_params(cfg: DatabaseConfig, role_key: str, *, ca_file: str = "") -> dict[str, str]:
    """Build libpq keyword parameters for the given login role key. `ca_file`: the CA file to trust a remote server
    with where the program has no copy yet."""
    if role_key not in LOGIN_ROLE_KEYS:
        raise RoleCheckError(f"unknown login role key: {role_key!r}", check="role_key")
    user = cfg.roles[role_key]

    if cfg.mode == "local":
        return {
            "host": _local_host(cfg),
            "port": str(cfg.port),
            "dbname": cfg.dbname,
            "user": user,
            "application_name": f"spoolwarden-{role_key}",
            "connect_timeout": "5",
        }

    _validate_remote_delegate(cfg.raw)

    params: dict[str, str] = {
        "host": cfg.host,
        "port": str(cfg.port),
        "dbname": cfg.dbname,
        "user": user,
        "sslmode": cfg.sslmode,
        "sslrootcert": ca_file or server_ca.require(),    # the program's copy of the named file (D676)
        "ssl_min_protocol_version": cfg.min_tls or "TLSv1.2",
        "gssencmode": "disable",
        # A read-only login fails libpq's read-write check even on the primary.
        "target_session_attrs": "primary" if role_key in READ_ONLY_LOGIN_KEYS else "read-write",
        "application_name": f"spoolwarden-{role_key}",
        "connect_timeout": "5",
    }
    if cfg.hostaddr:
        params["hostaddr"] = cfg.hostaddr

    if cfg.auth == "cert":
        params["sslcert"] = _resolve_credential_file(cfg, role_key, "crt")
        params["sslkey"] = _resolve_credential_file(cfg, role_key, "key")
        params["require_auth"] = "none"
    elif cfg.auth in ("scram", "scram-sha-256"):
        params["passfile"] = _resolve_credential_file(cfg, role_key, "pass")
        params["require_auth"] = "scram-sha-256"
        params["channel_binding"] = "require"
    else:
        raise RoleCheckError(f"unsupported remote auth mode: {cfg.auth!r}", check="auth")

    return params


def _quote_libpq_value(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    if not escaped or any(ch.isspace() or ch in "'\\" for ch in value):
        return f"'{escaped}'"
    return escaped


def build_conninfo(cfg: DatabaseConfig, role_key: str) -> str:
    """Format a libpq key=value conninfo string for the given login role key."""
    params = build_conninfo_params(cfg, role_key)
    return " ".join(f"{k}={_quote_libpq_value(v)}" for k, v in params.items())


def build_connect_kwargs(
    cfg: DatabaseConfig,
    role_key: str,
    *,
    prepare_threshold: int | None | object = _UNSET,
) -> dict[str, Any]:
    """Return kwargs suitable for psycopg.connect / ConnectionPool(kwargs=...)."""
    return {
        "prepare_threshold": resolve_prepare_threshold(cfg, prepare_threshold),
    }


__all__ = [
    "DEFAULT_ROLES",
    "LOGIN_ROLE_KEYS",
    "DEFINER_ROLE_KEYS",
    "ALL_ROLE_KEYS",
    "PROCESS_ROLE_MAP",
    "DEFAULT_PREPARE_THRESHOLD",
    "DatabaseConfig",
    "database_xml_path",
    "restore_pending_path",
    "credentials_dir_path",
    "read_restore_pending_file",
    "parse_database_xml",
    "load_config",
    "require_config",
    "config_missing_refusal",
    "resolve_prepare_threshold",
    "build_conninfo_params",
    "build_conninfo",
    "build_connect_kwargs",
]
