"""The slicer-preset state files as XML, and the one way every reader and writer of them goes.

A state file that was `name.json` is `name.xml` (the root element is the lower-case stem: `lines`, `installed`,
`owner-edits`, `build`, `slicer`, `kept`, ...). The form follows the one `printers.xml` and `storage.xml` use:

* a single value is an attribute (a number or true/false is written as such; a text that would read back as one, or
  holds a line break, is written as element text instead);
* a list is an element `as="list"` with repeated `<item>` children, and an object whose keys are not plain names
  (preset names) is `as="map"` with `<entry key="...">` children;
* free text is element text; an empty object is `as="dict"`; an absent value is `as="null"`;
* names are lower-case with hyphens (`orca_stamp` is written `orca-stamp`);
* the root has `version`, the file format (a file whose own data has a `version`, `lines`, uses that one).

The Python copy for Slicer Sync is `pc-sync/sw_sync/statexml.py`; the two codecs write the same bytes (a test holds them
to it). Reading goes through defusedxml (no DTD, no entities); a file larger than MAX_BYTES is not read.

A reader gets the XML form when there is one and it can be read. With only the JSON form it reads that and writes the
XML form once (`read` moves it; a failing move changes nothing). An XML file that cannot be read is never overwritten:
the next write keeps it (`quarantine`) as `<name>.xml.unreadable` (earlier copies `.1`, `.2`, ...; five at most). Both forms stay for one release (a rollback reads the JSON form as
it was at the move); the release after next deletes the JSON files.
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import math
import os
import re
import stat
from pathlib import Path

from .. import safe_fs
from ..bridge import xmlfile

FORMAT = 1
MAX_BYTES = 64 << 20
_NAME = re.compile(r"[a-z][a-z0-9_]*")
_RESERVED = {"as", "key", "version"}
_LITERAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_INT = re.compile(r"-?(?:0|[1-9][0-9]*)")
_BREAKS = re.compile(r"[\n\r\t]")


class StateXmlError(ValueError):
    pass


# ---------- writing ----------

def _esc(s: str, attr: bool = False) -> str:
    s = xmlfile.clean(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\r", "&#13;")
    return s.replace('"', "&quot;") if attr else s


def _name(key: str) -> str:
    return key.replace("_", "-")


def _scalar_text(v) -> tuple[str | None, str]:
    """(`as`, text) of a number, bool or None."""
    if v is None:
        return "null", ""
    if isinstance(v, bool):
        return "bool", "true" if v else "false"
    if isinstance(v, int):
        return "int", str(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            return "null", ""
        return "float", repr(v)
    raise TypeError(type(v).__name__)


def _record_ok(d: dict) -> bool:
    return all(isinstance(k, str) and _NAME.fullmatch(k) and k not in _RESERVED for k in d)


def _attr_ok(v: str) -> bool:
    return not (_LITERAL.fullmatch(v) or v in ("true", "false") or _BREAKS.search(v))


def _element(tag: str, v, ind: str, extra: str = "") -> str:
    """The element for value `v` in a slot (a list item, a map entry, a field that is not a plain attribute)."""
    if isinstance(v, str):
        return f"{ind}<{tag}{extra}>{_esc(v)}</{tag}>\n"
    if v is None or isinstance(v, (bool, int, float)):
        kind, text = _scalar_text(v)
        return f"{ind}<{tag}{extra} as=\"{kind}\">{text}</{tag}>\n" if text else f"{ind}<{tag}{extra} as=\"{kind}\"/>\n"
    if isinstance(v, (list, tuple)):
        if not v:
            return f"{ind}<{tag}{extra} as=\"list\"/>\n"
        body = "".join(_element("item", x, ind + "  ") for x in v)
        return f"{ind}<{tag}{extra} as=\"list\">\n{body}{ind}</{tag}>\n"
    if isinstance(v, dict):
        if not v:
            return f"{ind}<{tag}{extra} as=\"dict\"/>\n"
        if _record_ok(v):
            attrs, kids = _fields(v, ind + "  ")
            return (f"{ind}<{tag}{extra}{attrs}>\n{kids}{ind}</{tag}>\n" if kids else f"{ind}<{tag}{extra}{attrs}/>\n")
        body = "".join(_element("entry", x, ind + "  ", f' key="{_esc(str(k), True)}"') for k, x in v.items())
        return f"{ind}<{tag}{extra} as=\"map\">\n{body}{ind}</{tag}>\n"
    raise TypeError(f"cannot write a {type(v).__name__} as XML")


def _fields(d: dict, ind: str) -> tuple[str, str]:
    attrs, kids = "", ""
    for k, v in d.items():
        n = _name(k)
        if isinstance(v, str):
            if _attr_ok(v):
                attrs += f' {n}="{_esc(v, True)}"'
            else:
                kids += _element(n, v, ind)
        elif isinstance(v, (bool, int, float)) and (not isinstance(v, float) or math.isfinite(v)):
            attrs += f' {n}="{_scalar_text(v)[1]}"'
        else:
            kids += _element(n, v, ind)
    return attrs, kids


def dumps(tag: str, obj: dict, *, version: int | None = None) -> bytes:
    """`obj` (an object of JSON values) as the XML form. A `version` key of the object is the root's `version`."""
    if not isinstance(obj, dict):
        raise StateXmlError("a state file holds an object")
    fields = {k: v for k, v in obj.items() if k != "version"}
    ver = obj.get("version", FORMAT if version is None else version)
    if _record_ok(fields):
        attrs, kids = _fields(fields, "  ")
    else:                                       # a top-level key that is not a plain name: the root is a map
        attrs = " as=\"map\""
        kids = "".join(_element("entry", x, "  ", f' key="{_esc(str(k), True)}"') for k, x in fields.items())
    head = f"<{tag} version=\"{ver}\"{attrs}"
    body = f"{head}>\n{kids}</{tag}>\n" if kids else f"{head}/>\n"
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n" + body).encode("utf-8")


def dumps_list(tag: str, items: list, *, version: int | None = None) -> bytes:
    """A top-level JSON list as the XML form: the root has `as="list"` and one `<item>` per entry."""
    if not isinstance(items, (list, tuple)):
        raise StateXmlError("a list file holds a list")
    ver = FORMAT if version is None else version
    head = f"<{tag} version=\"{ver}\" as=\"list\""
    kids = "".join(_element("item", x, "  ") for x in items)
    body = f"{head}>\n{kids}</{tag}>\n" if kids else f"{head}/>\n"
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n" + body).encode("utf-8")


# ---------- reading ----------

def _literal(v: str):
    if v in ("true", "false"):
        return v == "true"
    if _LITERAL.fullmatch(v):
        return int(v) if _INT.fullmatch(v) else float(v)
    return v


def _slot(el):
    kind = el.get("as")
    if kind == "list":
        return [_slot(c) for c in el if c.tag == "item"]
    if kind == "map":
        return {c.get("key", ""): _slot(c) for c in el if c.tag == "entry"}
    if kind == "dict":
        return {}
    if kind == "null":
        return None
    text = el.text or ""
    if kind == "int":
        return int(text)
    if kind == "float":
        return float(text)
    if kind == "bool":
        return text == "true"
    if len(el) or any(a not in ("as", "key") for a in el.attrib):
        return _record(el)
    return text


def _record(el) -> dict:
    out: dict = {}
    for a, v in el.attrib.items():
        if a not in ("as", "key", "version"):
            out[a.replace("-", "_")] = _literal(v)
    for c in el:
        out[c.tag.replace("-", "_")] = _slot(c)
    return out


def _parse_root(data: bytes, tag: str):
    """(root element, its version text) of an XML form file; StateXmlError when it is not one."""
    if len(data) > MAX_BYTES:
        raise StateXmlError(f"larger than {MAX_BYTES} bytes")
    try:
        root = xmlfile.fromstring(data)
    except Exception as e:  # noqa: BLE001 - ParseError, DTDForbidden, EntitiesForbidden
        raise StateXmlError(f"not readable XML ({type(e).__name__})") from None
    if root.tag != tag:
        raise StateXmlError(f"root element is <{root.tag}>, not <{tag}>")
    v = root.get("version", "")
    if not re.fullmatch(r"[0-9]{1,18}", v or "1"):
        raise StateXmlError(f"version {v!r} is not a number")
    return root, v


def loads(data: bytes, tag: str, *, keep_version: bool = False) -> dict:
    """The object in an XML form file; StateXmlError when it is not one (too large, not well-formed, wrong root)."""
    root, v = _parse_root(data, tag)
    try:
        out = _slot(root) if root.get("as") == "map" else _record(root)
    except (ValueError, TypeError) as e:
        raise StateXmlError(f"a value is not what its type says ({e})") from None
    if keep_version and v:
        out = {"version": int(v), **out}
    return out


def loads_list(data: bytes, tag: str) -> list:
    """The list in an XML form list file; StateXmlError when it is not one."""
    root, _ = _parse_root(data, tag)
    if root.get("as") != "list":
        raise StateXmlError("not a list file")
    try:
        return [_slot(c) for c in root if c.tag == "item"]
    except (ValueError, TypeError) as e:
        raise StateXmlError(f"a value is not what its type says ({e})") from None


# ---------- the files ----------

_unreadable: dict[str, str] = {}


def xml_path(path: Path) -> Path:
    return Path(path).with_suffix(".xml")


def tag_of(path: Path) -> str:
    return Path(path).stem.lower().replace("_", "-")


def problems() -> list[str]:
    """What could not be converted or read since this process started: ["<file> (<reason>)", ...]."""
    return [f"{k} ({v})" for k, v in sorted(_unreadable.items())]


def note_problem(path: Path, reason: str) -> None:
    """Record that `path` (any file, not only a state file) could not be read, for `problems()` and the Checks row."""
    _unreadable[str(path)] = reason


def clear_problem(path: Path) -> None:
    """Forget the problem noted for `path` (it reads again, or was set aside)."""
    _unreadable.pop(str(path), None)


_DEFAULT_MODE = 0o644
_NO_WRITE = {errno.EACCES, errno.EPERM, errno.EROFS}
OLD_FORMAT = {"indent": 2, "ensure_ascii": False}     # how the older Hub release wrote its state files (builds.py, lines.py)


def _put(path: Path, data: bytes, mode: int, state_owned: bool) -> None:
    from ..pairing import _write_atomic
    _write_atomic(path, data, mode, state_owned=state_owned)


def _mkdir(path: Path) -> None:
    from ..pairing import make_state_dir
    make_state_dir(path)


def _unlink(path: Path, missing_ok: bool = False) -> None:
    """Remove the name (never a link's target); as root through the folder's descriptor (safe_fs: P1)."""
    try:
        safe_fs.unlink(path, missing_ok=missing_ok)
    finally:
        _MOVING.pop(str(path), None)


def _rename(src: Path, dst: Path) -> None:
    """os.replace within one folder; as root through its descriptor (safe_fs.rename, P1)."""
    safe_fs.rename(src, dst)


_MOVING: dict[str, tuple[int, int]] = {}      # `.moving` name -> (dev, ino): this process's moves in progress (E13)


def _link(src: Path, dst: Path) -> None:
    """A second name for `src`, never for what a link swapped in at `src` points to; as root through the folder's
    descriptor (safe_fs.link: follow_symlinks=False, P1). The file is known as this process's own move until `src`
    goes, so root's reads of it (two names for a moment) are not refused."""
    ident = safe_fs.link(src, dst)
    if ident is not None:
        _MOVING[str(src)] = ident


def _open_read(path: Path, flags: int) -> int:
    """A read descriptor; as root through the folder's descriptor from its trusted root, never a link, a FIFO or a
    file with a second name (a hard link to a file of root's) but this process's own move (safe_fs.open_read: P1,
    E13)."""
    return safe_fs.open_read(path, flags, transient=frozenset(_MOVING.values()))


def _exists(path: Path) -> bool:
    """A name is there (an lstat: a link counts, nothing is followed); as root through the folder's descriptor."""
    return safe_fs.lstat(path) is not None


def _is_file(path: Path) -> bool:
    """A regular file is there (a link is none); as root through the folder's descriptor."""
    return safe_fs.is_file(path)


def _plain(path: Path):
    try:
        data = json.loads(_read_regular(Path(path)).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _plain_list(path: Path):
    try:
        data = json.loads(_read_regular(Path(path)).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, list) else None


KEEP_UNREADABLE = 5       # copies of a set-aside file kept: `.unreadable` (newest), `.unreadable.1` ... `.unreadable.4` (oldest)


def quarantine(path: Path) -> bool:
    """Keep the XML form of `path` (its JSON name, or the XML name) as `<name>.xml.unreadable` so the next write does
    not destroy it, and forget its problem. An earlier copy is not replaced: it is renamed `<name>.xml.unreadable.1`
    (an older one `.2`, ...), the newest copy always takes `.unreadable`. At most KEEP_UNREADABLE copies are kept; the
    oldest one beyond that is deleted and noted as a problem. True when there was a file to keep."""
    xp = xml_path(path)
    if not _is_file(xp):
        return False
    names = [xp.with_name(xp.name + ".unreadable" + (f".{i}" if i else "")) for i in range(KEEP_UNREADABLE)]
    dropped = None
    try:
        if _exists(names[-1]):
            _unlink(names[-1])
            dropped = names[-1]
        for i in range(KEEP_UNREADABLE - 1, 0, -1):
            if _exists(names[i - 1]):
                _rename(names[i - 1], names[i])
        _rename(xp, names[0])
    except OSError:
        return False
    clear_problem(xp)
    if dropped is not None:
        note_problem(dropped, f"the oldest set-aside copy was deleted (only {KEEP_UNREADABLE} are kept)")
    return True


# ---- shared block: identical in both copies (a test holds them to it); OLD_FORMAT, _put, _mkdir, _unlink, _link,
# _open_read, _exists and _is_file are each copy's own ----

def _json_path(path: Path, old_name) -> Path:
    """The old (JSON) form of state file `path`: its own name, or `old_name` (a file name next to it, or a path) when the
    old release used another name (usage.jsonl, station_server.json)."""
    return Path(path) if not old_name else Path(path).parent / old_name


def _old_bytes(data, old_format) -> bytes:
    """`data` as the older release wrote it. `old_format` is the keyword arguments of json.dumps (the default OLD_FORMAT of
    this copy), or a function that returns the bytes (a file that was not one JSON document). A newline follows when an
    indent was used, as the older writers did. A file written by a function is not read back: a change an older release
    makes to it (lines appended to usage.jsonl) is not noticed, and the next save writes it again."""
    if callable(old_format):
        return old_format(data)
    kw = OLD_FORMAT if old_format is None else old_format
    text = json.dumps(data, **kw)
    return (text + "\n" if kw.get("indent") is not None else text).encode("utf-8")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha_path(jp: Path) -> Path:
    return jp.with_name(jp.name + ".sha256")


def _read_regular(path: Path) -> bytes:
    """The bytes of a regular file, read through ONE descriptor opened without following a link (O_NOFOLLOW), so a link
    swapped in during the call is never followed; a link, or anything that is not a regular file (a pipe, a folder), is
    refused with OSError and noted as a problem. A missing file raises FileNotFoundError as `read_bytes` does. Windows
    has no O_NOFOLLOW: there it falls back to the plain open (the regular-file check still applies)."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = _open_read(path, flags)
    except OSError as e:
        if e.errno in (errno.ELOOP, getattr(errno, "EMLINK", errno.ELOOP)):      # O_NOFOLLOW met a link
            note_problem(path, "is a link, not a regular file: not read")
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            note_problem(path, "is not a regular file: not read")
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        chunks = []
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                return b"".join(chunks)
            chunks.append(b)
    finally:
        os.close(fd)


def _recorded(jp: Path) -> str | None:
    """The hash of the JSON form as this code last wrote it, or None (nothing recorded yet)."""
    try:
        return _read_regular(_sha_path(jp)).decode("ascii").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _note_sha(jp: Path, raw: bytes, mode: int, state_owned: bool) -> None:
    _put(_sha_path(jp), (_sha(raw) + "\n").encode("ascii"), mode, state_owned)


def _keep_old(path: Path, data, mode: int, state_owned: bool, old_name, old_format) -> None:
    """The JSON form next to the XML one, then the hash of it: written after the XML, so a stop in between leaves the XML as
    the truth (a JSON that equals the XML's data is never taken for a newer one)."""
    jp = _json_path(path, old_name)
    body = _old_bytes(data, old_format)
    _put(jp, body, mode, state_owned)
    _note_sha(jp, body, mode, state_owned)


def _same(a, b) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        a, b = {k: v for k, v in a.items() if k != "version"}, {k: v for k, v in b.items() if k != "version"}
    return a == b


_GONE = object()      # `_newer_json`: the older release deleted the JSON form, so the file is none


def _newer_json(path: Path, xml_data, t: str, is_list: bool, keep_version: bool, mode: int | None, state_owned: bool,
                old_name):
    """The data of a JSON form that changed after this code last wrote it (an older release after a rollback), or None.
    It wins once: the XML form is written from it and its hash recorded. Nothing recorded, an unreadable JSON, or one
    that holds what the XML form holds: the XML form wins. A recorded hash with the JSON gone means an older release
    deleted the file (the way it says "none"): the XML form is removed (kept only if the removal fails, with the hash and a noted problem), the hash cleared
    and `_GONE` returned. A store that cannot be rewritten still returns the data."""
    jp = _json_path(path, old_name)
    want = _recorded(jp)
    if want is None:
        return None
    try:
        raw = _read_regular(jp)
    except FileNotFoundError:
        try:                                    # a deletion is a deletion: no copy is kept (it may hold a secret)
            _unlink(xml_path(path), missing_ok=True)
        except OSError as e:                    # not removed: keep the hash, so the next read tries again
            note_problem(path, f"deleted by an older release, but the XML form could not be removed: {e}")
            return _GONE                        # still none: the stale XML must not answer for a deleted file
        try:
            _unlink(_sha_path(jp))
        except OSError:
            pass
        clear_problem(path)
        return _GONE
    except OSError:
        return None
    if _sha(raw) == want:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, list if is_list else dict):
        return None
    m = _DEFAULT_MODE if mode is None else mode
    same = _same(data, xml_data)
    try:
        if not same:
            _write_xml(path, data, t, m, state_owned, is_list)
        _note_sha(jp, raw, m, state_owned)
    except (OSError, StateXmlError, TypeError, ValueError) as e:
        if not (isinstance(e, OSError) and e.errno in _NO_WRITE):
            note_problem(path, f"could not be converted: {e}")
    if same:
        return None
    return {"version": FORMAT, **data} if keep_version and not is_list and "version" not in data else data


def _read(path: Path, tag: str | None, keep_version: bool, is_list: bool, mode: int | None, state_owned: bool,
          keep_old_form: bool = True, old_name=None):
    path = Path(path)
    xp = xml_path(path)
    jp = _json_path(path, old_name)
    t = tag or tag_of(path)
    try:
        raw = _read_regular(xp)
    except FileNotFoundError:
        raw = None
    except OSError as e:
        note_problem(xp, f"cannot read: {e.strerror or e}")
        raw = None
    else:
        try:
            out = loads_list(raw, t) if is_list else loads(raw, t, keep_version=keep_version)
            clear_problem(xp)
            if keep_old_form:
                newer = _newer_json(path, out, t, is_list, keep_version, mode, state_owned, old_name)
                if newer is _GONE:
                    return None
                if newer is not None:
                    return newer
            return out
        except StateXmlError as e:
            note_problem(xp, str(e))
    old = _plain_list(jp) if is_list else _plain(jp)
    if old is not None and raw is None:
        _move(path, old, t, mode, state_owned, keep_old_form, old_name)
    return old


def read(path: Path, *, keep_version: bool = False, tag: str | None = None, mode: int | None = None,
         state_owned: bool = True, keep_old_form: bool = True, old_name=None) -> dict | None:
    """The data of state file `path` (given by its JSON name), or None when there is none or neither form holds an
    object. The XML form wins; a JSON-only file is moved to XML on the way (with `mode` and owner as given: the default
    mode of the copy, the state's owner). `tag` is the root element when it is not the file stem (a month-named file).
    A store that cannot be rewritten (a read by a user with no write permission) reads the old form, records nothing
    and raises nothing. `keep_old_form` and `old_name` as `write`: a JSON form that an older release changed after this
    code wrote it (a rollback) wins once and is written to the XML form."""
    return _read(path, tag, keep_version, False, mode, state_owned, keep_old_form, old_name)


def read_list(path: Path, *, tag: str | None = None, mode: int | None = None, state_owned: bool = True,
              keep_old_form: bool = True, old_name=None) -> list | None:
    """Like `read` for a file that holds a JSON list (reads.json, devices.json): None when neither form holds a list."""
    return _read(path, tag, False, True, mode, state_owned, keep_old_form, old_name)


def _move(path: Path, data, tag: str, mode: int | None, state_owned: bool, keep_old_form: bool = True,
          old_name=None, old_format=None) -> None:
    xp = xml_path(path)
    moving = xp.with_name(xp.name + ".moving")
    m = _DEFAULT_MODE if mode is None else mode
    try:
        if _exists(xp):
            return
        _put(moving, dumps_list(tag, data) if isinstance(data, list) else dumps(tag, data), m, state_owned)
        try:
            _link(moving, xp)
        except FileExistsError:
            return
        if keep_old_form:                       # the JSON form stays as it is when there is one; else it is written
            jp = _json_path(path, old_name)
            try:
                have = _read_regular(jp)
            except FileNotFoundError:
                _keep_old(path, data, m, state_owned, old_name, old_format)
            else:
                if _same(_plain_list(jp) if isinstance(data, list) else _plain(jp), data):
                    _note_sha(jp, have, m, state_owned)
    except (OSError, StateXmlError, TypeError, ValueError) as e:
        if not (isinstance(e, OSError) and e.errno in _NO_WRITE):      # no write permission is not a failure
            note_problem(path, f"could not be converted: {e}")
    finally:
        try:
            _unlink(moving)
        except OSError:
            pass


def migrate(path: Path, obj: dict, mode: int | None = None, *, tag: str | None = None, state_owned: bool = True,
            keep_old_form: bool = True, old_name=None, old_format=None) -> None:
    """Write `obj` (what the JSON file `path` holds) as its XML form, only when there is none yet: a reader that moves
    a file must never write over what a writer saved a moment before. A failing move changes nothing (the JSON form
    is read until the next save writes the XML form); no write permission is not recorded as a problem. The JSON form is
    written too when there is none (as `write`)."""
    _move(Path(path), obj, tag or tag_of(path), mode, state_owned, keep_old_form, old_name, old_format)


def migrate_list(path: Path, items: list, mode: int | None = None, *, tag: str | None = None,
                 state_owned: bool = True, keep_old_form: bool = True, old_name=None, old_format=None) -> None:
    """Like `migrate` for a file that holds a JSON list."""
    _move(Path(path), list(items), tag or tag_of(path), mode, state_owned, keep_old_form, old_name, old_format)


def _write_xml(path: Path, data, t: str, mode: int, state_owned: bool, is_list: bool) -> None:
    xp = xml_path(path)
    if _exists(xp):                                 # never overwrite what could not be read
        try:
            raw = _read_regular(xp)
            loads_list(raw, t) if is_list else loads(raw, t, keep_version=True)
        except StateXmlError:                       # only a file that is really broken is set aside
            quarantine(path)
        except OSError as e:                        # a read that failed (EACCES, EIO) says nothing of the file
            note_problem(xp, f"cannot read: {e.strerror or e}")
    _mkdir(xp.parent)
    _put(xp, dumps_list(t, data) if is_list else dumps(t, data), mode, state_owned)
    clear_problem(xp)
    clear_problem(path)


def _save(path: Path, data, tag: str | None, mode: int | None, state_owned: bool, is_list: bool,
          keep_old_form: bool, old_name, old_format) -> None:
    path = Path(path)
    m = _DEFAULT_MODE if mode is None else mode
    _write_xml(path, data, tag or tag_of(path), m, state_owned, is_list)
    if keep_old_form:
        jp = _json_path(path, old_name)
        try:
            _keep_old(path, data, m, state_owned, old_name, old_format)
        except (OSError, TypeError, ValueError) as e:      # the XML form is saved; the old form is a rollback aid
            logging.getLogger(__name__).warning("%s: old form could not be written: %s", jp, e)
            note_problem(jp, f"old form could not be written: {e}")
        else:
            clear_problem(jp)


def write(path: Path, obj: dict, mode: int | None = None, *, tag: str | None = None, state_owned: bool = True,
          keep_old_form: bool = True, old_name=None, old_format=None) -> None:
    """Save `obj` as state file `path`'s XML form, then its JSON form as the older release wrote it (same `mode` and
    owner; written after the XML, so a stop leaves the XML as the truth) and the hash of that JSON, so a later read can
    tell an older release changed it. An XML file that is broken (not XML, wrong root, bad value) is kept as `<name>.xml.unreadable` (earlier copies `.1`, `.2`, ... up to five). `mode` and
    `state_owned` as `read`. `keep_old_form=False` is for a cache an older release rebuilds by itself. `old_name` is the
    older release's file name when it differs (usage.jsonl); `old_format` the json.dumps keyword arguments, or a function
    that returns the bytes, when the older writer did not use this copy's OLD_FORMAT."""
    _save(path, obj, tag, mode, state_owned, False, keep_old_form, old_name, old_format)


def write_list(path: Path, items: list, mode: int | None = None, *, tag: str | None = None,
               state_owned: bool = True, keep_old_form: bool = True, old_name=None, old_format=None) -> None:
    """Like `write` for a file that holds a JSON list."""
    _save(path, list(items), tag, mode, state_owned, True, keep_old_form, old_name, old_format)


# ---- end of the shared block ----


def write_plain(path: Path, obj: dict, *, also_json: bool = False) -> None:
    """Like `write` for a folder that is not the state's own (a build being made in a temp folder). `also_json` writes
    the JSON form too: the two forms of a marker file stay for one release."""
    from .. import pairing
    xp = xml_path(path)
    safe_fs.makedirs(xp.parent)
    pairing._write_atomic(xp, dumps(tag_of(path), obj), 0o644)
    if also_json:
        pairing._write_atomic(
            Path(path),
            (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            0o644,
        )


def exists(path: Path) -> bool:
    """There is a state to read: the JSON form, or the XML form unless the JSON was removed and its hash is still there (a
    removal that was stopped, or an older release's)."""
    path = Path(path)
    return _is_file(path) or (_is_file(xml_path(path)) and _recorded(path) is None)


def unlink(path: Path) -> None:
    """Remove both forms and the hash, so that a read at any moment, also after a stop in between, never brings the state
    back. The JSON form goes first: with its hash there and the JSON gone, a read answers none (`_newer_json`), while the
    JSON form without the XML would be moved to XML again. So a hash is recorded before, when there is none."""
    path = Path(path)
    if _exists(xml_path(path)) and _recorded(path) is None:
        try:
            _note_sha(path, _read_regular(path), _DEFAULT_MODE, True)
        except OSError:         # no JSON form, or no room for the hash: the removal goes on
            pass
    for p in (path, xml_path(path), _sha_path(path)):
        _unlink(p, missing_ok=True)


def json_bytes(path: Path) -> bytes | None:
    """The state file as JSON bytes (for an older Slicer Sync that reads only BUILD.json): the JSON form when it is
    there, else the XML form turned back; None when there is neither."""
    path = Path(path)
    try:
        return safe_fs.read_bytes(path)
    except FileNotFoundError:
        pass
    obj = read(path, keep_version=False)
    return None if obj is None else (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def xml_bytes(path: Path) -> bytes | None:
    """The XML form's bytes: the file's own when it is there, else made from the JSON form."""
    path = Path(path)
    try:
        return safe_fs.read_bytes(xml_path(path))
    except FileNotFoundError:
        pass
    obj = _plain(path)
    return None if obj is None else dumps(tag_of(path), obj)
