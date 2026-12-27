"""Backup archive verification and manifest parsing."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import __version__, backup_io as bio, config, modules, release
from .policy import (
    CHUNK,
    DAMAGED,
    FORMAT,
    MAX_MANIFEST,
    MAX_TOTAL,
    SPOOLMAN_DB_FORMAT,
    NATIVE_DB_FORMAT,
    NATIVE_MEMBER,
    META_DB_FORMAT,
    META_MEMBER,
    BackupError,
    _bad_rel,
    _base_host_files_kept,
    _excluded,
    _host_bound,
    roots,
)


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
    left_out: list[str] = field(default_factory=list)
    host_etc_files: list[str] = field(default_factory=list)
    native_inventory: Item | None = None
    meta_inventory: Item | None = None      # the meta file member (field definitions and settings), when there is one
    import_report: object | None = None     # set by the restore for a Spoolman archive: its ImportReport

    @property
    def inventory(self) -> Item | None:
        return self.native_inventory or self.spoolman

    @property
    def files(self) -> list[Item]:
        return [i for i in self.items if i.kind == "file"]

    def etc_files(self) -> list[str]:
        """Every file the restore writes under /etc/filament-kit, by name."""
        return sorted(i.path for i in self.files if i.root == "etc/filament-kit")

    def host_files(self) -> list[str]:
        """Every host-bound settings file in the archive that `--with-host-files` would write."""
        return sorted(self.host_etc_files)

    def summary(self) -> dict:
        return {
            "kit": self.kit,
            "host": self.host,
            "created": self.created,
            "modules": self.modules,
            "files": len(self.files),
            "spoolman": self.spoolman is not None,
            "native_inventory": self.native_inventory is not None,
            "enterprise_db": self.enterprise_db is not None,
            "size": (
                sum(i.size for i in self.files)
                + (self.inventory.size if self.inventory else 0)
                + (self.meta_inventory.size if self.meta_inventory else 0)
                + (self.enterprise_db.size if self.enterprise_db else 0)
            ),
        }


def _mode(text: str | None, kind: str) -> int:
    if not text or not re.fullmatch(r"[0-7]{3,4}", text):
        raise BackupError("the manifest has a bad mode")
    m = int(text, 8)
    return m & (0o3777 if kind != "file" else 0o0777)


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


def _parse_manifest_header(zf) -> tuple[object, Manifest]:
    try:
        info = zf.getinfo("manifest.xml")
    except KeyError:
        raise BackupError("this zip is not a Spoolwarden backup: it has no manifest.xml") from None
    if info.file_size > MAX_MANIFEST:
        raise BackupError("the manifest is too large")
    try:
        root = bio.parse_xml(zf.read(info))
    except Exception:  # noqa: BLE001
        raise BackupError("the manifest cannot be read") from None
    if root.tag not in ("filament-kit-backup", "spoolwarden-backup") or root.get("format") != FORMAT:
        raise BackupError("this backup has a format this version of Spoolwarden does not know")
    kit = root.get("kit") or ""
    try:
        if kit or not (root.get("source") or "").startswith("daily "):    # an older release's nightly names none
            release.parse_version(kit)
    except release.ReleaseError:
        raise BackupError("the manifest names no kit version") from None
    m = Manifest(
        kit=kit,
        api=root.get("api") or "",
        host=re.sub(r"[^A-Za-z0-9-]", "", root.get("host") or "")[:63],
        created=(root.get("created") or "")[:40],
        source=(root.get("source") or "")[:120],
        modules=sorted({e.get("name") for e in root.iterfind("modules/module") if e.get("name") in modules.MODULES}),
        units={
            e.get("name"): (e.get("enabled") or "")[:40]
            for e in root.iterfind("units/unit")
            if re.fullmatch(r"[A-Za-z0-9@._-]{1,100}", e.get("name") or "")
        },
    )
    return root, m


def _collect_manifest_items(root, m: Manifest, names: set[str], *, with_host_files: bool) -> set[str]:
    base_too = _base_host_files_kept(m.modules)
    expected = {"manifest.xml"}
    seen_paths: set[tuple[str | None, str]] = set()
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
            m.left_out.append(f"{item.root}/{rel}")
            continue
        if rel and _host_bound(item.root, rel, base_too):
            if item.kind == "file":
                m.host_etc_files.append(rel)
            if not with_host_files:
                m.left_out.append(f"{item.root}/{rel}")
                continue
        m.items.append(item)
    return expected


def _collect_special_items(root, m: Manifest, expected: set[str]) -> None:
    databases = root.findall("spoolman") + root.findall("inventory")
    if len(databases) > 1:
        raise BackupError("the manifest declares the inventory database more than once")
    if databases:
        sp = databases[0]
        native = sp.tag == "inventory"
        if ((native and sp.get("storage") != NATIVE_DB_FORMAT)
                or (not native and sp.get("storage", SPOOLMAN_DB_FORMAT) != SPOOLMAN_DB_FORMAT)):
            raise BackupError("this version cannot restore the declared inventory database format")
        item = Item(
            "", NATIVE_MEMBER if native else "spoolman.db", "file", _mode(sp.get("mode"), "file"),
            _who(sp.get("owner")), _who(sp.get("group")), sp.get("sha256") or "", _size(sp.get("size")),
        )
        if not re.fullmatch(r"[0-9a-f]{64}", item.sha256) or item.size < 0:
            raise BackupError("the manifest has a bad hash or size")
        if native:
            m.native_inventory = item
            expected |= {NATIVE_MEMBER}
        else:
            m.spoolman = item
            expected |= {"spoolman/spoolman.db"}
    metas = root.findall("inventory-meta")
    if len(metas) > 1 or (metas and m.native_inventory is None):
        raise BackupError("the manifest declares the inventory meta file wrongly")
    if metas:
        el = metas[0]
        if el.get("storage") != META_DB_FORMAT:
            raise BackupError("this version cannot restore the declared inventory meta file format")
        meta = Item("", META_MEMBER, "file", _mode(el.get("mode"), "file"), _who(el.get("owner")),
                    _who(el.get("group")), el.get("sha256") or "", _size(el.get("size")))
        if not re.fullmatch(r"[0-9a-f]{64}", meta.sha256) or meta.size < 0:
            raise BackupError("the manifest has a bad hash or size")
        m.meta_inventory = meta
        expected |= {META_MEMBER}
    edb = root.find("enterprise-db")
    if edb is not None:
        m.enterprise_db = Item(
            "", "enterprise/spoolwarden.dump", "file", 0o600, "root", "root",
            edb.get("sha256") or "", _size(edb.get("size")),
        )
        if not re.fullmatch(r"[0-9a-f]{64}", m.enterprise_db.sha256) or m.enterprise_db.size < 0:
            raise BackupError("the manifest has a bad Enterprise database hash or size")
        m.enterprise_db_xml = bio.tostring(edb, encoding="utf-8", xml_declaration=True) + b"\n"
        expected |= {"enterprise/spoolwarden.dump"}


def _verify_member_hashes(zf, m: Manifest) -> None:
    extra_items = (([m.inventory] if m.inventory else []) + ([m.meta_inventory] if m.meta_inventory else [])
                   + ([m.enterprise_db] if m.enterprise_db else []))
    for it in m.files + extra_items:
        if it is m.meta_inventory:
            name = META_MEMBER
        elif it is m.inventory:
            name = NATIVE_MEMBER if m.native_inventory else "spoolman/spoolman.db"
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
            n = -1
        if n != it.size or h.hexdigest() != it.sha256:
            raise BackupError(f"a file in the backup is damaged or changed ({it.root or 'spoolman'}/{it.path})")


def _free_bytes() -> int:
    """Free bytes where a restore writes: the backups folder and the state folder, or the nearest folder above."""
    found = []  # free bytes of each of the two places
    for place in (config.paths().backups, config.paths().state):
        while not bio.exists(place) and place != place.parent:
            place = place.parent
        found.append(bio.free_bytes(place))
    return min(found)


def verify(path: Path, *, with_host_files: bool = False) -> Manifest:
    """Read and check a backup zip: its manifest, that it lists exactly what the zip holds, and every hash."""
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
        root, m = _parse_manifest_header(zf)
        expected = _collect_manifest_items(root, m, names, with_host_files=with_host_files)
        _collect_special_items(root, m, expected)
        held = {i.filename for i in zf.infolist()}
        if held != expected:
            raise BackupError(
                "the zip and its manifest do not match: "
                + ("files not listed are in it" if held - expected else "listed files are missing")
            )
        total = (
            sum(i.size for i in m.files)
            + (m.inventory.size if m.inventory else 0)
            + (m.meta_inventory.size if m.meta_inventory else 0)
            + (m.enterprise_db.size if m.enterprise_db else 0)
        )
        # MAX_TOTAL always passes; more than that only when it fits, since the print files can exceed any fixed size
        if total > MAX_TOTAL and total > (free := _free_bytes()):
            raise BackupError(
                f"the backup is larger than Spoolwarden restores on this disk: it unpacks to {total / 2**30:.1f} GiB "
                f"and {free / 2**30:.1f} GiB is free. Free more space on this machine, then try again")
        _verify_member_hashes(zf, m)
    return m


def restore_database_xml(path: Path, m: Manifest) -> bytes | None:
    """Only the verified host file selected for installation can change the destination. The dump sidecar
    describes the source. Keep connection details out of the Manifest and its reports."""
    for item in m.files:
        if (item.root, item.path) != ("etc/filament-kit", "enterprise/database.xml"):
            continue
        if item.size > MAX_MANIFEST:
            raise BackupError("the Enterprise database settings are too large to verify")
        try:
            with bio.open_zip(path) as zf, bio.member(zf, f"files/{item.root}/{item.path}") as src:
                data = src.read(item.size + 1)
        except DAMAGED:
            raise BackupError("the Enterprise database settings could not be read") from None
        if len(data) != item.size or hashlib.sha256(data).hexdigest() != item.sha256:
            raise BackupError("the Enterprise database settings changed after verification")
        return data
    return None


def refusal(m: Manifest) -> str | None:
    """Why this kit will not restore `m`, or None."""
    if m.kit and release.parse_version(m.kit) > release.parse_version(__version__):
        how = (f"it was never published; {config.FROM_FOLDER}" if release.unpublished(m.kit)
               else f"{config.GET_COMMAND} --version {m.kit}")
        return (
            f"this backup was made by Spoolwarden {m.kit}, newer than this {__version__}: install {m.kit} first "
            f"({how}), then restore"
        )
    return None
