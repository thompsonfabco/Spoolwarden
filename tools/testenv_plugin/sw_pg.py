"""Throwaway PostgreSQL test cluster pytest plugin for Spoolwarden Enterprise storage tests.

Starts one ephemeral PostgreSQL 16-18 cluster per pytest / xdist worker using ``initdb`` in a
private 0700 socket directory (no TCP on Linux, ``fsync=off`` for speed), bootstraps the 11
Enterprise roles from ``enterprise/store/bootstrap.sql``, and builds ``sw_template`` once per
worker via ``enterprise.store.render.build_template_db(conn)``. Each test that writes gets a
fresh database ``t_<n>`` cloned with ``STRATEGY FILE_COPY`` and dropped on teardown (never
``TRUNCATE``). ``SPOOLWARDEN_PG_CLONE_STRATEGY=WAL_LOG`` clones with ``STRATEGY WAL_LOG`` instead (no
checkpoint per clone); any other value fails the clone, so a typo cannot pass for a measurement.
``SPOOLWARDEN_PG_CLONE_AHEAD=N`` (default 0, off) has a background thread of each worker keep N clones
ready, so a test need not wait for its own; each still gets a fresh database of its own, dropped
after it, and the clones no test took are dropped at the worker's teardown (``_CloneQueue``).

``t_<n>`` databases use trust auth, so the (non-root) test process can open every role and
stands in for root there. ``pg_ident_db`` databases (``i_<n>``) use the production ``peer``
login with the production ``pg_ident`` map instead (``cluster.render_pg_ident()``, the kit's
OS user replaced by the test's): the test process holds the service and web roles only, as
the kit server does, so a service-process path that opens the helper's roles fails there.
``pg_web_db`` (``iw_<n>``) and ``pg_hub_db`` (``ih_<n>``) are stricter: the test process holds the
roles of one service account only, the web unit's or the Hub's, so a path that asks for the other
one's role is refused as on an installed machine.

``psycopg`` is imported lazily inside the fixtures only, never at module import time, so runs
that do not request any ``pg_*`` fixture never load the database driver.
"""
from __future__ import annotations

import atexit
from dataclasses import dataclass, replace
import itertools
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from typing import Any, Callable, Iterator, Mapping
import warnings
from xml.sax.saxutils import quoteattr

import pytest
import sw_leftovers

WINDOWS_SKIP_REASON = "Windows: the Enterprise store needs PostgreSQL on Linux"
SUPPORTED_MAJORS = (16, 17, 18)
MIN_MAJOR = 16
MAX_MAJOR = 18
TEMPLATE_DB = "sw_template"

LOGIN_ROLES: tuple[str, ...] = (
    "sw_owner",
    "sw_service_r",
    "sw_service_w",
    "sw_web_r",
    "sw_helper_r",
    "sw_helper_w",
    "sw_backup",
    "sw_inventory_r",
    "sw_inventory_w",
)
RUNTIME_CONNECT_ROLES: tuple[str, ...] = (
    "sw_service_r",
    "sw_service_w",
    "sw_web_r",
    "sw_helper_r",
    "sw_helper_w",
    "sw_backup",
    "sw_inventory_r",
    "sw_inventory_w",
)
NOLOGIN_ROLES: tuple[str, ...] = (
    "sw_views",
    "sw_ctx",
    "sw_mint",
    "sw_api",
)
ALL_ROLES: tuple[str, ...] = LOGIN_ROLES + NOLOGIN_ROLES
PROCESS_NAMES: tuple[str, ...] = ("service", "web", "helper", "owner", "backup")

IDENT_DB_PREFIX = "i_"
IDENT_MAP = "spoolwarden"
# the production pg_ident system users that the test process plays (cluster.py _PG_IDENT_TEXT)
_KIT_OS_USERS = ("filament-kit", "filament-kit-web")
# databases for one service account alone: {database prefix: (pg_ident map, the production system user played)}
_ONE_ACCOUNT_DBS = {"iw_": ("spoolwarden_web", _KIT_OS_USERS[1]), "ih_": ("spoolwarden_hub", _KIT_OS_USERS[0]),
                    "ir_": ("spoolwarden_root", "root")}

CLONE_STRATEGIES = ("FILE_COPY", "WAL_LOG")

_DB_COUNTER = itertools.count(1)
_RO_DB_COUNTER = itertools.count(1)
_IDENT_DB_COUNTER = itertools.count(1)
_QUEUE_DB_COUNTER = itertools.count(1)
# SPOOLWARDEN_PG_CLONE_AHEAD: one queue of databases cloned ahead per worker cluster (id(cluster)), closed in its teardown
_CLONE_QUEUES: dict[int, "_CloneQueue"] = {}
_DLL_DIR_HANDLES: list[object] = []
# the cluster's own commands keep the real subprocess.run: a test that patches it (to fake a hung restart) must not
# reach the fixtures' pg_ctl calls, which run in teardown before monkeypatch undoes the patch
_SUBPROCESS_RUN = subprocess.run
_REGISTERED_DLL_DIRS: set[str] = set()


def _exe(bin_dir: Path, name: str) -> Path:
    if sys.platform.startswith("win"):
        exe = bin_dir / f"{name}.exe"
        if exe.is_file():
            return exe
    return bin_dir / name


def _has_pg_tools(bin_dir: Path) -> bool:
    return all(_exe(bin_dir, tool).is_file() for tool in ("initdb", "pg_ctl", "psql"))


def _parse_pg_major(version_text: str) -> int:
    m = re.search(r"\b(\d+)(?:\.\d+|beta\d+|rc\d+|devel)?\b", version_text)
    if not m:
        raise RuntimeError(f"could not parse PostgreSQL version from: {version_text!r}")
    return int(m.group(1))


def probe_pg_major(bin_dir: Path) -> int:
    initdb = _exe(bin_dir, "initdb")
    try:
        proc = _SUBPROCESS_RUN(
            [str(initdb), "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(f"failed to execute {initdb}: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"{initdb} --version failed ({proc.returncode}): {proc.stderr.strip()}")
    return _parse_pg_major(proc.stdout.strip())


def find_pg_bin(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    pg_root: Path = Path("/usr/lib/postgresql"),
) -> tuple[Path, int] | None:
    """Discover PostgreSQL 16-18 binaries.

    Checks ``SPOOLWARDEN_PG_BIN`` (else the old ``FK_PG_BIN``) first. Returns ``None`` on Windows when it is unset so
    fixtures skip with ``WINDOWS_SKIP_REASON``. On Linux/POSIX, raises ``RuntimeError`` when
    no supported PostgreSQL installation is found.
    """
    environ = os.environ if env is None else env
    plat = sys.platform if platform is None else platform

    override = (environ.get("SPOOLWARDEN_PG_BIN") or environ.get("FK_PG_BIN") or "").strip()
    if override:
        bin_dir = Path(override)
        if not bin_dir.is_dir() or not _has_pg_tools(bin_dir):
            raise RuntimeError(f"SPOOLWARDEN_PG_BIN={override!r} does not contain initdb, pg_ctl and psql")
        major = probe_pg_major(bin_dir)
        if major < MIN_MAJOR:
            raise RuntimeError(f"SPOOLWARDEN_PG_BIN={override!r} is PostgreSQL {major}; version {MIN_MAJOR}+ is required")
        if major > MAX_MAJOR:
            raise RuntimeError(
                f"SPOOLWARDEN_PG_BIN={override!r} is PostgreSQL {major}; supported versions are {MIN_MAJOR}-{MAX_MAJOR}"
            )
        return bin_dir, major

    if plat.startswith("win"):
        return None

    candidates: list[tuple[int, Path]] = []
    if pg_root.is_dir():
        for entry in pg_root.iterdir():
            if not entry.name.isdigit():
                continue
            ver = int(entry.name)
            bin_dir = entry / "bin"
            if MIN_MAJOR <= ver <= MAX_MAJOR and bin_dir.is_dir() and _has_pg_tools(bin_dir):
                candidates.append((ver, bin_dir))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        for _ver, bin_dir in candidates:
            major = probe_pg_major(bin_dir)
            if MIN_MAJOR <= major <= MAX_MAJOR:
                return bin_dir, major

    which_initdb = shutil.which("initdb")
    if which_initdb:
        bin_dir = Path(which_initdb).resolve().parent
        if _has_pg_tools(bin_dir):
            major = probe_pg_major(bin_dir)
            if MIN_MAJOR <= major <= MAX_MAJOR:
                return bin_dir, major

    raise RuntimeError(
        "PostgreSQL 16-18 binaries (initdb, pg_ctl, psql) not found in /usr/lib/postgresql/*/bin or SPOOLWARDEN_PG_BIN. "
        "On Ubuntu/Debian, write 'create_main_cluster = false' to "
        "/etc/postgresql-common/createcluster.d/50-spoolwarden.conf and install: "
        "postgresql-common postgresql-16 postgresql-client-16 libpq5"
    )


def _quote_conninfo(value: str) -> str:
    if value and not any(ch.isspace() or ch in "'\\" for ch in value):
        return value
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _quote_pg_conf(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# _free_port() lets its port go before postgres binds it, so another process can take it in between: a start whose log
# says the bind failed is tried again on a fresh port, this many times in all
_PORT_ATTEMPTS = 5
_BIND_FAILURE = re.compile(r"could not bind|could not create any TCP/IP sockets|Address already in use", re.IGNORECASE)


def _start_on_a_free_port(cluster: "PgCluster", conf_path: Path, timeout: int = 30) -> "PgCluster":
    """Start ``cluster``; when its port was taken before postgres bound it, start again on a fresh one (the new
    port appended to ``conf_path``), up to ``_PORT_ATTEMPTS`` starts, with a warning for each retry. Returns the
    cluster that runs, which carries the port it runs on."""
    for attempt in range(1, _PORT_ATTEMPTS + 1):
        offset = cluster.log_path.stat().st_size if cluster.log_path.is_file() else 0
        try:
            cluster.start(timeout=timeout)
            return cluster
        except RuntimeError:
            this_start = ""
            if cluster.log_path.is_file():
                with cluster.log_path.open("rb") as fh:
                    fh.seek(offset)
                    this_start = fh.read().decode("utf-8", errors="replace")
            if attempt == _PORT_ATTEMPTS or not _BIND_FAILURE.search(this_start):
                raise
            port = _free_port()
            why = next((line.strip() for line in this_start.splitlines() if _BIND_FAILURE.search(line)), "")
            warnings.warn(
                f"sw_pg: the cluster in {cluster.data_dir} could not bind port {cluster.port} (start {attempt} of "
                f"{_PORT_ATTEMPTS}: {why}); starting again on port {port}",
                stacklevel=2,
            )
            with conf_path.open("a", encoding="utf-8") as fh:
                fh.write(f"port = {port}\n")
            cluster = replace(cluster, port=port)
    raise AssertionError("unreachable")


def pg_data_root(slug: str, fallback: Path) -> Path:
    """Folder to hold a throwaway cluster's data directory.

    On Windows initdb's restricted token cannot enter pytest's private basetemp, so the folder is made under
    %TEMP% (inheriting its ACLs); the caller removes it. Elsewhere ``fallback`` is returned unchanged.
    """
    if not sys.platform.startswith("win"):
        return fallback
    slug = re.sub(r"[^A-Za-z0-9_-]", "", slug)[:12] or "w"
    root = Path(tempfile.gettempdir()) / f"fkpg-{slug}-{secrets.token_hex(6)}"
    os.makedirs(root, exist_ok=True)
    return root


def _run_pg_cmd(
    cmd: list[str],
    *,
    run_as: str | None = None,
    timeout: int = 60,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    for var in ("PGHOST", "PGPORT", "PGUSER", "PGDATABASE", "PGPASSWORD", "PGPASSFILE", "PGOPTIONS", "PGSERVICE"):
        env.pop(var, None)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
        "timeout": timeout,
        "env": env,
        "check": False,
    }
    if capture:
        kwargs["capture_output"] = True
        kwargs["text"] = True
    else:
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
    if run_as and not sys.platform.startswith("win"):
        kwargs["user"] = run_as
    proc = _SUBPROCESS_RUN(cmd, **kwargs)
    if check and proc.returncode != 0:
        detail = ((proc.stderr or "") or (proc.stdout or "")).strip()
        raise RuntimeError(f"command {' '.join(cmd)} failed ({proc.returncode}): {detail}")
    return proc


@dataclass(frozen=True)
class PgCluster:
    socket_dir: Path
    port: int
    bin_dir: Path
    major: int
    log_path: Path
    data_dir: Path | None = None
    host: str = ""
    run_as: str | None = None

    @property
    def connect_host(self) -> str:
        return self.host or str(self.socket_dir)

    def conninfo(self, dbname: str = "postgres", user: str = "postgres") -> str:
        parts = [
            f"host={_quote_conninfo(self.connect_host)}",
            f"port={self.port}",
            f"dbname={_quote_conninfo(dbname)}",
            f"user={_quote_conninfo(user)}",
        ]
        return " ".join(parts)

    def is_running(self) -> bool:
        if self.data_dir is None or not self.data_dir.is_dir():
            return False
        proc = _run_pg_cmd(
            [str(_exe(self.bin_dir, "pg_ctl")), "-D", str(self.data_dir), "status"],
            run_as=self.run_as,
            timeout=15,
            check=False,
        )
        return proc.returncode == 0

    def start(self, timeout: int = 30) -> None:
        if self.data_dir is None:
            raise RuntimeError("PgCluster.data_dir is not set")
        # synchronous_commit stays on: without it a commit of the last 0.6 s is lost by `stop()`. With fsync off it costs a
        # write to the system's cache, no wait for the disk.
        opts = (
            f"-p {self.port} "
            "-c fsync=off -c synchronous_commit=on -c full_page_writes=off -c timezone=UTC"
        )
        proc = _run_pg_cmd(
            [
                str(_exe(self.bin_dir, "pg_ctl")),
                "-D",
                str(self.data_dir),
                "-l",
                str(self.log_path),
                "-o",
                opts,
                "-w",
                "-t",
                str(timeout),
                "start",
            ],
            run_as=self.run_as,
            timeout=timeout + 15,
            check=False,
            capture=False,
        )
        if proc.returncode != 0:
            tail = ""
            if self.log_path.is_file():
                tail = self.log_path.read_text(encoding="utf-8", errors="replace")[-4000:].strip()
            raise RuntimeError(f"pg_ctl start failed ({proc.returncode}): {tail}")

    def stop(self, mode: str = "immediate", timeout: int = 15) -> None:
        if self.data_dir is None or not self.data_dir.is_dir():
            return
        _run_pg_cmd(
            [
                str(_exe(self.bin_dir, "pg_ctl")),
                "-D",
                str(self.data_dir),
                "-m",
                mode,
                "-w",
                "-t",
                str(timeout),
                "stop",
            ],
            run_as=self.run_as,
            timeout=timeout + 10,
            check=False,
        )


def _norm_win_path(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _ensure_win_pg_dlls(bin_dir: Path) -> None:
    """Register PostgreSQL DLL directories and PATH entry on Windows without duplicates."""
    if not sys.platform.startswith("win"):
        return
    if hasattr(os, "add_dll_directory"):
        for dll_dir in (bin_dir, bin_dir.parent / "lib"):
            if not dll_dir.is_dir():
                continue
            norm = _norm_win_path(dll_dir)
            if norm in _REGISTERED_DLL_DIRS:
                continue
            _DLL_DIR_HANDLES.append(os.add_dll_directory(str(dll_dir)))
            _REGISTERED_DLL_DIRS.add(norm)
    if bin_dir.is_dir():
        bin_str = str(bin_dir)
        norm_bin = _norm_win_path(bin_str)
        current_path = os.environ.get("PATH", "")
        entries = [entry for entry in current_path.split(os.pathsep) if entry]
        if not any(_norm_win_path(entry) == norm_bin for entry in entries):
            os.environ["PATH"] = f"{bin_str}{os.pathsep}{current_path}" if current_path else bin_str


def _require_pg_and_psycopg() -> tuple[Path, int, Any, Any]:
    try:
        found = find_pg_bin()
    except RuntimeError as exc:
        pytest.fail(str(exc))
    if found is None:
        pytest.skip(WINDOWS_SKIP_REASON)
    bin_dir, major = found
    if sys.platform.startswith("win"):
        _ensure_win_pg_dlls(bin_dir)
    try:
        import psycopg
        from psycopg import sql
    except ImportError as exc:
        pytest.fail(f"psycopg is required for Enterprise PostgreSQL tests: {exc}")
    return bin_dir, major, psycopg, sql


def _import_psycopg() -> tuple[Any, Any]:
    if sys.platform.startswith("win"):
        sw_pg_bin = (os.environ.get("SPOOLWARDEN_PG_BIN") or os.environ.get("FK_PG_BIN") or "").strip()
        if sw_pg_bin:
            _ensure_win_pg_dlls(Path(sw_pg_bin))
    try:
        import psycopg
        from psycopg import sql
    except ImportError as exc:
        pytest.fail(f"psycopg is required for Enterprise PostgreSQL tests: {exc}")
    return psycopg, sql


def render_database_xml(cluster: PgCluster, dbname: str) -> str:
    """Render local-mode ``database.xml`` matching the Enterprise store schema."""
    server_attrs = [
        f"mode={quoteattr('local')}",
        f"cluster={quoteattr('spoolwarden')}",
        f"major={quoteattr(str(cluster.major))}",
        f"socket_dir={quoteattr(str(cluster.socket_dir))}",
        f"port={quoteattr(str(cluster.port))}",
        f"dbname={quoteattr(dbname)}",
    ]
    if cluster.host:
        server_attrs.append(f"host={quoteattr(cluster.host)}")
    roles_attrs = " ".join(
        f"{key}={quoteattr(role)}"
        for key, role in (
            ("service_r", "sw_service_r"),
            ("service_w", "sw_service_w"),
            ("web_r", "sw_web_r"),
            ("helper_r", "sw_helper_r"),
            ("helper_w", "sw_helper_w"),
            ("owner", "sw_owner"),
            ("backup", "sw_backup"),
            ("inventory_r", "sw_inventory_r"),
            ("inventory_w", "sw_inventory_w"),
            ("views", "sw_views"),
            ("ctx", "sw_ctx"),
            ("mint", "sw_mint"),
            ("api", "sw_api"),
        )
    )
    return (
        '<enterprise-database version="1">\n'
        f'  <server {" ".join(server_attrs)}/>\n'
        f"  <roles {roles_attrs}/>\n"
        "</enterprise-database>\n"
    )


def write_database_xml(etc_dir: Path, cluster: PgCluster, dbname: str) -> Path:
    target = etc_dir / "enterprise" / "database.xml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_database_xml(cluster, dbname), encoding="utf-8")
    return target


def _store_package_dir() -> Path:
    import spoolwarden

    return Path(spoolwarden.__file__).resolve().parent / "enterprise" / "store"


def clone_strategy() -> str:
    """``CREATE DATABASE ... STRATEGY`` for the clones: ``SPOOLWARDEN_PG_CLONE_STRATEGY``, ``FILE_COPY`` when unset."""
    value = (os.environ.get("SPOOLWARDEN_PG_CLONE_STRATEGY") or "").strip().upper() or "FILE_COPY"
    if value not in CLONE_STRATEGIES:
        raise ValueError(f"SPOOLWARDEN_PG_CLONE_STRATEGY must be one of {', '.join(CLONE_STRATEGIES)}, not {value!r}")
    return value


def _clone_database(cluster: PgCluster, template_db: str, dbname: str, psycopg: Any, sql: Any) -> None:
    strategy = clone_strategy()
    with psycopg.connect(cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {} STRATEGY {} OWNER sw_owner").format(
                sql.Identifier(dbname),
                sql.Identifier(template_db),
                sql.SQL(strategy),
            )
        )
        conn.execute(sql.SQL("ALTER DATABASE {} SET timezone = 'UTC'").format(sql.Identifier(dbname)))
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(dbname)))
        conn.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(dbname),
                sql.SQL(", ").join(sql.Identifier(r) for r in RUNTIME_CONNECT_ROLES),
            )
        )


def _drop_database(cluster: PgCluster, dbname: str, psycopg: Any, sql: Any) -> None:
    with psycopg.connect(cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))


def clone_ahead_depth() -> int:
    """How many databases a worker clones ahead of its tests: ``SPOOLWARDEN_PG_CLONE_AHEAD``, 0 (off) when unset."""
    raw = (os.environ.get("SPOOLWARDEN_PG_CLONE_AHEAD") or "").strip() or "0"
    if not raw.isdigit():
        raise ValueError(f"SPOOLWARDEN_PG_CLONE_AHEAD must be a whole number of databases, not {raw!r}")
    return int(raw)


class _CloneQueue:
    """Databases ``q_<n>`` cloned from the template ahead of the tests, in a background thread of this worker.

    Each one is handed to one test only, renamed to that test's own ``t_<n>`` / ``i_<n>``, and dropped after the test as any
    other; none is ever handed out twice. The template is not written while tests run, so a clone made during a test is the
    same as one made at its start. A clone that fails (the cluster stopped by a test, for one) is dropped and the thread waits
    for the next test's request; a test that finds the queue empty clones its own, as without the queue. ``close`` (worker
    teardown) stops the thread and drops every database it made that no test took."""

    def __init__(self, cluster: PgCluster, template_db: str, depth: int, psycopg: Any, sql: Any) -> None:
        self._cluster = cluster
        self._template_db = template_db
        self._depth = depth
        self._sql = sql
        # captured now: a test that patches psycopg.connect must not reach this thread, nor see its connections
        self._connect = psycopg.connect
        self._ready: list[str] = []
        self._made: set[str] = set()
        self._cond = threading.Condition()
        self._stopping = False
        self._paused = False
        self._thread = threading.Thread(target=self._fill, name="sw_pg-clone-ahead", daemon=True)
        self._thread.start()

    def _conn(self) -> Any:
        return self._connect(
            self._cluster.conninfo(dbname="postgres", user="postgres"),
            autocommit=True,
            application_name="sw_pg-clone-ahead",
        )

    def _drop(self, dbname: str) -> bool:
        try:
            with self._conn() as conn:
                conn.execute(self._sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(self._sql.Identifier(dbname)))
        except Exception:
            return False
        with self._cond:
            self._made.discard(dbname)
        return True

    def _fill(self) -> None:
        sql = self._sql
        while True:
            with self._cond:
                while not self._stopping and (self._paused or len(self._ready) >= self._depth):
                    self._cond.wait()
                if self._stopping:
                    return
                dbname = f"q_{next(_QUEUE_DB_COUNTER)}"
                self._made.add(dbname)
            ident = sql.Identifier(dbname)
            try:
                with self._conn() as conn:
                    conn.execute(
                        sql.SQL("CREATE DATABASE {} TEMPLATE {} STRATEGY {} OWNER sw_owner").format(
                            ident, sql.Identifier(self._template_db), sql.SQL(clone_strategy())
                        )
                    )
                    conn.execute(sql.SQL("ALTER DATABASE {} SET timezone = 'UTC'").format(ident))
                    conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(ident))
                    conn.execute(
                        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                            ident, sql.SQL(", ").join(sql.Identifier(r) for r in RUNTIME_CONNECT_ROLES)
                        )
                    )
            except Exception:
                self._drop(dbname)
                with self._cond:
                    self._paused = True     # no retry loop against a stopped cluster: the next test's request wakes it
                continue
            with self._cond:
                self._ready.append(dbname)
                self._cond.notify_all()

    def take(self, dbname: str) -> bool:
        """Rename a queued clone to ``dbname``; False when none is ready (the caller clones its own)."""
        with self._cond:
            self._paused = False
            self._cond.notify_all()
            if not self._ready:
                return False
            queued = self._ready.pop(0)
        try:
            with self._conn() as conn:
                conn.execute(
                    self._sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                        self._sql.Identifier(queued), self._sql.Identifier(dbname)
                    )
                )
        except Exception:
            self._drop(queued)
            return False
        with self._cond:
            self._made.discard(queued)
        return True

    def close(self) -> None:
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        self._thread.join(timeout=120)
        if not self._cluster.is_running():
            try:
                self._cluster.start(timeout=30)
            except Exception:
                return          # the cluster's own teardown removes its data folder, these databases with it
        with self._cond:
            left = sorted(self._made)
        for dbname in left:
            self._drop(dbname)


def _clone_for_test(cluster: PgCluster, template_db: str, dbname: str, psycopg: Any, sql: Any) -> None:
    """The test's own fresh ``dbname``: a queued clone renamed when ``SPOOLWARDEN_PG_CLONE_AHEAD`` is on and one is ready, else
    cloned now."""
    depth = clone_ahead_depth()
    queue = _CLONE_QUEUES.get(id(cluster))
    if queue is None and depth > 0:
        queue = _CLONE_QUEUES[id(cluster)] = _CloneQueue(cluster, template_db, depth, psycopg, sql)
    if queue is None or not queue.take(dbname):
        _clone_database(cluster, template_db, dbname, psycopg, sql)


def _close_clone_queue(cluster: PgCluster) -> None:
    queue = _CLONE_QUEUES.pop(id(cluster), None)
    if queue is not None:
        queue.close()


def _os_user() -> str:
    if sys.platform.startswith("win"):
        return ""
    import pwd

    return pwd.getpwuid(os.geteuid()).pw_name


def render_test_pg_ident(os_user: str) -> str:
    """The production ``pg_ident.conf`` with the kit's OS users replaced by ``os_user``; root keeps the helper's,
    the owner's and the backup's roles exactly as installed."""
    from spoolwarden.enterprise.store import cluster as cluster_mod

    out: list[str] = []
    for line in cluster_mod.render_pg_ident().splitlines():
        cols = line.split()
        if len(cols) == 3 and not line.lstrip().startswith("#") and cols[1] in _KIT_OS_USERS:
            line = f"{cols[0]}    {os_user}    {cols[2]}"
        out.append(line)
    for map_name, account in _ONE_ACCOUNT_DBS.values():
        rows = [line.split() for line in cluster_mod.render_pg_ident().splitlines() if not line.startswith("#")]
        out.extend(f"{map_name}    {os_user}    {cols[2]}" for cols in rows if len(cols) == 3 and cols[1] == account)
    return "\n".join(out) + "\n"


def _ident_hba_lines() -> str:
    """pg_hba lines for ``i_<n>``, ``iw_<n>``, ``ih_<n>`` and ``ir_<n>`` databases: peer with their map for every login role,
    nothing else."""
    maps = {IDENT_DB_PREFIX: IDENT_MAP, **{prefix: name for prefix, (name, _) in _ONE_ACCOUNT_DBS.items()}}
    lines: list[str] = []
    for prefix, map_name in maps.items():
        db = f"/^{prefix}[0-9]+$"
        lines.extend(f"local    {db}    {role}    peer map={map_name}\n" for role in LOGIN_ROLES)
        lines.append(f"local    {db}    all    reject\n")
    return "".join(lines)


def _chown_postgres(path: Path) -> None:
    import pwd

    pw = pwd.getpwnam("postgres")
    os.chown(path, pw.pw_uid, pw.pw_gid)


@pytest.fixture(scope="session")
def pg_cluster(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[PgCluster]:
    """Session-scoped throwaway PostgreSQL cluster (one per xdist worker)."""
    bin_dir, major, _, _ = _require_pg_and_psycopg()
    worker = (
        getattr(request.config, "workerinput", {}).get("workerid")
        or os.environ.get("PYTEST_XDIST_WORKER")
        or "master"
    )
    worker_slug = re.sub(r"[^A-Za-z0-9_-]", "", worker)[:12] or "w"
    is_windows = sys.platform.startswith("win")
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    run_as = "postgres" if (is_root and not is_windows) else None

    own_data_root: Path | None = None
    if is_windows:
        # Inherit %TEMP% ACLs so initdb's restricted token can enter data_root and create pgdata.
        data_root = pg_data_root(worker_slug, Path(tempfile.gettempdir()))
        own_data_root = data_root
        socket_dir = data_root
    else:
        # Keep the Unix socket directory short so AF_UNIX sun_path stays well under 108 bytes.
        socket_dir = sw_leftovers.own(tempfile.mkdtemp(prefix=f"fkpg-{worker_slug}-"))
        if is_root:
            # Root's basetemp may not be traversable by the postgres user; use a dedicated root.
            own_data_root = sw_leftovers.own(tempfile.mkdtemp(prefix=f"fkpg-d-{worker_slug}-"))
            data_root = own_data_root
        else:
            data_root = tmp_path_factory.mktemp(f"pgdata-{worker_slug}")

    data_dir = data_root / "pgdata"
    log_path = data_root / "postgres.log"
    port = _free_port()
    host = "127.0.0.1" if is_windows else ""

    if not is_windows:
        os.chmod(socket_dir, 0o700)
        if run_as:
            _chown_postgres(socket_dir)
            _chown_postgres(data_root)
            os.chmod(data_root, 0o700)

    cluster = PgCluster(
        socket_dir=socket_dir,
        port=port,
        bin_dir=bin_dir,
        major=major,
        log_path=log_path,
        data_dir=data_dir,
        host=host,
        run_as=run_as,
    )

    def _cleanup() -> None:
        try:
            cluster.stop(mode="immediate", timeout=10)
        except Exception:
            pass
        shutil.rmtree(socket_dir, ignore_errors=True)
        if own_data_root is not None:
            shutil.rmtree(own_data_root, ignore_errors=True)

    atexit.register(_cleanup)
    try:
        _run_pg_cmd(
            [
                str(_exe(bin_dir, "initdb")),
                "-D",
                str(data_dir),
                "-U",
                "postgres",
                "--auth=trust",
                "--no-sync",
                "-E",
                "UTF8",
                "--locale=C",
            ],
            run_as=run_as,
            timeout=60,
            check=True,
        )

        hba_path = data_dir / "pg_hba.conf"
        if is_windows:
            hba_text = (
                "host    all    all    127.0.0.1/32    trust\n"
                "host    all    all    ::1/128         trust\n"
            )
        else:
            hba_text = "local    all    postgres    trust\n" + _ident_hba_lines() + "local    all    all    trust\n"
            ident_path = data_dir / "pg_ident.conf"
            ident_path.write_text(render_test_pg_ident(_os_user()), encoding="utf-8")
            if run_as:
                _chown_postgres(ident_path)
        hba_path.write_text(hba_text, encoding="utf-8")

        conf_lines = [
            "",
            "# sw_pg throwaway test cluster settings",
            f"port = {port}",
            f"listen_addresses = {_quote_pg_conf('127.0.0.1' if is_windows else '')}",
            "fsync = off",
            "synchronous_commit = on",
            "full_page_writes = off",
            "timezone = 'UTC'",
            "log_timezone = 'UTC'",
            "max_connections = 60",
            "max_locks_per_transaction = 256",
            "superuser_reserved_connections = 3",
            "reserved_connections = 4",
            "log_statement = 'none'",
            "log_parameter_max_length = 0",
            "log_parameter_max_length_on_error = 0",
        ]
        if not is_windows:
            conf_lines.append(f"unix_socket_directories = {_quote_pg_conf(str(socket_dir))}")
        conf_path = data_dir / "postgresql.conf"
        with conf_path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(conf_lines) + "\n")

        if run_as:
            _chown_postgres(hba_path)
            _chown_postgres(conf_path)

        cluster = _start_on_a_free_port(cluster, conf_path, timeout=30)
        yield cluster
    finally:
        atexit.unregister(_cleanup)
        try:
            _close_clone_queue(cluster)
        finally:
            _cleanup()


@pytest.fixture(scope="session")
def pg_template_db(pg_cluster: PgCluster) -> str:
    """Bootstrap the 13 roles and build ``sw_template`` via ``render.build_template_db(conn)``."""
    psycopg, sql = _import_psycopg()
    store_dir = _store_package_dir()
    bootstrap_sql = store_dir / "bootstrap.sql"
    if not bootstrap_sql.is_file():
        pytest.fail(f"missing bootstrap.sql at {bootstrap_sql}")

    _run_pg_cmd(
        [
            str(_exe(pg_cluster.bin_dir, "psql")),
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            pg_cluster.connect_host,
            "-p",
            str(pg_cluster.port),
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-f",
            str(bootstrap_sql),
        ],
        timeout=60,
        check=True,
    )

    with psycopg.connect(pg_cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(TEMPLATE_DB)))
        conn.execute(
            sql.SQL(
                "CREATE DATABASE {} OWNER sw_owner ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0"
            ).format(sql.Identifier(TEMPLATE_DB))
        )
        conn.execute(sql.SQL("ALTER DATABASE {} SET timezone = 'UTC'").format(sql.Identifier(TEMPLATE_DB)))
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(TEMPLATE_DB)))
        conn.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(TEMPLATE_DB),
                sql.SQL(", ").join(sql.Identifier(r) for r in RUNTIME_CONNECT_ROLES),
            )
        )

    from spoolwarden.enterprise.store import remote, render

    # the catalogue grants bootstrap.sql gives the spoolwarden database (the RLS gate refuses a database without them)
    with psycopg.connect(pg_cluster.conninfo(dbname=TEMPLATE_DB, user="postgres"), autocommit=True) as conn:
        conn.execute("\n".join(remote.render_catalog_acl(remote.DEFAULT_ROLES)))

    with psycopg.connect(pg_cluster.conninfo(dbname=TEMPLATE_DB, user="sw_owner"), autocommit=False) as conn:
        render.build_template_db(conn)
        if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            conn.commit()

    return TEMPLATE_DB


@pytest.fixture(scope="function")
def pg_root_db(
    pg_cluster: PgCluster,
    pg_template_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """Per-test database ``ir_<n>`` behind a peer login that plays root: the helper's, the owner's and the backup's
    roles, never the service's or the web unit's."""
    yield from _peer_login_db(pg_cluster, pg_template_db, tmp_path, monkeypatch, "ir_")


@pytest.fixture(scope="function")
def pg_db(
    pg_cluster: PgCluster,
    pg_template_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """Per-test database ``t_<n>`` cloned from ``sw_template`` (``STRATEGY FILE_COPY`` unless ``SPOOLWARDEN_PG_CLONE_STRATEGY``)."""
    psycopg, sql = _import_psycopg()
    dbname = f"t_{next(_DB_COUNTER)}"
    _clone_for_test(pg_cluster, pg_template_db, dbname, psycopg, sql)

    existing_etc = os.environ.get("SPOOLWARDEN_ETC") or os.environ.get("FK_ETC")     # the product's order
    if existing_etc:
        etc_dir = Path(existing_etc)
    else:
        etc_dir = tmp_path / "etc"
        etc_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("FK_ETC", str(etc_dir))
    write_database_xml(etc_dir, pg_cluster, dbname)
    # trust auth hands this process the helper's roles, so here it stands in for root (pg_ident_db does not)
    from spoolwarden.enterprise.auth import helper_client

    monkeypatch.setattr(helper_client, "root_process", lambda: True)

    try:
        yield dbname
    finally:
        store_mod = sys.modules.get("spoolwarden.enterprise.store")
        if store_mod is not None and hasattr(store_mod, "reset_for_tests"):
            try:
                store_mod.reset_for_tests()
            except Exception:
                pass
        if not pg_cluster.is_running():
            pg_cluster.start(timeout=30)
        _drop_database(pg_cluster, dbname, psycopg, sql)


def _peer_login_db(
    pg_cluster: PgCluster,
    pg_template_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> Iterator[str]:
    """One test's database ``<prefix><n>`` behind a peer login, with a ``database.xml`` of its own."""
    if pg_cluster.host:
        pytest.skip("peer login needs the Unix socket (Linux)")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("running as root: root maps to the helper's roles, so the kit server cannot be played")
    psycopg, sql = _import_psycopg()
    dbname = f"{prefix}{next(_IDENT_DB_COUNTER)}"
    _clone_for_test(pg_cluster, pg_template_db, dbname, psycopg, sql)
    etc_dir = tmp_path / "etc-ident"
    etc_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FK_ETC", str(etc_dir))
    write_database_xml(etc_dir, pg_cluster, dbname)
    store_mod = sys.modules.get("spoolwarden.enterprise.store")
    if store_mod is not None and hasattr(store_mod, "reset_for_tests"):
        store_mod.reset_for_tests()
    try:
        yield dbname
    finally:
        store_mod = sys.modules.get("spoolwarden.enterprise.store")
        if store_mod is not None and hasattr(store_mod, "reset_for_tests"):
            try:
                store_mod.reset_for_tests()
            except Exception:
                pass
        if not pg_cluster.is_running():
            pg_cluster.start(timeout=30)
        _drop_database(pg_cluster, dbname, psycopg, sql)


@pytest.fixture(scope="function")
def pg_ident_db(
    pg_cluster: PgCluster,
    pg_template_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """Per-test database ``i_<n>`` behind the production peer login and ``pg_ident`` map: this (non-root) process
    gets the service and web roles only, never the helper's, the owner's or the backup's."""
    yield from _peer_login_db(pg_cluster, pg_template_db, tmp_path, monkeypatch, IDENT_DB_PREFIX)


@pytest.fixture(scope="function")
def pg_web_db(
    pg_cluster: PgCluster,
    pg_template_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """As ``pg_ident_db``, but this process is the web unit's account: ``sw_web_r`` is its only role."""
    yield from _peer_login_db(pg_cluster, pg_template_db, tmp_path, monkeypatch, "iw_")


@pytest.fixture(scope="function")
def pg_hub_db(
    pg_cluster: PgCluster,
    pg_template_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """As ``pg_ident_db``, but this process is the Hub's account: ``sw_service_r`` and ``sw_service_w`` only."""
    yield from _peer_login_db(pg_cluster, pg_template_db, tmp_path, monkeypatch, "ih_")


@pytest.fixture(scope="module")
def pg_ro_db(pg_cluster: PgCluster, pg_template_db: str) -> Iterator[str]:
    """Module-scoped read-only clone of ``sw_template`` for catalogue/grant/RLS read tests."""
    psycopg, sql = _import_psycopg()
    dbname = f"ro_{next(_RO_DB_COUNTER)}"
    _clone_database(pg_cluster, pg_template_db, dbname, psycopg, sql)
    try:
        yield dbname
    finally:
        if not pg_cluster.is_running():
            pg_cluster.start(timeout=30)
        _drop_database(pg_cluster, dbname, psycopg, sql)


@pytest.fixture(scope="function")
def pg_store(pg_db: str) -> Iterator[dict[str, Any]]:
    """Return ``dict[ProcessName, Store]`` wired to ``pg_db``, resetting pools on teardown."""
    from spoolwarden.enterprise import store

    store.reset_for_tests()
    stores: dict[str, Any] = {}
    try:
        for process in PROCESS_NAMES:
            stores[process] = store.get(process)
        yield stores
    finally:
        for handle in stores.values():
            try:
                handle.close()
            except Exception:
                pass
        store.reset_for_tests()


@pytest.fixture(scope="function")
def pg_role_conn(pg_cluster: PgCluster, pg_db: str) -> Iterator[Callable[..., Any]]:
    """Factory opening connections to ``pg_db`` (or ``dbname``) as any of the 13 roles, by role name
    (``sw_helper_w``) or by its database.xml key (``helper_w``)."""
    psycopg, sql = _import_psycopg()
    opened: list[Any] = []
    allowed = set(ALL_ROLES) | {"postgres"}

    def _connect(role_name: str, *, dbname: str | None = None, autocommit: bool = False) -> Any:
        if role_name not in allowed and f"sw_{role_name}" in allowed:
            role_name = f"sw_{role_name}"
        if role_name not in allowed:
            raise ValueError(f"unknown Enterprise PostgreSQL role: {role_name!r}")
        target_db = dbname or pg_db
        if role_name in NOLOGIN_ROLES:
            # sw_owner allows two connections (bootstrap.sql), so the NOLOGIN roles are reached by SET ROLE from
            # the superuser; privilege checks use the set role, not the session user.
            conn = psycopg.connect(pg_cluster.conninfo(dbname=target_db, user="postgres"), autocommit=True)
            try:
                conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role_name)))
                conn.autocommit = autocommit
            except Exception:
                conn.close()
                raise
        else:
            conn = psycopg.connect(
                pg_cluster.conninfo(dbname=target_db, user=role_name),
                autocommit=autocommit,
            )
        opened.append(conn)
        return conn

    try:
        yield _connect
    finally:
        for conn in reversed(opened):
            try:
                conn.close()
            except Exception:
                pass
