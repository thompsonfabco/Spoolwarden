"""Root administrative operations over the Enterprise PostgreSQL database.

Private to the enterprise CLI (`db_cli.py` and `cli.py`). Implements:
- `db_upgrade`: live `pg_upgradecluster` major-version upgrade (rev 5 §7.6);
- `rotate_context_key`: RFC 2104 HMAC-SHA256 pad-key rotation in `ctx.key` (§5.2);
- `audit_export`: reading `audit.event` as root via `sw_helper_r` even when Enterprise is off (§3.4);
- `claim_ldap_accounts`: re-keying LDAP account issuers in one helper transaction (§1.3);
- `open_owner_connection` & `run_db_migrate`: opening a `sw_owner` connection from `database.xml`.

All `psycopg` imports are lazy so Enterprise-OFF paths never import the driver.
Every SQL statement is a plain string literal with server-side parameter binding.
"""
from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import secrets
import subprocess
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from xml.sax.saxutils import quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from ... import config, hostlayout, perms, safe_fs
from ...envnames import env_for_old
from .errors import RestorePendingError, RoleCheckError, StoreError, StoreUnavailable

SUPPORTED_MAJORS: tuple[int, ...] = (16, 17, 18)
# the units db_upgrade stops while the cluster is moved, in this order
HUB_UNITS: tuple[str, ...] = (
    "filament-kit-web.service",
    "filament-kit.service",
    "filament-kit-db-maint.timer",
    "filament-kit-egress.timer",
    "filament-kit-ldap-sync.timer",
    "filament-kit-build.path",
    "filament-kit-library.timer",
)
_JOB_TRIGGERS = ("filament-kit-build.path", "filament-kit-library.timer")    # also started again after a failure
_DEFAULT_BACKUPS_DIR = Path("/var/backups/filament-kit")
_EXPORT_PAGE_SIZE = 500
_CSV_DANGER = ("=", "+", "-", "@", "\t", "\r", "\n")

_SQL_UPSERT_CTX_KEY = (
    "INSERT INTO ctx.key (singleton, ikey, okey, created_at) "
    "VALUES (true, %s, %s, now()) "
    "ON CONFLICT (singleton) DO UPDATE "
    "SET ikey = EXCLUDED.ikey, okey = EXCLUDED.okey, created_at = EXCLUDED.created_at "
    "RETURNING created_at"
)


class AdminOpError(RuntimeError):
    """Raised when a root Enterprise database administrative operation cannot proceed."""


@dataclass(frozen=True)
class UpgradeResult:
    ok: bool
    old_major: int
    new_major: int
    cluster_name: str
    dump_path: Path | None = None
    dropped_old: bool = False
    details: str = ""


@dataclass(frozen=True)
class AuditExportResult:
    count: int
    format: str
    events: list[dict[str, Any]]
    text: str
    out_path: Path | None = None
    chain_head: dict[str, Any] | None = None


@dataclass(frozen=True)
class AuditVerifyResult:
    ok: bool
    count: int                      # chained events checked
    first_id: int
    last_id: int
    anchors: int                    # SIEM anchors checked
    pruned_below: int               # the chain head's record (not trusted by the check)
    prune_log_unmatched: int        # audit.prune_log rows with no matching chained audit.pruned event
    start_proven: bool = False      # SIEM anchors were checked: without them nothing proves the start or the prunes
    notes: tuple[str, ...] = ()     # what the check accepted and why (a restored range, an imported start)
    broken_id: int = 0              # the event a failed check breaks at, 0 when none can be named
    breaks: tuple[dict, ...] = ()   # everything that fails the check and that nothing explains, one entry each


def database_xml_path() -> Path:
    return config.paths().etc / "enterprise" / "database.xml"


def restore_pending_path() -> Path:
    return config.paths().etc / "enterprise" / "restore-pending.xml"


def _default_actor(actor: dict[str, str] | None = None) -> dict[str, str]:
    if actor is not None:
        return {
            "type": str(actor.get("type") or "cli"),
            "id": str(actor.get("id") or ""),
            "name": str(actor.get("name") or ""),
        }
    uid = str(getattr(os, "getuid", lambda: "")())
    who = os.environ.get("SUDO_USER") or uid
    return {"type": "cli", "id": os.environ.get("SUDO_UID") or uid, "name": who}


def _read_file_nofollow(path: Path, max_bytes: int = 262_144) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    fd = safe_fs.open_path(path, flags, 0o600)
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise AdminOpError(f"{path} is larger than {max_bytes} bytes")
    return data


def read_database_config(path: Path | None = None) -> dict[str, Any] | None:
    """Parse `/etc/filament-kit/enterprise/database.xml`, or return None if absent."""
    p = path or database_xml_path()
    try:
        raw = _read_file_nofollow(p)
    except FileNotFoundError:
        return None
    except (OSError, safe_fs.Refused) as exc:
        raise AdminOpError(f"cannot read {p}: {exc}") from exc
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, Exception) as exc:  # noqa: BLE001
        raise AdminOpError(f"invalid database configuration {p}: {exc}") from exc
    if root.tag != "enterprise-database":
        raise AdminOpError(f"unexpected root tag {root.tag!r} in {p}")
    srv_el = root.find("server")
    if srv_el is None:
        raise AdminOpError(f"missing <server> element in {p}")
    roles_el = root.find("roles")
    server = dict(srv_el.attrib)
    roles = dict(roles_el.attrib) if roles_el is not None else {}
    mode = str(server.get("mode") or "local").strip().lower()
    return {"mode": mode, "server": server, "roles": roles, "path": p}


def _update_database_xml_major(new_major: int, path: Path | None = None) -> bool:
    """Update the `major` attribute of a local `database.xml` after cluster upgrade."""
    p = path or database_xml_path()
    cfg = read_database_config(p)
    if cfg is None or cfg["mode"] != "local":
        return False
    srv = dict(cfg["server"])
    if str(srv.get("major") or "") == str(new_major):
        return False
    srv["major"] = str(new_major)
    roles = dict(cfg["roles"])
    srv_attrs = " ".join(f"{k}={quoteattr(str(v))}" for k, v in srv.items())
    lines = ['<enterprise-database version="1">', f"  <server {srv_attrs}/>"]
    if roles:
        role_attrs = " ".join(f"{k}={quoteattr(str(v))}" for k, v in roles.items())
        lines.append(f"  <roles {role_attrs}/>")
    lines.append("</enterprise-database>\n")
    payload = "\n".join(lines).encode("utf-8")
    tmp = p.with_name(f".{p.name}.{secrets.token_hex(6)}.tmp")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = safe_fs.open_path(tmp, flags, 0o640)
    try:
        with os.fdopen(fd, "wb") as fh:
            if hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), 0o640)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
            key = perms.key_of(p)
            if perms.supported() and key is not None and perms.lookup(key) is not None:
                perms.apply(key, fh.fileno())    # the service's group: without it the Hub cannot read the file
        config.grant_web_read(tmp)
        safe_fs.rename(tmp, p)
        safe_fs.fsync_dir(p.parent)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return True


def _owner_connect_kwargs(database_xml: Path | None = None) -> dict[str, Any]:
    """Build libpq kwargs for the `sw_owner` role from `database.xml` (fails closed without it)."""
    cfg = read_database_config(database_xml)
    if cfg is None:
        from . import conninfo

        raise conninfo.config_missing_refusal(database_xml, process="owner")

    srv = cfg["server"]
    roles = cfg["roles"]
    owner_role = str(roles.get("owner") or "sw_owner").strip() or "sw_owner"
    mode = cfg["mode"]
    if mode == "local":
        from . import cluster

        socket_dir = str(srv.get("socket_dir") or "/run/spoolwarden-db")
        port = int(srv.get("port") or 5433)
        dbname = str(srv.get("dbname") or "spoolwarden")
        return {
            "host": cluster.local_host(socket_dir, str(srv.get("host") or "")),
            "port": port,
            "dbname": dbname,
            "user": owner_role,
            "application_name": "spoolwarden-owner",
            "connect_timeout": 5,
        }

    if mode != "remote":
        raise RoleCheckError(f"unsupported database mode {mode!r}")

    from . import remote, server_ca

    flat_cfg: dict[str, Any] = {
        **srv,
        "mode": "remote",
        "roles": dict(roles),
    }
    remote.validate_remote_config(flat_cfg)

    kwargs: dict[str, Any] = {
        "host": str(srv.get("host") or ""),
        "port": int(srv.get("port") or 5432),
        "dbname": str(srv.get("dbname") or "spoolwarden"),
        "user": owner_role,
        "sslmode": "verify-full",
        "sslrootcert": server_ca.require(),    # the program's copy of the named file (D676)
        "ssl_min_protocol_version": str(srv.get("min_tls") or "TLSv1.2"),
        "gssencmode": "disable",
        "target_session_attrs": "read-write",
        "application_name": "spoolwarden-owner",
        "connect_timeout": 5,
    }
    if srv.get("hostaddr"):
        kwargs["hostaddr"] = str(srv["hostaddr"])

    auth_mode = str(srv.get("auth") or "cert").strip().lower()
    if auth_mode == "cert":
        kwargs["sslcert"] = _owner_credential(srv, "crt")
        kwargs["sslkey"] = _owner_credential(srv, "key")
        kwargs["require_auth"] = "none"
    elif auth_mode in ("scram", "scram-sha-256"):
        kwargs["passfile"] = _owner_credential(srv, "pass")
        kwargs["require_auth"] = "scram-sha-256"
        kwargs["channel_binding"] = "require"
    else:
        raise RoleCheckError(f"unsupported remote database auth mode {auth_mode!r}")
    return kwargs


def _owner_credential(srv: dict[str, Any], suffix: str) -> str:
    """The owner's remote client credential `owner.<suffix>`, found as every other role's is (conninfo): systemd's
    CREDENTIALS_DIRECTORY when the file is there, else database.xml's credentials_dir (or its old name cred_dir), else
    etc/enterprise/db."""
    from . import conninfo

    cred_dir_env = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir_env:
        candidate = Path(cred_dir_env) / f"owner.{suffix}"
        if candidate.exists():
            return str(candidate)
    named = str(srv.get("credentials_dir") or srv.get("cred_dir") or "").strip()
    base = Path(named) if named else conninfo.credentials_dir_path()
    return str(base / f"owner.{suffix}")


def open_owner_connection(
    database_xml: Path | None = None,
    *,
    allow_restore_pending: bool = False,
) -> Any:
    """Open a direct psycopg connection as `sw_owner`.

    Refuses with `RestorePendingError` when `/etc/filament-kit/enterprise/restore-pending.xml`
    exists (an unreadable path counts as existing) or `restore_state.restore_pending` holds a row, unless
    `allow_restore_pending=True` (used by `db migrate --no-render`). The row matters after a disaster-mode
    `--abandon`, which removes the file and keeps the row.
    """
    from . import conninfo, refused

    if not allow_restore_pending and conninfo.read_restore_pending_file(restore_pending_path()) is not None:
        raise RestorePendingError("a restore has not finished")
    kwargs = _owner_connect_kwargs(database_xml)
    try:
        import psycopg
    except ImportError as exc:
        raise StoreUnavailable(f"PostgreSQL driver is not installed: {exc}") from exc
    try:
        conn = psycopg.connect(**kwargs)
    except Exception as exc:  # noqa: BLE001
        refusal = refused.login_off(str(exc))
        if refusal is not None:
            raise refusal from exc
        raise StoreUnavailable(f"cannot connect to Enterprise database as owner: {exc}") from exc
    if allow_restore_pending:
        return conn
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('restore_state.restore_pending') IS NOT NULL")
            pending = False
            if bool(cur.fetchone()[0]):
                cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
                pending = bool(cur.fetchone()[0])
        conn.rollback()
    except Exception as exc:  # noqa: BLE001
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        raise StoreUnavailable(f"owner restore-pending check failed: {exc}") from exc
    if pending:
        conn.close()
        raise RestorePendingError(
            "a restore has not finished: sudo spoolwarden enterprise db restore --resume (or --abandon)"
        )
    return conn


def run_db_migrate(
    *,
    to_version: int | None = None,
    render: bool = True,
    pre_dump: bool | None = None,
    conn: Any | None = None,
    database_xml: Path | None = None,
) -> int:
    """Run `migrate.run_migrations` as `sw_owner` and return the resulting schema version."""
    from . import migrate

    do_pre_dump = render if pre_dump is None else bool(pre_dump)
    if conn is not None:
        return int(migrate.run_migrations(conn, to_version=to_version, render=render, pre_dump=do_pre_dump))
    own = open_owner_connection(database_xml, allow_restore_pending=not render)
    try:
        return int(migrate.run_migrations(own, to_version=to_version, render=render, pre_dump=do_pre_dump))
    finally:
        try:
            own.close()
        except Exception:  # noqa: BLE001
            pass


def _emit_root_event(
    kind: str,
    data: dict[str, Any],
    *,
    actor: dict[str, str] | None = None,
    severity: str = "info",
    helper_store: Any | None = None,
) -> None:
    """Record a root security event via helper write tx, falling back to root audit spool."""
    from . import audit_spool

    act = _default_actor(actor)
    subj = {"type": "hub", "id": "enterprise", "name": "Enterprise"}
    clean = {k: str(v) for k, v in data.items() if v is not None}
    try:
        st = helper_store
        if st is None:
            from . import get as get_store

            st = get_store("helper")
        if st is not None and st.write is not None:
            with st.write.helper() as tx:
                tx.event(kind, subj, act, clean, severity=severity, has_state_change=False)
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        audit_spool.spool_event(
            kind=kind,
            severity=severity,
            subject=subj,
            actor=act,
            data=clean,
            source="root",
        )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- context key rotation (§5.2)

def make_context_key_pads(raw_key: bytes | None = None) -> tuple[bytes, bytes]:
    """Derive 64-byte RFC 2104 HMAC-SHA256 `(ikey, okey)` pads from a 32-byte key."""
    key = secrets.token_bytes(32) if raw_key is None else bytes(raw_key)
    if len(key) != 32:
        raise ValueError("context key must be exactly 32 bytes")
    padded = key + b"\x00" * 32
    ikey = bytes(b ^ 0x36 for b in padded)
    okey = bytes(b ^ 0x5c for b in padded)
    return ikey, okey


def rotate_context_key(
    *,
    conn: Any | None = None,
    actor: dict[str, str] | None = None,
    database_xml: Path | None = None,
    helper_store: Any | None = None,
) -> dict[str, Any]:
    """Generate a new 32-byte context key, write RFC 2104 ikey/okey into `ctx.key`,
    and emit `enterprise.context_key_rotated`. Never returns key material."""
    ikey, okey = make_context_key_pads()
    owned = conn is None
    db_conn = open_owner_connection(database_xml) if owned else conn
    try:
        with db_conn.cursor() as cur:
            cur.execute(_SQL_UPSERT_CTX_KEY, (ikey, okey))
            row = cur.fetchone()
        db_conn.commit()
    except Exception:
        try:
            db_conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        if owned:
            try:
                db_conn.close()
            except Exception:  # noqa: BLE001
                pass

    rotated_at = row[0] if row else datetime.now(timezone.utc)
    if isinstance(rotated_at, datetime):
        rotated_at_iso = rotated_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        rotated_at_iso = str(rotated_at)

    _emit_root_event(
        "enterprise.context_key_rotated",
        {"rotated_at": rotated_at_iso},
        actor=actor,
        helper_store=helper_store,
    )
    return {"rotated": True, "rotated_at": rotated_at_iso}


# ---------------------------------------------------------------- live pg_upgradecluster (§7.6)

def _installed_pg_majors() -> list[int]:
    root = Path("/usr/lib/postgresql")
    if not root.is_dir():
        return []
    found: list[int] = []
    for entry in root.iterdir():
        if entry.is_dir() and entry.name.isdigit() and (entry / "bin" / "postgres").is_file():
            found.append(int(entry.name))
    return sorted(found)


def _list_pg_clusters(run_fn: Callable[..., Any]) -> list[dict[str, Any]]:
    try:
        proc = run_fn(
            ["pg_lsclusters", "--no-header"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if getattr(proc, "returncode", 1) != 0:
        return []
    rows: list[dict[str, Any]] = []
    for line in (getattr(proc, "stdout", "") or "").splitlines():
        parts = line.split()
        if len(parts) < 6 or not parts[0].isdigit():
            continue
        rows.append(
            {
                "major": int(parts[0]),
                "name": parts[1],
                "port": int(parts[2]) if parts[2].isdigit() else 0,
                "status": parts[3].lower(),
                "owner": parts[4],
                "data_dir": parts[5],
            }
        )
    return rows


def _stop_hub_units(run_fn: Callable[..., Any], say: Callable[[str], None], stopped: list[str]) -> None:
    """Stop the active Hub units, adding each to `stopped` as it is stopped."""
    if (env_for_old("FK_NO_SYSTEMD") or os.environ.get("FK_NO_SYSTEMD")) == "1" and run_fn is subprocess.run:
        return
    for unit in HUB_UNITS:
        active = run_fn(["systemctl", "is-active", unit], capture_output=True, text=True, check=False, timeout=30)
        if getattr(active, "returncode", 1) != 0:
            continue
        say(f"Stopping {unit}...")
        res = run_fn(["systemctl", "stop", unit], capture_output=True, text=True, check=False, timeout=60)
        if getattr(res, "returncode", 1) not in (0, 5):
            err = (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip()
            raise AdminOpError(f"could not stop {unit}: {err or f'exit {res.returncode}'}")
        stopped.append(unit)


def _start_hub_units(units: list[str], run_fn: Callable[..., Any], say: Callable[[str], None]) -> None:
    if not units:
        return
    # filament-kit.service before filament-kit-web.service; the build's path unit before both, so it sees the Hub's wake.
    order = [*_JOB_TRIGGERS, "filament-kit.service", "filament-kit-web.service", "filament-kit-db-maint.timer", "filament-kit-egress.timer",
             "filament-kit-ldap-sync.timer"]
    ordered = [u for u in order if u in units] + [u for u in units if u not in order]
    for unit in ordered:
        say(f"Starting {unit}...")
        try:
            res = run_fn(["systemctl", "start", unit], capture_output=True, text=True, check=False,
                         timeout=hostlayout.UNIT_START_TIMEOUT_S)
        except subprocess.TimeoutExpired:       # systemd goes on with it; the other units are still started
            say(hostlayout.still_starting(unit))
            continue
        if getattr(res, "returncode", 1) != 0:
            err = (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip()
            raise AdminOpError(f"upgraded cluster, but could not start {unit}: {err or f'exit {res.returncode}'}")


def _start_job_triggers(units: list[str], run_fn: Callable[..., Any], say: Callable[[str], None]) -> None:
    """After a failed upgrade: the stopped job triggers run again. A start that fails is said and hides nothing."""
    for unit in (u for u in _JOB_TRIGGERS if u in units):
        try:
            _start_hub_units([unit], run_fn, say)
        except (AdminOpError, OSError, subprocess.SubprocessError) as exc:
            say(f"could not start {unit}: {exc}")


def _bound_record() -> Any:
    """The mode record of a Hub converted to PostgreSQL, which names its cluster; None for any other Hub. Refused while
    the record is not in force: nothing could bind it to the upgraded cluster."""
    from ... import datastore_mode as dm

    state = dm.read_mode()
    if not state.ok:
        raise state.refusal()
    record = state.record
    return record if record is not None and record.system_identifier else None


def _upgrade_lock() -> Any:
    """The transition lock: no conversion, restore or rebind runs while the cluster and the record disagree."""
    from ... import datastore_mode as dm

    return contextlib.nullcontext() if dm.windows() else dm.transition_lock()    # Windows has no transitions


_UPGRADE_MARK_NAME = "db-upgrade.lock"    # beside the record; held while db upgrade has the Hub stopped


def _upgrade_mark_path() -> Path:
    from ... import datastore_mode as dm

    return dm.record_path().parent / _UPGRADE_MARK_NAME


@contextlib.contextmanager
def _upgrade_marked() -> Iterator[None]:
    """For the block, `status` can tell that an upgrade is at work. A killed run's lock goes with its process."""
    from ... import datastore_mode as dm

    if dm.windows():
        yield
        return
    import fcntl

    path = _upgrade_mark_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)    # shared: a second upgrade is refused by the transition lock, not held here
        yield
    finally:
        os.close(fd)


def upgrade_running() -> bool:
    """True while `db upgrade` is at work. Any account can ask, and asking takes no lock."""
    from ... import updates

    return updates._lock_listed(_upgrade_mark_path())


def _verify_upgraded_cluster(database_xml: Path | None, *, owner_conn: Any | None = None,
                             record: Any | None = None, run: Callable[..., Any] | None = None) -> None:
    """Step 4 of §7.6: re-check config drift, roles and function rights (bootstrap.sql), render/grants/policies/RLS
    gate, and self-check. `record` is the one bound to the cluster before the upgrade (the caller holds the transition
    lock): pg_upgradecluster gives the new cluster another system identifier."""
    from . import cluster, get as get_store, render, reset_for_tests

    cluster.reapply_config()
    drift = cluster.check_config_drift()
    if drift:
        raise AdminOpError("configuration drift remained after reapply: " + ", ".join(drift))

    info = cluster.cluster_info()
    if info is not None:    # the new major's own functions are open to PUBLIC until this has run
        try:
            cluster.run_bootstrap(info.port, socket_dir=info.socket_dir, run=run)
        except subprocess.CalledProcessError as exc:
            raise AdminOpError(f"could not set up roles and rights on the upgraded cluster: "
                               f"{(exc.stderr or '').strip() or exc}") from exc

    if record is not None:
        from . import datastore_rebind

        current = _bound_record()    # read again: the pre-upgrade dump raised the epoch in it
        if current is None or replace(current, epoch=record.epoch) != record:
            raise AdminOpError("the datastore record changed during the upgrade; nothing was re-bound; "
                               "run the command again")
        datastore_rebind.bind_above(current.database_name, current)

    owned = owner_conn is None
    conn = open_owner_connection(database_xml) if owned else owner_conn
    try:
        render.apply_manifest(conn)
        render.check_rls_gate(conn)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        if owned:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    reset_for_tests()
    st = get_store("helper")
    health_info = st.health()      # Store.health(): `connected` is True only when the store answered a query
    if not isinstance(health_info, dict) or health_info.get("connected") is not True:
        why = health_info.get("error") if isinstance(health_info, dict) else None
        raise AdminOpError(f"start-up self-check failed after upgrade: {why or health_info}")


def _move_units_to_cluster(old_major: int, new_major: int, run_fn: Callable[..., Any],
                           say: Callable[[str], None]) -> None:
    """The units' drop-ins and the core dump limit name the upgraded cluster, and the old one no longer starts at boot.
    With Enterprise off (no drop-ins) only the old cluster is held back."""
    from ...apply import executor, systemd_units
    from . import cluster

    ex = systemd_units._Exec(run_fn, Path("."), Path("/"))
    on = not executor._enterprise_db_was_off(ex)
    if on:
        executor._write_enterprise_db_dropins(ex, on=True, major=new_major, local=True)
    try:
        cluster.set_start_conf(old_major, "manual")    # postgresql.service starts every `auto` cluster
    except OSError as exc:
        say(f"could not set the old cluster's start.conf to manual: {exc}")
    commands = [["systemctl", "disable", cluster.cluster_unit(old_major)]]
    if on:    # the restart is what gives the new cluster its core dump limit
        new_unit = cluster.cluster_unit(new_major)
        commands = [["systemctl", "daemon-reload"], *commands,
                    ["systemctl", "enable", new_unit], ["systemctl", "restart", new_unit]]
    for command in commands:
        res = run_fn(command, capture_output=True, text=True, check=False, timeout=hostlayout.UNIT_START_TIMEOUT_S)
        if getattr(res, "returncode", 1) != 0:
            err = (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip()
            raise AdminOpError(f"upgraded cluster, but `{' '.join(command)}` failed: {err or f'exit {res.returncode}'}. "
                               "Run: sudo spoolwarden modules apply")


def _carry_install_marker(old_major: int, new_major: int) -> None:
    """The upgraded cluster gets the old one's install record (.fk-installed): `uninstall.sh --purge` removes only a
    cluster that has it. A cluster Spoolwarden did not install gets none."""
    from . import cluster

    old = cluster.read_marker(old_major)
    if old is not None:
        cluster.write_marker(new_major, installed_packages=old.get("installed_packages", "").split(),
                             preexisting_packages=old.get("preexisting_packages", "").split())


@contextlib.contextmanager
def _old_cluster_dumpable(info: Any, run_fn: Callable[..., Any], say: Callable[[str], None], kept: str) -> Any:
    """For pg_upgradecluster: the old cluster has PostgreSQL's own right on pg_logical_emit_message while it is dumped.
    Taken again when the command fails; on the new cluster bootstrap.sql takes it. A database closed to connections
    (a restore's kept copy) makes the command refuse, so each is open while it runs and closed again after it.
    `kept` is closed after a success even when it was found open: a killed upgrade leaves it so."""
    from . import cluster

    given: list[str] = []      # the databases that got the right here; only these lose it again
    opened: list[str] = []     # the closed databases opened here, to be closed again

    def close() -> None:
        cluster.set_connections_allowed(info.port, opened, False, socket_dir=info.socket_dir, run=run_fn)

    def allow(allowed: bool) -> None:
        cluster.set_emit_message_public(info.port, allowed, given, socket_dir=info.socket_dir, run=run_fn)

    try:
        try:
            opened.extend(cluster.closed_databases(info.port, socket_dir=info.socket_dir, run=run_fn))
            cluster.set_connections_allowed(info.port, opened, True, socket_dir=info.socket_dir, run=run_fn)
            allow(True)
        except subprocess.CalledProcessError as exc:
            raise AdminOpError("could not prepare the old cluster for pg_upgradecluster: "
                               f"{(exc.stderr or '').strip() or exc}") from exc
        yield
    except BaseException:
        try:
            cluster.ensure_running()
            allow(False)
            close()
        except (OSError, subprocess.SubprocessError, StoreError) as exc:
            say(f"could not close pg_logical_emit_message on the old cluster again ({exc}); "
                "run: sudo spoolwarden modules apply")
        raise
    try:    # the upgraded cluster took the old one's port
        close()
        if kept not in opened:
            _close_kept(info, kept, run_fn, say)
    except (OSError, subprocess.SubprocessError) as exc:
        say(f"could not close to connections again: {', '.join(opened)} ({exc})")


def _close_kept(info: Any, kept: str, run_fn: Callable[..., Any], say: Callable[[str], None]) -> None:
    """Close the restore's kept copy `kept` when an upgrade that was stopped left it open, and say so: it is known by
    its name alone."""
    from . import cluster

    try:
        if not cluster.databases(info.port, socket_dir=info.socket_dir, run=run_fn).get(kept):
            return
        cluster.set_connections_allowed(info.port, [kept], False, socket_dir=info.socket_dir, run=run_fn)
    except (OSError, subprocess.SubprocessError) as exc:
        say(f"could not close to connections again: {kept} ({exc})")
        return
    say(f"Closed the database {kept} to connections, as the copy a restore keeps is. If it is not one, open it with: "
        f"sudo -u postgres psql -h {info.socket_dir} -p {info.port} -c 'ALTER DATABASE \"{kept}\" WITH ALLOW_CONNECTIONS true'")


def _system_identifier(major: int, data_dir: Any, run_fn: Callable[..., Any]) -> str:
    """The system identifier of a cluster, running or not; "" when pg_controldata does not say."""
    command = ["env", "LC_ALL=C", f"/usr/lib/postgresql/{major}/bin/pg_controldata", "-D", str(data_dir)]
    try:
        res = run_fn(command, capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in (getattr(res, "stdout", "") or "").splitlines():
        label, _, value = line.partition(":")
        if label.strip() == "Database system identifier":
            return value.strip()
    return ""


def _unfinished_upgrade(older: list[dict[str, Any]], run_fn: Callable[..., Any]) -> tuple[Any, int] | None:
    """(record, old major) when the mode record still names an older cluster than the configured one: an upgrade
    stopped between pg_upgradecluster and the bind. None otherwise."""
    from ... import datastore_mode as dm

    state = dm.read_mode()
    record = state.record
    if not state.ok or record is None or not record.system_identifier:
        return None
    for old in older:
        major = int(old["major"])
        if old.get("data_dir") and _system_identifier(major, old["data_dir"], run_fn) == record.system_identifier:
            return record, major
    return None


def _enabled_hub_units(run_fn: Callable[..., Any]) -> list[str]:
    """The Hub units that start at boot: what a run that died had stopped is not known any more."""
    if (env_for_old("FK_NO_SYSTEMD") or os.environ.get("FK_NO_SYSTEMD")) == "1" and run_fn is subprocess.run:
        return []
    return [unit for unit in HUB_UNITS
            if getattr(run_fn(["systemctl", "is-enabled", unit], capture_output=True, text=True, check=False,
                              timeout=30), "returncode", 1) == 0]


def _finish_upgrade(record: Any, info: Any, old_major: int, new_major: int, database_xml: Path | None, *,
                    owner_conn: Any | None, run_fn: Callable[..., Any], say: Callable[[str], None]) -> None:
    """The rest of an upgrade that stopped after pg_upgradecluster: bind the record, move the units, start the Hub."""
    from . import cluster

    say(f"Finishing the upgrade from PostgreSQL {old_major} to {new_major} that did not complete...")
    stopped: list[str] = []
    with _upgrade_marked():
        try:
            with _upgrade_lock():
                _stop_hub_units(run_fn, say, stopped)
                cluster.ensure_running()
                _close_kept(info, f"{record.database_name}_before_restore", run_fn, say)
                _carry_install_marker(old_major, new_major)
                _verify_upgraded_cluster(database_xml, owner_conn=owner_conn, record=record, run=run_fn)
                _move_units_to_cluster(old_major, new_major, run_fn, say)
                # after a reboot the old cluster runs too: its start.conf still said `auto`
                run_fn(["systemctl", "stop", cluster.cluster_unit(old_major)], capture_output=True, text=True,
                       check=False, timeout=hostlayout.UNIT_START_TIMEOUT_S)
            enabled = [unit for unit in _enabled_hub_units(run_fn) if unit not in stopped]
            _start_hub_units(stopped + enabled, run_fn, say)
        except BaseException:
            _start_job_triggers(stopped, run_fn, say)
            raise


def _drop_old_cluster(major: int, cluster_name: str, run_fn: Callable[..., Any], say: Callable[[str], None]) -> None:
    say(f"Dropping old PostgreSQL {major} cluster {cluster_name}...")
    res = run_fn(
        ["pg_dropcluster", "--stop", str(major), cluster_name],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if getattr(res, "returncode", 1) != 0:
        err = (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip()
        raise AdminOpError(f"pg_dropcluster {major} {cluster_name} failed: {err or f'exit {res.returncode}'}")


def db_upgrade(
    *,
    target_major: int | None = None,
    drop_old: bool = False,
    backups_dir: Path | None = None,
    database_xml: Path | None = None,
    run: Callable[..., Any] | None = None,
    say: Callable[[str], None] | None = None,
    actor: dict[str, str] | None = None,
    installed_majors_fn: Callable[[], list[int]] | None = None,
    list_clusters_fn: Callable[[], list[dict[str, Any]]] | None = None,
    owner_conn: Any | None = None,
) -> UpgradeResult:
    """Run the live `pg_upgradecluster` major-version upgrade sequence (rev 5 §7.6).

    1. Stop Hub units.
    2. Take a pre-upgrade dump via `restore.dump_to_file` (11.1 format).
    3. Run `pg_upgradecluster -v <new> <old> spoolwarden`.
    4. Re-check configuration files, grants, policies, RLS gate and self-check.
    5. Start the units, keeping the old cluster stopped until `--drop-old`.

    The transition lock is held from before step 1 until the units follow the new cluster. A run that stopped between
    steps 3 and 4 is finished by the next one.
    """
    from . import cluster, restore

    run_fn = run or subprocess.run
    log_say = say or (lambda _msg: None)

    cfg = read_database_config(database_xml)
    if cfg is not None and cfg["mode"] == "remote":
        raise AdminOpError(
            "Remote PostgreSQL servers are upgraded by your DBA; db upgrade applies only to the local spoolwarden cluster."
        )

    info = cluster.cluster_info()
    if info is None:
        raise AdminOpError("No local spoolwarden PostgreSQL cluster was found.")

    cluster_name = info.name or "spoolwarden"
    old_major = int(info.major)
    majors = sorted(m for m in (installed_majors_fn or _installed_pg_majors)() if m >= 16)
    all_clusters = (
        list_clusters_fn() if list_clusters_fn is not None else _list_pg_clusters(run_fn)
    )
    older_stopped = [
        c
        for c in all_clusters
        if c.get("name") == cluster_name and int(c.get("major", 0)) < old_major
    ]

    if target_major is not None:
        if target_major not in SUPPORTED_MAJORS:
            raise AdminOpError(
                f"PostgreSQL {target_major} is not a supported major version "
                f"(supported: {', '.join(str(m) for m in SUPPORTED_MAJORS)})."
            )
        new_major = int(target_major)
        if majors and new_major not in majors:
            raise AdminOpError(f"PostgreSQL {new_major} server binaries are not installed.")
    else:
        supported_installed = [m for m in majors if m in SUPPORTED_MAJORS]
        new_major = max(supported_installed) if supported_installed else old_major

    unfinished = _unfinished_upgrade(older_stopped, run_fn)
    if unfinished is not None:
        record, from_major = unfinished
        _finish_upgrade(record, info, from_major, old_major, database_xml, owner_conn=owner_conn, run_fn=run_fn, say=log_say)
        if drop_old:
            _drop_old_cluster(from_major, cluster_name, run_fn, log_say)
        _emit_root_event(
            "enterprise.db_upgraded",
            {
                "action": "upgraded",
                "old_major": str(from_major),
                "new_major": str(old_major),
                "cluster": cluster_name,
                "dropped_old": "true" if drop_old else "false",
            },
            actor=actor,
        )
        return UpgradeResult(
            ok=True,
            old_major=from_major,
            new_major=old_major,
            cluster_name=cluster_name,
            dump_path=None,
            dropped_old=drop_old,
            details=f"Finished the upgrade of {cluster_name} from PostgreSQL {from_major} to {old_major}.",
        )

    # If already on the target major and --drop-old was requested, drop older stopped spoolwarden clusters.
    if new_major <= old_major:
        if drop_old and older_stopped:
            cluster.ensure_running()
            _verify_upgraded_cluster(database_xml, owner_conn=owner_conn, run=run_fn)
            dropped_majors: list[int] = []
            for old_c in sorted(older_stopped, key=lambda c: int(c["major"])):
                om = int(old_c["major"])
                _drop_old_cluster(om, cluster_name, run_fn, log_say)
                dropped_majors.append(om)
            _emit_root_event(
                "enterprise.db_upgraded",
                {
                    "action": "drop_old",
                    "old_major": str(dropped_majors[0]),
                    "new_major": str(old_major),
                    "cluster": cluster_name,
                    "dropped_old": "true",
                },
                actor=actor,
            )
            return UpgradeResult(
                ok=True,
                old_major=dropped_majors[0],
                new_major=old_major,
                cluster_name=cluster_name,
                dump_path=None,
                dropped_old=True,
                details=f"Dropped old PostgreSQL {', '.join(str(m) for m in dropped_majors)} cluster(s).",
            )
        default = cluster.distro_default_major()
        order = ""    # how to get this system's newer default, when there is one and no version was asked for
        if target_major is None and default in SUPPORTED_MAJORS and default > old_major:
            order = (f" Install PostgreSQL {default} first: `sudo apt install postgresql-{default}`, "
                     "then `sudo spoolwarden enterprise db upgrade`.")
        raise AdminOpError(
            f"Cluster {cluster_name} is already on PostgreSQL {old_major}; no newer supported PostgreSQL major is installed."
            + order
        )

    # Step 1: Stop the Hub units.
    stopped_units: list[str] = []
    with _upgrade_marked():
        try:
            with _upgrade_lock():    # before anything stops: a busy lock changes nothing
                record = _bound_record()
                _stop_hub_units(run_fn, log_say, stopped_units)

                # Step 2: Take a pre-upgrade dump (11.1 format).
                cluster.ensure_running()
                out_dir = backups_dir or _DEFAULT_BACKUPS_DIR
                out_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                dump_path = out_dir / f"pre-upgrade-{old_major}-to-{new_major}-{stamp}.dump"
                log_say(f"Taking pre-upgrade dump to {dump_path}...")
                restore.dump_to_file(dump_path)
                if dump_path.exists() and hasattr(os, "chmod"):
                    try:
                        os.chmod(dump_path, 0o600)
                    except OSError:
                        pass
                # the backups folder is what operators copy off the host: sealed with the backup password, as backups are
                dump_path = restore.seal_dump_at_rest(dump_path)

                # Step 3: Run `pg_upgradecluster -v <new> <old> spoolwarden`.
                log_say(f"Running pg_upgradecluster -v {new_major} {old_major} {cluster_name}...")
                cmd = ["pg_upgradecluster", "-v", str(new_major), str(old_major), cluster_name]
                live = record.database_name if record else (cfg or {}).get("dbname")
                with _old_cluster_dumpable(info, run_fn, log_say, f"{live or 'spoolwarden'}_before_restore"):
                    res = run_fn(cmd, capture_output=True, text=True, check=False, timeout=1800)
                    if getattr(res, "returncode", 1) != 0:
                        err = (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip()
                        raise AdminOpError(
                            f"pg_upgradecluster -v {new_major} {old_major} {cluster_name} failed "
                            f"(pre-upgrade dump kept at {dump_path}): {err or f'exit {res.returncode}'}"
                        )

                # Step 4: Re-check configuration files, grants, policies, RLS gate and self-check.
                log_say("Re-checking configuration, grants, policies and start-up self-check...")
                _update_database_xml_major(new_major, database_xml)    # first: a rerun goes by it (_unfinished_upgrade)
                _carry_install_marker(old_major, new_major)
                _verify_upgraded_cluster(database_xml, owner_conn=owner_conn, record=record, run=run_fn)
                _move_units_to_cluster(old_major, new_major, run_fn, log_say)

            # Step 5: Start the units, keeping the old cluster stopped until --drop-old. An earlier run that failed left
            # them stopped, so the enabled ones start too.
            enabled = [unit for unit in _enabled_hub_units(run_fn) if unit not in stopped_units]
            _start_hub_units(stopped_units + enabled, run_fn, log_say)
        except BaseException:
            _start_job_triggers(stopped_units, run_fn, log_say)
            raise

    dropped = False
    if drop_old:
        _drop_old_cluster(old_major, cluster_name, run_fn, log_say)
        dropped = True

    _emit_root_event(
        "enterprise.db_upgraded",
        {
            "action": "upgraded",
            "old_major": str(old_major),
            "new_major": str(new_major),
            "cluster": cluster_name,
            "dump_path": str(dump_path),
            "dropped_old": "true" if dropped else "false",
        },
        actor=actor,
    )
    details = (
        f"Upgraded {cluster_name} from PostgreSQL {old_major} to {new_major}."
        + (
            " Old cluster dropped."
            if dropped
            else f" Old PostgreSQL {old_major} cluster kept stopped; drop it later with: "
            "sudo spoolwarden enterprise db upgrade --drop-old"
        )
    )
    return UpgradeResult(
        ok=True,
        old_major=old_major,
        new_major=new_major,
        cluster_name=cluster_name,
        dump_path=dump_path,
        dropped_old=dropped,
        details=details,
    )


# ---------------------------------------------------------------- audit export (§3.4)

def _csv_safe(value: Any) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_CSV_DANGER) else text


def _iso_utc(dt: datetime | str | None) -> str:
    if dt is None:
        return ""
    if isinstance(dt, datetime):
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return str(dt)


def _hex_opt(val: bytes | bytearray | memoryview | str | None) -> str:
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val).hex()
    return str(val)


def event_record_to_dict(ev: Any) -> dict[str, Any]:
    """Convert a `store.types.EventRecord` to a plain JSON-serialisable export dict."""
    cond = (
        {"key": ev.condition_key, "state": ev.condition_state}
        if getattr(ev, "condition_key", None)
        else None
    )
    from ... import events as events_mod

    out: dict[str, Any] = {
        "id": int(ev.id),
        # the text the verifier rebuilds from the hashed payload (whole seconds carry no fraction)
        "at": events_mod._fmt_pg_at(ev.at) if isinstance(ev.at, datetime) else _iso_utc(ev.at),
        "stored_at": _iso_utc(ev.stored_at),
        "kind": str(ev.kind),
        "severity": str(ev.severity),
        "subject": {
            "type": str(ev.subject_type or ""),
            "id": str(ev.subject_id or ""),
            "name": str(ev.subject_name or ""),
        },
        "actor": {
            "type": str(ev.actor_type or ""),
            "id": str(ev.actor_id or ""),
            "name": str(ev.actor_name or ""),
        },
        "data": dict(ev.values or {}),
        "condition": cond,
        "security": bool(ev.security),
        "chain_version": int(ev.chain_version),
    }
    if getattr(ev, "undo_of", None) is not None:
        out["undo_of"] = int(ev.undo_of)
    prev_h = _hex_opt(getattr(ev, "prev_hash", None))
    entry_h = _hex_opt(getattr(ev, "hash", None))
    if prev_h:
        out["prev_hash"] = prev_h
    if entry_h:
        out["entry_hash"] = entry_h
    if getattr(ev, "written_by", None):
        out["written_by"] = str(ev.written_by)     # the login role that wrote it: not hashed, shown for attribution
    return out


def _format_export_csv(rows: list[dict[str, Any]]) -> str:
    from ... import alerts_api, events as events_mod

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        (
            "id",
            "at",
            "kind",
            "actor_name",
            "subject_name",
            "details",
            "chain_version",
            "prev_hash",
            "entry_hash",
            "payload",
        )
    )
    for ev in rows:
        actor = ev.get("actor") or {}
        subject = ev.get("subject") or {}
        try:
            title, text = alerts_api.words(ev)
        except Exception:  # noqa: BLE001
            title, text = ev.get("kind", ""), ""
        payload = events_mod.chain_payload(ev) if ev.get("entry_hash") else ""
        writer.writerow(
            (
                _csv_safe(ev.get("id", "")),
                _csv_safe(ev.get("at", "")),
                _csv_safe(ev.get("kind", "")),
                _csv_safe(actor.get("name") or actor.get("id") or actor.get("type") or ""),
                _csv_safe(subject.get("name") or subject.get("id") or ""),
                _csv_safe(text or title),
                _csv_safe(ev.get("chain_version", "")),
                _csv_safe(ev.get("prev_hash", "")),
                _csv_safe(ev.get("entry_hash", "")),
                _csv_safe(payload),
            )
        )
    return buf.getvalue()


def _write_export_file(path: Path, text: str) -> None:
    """Write an audit export file root-only (0600) without following symlinks."""
    if safe_fs.is_link(path):
        raise AdminOpError(f"{path} is a symbolic link; refusing to write")
    data = text.encode("utf-8")
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = safe_fs.open_path(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            if hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), 0o600)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        safe_fs.rename(tmp, path)
        safe_fs.fsync_dir(path.parent)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def audit_export(
    *,
    out_path: Path | None = None,
    fmt: str = "jsonl",
    since_id: int = 0,
    until_id: int | None = None,
    kind_prefix: str | None = None,
    security_only: bool = False,
    limit: int | None = None,
    helper_store: Any | None = None,
) -> AuditExportResult:
    """Read `audit.event` directly from PostgreSQL as root via `sw_helper_r`,
    even when the Enterprise module is currently OFF (§3.4)."""
    if fmt not in ("jsonl", "csv", "json"):
        raise ValueError(f"unsupported audit export format {fmt!r}")
    if since_id < 0:
        raise ValueError("since_id must be non-negative")
    if limit is not None and limit < 0:
        raise ValueError("limit must be non-negative")

    from . import get as get_store
    from .repos import events as events_repo

    st = helper_store if helper_store is not None else get_store("helper")
    exported: list[dict[str, Any]] = []
    head_dict: dict[str, Any] | None = None

    with st.read.helper() as tx:
        head = events_repo.chain_head(tx)
        if head is not None:
            head_dict = {
                "last_id": int(head.last_id),
                "chain_id": int(head.chain_id),
                "chain_hash": _hex_opt(head.chain_hash),
                "pruned_below": int(head.pruned_below),
                "pruned_anchor_hash": _hex_opt(head.pruned_anchor_hash),
            }
        cursor = int(since_id)
        before_id = (int(until_id) + 1) if until_id is not None else None
        while True:
            if limit is not None and len(exported) >= limit:
                break
            batch = events_repo.read(
                tx,
                since_id=cursor,
                before_id=before_id,
                limit=_EXPORT_PAGE_SIZE,
                order="asc",
            )
            if not batch:
                break
            last_seen = cursor
            for rec in batch:
                last_seen = max(last_seen, int(rec.id))
                if until_id is not None and int(rec.id) > until_id:
                    continue
                if security_only and not rec.security:
                    continue
                if kind_prefix and not str(rec.kind).startswith(kind_prefix):
                    continue
                exported.append(event_record_to_dict(rec))
                if limit is not None and len(exported) >= limit:
                    break
            if len(batch) < _EXPORT_PAGE_SIZE or last_seen <= cursor:
                break
            cursor = last_seen

    if fmt == "csv":
        text = _format_export_csv(exported)
    elif fmt == "json":
        text = json.dumps({"events": exported, "count": len(exported), "chain_head": head_dict}, indent=2) + "\n"
    else:
        text = "".join(json.dumps(ev, separators=(",", ":"), ensure_ascii=False) + "\n" for ev in exported)

    written: Path | None = None
    if out_path is not None and str(out_path) != "-":
        _write_export_file(out_path, text)
        written = out_path

    return AuditExportResult(
        count=len(exported),
        format=fmt,
        events=exported,
        text=text,
        out_path=written,
        chain_head=head_dict,
    )


_ANCHORS_MAX_BYTES = 64 * 1024 * 1024


def read_anchors_file(path: Path) -> list[dict[str, Any]]:
    """The SIEM's anchors from FILE: a JSON list (or `{"anchors": [...]}`) or JSON lines, each an anchor
    `{"head_id", "head_hash", "at"?, "received_at"?}` or a forwarded `siem.anchor` event carrying the head in `data`
    and its time in `at`. The SIEM's times are kept (`received_at`, the SIEM's own receipt time, wins over `at`): they
    decide which prunes may have removed anchored events. Refuses a link, an oversized file and any entry that is not
    a positive id with a 64-hex hash, or whose time does not parse (AdminOpError)."""
    import re

    from ... import iso_time

    if safe_fs.is_link(path):
        raise AdminOpError(f"{path} is a symbolic link; refusing to read it")
    try:
        fd = safe_fs.open_path(path, os.O_RDONLY, 0)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(_ANCHORS_MAX_BYTES + 1)
    except OSError as exc:
        raise AdminOpError(f"cannot read {path}: {exc.strerror or exc}") from None
    if len(raw) > _ANCHORS_MAX_BYTES:
        raise AdminOpError(f"{path} is larger than {_ANCHORS_MAX_BYTES} bytes")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AdminOpError(f"{path} is not UTF-8 text") from None

    items: list[Any]
    try:
        doc = json.loads(text)
        items = doc.get("anchors", []) if isinstance(doc, dict) else doc
    except ValueError:
        try:
            items = [json.loads(line) for line in text.splitlines() if line.strip()]
        except ValueError:
            raise AdminOpError(f"{path} is neither JSON nor JSON lines") from None
    if not isinstance(items, list):
        raise AdminOpError(f"{path} holds no list of anchors")

    hex64 = re.compile(r"^[0-9a-f]{64}$")
    out: list[dict[str, Any]] = []
    for n, item in enumerate(items, 1):
        src = item.get("data") if isinstance(item, dict) and isinstance(item.get("data"), dict) else item
        if not isinstance(src, dict):
            raise AdminOpError(f"{path}: anchor {n} is not an object")
        try:
            head_id = int(str(src.get("head_id", "")))
        except ValueError:
            head_id = 0
        head_hash = str(src.get("head_hash") or "").lower()
        if head_id <= 0 or not hex64.match(head_hash):
            raise AdminOpError(f"{path}: anchor {n} needs a positive head_id and a 64-hex head_hash")
        anchor: dict[str, Any] = {"head_id": head_id, "head_hash": head_hash}
        for key in ("received_at", "at"):
            raw = (item.get(key) if isinstance(item, dict) else None) or src.get(key)
            if raw:
                if iso_time.parse_utc(str(raw)) is None:
                    raise AdminOpError(f"{path}: anchor {n} has a {key} that is not a time")
                anchor[key] = str(raw)
        out.append(anchor)
    return out


def audit_verify(
    *,
    anchors: list[dict[str, Any]] | None = None,
    helper_store: Any | None = None,
) -> AuditVerifyResult:
    """Verify the whole kept security trail in PostgreSQL as root (`sw_helper_r`, one transaction), even when the
    Enterprise module is off: every security event (one whose hash was taken off fails; a late-chained kind below its
    `audit.chain_start` is outside the chain), every link and merge, the start of the chain (`siem.verify_chain`
    `whole=True`: genesis or a verified chained `audit.pruned`), the SIEM's `anchors`, the chain head (it must name
    the newest chained row; it is never trusted as a start or an anchor: the database alone writes it), and every
    `audit.prune_log` row written while kept events existed against its chained `audit.pruned` event. Whatever fails
    is also an entry of `breaks` (`trail_word.entry`), a failure of the check itself included."""
    from ... import event_kinds
    from .. import siem
    from . import get as get_store, trail_word
    from .repos import events as events_repo

    st = helper_store if helper_store is not None else get_store("helper")
    rows: list[dict[str, Any]] = []
    oldest_stored: datetime | None = None
    with st.read.helper() as tx:
        head = events_repo.chain_head(tx)
        prune_entries = events_repo.prune_log_entries(tx)
        starts = events_repo.chain_starts(tx)
        cursor = 0
        while True:
            batch = events_repo.read(tx, since_id=cursor, limit=_EXPORT_PAGE_SIZE, order="asc")
            if not batch:
                break
            for rec in batch:
                if oldest_stored is None or rec.stored_at < oldest_stored:
                    oldest_stored = rec.stored_at
                if rec.hash is not None:
                    rows.append(event_record_to_dict(rec))
                elif rec.security or event_kinds.is_security(rec.kind):
                    row = event_record_to_dict(rec)     # no hash: fails, unless written before its kind was chained
                    row.pop("prev_hash", None)
                    if rec.kind in event_kinds.LATE_SECURITY_KINDS and int(rec.id) < starts.get(rec.kind, 0):
                        row["prev_hash"] = siem.OUTSIDE_CHAIN
                    rows.append(row)
            new_cursor = max(int(rec.id) for rec in batch)
            if len(batch) < _EXPORT_PAGE_SIZE or new_cursor <= cursor:
                break
            cursor = new_cursor

    checked = list(anchors or [])
    notes: list[str] = []
    broken: list[int] = []      # the event the trail breaks at, to name it
    found: list[dict] = []
    accepted: set[tuple[str, str]] = set()      # (kind, mark) of the entries the word let pass before
    try:
        accepted = {(str(d.get("what")), str(d.get("mark"))) for d in siem.word_records(rows)}
        ok = siem.verify_chain(rows, checked, whole=True, notes=notes, broken=broken)
        if not ok:
            siem.verify_chain(rows, checked, whole=True, breaks=found)
    except Exception as exc:  # noqa: BLE001 - a failure nobody foresaw is an entry with a word, like any other
        mark = trail_word.other_mark(exc)
        found = siem.failing_rows(rows, accepted)
        if ("other", mark) not in accepted:
            found.append(trail_word.entry("other", 1, 0, mark=mark, detail=f"{type(exc).__name__}: {exc}"))
        else:
            notes.append(f"links were not checked, the check fails in a way it does not know ({type(exc).__name__}); "
                         "not explained; accepted by owner's word")
        ok = not found
    chained = [r for r in rows if r.get("entry_hash")]
    newest = max(chained, key=lambda r: int(r["id"])) if chained else None
    if newest is None:
        headed = int(head.chain_id) == 0
    else:
        headed = int(head.chain_id) == int(newest["id"]) and bytes(head.chain_hash).hex() == newest["entry_hash"]
    if not headed:
        after = 0 if newest is None else int(newest["id"])
        found.append(trail_word.entry(
            "head", after + 1, max(int(head.last_id), after), before="" if newest is None else newest["entry_hash"],
            after=bytes(head.chain_hash).hex(), since=None if newest is None else newest.get("at")))
        if not broken and int(head.chain_id):
            broken.append(int(head.chain_id))       # the chain head names an event the trail does not end with

    # each prune recorded while kept events existed has its chained audit.pruned event (verified above when ok), unless
    # retention has since dropped the month that record was stored in
    pruned_events = {
        (str((r.get("data") or {}).get("partition", "")), str((r.get("data") or {}).get("below_id", "")))
        for r in rows if r.get("kind") == "audit.pruned" and r.get("entry_hash")
    }
    unmatched = 0
    for at, part, below in prune_entries:
        month = f"event_y{at.year}m{at.month:02d}"      # the partition the record of this removal went into
        mark = trail_word.mark_of([part, below, at.isoformat()])
        if ((oldest_stored is not None and at < oldest_stored) or (part, str(below)) in pruned_events
                or any(name.endswith(month) and when > at for when, name, _b in prune_entries)
                or ("prune_log", mark) in accepted):
            continue
        unmatched += 1
        found.append(trail_word.entry("prune_log", below + 1, below, mark=mark, since=at.isoformat(),
                                      to=at.isoformat(), detail=f"{part}, removed up to event {below}"))
    if found and not broken:
        broken.append(found[0]["first"])
    ids = [int(r["id"]) for r in rows]
    return AuditVerifyResult(
        start_proven=bool(checked),
        ok=bool(ok) and headed and unmatched == 0,
        count=len(rows),
        first_id=min(ids) if ids else 0,
        last_id=max(ids) if ids else 0,
        anchors=len(checked),
        pruned_below=int(head.pruned_below),
        prune_log_unmatched=unmatched,
        notes=tuple(notes),
        broken_id=0 if not broken else broken[0],
        breaks=tuple(found),
    )


# ---------------------------------------------------------------- LDAP issuer claim (helper / PG)

def _normalize_ldap_issuer(raw_host: str) -> str:
    from ..ldap_auth import server_identity

    raw = (raw_host or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("ldap:") and "://" not in raw:
        raw = f"ldap://{raw[5:]}"
    elif "://" not in raw:
        raw = f"ldap://{raw}"
    return server_identity({"url": raw})


def claim_ldap_accounts(
    old_host: str,
    *,
    actor: dict[str, str] | None = None,
    helper_store: Any | None = None,
) -> list[dict[str, str]]:
    """Re-key LDAP accounts from `old_host` to the currently configured LDAP directory in one PG transaction."""
    from .. import policy
    from ..ldap_auth import server_identity
    from . import get as get_store
    from .repos import users as users_repo

    old_issuer = _normalize_ldap_issuer(old_host)
    if not old_issuer:
        raise AdminOpError("Name the old directory host")
    pol = policy.load_policy()
    new_issuer = server_identity(pol.get("ldap") or {})
    if not new_issuer:
        raise AdminOpError("No LDAP server is configured")
    if old_issuer == new_issuer:
        raise AdminOpError("The old host is the directory configured now")

    act = _default_actor(actor)
    subj = {"type": "hub", "id": "enterprise", "name": "Enterprise"}
    st = helper_store if helper_store is not None else get_store("helper")
    claimed: list[dict[str, str]] = []
    with st.write.helper() as tx:
        claimed_ids = users_repo.claim_ldap_issuer(tx, old_issuer, new_issuer)
        for uid in claimed_ids:
            rec = users_repo.get_by_id(tx, uid)
            uname = rec.username if rec is not None else uid
            claimed.append({"id": uid, "username": uname})
        tx.event(
            "enterprise.sso_changed",
            subj,
            act,
            {"provider": "ldap", "action": f"claimed:{len(claimed)}"},
        )
        for item in claimed:
            tx.event(
                "enterprise.user_changed",
                subj,
                act,
                {"target": item["username"], "action": "ldap_claimed", "role": ""},
            )
    return claimed
