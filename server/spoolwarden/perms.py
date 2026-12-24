"""Who owns the kit's root-written files and their modes: ONE table, used by every writer, by `modules apply` and by a
restore (P2: F-075, F-077, F-114).

A path is named by its key: `etc/<name below the settings folder>` or `state/<name below the state folder>` (the
folders themselves are `etc` and `state/<sub>`). The first entry whose pattern (fnmatch) matches the key gives the
owner, group and mode. Owners and groups are user and group names: `root` (uid/gid 0) or the kit's service account
(config.KIT_USER), which owns the state folder.

  - the settings folder keeps its setgid bit (2750): files root writes there keep the filament-kit group, so the Hub
    can read them (install.sh);
  - root's own files (setup code, the seals, the pending ACME and CSR keys, a master key being rotated in, and every
    lock file in the settings folder) are root:root 0600: never handed to the service user or its group;
  - the files the Hub reads are root:filament-kit (0640, or 0644 for a certificate);
  - state files are the service user's: it writes them.

`apply(path_key, fd)` sets a descriptor to its entry (fchown as root, then fchmod: a chown may clear set-id bits);
`fix(path)` does the same through descriptors from the trusted root (safe_fs), never through a link; `check` lists
how an lstat differs. No Windows: there a writer keeps its own modes (`supported()`)."""
from __future__ import annotations

import fnmatch
import os
import stat
from pathlib import Path
from typing import NamedTuple

from . import config


class Perm(NamedTuple):
    owner: str          # a user name: "root" or config.KIT_USER
    group: str          # a group name: "root" or config.KIT_USER (the kit's group)
    mode: int           # with the set-id bits it keeps (the settings folder's setgid)


ROOT, KIT = "root", config.KIT_USER
_ROOT_ONLY = Perm(ROOT, ROOT, 0o600)
_HUB_READS = Perm(ROOT, KIT, 0o640)
_STATE = Perm(KIT, KIT, 0o640)
_STATE_PRIVATE = Perm(KIT, KIT, 0o600)

# (pattern of a path key, its owner, group and mode); the first match wins, so a narrow pattern comes first
TABLE: tuple[tuple[str, Perm], ...] = (
    # ---- the settings folder (/etc/filament-kit): root's; only root writes here
    ("etc", Perm(ROOT, KIT, 0o2750)),
    ("etc/config.xml", _HUB_READS),
    ("etc/config.json", _HUB_READS),
    (f"etc/{config.SPLIT_MARKER}", _HUB_READS),
    (f"etc/{config.START_COPY}", _HUB_READS),             # the last known start settings, no secret
    (f"etc/{config.PRINT_ADMISSION_ANCHOR}", _HUB_READS),  # Admission checks read the root-owned host epoch.
    (f"etc/{config.PRINT_MANAGEMENT_MARKER}", _HUB_READS),  # Committed local activation is service-readable.
    ("etc/config.xml.unreadable*", _HUB_READS),          # a set-aside copy keeps what config.xml had
    ("etc/.config-save.lock", _ROOT_ONLY),                # the settings' save lock (F-102)
    ("etc/.listener.lock", _ROOT_ONLY),                   # held while the Klipper listener's printers are changed
    ("etc/anthropic_key", _HUB_READS),
    ("etc/web_passphrase", _HUB_READS),
    ("etc/github_token", _HUB_READS),
    ("etc/local_intake_token", _HUB_READS),
    ("etc/key.pem", _HUB_READS),
    ("etc/key.pem.bak", _HUB_READS),
    ("etc/cert.pem", Perm(ROOT, KIT, 0o644)),
    ("etc/cert.pem.bak", Perm(ROOT, KIT, 0o644)),
    ("etc/bambu_hardware.xml*", Perm(ROOT, ROOT, 0o644)),
    ("etc/klipper_hardware.xml*", Perm(ROOT, ROOT, 0o644)),
    ("etc/inventory-api-clients.xml", Perm(ROOT, ROOT, 0o644)),  # the compatible API client list (inventory_api_clients.py)
    ("etc/setup_code", _ROOT_ONLY),
    ("etc/setup_code.plain", _ROOT_ONLY),
    ("etc/setup_lockout.xml", _ROOT_ONLY),
    ("etc/setup_lockout.lock", _ROOT_ONLY),
    ("etc/setup_lockout", _ROOT_ONLY),                    # the development builds' JSON form (removed by --new)
    ("etc/setup_trusted.xml", _ROOT_ONLY),
    ("etc/job.lock", _ROOT_ONLY),
    ("etc/job_run", _ROOT_ONLY),                          # the id of the job run about to start (helper/_jobs.py)
    ("etc/demo.lock", _HUB_READS),                        # the demo's lock: root makes it, the Hub flocks it read-only
    ("etc/pending_port", _ROOT_ONLY),
    ("etc/corrections-send.xml", _ROOT_ONLY),             # the reviewed corrections a send job takes (reader_corrections.py)
    ("etc/backup_password", _ROOT_ONLY),                  # the backups' password (backup.py)
    ("etc/reader-setup.xml", _ROOT_ONLY),                 # a pending reader flash (reader_flash.py), and its old forms
    ("etc/reader-setup.json", _ROOT_ONLY),
    ("etc/reader-setup.json.sha256", _ROOT_ONLY),
    ("etc/reader-ota.pub", Perm(ROOT, ROOT, 0o644)),      # an operator's OTA public key (reader_setup.py reads it)
    ("etc/root-mfa", Perm(ROOT, ROOT, 0o700)),            # root's second-factor key (enterprise/root_mfa.py)
    ("etc/root-mfa/*", _ROOT_ONLY),
    # ---- the Enterprise settings (/etc/filament-kit/enterprise): the group may read, never write
    ("etc/enterprise", Perm(ROOT, KIT, 0o750)),
    ("etc/enterprise/*.lock", _ROOT_ONLY),                # root's locks: never the service user's (F-077)
    ("etc/enterprise/acme_csr_key.pem", _ROOT_ONLY),
    ("etc/enterprise/csr_key.pem", _ROOT_ONLY),
    ("etc/enterprise/master.key.new", _ROOT_ONLY),        # becomes master.key's entry when it is committed
    ("etc/enterprise/master.key", _HUB_READS),
    ("etc/enterprise/master.key.unusable*", _ROOT_ONLY),  # a damaged key file, kept aside (secrets_store)
    ("etc/enterprise/web.key", _ROOT_ONLY),               # the web unit's own key: systemd hands it over
    ("etc/enterprise/key_mode", _ROOT_ONLY),              # the I13 switch: root writes and reads it (secrets_store)
    ("etc/enterprise/mtls_ca.pem", Perm(ROOT, KIT, 0o644)),
    ("etc/enterprise/mtls_client.pem", _HUB_READS),       # the loopback health check's client pair (__main__.py)
    ("etc/enterprise/mtls_client.key", _HUB_READS),
    ("etc/enterprise/setup_code_fallback", _HUB_READS),
    ("etc/enterprise/database.xml", _HUB_READS),          # PG connection config (no secrets)
    ("etc/enterprise/db-ca.pem", Perm(ROOT, KIT, 0o644)),  # the copy of a remote server's CA (store/server_ca.py)
    ("etc/enterprise/break-glass.xml", _HUB_READS),       # root break-glass switch
    ("etc/enterprise/network-lkg.xml", _HUB_READS),       # the last known network policy, for an outage
    ("etc/enterprise/restore-pending.xml", _HUB_READS),   # restore-in-progress host marker
    ("etc/enterprise/last-drill.xml", _HUB_READS),        # the last restore drill's result (store/drill.py)
    ("etc/enterprise/db", Perm(ROOT, ROOT, 0o700)),       # remote PG credentials (systemd LoadCredential)
    ("etc/enterprise/db/*", _ROOT_ONLY),
    ("etc/enterprise/audit-spool", Perm(ROOT, ROOT, 0o700)),
    ("etc/enterprise/audit-spool/*", _ROOT_ONLY),
    # ---- the Enterprise state (/var/lib/filament-kit/enterprise): the service user's
    ("state/enterprise", Perm(KIT, KIT, 0o750)),
    ("state/enterprise/*.lock", _STATE_PRIVATE),
    ("state/enterprise/audit-spool", Perm(KIT, KIT, 0o700)),
    ("state/enterprise/audit-spool/*", _STATE_PRIVATE),
    ("state/enterprise/db", Perm(KIT, KIT, 0o700)),
    ("state/enterprise/db/*", _STATE_PRIVATE),
    # ---- the event store (/var/lib/filament-kit/events): the service user's; the web unit reads it
    ("state/events", Perm(KIT, KIT, 0o750)),
    ("state/events/*", Perm(KIT, KIT, 0o644)),
)


def supported() -> bool:
    return os.name != "nt" and hasattr(os, "fchown")


def _roots() -> tuple[tuple[str, Path], ...]:
    p = config.paths()
    return ("etc", Path(os.path.abspath(p.etc))), ("state", Path(os.path.abspath(p.state)))


def key_of(path) -> str | None:
    """The key of `path` (by name, no link resolved): `etc/...` or `state/...`; None outside both folders."""
    p = Path(os.path.abspath(path))
    for name, root in _roots():
        if p == root:
            return name
        if root in p.parents:
            return name + "/" + p.relative_to(root).as_posix()
    return None


def lookup(path_key: str | None) -> Perm | None:
    """The entry for `path_key`, None when the table has none."""
    if not path_key:
        return None
    for pattern, perm in TABLE:
        if fnmatch.fnmatchcase(path_key, pattern):
            return perm
    return None


def get(path_key: str) -> Perm:
    perm = lookup(path_key)
    if perm is None:
        raise KeyError(f"{path_key} is not in the owner and mode table (perms.TABLE)")
    return perm


def _uid(name: str) -> int | None:
    return 0 if name == ROOT else config.uid_of(name)


def _gid(name: str) -> int | None:
    if name == ROOT:
        return 0
    try:
        import grp
        return grp.getgrnam(name).gr_gid
    except (ImportError, KeyError):
        return None


def ids(perm: Perm) -> tuple[int, int]:
    """(uid, gid) of an entry, -1 for a user or group this host does not have (left as it is)."""
    uid, gid = _uid(perm.owner), _gid(perm.group)
    return (-1 if uid is None else uid), (-1 if gid is None else gid)


def _is_root() -> bool:
    return getattr(os, "geteuid", lambda: -1)() == 0


def apply(path_key: str, fd: int) -> None:
    """Give the open file or folder `fd` the owner (as root), group and mode of `path_key` (KeyError when the table has
    no entry). Through the descriptor only; nothing is changed that already matches. A process that is not really root
    keeps its own owner where the kernel refuses the chown (as before the table); root's refusal is raised."""
    perm = get(path_key)
    st = os.fstat(fd)
    if _is_root():
        uid, gid = ids(perm)
        uid = -1 if uid in (-1, st.st_uid) else uid
        gid = -1 if gid in (-1, st.st_gid) else gid
        if uid != -1 or gid != -1:
            try:
                os.fchown(fd, uid, gid)
            except PermissionError:
                from . import safe_fs
                if safe_fs.really_root():
                    raise
            st = os.fstat(fd)
    if stat.S_IMODE(st.st_mode) != perm.mode:
        os.fchmod(fd, perm.mode)


def fix(path, path_key: str | None = None) -> Perm | None:
    """Give `path` its entry through descriptors from its trusted root (safe_fs.change: never a link, a hard-linked
    file or a FIFO). `path_key`: the entry to use when it is not `path`'s own (a file about to be renamed to it). None
    (nothing changed) when the table has no entry. Nothing is changed where supported() is False (Windows)."""
    from . import safe_fs
    perm = lookup(path_key or key_of(path))
    if perm is None or not supported():
        return perm
    if _is_root():
        uid, gid = ids(perm)
        if uid != -1 or gid != -1:
            try:
                safe_fs.change(path, uid=uid, gid=gid)
            except PermissionError:             # as in apply: only a process that is not really root goes on
                if safe_fs.really_root():
                    raise
    safe_fs.change(path, mode=perm.mode)
    return perm


def check(path_key: str, st: os.stat_result) -> list[str]:
    """How an lstat of the file at `path_key` differs from its entry (owner and group only where this host has them);
    [] when it matches."""
    perm = get(path_key)
    out = []
    if stat.S_IMODE(st.st_mode) != perm.mode:
        out.append(f"mode {stat.S_IMODE(st.st_mode):o}, not {perm.mode:o}")
    uid, gid = ids(perm)
    if uid != -1 and st.st_uid != uid:
        out.append(f"owner uid {st.st_uid}, not {perm.owner}")
    if gid != -1 and st.st_gid != gid:
        out.append(f"group gid {st.st_gid}, not {perm.group}")
    return out
