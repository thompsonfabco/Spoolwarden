"""The filament spec library: downloaded on request, validated updates with rollback, and local additions.

The program does not bundle the library (the wheel carries only the schema and an empty index, version 0);
`update` downloads it from `library.url`, a release asset `library*.tar.gz` (or a directory URL serving
index.json and the entries). An archive from a GitHub release (the default URL) is checked against that release's
signed SHA256SUMS (release.verify_sums, the program's own release key) before it is unpacked, and refused without
it; a custom mirror is checked the same way when it serves SHA256SUMS next to the archive, else only by the
per-entry hashes in its index.json (the result carries a note saying so). With nothing downloaded, `load()` is an
empty library and profiles are built from Spoolman values and the Bambu/Orca parents alone. An install that
already downloaded a copy keeps using it.

Layout in the state directory:
  library/current.xml             {"dir", "version", "at"}: the version directory in use (absent = none)
  library/previous.xml            the current.xml before the last update (absent = none)
  library/last_check.xml          {"at", "ok", "error", "last_ok_at"}
  library/rolled_back.xml         {"from", "at"}: the version a rollback left; scheduled updates skip it (absent = none)
  library/versions/<v>-<stamp>/   index.json + library/<vendor>/<product>.json
  library-local/<vslug>/<pslug>.xml    the owner's own additions; never touched by `update`
(Each state file was a .json before; an old .json is read when there is no .xml and moved once, see profiles/statexml.)

`validate` is a port of filament-library `tools/fl.py` (schema_version 1), so no jsonschema dependency.

Compatibility: the library moves faster than an installed kit. Authoring stays strict (the library's own tools and `add_local`, so
a typo is caught where it's made), and so does anything unsigned. Installing a SIGNED library (`update`) drops what this kit can't
validate, a field or a whole entry, and says how many in `status`: the data is signed and the slicer's parent preset is the fallback.
It refuses instead when more than MAX_DROPPED of the entries would go, which looks like a broken release, not newer rules. A wrong
hash, an unreadable file or an entry at the wrong path is fatal, and a different index `schema_version` refuses and says why.
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import hmac
import io
import json
import logging
import os
import re
import shutil
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import __version__, config, datastore_mode, demo, event_sink, release, safe_fs
from .pairing import _write_atomic, give_to_state_owner, make_state_dir, open_lock

try:
    import fcntl
except ImportError:  # Windows dev PCs: no cross-process lock (the service only runs on Linux)
    fcntl = None

DEFAULT_LIBRARY_URL = "https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/library.tar.gz"
BUNDLED = Path(__file__).parent / "library_data"   # schema + an empty index; the entries are downloaded
SCHEMA_VERSION = 1

INDEX_LIMIT = 8 * 2**20
ENTRY_LIMIT = 256 * 2**10
LOCAL_LIMIT = 256 * 2**10
MAX_ENTRIES = 20_000
SAMPLE = 60                     # entries of one material read to fill the catalog form's values
TIMEOUT = 30
DEADLINE = 600                  # seconds for a whole update
TOTAL_LIMIT = 256 * 2**20       # bytes downloaded by one update
ARCHIVE_LIMIT = 64 * 2**20      # the compressed library tarball
TAR_SUFFIXES = (".tar.gz", ".tgz")
TOKEN_FILE = "github_token"     # in /etc/filament-kit: optional, for a private repository (testing)
TOKEN_CANNOT_OPEN = "the stored GitHub token cannot be opened: set it again"     # said of one that no key here opens
PRIVATE_STATUSES = (401, 403, 404)
_clock = time.monotonic
SCHEDULES = {"daily": 20 * 3600, "weekly": 6.5 * 86400, "off": None}

ROW_PATH = re.compile(r"library/[a-z0-9-]+/[a-z0-9-]+\.json")
SHA256 = re.compile(r"[0-9a-f]{64}")
VERSION_DIR = re.compile(r"\d+-[0-9A-Za-z-]+")
LOCAL_HOST = re.compile(r"http://(127\.0\.0\.1|localhost):\d{1,5}/.*")

# ---------- fl.py port ----------

TOP_KEYS = ["schema_version", "vendor", "product", "material", "colors", "bambu_parent", "orca_parent", "fields",
            "published_ranges", "conflicts", "source_quality", "sources", "updated"]
PARENT_KEYS = ("bambu_parent", "orca_parent")     # optional; orca_parent = OrcaFilamentLibrary base name (Task 3)
REQUIRED = [k for k in TOP_KEYS if k not in PARENT_KEYS]
LOCAL_OPTIONAL = ("sources", "source_quality", "conflicts", "colors", "updated", "published_ranges")
REQUIRED_LOCAL = [k for k in REQUIRED if k not in LOCAL_OPTIONAL]
FIELD_KEYS = ["nozzle_temperature_range_low", "nozzle_temperature_range_high", "filament_density",
              "filament_diameter", "filament_soluble", "filament_is_support", "filament_shrink",
              "filament_max_volumetric_speed"]
RANGE_KEYS = ["bed_all_plates", "cool_plate_temp", "hot_plate_temp", "textured_plate_temp", "chamber_temperatures",
              "fan_max_speed", "fan_min_speed/fan_max_speed", "filament_retraction_length",
              "filament_retraction_speed", "overhang_fan_threshold", "filament_shrink"]
SOURCE_QUALITY = ["official_tds", "official_page", "brand_amazon_listing", "reseller_tds_copy"]
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")   # fl.py runs on 3.10, whose fromisoformat takes only this form


class LibraryError(Exception):
    pass


def slug(text: str) -> str:
    """'PLA+ 2.0' -> 'pla-plus-2-0'; '+' is spelled out so 'PLA' and 'PLA+' never share a file."""
    s = text.lower().replace("+", " plus ").replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def rel_path(entry: dict) -> str:
    return f"library/{slug(entry['vendor'])}/{slug(entry['product'])}.json"


def line_id(vendor: str, product: str) -> str:
    return slug(vendor) + "--" + slug(product)


def canonical(entry: dict) -> dict:
    """Top-level keys in schema order (unknown keys last)."""
    out = {k: entry[k] for k in TOP_KEYS if k in entry}
    out.update({k: v for k, v in entry.items() if k not in out})
    return out


def dumps(entry: dict) -> str:
    return json.dumps(canonical(entry), indent=2, ensure_ascii=False) + "\n"


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


_BED = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(?:[-–]\s*(\d+(?:\.\d+)?))?(?:\D.*)?$")


def _bed_range(text) -> tuple[float, float] | None:
    """'55-65' -> (55.0, 65.0); '60' -> (60.0, 60.0); anything else None (an entry's `bed_all_plates`)."""
    m = _BED.match(text) if isinstance(text, str) else None
    if not m:
        return None
    lo = float(m.group(1))
    return lo, float(m.group(2)) if m.group(2) else lo


log = logging.getLogger(__name__)

MAX_DROPPED = 0.25      # of a signed library's entries; more than this refuses the update


def _first(f: dict, key: str):
    v = f.get(key)
    return v[0] if isinstance(v, list) and v else None


def validate(entry: dict, *, local: bool = False) -> list[str]:
    """List of problems with one entry (empty = valid). `local`: the relaxed rules for the owner's additions,
    where sources, source_quality, conflicts, colors, updated and published_ranges may be left out."""
    if not isinstance(entry, dict):
        return ["entry is not a JSON object"]
    errs = []
    for k in (REQUIRED_LOCAL if local else REQUIRED):
        if k not in entry:
            errs.append(f"missing required key '{k}'")
    for k in entry:
        if k not in TOP_KEYS:
            errs.append(f"unknown top-level key '{k}'")
    if "schema_version" in entry and entry["schema_version"] != SCHEMA_VERSION:
        errs.append(f"schema_version must be {SCHEMA_VERSION}")
    for k in ("vendor", "product", "material", *PARENT_KEYS):
        if k in entry and not (isinstance(entry[k], str) and entry[k].strip()):
            errs.append(f"'{k}' must be a non-empty string")
    if isinstance(entry.get("bambu_parent"), str) and "@" in entry["bambu_parent"]:
        errs.append("bambu_parent must not carry an '@<printer>' suffix")
    if isinstance(entry.get("orca_parent"), str) and "@" in entry["orca_parent"]:
        errs.append("orca_parent must not carry an '@' suffix (give the base name, without ' @System')")
    for k in ("vendor", "product"):
        if isinstance(entry.get(k), str) and not slug(entry[k]):
            errs.append(f"'{k}' has no filesystem-safe characters")
    for k in ("colors", "conflicts"):
        if k in entry and not (isinstance(entry[k], list) and all(isinstance(x, str) for x in entry[k])):
            errs.append(f"'{k}' must be a list of strings")
    if "source_quality" in entry and entry["source_quality"] not in SOURCE_QUALITY:
        errs.append(f"source_quality must be one of {', '.join(SOURCE_QUALITY)}")
    src = entry.get("sources")
    if "sources" in entry:
        if not (isinstance(src, list) and src):
            errs.append("at least one source is required")
        else:
            for s in src:
                try:
                    u = urllib.parse.urlparse(s) if isinstance(s, str) else None
                except ValueError:
                    u = None
                if not (u and u.scheme in ("http", "https") and u.netloc):
                    errs.append(f"source is not an http(s) URL: {s!r}")
    if "updated" in entry:
        try:
            if not (isinstance(entry["updated"], str) and _DATE.fullmatch(entry["updated"])):
                raise ValueError
            datetime.date.fromisoformat(entry["updated"])
        except (TypeError, ValueError):
            errs.append("updated must be a YYYY-MM-DD date")

    f = entry.get("fields")
    if "fields" in entry and not isinstance(f, dict):
        errs.append("fields must be an object")
        f = {}
    f = f if isinstance(f, dict) else {}
    for k, v in f.items():
        errs += _field_errors(k, v)
    lo = _num(_first(f, "nozzle_temperature_range_low"))
    hi = _num(_first(f, "nozzle_temperature_range_high"))
    if lo is not None and hi is not None and lo > hi:
        errs.append(f"nozzle range low {lo:g} is above high {hi:g}")

    pr = entry.get("published_ranges")
    if "published_ranges" in entry and not isinstance(pr, dict):
        errs.append("published_ranges must be an object")
        pr = {}
    for k, v in (pr if isinstance(pr, dict) else {}).items():
        errs += _range_errors(k, v)
    return errs


def _field_errors(k: str, v) -> list[str]:
    if k == "temperature_vitrification":
        return ["fields.temperature_vitrification is not allowed (Bambu's heat-creep threshold, not Tg); "
                "put Tg/Vicat/HDT in published_ranges._vitrification/_vicat/_hdt_0.45MPa"]
    if k not in FIELD_KEYS:
        return [f"unknown fields key '{k}'"]
    if not (isinstance(v, list) and len(v) == 1 and isinstance(v[0], str) and v[0].strip()):
        return [f"fields.{k} must be a one-element string array, got {v!r}"]
    s = v[0]
    x = _num(s)
    if k.startswith("nozzle_temperature_range"):
        if x is None or not 150 <= x <= 450:
            return [f"fields.{k} {s!r} is outside 150-450 C"]
    elif k == "filament_density":
        if x is None or not 0.5 <= x <= 3.0:
            return [f"fields.filament_density {s!r} is outside 0.5-3.0 g/cm3"]
    elif k == "filament_diameter":
        if x not in (1.75, 2.85):
            return [f"fields.filament_diameter {s!r} must be 1.75 or 2.85"]
    elif k in ("filament_soluble", "filament_is_support"):
        if s not in ("0", "1"):
            return [f"fields.{k} must be \"0\" or \"1\""]
    elif k == "filament_shrink":
        if not re.fullmatch(r"\d+(\.\d+)?%", s) or not 90 <= float(s[:-1]) <= 110:
            return [f"fields.filament_shrink {s!r} must be a percentage like \"99.6%\""]
    elif k == "filament_max_volumetric_speed":
        if x is None or not 0 < x <= 100:
            return [f"fields.filament_max_volumetric_speed {s!r} must be a number in (0, 100] mm3/s"]
    return []


def _range_errors(k: str, v) -> list[str]:
    errs = []
    if not (k.startswith("_") or k in RANGE_KEYS):
        errs.append(f"unknown published_ranges key '{k}' (note keys must start with '_')")
    if not (isinstance(v, str) and v.strip()):
        errs.append(f"published_ranges.{k} must be a non-empty string, got {v!r}")
    return errs


def salvage(entry) -> tuple[dict | None, int]:
    """For a signed library's entry that doesn't validate: (what this kit can read of it, or None when that's nothing whole;
    how many parts went). Only parts an entry can do without go: an unknown top-level key, a field, a published range. A
    missing or unreadable required key loses the entry, since the kit would be guessing."""
    if not isinstance(entry, dict):
        return None, 0
    out, gone = {k: v for k, v in entry.items() if k in TOP_KEYS}, 0
    gone += len(entry) - len(out)
    if isinstance(out.get("fields"), dict):
        fields = {k: v for k, v in out["fields"].items() if not _field_errors(k, v)}
        pair = ("nozzle_temperature_range_low", "nozzle_temperature_range_high")
        lo, hi = _num(_first(fields, pair[0])), _num(_first(fields, pair[1]))
        # one limit left over would pair with the parent's other limit, which it was never written to fit: neither can be trusted
        if (lo is not None and hi is not None and lo > hi) or any(k in out["fields"] and k not in fields for k in pair):
            for k in pair:
                fields.pop(k, None)
        gone += len(out["fields"]) - len(fields)
        out["fields"] = fields
    if isinstance(out.get("published_ranges"), dict):
        ranges = {k: v for k, v in out["published_ranges"].items() if not _range_errors(k, v)}
        gone += len(out["published_ranges"]) - len(ranges)
        out["published_ranges"] = ranges
    return (None, gone) if validate(out) else (out, gone)


# ---------- state ----------

_lock = threading.Lock()


@contextmanager
def _locked(check):
    """Serialize library state changes between threads and with the CLI in another process."""
    check()
    with _lock:
        check()
        if fcntl is None:
            yield
            return
        lock = demo.where(config.paths().state / "library.lock", "library.lock")   # the demo keeps its own copy
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open_lock(lock) as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                check()
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _dir() -> Path:
    return demo.where(config.paths().state / "library", "library")


def _local_dir() -> Path:
    return demo.where(config.paths().state / "library-local", "library-local")


def _control(name: str) -> Path:
    """The control folder and each canonical XML file can be sealed independently."""
    root = _dir()
    datastore_mode.guard_store("C09", root)
    path = root / name
    datastore_mode.guard_store("C09", path.with_suffix(".xml"))
    return path


def _versions() -> Path:
    root = _dir() / "versions"
    datastore_mode.guard_store("C10", root)
    datastore_mode.guard_store("C09", root.parent)
    return root


# ---------- the database (ENTERPRISE_PG): versions, their entries and the four records about them ----------

def _in_database() -> bool:
    """True when the downloaded library lives in PostgreSQL. The records (C09) go with the versions (C10): the pointer
    and the version it names change in one transaction."""
    from . import moved_store   # not at the top: the release builder imports this module without the database packages
    return moved_store.in_database("C10") and moved_store.in_database("C09")


def _table(name: str, key: tuple[str, ...], **options):
    from .enterprise.store.repos import forms   # lazily, see _in_database
    return forms.Records(name, key, **options)


def _control_table():
    return _table("profiles.library_control", ("name",), json_columns=("body",))


def _version_table():
    return _table("profiles.library_version", ("dir",))


def _entry_table():
    return _table("profiles.library_entry", ("dir", "path"))


@contextmanager
def _transaction(tx, *, write: bool = False):
    """`tx` when the caller has one open, else a transaction of this call's own."""
    if tx is not None:
        yield tx
        return
    from . import moved_store   # lazily, see _in_database
    with (moved_store.write() if write else moved_store.read()) as own:
        yield own


@contextmanager
def _state_change():
    """One transaction for all the records of one change; None for the files, which are written one by one."""
    if not _in_database():
        yield None
        return
    with _transaction(None, write=True) as tx:
        yield tx


def _damaged(what: str) -> LibraryError:
    return LibraryError(f"the stored library is damaged: {what}")


def _has_version(name: str, tx=None) -> bool:
    with _transaction(tx) as tx:
        tx.cur.execute("SELECT 1 FROM profiles.library_version WHERE dir = %s", (name,))
        return tx.cur.fetchone() is not None


def _stored_index(pointer: dict, tx=None) -> dict:
    """The index of the version `pointer` names; its digest is kept in the pointer."""
    with _transaction(tx) as tx:
        row = _version_table().get(tx, pointer["dir"])
    from . import moved_store   # lazily, see _in_database
    moved_store.release_shared()    # hashing and parsing up to 8 MiB keeps no connection
    raw = None if row is None else bytes(row["index_doc"])
    if raw is None or hashlib.sha256(raw).hexdigest() != pointer.get("index_sha256"):
        raise _damaged(f"the index of version {pointer['dir']} does not match its sha256")
    try:
        idx = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        idx = None
    if not (isinstance(idx, dict) and isinstance(idx.get("library_version"), int)):
        raise _damaged(f"the index of version {pointer['dir']} cannot be read")
    return idx


def _stored_entry(name: str, path: str, sha: str | None) -> bytes:
    """The bytes of one entry, only when they match both the row's digest and the index's (`sha`)."""
    with _transaction(None) as tx:
        row = _entry_table().get(tx, name, path)
    data = None if row is None else bytes(row["content"])
    if data is None or not hashlib.sha256(data).hexdigest() == row["sha256"] == sha:
        raise _damaged(f"{path} does not match its sha256")
    return data


def _stored_files(name: str) -> dict[str, bytes]:
    """Every entry of a version as stored, unchecked: an update reuses only those whose digest it has checked."""
    with _transaction(None) as tx:
        return {r["path"]: bytes(r["content"]) for r in _entry_table().rows(tx, {"dir": name})}


def _put_version(tx, name: str, version: int, raw: bytes, files: dict[str, bytes]) -> None:
    _version_table().add(tx, {"dir": name, "library_version": version, "index_doc": raw})
    entries = _entry_table()
    for path, data in files.items():
        entries.add(tx, {"dir": name, "path": path, "content": data, "sha256": hashlib.sha256(data).hexdigest()})


def guard_release() -> None:
    """Check every participant before taking the lock or changing the version pointers."""
    if _in_database():          # the check is the guard call of each store
        return
    for name in ("current.json", "previous.json", "rolled_back.json", "last_check.json"):
        _control(name)
    _versions()


def _guard_change_event() -> None:
    """Check the selected store before changing a catalog that reports catalog.changed."""
    from . import events

    sink = event_sink.sink()
    if not isinstance(sink, event_sink.StoreSink):
        return
    try:
        store = sink.store
    except events.EventError:
        return  # StoreSink handles an unknown destination through the existing audit spool.
    if isinstance(store, events.EventStore):
        datastore_mode.guard_store("O01", store.root)
    elif isinstance(store, events.PgEventStore):
        datastore_mode.guard_store("O01", backend="postgresql")


def _guard_release_change() -> None:
    guard_release()
    _guard_change_event()


def _local_in_database() -> bool:
    """True when the owner's entries (C11) live in PostgreSQL (profiles.library_local_entry, key `vslug--pslug`)."""
    from . import moved_store   # lazily, see _in_database
    return moved_store.in_database("C11")


def _local_table():
    return _table("profiles.library_local_entry", ("entry_id",), json_columns=("body",), touch="updated_at")


def _local_rows() -> list[dict]:
    """The stored entries {entry_id, body, updated_at}, in the order of their files (`<vslug>/<pslug>.json`)."""
    with _transaction(None) as tx:
        rows = _local_table().rows(tx)
    return sorted(rows, key=lambda r: _local_order(r["entry_id"]))


def _local_order(entry_id: str) -> tuple[str, str]:
    """The sort key of entry `vslug--pslug` that its file `<vslug>/<pslug>.json` has."""
    vslug, pslug = entry_id.split("--", 1)
    return vslug, pslug + ".json"


def _guard_local(path: Path | None = None) -> None:
    if _local_in_database():    # the check is the store's guard call
        return
    datastore_mode.guard_store("C11", _local_dir())
    if path is not None:
        datastore_mode.guard_store("C11", path.with_suffix(".xml"))


def _guard_local_change(path: Path) -> None:
    _guard_local(path)
    _guard_change_event()


def _read_json(path: Path):
    try:
        return json.loads(safe_fs.read_bytes(path).decode("utf-8"))      # as root (apply) never through a link
    except (OSError, ValueError):
        return None


def _read_state(name: str, tx=None):
    """library/<name> (current.json, previous.json, last_check.json, rolled_back.json) as its XML form; a file that
    only exists as JSON is read and moved to XML. In ENTERPRISE_PG: the record of that name."""
    if _in_database():
        with _transaction(tx) as tx:
            row = _control_table().get(tx, name.removesuffix(".json"))
        return None if row is None else row["body"]
    from .profiles import statexml   # not at the top: the release builder imports this module without defusedxml
    return statexml.read(_control(name), keep_version=True)


def _write_state(name: str, obj: dict, tx=None) -> None:
    if _in_database():
        with _transaction(tx, write=True) as tx:
            _control_table().put(tx, {"name": name.removesuffix(".json"), "body": obj,
                                      "updated_at": datetime.datetime.now(datetime.timezone.utc)})
        return
    from .profiles import statexml   # not at the top: the release builder imports this module without defusedxml
    # one release: v0.6.2 reads these as JSON after `update --rollback` (the pointer, the hold), as it wrote them
    statexml.write(_control(name), obj, old_format={"indent": 2})


def _drop_state(name: str, tx=None) -> None:
    if _in_database():
        with _transaction(tx, write=True) as tx:
            _control_table().delete(tx, {"name": name.removesuffix(".json")})
        return
    from .profiles import statexml   # not at the top: the release builder imports this module without defusedxml
    statexml.unlink(_control(name))


def _pointer(name: str, tx=None) -> dict | None:
    """current / previous pointer, or None when absent or unusable (= the bundled snapshot). In ENTERPRISE_PG only an
    absent one is None: one that names no stored version is a LibraryError."""
    p = _read_state(name, tx)
    database = _in_database()
    if database and p is None:
        return None
    if not (isinstance(p, dict) and isinstance(p.get("dir"), str) and VERSION_DIR.fullmatch(p["dir"])):
        if database:
            raise _damaged(f"the {name.removesuffix('.json')} record names no version")
        return None
    if database:
        if not _has_version(p["dir"], tx):
            raise _damaged(f"version {p['dir']} is missing")
        return p
    index = _versions() / p["dir"] / "index.json"
    try:
        found = safe_fs.is_file(index)
    except safe_fs.Refused:
        if safe_fs.really_root():
            raise
        found = index.is_file()         # not really root (geteuid faked): by path, as before safe_fs
    if not found:
        return None
    return p


# ---------- the library ----------

@dataclass
class Lookup:
    library: dict | None
    local: dict | None


def _key(text: str) -> str:
    return text.casefold()


class _Names:
    """(vendor, product) -> item, matched case-insensitively first, then by slug."""

    def __init__(self, items):
        self.exact: dict = {}
        self.slugged: dict = {}
        self.vendors: dict = {}
        for vendor, product, item in items:
            self.exact.setdefault((_key(vendor), _key(product)), item)
            self.slugged.setdefault((slug(vendor), slug(product)), item)
            self.vendors.setdefault(slug(vendor), []).append((product, item))

    def find(self, vendor: str, product: str):
        hit = self.exact.get((_key(vendor), _key(product)))
        return hit if hit is not None else self.slugged.get((slug(vendor), slug(product)))

    def of_vendor(self, vendor: str) -> list:
        return self.vendors.get(slug(vendor), [])


class Library:
    def __init__(self, root: Path, index: dict, source: str, local: list[dict]):
        self.root = root
        self.index = index
        self.version: int = index["library_version"]
        self.source: str = source
        rows = [r for r in index.get("entries", []) if isinstance(r, dict)
                and isinstance(r.get("vendor"), str) and isinstance(r.get("product"), str)]
        self._rows = _Names((r["vendor"], r["product"], r) for r in rows)
        self._local = _Names((e["vendor"], e["product"], e) for e in local)
        self._local_list = local
        self._cache: dict[str, dict | None] = {}

    @property
    def local_count(self) -> int:
        return len(self._local_list)

    def _entry(self, row: dict) -> dict | None:
        path = row.get("path")
        if not isinstance(path, str):
            return None
        database = self.source == "updated" and _in_database()
        if self.source == "updated" and not database:
            _versions()
        if path not in self._cache:
            if not ROW_PATH.fullmatch(path):
                e = None
            elif database:      # here `root` is the version's name
                try:            # one missing or damaged entry is left out, as when the files are read
                    e = json.loads(_stored_entry(self.root.name, path, row.get("sha256")).decode("utf-8"))
                except (LibraryError, UnicodeDecodeError, ValueError) as error:
                    log.warning("library entry %s is left out: %s", path, error)
                    e = None
            else:
                e = _read_json(self.root / path)
            self._cache[path] = e if isinstance(e, dict) else None
        e = self._cache[path]
        return copy.deepcopy(e) if e is not None else None

    def materials(self) -> list[str]:
        """The materials the catalog knows (its index rows and the owner's entries), sorted, one spelling each."""
        seen: dict[str, str] = {}
        for r in self.index.get("entries", []):
            if isinstance(r, dict) and isinstance(r.get("material"), str) and r["material"].strip():
                seen.setdefault(_key(r["material"].strip()), r["material"].strip())
        for e in self._local_list:
            seen.setdefault(_key(e["material"].strip()), e["material"].strip())
        return sorted(seen.values(), key=_key)

    def material_values(self, material: str) -> dict:
        """What the catalog says for a material, from up to SAMPLE of its entries: the middle of their `nozzle`
        (low, high), `bed` (low, high), `density` and `max_volumetric_speed`; a key is absent when no entry has it
        (nothing at all for a material the catalog does not know)."""
        want = _key(material.strip())
        entries = []
        for r in self.index.get("entries", []):
            if isinstance(r, dict) and isinstance(r.get("material"), str) and _key(r["material"].strip()) == want:
                e = self._entry(r)
                if e is not None:
                    entries.append(e)
            if len(entries) >= SAMPLE:
                break
        entries += [e for e in self._local_list if _key(e["material"].strip()) == want]

        def mid(xs):
            xs = sorted(xs)
            return xs[len(xs) // 2] if xs else None
        lows, highs, beds_lo, beds_hi, dens, mvs = [], [], [], [], [], []
        for e in entries:
            f = e.get("fields") if isinstance(e.get("fields"), dict) else {}
            for key, into in (("nozzle_temperature_range_low", lows), ("nozzle_temperature_range_high", highs),
                              ("filament_density", dens), ("filament_max_volumetric_speed", mvs)):
                x = _num(_first(f, key))
                if x is not None:
                    into.append(x)
            pr = e.get("published_ranges") if isinstance(e.get("published_ranges"), dict) else {}
            b = _bed_range(pr.get("bed_all_plates"))
            if b is not None:
                beds_lo.append(b[0])
                beds_hi.append(b[1])
        out = {}
        if lows and highs:
            out["nozzle"] = (mid(lows), mid(highs))
        if beds_lo:
            out["bed"] = (mid(beds_lo), mid(beds_hi))
        if dens:
            out["density"] = mid(dens)
        if mvs:
            out["max_volumetric_speed"] = mid(mvs)
        return out

    def lookup(self, vendor: str, product: str) -> Lookup:
        row = self._rows.find(vendor, product)
        loc = self._local.find(vendor, product)
        return Lookup(self._entry(row) if row is not None else None,
                      copy.deepcopy(loc) if loc is not None else None)

    def vendor_entries(self, vendor: str) -> list[dict]:
        """Every entry of the vendor (matched by slug, so case-insensitive), library and local; a local entry
        replaces the library's entry for the same product."""
        local = [copy.deepcopy(e) for _, e in self._local.of_vendor(vendor)]
        taken = {slug(e["product"]) for e in local}
        out = []
        for product, row in self._rows.of_vendor(vendor):
            if slug(product) not in taken:
                e = self._entry(row)
                if e is not None:
                    out.append(e)
        return out + local


def _local_files(root: Path) -> list[Path]:
    """The owner's entries as `<vslug>/<pslug>.json` paths, one per pair whichever form is on disk (XML wins)."""
    _guard_local()
    names = {p.with_suffix(".json") for p in root.glob("*/*.xml")} | set(root.glob("*/*.json"))
    return sorted(names)


def _local_damaged(xp: Path) -> bool:
    """The XML form of an owner's entry exists and cannot be read."""
    from .profiles import statexml   # not at the top: the release builder imports this module without defusedxml
    try:
        _guard_local(xp)
        statexml.loads(safe_fs.read_bytes(xp), "entry")
    except FileNotFoundError:
        return False
    except (OSError, statexml.StateXmlError):
        return True
    return False


def _read_local(path: Path):
    """One of the owner's entries (given by its JSON name): the XML form, else the JSON form, which is moved to XML
    once (the JSON file stays as it was); a JSON that v0.6.2 changed after a rollback wins once (statexml.read). The root
    element is `entry` for every file: a product name may start with a digit, which no element name can. An XML form
    that cannot be read is noted (`statexml.problems()`) and never overwritten: the JSON form beside it is used, or the
    entry is skipped."""
    from .profiles import statexml   # not at the top: the release builder imports this module without defusedxml
    _guard_local(path)
    return statexml.read(path, tag="entry")


def _load_local() -> list[dict]:
    out = []
    if _local_in_database():    # an entry that does not load is skipped, as a file that does not
        return [r["body"] for r in _local_rows() if isinstance(r["body"], dict) and not validate(r["body"], local=True)]
    _guard_local()
    root = _local_dir()
    if not root.is_dir():
        return out
    for p in _local_files(root):
        e = _read_local(p)
        if isinstance(e, dict) and not validate(e, local=True):
            out.append(e)
    return out


_EMPTY_INDEX = {"schema_version": SCHEMA_VERSION, "library_version": 0, "count": 0, "entries": []}


def _bundled() -> tuple[Path, dict]:
    """What ships in the program: an empty index (version 0), so a fresh install has no library until asked."""
    try:
        idx = json.loads((BUNDLED / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        idx = None
    if not (isinstance(idx, dict) and isinstance(idx.get("library_version"), int)):
        idx = copy.deepcopy(_EMPTY_INDEX)
    return BUNDLED, idx


def _current(tx=None) -> tuple[Path, dict, str]:
    p = _pointer("current.json", tx)
    if p is not None and _in_database():
        return Path(p["dir"]), _stored_index(p, tx), "updated"
    if p is not None:
        root = _versions() / p["dir"]
        idx = _read_json(root / "index.json")
        if isinstance(idx, dict) and isinstance(idx.get("library_version"), int):
            return root, idx, "updated"
    root, idx = _bundled()
    # "bundled": only when BUNDLED holds entries, which the shipped package never does (tests use it to exercise
    # the fallback); the shipped fallback is the empty index, "none"
    return root, idx, "bundled" if idx.get("entries") else "none"


def _stat_key(path: Path):
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _load_key() -> tuple:
    """What load() reads, as the files stand: the pointer, the packaged index and each local entry (path, mtime,
    size, inode). A downloaded version is a folder that is never changed once it is in place, so the pointer is
    enough for it; an update, rollback, add or removal moves one of these. In ENTERPRISE_PG the pointer record stands
    for the downloaded version."""
    database = _in_database()
    if database:
        p = _pointer("current.json")
        downloaded = ("database", None if p is None else (p["dir"], p.get("index_sha256")))
    else:
        _control("current.json")
        _versions()
        downloaded = (str(_dir()), _stat_key(_dir() / "current.xml"), _stat_key(_dir() / "current.json"))
    if _local_in_database():
        return (downloaded, str(BUNDLED), _stat_key(BUNDLED / "index.json"),
                ("database", tuple((r["entry_id"], r["updated_at"]) for r in _local_rows())))
    _guard_local()
    local = _local_dir()
    files = [f for p in _local_files(local) for f in (p.with_suffix(".xml"), p)] if local.is_dir() else []
    for path in files:
        if path.suffix == ".xml":
            _guard_local(path)
    return (downloaded, str(BUNDLED), _stat_key(BUNDLED / "index.json"),
            tuple((str(f), _stat_key(f)) for f in files))


_load_cache: tuple | None = None    # (key, Library)


def load() -> Library:
    """The library as it is now. The parsed index and slug tables are kept while the files behind them stay as they
    were (one adds, one preset lookup and one parent search each call this, and the index is up to 8 MiB)."""
    global _load_cache
    from . import moved_store   # lazily, see _in_database
    with moved_store.shared():    # the pointer and the owner's entries
        key = _load_key()
    cached = _load_cache
    if cached is not None and cached[0] == key:
        return cached[1]
    moved_store.release_shared()    # a caller's shared checkout: not held over the bundled index's file
    root, idx, source = _current()
    local = _load_local()
    moved_store.release_shared()    # nor while the tables are built
    lib = Library(root, idx, source, local)
    _load_cache = (key, lib) if key == _load_key() else None
    return lib


# ---------- local additions ----------

def add_local(data: bytes) -> tuple[dict, str]:
    """Validate and store one of the owner's own entries. Returns (entry, line_id); ValueError lists problems."""
    if len(data) > LOCAL_LIMIT:
        raise ValueError(f"entry is larger than {LOCAL_LIMIT // 1024} KiB")
    try:
        entry = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ValueError(f"not a JSON document: {e}") from None
    except RecursionError:
        raise ValueError("not a JSON document: nested too deeply") from None
    if not isinstance(entry, dict):
        raise ValueError("entry is not a JSON object")
    entry.pop("local", None)               # a marker some callers send; not a schema key, never stored
    entry.setdefault("schema_version", SCHEMA_VERSION)
    entry.setdefault("updated", datetime.date.today().isoformat())
    problems = validate(entry, local=True)
    if problems:
        raise ValueError("; ".join(problems))
    entry = canonical(entry)
    from .profiles import statexml   # lazily, see _read_state
    path = _local_dir() / rel_path(entry).removeprefix("library/")
    with _locked(lambda: _guard_local_change(path)):
        if _local_in_database():
            with _transaction(None, write=True) as tx:
                _local_table().put(tx, {"entry_id": f"{path.parent.name}--{path.stem}", "body": entry})
                lid = line_id(entry["vendor"], entry["product"])
                # in the same transaction as the row (T05-4)
                event_sink.emit("catalog.changed", {"type": "hub"}, {"what": "entry_added", "entry": lid})
            return entry, lid
        # a damaged XML is kept aside as <name>.xml.unreadable; v0.6.2 reads the owner's entries as JSON (the helper's shape)
        statexml.write(path, entry, tag="entry")
    lid = line_id(entry["vendor"], entry["product"])
    event_sink.emit("catalog.changed", {"type": "hub"}, {"what": "entry_added", "entry": lid})
    return entry, lid


# ---------- the catalog form: one function builds the entry ----------

FORM_KEYS = ("brand", "name", "material", "nozzle_min", "nozzle_max", "bed_min", "bed_max", "density",
             "max_volumetric_speed", "bambu_parent", "notes")
TEXT_LIMIT = 100
NOTES_LIMIT = 500
LOCAL_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*--[a-z0-9]+(?:-[a-z0-9]+)*")
NEEDS_TEMPS = "is not in the catalog yet: give its {what}"
_FORM_FIELD_OF = (("vendor", "brand"), ("product", "name"), ("material", "material"), ("parent", "bambu_parent"))


class FormError(ValueError):
    """The form's values are not an entry: `problems` is [{field, text}], one per value that is wrong or missing."""

    def __init__(self, problems: list[dict]):
        super().__init__("; ".join(f"{p['field']}: {p['text']}" for p in problems))
        self.problems = problems


def _text_value(form: dict, key: str, required: bool, limit: int, problems: list) -> str | None:
    v = form.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            problems.append({"field": key, "text": "required"})
        return None
    if not isinstance(v, str):
        problems.append({"field": key, "text": "must be text"})
        return None
    v = v.strip()
    if len(v) > limit:
        problems.append({"field": key, "text": f"at most {limit} characters"})
        return None
    return v


def _number_value(form: dict, key: str, lo: float, hi: float, unit: str, problems: list) -> float | None:
    v = form.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    x = None if isinstance(v, bool) else _num(v.strip() if isinstance(v, str) else v)
    if x is None or x != x or not lo <= x <= hi:
        problems.append({"field": key, "text": f"must be a number from {lo:g} to {hi:g}{unit}"})
        return None
    return x


def _g(x: float) -> str:
    return f"{x:g}"


def build_entry(form: dict, lib: "Library | None" = None) -> dict:
    """The owner's catalog entry for the form's values (`FORM_KEYS`; brand, name and material are required), built
    in one place for every interface. Values the form leaves out are the catalog's for that material (the middle
    of its entries'); a material the catalog does not know needs the nozzle and bed temperatures. FormError lists
    every problem. The entry is checked as `add_local` checks it."""
    if not isinstance(form, dict):
        raise FormError([{"field": "brand", "text": "the form is not an object"}])
    lib = lib or load()
    problems: list[dict] = []
    brand = _text_value(form, "brand", True, TEXT_LIMIT, problems)
    name = _text_value(form, "name", True, TEXT_LIMIT, problems)
    material = _text_value(form, "material", True, TEXT_LIMIT, problems)
    parent = _text_value(form, "bambu_parent", False, TEXT_LIMIT, problems)
    notes = _text_value(form, "notes", False, NOTES_LIMIT, problems)
    if parent and "@" in parent:
        problems.append({"field": "bambu_parent", "text": "give the name without an '@<printer>' suffix"})
    nmin = _number_value(form, "nozzle_min", 150, 450, " C", problems)
    nmax = _number_value(form, "nozzle_max", 150, 450, " C", problems)
    bmin = _number_value(form, "bed_min", 0, 150, " C", problems)
    bmax = _number_value(form, "bed_max", 0, 150, " C", problems)
    density = _number_value(form, "density", 0.5, 3.0, " g/cm3", problems)
    mvs = _number_value(form, "max_volumetric_speed", 0.001, 100, " mm3/s", problems)
    nozzle = [x for x in (nmin, nmax) if x is not None]
    bed = [x for x in (bmin, bmax) if x is not None]
    if len(nozzle) == 2 and nmin > nmax:
        problems.append({"field": "nozzle_min", "text": "is above the upper nozzle temperature"})
    if len(bed) == 2 and bmin > bmax:
        problems.append({"field": "bed_min", "text": "is above the upper bed temperature"})
    if problems:
        raise FormError(problems)
    known = {_key(m): m for m in lib.materials()}
    material = known.get(_key(material), material)
    fill = lib.material_values(material)
    if not nozzle and "nozzle" not in fill:
        problems.append({"field": "nozzle_min", "text": f"{material} " + NEEDS_TEMPS.format(what="nozzle temperature")})
    if not bed and "bed" not in fill:
        problems.append({"field": "bed_min", "text": f"{material} " + NEEDS_TEMPS.format(what="bed temperature")})
    if problems:
        raise FormError(problems)
    lo, hi = (min(nozzle), max(nozzle)) if nozzle else fill.get("nozzle", (None, None))
    fields: dict = {}
    if lo is not None:
        fields["nozzle_temperature_range_low"] = [_g(lo)]
        fields["nozzle_temperature_range_high"] = [_g(hi)]
    for key, own, theirs in (("filament_density", density, fill.get("density")),
                             ("filament_max_volumetric_speed", mvs, fill.get("max_volumetric_speed"))):
        x = own if own is not None else theirs
        if x is not None:
            fields[key] = [_g(round(x, 3))]
    ranges: dict = {}
    b = (min(bed), max(bed)) if bed else fill.get("bed")
    if b is not None:
        ranges["bed_all_plates"] = _g(b[0]) if b[0] == b[1] else f"{_g(b[0])}-{_g(b[1])}"
    if notes:
        ranges["_notes"] = notes
    entry = {"schema_version": SCHEMA_VERSION, "vendor": brand, "product": name, "material": material}
    if parent:
        entry["bambu_parent"] = parent
    entry["fields"] = fields
    if ranges:
        entry["published_ranges"] = ranges
    entry["updated"] = datetime.date.today().isoformat()
    left = validate(entry, local=True)
    if left:
        raise FormError([{"field": next((f for k, f in _FORM_FIELD_OF if k in t), "brand"), "text": t}
                         for t in left])
    return canonical(entry)


def local_row(entry: dict, line: str | None = None) -> dict:
    return {"id": line or line_id(entry["vendor"], entry["product"]), "brand": entry["vendor"],
            "name": entry["product"], "material": entry["material"], "added": entry.get("updated")}


def add_local_form(form: dict) -> dict:
    """Build the entry of the form (`build_entry`) and store it as `add_local` does. Returns the list row
    (`local_row`: {id, brand, name, material, added}); FormError for a form that is not an entry."""
    entry = build_entry(form)
    stored, line = add_local(json.dumps(entry).encode("utf-8"))
    return local_row(stored, line)


def local_list() -> dict:
    """The owner's own entries, `GET /api/library/local`: {entries: [{id, brand, name, material, added}]} by brand
    and name. `id` is what `remove_local` takes."""
    rows = [local_row(e) for e in _load_local()]
    rows.sort(key=lambda r: (_key(r["brand"]), _key(r["name"])))
    return {"entries": rows}


def remove_local(entry_id: str) -> bool:
    """Delete the owner's entry `entry_id` (a `local_list` id); False when there is none (nothing is touched)."""
    if not isinstance(entry_id, str) or not LOCAL_ID.fullmatch(entry_id):
        return False
    vslug, pslug = entry_id.split("--", 1)
    path = _local_dir() / vslug / f"{pslug}.json"
    from .profiles import statexml   # lazily, see _read_state
    xp = path.with_suffix(".xml")
    if _local_in_database():
        with _locked(lambda: _guard_local_change(path)), _transaction(None, write=True) as tx:
            row = _local_table().get(tx, entry_id, lock=True)
            e = None if row is None else row["body"]
            if not (isinstance(e, dict) and not validate(e, local=True)):
                return False                    # an entry that does not load is left as it is, as its file
            _local_table().delete(tx, {"entry_id": entry_id})
            event_sink.emit("catalog.changed", {"type": "hub"}, {"what": "entry_removed", "entry": entry_id})
        return True
    with _locked(lambda: _guard_local_change(path)):
        e = _read_local(path)
        damaged = _local_damaged(xp)
        if not (isinstance(e, dict) and not validate(e, local=True)) and not damaged:
            return False
        if damaged:
            _guard_local_change(path)
            statexml.quarantine(path)             # an XML that cannot be read is kept aside, not deleted
        _guard_local_change(path)
        statexml.unlink(path)                     # the XML, the JSON and its hash
        try:
            _guard_local(path)
            path.parent.rmdir()
        except OSError:
            pass                      # other entries of the brand stay
    event_sink.emit("catalog.changed", {"type": "hub"}, {"what": "entry_removed", "entry": entry_id})
    return True


# ---------- adopting an older bundled copy ----------

def adopt(src: Path) -> int | None:
    """Install the library found at `src` (a folder with index.json and library/**.json, e.g. the snapshot an older
    program version bundled) as the downloaded copy, when none is installed. Every entry is checked like a
    download. Returns the library version adopted, or None when a copy is already installed or `src` has none.
    Raises LibraryError when `src` is damaged; nothing is installed then."""
    guard_release()
    if _pointer("current.json") is not None:
        return None
    raw_idx = _read_json(Path(src) / "index.json")
    if not (isinstance(raw_idx, dict) and (Path(src) / "library").is_dir()):
        return None
    try:
        raw = (Path(src) / "index.json").read_bytes()
        idx, rows = _parse_index(raw, 0)
        if not rows:
            return None
        files = {}
        for r in rows:
            data = (Path(src) / r["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != r["sha256"]:
                raise _Abort(f"{r['path']}: sha256 does not match index.json")
            entry = json.loads(data.decode("utf-8"))
            problems = validate(entry)
            if problems or rel_path(entry) != r["path"]:
                raise _Abort(f"{r['path']}: " + ("; ".join(problems) or "not at its own path"))
            files[r["path"]] = data
    except (_Abort, OSError, ValueError) as e:
        raise LibraryError(f"cannot adopt the old library: {e}") from None
    now = time.time()
    with _locked(guard_release):
        if _pointer("current.json") is not None:
            return None
        database = _in_database()
        if not database:
            make_state_dir(_versions())
        name = _new_dir_name(idx["library_version"], now)
        current = {"dir": name, "version": idx["library_version"], "at": now}
        if database:
            with _state_change() as tx:
                _put_version(tx, name, idx["library_version"], raw, files)
                _write_state("current.json", {**current, "index_sha256": hashlib.sha256(raw).hexdigest()}, tx)
            return idx["library_version"]
        tmp = _versions() / (name + ".tmp")
        try:
            make_state_dir(tmp)
            for path, data in files.items():
                dest = tmp / path
                _versions()
                make_state_dir(dest.parent)
                _versions()
                dest.write_bytes(data)
                give_to_state_owner(dest)
            guard_release()
            (tmp / "index.json").write_bytes(raw)
            give_to_state_owner(tmp / "index.json")
            guard_release()
            os.replace(tmp, _versions() / name)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        guard_release()
        _write_state("current.json", current)
    return idx["library_version"]


# ---------- update / rollback ----------

@dataclass
class UpdateResult:
    changed: bool
    version: int
    downloaded: int
    error: str | None
    http_status: int | None = None     # set when the error was an HTTP status (401/403/404: maybe private)
    note: str | None = None            # e.g. a custom URL that is not signature-checked
    held_from: int | None = None       # a scheduled update left alone: the published version is the one rolled back from


class _Abort(Exception):
    def __init__(self, message: str, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


def configured_url(cfg: dict | None = None) -> str:
    cfg = config.load() if cfg is None else cfg
    return (cfg.get("library") or {}).get("url") or DEFAULT_LIBRARY_URL


ASSET_API = re.compile(r"/repos/[^/]+/[^/]+/releases/assets/\d+")


def _is_archive(url: str) -> bool:
    """A .tar.gz URL, or a GitHub release-asset API URL (what a private repository's asset needs)."""
    u = urllib.parse.urlsplit(url)
    if u.path.lower().endswith(TAR_SUFFIXES):
        return True
    return (u.hostname or "").lower() == "api.github.com" and ASSET_API.fullmatch(u.path) is not None


RELEASE_ASSET = re.compile(r"/[^/]+/[^/]+/releases/(?:latest/download|download/[^/]+)/[^/]+")


def _release_dir(url: str) -> str | None:
    """The release folder of a GitHub release download URL (https://github.com/<owner>/<repo>/releases/latest/
    download/<file>, or .../releases/download/<tag>/<file>), where that release's SHA256SUMS sits; else None."""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or (u.hostname or "").lower() != "github.com" or u.port not in (None, 443):
        return None
    if not RELEASE_ASSET.fullmatch(u.path):
        return None
    return url.rsplit("/", 1)[0] + "/"


def _auth_headers(url: str, token_of=None) -> dict:
    """Extra request headers for `url`: the GitHub token (if any) only for the hosts release.py sends it to
    (release.TOKEN_HOSTS over https on port 443: one policy for the updater, get.sh and the library), never for
    any other host; GitHub's asset API also needs Accept: application/octet-stream to return the file itself."""
    u = urllib.parse.urlsplit(url)
    out = {}
    if (u.scheme == "https" and _is_archive(url) and (u.hostname or "").lower() == "api.github.com"
            and u.port in (None, 443)):
        out["Accept"] = "application/octet-stream"
    if not release._host_ok_for_token(url):
        return out
    token = (token_of or _token)()
    if token:
        out["Authorization"] = "Bearer " + token
        out.setdefault("Accept", "application/octet-stream")
    return out


def _token_path() -> Path:
    path = config.paths().etc / TOKEN_FILE
    datastore_mode.guard_store("S26", path)
    return path


def _token_in_database() -> bool:
    from . import moved_store   # not at the top, see _in_database
    return moved_store.in_database("S26")


def _token_db():
    from .enterprise.store.repos import intake_state_c   # lazily, see _in_database
    return intake_state_c


def write_token(token: str) -> Path:
    """Store the GitHub token (root; the setup page's helper), root:filament-kit 640 like the Anthropic key, so the
    library update (the service user) can send it. ValueError for one with spaces or control characters."""
    token = (token or "").strip()
    if not token or not token.isprintable() or " " in token or len(token) > 400:
        raise ValueError("a GitHub token is one word of printable characters")
    if _token_in_database():
        from . import moved_store
        with moved_store.write() as tx:
            _token_db().set_secret(tx, "S26", token)
        return config.paths().etc / TOKEN_FILE
    dest = _token_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    _token_path()
    try:
        if os.name == "nt":
            tmp.write_bytes((token + "\n").encode())
        else:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
            with os.fdopen(fd, "wb") as fh:
                os.fchmod(fh.fileno(), 0o640)
                fh.write((token + "\n").encode())
                fh.flush()
                os.fsync(fh.fileno())
            if os.geteuid() == 0:
                try:
                    shutil.chown(tmp, user="root", group="filament-kit")
                except (LookupError, OSError):
                    pass
        _token_path()
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def remove_token() -> bool:
    if _token_in_database():
        from . import moved_store
        with moved_store.write() as tx:
            return _token_db().delete_secret(tx, "S26")
    try:
        _token_path().unlink()
        return True
    except FileNotFoundError:
        return False


def _token() -> str | None:
    """The optional GitHub token (/etc/filament-kit/github_token), only ever sent as a request header. LibraryError
    for one that is stored and cannot be had: it is never taken for no token."""
    if _token_in_database():
        try:
            return stored_token()
        except ValueError:      # stored, but it does not open here
            if key_here():
                raise LibraryError(TOKEN_CANNOT_OPEN) from None
            return _token_from_hub()        # the catalog job has no master key: the Hub opens it
    try:
        t = _token_path().read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    return t if t and t.isprintable() and " " not in t else None


def stored_token() -> str | None:
    """The token the database holds, opened with this process's master key; ValueError when it does not open."""
    from . import moved_store
    with moved_store.reading() as tx:
        return _usable_token(_token_db().secret(tx, "S26"))


def _usable_token(value) -> str | None:
    t = value.strip() if isinstance(value, str) else ""
    return t if t and t.isprintable() and " " not in t else None


def key_here() -> bool:
    """This process can use the enterprise master key."""
    from .enterprise import secrets_store
    try:
        secrets_store.keyed_digester(b"")
    except secrets_store.SecretsError:
        return False
    return True


def _token_from_hub() -> str | None:
    from . import hub_jobs
    from .station.page import catalogue_text
    try:
        reply = hub_jobs.ask_once_up({"op": hub_jobs.TOKEN})
    except hub_jobs.Unreachable:
        raise LibraryError(catalogue_text(
            "catalog_token_hub_unreachable",
            "the stored GitHub token was not used: the Hub, which opens it, could not be reached")) from None
    if reply.get("ok") is True:
        return _usable_token(reply.get("token"))
    why = reply.get("why")
    if why == "cannot_open":
        raise LibraryError(TOKEN_CANNOT_OPEN)
    if why == "no_key":
        raise LibraryError(catalogue_text(
            "catalog_token_hub_no_key", "the stored GitHub token was not used: the Hub has no key to open it"))
    raise LibraryError(catalogue_text(
        "catalog_token_hub_no_database", "the stored GitHub token was not used: the Hub could not read it from the database"))


def _check_url(url: str) -> str:
    """The URL of a .tar.gz archive, or a base URL ending in '/'. https only, except a local test server on 127.0.0.1/localhost:<port>."""
    if not isinstance(url, str):
        raise LibraryError("the library url must be a string")
    try:
        u = urllib.parse.urlsplit(url)
        u.port
    except ValueError:
        raise LibraryError("the library url is not a valid URL") from None
    if u.query or u.fragment or u.username or u.password:
        raise LibraryError("the library url must not carry a query string, fragment or credentials")
    if not url.endswith("/") and not _is_archive(url):
        url += "/"
    if u.scheme == "https" and u.hostname:
        return url
    if LOCAL_HOST.fullmatch(url):
        return url
    raise LibraryError("the library url must be https:// (plain http only for 127.0.0.1 or localhost with a port)")


def _redirect_allowed(origin: str, target: str) -> bool:
    """A redirect may go to any https URL, or (for the local test server) to the same http host and port."""
    try:
        o, t = urllib.parse.urlsplit(origin), urllib.parse.urlsplit(target)
        o.port, t.port
    except ValueError:
        return False
    if t.username or t.password:
        return False
    if t.scheme == "https" and t.hostname:
        return True
    return (t.scheme == "http" and o.scheme == "http" and LOCAL_HOST.fullmatch(origin) is not None
            and (t.hostname, t.port) == (o.hostname, o.port))


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _redirect_allowed(req.full_url, newurl):
            raise _Abort("the library server redirected to a location that is not https; refused")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.remove_header("Authorization")      # a signed asset host must never see the token
        return new


def _safe_opener():
    """http(s) only (no ftp, file or data handlers); redirects checked by `_SafeRedirect`."""
    od = urllib.request.OpenerDirector()
    for h in (urllib.request.ProxyHandler(), urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
              _SafeRedirect(), urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(),
              urllib.request.UnknownHandler()):   # any other scheme: URLError "unknown url type"
        od.add_handler(h)
    return od.open


class _Fetcher:
    """Downloads for one update, within the time deadline and the total byte cap."""

    def __init__(self, opener, version: int):
        self.opener = opener
        self.version = version
        self.start = _clock()
        self.total = 0
        self.missing_ok: set[str] = set()       # names whose 404 means "not there" (get returns None)
        self.token_problem: str | None = None   # why a stored token could not be had; the download goes on without it
        self._token: list = []                  # the answer of the one time the token was asked for

    def token(self) -> str | None:
        if not self._token:
            try:
                self._token.append(_token())
            except LibraryError as e:
                self.token_problem = str(e)
                self._token.append(None)
        return self._token[0]

    def told(self, text: str | None) -> str | None:
        """`text` (an error or a note) with why the token was not used, when it was not."""
        return "; ".join(x.rstrip(".") for x in (text, self.token_problem) if x) if self.token_problem else text

    def remaining(self) -> float:
        left = DEADLINE - (_clock() - self.start)
        if left <= 0:
            raise _Abort(f"the update took longer than {DEADLINE} s; stopped")
        return left

    def get(self, url: str, name: str, limit: int) -> bytes:
        timeout = max(1.0, min(TIMEOUT, self.remaining()))
        budget = TOTAL_LIMIT - self.total
        headers = {"User-Agent": "spoolwarden", **_auth_headers(url, self.token)}
        req = urllib.request.Request(url, headers=headers)
        try:
            with self.opener(req, timeout=timeout) as r:
                status = getattr(r, "status", 200)
                if status != 200:
                    raise _Abort(f"{name}: HTTP {status}", status)
                want = min(limit, budget) + 1
                chunks = []
                read = getattr(r, "read1", r.read)      # read1 returns what has arrived; read(n) waits for all n bytes
                while want > 0:         # the deadline holds during the read too: a trickling server can't stall the lock
                    chunk = read(min(want, 65536))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    want -= len(chunk)
                    self.remaining()
                data = b"".join(chunks)
        except urllib.error.HTTPError as e:
            if e.code == 404 and name in self.missing_ok:
                return None
            msg = f"{name}: HTTP {e.code}"
            if e.code == 404:
                msg += ("; not found: check the library address and version; using version " + str(self.version)
                        if self.version else "; not found: check the library address and version, or it is not "
                                             "published yet")
            elif e.code in PRIVATE_STATUSES:
                msg += ("; the library repository refused access; using version " + str(self.version)
                        if self.version else "; the library repository refused access")
            raise _Abort(msg, e.code) from None
        except urllib.error.URLError as e:
            if isinstance(e.reason, _Abort):
                raise e.reason from None
            raise _Abort(f"{name}: cannot connect ({e.reason})") from None
        except (OSError, ValueError) as e:
            raise _Abort(f"{name}: download failed ({type(e).__name__})") from None
        self.remaining()
        if len(data) > limit:
            raise _Abort(f"{name}: too large (over {limit // 1024} KiB)")
        if len(data) > budget:
            raise _Abort(f"the update downloaded more than {TOTAL_LIMIT // 2**20} MiB; stopped")
        self.total += len(data)
        return data


def _signed_sums(fetch: _Fetcher, url: str) -> tuple[dict[str, str] | None, str | None]:
    """(the verified SHA256SUMS table, None) for an archive URL, or (None, note) when a custom URL has no SHA256SUMS
    beside it. A GitHub release URL without signed sums, a bad signature or a missing .sig raise _Abort."""
    rel = _release_dir(url)
    folder = rel or url.rsplit("/", 1)[0] + "/"
    if rel is None and (urllib.parse.urlsplit(url).hostname or "").lower() == "api.github.com":
        return None, ("the library archive comes from a GitHub asset API URL and is not signature-checked "
                      "(only the hashes in its index.json are)")
    if rel is None:
        fetch.missing_ok.add(release.SUMS)
    try:
        sums = fetch.get(folder + release.SUMS, release.SUMS, release.LIMIT_SUMS)
    except _Abort as e:
        if rel is not None:
            raise _Abort(f"{e}; the release has no signed {release.SUMS}, so the library is not installed",
                         e.http_status) from None
        raise
    finally:
        fetch.missing_ok.discard(release.SUMS)
    if sums is None:
        return None, (f"{url} has no {release.SUMS} beside it: the archive is not signature-checked (only the "
                      "hashes in its index.json are)")
    sig = fetch.get(folder + release.SIG, release.SIG, release.LIMIT_SIG)
    try:
        return release.verify_sums(sums, sig), None
    except release.ReleaseError as e:
        raise _Abort(f"{e} (library not installed)") from None


def _check_archive(table: dict[str, str], url: str, data: bytes) -> None:
    name = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
    want = table.get(name)
    if want is None:
        raise _Abort(f"the signed {release.SUMS} does not list {name}; the library is not installed")
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), want):
        raise _Abort(f"{name} does not match its hash in the signed {release.SUMS} (a damaged or changed "
                     "download); the library is not installed")


def _read_archive(raw: bytes, check=lambda: None) -> dict[str, bytes]:
    """The index and entry files of a library tarball, in memory (nothing is extracted to disk). Files may sit
    at the root or under one top directory; links, devices and anything else that is not a plain file are refused."""
    files: dict[str, bytes] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            names: dict = {}
            for i, m in enumerate(tar):
                if i > MAX_ENTRIES + 100:
                    raise _Abort("the library archive has too many files")
                check()
                if m.isdir():
                    continue
                if not m.isreg():
                    raise _Abort(f"the library archive holds {m.name!r}, which is not a plain file; refused")
                name = m.name.removeprefix("./")
                if name in names:
                    raise _Abort(f"the library archive lists {name!r} twice; refused")
                names[name] = m
            prefix = ""
            if "index.json" not in names:
                tops = [n[:-len("index.json")] for n in names
                        if n.endswith("/index.json") and n.count("/") == 1]
                if len(tops) != 1:
                    raise _Abort("the library archive has no index.json")
                prefix = tops[0]
            for name, m in names.items():
                check()
                if not name.startswith(prefix):
                    continue
                rel = name[len(prefix):]
                if rel != "index.json" and not ROW_PATH.fullmatch(rel):
                    continue                    # README, schema, anything that is not an index or an entry
                limit = INDEX_LIMIT if rel == "index.json" else ENTRY_LIMIT
                if m.size > limit:
                    raise _Abort(f"{rel}: too large (over {limit // 1024} KiB)")
                total += m.size
                if total > TOTAL_LIMIT:
                    raise _Abort(f"the library archive holds more than {TOTAL_LIMIT // 2**20} MiB; stopped")
                fh = tar.extractfile(m)
                data = fh.read(m.size + 1) if fh is not None else b""
                if len(data) != m.size:
                    raise _Abort(f"{rel}: the archive is damaged")
                files[rel] = data
    except (tarfile.TarError, EOFError, OSError, ValueError) as e:
        raise _Abort(f"the library archive cannot be read ({type(e).__name__})") from None
    if "index.json" not in files:
        raise _Abort("the library archive has no index.json")
    return files


def _parse_index(raw: bytes, current: int) -> tuple[dict, list[dict]]:
    try:
        idx = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _Abort("index.json is not valid JSON") from None
    if not isinstance(idx, dict) or idx.get("schema_version") != SCHEMA_VERSION:
        raise _Abort(f"index.json: schema_version must be {SCHEMA_VERSION}")
    v = idx.get("library_version")
    if not (isinstance(v, int) and not isinstance(v, bool)):
        raise _Abort("index.json: library_version must be an integer")
    if v < current:
        raise _Abort(f"index.json: library_version {v} is older than the current version {current}")
    rows = idx.get("entries")
    if not isinstance(rows, list) or len(rows) > MAX_ENTRIES:
        raise _Abort(f"index.json: entries must be a list of at most {MAX_ENTRIES} rows")
    seen = set()
    for i, r in enumerate(rows):
        if not isinstance(r, dict) or not isinstance(r.get("path"), str) or not ROW_PATH.fullmatch(r["path"]):
            raise _Abort(f"index.json: entry {i} has an invalid path")
        if not isinstance(r.get("sha256"), str) or not SHA256.fullmatch(r["sha256"]):
            raise _Abort(f"index.json: entry {i} ({r['path']}) has an invalid sha256")
        if r["path"] in seen:
            raise _Abort(f"index.json: {r['path']} is listed twice")
        seen.add(r["path"])
    return idx, rows


def _record_check(now: float, error: str | None, tx=None) -> None:
    old = _read_state("last_check.json", tx)
    last_ok = old.get("last_ok_at") if isinstance(old, dict) else None
    _write_state("last_check.json",
                {"at": now, "ok": error is None, "error": error, "last_ok_at": now if error is None else last_ok}, tx)


def _new_dir_name(version: int, now: float) -> str:
    base = f"{version}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(now))}"
    database = _in_database()
    versions = None if database else _versions()
    name, n = base, 0
    while _has_version(name) if database else (versions / name).exists() or (versions / (name + ".tmp")).exists():
        n += 1
        name = f"{base}-{n}"
    return name


def _prune(keep: set[str], tx=None) -> None:
    if _in_database():
        with _transaction(tx, write=True) as tx:    # the entries go with their version (cascade)
            tx.cur.execute("DELETE FROM profiles.library_version WHERE NOT (dir = ANY(%s))", (sorted(keep),))
        return
    versions = _versions()
    if not versions.is_dir():
        return
    for d in versions.iterdir():
        if d.name not in keep:
            _versions()
            shutil.rmtree(d, ignore_errors=True)


def _file_sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _fetch_library_index(fetch: _Fetcher, base: str, step):
    step("Downloading the Filament Catalog")
    if _is_archive(base):
        table, note = _signed_sums(fetch, base)
        data = fetch.get(base, "library archive", ARCHIVE_LIMIT)
        step("Checking its signature")
        if table is not None:
            _check_archive(table, base, data)
        archive = _read_archive(data, fetch.remaining)
        return archive["index.json"], archive, table, note
    note = f"{base} is a folder URL: it is not signature-checked (only the hashes in its index.json are)"
    return fetch.get(base + "index.json", "index.json", INDEX_LIMIT), None, None, note


def _stage_library_entries(
    rows: list[dict],
    tmp: Path | None,
    *,
    stored: dict[str, bytes] | None = None,    # the current version's entries in the database
    staged: dict[str, bytes] | None = None,    # filled instead of `tmp` when the library lives in the database
    cur_root: Path,
    cur_rows: dict,
    archive: dict | None,
    signed: bool,
    fetch: _Fetcher,
    base: str,
) -> tuple[list[dict], list[str], int, int]:
    kept: list[dict] = []
    dropped: list[str] = []
    fields_gone = 0
    downloaded = 0
    for r in rows:
        fetch.remaining()
        path, sha = r["path"], r["sha256"]
        src = cur_root / path
        if staged is None:
            _versions()
        if stored is not None and cur_rows.get(path) == sha and hashlib.sha256(stored.get(path, b"")).hexdigest() == sha:
            data = stored[path]
        elif stored is None and cur_rows.get(path) == sha and _file_sha(src) == sha:
            if staged is None:
                _versions()
            data = src.read_bytes()
        elif archive is not None:
            data = archive.get(path)
            if data is None:
                raise _Abort(f"{path}: listed in index.json but missing from the archive")
            downloaded += 1
        else:
            data = fetch.get(base + path, path, ENTRY_LIMIT)
            downloaded += 1
        if hashlib.sha256(data).hexdigest() != sha:
            raise _Abort(f"{path}: sha256 does not match index.json")
        try:
            entry = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise _Abort(f"{path}: not valid JSON") from None
        problems = validate(entry)
        if problems and not signed:
            raise _Abort(f"{path}: " + "; ".join(problems))
        if problems:
            entry, gone = salvage(entry)
            if entry is None:
                log.warning("library: %s: this kit can't read it: %s", path, "; ".join(problems)[:300])
                dropped.append(path)
                continue
            fields_gone += gone
            log.warning("library: %s: kept without what this kit can't read: %s", path, "; ".join(problems)[:300])
            data = (json.dumps(entry, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            sha = hashlib.sha256(data).hexdigest()
        if rel_path(entry) != path:
            raise _Abort(f"{path}: the entry belongs at {rel_path(entry)}")
        kept.append({**r, "sha256": sha})
        if staged is not None:
            staged[path] = data
            continue
        dest = tmp / path
        _versions()
        make_state_dir(dest.parent)
        _versions()
        dest.write_bytes(data)
        give_to_state_owner(dest)
    return kept, dropped, fields_gone, downloaded


def update(url: str | None = None, *, opener=None, now: float | None = None, scheduled: bool = False,
           step=None) -> UpdateResult:
    """Fetch the index at `url` (default: config, else DEFAULT_LIBRARY_URL) and swap to it only if every entry
    downloads, matches its sha256, validates and sits at its own path. Raises LibraryError for an unusable URL;
    every other failure is returned in `error` (and recorded in last_check.json) with the current version kept.
    `opener` (urlopen-like) defaults to one that speaks only http(s) and refuses redirects away from https.
    A `scheduled` run installs nothing at or below the version a rollback left (`rolled_back_from`) and says so in
    `held_from`; an update asked for by hand installs it. `step(sentence)` is told when each of the first three steps of
    the job starts (steps.py): the download, its check, putting it in place (not reached when nothing is new)."""
    step = step or (lambda _text: None)
    base = _check_url(configured_url() if url is None else url)
    try:
        demo.stop()             # no download from GitHub in the demo
    except demo.NotInDemo as e:
        raise LibraryError(str(e)) from None
    now = time.time() if now is None else now
    _guard_release_change()
    if release._host_ok_for_token(base) and not _token_in_database():
        _token_path()         # the guard on the old file: a moved token is not read there
    with _locked(_guard_release_change):
        database = _in_database()
        cur_root, cur_idx, cur_source = _current()
        cur_version = cur_idx["library_version"]
        cur_rows = {r.get("path"): r.get("sha256") for r in cur_idx.get("entries", []) if isinstance(r, dict)}
        if not database:
            make_state_dir(_versions())
        tmp = None
        downloaded = 0
        fetch = _Fetcher(opener or _safe_opener(), cur_version)
        try:
            raw, archive, table, note = _fetch_library_index(fetch, base, step)
            _guard_release_change()
            idx, rows = _parse_index(raw, cur_version)
            new_rows = {r["path"]: r["sha256"] for r in rows}
            held = rolled_back_from()
            if scheduled and held is not None and idx["library_version"] <= held:
                _record_check(now, None)
                return UpdateResult(False, cur_version, 0, None, note=fetch.told(note), held_from=held)
            read_before = cur_idx.get("signed_rows") == new_rows and cur_idx.get("read_by") == __version__
            if idx["library_version"] == cur_version and (new_rows == cur_rows or read_before):
                _record_check(now, None)
                return UpdateResult(False, cur_version, 0, None, note=fetch.told(note))
            signed = archive is not None and table is not None
            step("Putting it in place")
            _guard_release_change()
            name = _new_dir_name(idx["library_version"], now)
            stored = staged = None
            if database:
                staged = {}
                stored = _stored_files(cur_root.name) if cur_source == "updated" else None
            else:
                tmp = _versions() / (name + ".tmp")
                make_state_dir(tmp)
            kept, dropped, fields_gone, downloaded = _stage_library_entries(
                rows, tmp, cur_root=cur_root, cur_rows=cur_rows, stored=stored, staged=staged,
                archive=archive, signed=signed, fetch=fetch, base=base,
            )
            if rows and len(dropped) > MAX_DROPPED * len(rows):
                raise _Abort(f"this kit can't read {len(dropped)} of the library's {len(rows)} entries, which looks like a "
                             "broken release rather than newer rules; keeping the current library (a kit update may help)")
            skipped = {"entries": len(dropped), "parts": fields_gone} if dropped or fields_gone else None
            if skipped:
                raw = json.dumps({**idx, "entries": kept, "signed_rows": new_rows, "read_by": __version__,
                                  "skipped": skipped}, indent=2).encode("utf-8")
            _guard_release_change()
            if not database:
                (tmp / "index.json").write_bytes(raw)
                give_to_state_owner(tmp / "index.json")
                _guard_release_change()
                os.replace(tmp, _versions() / name)
                tmp = None
            _guard_release_change()
            with _state_change() as tx:     # in the database: the new version and every record, or nothing
                current = {"dir": name, "version": idx["library_version"], "at": now}
                if database:
                    _put_version(tx, name, idx["library_version"], raw, staged)
                    current["index_sha256"] = hashlib.sha256(raw).hexdigest()
                old = _read_state("current.json", tx) if _pointer("current.json", tx) else None
                if old is not None:
                    _write_state("previous.json", old, tx)
                else:
                    _drop_state("previous.json", tx)
                _write_state("current.json", current, tx)
                _drop_state("rolled_back.json", tx)
                _prune({name} | ({old["dir"]} if old else set()), tx)
                _record_check(now, None, tx)
                event_sink.emit("catalog.changed", {"type": "hub"},
                                {"what": "updated", "version": str(idx["library_version"])})
            return UpdateResult(True, idx["library_version"], downloaded, None, note=fetch.told(note))
        except Exception as e:  # noqa: BLE001 - every failure must clean up and be recorded, never half-swap
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            if isinstance(e, datastore_mode.DatastoreRefused):
                raise
            if database:
                from . import moved_store   # lazily, see _in_database
                if isinstance(e, moved_store.Unreachable):
                    raise           # never "the current version stays": nothing is known about it
            if isinstance(e, _Abort):
                error = str(e)
            elif isinstance(e, OSError):
                error = f"cannot write the library ({type(e).__name__})"
            else:
                error = f"update failed unexpectedly ({type(e).__name__})"
            error = fetch.told(error)
            _guard_release_change()
            _record_check(now, error)
            return UpdateResult(False, cur_version, downloaded, error, getattr(e, "http_status", None))


def rollback() -> int:
    """Go back to the version before the last update (none if there was no earlier one); returns it.
    The two are swapped, so a second rollback goes forward again. Going back to an older version records the one
    left (`rolled_back_from`), so a scheduled update does not bring it straight back; going forward clears that."""
    with _locked(_guard_release_change):
        with _state_change() as tx:
            cur = _pointer("current.json", tx)
            prev = _pointer("previous.json", tx)
            if cur is None and prev is None:
                raise LibraryError("there is no previous library version to roll back to")
            _guard_release_change()
            if prev is not None:
                _write_state("current.json", prev, tx)
            else:
                _drop_state("current.json", tx)
            if cur is not None:
                _write_state("previous.json", cur, tx)
            else:
                _drop_state("previous.json", tx)
            version = _current(tx)[1]["library_version"]
            left = cur.get("version") if cur is not None else None
            if isinstance(left, int) and not isinstance(left, bool) and left > version:
                _write_state("rolled_back.json", {"from": left, "at": time.time()}, tx)
            else:
                _drop_state("rolled_back.json", tx)
            event_sink.emit("catalog.changed", {"type": "hub"}, {"what": "rolled_back", "version": str(version)})
        return version


def rolled_back_from() -> int | None:
    """The library version the last rollback went back from, until an update installs something newer; else None."""
    got = _read_state("rolled_back.json")
    v = got.get("from") if isinstance(got, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) else None


# ---------- schedule / status ----------

def schedule(cfg: dict) -> str:
    s = (cfg.get("library") or {}).get("schedule", "daily")
    if s not in SCHEDULES:
        raise ValueError(f"library schedule must be one of {', '.join(SCHEDULES)}, not {s!r}")
    return s


def due(cfg: dict, now: float) -> bool:
    """Whether a scheduled update should run: daily after 20 h since the last good check, weekly after 6.5 days,
    off never. A failed check does not reset the clock."""
    gap = SCHEDULES[schedule(cfg)]
    if gap is None:
        return False
    lc = _read_state("last_check.json")
    last_ok = lc.get("last_ok_at") if isinstance(lc, dict) else None
    if not isinstance(last_ok, (int, float)):
        return True
    return now - last_ok >= gap


def last_check() -> dict | None:
    lc = _read_state("last_check.json")
    if not isinstance(lc, dict):
        return None
    return {"at": lc.get("at"), "ok": lc.get("ok") is True, "error": lc.get("error")}


def display_url(url) -> str:
    """Scheme, host, port and path only: never a query string, fragment or credentials."""
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except (TypeError, ValueError, AttributeError):
        return "(invalid url)"
    if not u.scheme or not u.hostname:
        return "(invalid url)"
    return f"{u.scheme}://{u.hostname}{f':{port}' if port else ''}{u.path}"


def skipped() -> dict | None:
    """What this kit left out of the library in use: kept with that library, so a failed check or a rollback can't change it."""
    got = _current()[1].get("skipped")
    return got if isinstance(got, dict) else None


def skipped_text() -> str | None:
    """That, as one sentence, or None."""
    got = skipped()
    if got is None:
        return None
    parts = [f"{n} {word if n == 1 else plural}"
             for n, word, plural in ((got.get("entries", 0), "entry", "entries"), (got.get("parts", 0), "field", "fields")) if n]
    return f"{' and '.join(parts)} left out, which this kit can't read; a newer kit may"


def status() -> dict:
    from . import moved_store   # lazily, see _in_database
    with moved_store.shared():    # the pointer, the last check and the skipped entries
        lib = load()
        return {"version": lib.version, "source": lib.source, "local": lib.local_count,
                "url": display_url(configured_url()), "last_check": last_check(), "skipped": skipped_text()}
