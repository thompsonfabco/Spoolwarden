"""Backup archive creation, daily tarball conversion, listing, and download."""
from __future__ import annotations

import hashlib
import logging
import stat
import time
from contextlib import closing, ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from .. import API_VERSION, __version__, backup_crypt, backup_io as bio, config, demo, modules, nofollow, safe_fs
from .. import backup_source
from ..inventory_database import verify_snapshot
from .policy import (
    DAILY,
    WEBHOOK_DB,
    FORMAT,
    MAX_MANIFEST,
    MAX_REL,
    NAME,
    PRE_RESTORE,
    PREFIX,
    SPOOLMAN_USER,
    SPOOLMAN_DB_FORMAT,
    NATIVE_DB_FORMAT,
    NATIVE_MEMBER,
    META_DB_FORMAT,
    META_MEMBER,
    meta_db,
    native_db,
    BackupError,
    InDemo,
    _bad_rel,
    _emit_event,
    _excluded,
    _id_name,
    _modules_here,
    _names,
    _octal,
    _scratch_parent,
    _units,
    backups_dir,
    host,
    read_password,
    roots,
    spoolman_db,
)

log = logging.getLogger(__name__)

_ACL_TAGS = {0x01: "user", 0x02: "user", 0x04: "group", 0x08: "group", 0x10: "mask", 0x20: "other"}
_fds_on = bio.fds_on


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
        zi = bio.ZipInfo(name, date_time=max(time.localtime(max(mtime, 0))[:6], (1980, 1, 1, 0, 0, 0)))
        zi.compress_type = bio.ZIP_DEFLATED
        zi.external_attr = (0o100000 | (mode & 0o777)) << 16
        h = hashlib.sha256()
        with bio.member(self.zf, zi, "w", force_zip64=True) as out:
            n = bio.copy_stream(src, out, hasher=h)
        return h.hexdigest(), n

    def file(self, root: str, rel: str, src, mtime: float, mode: int, owner: str, group: str, like=None) -> None:
        sha, size = self.stream(f"files/{root}/{rel}", src, mtime, mode)
        bio.SubElement(
            self.files, "file", root=root, path=rel, sha256=sha, size=str(size),
            mode=_octal(mode), owner=owner, group=group,
        )

    def spoolman(self, src, mtime: float, mode: int, owner: str, group: str, like: bio.StatResult | None = None) -> None:
        sha, size = self.stream("spoolman/spoolman.db", src, mtime, mode)
        bio.SubElement(self.root, "spoolman", storage=SPOOLMAN_DB_FORMAT, sha256=sha,
                       size=str(size), mode=_octal(mode), owner=owner, group=group)

    def native_inventory(self, src, mtime, mode, owner, group, like=None):
        sha, size = self.stream(NATIVE_MEMBER, src, mtime, 0o600)
        bio.SubElement(self.root, "inventory", storage=NATIVE_DB_FORMAT, sha256=sha,
                       size=str(size), mode="0600", owner=owner, group=group)

    def native_meta(self, src, mtime, mode, owner, group, like=None):
        sha, size = self.stream(META_MEMBER, src, mtime, 0o600)
        bio.SubElement(self.root, "inventory-meta", storage=META_DB_FORMAT, sha256=sha,
                       size=str(size), mode="0600", owner=owner, group=group)

    def enterprise_db(self, src, manifest) -> None:
        sha, size = self.stream("enterprise/spoolwarden.dump", src, time.time(), 0o600)
        el = bio.enterprise_dump_manifest_element(manifest)
        el.set("sha256", sha)
        el.set("size", str(size))
        self.root.append(el)

    def finish(self, *, kit: str, created: float | str, mods: Iterable[str], units: dict[str, str], source: str,
               host_name: str | None = None, mtime: float | None = None) -> None:
        """Write manifest.xml and close the zip. `mtime` dates the manifest member; None takes the clock now."""
        r = self.root
        r.set("kit", kit)
        r.set("api", str(API_VERSION))
        r.set("host", host() if host_name is None else host_name)
        r.set("created", created if isinstance(created, str) else time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(created)))
        r.set("source", source)
        el = bio.SubElement(r, "modules")
        for m in sorted(mods):
            bio.SubElement(el, "module", name=m)
        el = bio.SubElement(r, "units")
        for u, state in sorted(units.items()):
            bio.SubElement(el, "unit", name=u, enabled=state)
        bio.indent(r)
        body = bio.tostring(r, encoding="utf-8", xml_declaration=True) + b"\n"
        if mtime is None:
            self.zf.writestr("manifest.xml", body)
        else:
            zi = bio.ZipInfo("manifest.xml", date_time=max(time.localtime(max(mtime, 0))[:6], (1980, 1, 1, 0, 0, 0)))
            zi.compress_type = self.zf.compression
            zi.external_attr = 0o600 << 16  # what writestr gives a member named by a string
            self.zf.writestr(zi, body)
        self.zf.close()


def _acl_text(blob: bytes) -> str | None:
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
    """The nightly's tar.gz (install/backup.sh), written by the same walk as the zip (`_walk`)."""

    def __init__(self, fh, scratch: Path):
        self.tf = bio.tar_writer(fh)
        self.scratch = scratch

    def folder(self, root: str, rel: str, mode: int, owner: str, group: str) -> None:
        pass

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
        st = bio.fstat(src.fileno())
        attrs = {} if like is not None else _pax_attrs(src.fileno(), False)
        with bio.spooled(self.scratch) as tmp:
            bio.copy_stream(src, tmp)
            ti = self._info(name, like if like is not None else st, bio.REGTYPE)
            ti.size = tmp.tell()
            ti.pax_headers = attrs
            tmp.seek(0)
            self.tf.addfile(ti, tmp)

    def file(self, root: str, rel: str, src, mtime: float, mode: int, owner: str, group: str, like=None) -> None:
        self._add(f"{root}/{rel}", src, like)

    def spoolman(self, src, mtime: float, mode: int, owner: str, group: str, like: bio.StatResult | None = None) -> None:
        self._add("spoolman.db", src, like)

    def native_inventory(self, src, mtime, mode, owner, group, like=None):
        self._add(NATIVE_MEMBER, src, like)

    def native_meta(self, src, mtime, mode, owner, group, like=None):
        self._add(META_MEMBER, src, like)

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


def _walk_one(w: _Writer, name: str, dfd: int, rel_dir: str) -> list[tuple[str, bio.StatResult, str]]:
    try:
        rfd = safe_fs.reopen_dir(dfd, rel_dir or name)
        try:
            entries = sorted(bio.listdir_fd(rfd))
        except BaseException:
            bio.close(rfd)
            raise
    except OSError as e:
        nofollow.skipped(f"{name}/{rel_dir}" if rel_dir else name, f"not listed, the walk stops here ({e.strerror or e})")
        return []
    try:
        w.enter(name, rel_dir, rfd)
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
        if _bad_rel(rel):
            nofollow.skipped(f"{name}/{rel}", f"a path a restore refuses (longer than {MAX_REL} characters or a bad name)")
            continue
        w.folder(name, rel, dst.st_mode, *_names(dst))
        keep.append((d, dst, rel))
    for f, fst in files:
        rel = f"{rel_dir}/{f}" if rel_dir else f
        if (name == "var/lib/filament-kit" and rel == WEBHOOK_DB) or _excluded(name, rel) or not stat.S_ISREG(fst.st_mode):
            continue
        if _bad_rel(rel):
            nofollow.skipped(f"{name}/{rel}", f"a path a restore refuses (longer than {MAX_REL} characters or a bad name)")
            continue
        fd = nofollow.open_node(f, dfd, f"{name}/{rel}", dirs=False)
        if fd is None:
            continue
        with bio.fdopen(fd, "rb") as src:
            got = bio.fstat(src.fileno())
            if (got.st_dev, got.st_ino) != (fst.st_dev, fst.st_ino):
                nofollow.skipped(f"{name}/{rel}", "changed while it was being read")
                continue
            w.file(name, rel, src, fst.st_mtime, fst.st_mode, *_names(fst))
    return keep


def _walk_fd(w: _Writer, name: str, top: int) -> None:
    frames: list[list] = [[top, False, _walk_one(w, name, top, ""), 0]]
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
            if fr[3] >= len(fr[2]):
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
    with bio.telemetry_snapshot():
        _walk_roots(w)


def _walk_roots(w: _Writer) -> None:
    if safe_fs.supported():
        for name, base in roots():
            try:
                dfd = safe_fs.open_dir(base)
            except OSError:
                continue
            try:
                st = bio.fstat(dfd)
                w.folder(name, "", st.st_mode, *_names(st))
                _walk_fd(w, name, dfd)
            finally:
                bio.close(dfd)
        return
    for name, base in roots():
        for kind, rel, st in bio.plain_walk(base, lambda rel, name=name: _excluded(name, rel)):
            if name == "var/lib/filament-kit" and rel == WEBHOOK_DB:
                continue
            if kind == "file":
                with bio.plain_open_file(base / rel) as src:
                    w.file(name, rel, src, st.st_mtime, st.st_mode, *_names(st))
            else:
                w.folder(name, rel, st.st_mode, *_names(st))


def _spoolman_pin(db: Path, owner=SPOOLMAN_USER) -> bio.StatResult | None:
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
    if st.st_uid not in safe_fs.owners(owner):
        raise BackupError(f"the Spoolman database is owned by another user (uid {st.st_uid})")
    return st


def _sqlite_pinned(db: Path, pinned: bio.StatResult | None):
    before = _fds_on(pinned) if pinned is not None else None
    src = bio.sqlite_ro(db)
    try:
        src.execute("SELECT count(*) FROM sqlite_master").fetchone()
        if before is not None and pinned is not None:
            if not (_fds_on(pinned) or set()) - before:
                raise BackupError("the Spoolman database changed while it was being opened; no backup was written")
    except BaseException:
        src.close()
        raise
    return src


def _take_copy(db: Path, pinned: bio.StatResult | None, user: str, copy: Path) -> None:
    """Fill `copy`, in root-only scratch, with an online copy of `db`. As root, a database in a folder another account
    can change is opened and copied by a child with the rights of its service account `user` (F65)."""
    if pinned is not None and safe_fs.really_root() and backup_source.others_can_change(db.parent):
        try:
            backup_source.copy_as(user, db, pinned, copy)
        except backup_source.CopyFailed as exc:
            raise BackupError(str(exc)) from exc
        return
    with closing(_sqlite_pinned(db, pinned)) as source, closing(bio.sqlite_scratch(copy)) as dest:
        source.backup(dest)


def _spoolman_copy(w: _Writer, scratch: Path) -> None:
    cfg = config.load()
    backend = cfg.get("inventory_backend", "spoolman")
    native = backend == "native"
    if not native and (backend != "spoolman" or not modules._not_a_remote_url(cfg.get("spoolman_url") or "")):
        return
    db = native_db() if native else spoolman_db()
    user = "spoolwarden-inventory" if native else SPOOLMAN_USER  # the service account the database belongs to
    if safe_fs.supported():
        pinned = _spoolman_pin(db, user)
        if pinned is None:
            if native:
                raise BackupError("the configured native inventory database is missing")
            return
        st = pinned
    else:
        st, pinned = bio.lstat(db), None
        if st is None or not stat.S_ISREG(st.st_mode):
            if native:
                raise BackupError("the configured native inventory database is unavailable")
            return
    copy = scratch / "spoolman.db"
    _take_copy(db, pinned, user, copy)
    if native:
        with closing(bio.sqlite_scratch(copy)) as dst, dst:
            try:
                verify_snapshot(dst)
            except ValueError as exc:
                raise BackupError(str(exc)) from exc
    with bio.open_scratch_read(copy) as fh:
        write = w.native_inventory if native else w.spoolman
        write(fh, st.st_mtime, st.st_mode, *_names(st), like=st)
    if native:
        _meta_copy(w, scratch)


def _meta_copy(w: _Writer, scratch: Path) -> None:
    """The meta file (field definitions and settings) as an online copy, when this Hub has one."""
    meta = meta_db()
    if safe_fs.supported():
        pinned = _spoolman_pin(meta, "spoolwarden-inventory")
        if pinned is None:
            return
        st = pinned
    else:
        st, pinned = bio.lstat(meta), None
        if st is None or not stat.S_ISREG(st.st_mode):
            return
    copy = scratch / "meta.db"
    _take_copy(meta, pinned, "spoolwarden-inventory", copy)
    with bio.open_scratch_read(copy) as fh:
        w.native_meta(fh, st.st_mtime, st.st_mode, *_names(st), like=st)


def _webhook_copy(w, scratch):
    path = config.paths().state / WEBHOOK_DB
    if not bio.is_file(path):
        return
    pinned = _spoolman_pin(path, config.KIT_USER) if safe_fs.supported() else None
    st = pinned or bio.lstat(path)
    if st is None or (safe_fs.supported() and pinned is None):
        raise BackupError("the webhook database changed during backup")
    copy = scratch / WEBHOOK_DB
    try:
        _take_copy(path, pinned, config.KIT_USER, copy)
        with closing(bio.sqlite_scratch(copy)) as dest:
            bio.disarm_webhook_copy(dest)
    except (ValueError, bio.SqliteError) as exc:
        raise BackupError("the webhook settings could not be backed up safely") from exc
    with bio.open_scratch_read(copy) as stream:
        w.file("var/lib/filament-kit", WEBHOOK_DB, stream, st.st_mtime, 0o600, *_names(st), like=st)


def _enterprise_dump(w: _Writer, scratch: Path) -> None:
    if "enterprise" not in _modules_here():
        return
    dump_file = scratch / "spoolwarden.dump"
    try:
        manifest = bio.enterprise_dump(dump_file)
    except Exception as e:  # noqa: BLE001
        raise BackupError(f"Enterprise database dump failed ({type(e).__name__}: {e})") from None
    with bio.open_scratch_read(dump_file) as fh:
        w.enterprise_db(fh, manifest)


def zip_name(prefix: str = PREFIX, now: float | None = None, *, encrypted: bool = False) -> str:
    stamp = time.strftime("%Y%m%d-%H%M", time.localtime(time.time() if now is None else now))
    ext = ".zip.enc" if encrypted else ".zip"
    return f"{prefix}-{host()}-{stamp}-v{__version__}{ext}"


def create(
    dest: Path | None = None,
    *,
    prefix: str = PREFIX,
    now: float | None = None,
    step: Callable[[str], None] | None = None,
    actor: str = "hub",
    password: str | None = None,
) -> Path:
    """Write a backup zip (or `.zip.enc` when a backup password is set) into `dest`."""
    if demo.is_on():
        raise InDemo()
    step = step or (lambda _text: None)
    dest = Path(dest) if dest is not None else backups_dir()
    bio.make_dirs(dest, 0o700)
    if dest == backups_dir():
        bio.chmod_folder(dest, 0o700)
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
                with fh, ExitStack() as stack:
                    w = _Writer(fh)
                    stack.callback(w.zf.close)
                    _capture_inventory_and_state(w, scratch_dir, step)
                    step("Writing the zip")
                    w.finish(
                        kit=__version__,
                        created=time.time() if now is None else now,
                        mods=mods,
                        units=_units(mods),
                        source="made",
                    )
                if encrypted:
                    assert pwd is not None
                    bio.encrypt_file(zip_target, part, pwd)
                else:
                    bio.sync_file(part)      # the zip is on the disk before its name says it is a finished backup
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


def _capture_inventory_and_state(w, scratch, step):
    with bio.inventory_snapshot(), bio.production_artifact_snapshot(config.paths().state):
        step("Copying the Spoolman database")
        _spoolman_copy(w, scratch)
        _enterprise_dump(w, scratch)
        _webhook_copy(w, scratch)
        step("Collecting the settings and pairings")
        _walk(w)


def nightly_tar(dest: Path, scratch: Path) -> None:
    """Write the nightly `<date>.tar.gz` to `dest` using `scratch`."""
    with bio.open_trunc(dest) as fh:
        w = _TarWriter(fh, scratch)
        capture = str(int(time.time())).encode("ascii")
        stamp = bio.TarInfo("spoolwarden-capture-time")
        stamp.size = len(capture)
        w.tf.addfile(stamp, bio.BytesIO(capture))
        _capture_inventory_and_state(w, scratch, lambda _step: None)
        w.finish()
        bio.write_all(fh, b"")


def from_daily(tar_path: Path, out) -> None:
    """Convert a daily `<date>.tar.gz` into a backup zip written to `out`."""
    w = _Writer(out)
    names = dict(roots())
    xml_mods: list[str] | None = None
    json_mods: list[str] | None = None
    dump_sha: str | None = None
    dump_size = 0
    captured_at = None
    dump_el = None
    with bio.open_tar(tar_path) as tf:
        for m in tf:
            name = m.name[2:] if m.name.startswith("./") else m.name
            if name in ("", "."):
                continue
            if name == "spoolwarden-capture-time" and m.isfile():
                if captured_at is not None or not 1 <= m.size <= 10:
                    raise BackupError("invalid nightly backup capture timestamp")
                raw = tf.extractfile(m).read(11)
                if len(raw) != m.size or not raw.isdigit():
                    raise BackupError("invalid nightly backup capture timestamp")
                captured_at = int(raw)
                continue
            if name == "spoolman.db" and m.isfile():
                w.spoolman(tf.extractfile(m), m.mtime, m.mode, m.uname, m.gname)
                continue
            if name == NATIVE_MEMBER and m.isfile():
                w.native_inventory(tf.extractfile(m), m.mtime, m.mode, m.uname, m.gname)
                continue
            if name == META_MEMBER and m.isfile():
                w.native_meta(tf.extractfile(m), m.mtime, m.mode, m.uname, m.gname)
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
    source = ("daily captured " if captured_at is not None else "daily ") + tar_path.name
    w.finish(kit=__version__, created=captured_at if captured_at is not None else bio.lstat(tar_path).st_mtime,
             mods=mods, units={}, source=source)


@dataclass
class Entry:
    name: str
    download: str
    size: int
    at: float
    kind: str
    encrypted: bool = False


def open_for_download(name: str, password: str | None = None) -> tuple[int, str]:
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


def nightly_encrypt(src: Path, dst: Path) -> int:
    from .policy import password_path
    enterprise_on = "enterprise" in _modules_here()
    try:
        text = bio.read_bytes(password_path(), 64 * 1024).decode("utf-8").rstrip("\r\n")
    except FileNotFoundError:
        if enterprise_on:
            log.error("nightly backup: a backup password is required while the Enterprise module is enabled; no backup was written")
            return 1
        return 2
    except (OSError, UnicodeDecodeError) as e:
        log.error("nightly backup: the backup password file cannot be read (%s); no backup was written", type(e).__name__)
        return 1
    if not text:
        if enterprise_on:
            log.error("nightly backup: a backup password is required while the Enterprise module is enabled; no backup was written")
            return 1
        return 2
    bio.encrypt_file(src, dst, text)
    return 0
