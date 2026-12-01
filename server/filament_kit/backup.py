"""A whole-kit backup as one standard zip, and the restore that brings a fresh install back to the deployed state.

The zip: `manifest.xml` (format 1: kit version, API version, host, date, modules, the units' enable state, and every
folder and file with its mode, owner, group and sha256), the Spoolman database (`spoolman/spoolman.db`, an online
copy), and `files/<root>/<path>` for each root folder below. Left out: what is downloaded again (the uploaded Bambu
system presets, earlier library versions), half-written builds, a restore's own upload, the releases and the program
(/opt), logs and /var/backups.

Restore (`restore`): checks every hash first and refuses a backup from a newer kit, keeps a backup of what is there,
stops the kit, puts each root folder back by extracting into an empty folder beside it and swapping (a failure swaps
everything back), puts the Spoolman database back, runs `modules apply` (which installs and starts the recorded
modules), gives the files their owners once the apply has made the users, and runs `status`. Onto another host
name the certificate is made again, so phones and the PC sync pair again.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import socket
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, NamedTuple

# Every file this module reads, writes, renames, removes or changes goes through backup_io (descriptor-anchored, the one
# wrapper) or safe_fs / nofollow; server/tests/test_enterprise_c2_f_backup.py fails on any other way in (P1).
from . import (API_VERSION, __version__, backup_crypt, config, demo, event_sink, events, modules, nofollow, output,
    release, safe_fs)
from . import backup_io as bio

log = logging.getLogger(__name__)

FORMAT = "1"
WRAPPER = "/usr/local/bin/spoolwarden"
PREFIX = "filament-kit-backup"
PRE_RESTORE = "pre-restore"
NEW, OLD = ".fk-restore-new", ".fk-restore-old"
MAX_MANIFEST = 16 * 2**20
MAX_REL = 1024                 # the longest path below a root a backup holds (verify refuses longer; the walk skips it)
MAX_TOTAL = 8 * 2**30          # what a zip may unpack to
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
    "etc/filament-kit": ("backup_password", "reader-setup.json", "reader-setup.xml", "enterprise/session_seals.xml",
                         "enterprise/session_seals.lock", "enterprise/master.key", "enterprise/master.key.new",
                         "enterprise/key_mode", "enterprise/db", "enterprise/restore-pending.xml",
                         "enterprise/break-glass.xml", "enterprise/network-lkg.xml", "enterprise/setup_code_fallback",
                         "enterprise/audit-spool", ROOT_MFA),
    "var/lib/filament-kit": ("profiles/live/system", "library/versions", UPLOAD, "enterprise/audit-spool"),
}
# The master key's, key-mode switch's, and restore marker's files in every form a writer leaves them (`.new`, a crash's
# `<name>.<pid>.<hex>.tmp`, the `.lock`): the key moves only by key-export, the switch changes only by the root
# command line (I13, I14), so no backup holds one and no restore brings one back.
KEY_FILES = re.compile(
    r"enterprise/(master\.key|key_mode|restore-pending\.xml)(\..*)?|enterprise/(master|key_mode)\.lock"
)
EXCLUDE_GLOB = {"var/lib/filament-kit": (re.compile(r"profiles/builds/[^/]+\.tmp(/.*)?"),),
                "etc/filament-kit": (KEY_FILES,)}
# This Hub's host-bound files in etc/filament-kit: a zip restore keeps the live copies and brings a backup's back only
# with `with_host_files` (moving to a new host). The Enterprise ones always; the base install's (its certificate, the
# setup code, trusted computers and lockout) when Enterprise is on here or in the backup, so a restore with Enterprise
# off on both sides is as it was. enterprise/db, network-lkg.xml, break-glass.xml and the audit spools are in no
# backup (EXCLUDE) and are kept too.
HOST_FILES = ("enterprise/database.xml", "enterprise/csr_key.pem", "enterprise/acme_csr_key.pem",
              "enterprise/mtls_ca.pem", "enterprise/network-lkg.xml", "enterprise/break-glass.xml")
HOST_FILES_GLOB = re.compile(r"enterprise/mtls_client\.[^/]+")
BASE_HOST_FILES = ("cert.pem", "key.pem", "setup_code", "setup_code.plain", "setup_trusted.xml", "setup_lockout.xml")
HOST_SPOOLS = (("etc/filament-kit", "enterprise/audit-spool"), ("var/lib/filament-kit", "enterprise/audit-spool"))
BREAK_GLASS = "enterprise/break-glass.xml"
NAME = re.compile(r"(filament-kit-backup|spoolwarden-backup|pre-restore)-[A-Za-z0-9-]{1,63}-\d{8}-\d{4}(-\d+)?-v\d+\.\d+\.\d+\.zip(\.enc)?")
DAILY = re.compile(r"\d{4}-\d{2}-\d{2}\.tar\.gz(\.enc)?")
PASSWORD_FILE = "backup_password"
MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 1024


class BackupError(Exception):
    """A backup that cannot be made, read or restored; the message says why, never a value from it."""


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


def _emit_event(kind: str, actor: str | None, data: dict[str, str]) -> None:
    if not actor:
        return
    if actor == "hub":                  # the default: the request's own actor (the page, the command line) when it has one
        actor = event_sink.current_actor()
    # through the sink (the store when this process has none): the audit rules apply and the Hub forwards it
    event_sink.emit_stored(kind, "hub", data, actor=actor)


def _audit_state() -> dict | None:
    if "enterprise" not in modules.enabled(config.load()):
        return None
    try:
        from .enterprise import siem
        return siem.audit_state()
    except Exception:  # noqa: BLE001 - the restore goes on; the notice is a courtesy to the SIEM
        log.warning("restore: SIEM state could not be read", exc_info=True)
        return None


def _audit_restore(before: dict | None) -> None:
    if before is None:
        return
    try:
        from .enterprise import siem
        siem.notice_restore(before)
    except Exception:  # noqa: BLE001
        log.warning("restore: SIEM notice failed", exc_info=True)


def roots() -> list[tuple[str, Path]]:
    """(name in the zip, folder on this machine)."""
    p = config.paths()
    return [("etc/filament-kit", p.etc), ("var/lib/filament-kit", p.state), ("var/lib/filament-kit-web", p.web),
            ("etc/filament-kit-station", p.etc.with_name(p.etc.name + "-station"))]


def spoolman_db() -> Path:
    return Path(bio.env("FK_SPOOLMAN_DB", "/var/lib/spoolman/spoolman.db"))


def backups_dir() -> Path:
    return config.paths().backups


def host() -> str:
    """This machine's short name, as the setup page shows it, safe for a file name."""
    name = socket.gethostname().split(".")[0]
    return re.sub(r"[^A-Za-z0-9-]", "-", name).strip("-")[:63] or "kit"


def _is_root() -> bool:
    return bio.is_root()


def _no_systemd() -> bool:
    return bio.env("FK_NO_SYSTEMD") == "1"


def default_run(cmd: list[str]) -> int:
    return bio.run(cmd)


# ---------------------------------------------------------------- owners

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


# ---------------------------------------------------------------- writing

def _excluded(root: str, rel: str) -> bool:
    if any(rel == p or rel.startswith(p + "/") for p in EXCLUDE.get(root, ())):
        return True
    return any(rx.fullmatch(rel) for rx in EXCLUDE_GLOB.get(root, ()))


def _host_bound(root: str, rel: str, base_too: bool) -> bool:
    """`rel` below `root` is one of this Hub's host-bound files (HOST_FILES; BASE_HOST_FILES when `base_too`)."""
    if root != "etc/filament-kit":
        return False
    return rel in HOST_FILES or bool(HOST_FILES_GLOB.fullmatch(rel)) or (base_too and rel in BASE_HOST_FILES)


def _base_host_files_kept(m_modules: Iterable[str]) -> bool:
    """The base install's host-bound files are kept when Enterprise is on here or in the backup (fail closed: settings
    that cannot be read count as on)."""
    if "enterprise" in m_modules:
        return True
    try:
        return "enterprise" in _modules_here()
    except Exception:  # noqa: BLE001 - unreadable settings: keep this Hub's files
        return True


def _octal(mode: int) -> str:
    return f"{mode & 0o7777:04o}"


class _Writer:
    def __init__(self, fh):
        self.zf = bio.zip_writer(fh)
        self.root = bio.Element("filament-kit-backup", format=FORMAT)
        self.files = bio.SubElement(self.root, "files")

    def folder(self, root: str, rel: str, mode: int, owner: str, group: str) -> None:
        tag = "root" if rel == "" else "dir"
        el = bio.SubElement(self.files, tag, root=root, mode=_octal(mode), owner=owner, group=group)
        if rel:
            el.set("path", rel)

    def enter(self, root: str, rel: str, fd: int) -> None:
        """The walk is in the folder `rel` (its read descriptor `fd`): the zip keeps nothing more of it."""

    def stream(self, name: str, src, mtime: float, mode: int) -> tuple[str, int]:
        # ZIP dates start at 1980 in local time: clamp the date itself, as 1980-01-01 UTC is 1979 west of Greenwich
        zi = bio.ZipInfo(name, date_time=max(time.localtime(max(mtime, 0))[:6], (1980, 1, 1, 0, 0, 0)))
        zi.compress_type = bio.ZIP_DEFLATED
        zi.external_attr = (0o100000 | (mode & 0o777)) << 16
        h = hashlib.sha256()
        with bio.member(self.zf, zi, "w", force_zip64=True) as out:
            n = bio.copy_stream(src, out, hasher=h)
        return h.hexdigest(), n

    def file(self, root: str, rel: str, src, mtime: float, mode: int, owner: str, group: str) -> None:
        sha, size = self.stream(f"files/{root}/{rel}", src, mtime, mode)
        bio.SubElement(self.files, "file", root=root, path=rel, sha256=sha, size=str(size), mode=_octal(mode),
                       owner=owner, group=group)

    def spoolman(self, src, mtime: float, mode: int, owner: str, group: str, like: bio.StatResult | None = None) -> None:
        sha, size = self.stream("spoolman/spoolman.db", src, mtime, mode)
        bio.SubElement(self.root, "spoolman", sha256=sha, size=str(size), mode=_octal(mode), owner=owner, group=group)

    def enterprise_db(self, src, manifest) -> None:
        sha, size = self.stream("enterprise/spoolwarden.dump", src, time.time(), 0o600)
        el = bio.enterprise_dump_manifest_element(manifest)
        el.set("sha256", sha)
        el.set("size", str(size))
        self.root.append(el)

    def finish(self, *, kit: str, created: float, mods: Iterable[str], units: dict[str, str], source: str) -> None:
        r = self.root
        r.set("kit", kit)
        r.set("api", str(API_VERSION))
        r.set("host", host())
        r.set("created", time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(created)))
        r.set("source", source)
        el = bio.SubElement(r, "modules")
        for m in sorted(mods):
            bio.SubElement(el, "module", name=m)
        el = bio.SubElement(r, "units")
        for u, state in sorted(units.items()):
            bio.SubElement(el, "unit", name=u, enabled=state)
        bio.indent(r)
        self.zf.writestr("manifest.xml", bio.tostring(r, encoding="utf-8", xml_declaration=True) + b"\n")
        self.zf.close()


_ACL_TAGS = {0x01: "user", 0x02: "user", 0x04: "group", 0x08: "group", 0x10: "mask", 0x20: "other"}


def _acl_text(blob: bytes) -> str | None:
    """A POSIX ACL as the kernel keeps it (system.posix_acl_*: version 2, then tag, permissions, id per entry) in the
    text form GNU tar keeps in SCHILY.acl.* (acl_from_text reads it back); None when it is not one."""
    if len(blob) < 4 or (len(blob) - 4) % 8 or int.from_bytes(blob[:4], "little") != 2:
        return None
    out = []
    for off in range(4, len(blob), 8):
        tag, perm = int.from_bytes(blob[off:off + 2], "little"), blob[off + 2]
        ident = int.from_bytes(blob[off + 4:off + 8], "little")
        kind = _ACL_TAGS.get(tag)
        if kind is None:
            return None
        who = _id_name(ident, user=tag == 0x02) if tag in (0x02, 0x08) else ""
        out.append(f"{kind}:{who}:" + "".join(c if perm & b else "-" for c, b in (("r", 4), ("w", 2), ("x", 1))))
    return ",".join(out)


def _pax_attrs(fd: int, folder: bool) -> dict[str, str]:
    """The ACLs and extended attributes of the open file or folder `fd`, as GNU tar's --acls --xattrs keep them (the
    web unit's grants, filament_kit/web_access.py). Nothing where the system has none."""
    out: dict[str, str] = {}
    for n, value in bio.xattrs_fd(fd):
        if n == "system.posix_acl_access" or (folder and n == "system.posix_acl_default"):
            text = _acl_text(value)
            if text:
                out["SCHILY.acl.access" if n.endswith("access") else "SCHILY.acl.default"] = text
        elif not n.startswith("system.posix_acl"):
            out[f"SCHILY.xattr.{n}"] = value.decode("utf-8", "surrogateescape")
    return out


class _TarWriter:
    """The nightly's tar.gz (install/backup.sh), written by the same walk as the zip (`_walk`): every folder entered
    below its parent's descriptor without following a link, a file read only when it is a regular file with one name
    through a descriptor (whatever fs.protected_hardlinks says: no line-based exclusion list, no find before tar,
    F-098), the EXCLUDE names left out, the master key never in it (I14). A folder is written when it is entered, with
    its ACLs and extended attributes; a file is copied to `scratch` first, so its size is what was read."""

    def __init__(self, fh, scratch: Path):
        self.tf = bio.tar_writer(fh)
        self.scratch = scratch

    def folder(self, root: str, rel: str, mode: int, owner: str, group: str) -> None:
        pass                    # written by enter, once the walk has the folder's own descriptor

    def enter(self, root: str, rel: str, fd: int) -> None:
        st = bio.fstat(fd)
        ti = self._info(f"{root}/{rel}" if rel else root, st, bio.DIRTYPE)
        ti.pax_headers = _pax_attrs(fd, True)
        self.tf.addfile(ti)

    def _info(self, name: str, st: bio.StatResult, kind: bytes) -> bio.TarInfo:
        ti = bio.TarInfo(name)
        ti.type = kind
        ti.mode = stat.S_IMODE(st.st_mode)
        ti.uid, ti.gid = st.st_uid, st.st_gid
        ti.uname, ti.gname = _names(st)
        ti.mtime = int(st.st_mtime)
        return ti

    def _add(self, name: str, src, like: bio.StatResult | None = None) -> None:
        """`src` as the member `name`, with its own metadata (or that of `like`, the file it is a copy of)."""
        st = bio.fstat(src.fileno())
        attrs = {} if like is not None else _pax_attrs(src.fileno(), False)
        with bio.spooled(self.scratch) as tmp:
            bio.copy_stream(src, tmp)
            ti = self._info(name, like if like is not None else st, bio.REGTYPE)
            ti.size = tmp.tell()
            ti.pax_headers = attrs
            tmp.seek(0)
            self.tf.addfile(ti, tmp)

    def file(self, root: str, rel: str, src, mtime: float, mode: int, owner: str, group: str) -> None:
        self._add(f"{root}/{rel}", src)

    def spoolman(self, src, mtime: float, mode: int, owner: str, group: str, like: bio.StatResult | None = None) -> None:
        self._add("spoolman.db", src, like)

    def enterprise_db(self, src, manifest) -> None:
        self._add("enterprise/spoolwarden.dump", src)
        meta = bio.enterprise_dump_manifest_bytes(manifest)
        ti = bio.TarInfo("enterprise/spoolwarden.dump.manifest.xml")
        ti.type = bio.REGTYPE
        ti.mode = 0o600
        ti.size = len(meta)
        ti.mtime = int(time.time())
        self.tf.addfile(ti, bio.BytesIO(meta))

    def finish(self, **_kw) -> None:
        self.tf.close()


def _modules_here() -> list[str]:
    try:
        return sorted(modules.enabled(config.load()))
    except (OSError, ValueError):
        return []


def _units(mods: Iterable[str]) -> dict[str, str]:
    """Each unit of the modules that are on, and what `systemctl is-enabled` says of it."""
    if _no_systemd():
        return {}
    from . import apply
    names = sorted({f for m in mods if m in modules.MODULES for u in modules.MODULES[m].units
                    for f in apply._unit_files(u) if "@" not in f})
    return {u: bio.unit_enabled(u) for u in names}


def _walk_one(w: _Writer, name: str, dfd: int, rel_dir: str) -> list[tuple[str, bio.StatResult, str]]:
    """One folder of `_walk` through its descriptor `dfd`, as os.walk lists it (its folders, then its files); the
    folders to go into next, with what lstat saw of each. A file is read only when it is a regular file with one name
    opened without following a link (X-01)."""
    try:
        rfd = safe_fs.reopen_dir(dfd, rel_dir or name)
        try:
            entries = sorted(bio.listdir_fd(rfd))
        except BaseException:
            bio.close(rfd)
            raise
    except OSError as e:            # as os.walk: a folder that cannot be listed is left out, said in the log
        nofollow.skipped(f"{name}/{rel_dir}" if rel_dir else name, f"not listed, the walk stops here ({e.strerror or e})")
        return []
    try:
        w.enter(name, rel_dir, rfd)     # the nightly's folder entry, with its ACLs (a write error stops the backup)
    finally:
        bio.close(rfd)
    folders, files = [], []
    for e in entries:
        st = nofollow.lstat_at(e, dfd)
        if st is None:
            continue
        (folders if stat.S_ISDIR(st.st_mode) else files).append((e, st))
    keep = []
    for d, dst in folders:
        rel = f"{rel_dir}/{d}" if rel_dir else d
        if _excluded(name, rel):
            continue
        if _bad_rel(rel):           # a name or depth the restore refuses would make the whole backup unrestorable
            nofollow.skipped(f"{name}/{rel}", f"a path a restore refuses (longer than {MAX_REL} characters or a bad name)")
            continue
        w.folder(name, rel, dst.st_mode, *_names(dst))
        keep.append((d, dst, rel))
    for f, fst in files:
        rel = f"{rel_dir}/{f}" if rel_dir else f
        if _excluded(name, rel):
            continue
        if not stat.S_ISREG(fst.st_mode):
            continue        # sockets, links: nothing to keep
        if _bad_rel(rel):
            nofollow.skipped(f"{name}/{rel}", f"a path a restore refuses (longer than {MAX_REL} characters or a bad name)")
            continue
        fd = nofollow.open_node(f, dfd, f"{name}/{rel}", dirs=False)
        if fd is None:
            continue        # a link, a hard link or a swap: logged, nothing read through it
        with bio.fdopen(fd, "rb") as src:
            got = bio.fstat(src.fileno())
            if (got.st_dev, got.st_ino) != (fst.st_dev, fst.st_ino):
                nofollow.skipped(f"{name}/{rel}", "changed while it was being read")
                continue
            w.file(name, rel, src, fst.st_mtime, fst.st_mode, *_names(fst))
    return keep


def _walk_fd(w: _Writer, name: str, top: int) -> None:
    """`_walk` below the root folder `top`, in os.walk's order, with an explicit stack (no recursion: any depth of
    folders the service user makes is walked, X-01). Each folder is entered by name below its parent's descriptor
    without following a link and must still be the folder that was listed. A parent's descriptor is closed as soon as
    none of its folders is left to enter, so a chain of folders holds a few descriptors, not one per level."""
    frames: list[list] = [[top, False, _walk_one(w, name, top, ""), 0]]   # [fd, close it, folders, next]
    try:
        while frames:
            fr = frames[-1]
            if fr[3] >= len(fr[2]):
                frames.pop()
                if fr[1]:
                    bio.close(fr[0])
                continue
            d, dst, rel = fr[2][fr[3]]
            fr[3] += 1
            try:
                sub = safe_fs.open_dir_at(fr[0], d, dst, f"{name}/{rel}")
            except OSError as e:
                nofollow.skipped(f"{name}/{rel}", f"not walked ({e.strerror or e})")
                continue
            if fr[3] >= len(fr[2]):         # nothing more to enter in the parent: let it go now
                frames.pop()
                if fr[1]:
                    bio.close(fr[0])
            frames.append([sub, True, [], 0])
            frames[-1][2] = _walk_one(w, name, sub, rel)
    finally:
        for fr in frames:
            if fr[1]:
                bio.close(fr[0])


def _walk(w: _Writer) -> None:
    if safe_fs.supported():
        for name, base in roots():
            try:
                dfd = safe_fs.open_dir(base)
            except OSError:         # missing, a link or not a folder: nothing to keep
                continue
            try:
                st = bio.fstat(dfd)
                w.folder(name, "", st.st_mode, *_names(st))
                _walk_fd(w, name, dfd)
            finally:
                bio.close(dfd)
        return
    for name, base in roots():       # Windows (tests): by name, no link followed
        for kind, rel, st in bio.plain_walk(base, lambda rel, name=name: _excluded(name, rel)):
            if kind == "file":
                with bio.plain_open_file(base / rel) as src:
                    w.file(name, rel, src, st.st_mtime, st.st_mode, *_names(st))
            else:
                w.folder(name, rel, st.st_mode, *_names(st))


SPOOLMAN_USER = "spoolman"


_fds_on = bio.fds_on


def _spoolman_pin(db: Path) -> bio.StatResult | None:
    """Root's look at Spoolman's database before it reads it (F-101): its folder opened without following a link,
    the file through that folder's descriptor, a regular file with one name owned by root or Spoolman's user
    (BackupError otherwise: no backup is written from a planted link). What fstat saw, None when there is none."""
    try:
        dfd = safe_fs.open_dir(db.parent)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise BackupError(f"the Spoolman database's folder cannot be opened safely ({e.strerror or e})") from None
    try:
        try:
            fd = bio.open_read_at(dfd, db.name, db)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise BackupError(f"the Spoolman database cannot be opened safely ({e.strerror or e})") from None
    finally:
        bio.close(dfd)
    try:
        st = bio.fstat(fd)
    finally:
        bio.close(fd)
    if st.st_uid not in safe_fs.owners(SPOOLMAN_USER):
        raise BackupError(f"the Spoolman database is owned by another user (uid {st.st_uid})")
    return st


def _sqlite_pinned(db: Path, pinned: bio.StatResult | None):
    """A read-only connection to `db`, checked to have opened the very file `pinned` (SQLite opens by name, so a name
    swapped after the look is caught here: the file it holds open must be the one that was looked at)."""
    before = _fds_on(pinned) if pinned is not None else None
    src = bio.sqlite_ro(db)       # an online copy: Spoolman may be writing
    try:
        src.execute("SELECT count(*) FROM sqlite_master").fetchone()       # SQLite opens the file now
        if before is not None and pinned is not None:
            if not (_fds_on(pinned) or set()) - before:
                raise BackupError("the Spoolman database changed while it was being opened; no backup was written")
    except BaseException:
        src.close()
        raise
    return src


def _spoolman_copy(w: _Writer, scratch: Path) -> None:
    db = spoolman_db()
    if safe_fs.supported():
        pinned = _spoolman_pin(db)
        if pinned is None:
            return
        st = pinned
    else:                       # Windows (tests): no descriptor walk there
        st, pinned = bio.lstat(db), None
        if st is None or not stat.S_ISREG(st.st_mode):
            return
    copy = scratch / "spoolman.db"
    src = _sqlite_pinned(db, pinned)
    dst = bio.sqlite_scratch(copy)
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()
    with bio.open_scratch_read(copy) as fh:
        w.spoolman(fh, st.st_mtime, st.st_mode, *_names(st), like=st)


def _enterprise_dump(w: _Writer, scratch: Path) -> None:
    """Write a snapshot-consistent Enterprise PostgreSQL dump into `w` when Enterprise is enabled (rev 5 §11.1)."""
    if "enterprise" not in _modules_here():
        return
    dump_file = scratch / "spoolwarden.dump"
    try:
        manifest = bio.enterprise_dump(dump_file)
    except Exception as e:  # noqa: BLE001 - fail closed: Enterprise backup must include its database dump
        raise BackupError(f"Enterprise database dump failed ({type(e).__name__}: {e})") from None
    with bio.open_scratch_read(dump_file) as fh:
        w.enterprise_db(fh, manifest)


def zip_name(prefix: str = PREFIX, now: float | None = None, *, encrypted: bool = False) -> str:
    stamp = time.strftime("%Y%m%d-%H%M", time.localtime(time.time() if now is None else now))
    ext = ".zip.enc" if encrypted else ".zip"
    return f"{prefix}-{host()}-{stamp}-v{__version__}{ext}"


def create(dest: Path | None = None, *, prefix: str = PREFIX, now: float | None = None,
           step: Callable[[str], None] | None = None, actor: str = "hub", password: str | None = None) -> Path:
    """Write a backup zip (or `.zip.enc` when a backup password is set) into `dest` (default the backups folder);
    its path. Root, on an install. `step(sentence)` is told when each of the three steps of the backup job starts.
    `password`: encrypt with this one instead of the Hub's (the restore's own backup of what is here, when the Hub
    has none). `InDemo` while the demo is on: nothing is written."""
    if demo.is_on():
        raise InDemo()
    step = step or (lambda _text: None)
    dest = Path(dest) if dest is not None else backups_dir()
    bio.make_dirs(dest, 0o700)
    if dest == backups_dir():
        bio.chmod_folder(dest, 0o700)   # root only: a backup holds the setup code and the TLS key; the page gets one via the helper
    pwd = password if password else read_password()
    mods = _modules_here()
    if "enterprise" in mods and pwd is None:
        raise BackupError("a backup password is required while the Enterprise module is enabled")
    encrypted = pwd is not None
    name = zip_name(prefix, now, encrypted=encrypted)
    out, n = dest / name, 1
    suffix = f"-v{__version__}.zip.enc" if encrypted else f"-v{__version__}.zip"
    while bio.exists(out):
        n += 1
        out = dest / (name[:-len(suffix)] + f"-{n}{suffix}")
    part = out.with_name(out.name + ".part")
    try:
        with bio.scratch_dir(dest, ".backup-") as scratch_dir:
            zip_target = scratch_dir / "plain.zip" if encrypted else part
            fh = bio.create_excl(zip_target)
            try:
                with fh:
                    w = _Writer(fh)
                    step("Copying the Spoolman database")
                    _spoolman_copy(w, scratch_dir)
                    _enterprise_dump(w, scratch_dir)
                    step("Collecting the settings and pairings")
                    _walk(w)
                    step("Writing the zip")
                    w.finish(kit=__version__, created=time.time() if now is None else now, mods=mods,
                             units=_units(mods), source="made")
                if encrypted:
                    assert pwd is not None
                    bio.encrypt_file(zip_target, part, pwd)
                bio.replace(part, out)
            except BaseException:
                bio.unlink(part)
                raise
    except Exception as e:
        _emit_event("backup.failed", actor, {"reason": str(e) or type(e).__name__, "nightly": "false"})
        raise
    _emit_event("backup.finished", actor, {
        "file": out.name,
        "bytes": str(bio.lstat(out).st_size),
        "encrypted": "true" if encrypted else "false",
        "nightly": "false",
    })
    return out


def nightly_tar(dest: Path, scratch: Path) -> None:
    """install/backup.sh: the nightly `<date>.tar.gz` written to `dest` (the empty file mktemp made in the root-only
    backups folder), with `scratch` (root only) for the Spoolman copy and Enterprise database dump: the Spoolman
    database as `spoolman.db`, the Enterprise dump (when Enterprise is enabled) as `enterprise/spoolwarden.dump`,
    then every root folder through `_walk`, as the zip has them (_TarWriter); the real folders, as the nightly always
    kept them, whether the demo is on or not."""
    with bio.open_trunc(dest) as fh:
        w = _TarWriter(fh, scratch)
        _spoolman_copy(w, scratch)
        _enterprise_dump(w, scratch)
        _walk(w)
        w.finish()
        bio.write_all(fh, b"")


def from_daily(tar_path: Path, out) -> None:
    """A daily `<date>.tar.gz` (install/backup.sh) as the same zip, written to the file object `out`, for a download.
    The tar names no kit version: the version that runs here made it, at most `keep_days` ago. Reads modules from
    `config.xml` (preferred) or `config.json` (B-07)."""
    w = _Writer(out)
    names = dict(roots())
    xml_mods: list[str] | None = None
    json_mods: list[str] | None = None
    dump_sha: str | None = None
    dump_size = 0
    dump_el = None
    with bio.open_tar(tar_path) as tf:
        for m in tf:
            name = m.name[2:] if m.name.startswith("./") else m.name
            if name in ("", "."):
                continue
            if name == "spoolman.db" and m.isfile():
                w.spoolman(tf.extractfile(m), m.mtime, m.mode, m.uname, m.gname)
                continue
            if name == "enterprise/spoolwarden.dump" and m.isfile():
                dump_sha, dump_size = w.stream("enterprise/spoolwarden.dump", tf.extractfile(m), m.mtime, 0o600)
                continue
            if name == "enterprise/spoolwarden.dump.manifest.xml" and m.isfile():
                raw_meta = tf.extractfile(m).read(MAX_MANIFEST)
                try:
                    dump_el = bio.parse_xml(raw_meta)
                except Exception:  # noqa: BLE001
                    dump_el = None
                continue
            root = next((r for r in names if name == r or name.startswith(r + "/")), None)
            if root is None or not (m.isfile() or m.isdir()):
                continue
            rel = name[len(root) + 1:]
            if rel and (_excluded(root, rel) or _bad_rel(rel)):
                continue
            if m.isdir():
                w.folder(root, rel, m.mode, m.uname, m.gname)
                continue
            data = tf.extractfile(m)
            if root == "etc/filament-kit" and rel == "config.xml":
                raw = data.read(16 * 2**20)
                try:
                    xml_mods = sorted(modules.enabled(bio.parse_statexml(raw, "config")))
                except (ValueError, UnicodeDecodeError, AttributeError, TypeError):
                    xml_mods = None
                data = bio.BytesIO(raw)
            elif root == "etc/filament-kit" and rel == "config.json":
                raw = data.read(16 * 2**20)
                try:
                    import json
                    json_mods = sorted(modules.enabled(json.loads(raw.decode("utf-8"))))
                except (ValueError, UnicodeDecodeError, AttributeError, TypeError):
                    json_mods = []
                data = bio.BytesIO(raw)
            w.file(root, rel, data, m.mtime, m.mode, m.uname, m.gname)
    if dump_sha is not None:
        if dump_el is None:
            dump_el = bio.Element("enterprise-db", version="1")
        dump_el.set("sha256", dump_sha)
        dump_el.set("size", str(dump_size))
        w.root.append(dump_el)
    mods = xml_mods if xml_mods is not None else (json_mods or [])
    w.finish(kit=__version__, created=bio.lstat(tar_path).st_mtime, mods=mods, units={}, source=f"daily {tar_path.name}")


# ---------------------------------------------------------------- listing

@dataclass
class Entry:
    name: str           # the file in the backups folder
    download: str       # the name the browser saves
    size: int
    at: float
    kind: str           # made | pre-restore | daily
    encrypted: bool = False


def _scratch_parent() -> Path | None:
    """Where the decrypted copies of a backup go: the backups folder (root only, on the disk the backups are on), not
    the system temporary folder, which may be memory. None (the system's) when the folder does not exist."""
    folder = backups_dir()
    return folder if bio.is_dir(folder) else None


def open_for_download(name: str, password: str | None = None) -> tuple[int, str]:
    """(an open file descriptor of the zip or .zip.enc, the name to save it as) for the backup `name` in the listing:
    a stored zip or .zip.enc as it is, a nightly tar.gz(.enc) turned into the zip(.enc) in an anonymous temporary file.
    An encrypted nightly is opened with `password` when given, else the Hub's backup password, and encrypted again with
    the one that opened it (not the current one), so it stays as the owner's password of that day opens it.
    Root: the folder is root only. BackupError when there is no such backup."""
    found = next((e for e in listing() if e.name == name), None)
    if found is None:
        raise BackupError("no such backup")
    path = backups_dir() / found.name
    if found.kind != "daily":
        return bio.open_read(path), found.download
    tmp = bio.temp_file(_scratch_parent())
    try:
        if found.encrypted:
            tries = [p for p in (password, read_password()) if p]
            if not tries:
                raise BackupError(backup_crypt.WRONG_MESSAGE)
            with bio.scratch_dir(_scratch_parent(), ".daily-dl-") as scratch:
                tar_plain = scratch / "daily.tar.gz"
                zip_plain = scratch / "daily.zip"
                pwd, wrong = None, None
                for cand in tries:
                    try:
                        bio.decrypt_file(path, tar_plain, cand)
                        pwd = cand
                        break
                    except backup_crypt.WrongPasswordOrDamaged as e:
                        wrong = e
                if pwd is None:
                    raise BackupError(str(wrong)) from None
                with bio.create_excl(zip_plain) as zfh:
                    from_daily(tar_plain, zfh)
                with bio.open_scratch_read(zip_plain) as in_fh:
                    backup_crypt.encrypt_stream(in_fh, tmp, pwd)
        else:
            from_daily(path, tmp)
        tmp.flush()
        fd = bio.dup_rewound(tmp.fileno())
    finally:
        tmp.close()
    return fd, found.download


def listing(folder: Path | None = None) -> list[Entry]:
    folder = folder or backups_dir()
    out = []
    for n, st in bio.list_regular(folder):
        encrypted = n.endswith(".enc")
        if NAME.fullmatch(n):
            kind, download = ("pre-restore" if n.startswith(PRE_RESTORE) else "made"), n
        elif DAILY.fullmatch(n):
            kind = "daily"
            download = zip_name(now=st.st_mtime, encrypted=encrypted)
        else:
            continue
        out.append(Entry(n, download, st.st_size, st.st_mtime, kind, encrypted=encrypted))
    return sorted(out, key=lambda e: e.at, reverse=True)


# ---------------------------------------------------------------- reading

@dataclass
class Item:
    root: str
    path: str           # "" for the root folder itself
    kind: str           # root | dir | file
    mode: int
    owner: str
    group: str
    sha256: str = ""
    size: int = 0


@dataclass
class Manifest:
    kit: str
    api: str
    host: str
    created: str
    source: str
    modules: list[str]
    units: dict[str, str]
    items: list[Item] = field(default_factory=list)
    spoolman: Item | None = None
    enterprise_db: Item | None = None
    enterprise_db_xml: bytes = b""
    left_out: list[str] = field(default_factory=list)      # EXCLUDE names the zip holds: never restored (F-099)
    host_etc_files: list[str] = field(default_factory=list)  # host-bound etc/filament-kit paths in the archive

    @property
    def files(self) -> list[Item]:
        return [i for i in self.items if i.kind == "file"]

    def etc_files(self) -> list[str]:
        """Every file the restore writes under /etc/filament-kit, by name (the pin lists them)."""
        return sorted(i.path for i in self.files if i.root == "etc/filament-kit")

    def host_files(self) -> list[str]:
        """Every host-bound file under /etc/filament-kit in the archive that `--with-host-files` would write."""
        return sorted(self.host_etc_files)

    def summary(self) -> dict:
        return {"kit": self.kit, "host": self.host, "created": self.created, "modules": self.modules,
                "files": len(self.files), "spoolman": self.spoolman is not None,
                "enterprise_db": self.enterprise_db is not None,
                "size": (sum(i.size for i in self.files)
                         + (self.spoolman.size if self.spoolman else 0)
                         + (self.enterprise_db.size if self.enterprise_db else 0))}


def _bad_rel(rel: str) -> bool:
    parts = rel.split("/")
    return (not rel or rel.startswith("/") or "\\" in rel or "\0" in rel or len(rel) > MAX_REL
            or any(p in ("", ".", "..") for p in parts))


def _mode(text: str | None, kind: str) -> int:
    if not text or not re.fullmatch(r"[0-7]{3,4}", text):
        raise BackupError("the manifest has a bad mode")
    m = int(text, 8)
    return m & (0o3777 if kind != "file" else 0o0777)       # never a set-user-id bit; setgid only on folders


def _who(text: str | None) -> str:
    text = text or ""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}|\d{1,10}|", text):
        raise BackupError("the manifest has a bad owner or group")
    return text


def _size(text: str | None) -> int:
    try:
        return int(text or "-1")
    except (ValueError, OverflowError):
        return -1


DAMAGED = bio.DAMAGED     # what a damaged or crafted zip may raise: each one is a BackupError (F-112)


def verify(path: Path, *, with_host_files: bool = False) -> Manifest:
    """Read and check a backup zip: its manifest, that it lists exactly what the zip holds, and every hash. Anything
    damaged is a BackupError. The EXCLUDE names (written by an older kit, or crafted) are left out of the manifest's
    items, so no restore puts one back (F-099); so are this Hub's host-bound files (_host_bound) unless
    `with_host_files`."""
    try:
        return _verify(path, with_host_files=with_host_files)
    except BackupError:
        raise
    except DAMAGED as e:
        raise BackupError(f"the backup is damaged ({type(e).__name__})") from None


def _verify(path: Path, *, with_host_files: bool = False) -> Manifest:
    names = {r for r, _ in roots()}
    try:
        zf = bio.open_zip(path)
    except (bio.BadZip, OSError) as e:
        raise BackupError(f"not a zip file ({type(e).__name__})") from None
    with zf:
        try:
            info = zf.getinfo("manifest.xml")
        except KeyError:
            raise BackupError("this zip is not a Spoolwarden backup: it has no manifest.xml") from None
        if info.file_size > MAX_MANIFEST:
            raise BackupError("the manifest is too large")
        try:
            root = bio.parse_xml(zf.read(info))
        except Exception:  # noqa: BLE001 - defusedxml raises its own and the parser's errors
            raise BackupError("the manifest cannot be read") from None
        if root.tag not in ("filament-kit-backup", "spoolwarden-backup") or root.get("format") != FORMAT:
            raise BackupError("this backup has a format this version of Spoolwarden does not know")
        kit = root.get("kit") or ""
        try:
            release.parse_version(kit)
        except release.ReleaseError:
            raise BackupError("the manifest names no kit version") from None
        m = Manifest(kit=kit, api=root.get("api") or "", host=re.sub(r"[^A-Za-z0-9-]", "", root.get("host") or "")[:63],
                     created=(root.get("created") or "")[:40], source=(root.get("source") or "")[:120],
                     modules=sorted({e.get("name") for e in root.iterfind("modules/module")
                                     if e.get("name") in modules.MODULES}),
                     units={e.get("name"): (e.get("enabled") or "")[:40] for e in root.iterfind("units/unit")
                            if re.fullmatch(r"[A-Za-z0-9@._-]{1,100}", e.get("name") or "")})
        base_too = _base_host_files_kept(m.modules)
        expected = {"manifest.xml"}
        seen_paths = set()
        for e in root.iterfind("files/*"):
            kind = e.tag
            if kind not in ("root", "dir", "file") or e.get("root") not in names:
                raise BackupError("the manifest names a place outside Spoolwarden's folders")
            rel = "" if kind == "root" else (e.get("path") or "")
            if kind != "root" and _bad_rel(rel):
                raise BackupError("the manifest names a path outside its folder")
            key = (e.get("root"), rel)
            if key in seen_paths:
                raise BackupError("the manifest names one path twice")
            seen_paths |= {key}
            item = Item(e.get("root"), rel, kind, _mode(e.get("mode"), kind), _who(e.get("owner")), _who(e.get("group")))
            if kind == "file":
                item.sha256 = e.get("sha256") or ""
                item.size = _size(e.get("size"))
                if not re.fullmatch(r"[0-9a-f]{64}", item.sha256) or item.size < 0:
                    raise BackupError("the manifest has a bad hash or size")
                expected |= {f"files/{item.root}/{rel}"}
            if rel and _excluded(item.root, rel):
                m.left_out.append(f"{item.root}/{rel}")         # in the zip, never restored
                continue
            if rel and _host_bound(item.root, rel, base_too):
                if item.kind == "file":
                    m.host_etc_files.append(rel)
                if not with_host_files:
                    m.left_out.append(f"{item.root}/{rel}")     # kept from this Hub unless --with-host-files
                    continue
            m.items.append(item)
        sp = root.find("spoolman")
        if sp is not None:
            m.spoolman = Item("", "spoolman.db", "file", _mode(sp.get("mode"), "file"), _who(sp.get("owner")),
                              _who(sp.get("group")), sp.get("sha256") or "", _size(sp.get("size")))
            if not re.fullmatch(r"[0-9a-f]{64}", m.spoolman.sha256) or m.spoolman.size < 0:
                raise BackupError("the manifest has a bad hash or size")
            expected |= {"spoolman/spoolman.db"}
        edb = root.find("enterprise-db")
        if edb is not None:
            m.enterprise_db = Item("", "enterprise/spoolwarden.dump", "file", 0o600, "root", "root",
                                   edb.get("sha256") or "", _size(edb.get("size")))
            if not re.fullmatch(r"[0-9a-f]{64}", m.enterprise_db.sha256) or m.enterprise_db.size < 0:
                raise BackupError("the manifest has a bad Enterprise database hash or size")
            m.enterprise_db_xml = bio.tostring(edb, encoding="utf-8", xml_declaration=True) + b"\n"
            expected |= {"enterprise/spoolwarden.dump"}
        held = {i.filename for i in zf.infolist()}
        if held != expected:
            raise BackupError("the zip and its manifest do not match: "
                              + ("files not listed are in it" if held - expected else "listed files are missing"))
        total = (sum(i.size for i in m.files)
                 + (m.spoolman.size if m.spoolman else 0)
                 + (m.enterprise_db.size if m.enterprise_db else 0))
        if total > MAX_TOTAL:
            raise BackupError("the backup is larger than Spoolwarden restores")
        extra_items = ([m.spoolman] if m.spoolman else []) + ([m.enterprise_db] if m.enterprise_db else [])
        for it in m.files + extra_items:
            if it is m.spoolman:
                name = "spoolman/spoolman.db"
            elif it is m.enterprise_db:
                name = "enterprise/spoolwarden.dump"
            else:
                name = f"files/{it.root}/{it.path}"
            h, n = hashlib.sha256(), 0
            try:
                with bio.member(zf, name) as src:
                    while chunk := src.read(CHUNK):
                        n += len(chunk)
                        if n > it.size:
                            break
                        h.update(chunk)
            except DAMAGED:
                n = -1                      # damaged or encrypted member data: the same answer as a changed file
            if n != it.size or h.hexdigest() != it.sha256:
                raise BackupError(f"a file in the backup is damaged or changed ({it.root or 'spoolman'}/{it.path})")
    return m


def refusal(m: Manifest) -> str | None:
    """Why this kit will not restore `m`, or None."""
    if release.parse_version(m.kit) > release.parse_version(__version__):
        return (f"this backup was made by Spoolwarden {m.kit}, newer than this {__version__}: install {m.kit} first "
                f"({config.GET_COMMAND} --version {m.kit}), then restore")
    return None


# ---------------------------------------------------------------- restoring

def _has_data() -> bool:
    etc = config.paths().etc
    return bio.exists(etc / "config.xml") or bio.exists(etc / "config.json")


# Who owns a restored file is never read from the zip (audit v0.5.0, finding 1: a zip written by a compromised service
# user could give it the setup code). Under /etc the kit's own files keep the modes the kit gives them (the Enterprise
# folders' files those perms.TABLE gives them, B-05); every other file there is root's alone, 600 (folders 700), and
# `modules apply` afterwards sets what a module needs.
# The state folders belong to their service user, as on any install; their modes come from the zip, never above 666/777.
SERVICE_READS = {"config.json": 0o640, "config.xml": 0o640, "anthropic_key": 0o640, "web_passphrase": 0o640,
                 "github_token": 0o640,
                 "key.pem": 0o640,                              # root:filament-kit, as the kit writes them
                 "local_intake_token": 0o640}                   # the local label reader's bearer token, when set
WORLD_READS = {"cert.pem": 0o644, "bambu_hardware.xml": 0o644, "bambu_hardware.xml.previous": 0o644,
               "klipper_hardware.xml": 0o644, "klipper_hardware.xml.previous": 0o644}     # root:root
STATE_OWNER = {"var/lib/filament-kit": "filament-kit", "var/lib/filament-kit-web": "filament-kit-web"}


def _policy(it: Item, folder: tuple[int, int, int] | None = None) -> tuple[str, str, int]:
    """(owner, group, mode) a restored item gets here. Below the Enterprise folders perms.TABLE is consulted first so
    `_own()` never relaxes `acme_csr_key.pem` or `*.lock` from 0600 to 0640 or narrows `mtls_ca.pem` from 0644 (B-05);
    every other item keeps the base install's rules below (cert.pem stays root:root).
    `folder`: (uid, gid, mode) of the root folder the install in place has, kept for the root folder itself."""
    if it.kind == "root" and folder is not None:
        return str(folder[0]), str(folder[1]), folder[2] & 0o2755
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
            if (it.path in ("enterprise/db", "enterprise/audit-spool")
                    or it.path.startswith("enterprise/db/")):
                return "root", "root", 0o700
            return "root", "filament-kit", 0o750
        return "root", "root", 0o700
    if it.root == "etc/filament-kit":
        if it.path.startswith("enterprise/"):
            if (it.path in ("enterprise/csr_key.pem", "enterprise/acme_csr_key.pem")
                    or it.path.endswith(".lock")
                    or it.path.startswith("enterprise/db/")
                    or it.path.startswith("enterprise/audit-spool/")):
                return "root", "root", 0o600
            if it.path == "enterprise/mtls_ca.pem":
                return "root", "filament-kit", 0o644
            return "root", "filament-kit", 0o640
        if "/" not in it.path:
            if it.path in SERVICE_READS:
                return "root", "filament-kit", SERVICE_READS[it.path]
            if it.path in WORLD_READS:
                return "root", "root", WORLD_READS[it.path]
    return "root", "root", 0o600


class _PathKey(NamedTuple):
    """What a restored item's owner and mode depend on: the item as the manifest names it and the install's own root
    folder (_policy). The key of perms.apply(path_key, fd), the owner and mode table of the root file writers, is the
    path; until that table is merged, _perms_apply below takes this one."""
    item: Item
    folder: tuple[int, int, int] | None = None


def _decide(key: _PathKey) -> tuple[int, tuple[int, int] | None, bool]:
    """(mode, (uid, gid) or None, an owner is missing here) for `key`: _policy's choice, never setuid or sticky (only a
    root folder keeps the setgid bit the install in place has); owners only when root."""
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
    """The restore's mode and owners for `path_key`, set through the descriptor `fd` (the signature of perms.apply);
    False when an owner does not exist here yet."""
    mode, ids, missing = _decide(path_key)
    bio.fchmod(fd, mode)
    if ids is not None:
        bio.fchown(fd, *ids)
    return not missing


def _own(base: Path, it: Item, folder: tuple[int, int, int] | None = None) -> bool:
    """The policy's mode, and its owners when they exist here, for `it` in the root folder `base`; False when one does
    not exist yet. Never through a link: the folders on the way are opened one part at a time without following one,
    the item through its own descriptor, a hard-linked file is refused (safe_fs.Refused), so a name the restarted
    service swapped for a link to a file of root's never has that file's mode or owner changed (F-003); the mode and
    owners are set through that descriptor (_perms_apply)."""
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


def _put_spoolman_db(zf, db_target: Path, it: Item) -> Path | None:
    """The backup's Spoolman database in place of `db_target`, by descriptor (backup_io.put_spoolman_db, F-017); the
    earlier one's new name (None when there was none)."""
    return bio.put_spoolman_db(zf, db_target, it.mode & 0o664, new_suffix=NEW, old_suffix=OLD,
                               token=secrets.token_hex(8))


def _extract(zf, items: list[Item], target: Path, folder=None) -> None:
    """Every item of one root into the empty folder `target`; `folder`: the install's own root folder (_policy)."""
    for it in sorted((i for i in items if i.kind != "file"), key=lambda i: i.path.count("/") if i.path else -1):
        bio.make_dirs(target / it.path if it.path else target)
    for it in (i for i in items if i.kind == "file"):
        dst = target / it.path
        bio.make_dirs(dst.parent)
        bio.extract_member(zf, f"files/{it.root}/{it.path}", dst)
    for it in sorted(items, key=lambda i: -i.path.count("/") if i.path else 1):     # folders last, deepest first
        _own(target, it, folder)


def _stop_kit(run: Callable[[list[str]], int]) -> None:
    if _no_systemd():
        return
    from . import apply
    units = sorted({f for m in modules.MODULES.values() for u in m.units for f in apply._unit_files(u) if "@" not in f})
    run(["systemctl", "stop", *units])


def restore_steps() -> int:
    """How many steps `restore` tells `step` about on this machine: the one that keeps what is here only when there is."""
    return 6 if _has_data() else 5


def _last_event_id() -> int:
    """The last event id the present store gave (0 when there is none or it cannot be read)."""
    try:
        return events.last_id()
    except (events.EventError, OSError) as e:
        log.warning("restore: the last event id could not be read (%s)", e)
        return 0


def _carry_event_ids(last: int) -> None:
    """After the state folder is replaced: tell the store to go on above `last`, so no id is ever given twice."""
    if last <= 0:
        return
    try:
        events.carry(last)
    except (events.EventError, OSError) as e:
        log.warning("restore: the event counter could not be carried over (%s)", e)


def _password_bytes() -> bytes | None:
    """The password file as it is now (None when there is none)."""
    try:
        data = bio.read_bytes(password_path(), 64 * 1024)
    except OSError:
        return None
    return data if data.strip() else None


MASTER_KEY = "enterprise/master.key"     # in etc/filament-kit: the enterprise secrets' key (secrets_store)


def _master_key_path() -> Path:
    return config.paths().etc / MASTER_KEY


def _master_key_bytes() -> bytes | None:
    """The enterprise master key file as it is now (None when there is none or it cannot be read)."""
    try:
        data = bio.read_nofollow(_master_key_path())
    except OSError as e:
        log.warning("restore: the enterprise master key could not be read (%s)", e)
        return None
    return data if data.strip() else None


KEY_MODE = "enterprise/key_mode"       # in etc/filament-kit: the I13 switch (secrets_store._key_mode_path)


def _key_mode_bytes() -> bytes | None:
    """The key-mode switch as it is now (None when it was never set)."""
    try:
        data = bio.read_nofollow(config.paths().etc / KEY_MODE, max_bytes=64)
    except OSError as e:
        log.warning("restore: the enterprise key mode could not be read (%s)", e)
        return None
    return data or None


def _carry_key_mode(kept: bytes | None) -> None:
    """The folder swap took this Hub's key-mode switch with the old etc/ (a backup never holds one): put the same
    bytes back, so the apply after the restore keeps the key where it is (never a credential turned into the key
    file by a restore, I13)."""
    if kept is None:
        return
    try:
        bio.write_atomic(config.paths().etc / KEY_MODE, kept, 0o600)
    except OSError as e:
        log.error("restore: could not put the enterprise key mode back (%s)", e)


def _root_mfa_bytes() -> dict[str, bytes]:
    """This Hub's root MFA key and seed store as they are now (the files that are there)."""
    out = {}
    for name in ROOT_MFA_FILES:
        try:
            data = bio.read_nofollow(config.paths().etc / ROOT_MFA / name)
        except OSError as e:
            log.warning("restore: the root MFA %s could not be read (%s)", name, e)
            continue
        if data:
            out[name] = data
    return out


def _carry_root_mfa(kept: dict[str, bytes]) -> None:
    """The folder swap took this Hub's root MFA files with the old etc/ (a backup never holds them): put the same bytes
    back, root only (folder 700, files 600)."""
    if not kept:
        return
    folder = config.paths().etc / ROOT_MFA
    try:
        bio.make_dirs(folder, 0o700)
        for name, data in kept.items():
            bio.write_atomic(folder / name, data, 0o600)
        bio.chmod_folder(folder, 0o700)
    except OSError as e:
        log.error("restore: could not put the root MFA files back (%s)", e)


def _carry_master_key(m: Manifest, kept: bytes | None) -> None:
    """A backup without the master key (a plain zip or nightly leaves it out) keeps this Hub's: the folder swap took it
    away with the old etc/, and without it every enterprise secret and TOTP seed is unreadable (F-041). A backup that
    holds one brings its own."""
    if kept is None or any(i.root == "etc/filament-kit" and i.path == MASTER_KEY for i in m.files):
        return
    try:
        bio.write_atomic(_master_key_path(), kept, 0o640)      # root:filament-kit 640, as the restore gives it
    except OSError as e:
        log.warning("restore: could not put the enterprise master key back (%s)", e)


ENTERPRISE_DB_DIR = "enterprise/db"


def _enterprise_db_files() -> dict[str, bytes]:
    """This Hub's per-unit Enterprise database credentials (never in a backup; kept across same-host restore)."""
    try:
        return bio.list_dir_files(config.paths().etc / ENTERPRISE_DB_DIR)
    except OSError as e:
        log.warning("restore: Enterprise database credentials could not be read (%s)", e)
        return {}


def _carry_enterprise_db(kept: dict[str, bytes]) -> None:
    """Put this Hub's per-unit Enterprise database credentials back after the etc/ folder swap (root 0700/0600)."""
    if not kept:
        return
    try:
        bio.restore_dir_files(config.paths().etc / ENTERPRISE_DB_DIR, kept, dir_mode=0o700, file_mode=0o600)
    except OSError as e:
        log.error("restore: could not put the Enterprise database credentials back (%s)", e)


class _HostFiles(NamedTuple):
    files: dict[tuple[str, str], bytes]               # (root, path) -> this Hub's bytes
    spools: dict[tuple[str, str], dict[str, bytes]]   # (root, spool folder) -> its files


def _host_files_bytes(base_too: bool) -> _HostFiles:
    """This Hub's host-bound files and audit spools as they are now, read after the services stopped. A file or spool
    that is there but cannot be read raises OSError: the restore stops before it swaps anything (fail closed)."""
    here = dict(roots())
    etc = here["etc/filament-kit"]
    names = list(HOST_FILES) + (list(BASE_HOST_FILES) if base_too else [])
    names += [f"enterprise/{n}" for n, _st in bio.list_regular(etc / "enterprise")
              if HOST_FILES_GLOB.fullmatch(f"enterprise/{n}")]
    files: dict[tuple[str, str], bytes] = {}
    for rel in names:
        path = etc / rel
        if bio.lstat(path) is None:
            continue
        files[("etc/filament-kit", rel)] = bio.read_nofollow(path, max_bytes=16 * 2**20)
    spools = {(root, rel): bio.read_dir_files(here[root] / rel) for root, rel in HOST_SPOOLS if root in here}
    return _HostFiles(files, spools)


def _carry_host_files(m: Manifest, kept: _HostFiles) -> bool:
    """Put this Hub's host-bound files and audit spools back after the folder swap. A file the backup brought (only
    with `with_host_files`) stays the backup's; a spool keeps every file of this Hub's, beside any the restored folder
    has. False when one could not be put back (the earlier folders are kept then); an active break-glass that could not
    be put back is a security event, never silent."""
    here = dict(roots())
    restored = {(i.root, i.path) for i in m.files}
    ok = True
    for (root, rel), data in sorted(kept.files.items()):
        if (root, rel) in restored:
            continue
        try:
            bio.write_atomic(here[root] / rel, data, 0o600)
        except OSError as e:
            ok = False
            log.error("restore: could not put this Hub's %s back (%s)", rel, e)
            if rel == BREAK_GLASS:
                bio.break_glass_dropped(type(e).__name__)
    for (root, rel), files in sorted(kept.spools.items()):
        try:
            bio.carry_dir_files(here[root] / rel, files)
        except OSError as e:
            ok = False
            log.error("restore: could not put the audit spool %s/%s back (%s)", root, rel, e)
    return ok


def _revoke_sessions() -> None:
    """Ensure no enterprise session or seal survives a restore (F-002, F-040): legacy XML files are removed, and on a
    Hub with an Enterprise database every PostgreSQL session and seal is ended. A dump excludes them (`backup=
    'schema-only'`), but a backup without a dump leaves the live database untouched, and every restore signs everyone
    out (storage design 11.1). Before the services start."""
    bio.remove_legacy_enterprise_sessions()
    if "enterprise" not in _modules_here():
        return                      # module off: nothing in the base install opens the store, data or not
    from .enterprise.store import conninfo
    if not bio.is_file(conninfo.database_xml_path()):
        return
    from .enterprise import sessions
    try:                            # every root seal goes, whatever the sessions look like (F-002)
        sessions.clear_seals(all_seals=True)
    except Exception as e:  # noqa: BLE001 - logged; the sessions below are revoked all the same
        log.error("restore: the enterprise session seals could not be cleared (%s)", e)
    try:
        sessions.revoke_all_sessions()
    except Exception as e:  # noqa: BLE001 - logged; the restore goes on
        log.error("restore: the enterprise sessions could not be revoked (%s)", e)


_copy_in = bio.copy_in


def _prompt_password(ask: Callable[[str], str]) -> str:
    if ask is input:
        try:
            return bio.ask_hidden("Password of this backup: ")
        except (EOFError, OSError, RuntimeError):
            return ""
    try:
        return ask("Password of this backup: ")
    except (EOFError, OSError, RuntimeError):
        return ""


def _open_encrypted_for_restore(
    enc_path: Path,
    dec_dir: Path,
    *,
    password: str | None = None,
    password_file: Path | None = None,
    yes: bool = False,
    ask: Callable[[str], str] = input,
    job_password: str | None = None,
) -> tuple[Path, str]:
    """Decrypt `enc_path` into `dec_dir / 'backup.zip'` and return `(decrypted_path, opening_password)`.
    `job_password`: the one the page's unlock left for the root job (_take_job_password).
    Raises `backup_crypt.WrongPasswordOrDamaged` if no password opens it."""
    candidates: list[str] = []
    if password is not None:
        candidates.append(password)
    if job_password:
        candidates.append(job_password)
    if password_file is not None:
        try:
            candidates.append(bio.read_named_file(Path(password_file)).decode("utf-8").rstrip("\r\n"))
        except (OSError, UnicodeDecodeError):
            raise backup_crypt.WrongPasswordOrDamaged() from None
    stored = read_password()
    if stored is not None and stored not in candidates:
        candidates.append(stored)

    dec_zip = dec_dir / "backup.zip"
    for cand in candidates:
        if not cand:
            continue
        try:
            bio.decrypt_file(enc_path, dec_zip, cand)
            return dec_zip, cand
        except backup_crypt.WrongPasswordOrDamaged:
            continue

    if not yes and password is None and password_file is None:
        entered = _prompt_password(ask)
        if entered:
            bio.decrypt_file(enc_path, dec_zip, entered)
            return dec_zip, entered

    raise backup_crypt.WrongPasswordOrDamaged()


JOB_UPLOAD = re.compile(r"\.restore-\d+\.zip")     # take_upload's name for the job's copy of the page's upload


def _take_job_password(zip_path: Path) -> str | None:
    """The password take_upload left beside the job's own copy of the upload (`.restore-<time>.zip.password`, in the
    root-only backups folder), read and removed through that folder's descriptor. Only that one: a restore of a file
    the administrator names elsewhere never reads or removes a file beside it."""
    folder = backups_dir()
    if not JOB_UPLOAD.fullmatch(zip_path.name) or not bio.same_folder(zip_path.parent, folder):
        return None
    data = bio.take_note(folder, zip_path.name + ".password", 4 * MAX_PASSWORD_LEN + 16)
    if data is None:
        return None
    try:
        return data.decode("utf-8") or None
    except UnicodeDecodeError:
        return None


def restore(zip_path: Path, *, yes: bool = False, ask: Callable[[str], str] = input,
            run: Callable[[list[str]], int] | None = None, out=print,
            step: Callable[[str], None] | None = None,
            password: str | None = None, password_file: Path | None = None,
            actor: str = "hub", with_host_files: bool = False) -> int:
    """Bring this machine to the state in the backup. 0 when the data is back and the apply worked. `step(sentence)` is
    told when each of the restore_steps() steps starts (steps.py). 1 while the demo is on: nothing is restored.
    This Hub's host-bound files and audit spools are kept (_host_bound, HOST_SPOOLS); `with_host_files` brings the
    backup's host-bound files back instead (moving to a new host; the caller checks who may)."""
    if demo.is_on():
        out(f"Error: {demo.NOT_IN_DEMO}")
        return 1
    run = run or default_run
    step = step or (lambda _text: None)
    zip_path = Path(zip_path)
    step("Checking the backup")
    job_password = _take_job_password(zip_path)
    with bio.scratch_dir(_scratch_parent(), ".restore-dec-") as dec_dir:
        opened_with: str | None = None
        # root's own copy first (root-only scratch): what is checked below is what is restored, whatever happens to
        # the file named on the command line after it is read (F-100)
        try:
            work_zip = _copy_in(zip_path, dec_dir / "restore.zip")
        except OSError as e:
            out(f"error: the backup cannot be read ({e.strerror or type(e).__name__}). Nothing was changed.")
            return 1
        if bio.is_encrypted(work_zip):
            try:
                work_zip, opened_with = _open_encrypted_for_restore(
                    work_zip, dec_dir,
                    password=password, password_file=password_file, yes=yes, ask=ask,
                    job_password=job_password,
                )
            except backup_crypt.WrongPasswordOrDamaged as e:
                out(f"Error: {e}")
                return 1
        try:
            m = verify(work_zip, with_host_files=with_host_files)
        except BackupError as e:
            out(f"error: {e}. Nothing was changed.")
            return 1
        why = refusal(m) or bio.enterprise_restore_unfinished("enterprise" in _modules_here(),
                                                              has_dump=m.enterprise_db is not None)
        if not why and m.enterprise_db is not None and "enterprise" in _modules_here():
            # the last-administrator rule is decided before any file is swapped in (the database step comes last);
            # a check that cannot decide is a refusal (fail closed): nothing is swapped in
            try:
                with bio.open_zip(work_zip) as zf:
                    bio.extract_member(zf, "enterprise/spoolwarden.dump", dec_dir / "check.dump")
                why = bio.enterprise_restore(dec_dir / "check.dump", check_only=True)
            except Exception as e:  # noqa: BLE001 - undecided: refused
                log.warning("restore: the Enterprise database could not be checked first (%s)", type(e).__name__)
                why = (f"this backup's Enterprise database could not be checked against this Hub first "
                       f"({type(e).__name__})")
        if why:
            out(f"error: {why}. Nothing was changed.")
            return 1
        s = m.summary()
        titles = [modules.MODULES[n].title for n in m.modules if n in modules.MODULES]
        out(f"Backup of {m.host or 'a Hub'} made {m.created} by Spoolwarden {m.kit}:\n{s['files']} files"
            + (" and the Spoolman database" if m.spoolman else "") + f". Features: {', '.join(titles) or 'none'}.")
        other_host = bool(m.host) and m.host != host()
        if _has_data():
            out("This replaces the spools, settings, printers and pairings on this Hub.\n"
                "What is here now is saved as a backup first.")
        if opened_with is not None and not password_set():
            out("This backup's password will become this Hub's backup password if none is set.")
        if m.left_out:
            out(f"Left out ({len(m.left_out)}): files a backup never brings back, such as a backup password or the "
                "enterprise master key (sudo spoolwarden enterprise key-import moves that one).")
        base_kept = _base_host_files_kept(m.modules) and not with_host_files
        if base_kept:
            out("The Hub restarts and keeps its own setup code, certificate and database connection.")
        else:
            out("The Hub restarts, and afterwards the setup code is the one from the backup.")
        if not yes:
            try:
                said = ask("Type restore to go on: ")
            except (EOFError, OSError, RuntimeError):       # the end of input is a no
                said = ""
            if said.strip().lower() != "restore":
                out("Nothing changed.")
                return output.CANCELLED
        if _has_data():
            step("Keeping what is here now as a backup")
            try:
                # Enterprise with no password here: what is here is kept under the one that opened the backup, which
                # becomes this Hub's below (an Enterprise backup is never written in the clear)
                kept_pw = opened_with if "enterprise" in _modules_here() and not password_set() else None
                kept = create(prefix=PRE_RESTORE, actor=actor, password=kept_pw)
                out(f"What was here is kept in {kept}.")
            except (OSError, bio.SqliteError, BackupError) as e:
                out(f"error: could not keep a backup of what is here first ({type(e).__name__}). Nothing was changed.")
                return 1
        audit_before = _audit_state()       # forwarding as it is now: a restore that stops or moves it says so
        step("Stopping the services")
        _stop_kit(run)
        step("Putting the backup in place")
        kept_password = _password_bytes()   # a restore never replaces the Hub's backup password (it is not in the backup)
        kept_master_key = _master_key_bytes()   # nor loses the enterprise master key a plain backup leaves out
        kept_key_mode = _key_mode_bytes()       # nor changes where the key is kept (the switch is in no backup)
        kept_root_mfa = _root_mfa_bytes()       # nor loses the root helper's own MFA key and seeds (in no backup)
        kept_enterprise_db = _enterprise_db_files()   # nor loses per-unit remote DB credentials (in no backup)
        try:                                    # nor its host-bound files, network-lkg.xml, break-glass and spools
            kept_host = _host_files_bytes(_base_host_files_kept(m.modules))
        except OSError as e:
            if _has_data() and run([WRAPPER, "modules", "apply", "--no-pair"]) == 0:      # it was stopped above
                out(f"error: this Hub's own files could not be read ({type(e).__name__}); nothing was changed and "
                    "the Hub is running again.")
            else:
                out(f"error: this Hub's own files could not be read ({type(e).__name__}); nothing was changed. "
                    "Start Spoolwarden again with: sudo spoolwarden features apply")
            return 1
        last_event = _last_event_id()       # the ids this Hub has given: the restored store must go on above them
        here = dict(roots())
        folders = {}            # each root folder's owner and mode on this install: the restored one keeps them
        for name, target in here.items():
            try:
                folders[name] = bio.folder_owner_mode(target)
            except OSError:
                folders[name] = None
        swapped: list[tuple[Path, Path | None]] = []        # (target, its old copy or None)
        db_target, db_old = spoolman_db(), None
        ent_dump: Path | None = None
        try:
            with bio.open_zip(work_zip) as zf:
                for name in sorted({i.root for i in m.items}):
                    target = here[name]
                    new = target.with_name(target.name + NEW)
                    bio.rmtree(new)
                    _extract(zf, [i for i in m.items if i.root == name], new, folders.get(name))
                    old = target.with_name(target.name + OLD)
                    bio.rmtree(old)
                    if bio.exists(target):
                        bio.replace_folder(target, old)
                        swapped.append((target, old))
                    else:
                        swapped.append((target, None))
                    bio.replace_folder(new, target)
                if m.spoolman and safe_fs.supported():
                    bio.make_dirs(db_target.parent)
                    db_old = _put_spoolman_db(zf, db_target, m.spoolman)
                elif m.spoolman:            # Windows (tests)
                    db_old = bio.plain_put_spoolman_db(zf, db_target, m.spoolman.mode & 0o664, new_suffix=NEW,
                                                       old_suffix=OLD)
                if m.enterprise_db is not None:
                    ent_dump = dec_dir / "spoolwarden.dump"
                    bio.extract_member(zf, "enterprise/spoolwarden.dump", ent_dump)
                    if m.enterprise_db_xml:
                        bio.write_file(dec_dir / "spoolwarden.dump.manifest.xml", m.enterprise_db_xml, 0o600)
        except bio.RESTORE_ERRORS as e:
            for target, old in reversed(swapped):
                bio.rmtree(target)
                if old is not None:
                    bio.replace_folder(old, target)
            if db_old is not None:
                bio.replace(db_old, db_target)
            why = f"{type(e).__name__}: {e.strerror if isinstance(e, OSError) else e}"
            if _has_data() and run([WRAPPER, "modules", "apply", "--no-pair"]) == 0:      # it was stopped above
                out(f"error: the restore stopped ({why}); what was here is back in place and running again.")
            else:
                out(f"error: the restore stopped ({why}); what was here is back in place. Start Spoolwarden again with: "
                    "sudo spoolwarden features apply")
            return 1
        _carry_event_ids(last_event)
        _carry_master_key(m, kept_master_key)
        _carry_key_mode(kept_key_mode)
        _carry_root_mfa(kept_root_mfa)
        _carry_enterprise_db(kept_enterprise_db)
        host_carried = _carry_host_files(m, kept_host)
        _revoke_sessions()
        if ent_dump is None:                # before the services start: to the SIEM that was set before
            _audit_restore(audit_before)
        if kept_password is not None:       # the folder swap took it away with the old etc/: put the same bytes back
            try:
                _put_password_file(kept_password)
            except OSError as e:
                log.warning("restore: could not put the backup password back (%s)", e)
        elif opened_with is not None and not password_set():       # none was set: this backup's password becomes it
            try:
                write_password(opened_with)
            except (OSError, ValueError) as e:
                log.warning("restore: could not save backup password (%s)", e)
        if other_host and base_kept:        # this Hub's own certificate stayed
            out(f"The backup is from {m.host}, this machine is {host()}: pair the phones and Slicer Sync again (Devices "
                "on the Hub page). Tag Readers set up for this Hub must be set up again.")
        elif other_host:
            for n in ("cert.pem", "key.pem"):
                bio.unlink(config.paths().etc / n)
            out(f"The backup is from {m.host}, this machine is {host()}: the Hub gets a new certificate. Pair the phones "
                "and Slicer Sync again (Devices on the Hub page). Tag Readers set up for this Hub must be set up again.")
        out("The data is back. Setting up the features it names (this installs their packages and may take a while)...")
        step("Starting the services")
        rc = run([WRAPPER, "modules", "apply", "--no-pair"])
        # the apply made the users the kit's modules need: the files restored before them get their owners now
        for i in m.items:
            try:
                _own(here[i.root], i, folders.get(i.root))
            except safe_fs.Refused as e:
                log.warning("restore: %s", e)
            except OSError:
                pass
        if rc == 0 and ent_dump is not None and "enterprise" in _modules_here():
            hub_stop_units: list[str] = []
            hub_start_units: list[str] = []
            if not _no_systemd():
                from . import apply
                hub_stop_units = sorted({
                    f
                    for n in m.modules
                    if n in modules.MODULES and n != "spoolman"
                    for u in modules.MODULES[n].units
                    for f in apply._unit_files(u)
                    if "@" not in f
                })
                hub_start_units = sorted({
                    u
                    for n in m.modules
                    if n in modules.MODULES and n != "spoolman"
                    for u in modules.MODULES[n].units
                    if "@" not in u
                })
                if hub_stop_units:
                    run(["systemctl", "stop", *hub_stop_units])
            try:
                bio.enterprise_restore(ent_dump)
            except Exception as e:  # noqa: BLE001
                out(f"error: Enterprise database restore failed ({type(e).__name__}: {e}). "
                    + bio.enterprise_restore_next_step())
                return 1
            # the policy in force now is the restored database's: compared with it, before the Hub starts again
            _audit_restore(audit_before)
            if not _no_systemd() and hub_start_units:
                run(["systemctl", "start", *hub_start_units])
        elif ent_dump is not None:      # no database restored: the state the files put in place
            _audit_restore(audit_before)
        if not _no_systemd():          # they started under the apply, perhaps before their files were theirs
            from . import apply
            services = sorted({f for n in m.modules if n in modules.MODULES for u in modules.MODULES[n].units
                               for f in apply._unit_files(u) if f.endswith(".service") and "@" not in f})
            if services:
                run(["systemctl", "try-restart", *services])
        if rc != 0:
            out("error: the data is back, but setting up the features failed. Finish with: sudo spoolwarden features apply"
                + "".join(f"\n  the earlier {t} is in {o}" for t, o in swapped if o is not None))
            return 1
        if not host_carried:                # the earlier folders hold what could not be put back: they are kept
            out("error: the data is back, but some of this Hub's own files or audit spools could not be put back"
                + "".join(f"\n  the earlier {t} is in {o}" for t, o in swapped if o is not None))
            return 1
        for _target, old in swapped:
            if old is not None:
                bio.rmtree(old)
        if db_old is not None:
            bio.unlink(db_old)
        _emit_event("hub.restored", actor, {"backup": zip_path.name, "made_at": m.created})
        out("Restored. The Hub is back.")
        step("Checking that everything answers")
        run([WRAPPER, "status"])
        return 0


def uploaded() -> Path:
    """Where the setup page writes a zip it receives, until the helper pins it (pin_upload)."""
    return config.paths().state / UPLOAD / "backup.zip"


PENDING = ".restore-pending.zip"        # in the root-only backups folder: the upload the owner saw summarised
CONFIRMED = ".restore-pending.sha256"   # its hash, once the owner typed restore (the helper, before the job)
PENDING_PASSWORD = ".restore-pending.password"


def pending() -> Path:
    return backups_dir() / PENDING


def _write_pending_password(password: str) -> None:
    bio.write_file(backups_dir() / PENDING_PASSWORD, password.encode("utf-8"), 0o600)


def take_pending_password() -> str | None:
    data = bio.take_note(backups_dir(), PENDING_PASSWORD, 4 * MAX_PASSWORD_LEN + 16)
    try:
        return (data or b"").decode("utf-8") or None
    except UnicodeDecodeError:
        return None


def _verify_pending_zip(path: Path) -> Manifest:
    m = verify(path)
    why = refusal(m)
    if why:
        raise Unfit(why)
    return m


def _refuse_pending(e: BackupError) -> None:
    """A checked upload that is refused (damaged, crafted, from a newer kit): the pinned copy and its notes go, and
    the refusal is an event (F-112)."""
    forget_pending()
    _emit_event("backup.failed", "hub", {"reason": f"the uploaded backup was refused: {e}", "nightly": "false"})


_sha256 = bio.sha256_file


def _open_upload() -> int:
    """The page's upload, opened by root as every safe_fs reader opens a name in the service user's folders: the
    folders walked from the state folder without following a link, the file through its folder's descriptor, refused
    when it is a link, not a regular file, or has a second name (a hard link to a file of root's, F-104)."""
    src = uploaded()
    return bio.open_read(src)       # its folder from the state folder down (safe_fs.open_dir_of), then open_file


def pin_upload() -> tuple[Manifest, str]:
    """Root (the setup helper, when the page checks an upload): copy the page's upload at once into the root-only
    backups folder, hash it and check it (the server removes its own copy). What the owner then sees summarised is
    this copy, and only this copy is restored (take_upload), so the service user cannot swap the file afterwards. `InDemo` while the demo is on."""
    if demo.is_on():
        raise InDemo()
    try:
        fd = _open_upload()
    except FileNotFoundError:
        raise BackupError("no backup was uploaded on the Hub page") from None
    except OSError as e:
        raise BackupError(f"the uploaded backup cannot be opened safely ({type(e).__name__})") from None
    dest = backups_dir()
    bio.make_dirs(dest)
    out = dest / PENDING
    bio.unlink(dest / CONFIRMED)
    bio.unlink(dest / PENDING_PASSWORD)
    try:
        sha = bio.pin_copy(fd, out)
    except ValueError:
        raise BackupError("the upload is not a plain file") from None
    finally:
        bio.close(fd)
    if bio.is_encrypted(out):
        pwd = read_password()
        if pwd is None:
            raise NeedsPassword(sha)
        with bio.scratch_dir(dest, ".pin-dec-") as scratch:
            dec = scratch / "backup.zip"
            try:
                bio.decrypt_file(out, dec, pwd)
            except backup_crypt.WrongPasswordOrDamaged:
                raise NeedsPassword(sha) from None
            try:
                m = _verify_pending_zip(dec)
            except BackupError as e:
                _refuse_pending(e)
                raise
        _write_pending_password(pwd)
        return m, sha
    try:
        m = _verify_pending_zip(out)
    except BackupError as e:
        _refuse_pending(e)
        raise
    return m, sha


def unlock_pending(password: str) -> tuple[Manifest, str]:
    """Decrypt the pinned encrypted upload with `password` and verify its manifest and hashes."""
    p = pending()
    if not bio.is_file(p):
        raise BackupError("upload the backup zip first")
    if not bio.is_encrypted(p):
        try:
            m = _verify_pending_zip(p)
        except BackupError as e:
            _refuse_pending(e)
            raise
        return m, _sha256(p)
    if not isinstance(password, str) or not password:
        raise backup_crypt.WrongPasswordOrDamaged()
    with bio.scratch_dir(backups_dir(), ".unlock-dec-") as scratch:
        dec = scratch / "backup.zip"
        bio.decrypt_file(p, dec, password)     # a wrong password keeps the upload: the owner may try again
        try:
            m = _verify_pending_zip(dec)
        except BackupError as e:
            _refuse_pending(e)
            raise
    _write_pending_password(password)
    return m, _sha256(p)


def confirm_pending(sha: str) -> None:
    """The helper, when the owner typed restore: the pinned upload is still the one they saw (its hash), noted for
    the root job. Nothing else is restored."""
    p = pending()
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise BackupError("upload and check the backup again (the page did not say which one it showed)")
    if not bio.is_file(p):
        raise BackupError("upload the backup zip first")
    if not hmac.compare_digest(_sha256(p), sha):
        raise BackupError("the uploaded backup is not the one that was checked; upload it again")
    bio.write_file(backups_dir() / CONFIRMED, (sha + "\n").encode("ascii"), 0o600)


def forget_pending() -> None:
    for name in (PENDING, CONFIRMED, PENDING_PASSWORD):
        bio.unlink(backups_dir() / name)


def take_upload() -> Path:
    """The root job: the pinned upload, if its hash is still the one the owner confirmed, moved aside for the
    restore (which replaces the state folder)."""
    p, c = pending(), backups_dir() / CONFIRMED
    try:
        want = bio.read_bytes(c, 256).decode("ascii", "replace").strip()
    except OSError:
        raise BackupError("no checked and confirmed backup is waiting; upload it on the Hub page again") from None
    if not bio.is_file(p) or not hmac.compare_digest(_sha256(p), want):
        forget_pending()
        raise BackupError("the uploaded backup changed since it was confirmed; nothing was restored")
    out = backups_dir() / f".restore-{int(time.time())}.zip"
    bio.replace(p, out)
    pw_src = backups_dir() / PENDING_PASSWORD
    if bio.is_file(pw_src):
        bio.replace(pw_src, out.with_name(out.name + ".password"))
    bio.unlink(c)
    return out


def nightly_encrypt(src: Path, dst: Path) -> int:
    """`encrypt` for install/backup.sh: 0 written encrypted to `dst`; 2 no backup password is set and Enterprise is
    off (the archive stays plain); 1 a password file is missing/empty while Enterprise is on, or cannot be read:
    fail closed, so an Enterprise backup or password-protected backup never yields a plain archive."""
    enterprise_on = "enterprise" in _modules_here()
    try:
        text = bio.read_bytes(password_path(), 64 * 1024).decode("utf-8").rstrip("\r\n")
    except FileNotFoundError:
        if enterprise_on:
            log.error("nightly backup: a backup password is required while the Enterprise module is enabled; "
                      "no backup was written")
            return 1
        return 2
    except (OSError, UnicodeDecodeError) as e:
        log.error("nightly backup: the backup password file cannot be read (%s); no backup was written",
                  type(e).__name__)
        return 1
    if not text:
        if enterprise_on:
            log.error("nightly backup: a backup password is required while the Enterprise module is enabled; "
                      "no backup was written")
            return 1
        return 2                # an empty file is no password, as read_password says
    bio.encrypt_file(src, dst, text)
    return 0


def keep_days(cfg: dict) -> int:
    v = (cfg.get("backup") or {}).get("keep_days", 14)
    return v if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 365 else 14


if __name__ == "__main__":     # pragma: no cover - `python -m filament_kit.backup ...` for install/backup.sh
    args = sys.argv[1:]
    if args == ["keep-days"]:
        try:
            print(keep_days(config.load()))
        except Exception:  # noqa: BLE001
            print(14)
    elif len(args) == 3 and args[0] == "encrypt":
        sys.exit(nightly_encrypt(Path(args[1]), Path(args[2])))
    elif len(args) == 3 and args[0] == "nightly-tar":
        try:
            nightly_tar(Path(args[1]), Path(args[2]))
        except (OSError, bio.SqliteError, bio.TarError, BackupError) as e:
            print(f"error: the nightly backup could not be written ({type(e).__name__}: {e})", file=sys.stderr)
            sys.exit(1)
    elif len(args) == 5 and args[0] == "event-finished":
        _emit_event("backup.finished", "hub", {
            "file": args[1],
            "bytes": args[2],
            "encrypted": args[3],
            "nightly": args[4],
        })
    elif len(args) == 3 and args[0] == "event-failed":
        _emit_event("backup.failed", "hub", {
            "reason": args[1],
            "nightly": args[2],
        })
