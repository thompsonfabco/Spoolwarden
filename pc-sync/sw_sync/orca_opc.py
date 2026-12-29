"""Reads the filament presets packed in Orca Slicer's .opc files: the library's index (port of ops gen.py
orca_lib_ids) and, below, every value of one vendor's presets (read_vendor, used for BBL.opc).

Orca 2.5.0 ships its system presets packed in `resources/profiles/*.opc` (header "ZCRO"); the JSON folders
are empty. For the library, like ops gen.py, this does not decode the whole format; it reads what the server needs:
every preset record is `<u64 len><name><u64 len>filament/...json` followed by its values, then a tail
`<u64 len><inherits> <empty> <empty> <len>"true"|"false" <len><setting_id or empty> <len><filament_id or empty>`
(an `@base` record holds the filament_id its `@System` children inherit). The
header's key table (`<u64 n>` key names after the vendor name and version) gives the index of
`filament_type`; a record that sets it holds `<u16 index><u64 1><u64 len><type>`.
"""
from __future__ import annotations

import math
import re
import struct
import zlib

MAGIC = b"ZCRO"
CACHE_VERSION = 2            # the preset cache version read_vendor knows (Orca 2.5.0 to 2.5.4)
READER = 1                   # raise it when read_vendor or as_json gives other output: the next sync sends again
MAX_PACK = 32 << 20          # bytes of a vendor file that is read (the largest of 2.5.3 has 2.4 MiB)
MAX_DECODED = 64 << 20       # what the read values may add up to: a 2-byte index can name a long text
MAX_KEY = 200                # characters of an option or enum name in the file's dictionary
_PRESET_COST = 512           # counted against MAX_DECODED for each preset, empty ones too
_HEADER = struct.Struct("<4sIQI")  # magic, version, body size, CRC32 of the body
_VECTOR = 0x4000             # the bit of an option type that makes it a list
_NIL_INT = 2147483647        # an unset whole number
# a record start: <len><name><len>filament/...json (lengths are u64 little endian; names are printable ASCII)
_RECORD = re.compile(rb"([\x01-\xff])\x00{7}([ -~]{3,120})([\x01-\xff])\x00{7}(filament/[ -~]{1,240}?\.json)")
# the tail: <len><inherits> <0> <0> <len>true|false <16><setting_id>|<0> <len><filament_id>
_TAIL = re.compile(rb"\x00{16}(?:\x04\x00{7}true|\x05\x00{7}false)"
                   rb"(?:\x10\x00{7}([A-Za-z0-9]{16})|\x00{8})(?:([\x01-\x20])\x00{7}([A-Za-z0-9_]{1,32}))?")
_PRINTABLE = re.compile(rb"[ -~]+")
_ID = re.compile(rb"(?<![A-Za-z0-9])([A-Za-z0-9]{16})(?![A-Za-z0-9])")


def _keys(b: bytes) -> list[str]:
    """The header's key table, or [] when the header is not the known layout."""
    try:
        if not b.startswith(MAGIC):
            return []
        p = 4 + 4 + 8 + 4 + 4                       # magic, version, offset, checksum, count
        for _ in range(2):                          # vendor name, version
            n, = struct.unpack_from("<Q", b, p)
            p += 8 + n
        count, = struct.unpack_from("<Q", b, p)
        p += 8
        if count > 10_000:
            return []
        keys = []
        for _ in range(count):
            n, = struct.unpack_from("<Q", b, p)
            if n > 200:
                return []
            keys.append(b[p + 8:p + 8 + n].decode("ascii"))
            p += 8 + n
        return keys
    except (struct.error, UnicodeDecodeError):
        return []


def _string_before(window: bytes, end: int) -> str | None:
    """The length-prefixed printable string that ends exactly at `end`, if there is one."""
    for n in range(1, min(end - 8, 120) + 1):
        start = end - n
        if window[start - 8] == n and window[start - 7:start] == b"\0" * 7 and _PRINTABLE.fullmatch(window[start:end]):
            return window[start:end].decode("ascii")
    return None


def _string_value(window: bytes, key_index: int | None) -> str | None:
    if key_index is None:
        return None
    m = re.search(re.escape(struct.pack("<HQ", key_index, 1)) + rb"([\x01-\x40])\x00{7}", window)
    if not m:
        return None
    n = m.group(1)[0]
    text = window[m.end():m.end() + n]
    return text.decode("ascii") if len(text) == n and re.fullmatch(rb"[ -~]+", text) else None


def library_presets(b: bytes) -> list[dict]:
    """Every `... @System` filament preset in an OrcaFilamentLibrary.opc blob:
    [{name, setting_id, filament_id, filament_type, inherits}], sorted by name. filament_id and filament_type are
    taken from the inherited records when the preset does not set them; None where no record says."""
    keys = _keys(b)
    type_index = keys.index("filament_type") if "filament_type" in keys else None
    starts = []
    for m in _RECORD.finditer(b):
        name = m.group(2)
        if m.group(1)[0] == len(name) and m.group(3)[0] == len(m.group(4)):
            starts.append(m)
    records = {}
    for i, m in enumerate(starts):
        name = m.group(2).decode("ascii")
        if name in records:
            continue
        end = starts[i + 1].start() if i + 1 < len(starts) else len(b)
        window = b[m.end():end]
        inherits = setting_id = filament_id = None
        tail = _TAIL.search(window)
        if tail:
            inherits = _string_before(window, tail.start())
            setting_id = tail.group(1).decode("ascii") if tail.group(1) else None
            if tail.group(3) is not None and tail.group(2)[0] == len(tail.group(3)):
                filament_id = tail.group(3).decode("ascii")
        elif name.endswith(" @System"):  # ops gen.py: the first 16-character token after the record
            tok = _ID.search(b[m.end():m.end() + 1500])
            setting_id = tok.group(1).decode("ascii") if tok else None
        records[name] = {"name": name, "setting_id": setting_id, "filament_id": filament_id,
                         "filament_type": _string_value(window, type_index), "inherits": inherits}
    out = []
    for name in sorted(n for n in records if n.endswith(" @System")):
        rec = dict(records[name])
        parent, hops = rec["inherits"], 0
        while parent in records and hops < 10 and (rec["filament_id"] is None or rec["filament_type"] is None):
            for key in ("filament_id", "filament_type"):   # inherited from the @base / fdm_filament_* record
                if rec[key] is None:
                    rec[key] = records[parent][key]
            parent, hops = records[parent]["inherits"], hops + 1
        out.append(rec)
    return out


class OpcError(ValueError):
    """A packed vendor file that cannot be read; the message says why."""


def _number(v: float) -> str:
    return "nil" if math.isnan(v) else "%.6g" % v


def _whole(v: int) -> str:
    return "nil" if v == _NIL_INT else str(v)


class _Reader:
    """The file's body, front to back. No count is trusted beyond the bytes that are left."""

    def __init__(self, body: bytes):
        self.body = body     # the checked body
        self.pos = 0         # the next byte to read
        self.decoded = 0     # how much has been read into values, see MAX_DECODED

    def charge(self, n: int) -> None:
        self.decoded += n
        if self.decoded > MAX_DECODED:
            raise OpcError(f"its presets are over {MAX_DECODED >> 20} MiB")

    def raw(self, n: int) -> bytes:
        end = self.pos + n
        if end > len(self.body):
            raise OpcError(f"it ends too early (at byte {self.pos})")
        out = self.body[self.pos:end]
        self.pos = end
        return out

    def num(self, code: str):
        return struct.unpack(code, self.raw(struct.calcsize(code)))[0]

    def count(self, size: int = 1) -> int:
        """A u64 count of things that take at least `size` bytes each."""
        n = self.num("<Q")
        if n * size > len(self.body) - self.pos:
            raise OpcError(f"a count of {n} at byte {self.pos} is more than the file holds")
        return n

    def many(self, code: str, size: int) -> tuple:
        n = self.count(size)
        self.charge(8 * n)
        return struct.unpack(f"<{n}{code}", self.raw(size * n))

    def text(self) -> str:
        n = self.count()
        self.charge(n + 4)
        return self.raw(n).decode("utf-8")

    def texts(self) -> list[str]:
        return [self.text() for _ in range(self.count(8))]

    def point(self) -> str:
        return "%gx%g" % struct.unpack("<2d", self.raw(16))

    def enum(self, names: list[str]) -> list[str]:
        out = []
        for _ in range(self.num("<I")):
            i = self.num("<H")
            if i >= len(names):
                raise OpcError(f"an unknown name at byte {self.pos}")
            out.append(names[i] if i else _whole(self.num("<i")))
            self.charge(len(out[-1]) + 4)
        return out

    def value(self, kind: int, names: list[str]):
        """One option's value as Orca's JSON writes it: a text, or a list of them."""
        self.charge(16)
        if kind == 1:
            return _number(self.num("<d"))
        if kind == 2:
            return _whole(self.num("<i"))
        if kind == 3:
            return self.text()
        if kind == 4:
            return _number(self.num("<d")) + "%"
        if kind == 5:
            v = self.num("<d")
            return _number(v) + ("%" if self.num("<B") else "")
        if kind == 6:
            return self.point()
        if kind == 7:
            return "%gx%gx%g" % struct.unpack("<3d", self.raw(24))
        if kind == 8:
            return str(self.num("<B"))
        if kind in (9, 9 | _VECTOR):
            out = self.enum(names)
            if kind & _VECTOR:
                return out
            if len(out) != 1:
                raise OpcError(f"an option without its one value at byte {self.pos}")
            return out[0]
        if kind == 1 | _VECTOR:
            return [_number(v) for v in self.many("d", 8)]
        if kind == 2 | _VECTOR:
            return [_whole(v) for v in self.many("i", 4)]
        if kind == 3 | _VECTOR:
            return self.texts()
        if kind == 4 | _VECTOR:
            return [_number(v) if math.isnan(v) else _number(v) + "%" for v in self.many("d", 8)]
        if kind == 5 | _VECTOR:
            out = []
            for _ in range(self.count(9)):
                v = self.num("<d")
                percent = self.num("<B")
                out.append(_number(v) + ("%" if percent and not math.isnan(v) else ""))
                self.charge(8)
            return out
        if kind == 6 | _VECTOR:
            n = self.count(16)
            self.charge(16 * n)
            return [self.point() for _ in range(n)]
        if kind == 8 | _VECTOR:
            n = self.count()
            self.charge(8 * n)
            return ["nil" if v == 255 else str(v) for v in self.raw(n)]
        if kind == 10 | _VECTOR:
            groups = []
            for _ in range(self.count(8)):
                n = self.count(16)
                self.charge(16 * n + 8)
                groups.append([self.point() for _ in range(n)])
            return groups
        if kind == 11 | _VECTOR:
            groups = []
            for _ in range(self.count(8)):
                self.charge(8)
                groups.append(list(self.many("i", 4)))
            return groups
        raise OpcError(f"an unknown option type {kind}")


def _check_version(n: int) -> None:
    if n > CACHE_VERSION:
        raise OpcError(f"its format is version {n}: this Orca Slicer is newer than Slicer Sync knows; "
                       "update Slicer Sync")
    if n != CACHE_VERSION:
        raise OpcError(f"its format is version {n}, which Slicer Sync does not read")


def _body(data: bytes) -> bytes:
    """The body behind the header, once size, version and checksum fit."""
    if len(data) > MAX_PACK:
        raise OpcError(f"it is over {MAX_PACK >> 20} MiB")
    if len(data) < _HEADER.size or not data.startswith(MAGIC):
        raise OpcError("it is not a packed preset file")
    _magic, version, size, crc = _HEADER.unpack_from(data)
    _check_version(version)
    body = data[_HEADER.size:]
    if size != len(body):
        raise OpcError("its size is not the one it names")
    if zlib.crc32(body) != crc:
        raise OpcError("its checksum is wrong")
    return body


def _preset(r: _Reader, keys: list[str], kinds: tuple, names: list[str]) -> dict:
    r.charge(_PRESET_COST)
    preset = {"name": r.text(), "sub_path": r.text()}
    config = preset["config"] = {}
    for _ in range(r.num("<I")):
        i = r.num("<H")
        if i >= len(keys):
            raise OpcError(f"an unknown option at byte {r.pos}")
        r.charge(len(keys[i]) + 8)
        config[keys[i]] = r.value(kinds[i], names)
    preset["inherits"] = r.text()
    preset["includes"] = r.texts()
    for field in ("description", "instantiation", "setting_id", "filament_id"):
        preset[field] = r.text()
    preset["renamed_from"] = r.texts()
    return preset


def _vendor_profile(r: _Reader) -> None:
    """Read over the vendor's profile: its printer models and their lists."""
    for _ in range(r.count(8)):
        for _ in range(6):                    # key; name, id, version and two addresses
            r.text()
        for _ in range(r.count(8)):           # printer models
            for _ in range(3):
                r.text()
            r.num("<B")
            r.text()
            for _ in range(3):
                r.texts()
            for _ in range(9):
                r.text()
        r.texts()
        r.texts()


def read_vendor(data: bytes, vendor: str) -> tuple[str, list[dict]]:
    """(the vendor's profile version, its filament presets in the file's order) of a <vendor>.opc; OpcError for
    anything else. Each preset: {name, sub_path, config, inherits, includes, description, instantiation,
    setting_id, filament_id, renamed_from}; `config` holds its own values only, nothing inherited. Stops before
    the machine presets."""
    try:
        r = _Reader(_body(data))
        _check_version(r.num("<I"))
        if r.text() != vendor:
            raise OpcError(f"it is not {vendor}'s file")
        version = r.text()
        keys = r.texts()
        n = r.count(2)
        kinds = struct.unpack(f"<{n}H", r.raw(2 * n))
        names = r.texts()
        if len(keys) != len(kinds) or not names or names[0] or any(len(k) > MAX_KEY for k in keys + names):
            raise OpcError("its list of option names is damaged")
        _vendor_profile(r)
        for _ in range(r.num("<I")):          # process presets, before the filament ones
            _preset(r, keys, kinds, names)
        return version, [_preset(r, keys, kinds, names) for _ in range(r.num("<I"))]
    except (struct.error, UnicodeDecodeError) as e:
        raise OpcError(f"it is damaged ({e.__class__.__name__})") from None


def as_json(preset: dict) -> dict:
    """A preset of read_vendor in the shape of Orca's own JSON file."""
    out = dict(preset["config"])
    out.update(type="filament", name=preset["name"])
    out["from"] = "system"
    for key in ("inherits", "instantiation", "description", "setting_id", "filament_id"):
        if preset[key]:
            out[key] = preset[key]
    if preset["includes"]:
        out["include"] = preset["includes"]
    if preset["renamed_from"]:
        out["renamed_from"] = ";".join(preset["renamed_from"])
    return out
