"""Shared constants, XML/marker/manifest helpers, and libpq connection utilities for restore."""
from __future__ import annotations

import errno
import hashlib
import os
import re
import secrets
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from defusedxml import ElementTree as SafeET

from .... import config, safe_fs
from ....envnames import env_for_old
from .. import cluster
from ..errors import StoreError, StoreUnavailable
from ..types import ChainHeadRecord, DumpManifest

DEFAULT_MARKER_REL = Path("enterprise") / "restore-pending.xml"
WORK_KEEP_DAYS = 7
_PG_VERSION_RE = re.compile(r"\b(\d+)(?:\.\d+)?\b")
_MONTH_PART_RE = re.compile(r"^(.+)_y(\d{4})m(\d{2})$")
_ISO_YM_RE = re.compile(r"^(\d{4})-(\d{2})")

# Child-first deletion order for tables seeded by migrations.
_SEEDED_TABLES: tuple[tuple[str, str], ...] = (
    ("policy", "role_grant"),
    ("policy", "role"),
    ("policy", "function"),
    ("identity", "credential_type"),
    ("ops", "task_grant"),
    ("ops", "process_role"),
    ("ops", "process"),
    ("ops", "task"),
    ("ops", "schema_migration"),
    ("ops", "schema_state"),
    ("production", "lifecycle_edge"),  # Trusted transition catalogue installed by the local migration.
    ("production", "control"),  # Restore always starts with a fresh epoch and closed admission.
    ("audit", "kind"),
    ("audit", "chain_head"),
    ("inventory", "write_gate"),       # the one gate row; the dump's row replaces the seeded one
    ("ops", "inventory_selection"),    # the native selection's row, likewise
    ("ops", "hub_lock"),               # lock rows: no dump carries them, the seeded ones stay
    ("inventory", "named_lock"),       # likewise
)

# The one row that binds a PostgreSQL dataset to its installation. An ordinary restore never loads it.
DATASTORE_SINGLETON: tuple[str, str] = ("sw_meta", "datastore_singleton")

# Tables whose rows may legitimately decrease under same-host never-wider rules.
_NEVER_WIDER_REDUCIBLE_TABLES: frozenset[str] = frozenset({
    "identity.app_user",
    "identity.credential",
    "identity.credential_password",
    "identity.credential_totp",
    "identity.recovery_code",
    "identity.service_account",
    "identity.service_account_cidr",
    "identity.service_account_disable",
    "federation.scim_token",
    "policy.role",
    "policy.role_grant",
    "policy.config_secret",
    "ops.acme_account",
    "audit.condition",
    "audit.siem_target",
    "audit.chain_start",
})

# Tables whose rows may legitimately increase during step 4 (policy/roles/disables/audit/migrations).
_STEP4_GROWABLE_TABLES: frozenset[str] = frozenset({
    "policy.document",
    "policy.source_setting",
    "policy.group_rule",
    "policy.device_role",
    "policy.role",
    "policy.role_grant",
    "identity.credential",
    "identity.credential_password",
    "identity.credential_totp",
    "identity.recovery_code",
    "identity.service_account_cidr",
    "identity.service_account_disable",
    "federation.scim_token",
    "audit.event",
    "ops.schema_migration",
    "policy.config_secret",
    "ops.acme_account",
    "audit.condition",
    "audit.siem_target",
    "audit.chain_start",
    "audit.spool_seen",
    "auth.session_revocation",
    "federation.saml_assertion_seen",
    "federation.oidc_logout_jti",
    "production.lifecycle_fact",
    "production.inventory_authority",
    "production.scope_deployment",
    "production.artifact_blob_hold",
})

# live.xml's account columns; for an account in both the live name, source, issuer, subject, must-change flag,
# passkey handle and SCIM flag stand (step 4).
_LIVE_USER_COLS: tuple[str, ...] = (
    "id", "username", "source", "active", "role_id", "disabled_at", "disabled_by",
    "issuer", "subject", "must_change_password", "webauthn_handle", "scim_managed",
)

# live.xml sets step 4 carries over: revocations (the later time wins), configuration secrets (the live set
# replaces the dump's) and replay caches (the union).
_LIVE_CARRIED_SETS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("session-revocations", "SELECT subject, at FROM auth.session_revocation ORDER BY subject", ("subject", "at")),
    (
        "config-secrets",
        "SELECT name, value_enc, updated_at, updated_by FROM policy.config_secret ORDER BY name",
        ("name", "value_enc", "updated_at", "updated_by"),
    ),
    (
        "saml-assertions-seen",
        "SELECT assertion_id, expires_at FROM federation.saml_assertion_seen ORDER BY assertion_id",
        ("assertion_id", "expires_at"),
    ),
    (
        "oidc-logout-jtis",
        "SELECT jti_hash, until FROM federation.oidc_logout_jti ORDER BY jti_hash",
        ("jti_hash", "until"),
    ),
)

# live.xml tables step 4 carries over whole (every column, read from the catalog): the live rows replace the dump's
# (ACME account keys, raised conditions, forwarding cursors, chain starts) or are added to them (drained spool ids:
# more entries only refuse more replays). A same-host restore never takes these from a backup.
_LIVE_REPLACED_TABLES: tuple[tuple[str, str, str], ...] = (
    ("acme-accounts", "ops", "acme_account"),
    ("conditions", "audit", "condition"),
    ("siem-targets", "audit", "siem_target"),
    ("chain-starts", "audit", "chain_start"),
)
_LIVE_UNION_TABLES: tuple[tuple[str, str, str], ...] = (
    ("spool-seen", "audit", "spool_seen"),
)

# Test-only crash injection hook: called as ``_after_step_hook(step_num, restore_id)``.
_after_step_hook: Callable[[int, str], None] | None = None

# What pg_restore itself writes around the COPY blocks of a data-only load script: the session settings of its
# archive header (the archive cannot change their names; the value forms below are all it writes) and psql's
# \restrict guard lines, which a direct load never sends.
_SCRIPT_SETTINGS: frozenset[str] = frozenset({
    "statement_timeout",
    "lock_timeout",
    "idle_in_transaction_session_timeout",
    "transaction_timeout",
    "client_encoding",
    "standard_conforming_strings",
    "check_function_bodies",
    "xmloption",
    "client_min_messages",
    "row_security",
    "default_table_access_method",
    "default_tablespace",
})
_SCRIPT_SET_RE = re.compile(r"SET ([a-z_]+) = ('[A-Za-z0-9_]*'|[A-Za-z0-9_]+);")
_SCRIPT_SEARCH_PATH = "SELECT pg_catalog.set_config('search_path', '', false);"
_SCRIPT_GUARD_RE = re.compile(r"\\(?:restrict|unrestrict) [A-Za-z0-9]+")
_IDENT = r'(?:[a-z_][a-z0-9_]*|"[a-z_][a-z0-9_]*")'
_SCRIPT_COPY_RE = re.compile(
    rf"COPY ([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*) \(({_IDENT}(?:, {_IDENT})*)\) FROM stdin;"
)
_TOC_ENTRY_RE = re.compile(r"^(\d+); (\d+) (\d+) (.+)$")


def _psycopg():
    import psycopg
    from psycopg import sql
    from psycopg.pq import TransactionStatus

    return psycopg, sql, TransactionStatus


def default_marker_path() -> Path:
    return config.paths().etc / DEFAULT_MARKER_REL


def manifest_sidecar_path(dump_path: Path) -> Path:
    return dump_path.with_name(dump_path.name + ".manifest.xml")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    val = (dt or _utc_now()).astimezone(timezone.utc)
    return val.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_dt(text: str | None) -> datetime | None:
    if not text:
        return None
    s = text.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_bytes(val: Any) -> bytes | None:
    if val is None:
        return None
    if isinstance(val, memoryview):
        return val.tobytes()
    if isinstance(val, (bytes, bytearray)):
        return bytes(val)
    raise TypeError(f"expected bytes-like value, got {type(val).__name__}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _unlink_path(path: Path) -> None:
    if safe_fs.supported():
        safe_fs.unlink(path, missing_ok=True)
        if path.parent.exists():
            try:
                safe_fs.fsync_dir(path.parent)
            except OSError:
                pass
    else:
        path.unlink(missing_ok=True)


def _atomic_write_bytes(
    path: Path,
    data: bytes,
    mode: int = 0o600,
    *,
    group_kit: bool = False,
    grant_web: bool = False,
) -> None:
    """Atomically write bytes with O_NOFOLLOW/O_EXCL and strict permissions."""
    path = Path(path)
    use_safe = safe_fs.supported()
    if use_safe:
        safe_fs.makedirs(path.parent)
        if safe_fs.is_link(path):
            raise OSError(errno.ELOOP, f"{path} is a symbolic link")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = safe_fs.open_path(tmp, flags, mode) if use_safe else os.open(tmp, flags, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
            if os.name != "nt":
                os.fchmod(fh.fileno(), mode)
                if group_kit and hasattr(os, "geteuid") and os.geteuid() == 0:
                    try:
                        import grp
                        gid = grp.getgrnam(config.KIT_USER).gr_gid
                        os.fchown(fh.fileno(), 0, gid)
                        os.fchmod(fh.fileno(), mode)
                    except (ImportError, KeyError, OSError):
                        pass
        if grant_web:
            config.grant_web_read(tmp)
        if use_safe:
            safe_fs.rename(tmp, path)
            safe_fs.fsync_dir(path.parent)
        else:
            os.replace(tmp, path)
    except BaseException:
        try:
            if use_safe:
                safe_fs.unlink(tmp, missing_ok=True)
            else:
                os.unlink(tmp)
        except OSError:
            pass
        raise


def find_pg_binary(tool: str, *, preferred_major: int | None = None) -> Path:
    """Locate ``pg_dump``, ``pg_restore``, ``psql``, ``initdb``, or ``pg_ctl``."""
    env_bin = env_for_old("FK_PG_BIN") or os.environ.get("FK_PG_BIN")
    if env_bin:
        cand = Path(env_bin) / tool
        if cand.is_file():
            return cand
        cand_exe = Path(env_bin) / f"{tool}.exe"
        if cand_exe.is_file():
            return cand_exe
    if preferred_major is not None:
        cand = Path(f"/usr/lib/postgresql/{preferred_major}/bin/{tool}")
        if cand.is_file():
            return cand
    try:
        info = cluster.cluster_info()
    except Exception:  # noqa: BLE001
        info = None
    if info is not None:
        cand = Path(f"/usr/lib/postgresql/{info.major}/bin/{tool}")
        if cand.is_file():
            return cand
    pg_root = Path("/usr/lib/postgresql")
    if pg_root.is_dir():
        versions: list[tuple[int, Path]] = []
        for entry in pg_root.iterdir():
            if entry.is_dir() and entry.name.isdigit():
                cand = entry / "bin" / tool
                if cand.is_file():
                    versions.append((int(entry.name), cand))
        if versions:
            versions.sort(key=lambda item: item[0], reverse=True)
            return versions[0][1]
    found = shutil.which(tool)
    if found:
        return Path(found)
    raise StoreError(f"PostgreSQL client binary {tool!r} not found")


def _pg_tool_major(tool_path: Path) -> int:
    try:
        res = subprocess.run(
            [str(tool_path), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoreError(f"could not run {tool_path.name} --version: {exc}") from exc
    if res.returncode != 0:
        raise StoreError(f"{tool_path.name} --version failed (exit {res.returncode})")
    m = _PG_VERSION_RE.search(res.stdout or "")
    if not m:
        raise StoreError(f"could not parse version from {tool_path.name} --version output")
    return int(m.group(1))


def _database_xml_path() -> Path:
    return config.paths().etc / "enterprise" / "database.xml"


def _read_database_xml() -> dict[str, Any] | None:
    path = _database_xml_path()
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        root = SafeET.fromstring(raw)
    except Exception as exc:  # noqa: BLE001
        raise StoreError(f"database.xml cannot be parsed: {exc}") from exc
    srv = root.find("server")
    if srv is None:
        raise StoreError("database.xml missing <server> element")
    roles_el = root.find("roles")
    roles = dict(roles_el.attrib) if roles_el is not None else {}
    return {"server": dict(srv.attrib), "roles": roles}


def _default_role_name(role_key: str, db_cfg: dict[str, Any] | None = None) -> str:
    from .. import migrate

    if db_cfg is not None:
        val = (db_cfg.get("roles") or {}).get(role_key)
        if val:
            return str(val)
    return migrate._configured_roles()[role_key]


def client_too_old(client: int, server: int) -> str:
    """The refusal when the database server is newer than the Hub's pg_dump, with what to install."""
    return (f"pg_dump major version {client} is older than server major version {server}: the Hub cannot back up its "
            f"database. Install the package postgresql-client-{server} from the PostgreSQL project's source "
            "(apt.postgresql.org) on this computer, then try again")


def newer_server_refusal(required: int | None = None) -> str:
    """Why nothing is installed over a Hub whose own database server is newer than the pg_dump that the backup before a
    migration would take, or "". The local database is never asked for more, and no migration due (to schema `required`,
    this release's own when not given) means no backup. Raises when it cannot be found out: the caller says so."""
    from .. import conninfo, migrate, server_ca

    if config.files_say_enterprise_off() or not os.path.lexists(config.paths().etc / "enterprise" / "database.xml"):
        return ""
    cfg = conninfo.load_config()
    if cfg.mode != "remote":
        return ""
    # 0.8.2 made no copy of the CA file: the file that the Hub's settings name is trusted then, as 0.8.2 does
    ca_file = "" if server_ca.problem() is None else cfg.sslrootcert
    psycopg, _sql, _ts = _psycopg()
    with psycopg.connect(**conninfo.build_conninfo_params(cfg, "backup", ca_file=ca_file)) as conn:
        server = conn.info.server_version // 10000
        try:
            state = migrate.read_schema_state(conn)
        except Exception:  # noqa: BLE001 - not known: taken as due
            state = None
    if state and state[0] >= (required or migrate.schema_requirement()[0]):
        return ""
    client = _pg_tool_major(find_pg_binary("pg_dump", preferred_major=server))
    return "" if client >= server else client_too_old(client, server)


def _build_conninfo_for_role(role_key: str) -> tuple[str, dict[str, str], str]:
    """Return ``(conninfo_str, libpq_params, pg_role_name)`` from database.xml.

    Without database.xml this fails closed (``conninfo.require_config``): no host cluster is looked up.
    """
    from .. import conninfo

    cfg = conninfo.require_config(process=role_key)
    params = conninfo.build_conninfo_params(cfg, role_key)
    role_name = cfg.roles[role_key]
    conninfo_str = conninfo.build_conninfo(cfg, role_key)
    return conninfo_str, params, role_name


def _params_from_conn(conn: Any) -> dict[str, str]:
    raw = conn.info.get_parameters()
    return {str(k): str(v) for k, v in raw.items() if v not in (None, "")}


def _params_from_conninfo(conninfo_str: str) -> dict[str, str]:
    psycopg, _sql, _ts = _psycopg()
    raw = psycopg.conninfo.conninfo_to_dict(conninfo_str)
    return {str(k): str(v) for k, v in raw.items() if v not in (None, "")}


def _libpq_env(params: dict[str, str]) -> dict[str, str]:
    """Pass libpq connection parameters via environment variables (no secrets in argv)."""
    env = os.environ.copy()
    mapping = {
        "host": "PGHOST",
        "hostaddr": "PGHOSTADDR",
        "port": "PGPORT",
        "dbname": "PGDATABASE",
        "user": "PGUSER",
        "password": "PGPASSWORD",
        "passfile": "PGPASSFILE",
        "sslmode": "PGSSLMODE",
        "sslrootcert": "PGSSLROOTCERT",
        "sslcert": "PGSSLCERT",
        "sslkey": "PGSSLKEY",
        "ssl_min_protocol_version": "PGSSLMINPROTOCOLVERSION",
        "gssencmode": "PGGSSENCMODE",
        "require_auth": "PGREQUIREAUTH",
        "channel_binding": "PGCHANNELBINDING",
        "target_session_attrs": "PGTARGETSESSIONATTRS",
        "connect_timeout": "PGCONNECT_TIMEOUT",
    }
    for env_key in mapping.values():
        env.pop(env_key, None)
    for k, env_key in mapping.items():
        if k in params and params[k]:
            env[env_key] = str(params[k])
    return env


def _is_remote_params(params: dict[str, str]) -> bool:
    host = params.get("host", "")
    if params.get("hostaddr"):
        return True
    return bool(host) and not host.startswith("/")


def _connect(conninfo_str: str, *, autocommit: bool = False):
    psycopg, _sql, _ts = _psycopg()
    try:
        return psycopg.connect(conninfo_str, autocommit=autocommit)
    except psycopg.Error as exc:
        raise StoreUnavailable(f"could not connect to Enterprise database: {exc}") from exc


def _connect_with_role(base_conninfo: str, role_name: str, *, autocommit: bool = False):
    psycopg, _sql, _ts = _psycopg()
    params = _params_from_conninfo(base_conninfo)
    params["user"] = role_name
    params["application_name"] = f"spoolwarden-{role_name}"
    return _connect(psycopg.conninfo.make_conninfo(**params), autocommit=autocommit)


def serialize_dump_manifest(manifest: DumpManifest, *, tag: str = "enterprise-db") -> ET.Element:
    """Serialize ``DumpManifest`` to an XML element (for sidecar or backup zip manifest)."""
    root = ET.Element(
        tag,
        version="1",
        sha256=manifest.sha256,
        pg_major=str(manifest.pg_major),
        schema_version=str(manifest.schema_version),
        compatible_from=str(manifest.compatible_from),
    )
    if manifest.mode:
        root.set("mode", manifest.mode)
    if manifest.cutover_id:     # the binding the update preflight compares with the live record
        root.set("cutover_id", manifest.cutover_id)
        root.set("epoch", str(manifest.epoch))
    for name in ("source_package", "database_name", "system_identifier_sha256",
                 "key_fingerprint"):
        if getattr(manifest, name):
            root.set(name, getattr(manifest, name))
    ch = manifest.chain_head
    ch_el = ET.SubElement(
        root,
        "chain-head",
        last_id=str(ch.last_id),
        chain_id=str(ch.chain_id),
        chain_hash=ch.chain_hash.hex(),
        pruned_below=str(ch.pruned_below),
    )
    if ch.pruned_anchor_hash is not None:
        ch_el.set("pruned_anchor_hash", ch.pruned_anchor_hash.hex())
    if manifest.last_stored_at:
        ch_el.set("last_stored_at", manifest.last_stored_at)
    rc_el = ET.SubElement(root, "row-counts")
    for tbl, cnt in sorted(manifest.row_counts.items()):
        ET.SubElement(rc_el, "table", name=tbl, count=str(cnt))
    if manifest.migrations:
        mg_el = ET.SubElement(root, "migrations")
        for version, name, digest in manifest.migrations:
            ET.SubElement(mg_el, "migration", version=str(version), name=name, sha256=digest)
    if manifest.table_digests:
        td_el = ET.SubElement(root, "table-digests")
        for tbl, digest in sorted(manifest.table_digests.items()):
            ET.SubElement(td_el, "table", name=tbl, sha256=digest)
    pr_el = ET.SubElement(root, "partition-ranges")
    for tbl, (lo, hi) in sorted(manifest.partition_ranges.items()):
        item = ET.SubElement(pr_el, "table", name=tbl)
        if lo is not None:
            item.set("min", lo)
        if hi is not None:
            item.set("max", hi)
    if manifest.artifact_blobs:
        pa_el = ET.SubElement(root, "production-artifacts")
        for digest, byte_length in manifest.artifact_blobs:
            ET.SubElement(pa_el, "blob", digest=digest, byte_length=str(byte_length))
    return root


def parse_dump_manifest(el: ET.Element) -> DumpManifest:
    """Parse an XML element produced by ``serialize_dump_manifest``."""
    ch_el = el.find("chain-head")
    if ch_el is None:
        raise StoreError("dump manifest missing <chain-head>")
    anchor_hex = ch_el.get("pruned_anchor_hash")
    chain_head = ChainHeadRecord(
        last_id=int(ch_el.get("last_id") or "0"),
        chain_id=int(ch_el.get("chain_id") or "0"),
        chain_hash=bytes.fromhex(ch_el.get("chain_hash") or ("00" * 32)),
        pruned_below=int(ch_el.get("pruned_below") or "0"),
        pruned_anchor_hash=bytes.fromhex(anchor_hex) if anchor_hex else None,
    )
    row_counts: dict[str, int] = {}
    for t in el.iterfind("row-counts/table"):
        name = t.get("name") or ""
        if name:
            row_counts[name] = int(t.get("count") or "0")
    partition_ranges: dict[str, tuple[str | None, str | None]] = {}
    for t in el.iterfind("partition-ranges/table"):
        name = t.get("name") or ""
        if name:
            partition_ranges[name] = (t.get("min"), t.get("max"))
    artifact_blobs: list[tuple[str, int]] = []
    for b in el.iterfind("production-artifacts/blob"):
        digest = b.get("digest") or ""
        if digest:
            artifact_blobs.append((digest, int(b.get("byte_length") or "0")))
    return DumpManifest(
        last_stored_at=ch_el.get("last_stored_at") or "",
        sha256=el.get("sha256") or "",
        pg_major=int(el.get("pg_major") or "16"),
        schema_version=int(el.get("schema_version") or "0"),
        compatible_from=int(el.get("compatible_from") or "0"),
        row_counts=row_counts,
        chain_head=chain_head,
        partition_ranges=partition_ranges,
        artifact_blobs=tuple(artifact_blobs),
        mode=el.get("mode") or "",
        cutover_id=el.get("cutover_id") or "",
        epoch=int(el.get("epoch") or "0"),
        migrations=tuple(
            (int(m.get("version") or "0"), m.get("name") or "", m.get("sha256") or "")
            for m in el.iterfind("migrations/migration")
        ),
        source_package=el.get("source_package") or "",
        database_name=el.get("database_name") or "",
        system_identifier_sha256=el.get("system_identifier_sha256") or "",
        key_fingerprint=el.get("key_fingerprint") or "",
        table_digests={t.get("name") or "": t.get("sha256") or "" for t in el.iterfind("table-digests/table")},
    )


def write_dump_manifest(path: Path, manifest: DumpManifest) -> None:
    el = serialize_dump_manifest(manifest)
    ET.indent(el)
    blob = ET.tostring(el, encoding="utf-8", xml_declaration=True) + b"\n"
    _atomic_write_bytes(path, blob, 0o600)


def read_dump_manifest(path: Path) -> DumpManifest:
    raw = Path(path).read_bytes()
    el = SafeET.fromstring(raw)
    return parse_dump_manifest(el)


def _write_marker(
    marker_path: Path,
    *,
    restore_id: str,
    step: str,
    dump_sha256: str,
    dump_path: Path,
    work_dir: Path,
    pre_restore_dump: Path | None,
    allow_wider: bool,
    started_at: str,
    disaster: bool = False,
) -> None:
    el = ET.Element(
        "restore-pending",
        version="1",
        restore_id=restore_id,
        step=step,
        dump_sha256=dump_sha256,
        dump_path=str(dump_path),
        work_dir=str(work_dir),
        pre_restore_dump=str(pre_restore_dump) if pre_restore_dump is not None else "",
        allow_wider="true" if allow_wider else "false",
        started_at=started_at,
        disaster="true" if disaster else "false",
    )
    ET.indent(el)
    blob = ET.tostring(el, encoding="utf-8", xml_declaration=True) + b"\n"
    _atomic_write_bytes(marker_path, blob, 0o640, group_kit=True, grant_web=True)


def _read_marker(marker_path: Path) -> dict[str, Any]:
    raw = safe_fs.read_bytes(marker_path) if safe_fs.supported() else marker_path.read_bytes()
    el = SafeET.fromstring(raw)
    if el.tag != "restore-pending":
        raise StoreError("restore-pending marker XML has unexpected root tag")
    pre = el.get("pre_restore_dump") or ""
    return {
        "restore_id": el.get("restore_id") or "",
        "step": el.get("step") or "started",
        "dump_sha256": el.get("dump_sha256") or "",
        "dump_path": Path(el.get("dump_path") or ""),
        "work_dir": Path(el.get("work_dir") or ""),
        "pre_restore_dump": Path(pre) if pre else None,
        "allow_wider": (el.get("allow_wider") or "false").lower() == "true",
        "started_at": el.get("started_at") or _utc_iso(),
        "disaster": (el.get("disaster") or "false").lower() == "true",
    }


def _marker_present(marker: Path) -> bool:
    """The marker counts as present unless it is shown absent: an unreadable path keeps the store closed."""
    try:
        os.lstat(marker)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def pending_marker(marker_path: Path | None = None) -> dict[str, Any] | None:
    """The unfinished restore's marker (``restore_id``, ``step``, ``dump_path``, ``allow_wider``, ``disaster``...),
    or None when there is none. An unreadable marker raises ``StoreError``."""
    marker = Path(marker_path) if marker_path is not None else default_marker_path()
    if not _marker_present(marker):
        return None
    try:
        return _read_marker(marker)
    except Exception as exc:  # noqa: BLE001
        raise StoreError(f"the restore marker {marker} cannot be read: {exc}") from exc


def default_live_conninfo(role_key: str = "backup") -> str:
    """Return the production database conninfo string for ``role_key``."""
    conninfo_str, _params, _role = _build_conninfo_for_role(role_key)
    return conninfo_str


def make_conninfo(**params: str | int) -> str:
    """Build a properly escaped libpq conninfo string."""
    psycopg, _sql, _ts = _psycopg()
    return psycopg.conninfo.make_conninfo(**{k: str(v) for k, v in params.items()})
