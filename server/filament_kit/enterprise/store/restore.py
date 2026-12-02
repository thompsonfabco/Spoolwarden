"""Manifest-driven PostgreSQL logical dump and 6-step crash-safe in-place restore.

Implements storage design revision 5 §11.1 (logical snapshot dump), §11.5 (6-step
in-place restore with never-wider rules, disaster mode, --resume, --abandon, and
--allow-wider), and these restore rules:

1. ``restore_state.restore_pending`` lives in a dedicated schema that is never
   dropped. Step 2 drops ``ops`` together with all other data schemas plus
   ``ctx``, ``api``, and ``v_*``, then rebuilds from ``0001_base.sql`` via
   ``migrate.run_migrations(..., to_version=dump_ver, render=False, pre_dump=False)``
   so RLS is not forced during the data-only load.
2. Immediately before Step 3's data-only ``pg_restore``, migration-seeded rows
   are deleted so COPY never fails on duplicate keys.
3. Step 4 applies never-wider rules in strict order: live policy first
   (``policy.document``, ``source_setting``, ``group_rule``, ``device_role``),
   then roles (leaving built-in rows untouched so ``role_builtin_immutable``
   never trips), then account, credential, service-account, and SCIM rules so
   ``admins_local_only_guard`` never trips.
4. ``--abandon`` in disaster mode (when no pre-restore dump exists) removes
   only the host marker file ``restore-pending.xml``, leaving
   ``restore_state.restore_pending`` intact so the start-up self-check keeps
   the store closed until a clean restore finishes.
5. Step 3 loads only the TABLE DATA of the manifest's ``backup="data"`` tables:
   pg_restore only turns the listed entries into text, and the restore streams
   their data rows under COPY statements it writes itself, so no SQL from the
   archive reaches the server. A dump carrying anything else, or whose text holds
   any statement other than those COPYs and pg_restore's own settings, or a data
   line that is not a row, is refused before the database changes. Step 4
   refuses a load that left rows in a ``schema-only`` table.
6. Disaster mode runs only when the caller asks for it (``disaster=True``); any
   error while reading the live state aborts before step 2 and changes nothing.
7. A same-host restore that would take the active built-in administrators who
   can sign in under the live policy from one or more to zero is refused before
   step 2, nothing changed, unless run with ``disaster=True``; step 4 checks the
   rows it wrote again.
"""
from __future__ import annotations

import errno
import hashlib
import hmac
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from defusedxml import ElementTree as SafeET

from ... import config, events, safe_fs
from . import cluster, migrate, render
from .errors import RestorePendingError, RoleCheckError, StoreError, StoreUnavailable
from .types import BackupSpec, ChainHeadRecord, DumpManifest, RestoreResult

log = logging.getLogger(__name__)

DEFAULT_MARKER_REL = Path("enterprise") / "restore-pending.xml"
WORK_KEEP_DAYS = 7
_SUBPROCESS_TIMEOUT_S = 600
_PG_VERSION_RE = re.compile(r"\b(\d+)(?:\.\d+)?\b")
_MONTH_PART_RE = re.compile(r"^(.+)_y(\d{4})m(\d{2})$")
_ISO_YM_RE = re.compile(r"^(\d{4})-(\d{2})")

# Child-first deletion order for tables seeded by base migrations.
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
    ("audit", "kind"),
    ("audit", "chain_head"),
)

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


# ---------------------------------------------------------------- binary & conninfo helpers


def find_pg_binary(tool: str, *, preferred_major: int | None = None) -> Path:
    """Locate ``pg_dump``, ``pg_restore``, ``psql``, ``initdb``, or ``pg_ctl``."""
    env_bin = os.environ.get("FK_PG_BIN")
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
    defaults = {
        "owner": "sw_owner",
        "backup": "sw_backup",
        "service_r": "sw_service_r",
        "service_w": "sw_service_w",
        "web_r": "sw_web_r",
        "helper_r": "sw_helper_r",
        "helper_w": "sw_helper_w",
        "views": "sw_views",
        "ctx": "sw_ctx",
        "mint": "sw_mint",
        "api": "sw_api",
    }
    if db_cfg is not None:
        val = (db_cfg.get("roles") or {}).get(role_key)
        if val:
            return str(val)
    return defaults[role_key]


def _build_conninfo_for_role(role_key: str) -> tuple[str, dict[str, str], str]:
    """Return ``(conninfo_str, libpq_params, pg_role_name)`` from database.xml.

    Without database.xml this fails closed (``conninfo.require_config``): no host cluster is looked up.
    """
    from . import conninfo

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


def _take_pre_restore_dump(live_conninfo: str, out_path: Path, *, from_config: bool) -> None:
    """Step 1's pre-restore dump (11.1 format), taken as the backup role like every other dump.

    Never as the owner: sw_owner allows two connections (bootstrap.sql), and the snapshot connection plus
    pg_dump would be two more beside the restore's own. ``from_config`` takes the backup role's connection
    from database.xml; otherwise the live server's parameters are kept with the backup role's name and without
    the given password (it belongs to the given role).
    """
    if from_config:
        conninfo_str, _params, _role = _build_conninfo_for_role("backup")
    else:
        psycopg, _sql, _ts = _psycopg()
        params = _params_from_conninfo(live_conninfo)
        params.pop("password", None)
        params["user"] = _default_role_name("backup")
        params["application_name"] = "spoolwarden-backup"
        conninfo_str = psycopg.conninfo.make_conninfo(**params)
    conn = _connect(conninfo_str, autocommit=False)
    try:
        dump_to_file(out_path, conn=conn)
    finally:
        conn.close()


# ---------------------------------------------------------------- manifest XML helpers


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
    rc_el = ET.SubElement(root, "row-counts")
    for tbl, cnt in sorted(manifest.row_counts.items()):
        ET.SubElement(rc_el, "table", name=tbl, count=str(cnt))
    pr_el = ET.SubElement(root, "partition-ranges")
    for tbl, (lo, hi) in sorted(manifest.partition_ranges.items()):
        item = ET.SubElement(pr_el, "table", name=tbl)
        if lo is not None:
            item.set("min", lo)
        if hi is not None:
            item.set("max", hi)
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
    return DumpManifest(
        sha256=el.get("sha256") or "",
        pg_major=int(el.get("pg_major") or "16"),
        schema_version=int(el.get("schema_version") or "0"),
        compatible_from=int(el.get("compatible_from") or "0"),
        row_counts=row_counts,
        chain_head=chain_head,
        partition_ranges=partition_ranges,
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


# ---------------------------------------------------------------- §11.1 dump_to_file


def _query_dump_metadata(cur: Any, spec: BackupSpec) -> tuple[int, int, int, dict[str, int], ChainHeadRecord, dict[str, tuple[str | None, str | None]]]:
    _psycopg_mod, sql, _ts = _psycopg()
    cur.execute("SHOW server_version_num")
    ver_num = int(cur.fetchone()[0])
    pg_major = ver_num // 10000

    cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton")
    row = cur.fetchone()
    if row is None:
        raise StoreError("ops.schema_state has no row")
    schema_version, compatible_from = int(row[0]), int(row[1])

    cur.execute(
        "SELECT last_id, chain_id, chain_hash, pruned_below, pruned_anchor_hash "
        "FROM audit.chain_head WHERE singleton"
    )
    ch_row = cur.fetchone()
    if ch_row is None:
        chain_head = ChainHeadRecord(
            last_id=0,
            chain_id=0,
            chain_hash=bytes(32),
            pruned_below=0,
            pruned_anchor_hash=None,
        )
    else:
        chain_head = ChainHeadRecord(
            last_id=int(ch_row[0]),
            chain_id=int(ch_row[1]),
            chain_hash=_to_bytes(ch_row[2]) or bytes(32),
            pruned_below=int(ch_row[3]),
            pruned_anchor_hash=_to_bytes(ch_row[4]),
        )

    excluded = set(spec.exclude_table_data)
    cur.execute(
        "SELECT n.nspname, c.relname "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY (%s) AND c.relkind IN ('r', 'p') AND NOT c.relispartition "
        "ORDER BY n.nspname, c.relname",
        (list(spec.schemas),),
    )
    row_counts: dict[str, int] = {}
    for sch, tbl in cur.fetchall():
        fq = f"{sch}.{tbl}"
        if fq in excluded:
            continue
        cur.execute(
            sql.SQL("SELECT count(*) FROM {}.{}").format(sql.Identifier(sch), sql.Identifier(tbl))
        )
        row_counts[fq] = int(cur.fetchone()[0])

    cur.execute(
        "SELECT n.nspname, c.relname, a.attname "
        "FROM pg_catalog.pg_partitioned_table pt "
        "JOIN pg_catalog.pg_class c ON c.oid = pt.partrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = pt.partattrs[0] "
        "WHERE n.nspname = ANY (%s) "
        "ORDER BY n.nspname, c.relname",
        (list(spec.schemas),),
    )
    partition_ranges: dict[str, tuple[str | None, str | None]] = {}
    for sch, tbl, col in cur.fetchall():
        fq = f"{sch}.{tbl}"
        if fq in excluded:
            continue
        cur.execute(
            sql.SQL("SELECT min({col})::text, max({col})::text FROM {sch}.{tbl}").format(
                col=sql.Identifier(col),
                sch=sql.Identifier(sch),
                tbl=sql.Identifier(tbl),
            )
        )
        lo, hi = cur.fetchone()
        partition_ranges[fq] = (str(lo) if lo is not None else None, str(hi) if hi is not None else None)

    return pg_major, schema_version, compatible_from, row_counts, chain_head, partition_ranges


def _verify_dump_toc(pg_restore_bin: Path, dump_path: Path) -> list[str]:
    """Run ``pg_restore --list`` to verify the custom-format archive TOC and return TOC lines."""
    try:
        res = subprocess.run(
            [str(pg_restore_bin), "--list", str(dump_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoreError(f"pg_restore --list failed: {exc}") from exc
    if res.returncode != 0:
        raise StoreError(f"dump archive failed pg_restore --list verification: {(res.stderr or '').strip()}")
    return (res.stdout or "").splitlines()


def _toc_data_tables(toc_lines: list[str]) -> set[tuple[str, str]]:
    """Parse ``TABLE DATA <schema> <relname> ...`` entries from ``pg_restore --list`` output."""
    out: set[tuple[str, str]] = set()
    for line in toc_lines:
        s = line.strip()
        if not s or s.startswith(";"):
            continue
        marker = "TABLE DATA "
        idx = s.find(marker)
        if idx < 0:
            continue
        parts = s[idx + len(marker):].split()
        if len(parts) >= 2:
            out.add((parts[0], parts[1]))
    return out


def restore_data_tables() -> frozenset[str]:
    """``schema.table`` of every table whose data a restore loads: the manifest's ``backup="data"`` tables."""
    spec = render.backup_spec()
    excluded = set(spec.exclude_table_data)
    schemas = set(spec.schemas)
    return frozenset(
        f"{sch}.{tbl}"
        for (sch, tbl) in render._load_manifest().tables
        if sch in schemas and f"{sch}.{tbl}" not in excluded
    )


def _schema_only_tables() -> tuple[tuple[str, str], ...]:
    """The backed-up schemas' tables a dump never carries data for, minus those the migrations seed."""
    spec = render.backup_spec()
    seeded = set(_SEEDED_TABLES)
    out: list[tuple[str, str]] = []
    for fq in spec.exclude_table_data:
        sch, tbl = fq.split(".", 1)
        if (sch, tbl) not in seeded:
            out.append((sch, tbl))
    return tuple(sorted(out))


def _load_table_allowed(sch: str, rel: str, allowed: frozenset[str]) -> bool:
    if f"{sch}.{rel}" in allowed:
        return True
    m = _MONTH_PART_RE.match(rel)
    return bool(m) and f"{sch}.{m.group(1)}" in allowed


def _select_restore_toc(toc_lines: list[str], list_path: Path) -> set[tuple[str, str]]:
    """Write the ``pg_restore --use-list`` file of the entries a restore loads and return their tables.

    Only TABLE DATA of the manifest's ``backup="data"`` tables (and their monthly partitions) is loaded. SEQUENCE
    SET entries are left out (step 4 sets the sequences from the loaded rows), and so is the data of the catalogs
    the migrations seed (an older dump carries some). Any other entry, or TABLE DATA of any other table, refuses
    the dump.
    """
    allowed = restore_data_tables()
    seeded = set(_SEEDED_TABLES)
    keep: list[str] = []
    tables: set[tuple[str, str]] = set()
    for line in toc_lines:
        s = line.strip()
        if not s or s.startswith(";"):
            continue
        m = _TOC_ENTRY_RE.match(s)
        if m is None:
            raise StoreError(f"the dump's table of contents has an entry a restore cannot read: {s[:200]!r}")
        rest = m.group(4)
        if rest.startswith("SEQUENCE SET "):
            continue
        if not rest.startswith("TABLE DATA "):
            raise StoreError(f"the dump holds an entry a restore never loads: {s[:200]!r}")
        parts = rest[len("TABLE DATA "):].split(" ")
        if len(parts) == 3 and (parts[0], parts[1]) in seeded and not _load_table_allowed(parts[0], parts[1], allowed):
            continue        # a catalog the migrations seed (task grants, credential types...): never from a dump
        if len(parts) != 3 or not _load_table_allowed(parts[0], parts[1], allowed):
            raise StoreError(f"the dump holds data for a table a restore never loads: {s[:200]!r}")
        if (parts[0], parts[1]) in tables:
            raise StoreError(f"the dump holds two data entries for {parts[0]}.{parts[1]}")
        tables.add((parts[0], parts[1]))
        keep.append(s)
    _atomic_write_bytes(list_path, ("\n".join(keep) + "\n").encode("utf-8"), 0o600)
    return tables


def _unquote_ident(name: str) -> str:
    return name[1:-1] if name.startswith('"') and name.endswith('"') else name


def _restore_script_events(
    pg_restore_bin: Path,
    dump_path: Path,
    list_path: Path,
    tables: set[tuple[str, str]],
) -> Iterator[tuple[str, Any, Any]]:
    """Walk the text pg_restore makes of the listed entries (``pg_restore -f -``; nothing reaches a server) and yield
    ``("copy", (schema, table), columns)``, ``("row", line_bytes, None)`` and ``("end", (schema, table), None)``.

    Only the data rows are ever sent to a server, under a COPY the restore writes itself: an entry's COPY statement
    is free text from the archive, and anything beside it would run. Refuses (``StoreError``) any line outside the
    data that is not one of pg_restore's own settings, comments or one ``COPY <listed table> (...) FROM stdin;``
    per listed table, and any data row without exactly that COPY's column count (so text after the statement in a
    crafted entry is refused, never loaded).
    """
    err_fh = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(
            [str(pg_restore_bin), "--data-only", "--no-owner", "--no-privileges",
             f"--use-list={list_path}", "-f", "-", str(dump_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=err_fh,
        )
    except OSError as exc:
        err_fh.close()
        raise StoreError(f"the dump's load script could not be read: {exc}") from exc
    seen: set[tuple[str, str]] = set()
    current: tuple[str, str] | None = None
    tabs = 0
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            # a line ends in "\n" or "\r\n" (pg_restore on Windows writes the latter); any other carriage return is
            # inside the line, and COPY text never holds one there (it writes the two characters backslash, r)
            body = raw[:-1] if raw.endswith(b"\n") else raw
            if body.endswith(b"\r") and raw.endswith(b"\n"):
                body = body[:-1]
            if current is not None:
                if body == b"\\.":
                    yield "end", current, None
                    current = None
                    continue
                if b"\r" in body:
                    raise StoreError(
                        f"the dump's load script holds a carriage return inside a row of {current[0]}.{current[1]}"
                    )
                if body.count(b"\t") != tabs:
                    raise StoreError(
                        f"the dump's load script holds a line in the data of {current[0]}.{current[1]} that is not a "
                        f"row of its columns: {body[:200]!r}"
                    )
                yield "row", body + b"\n", None
                continue
            try:
                line = body.decode("utf-8").rstrip("\r")
            except UnicodeDecodeError as exc:
                raise StoreError("the dump's load script is not UTF-8 text outside its data") from exc
            if not line or line.startswith("--") or line == _SCRIPT_SEARCH_PATH or _SCRIPT_GUARD_RE.fullmatch(line):
                continue
            m = _SCRIPT_SET_RE.fullmatch(line)
            if m is not None and m.group(1) in _SCRIPT_SETTINGS:
                if m.group(1) == "client_encoding" and m.group(2) != "'UTF8'":
                    raise StoreError(f"the dump's load script sets an encoding a restore refuses: {line[:200]!r}")
                continue
            m = _SCRIPT_COPY_RE.fullmatch(line)
            if m is not None and (m.group(1), m.group(2)) in tables and (m.group(1), m.group(2)) not in seen:
                current = (m.group(1), m.group(2))
                seen.add(current)
                cols = [_unquote_ident(c) for c in m.group(3).split(", ")]
                tabs = len(cols) - 1
                yield "copy", current, cols
                continue
            raise StoreError(f"the dump's load script holds a statement a restore never runs: {line[:200]!r}")
        try:
            rc = proc.wait(timeout=_SUBPROCESS_TIMEOUT_S)
        except subprocess.TimeoutExpired as exc:
            raise StoreError("the dump's load script did not finish") from exc
        if rc != 0:
            err_fh.seek(0)
            raise StoreError(
                "the dump's load script could not be read: "
                + err_fh.read(2000).decode("utf-8", "replace").strip()
            )
        if current is not None or seen != tables:
            raise StoreError("the dump's load script does not match its table of contents")
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
        if proc.stdout is not None:
            proc.stdout.close()
        err_fh.close()


def _check_restore_script(pg_restore_bin: Path, dump_path: Path, list_path: Path, tables: set[tuple[str, str]]) -> None:
    """Refuse the dump before anything changes unless its load is exactly one COPY per listed table, with data rows
    of that COPY's columns, and pg_restore's own settings (``_restore_script_events``)."""
    for _event in _restore_script_events(pg_restore_bin, dump_path, list_path, tables):
        pass


def _load_restore_data(
    conn: Any,
    pg_restore_bin: Path,
    dump_path: Path,
    list_path: Path,
    tables: set[tuple[str, str]],
) -> None:
    """Step 3: stream the listed entries' data rows into the target, each under a COPY written here from the
    table's own columns in the rebuilt schema. No statement from the archive reaches the server."""
    _psycopg_mod, sql, _ts = _psycopg()
    events_it = _restore_script_events(pg_restore_bin, dump_path, list_path, tables)
    copy_cm: Any = None
    copy: Any = None
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL row_security = off")
            cur.execute("SET LOCAL statement_timeout = 0")
            for kind, a, b in events_it:
                if kind == "copy":
                    sch, tbl = a
                    if b != _secret_table_cols(cur, sch, tbl):
                        raise StoreError(f"the dump's columns of {sch}.{tbl} are not the table's: {', '.join(b)}")
                    copy_cm = cur.copy(
                        sql.SQL("COPY {}.{} ({}) FROM STDIN").format(
                            sql.Identifier(sch),
                            sql.Identifier(tbl),
                            sql.SQL(", ").join(sql.Identifier(c) for c in b),
                        )
                    )
                    copy = copy_cm.__enter__()
                elif kind == "row":
                    copy.write(a)
                else:
                    cm, copy_cm, copy = copy_cm, None, None
                    cm.__exit__(None, None, None)
            cur.execute("SET LOCAL row_security = on")      # the rest of the transaction meets RLS as before
    except BaseException as exc:
        if copy_cm is not None:
            try:
                copy_cm.__exit__(type(exc), exc, exc.__traceback__)
            except Exception:  # noqa: BLE001
                pass
        raise
    finally:
        events_it.close()


def _prepare_restore_load(pg_restore_bin: Path, dump_path: Path, work_dir: Path) -> tuple[Path, set[tuple[str, str]]]:
    """Check the dump's table of contents and load script; return the ``--use-list`` file and its tables."""
    toc_lines = _verify_dump_toc(pg_restore_bin, dump_path)
    list_path = work_dir / "restore.list"
    tables = _select_restore_toc(toc_lines, list_path)
    _check_restore_script(pg_restore_bin, dump_path, list_path, tables)
    return list_path, tables


def dump_to_file(out_path: Path, *, conn: Any | None = None) -> DumpManifest:
    """Write a manifest-driven, snapshot-consistent data-only PostgreSQL custom dump.

    Opens a ``REPEATABLE READ, READ ONLY`` transaction, calls ``pg_export_snapshot()``,
    collects row counts, schema state, chain head, and partition ranges from the exact
    same snapshot, invokes ``pg_dump --snapshot=<id> --data-only --format=custom
    --compress=6 --enable-row-security``, verifies the TOC with ``pg_restore --list``,
    and writes a sibling ``.manifest.xml`` sidecar beside ``out_path``.
    """
    psycopg, _sql, TransactionStatus = _psycopg()
    out_path = Path(out_path)
    if safe_fs.supported():
        safe_fs.makedirs(out_path.parent)
    else:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    spec = render.backup_spec()

    owned_conn = None
    prev_autocommit: bool | None = None
    if conn is None:
        conninfo_str, params, _role = _build_conninfo_for_role("backup")
        owned_conn = _connect(conninfo_str, autocommit=False)
        snap_conn = owned_conn
    else:
        params = _params_from_conn(conn)
        if conn.info.transaction_status == TransactionStatus.IDLE:
            snap_conn = conn
            prev_autocommit = conn.autocommit
            if prev_autocommit:
                conn.autocommit = False
        else:
            # Caller is already inside an open transaction (e.g. migrate holding a table lock).
            # Open a dedicated read-only connection so REPEATABLE READ + pg_export_snapshot() succeeds.
            conninfo_str = psycopg.conninfo.make_conninfo(**params)
            owned_conn = _connect(conninfo_str, autocommit=False)
            snap_conn = owned_conn

    tmp_path = out_path.with_name(f".{out_path.name}.{secrets.token_hex(6)}.tmp")
    try:
        with snap_conn.cursor() as cur:
            cur.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute("SELECT pg_export_snapshot()")
            snapshot_id = str(cur.fetchone()[0])

            pg_major, schema_version, compatible_from, row_counts, chain_head, partition_ranges = (
                _query_dump_metadata(cur, spec)
            )

            pg_dump_bin = find_pg_binary("pg_dump", preferred_major=pg_major)
            pg_restore_bin = find_pg_binary("pg_restore", preferred_major=pg_major)
            client_major = _pg_tool_major(pg_dump_bin)
            if client_major < pg_major:
                raise StoreError(
                    f"pg_dump major version {client_major} is older than server major version {pg_major}"
                )

            cmd = [
                str(pg_dump_bin),
                f"--snapshot={snapshot_id}",
                "--data-only",
                "--format=custom",
                "--compress=6",
                "--enable-row-security",
            ]
            for sch in spec.schemas:
                cmd.append(f"--schema={sch}")
            for excl in spec.exclude_table_data:
                cmd.append(f"--exclude-table-data={excl}")
            cmd.extend(["--dbname", params.get("dbname", "spoolwarden"), "--file", str(tmp_path)])

            res = subprocess.run(
                cmd,
                env=_libpq_env(params),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT_S,
                check=False,
            )
            if res.returncode != 0:
                raise StoreError(f"pg_dump failed (exit {res.returncode}): {(res.stderr or '').strip()}")

        snap_conn.rollback()

        _verify_dump_toc(pg_restore_bin, tmp_path)
        sha256 = _sha256_file(tmp_path)
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        if safe_fs.supported():
            safe_fs.rename(tmp_path, out_path)
            safe_fs.fsync_dir(out_path.parent)
        else:
            os.replace(tmp_path, out_path)

        manifest = DumpManifest(
            sha256=sha256,
            pg_major=pg_major,
            schema_version=schema_version,
            compatible_from=compatible_from,
            row_counts=row_counts,
            chain_head=chain_head,
            partition_ranges=partition_ranges,
        )
        write_dump_manifest(manifest_sidecar_path(out_path), manifest)
        return manifest
    except BaseException:
        try:
            snap_conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            _unlink_path(tmp_path)
        except OSError:
            pass
        raise
    finally:
        if owned_conn is not None:
            owned_conn.close()
        elif prev_autocommit is not None:
            conn.autocommit = prev_autocommit


# ---------------------------------------------------------------- marker & live.xml helpers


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


def _file_store_last_id() -> int:
    try:
        return int(events.last_id())
    except Exception:  # noqa: BLE001
        return 0


def _encode_scalar_attr(val: Any) -> tuple[str, str]:
    """Encode a Python/PostgreSQL value into ``(kind, text)`` for XML storage."""
    if val is None:
        return "null", ""
    if isinstance(val, bool):
        return "bool", "true" if val else "false"
    if isinstance(val, int):
        return "int", str(val)
    if isinstance(val, (bytes, bytearray, memoryview)):
        return "hex", _to_bytes(val).hex()
    if isinstance(val, datetime):
        return "dt", _utc_iso(val)
    if isinstance(val, (list, tuple)):
        return "list", ""
    return "str", str(val)


def _decode_scalar_el(el: ET.Element) -> Any:
    kind = el.get("kind", "str")
    text = el.text or ""
    if kind == "null":
        return None
    if kind == "bool":
        return text == "true"
    if kind == "int":
        return int(text)
    if kind == "hex":
        return bytes.fromhex(text)
    if kind == "dt":
        return _parse_dt(text)
    if kind == "list":
        return [(item.text or "") for item in el.findall("item")]
    return text


def _append_field_el(parent: ET.Element, name: str, val: Any) -> None:
    kind, text = _encode_scalar_attr(val)
    f = ET.SubElement(parent, "col", name=name, kind=kind)
    if kind == "list":
        for item in val:
            it = ET.SubElement(f, "item")
            it.text = str(item)
    elif kind != "null":
        f.text = text


def _write_disaster_live_state(live_xml_path: Path) -> str:
    """``live.xml`` for disaster mode, which only the caller's explicit request selects (revision 5 §11.5)."""
    root = ET.Element("live-security-state", version="1", mode="disaster", file_last_id=str(_file_store_last_id()))
    ET.indent(root)
    _atomic_write_bytes(live_xml_path, ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n", 0o600)
    return "disaster"


def _capture_live_state(live_conninfo: str, live_xml_path: Path) -> str:
    """Read live security state read-only into ``live.xml`` and return ``'same_host'``.

    Never selects disaster mode: a live database that cannot be read, is not initialised or has no policy raises
    (``StoreUnavailable`` / ``StoreError``) and writes nothing, so the restore stops before step 2.
    """
    psycopg, sql, _ts = _psycopg()
    file_last_id = _file_store_last_id()
    root = ET.Element("live-security-state", version="1", file_last_id=str(file_last_id))

    conn = _connect(live_conninfo, autocommit=False)

    try:
        with conn.cursor() as cur:
            cur.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute(
                "SELECT to_regclass('identity.app_user'), to_regclass('policy.document'), "
                "to_regclass('policy.role'), to_regclass('audit.chain_head')"
            )
            regs = cur.fetchone()
            if not regs or any(r is None for r in regs):
                raise StoreError(
                    "the live Enterprise database is not initialised, so its security state cannot be read; "
                    "nothing was changed (restore with --disaster to skip the never-wider rules)"
                )

            cur.execute(
                "SELECT version, created_at, written_by, actor_type, actor_id, actor_name, reason, "
                "document, document_sha256, toggles_on, admins_local_only, password_max_age_days, "
                "browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
                "sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
                "manager_min_aal, admin_min_aal, audit_keep_days, auditor_min_aal, "
                "sso_mfa_contexts, step_up_directory_exempt, step_up_service_accounts_exempt, "
                "service_accounts_delegated_max_days "
                "FROM policy.document ORDER BY version DESC LIMIT 1"
            )
            pol_row = cur.fetchone()
            if pol_row is None:
                raise StoreError(
                    "the live Enterprise database has no policy, so its security state cannot be read; "
                    "nothing was changed (restore with --disaster to skip the never-wider rules)"
                )

            root.set("mode", "same_host")

            # 1. Policy document + derived rows
            pol_cols = (
                "version", "created_at", "written_by", "actor_type", "actor_id", "actor_name", "reason",
                "document", "document_sha256", "toggles_on", "admins_local_only", "password_max_age_days",
                "browser_idle_s", "browser_abs_s", "client_sliding_s", "client_abs_s",
                "sso_client_sliding_s", "sso_client_abs_s", "max_sessions_per_user",
                "manager_min_aal", "admin_min_aal", "audit_keep_days", "auditor_min_aal",
                "sso_mfa_contexts", "step_up_directory_exempt", "step_up_service_accounts_exempt",
                "service_accounts_delegated_max_days",
            )
            pol_ver = int(pol_row[0])
            pol_el = ET.SubElement(root, "policy")
            doc_el = ET.SubElement(pol_el, "document")
            for name, val in zip(pol_cols, pol_row):
                _append_field_el(doc_el, name, val)

            cur.execute(
                "SELECT source, issuer, jit, default_role "
                "FROM policy.source_setting WHERE version = %s ORDER BY source",
                (pol_ver,),
            )
            ss_el = ET.SubElement(pol_el, "source-settings")
            for row in cur.fetchall():
                item = ET.SubElement(ss_el, "row")
                for name, val in zip(("source", "issuer", "jit", "default_role"), row):
                    _append_field_el(item, name, val)

            cur.execute(
                "SELECT source, kind, ord, group_exact, role_id "
                "FROM policy.group_rule WHERE version = %s ORDER BY source, kind, ord",
                (pol_ver,),
            )
            gr_el = ET.SubElement(pol_el, "group-rules")
            for row in cur.fetchall():
                item = ET.SubElement(gr_el, "row")
                for name, val in zip(("source", "kind", "ord", "group_exact", "role_id"), row):
                    _append_field_el(item, name, val)

            cur.execute(
                "SELECT kind, role_id FROM policy.device_role WHERE version = %s ORDER BY kind",
                (pol_ver,),
            )
            dr_el = ET.SubElement(pol_el, "device-roles")
            for row in cur.fetchall():
                item = ET.SubElement(dr_el, "row")
                for name, val in zip(("kind", "role_id"), row):
                    _append_field_el(item, name, val)

            # 2. Roles & grants
            cur.execute(
                "SELECT id, name, builtin, device, admin_class, created_at, updated_at, written_by "
                "FROM policy.role ORDER BY id"
            )
            roles_el = ET.SubElement(root, "roles")
            role_cols = ("id", "name", "builtin", "device", "admin_class", "created_at", "updated_at", "written_by")
            for row in cur.fetchall():
                item = ET.SubElement(roles_el, "role")
                for name, val in zip(role_cols, row):
                    _append_field_el(item, name, val)

            cur.execute(
                "SELECT role_id, scope, name, level FROM policy.role_grant ORDER BY role_id, scope, name"
            )
            grants_el = ET.SubElement(root, "role-grants")
            for row in cur.fetchall():
                item = ET.SubElement(grants_el, "grant")
                for name, val in zip(("role_id", "scope", "name", "level"), row):
                    _append_field_el(item, name, val)

            # 3. Accounts
            cur.execute(
                sql.SQL("SELECT {} FROM identity.app_user ORDER BY id").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in _LIVE_USER_COLS)
                )
            )
            users_el = ET.SubElement(root, "users")
            user_cols = _LIVE_USER_COLS
            for row in cur.fetchall():
                item = ET.SubElement(users_el, "user")
                for name, val in zip(user_cols, row):
                    _append_field_el(item, name, val)

            # 4. Credentials & per-type secret tables (generic over identity.credential_type)
            cur.execute(
                "SELECT id, user_id, type, state, name, created_at, changed_at, last_used_at, expires_at, written_by "
                "FROM identity.credential ORDER BY user_id, id"
            )
            creds_el = ET.SubElement(root, "credentials")
            cred_cols = (
                "id", "user_id", "type", "state", "name",
                "created_at", "changed_at", "last_used_at", "expires_at", "written_by",
            )
            for row in cur.fetchall():
                item = ET.SubElement(creds_el, "credential")
                for name, val in zip(cred_cols, row):
                    _append_field_el(item, name, val)

            cur.execute("SELECT id, secret_table FROM identity.credential_type ORDER BY id")
            secret_tables_el = ET.SubElement(root, "credential-secrets")
            for ctype, secret_table in cur.fetchall():
                if "." not in str(secret_table):
                    continue
                st_sch, st_tbl = str(secret_table).split(".", 1)
                cur.execute(
                    "SELECT a.attname "
                    "FROM pg_catalog.pg_attribute a "
                    "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = %s AND c.relname = %s "
                    "  AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = '' "
                    "ORDER BY a.attnum",
                    (st_sch, st_tbl),
                )
                cols = [str(r[0]) for r in cur.fetchall()]
                if not cols:
                    continue
                tbl_el = ET.SubElement(secret_tables_el, "secret-table", type=str(ctype), table=f"{st_sch}.{st_tbl}")
                cur.execute(
                    sql.SQL("SELECT {cols} FROM {sch}.{tbl}").format(
                        cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                        sch=sql.Identifier(st_sch),
                        tbl=sql.Identifier(st_tbl),
                    )
                )
                for row in cur.fetchall():
                    r_el = ET.SubElement(tbl_el, "row")
                    for cname, cval in zip(cols, row):
                        _append_field_el(r_el, cname, cval)

            # 5. Service accounts, CIDRs, disables
            cur.execute(
                "SELECT id, name, token_hash, role_id, owner_id, created_by, created_at, "
                "expires_at, active, last_used_at "
                "FROM identity.service_account ORDER BY id"
            )
            sas_el = ET.SubElement(root, "service-accounts")
            sa_cols = (
                "id", "name", "token_hash", "role_id", "owner_id",
                "created_by", "created_at", "expires_at", "active", "last_used_at",
            )
            for row in cur.fetchall():
                item = ET.SubElement(sas_el, "sa")
                for name, val in zip(sa_cols, row):
                    _append_field_el(item, name, val)

            cur.execute(
                "SELECT service_account_id, cidr::text FROM identity.service_account_cidr ORDER BY service_account_id, cidr"
            )
            cidrs_el = ET.SubElement(root, "service-account-cidrs")
            for sa_id, cidr in cur.fetchall():
                item = ET.SubElement(cidrs_el, "cidr")
                _append_field_el(item, "service_account_id", sa_id)
                _append_field_el(item, "cidr", cidr)

            cur.execute(
                "SELECT service_account_id, reason, at, written_by "
                "FROM identity.service_account_disable ORDER BY service_account_id"
            )
            dis_el = ET.SubElement(root, "service-account-disables")
            for row in cur.fetchall():
                item = ET.SubElement(dis_el, "disable")
                for name, val in zip(("service_account_id", "reason", "at", "written_by"), row):
                    _append_field_el(item, name, val)

            # 6. SCIM token
            cur.execute("SELECT token_hash, created_at FROM federation.scim_token WHERE singleton")
            scim_row = cur.fetchone()
            if scim_row is not None:
                scim_el = ET.SubElement(root, "scim-token")
                _append_field_el(scim_el, "token_hash", scim_row[0])
                _append_field_el(scim_el, "created_at", scim_row[1])

            # 7. Chain head
            cur.execute(
                "SELECT last_id, chain_id, chain_hash, pruned_below, pruned_anchor_hash "
                "FROM audit.chain_head WHERE singleton"
            )
            ch_row = cur.fetchone()
            if ch_row is not None:
                ch_el = ET.SubElement(root, "chain-head")
                for name, val in zip(("last_id", "chain_id", "chain_hash", "pruned_below", "pruned_anchor_hash"), ch_row):
                    _append_field_el(ch_el, name, val)

            # 8. Session revocations, configuration secrets and replay caches (carried in step 4)
            for el_name, query, cols in _LIVE_CARRIED_SETS:
                cur.execute(query)
                set_el = ET.SubElement(root, el_name)
                for row in cur.fetchall():
                    item = ET.SubElement(set_el, "row")
                    for name, val in zip(cols, row):
                        _append_field_el(item, name, val)

            # 9. ACME account keys, conditions, forwarding cursors, chain starts and drained spool ids, every column
            for el_name, sch, tbl in _LIVE_REPLACED_TABLES + _LIVE_UNION_TABLES:
                tcols = _secret_table_cols(cur, sch, tbl)
                set_el = ET.SubElement(root, el_name)
                cur.execute(
                    sql.SQL("SELECT {cols} FROM {sch}.{tbl}").format(
                        cols=sql.SQL(", ").join(sql.Identifier(c) for c in tcols),
                        sch=sql.Identifier(sch),
                        tbl=sql.Identifier(tbl),
                    )
                )
                for row in cur.fetchall():
                    item = ET.SubElement(set_el, "row")
                    for name, val in zip(tcols, row):
                        _append_field_el(item, name, val)

            conn.rollback()
    except psycopg.Error as exc:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise StoreUnavailable(
            f"the live Enterprise security state could not be read ({exc}); nothing was changed"
        ) from exc
    except BaseException:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()

    ET.indent(root)
    _atomic_write_bytes(live_xml_path, ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n", 0o600)
    return "same_host"


def _row_dict(el: ET.Element) -> dict[str, Any]:
    return {c.get("name") or "": _decode_scalar_el(c) for c in el.findall("col")}


def _read_live_state(live_xml_path: Path) -> dict[str, Any]:
    raw = safe_fs.read_bytes(live_xml_path) if safe_fs.supported() else live_xml_path.read_bytes()
    root = SafeET.fromstring(raw)
    mode = root.get("mode", "disaster")
    out: dict[str, Any] = {
        "mode": mode,
        "file_last_id": int(root.get("file_last_id") or "0"),
        "chain_head": None,
    }
    if mode != "same_host":
        return out
    pol_el = root.find("policy")
    out["policy"] = {
        "document": _row_dict(pol_el.find("document")) if pol_el is not None and pol_el.find("document") is not None else None,
        "source_settings": [_row_dict(r) for r in (pol_el.findall("source-settings/row") if pol_el is not None else [])],
        "group_rules": [_row_dict(r) for r in (pol_el.findall("group-rules/row") if pol_el is not None else [])],
        "device_roles": [_row_dict(r) for r in (pol_el.findall("device-roles/row") if pol_el is not None else [])],
    }
    out["roles"] = [_row_dict(r) for r in root.findall("roles/role")]
    out["role_grants"] = [_row_dict(r) for r in root.findall("role-grants/grant")]
    out["users"] = [_row_dict(r) for r in root.findall("users/user")]
    out["credentials"] = [_row_dict(r) for r in root.findall("credentials/credential")]
    secrets_by_table: list[tuple[str, str, list[dict[str, Any]]]] = []
    for st in root.findall("credential-secrets/secret-table"):
        secrets_by_table.append((
            st.get("type") or "",
            st.get("table") or "",
            [_row_dict(r) for r in st.findall("row")],
        ))
    out["credential_secrets"] = secrets_by_table
    out["service_accounts"] = [_row_dict(r) for r in root.findall("service-accounts/sa")]
    out["service_account_cidrs"] = [_row_dict(r) for r in root.findall("service-account-cidrs/cidr")]
    out["service_account_disables"] = [_row_dict(r) for r in root.findall("service-account-disables/disable")]
    scim_el = root.find("scim-token")
    out["scim_token"] = _row_dict(scim_el) if scim_el is not None else None
    ch_el = root.find("chain-head")
    out["chain_head"] = _row_dict(ch_el) if ch_el is not None else None
    for el_name, _query, _cols in _LIVE_CARRIED_SETS:
        out[el_name] = [_row_dict(r) for r in root.findall(f"{el_name}/row")]
    for el_name, _sch, _tbl in _LIVE_REPLACED_TABLES + _LIVE_UNION_TABLES:
        if root.find(el_name) is not None:
            out[el_name] = [_row_dict(r) for r in root.findall(f"{el_name}/row")]
    return out


# ---------------------------------------------------------------- step 2 helpers


def _infer_dump_version(dump_path: Path, pg_restore_bin: Path) -> tuple[int, DumpManifest | None]:
    sidecar = manifest_sidecar_path(dump_path)
    if sidecar.is_file():
        dm = read_dump_manifest(sidecar)
        return dm.schema_version, dm
    # Fallback for a bare dump file without a sidecar: extract ops.schema_state COPY text.
    try:
        res = subprocess.run(
            [str(pg_restore_bin), "--data-only", "--schema=ops", "--table=schema_state", "-f", "-", str(dump_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if res.returncode == 0:
            lines = (res.stdout or "").splitlines()
            for idx, ln in enumerate(lines):
                if ln.startswith("COPY ops.schema_state"):
                    if idx + 1 < len(lines) and lines[idx + 1] != "\\.":
                        cols = lines[idx + 1].split("\t")
                        if len(cols) >= 2 and cols[1].isdigit():
                            return int(cols[1]), None
    except (OSError, subprocess.SubprocessError):
        pass
    req_ver, _compat = migrate.schema_requirement()
    return req_ver, None


def _month_bounds(year: int, month: int) -> tuple[str, str]:
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return start.strftime("%Y-%m-%dT00:00:00Z"), end.strftime("%Y-%m-%dT00:00:00Z")


def _iter_months(lo_text: str | None, hi_text: str | None) -> list[tuple[int, int]]:
    if not lo_text or not hi_text:
        return []
    m_lo = _ISO_YM_RE.match(lo_text.strip())
    m_hi = _ISO_YM_RE.match(hi_text.strip())
    if not m_lo or not m_hi:
        return []
    y, m = int(m_lo.group(1)), int(m_lo.group(2))
    ey, em = int(m_hi.group(1)), int(m_hi.group(2))
    out: list[tuple[int, int]] = []
    while (y, m) <= (ey, em):
        out.append((y, m))
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1
    return out


def _ensure_restore_partitions(
    cur: Any,
    toc_tables: set[tuple[str, str]],
    dump_manifest: DumpManifest | None,
) -> None:
    """Create every monthly range partition needed by the dump's data and ranges."""
    _psycopg_mod, sql, _ts = _psycopg()
    cur.execute(
        "SELECT n.nspname, c.relname "
        "FROM pg_catalog.pg_partitioned_table pt "
        "JOIN pg_catalog.pg_class c ON c.oid = pt.partrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "ORDER BY n.nspname, c.relname"
    )
    parents = {(str(sch), str(tbl)) for sch, tbl in cur.fetchall()}

    # Collect (schema, parent, year, month) from TOC partition table names and manifest partition_ranges.
    needed: set[tuple[str, str, int, int]] = set()
    for sch, rel in toc_tables:
        m = _MONTH_PART_RE.match(rel)
        if m and (sch, m.group(1)) in parents:
            needed.add((sch, m.group(1), int(m.group(2)), int(m.group(3))))

    if dump_manifest is not None:
        for fq, (lo, hi) in dump_manifest.partition_ranges.items():
            if "." not in fq:
                continue
            sch, parent = fq.split(".", 1)
            if (sch, parent) not in parents:
                continue
            for yr, mo in _iter_months(lo, hi):
                needed.add((sch, parent, yr, mo))

    # Also ensure current and next month partitions exist for every partitioned parent table.
    now = _utc_now()
    next_mo_y, next_mo = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    for sch, parent in parents:
        needed.add((sch, parent, now.year, now.month))
        needed.add((sch, parent, next_mo_y, next_mo))

    for sch, parent, yr, mo in sorted(needed):
        part_name = f"{parent}_y{yr:04d}m{mo:02d}"
        lo_iso, hi_iso = _month_bounds(yr, mo)
        cur.execute(
            sql.SQL(
                "CREATE TABLE IF NOT EXISTS {sch}.{part} PARTITION OF {sch}.{parent} "
                "FOR VALUES FROM ({lo}) TO ({hi})"
            ).format(
                sch=sql.Identifier(sch),
                part=sql.Identifier(part_name),
                parent=sql.Identifier(parent),
                lo=sql.Literal(lo_iso),
                hi=sql.Literal(hi_iso),
            )
        )


def _ensure_restore_state_table(cur: Any) -> None:
    cur.execute("CREATE SCHEMA IF NOT EXISTS restore_state")
    cur.execute("REVOKE ALL ON SCHEMA restore_state FROM PUBLIC")
    cur.execute(
        "CREATE TABLE IF NOT EXISTS restore_state.restore_pending ("
        "singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton), "
        "restore_id text NOT NULL, "
        "step text NOT NULL CHECK (step IN ('started', 'schema', 'loaded')), "
        "dump_sha256 bytea NOT NULL, "
        "started_at timestamptz NOT NULL DEFAULT now())"
    )


def _delete_migration_seeded_rows(cur: Any, toc_tables: set[tuple[str, str]]) -> None:
    """Delete migration-seeded rows right before step 3's data-only pg_restore.

    Disables user triggers on ``policy.role_grant`` and ``policy.role`` so built-in
    rows can be removed and reloaded by COPY without tripping ``role_builtin_immutable``
    or ``role_admin_class_guard``. Step 4 re-enables them before applying never-wider rules.
    """
    _psycopg_mod, sql, _ts = _psycopg()
    if ("policy", "role_grant") in toc_tables or ("policy", "role") in toc_tables:
        cur.execute("ALTER TABLE policy.role_grant DISABLE TRIGGER USER")
        cur.execute("ALTER TABLE policy.role DISABLE TRIGGER USER")
    for sch, tbl in _SEEDED_TABLES:
        if (sch, tbl) not in toc_tables:
            continue
        cur.execute(
            "SELECT to_regclass(%s)",
            (f"{sch}.{tbl}",),
        )
        if cur.fetchone()[0] is None:
            continue
        cur.execute(
            sql.SQL("DELETE FROM {}.{}").format(sql.Identifier(sch), sql.Identifier(tbl))
        )


def _sync_identity_sequences(cur: Any) -> None:
    """Advance identity sequences past max(col) after data-only pg_restore."""
    _psycopg_mod, sql, _ts = _psycopg()
    for sch, tbl, col in (
        ("policy", "document", "version"),
        ("audit", "prune_log", "id"),
        ("identity", "helper_attempt", "id"),
    ):
        cur.execute("SELECT to_regclass(%s)", (f"{sch}.{tbl}",))
        if cur.fetchone()[0] is None:
            continue
        cur.execute(
            sql.SQL(
                "SELECT pg_catalog.setval("
                "pg_catalog.pg_get_serial_sequence({fq}, {col}), "
                "coalesce((SELECT max({cid}) FROM {sch}.{tbl}), 1), "
                "(SELECT count(*) > 0 FROM {sch}.{tbl}))"
            ).format(
                fq=sql.Literal(f"{sch}.{tbl}"),
                col=sql.Literal(col),
                cid=sql.Identifier(col),
                sch=sql.Identifier(sch),
                tbl=sql.Identifier(tbl),
            )
        )


def _read_builtin_roles(cur: Any) -> tuple[list[str], list[tuple[Any, ...]], list[str], list[tuple[Any, ...]]]:
    """The built-in ``policy.role`` rows and their ``policy.role_grant`` rows as the migrations seeded them:
    ``(role columns, role rows, grant columns, grant rows)``."""
    _psycopg_mod, sql, _ts = _psycopg()
    role_cols = _secret_table_cols(cur, "policy", "role")
    grant_cols = _secret_table_cols(cur, "policy", "role_grant")
    cur.execute(
        sql.SQL("SELECT {} FROM policy.role WHERE builtin ORDER BY id").format(
            sql.SQL(", ").join(sql.Identifier(c) for c in role_cols)
        )
    )
    roles = [tuple(r) for r in cur.fetchall()]
    cur.execute(
        sql.SQL(
            "SELECT {} FROM policy.role_grant WHERE role_id IN (SELECT id FROM policy.role WHERE builtin) "
            "ORDER BY role_id, scope, name"
        ).format(sql.SQL(", ").join(sql.Identifier(c) for c in grant_cols))
    )
    grants = [tuple(r) for r in cur.fetchall()]
    return role_cols, roles, grant_cols, grants


def _reset_builtin_roles(
    cur: Any,
    seed: tuple[list[str], list[tuple[Any, ...]], list[str], list[tuple[Any, ...]]] | None,
) -> list[str]:
    """Step 4, before the role triggers are back on: the built-in roles and their grants become the shipped ones
    (read in step 2), whatever the dump held; a role the dump calls built-in that is not becomes a custom role (so
    the never-wider rules treat it as one). Returns ``builtin_role_reset:<id>`` for every role that differed."""
    if seed is None:
        raise StoreError("the shipped built-in roles were not read before the load")
    _psycopg_mod, sql, _ts = _psycopg()
    role_cols, seed_roles, grant_cols, seed_grants = seed
    id_at = role_cols.index("id")
    rid_at = grant_cols.index("role_id")
    seed_ids = {str(r[id_at]) for r in seed_roles}
    changes: list[str] = []

    cur.execute("SELECT id FROM policy.role WHERE builtin")
    for (rid,) in cur.fetchall():
        if str(rid) not in seed_ids:
            cur.execute("UPDATE policy.role SET builtin = false WHERE id = %s", (str(rid),))
            changes.append(f"builtin_role_reset:{rid}")

    # only what grants anything is compared (timestamps and writer columns differ in every honest dump)
    role_keys = [role_cols.index(c) for c in ("id", "builtin", "device", "admin_class") if c in role_cols]
    grant_keys = [grant_cols.index(c) for c in ("role_id", "scope", "name", "level")]

    def canon_rows(rows: list[tuple[Any, ...]], keys: list[int]) -> set[tuple[Any, ...]]:
        return {tuple(_canon(r[i]) for i in keys) for r in rows}

    for role_row in seed_roles:
        rid = str(role_row[id_at])
        want_grants = [g for g in seed_grants if str(g[rid_at]) == rid]
        cur.execute(
            sql.SQL("SELECT {} FROM policy.role WHERE id = %s").format(
                sql.SQL(", ").join(sql.Identifier(c) for c in role_cols)
            ),
            (rid,),
        )
        have_role = cur.fetchone()
        cur.execute(
            sql.SQL("SELECT {} FROM policy.role_grant WHERE role_id = %s").format(
                sql.SQL(", ").join(sql.Identifier(c) for c in grant_cols)
            ),
            (rid,),
        )
        have_grants = [tuple(r) for r in cur.fetchall()]
        role_same = have_role is not None and canon_rows([tuple(have_role)], role_keys) == canon_rows(
            [role_row], role_keys
        )
        if role_same and canon_rows(have_grants, grant_keys) == canon_rows(want_grants, grant_keys):
            continue
        changes.append(f"builtin_role_reset:{rid}")
        if have_role is None:
            cur.execute(
                sql.SQL("INSERT INTO policy.role ({}) VALUES ({})").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in role_cols),
                    sql.SQL(", ").join(sql.Placeholder() for _ in role_cols),
                ),
                list(role_row),
            )
        elif not role_same:
            cur.execute(
                sql.SQL("UPDATE policy.role SET ({}) = ROW({}) WHERE id = %s").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in role_cols),
                    sql.SQL(", ").join(sql.Placeholder() for _ in role_cols),
                ),
                [*role_row, rid],
            )
        cur.execute("DELETE FROM policy.role_grant WHERE role_id = %s", (rid,))
        for g in want_grants:
            cur.execute(
                sql.SQL("INSERT INTO policy.role_grant ({}) VALUES ({})").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in grant_cols),
                    sql.SQL(", ").join(sql.Placeholder() for _ in grant_cols),
                ),
                list(g),
            )
    return changes


def _refuse_schema_only_rows(cur: Any) -> None:
    """Step 4 refuses a load that left rows in a table whose data no dump carries (sessions, seals, codes...)."""
    _psycopg_mod, sql, _ts = _psycopg()
    for sch, tbl in _schema_only_tables():
        cur.execute("SELECT to_regclass(%s)", (f"{sch}.{tbl}",))
        if cur.fetchone()[0] is None:
            continue
        cur.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {}.{})").format(sql.Identifier(sch), sql.Identifier(tbl)))
        if bool(cur.fetchone()[0]):
            raise StoreError(f"the restored data holds rows in {sch}.{tbl}, which no dump carries; restore refused")


def _canon(val: Any) -> tuple[str, Any]:
    """A value from the database or from live.xml in one comparable form."""
    kind, text = _encode_scalar_attr(val)
    if kind == "list":
        return kind, tuple(str(item) for item in val)
    return kind, text


def _secret_table_cols(cur: Any, sch: str, tbl: str) -> list[str]:
    cur.execute(
        "SELECT a.attname "
        "FROM pg_catalog.pg_attribute a "
        "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relname = %s "
        "  AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = '' "
        "ORDER BY a.attnum",
        (sch, tbl),
    )
    return [str(r[0]) for r in cur.fetchall()]


def _live_credentials_canon(
    creds: list[dict[str, Any]],
    secrets_by_cred: dict[str, list[tuple[str, dict[str, Any]]]],
) -> set[tuple[Any, ...]]:
    out: set[tuple[Any, ...]] = set()
    for c in creds:
        out.add((str(c["id"]), str(c["type"]), str(c["state"]), _canon(c["changed_at"]), _canon(c["expires_at"])))
        for st_table, srow in secrets_by_cred.get(str(c["id"]), []):
            out.add((st_table, tuple((k, _canon(v)) for k, v in srow.items())))
    return out


def _restored_credentials_canon(cur: Any, user_id: str, live: dict[str, Any]) -> set[tuple[Any, ...]]:
    _psycopg_mod, sql, _ts = _psycopg()
    cur.execute(
        "SELECT id, type, state, changed_at, expires_at FROM identity.credential WHERE user_id = %s",
        (user_id,),
    )
    rows = cur.fetchall()
    out: set[tuple[Any, ...]] = {
        (str(r[0]), str(r[1]), str(r[2]), _canon(r[3]), _canon(r[4])) for r in rows
    }
    ids = [str(r[0]) for r in rows]
    for _ctype, st_table, _rows in live.get("credential_secrets") or []:
        if "." not in st_table or not ids:
            continue
        st_sch, st_tbl = st_table.split(".", 1)
        cols = _secret_table_cols(cur, st_sch, st_tbl)
        if "credential_id" not in cols:
            continue
        cur.execute(
            sql.SQL("SELECT {cols} FROM {sch}.{tbl} WHERE credential_id = ANY (%s)").format(
                cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                sch=sql.Identifier(st_sch),
                tbl=sql.Identifier(st_tbl),
            ),
            (ids,),
        )
        for row in cur.fetchall():
            out.add((st_table, tuple((c, _canon(v)) for c, v in zip(cols, row))))
    return out


def _carry_live_sets(cur: Any, live: dict[str, Any]) -> list[str]:
    """Step 4, same host: carry the live revocations (the later time wins), configuration secrets (the live set
    replaces the dump's) and replay caches (the union: more entries only refuse more replays)."""
    carried: list[str] = []
    for r in live.get("session-revocations") or []:
        cur.execute(
            "INSERT INTO auth.session_revocation (subject, at) VALUES (%s, %s) "
            "ON CONFLICT (subject) DO UPDATE SET at = greatest(auth.session_revocation.at, EXCLUDED.at)",
            (r["subject"], r["at"]),
        )
    cur.execute("SELECT name, value_enc FROM policy.config_secret")
    restored_secrets = {(str(r[0]), str(r[1])) for r in cur.fetchall()}
    cur.execute("DELETE FROM policy.config_secret")
    live_secrets: set[tuple[str, str]] = set()
    for r in live.get("config-secrets") or []:
        cur.execute(
            "INSERT INTO policy.config_secret (name, value_enc, updated_at, updated_by) VALUES (%s, %s, %s, %s)",
            (r["name"], r["value_enc"], r["updated_at"], r["updated_by"]),
        )
        live_secrets.add((str(r["name"]), str(r["value_enc"])))
    for name in sorted({n for n, _v in restored_secrets ^ live_secrets}):
        carried.append(f"config_secret_carried:{name}")
    for r in live.get("saml-assertions-seen") or []:
        cur.execute(
            "INSERT INTO federation.saml_assertion_seen (assertion_id, expires_at) VALUES (%s, %s) "
            "ON CONFLICT (assertion_id) DO UPDATE "
            "SET expires_at = greatest(federation.saml_assertion_seen.expires_at, EXCLUDED.expires_at)",
            (r["assertion_id"], r["expires_at"]),
        )
    for r in live.get("oidc-logout-jtis") or []:
        cur.execute(
            "INSERT INTO federation.oidc_logout_jti (jti_hash, until) VALUES (%s, %s) "
            "ON CONFLICT (jti_hash) DO UPDATE SET until = greatest(federation.oidc_logout_jti.until, EXCLUDED.until)",
            (r["jti_hash"], r["until"]),
        )
    carried.extend(_carry_live_tables(cur, live))
    return carried


def _carry_live_tables(cur: Any, live: dict[str, Any]) -> list[str]:
    """Step 4, same host: the live ACME account keys, conditions, forwarding cursors and chain starts replace the
    dump's, and the live drained spool ids are added to them; a table whose rows differed from the live ones is
    listed (``live_carried:<table>``). A live.xml without a table's element (an older one) leaves it as loaded."""
    _psycopg_mod, sql, _ts = _psycopg()
    carried: list[str] = []
    for el_name, sch, tbl in _LIVE_REPLACED_TABLES + _LIVE_UNION_TABLES:
        if el_name not in live:
            continue
        rows = live.get(el_name) or []
        tcols = _secret_table_cols(cur, sch, tbl)
        ident = sql.SQL("{}.{}").format(sql.Identifier(sch), sql.Identifier(tbl))
        cur.execute(sql.SQL("SELECT {cols} FROM {t}").format(
            cols=sql.SQL(", ").join(sql.Identifier(c) for c in tcols), t=ident))
        restored = {tuple(_canon(v) for v in row) for row in cur.fetchall()}
        live_set = {tuple(_canon(r.get(c)) for c in tcols) for r in rows}
        union = (el_name, sch, tbl) in _LIVE_UNION_TABLES
        if union and live_set <= restored or not union and live_set == restored:
            continue
        if not union:
            cur.execute(sql.SQL("DELETE FROM {}").format(ident))
        for r in rows:
            cols = [c for c in tcols if c in r]
            cur.execute(
                sql.SQL("INSERT INTO {t} ({cols}) VALUES ({ph}){tail}").format(
                    t=ident,
                    cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                    ph=sql.SQL(", ").join(sql.Placeholder() for _ in cols),
                    tail=sql.SQL(" ON CONFLICT DO NOTHING") if union else sql.SQL(""),
                ),
                [r[c] for c in cols],
            )
        carried.append(f"live_carried:{sch}.{tbl}")
    return carried


def _revoke_all_restored_sessions(cur: Any) -> None:
    """Every restore signs everyone out (revision 5 §11.1): a revoke-all row at now(), in every mode, so a grant or
    session issued before the restore is refused."""
    cur.execute(
        "INSERT INTO auth.session_revocation (subject, at) VALUES ('*', statement_timestamp()) "
        "ON CONFLICT (subject) DO UPDATE SET at = greatest(auth.session_revocation.at, EXCLUDED.at)"
    )


# ---------------------------------------------------------------- step 4 never-wider & audit


def _apply_never_wider(
    cur: Any,
    live: dict[str, Any],
    *,
    allow_wider: bool,
) -> tuple[list[str], list[str], list[str], bool]:
    """Apply step 4 never-wider rules in strict order:

    1. Insert any missing non-builtin live ``policy.role`` rows (no grants yet so
       ``admin_class`` stays false) so account updates have valid FK targets.
    2. When live ``admins_local_only`` is false, carry the live policy document first;
       otherwise reconcile/demote/remove accounts BEFORE inserting the live policy
       document or updating role grants so ``admins_local_only_role_guard`` never aborts
       and ``--allow-wider`` never resurrects a non-local admin.
    3. Reconcile role grants and insert ``policy.device_role`` rows for the carried
       policy version, then remove obsolete unreferenced non-builtin roles.
    """
    _psycopg_mod, sql, _ts = _psycopg()
    removed_accounts: list[str] = []
    role_changes: list[str] = []
    kept_live_keys: list[str] = []
    policy_carried = False

    pol = live.get("policy") or {}
    live_doc = pol.get("document")
    live_admins_local_only = bool(live_doc["admins_local_only"]) if live_doc is not None else False
    carried_ver: int | None = None

    def _insert_live_policy_doc() -> None:
        nonlocal carried_ver, policy_carried
        if live_doc is None or carried_ver is not None:
            return
        cur.execute(
            "INSERT INTO policy.document ("
            "actor_type, actor_id, actor_name, reason, document, document_sha256, "
            "toggles_on, admins_local_only, password_max_age_days, "
            "browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
            "sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
            "manager_min_aal, admin_min_aal, audit_keep_days, auditor_min_aal, "
            "sso_mfa_contexts, step_up_directory_exempt, step_up_service_accounts_exempt, "
            "service_accounts_delegated_max_days"
            ") VALUES ("
            "'restore', 'restore', 'restore', 'restore: live policy carried', "
            "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s"
            ") RETURNING version",
            (
                live_doc["document"],
                live_doc["document_sha256"],
                live_doc["toggles_on"],
                live_doc["admins_local_only"],
                live_doc["password_max_age_days"],
                live_doc["browser_idle_s"],
                live_doc["browser_abs_s"],
                live_doc["client_sliding_s"],
                live_doc["client_abs_s"],
                live_doc["sso_client_sliding_s"],
                live_doc["sso_client_abs_s"],
                live_doc["max_sessions_per_user"],
                live_doc["manager_min_aal"],
                live_doc["admin_min_aal"],
                live_doc["audit_keep_days"],
                live_doc.get("auditor_min_aal", 1),
                list(live_doc.get("sso_mfa_contexts") or []),
                bool(live_doc.get("step_up_directory_exempt", False)),
                bool(live_doc.get("step_up_service_accounts_exempt", True)),
                int(live_doc.get("service_accounts_delegated_max_days", 90)),
            ),
        )
        carried_ver = int(cur.fetchone()[0])
        policy_carried = True

        for ss in pol.get("source_settings") or []:
            cur.execute(
                "INSERT INTO policy.source_setting (version, source, issuer, jit, default_role) "
                "VALUES (%s, %s, %s, %s, %s)",
                (carried_ver, ss["source"], ss["issuer"], ss["jit"], ss["default_role"]),
            )
        for gr in pol.get("group_rules") or []:
            cur.execute(
                "INSERT INTO policy.group_rule (version, source, kind, ord, group_exact, role_id) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (carried_ver, gr["source"], gr["kind"], gr["ord"], gr["group_exact"], gr["role_id"]),
            )

    live_roles = {r["id"]: r for r in (live.get("roles") or [])}
    live_admin_role_ids = {rid for rid, r in live_roles.items() if bool(r.get("admin_class"))}
    live_grants_by_role: dict[str, set[tuple[str, str, int]]] = {rid: set() for rid in live_roles}
    for g in live.get("role_grants") or []:
        live_grants_by_role.setdefault(g["role_id"], set()).add((g["scope"], g["name"], int(g["level"])))

    cur.execute("SELECT id, name, builtin, device FROM policy.role")
    restored_roles = {str(r[0]): {"name": str(r[1]), "builtin": bool(r[2]), "device": bool(r[3])} for r in cur.fetchall()}

    cur.execute("SELECT role_id, scope, name, level FROM policy.role_grant")
    restored_grants_by_role: dict[str, set[tuple[str, str, int]]] = {}
    for rid, scope, name, level in cur.fetchall():
        restored_grants_by_role.setdefault(str(rid), set()).add((str(scope), str(name), int(level)))

    # ---- 4a. Ensure missing non-builtin live roles exist (admin_class stays false until grants apply) ----
    for rid, lr in sorted(live_roles.items()):
        if lr.get("builtin"):
            continue
        if rid not in restored_roles:
            cur.execute(
                "INSERT INTO policy.role (id, name, builtin, device) VALUES (%s, %s, false, %s)",
                (rid, lr["name"], bool(lr.get("device", False))),
            )
            role_changes.append(f"role_added:{rid}")

    if not live_admins_local_only:
        _insert_live_policy_doc()

    # ---- 4b. Apply account, credential, service-account, and SCIM rules ----
    live_users = {u["id"]: u for u in (live.get("users") or [])}
    cur.execute("SELECT id, username, source, active, role_id FROM identity.app_user ORDER BY id")
    restored_users = cur.fetchall()

    if not allow_wider:
        live_creds_by_user: dict[str, list[dict[str, Any]]] = {}
        for c in live.get("credentials") or []:
            live_creds_by_user.setdefault(c["user_id"], []).append(c)

        live_secrets_by_cred: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for _ctype, st_table, rows in live.get("credential_secrets") or []:
            for r in rows:
                cid = r.get("credential_id")
                if cid:
                    live_secrets_by_cred.setdefault(str(cid), []).append((st_table, r))

        # Deletions first, so a live name or subject an account in both carries never meets a deleted account's.
        kept_users: list[tuple[str, Any, Any, Any, Any, dict[str, Any]]] = []
        for uid, uname, src, r_active, r_role in restored_users:
            uid_s = str(uid)
            lu = live_users.get(uid_s)
            if (
                lu is None
                or lu["role_id"] not in live_roles
                or (live_admins_local_only and str(src) != "local" and str(lu["role_id"]) in live_admin_role_ids)
            ):
                cur.execute("DELETE FROM identity.app_user WHERE id = %s", (uid_s,))
                removed_accounts.append(str(uname))
                continue
            kept_users.append((uid_s, uname, src, r_active, r_role, lu))

        for uid_s, uname, src, r_active, r_role, lu in kept_users:
            # The live name, source, issuer, subject, must-change flag, passkey handle and SCIM flag stand.
            if all(k in lu for k in _LIVE_USER_COLS):
                cur.execute(
                    "UPDATE identity.app_user "
                    "SET username = %s, source = %s, issuer = %s, subject = %s, "
                    "must_change_password = %s, webauthn_handle = %s, scim_managed = %s "
                    "WHERE id = %s AND (username, source, issuer, subject, must_change_password, webauthn_handle, "
                    "scim_managed) IS DISTINCT FROM (%s, %s, %s, %s, %s, %s::bytea, %s)",
                    (
                        lu["username"], lu["source"], lu["issuer"], lu["subject"],
                        bool(lu["must_change_password"]), lu["webauthn_handle"], bool(lu["scim_managed"]), uid_s,
                        lu["username"], lu["source"], lu["issuer"], lu["subject"],
                        bool(lu["must_change_password"]), lu["webauthn_handle"], bool(lu["scim_managed"]),
                    ),
                )
                if cur.rowcount:
                    kept_live_keys.append(f"account_carried:{lu['username']}")

            new_active = bool(r_active) and bool(lu["active"])
            new_role = str(lu["role_id"])
            if new_active != bool(r_active) or new_role != str(r_role):
                cur.execute(
                    "UPDATE identity.app_user "
                    "SET active = %s, role_id = %s, "
                    "disabled_at = CASE WHEN NOT %s AND disabled_at IS NULL THEN coalesce(%s, now()) ELSE disabled_at END, "
                    "disabled_by = CASE WHEN NOT %s AND disabled_by = '' THEN %s ELSE disabled_by END, "
                    "updated_at = now() "
                    "WHERE id = %s",
                    (
                        new_active,
                        new_role,
                        new_active,
                        lu.get("disabled_at"),
                        new_active,
                        str(lu.get("disabled_by") or "restore"),
                        uid_s,
                    ),
                )
                if new_role != str(r_role):
                    role_changes.append(f"{uname}:{r_role}->{new_role}")
                if not new_active and bool(r_active):
                    removed_accounts.append(f"disabled:{uname}")

            # Replace restored credentials for accounts in both with the live credential set; a set that differs
            # is what --allow-wider would bring back, so it is listed.
            if _restored_credentials_canon(cur, uid_s, live) != _live_credentials_canon(
                live_creds_by_user.get(uid_s, []), live_secrets_by_cred
            ):
                kept_live_keys.append(f"credentials_carried:{lu.get('username', uname)}")
            cur.execute("DELETE FROM identity.credential WHERE user_id = %s", (uid_s,))
            for c in live_creds_by_user.get(uid_s, []):
                cur.execute(
                    "INSERT INTO identity.credential "
                    "(id, user_id, type, state, name, created_at, changed_at, last_used_at, expires_at, written_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        c["id"],
                        c["user_id"],
                        c["type"],
                        c["state"],
                        c["name"],
                        c["created_at"],
                        c["changed_at"],
                        c["last_used_at"],
                        c["expires_at"],
                        c["written_by"],
                    ),
                )
                for st_table, srow in live_secrets_by_cred.get(str(c["id"]), []):
                    if "." not in st_table:
                        continue
                    st_sch, st_tbl = st_table.split(".", 1)
                    col_names = list(srow.keys())
                    col_vals = [srow[k] for k in col_names]
                    cur.execute(
                        sql.SQL("INSERT INTO {sch}.{tbl} ({cols}) VALUES ({ph})").format(
                            sch=sql.Identifier(st_sch),
                            tbl=sql.Identifier(st_tbl),
                            cols=sql.SQL(", ").join(sql.Identifier(cn) for cn in col_names),
                            ph=sql.SQL(", ").join(sql.Placeholder() for _ in col_names),
                        ),
                        col_vals,
                    )

        # Service accounts: keep only if present live, with live token hash, active flag, CIDRs, disables.
        live_sas = {sa["id"]: sa for sa in (live.get("service_accounts") or [])}
        live_cidrs_by_sa: dict[str, list[str]] = {}
        for row in live.get("service_account_cidrs") or []:
            live_cidrs_by_sa.setdefault(str(row["service_account_id"]), []).append(str(row["cidr"]))
        live_disables = {str(d["service_account_id"]): d for d in (live.get("service_account_disables") or [])}

        cur.execute("SELECT id FROM identity.app_user")
        restored_user_ids = {str(r[0]) for r in cur.fetchall()}
        cur.execute(
            "SELECT id, name, token_hash, role_id, owner_id, created_by, expires_at, active "
            "FROM identity.service_account ORDER BY id"
        )
        for sa_id, sa_name, r_token_hash, r_role, r_owner, r_created_by, r_expires, r_active in cur.fetchall():
            sa_id_s = str(sa_id)
            lsa = live_sas.get(sa_id_s)
            if lsa is None or str(lsa["role_id"]) not in live_roles:
                cur.execute("DELETE FROM identity.service_account WHERE id = %s", (sa_id_s,))
                kept_live_keys.append(f"removed_sa:{sa_name}")
                continue
            if _to_bytes(r_token_hash) != _to_bytes(lsa["token_hash"]):
                kept_live_keys.append(f"sa_key_carried:{sa_name}")
            cur.execute(
                "SELECT cidr::text FROM identity.service_account_cidr WHERE service_account_id = %s",
                (sa_id_s,),
            )
            if sorted(str(r[0]) for r in cur.fetchall()) != sorted(live_cidrs_by_sa.get(sa_id_s, [])):
                kept_live_keys.append(f"sa_cidrs_carried:{sa_name}")
            # The live state, disables, expiry, role and owner binding stand; each one that differs from the
            # backup's is what --allow-wider would bring back, so it is listed.
            live_active = bool(lsa["active"]) and sa_id_s not in live_disables
            if bool(r_active) and not live_active:
                kept_live_keys.append(f"sa_disabled_carried:{sa_name}")
            if _canon(r_expires) != _canon(lsa["expires_at"]):
                kept_live_keys.append(f"sa_expiry_carried:{sa_name}")
            if str(r_role) != str(lsa["role_id"]):
                kept_live_keys.append(f"sa_role_carried:{sa_name}:{r_role}->{lsa['role_id']}")
            live_owner = str(lsa["owner_id"]) if lsa.get("owner_id") is not None else None
            live_created_by = str(lsa.get("created_by") or r_created_by)
            if (str(r_owner) if r_owner is not None else None) != live_owner or str(r_created_by) != live_created_by:
                kept_live_keys.append(f"sa_owner_carried:{sa_name}")
            sa_active = bool(lsa["active"])
            if live_owner is not None and live_owner not in restored_user_ids:
                # the live owner is not among the restored accounts: never an ownerless key, the key stays off
                live_owner, sa_active = None, False
                kept_live_keys.append(f"sa_owner_missing:{sa_name}")
            cur.execute(
                "UPDATE identity.service_account "
                "SET token_hash = %s, role_id = %s, expires_at = %s, active = %s, owner_id = %s, created_by = %s "
                "WHERE id = %s",
                (lsa["token_hash"], lsa["role_id"], lsa["expires_at"], sa_active, live_owner, live_created_by,
                 sa_id_s),
            )
            cur.execute("DELETE FROM identity.service_account_cidr WHERE service_account_id = %s", (sa_id_s,))
            for cidr in live_cidrs_by_sa.get(sa_id_s, []):
                cur.execute(
                    "INSERT INTO identity.service_account_cidr (service_account_id, cidr) VALUES (%s, %s::cidr)",
                    (sa_id_s, cidr),
                )
            ld = live_disables.get(sa_id_s)
            if ld is not None:
                cur.execute(
                    "INSERT INTO identity.service_account_disable (service_account_id, reason, at, written_by) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (service_account_id) DO NOTHING",
                    (sa_id_s, ld["reason"], ld["at"], ld["written_by"]),
                )
            kept_live_keys.append(f"sa:{sa_id_s}")

    else:
        # --allow-wider still enforces that no account keeps a role missing from live roles,
        # and when live admins_local_only=true, never leaves or resurrects a non-local admin.
        for uid, uname, src, _r_active, r_role in restored_users:
            uid_s = str(uid)
            r_role_s = str(r_role)
            if r_role_s not in live_roles:
                cur.execute("DELETE FROM identity.app_user WHERE id = %s", (uid_s,))
                removed_accounts.append(str(uname))
                continue
            if live_admins_local_only and str(src) != "local" and r_role_s in live_admin_role_ids:
                lu = live_users.get(uid_s)
                if lu is not None and str(lu["role_id"]) in live_roles and str(lu["role_id"]) not in live_admin_role_ids:
                    demoted_role = str(lu["role_id"])
                    cur.execute(
                        "UPDATE identity.app_user SET role_id = %s, updated_at = now() WHERE id = %s",
                        (demoted_role, uid_s),
                    )
                    role_changes.append(f"{uname}:{r_role_s}->{demoted_role}")
                else:
                    cur.execute("DELETE FROM identity.app_user WHERE id = %s", (uid_s,))
                    removed_accounts.append(str(uname))

    # SCIM token: the live hash or none, with --allow-wider too (it is not an account, credential or service-account
    # rule, which are all --allow-wider skips).
    cur.execute("DELETE FROM federation.scim_token")
    live_scim = live.get("scim_token")
    if live_scim is not None:
        cur.execute(
            "INSERT INTO federation.scim_token (singleton, token_hash, created_at) VALUES (true, %s, %s)",
            (live_scim["token_hash"], live_scim["created_at"]),
        )
        kept_live_keys.append("scim_token")

    if live_admins_local_only:
        _insert_live_policy_doc()

    # ---- 4c. Carry live role metadata and grants (leaving built-in rows untouched) ----
    for rid, lr in sorted(live_roles.items()):
        if lr.get("builtin"):
            continue
        existing = restored_roles.get(rid)
        if existing is not None and not existing["builtin"] and (
            existing["name"] != lr["name"] or existing["device"] != bool(lr.get("device", False))
        ):
            cur.execute(
                "UPDATE policy.role SET name = %s, device = %s, updated_at = now() "
                "WHERE id = %s AND NOT builtin",
                (lr["name"], bool(lr.get("device", False)), rid),
            )
            role_changes.append(f"role_updated:{rid}")

        want_grants = live_grants_by_role.get(rid, set())
        have_grants = restored_grants_by_role.get(rid, set())
        if want_grants != have_grants:
            cur.execute("DELETE FROM policy.role_grant WHERE role_id = %s", (rid,))
            for scope, name, level in sorted(want_grants):
                cur.execute(
                    "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES (%s, %s, %s, %s)",
                    (rid, scope, name, level),
                )
            role_changes.append(f"role_grants_carried:{rid}")

    # Now all live roles exist with derived admin_class: insert carried policy.device_role rows.
    if carried_ver is not None:
        for dr in pol.get("device_roles") or []:
            cur.execute(
                "INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, %s, %s)",
                (carried_ver, dr["kind"], dr["role_id"]),
            )

    # Remove non-builtin roles absent from live (after accounts referencing them are handled).
    for rid, info in sorted(restored_roles.items()):
        if info["builtin"] or rid in live_roles:
            continue
        cur.execute("DELETE FROM policy.role_grant WHERE role_id = %s", (rid,))
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM policy.device_role WHERE role_id = %s) "
            "OR EXISTS (SELECT 1 FROM identity.service_account WHERE role_id = %s) "
            "OR EXISTS (SELECT 1 FROM identity.app_user WHERE role_id = %s)",
            (rid, rid, rid),
        )
        in_use = bool(cur.fetchone()[0])
        if not in_use:
            cur.execute("DELETE FROM policy.role WHERE id = %s AND NOT builtin", (rid,))
        role_changes.append(f"role_removed:{rid}")

    return removed_accounts, role_changes, kept_live_keys, policy_carried


def _apply_disaster_invalidation(cur: Any) -> list[str]:
    """Disaster mode (§11.5): invalidate all service-account keys and the SCIM token."""
    invalidated: list[str] = []
    cur.execute("SELECT id FROM identity.service_account ORDER BY id")
    sa_ids = [str(r[0]) for r in cur.fetchall()]
    if sa_ids:
        cur.execute("UPDATE identity.service_account SET active = false")
        for sa_id in sa_ids:
            cur.execute(
                "INSERT INTO identity.service_account_disable (service_account_id, reason) "
                "VALUES (%s, 'disaster restore: key invalidated') "
                "ON CONFLICT (service_account_id) DO NOTHING",
                (sa_id,),
            )
            invalidated.append(f"sa_invalidated:{sa_id}")
    cur.execute("DELETE FROM federation.scim_token RETURNING singleton")
    if cur.fetchone() is not None:
        invalidated.append("scim_token_invalidated")
    return invalidated


def _write_fresh_ctx_key(cur: Any) -> None:
    """Write a brand-new RFC 2104 HMAC-SHA256 pad key pair to ``ctx.key``."""
    raw = secrets.token_bytes(32)
    padded = raw + b"\x00" * 32
    ikey = bytes(b ^ 0x36 for b in padded)
    okey = bytes(b ^ 0x5c for b in padded)
    cur.execute(
        "INSERT INTO ctx.key (singleton, ikey, okey, created_at) "
        "VALUES (true, %s, %s, now()) "
        "ON CONFLICT (singleton) DO UPDATE "
        "SET ikey = EXCLUDED.ikey, okey = EXCLUDED.okey, created_at = EXCLUDED.created_at",
        (ikey, okey),
    )


def _append_owner_security_event(
    cur: Any,
    *,
    kind: str,
    severity: str,
    subject: tuple[str, str, str],
    actor: tuple[str, str, str],
    values: dict[str, str],
) -> int:
    """Append a hash-chained security event as ``sw_owner`` using ``audit.payload_v2``."""
    at = _utc_now()
    # stored no earlier than the event before it (api.event_append's rule): ids and partitions advance together
    cur.execute(
        "SELECT last_id, chain_hash, greatest(clock_timestamp(), last_stored_at) "
        "FROM audit.chain_head WHERE singleton FOR UPDATE"
    )
    row = cur.fetchone()
    if row is None:
        cur.execute(
            "INSERT INTO audit.chain_head (singleton, last_id, chain_id, chain_hash) "
            "VALUES (true, 0, 0, decode(repeat('00', 32), 'hex'))"
        )
        prev_last, prev_hash, stored_at = 0, bytes(32), at
    else:
        prev_last = int(row[0])
        prev_hash = _to_bytes(row[1]) or bytes(32)
        stored_at = row[2] or at

    nid = prev_last + 1
    names = sorted(values.keys())
    vals = [str(values[k])[:4000] for k in names]
    subj_arr = [subject[0], subject[1][:1000], subject[2][:1000]]
    act_arr = [actor[0], actor[1][:1000], actor[2][:1000]]

    cur.execute(
        "SELECT sha256(%s || audit.payload_v2(%s, %s, %s, %s, %s, %s, NULL::text[], NULL::bigint, %s, %s))",
        (prev_hash, nid, at, kind, severity, subj_arr, act_arr, names, vals),
    )
    ev_hash = _to_bytes(cur.fetchone()[0]) or bytes(32)

    cur.execute(
        "UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s, last_stored_at = %s "
        "WHERE singleton",
        (nid, nid, ev_hash, stored_at),
    )
    cur.execute(
        "INSERT INTO audit.event ("
        "id, stored_at, at, kind, severity, "
        "subject_type, subject_id, subject_name, "
        "actor_type, actor_id, actor_name, actor_user_id, "
        "condition_key, condition_state, undo_of, security, "
        "value_names, value_values, chain_version, prev_hash, hash"
        ") VALUES ("
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, NULL, NULL, true, %s, %s, 2, %s, %s"
        ")",
        (
            nid,
            stored_at,
            at,
            kind,
            severity,
            subj_arr[0],
            subj_arr[1],
            subj_arr[2],
            act_arr[0],
            act_arr[1],
            act_arr[2],
            names,
            vals,
            prev_hash,
            ev_hash,
        ),
    )
    return nid


def _prune_old_work_dirs(parent: Path, *, keep: Path) -> None:
    cutoff = _utc_now() - timedelta(days=WORK_KEEP_DAYS)
    use_safe = safe_fs.supported()
    try:
        names = safe_fs.listdir(parent) if use_safe else os.listdir(parent)
    except OSError:
        return
    for name in names:
        if not name.startswith("restore-"):
            continue
        entry = parent / name
        if entry == keep:
            continue
        try:
            st = safe_fs.lstat(entry) if use_safe else os.lstat(entry)
            if st is None or not stat.S_ISDIR(st.st_mode):
                continue
            mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            if mtime < cutoff:
                if use_safe:
                    safe_fs.rmtree(entry)
                else:
                    shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _remove_work_dir(work_dir: Path) -> None:
    """Remove a finished restore's work folder: its dumps and live.xml hold hashes and secrets in the clear."""
    try:
        if safe_fs.supported():
            safe_fs.rmtree(work_dir)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
    except OSError:
        log.warning("restore: could not remove the work folder %s", work_dir, exc_info=True)


def _restored_chain_values(
    dump_last_id: int,
    dump_chain_id: int,
    dump_chain_hash: bytes,
    live_ch: dict[str, Any] | None,
) -> dict[str, str]:
    """``audit.restored`` values tying the restored chain to the one it replaced: the dump's head, the live head and
    the event ids the restore erased (the live ids above the dump's head; empty when nothing was erased or, in
    disaster mode, the live head is unknown)."""
    vals = {
        "dump_last_id": str(dump_last_id),
        "dump_chain_id": str(dump_chain_id),
        "dump_chain_hash": dump_chain_hash.hex(),
        "live_last_id": "",
        "live_chain_id": "",
        "live_chain_hash": "",
        "erased_from_id": "",
        "erased_to_id": "",
    }
    if live_ch:
        live_last = int(live_ch.get("last_id") or 0)
        vals["live_last_id"] = str(live_last)
        vals["live_chain_id"] = str(int(live_ch.get("chain_id") or 0))
        vals["live_chain_hash"] = (_to_bytes(live_ch.get("chain_hash")) or bytes(32)).hex()
        if live_last > dump_last_id:
            vals["erased_from_id"] = str(dump_last_id + 1)
            vals["erased_to_id"] = str(live_last)
    return vals


def _restore_pending_row_state(conninfo_str: str) -> bool | None:
    """True when ``restore_state.restore_pending`` holds a row, False when it does not, None when unreadable."""
    try:
        conn = _connect(conninfo_str, autocommit=True)
    except StoreUnavailable:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('restore_state.restore_pending')")
            if cur.fetchone()[0] is None:
                return False
            cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
            return bool(cur.fetchone()[0])
    except Exception:  # noqa: BLE001
        return None
    finally:
        conn.close()


def restore_pending_row(conninfo_str: str | None = None) -> bool | None:
    """Whether the Enterprise database marks an unfinished restore (owner connection from database.xml by default);
    None when it cannot be read."""
    if conninfo_str is None:
        try:
            conninfo_str, _params, _role = _build_conninfo_for_role("owner")
        except StoreError:
            return None
    return _restore_pending_row_state(conninfo_str)


def _has_restore_pending_row(conninfo_str: str) -> bool:
    try:
        conn = _connect(conninfo_str, autocommit=True)
    except StoreUnavailable:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('restore_state.restore_pending')")
            if cur.fetchone()[0] is None:
                return False
            cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
            return bool(cur.fetchone()[0])
    except Exception:  # noqa: BLE001
        return False
    finally:
        conn.close()


# ---------------------------------------------------------------- the last-administrator rule (same-host restore)

_NO_ADMIN_LEFT = (
    "the restore would leave no active built-in administrator who can sign in under the live policy; nothing was "
    "changed (restore with --disaster to keep the dump's accounts as they are)"
)
_NO_ADMIN_LEFT_RESUMED = (
    "the restore would leave no active built-in administrator who can sign in under the live policy, so this resumed "
    "restore stopped before loading the dump again: the database stays as the earlier attempt left it and the store "
    "stays closed; --abandon puts the pre-restore state back"
)
_NO_ADMIN_LEFT_STEP_4 = (
    "the restore would leave no active built-in administrator who can sign in under the live policy; step 4 was "
    "rolled back and the store stays closed, with the restore left at its loaded step: --abandon puts the "
    "pre-restore database back, or restore with --disaster to keep the dump's accounts as they are"
)
_NO_ADMIN_LEFT_ZIP = (
    "this backup's Enterprise database would leave no active built-in administrator who can sign in under this "
    "Hub's policy (root can restore that database alone on the Hub itself: "
    "sudo spoolwarden enterprise db restore FILE --disaster)"
)
_COPY_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def _live_toggles(live: dict[str, Any]) -> dict[str, bool]:
    """The live policy's toggles (the policy a same-host restore carries), as `policy.admin_login_path_exists`
    reads them."""
    doc = (live.get("policy") or {}).get("document") or {}
    toggles = {str(name): True for name in (doc.get("toggles_on") or [])}
    toggles["admins_local_only"] = bool(doc.get("admins_local_only"))
    return toggles


def _takes_admin_sign_in_to_zero(live: dict[str, Any], accounts: list[dict[str, Any]]) -> bool:
    """The last-administrator rule (`policy.takes_admin_sign_in_to_zero`, the one predicate): the live accounts had
    an active built-in administrator who can sign in under the live policy, and `accounts` (`id`, `source`,
    `active`, `role`), what the restore leaves, have none. A live database with none is not blocked."""
    from .. import policy

    toggles = _live_toggles(live)
    before = [{"id": str(u.get("id") or ""), "source": str(u.get("source") or ""), "active": bool(u.get("active")),
               "role": str(u.get("role_id") or "")} for u in (live.get("users") or [])]
    return policy.takes_admin_sign_in_to_zero(toggles, before, toggles, accounts)


def _copy_text_field(raw: bytes) -> str | None:
    """One field of a COPY text row: NULL is a backslash and N; other backslash escapes as COPY writes them."""
    if raw == b"\\N":
        return None
    text = raw.decode("utf-8")
    if "\\" not in text:
        return text
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            out.append(_COPY_ESCAPES.get(text[i + 1], text[i + 1]))
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _dump_accounts(
    pg_restore_bin: Path, dump_path: Path, list_path: Path, tables: set[tuple[str, str]]
) -> list[dict[str, Any]]:
    """The dump's accounts (`id`, `source`, `active`, `role_id`), read from the text pg_restore makes of the load
    (``_restore_script_events``; nothing reaches a server)."""
    accounts: list[dict[str, Any]] = []
    cols: list[str] | None = None
    for kind, a, b in _restore_script_events(pg_restore_bin, dump_path, list_path, tables):
        if kind == "copy":
            cols = list(b) if a == ("identity", "app_user") else None
        elif kind == "row" and cols is not None:
            row = dict(zip(cols, (_copy_text_field(f) for f in a[:-1].split(b"\t"))))
            accounts.append({
                "id": str(row.get("id") or ""),
                "source": str(row.get("source") or ""),
                "active": row.get("active") == "t",
                "role_id": str(row.get("role_id") or ""),
            })
        elif kind == "end":
            cols = None
    return accounts


def _accounts_after_never_wider(
    dump_accounts: list[dict[str, Any]], live: dict[str, Any], *, allow_wider: bool
) -> list[dict[str, Any]]:
    """The accounts `_apply_never_wider`'s account rules leave of `dump_accounts` (`id`, `source`, `active`,
    `role`), worked out before step 2 changes anything; step 4 works it out again on the same inputs (the dump's
    accounts and the live state saved before step 2, which the closed store cannot change in between)."""
    live_roles = {str(r["id"]): r for r in (live.get("roles") or [])}
    live_admin_role_ids = {rid for rid, r in live_roles.items() if bool(r.get("admin_class"))}
    live_users = {str(u["id"]): u for u in (live.get("users") or [])}
    live_doc = (live.get("policy") or {}).get("document")
    live_admins_local_only = bool(live_doc["admins_local_only"]) if live_doc is not None else False
    out: list[dict[str, Any]] = []
    for d in dump_accounts:
        lu = live_users.get(d["id"])
        non_local = d["source"] != "local"
        if not allow_wider:
            if (lu is None or str(lu["role_id"]) not in live_roles
                    or (live_admins_local_only and non_local and str(lu["role_id"]) in live_admin_role_ids)):
                continue
            out.append({"id": d["id"], "source": str(lu.get("source") or d["source"]),
                        "active": bool(d["active"]) and bool(lu["active"]), "role": str(lu["role_id"])})
            continue
        role = d["role_id"]
        if role not in live_roles:
            continue
        if live_admins_local_only and non_local and role in live_admin_role_ids:
            if lu is None or str(lu["role_id"]) not in live_roles or str(lu["role_id"]) in live_admin_role_ids:
                continue
            role = str(lu["role_id"])
        out.append({"id": d["id"], "source": d["source"], "active": bool(d["active"]), "role": role})
    return out


def _refuse_no_admin_left(marker_path: Path, work_dir: Path, dump_sha256: str, *, resumed: bool) -> None:
    """Before step 2: the restore is refused. A fresh one changed nothing and leaves no marker and no work files
    behind, as a refused dump does; a resumed one keeps its marker and work files, so --abandon can end it."""
    if not resumed:
        try:
            _unlink_path(marker_path)
        except OSError:
            pass
        _remove_work_dir(work_dir)
    why = _NO_ADMIN_LEFT_RESUMED if resumed else _NO_ADMIN_LEFT
    _record_refused_restore(why, dump_sha256)
    raise StoreError(why)


def last_admin_refusal(dump_path: Path, *, conninfo_str: str | None = None) -> str:
    """For a caller that must decide before it changes anything else (the zip restore swaps files first): why a
    same-host restore of `dump_path` would be refused by the last-administrator rule, "" when it would not. Reads
    the live state and the dump only (scratch beside the dump, removed again).
    A check that cannot decide raises, after recording the refusal as a security event (the caller refuses).
    """
    try:
        t_conninfo = conninfo_str if conninfo_str is not None else _build_conninfo_for_role("owner")[0]
        scratch = Path(tempfile.mkdtemp(prefix=".last-admin-", dir=str(Path(dump_path).parent)))
        try:
            live_xml = scratch / "live.xml"
            _capture_live_state(t_conninfo, live_xml)
            live = _read_live_state(live_xml)
            pg_restore_bin = find_pg_binary("pg_restore")
            list_path, tables = _prepare_restore_load(pg_restore_bin, Path(dump_path), scratch)
            left = _accounts_after_never_wider(_dump_accounts(pg_restore_bin, Path(dump_path), list_path, tables),
                                               live, allow_wider=False)
            return _NO_ADMIN_LEFT_ZIP if _takes_admin_sign_in_to_zero(live, left) else ""
        finally:
            _remove_work_dir(scratch)
    except Exception as exc:
        try:
            sha = _sha256_file(Path(dump_path))
        except OSError:
            sha = ""
        _record_refused_restore(f"the backup's database could not be checked against this Hub first "
                                f"({type(exc).__name__}); nothing was changed", sha)
        raise


def _execute_steps_2_to_5(
    *,
    restore_id: str,
    started_at: str,
    dump_file: Path,
    dump_sha256: str,
    live_xml: Path,
    marker_path: Path,
    work_dir: Path,
    pre_restore_dump: Path | None,
    allow_wider: bool,
    target_conninfo: str,
    owner_role: str,
    result_mode_override: str | None = None,
    disaster: bool = False,
    keep_admin: bool = False,
    resumed: bool = False,
) -> RestoreResult:
    """Steps 2 to 5. With `keep_admin` (a same-host restore in place, not disaster mode) the last-administrator rule
    holds: a restore after which no active built-in administrator could sign in is refused before step 2, nothing
    changed, and checked again in step 4 by the same forecast on the same inputs; a refusal there rolls step 4 back
    and leaves the restore at its loaded step, for --abandon or a restore with --disaster."""
    _psycopg_mod, sql, _ts = _psycopg()
    pg_restore_bin = find_pg_binary("pg_restore")
    # Only the manifest's data tables are loaded, and nothing else the dump may hold runs (checked before step 2).
    list_path, toc_tables = _prepare_restore_load(pg_restore_bin, dump_file, work_dir)
    dump_ver, dump_manifest = _infer_dump_version(dump_file, pg_restore_bin)
    keep_admin = keep_admin and not disaster and result_mode_override is None
    dump_accounts: list[dict[str, Any]] = []
    if keep_admin:
        live_before = _read_live_state(live_xml)
        if live_before["mode"] == "same_host":
            dump_accounts = _dump_accounts(pg_restore_bin, dump_file, list_path, toc_tables)
        left = _accounts_after_never_wider(
            dump_accounts, live_before, allow_wider=allow_wider
        ) if live_before["mode"] == "same_host" else []
        if live_before["mode"] == "same_host" and _takes_admin_sign_in_to_zero(live_before, left):
            _refuse_no_admin_left(marker_path, work_dir, dump_sha256, resumed=resumed)

    # The file says `schema` before step 2 commits: a crash after the commit never sends --resume back to step 1
    # (which would read the emptied database as the live state).
    _write_marker(
        marker_path,
        restore_id=restore_id,
        step="schema",
        dump_sha256=dump_sha256,
        dump_path=dump_file,
        work_dir=work_dir,
        pre_restore_dump=pre_restore_dump,
        allow_wider=allow_wider,
        started_at=started_at,
        disaster=disaster,
    )

    # ---------------- Steps 2 and 3, one transaction: drop ops + data/ctx/api/v_* schemas, rebuild from 0001 (RLS not
    # forced), load the data rows under COPY statements written here (no statement from the archive is sent) and set
    # the row's step. A dump the server refuses (columns, rows) rolls all of it back: the database is not changed.
    builtin_seed: tuple[list[str], list[tuple[Any, ...]], list[str], list[tuple[Any, ...]]] | None = None
    row_before: bool | None = None
    committing = False
    conn = _connect(target_conninfo, autocommit=False)
    try:
        with conn.cursor() as cur:
            _ensure_restore_state_table(cur)
            cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
            row_before = bool(cur.fetchone()[0])
            cur.execute(
                "INSERT INTO restore_state.restore_pending (singleton, restore_id, step, dump_sha256, started_at) "
                "VALUES (true, %s, 'schema', %s, now()) "
                "ON CONFLICT (singleton) DO UPDATE "
                "SET restore_id = EXCLUDED.restore_id, step = EXCLUDED.step, "
                "    dump_sha256 = EXCLUDED.dump_sha256, started_at = EXCLUDED.started_at",
                (restore_id, bytes.fromhex(dump_sha256)),
            )

            spec = render.backup_spec()
            known_drop = list(
                set(spec.schemas)
                | {"identity", "auth", "federation", "policy", "audit", "ops", "ctx", "api",
                   "v_self", "v_manager", "v_auditor", "v_admin"}
            )
            cur.execute(
                "SELECT n.nspname "
                "FROM pg_catalog.pg_namespace n "
                "JOIN pg_catalog.pg_roles r ON r.oid = n.nspowner "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast', 'restore_state') "
                "  AND n.nspname NOT LIKE 'pg_temp%%' "
                "  AND n.nspname NOT LIKE 'pg_toast_temp%%' "
                "  AND (r.rolname = current_user OR n.nspname = ANY (%s)) "
                "ORDER BY n.nspname",
                (known_drop,),
            )
            for (nsp,) in cur.fetchall():
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(str(nsp))))

            # Rebuild from 0001 up to the dump's schema version without rendering (RLS stays unforced).
            migrate.run_migrations(conn, to_version=dump_ver, render=False, pre_dump=False)

            # Create all partitions required by the dump's data and ranges.
            _ensure_restore_partitions(cur, toc_tables, dump_manifest)

            # The built-in roles and their grants as the migrations ship them at the dump's version: step 4 puts them
            # back over whatever the dump holds (their triggers are off until then).
            builtin_seed = _read_builtin_roles(cur)

            # Delete migration-seeded rows so the data load never hits duplicate keys.
            _delete_migration_seeded_rows(cur, toc_tables)

        _load_restore_data(conn, pg_restore_bin, dump_file, list_path, toc_tables)
        with conn.cursor() as cur:
            cur.execute("UPDATE restore_state.restore_pending SET step = 'loaded' WHERE singleton")
        committing = True
        conn.commit()
    except BaseException as exc:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001 - a connection a failed commit left broken: the outcome is decided below
            pass
        refused = isinstance(exc, (StoreError, _psycopg_mod.Error))
        # Only a server's refusal of the commit itself shows it did not land; an interrupt or a lost connection
        # inside the COMMIT leaves it unknown, so the marker and the pre-restore dump stay for --resume or --abandon.
        commit_unknown = committing and not (
            isinstance(exc, _psycopg_mod.Error) and not isinstance(exc, _psycopg_mod.OperationalError))
        if row_before is False and not isinstance(exc, _psycopg_mod.OperationalError) and not commit_unknown:
            # nothing in the database changed: this restore ends here, leaving no marker and no work files
            try:
                _unlink_path(marker_path)
            except OSError:
                pass
            _remove_work_dir(work_dir)
        if refused and not isinstance(exc, _psycopg_mod.OperationalError):
            reason = f"the database refused the dump's data; nothing was changed: {exc}" if row_before is False \
                else f"the database refused the dump's data: {exc}"
            _record_refused_restore(reason, dump_sha256)
            if isinstance(exc, _psycopg_mod.Error):
                raise StoreError(reason) from exc
        raise
    finally:
        conn.close()

    if _after_step_hook is not None:
        _after_step_hook(2, restore_id)

    _write_marker(
        marker_path,
        restore_id=restore_id,
        step="loaded",
        dump_sha256=dump_sha256,
        dump_path=dump_file,
        work_dir=work_dir,
        pre_restore_dump=pre_restore_dump,
        allow_wider=allow_wider,
        started_at=started_at,
        disaster=disaster,
    )
    if _after_step_hook is not None:
        _after_step_hook(3, restore_id)

    # ---------------- Step 4: migrate to current, never-wider, chain_head, ctx.key, render, RLS gate, audit, clear row
    live = _read_live_state(live_xml)
    live_mode = "disaster" if live["mode"] != "same_host" else "same_host"
    removed_accounts: list[str] = []
    role_changes: list[str] = []
    kept_live_keys: list[str] = []
    policy_carried = False

    conn = _connect(target_conninfo, autocommit=False)
    try:
        with conn.cursor() as cur:
            # Built-in roles and grants are the shipped ones, never the dump's (their triggers are still off here).
            role_changes.extend(_reset_builtin_roles(cur, builtin_seed))

            # Re-enable user triggers disabled during step 2 seed deletion before step 4 runs.
            cur.execute("ALTER TABLE policy.role ENABLE TRIGGER USER")
            cur.execute("ALTER TABLE policy.role_grant ENABLE TRIGGER USER")
            # admin_class is derived from the grants, never taken from the dump: an empty statement on role_grant runs
            # the statement-level derivation over every role
            cur.execute("DELETE FROM policy.role_grant WHERE false")

            # Nothing the dump never carries may have been loaded (sessions, seals, codes, attempts...).
            _refuse_schema_only_rows(cur)

            # Migrate forward to current release version if the dump was older (render still deferred).
            migrate.run_migrations(conn, to_version=None, render=False, pre_dump=False)

            _sync_identity_sequences(cur)

            if live_mode == "same_host":
                removed_accounts, nw_role_changes, kept_live_keys, policy_carried = _apply_never_wider(
                    cur, live, allow_wider=allow_wider
                )
                role_changes.extend(nw_role_changes)
                kept_live_keys = kept_live_keys + _carry_live_sets(cur, live)
                # the forecast made before step 2, again on the same inputs: a refusal rolls this transaction back
                if keep_admin and _takes_admin_sign_in_to_zero(
                        live, _accounts_after_never_wider(dump_accounts, live, allow_wider=allow_wider)):
                    raise StoreError(_NO_ADMIN_LEFT_STEP_4)
            else:
                kept_live_keys = _apply_disaster_invalidation(cur)
            _revoke_all_restored_sessions(cur)

            # Raise chain_head.last_id above dump head, live head, and file store's last_id (§3.4, §11.5).
            cur.execute("SELECT last_id, chain_id, chain_hash FROM audit.chain_head WHERE singleton FOR UPDATE")
            row = cur.fetchone()
            dump_last_id = int(row[0]) if row is not None else 0
            dump_chain_id = int(row[1]) if row is not None else 0
            dump_chain_hash = (_to_bytes(row[2]) or bytes(32)) if row is not None else bytes(32)
            live_ch = live.get("chain_head") or {}
            live_last_id = int(live_ch.get("last_id") or 0)
            file_last_id = max(int(live.get("file_last_id") or 0), _file_store_last_id())
            high_id = max(dump_last_id, live_last_id, file_last_id)
            if row is None:
                cur.execute(
                    "INSERT INTO audit.chain_head (singleton, last_id, chain_id, chain_hash) "
                    "VALUES (true, %s, 0, decode(repeat('00', 32), 'hex'))",
                    (high_id,),
                )
            elif high_id > dump_last_id:
                cur.execute("UPDATE audit.chain_head SET last_id = %s WHERE singleton", (high_id,))

            # Write a fresh context HMAC key.
            _write_fresh_ctx_key(cur)

            # Final manifest render (grants, forced RLS, policies, views, partitions) + RLS gate (§3.5).
            render.apply_manifest(conn, additive=False)
            render.check_rls_gate(conn)

            # Ensure current partition exists for audit.restored event.
            render.ensure_partitions(conn)

            # Query active policy version for audit record.
            cur.execute("SELECT coalesce(max(version), 0) FROM policy.document")
            active_policy_ver = int(cur.fetchone()[0])

            _append_owner_security_event(
                cur,
                kind="audit.restored",
                severity="high",
                subject=("database", restore_id, "enterprise"),
                actor=("cli", "restore", "restore"),
                values={
                    "mode": result_mode_override or live_mode,
                    "restore_id": restore_id,
                    "dump_sha256": dump_sha256,
                    "allow_wider": "true" if allow_wider else "false",
                    "policy_carried": "true" if policy_carried else "false",
                    "policy_version": str(active_policy_ver),
                    "removed_accounts": ",".join(removed_accounts),
                    "role_changes": ",".join(role_changes),
                    "kept_live_keys": ",".join(kept_live_keys),
                    **_restored_chain_values(dump_last_id, dump_chain_id, dump_chain_hash, live.get("chain_head")),
                },
            )

            # Delete restore_state.restore_pending in the same committing transaction.
            cur.execute("DELETE FROM restore_state.restore_pending WHERE singleton")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()

    if _after_step_hook is not None:
        _after_step_hook(4, restore_id)

    # ---------------- Step 5: delete marker file, this restore's work files and old restore-* work dirs (> 7 days)
    try:
        _unlink_path(marker_path)
    except OSError as exc:
        raise StoreError(f"restore succeeded in database but marker could not be removed: {exc}") from exc
    _remove_work_dir(work_dir)
    _prune_old_work_dirs(work_dir.parent, keep=work_dir)

    if _after_step_hook is not None:
        _after_step_hook(5, restore_id)

    final_mode: Any = result_mode_override if result_mode_override in ("same_host", "disaster", "abandoned") else live_mode
    return RestoreResult(
        ok=True,
        mode=final_mode,
        restore_id=restore_id,
        removed_accounts=tuple(removed_accounts),
        role_changes=tuple(role_changes),
        kept_live_keys=tuple(kept_live_keys),
        policy_carried=policy_carried,
        details=f"restored ({final_mode})",
    )


def _marker_present(marker: Path) -> bool:
    """The marker counts as present unless it is shown absent: an unreadable path keeps the store closed."""
    try:
        os.lstat(marker)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def _record_refused_restore(reason: str, dump_sha256: str) -> None:
    """A refused dump is a security event: to the root audit spool (the database was not changed)."""
    try:
        from . import audit_spool

        audit_spool.spool_event(
            kind="audit.restored",
            severity="high",
            subject={"type": "database", "id": "restore", "name": "enterprise"},
            actor={"type": "cli", "id": "restore", "name": "restore"},
            data={"outcome": "refused", "dump_sha256": dump_sha256, "reason": reason[:4000]},
            source="root",
        )
    except Exception:  # noqa: BLE001
        log.warning("could not record the refused restore", exc_info=True)


def _copy_dump_in(src_dump: Path, saved_dump: Path) -> Path:
    """Copy the dump into the root-only work folder (decrypting a dump sealed with this Hub's backup password) and
    return the sidecar manifest beside the source, which may not exist."""
    from ... import backup_crypt

    if backup_crypt.is_encrypted(src_dump):
        from ... import backup

        password = backup.read_password()
        if password is None:
            raise StoreError(f"{src_dump} is encrypted and this Hub has no backup password to open it")
        try:
            backup_crypt.decrypt_file(src_dump, saved_dump, password)
        except Exception as exc:  # noqa: BLE001
            raise StoreError(f"{src_dump} could not be decrypted with this Hub's backup password: {exc}") from exc
        return manifest_sidecar_path(src_dump)
    shutil.copyfile(src_dump, saved_dump)
    if os.name != "nt":
        os.chmod(saved_dump, 0o600)
    return manifest_sidecar_path(src_dump)


def dump_sha256(dump_path: Path) -> str:
    """The sha256 of the dump a restore of `dump_path` loads (a dump sealed with this Hub's backup password is opened
    first, in a private scratch folder removed again): what a preview shows is pinned by it (`run(expect_sha256=)`)."""
    from ... import backup_crypt

    src = Path(dump_path)
    if not backup_crypt.is_encrypted(src):
        return _sha256_file(src)
    base = config.paths().backups
    scratch = Path(tempfile.mkdtemp(prefix=".dump-sha-", dir=str(base) if base.is_dir() else None))
    try:
        _copy_dump_in(src, scratch / "dump")
        return _sha256_file(scratch / "dump")
    finally:
        _remove_work_dir(scratch)


def _refuse_unpinned(expect_sha256: str | None, dump_sha256: str) -> None:
    """A dump that is not the one the --allow-wider preview listed is refused: the consent was for that one."""
    if expect_sha256 is not None and not hmac.compare_digest(str(expect_sha256), dump_sha256):
        raise StoreError("the dump is not the one the --allow-wider preview listed (its sha256 changed since); "
                         "nothing was changed")


def seal_dump_at_rest(dump_path: Path) -> Path:
    """Encrypt a dump kept in the backups folder (pre-migrate, pre-upgrade) with this Hub's backup password, as the
    nightly backups are (revision 5 §11.3), and remove the plain file. Returns the file now holding the dump: the
    plain one, with a warning, when no backup password is set. ``run`` opens either."""
    from ... import backup, backup_crypt

    try:
        password = backup.read_password()
    except Exception:  # noqa: BLE001 - an unreadable password file leaves the dump as it was, owner only
        log.warning("the backup password could not be read", exc_info=True)
        password = None
    if password is None:
        log.warning("no backup password is set: %s stays unencrypted (owner only)", dump_path)
        return dump_path
    sealed = dump_path.with_name(dump_path.name + ".enc")
    # the manifest goes beside the sealed file under its name (`<name>.enc.manifest.xml`), where the drill and run
    # look, before anything is removed: written (and synced) first, the old name removed last, so a crash at any
    # point leaves a manifest by each dump file that exists
    plain_sidecar = manifest_sidecar_path(dump_path)
    sidecar_bytes = (safe_fs.read_bytes(plain_sidecar) if safe_fs.supported() else plain_sidecar.read_bytes()) \
        if plain_sidecar.is_file() else None
    if sidecar_bytes is not None:
        _atomic_write_bytes(manifest_sidecar_path(sealed), sidecar_bytes, 0o600)
    backup_crypt.encrypt_file(dump_path, sealed, password)
    _unlink_path(dump_path)
    if sidecar_bytes is not None:
        _unlink_path(plain_sidecar)
    return sealed


def resume_live_state(state: dict[str, Any], target_conninfo: str | None = None) -> Path | None:
    """The live state a ``--resume`` of the restore in ``state`` (``pending_marker``) applies: its saved ``live.xml``
    once the database has been changed, None while the database is untouched (resume reads it again then)."""
    if target_conninfo is None:
        target_conninfo, _params, _role = _build_conninfo_for_role("owner")
    row = _restore_pending_row_state(target_conninfo)
    if row is None:
        raise StoreUnavailable("the Enterprise database cannot be read, so the restore state is unknown")
    live_xml = Path(state["work_dir"]) / "live.xml"
    if row or state["step"] == "loaded":
        if not live_xml.is_file():
            raise StoreError(f"the unfinished restore's live state ({live_xml}) is missing")
        return live_xml
    return None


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


def run(
    dump_path: Path | None,
    *,
    allow_wider: bool = False,
    resume: bool = False,
    abandon: bool = False,
    disaster: bool = False,
    target_conninfo: str | None = None,
    live_conninfo: str | None = None,
    marker_path: Path | None = None,
    work_dir: Path | None = None,
    live_state_xml: Path | None = None,
    expect_sha256: str | None = None,
) -> RestoreResult:
    """Execute the 6-step crash-safe in-place Enterprise PostgreSQL restore (§11.5).

    ``disaster`` (fresh restore only) is the one way into disaster mode: the live state is not read, the dump's
    state stands, every service-account key and the SCIM token are invalidated and no pre-restore dump is taken.
    Without it a live state that cannot be read stops the restore before step 2, with nothing changed.
    ``resume`` takes ``allow_wider`` from the caller only: a restore started with it does not resume without it,
    so the caller shows what would widen again first. ``live_state_xml`` (a drill onto another target only) takes
    the live state from an unfinished restore's saved ``live.xml`` instead of reading the live database.
    ``expect_sha256`` (``dump_sha256`` of the dump a preview showed): a dump with any other content is refused before
    anything changes, fresh or resumed, so what was consented to is what is restored.
    """
    if resume and abandon:
        raise StoreError("cannot combine --resume and --abandon")
    if disaster and (resume or abandon):
        raise StoreError("--disaster applies to a fresh restore only (an unfinished one keeps its own mode)")
    if disaster and allow_wider:
        raise StoreError("--disaster cannot be combined with --allow-wider: disaster mode applies no never-wider rule")

    marker = Path(marker_path) if marker_path is not None else default_marker_path()

    if target_conninfo is None:
        t_conninfo, _t_params, owner_role = _build_conninfo_for_role("owner")
    else:
        t_conninfo = target_conninfo
        owner_role = _params_from_conninfo(t_conninfo).get("user") or _default_role_name("owner")

    l_conninfo = live_conninfo if live_conninfo is not None else t_conninfo
    from_config = target_conninfo is None and live_conninfo is None

    # ---------------- --abandon
    if abandon:
        if not _marker_present(marker):
            raise StoreError("no restore-pending marker file found to abandon")
        state = _read_marker(marker)
        restore_id = state["restore_id"]
        step = state["step"]
        wdir = state["work_dir"]
        pre_dump = state["pre_restore_dump"]
        live_xml = wdir / "live.xml"

        row = _restore_pending_row_state(t_conninfo)
        if row is None:
            raise StoreUnavailable("the Enterprise database cannot be read, so the restore cannot be abandoned yet")
        if step in ("started", "schema") and not row:
            # Database was untouched during steps 0-1 (or step 2 rolled back).
            _unlink_path(marker)
            _remove_work_dir(wdir)
            return RestoreResult(
                ok=True,
                mode="abandoned",
                restore_id=restore_id,
                details="abandoned before schema change; database untouched",
            )

        if pre_dump is not None and pre_dump.is_file() and live_xml.is_file():
            # Restore pre-restore dump using the same live.xml.
            pre_sha = _sha256_file(pre_dump)
            return _execute_steps_2_to_5(
                restore_id=restore_id,
                started_at=state["started_at"],
                dump_file=pre_dump,
                dump_sha256=pre_sha,
                live_xml=live_xml,
                marker_path=marker,
                work_dir=wdir,
                pre_restore_dump=pre_dump,
                allow_wider=False,
                target_conninfo=t_conninfo,
                owner_role=owner_role,
                result_mode_override="abandoned",
                disaster=state["disaster"],
            )

        # --abandon in disaster mode (no pre-restore dump exists):
        # Remove ONLY restore-pending.xml, leaving restore_state.restore_pending
        # intact so the start-up self-check keeps the store closed.
        _unlink_path(marker)
        _remove_work_dir(wdir)
        return RestoreResult(
            ok=True,
            mode="abandoned",
            restore_id=restore_id,
            details="abandoned in disaster mode: marker removed; restore_state.restore_pending kept closed",
        )

    # ---------------- --resume
    if resume:
        if not _marker_present(marker):
            row = _restore_pending_row_state(t_conninfo)
            if row is None:
                raise StoreUnavailable("the Enterprise database cannot be read, so the restore state is unknown")
            if row:
                raise RestorePendingError(
                    "restore marker file is missing while restore_state.restore_pending is present; "
                    "run a fresh restore with a dump file and --disaster"
                )
            return RestoreResult(ok=True, mode="same_host", restore_id="", details="no restore pending")

        state = _read_marker(marker)
        restore_id = state["restore_id"]
        step = state["step"]
        wdir = state["work_dir"]
        dump_file = state["dump_path"]
        dump_sha256 = state["dump_sha256"]
        pre_dump = state["pre_restore_dump"]
        started_at = state["started_at"]
        was_disaster = state["disaster"]
        live_xml = wdir / "live.xml"
        if state["allow_wider"] and not allow_wider:
            raise StoreError(
                f"restore {restore_id} was started with --allow-wider: resume it with --allow-wider, "
                "which lists again what would come back before asking"
            )

        row = _restore_pending_row_state(t_conninfo)
        if row is None:
            raise StoreUnavailable("the Enterprise database cannot be read, so the restore cannot resume yet")

        # Crash after step 4, before step 5: row is already gone and RLS gate passes.
        if step == "loaded" and not row:
            conn = _connect(t_conninfo, autocommit=True)
            try:
                render.check_rls_gate(conn)
            except Exception:  # noqa: BLE001
                pass
            else:
                _unlink_path(marker)
                mode_val = "same_host"
                if live_xml.is_file():
                    mode_val = "disaster" if _read_live_state(live_xml)["mode"] != "same_host" else "same_host"
                _remove_work_dir(wdir)
                _prune_old_work_dirs(wdir.parent, keep=wdir)
                return RestoreResult(
                    ok=True,
                    mode=mode_val,  # type: ignore[arg-type]
                    restore_id=restore_id,
                    details="resumed after step 4: verified RLS gate and removed marker",
                )
            finally:
                conn.close()

        if not dump_file.is_file():
            raise StoreError(f"cannot resume restore {restore_id}: saved dump {dump_file} is missing")
        if _sha256_file(dump_file) != dump_sha256:
            raise StoreError(f"cannot resume restore {restore_id}: saved dump sha256 mismatch")
        _refuse_unpinned(expect_sha256, dump_sha256)

        if step in ("started", "schema") and not row:
            # The database was never changed (step 2 did not commit): redo step 1 against it.
            if was_disaster:
                _write_disaster_live_state(live_xml)
            else:
                _capture_live_state(l_conninfo, live_xml)
                if l_conninfo == t_conninfo and (pre_dump is None or not pre_dump.is_file()):
                    pre_dump = wdir / "pre-restore.dump"
                    _take_pre_restore_dump(l_conninfo, pre_dump, from_config=from_config)
                    _write_marker(
                        marker,
                        restore_id=restore_id,
                        step="started",
                        dump_sha256=dump_sha256,
                        dump_path=dump_file,
                        work_dir=wdir,
                        pre_restore_dump=pre_dump,
                        allow_wider=allow_wider,
                        started_at=started_at,
                        disaster=was_disaster,
                    )
            if _after_step_hook is not None:
                _after_step_hook(1, restore_id)
        elif not live_xml.is_file():
            # The database has been changed: the live state read before step 2 is the only one there is.
            raise StoreError(
                f"cannot resume restore {restore_id}: its live state ({live_xml}) is missing and the database has "
                "already been changed; abandon it with --abandon"
            )

        return _execute_steps_2_to_5(
            restore_id=restore_id,
            started_at=started_at,
            dump_file=dump_file,
            dump_sha256=dump_sha256,
            live_xml=live_xml,
            marker_path=marker,
            work_dir=wdir,
            pre_restore_dump=pre_dump,
            allow_wider=allow_wider,
            target_conninfo=t_conninfo,
            owner_role=owner_role,
            disaster=was_disaster,
            keep_admin=l_conninfo == t_conninfo,
            resumed=True,
        )

    # ---------------- Fresh restore (steps 0 -> 5)
    if _marker_present(marker):
        raise RestorePendingError(
            "a restore has not finished: run with --resume or --abandon"
        )
    if dump_path is None:
        raise StoreError("dump_path is required")
    src_dump = Path(dump_path)
    if not src_dump.is_file():
        raise StoreError(f"dump file not found: {src_dump}")
    row = _restore_pending_row_state(t_conninfo)
    if row is None:
        raise StoreUnavailable("the Enterprise database cannot be read; nothing was changed")
    if row and not disaster:
        # never-wider would read a half-restored database as the live state: only disaster mode, which reads none
        raise RestorePendingError(
            "a restore has not finished (restore_state.restore_pending is present): run with --resume or --abandon; "
            "without its marker file only a restore with --disaster can follow"
        )

    restore_id = secrets.token_hex(8)
    started_at = _utc_iso()
    wdir = Path(work_dir) if work_dir is not None else (config.paths().backups / f"restore-{restore_id}")
    if safe_fs.supported():
        safe_fs.makedirs(wdir)
        safe_fs.chmod(wdir, 0o700)
    else:
        wdir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(wdir, 0o700)

    # Copy dump (and sidecar manifest if present) into root-only work_dir so --resume always has it.
    saved_dump = wdir / "target.dump"
    dump_sha256 = ""
    try:
        src_sidecar = _copy_dump_in(src_dump, saved_dump)
        dump_sha256 = _sha256_file(saved_dump)
        _refuse_unpinned(expect_sha256, dump_sha256)
        if src_sidecar.is_file():
            dm = read_dump_manifest(src_sidecar)
            if dm.sha256 and dm.sha256 != dump_sha256:
                raise StoreError("dump file sha256 does not match its manifest")
            dst_sidecar = manifest_sidecar_path(saved_dump)
            shutil.copyfile(src_sidecar, dst_sidecar)
            if os.name != "nt":
                os.chmod(dst_sidecar, 0o600)
        # A dump holding anything a restore never loads is refused here, before any marker or change.
        _prepare_restore_load(find_pg_binary("pg_restore"), saved_dump, wdir)
    except BaseException as exc:
        # every way out before step 0 leaves no copy of the dump (a decrypted one included) and no marker
        _remove_work_dir(wdir)
        if isinstance(exc, StoreError):
            _record_refused_restore(str(exc), dump_sha256)
            raise
        if isinstance(exc, (OSError, ValueError, ET.ParseError)):
            refused = StoreError(f"the dump or its manifest cannot be read: {exc}")
            _record_refused_restore(str(refused), dump_sha256)
            raise refused from exc
        raise

    # Step 0: write restore-pending.xml (step = started)
    _write_marker(
        marker,
        restore_id=restore_id,
        step="started",
        dump_sha256=dump_sha256,
        dump_path=saved_dump,
        work_dir=wdir,
        pre_restore_dump=None,
        allow_wider=allow_wider,
        started_at=started_at,
        disaster=disaster,
    )
    if _after_step_hook is not None:
        _after_step_hook(0, restore_id)

    # Step 1: capture live security state + pre-restore dump (same-host in-place only)
    live_xml = wdir / "live.xml"
    pre_dump: Path | None = None
    try:
        if disaster:
            _write_disaster_live_state(live_xml)
        elif live_state_xml is not None:
            if l_conninfo == t_conninfo:
                raise StoreError("a saved live state is only for a drill onto another database")
            raw = safe_fs.read_bytes(Path(live_state_xml)) if safe_fs.supported() else Path(live_state_xml).read_bytes()
            _atomic_write_bytes(live_xml, raw, 0o600)
        else:
            _capture_live_state(l_conninfo, live_xml)
            if l_conninfo == t_conninfo:
                pre_dump = wdir / "pre-restore.dump"
                _take_pre_restore_dump(l_conninfo, pre_dump, from_config=from_config)
                _write_marker(
                    marker,
                    restore_id=restore_id,
                    step="started",
                    dump_sha256=dump_sha256,
                    dump_path=saved_dump,
                    work_dir=wdir,
                    pre_restore_dump=pre_dump,
                    allow_wider=allow_wider,
                    started_at=started_at,
                )
    except BaseException:
        # Nothing in the database has changed (step 2 has not begun): no marker and no work files stay behind
        _unlink_path(marker)
        _remove_work_dir(wdir)
        raise
    if _after_step_hook is not None:
        _after_step_hook(1, restore_id)

    return _execute_steps_2_to_5(
        restore_id=restore_id,
        started_at=started_at,
        dump_file=saved_dump,
        dump_sha256=dump_sha256,
        live_xml=live_xml,
        marker_path=marker,
        work_dir=wdir,
        pre_restore_dump=pre_dump,
        allow_wider=allow_wider,
        target_conninfo=t_conninfo,
        owner_role=owner_role,
        disaster=disaster,
        keep_admin=l_conninfo == t_conninfo,
    )


# ---------------------------------------------------------------- drill verification helpers (SQL stays in restore.py)


def verify_drill_counts(
    target_conninfo: str,
    manifest: DumpManifest,
    result: RestoreResult,
) -> dict[str, int]:
    """Compare restored table counts against ``manifest.row_counts``, allowing never-wider removals.

    Returns ``removed_by_never_wider`` mapping table name -> count removed; raises ``StoreError``
    on any unexpected row count mismatch.
    """
    _psycopg_mod, sql, _ts = _psycopg()
    spec = render.backup_spec()
    conn = _connect(target_conninfo, autocommit=True)
    try:
        with conn.cursor() as cur:
            _maj, _ver, _compat, actual_counts, _ch, _pr = _query_dump_metadata(cur, spec)
    finally:
        conn.close()

    removed: dict[str, int] = {}
    loaded = restore_data_tables()
    for tbl, expected in sorted(manifest.row_counts.items()):
        if tbl not in loaded:
            continue        # an older dump's table a restore no longer loads (the migrations seed it)
        actual = actual_counts.get(tbl)
        if actual is None:
            raise StoreError(f"drill count check: table {tbl} missing after restore")
        if actual == expected:
            continue
        if actual < expected:
            if tbl in _NEVER_WIDER_REDUCIBLE_TABLES or tbl.startswith("identity.credential_"):
                removed[tbl] = expected - actual
                continue
            raise StoreError(f"drill count check: table {tbl} lost rows ({expected} -> {actual})")
        # actual > expected
        if tbl in _STEP4_GROWABLE_TABLES or tbl.startswith("identity.credential_"):
            continue
        raise StoreError(f"drill count check: table {tbl} gained unexpected rows ({expected} -> {actual})")

    if result.mode == "same_host" and "audit.event" in manifest.row_counts:
        if actual_counts.get("audit.event", 0) < manifest.row_counts["audit.event"] + 1:
            raise StoreError("drill count check: audit.restored event not recorded")
    return removed


def verify_drill_audit_chain(target_conninfo: str) -> None:
    """Verify the security event hash chain in the restored cluster from anchor to head."""
    conn = _connect(target_conninfo, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT last_id, chain_id, chain_hash, pruned_below, pruned_anchor_hash "
                "FROM audit.chain_head WHERE singleton"
            )
            head = cur.fetchone()
            if head is None:
                raise StoreError("drill audit verify: audit.chain_head row missing")
            last_id = int(head[0])
            chain_id = int(head[1])
            chain_hash = _to_bytes(head[2]) or bytes(32)
            pruned_below = int(head[3])
            pruned_anchor = _to_bytes(head[4])

            cur.execute(
                "SELECT id, at, kind, severity, "
                "ARRAY[subject_type, subject_id, subject_name], "
                "ARRAY[actor_type, actor_id, actor_name], "
                "CASE WHEN condition_key IS NULL THEN NULL ELSE ARRAY[condition_key, condition_state] END, "
                "undo_of, value_names, value_values, chain_version, prev_hash, hash "
                "FROM audit.event "
                "WHERE security AND id > %s "
                "ORDER BY id ASC",
                (pruned_below,),
            )
            rows = cur.fetchall()
            if not rows:
                if chain_id != 0:
                    raise StoreError("drill audit verify: chain_head references events missing from audit.event")
                return

            expected_prev = pruned_anchor if pruned_anchor is not None else bytes(32)
            last_seen_id = 0
            last_seen_hash = expected_prev
            for r in rows:
                ev_id = int(r[0])
                ver = int(r[10])
                prev_h = _to_bytes(r[11]) or b""
                ev_h = _to_bytes(r[12]) or b""
                if last_seen_id > 0 and prev_h != last_seen_hash:
                    raise StoreError(f"drill audit verify: broken chain link at event {ev_id}")
                if ver == 2:
                    cur.execute(
                        "SELECT sha256(%s || audit.payload_v2(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s))",
                        (prev_h, ev_id, r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9]),
                    )
                    calc = _to_bytes(cur.fetchone()[0]) or b""
                    if calc != ev_h:
                        raise StoreError(f"drill audit verify: hash mismatch at event {ev_id}")
                last_seen_id = ev_id
                last_seen_hash = ev_h

            if last_seen_id != chain_id or last_seen_hash != chain_hash:
                raise StoreError("drill audit verify: chain_head does not match last security event")
            if last_id < chain_id:
                raise StoreError("drill audit verify: chain_head.last_id < chain_id")
    finally:
        conn.close()


def verify_drill_self_check(target_conninfo: str) -> None:
    """Run the §7.7 start-up self-check across all 7 login roles against the throwaway DB."""
    login_roles = (
        ("owner", "sw_owner"),
        ("service_r", "sw_service_r"),
        ("service_w", "sw_service_w"),
        ("web_r", "sw_web_r"),
        ("helper_r", "sw_helper_r"),
        ("helper_w", "sw_helper_w"),
        ("backup", "sw_backup"),
    )
    for proc_key, role_name in login_roles:
        conn = _connect_with_role(target_conninfo, role_name, autocommit=True)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT current_user, session_user")
                cu, su = cur.fetchone()
                if str(cu) != role_name or str(su) != role_name:
                    raise RoleCheckError(f"role identity mismatch: expected {role_name}, got {cu}/{su}")

                cur.execute(
                    "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
                    "FROM pg_catalog.pg_roles WHERE rolname = current_user"
                )
                attrs = cur.fetchone()
                if attrs is None or any(bool(a) for a in attrs):
                    raise RoleCheckError(f"role {role_name} has forbidden attributes")

                cur.execute("SHOW server_version_num")
                if int(cur.fetchone()[0]) < 160000:
                    raise RoleCheckError("server version below PostgreSQL 16")

                cur.execute("SHOW server_encoding")
                if str(cur.fetchone()[0]).upper() != "UTF8":
                    raise RoleCheckError("server encoding is not UTF8")

                if proc_key != "owner":
                    cur.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
                        "JOIN pg_catalog.pg_roles r ON r.oid = c.relowner WHERE r.rolname = current_user) "
                        "OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc p "
                        "JOIN pg_catalog.pg_roles r ON r.oid = p.proowner WHERE r.rolname = current_user)"
                    )
                    if bool(cur.fetchone()[0]):
                        raise RoleCheckError(f"runtime role {role_name} owns database objects")

                cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
                if bool(cur.fetchone()[0]):
                    raise RestorePendingError("restore_state.restore_pending row still present after restore")

                cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton")
                st_row = cur.fetchone()
                if st_row is None:
                    raise RoleCheckError("ops.schema_state missing")
                migrate.check_compatibility(int(st_row[0]), int(st_row[1]))
        finally:
            conn.close()


def verify_drill_rls_samples(target_conninfo: str) -> int:
    """Execute 5 sample RLS checks against the restored throwaway database. Returns checks passed (5)."""
    psycopg, _sql, _ts = _psycopg()
    passed = 0

    # Sample 1: sw_service_r without context sees 0 rows in v_self.app_user and v_admin.app_user.
    conn = _connect_with_role(target_conninfo, "sw_service_r", autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM v_self.app_user")
            c1 = int(cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM v_admin.app_user")
            c2 = int(cur.fetchone()[0])
            if c1 != 0 or c2 != 0:
                raise RoleCheckError(f"RLS sample 1 failed: unauthenticated service_r saw {c1}/{c2} rows")
            passed += 1

            # Sample 2: sw_service_r can call ctx.public_policy() anonymously.
            cur.execute("SELECT version, toggles_on, admins_local_only, active_admin_exists FROM ctx.public_policy()")
            cur.fetchall()
            passed += 1

            # Sample 3: sw_service_r is refused direct SELECT on identity.credential_password (42501).
            cur.execute("SAVEPOINT rls_s3")
            try:
                cur.execute("SELECT count(*) FROM identity.credential_password")
            except psycopg.errors.InsufficientPrivilege:
                cur.execute("ROLLBACK TO SAVEPOINT rls_s3")
                passed += 1
            else:
                raise RoleCheckError("RLS sample 3 failed: sw_service_r read identity.credential_password")

            # Sample 4: sw_service_r with task 'siem' reads v_auditor.event including audit.restored.
            cur.execute("SELECT ctx.begin_task('siem')")
            if not bool(cur.fetchone()[0]):
                raise RoleCheckError("RLS sample 4 failed: ctx.begin_task('siem') refused")
            cur.execute("SELECT count(*) FROM v_auditor.event WHERE kind = 'audit.restored'")
            if int(cur.fetchone()[0]) < 1:
                raise RoleCheckError("RLS sample 4 failed: v_auditor.event missing audit.restored")
            passed += 1
        conn.rollback()
    finally:
        conn.close()

    # Sample 5: sw_web_r can read ctx.public_policy() and is refused direct read of auth.session.
    conn = _connect_with_role(target_conninfo, "sw_web_r", autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version, toggles_on, admins_local_only, active_admin_exists FROM ctx.public_policy()")
            cur.fetchall()
            cur.execute("SAVEPOINT rls_s5")
            try:
                cur.execute("SELECT count(*) FROM auth.session")
            except psycopg.errors.InsufficientPrivilege:
                cur.execute("ROLLBACK TO SAVEPOINT rls_s5")
                passed += 1
            else:
                raise RoleCheckError("RLS sample 5 failed: sw_web_r read auth.session directly")
        conn.rollback()
    finally:
        conn.close()

    return passed


def record_drill_event(
    *,
    ok: bool,
    duration_s: float,
    failures_in_a_row: int,
    removed_by_never_wider: dict[str, int],
    reason: str,
    conninfo: str | None = None,
) -> None:
    """Append an ``enterprise.db_drill`` security event (or spool if DB unreachable)."""
    summary_removed = ",".join(f"{k}={v}" for k, v in sorted(removed_by_never_wider.items()))
    values = {
        "ok": "true" if ok else "false",
        "duration_s": f"{duration_s:.2f}",
        "failures_in_a_row": str(failures_in_a_row),
        "removed_by_never_wider": summary_removed,
        "reason": reason[:4000],
    }
    severity = "info" if ok else ("high" if failures_in_a_row >= 2 else "warn")
    try:
        if conninfo is None:
            cinfo, _params, _role = _build_conninfo_for_role("owner")
        else:
            cinfo = conninfo
        conn = _connect(cinfo, autocommit=False)
        try:
            render.ensure_partitions(conn)
            with conn.cursor() as cur:
                _append_owner_security_event(
                    cur,
                    kind="enterprise.db_drill",
                    severity=severity,
                    subject=("database", "drill", "enterprise"),
                    actor=("system", "db-maint", "drill"),
                    values=values,
                )
            conn.commit()
            return
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - fall back to root audit spool if DB unavailable
        try:
            from . import audit_spool

            audit_spool.spool_event(
                kind="enterprise.db_drill",
                severity=severity,
                subject={"type": "database", "id": "drill", "name": "enterprise"},
                actor={"type": "system", "id": "db-maint", "name": "drill"},
                data=values,
                source="root",
            )
        except Exception:  # noqa: BLE001
            log.warning("could not record enterprise.db_drill event", exc_info=True)


def default_live_conninfo(role_key: str = "backup") -> str:
    """Return the production database conninfo string for ``role_key``."""
    conninfo_str, _params, _role = _build_conninfo_for_role(role_key)
    return conninfo_str


def make_conninfo(**params: str | int) -> str:
    """Build a properly escaped libpq conninfo string."""
    psycopg, _sql, _ts = _psycopg()
    return psycopg.conninfo.make_conninfo(**{k: str(v) for k, v in params.items()})
