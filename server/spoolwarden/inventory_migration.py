"""Spoolman importers (managed local, API, file) and the cutover into the native store. Never run this in the Hub web process.

One snapshot (`capture`) is staged (`stage`) beside the native folder, then either swapped in by `cutover` (a Hub whose
config still names Spoolman) or by `import_into_empty` (a native Hub whose store holds no records). Config is the only
commit point (plan 2.5). Root only, called by the helper's jobs and the update migration."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
import dataclasses
from dataclasses import dataclass
from collections.abc import Callable
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import importlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import ssl
import stat
import subprocess
import tarfile
import time
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

from . import moved_store, apply, backup, backup_io as bio, config, datastore_mode, demo, hostlayout, inventory_access, inventory_database, modules, spool_reuse, steps, work_admission
from . import moonraker_takeover as takeover
from .bridge import registry
from .backup.archive import _spoolman_pin
from .backup.policy import native_db
from .inventory_backends import NATIVE_UNIT, NATIVE_URL
from .inventory_database import import_inventory, start_above, verify_import

SOURCE_URL = "http://127.0.0.1:7912"  # the Hub-managed local Spoolman, as 0.7.x installed it
SOURCE_UNIT = "spoolman.service"  # that Spoolman's systemd unit
SOURCE_MARKER = Path("/opt/spoolman/.fk-installed")  # written last by the installer: this program put that Spoolman there
USER = "spoolwarden-inventory"  # the user that owns the native store
HUB = "filament-kit.service"  # the Hub unit
WEB = "filament-kit-web.service"  # the phone web app unit
GROUPS = ("vendor", "filament", "spool")  # the record kinds of the inventory, parents first
PAGE = 100  # records asked for per page
MAX_ROWS = 100_000  # more records than this are not imported
MAX_PAGE_BYTES = 4 * 1024 * 1024  # the largest page read
MAX_CAPTURE_BYTES = 128 * 1024 * 1024  # the most one capture reads
SUPPORTED_VERSIONS = ("0.27.0",)  # Spoolman versions the API importer was tested with (every kit release pinned v0.27.0)
ALEMBIC_REVISION = "fe4970567bb3"  # `alembic_version` of a v0.27.0 database (recorded on the pinned fixture)
SPOOLMAN_TABLES = frozenset({"vendor", "filament", "spool", "setting", "vendor_field", "filament_field",
                             "spool_field", "alembic_version"})  # tables a v0.27.0 file must hold
FIELD_ENTITIES = ("vendor", "filament", "spool")  # the record kinds that carry extra fields, in report order
FIELD_KEYS = ("entity_type", "key", "name", "field_type", "order", "unit", "default_value", "choices",
              "multi_choice")  # the keys of one field definition
DERIVED = ("tags", "used_length", "remaining_length")  # API values neither importer carries: native computes lengths
STAGE_PREFIX = ".native-import-"  # a staging folder beside the native folder: `.native-import-<token>`
META_NAME = "inventory-meta.db"  # the meta file beside the store (field definitions and settings)
ASIDE = ".aside-"  # a set-aside store: `<name>.aside-<date>`
DIFF_WAIT = 10  # seconds between the two reads of the D4 compare
REQUEST_NAME = "inventory-import-request.xml"  # the pending job request in the root-only backups folder
REPORT_NAME = "inventory-import-report.xml"  # the import report in the state folder
PENDING_REPORT = "report.pending.xml"  # the report kept in the staging folder until the real one is written (root, 0600)
MAX_IMPORT_FILE_BYTES = 256 * 2**20  # the largest uploaded old-inventory file the pin step copies
PENDING_FILE = "inventory-file.db"  # the pinned uploaded Spoolman file in the root-only backups folder
SCRATCH_PREFIX = ".import-read-"  # the name start of the folder the file check reads in, in the backups folder
SCRATCH_FILES = (PENDING_FILE + ".tmp", PENDING_FILE + ".part", REQUEST_NAME + ".tmp")  # temp files of the pin and request
SCRATCH_MIN_AGE = 300  # seconds before a leftover is swept (longer than the helper's 120 s limit, so a live check is safe)
FAILED_CODES = ("spoolman_unreachable", "spoolman_error", "settlement_interrupted", "settlement_failed",
                "spool_changed")  # usage entry errors of a write that did not happen: the owner can add the grams by hand
OPEN_CODE = "deduction_uncertain"  # the entry error of a deduction not confirmed yet: added by hand, it could come off twice
SPOOLMAN_DATA = Path("/var/lib/spoolman")  # the old Spoolman data kept after a migration (D16)
OLD_DATA_FOLDER = "old-data"  # folder in the backups folder holding the final archive of D16
HEX64 = frozenset("0123456789abcdef")  # characters of a SHA-256 fingerprint


LocalTransportError = http.client.HTTPException


_log = logging.getLogger(__name__)  # the module logger


class MigrationError(RuntimeError):
    pass


def refusal_text(exc: datastore_mode.DatastoreRefused) -> str:
    """One line for a database mode refusal: its sentence, its reason code and the action (never the detail)."""
    return f"{datastore_mode.REASONS.get(exc.reason, exc.reason)} (reason {exc.reason}); {exc.action}"


class OutsideNetwork(MigrationError):
    """The address is one the kernel's IP filter of the process refuses: anything but localhost, 10.0.0.0/8, 172.16.0.0/12,
    192.168.0.0/16, fe80::/10, fc00::/7, 160.79.104.0/21 and 2607:6bc0::/48 (so IPv4 link-local 169.254.0.0/16, 100.64.0.0/10
    and the rest of the public addresses)."""


# ---------------------------------------------------------------- data shapes


@dataclass(frozen=True)
class Source:
    kind: str  # managed | url | file
    label: str  # what the screens show
    url: str | None  # the address to read; for `file`, the absolute path of the pinned upload


@dataclass(frozen=True)
class Answers:
    import_anyway: bool = False  # proceed with the second capture when the two differ
    trust_cert: str | None = None  # SHA-256 of a self-signed certificate the owner confirmed
    repoint_printers: bool = False  # the update's flag: printers on a separate Spoolman are moved


@dataclass(frozen=True)
class SourceIdentity:
    kind: str  # managed | url | file | archive
    url: str | None  # the address read
    version: str  # the Spoolman version
    cert_sha256: str | None  # fingerprint of the certificate trusted for this import
    file_sha256: str | None  # SHA-256 of the file or archive member read


@dataclass(frozen=True)
class Snapshot:
    vendors: list  # vendor records
    filaments: list  # filament records, vendor nested
    spools: list  # spool records (archived ones included), filament nested
    fields: list  # field definitions, FIELD_KEYS each
    settings: dict  # setting key -> JSON text, without the field definitions
    identity: SourceIdentity  # where it came from
    difference: str | None  # set only when "import anyway" let a changed capture through
    notes: tuple = ()  # things the import leaves out, for the report


@dataclass(frozen=True)
class Counts:
    vendors: int  # vendor records imported
    filaments: int  # filament records imported
    spools: int  # spool records imported, archived included


@dataclass(frozen=True)
class Anomalies:
    null_initial_weight: tuple = ()  # spool ids without an initial weight (the first native write sets one)
    used_over_initial: tuple = ()  # spool ids that used more than their initial weight (a write clamps it)
    shared_nfc: tuple = ()  # groups of active spool ids sharing one tag (native refuses the lookup)


@dataclass(frozen=True)
class _FieldConflict:
    key: str  # `<entity>.<key>`
    kept_type: str  # the type that wins
    source_type: str  # the type the source had


@dataclass(frozen=True)
class _FieldMerge:
    added: tuple = ()  # keys added
    merged: tuple = ()  # keys that existed and were merged
    conflicts: tuple = ()  # kit-type-wins cases


@dataclass(frozen=True)
class _SettingsResult:
    imported: tuple = ()  # setting keys imported
    skipped: tuple = ()  # setting keys not imported


@dataclass(frozen=True)
class _OffHub:
    printer_id: str  # the registry key
    name: str  # the printer's name
    server: str | None  # what its [spoolman] server says
    reason: str  # elsewhere | none | unreachable


def _types() -> SimpleNamespace:
    """The merge, settings and off-Hub types of NI-1 and NI-2 when they are here, else structurally equal local ones."""
    out = SimpleNamespace(FieldMerge=_FieldMerge, FieldConflict=_FieldConflict, SettingsResult=_SettingsResult,
                          OffHub=_OffHub)
    try:
        meta = importlib.import_module(__package__ + ".inventory_meta")
        for name in ("FieldMerge", "FieldConflict", "SettingsResult"):
            setattr(out, name, getattr(meta, name))
    except (ImportError, AttributeError):
        pass
    out.OffHub = getattr(takeover, "OffHub", _OffHub)
    return out


def _plain(value):
    """A dataclass, tuple or list as plain JSON values."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


@dataclass(frozen=True)
class ImportReport:
    kind: str  # managed | url | file | archive
    finished: str  # ISO time the import finished
    identity: SourceIdentity  # the source
    counts: Counts  # what was imported
    fields: object  # FieldMerge from inventory_meta
    settings: object  # SettingsResult from inventory_meta
    difference: str | None  # the "import anyway" difference
    anomalies: Anomalies  # what the first native write will change (F26)
    printers: tuple = ()  # archive only: printer names of the archive's registry
    printers_pending: tuple = ()  # OffHub entries still not on the Hub's 7912; never in the hash
    notes: tuple = ()  # cleanup and "cannot see deleted ids" notes; never in the hash

    @staticmethod
    def guard_destination() -> None:
        """Check the live report destination before installing a converted archive."""
        datastore_mode.guard_store("I16", report_path())

    def to_dict(self) -> dict:
        return _plain(self)

    def canonical_json(self) -> bytes:
        body = self.to_dict()
        for key in ("finished", "printers_pending", "notes"):
            body.pop(key, None)
        return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_json()).hexdigest()

    def to_xml(self) -> bytes:
        root = bio.Element("inventory-import-report", kind=self.kind, finished=self.finished)
        ident = self.identity
        bio.SubElement(root, "identity", kind=ident.kind, url=ident.url or "", version=ident.version,
                       cert_sha256=ident.cert_sha256 or "", file_sha256=ident.file_sha256 or "")
        bio.SubElement(root, "counts", vendors=str(self.counts.vendors), filaments=str(self.counts.filaments),
                       spools=str(self.counts.spools))
        fields = bio.SubElement(root, "fields")
        for key in self.fields.added:
            bio.SubElement(fields, "added", key=key)
        for key in self.fields.merged:
            bio.SubElement(fields, "merged", key=key)
        for c in self.fields.conflicts:
            bio.SubElement(fields, "conflict", key=c.key, kept_type=c.kept_type, source_type=c.source_type)
        settings = bio.SubElement(root, "settings")
        for key in self.settings.imported:
            bio.SubElement(settings, "imported", key=key)
        for key in self.settings.skipped:
            bio.SubElement(settings, "skipped", key=key)
        if self.difference is not None:
            bio.SubElement(root, "difference").text = self.difference
        an = bio.SubElement(root, "anomalies")
        for i in self.anomalies.null_initial_weight:
            bio.SubElement(an, "null_initial_weight", id=str(i))
        for i in self.anomalies.used_over_initial:
            bio.SubElement(an, "used_over_initial", id=str(i))
        for group in self.anomalies.shared_nfc:
            el = bio.SubElement(an, "shared_nfc")
            for i in group:
                bio.SubElement(el, "spool", id=str(i))
        printers = bio.SubElement(root, "printers")
        for name in self.printers:
            bio.SubElement(printers, "printer", name=name)
        pending = bio.SubElement(root, "printers_pending")
        for p in self.printers_pending:
            bio.SubElement(pending, "printer", id=p.printer_id, name=p.name, server=p.server or "", reason=p.reason)
        notes = bio.SubElement(root, "notes")
        for text in self.notes:
            bio.SubElement(notes, "note").text = text
        bio.indent(root)
        return bio.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"

    @classmethod
    def from_xml(cls, data: bytes) -> "ImportReport":
        try:
            root = bio.parse_xml(data)
            if root.tag != "inventory-import-report":
                raise ValueError("not an import report")
            t = _types()
            ident = root.find("identity")
            counts = root.find("counts")
            an = root.find("anomalies")
            diff = root.find("difference")
            return cls(
                kind=root.get("kind"), finished=root.get("finished"),
                identity=SourceIdentity(ident.get("kind"), ident.get("url") or None, ident.get("version"),
                                        ident.get("cert_sha256") or None, ident.get("file_sha256") or None),
                counts=Counts(int(counts.get("vendors")), int(counts.get("filaments")), int(counts.get("spools"))),
                fields=t.FieldMerge(
                    added=tuple(e.get("key") for e in root.iterfind("fields/added")),
                    merged=tuple(e.get("key") for e in root.iterfind("fields/merged")),
                    conflicts=tuple(t.FieldConflict(e.get("key"), e.get("kept_type"), e.get("source_type"))
                                    for e in root.iterfind("fields/conflict"))),
                settings=t.SettingsResult(
                    imported=tuple(e.get("key") for e in root.iterfind("settings/imported")),
                    skipped=tuple(e.get("key") for e in root.iterfind("settings/skipped"))),
                difference=diff.text if diff is not None else None,
                anomalies=Anomalies(
                    null_initial_weight=tuple(int(e.get("id")) for e in an.iterfind("null_initial_weight")),
                    used_over_initial=tuple(int(e.get("id")) for e in an.iterfind("used_over_initial")),
                    shared_nfc=tuple(tuple(int(s.get("id")) for s in g.iterfind("spool"))
                                     for g in an.iterfind("shared_nfc"))),
                printers=tuple(e.get("name") for e in root.iterfind("printers/printer")),
                printers_pending=tuple(t.OffHub(e.get("id"), e.get("name"), e.get("server") or None, e.get("reason"))
                                       for e in root.iterfind("printers_pending/printer")),
                notes=tuple(e.text or "" for e in root.iterfind("notes/note")),
            )
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            raise ValueError("the import report is malformed") from exc


@dataclass(frozen=True)
class Staged:
    folder: Path  # `/var/lib/.native-import-<token>/`
    store: Path  # the staged inventory.db
    meta: Path  # the staged meta file
    report: ImportReport  # what staging found


@dataclass(frozen=True)
class AsideStore:
    path: Path  # the set-aside file
    kind: str  # store | meta
    date: str  # ISO date it was set aside
    size: int  # bytes


@dataclass(frozen=True)
class FailedUsage:
    job: str  # the print's name
    printer: str  # the printer's name
    grams: float | None  # grams that were not written
    at: str  # ISO time


def eligible(cfg: dict) -> bool:
    """The settings name Spoolman (the one rule) and its address is the Hub's own managed one on this machine."""
    from .inventory_backends import names_spoolman

    return (names_spoolman(cfg) and str(cfg.get("spoolman_url") or "").rstrip("/") == SOURCE_URL
            and "server" in modules.enabled(cfg))


@dataclass(frozen=True)
class SourceChoice:
    kind: str  # managed | url | none
    url: str  # the address to read ('' for none)
    why: str  # for none: the sentence that says what is wrong


def choose_source(url: str | None, saved_modules: dict, has_modules: bool, marker: bool) -> SourceChoice:
    """The update's one decision on which Spoolman is read and whether it can be. `install/migrate_preflight.py` runs
    before this program exists and holds the same function (`choose_source`); tests/test_update_migration.py runs one table
    of cases through both, so whatever the preflight accepts the capture reads. The Hub's own Spoolman is managed when it
    sits at the default local address, the Hub installed it (`marker`), its module is on (a file from before modules always
    ran it) and the Hub service is on; any other address, a foreign Spoolman on this computer included, is read through
    its API."""
    text = (url or "").strip() or SOURCE_URL  # a file without the key means the default address
    norm = text.rstrip("/")
    parts = urlsplit(norm)
    try:
        parts.port  # a bad port raises
        bad = False
    except ValueError:
        bad = True
    if (bad or parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment
            or parts.username is not None or parts.password is not None):
        return SourceChoice("none", "", f"The Spoolman address {text!r} is not an http or https address of the form "
                            "http://host:port. Correct it in the Hub's settings, then run the line again.")
    if norm == NATIVE_URL:
        return SourceChoice("none", "", "The settings point at the built-in inventory's own address, so there is no Spoolman to "
                            "read. Set the address of the Spoolman, then run the line again.")
    on = (lambda name: not has_modules or bool(saved_modules.get(name)))  # a pre-modules file has both on
    if norm == SOURCE_URL and marker and on("spoolman") and on("server"):
        return SourceChoice("managed", SOURCE_URL, "")
    return SourceChoice("url", norm, "")


def sources(cfg: dict) -> list[Source]:
    """What the console offers to import from."""
    out = []
    if eligible(cfg) and SOURCE_MARKER.is_file():
        out.append(Source("managed", "The Spoolman this Hub installed", SOURCE_URL))
    url = cfg.get("inventory_url") or cfg.get("spoolman_url")
    if isinstance(url, str) and url and url not in (SOURCE_URL, NATIVE_URL):
        out.append(Source("url", "The configured Spoolman address", url))
    out.append(Source("url", "A Spoolman address", None))
    out.append(Source("file", "A Spoolman database file", None))
    return out


# ---------------------------------------------------------------- the managed local source


def _download(port: int, path: str) -> tuple[object, str | None, int]:
    # Only fixed local ports, no proxy, redirects or user-supplied origins.
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=8)) as conn:
        conn.request("GET", path, headers={"Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise MigrationError("The inventory service did not return a successful read.")
        data = response.read(MAX_PAGE_BYTES + 1)
        if len(data) > MAX_PAGE_BYTES:
            raise MigrationError("The inventory page is too large for automatic migration.")
        return json.loads(data), response.getheader("X-Total-Count"), len(data)


def _capture(get=None) -> dict:
    """All vendors, filaments and spools through `get(path) -> (data, total header, length)` (default: local 7912)."""
    get = get or (lambda path: _download(7912, path))
    snapshot = {}
    size = 0
    for group in GROUPS:
        rows, total, previous = [], None, 0
        while total is None or len(rows) < total:
            query = {"sort": "id:asc", "limit": PAGE, "offset": len(rows)}
            if group == "spool":
                query["allow_archived"] = "true"
            page, header, length = get(f"/api/v1/{group}?{urlencode(query)}")
            size += length
            count = int(header or "-1")
            if size > MAX_CAPTURE_BYTES or not 0 <= count <= MAX_ROWS:
                raise MigrationError("Inventory exceeds the migration limits or has no reliable record count.")
            if total is not None and count != total:
                raise MigrationError("Inventory changed during capture.")
            total = count
            remaining = total - len(rows)
            if not isinstance(page, list) or len(page) > min(PAGE, remaining) or (remaining and not page):
                raise MigrationError("Spoolman returned an incomplete inventory page.")
            for row in page:
                key = row.get("id") if isinstance(row, dict) else None
                if type(key) is not int or key <= previous:
                    raise MigrationError("Spoolman returned duplicate or out-of-order inventory IDs.")
                previous = key
            rows.extend(page)
        snapshot[group + "s"] = rows
    return snapshot


class StillStarting(Exception):
    """A start was not over within the wait: systemd goes on with it, so nothing has failed and nothing is undone."""


def _systemctl(*args: str) -> str:
    starts = args[0] in ("start", "restart") or "--now" in args and args[0] == "enable"      # waits for a unit start
    try:
        proc = subprocess.run(["systemctl", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=hostlayout.UNIT_START_TIMEOUT_S if starts else 90)
    except subprocess.TimeoutExpired:
        if not starts:
            raise
        units = " ".join(a for a in args[1:] if not a.startswith("-"))
        raise StillStarting(hostlayout.still_starting(units)) from None
    if proc.returncode:
        raise MigrationError(f"systemctl {args[0]} did not complete. Check the Hub system log.")
    return proc.stdout.strip()


def _unit_says(verb: str, unit: str) -> str:
    """`systemctl <verb> <unit>` as text; an unknown or off unit answers with its word, never raises."""
    try:
        proc = subprocess.run(["systemctl", verb, unit], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return (proc.stdout.strip() or proc.stderr.strip() or "unknown").splitlines()[0]


def _source_pid():
    pid = int(_systemctl("show", "--property=MainPID", "--value", SOURCE_UNIT))
    if not pid:
        raise MigrationError("The managed local Spoolman service is not running.")
    return pid


def _owns_source(pid: int, source_stat) -> None:
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            opened = fd.stat()
        except FileNotFoundError:
            continue
        if os.path.samestat(source_stat, opened):
            return
    raise MigrationError("Could not verify that the running Spoolman uses the managed SQLite file.")


def _wait_http_identity(port: int, path: str, name: str) -> None:
    for _ in range(20):
        try:
            result, _, _ = _download(port, path)
            if isinstance(result, dict) and result.get("name") == name:
                return
        except (OSError, ValueError, http.client.HTTPException, MigrationError):
            pass
        time.sleep(1)
    raise MigrationError(f"{name} did not pass its health check on port {port}.")


def _wait_native() -> None:
    _wait_http_identity(7913, "/api/v1/info", "Spoolwarden inventory")


def _wait_takeover() -> None:
    _wait_http_identity(takeover.PORT, takeover.READY, takeover.NAME)


def converted_config(raw: dict) -> dict:
    """The settings of a Spoolman Hub as a native Hub's: native backend, no Spoolman module, both URL keys 7913, no
    listener setting. Pure; used on the settings inside a Spoolman backup."""
    result = _candidate(raw, raw)
    result.pop("native_moonraker", None)
    return result


def _candidate(raw: dict, cfg: dict) -> dict:
    state = modules.module_map(modules.enabled(cfg) - {"spoolman"}, raw)
    result = {**raw, "modules": state, "inventory_backend": "native", "spoolman_url": NATIVE_URL}
    result["inventory_url"] = NATIVE_URL
    modules.validate({**cfg, **result})
    return result


# ---------------------------------------------------------------- normalizing records, as Spoolman's API shows them


def _strip(record):
    """A record without the values neither importer carries, nested ones too."""
    out = {k: (_strip(v) if k in ("filament", "vendor") and isinstance(v, dict) else v)
           for k, v in record.items() if k not in DERIVED}
    return out


def _field_def(entity: str, d: dict) -> dict:
    out = {key: d.get(key) for key in FIELD_KEYS}
    out["entity_type"] = entity
    return out


def _fields_from_settings(settings: dict) -> list:
    """Field definitions out of the `extra_fields_<entity>` settings (how v0.27.0 stores them)."""
    out = []
    for entity in FIELD_ENTITIES:
        text = settings.get("extra_fields_" + entity)
        if text is None:
            continue
        try:
            defs = json.loads(text)
        except ValueError:
            raise MigrationError("The source's field definitions cannot be read.") from None
        if not isinstance(defs, list) or any(not isinstance(d, dict) for d in defs):
            raise MigrationError("The source's field definitions cannot be read.")
        out.extend(_field_def(entity, d) for d in defs)
    return out


def _plain_settings(settings: dict) -> dict:
    return {k: v for k, v in sorted(settings.items()) if not k.startswith("extra_fields_")}


def _nfc(record: dict) -> str | None:
    from . import tags

    raw = tags.stored(record)
    if raw is None:
        return None
    try:
        return tags.normalize_uid(raw)
    except ValueError:
        return raw.strip().lower()


def _anomalies(spools: list) -> Anomalies:
    """What the first native write changes (F26): missing initial weights, used above initial, a tag on two spools."""
    null_initial, over, by_tag = [], [], {}
    for s in spools:
        initial, used = s.get("initial_weight"), s.get("used_weight")
        if initial is None:
            null_initial.append(s["id"])
        elif type(used) in (int, float) and used > initial:
            over.append(s["id"])
        if not s.get("archived"):
            tag = _nfc(s)
            if tag is not None:
                by_tag.setdefault(tag, []).append(s["id"])
    shared = tuple(tuple(ids) for _, ids in sorted(by_tag.items()) if len(ids) > 1)
    return Anomalies(tuple(null_initial), tuple(over), shared)


# ---------------------------------------------------------------- the API source (cases B-D)


CGNAT = ipaddress.ip_network("100.64.0.0/10")  # the shared address range VPN overlays such as Tailscale use; plain http is accepted there as on a private network


def _private_host(host: str) -> bool:
    try:
        addrs = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addrs = {ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
        except OSError:
            return False
    return bool(addrs) and all(a.is_private or a.is_loopback or a.is_link_local or a in CGNAT for a in addrs)


# The networks the console's own process may reach: the `IPAddressAllow` entries of the Hub service unit, as
# written there (a test reads both). The kernel filter answers an address outside them with a timeout, not an error, so the
# console classifies an address itself before it probes.
CONSOLE_REACH = ("localhost", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fe80::/10", "fc00::/7", "160.79.104.0/21",
                 "2607:6bc0::/48")
_REACH_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128") + CONSOLE_REACH[1:])  # `localhost` spelled out


def console_can_reach(url: str) -> bool:
    """True when every address of `url`'s host lies in CONSOLE_REACH, or the host cannot be resolved here (the probe then says
    "could not be reached"). False means the kernel filter of the console's process would refuse it."""
    host = split_source(url)[0].hostname
    try:
        addrs = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addrs = {ipaddress.ip_address(a[4][0].split("%")[0]) for a in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
        except OSError:
            return True
    return all(any(a in net for net in _REACH_NETWORKS if a.version == net.version) for a in addrs)


def plain_http_allowed(url: str) -> bool:
    """True when `url` may be read over plain http (a private, loopback, link-local or overlay address) or is https."""
    parts = split_source(url)[0]
    return parts.scheme == "https" or _private_host(parts.hostname)


class _Origin:
    """A Spoolman address read over GET only: no redirects, no proxy, certificate checked or pinned by fingerprint."""

    def __init__(self, url: str, trust: str | None):
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment
                or parts.username is not None or parts.password is not None):
            raise MigrationError("Give the Spoolman address as http://host:port or https://host:port.")
        self.https = parts.scheme == "https"
        self.host = parts.hostname
        self.port = parts.port or (443 if self.https else 80)
        self.base = parts.path.rstrip("/")
        self.url = f"{parts.scheme}://{parts.netloc}{self.base}"
        self.trust = trust.lower() if trust else None
        self.cert: str | None = None  # fingerprint of the certificate that answered, when https
        if not self.https and not _private_host(self.host):
            raise MigrationError("Plain http is accepted only for addresses on a private network. "
                                 "Use https for this address.")
        if self.trust is not None and (len(self.trust) != 64 or not set(self.trust) <= HEX64):
            raise MigrationError("The certificate fingerprint must be 64 hexadecimal characters.")

    def _connection(self):
        if not self.https:
            return http.client.HTTPConnection(self.host, self.port, timeout=15)
        if self.trust is not None:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        else:
            ctx = ssl.create_default_context()
        return http.client.HTTPSConnection(self.host, self.port, timeout=15, context=ctx)

    def fingerprint(self) -> str:
        """SHA-256 of the certificate presented, read without trusting it (to show the owner)."""
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((self.host, self.port), timeout=15) as raw, \
                ctx.wrap_socket(raw, server_hostname=self.host) as tls:
            return hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()

    def get(self, path: str) -> tuple[object, str | None, int]:
        try:
            with closing(self._connection()) as conn:
                conn.request("GET", self.base + path, headers={"Accept": "application/json"})
                if self.https:
                    seen = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
                    if self.trust is not None and not hmac.compare_digest(seen, self.trust):
                        raise MigrationError("The source's certificate changed since you confirmed it. Nothing was imported.")
                    self.cert = seen if self.trust is not None else None
                response = conn.getresponse()
                if response.status != 200:
                    raise MigrationError("The Spoolman address did not return a successful read.")
                data = response.read(MAX_PAGE_BYTES + 1)
                if len(data) > MAX_PAGE_BYTES:
                    raise MigrationError("A Spoolman page is too large to import.")
                return json.loads(data), response.getheader("X-Total-Count"), len(data)
        except ssl.SSLCertVerificationError:
            try:
                seen = self.fingerprint()
            except (OSError, ssl.SSLError):
                seen = "unknown"
            raise MigrationError(
                "The source's certificate is not trusted; confirm its fingerprint first (SHA-256): "
                f"{seen}") from None
        except PermissionError:
            raise OutsideNetwork("The Spoolman address is outside the networks this process may reach.") from None
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise MigrationError(f"The Spoolman address could not be read ({type(exc).__name__}).") from None


def _read_extras(get) -> tuple[list, dict]:
    """The field definitions and the plain settings through `get(path) -> (data, total header, length)`, for the address
    source and the managed one alike. A wrong shape is a refusal (the preflight reads them the same way: `read_extras`)."""
    fields = []
    for entity in FIELD_ENTITIES:
        defs, _, _ = get(f"/api/v1/field/{entity}")
        if not isinstance(defs, list) or any(not isinstance(d, dict) for d in defs):
            raise MigrationError("The source's field definitions cannot be read.")
        fields.extend(_field_def(entity, d) for d in defs)
    listing, _, _ = get("/api/v1/setting/")
    if not isinstance(listing, dict):
        raise MigrationError("The source's settings cannot be read.")
    settings = {k: v["value"] for k, v in listing.items()
                if isinstance(v, dict) and v.get("is_set") and isinstance(v.get("value"), str)}
    return fields, settings


def _read_api(origin: _Origin) -> dict:
    """One full read of a Spoolman API: records, field definitions and settings."""
    data = _capture(origin.get)
    fields, settings = _read_extras(origin.get)
    return {"vendors": [_strip(r) for r in data["vendors"]], "filaments": [_strip(r) for r in data["filaments"]],
            "spools": [_strip(r) for r in data["spools"]], "fields": fields, "settings": _plain_settings(settings)}


def _digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _difference(first: dict, second: dict) -> str | None:
    """What changed between two reads (counts, highest ids, contents), or None when they are identical."""
    notes = []
    for kind in ("vendors", "filaments", "spools"):
        a, b = first[kind], second[kind]
        if len(a) != len(b):
            notes.append(f"{kind}: {len(a)} then {len(b)}")
        elif (a[-1]["id"] if a else 0) != (b[-1]["id"] if b else 0):
            notes.append(f"{kind}: highest id {a[-1]['id']} then {b[-1]['id']}")
    if not notes and _digest(first) != _digest(second):
        notes.append("records, fields or settings changed")
    return "; ".join(notes) or None


def _version_of(info: object) -> str:
    version = info.get("version") if isinstance(info, dict) else None
    if not isinstance(version, str):
        raise MigrationError("That address did not answer like a Spoolman.")
    if str(info.get("name", "")).startswith("Spoolwarden"):
        raise MigrationError("That address is this Hub's own inventory, not a Spoolman.")
    if version not in SUPPORTED_VERSIONS:
        raise MigrationError(f"Spoolman {version} is not supported. Supported: {', '.join(SUPPORTED_VERSIONS)}.")
    return version


@dataclass(frozen=True)
class SourceProbe:
    url: str  # the address, normalised
    tls: bool  # the address is https
    cert_sha256: str | None  # SHA-256 (lower-case hex) of the leaf certificate, None without TLS
    trusted: bool  # the system trust store accepts the certificate (true for plain http)
    subject: str | None  # the certificate's subject, when it could be read
    not_after: str | None  # ISO time the certificate ends, when it could be read
    version: str | None  # the source's `/api/v1/info` version when it answered


def _cert_details(der: bytes) -> tuple[str | None, str | None]:
    """Subject and end time of a DER certificate, (None, None) where they cannot be read."""
    try:
        from cryptography import x509
        cert = x509.load_der_x509_certificate(der)
        end = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after.replace(tzinfo=timezone.utc)
        return cert.subject.rfc4514_string() or None, end.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:  # noqa: BLE001 - the subject is a courtesy
        return None, None


def _is_own_host(host: str) -> bool:
    """`host` is localhost or resolves to one of this Hub's own addresses (loopback or an interface address)."""
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    from . import pairing
    try:
        literal = ipaddress.ip_address(host)
        wanted = {literal}
    except ValueError:
        try:
            wanted = {ipaddress.ip_address(a[4][0].split("%")[0]) for a in socket.getaddrinfo(host, None)}
        except (OSError, ValueError, UnicodeError):
            return False
    own = {ipaddress.ip_address(a.split("%")[0]) for a in pairing._candidate_ips()}
    return bool(wanted & own) or any(a.is_loopback for a in wanted)


def split_source(url: str) -> tuple:
    """`(parts, tls, port, base, normalized address)` of a source address; ValueError for a malformed address or a
    scheme other than http and https. Reads no network, so the page helper (no network of its own) can check it."""
    if not isinstance(url, str):
        raise ValueError("Give the Spoolman address as http://host:port or https://host:port.")
    parts = urlsplit(url.strip())
    try:
        port = parts.port
    except ValueError:
        raise ValueError("The address has a bad port.") from None
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment
            or parts.username is not None or parts.password is not None):
        raise ValueError("Give the Spoolman address as http://host:port or https://host:port.")
    tls = parts.scheme == "https"
    port = port or (443 if tls else 80)
    base = parts.path.rstrip("/")
    return parts, tls, port, base, f"{parts.scheme}://{parts.netloc}{base}"


def probe_source(url: str, *, timeout: float = 10) -> SourceProbe:
    """Read a source's address and certificate and change nothing. ValueError for a malformed address or a scheme
    other than http and https; MigrationError when it is this Hub's own listener or cannot be reached."""
    parts, tls, port, base, norm = split_source(url)
    if port == 7912 and _is_own_host(parts.hostname) and config.load().get("inventory_backend") == "native":
        raise MigrationError("That address is this Hub's own inventory listener, not a source.")
    fingerprint = subject = not_after = None
    trusted = True
    try:
        if tls:
            plain = ssl.create_default_context()
            for ctx, trusted in ((plain, True), (_unverified(), False)):
                try:
                    with socket.create_connection((parts.hostname, port), timeout=timeout) as raw, \
                            ctx.wrap_socket(raw, server_hostname=parts.hostname) as tls_sock:
                        der = tls_sock.getpeercert(binary_form=True)
                    break
                except ssl.SSLCertVerificationError:
                    continue
            fingerprint = hashlib.sha256(der).hexdigest()
            subject, not_after = _cert_details(der)
    except PermissionError:
        raise OutsideNetwork("The Spoolman address is outside the networks this process may reach.") from None
    except (OSError, ssl.SSLError, UnboundLocalError) as exc:
        raise MigrationError(f"The Spoolman address could not be reached ({type(exc).__name__}).") from None
    version = None
    try:
        origin = _Origin.__new__(_Origin)
        origin.https, origin.host, origin.port, origin.base = tls, parts.hostname, port, base
        origin.url, origin.trust, origin.cert = norm, (fingerprint if not trusted else None), None
        info, _, _ = origin.get("/api/v1/info")
        version = info.get("version") if isinstance(info, dict) and isinstance(info.get("version"), str) else None
    except OutsideNetwork:
        raise
    except MigrationError:
        version = None
    if not tls and version is None:
        raise MigrationError("The Spoolman address could not be reached.")
    return SourceProbe(norm, tls, fingerprint, trusted, subject, not_after, version)


def _unverified() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def check_trust(url: str, trust_cert: str | None) -> None:
    """The self-signed rule, before anything is read: a certificate the system does not trust needs the fingerprint the
    owner confirmed, and a confirmed fingerprint must match what the source presents now. MigrationError otherwise."""
    try:
        probe = probe_source(url)
    except ValueError as exc:
        raise MigrationError(str(exc)) from None
    if not probe.tls:
        return
    want = trust_cert.lower() if trust_cert else None
    if want is not None and want != probe.cert_sha256:
        raise MigrationError("the source's certificate changed since you confirmed it")
    if want is None and not probe.trusted:
        raise MigrationError("the source's certificate is not trusted; confirm its fingerprint first "
                             f"(SHA-256): {probe.cert_sha256}")


def _capture_url(url: str, answers: Answers) -> Snapshot:
    origin = _Origin(url, answers.trust_cert)
    info, _, _ = origin.get("/api/v1/info")
    version = _version_of(info)
    first = _read_api(origin)
    _sleep(DIFF_WAIT)
    second = _read_api(origin)
    difference = _difference(first, second)
    if difference is not None and not answers.import_anyway:
        raise MigrationError(f"The source changed between two reads ({difference}). Stop everything that writes "
                             "to it and try again, or choose 'Import anyway' to use the second read.")
    return Snapshot(second["vendors"], second["filaments"], second["spools"], second["fields"], second["settings"],
                    SourceIdentity("url", origin.url, version, origin.cert, None), difference)


_sleep = time.sleep  # the pause between the two reads; tests replace it


# ---------------------------------------------------------------- the file source (cases A/B with a file, G)


def _iso(stamp: str | None) -> str | None:
    """`2026-12-08 02:06:24.000000` as the API shows it: `2026-12-08T02:06:24Z` (microseconds kept when not zero)."""
    if stamp is None:
        return None
    text = str(stamp).replace(" ", "T")
    if "." in text:
        head, frac = text.split(".", 1)
        frac = frac.rstrip("0")
        text = head + ("." + frac if frac else "")
    return text if text.endswith("Z") else text + "Z"


def _put(out: dict, key: str, value) -> None:
    if value is not None:
        out[key] = value


def _extras(db, entity: str) -> dict:
    out: dict[int, dict] = {}
    for owner, key, value in db.execute(f"SELECT {entity}_id, key, value FROM {entity}_field ORDER BY {entity}_id, key"):
        out.setdefault(owner, {})[key] = value
    return out


def _check_schema(db) -> set:
    """The table names of a Spoolman v0.27.0 database; MigrationError for any other file."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not SPOOLMAN_TABLES <= tables:
        raise MigrationError("This file is not a Spoolman v0.27.0 database.")
    if [r[0] for r in db.execute("SELECT version_num FROM alembic_version")] != [ALEMBIC_REVISION]:
        raise MigrationError("This file is not a Spoolman v0.27.0 database.")
    return tables


def _color_hex(value) -> str | None:
    """A stored colour as the v0.27.0 API shows it: upper case, no leading `#`, 6 or 8 hex digits, else none."""
    if not value:
        return None
    clr = value.upper().removeprefix("#")
    return clr if len(clr) in (6, 8) and all(c in "0123456789ABCDEF" for c in clr) else None


def _multi_color_hexes(value) -> str | None:
    """A stored comma-separated colour list as the API shows it: each part cleaned, the list kept at 2 or more."""
    if not value:
        return None
    colors = [c for c in map(_color_hex, value.split(",")) if c is not None]
    return ",".join(colors) if len(colors) >= 2 else None


def _file_rows(db) -> dict:
    """Records, fields and settings of a v0.27.0 database, built as the API shows them (computed values included)."""
    tables = _check_schema(db)
    db.row_factory = sqlite3.Row
    extra = {e: _extras(db, e) for e in FIELD_ENTITIES}
    vendors, by_vendor = [], {}
    for r in db.execute("SELECT * FROM vendor ORDER BY id"):
        v = {"id": r["id"], "registered": _iso(r["registered"]), "name": r["name"]}
        for key in ("comment", "empty_spool_weight", "external_id"):
            _put(v, key, r[key])
        v["extra"] = extra["vendor"].get(r["id"], {})
        vendors.append(v)
        by_vendor[r["id"]] = v
    filaments, by_filament = [], {}
    for r in db.execute("SELECT * FROM filament ORDER BY id"):
        f = {"id": r["id"], "registered": _iso(r["registered"])}
        if r["vendor_id"] is not None:
            f["vendor"] = by_vendor[r["vendor_id"]]
        for key in ("name", "material", "price", "density", "diameter", "weight", "spool_weight", "article_number",
                    "comment", "settings_extruder_temp", "settings_bed_temp", "external_id", "multi_color_direction"):
            _put(f, key, r[key])
        _put(f, "color_hex", _color_hex(r["color_hex"]))
        _put(f, "multi_color_hexes", _multi_color_hexes(r["multi_color_hexes"]))
        f["extra"] = extra["filament"].get(r["id"], {})
        filaments.append(f)
        by_filament[r["id"]] = f
    spools = []
    for r in db.execute("SELECT * FROM spool ORDER BY id"):
        fil = by_filament[r["filament_id"]]
        s = {"id": r["id"], "registered": _iso(r["registered"]), "filament": fil}
        _put(s, "first_used", _iso(r["first_used"]))
        _put(s, "last_used", _iso(r["last_used"]))
        # As the v0.27.0 API shows a row: the stored weights as they are (NULL stays absent, so F26 lists it), and the
        # remaining weight from the spool's initial weight, else the filament's, never below zero.
        _put(s, "initial_weight", r["initial_weight"])
        _put(s, "spool_weight", r["spool_weight"])
        s["used_weight"] = r["used_weight"]
        base = r["initial_weight"] if r["initial_weight"] is not None else fil.get("weight")
        if base is not None:
            s["remaining_weight"] = max(base - r["used_weight"], 0)
        for key in ("location", "lot_nr", "comment", "price"):
            _put(s, key, r[key])
        s["archived"] = bool(r["archived"])
        s["extra"] = extra["spool"].get(r["id"], {})
        spools.append(s)
    settings = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM setting ORDER BY key")}
    return {"vendors": [_strip(v) for v in vendors], "filaments": [_strip(f) for f in filaments],
            "spools": [_strip(s) for s in spools], "fields": _fields_from_settings(settings),
            "settings": _plain_settings(settings), "tags": db.execute("SELECT count(*) FROM tag").fetchone()[0]
            if "tag" in tables else 0}


def _writer_holds(path: Path) -> bool:
    """True when another process holds a write lock on the file (SQLite's POSIX locks); False where fcntl is absent."""
    try:
        import fcntl
    except ImportError:
        return False
    try:
        with open(path, "rb") as fh:
            try:
                fcntl.lockf(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.lockf(fh, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


WAL_ALONE_NOTE = ("The file is in WAL mode and came without its -wal and -shm files. If Spoolman was running when it "
                  "was copied, its newest changes may be missing; stop Spoolman and copy the file again, or use "
                  "its backup.")  # report note for such a file (English on every interface, like the other notes)


def _wal_alone(path: Path, beside: bool = True) -> bool:
    """True when the file's header says WAL mode and neither a -wal nor a -shm file lies beside it (`beside` False:
    the header alone decides, for a pinned file whose neighbours the Hub user could have put there)."""
    try:
        fd = bio.open_read(path)   # no link followed, no wait on a FIFO; the header is read on this descriptor
        try:
            if not stat.S_ISREG(bio.fstat(fd).st_mode):
                return False
            head = os.read(fd, 20)
        finally:
            bio.close(fd)
    except OSError:
        return False
    return (head[:16] == b"SQLite format 3\0" and len(head) == 20 and head[18] == 2
            and not (beside and any(path.with_name(path.name + suffix).is_file() for suffix in ("-wal", "-shm"))))


def _flatten(db, scratch: Path, into: Path) -> None:
    """Write what `db` reads (the -wal included) as one self-contained rollback-journal file `into` (new, mode 0600),
    so a -wal put beside the pin later is never read."""
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, into)  # before the scratch copy and the flattened file
    flat = scratch / "flat.db"
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, flat)
    with closing(sqlite3.connect(flat)) as out:
        db.backup(out)
        out.execute("PRAGMA journal_mode=DELETE")
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, flat)
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, into)
    with flat.open("rb") as fin, bio.create_excl(into) as fout:
        shutil.copyfileobj(fin, fout)


def read_database_file(path: Path, scratch: Path, *, rows: bool = True, into: Path | None = None,
                       sidecars: bool = True) -> tuple[dict | None, str]:
    """Read a Spoolman database file through a private copy (with any -wal/-shm beside it unless `sidecars` is False,
    for a pinned file); returns (rows, sha256), rows None when only the schema is asked for. The source is only read.
    Refuses while a writer holds it. With `into`, the file as read is also written there as one self-contained file
    (a later read needs no sidecar)."""
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, path)
    if not path.is_file():
        raise MigrationError("The Spoolman file is not there.")
    if _writer_holds(path):
        raise MigrationError("A program is writing to that Spoolman file. Stop it, or upload a copy.")
    copy = scratch / "spoolman.db"
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, copy)
    for suffix in ("", "-wal", "-shm") if sidecars else ("",):
        src = path.with_name(path.name + suffix)
        if src.is_file():
            shutil.copyfile(src, scratch / ("spoolman.db" + suffix))
    sha = _sha_file(path)
    try:
        datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, copy)
        with closing(sqlite3.connect(f"file:{copy}?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise MigrationError("The Spoolman file is damaged.")
            if not rows:
                _check_schema(db)
                if into is not None:
                    _flatten(db, scratch, into)
                return None, sha
            return _file_rows(db), sha
    except sqlite3.Error:
        raise MigrationError("This file is not a Spoolman v0.27.0 database.") from None


def check_file(path: Path, into: Path | None = None) -> str:
    """The SHA-256 of a Spoolman v0.27.0 database file, MigrationError when it is not one. With `into`, the checked
    content (the -wal merged in) is also written there as one self-contained file."""
    root = config.paths().backups   # the page helper's one writable place beside /etc: its sandbox makes /var/lib read-only
    bio.make_dirs(root, 0o700)
    folder = root / (SCRATCH_PREFIX + secrets.token_hex(6))
    folder.mkdir(mode=0o700)
    try:
        return read_database_file(path, folder, rows=False, into=into)[1]
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _capture_file(path: Path) -> Snapshot:
    datastore_mode.guard_store("I12", path)  # before the read folder and the copy
    pinned = Path(path).name == PENDING_FILE  # the pin lies where the Hub user can write: its neighbours are ignored
    folder = Path(_scratch_root()) / (SCRATCH_PREFIX + secrets.token_hex(6))
    folder.mkdir(mode=0o700)
    try:
        rows, sha = read_database_file(path, folder, sidecars=not pinned)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    notes = (f"{rows['tags']} tag rows in the file were not imported",) if rows["tags"] else ()
    if _wal_alone(Path(path), beside=not pinned):
        notes += (WAL_ALONE_NOTE,)
    return Snapshot(rows["vendors"], rows["filaments"], rows["spools"], rows["fields"], rows["settings"],
                    SourceIdentity("file", None, SUPPORTED_VERSIONS[0], None, sha), None, notes)


def _scratch_root() -> Path:
    return native_db().parent.parent


# ---------------------------------------------------------------- the managed local source, under the writer freeze


_FREEZE: list = []  # the open SQLite write gate of the managed Spoolman, released by `cutover` or `release_freeze`


def release_freeze() -> None:
    """Let the managed Spoolman's writers go again (a failed run calls this before restarting anything)."""
    while _FREEZE:
        try:
            _FREEZE.pop().close()
        except sqlite3.Error:
            pass


# The update already owns the transition lock outside both leases. Nested capture must not close its descriptor.
_CAPTURE_LOCK = ContextVar("inventory_capture_lock", default=None)


@contextmanager
def capture_transition():
    """Serialize the update and standalone managed captures with database transitions."""
    held = _CAPTURE_LOCK.get()
    if datastore_mode.windows() or (held is not None and held.fd >= 0):
        yield
        return
    with datastore_mode.transition_lock() as lock:
        token = _CAPTURE_LOCK.set(lock)
        try:
            yield
        finally:
            _CAPTURE_LOCK.reset(token)


@capture_transition()
def _capture_managed() -> Snapshot:
    cfg = config.load()
    if not eligible(cfg) or not SOURCE_MARKER.is_file():
        raise MigrationError("Automatic migration requires the Hub-managed local Spoolman service.")
    if _systemctl("is-enabled", SOURCE_UNIT) != "enabled":
        raise MigrationError("The managed Spoolman service must be enabled for automatic recovery.")
    source = backup.spoolman_db()
    datastore_mode.guard_store("I09", source)
    pin = _spoolman_pin(source)
    if pin is None or not stat.S_ISREG(pin.st_mode):
        raise MigrationError("The managed Spoolman SQLite file is unavailable.")
    klipper = {k: p for k, p in registry.load().items() if p.family == "klipper"}
    # Open the source through Spoolman before SQLite creates any journal sidecars.
    info, _, _ = _download(7912, "/api/v1/info")
    version = _version_of(info)
    if klipper:
        work_admission.refresh(klipper)
        work_admission.check_idle(klipper)
    # Admission and the API read can wait. Owning the lock does not authorize a migrating or sealed source.
    datastore_mode.guard_store("I09", source)
    gate = sqlite3.connect(source.as_uri() + "?mode=rw", uri=True, timeout=5)
    _FREEZE.append(gate)
    try:
        # A reserved SQLite lock blocks every writer, including direct LAN/API clients.
        # The existing API and online backup can still read the frozen committed state.
        gate.execute("BEGIN IMMEDIATE")
        datastore_mode.guard_store("I09", source)
        if not os.path.samestat(pin, source.stat(follow_symlinks=False)):
            raise MigrationError("The Spoolman SQLite file changed before migration.")
        pid = _source_pid()
        data = _capture()
        fields, settings = _read_extras(lambda path: _download(7912, path))
        if _source_pid() != pid:
            raise MigrationError("Spoolman restarted during the inventory capture.")
        _owns_source(pid, pin)
        datastore_mode.guard_store("I09", source)
        return Snapshot([_strip(r) for r in data["vendors"]], [_strip(r) for r in data["filaments"]],
                        [_strip(r) for r in data["spools"]], fields, _plain_settings(settings),
                        SourceIdentity("managed", SOURCE_URL, version, None, None), None)
    except BaseException:
        release_freeze()
        raise


def capture(source: Source, answers: Answers) -> Snapshot:
    """Read the source once (managed: under the writer freeze, kept until `cutover`; url: two reads compared;
    file: through a private copy). Never writes the source."""
    if source.kind == "managed":
        return _capture_managed()
    if source.kind == "url":
        if not source.url:
            raise MigrationError("Give the Spoolman address.")
        return _capture_url(source.url, answers)
    if source.kind == "file":
        if not source.url:
            raise MigrationError("Upload the Spoolman file first.")
        return _capture_file(Path(source.url))
    raise MigrationError("Unknown source.")


# ---------------------------------------------------------------- staging


def _service_ids() -> tuple[int, int]:
    import grp
    import pwd

    return pwd.getpwnam(USER).pw_uid, grp.getgrnam(USER).gr_gid


def prepare_native_folder() -> None:
    """Make the service user and its data folder (the user's, mode 0700) before the admission lock is taken in it: a
    lock made while the folder is absent or root's is root's, and the service could not take it (F-06). Idempotent."""
    datastore_mode.guard_store("I01", native_db())
    datastore_mode.guard_store("I02", meta_path())
    apply.execute([apply.Action("user", USER)])
    folder = native_db().parent
    if folder.is_symlink():
        raise MigrationError("The native data directory is a symbolic link.")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chown(folder, *_service_ids())
    os.chmod(folder, 0o700)


def meta_path() -> Path:
    """The meta file beside the native store."""
    return native_db().with_name(META_NAME)


def _meta():
    try:
        return importlib.import_module(__package__ + ".inventory_meta")
    except ImportError:
        raise MigrationError("This program has no field and settings store to import into.") from None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build(snapshot: Snapshot, folder: Path, *, own: bool = False) -> Staged:
    """Build and verify the store and the meta file of `snapshot` in the existing folder `folder`; the report says
    what was found. `own` gives both files to the inventory service user (root, staging for a cutover)."""
    rows = {"vendors": snapshot.vendors, "filaments": snapshot.filaments, "spools": snapshot.spools}
    datastore_mode.guard_store("I14", folder)  # before the store and the meta file are made in the staging folder
    store, meta = folder / "inventory.db", folder / META_NAME
    with closing(sqlite3.connect(store)) as db:
        db.execute("PRAGMA synchronous=EXTRA")  # an answered write survives a power cut
        import_inventory(db, **rows)
        verify_import(db, **rows)
        top = spool_reuse.highest_number()     # a deleted number that the Hub still names is not given out again
        if top:
            start_above(db, top)
    mod = _meta()
    mod.create(meta)
    with closing(mod.open_meta(meta, write=True)) as mdb:
        merge = mod.import_fields(mdb, snapshot.fields)
        result = mod.import_settings(mdb, snapshot.settings)
        mdb.commit()
    ids = _service_ids() if own else None
    for item in (store, meta):
        item.chmod(0o600)
        if ids is not None:
            os.chown(item, *ids)
        inventory_database.fsync_file(item)
    notes = list(snapshot.notes)
    if snapshot.identity.kind in ("managed", "url"):
        notes.append("An import through the API cannot see ids that were deleted at the top; they may be reused.")
    report = ImportReport(
        kind=snapshot.identity.kind, finished=_now_iso(), identity=snapshot.identity,
        counts=Counts(len(snapshot.vendors), len(snapshot.filaments), len(snapshot.spools)),
        fields=merge, settings=result, difference=snapshot.difference,
        anomalies=_anomalies(snapshot.spools), notes=tuple(notes))
    return Staged(folder, store, meta, report)


def stage(snapshot: Snapshot) -> Staged:
    """Build and verify store and meta file in `<native parent's parent>/.native-import-<token>/` on the target's
    filesystem. Links nothing to the target; the folder stays until the cutover renames the files out of it."""
    target = native_db()
    datastore_mode.guard_store("I01", target)
    datastore_mode.guard_store("I02", meta_path())
    parent = target.parent
    folder = parent.parent / (STAGE_PREFIX + secrets.token_hex(8))
    datastore_mode.guard_store("I14", folder)  # before the folder is made
    if parent.is_symlink():
        raise MigrationError("The native data directory is a symbolic link.")
    parent.mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700)
    try:
        if os.stat(folder).st_dev != os.stat(parent).st_dev:
            raise MigrationError("The staging folder and the native data folder are on different file systems. "
                                 "Nothing was changed.")
        return build(snapshot, folder, own=True)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


# ---------------------------------------------------------------- cleanup, aside stores, leases


def _dated(path: Path) -> Path:
    """`<name>.aside-<date>` beside `path`, with `-2`, `-3` when that name is taken."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    n, name = 1, f"{path.name}{ASIDE}{day}"
    while path.with_name(name).exists() or os.path.lexists(path.with_name(name)):
        n += 1
        name = f"{path.name}{ASIDE}{day}-{n}"
    return path.with_name(name)


def _store_files(target: Path) -> list[Path]:
    """The store, its journal sidecars and the meta file, those that exist."""
    names = [target.with_name(target.name + end) for end in ("", "-wal", "-shm", "-journal")] + [meta_path()]
    return [p for p in names if os.path.lexists(p)]


def _set_aside(target: Path) -> list[str]:
    """Rename the store, its sidecars and the meta file to dated aside names; one note per file moved."""
    notes = []
    stamp = _dated(target).name[len(target.name):]  # one date suffix for all of them
    for p in _store_files(target):
        dest = p.with_name(p.name + stamp)
        n = 1
        while os.path.lexists(dest):
            n += 1
            dest = p.with_name(p.name + stamp + f"-{n}")
        os.rename(p, dest)
        notes.append(f"Set aside {p.name} as {dest.name}.")
    return notes


@contextmanager
def leases(cfg: dict | None = None):
    """The exclusive leases every importing job holds: printer work and (when its folder exists) the inventory."""
    with ExitStack() as held:
        held.enter_context(work_admission.lease(work_admission.printer_lock(), exclusive=True))
        db = native_db()
        if db.parent.is_dir():
            held.enter_context(work_admission.lease(work_admission.inventory_lock(db), exclusive=True))
        yield


def _guard_staging_report(folder: Path) -> None:
    """A recursive removal touches both the staging folder and its independently sealed pending report."""
    datastore_mode.guard_store("I14", folder)
    datastore_mode.guard_store("I15", folder / PENDING_REPORT)


def cleanup_at_start(cfg: dict) -> list[str]:
    """2.5 rules 1 and 2, called under the job's leases: delete staging folders; set an uncommitted store aside."""
    notes = []
    target = native_db()
    datastore_mode.guard_store("I01", target)     # an uncommitted store may be set aside below
    datastore_mode.guard_store("I02", meta_path())
    for folder in sorted(target.parent.parent.glob(STAGE_PREFIX + "*")):
        if folder.name.endswith(datastore_mode.SEAL_SUFFIX) or folder.is_symlink() or not folder.is_dir():
            continue
        _guard_staging_report(folder)
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            notes.append(f"Removed the unfinished import folder {folder.name}.")
    if cfg.get("inventory_backend") != "native" and _store_files(target):
        if (_unit_says("is-enabled", NATIVE_UNIT) != "enabled"
                and _unit_says("is-active", NATIVE_UNIT) not in ("active", "activating")):
            notes += _set_aside(target)
    return notes


def sweep_import_scratch(min_age: float = SCRATCH_MIN_AGE) -> int:
    """Remove the import's own leftovers (a read folder `.import-read-*` in the backups folder or beside the Hub's data, the
    pin and request temp files and the CLI's `.part` in the backups folder) that are older than `min_age` seconds, because a
    killed helper or job never runs its `finally`. Names only: a backup, the pinned file and the pending request are never
    touched. The number removed."""
    backups = config.paths().backups
    places = [(backups, tuple(SCRATCH_FILES))]
    try:
        if _scratch_root() != backups:
            places.append((_scratch_root(), ()))        # the root CLI's file check reads its copy here (`_capture_file`)
    except (OSError, ValueError):
        pass
    gone = 0
    for folder, names in places:
        try:
            listed = [(e.name, e.is_dir(follow_symlinks=False), e.stat(follow_symlinks=False).st_mtime)
                      for e in os.scandir(folder)]
        except OSError:
            continue
        for name, is_dir, mtime in listed:
            if time.time() - mtime < min_age:
                continue
            if is_dir and name.startswith(SCRATCH_PREFIX):
                bio.rmtree(folder / name)
            elif name in names:
                bio.unlink(folder / name)
            else:
                continue
            gone += 1
    return gone


def remove_old_import_leftovers() -> None:
    """Delete the pinned file and request an earlier build left in the state folder (they now live in the backups
    folder; the page helper cannot write the state folder, so root removes them here, in the job or the command)."""
    for name in (PENDING_FILE, REQUEST_NAME):
        bio.unlink(config.paths().state / name)


def aside_stores() -> list[AsideStore]:
    """Set-aside stores and meta files, oldest first (names and sizes only)."""
    out = []
    folder = native_db().parent
    for kind, name in (("store", native_db().name), ("meta", META_NAME)):
        for p in folder.glob(name + ASIDE + "*"):
            try:
                size = p.lstat().st_size
            except OSError:
                continue
            out.append(AsideStore(p, kind, p.name[len(name) + len(ASIDE):][:10], size))
    return sorted(out, key=lambda a: (a.date, a.path.name))


def failed_usage(since: datetime | None = None) -> list[FailedUsage]:
    """Usage entries whose write did not happen, newest first (F48). A print reported again counts for none, so it is
    left out, unless the owner said its grams did not come off and the spool is gone."""
    return _usage_with(lambda e: e.get("error") in FAILED_CODES and (e.get("why") != "print_repeated"
                                                                    or e["error"] == "spool_changed"), since)


def open_usage(since: datetime | None = None) -> list[FailedUsage]:
    """Usage entries whose deduction is not confirmed: it waits for the owner's answer or goes out later."""
    return _usage_with(lambda e: e.get("error") == OPEN_CODE, since)


def _usage_with(wanted: Callable[[dict], bool], since: datetime | None) -> list[FailedUsage]:
    """The usage entries of the last 14 days (or from `since`) that `wanted` picks and that were not undone."""
    from .bridge import usage

    days = 14.0 if since is None else max(0.0, (datetime.now(timezone.utc) - since).total_seconds() / 86400)
    out = []
    for key, printer in registry.peek().items():
        try:
            rows = usage.entries(key, days)
        except usage.UsageError:
            continue
        for e in rows:
            if wanted(e) and not e.get("undone"):
                out.append(FailedUsage(str(e.get("job") or ""), printer.name, e.get("grams"), str(e.get("at") or "")))
    return sorted(out, key=lambda f: f.at, reverse=True)


# ---------------------------------------------------------------- cutover


def _check_target(target: Path) -> None:
    if target.parent.is_symlink() or any(os.path.lexists(str(target) + end)
                                         for end in ("", "-wal", "-shm", "-journal")):
        raise MigrationError("Native inventory data already exists. Preserve and reconcile it before trying again.")
    if _systemctl("show", "--property=ActiveState", "--value", NATIVE_UNIT) not in ("inactive", "failed"):
        raise MigrationError("Stop the existing native inventory service before migrating.")


def _check_free(target: Path) -> None:
    if any(os.path.lexists(p) for p in (*[str(target) + e for e in ("", "-wal", "-shm", "-journal")], meta_path())):
        raise MigrationError("Native inventory data already exists. Preserve and reconcile it before trying again.")


def _rename_in(staged: Staged, target: Path, moved: list[Path]) -> None:
    """Meta first, then the store, into the native folder (same filesystem, so each is atomic). Each file is appended to
    the caller's `moved` as it goes, so a failure half-way still tells the caller what to put back."""
    os.rename(staged.meta, meta_path())
    moved.append(meta_path())
    os.rename(staged.store, target)
    moved.append(target)
    inventory_database.fsync_folder(target.parent)


def _revert(raw: dict, candidate: dict, units: list[str], *, saved: bool, moved: list[Path], stopped: bool, source_stopped: bool,
            reenable_source: bool) -> None:
    """Back to the old config, the new store set aside, and (when asked) the old writer running."""
    if saved:
        config.put_back(candidate, raw)
    if moved:
        _set_aside(native_db())
    if source_stopped and reenable_source:
        _systemctl("enable", SOURCE_UNIT)
        _start("start", SOURCE_UNIT)
    if stopped:
        _start("start", *units)
    try:
        inventory_access.revoke(config.paths().etc)     # the unit this run installed is off again (D657)
    except (OSError, ValueError) as exc:    # everything else is back: not a failed recovery
        print(f"warning: the inventory service's access to the settings folder was not taken back ({exc}); "
              "`sudo spoolwarden modules apply` sets it.", flush=True)


def _start(*args: str) -> bool:
    """_systemctl of a start where nothing waits on the result: one that is still starting is said, and False."""
    try:
        _systemctl(*args)
    except StillStarting as exc:
        print(exc, flush=True)
        return False
    return True


def _require_no_slot_rename() -> None:
    try:
        registry.require_no_slot_rename()
    except registry.RenameBlocked as exc:
        raise MigrationError(str(exc)) from None


def cutover(staged: Staged, raw: dict, candidate: dict, *, units: list[str], policy: takeover.Policy | None,
            step, reenable_source: bool = True) -> None:
    """2.5 steps 2-4: install the units (not enabled), stop the Hub units, disable the managed Spoolman, rename the
    meta file and then the store in, `config.save(candidate)` (the commit), and write the import report. Before the
    save it reverts (old config, new files aside, the managed Spoolman enabled and started again unless
    `reenable_source` is False) and raises MigrationError; after it, it never reverts."""
    target = native_db()
    datastore_mode.guard_store("I01", target)
    datastore_mode.guard_store("I02", meta_path())
    datastore_mode.guard_store("I14", staged.folder)
    datastore_mode.guard_store("I15", staged.folder / PENDING_REPORT)
    datastore_mode.guard_store("I16", report_path())
    managed = staged.report.kind == "managed"
    step("Installing the native service")
    actions = [apply.Action("user", USER), apply.Action("install_unit", NATIVE_UNIT)]
    if policy is not None:
        actions += policy.install_actions()
    moved: list[Path] = []
    stopped = source_stopped = saved = False
    try:
        _require_no_slot_rename()
        apply.execute([*actions, apply.Action("daemon_reload")])
        if config.load_raw() != raw:
            raise MigrationError("Hub settings changed during migration. No cutover was made.")
        step("Switching the Hub to native inventory")
        klipper = {k: p for k, p in registry.load().items() if p.family == "klipper"}
        if policy is not None and klipper:
            work_admission.refresh(klipper)
            work_admission.check_idle(klipper)
        stopped = True
        _systemctl("stop", *units)
        if managed:
            source_stopped = True
            _systemctl("disable", "--now", SOURCE_UNIT)
        release_freeze()
        parent_ok = target.parent
        parent_ok.mkdir(mode=0o700, exist_ok=True)
        uid, gid = _service_ids()
        os.chown(parent_ok, uid, gid)
        os.chmod(parent_ok, 0o700)
        _check_free(target)
        # kept in the staging folder until the report is written: a cut after the save still finds it (`write_missing_report`)
        bio.write_file(staged.folder / PENDING_REPORT, staged.report.to_xml(), 0o600, owner_root=True)
        _rename_in(staged, target, moved)
        saved = True  # config.save can change JSON before failing to write XML.
        config.save_changes(raw, candidate)     # the settings may have changed while the units stopped
    except Exception as exc:
        release_freeze()
        try:
            _revert(raw, candidate, units, saved=saved, moved=moved, stopped=stopped,
                    source_stopped=source_stopped, reenable_source=reenable_source)
        except (OSError, ValueError, subprocess.SubprocessError, MigrationError) as bad:
            raise MigrationError("Automatic recovery did not finish. Keep inventory clients paused and "
                                 "check which backend is selected before starting services.") from bad
        shutil.rmtree(staged.folder, ignore_errors=True)
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError(f"The cutover did not finish ({type(exc).__name__}); nothing was changed.") from exc
    try:
        _write_report(dataclasses.replace(staged.report, finished=_now_iso(), printers_pending=_printers_pending(candidate)))
    except (OSError, ValueError):
        return  # a courtesy after the commit: the staging folder stays with the pending report, `write_missing_report` finishes it
    shutil.rmtree(staged.folder, ignore_errors=True)


def write_missing_report() -> bool:
    """After the commit: when the settings are native and a cut left the staging folder of the cutover with its pending
    report, write the import report (unless one exists) and remove the folder. True when a report was written. A cut
    between the save and the report write is the only way here; nothing else is changed."""
    from .inventory_backends import names_spoolman

    if names_spoolman(config.load_raw()):
        return False
    wrote = False
    for folder in sorted(native_db().parent.parent.glob(STAGE_PREFIX + "*")):
        if folder.name.endswith(datastore_mode.SEAL_SUFFIX) or folder.is_symlink() or not folder.is_dir():
            continue
        _guard_staging_report(folder)
        pending = folder / PENDING_REPORT
        if not pending.exists():
            continue
        datastore_mode.guard_store("I16", report_path())
        try:
            if not report_path().exists() or pending.stat().st_mtime > report_path().stat().st_mtime:  # a newer run's report wins
                with os.fdopen(_open_root_file(pending, "pending import report"), "rb") as fh:
                    report = ImportReport.from_xml(fh.read())
                _write_report(dataclasses.replace(report, finished=_now_iso(), printers_pending=_printers_pending(config.load())))
                wrote = True
        except (OSError, ValueError, MigrationError):
            continue  # the folder stays; the next apply or finish tries again
        _guard_staging_report(folder)
        shutil.rmtree(folder, ignore_errors=True)
    return wrote


def finish(raw: dict, units: list[str], policy: takeover.Policy | None, step, *, reenable_source: bool = False) -> None:
    """2.5 step 5: enable and start native, check it, bring the listener up, start the Hub units. A failure before
    native answers is reverted (config back, store aside); after that it never is, and names the repair."""
    candidate = config.load_raw()       # as the cutover committed them: a revert takes back only what differs from `raw`
    answered = starting = False
    try:
        step("Checking the native service")
        starting = not _start("enable", "--now", NATIVE_UNIT)
        _wait_native()
        answered = True
    except Exception as exc:
        if starting:        # not a failed health check: it has not had its turn yet, so nothing is reverted
            _start("start", *units)
            print("Native inventory is selected. When it runs, finish with: sudo spoolwarden modules apply", flush=True)
            return
        try:
            _systemctl("disable", "--now", NATIVE_UNIT)
            _revert(raw, candidate, units, saved=True, moved=_store_files(native_db()), stopped=True, source_stopped=True,
                    reenable_source=reenable_source)
        except (OSError, ValueError, subprocess.SubprocessError, MigrationError) as bad:
            raise MigrationError("Automatic recovery did not finish. Keep inventory clients paused and "
                                 "check which backend is selected before starting services.") from bad
        print("The Hub still names Spoolman. The new store was set aside.", flush=True)
        raise MigrationError("The native inventory did not pass its health check; the change was reverted.") from exc
    try:
        if policy is not None:
            takeover.require_port_owner()
            _systemctl("restart", takeover.UNIT)       # restart, not start: a unit that runs from before an update has no secret of this start
            _wait_takeover()
            takeover.require_port_owner(serving=True)      # the answer alone does not say who gave it
            _systemctl("enable", takeover.UNIT)
            apply.execute([policy.policy_action(armed=True)])
    except StillStarting as exc:
        print(f"{exc}. When it runs, finish with: sudo spoolwarden modules apply", flush=True)
    except Exception as exc:
        why = str(exc) if isinstance(exc, takeover.TakeoverError) else takeover.port_taken() if policy is not None else ""
        raise MigrationError("Native inventory was selected, but activation did not finish. "
                             f"{why + ' ' if why else ''}Finish with: sudo spoolwarden modules apply") from None
    finally:
        if answered:
            _start("start", *units)


# ---------------------------------------------------------------- the report and the pending request


def request_path() -> Path:
    """The pending job request (root 0600), in the root-only backups folder: the page helper may write only there and
    in the settings folder, and the job unit that reads it can reach both."""
    return config.paths().backups / REQUEST_NAME


def report_path() -> Path:
    return config.paths().state / REPORT_NAME


def inventory_file_path() -> Path:
    """Where the uploaded Spoolman file waits (root-owned, in the root-only backups folder like a restore's upload)."""
    return config.paths().backups / PENDING_FILE


def _write_report(report: ImportReport) -> None:
    datastore_mode.guard_store("I16", report_path())
    bio.write_file(report_path(), report.to_xml(), 0o644, owner_root=True)


def read_report(path: Path | None = None) -> ImportReport | None:
    """The newest import report, None when there is none; ValueError on a malformed one. Any user."""
    try:
        data = (path or report_path()).read_bytes()
    except FileNotFoundError:
        return None
    return ImportReport.from_xml(data)


def write_request(kind: str, **values) -> None:
    """The helper's pending job request (root 0600): `kind` is the job name, values are text or a list of ids."""
    root = bio.Element("request", job=kind)
    for key, value in values.items():
        if isinstance(value, (list, tuple)):
            for item in value:
                bio.SubElement(root, key, id=str(item))
        elif value is not None:
            root.set(key, "true" if value is True else "false" if value is False else str(value))
    bio.write_file(request_path(), bio.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n", 0o600,
                   owner_root=True)


ROOT_UID = 0  # the owner a request or a pinned file written by root must have (tests set it to their own user)


def _open_root_file(path: Path, what: str) -> int:
    """A read descriptor of `path`, opened without following a link, refused unless it is a regular file owned by root
    that group and others cannot write: the Hub user shares the folder, so a file it put there is not trusted."""
    try:
        fd = bio.open_read(path)
    except FileNotFoundError:
        raise
    except OSError:
        raise MigrationError(f"The {what} is a link or not a plain file, so it was not used.") from None
    info = bio.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
        bio.close(fd)
        raise MigrationError(f"The {what} is not owned by root alone, so it was not used.")
    return fd


def read_request(*, keep: bool = False) -> dict:
    """The pending request, deleted as it is read (unless `keep`); refused unless root wrote it (`_open_root_file`)."""
    try:
        fd = _open_root_file(request_path(), "request")
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(64 * 1024)
    except FileNotFoundError:
        raise MigrationError("There is no request waiting.") from None
    finally:
        if not keep:
            bio.unlink(request_path())
    try:
        root = bio.parse_xml(data)
    except Exception:  # noqa: BLE001
        raise MigrationError("The request cannot be read.") from None
    out = dict(root.attrib)
    out["printers"] = [e.get("id") for e in root.iterfind("printers")]
    return out


FOLLOW_QUEUE_MAX = 64 * 1024        # bytes of the follow queue that are read; a longer one is cut (the next drain gets the rest)
FOLLOW_QUEUE_LINES = 200        # changes the follow queue holds; a fuller queue refuses the next one (a line is never cut)
FOLLOW_SETTLE_S = 3         # seconds the follow job waits before it reads the queue, so a burst of changes is one restart


def follow_queue_path() -> Path:
    """The queue file, in the root-only backups folder: the page helper may write only there and in the settings folder."""
    return config.paths().backups / "klipper-follow-queue"


_FOLLOW_FULL = "The Klipper compatibility listener has many changes waiting. Try again in a minute."  # a full queue


def _follow_records():
    return moved_store.forms().Records("ops.follow_queue", ("id",))


def queue_follow(pid: str, change: str) -> None:
    """Add one change (`add` or `remove`, and the printer's id: never an address) to the queue the follow job drains
    (root 0600, written by the helper). Running it twice for one change does no harm: the job reads the registry. A removal
    while one already waits adds nothing (the job reads no id of a removal), so removals cannot fill the queue."""
    if moved_store.in_database("I18"):
        with moved_store.transaction("I18", "helper") as tx:
            rows = _follow_records().rows(tx)
            if change == "remove" and any(row["change"] == change and row["batch_id"] is None for row in rows):
                return
            if len(rows) >= FOLLOW_QUEUE_LINES or len(pid) > 128:
                raise MigrationError(_FOLLOW_FULL)
            _follow_records().add(tx, {"change": change, "printer_id": pid})
        return
    datastore_mode.guard_store("I18", follow_queue_path())
    datastore_mode.guard_store("I19", follow_work_path())
    try:
        fd = _open_root_file(follow_queue_path(), "queue")
        with os.fdopen(fd, "rb") as fh:
            old = fh.read(FOLLOW_QUEUE_MAX)
    except FileNotFoundError:
        old = b""
    if change == "remove" and any(line.startswith(b"remove ") for line in old.split(bytes([10]))):
        return
    if old.count(bytes([10])) >= FOLLOW_QUEUE_LINES or len(pid) > 128:
        raise MigrationError(_FOLLOW_FULL)
    bio.write_file(follow_queue_path(), old + (change + " " + pid + chr(10)).encode("utf-8"), 0o600, owner_root=True)


def follow_work_path() -> Path:
    """The batch the follow job is applying: the queue file, renamed. It stays until the change is applied."""
    return follow_queue_path().with_suffix(".work")


def follow_waiting() -> bool:
    """Whether a follow change waits or a batch was left: the queue table once moved, else the two files."""
    if moved_store.in_database("I18"):
        with moved_store.reading() as tx:
            return bool(_follow_records().rows(tx))
    return follow_queue_path().exists() or follow_work_path().exists()


def take_follow_queue() -> list[tuple[str, bool]]:
    """The queued changes as (printer id, added): the batch a failed or killed job left (`follow_work_path`), else the queue
    file, renamed first so a change queued while this one is applied stays for the next drain. The batch file stays until
    `drop_follow_batch` is called after the change was applied. A file that is not root's is dropped unread."""
    if moved_store.in_database("I18"):
        return _take_database_follows()
    path, work = follow_queue_path(), follow_work_path()
    datastore_mode.guard_store("I18", path)  # at each take (the job takes again while the queue fills)
    datastore_mode.guard_store("I19", work)
    if not work.exists():
        try:
            os.replace(path, work)
        except FileNotFoundError:
            return []
    try:
        fd = _open_root_file(work, "queue")
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(FOLLOW_QUEUE_MAX)
    except (OSError, MigrationError):
        bio.unlink(work)
        return []
    out = []
    for line in data.decode("utf-8", "replace").splitlines():
        change, _, pid = line.partition(" ")
        if change in ("add", "remove") and pid:
            out.append((pid, change == "add"))
    if not out:     # nothing in it to apply: it must not block the next queue
        bio.unlink(work)
        return take_follow_queue() if path.exists() else []
    return out


def _take_database_follows() -> list[tuple[str, bool]]:
    """The batch a failed job left, else every waiting change, marked as one batch."""
    with moved_store.transaction("I18", "helper") as tx:
        rows = _follow_records().rows(tx)
        batch = [row for row in rows if row["batch_id"] is not None]
        if not batch and rows:
            number = rows[-1]["id"]
            for row in rows:
                _follow_records().change(tx, {"id": row["id"]}, {"batch_id": number})
            batch = rows
    return [(row["printer_id"], row["change"] == "add") for row in batch]


def drop_follow_batch() -> None:
    """The batch `take_follow_queue` returned was applied: remove it. A job that fails or is killed first leaves it for the next run."""
    if moved_store.in_database("I19"):
        with moved_store.transaction("I18", "helper") as tx:
            from .enterprise.store.repos import ops
            ops.drop_follow_batch(tx)
        return
    datastore_mode.guard_store("I19", follow_work_path())
    bio.unlink(follow_work_path())


def _run_follow_queue() -> int:
    """The follow job: wait out `FOLLOW_SETTLE_S`, then apply every queued change in one policy write and one restart,
    and read the queue again until it stays empty. The job runs with the network, so a printer's name is looked up here."""
    printed = 0     # sentences said
    time.sleep(FOLLOW_SETTLE_S)
    while changes := take_follow_queue():
        for note in takeover.follow_printers(config.load(), changes):
            print(note, flush=True)
            printed += 1
        drop_follow_batch()     # only now: an error or a kill above leaves the batch for the next job
    if not printed:
        print("The Klipper compatibility listener needed no change.", flush=True)
    return 0


def _flag(req: dict, key: str) -> bool:
    return req.get(key) == "true"


def pending_writes_printers() -> bool:
    """Whether the waiting request sets printers' own settings, which restarts them; the request is left waiting."""
    try:
        req = read_request(keep=True)
    except (MigrationError, OSError):
        return False        # the run itself says what is wrong with it
    return req.get("job") == "klipper_compat" and req.get("action") != "disable" and _flag(req, "write_printer_config")


# ---------------------------------------------------------------- the pending jobs


LISTENER_SWITCH = ("Switch the listener on for these printers: "
                   "sudo spoolwarden klipper-compat --follow --yes")  # the command that starts it for the printers that report here


def listener_off_lines(pending) -> list[str]:
    """The lines after an import for the Klipper printers that report to this Hub's port 7912 while nothing serves it
    (reason `listener_off`): who they are, that their usage is lost, and the way to switch the listener on (F-06b-3)."""
    names = [p.name for p in pending if getattr(p, "reason", "") == "listener_off"]
    if not names:
        return []
    return [f"{', '.join(names)} report{'s' if len(names) == 1 else ''} to this Hub's port 7912, which nothing serves now "
            "(the Klipper listener is off), so the filament they use is not recorded.", LISTENER_SWITCH]


def _printers_pending(cfg: dict) -> tuple:
    try:
        return tuple(takeover.printers_off_hub(cfg))
    except (AttributeError, OSError, ValueError):
        return ()


def pending_now(pending) -> tuple:
    """`pending` (the printers the report recorded at the cutover) as it stands now: a `listener_off` entry is dropped once the
    listener runs, because `modules apply` starts it after the cutover and a report must not warn about a listener that is on."""
    pending = tuple(pending or ())
    if any(getattr(p, "reason", "") == "listener_off" for p in pending):
        try:
            on = takeover._listener_is_on(config.load())
        except (OSError, ValueError):
            on = False  # the settings cannot be read: the report's own list stands
        if on:
            return tuple(p for p in pending if getattr(p, "reason", "") != "listener_off")
    return pending


def add_report_notes(notes) -> None:
    """Add `notes` to the report (nothing when there is no report): the update's printers left to set by hand."""
    report = read_report()
    if report is not None:
        _write_report(dataclasses.replace(report, notes=report.notes + tuple(notes)))


def refresh_printers_pending() -> None:
    """Write the report again with the printers that still do not report to this Hub (none when there is no report)."""
    report = read_report()
    if report is not None:
        _write_report(dataclasses.replace(report, printers_pending=_printers_pending(config.load())))


def _store_state(target: Path) -> str:
    """none (no store), empty (a v1 store without records) or records."""
    datastore_mode.guard_store("I01", target)
    if not os.path.lexists(target):
        return "none"
    try:
        with closing(bio.sqlite_ro(target)) as db:
            return "empty" if inventory_database.is_empty(db) else "records"
    except (sqlite3.Error, ValueError):
        raise MigrationError("The existing native store cannot be read. Nothing was changed.") from None


def import_into_empty(staged: Staged, *, units: list[str], step) -> str | None:
    """Swap an imported store in over a native store without records (config already names native). The empty store
    and the current meta file are kept as `.aside-<date>`; the meta file is renamed in first, then the store (one
    atomic replace, the commit), under the inventory lease the caller holds (`leases`). A power cut between the two
    leaves the imported meta beside an empty store, which a retry accepts. After the commit a service that does not
    start again is no error of the import: its sentence is returned (None when all started), so the caller still
    writes the import report."""
    target = native_db()
    step("Switching to the imported inventory")
    stopped = done = store_in = False
    meta_aside: Path | None = None  # the hard link that keeps the previous meta file
    store_aside: Path | None = None  # the hard link that keeps the previous (empty) store
    try:
        _require_no_slot_rename()
        stopped = True
        _systemctl("stop", *units)
        if _store_state(target) == "records":
            raise MigrationError("The inventory already holds records, so nothing can be imported into it.")
        if os.path.lexists(target):
            _systemctl("stop", NATIVE_UNIT)
            if any(os.path.lexists(str(target) + end) for end in ("-wal", "-shm", "-journal")):
                raise MigrationError("The native store has unfinished journal files. Nothing was changed.")
            store_aside = _dated(target)
            os.link(target, store_aside)
        had_meta = os.path.lexists(meta_path())
        if had_meta:
            meta_aside = _dated(meta_path())
            os.link(meta_path(), meta_aside)
        os.replace(staged.meta, meta_path())
        os.replace(staged.store, target)
        store_in = True
        inventory_database.fsync_folder(target.parent)
        done = True
    except BaseException:
        if not store_in:
            # the store was not replaced, so the imported meta must not stay live over it: put the old one back
            try:
                if meta_aside is not None:
                    os.replace(meta_aside, meta_path())
                elif os.path.lexists(meta_path()) and not os.path.lexists(staged.meta):
                    os.unlink(meta_path())
                if store_aside is not None:
                    os.unlink(store_aside)
            except OSError:
                pass  # the aside names stay; the next run's cleanup sets them aside
        shutil.rmtree(staged.folder, ignore_errors=True)
        raise
    finally:
        first: Exception | None = None
        if stopped:
            for names in ((NATIVE_UNIT,), tuple(units)):   # the Hub units start even when the native one does not
                try:
                    _start("start", *names)
                except Exception as exc:  # noqa: BLE001 - the first one is kept and said
                    first = first or exc
    shutil.rmtree(staged.folder, ignore_errors=True)
    if first is not None:
        return (f"The inventory was imported, but the Hub's services did not start again ({first}). Start them with: "
                "sudo spoolwarden features apply")
    return None


def _hub_units(cfg: dict) -> list[str]:
    return [HUB] + ([WEB] if "web" in modules.enabled(cfg) else [])


def import_refusals(cfg: dict) -> str | None:
    """The reason an import cannot start (demo, Enterprise without a backup password, a store with records), else None."""
    if demo.is_on():
        return "leave demo mode before importing inventory"
    if "enterprise" in modules.enabled(cfg) and not backup.password_set():
        return "set a backup password before importing into an Enterprise Hub"
    try:
        _require_no_slot_rename()
        if _store_state(native_db()) == "records":
            return "the inventory already holds records, so nothing can be imported into it"
    except MigrationError as exc:
        return str(exc)
    return None


def run_cli_import(*, url: str | None = None, path: str | None = None, trust_cert: str | None = None,
                   import_anyway: bool = False, yes: bool = False, out=print) -> int:
    """`inventory import --from-url/--from-file`: the import job's checks and run in the foreground (root). A refusal
    prints one line and returns 1. The given file is copied first and never changed."""
    def refuse(text: str) -> int:
        out(f"error: {text}")
        return 1

    if bool(url) == bool(path):
        return refuse("give either --from-url or --from-file")
    if not yes:
        return refuse("an import changes the inventory; run it again with --yes")
    why = import_refusals(config.load())
    if why:
        return refuse(why)
    try:
        if url:
            if trust_cert and (len(trust_cert) != 64 or not set(trust_cert.lower()) <= HEX64):
                return refuse("the certificate fingerprint is 64 hexadecimal characters")
            check_trust(url, trust_cert)
            write_request("inventory_import_url", url=url.strip(), trust_cert=(trust_cert or "").lower(),
                          import_anyway=import_anyway)
        else:
            src = Path(path)
            if not src.is_file():
                return refuse(f"{path}: no such file")
            lone_wal = _wal_alone(src)   # decided here, from the given file: the pin is flattened and says nothing of it
            dest = inventory_file_path()
            datastore_mode.guard_store("I12", dest)  # before the part file and the pin
            part = dest.with_name(dest.name + ".part")
            bio.unlink(part)
            try:
                check_file(src, into=part)   # the pinned file is what was checked: one file, no sidecar needed
            except BaseException:
                bio.unlink(part)
                raise
            os.replace(part, dest)
            write_request("inventory_import_file", wal_alone=lone_wal)
    except datastore_mode.DatastoreRefused as exc:
        return refuse(refusal_text(exc))
    except (MigrationError, OSError, ValueError) as exc:
        return refuse(str(exc))
    return run_pending()


def report_lines(report: ImportReport) -> list[str]:
    """What `restore --import --check` prints of an ImportReport."""
    c, a, f = report.counts, report.anomalies, report.fields
    lines = [f"Would import {c.vendors} vendors, {c.filaments} filaments and {c.spools} spools.",
             f"Fields: {len(f.added)} added, {len(f.merged)} merged, {len(f.conflicts)} kept as the Hub types them."]
    for label, items in (("spools without an initial weight", a.null_initial_weight),
                         ("spools used beyond their initial weight", a.used_over_initial),
                         ("tags on more than one active spool", a.shared_nfc)):
        if items:
            lines.append(f"{len(items)} {label}: the first write to them changes their numbers.")
    if report.printers:
        lines.append(f"Printers in the backup: {', '.join(report.printers)}.")
    lines.extend(report.notes)
    return lines


def check_archive(path: Path, out=print) -> int:
    """`restore --import --check`: print the ImportReport of a Spoolman backup and change nothing."""
    from .backup.policy import BackupError
    from .backup.verifier import verify

    try:
        m = verify(path)
        if m.spoolman is None:
            return _refuse_line("this is not a backup of a Hub that used Spoolman", out)
        folder = _scratch_root() / (".import-check-" + secrets.token_hex(6))
        datastore_mode.guard_store("I14", folder)  # Admit the import stage before creating or reading scratch copies.
        folder.mkdir(mode=0o700)
        try:
            _zip, report = convert_archive(path, folder)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    except datastore_mode.DatastoreRefused as exc:
        return _refuse_line(refusal_text(exc), out)
    except (BackupError, OSError, ValueError) as exc:
        return _refuse_line(str(exc), out)
    for line in report_lines(report):
        out(line)
    return 0


def _refuse_line(text: str, out) -> int:
    out(f"error: {text}. Nothing was changed.")
    return 1


def _run_import(req: dict) -> int:
    datastore_mode.guard_store("I01", native_db())
    datastore_mode.guard_store("I02", meta_path())
    datastore_mode.guard_store("I12", inventory_file_path())
    datastore_mode.guard_store("I16", report_path())     # do not install inventory with a sealed report
    cfg = config.load()
    if demo.is_on():
        raise MigrationError("Leave demo mode before importing inventory.")
    if "enterprise" in modules.enabled(cfg) and not backup.password_set():
        raise MigrationError("Set a backup password in Hub Settings before importing into an Enterprise Hub.")
    if cfg.get("inventory_backend") != "native":
        raise MigrationError("This Hub does not use the built-in inventory yet. Finish the update first.")
    if req["job"] == "inventory_import_file":
        try:
            bio.close(_open_root_file(inventory_file_path(), "uploaded file"))
        except FileNotFoundError:
            raise MigrationError("The uploaded file is not there. Upload it again.") from None
        source = Source("file", "", str(inventory_file_path()))
    else:
        source = Source("url", "", req.get("url"))
    notes_in = (WAL_ALONE_NOTE,) if _flag(req, "wal_alone") else ()  # decided from the given file at check time
    answers = Answers(import_anyway=_flag(req, "import_anyway"), trust_cert=req.get("trust_cert") or None)
    sweep_import_scratch()
    remove_old_import_leftovers()
    step = steps.Steps(4).next
    step("Checking the inventory")
    with leases(cfg):
        notes = cleanup_at_start(cfg)
        if _store_state(native_db()) == "records":
            raise MigrationError("The inventory already holds records, so nothing can be imported into it.")
        step("Reading the source")
        if source.kind == "url":
            check_trust(source.url or "", answers.trust_cert)
        snapshot = capture(source, answers)
        step("Importing and verifying")
        staged = stage(snapshot)
        datastore_mode.guard_store("I16", report_path())     # capture and staging may have taken some time
        not_started = import_into_empty(staged, units=_hub_units(cfg), step=step)
    step("Writing the import report")
    report = dataclasses.replace(staged.report, finished=_now_iso(),
                                 notes=staged.report.notes + notes_in + tuple(notes)
                                 + ((not_started,) if not_started else ()),
                                 printers_pending=_printers_pending(cfg))
    _write_report(report)
    if source.kind == "file":
        bio.unlink(inventory_file_path())
    print(f"Imported {report.counts.vendors} vendors, {report.counts.filaments} filaments and "
          f"{report.counts.spools} spools.", flush=True)
    for note in report.notes:
        if note != not_started:      # said last, as the error
            print(note, flush=True)
    if report.printers_pending:
        print(f"{len(report.printers_pending)} Klipper printers do not report to this Hub yet; see the report.",
              flush=True)
        for line in listener_off_lines(report.printers_pending):
            print(line, flush=True)
    if not_started:
        print(f"error: {not_started}", flush=True)
        return 1
    return 0


def _run_klipper(req: dict) -> int:
    cfg = config.load()
    if req.get("action") == "disable":
        takeover.disable(cfg)
        print("The Klipper compatibility listener is off.", flush=True)
    else:
        result = takeover.enable(cfg, req.get("printers") or [], write_printer_config=_flag(req, "write_printer_config"))
        print(f"The Klipper compatibility listener is on for {len(result.policy.clients)} printers.", flush=True)
        for line in result.instructions:
            print(f"On {line.name}, set: {line.line}", flush=True)
        for name in result.tell:
            print(f"On {name}: {takeover.RESTART_NOTE}", flush=True)
        if result.instructions:
            print(takeover.RESTART_NOTE, flush=True)
    report = read_report()
    if report is not None:
        _write_report(dataclasses.replace(report, printers_pending=_printers_pending(config.load())))
    return 0


def run_pending() -> int:
    """Run the pending import or Klipper request the helper wrote; print the steps; the exit status."""
    try:
        # once moved, the second start cannot look into the queue first: with no request it drains, also when empty
        if not request_path().exists() and (moved_store.in_database("I18") or follow_waiting()):
            return _run_follow_queue()
        req = read_request()
        if req.get("job") in ("inventory_import_url", "inventory_import_file"):
            return _run_import(req)
        if req.get("job") == "klipper_compat":
            code = _run_klipper(req)
            if code == 0 and follow_waiting():
                code = _run_follow_queue()      # a change queued while this job ran: this job is the one that is running, so it drains it
            return code
        raise MigrationError("The request is not one this command runs.")
    except datastore_mode.DatastoreRefused as exc:     # the job's log names the reason and the action
        release_freeze()
        print(f"error: {refusal_text(exc)}", flush=True)
        return 1
    except (MigrationError, backup.BackupError, apply.ApplyError, OSError, ValueError, sqlite3.Error,
            subprocess.SubprocessError, http.client.HTTPException, work_admission.WorkBusy) as exc:
        release_freeze()
        print(f"error: {exc}", flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001 - a takeover error is one sentence of its own
        if type(exc).__name__ == "TakeoverError":
            print(f"error: {exc}", flush=True)
            return 1
        raise


# ---------------------------------------------------------------- archives (restore with import, D18)


def convert_archive(work_zip: Path, scratch: Path):
    """A native archive made from the Spoolman archive `work_zip` (verified, not encrypted), and its ImportReport.
    A pure function of the file: no network, name lookup or printer is touched, so one file always gives one report.
    The converted zip is written in `scratch`: config rewritten (native backend, no Spoolman module, both URL keys
    7913, no listener setting), the Spoolman database replaced by the native store and the meta file, and a manifest
    written by code. Raises BackupError."""
    from .backup.archive import _Writer
    from .backup.policy import BackupError, roots
    from .backup.verifier import verify
    from .profiles import statexml
    from . import __version__

    scratch = Path(scratch)
    (etc_root, _), (state_root, _) = roots()[:2]
    m = verify(work_zip, with_host_files=True)
    if m.spoolman is None:
        raise BackupError("this backup does not hold a Spoolman database")
    try:
        with bio.open_zip(work_zip) as zf:
            member = scratch / "member.db"
            bio.extract_member(zf, "spoolman/spoolman.db", member)
            read = scratch / "read"
            read.mkdir(mode=0o700)
            rows, _sha = read_database_file(member, read)
            names: tuple = ()
            if any(i.root == state_root and i.path == registry.FILE for i in m.files):
                try:
                    data = zf.read(f"files/{state_root}/{registry.FILE}")
                    names = tuple(sorted(p.name for p in registry._from_xml(data, registry.FILE).values()))
                except Exception:  # noqa: BLE001 - an unreadable registry just lists no names
                    names = ()
            snap = Snapshot(rows["vendors"], rows["filaments"], rows["spools"], rows["fields"], rows["settings"],
                                SourceIdentity("archive", None, SUPPORTED_VERSIONS[0], None, m.spoolman.sha256),
                                None, ((f"{rows['tags']} tag rows in the archive were not imported",) if rows["tags"] else ()))
            built = scratch / "built"
            built.mkdir(mode=0o700)
            staged = build(snap, built)
            report = dataclasses.replace(staged.report, kind="archive", printers=names)
            stamp = time.mktime((*zf.getinfo("manifest.xml").date_time, 0, 0, -1))  # one file, one set of times
            out = scratch / "converted.zip"
            with bio.create_excl(out) as fh:
                w = _Writer(fh)
                for it in m.items:
                    if it.kind != "file":
                        w.folder(it.root, it.path, it.mode, it.owner, it.group)
                        continue
                    name = f"files/{it.root}/{it.path}"
                    info = zf.getinfo(name)
                    mtime = time.mktime((*info.date_time, 0, 0, -1))
                    if it.root == etc_root and it.path in ("config.json", "config.xml"):
                        continue
                    with bio.member(zf, name) as src:
                        w.file(it.root, it.path, src, mtime, it.mode, it.owner, it.group)
                cfg_files = {i.path: i for i in m.files if i.root == etc_root and i.path in ("config.json", "config.xml")}
                if cfg_files:
                    if "config.json" in cfg_files:
                        parsed = json.loads(zf.read(f"files/{etc_root}/config.json").decode("utf-8"))
                    else:
                        parsed = statexml.loads(zf.read(f"files/{etc_root}/config.xml"), "config")
                        parsed.pop("json_sha256", None)
                    new = converted_config(parsed)
                    js = json.dumps(new, indent=2).encode("utf-8")
                    now = stamp
                    for rel, body in (("config.json", js), ("config.xml", statexml.dumps(
                            "config", {**new, "json_sha256": hashlib.sha256(js).hexdigest()}))):
                        old = cfg_files.get(rel) or cfg_files.get("config.json")
                        w.file(etc_root, rel, bio.BytesIO(body), now, old.mode, old.owner, old.group)
                with bio.open_scratch_read(staged.store) as src:
                    w.native_inventory(src, stamp, 0o600, "spoolwarden-inventory", "spoolwarden-inventory")
                with bio.open_scratch_read(staged.meta) as src:
                    w.native_meta(src, stamp, 0o600, "spoolwarden-inventory", "spoolwarden-inventory")
                if m.enterprise_db is not None:
                    sha, size = w.stream("enterprise/spoolwarden.dump", zf.open("enterprise/spoolwarden.dump"),
                                         stamp, 0o600)
                    el = bio.parse_xml(m.enterprise_db_xml)
                    el.set("sha256", sha)
                    el.set("size", str(size))
                    w.root.append(el)
                w.finish(kit=__version__, created=m.created, mods=[x for x in m.modules if x != "spoolman"],
                         units={}, source="converted from a Spoolman backup", host_name=m.host, mtime=stamp)
    except BackupError:
        raise
    except MigrationError as e:
        raise BackupError(str(e)) from None
    except (OSError, ValueError, KeyError, sqlite3.Error, bio.BadZip) as e:
        raise BackupError(f"the Spoolman backup could not be converted ({type(e).__name__})") from None
    return out, report


def parse_report(data: bytes, *, bad):
    """The ImportReport in `data`, or `bad` when it is malformed."""
    try:
        return ImportReport.from_xml(data)
    except ValueError:
        return bad


def finish_archive_import(report: ImportReport, run, out) -> None:
    """After an import-mode restore: the listener policy from the restored registry (printers that do not resolve
    are skipped and listed), `modules apply` again, and the report with the printers still to switch."""
    from .backup.policy import WRAPPER


    notes = []
    try:
        cfg = config.load()
        policy, skipped = takeover.for_printers(cfg, registry.load())
        for s in skipped:
            notes.append(f"Printer {s.name} is not on the compatibility listener ({s.reason}).")
        if policy is not None:
            with config.editing():
                raw = config.load_raw()
                raw["native_moonraker"] = policy.config()
                config.save(raw)
            if run([WRAPPER, "modules", "apply", "--no-pair"]) != 0:
                notes.append("The compatibility listener did not start. Switch it on from the Klipper page.")
        else:
            notes.append("No printer qualifies for the compatibility listener; it stays off.")
        pending = tuple(takeover.printers_off_hub(config.load()))
    except Exception as e:  # noqa: BLE001 - this step never fails the restore
        _log.warning("restore: the import finish step stopped (%s)", type(e).__name__)
        notes.append("The printers could not be checked; use the Klipper page.")
        pending = ()
    try:
        _write_report(dataclasses.replace(
            report, finished=_now_iso(), printers_pending=pending, notes=report.notes + tuple(notes)))
    except datastore_mode.DatastoreRefused as e:
        warning = f"The import report could not be written. {refusal_text(e)}"
        _log.warning("restore: %s", warning)
        out(f"warning: {warning}")
    except OSError as e:
        _log.warning("restore: the import report could not be written (%s)", type(e).__name__)
    for text in notes:
        out(text)


# ---------------------------------------------------------------- old data (D16)


def old_data_paths() -> list[Path]:
    """What "Remove old Spoolman data" deletes: the old Spoolman data folder and the set-aside stores."""
    out = []
    if SPOOLMAN_DATA.is_dir() and not SPOOLMAN_DATA.is_symlink():
        out.append(SPOOLMAN_DATA)
    sidecars = sorted(native_db().parent.glob(native_db().name + "-*" + ASIDE + "*"))
    return out + [a.path for a in aside_stores()] + sidecars


def old_data_removable() -> str | None:
    """Why the old data must stay, None when it may go. Fail closed: all of these must hold. The saved settings name
    the native inventory, its store is a regular file, the old source's unit is neither active nor enabled, and the
    native unit is active (the cutover finished). Any other or unreadable answer is a refusal."""
    try:
        cfg = config.load()
        if cfg.get("inventory_backend") != "native" or cfg.get("spoolman_url") != NATIVE_URL:
            return "this Hub still uses the old inventory, so that data is the live one"
        try:
            is_store = stat.S_ISREG(os.lstat(native_db()).st_mode)
        except OSError:
            is_store = False
        if not is_store:
            return "the built-in inventory has no store yet, so the old data is the only copy"
        enabled = _unit_says("is-enabled", SOURCE_UNIT)   # a retired Hub has no unit file: not-found, or the stderr form
        gone = enabled in ("disabled", "masked", "not-found") or "No such file or directory" in enabled
        if _unit_says("is-active", SOURCE_UNIT) != "inactive" or not gone:
            return "the old inventory service is still running or enabled, or its state cannot be read"
        if _unit_says("is-active", NATIVE_UNIT) != "active":
            return "the built-in inventory service is not running"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "the state of the inventory cannot be read"
    return None


def _fsync_path(path: Path, *, folder: bool = False) -> None:
    """Flush a file, or a folder's entries, to disk (a folder only on POSIX: see inventory_database.fsync_folder)."""
    if folder:
        inventory_database.fsync_folder(path)
    else:
        inventory_database.fsync_file(path)


def _write_archive(paths: list[Path], dest: Path) -> None:
    """A gzip tar of the folders and files, written beside `dest` and linked in only when complete (flushed to disk)."""
    part = dest.with_name(dest.name + ".part")
    with bio.create_excl(part) as raw:
        with tarfile.open(fileobj=raw, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
            for p in paths:
                tar.add(p, arcname=p.name if p != SPOOLMAN_DATA else "spoolman", recursive=True)
        raw.flush()
        os.fsync(raw.fileno())   # the gzip trailer is written by now
    os.link(part, dest)
    os.unlink(part)
    _fsync_path(dest.parent, folder=True)


def _digests(paths: list[Path]) -> dict[str, str]:
    """name in the archive -> SHA-256 of every regular file below `paths`."""
    out = {}
    for p in paths:
        base = p.name if p != SPOOLMAN_DATA else "spoolman"
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and not f.is_symlink():
                    out[f"{base}/{f.relative_to(p).as_posix()}"] = bio.sha256_file(f)
        elif p.is_file():
            out[base] = bio.sha256_file(p)
    return out


def _verify_archive(archive: Path, expected: dict[str, str]) -> None:
    got = {}
    with tarfile.open(archive, "r:gz") as tar:
        for m in tar:
            if m.isfile():
                h = hashlib.sha256()
                src = tar.extractfile(m)
                while chunk := src.read(1 << 20):
                    h.update(chunk)
                got[m.name] = h.hexdigest()
    if got != expected:
        raise MigrationError("The final archive does not match the data it was made from.")


def remove_old_data() -> int:
    """D16: a final archive of the old Spoolman data and the set-aside stores, verified; then the deletion. Nothing
    is deleted when the archive cannot be written or verified, or while the Hub may still use the old inventory. Returns the
    exit status."""
    why = old_data_removable()
    if why:
        print(f"error: the old data was not removed: {why}.", flush=True)
        return 1
    try:
        paths = old_data_paths()
        if not paths:
            print("There is no old Spoolman data to remove.", flush=True)
            return 0
        folder = backup.backups_dir() / OLD_DATA_FOLDER
        bio.make_dirs(folder, 0o700)
        dest = folder / f"spoolman-old-data-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
        print("Writing the final archive.", flush=True)
        expected = _digests(paths)
        _write_archive(paths, dest)
        _verify_archive(dest, expected)
        pwd = backup.read_password()
        if pwd is not None:
            enc = dest.with_name(dest.name + ".enc")
            bio.encrypt_file(dest, enc, pwd)
            bio.decrypt_file(enc, dest.with_name(dest.name + ".check"), pwd)
            ok = bio.sha256_file(dest) == bio.sha256_file(dest.with_name(dest.name + ".check"))
            bio.unlink(dest.with_name(dest.name + ".check"))
            if not ok:
                raise MigrationError("The encrypted archive does not match.")
            bio.unlink(dest)
            dest = enc
            _fsync_path(enc)
            _fsync_path(enc.parent, folder=True)
    except (MigrationError, OSError, tarfile.TarError, backup.BackupError, ValueError) as exc:
        print(f"error: the final archive could not be written ({exc}). Nothing was deleted.", flush=True)
        return 1
    print(f"Final archive: {dest}", flush=True)
    why = old_data_removable()   # asked again right before the deletion
    if why:
        print(f"error: the old data was not removed: {why}.", flush=True)
        return 1
    for p in paths:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
    print("The old Spoolman data was removed.", flush=True)
    return 0
