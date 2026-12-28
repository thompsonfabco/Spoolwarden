"""Backup policy: constants, exceptions, password files, path exclusions, and ownership rules."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Iterable, NamedTuple

from .. import backup_io as bio
from .. import config, datastore_mode, demo, event_sink, modules, release, safe_fs

log = logging.getLogger(__name__)

FORMAT = "1"
SPOOLMAN_DB_FORMAT = "spoolman-sqlite"
NATIVE_DB_FORMAT = "spoolwarden-sqlite-v1"
NATIVE_MEMBER = "inventory/native.db"
META_DB_FORMAT = "spoolwarden-meta-v1"  # storage format id of the meta file member (field definitions and settings)
META_MEMBER = "inventory/meta.db"  # where the meta file sits in an archive
PENDING_REPORT = ".restore-pending.import.xml"  # the import report of a pending Spoolman archive, beside the pending zip
WRAPPER = "/usr/local/bin/spoolwarden"
PREFIX = "filament-kit-backup"
PRE_RESTORE = "pre-restore"
NEW, OLD = ".fk-restore-new", ".fk-restore-old"
MAX_MANIFEST = 16 * 2**20
MAX_REL = 1024                 # the longest path below a root a backup holds (verify refuses longer; the walk skips it)
MAX_TOTAL = 8 * 2**30          # what a zip may unpack to whatever is free; more only when the disk has room
CHUNK = 2**20
UPLOAD = "restore-upload"      # in the state folder: what the setup page received, until the restore job takes it
# The root helper's own second-factor key and seed store (enterprise/root_mfa.py, group b): root only, never in a
# backup, never brought back by a restore; this Hub's copy is kept across a restore (_carry_root_mfa).
ROOT_MFA = "root-mfa"
ROOT_MFA_FILES = ("mfa.key", "store.xml")
# Relative to their root: left out of every backup (the zip and the nightly, which install/backup.sh has this module
# write), and left out of every restore and download too, so a crafted backup cannot bring one back (F-099).
EXCLUDE = {
    # the root helper's session seals never go into a backup: a restore must not bring old ones back (F-002); nor do
    # the reader's pending Wi-Fi answers (reader_flash.PENDING), per-unit DB credentials (enterprise/db/*), the
    # restore-pending marker, local audit spools, or the enterprise master key, which moves to another host only by
    # `enterprise key-export` (I14)
    "etc/filament-kit": (
        "backup_password", "reader-setup.json", "reader-setup.xml", "corrections-send.xml", "enterprise/session_seals.xml",
        "enterprise/session_seals.lock", "enterprise/master.key", "enterprise/master.key.new", "enterprise/web.key",
        "enterprise/key_mode", "enterprise/db", "enterprise/restore-pending.xml",
        "enterprise/break-glass.xml", "enterprise/network-lkg.xml", "enterprise/setup_code_fallback",
        "enterprise/audit-spool", ROOT_MFA, "test-fault",
        "enterprise/db-ca.pem",     # made again by apply from the CA file the owner named
    ),
    "var/lib/filament-kit": ("profiles/live/system", "library/versions", "production/quarantine", UPLOAD, "enterprise/audit-spool",
                             "inventory-upload", "inventory-file.db", "inventory-import-request.xml",
                             "datastore-epoch.warning", "datastore-epoch.lock",
                             "database-away"),       # the watcher's open outage: of this Hub, now
}
# The master key's, key-mode switch's, and restore marker's files in every form a writer leaves them (`.new`, a crash's
# `<name>.<pid>.<hex>.tmp`, the `.lock`): the key moves only by key-export, the switch changes only by the root
# command line (I13, I14), so no backup holds one and no restore brings one back.
KEY_FILES = re.compile(
    r"enterprise/(master\.key|key_mode|restore-pending\.xml)(\..*)?|enterprise/(master|key_mode)\.lock"
)
START_COPIES = re.compile(re.escape(config.START_COPY) + r"(?:\..*)?")   # the last known start settings, local
# Exclude interrupted writes as well as the files they would replace, on backup and restore.
EXCLUDE_GLOB = {
    "var/lib/filament-kit": (re.compile(r"profiles/builds/[^/]+\.tmp(/.*)?"),
                             re.compile(r"\.spoolwarden-copy-[^/]*(/.*)?"),  # a stopped copy's folder
                             re.compile(r"datastore-epoch\.warning(?:\..*)?"),
                             re.compile(r"\.database-away\..*\.tmp"), START_COPIES),
    "etc/filament-kit": (KEY_FILES, re.compile(re.escape(config.PRINT_MANAGEMENT_MARKER) + r"(?:\..*)?"),
                         re.compile(re.escape(config.PRINT_ADMISSION_ANCHOR) + r"(?:\..*)?"), START_COPIES),
}
# This Hub's host-bound files in etc/filament-kit: a zip restore keeps the live copies and brings a backup's back only
# with `with_host_files` (moving to a new host). The Enterprise ones always; the base install's (its certificate, the
# setup code, trusted computers and lockout) when Enterprise is on here or in the backup, so a restore with Enterprise
# off on both sides is as it was. enterprise/db, network-lkg.xml, break-glass.xml and the audit spools are in no
# backup (EXCLUDE) and are kept too.
HOST_FILES = (
    "enterprise/database.xml", "enterprise/csr_key.pem", "enterprise/acme_csr_key.pem",
    "enterprise/mtls_ca.pem", "enterprise/network-lkg.xml", "enterprise/break-glass.xml",
    "enterprise/db-ca.pem",    # the restore's own connections need it before apply could make it again
)
HOST_FILES_GLOB = re.compile(r"enterprise/mtls_client\.[^/]+")
BASE_HOST_FILES = ("cert.pem", "key.pem", "setup_code", "setup_code.plain", "setup_trusted.xml", "setup_lockout.xml")
HOST_SPOOLS = (("etc/filament-kit", "enterprise/audit-spool"), ("var/lib/filament-kit", "enterprise/audit-spool"))
BREAK_GLASS = "enterprise/break-glass.xml"
NAME = re.compile(
    r"(filament-kit-backup|spoolwarden-backup|pre-restore)-[A-Za-z0-9-]{1,63}-\d{8}-\d{4}(-\d+)?-v\d+\.\d+\.\d+\.zip(\.enc)?"
)
DAILY = re.compile(r"\d{4}-\d{2}-\d{2}\.tar\.gz(\.enc)?")
PASSWORD_FILE = "backup_password"
MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 1024
SPOOLMAN_USER = "spoolman"
DAMAGED = bio.DAMAGED     # what a damaged or crafted zip may raise: each one is a BackupError (F-112)

SERVICE_READS = {
    "config.json": 0o640, "config.xml": 0o640, "anthropic_key": 0o640, "web_passphrase": 0o640,
    "github_token": 0o640,
    "key.pem": 0o640,                              # root:filament-kit, as the kit writes them
    "local_intake_token": 0o640,                   # the local label reader's bearer token, when set
    "orders.csv": 0o640,                           # the owner's order history, which the Hub reads
}
WORLD_READS = {
    "cert.pem": 0o644, "bambu_hardware.xml": 0o644, "bambu_hardware.xml.previous": 0o644,
    "klipper_hardware.xml": 0o644, "klipper_hardware.xml.previous": 0o644,
}
STATE_OWNER = {"var/lib/filament-kit": "filament-kit", "var/lib/filament-kit-web": "filament-kit-web"}
MASTER_KEY = "enterprise/master.key"
KEY_MODE = "enterprise/key_mode"
ENTERPRISE_DB_DIR = "enterprise/db"
JOB_UPLOAD = re.compile(r"\.restore-\d+\.zip")
PENDING = ".restore-pending.zip"
CONFIRMED = ".restore-pending.sha256"
PENDING_PASSWORD = ".restore-pending.password"


class BackupError(Exception):
    """A backup that cannot be made, read or restored; the message says why, never a value from it."""


class PresentData(BackupError):
    """A database the Hub holds now could not be copied into a backup: it may be damaged or missing."""


class InDemo(BackupError):
    """The demo makes and restores no backup: the message is the demo's "Not in the demo."."""

    def __init__(self):
        super().__init__(demo.NOT_IN_DEMO)


class Unfit(BackupError):
    """A sound backup this kit will not restore (refusal: a newer kit made it, say)."""


class NeedsPassword(BackupError):
    """An encrypted upload could not be opened with the stored password and needs one from the owner."""

    def __init__(self, sha256: str = "", message: str = "this backup is encrypted; enter its password"):
        super().__init__(message)
        self.sha256 = sha256


def password_path() -> Path:
    return config.paths().etc / PASSWORD_FILE


def password_set() -> bool:
    return read_password() is not None


def backups_stalled() -> bool:
    """Every backup is refused now (by hand and nightly): Enterprise is on and no backup password is set, the rule of
    archive.create and nightly_encrypt. The backups list's `backups_stalled`, so the page can say why none is written."""
    from .archive import _modules_here
    return "enterprise" in _modules_here() and not password_set()


def enterprise_backup_note(before, after) -> list[str]:
    """The note for a change that turns Enterprise on while no backup password is set: a backup is refused while
    Enterprise is on without one (archive.create, the nightly unit), so the page and the command line say it then."""
    if "enterprise" in before or "enterprise" not in after or password_set():
        return []
    return ["Enterprise is on, so backups stop until a backup password is set: use the Backups page, or "
            "sudo spoolwarden backup password."]


def read_password() -> str | None:
    try:
        text = bio.read_bytes(password_path(), 64 * 1024).decode("utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def write_password(password: str) -> Path:
    if not isinstance(password, str) or any(c in password for c in ("\r", "\n", "\0")):
        raise ValueError("Backup password must be plain text.")
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"Backup password must be at least {MIN_PASSWORD_LEN} characters.")
    if len(password) > MAX_PASSWORD_LEN:
        raise ValueError(f"Backup password must be at most {MAX_PASSWORD_LEN} characters.")
    return _put_password_file((password + "\n").encode("utf-8"))


def _put_password_file(data: bytes) -> Path:
    """The password file with exactly these bytes, owner only (a restore puts back what it found, as it was)."""
    dest = password_path()
    bio.write_file(dest, data, 0o600, owner_root=True)
    return dest


def remove_password() -> bool:
    return bio.unlink(password_path())


# where a failure's text starts to name something of the user's: a path, a quoted name, an address or a password
_PRIVATE = re.compile(r"""(?i)(?<![\w.])/(?=[\w.~])|\\|://|['"«»“”„]|@|\b\d{1,3}(?:\.\d{1,3}){3}\b|(?:[0-9a-f]{0,4}:){3}"""
                      r"""|\b[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}\b|(?:\bpass(?:word|wd|wort)?|token|\bпароль)\s*[=:]""")
_LEADING_PATH = re.compile(r"^(?:/\S*:\s+)+")    # "/path/to/file: what went wrong": only the path is private
# the failures with words of their own, in the order they are looked for: (what the text holds, the words kept for it)
_KNOWN_FAILURES = tuple((re.compile("(?i)" + found), words) for found, words in (
    (r"pg_dump major version (\d+) is older than server major version (\d+)",
     r"pg_dump major version \1 is older than server major version \2"),
    (r"no space left|errno 28\b|disk quota|no room for the copy|free are needed", "no space left on the disk"),
    (r"permission denied|read-only file system|operation not permitted|errno (?:1|13|30)\b",
     "permission denied or the disk is read-only"),
    (r"connection to server|could not connect|authentication failed|could not translate host",
     "the database did not answer or refused the sign-in"),
))


def plain_reason(error: object) -> str:
    """Why a backup failed, for the event and the Checks row: it never shows a password, an address or a path."""
    text = " ".join((str(error) or type(error).__name__).split())
    for found, words in _KNOWN_FAILURES:
        if match := next(found.finditer(text), None):
            return match.expand(words)
    text = _LEADING_PATH.sub("", text)
    if private := _PRIVATE.search(text):
        text = text[:private.start()]
    return text[:200].rstrip(" :,;-([") or "no plain reason was recorded"


def _emit_event(kind: str, actor: str | None, data: dict[str, str]) -> None:
    if not actor:
        return
    if actor == "hub":
        actor = event_sink.current_actor()
    event_sink.emit_stored(kind, "hub", data, actor=actor)


def _audit_state() -> dict | None:
    try:
        if not datastore_mode.enterprise_auth_forced() and "enterprise" not in modules.enabled(config.load()):
            return None
        from ..enterprise import siem
        return siem.audit_state()
    except Exception:  # noqa: BLE001 - the restore goes on; the notice is a courtesy to the SIEM
        log.warning("restore: SIEM state could not be read", exc_info=True)
        return None


def _audit_restore(before: dict | None) -> None:
    if before is None:
        return
    try:
        from ..enterprise import siem
        siem.notice_restore(before)
    except Exception:  # noqa: BLE001
        log.warning("restore: SIEM notice failed", exc_info=True)


def roots() -> list[tuple[str, Path]]:
    """(name in the zip, folder on this machine)."""
    p = config.paths()
    return [
        ("etc/filament-kit", p.etc),
        ("var/lib/filament-kit", p.state),
        ("var/lib/filament-kit-web", p.web),
        ("etc/filament-kit-station", p.etc.with_name(p.etc.name + "-station")),
    ]


def _env(new: str, old: str, default: str | None = None) -> str | None:
    """The value of a variable read through the backup seam: the `new` name first, then the `old` one, else `default`."""
    value = bio.env(new)
    return value if value is not None else bio.env(old, default)


def spoolman_db() -> Path:
    return Path(_env("SPOOLWARDEN_SPOOLMAN_DB", "FK_SPOOLMAN_DB", "/var/lib/spoolman/spoolman.db"))


def native_db() -> Path:
    return Path(_env("SPOOLWARDEN_NATIVE_INVENTORY_DB", "FK_NATIVE_INVENTORY_DB", "/var/lib/spoolwarden-inventory/inventory.db"))


def meta_db() -> Path:
    """The meta file (field definitions and settings), beside the native store."""
    return native_db().with_name("inventory-meta.db")


def backups_dir() -> Path:
    return config.paths().backups


def host() -> str:
    """This machine's short name, as the setup page shows it, safe for a file name."""
    import socket
    name = socket.gethostname().split(".")[0]
    return re.sub(r"[^A-Za-z0-9-]", "-", name).strip("-")[:63] or "kit"


def _is_root() -> bool:
    return bio.is_root()


def _no_systemd() -> bool:
    return _env("SPOOLWARDEN_NO_SYSTEMD", "FK_NO_SYSTEMD") == "1"


def default_run(cmd: list[str]) -> int:
    return bio.run(cmd)


_names = bio.names
_id_name = bio.id_name


def _ids(owner: str, group: str) -> tuple[int, int] | None:
    """The ids of these names here, or None when either does not exist yet (an apply makes the kit's users)."""
    try:
        import grp
        import pwd
    except ImportError:
        return None
    try:
        return pwd.getpwnam(owner).pw_uid, grp.getgrnam(group).gr_gid
    except KeyError:
        return None


WEBHOOK_DB = "webhook-delivery.sqlite3"  # Restored rules remain dormant until explicitly re-enabled.


def _excluded(root: str, rel: str) -> bool:
    if root == "var/lib/filament-kit" and rel in (WEBHOOK_DB + "-wal", WEBHOOK_DB + "-shm", WEBHOOK_DB + "-journal", "webhook-delivery.lock"):
        return True
    if root == "var/lib/filament-kit" and rel in (".telemetry-history.json.snapshot-lock", "production/.artifact-snapshot.lock"):
        return True
    if any(rel == p or rel.startswith(p + "/") for p in EXCLUDE.get(root, ())):
        return True
    return any(rx.fullmatch(rel) for rx in EXCLUDE_GLOB.get(root, ()))


# The bootstrap set of a converted Hub (DEC-DB-02): root -> (path pattern, class of the data registry). Its backup names
# these in <bootstrap-files> and every other file it holds in <kept-files>. A class that EXCLUDE names is not listed.
_ETC_ROOT = HOST_SPOOLS[0][0]             # the settings root's name in an archive
_STATE_ROOT, _WEB_ROOT = STATE_OWNER      # the Hub state and web state roots' names
BOOTSTRAP_FILES = {     # listed in <bootstrap-files>
    _ETC_ROOT: (
        (re.compile(r"config\.xml"), "S01"),
        (re.compile(r"config\.json"), "S01"),
        (re.compile(re.escape(config.SPLIT_MARKER)), "S01"),
        (re.compile(r"web_passphrase"), "S21"),
        (re.compile(r"enterprise/database\.xml"), "E04"),
        (re.compile(r"cert\.pem"), "E14"),
        (re.compile(r"key\.pem"), "E14"),
        (re.compile(r"enterprise/(acme_)?csr_key\.pem"), "E14"),
        (re.compile(r"enterprise/mtls_ca\.pem"), "E14"),
        (re.compile(r"enterprise/mtls_client\.[^/]+"), "E14"),
        (re.compile(r"bambu_hardware\.xml(\.previous)?"), "S05"),
        (re.compile(r"klipper_hardware\.xml(\.previous)?"), "S05"),
        (re.compile(r"setup_code(\.plain)?"), "S18"),
        (re.compile(r"setup_lockout\.xml"), "S19"),
        (re.compile(r"setup_trusted\.xml"), "S20"),
        (re.compile(r"pending_port"), "S22"),
    ),
    _STATE_ROOT: (
        (re.compile(r"alert-test(/.*)?"), "M01"),
        (re.compile(r"reader-fw(/.*)?"), "M02"),
    ),
    _WEB_ROOT: ((re.compile(r"\.migrated"), "M23"),),
}
_STATION_ROOT = _ETC_ROOT + "-station"    # the station settings root's name in an archive
# The other registry classes a converted Hub still keeps as files (D516): a backup loses none of them.
KEPT_FILES = {       # root -> (path pattern, class)
    _ETC_ROOT: ((re.compile(r"config\.xml\.unreadable"), "S02"),),
    _STATE_ROOT: (
        (re.compile(r"intake_kit_token"), "C32"),
        (re.compile(r"cli_kit_token"), "C33"),
        (re.compile(r"printers/[^/]+/printer-report-[^/]+\.xml"), "M06"),
        (re.compile(r"events/db-high\.xml"), "O04a"),
    ),
    _WEB_ROOT: (
        (re.compile(r"kit_token"), "C31"),
        (re.compile(r"events-outbox\.xml"), "O18"),
        (re.compile(r"events-outbox-rejected\.xml"), "O19"),
    ),
    _STATION_ROOT: (
        (re.compile(r"station_server\.xml"), "C22"),
        (re.compile(r"station_token"), "C23"),
    ),
}


def _bootstrap_class(root: str, rel: str) -> str | None:
    """The registry class of a bootstrap file, or None for a file outside the bootstrap set."""
    return next((code for rx, code in BOOTSTRAP_FILES.get(root, ()) if rx.fullmatch(rel)), None)


def _kept_class(root: str, rel: str) -> str | None:
    """The registry class of a file outside the bootstrap set, or None for an unregistered file."""
    return next((code for rx, code in KEPT_FILES.get(root, ()) if rx.fullmatch(rel)), None)


def _host_bound(root: str, rel: str, base_too: bool) -> bool:
    """`rel` below `root` is one of this Hub's host-bound files (HOST_FILES; BASE_HOST_FILES when `base_too`)."""
    if root != "etc/filament-kit":
        return False
    return rel in HOST_FILES or bool(HOST_FILES_GLOB.fullmatch(rel)) or (base_too and rel in BASE_HOST_FILES)


def _modules_here() -> list[str]:
    """The modules that are on, plus "enterprise" wherever the database is authoritative: a settings file that says
    off, or cannot be read, never drops the database from a backup or a restore."""
    try:
        on = set(modules.enabled(config.load_bootstrap()))
    except (OSError, ValueError):
        on = set()
    if datastore_mode.database_authoritative():
        on |= {"enterprise"}      # not `.add`: backup code keeps that name for archive writers
    return sorted(on)


def _units(mods: Iterable[str]) -> dict[str, str]:
    """Each unit of the modules that are on, and what `systemctl is-enabled` says of it."""
    if _no_systemd():
        return {}
    from .. import apply
    names = sorted({
        f for m in mods if m in modules.MODULES for u in modules.MODULES[m].units
        for f in apply._unit_files(u) if "@" not in f
    })
    return {u: bio.unit_enabled(u) for u in names}


def _base_host_files_kept(m_modules: Iterable[str]) -> bool:
    """The base install's host-bound files are kept when Enterprise is on here or in the backup (fail closed)."""
    if "enterprise" in m_modules:
        return True
    try:
        return "enterprise" in _modules_here()
    except Exception:  # noqa: BLE001 - unreadable settings: keep this Hub's files
        return True


def _octal(mode: int) -> str:
    return f"{mode & 0o7777:04o}"


def _scratch_parent() -> Path | None:
    """Where the decrypted copies of a backup go: the backups folder, not memory-backed tmp."""
    folder = backups_dir()
    return folder if bio.is_dir(folder) else None


def _has_data() -> bool:
    etc = config.paths().etc
    return bio.exists(etc / "config.xml") or bio.exists(etc / "config.json")


def _bad_rel(rel: str) -> bool:
    parts = rel.split("/")
    return (
        not rel or rel.startswith("/") or "\\" in rel or "\0" in rel or len(rel) > MAX_REL
        or any(p in ("", ".", "..") for p in parts)
    )


def _policy(it, folder: tuple[int, int, int] | None = None) -> tuple[str, str, int]:
    """(owner, group, mode) a restored item gets here."""
    if it.kind == "root" and folder is not None:
        return str(folder[0]), str(folder[1]), folder[2] & 0o2755
    if it.kind == "root" and it.root.startswith("etc/"):    # the restore makes it: as the owner and mode table says
        made = bio.perms_lookup(it.root, "")    # None for a root the table does not name
        if made is not None:
            return made
    if it.kind != "root" and (it.path == "enterprise" or it.path.startswith("enterprise/")):
        table_perm = bio.perms_lookup(it.root, it.path)
        if table_perm is not None:
            return table_perm
    if it.root in STATE_OWNER:
        user = STATE_OWNER[it.root]
        return user, user, it.mode & (0o777 if it.kind != "file" else 0o666)
    if it.kind == "root":
        return "root", "root", 0o755
    if it.kind == "dir":
        if it.root == "etc/filament-kit" and (it.path == "enterprise" or it.path.startswith("enterprise/")):
            if it.path in ("enterprise/db", "enterprise/audit-spool") or it.path.startswith("enterprise/db/"):
                return "root", "root", 0o700
            return "root", "filament-kit", 0o750
        return "root", "root", 0o700
    if it.root == "etc/filament-kit":
        if it.path.startswith("enterprise/"):
            if (
                it.path in ("enterprise/csr_key.pem", "enterprise/acme_csr_key.pem")
                or it.path.endswith(".lock")
                or it.path.startswith("enterprise/db/")
                or it.path.startswith("enterprise/audit-spool/")
            ):
                return "root", "root", 0o600
            if it.path == "enterprise/mtls_ca.pem":
                return "root", "filament-kit", 0o644
            return "root", "filament-kit", 0o640
        if "/" not in it.path:
            if it.path in SERVICE_READS:
                return "root", "filament-kit", SERVICE_READS[it.path]
            if it.path in WORLD_READS:
                return "root", "root", WORLD_READS[it.path]
        table_perm = bio.perms_lookup(it.root, it.path)    # the program's own files the two lists do not name
        if table_perm is not None:
            return table_perm
    return "root", "root", 0o600


class _PathKey(NamedTuple):
    item: object
    folder: tuple[int, int, int] | None = None


def _decide(key: _PathKey) -> tuple[int, tuple[int, int] | None, bool]:
    it = key.item
    owner, group, mode = _policy(it, key.folder)
    mode &= 0o2777 if it.kind == "root" else 0o777
    ids = None
    missing = False
    if _is_root():
        if owner.isdigit() and group.isdigit():
            ids = (int(owner), int(group))
        else:
            ids = _ids(owner, group) or (_ids(owner, owner) if group != owner else None)
        missing = ids is None
    return mode, ids, missing


def _perms_apply(path_key: _PathKey, fd: int) -> bool:
    mode, ids, missing = _decide(path_key)
    bio.fchmod(fd, mode)
    if ids is not None:
        bio.fchown(fd, *ids)
    return not missing


def _own(base: Path, it, folder: tuple[int, int, int] | None = None) -> bool:
    key = _PathKey(it, folder)
    path = base / it.path if it.path else base
    if not safe_fs.supported():
        mode, ids, missing = _decide(key)
        bio.plain_chmod_chown(path, mode, ids)
        return not missing
    fd = safe_fs.open_node(path, base=base, allowed=safe_fs.owners(STATE_OWNER.get(it.root)))
    try:
        return _perms_apply(key, fd)
    finally:
        bio.close(fd)
