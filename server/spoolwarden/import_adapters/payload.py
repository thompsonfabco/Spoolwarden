"""The import adapters of the payload stores (T06-1): live slicer files (C02), builds and their held copies (C04,
M18), the downloaded library and its records (C10, C09) and published artifact bytes (O40).

Each row is what the PostgreSQL branch of the module that owns the store would have written. A column the program
fills with the current time takes the time of the source file. Unfinished uploads (O41a) give no rows: an upload
session lasts 24 hours and is left out of restores. Each one found is reported, so that it can be sent again."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from .. import datastore_mode, library
from . import core

_LIVE_TREES = (("user", "live/user"), ("orca/user", "live/orca/user"), ("orca/system", "live/orca/system"))  # live_file
_LIVE_NAMES = {"meta.json", "meta.xml", "meta.json.sha256", "user", "system", "orca"}  # what live/ holds
_MAX_LIVE_FILE = 4 << 20                                # the column's limit for one live file
_MAX_PATH = 512                                         # the column's limit for a path in a live tree
_STAMP = re.compile(r"\d{8}-\d{6}(?:-[1-9]\d{0,5})?")  # a build folder's name (profiles.builds.STAMP_RE)
_BUILD_TREES = ("base", "orca", "exports")              # build_file trees below a build folder
_HELD = "held"                                          # the folder of a build's held copies
_HELD_TREES = ("base", "orca")                          # the trees that have held copies
_MAX_STATE = 64 << 20                                   # no state file read by the program is larger
_POINTERS = ("current", "previous")                     # library records that name a version
_RECORDS = ("rolled_back", "last_check")                # the other library records
_DIGEST = re.compile(r"[0-9a-f]{64}")                   # an artifact file's name
_CHUNK = 1024 * 1024                                    # artifact_store.CHUNK_BYTES
_MAX_ARTIFACT = 512 * _CHUNK                            # the column's limit for one artifact
_DRIVE = re.compile(r"[A-Za-z]:")                       # a path that starts like a Windows drive

_LINK = "a link or not a regular file"                  # the reason of anything that is not a plain file
_STRAY = "not a file or folder this store writes"       # the reason of an unknown name
_BAD_PATH = "the path cannot be stored"                 # the reason of a name the column cannot take
_TOO_LARGE = "larger than the column allows"            # the reason of an oversized file
_BAD_STATE = "not a readable state file"                # the reason of a damaged record
_NO_MANIFEST = "the build has no manifest"              # the reason of a build without BUILD
_NO_BUILD = "its build is not imported"                 # the reason of a held copy without its build
_BAD_INDEX = "the version has no readable index"        # the reason of a damaged library version
_BAD_ROW = "not a valid row of the index"               # the reason of a damaged index row
_NO_ENTRY = "the index names a file that is missing"    # the reason of a dangling index row
_WRONG_SUM = "does not match its digest"                # the reason of changed bytes
_NO_VERSION = "names no version that is imported"       # the reason of a dangling pointer
_EMPTY = "the file is empty"                            # the reason of an artifact without bytes


# ---------------------------------------------------------------- files

def _place(path: Path, root: Path) -> str:
    """The name of a source file for the report, safe to encode."""
    return path.relative_to(root).as_posix().encode("utf-8", "backslashreplace").decode("utf-8")


def _list(code: str, folder: Path, root: Path) -> Iterator[Path | core.Refused]:
    """The names in `folder`, sorted, seals left out."""
    try:
        found = core.entries(folder)
    except core.Unreadable as error:
        yield core.Refused(code, _place(folder, root), str(error))
        return
    for path in found:
        if not path.name.endswith(datastore_mode.SEAL_SUFFIX):
            yield path


def _walk(code: str, folder: Path, root: Path) -> Iterator[tuple[str, Path] | core.Refused]:
    """(relative POSIX path, path) of every regular file under `folder`; anything else is refused."""
    for path in _list(code, folder, root):
        if isinstance(path, core.Refused):
            yield path
        elif not (core.is_dir(path) or core.is_file(path)):
            yield core.Refused(code, _place(path, root), _LINK)
        elif core.is_dir(path):
            for item in _walk(code, path, root):
                yield item if isinstance(item, core.Refused) else (f"{path.name}/{item[0]}", item[1])
        else:
            yield path.name, path


def _storable_name(name: str) -> bool:
    """Whether a relative path can be stored and copied out again."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return ("\\" not in name and not _DRIVE.match(name)
            and all(part not in ("", ".", "..") for part in name.split("/")))


def _time(path: Path) -> datetime:
    return datetime.fromtimestamp(core.mtime(path), timezone.utc)


def _content(code: str, path: Path, root: Path, cap: int = core.MAX_FILE) -> bytes | core.Refused:
    try:
        data = core.read_bytes(path, cap)
    except core.Unreadable as error:
        return core.Refused(code, _place(path, root), str(error))
    return core.Refused(code, _place(path, root), "cannot be opened") if data is None else data


# ---------------------------------------------------------------- state files

def _storable(value) -> bool:
    """Whether jsonb can hold the value: finite numbers, text without NUL or lone surrogates."""
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return "\x00" not in value
    if isinstance(value, list):
        return all(map(_storable, value))
    if isinstance(value, dict):
        return all(_storable(k) and _storable(v) for k, v in value.items())
    return True


def _object(raw: bytes) -> dict | None:
    """The JSON object in `raw`, or None when it is not one."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


class _Found(tuple):
    """What `_state` found: (data, the file that holds it), and the damaged XML form passed over, or None."""
    torn: Path | None = None        # to be reported


def _state(path: Path, *, keep_version: bool = False) -> "_Found | None":
    """(data, the file that holds it) of the state file `path`, given by its JSON name; None when there is none.

    statexml.read's choice of form, without its writes: the XML form wins, unless the JSON form changed after the
    program last wrote it, and a recorded JSON form that is gone means the file was deleted. A damaged XML form gives
    way to a good JSON form, as in the program, and is marked `torn`; with no good form the file is refused."""
    xml = path.with_suffix(".xml")
    torn = None
    try:
        raw = core.read_bytes(xml, _MAX_STATE)
    except core.Unreadable:
        raw, torn = None, xml
    if raw is not None:
        from ..profiles import statexml     # not at the top: it needs defusedxml
        try:
            statexml.loads(raw, statexml.tag_of(path))
        except (statexml.StateXmlError, RecursionError):
            raw, torn = None, xml
    data = None
    if raw is not None:
        from ..profiles import statexml     # not at the top: it needs defusedxml
        try:
            data = statexml.loads(raw, statexml.tag_of(path), keep_version=keep_version)
        except (statexml.StateXmlError, RecursionError):
            raise core.Unreadable(_BAD_STATE) from None
        source = xml
        recorded = core.read_bytes(path.with_name(path.name + ".sha256"), _MAX_STATE)
        if recorded and recorded.strip():
            old = core.read_bytes(path, _MAX_STATE)
            if old is None:
                return None
            newer = _object(old) if hashlib.sha256(old).hexdigest().encode() != recorded.strip() else None
            if newer is not None and ({k: v for k, v in newer.items() if k != "version"}
                                      != {k: v for k, v in data.items() if k != "version"}):
                data = {"version": 1, **newer} if keep_version else newer
                source = path
    else:
        old = core.read_bytes(path, _MAX_STATE)
        if old is None:
            if torn:
                raise core.Unreadable(_BAD_STATE)
            return None
        data = _object(old)
        source = path
    if data is None or not _storable(data):
        raise core.Unreadable(_BAD_STATE)
    found = _Found((data, source))
    found.torn = torn
    return found


# ---------------------------------------------------------------- C02: live slicer files

def _live_files(folder: Path, root: Path) -> Iterator[tuple[str, dict] | core.Refused]:
    """(relative path, columns) of each file of one live tree."""
    for item in _walk("C02", folder, root):
        if isinstance(item, core.Refused):
            yield item
            continue
        name, path = item
        if not _storable_name(name) or len(name) > _MAX_PATH:
            yield core.Refused("C02", _place(path, root), _BAD_PATH)
            continue
        data = _content("C02", path, root, _MAX_LIVE_FILE)
        if isinstance(data, core.Refused):
            yield data
            continue
        yield name, {"rel_path": name, "content": data, "sha256": hashlib.sha256(data).hexdigest()}


def _read_live(source: core.Source) -> Iterator[core.Row | core.Refused]:
    root = source.state / "profiles"
    live = root / "live"
    for folder, known in ((live, _LIVE_NAMES), (live / "orca", {"user", "system"})):
        for path in _list("C02", folder, root):
            if isinstance(path, core.Refused):
                yield path
            elif path.name not in known:
                yield core.Refused("C02", _place(path, root), _STRAY)
    for tree, sub in _LIVE_TREES:
        for item in _live_files(root / sub, root):
            if isinstance(item, core.Refused):
                yield item
            else:
                yield core.Row("profiles.live_file", (tree, item[0]), {"tree": tree, **item[1]})
    for item in _live_files(live / "system", root):
        if isinstance(item, core.Refused):
            yield item
        else:
            yield core.Row("profiles.live_system_file", (item[0],), item[1])
    try:
        meta = _state(live / "meta.json")
    except core.Unreadable as error:
        yield core.Refused("C02", "live/meta", str(error))
        return
    if meta is not None:
        if meta.torn:
            yield core.Refused("C02", "live/meta.xml", core.TORN)
        yield core.Row("profiles.live_meta", (True,),
                       {"singleton": True, "body": meta[0], "updated_at": _time(meta[1])})


# ---------------------------------------------------------------- C04, M18: builds

def _read_build(folder: Path, root: Path) -> Iterator[core.Row | core.Refused]:
    stamp = folder.name
    try:
        manifest = _state(folder / "BUILD.json")
        slicer = _state(folder / "SLICER.json")
        reason = _NO_MANIFEST if manifest is None else None
    except core.Unreadable as error:
        reason = str(error)
    if reason is None:
        for found in (manifest, slicer):
            if found is not None and found.torn:
                yield core.Refused("C04", _place(found.torn, root), core.TORN)
        trees = {} if slicer is None else {t: v for t, v in slicer[0].items()
                                           if t in _HELD_TREES and isinstance(v, dict)}
        yield core.Row("profiles.build", (stamp,), {
            "stamp": stamp, "manifest": manifest[0], "slicer": trees,
            "has_orca": core.is_dir(folder / "orca")})
    else:
        yield core.Refused("C04", _place(folder, root), reason)
    for item in _walk("C04", folder, root):
        if isinstance(item, core.Refused):
            yield item
            continue
        name, path = item
        parts = name.split("/")
        held = parts[0] == _HELD and len(parts) > 1
        code = "M18" if held else "C04"
        if reason is not None:
            yield core.Refused(code, _place(path, root), _NO_BUILD)
            continue
        if held and len(parts) == 3 and parts[1] in _HELD_TREES:
            table, tree, short = "profiles.build_held", parts[1], parts[2]
        elif len(parts) == 1:
            table, tree, short = "profiles.build_file", "", name
        elif parts[0] in _BUILD_TREES:
            table, tree, short = "profiles.build_file", parts[0], "/".join(parts[1:])
        else:
            yield core.Refused(code, _place(path, root), _STRAY)
            continue
        if not _storable_name(name):
            yield core.Refused(code, _place(path, root), _BAD_PATH)
            continue
        data = _content(code, path, root)
        if isinstance(data, core.Refused):
            yield data
            continue
        yield core.Row(table, (stamp, tree, short), {
            "stamp": stamp, "tree": tree, "name": short, "content": data,
            "sha256": hashlib.sha256(data).hexdigest()})


def _read_builds(source: core.Source) -> Iterator[core.Row | core.Refused]:
    root = source.state / "profiles"
    for folder in _list("C04", root / "builds", root):
        if isinstance(folder, core.Refused):
            yield folder
        elif not core.is_dir(folder):
            yield core.Refused("C04", _place(folder, root), _LINK)
        elif not _STAMP.fullmatch(folder.name):
            yield core.Refused("C04", _place(folder, root), _STRAY)
        else:
            yield from _read_build(folder, root)


# ---------------------------------------------------------------- C10, C09: the library

def _read_version(folder: Path, root: Path, imported: dict) -> Iterator[core.Row | core.Refused]:
    """The rows of one version folder; its index digest goes into `imported`."""
    raw = _content("C10", folder / "index.json", root, library.INDEX_LIMIT)
    if isinstance(raw, core.Refused):
        index = None
    else:
        index = _object(raw)
    number = None if index is None else index.get("library_version")
    rows = None if index is None else index.get("entries")
    if type(number) is not int or not -(1 << 31) <= number < 1 << 31 or not isinstance(rows, list):
        yield core.Refused("C10", _place(folder, root), _BAD_INDEX)
        return
    name = folder.name
    imported[name] = hashlib.sha256(raw).hexdigest()
    yield core.Row("profiles.library_version", (name,), {"dir": name, "library_version": number, "index_doc": raw})
    files = {}
    for item in _walk("C10", folder, root):
        if isinstance(item, core.Refused):
            yield item
        elif item[0] != "index.json":
            files[item[0]] = item[1]
    seen = set()
    for i, row in enumerate(rows):
        entry = row.get("path") if isinstance(row, dict) else None
        if not isinstance(entry, str) or not library.ROW_PATH.fullmatch(entry) or entry in seen:
            yield core.Refused("C10", f"{_place(folder, root)}/index.json entry {i}", _BAD_ROW)
            continue
        seen.add(entry)
        path = files.pop(entry, None)
        if path is None:
            yield core.Refused("C10", f"{_place(folder, root)}/{entry}", _NO_ENTRY)
            continue
        data = _content("C10", path, root)
        if isinstance(data, core.Refused):
            yield data
            continue
        digest = hashlib.sha256(data).hexdigest()
        if digest != row.get("sha256"):
            yield core.Refused("C10", _place(path, root), _WRONG_SUM)
            continue
        yield core.Row("profiles.library_entry", (name, entry),
                       {"dir": name, "path": entry, "content": data, "sha256": digest})
    for path in files.values():
        yield core.Refused("C10", _place(path, root), _STRAY)


def _read_library(source: core.Source) -> Iterator[core.Row | core.Refused]:
    root = source.state / "library"
    imported: dict[str, str] = {}                       # version folder -> digest of its index
    for folder in _list("C10", root / "versions", root):
        if isinstance(folder, core.Refused):
            yield folder
        elif not core.is_dir(folder):
            yield core.Refused("C10", _place(folder, root), _LINK)
        elif not library.VERSION_DIR.fullmatch(folder.name):
            yield core.Refused("C10", _place(folder, root), _STRAY)
        else:
            yield from _read_version(folder, root, imported)
    for name in (*_POINTERS, *_RECORDS):
        pointer = name in _POINTERS
        try:
            found = _state(root / f"{name}.json", keep_version=pointer)
        except core.Unreadable as error:
            yield core.Refused("C09", name, str(error))
            continue
        if found is None:
            continue
        if found.torn:
            yield core.Refused("C09", f"{name}.xml", core.TORN)
        body, path = found
        if pointer:
            version = body.get("dir")
            if not isinstance(version, str) or version not in imported:
                yield core.Refused("C09", name, _NO_VERSION)
                continue
            body = {**body, "index_sha256": imported[version]}
        yield core.Row("profiles.library_control", (name,),
                       {"name": name, "body": body, "updated_at": _time(path)})


# ---------------------------------------------------------------- O40: artifact bytes

def _pieces(path: Path) -> Iterator[bytes]:
    """The file in the program's chunks, links not followed."""
    with core.open_binary(path) as handle:
        yield from iter(lambda: handle.read(_CHUNK), b"")


def _read_artifacts(source: core.Source) -> Iterator[core.Row | core.Refused]:
    root = source.state / "production"
    for path in _list("O40", root / "artifacts", root):
        if isinstance(path, core.Refused):
            yield path
            continue
        place = _place(path, root)
        try:
            info = core.lstat(path)
            if info is None:
                yield core.Refused("O40", place, "cannot be opened")
                continue
            if not stat.S_ISREG(info.st_mode):
                yield core.Refused("O40", place, _LINK)
                continue
            if not _DIGEST.fullmatch(path.name):
                yield core.Refused("O40", place, _STRAY)
                continue
            if not 0 < info.st_size <= _MAX_ARTIFACT:
                yield core.Refused("O40", place, _EMPTY if not info.st_size else _TOO_LARGE)
                continue
            whole, length, count = hashlib.sha256(), 0, 0
            for piece in _pieces(path):
                whole.update(piece)
                length, count = length + len(piece), count + 1
            if whole.hexdigest() != path.name:
                yield core.Refused("O40", place, _WRONG_SUM)
                continue
            yield core.Row("production.artifact_blob", (path.name,),
                           {"digest": path.name, "byte_length": length, "chunk_count": count})
            for seq, piece in enumerate(_pieces(path)):
                yield core.Row("production.artifact_chunk", (path.name, seq), {
                    "digest": path.name, "seq": seq, "data": piece,
                    "chunk_sha256": hashlib.sha256(piece).hexdigest()})
        except core.Unreadable as error:
            yield core.Refused("O40", place, str(error))
        except OSError:
            yield core.Refused("O40", place, "cannot be opened")


def _read_uploads(source: core.Source) -> Iterator[core.Row | core.Refused]:
    root = source.state
    for item in _list("O41a", root / "production" / "quarantine", root):
        if isinstance(item, core.Refused):
            yield item
        else:
            yield core.Refused("O41a", _place(item, root), "an unfinished upload is not imported: send it again")


ADAPTERS: tuple[core.Adapter, ...] = (                  # parents before children
    core.Adapter(("C02",), 1, ("profiles.live_file", "profiles.live_system_file", "profiles.live_meta"), _read_live),
    core.Adapter(("C04", "M18"), 1, ("profiles.build", "profiles.build_file", "profiles.build_held"), _read_builds),
    core.Adapter(("C10", "C09"), 1, ("profiles.library_version", "profiles.library_entry",
                                     "profiles.library_control"), _read_library),
    core.Adapter(("O40",), 1, ("production.artifact_blob", "production.artifact_chunk"), _read_artifacts),
    core.Adapter(("O41a",), 1, (), _read_uploads),       # report only
)
