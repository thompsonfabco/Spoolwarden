"""Local PostgreSQL cluster provisioning, configuration drift checks, and lifecycle (design §7.1–§7.4, §7.6).

Manages the dedicated local cluster `spoolwarden` without touching any other PostgreSQL cluster on the host.
Configuration is rendered from one table (`CLUSTER_CONFIG_TABLE`, future tuning-profile hook) with `wal_level = replica`
(future PITR/replica hook) and no `unix_socket_group` (socket group comes from the setgid folder `/run/spoolwarden-db`).
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import shutil
import stat
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

from ... import backup_io, config, nofollow, perms, pg_release, safe_fs
from .types import ClusterInfo

CLUSTER_NAME = "spoolwarden"
DATABASE_NAME = "spoolwarden"
DB_GROUP = "spoolwarden-db"
SOCKET_DIR = Path("/run/spoolwarden-db")
TMPFILES_PATH = Path("/etc/tmpfiles.d/spoolwarden-db.conf")
TMPFILES_TEXT = "d /run/spoolwarden-db 2750 postgres spoolwarden-db -\n"
CREATECLUSTER_CONF = Path("/etc/postgresql-common/createcluster.d/50-spoolwarden.conf")
CREATECLUSTER_TEXT = "create_main_cluster = false\n"
CONF_DROPIN_NAME = "50-spoolwarden.conf"
MARKER_NAME = ".fk-installed"
START_CONF_NAME = "start.conf"  # postgresql-common's per-cluster boot switch: `auto` starts with postgresql.service
# start.conf as root writes it: `auto` while Enterprise is on, `manual` (systemctl still starts it) while it is off
START_CONF_TEXT = ("# Automatic startup configuration, set by Spoolwarden: auto while Enterprise is on,\n"
                   "# manual while it is off (postgresql@<major>-spoolwarden.service still starts it).\n"
                   "# See pg_createcluster(1).\n\n{mode}\n")
BOOTSTRAP_SQL = Path(__file__).with_name("bootstrap.sql")

SUPPORTED_MAJORS = pg_release.SUPPORTED_MAJORS  # the versions a Hub runs on

DEFAULT_ROLES: dict[str, str] = {    # role key -> role name of the local cluster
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

LOCKS_SETTING = "max_locks_per_transaction"  # read at a server start only
MIN_LOCKS_PER_TRANSACTION = 256  # what a restore needs: it rebuilds every table in one transaction


def _without_locks_line(data: bytes) -> bytes:
    """`data` without its lock-limit line: what is left decides whether a changed cluster file needs a restart now."""
    return b"".join(line for line in data.splitlines(keepends=True) if not line.startswith(LOCKS_SETTING.encode() + b" "))


# Single configuration table for conf.d/50-spoolwarden.conf (design §7.1).
# unix_socket_group is deliberately omitted: the group comes from the setgid socket folder (/run/spoolwarden-db 2750).
CLUSTER_CONFIG_TABLE: tuple[tuple[str, str], ...] = (
    ("listen_addresses", "''"),
    ("unix_socket_directories", "'/run/spoolwarden-db'"),
    ("unix_socket_permissions", "0770"),
    ("max_connections", "60"),
    (LOCKS_SETTING, str(MIN_LOCKS_PER_TRANSACTION)),  # a restore rebuilds every table in one transaction
    ("superuser_reserved_connections", "3"),
    ("reserved_connections", "4"),
    ("password_encryption", "'scram-sha-256'"),
    ("ssl", "off"),
    ("wal_level", "replica"),
    ("max_wal_senders", "0"),
    ("max_replication_slots", "0"),
    ("archive_mode", "off"),
    ("shared_buffers", "'32MB'"),
    ("work_mem", "'2MB'"),
    ("maintenance_work_mem", "'16MB'"),
    ("effective_cache_size", "'128MB'"),
    ("max_wal_size", "'256MB'"),
    ("temp_file_limit", "'256MB'"),
    ("jit", "off"),
    ("shared_preload_libraries", "''"),
    ("timezone", "'UTC'"),
    ("log_timezone", "'UTC'"),
    ("log_connections", "on"),
    ("log_disconnections", "on"),
    ("log_statement", "'none'"),
    ("log_min_duration_statement", "-1"),
    ("log_parameter_max_length", "0"),
    ("log_parameter_max_length_on_error", "0"),
    ("log_line_prefix", "'%m [%p] %q%u@%d '"),
    ("autovacuum_naptime", "'30s'"),
)
# Settings a PostgreSQL major only knows from a release on: (name, value, first major). max_notify_queue_pages bounds
# the LISTEN/NOTIFY queue on disk (8 GB by default) to 8 MB: NOTIFY needs no privilege, the kit never uses it, and a
# login role could otherwise fill the disk with it. PostgreSQL 16 has no such bound.
CLUSTER_CONFIG_SINCE: tuple[tuple[str, str, int], ...] = (
    ("max_notify_queue_pages", "1024", 17),
)

_PG_HBA_TEXT = (    # the whole managed pg_hba.conf
    "# Managed by Spoolwarden (modules apply); local edits are overwritten and audited.\n"
    "# TYPE  DATABASE      USER          ADDRESS     METHOD\n"
    "local   spoolwarden   sw_service_r              peer map=spoolwarden\n"
    "local   spoolwarden   sw_service_w              peer map=spoolwarden\n"
    "local   spoolwarden   sw_web_r                  peer map=spoolwarden\n"
    "local   spoolwarden   sw_helper_r               peer map=spoolwarden\n"
    "local   spoolwarden   sw_helper_w               peer map=spoolwarden\n"
    "local   spoolwarden   sw_owner                  peer map=spoolwarden\n"
    "local   spoolwarden   sw_backup                 peer map=spoolwarden\n"
    "local   spoolwarden   sw_inventory_r            peer map=spoolwarden\n"
    "local   spoolwarden   sw_inventory_w            peer map=spoolwarden\n"
    "local   all           postgres                  peer\n"
    "local   all           all                       reject\n"
    "host    all           all           0.0.0.0/0   reject\n"
    "host    all           all           ::/0        reject\n"
)

_PG_IDENT_TEXT = (    # the whole managed pg_ident.conf
    "# Managed by Spoolwarden (modules apply); local edits are overwritten and audited.\n"
    "# MAPNAME      SYSTEM-USERNAME     PG-USERNAME\n"
    "spoolwarden    filament-kit        sw_service_r\n"
    "spoolwarden    filament-kit        sw_service_w\n"
    "spoolwarden    filament-kit-web    sw_web_r\n"
    "spoolwarden    root                sw_helper_r\n"
    "spoolwarden    root                sw_helper_w\n"
    "spoolwarden    root                sw_owner\n"
    "spoolwarden    root                sw_backup\n"
    "spoolwarden    spoolwarden-inventory sw_inventory_r\n"
    "spoolwarden    spoolwarden-inventory sw_inventory_w\n"
)

# SHA-256 of each managed text an earlier release wrote. Such a file is an upgrade, not drift; any other difference is.
_EARLIER_RELEASE_SHA256: dict[str, frozenset[str]] = {
    "pg_hba.conf": frozenset({"84da5786245473e3cefe8f99c4917c441e0c4a0194f5433a4f17fcbf350b0cbd"}),
    "pg_ident.conf": frozenset({"613bae3afb003a491417c4de54dbf59c92b46993406a6ffbb7a4e4bdd95e7b62"}),
}


class ClusterError(RuntimeError):
    """A local PostgreSQL cluster operation failed."""


def _under(root: Path, path: Path | str) -> Path:
    return Path(root) / Path(path).as_posix().lstrip("/\\")


def _require_local_pg_prereqs() -> None:
    """Verify postgres user and PostgreSQL tools exist before mutating host groups or tmpfiles."""
    def wanted() -> str:    # what the sentences below ask for
        return ", ".join(pg_release.packages(pg_release.package_major()))

    try:
        import pwd

        pwd.getpwnam("postgres")
    except (ImportError, KeyError) as exc:
        raise ClusterError(
            f"system user 'postgres' is missing; install required packages: {wanted()}"
        ) from exc
    missing = [tool for tool in ("pg_createcluster", "pg_lsclusters", "psql") if shutil.which(tool) is None]
    if missing:
        raise ClusterError(
            f"missing PostgreSQL tool(s) {', '.join(missing)}; install required packages: {wanted()}"
        )


def _default_run(cmd: list[str], *, check: bool = True, capture: bool = False,
                 input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    if input_text is not None:
        return subprocess.run(
            cmd,
            check=check,
            input=input_text,
            capture_output=capture,
            text=True,
            env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"),
        )
    return subprocess.run(
        cmd,
        check=check,
        stdin=subprocess.DEVNULL,
        capture_output=capture,
        text=True,
        env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"),
    )


def _call_run(
    run: Callable[..., Any] | None,
    cmd: list[str],
    *,
    check: bool = True,
    capture: bool = False,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str] | Any:
    if run is None:
        return _default_run(cmd, check=check, capture=capture, input_text=input_text)
    # No fallback to `run(cmd)`: a runner that cannot capture output or take input would answer "no cluster" and send
    # no SQL without a word, so its TypeError is the error (apply's run_checked takes these keywords).
    if input_text is not None:
        return run(cmd, check=check, capture_output=capture, text=True, input=input_text)
    return run(cmd, check=check, capture_output=capture, text=True)


def render_cluster_conf(socket_dir: Path | str = SOCKET_DIR, *, major: int | None = None) -> str:
    """Render conf.d/50-spoolwarden.conf from CLUSTER_CONFIG_TABLE, and the CLUSTER_CONFIG_SINCE settings `major`
    knows (all of them when `major` is None)."""
    sock_str = Path(socket_dir).as_posix()
    lines = ["# Managed by Spoolwarden (modules apply); local edits are overwritten and audited."]
    for key, value in CLUSTER_CONFIG_TABLE:
        if key == "unix_socket_directories":
            safe_sock = sock_str.replace("'", "''")
            lines.append(f"{key} = '{safe_sock}'")
        else:
            lines.append(f"{key} = {value}")
    for key, value, since in CLUSTER_CONFIG_SINCE:
        if major is None or int(major) >= since:
            lines.append(f"{key} = {value}")
    return "\n".join(lines) + "\n"


def render_pg_hba() -> str:
    """Return the exact managed pg_hba.conf text."""
    return _PG_HBA_TEXT


def render_pg_ident() -> str:
    """Return the exact managed pg_ident.conf text."""
    return _PG_IDENT_TEXT


def cluster_unit(major: int, name: str = CLUSTER_NAME) -> str:
    """Return the systemd template unit for the local PostgreSQL cluster."""
    return f"postgresql@{major}-{name}.service"


def cluster_etc_dir(major: int, *, root: Path = Path("/"), name: str = CLUSTER_NAME) -> Path:
    return _under(root, f"/etc/postgresql/{major}/{name}")


def marker_path(major: int, *, root: Path = Path("/"), name: str = CLUSTER_NAME) -> Path:
    return cluster_etc_dir(major, root=root, name=name) / MARKER_NAME


def start_conf_path(major: int, *, root: Path = Path("/")) -> Path:
    return cluster_etc_dir(major, root=root) / START_CONF_NAME


def database_xml_path() -> Path:
    return config.paths().etc / "enterprise" / "database.xml"


def render_local_database_xml(
    major: int,
    port: int,
    *,
    cluster: str = CLUSTER_NAME,
    socket_dir: Path | str = SOCKET_DIR,
    dbname: str = DATABASE_NAME,
    roles: dict[str, str] | None = None,
) -> str:
    """Render the local-mode /etc/filament-kit/enterprise/database.xml document."""
    root_el = ET.Element("enterprise-database", {"version": "1"})
    ET.SubElement(
        root_el,
        "server",
        {
            "mode": "local",
            "cluster": cluster,
            "major": str(int(major)),
            "socket_dir": Path(socket_dir).as_posix(),
            "port": str(int(port)),
            "dbname": dbname,
        },
    )
    ET.SubElement(root_el, "roles", dict(roles or DEFAULT_ROLES))
    ET.indent(root_el, space="  ")
    return ET.tostring(root_el, encoding="unicode") + "\n"


def read_database_config(path: Path | None = None) -> dict[str, Any] | None:
    """Parse database.xml into a flat+structured dict, or None when the file is absent."""
    target = path or database_xml_path()
    try:
        raw = safe_fs.read_bytes(target, max_bytes=65536) if safe_fs.supported() else target.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ClusterError(f"cannot read {target}: {exc}") from exc
    try:
        try:
            from defusedxml import ElementTree as DET
            root_el = DET.fromstring(raw)
        except ImportError:
            root_el = ET.fromstring(raw)
    except Exception as exc:  # noqa: BLE001
        raise ClusterError(f"invalid database.xml at {target}: {exc}") from exc
    server_el = root_el.find("server")
    if server_el is None:
        raise ClusterError(f"database.xml at {target} is missing <server>")
    roles_el = root_el.find("roles")
    server = dict(server_el.attrib)
    roles = dict(roles_el.attrib) if roles_el is not None else dict(DEFAULT_ROLES)
    cfg: dict[str, Any] = dict(server)
    cfg["server"] = server
    cfg["roles"] = roles
    return cfg


def write_local_database_xml(
    major: int,
    port: int,
    *,
    cluster: str = CLUSTER_NAME,
    socket_dir: Path | str = SOCKET_DIR,
    dbname: str = DATABASE_NAME,
    path: Path | None = None,
) -> bool:
    """Atomically write database.xml (root:filament-kit 0640) if its bytes changed. Returns True when written."""
    target = path or database_xml_path()
    data = render_local_database_xml(
        major,
        port,
        cluster=cluster,
        socket_dir=socket_dir,
        dbname=dbname,
    ).encode("utf-8")
    try:
        existing = safe_fs.read_bytes(target, max_bytes=65536) if safe_fs.supported() else target.read_bytes()
        if existing == data:
            return False
    except FileNotFoundError:
        pass
    except OSError:
        pass

    target.parent.mkdir(parents=True, exist_ok=True)
    if perms.supported():
        perms.fix(target.parent)
    tmp_name = f".{target.name}.{secrets.token_hex(6)}.tmp"
    if safe_fs.supported():
        dfd = safe_fs.open_dir_of(target.parent, create=True)
        try:
            fd = safe_fs.open_file(dfd, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, where=target.parent / tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                    key = perms.key_of(target)
                    if perms.supported() and key is not None and perms.lookup(key) is not None:
                        perms.apply(key, fh.fileno())
                    else:
                        os.fchmod(fh.fileno(), 0o640)
            except BaseException:
                try:
                    os.unlink(tmp_name, dir_fd=dfd)
                except OSError:
                    pass
                raise
            config.grant_web_read(target.parent / tmp_name)
            safe_fs.replace(dfd, tmp_name, target.name, where=target)
        finally:
            os.close(dfd)
        safe_fs.fsync_dir(target.parent)
    else:
        tmp = target.with_name(tmp_name)
        tmp.write_bytes(data)
        try:
            os.chmod(tmp, 0o640)
        except OSError:
            pass
        config.grant_web_read(tmp)
        os.replace(tmp, target)
    return True


def distro_default_major(*, os_release: Path = Path("/etc/os-release")) -> int | None:
    """This system's default PostgreSQL major (design §7.6, pg_release); None when it cannot be told."""
    return pg_release.distro_major(os_release=os_release)


def installed_majors(*, root: Path = Path("/")) -> list[int]:
    """Return sorted supported PostgreSQL major versions installed under /usr/lib/postgresql."""
    base = _under(root, "/usr/lib/postgresql")
    if not base.is_dir():
        return []
    found: list[int] = []
    for entry in base.iterdir():
        if entry.is_dir() and entry.name.isdigit():
            ver = int(entry.name)
            if ver in SUPPORTED_MAJORS and (entry / "bin" / "initdb").exists():
                found.append(ver)
    return sorted(found)


def choose_major(*, root: Path = Path("/"), os_release: Path = Path("/etc/os-release")) -> int:
    """Coexistence major selection (design §7.3): distro default if installed, else highest installed supported, else default."""
    default = distro_default_major(os_release=os_release)
    have = installed_majors(root=root)
    if default in have:
        return default
    if have:
        return max(have)
    if default is None:
        raise ClusterError(pg_release.refusal(None))
    return default


def list_clusters_checked(*, run: Callable[..., Any] | None = None,
                          missing_is_empty: bool = True) -> list[dict[str, Any]] | None:
    """Parse `pg_lsclusters --no-header` into cluster records; None when the listing failed (it exited non-zero or
    raised), which is not the same as "no clusters". A host without the command has none: the list is empty, unless
    `missing_is_empty` is False (the snapshot before the package step: without postgresql-common no config of ours
    is in force yet, so a cluster listed afterwards is an owner's leftover and nothing can be said about it)."""
    try:
        res = _call_run(run, ["pg_lsclusters", "--no-header"], check=False, capture=True)
    except FileNotFoundError:
        return [] if missing_is_empty else None
    except (subprocess.CalledProcessError, OSError):
        return None
    stdout = getattr(res, "stdout", "") or ""
    if getattr(res, "returncode", 0) != 0:
        return None
    clusters: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) < 6 or not parts[0].isdigit() or not parts[2].isdigit():
            continue
        clusters.append(
            {
                "major": int(parts[0]),
                "name": parts[1],
                "port": int(parts[2]),
                "status": parts[3],
                "owner": parts[4],
                "data_dir": Path(parts[5]),
            }
        )
    return clusters


def list_clusters(*, run: Callable[..., Any] | None = None) -> list[dict[str, Any]]:
    """The clusters `pg_lsclusters` lists; empty when it cannot be read (see list_clusters_checked)."""
    return list_clusters_checked(run=run) or []


def _pg_package_present(pkg: str, *, run: Callable[..., Any] | None = None) -> bool:
    """Whether `pkg` is on the host before the apt step, by uninstall.sh's rule: only not-installed and config-files
    are "not there"; held, unfinished or half-removed packages are the owner's. ClusterError when dpkg cannot say,
    so that such a package is never recorded as installed by us."""
    try:
        # LC_ALL=C: "is not installed" is translated in other locales
        res = _call_run(run, ["env", "LC_ALL=C", "dpkg", "-s", pkg], check=False, capture=True)
    except (subprocess.CalledProcessError, OSError) as exc:
        why = str(exc)  # what kept dpkg from answering
    else:
        code = getattr(res, "returncode", None)  # dpkg's exit code
        err = (getattr(res, "stderr", "") or "").strip()  # dpkg's error text
        states = [  # last word of each Status line (one per architecture)
            words[-1]
            for line in (getattr(res, "stdout", "") or "").splitlines()
            if line.startswith("Status:") and (words := line.split()[1:])
        ]
        if code == 0 and states:
            return any(state not in ("not-installed", "config-files") for state in states)
        if code == 1 and "is not installed" in err:
            return False
        why = err or f"exit {code}, no package status"
    raise ClusterError(
        f"cannot tell whether the package {pkg} is already installed (`dpkg -s {pkg}`: {why}); PostgreSQL was not "
        "installed. Repair dpkg, then run `sudo spoolwarden modules apply` again"
    )


def snapshot_preexisting_pg(*, run: Callable[..., Any] | None = None, root: Path = Path("/")) -> dict[str, Any]:
    """Record pre-existing PostgreSQL packages and `main` clusters (every major) before apt installs PostgreSQL.
    `preexisting_main_clusters` is None when the listing failed or the command was missing: nothing can then be
    said about what is new. ClusterError when dpkg cannot tell whether a package is there, and when this system's
    PostgreSQL is unknown or one the Hub does not run on."""
    major = pg_release.package_major(root=root)  # whose packages the apt step installs
    if pg_release.cluster_major(root=root) is None and (why := pg_release.refusal(major)):
        raise ClusterError(why)
    pre_pkgs = [pkg for pkg in pg_release.packages(major) if _pg_package_present(pkg, run=run)]  # the owner's, never ours
    listed = list_clusters_checked(run=run, missing_is_empty=False)
    pre_mains = None if listed is None else sorted({(c["major"], c["name"]) for c in listed if c["name"] == "main"})
    return {
        "preexisting_packages": pre_pkgs,
        "preexisting_main_clusters": pre_mains,
    }


def ensure_createcluster_conf(
    *,
    root: Path = Path("/"),
    run: Callable[..., Any] | None = None,
    force: bool = False,
) -> bool:
    """Write /etc/postgresql-common/createcluster.d/50-spoolwarden.conf before installing postgresql-common (§7.2#1)."""
    dest = _under(root, CREATECLUSTER_CONF)
    if not force:
        try:
            res = _call_run(run, ["dpkg", "-s", "postgresql-common"], check=False, capture=True)
            if getattr(res, "returncode", 1) == 0 and dest.is_file():
                return False
        except (FileNotFoundError, subprocess.CalledProcessError, OSError):
            pass
    if dest.is_file() and dest.read_bytes() == CREATECLUSTER_TEXT.encode("utf-8"):
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(CREATECLUSTER_TEXT.encode("utf-8"))
    os.chmod(tmp, 0o644)
    os.replace(tmp, dest)
    return True


def emptied_packages(*, root: Path = Path("/")) -> list[str]:
    """The installed PostgreSQL packages with a file of their own that is empty though the package's is not (a cut
    before the files were on the disk). Settings files are not in the list dpkg keeps, so none is judged here."""
    info = _under(root, "/var/lib/dpkg/info")    # dpkg's lists: "<md5>  <path below />" for each file
    nothing = hashlib.md5(b"", usedforsecurity=False).hexdigest()    # a file the package ships empty
    out = []
    for pkg in pg_release.packages(pg_release.package_major(root=root)):
        lines: list[str] = []
        for sums in (info / f"{pkg}.md5sums", *sorted(info.glob(f"{pkg}:*.md5sums"))):    # ":amd64" for libraries
            with contextlib.suppress(OSError):
                lines += sums.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines:
            want, _, name = line.partition("  ")
            file = _under(root, "/" + name)
            if want != nothing and name and file.is_file() and file.stat().st_size == 0:
                out.append(pkg)
                break
    return out


def mend_createcluster_conf(*, root: Path = Path("/")) -> bool:
    """postgresql-common makes createcluster.conf from its template when it is installed; a cut can leave it empty,
    and a cluster made then reads no conf.d. Only a file with nothing in it is made again: any text is the owner's."""
    dest = _under(root, "/etc/postgresql-common/createcluster.conf")
    template = _under(root, "/usr/share/postgresql-common/createcluster.conf")
    try:
        if dest.read_bytes().strip(b"\0 \t\r\n"):
            return False
        data = template.read_bytes()
    except FileNotFoundError:
        return False
    tmp = dest.with_name(dest.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, dest)
    safe_fs.fsync_dir(dest.parent)
    return True


def _include_conf_d(info: ClusterInfo, *, root: Path = Path("/")) -> bool:
    """Make a cluster that holds no data read conf.d, when it was made without that (createcluster.conf was empty).
    True when the line was added. A cluster with a database of its own, or one that cannot be looked at, is left."""
    conf = cluster_etc_dir(info.major, root=root) / "postgresql.conf"
    found = _read_managed_pg_file(conf)
    if found is None or re.search(rb"(?m)^[ \t]*include_dir[ \t]*=?[ \t]*'conf\.d'", found[0]):
        return False
    try:    # initdb's own databases are numbered below 16384, every database made later from there on
        databases = os.listdir(_under(root, info.data_dir) / "base")
    except OSError:
        return False
    if not databases or any(name.isdigit() and int(name) >= 16384 for name in databases):
        return False
    old, st = found
    data = old + (b"" if old.endswith(b"\n") or not old else b"\n") + b"include_dir = 'conf.d'\n"
    if not safe_fs.supported():    # a dev machine (Windows)
        conf.write_bytes(data)
        return True
    dfd = _pg_conf_dir_fd(conf.parent)
    try:    # its owner and mode stay as they were
        _write_pg_file_at(dfd, conf.name, data, stat.S_IMODE(st.st_mode), st.st_gid, where=conf, uid=st.st_uid)
    finally:
        os.close(dfd)
    return True


def warn_stray_main_clusters(
    preexisting_main_clusters: set[tuple[int, str]] | list[tuple[int, str]] | None,
    *,
    run: Callable[..., Any] | None = None,
) -> list[tuple[int, str]]:
    """Name each `main` cluster (any major) that appeared since the snapshot taken before the package step, say the
    Hub does not use it and that it may hold the owner's data, give the check command first and only then the
    command that removes it. The text never says the install made it. The installer never drops a cluster.
    With no snapshot (None: it was not taken, or `pg_lsclusters` failed) nothing shows the cluster came from this
    install, so nothing is printed. Returns the (major, name) pairs it warned about."""
    if preexisting_main_clusters is None:
        return []
    pre = {(int(m), str(n)) for m, n in preexisting_main_clusters}
    stray = [c for c in list_clusters(run=run) if c["name"] == "main" and (c["major"], "main") not in pre]
    for c in stray:
        print(
            f"warning: a PostgreSQL cluster {c['major']}/{c['name']} (port {c['port']}) appeared while this install "
            f"added its packages. The Hub does not use it; it has its own cluster, {CLUSTER_NAME}. The cluster may "
            f"hold your own data: check what is in it first with: sudo -u postgres psql -p {c['port']} -l   "
            f"If it is not needed, you can remove it with: sudo pg_dropcluster --stop {c['major']} {c['name']}"
        )
    return [(c["major"], c["name"]) for c in stray]


def write_marker(
    major: int,
    *,
    installed_packages: list[str] | tuple[str, ...] = (),
    preexisting_packages: list[str] | tuple[str, ...] = (),
    root: Path = Path("/"),
) -> Path:
    """Write /etc/postgresql/<major>/spoolwarden/.fk-installed if not already present (through the folder's
    descriptor, as `_write_managed_pg_file`: the folder is postgres's)."""
    path = marker_path(major, root=root)
    body = (
        f"cluster={CLUSTER_NAME}\n"
        f"major={int(major)}\n"
        f"installed_packages={' '.join(installed_packages)}\n"
        f"preexisting_packages={' '.join(preexisting_packages)}\n"
    )
    if not safe_fs.supported():
        if path.is_file():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(body, encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        return path
    dfd = _pg_conf_dir_fd(path.parent, create=True)
    try:
        seen = nofollow.lstat_at(path.name, dfd)
        if seen is not None and stat.S_ISREG(seen.st_mode) and seen.st_nlink == 1:
            return path
        _write_pg_file_at(dfd, path.name, body.encode("utf-8"), 0o644, None, where=path)
    finally:
        os.close(dfd)
    return path


def read_marker(major: int, *, root: Path = Path("/")) -> dict[str, str] | None:
    """Parse .fk-installed marker for `<major>/spoolwarden`, or None if absent (or not a plain file of its own)."""
    path = marker_path(major, root=root)
    got = _read_managed_pg_file(path)
    if got is None:
        return None
    out: dict[str, str] = {}
    for line in got[0].decode("utf-8", errors="replace").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _postgres_gid() -> int | None:
    try:
        import grp
        return grp.getgrnam("postgres").gr_gid
    except (ImportError, KeyError):
        return None


def _pg_conf_dir_fd(folder: Path, *, create: bool = False) -> int:
    """A descriptor of `folder` (a cluster's config folder below <root>/etc/postgresql), never through a link: walked
    one part at a time from <root>/etc, which is root's, each part a folder of root's, this process's or postgres's.
    pg_createcluster leaves /etc/postgresql/<major>/<name> (and the folders above it) to postgres, who may rename,
    swap or link any name in them, so root acts on nothing there by path. The caller closes it."""
    folder = Path(os.path.abspath(folder))
    parts = folder.parts
    if "postgresql" in parts:
        i = len(parts) - 1 - parts[::-1].index("postgresql")
        base, below = Path(*parts[:i]), parts[i:]
    else:
        base, below = folder, ()
    return safe_fs.open_dir(base, *below, create=create, allowed=safe_fs.owners("postgres"))


def _write_pg_file_at(dir_fd: int, name: str, data: bytes, mode: int, gid: int | None, *, where: Path,
                      uid: int = 0) -> None:
    """`data` as `name` in the folder `dir_fd`: a new file under a random name (O_CREAT | O_EXCL | O_NOFOLLOW, so
    nothing already there is opened), its owner (`uid`:`gid`) and mode set on its own descriptor (fchown, fchmod), then
    renamed over `name` within the folder. A link at `name` is replaced, never followed."""
    tmp_name = f".{name}.{secrets.token_hex(8)}.tmp"
    fd = safe_fs.open_file(dir_fd, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, where=where.with_name(tmp_name))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if gid is not None:
                os.fchown(fh.fileno(), uid, gid)
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        if safe_fs.race_hook is not None:
            safe_fs.race_hook("replace", str(where))
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        backup_io.sync_folder_fd(dir_fd, where.parent)      # the new name survives a power cut too
    except BaseException:
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _read_managed_pg_file(path: Path) -> tuple[bytes, os.stat_result] | None:
    """(bytes, fstat) of the config file `path` when it is a plain file of its own in its folder (reached as
    `_pg_conf_dir_fd` does, opened without following a link); None when it is missing, a link, a hard link, a FIFO
    or anything else: drift, which the writer replaces."""
    if not safe_fs.supported():
        if not path.is_file():
            return None
        return path.read_bytes(), os.lstat(path)
    try:
        dfd = _pg_conf_dir_fd(path.parent)
    except (FileNotFoundError, NotADirectoryError, safe_fs.Refused):     # the writer refuses that folder loudly
        return None
    try:
        try:
            fd = safe_fs.open_file(dfd, path.name, os.O_RDONLY, where=path)
        except (FileNotFoundError, safe_fs.Refused):
            return None
        with os.fdopen(fd, "rb") as fh:
            return fh.read(), os.fstat(fh.fileno())
    finally:
        os.close(dfd)


def _write_managed_pg_file(path: Path, data: bytes) -> None:
    """Atomically write a root:postgres 0640 PostgreSQL config file, through its folder's descriptor
    (`_write_pg_file_at`): postgres owns the folder, so no step goes by path."""
    pg_gid = _postgres_gid() if os.name != "nt" and getattr(os, "geteuid", lambda: -1)() == 0 else None
    if not safe_fs.supported():                 # a dev machine (Windows): no service user to race
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        tmp.write_bytes(data)
        try:
            os.chmod(tmp, 0o640)
            os.replace(tmp, path)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return
    dfd = _pg_conf_dir_fd(path.parent, create=True)
    try:
        _write_pg_file_at(dfd, path.name, data, 0o640, pg_gid, where=path)
    finally:
        os.close(dfd)


def _managed_files(major: int, *, root: Path = Path("/"), socket_dir: Path | str = SOCKET_DIR) -> tuple[tuple[str, Path, bytes], ...]:
    base = cluster_etc_dir(major, root=root)
    return (
        (f"conf.d/{CONF_DROPIN_NAME}", base / "conf.d" / CONF_DROPIN_NAME, render_cluster_conf(socket_dir, major=major).encode("utf-8")),
        ("pg_hba.conf", base / "pg_hba.conf", render_pg_hba().encode("utf-8")),
        ("pg_ident.conf", base / "pg_ident.conf", render_pg_ident().encode("utf-8")),
    )


def _emit_drift_event(drifted: list[str]) -> None:
    """Record a check.failed event when managed PostgreSQL configuration drifted (§7.2#5)."""
    try:
        from ... import event_sink
        event_sink.emit_stored(
            "check.failed",
            {"type": "hub", "id": "enterprise_db"},
            {
                "check": "pg_config_drift",
                "files": ", ".join(drifted),
                "action": "rewritten",
            },
        )
    except Exception:  # noqa: BLE001 - drift reporting must never block config repair
        pass


def ensure_socket_group_and_dir(*, root: Path = Path("/"), run: Callable[..., Any] | None = None) -> bool:
    """Ensure system group `spoolwarden-db` and setgid /run/spoolwarden-db (2750 postgres:spoolwarden-db) exist (§7.1, §7.2#3)."""
    if run is None:
        _require_local_pg_prereqs()
    changed = False
    try:
        res = _call_run(run, ["getent", "group", DB_GROUP], check=False, capture=True)
        has_group = getattr(res, "returncode", 1) == 0
    except (FileNotFoundError, subprocess.CalledProcessError, OSError):
        has_group = False
    if not has_group:
        _call_run(run, ["groupadd", "--system", DB_GROUP], check=True)
        changed = True

    dest = _under(root, TMPFILES_PATH)
    expected = TMPFILES_TEXT.encode("utf-8")
    if not dest.is_file() or dest.read_bytes() != expected:
        dest.parent.mkdir(parents=True, exist_ok=True)
        safe_fs.write_durable(dest, expected, 0o644)    # boot reads it to make the socket's folder
        changed = True

    _call_run(run, ["systemd-tmpfiles", "--create", str(TMPFILES_PATH)], check=True)
    return changed


def run_bootstrap(
    port: int,
    *,
    socket_dir: Path | str = SOCKET_DIR,
    bootstrap_sql: Path = BOOTSTRAP_SQL,
    run: Callable[..., Any] | None = None,
) -> None:
    """Execute idempotent bootstrap.sql as postgres superuser against the local spoolwarden cluster (§7.2#6, §7.4).

    The SQL is read here (root) and fed to psql on stdin: postgres never has to read a file below the caller's
    folders (an install from a home folder that postgres cannot enter)."""
    if not bootstrap_sql.is_file():
        raise ClusterError(f"bootstrap.sql is missing at {bootstrap_sql}")
    sql_text = bootstrap_sql.read_text(encoding="utf-8")
    _call_run(
        run,
        [
            "runuser",
            "-u",
            "postgres",
            "--",
            "psql",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            Path(socket_dir).as_posix(),
            "-p",
            str(int(port)),
            "-d",
            "postgres",
            "-f",
            "-",
        ],
        check=True,
        input_text=sql_text,
    )


# PostgreSQL 17 gave pg_logical_emit_message another signature: a dump that names the old one's rights does not load
_EMIT_RIGHT_SQL = (    # %s: "GRANT ... TO" or "REVOKE ... FROM"
    "DO $$ DECLARE f regprocedure; BEGIN FOR f IN SELECT p.oid::regprocedure FROM pg_catalog.pg_proc p "
    "WHERE p.pronamespace = 'pg_catalog'::regnamespace AND p.proname = 'pg_logical_emit_message' "
    "LOOP EXECUTE format('%s EXECUTE ON FUNCTION %%s %s PUBLIC', f); END LOOP; END $$;\n"
)


_EMIT_OPEN_SQL = (    # "t" when PUBLIC may run pg_logical_emit_message in the database asked
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_proc p, "
    "pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) a "
    "WHERE p.pronamespace = 'pg_catalog'::regnamespace AND p.proname = 'pg_logical_emit_message' "
    "AND a.grantee = 0);\n"
)


def _psql(database: str, sql: str, port: int, socket_dir: Path | str, run: Callable[..., Any] | None) -> str:
    """Run `sql` in one database of the local cluster as the postgres superuser; its output."""
    cmd = ["runuser", "-u", "postgres", "--", "psql", "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1",
           "-h", Path(socket_dir).as_posix(), "-p", str(int(port)), "-d", database, "-f", "-"]
    res = _call_run(run, cmd, check=True, capture=True, input_text=sql)
    return getattr(res, "stdout", "") or ""


def closed_databases(port: int, *, socket_dir: Path | str = SOCKET_DIR,
                     run: Callable[..., Any] | None = None) -> list[str]:
    """The cluster's databases, templates aside, that take no connections."""
    return [name for name, opens in databases(port, socket_dir=socket_dir, run=run).items() if not opens]


def databases(port: int, *, socket_dir: Path | str = SOCKET_DIR,
              run: Callable[..., Any] | None = None) -> dict[str, bool]:
    """The cluster's databases, templates aside, each with whether it takes connections."""
    rows = _psql("postgres", "SELECT datallowconn, datname FROM pg_catalog.pg_database WHERE NOT datistemplate;\n",
                 port, socket_dir, run)
    return {name: opens == "t" for opens, _, name in (row.partition("|") for row in rows.splitlines()) if name}


def set_connections_allowed(port: int, databases: list[str], allowed: bool, *, socket_dir: Path | str = SOCKET_DIR,
                            run: Callable[..., Any] | None = None) -> None:
    for name in databases:
        quoted = '"' + name.replace('"', '""') + '"'
        _psql("postgres", f"ALTER DATABASE {quoted} WITH ALLOW_CONNECTIONS {'true' if allowed else 'false'};\n",
              port, socket_dir, run)


def set_emit_message_public(port: int, allowed: bool, databases: list[str], *, socket_dir: Path | str = SOCKET_DIR,
                            run: Callable[..., Any] | None = None) -> None:
    """Give PUBLIC its built-in EXECUTE on pg_logical_emit_message back (`allowed`) in every database of the local
    cluster that lacks it (bootstrap.sql takes it; a restore's kept copy has it taken too), and add each one to
    `databases`; or take it again in those `databases` only. A database closed to connections is opened for this and
    closed again. As the postgres superuser."""
    def psql(database: str, sql: str) -> str:
        return _psql(database, sql, port, socket_dir, run)

    statement = _EMIT_RIGHT_SQL % (("GRANT", "TO") if allowed else ("REVOKE", "FROM"))
    rows = psql("postgres", "SELECT datallowconn, datname FROM pg_catalog.pg_database WHERE NOT datistemplate;\n")
    for row in rows.splitlines():
        opens, _, name = row.partition("|")
        if not name or (not allowed and name not in databases):
            continue
        quoted = '"' + name.replace('"', '""') + '"'
        if opens != "t":
            psql("postgres", f"ALTER DATABASE {quoted} WITH ALLOW_CONNECTIONS true;\n")
        try:
            if not allowed:
                psql(name, statement)
            elif psql(name, _EMIT_OPEN_SQL).strip() != "t":
                databases.append(name)
                psql(name, statement)
        finally:
            if opens != "t":
                psql("postgres", f"ALTER DATABASE {quoted} WITH ALLOW_CONNECTIONS false;\n")


def local_host(socket_dir: Path | str, host: str = "") -> str:
    """The libpq host for the local cluster, by store.conninfo's rule: the socket folder, or TCP loopback (127.0.0.1)
    where the socket folder is not an absolute POSIX path (Windows)."""
    from types import SimpleNamespace

    from . import conninfo

    return conninfo._local_host(SimpleNamespace(host=host or "", socket_dir=Path(socket_dir).as_posix()))


# ---------------------------------------------------------------- CONTRACT.md §4.4 public functions


def cluster_info(*, root: Path = Path("/"), run: Callable[..., Any] | None = None) -> ClusterInfo | None:
    """Return ClusterInfo for the local `spoolwarden` cluster, or None if not present."""
    matches = [c for c in list_clusters(run=run) if c["name"] == CLUSTER_NAME]
    if not matches:
        return None
    db_cfg: dict[str, Any] | None = None
    try:
        db_cfg = read_database_config()
    except ClusterError:
        db_cfg = None
    preferred_major = None
    if db_cfg and db_cfg.get("mode") == "local" and str(db_cfg.get("major", "")).isdigit():
        preferred_major = int(db_cfg["major"])
    chosen = next((c for c in matches if c["major"] == preferred_major), None)
    if chosen is None:
        chosen = max(matches, key=lambda c: c["major"])
    sock = Path(db_cfg["socket_dir"]) if (db_cfg and db_cfg.get("mode") == "local" and db_cfg.get("socket_dir")) else SOCKET_DIR
    return ClusterInfo(
        major=chosen["major"],
        name=chosen["name"],
        socket_dir=sock,
        port=chosen["port"],
        data_dir=chosen["data_dir"],
        running=str(chosen["status"]).startswith("online"),
        installed_by_kit=marker_path(chosen["major"], root=root).is_file(),
    )


def start_cluster(*, major: int | None = None, root: Path = Path("/"), run: Callable[..., Any] | None = None) -> None:
    """Start postgresql@<major>-spoolwarden.service."""
    if major is None:
        info = cluster_info(root=root, run=run)
        if info is None:
            raise ClusterError("local spoolwarden PostgreSQL cluster does not exist")
        major = info.major
    _call_run(run, ["systemctl", "start", cluster_unit(major)], check=True)


def stop_cluster(*, major: int | None = None, root: Path = Path("/"), run: Callable[..., Any] | None = None) -> None:
    """Stop postgresql@<major>-spoolwarden.service."""
    if major is None:
        info = cluster_info(root=root, run=run)
        if info is None:
            return
        major = info.major
    _call_run(run, ["systemctl", "stop", cluster_unit(major)], check=True)


def _start_mode(data: bytes) -> str:
    """The first word start.conf gives (`auto`, `manual`, `disabled`), or "" when it gives none."""
    for line in data.decode("utf-8", errors="replace").splitlines():
        word = line.split("#", 1)[0].strip()
        if word:
            return word
    return ""


def set_start_conf(major: int, mode: str, *, root: Path = Path("/")) -> bool:
    """Set the `spoolwarden` cluster's start.conf to `mode` (`auto` or `manual`); True when it changed.

    postgresql-common's generator starts every `auto` cluster with postgresql.service at boot, so disabling
    postgresql@<major>-spoolwarden.service alone does not keep it down; only this cluster's own file is changed. The
    folder is postgres's: the file is read and replaced through the folder's descriptor (a link is replaced, never
    followed), keeping the owner of a plain file that was there (else postgres). A cluster without its folder is left
    alone; the next daemon-reload or boot runs the generator."""
    if mode not in ("auto", "manual"):
        raise ValueError(f"start.conf mode {mode!r}")
    path = start_conf_path(major, root=root)
    data = START_CONF_TEXT.format(mode=mode).encode("utf-8")
    if not safe_fs.supported():                 # a dev machine (Windows): no service user to race
        if not path.parent.is_dir() or (path.is_file() and _start_mode(path.read_bytes()) == mode):
            return False
        path.write_bytes(data)
        return True
    try:
        dfd = _pg_conf_dir_fd(path.parent)
    except (FileNotFoundError, NotADirectoryError):
        return False
    try:
        seen = None
        try:
            fd = safe_fs.open_file(dfd, START_CONF_NAME, os.O_RDONLY, where=path)
        except (FileNotFoundError, safe_fs.Refused):    # missing, or a link or hard link: written anew
            fd = None
        if fd is not None:
            with os.fdopen(fd, "rb") as fh:
                seen = (fh.read(), os.fstat(fh.fileno()))
            if _start_mode(seen[0]) == mode:
                return False
        uid = gid = None
        if getattr(os, "geteuid", lambda: -1)() == 0:
            uid = seen[1].st_uid if seen else config.uid_of("postgres")
            gid = seen[1].st_gid if seen else _postgres_gid()
        _write_pg_file_at(dfd, START_CONF_NAME, data, 0o644, gid, where=path, uid=uid or 0)
    finally:
        os.close(dfd)
    return True


def ensure_running(*, major: int | None = None, root: Path = Path("/"), run: Callable[..., Any] | None = None) -> None:
    """Start the local `spoolwarden` cluster if it is not already running."""
    info = cluster_info(root=root, run=run)
    if info is None:
        if major is None:
            raise ClusterError("local spoolwarden PostgreSQL cluster does not exist")
        start_cluster(major=major, root=root, run=run)
        return
    if not info.running:
        start_cluster(major=info.major, root=root, run=run)


def check_config_drift(
    *,
    major: int | None = None,
    root: Path = Path("/"),
    socket_dir: Path | str = SOCKET_DIR,
    run: Callable[..., Any] | None = None,
) -> list[str]:
    """Byte-compare managed cluster config files (and mode/group on POSIX); return drifted relative paths."""
    if major is None:
        info = cluster_info(root=root, run=run)
        if info is None:
            return []
        major = info.major
        socket_dir = info.socket_dir
    pg_gid = _postgres_gid() if os.name != "nt" and getattr(os, "geteuid", lambda: -1)() == 0 else None
    drifted: list[str] = []
    for rel, path, expected in _managed_files(major, root=root, socket_dir=socket_dir):
        got = _read_managed_pg_file(path)
        if got is None:
            drifted.append(rel)
            continue
        if got[0] != expected:
            drifted.append(rel)
            continue
        if os.name != "nt":
            st = got[1]
            if stat.S_IMODE(st.st_mode) != 0o640:
                drifted.append(rel)
                continue
            if pg_gid is not None and (st.st_uid != 0 or st.st_gid != pg_gid):
                drifted.append(rel)
                continue
    return drifted


def _apply_managed_config(
    major: int,
    *,
    root: Path = Path("/"),
    socket_dir: Path | str = SOCKET_DIR,
    initial: bool = False,
    emit_drift: bool = True,
) -> tuple[bool, list[str], bool]:
    """Write byte-compared config files (root:postgres 0640). Returns (changed, drifted_files, restart_now). A change
    of the lock limit alone waits for the next restart anyone makes: it is never a reason to restart."""
    pg_gid = _postgres_gid() if os.name != "nt" and getattr(os, "geteuid", lambda: -1)() == 0 else None
    changed = False
    restart = False  # something that was written is not only the lock limit
    drifted: list[str] = []
    for rel, path, expected in _managed_files(major, root=root, socket_dir=socket_dir):
        got = _read_managed_pg_file(path)
        existed = got is not None
        needs_write = (not existed) or (got[0] != expected)
        upgrade = existed and hashlib.sha256(got[0]).hexdigest() in _EARLIER_RELEASE_SHA256.get(rel, frozenset())
        meta_drift = False
        if existed and (upgrade or not needs_write) and os.name != "nt":
            st = got[1]
            if stat.S_IMODE(st.st_mode) != 0o640 or (pg_gid is not None and (st.st_uid != 0 or st.st_gid != pg_gid)):
                meta_drift = True
        if needs_write or meta_drift:
            _write_managed_pg_file(path, expected)
            changed = True
            locks_only = existed and needs_write and _without_locks_line(got[0]) == _without_locks_line(expected)
            restart = restart or not locks_only
            upgrade = upgrade or (locks_only and got[0] == _without_locks_line(expected))  # the line is not there yet
            if not initial and (meta_drift or not upgrade):
                drifted.append(rel)
    if drifted and emit_drift:
        _emit_drift_event(drifted)
    return changed, drifted, restart


def reapply_config(
    *,
    major: int | None = None,
    root: Path = Path("/"),
    socket_dir: Path | str = SOCKET_DIR,
    run: Callable[..., Any] | None = None,
    emit_drift: bool = True,
    restart_if_changed: bool = True,
) -> None:
    """Rewrite drifted cluster configuration files, emit check.failed on drift, and restart if that needs one."""
    if major is None:
        info = cluster_info(root=root, run=run)
        if info is None:
            raise ClusterError("local spoolwarden PostgreSQL cluster does not exist")
        major = info.major
        socket_dir = info.socket_dir
    _changed, _drifted, restart = _apply_managed_config(
        major,
        root=root,
        socket_dir=socket_dir,
        initial=False,
        emit_drift=emit_drift,
    )
    if restart and restart_if_changed:
        _call_run(run, ["systemctl", "restart", cluster_unit(major)], check=True)


# ---------------------------------------------------------------- Provisioning & store wiring for apply.py


def provision_local_cluster(
    *,
    root: Path = Path("/"),
    run: Callable[..., Any] | None = None,
    preexisting_packages: list[str] | tuple[str, ...] = (),
    preexisting_main_clusters: list[tuple[int, str]] | set[tuple[int, str]] | None = None,
    socket_dir: Path | str = SOCKET_DIR,
    bootstrap_sql: Path = BOOTSTRAP_SQL,
    db_xml_path: Path | None = None,
    before_bootstrap: Callable[[], None] | None = None,    # may stop a switch on; not asked of a cluster made now
) -> tuple[ClusterInfo, bool]:
    """Idempotent local cluster provisioning (§7.2 steps 1-6 + database.xml). Returns (ClusterInfo, changed)."""
    if run is None:
        _require_local_pg_prereqs()
    changed = False
    ensure_socket_group_and_dir(root=root, run=run)

    mend_createcluster_conf(root=root)    # before a cluster is made from it
    info = cluster_info(root=root, run=run)
    initial = info is None
    mended = False    # a cluster from a failed try now reads conf.d, which needs a restart
    if info is None:
        major = choose_major(root=root)
        # §7.2#1: a `main` cluster apt made during this run is only named in a warning; the installer never drops one.
        warn_stray_main_clusters(preexisting_main_clusters, run=run)
        _call_run(
            run,
            [
                "pg_createcluster",
                str(major),
                CLUSTER_NAME,
                "--start-conf=auto",
                "--encoding=UTF8",
                "--locale=C.UTF-8",
                "--",
                "--data-checksums",
                "--auth-local=peer",
                "--auth-host=reject",
            ],
            check=True,
        )
        installed_by_kit = [p for p in pg_release.packages(major) if p not in set(preexisting_packages)]
        write_marker(
            major,
            installed_packages=installed_by_kit,
            preexisting_packages=preexisting_packages,
            root=root,
        )
        changed = True
    else:
        major = info.major
        mended = _include_conf_d(info, root=root)
        changed = changed or mended

    cfg_changed, _drifted, restart = _apply_managed_config(
        major,
        root=root,
        socket_dir=socket_dir,
        initial=initial,
        emit_drift=not initial,
    )
    changed = changed or cfg_changed

    # Enterprise off set it to `manual`; on starts it at boot again (the plan's daemon-reload reruns the generator).
    # The folder is postgres's: a failed write is a warning; the start below still fails when the cluster cannot start
    try:
        set_start_conf(major, "auto", root=root)
    except OSError as e:
        print(f"warning: {start_conf_path(major, root=root)} was not set to auto, so the Enterprise cluster may not "
              f"start at boot ({type(e).__name__}: {e}); make it a plain file and run "
              f"`sudo spoolwarden modules apply` again")
    unit = cluster_unit(major)
    _call_run(run, ["systemctl", "enable", unit], check=True)
    if initial or restart or mended:
        _call_run(run, ["systemctl", "restart", unit], check=True)
    elif not info.running:
        _call_run(run, ["systemctl", "start", unit], check=True)
        changed = True

    info_after = cluster_info(root=root, run=run)
    if info_after is None:
        raise ClusterError(f"cluster {major}/{CLUSTER_NAME} did not appear in pg_lsclusters after provisioning")

    if before_bootstrap is not None and not initial:    # the cluster answers, and nothing in it is changed yet
        # database.xml first: the question, and the command it names, go by this port also where the file was lost
        xml = db_xml_path or database_xml_path()
        had_xml = os.path.lexists(xml)
        if write_local_database_xml(info_after.major, info_after.port, socket_dir=socket_dir, path=db_xml_path):
            changed = True
        try:
            before_bootstrap()
        except Exception as e:
            if not had_xml and getattr(e, "drop_new_database_xml", False):
                Path(xml).unlink(missing_ok=True)
                e.fix = getattr(e, "fix_once_dropped", getattr(e, "fix", ""))
            raise
    run_bootstrap(info_after.port, socket_dir=socket_dir, bootstrap_sql=bootstrap_sql, run=run)
    if write_local_database_xml(info_after.major, info_after.port, socket_dir=socket_dir, path=db_xml_path):
        changed = True
    return info_after, changed


def _owner_connect_kwargs(db_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build psycopg.connect kwargs for sw_owner from database.xml (local or remote)."""
    cfg = db_cfg if db_cfg is not None else read_database_config()
    if cfg is None:
        raise ClusterError("database.xml does not exist")
    roles = cfg.get("roles") or DEFAULT_ROLES
    owner_role = roles.get("owner", "sw_owner")
    dbname = cfg.get("dbname", DATABASE_NAME)
    mode = cfg.get("mode", "local")
    if mode == "local":
        return {
            "host": local_host(cfg.get("socket_dir", SOCKET_DIR.as_posix()), str(cfg.get("host") or "")),
            "port": int(cfg.get("port") or 5433),
            "dbname": dbname,
            "user": owner_role,
            "application_name": "spoolwarden-apply",
            "connect_timeout": 5,
        }
    # Remote mode: delegate conninfo building to store.conninfo.
    from . import conninfo

    loaded = conninfo.load_config()
    params = conninfo.build_conninfo_params(loaded, "owner")
    kwargs = conninfo.build_connect_kwargs(loaded, "owner")
    return {**params, **kwargs}


def end_all_sessions(conn: Any) -> None:
    """Revoke everything signed in before now, as `sw_owner` in the caller's transaction: every seal and session
    goes and a revoke-all row at now() refuses any grant issued before it."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM auth.session_seal")
        cur.execute("DELETE FROM auth.session")
        cur.execute(
            "INSERT INTO auth.session_revocation (subject, at) VALUES ('*', statement_timestamp()) "
            "ON CONFLICT (subject) DO UPDATE SET at = greatest(auth.session_revocation.at, EXCLUDED.at)"
        )


def _close_event_trail(conn: Any) -> None:
    """Shut the database's event writers out, before the carry reads the head. The head's row lock first, so a writer
    in the middle commits and its event is in the head; every insert after that is refused as "not now" (55P03), and
    the writer keeps its event in the audit spool. The next switch on lets them in again (`event_import.open_trail`,
    in the import's own transaction). A writer can deadlock it (40P01); it then runs once more."""
    try:
        _shut_event_trail(conn)
    except Exception as exc:    # noqa: BLE001 - only the deadlock is taken up, and only once
        if getattr(exc, "sqlstate", None) != "40P01":
            raise
        _shut_event_trail(conn)


def _shut_event_trail(conn: Any) -> None:
    """`_close_event_trail`'s one transaction."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '60s'")
        cur.execute("SELECT last_id FROM audit.chain_head FOR UPDATE")
        cur.execute("CREATE OR REPLACE FUNCTION audit.event_closed() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                    "RAISE EXCEPTION 'the event trail is closed: Enterprise is off or being switched' "
                    "USING ERRCODE = '55P03'; END $$")
        cur.execute("CREATE OR REPLACE TRIGGER event_closed BEFORE INSERT ON audit.event "
                    "FOR EACH ROW EXECUTE FUNCTION audit.event_closed()")


def switch_on_mark() -> Path:
    """Beside database.xml from a switch on's start until a switch off ends: without it (and without the drop-ins)
    a switch off has no reason to ask the database anything."""
    return database_xml_path().with_name("switch-on-began")


def trail_left_open(*, db_cfg: dict[str, Any] | None = None, events_dir: Path | None = None) -> bool:
    """A switch on took the trail over and no switch off has shut it, whatever the drop-ins say: the database takes
    events and holds every number the files do. False when it cannot be asked."""
    from ... import events

    try:
        import psycopg
        with psycopg.connect(**_owner_connect_kwargs(db_cfg)) as conn:
            row = conn.execute(
                "SELECT h.last_id, EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'event_closed' "
                "AND tgrelid = 'audit.event'::regclass) FROM audit.chain_head h").fetchone()
    except Exception:  # noqa: BLE001 - a database that cannot be asked: the drop-ins alone decide
        return False
    return row is not None and not row[1] and int(row[0]) >= events.EventStore(events_dir).last_id()


def migrate_and_import_events(
    *,
    db_cfg: dict[str, Any] | None = None,
    events_dir: Path | None = None,
    run_self_check: bool = True,
    end_sessions: bool = False,
    import_events: bool = True,
) -> tuple[int, int]:
    """Run migrations as sw_owner, import file-store events, and run the §7.7 start-up self-check.

    `end_sessions` (the module going from off to on): every session and seal from before ends in one transaction,
    committed before the import (an import that fails cannot keep them) and before any unit starts, so nothing minted
    while the module was last on, or brought back by a restore made while it was off, is honoured again.

    A switch on (`end_sessions` with an import) shuts the trail with the migrations: no writer gets a number before
    the import is in, and one that stops or is cut leaves the trail shut. The import opens it (`import_from_files`).

    Skip the file import when PostgreSQL already owns the events.
    Returns (schema_version, imported_event_count).
    """
    import psycopg
    from . import event_import, migrate, trail_word

    kwargs = _owner_connect_kwargs(db_cfg)
    try:
        with psycopg.connect(**kwargs) as conn:
            if end_sessions:    # before the trail can open: a cut from here on still gets it carried back
                switch_on_mark().parent.mkdir(parents=True, exist_ok=True)
                switch_on_mark().touch()
            switching_on = end_sessions and import_events
            with migrate._tx_context(conn) if switching_on else contextlib.nullcontext():
                version = migrate.run_migrations(conn)
                if switching_on:
                    _close_event_trail(conn)
            if not import_events:
                event_import.open_trail(conn)
                conn.commit()
            if end_sessions:
                if import_events:       # a switch on that would stop, stops before the sessions end
                    event_import.check_switch_on(conn, events_dir=events_dir)
                    conn.commit()
                end_all_sessions(conn)
                conn.commit()
            imported = event_import.import_from_files(conn, events_dir=events_dir) if import_events else 0
    finally:
        if import_events:       # a word is good for the one import it was given for
            trail_word.clear()
    if run_self_check:
        check_helper_health()
    return version, imported


def check_helper_health() -> None:
    """Open the guarded helper pool and verify the migrated database before starting writers."""
    from . import get as get_store
    st = get_store("helper")
    try:
        health = st.health()
        if isinstance(health, dict) and not health.get("connected"):
            raise ClusterError(str(health.get("error") or "Enterprise database self-check failed"))
    finally:
        st.close()


def carry_events_to_files(
    *,
    db_cfg: dict[str, Any] | None = None,
    events_dir: Path | None = None,
) -> int:
    """Carry the highest event id back to the file store when Enterprise is disabled (§3.4, §15.2)."""
    if db_cfg is None and not database_xml_path().is_file() and cluster_info() is None:
        from ... import events

        return events.EventStore(events_dir).last_id()

    from . import event_import

    conn = None
    try:
        import psycopg
        kwargs = _owner_connect_kwargs(db_cfg)
        conn = psycopg.connect(**kwargs)
    except Exception:  # noqa: BLE001 - DB unreachable on disable: carry past events/db-high.xml
        conn = None
    try:
        if conn is not None:
            try:
                _close_event_trail(conn)
            except Exception as exc:  # noqa: BLE001 - a head that may still move is not carried
                raise ClusterError(f"the database's event writers could not be shut out ({type(exc).__name__}: "
                                   f"{exc}); run the apply again") from exc
        return event_import.carry_to_files(conn=conn, events_dir=events_dir)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
