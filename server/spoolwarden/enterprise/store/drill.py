"""Automated Enterprise PostgreSQL restore drill (storage revision 5 §11.4).

Creates a throwaway PostgreSQL cluster on a private 0700 Unix socket with TCP
disabled, bootstraps it, runs the exact production ``restore.run(...)`` sequence
against it (reading live security state read-only from the production database),
verifies row counts (allowing never-wider removals), audit chain integrity,
start-up self-check, and five sample RLS reads, and tears down the throwaway
cluster. This module contains no SQL of its own.

A converted Hub (ENTERPRISE_PG) and an archive of that mode take no restore run:
the archive, copied into the drill's folder (opened if sealed), is loaded and proved
against its manifest (counts, digests, artifacts in the dump), the live epoch is
raised, and the throwaway target is never bound.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from defusedxml import ElementTree as SafeET

from ... import moved_store, config, datastore_mode
from ...envnames import env_for_old
from . import cluster, migrate, restore
from .restore import leftovers
from .errors import StoreError
from .types import DrillResult, RestoreResult

log = logging.getLogger(__name__)

_LAST_DRILL_REL = Path("enterprise") / "last-drill.xml"
_PG_CMD_TIMEOUT_S = 120
_PG_START_WAIT_S = 60


def _last_drill_path() -> Path:
    return config.paths().etc / _LAST_DRILL_REL


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_dt(text: str | None) -> datetime:
    if not text:
        return _utc_now()
    s = text.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# Windows applies mode 0o700 as an owner-only ACL, which initdb's restricted token cannot enter; there the folders
# inherit the drill base folder's ACL instead (the chmod calls below are POSIX only as well)
_PRIVATE_DIR_MODE = 0o700 if os.name != "nt" else 0o777

_DRILL_PORT = 5432  # the throwaway cluster's port; it listens on its private socket folder only (POSIX)
_SOCKET_PATH_MAX = 107  # longest socket file path postgres accepts: sockaddr_un.sun_path is 108 bytes with its NUL
_SHORT_SOCKET_ROOTS = (Path("/tmp"), Path("/var/tmp"))  # short roots for the socket folder when the drill's is too long
_SHORT_SOCKET_PREFIX = "swd-"  # name prefix of such a socket folder; mkdtemp adds 8 random characters
_DRILL_DIR_RE = re.compile(r"spoolwarden-drill-[0-9a-f]{16}")  # the only names a drill gives its folder
_DRILL_LOCK_NAME = "drill.lock"  # in the drill's folder: locked while that drill lives, holds an outside socket folder


def _drill_base_dir() -> Path:
    override = env_for_old("FK_DRILL_TMP") or os.environ.get("FK_DRILL_TMP")
    if override:
        base = Path(override)
        base.mkdir(parents=True, exist_ok=True)
        return base
    var_tmp = Path("/var/tmp")
    if var_tmp.is_dir():
        return var_tmp
    return Path(tempfile.gettempdir())


def _socket_file_fits(sock_dir: Path) -> bool:
    """Whether postgres can create its socket file in this folder (the whole path within the Unix socket limit)."""
    return len(os.fsencode(str(sock_dir / f".s.PGSQL.{_DRILL_PORT}"))) <= _SOCKET_PATH_MAX


def _make_socket_dir(drill_dir: Path) -> Path:
    """Create the drill's private socket folder and return it.

    That is ``<drill_dir>/sock`` unless its socket file path would be longer than a Unix socket allows (a long
    SPOOLWARDEN_DRILL_TMP): postgres then cannot listen at all, so the folder is a fresh private ``swd-*`` folder below a
    short root instead, which the drill removes by its exact path afterwards. Windows uses no socket folder.
    """
    own = drill_dir / "sock"
    if os.name == "nt" or _socket_file_fits(own):
        own.mkdir(mode=_PRIVATE_DIR_MODE, parents=True, exist_ok=True)
        return own
    for root in _SHORT_SOCKET_ROOTS:
        if not root.is_dir() or not _socket_file_fits(root / f"{_SHORT_SOCKET_PREFIX}xxxxxxxx"):
            continue
        try:
            return Path(tempfile.mkdtemp(prefix=_SHORT_SOCKET_PREFIX, dir=root))  # 0700, a name nobody chose before
        except OSError:
            log.warning("drill: cannot create a socket folder below %s", root, exc_info=True)
    roots = ", ".join(str(r) for r in _SHORT_SOCKET_ROOTS)
    raise StoreError(
        f"drill socket path below {own} is longer than the {_SOCKET_PATH_MAX}-byte Unix socket limit, and no "
        f"short folder ({roots}) could take it; set SPOOLWARDEN_DRILL_TMP to a shorter folder"
    )


def _postgres_uid_gid() -> tuple[int, int] | None:
    if os.name == "nt":
        return None
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return None
    try:
        import pwd
        pw = pwd.getpwnam("postgres")
        return pw.pw_uid, pw.pw_gid
    except (ImportError, KeyError):
        return None


def _run_pg_cmd(
    argv: list[str],
    *,
    as_postgres: bool,
    label: str,
    input_text: str | None = None,
    capture: bool = True,
) -> None:
    """Run a PostgreSQL tool. ``capture=False`` gives the child no pipes at all: the server ``pg_ctl start`` leaves
    running inherits pg_ctl's handles, so a captured start waits for an end of file that never comes (on Windows
    even past the timeout, which reads the pipes again)."""
    cmd = ["runuser", "-u", "postgres", "--", *argv] if as_postgres else argv
    stdin_kw: dict = {"input": input_text} if input_text is not None else {"stdin": subprocess.DEVNULL}
    out_kw: dict = (
        {"capture_output": True, "text": True}
        if capture
        else {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    )
    try:
        res = subprocess.run(
            cmd,
            **stdin_kw,
            **out_kw,
            close_fds=True,
            timeout=_PG_CMD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoreError(f"drill {label} failed: {exc}") from exc
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip() if capture else ""
        raise StoreError(f"drill {label} exited {res.returncode}" + (f": {err}" if err else ""))


def _hold_drill_lock(drill_dir: Path) -> int | None:
    """Lock this drill's folder for as long as the process lives and return the open lock file (POSIX; else None).

    The file takes its name only once it is locked, so a later drill never finds a living drill's file unlocked."""
    if os.name == "nt":
        return None
    import fcntl

    new = drill_dir / f"{_DRILL_LOCK_NAME}.new"
    fd = os.open(new, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.rename(new, drill_dir / _DRILL_LOCK_NAME)
    return fd


def _server_runs_on(pgdata: Path) -> bool:
    """Whether the process ``postmaster.pid`` names is a server on this data dir (a postmaster works in its data
    dir). A pid another process has since taken is not."""
    try:
        pid = int((pgdata / "postmaster.pid").read_text(encoding="utf-8").split()[0])
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except FileNotFoundError:
        return False
    return Path(cwd) == pgdata.resolve()


def _remove_earlier_drills(base: Path) -> None:
    """Stop and remove what killed drills left below ``base``, ``opened.dump`` (a plain copy) included.

    Only a folder with a drill's name, owned by this user, whose lock file no process holds: anything else is left.
    Without ``/proc`` a server cannot be told from another process, so nothing is touched."""
    if os.name == "nt" or not os.path.isdir("/proc/self"):
        return
    import fcntl

    try:
        found = [path for path in base.iterdir() if _DRILL_DIR_RE.fullmatch(path.name)]
    except OSError:
        log.warning("drill: cannot look for earlier drill folders below %s", base, exc_info=True)
        return
    for drill_dir in found:
        try:
            info = drill_dir.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                continue
            fd = os.open(drill_dir / _DRILL_LOCK_NAME, os.O_RDWR | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _remove_leftover_drill(drill_dir, fd)
        except BlockingIOError:
            pass  # that drill is running
        except (OSError, ValueError, IndexError):
            log.warning("drill: could not remove the earlier drill folder %s", drill_dir, exc_info=True)
        finally:
            os.close(fd)


def _remove_leftover_drill(drill_dir: Path, lock_fd: int) -> None:
    """Stop the server of one dead drill and remove its folders; both stay while that server still runs."""
    pgdata = drill_dir / "pgdata"
    if _server_runs_on(pgdata):
        _stop_throwaway_cluster(pgdata, as_postgres=_postgres_uid_gid() is not None)
        if _server_runs_on(pgdata):
            return
    sock_dir = Path(os.fsdecode(os.read(lock_fd, 4096)))
    if (sock_dir.name.startswith(_SHORT_SOCKET_PREFIX) and sock_dir.parent in _SHORT_SOCKET_ROOTS
            and not sock_dir.is_symlink() and sock_dir.is_dir()):
        _remove_drill_dir(sock_dir)
    _remove_drill_dir(drill_dir)


def _result_records():
    return moved_store.forms().Records("ops.drill_result", ("singleton",), json_columns=("removed_by_never_wider",))


def _save_last_result(result: DrillResult) -> None:
    if moved_store.in_database("E13a"):
        try:
            with moved_store.write() as tx:
                _result_records().put(tx, {
                    "singleton": True, "ok": result.ok, "at": result.at, "duration_s": result.duration_s,
                    "failures_in_a_row": result.failures_in_a_row, "reason": result.reason,
                    "removed_by_never_wider": dict(result.removed_by_never_wider)})
        except OSError:
            log.warning("drill: could not persist last drill result", exc_info=True)
        return
    path = _last_drill_path()
    el = ET.Element(
        "enterprise-drill",
        version="1",
        ok="true" if result.ok else "false",
        at=_utc_iso(result.at),
        duration_s=f"{result.duration_s:.3f}",
        failures_in_a_row=str(result.failures_in_a_row),
        reason=result.reason,
    )
    rem = ET.SubElement(el, "removed-by-never-wider")
    for tbl, cnt in sorted(result.removed_by_never_wider.items()):
        ET.SubElement(rem, "table", name=tbl, count=str(cnt))
    ET.indent(el)
    blob = ET.tostring(el, encoding="utf-8", xml_declaration=True) + b"\n"
    try:
        datastore_mode.guard_store("E13a", path)
        restore._atomic_write_bytes(path, blob, 0o640, group_kit=True)
    except OSError:
        log.warning("drill: could not persist last drill result to %s", path, exc_info=True)


def last_result() -> DrillResult | None:
    """Return the most recently persisted ``DrillResult``, or ``None`` if no drill has run."""
    if moved_store.in_database("E13a"):
        try:
            with moved_store.read() as tx:
                row = _result_records().get(tx, True)
        except OSError:
            return None
        return None if row is None else DrillResult(
            ok=row["ok"], at=row["at"], duration_s=row["duration_s"] or 0.0,
            failures_in_a_row=row["failures_in_a_row"], reason=row["reason"] or "",
            removed_by_never_wider=dict(row["removed_by_never_wider"] or {}))
    path = _last_drill_path()
    try:
        datastore_mode.guard_store("E13a", path)
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        el = SafeET.fromstring(raw)
    except Exception:  # noqa: BLE001
        return None
    if el.tag != "enterprise-drill":
        return None
    removed: dict[str, int] = {}
    for item in el.iterfind("removed-by-never-wider/table"):
        name = item.get("name") or ""
        if name:
            removed[name] = int(item.get("count") or "0")
    return DrillResult(
        ok=(el.get("ok") or "false").lower() == "true",
        at=_parse_dt(el.get("at")),
        duration_s=float(el.get("duration_s") or "0.0"),
        failures_in_a_row=int(el.get("failures_in_a_row") or "0"),
        removed_by_never_wider=removed,
        reason=el.get("reason") or "",
    )


def _loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _bootstrap_throwaway_cluster(
    drill_dir: Path, sock_dir: Path | None = None, *, run_id: str = ""
) -> tuple[Path, str, int, bool]:
    """Initialize, start, and bootstrap a private throwaway PostgreSQL cluster.

    ``sock_dir`` is the private socket folder from ``_make_socket_dir`` (``<drill_dir>/sock`` when not given).
    The server is started with ``run_id`` (a fresh one when not given), and the bootstrap writes nothing to a server
    that does not hold it.
    Returns ``(pgdata, host, port, as_postgres)``: ``host`` is the private socket folder, or on Windows (no Unix
    socket folder, as in ``conninfo._local_host``) 127.0.0.1 on a free port.
    """
    pgdata = drill_dir / "pgdata"
    run_id = run_id or secrets.token_hex(16)
    if sock_dir is None:
        sock_dir = drill_dir / "sock"
    pg_log = drill_dir / "postgres.log"
    sock_dir.mkdir(mode=_PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    pgdata.mkdir(mode=_PRIVATE_DIR_MODE, parents=True, exist_ok=True)

    pg_ids = _postgres_uid_gid()
    as_postgres = pg_ids is not None
    if os.name != "nt":
        os.chmod(drill_dir, 0o711 if as_postgres else 0o700)
        os.chmod(sock_dir, 0o700)
        os.chmod(pgdata, 0o700)
        if pg_ids is not None:
            uid, gid = pg_ids
            os.chown(sock_dir, uid, gid)
            os.chown(pgdata, uid, gid)
            # postgres cannot create a file in this folder (root's, 0711), so its log is made for it
            pg_log.touch(mode=0o600)
            os.chown(pg_log, uid, gid)

    initdb_bin = restore.find_pg_binary("initdb")
    pg_ctl_bin = restore.find_pg_binary("pg_ctl")
    psql_bin = restore.find_pg_binary("psql")
    bootstrap_sql = Path(__file__).with_name("bootstrap.sql")
    if not bootstrap_sql.is_file():
        raise StoreError(f"bootstrap.sql not found at {bootstrap_sql}")

    _run_pg_cmd(
        [
            str(initdb_bin),
            "-D", str(pgdata),
            "-U", "postgres",
            "--auth=trust",
            "--no-sync",
            "-E", "UTF8",
            "--locale=C",
        ],
        as_postgres=as_postgres,
        label="initdb",
    )

    if os.name == "nt":
        # pg_ctl starts postgres through cmd.exe, which keeps the quotes of listen_addresses='' (postgres then
        # cannot open the address "''" and stops)
        host = "127.0.0.1"
        port = _loopback_port()
        listen = f"-c listen_addresses={host} "
    else:
        host = str(sock_dir)
        port = _DRILL_PORT
        listen = f"-c listen_addresses='' -c unix_socket_directories={sock_dir} "
    opts = (
        listen
        + f"-c port={port} "
        f"-c {restore.DRILL_RUN_SETTING}={run_id} "
        f"-c max_locks_per_transaction={cluster.MIN_LOCKS_PER_TRANSACTION} "  # restore.run refuses fewer
        f"-c fsync=off "
        f"-c synchronous_commit=off "
        f"-c full_page_writes=off "
        f"-c timezone=UTC"
    )
    try:
        try:
            # no pipes: the server pg_ctl leaves running would hold them open; its output goes to pg_log
            _run_pg_cmd(
                [
                    str(pg_ctl_bin), "-D", str(pgdata), "-l", str(pg_log), "-o", opts,
                    "-w", "-t", str(_PG_START_WAIT_S), "start",
                ],
                as_postgres=as_postgres,
                label="pg_ctl start",
                capture=False,
            )
        except StoreError as exc:
            try:
                tail = pg_log.read_text(encoding="utf-8", errors="replace")[-2000:].strip()
            except OSError:
                tail = ""
            if not tail:
                raise
            raise StoreError(f"{exc}\n{tail}") from exc

        # fed on stdin: postgres never has to read a file below the folder the kit was installed from
        _run_pg_cmd(
            [
                str(psql_bin),
                "-h", host,
                "-p", str(port),
                "-U", "postgres",
                "-d", "postgres",
                "-X",
                "-v", "ON_ERROR_STOP=1",
                "-f", "-",
            ],
            as_postgres=as_postgres,
            label="bootstrap",
            input_text=restore.drill_identity_guard(run_id) + migrate._substitute_custom_roles(
                bootstrap_sql.read_text(encoding="utf-8"), migrate._configured_roles()),
        )
    except BaseException:
        # a start that failed, timed out or was interrupted may still have left a server on this data dir
        _stop_throwaway_cluster(pgdata, as_postgres=as_postgres)
        raise
    return pgdata, host, port, as_postgres


def _stop_throwaway_cluster(pgdata: Path, *, as_postgres: bool) -> None:
    """Stop the server running on this drill's own data dir, if one runs there (never another cluster)."""
    if not (pgdata / "postmaster.pid").exists():
        return
    try:
        pg_ctl_bin = restore.find_pg_binary("pg_ctl")
    except StoreError:
        log.warning("drill: pg_ctl not found; the throwaway cluster on %s may still run", pgdata)
        return
    cmd = [str(pg_ctl_bin), "-D", str(pgdata), "-m", "immediate", "-w", "-t", "30", "stop"]
    if as_postgres:
        cmd = ["runuser", "-u", "postgres", "--", *cmd]
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            timeout=45,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        log.warning("drill: could not stop the throwaway cluster on %s", pgdata, exc_info=True)
        return
    if res.returncode != 0 and (pgdata / "postmaster.pid").exists():
        log.warning("drill: pg_ctl stop exited %s; the throwaway cluster on %s may still run", res.returncode, pgdata)


def _remove_drill_dir(drill_dir: Path) -> None:
    """Remove this drill's own folder, by its exact path."""
    shutil.rmtree(drill_dir, ignore_errors=True)
    if drill_dir.exists():
        log.warning("drill: could not remove the throwaway folder %s", drill_dir)


def run_drill(*, dump_path: Path | None = None) -> DrillResult:
    """Run an end-to-end restore drill on a throwaway cluster via ``restore.run(...)``."""
    return _drill(dump_path)[0]


def never_wider_preview(
    dump_path: Path,
    *,
    live_state_xml: Path | None = None,
    resuming: bool = False,
) -> tuple[DrillResult, tuple[str, ...]]:
    """The drill on `dump_path` and the rows the never-wider rules removed in it: what `enterprise db restore
    --allow-wider` may bring back (revision 5 §11.5). The drill is recorded as any other. A failed drill gives no
    list (the caller refuses then). `resuming`: the preview of an unfinished restore, on its saved dump, against
    the live state its resume applies (`live_state_xml`, or the untouched live database when None)."""
    result, rows, _sha = never_wider_preview_pinned(dump_path, live_state_xml=live_state_xml, resuming=resuming)
    return result, rows


def never_wider_preview_pinned(
    dump_path: Path,
    *,
    live_state_xml: Path | None = None,
    resuming: bool = False,
) -> tuple[DrillResult, tuple[str, ...], str]:
    """`never_wider_preview` and the sha256 of the dump it drilled (`restore.dump_sha256`): the drill refuses any
    other content, and the caller passes it to `restore.run(expect_sha256=)` so the restore is of the dump the
    operator saw listed."""
    sha = restore.dump_sha256(Path(dump_path))
    result, restored = _drill(dump_path, live_state_xml=live_state_xml, check_pending=not resuming,
                              expect_sha256=sha, preview=True)
    if not result.ok or restored is None:
        return result, (), sha
    return result, _wider_rows(result, restored), sha


def _wider_rows(result: DrillResult, restored: RestoreResult) -> tuple[str, ...]:
    """The preview's rows: what the never-wider rules changed in the drill, which --allow-wider would bring back."""
    rows: list[str] = []
    for item in restored.removed_accounts:
        if item.startswith("disabled:"):
            rows.append(f"account {item[len('disabled:'):]} (disabled since the backup)")
        else:
            rows.append(f"account {item} (deleted since the backup)")
    for item in restored.role_changes:
        if item.startswith("builtin_role_reset:"):
            rows.append(f"built-in role {item[len('builtin_role_reset:'):]}: the backup holds other rights for it "
                        "(this Hub's shipped rights are kept, with --allow-wider too)")
        elif "->" in item and not item.startswith("role_"):
            rows.append(f"account role {item} (changed since the backup)")
    # rows in both whose secrets changed since the backup: --allow-wider puts the backup's back
    for item in restored.kept_live_keys:
        if item.startswith("removed_sa:"):
            rows.append(f"service account {item[len('removed_sa:'):]} (deleted since the backup)")
        elif item.startswith("sa_key_carried:"):
            rows.append(f"service account {item[len('sa_key_carried:'):]}: its key from the backup (rotated since)")
        elif item.startswith("sa_cidrs_carried:"):
            rows.append(f"service account {item[len('sa_cidrs_carried:'):]}: its address limits from the backup "
                        "(changed since)")
        elif item.startswith("sa_disabled_carried:"):
            rows.append(f"service account {item[len('sa_disabled_carried:'):]} (disabled since the backup)")
        elif item.startswith("sa_expiry_carried:"):
            rows.append(f"service account {item[len('sa_expiry_carried:'):]}: its expiry from the backup "
                        "(changed or expired since)")
        elif item.startswith("sa_role_carried:"):
            rows.append(f"service account role {item[len('sa_role_carried:'):]} (changed since the backup)")
        elif item.startswith("sa_owner_carried:"):
            rows.append(f"service account {item[len('sa_owner_carried:'):]}: its owner from the backup "
                        "(changed since)")
        elif item.startswith("sa_owner_missing:"):
            rows.append(f"service account {item[len('sa_owner_missing:'):]}: its owner is not in the backup "
                        "(kept off without --allow-wider)")
        elif item.startswith("credentials_carried:"):
            rows.append(f"account {item[len('credentials_carried:'):]}: its password and factors from the backup "
                        "(changed or revoked since)")
        elif item.startswith("account_carried:"):
            rows.append(f"account {item[len('account_carried:'):]}: its name, sign-in source or must-change flag "
                        "from the backup (changed since)")
    for tbl, cnt in sorted(result.removed_by_never_wider.items()):
        rows.append(f"{tbl}: {cnt} row(s)")
    return tuple(rows)


def _drill(
    dump_path: Path | None,
    *,
    live_state_xml: Path | None = None,
    check_pending: bool = True,
    expect_sha256: str | None = None,
    preview: bool = False,
) -> tuple[DrillResult, RestoreResult | None]:
    started = time.monotonic()
    now = _utc_now()
    prev = last_result()     # the table once PostgreSQL owns the store, else the result file
    prev_failures = prev.failures_in_a_row if prev is not None else 0

    base = _drill_base_dir()
    _remove_earlier_drills(base)
    with leftovers.keeping(dump_path):
        leftovers.remove()          # a killed restore's opened backup
    drill_dir = base / f"spoolwarden-drill-{secrets.token_hex(8)}"
    drill_dir.mkdir(mode=_PRIVATE_DIR_MODE, parents=True, exist_ok=False)

    # known before the start, so a start that fails or is interrupted is still stopped below
    pgdata = drill_dir / "pgdata"
    as_postgres = _postgres_uid_gid() is not None
    sock_dir: Path | None = None  # set once created; removed below when it lies outside drill_dir
    removed_by_never_wider: dict[str, int] = {}
    restored: RestoreResult | None = None
    live_conninfo: str | None = None
    record = True  # False for a refused preview: no archive was tested
    lock_fd: int | None = None  # held until the folder is gone, so no other drill takes it for a leftover
    try:
        lock_fd = _hold_drill_lock(drill_dir)
        live_conninfo = restore.default_live_conninfo("backup")
        # never on a half-restored database: the host marker or the database row (either one) means one is unfinished
        if check_pending and (
            restore.pending_marker() is not None or restore._restore_pending_row_state(live_conninfo) is True
        ):
            raise StoreError("a restore has not finished; no drill runs now")

        if dump_path is None:
            actual_dump = drill_dir / "drill.dump"
            manifest = restore.dump_to_file(actual_dump)
        else:
            actual_dump = Path(dump_path)
            if not actual_dump.is_file():
                raise StoreError(f"drill dump file not found: {actual_dump}")
            sidecar = restore.manifest_sidecar_path(actual_dump)
            if not sidecar.is_file():
                raise StoreError(f"drill dump manifest sidecar not found: {sidecar}")
            manifest = restore.read_dump_manifest(sidecar)

        converted = datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG  # this Hub moved to PostgreSQL
        bound = converted and manifest.mode == datastore_mode.ENTERPRISE_PG  # loaded and proved, no restore run
        if converted and preview:
            record = False
        if converted and not bound:
            raise StoreError("this archive is from before the move to PostgreSQL: it cannot be drilled on the "
                             "converted Hub. The next backup can be tested.")
        if bound and preview:
            raise StoreError("a converted Hub's archive has no never-wider preview: no restore of it applies one")

        sock_dir = _make_socket_dir(drill_dir)
        if lock_fd is not None and sock_dir.parent != drill_dir:
            os.write(lock_fd, os.fsencode(sock_dir))  # a later drill removes it too, should this one be killed
        run_id = secrets.token_hex(16)  # this run's identity, which only its own cluster is started with
        pgdata, host, port, as_postgres = _bootstrap_throwaway_cluster(drill_dir, sock_dir, run_id=run_id)
        target_conninfo = restore.make_conninfo(
            host=host,
            port=port,
            dbname="spoolwarden",
            user=migrate._configured_roles()["owner"],
            application_name="spoolwarden-drill",
        )
        drill_marker = drill_dir / "restore-pending.xml"
        drill_work = drill_dir / "restore-work"
        restore.verify_drill_identity(target_conninfo, run_id)  # before the load or the restore writes anything

        if bound:
            admin_conninfo = restore.make_conninfo(
                host=host,
                port=port,
                dbname="spoolwarden",
                user="postgres",
                application_name="spoolwarden-drill",
            )
            drill_work.mkdir(mode=_PRIVATE_DIR_MODE)
            opened = drill_work / "opened.dump"  # the load and the artifact check read this, not the operator's file
            restore.pg_dump_restore._copy_dump_in(actual_dump, opened)
            restore.verify_drill_archive(admin_conninfo, opened, manifest, drill_work, run_id=run_id)
        else:
            res = restore.run(
                actual_dump,
                allow_wider=False,
                resume=False,
                abandon=False,
                target_conninfo=target_conninfo,
                live_conninfo=live_conninfo,
                marker_path=drill_marker,
                work_dir=drill_work,
                live_state_xml=live_state_xml,
                expect_sha256=expect_sha256,
            )
            if not res.ok:
                raise StoreError(f"drill restore did not succeed: {res.details}")
            restored = res
            removed_by_never_wider = restore.verify_drill_counts(target_conninfo, manifest, res)

        restore.verify_drill_audit_chain(target_conninfo)
        restore.verify_drill_self_check(target_conninfo)
        rls_passed = restore.verify_drill_rls_samples(target_conninfo, restore_event=not bound)
        if rls_passed < 5:
            raise StoreError(f"drill RLS sample checks incomplete ({rls_passed}/5)")
        if bound and dump_path is not None:
            from . import datastore_epoch

            try:
                datastore_epoch.record_epoch(required=True)  # the live epoch only; a dump the drill takes raises it
            except StoreError as exc:
                cause = exc.__cause__ or exc  # without record_epoch's own text, which is about a dump not made
                raise StoreError("the drill passed, but the live epoch could not be raised and recorded "
                                 f"({type(cause).__name__}: {cause})") from exc

        duration_s = time.monotonic() - started
        result = DrillResult(
            ok=True,
            at=now,
            duration_s=duration_s,
            failures_in_a_row=0,
            removed_by_never_wider=removed_by_never_wider,
            reason="the live datastore epoch was raised" if bound else "",
        )
    except datastore_mode.DatastoreRefused:
        raise
    except Exception as exc:  # noqa: BLE001
        duration_s = time.monotonic() - started
        result = DrillResult(
            ok=False,
            at=now,
            duration_s=duration_s,
            failures_in_a_row=prev_failures + 1 if record else prev_failures,
            removed_by_never_wider=removed_by_never_wider,
            reason=str(exc) or type(exc).__name__,
        )
    finally:
        _stop_throwaway_cluster(pgdata, as_postgres=as_postgres)
        if sock_dir is not None and sock_dir.parent != drill_dir:
            _remove_drill_dir(sock_dir)
        _remove_drill_dir(drill_dir)
        if lock_fd is not None:
            os.close(lock_fd)

    if not record:
        return result, restored
    # Recheck after the potentially long restore and throwaway cluster shutdown.
    _save_last_result(result)
    restore.record_drill_event(
        ok=result.ok,
        duration_s=result.duration_s,
        failures_in_a_row=result.failures_in_a_row,
        removed_by_never_wider=result.removed_by_never_wider,
        reason=result.reason,
    )
    return result, restored
