"""Builds a fake Orca Slicer data tree (and synthetic .opc files) for tests (never the real one)."""
import json
import struct
import zlib
from pathlib import Path

from sw_sync.studio import OrcaFolders

USER_ID = "0f0e0d0c-1111-2222-3333-444455556666"
BBL_SYSTEM = {
    "Bambu PLA Basic @BBL H2D.json": {"type": "filament", "name": "Bambu PLA Basic @BBL H2D",
                                      "inherits": "Bambu PLA Basic @base", "from": "system",
                                      "setting_id": "GFSA00_10", "instantiation": "true"},
    "Bambu PLA Basic @base.json": {"type": "filament", "name": "Bambu PLA Basic @base", "inherits": "fdm_filament_pla",
                                   "from": "system", "filament_id": "GFA00", "instantiation": "false"},
    "SUNLU/SUNLU PLA+ @BBL H2D.json": {"type": "filament", "name": "SUNLU PLA+ @BBL H2D",
                                       "inherits": "fdm_filament_pla", "from": "system"},
}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=4)
        f.write("\n")


def write_info(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("".join(f"{k} = {v}\n" for k, v in data.items()))


# --- synthetic .opc ------------------------------------------------------------------------------

def _s(text: str | bytes) -> bytes:
    raw = text.encode("ascii") if isinstance(text, str) else text
    return struct.pack("<Q", len(raw)) + raw


KEYS = ["chamber_temperature", "filament_flow_ratio", "filament_type", "filament_vendor"]


def opc_blob(records: list[dict]) -> bytes:
    """A small ZCRO blob in Orca 2.5.0's layout (as far as sw_sync.orca_opc reads it). Each record:
    {name, path?, inherits?, instantiation ("true"), setting_id?, filament_id?, filament_type?, vendor?}."""
    out = bytearray(b"ZCRO" + struct.pack("<IQII", 2, 0, 0x1234, 2))
    out += _s("OrcaFilamentLibrary") + _s("2.4.0.24")
    out += struct.pack("<Q", len(KEYS)) + b"".join(_s(k) for k in KEYS)
    out += struct.pack("<Q", len(KEYS)) + b"\x08@" * len(KEYS)          # the type table (not read)
    for r in records:
        out += _s(r["name"]) + _s(r.get("path") or f"filament/{r['name']}.json")
        values = bytearray()
        n = 1
        values += struct.pack("<HQ", KEYS.index("filament_flow_ratio"), 1) + struct.pack("<d", 0.98)
        if r.get("vendor"):
            values += struct.pack("<HQ", KEYS.index("filament_vendor"), 1) + _s(r["vendor"])
            n += 1
        if r.get("filament_type"):
            values += struct.pack("<HQ", KEYS.index("filament_type"), 1) + _s(r["filament_type"])
            n += 1
        out += struct.pack("<I", n) + values
        out += _s(r["inherits"]) if r.get("inherits") else b"\0" * 8
        out += b"\0" * 16 + _s(r.get("instantiation", "true"))
        out += _s(r["setting_id"]) if r.get("setting_id") else b"\0" * 8
        out += _s(r["filament_id"]) if r.get("filament_id") else b"\0" * 8
        out += b"\0" * 8
    return bytes(out)


LIBRARY = [
    {"name": "fdm_filament_pla", "path": "filament/base/fdm_filament_pla.json", "instantiation": "false",
     "filament_type": "PLA"},
    {"name": "Generic PLA @System", "inherits": "fdm_filament_pla", "setting_id": "RcBNzytWgwRrwXXz",
     "filament_id": "OFDSrzZ8"},
    {"name": "Acme PLA+ @base", "path": "filament/Acme/Acme PLA+ @base.json", "inherits": "fdm_filament_pla",
     "instantiation": "false", "filament_id": "OFAcme01", "vendor": "Acme"},
    {"name": "Acme PLA+ @System", "path": "filament/Acme/Acme PLA+ @System.json", "inherits": "Acme PLA+ @base",
     "setting_id": "8EZyKHm5JquwOtfP"},
    {"name": "Eolas ABS @System", "inherits": "fdm_filament_abs", "setting_id": "R1lkPc60BdFq6i2Z",
     "filament_id": "OFXCBZTA", "filament_type": "ABS", "vendor": "Eolas"},
]


# --- synthetic <vendor>.opc (every value, as orca_opc.read_vendor reads it) ------------------------

VEC = 0x4000                 # the bit of an option type that makes it a list
ENUMS = ["", "nvtBrass", "nvtHardenedSteel"]  # the dictionary's enum names; 0 stands for a number that follows


def _count(items) -> bytes:
    return struct.pack("<Q", len(items))


def _texts(items) -> bytes:
    return _count(items) + b"".join(_s(t.encode("utf-8")) for t in items)


def _value(kind: int, v) -> bytes:
    """One option value: float, int, str, percent, (float, is percent), (x, y), (x, y, z), bool, enum name or
    number; a list of those for a list type (lists of lists for 10 and 11)."""
    points = lambda ps: _count(ps) + b"".join(struct.pack("<2d", *p) for p in ps)  # noqa: E731
    ints = lambda ns: _count(ns) + struct.pack(f"<{len(ns)}i", *ns)  # noqa: E731
    one = {1: lambda x: struct.pack("<d", x), 2: lambda x: struct.pack("<i", x), 3: lambda x: _s(x.encode("utf-8")),
           4: lambda x: struct.pack("<d", x), 5: lambda x: struct.pack("<dB", *x), 6: lambda x: struct.pack("<2d", *x),
           7: lambda x: struct.pack("<3d", *x), 8: lambda x: struct.pack("<B", x)}
    if kind in (9, 9 | VEC):
        items = v if kind & VEC else [v]
        return struct.pack("<I", len(items)) + b"".join(
            struct.pack("<H", ENUMS.index(x)) if isinstance(x, str) else struct.pack("<Hi", 0, x) for x in items)
    if not kind & VEC:
        return one[kind](v)
    base = kind & ~VEC
    if base == 8:
        return _count(v) + bytes(v)
    if base == 10:
        return _count(v) + b"".join(points(g) for g in v)
    if base == 11:
        return _count(v) + b"".join(ints(g) for g in v)
    return _count(v) + b"".join(one[base](x) for x in v)


def preset(name: str, sub_path: str | None = None, options: dict | None = None, **fields) -> dict:
    """A preset of vendor_opc. options: name -> (type, value); fields: inherits, includes, description,
    instantiation, setting_id, filament_id, renamed_from."""
    return {"name": name, "sub_path": sub_path or f"filament/{name}.json", "options": options or {}, **fields}


def as_presets(folder: dict[str, dict]) -> list[dict]:
    """The presets of a folder like BBL_SYSTEM (rel path -> json), for vendor_opc."""
    meta = ("inherits", "instantiation", "description", "setting_id", "filament_id")  # fields, not options
    return [preset(j["name"], f"filament/{rel}",
                   {k: (3 | VEC if isinstance(v, list) else 3, v) for k, v in j.items()
                    if k not in (*meta, "name", "type", "from")},
                   **{k: j[k] for k in meta if k in j})
            for rel, j in folder.items()]


def seal(body: bytes, version: int = 2) -> bytes:
    """A body behind the 20-byte header that fits it."""
    return struct.pack("<4sIQI", b"ZCRO", version, len(body), zlib.crc32(body)) + body


def vendor_opc(presets: list[dict], *, vendor: str = "BBL", version: str = "2.8.0.16",
               process: list[dict] = [preset("0.20mm Standard @BBL H2D", "process/0.20mm.json")]) -> bytes:
    keys = sorted({k for p in [*process, *presets] for k in p["options"]})
    kinds = {k: t for p in [*process, *presets] for k, (t, _v) in p["options"].items()}

    def record(p: dict) -> bytes:
        out = _s(p["name"].encode("utf-8")) + _s(p["sub_path"].encode("utf-8"))
        out += struct.pack("<I", len(p["options"]))
        for k, (kind, v) in p["options"].items():
            out += struct.pack("<H", keys.index(k)) + _value(kind, v)
        out += _s(p.get("inherits", "")) + _texts(p.get("includes", []))
        for field in ("description", "instantiation", "setting_id", "filament_id"):
            out += _s(p.get(field, "").encode("utf-8"))
        return out + _texts(p.get("renamed_from", []))

    body = struct.pack("<I", 2) + _s(vendor) + _s(version) + _texts(keys)
    body += _count(keys) + struct.pack(f"<{len(keys)}H", *(kinds[k] for k in keys)) + _texts(ENUMS)
    # the vendor's profile: one vendor with one printer model
    body += struct.pack("<Q", 1) + _s(vendor) + b"".join(_s(t) for t in ("Vendor", vendor, version, "u", "v"))
    body += struct.pack("<Q", 1) + _s("m") + _s("Model") + _s("FFF") + b"\1" + _s("f") + _texts(["0.4"]) * 3
    body += _s("x") * 9 + _texts(["a"]) + _texts([])
    for group in (process, presets, [preset("Machine", "machine/m.json")]):
        body += struct.pack("<I", len(group)) + b"".join(record(p) for p in group)
    return seal(body + struct.pack("<Q", 0))


# --- the Orca tree -------------------------------------------------------------------------------

def make(appdata: Path, *, user_id: str = USER_ID, presets: dict[str, tuple[dict, dict]] = {},
         conf_folder: str | None = None, system: dict[str, dict] | None = None,
         install: Path | None = None, opc: bytes | None = None, pack: bytes | None = None) -> OrcaFolders:
    """Write appdata/OrcaSlicer/{OrcaSlicer.conf, user/<id>/filament, system/BBL/filament}.

    presets: name -> (json, info) written flat as filament/<name>.json + .info (Orca's layout)
    conf_folder: app.preset_folder in OrcaSlicer.conf (default user_id); the conf ends with Orca's MD5 line
    system: rel path -> json under system/BBL/filament (default BBL_SYSTEM)
    install: a fake install dir (orca-slicer.exe + resources/profiles/OrcaFilamentLibrary.opc from `opc`)
    pack: system/BBL.opc, as Orca 2.5 keeps it: no unpacked BBL folder then, unless `system` is given
    """
    root = Path(appdata) / "OrcaSlicer"
    user_filament = root / "user" / user_id / "filament"
    user_filament.mkdir(parents=True, exist_ok=True)
    conf = root / "OrcaSlicer.conf"
    conf.write_text(json.dumps({"app": {"preset_folder": conf_folder or user_id, "version": "2.5.0"}}, indent=4)
                    + "\n# MD5 checksum 00000000000000000000000000000000\n", encoding="utf-8")
    for name, (data, info) in presets.items():
        _write_json(user_filament / f"{name}.json", data)
        write_info(user_filament / f"{name}.info", info)
    system_bbl = root / "system" / "BBL" / "filament"
    system_opc = None
    if pack is not None:
        system_opc = root / "system" / "BBL.opc"
        system_opc.parent.mkdir(parents=True, exist_ok=True)
        system_opc.write_bytes(pack)
    for rel, data in ((BBL_SYSTEM if pack is None else {}) if system is None else system).items():
        _write_json(system_bbl / rel, data)
    opc_path = None
    if install is not None:
        install.mkdir(parents=True, exist_ok=True)
        (install / "orca-slicer.exe").write_bytes(b"MZ")
        if opc is not None:
            opc_path = install / "resources" / "profiles" / "OrcaFilamentLibrary.opc"
            opc_path.parent.mkdir(parents=True, exist_ok=True)
            opc_path.write_bytes(opc)
    return OrcaFolders(root=root, user_id=user_id, user_filament=user_filament, system_bbl=system_bbl,
                       install=install, library_opc=opc_path, system_opc=system_opc)
