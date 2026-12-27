"""Printer registry: `state/printers.xml` (mode 600). Holds Access Codes and Moonraker API keys, so it never leaves
the server.

Layout (spec 2026-11-03-klipper-printers §5.3): `<printers version="1">` with one `<printer>` per printer; plain
fields are attributes (`id family name model ip host port configured cert-fp lane-data`), secrets are child elements
(`<access-code>`, `<api-key>`) so a one-line grep never shows them. `family` is "bambu" (key = serial number) or
"klipper" (key = a slug of the name, `slug`). Unknown attributes and elements are ignored (a newer file).

Rollback (`update --rollback`, a failed install's restore): the release before this one reads only `printers.json`.
So every write also writes `printers.json` in that release's format (Bambu printers only, its six fields), and the
XML root records the SHA-256 of the JSON it wrote (`json-sha256`). A read that finds a JSON with another hash knows
an older release changed it (a code re-entered after a rollback): that JSON's Bambu printers replace the XML's and
the change is logged; Klipper printers stay as the XML has them. Without an XML (an upgrade), the JSON is read and
both files are written. The JSON is never renamed or removed."""
from __future__ import annotations

import contextvars
import hashlib
import json
import xml.etree.ElementTree as ET
import logging
import os
import re
import threading
import time
from copy import deepcopy
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace

from .. import config, datastore_mode, demo, event_sink, hostaddr, moved_store, safe_fs
from . import xmlfile
from ..pairing import _write_atomic, open_lock

try:
    import fcntl
except ImportError:  # Windows dev PCs: no cross-process lock (the service only runs on Linux)
    fcntl = None

log = logging.getLogger(__name__)
FILE = "printers.xml"
OLD_FILE = "printers.json"
MAX_FOUND = 32          # Klipper or Bambu entries discovery made and nobody has added yet (each kind)
FAMILIES = ("bambu", "klipper")
SERIAL = re.compile(r"[A-Za-z0-9_-]{1,64}")      # also names the camera's runtime directory
ACCESS_CODE = re.compile(r"[A-Za-z0-9]{1,32}")
NAME_MAX = 64                                     # the longest printer name the API accepts
_RENAME_FILE = "printer-slot-rename.json"         # durable intent across inventory and registry writes
_RENAME_MAX_BYTES = 2 << 20                      # bound the local recovery record read
_SLOT_LABEL = re.compile(r"[A-Za-z0-9-]{1,16}")   # same label form as the Bambu slot API
BAD_SERIAL = "the serial number may only have letters, digits, - and _ (at most 64)"
BAD_ACCESS_CODE = ("the Access Code is the letters and digits shown on the printer's screen "
                   "(at most 32, no spaces or symbols)")


def check_fields(serial: str, code: str) -> str | None:
    """A plain-English problem with a serial number / Access Code pair, or None when both are usable.
    The message never contains the code."""
    if not SERIAL.fullmatch(serial):
        return BAD_SERIAL
    if not ACCESS_CODE.fullmatch(code):
        return BAD_ACCESS_CODE
    return None
_lock = threading.Lock()


# ENTERPRISE_PG (S04): one row of printer.registry per printer in file order (`seq`); the plain fields in `body`, the
# Access Code and API key sealed in ops.sealed_secret (store S04, key "<printer id>:<field>"). No printers.json mirror:
# a rollback to a file release goes through the datastore's own way back. `_locked()` is one write transaction holding
# the table lock, so a read, its change and the write commit together; a failed database read raises
# moved_store.Unreachable and is never "no printers".
LOCK_SQL = "LOCK TABLE printer.registry IN SHARE ROW EXCLUSIVE MODE"  # one registry change at a time
_TX: contextvars.ContextVar = contextvars.ContextVar("registry_tx", default=None)  # the open locked write of _locked()
_ACTOR: contextvars.ContextVar = contextvars.ContextVar("registry_actor", default=None)  # who the open change is for
_SECRET_FIELDS = ("access_code", "api_key")  # Printer fields kept sealed, never in `body`
_BODY_TEXT = ("name", "model", "ip", "cert_fp", "host")  # Printer text fields kept in `body`


def _db() -> bool:
    """The registry's guard in the database mode; True when the registry is in PostgreSQL."""
    return moved_store.in_database("S04")


def _guard_registry(*, read: bool = False):
    """XML and its rollback mirror are one store. Either seal closes both."""
    state = config.paths().state
    if _db():
        return state
    datastore_mode.guard_store("S04", state / FILE, read=read)
    datastore_mode.guard_store("S04", state / OLD_FILE, read=read)
    return state


@contextmanager
def _locked():
    """Serialize registry access between threads and with the CLI in another process."""
    demo.stop()             # every writer takes the lock: the demo's printers are not changed
    with _lock:
        if _db():
            with moved_store.write() as tx:
                tx.cur.execute(LOCK_SQL)
                token = _TX.set(tx)
                try:
                    yield
                finally:
                    _TX.reset(token)
            return
        if fcntl is None:
            yield
            return
        state = _guard_registry()
        state.mkdir(parents=True, exist_ok=True)
        with open_lock(state / "printers.lock") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                _guard_registry()
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@dataclass
class Printer:
    serial: str
    name: str = ""
    model: str = ""
    ip: str = ""
    access_code: str = field(default="", repr=False)
    configured: bool = False
    cert_fp: str = ""   # SHA-256 of the printer's TLS leaf (DER, lowercase hex), pinned on first use; see tlspin
    family: str = "bambu"   # stable provider key (bridge.family routes by it)
    host: str = ""          # Klipper: Moonraker host name (a *.localdomain name preferred) or address
    port: int = 7125        # Klipper: Moonraker port
    api_key: str = field(default="", repr=False)   # Klipper: Moonraker API key when it wants one (never shown)
    lane_data: str = "auto"  # Klipper: publish slots to Moonraker lane_data: auto (multi-tool) | on | off


def display_name(p: Printer) -> str:
    """The printer's name everywhere it is shown or joined on (Spoolman slot locations "<name> – AMS <label>",
    usage's spool lookup, the status join): the registry name, else the serial."""
    return p.name or p.serial


_LABELS: dict[str, tuple[float, str]] = {}
LABEL_TTL = 60.0


def log_label(serial: str) -> str:
    """How a log line names a printer: "printer N (model code)", N its place in the registry sorted by serial. Never
    the serial and never the owner's name for it: logs get attached to public issues, and the release notes promise
    the calibration log holds no names or serial numbers. N changes when a printer is added or removed; the model
    code in brackets helps across days. Cached for LABEL_TTL seconds: a calibration logs many lines."""
    import time
    now = time.monotonic()
    hit = _LABELS.get(serial)
    if hit is not None and now - hit[0] < LABEL_TTL:
        return hit[1]
    try:
        printers = load()
    except Exception:  # noqa: BLE001 - a log line must never fail on the registry
        printers = {}
    p = printers.get(serial)
    if p is not None:
        n = sorted(printers).index(serial) + 1
        label = f"printer {n}" + (f" ({p.model})" if (p.model or "").strip() else "")
    else:
        label = "a printer no longer in the list"
    _LABELS[serial] = (now, label)
    return label


class RegistryError(Exception):
    pass


class DuplicatePrinter(RegistryError):
    """That Klipper host and port is already added: the message names the entry."""


class RenameBlocked(RegistryError):
    """A slot move cannot safely complete. Retrying the same rename can resume a pending move."""


_FIELDS = {"name", "model", "ip", "access_code", "configured", "cert_fp", "family", "host", "port", "api_key"}
_OLD_FIELDS = ("name", "model", "ip", "access_code", "configured", "cert_fp")   # what the release before reads
LANE_DATA = ("auto", "on", "off")
_ATTRS = (("name", "name"), ("model", "model"), ("ip", "ip"), ("host", "host"), ("cert-fp", "cert_fp"))
_SECRETS = (("access-code", "access_code"), ("api-key", "api_key"))


def _from_xml(data: bytes, where) -> dict[str, Printer]:
    return _from_xml_sha(data, where)[0]


def _from_xml_sha(data: bytes, where) -> tuple[dict[str, Printer], str | None]:
    """(printers, the json-sha256 the XML recorded, or None)."""
    from defusedxml.ElementTree import fromstring
    root = fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    if root.tag != "printers":
        raise ValueError(f"root element is <{root.tag}>, not <printers>")
    out: dict[str, Printer] = {}
    for el in root.findall("printer"):
        pid = el.get("id", "")
        if not pid:
            raise ValueError("a <printer> has no id")
        p = Printer(serial=pid)
        for attr, name in _ATTRS:
            setattr(p, name, el.get(attr, ""))
        fam = el.get("family", "bambu")
        p.family = fam or "bambu"  # Preserve unknown families; dispatch must fail closed.
        p.configured = el.get("configured", "false") == "true"
        ld = el.get("lane-data", "auto")
        p.lane_data = ld if ld in LANE_DATA else "auto"
        try:
            p.port = int(el.get("port", "7125"))
        except ValueError:
            p.port = 7125
        for tag, name in _SECRETS:
            c = el.find(tag)
            setattr(p, name, (c.text or "").strip() if c is not None else "")
        out[pid] = p
    return out, root.get("json-sha256")


def _to_json(printers: dict[str, Printer]) -> bytes:
    """printers.json as the release before this one writes and reads it: Bambu printers only, its six fields."""
    data = {s: {k: getattr(p, k) for k in _OLD_FIELDS} for s, p in printers.items() if p.family == "bambu"}
    return json.dumps(data, indent=2).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _old_view(p: Printer) -> tuple:
    return tuple(getattr(p, k) for k in _OLD_FIELDS)


def _to_xml(printers: dict[str, Printer], json_sha: str | None = None) -> bytes:
    root = ET.Element("printers", version="1")
    if json_sha:
        root.set("json-sha256", json_sha)
    for pid, p in printers.items():
        el = ET.SubElement(root, "printer", id=xmlfile.clean(pid), family=p.family or "bambu")
        for attr, name in _ATTRS:
            v = getattr(p, name)
            if v:
                el.set(attr, xmlfile.clean(v))
        el.set("configured", "true" if p.configured else "false")
        if p.family != "bambu":
            el.set("port", str(p.port))
            if p.lane_data != "auto":
                el.set("lane-data", p.lane_data)
        for tag, name in _SECRETS:
            v = getattr(p, name)
            if v:
                ET.SubElement(el, tag).text = xmlfile.clean(v)
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def _from_json(raw: bytes) -> dict[str, Printer]:
    data = json.loads(raw.decode("utf-8"))
    return {s: Printer(serial=s, **{k: v for k, v in d.items() if k in _FIELDS}) for s, d in data.items()}


def _db_rows(tx) -> list[tuple]:
    tx.cur.execute("SELECT printer_id, family, body, revision, seq FROM printer.registry ORDER BY seq")
    return tx.cur.fetchall()


def _db_printers(tx, rows: list[tuple]) -> dict[str, Printer]:
    sealed = moved_store.forms().Sealed("S04")
    out: dict[str, Printer] = {}
    for pid, family, body, _revision, _seq in rows:
        body = body if isinstance(body, dict) else {}
        p = Printer(serial=pid, family=family)
        for name in _BODY_TEXT:
            setattr(p, name, str(body.get(name) or ""))
        p.configured = body.get("configured") is True
        p.lane_data = body.get("lane_data") if body.get("lane_data") in LANE_DATA else "auto"
        p.port = body["port"] if type(body.get("port")) is int else 7125
        for name in _SECRET_FIELDS:
            setattr(p, name, sealed.get(tx, f"{pid}:{name}") or "")
        out[pid] = p
    return out


def _db_body(p: Printer) -> dict:
    return {**{name: getattr(p, name) for name in _BODY_TEXT}, "configured": bool(p.configured), "port": int(p.port),
            "lane_data": p.lane_data if p.lane_data in LANE_DATA else "auto"}


def _db_actor() -> str:
    """Who changed a sealed row: the actor the change was made for (the caller's `actor`, else the request's
    `acting` block), else the root helper (the CLI) or the Hub's service."""
    process = "helper" if hasattr(os, "geteuid") and os.geteuid() == 0 else "service"
    return event_sink.actor_ref(_ACTOR.get(), default=process)


def _db_write(tx, printers: dict[str, Printer]) -> None:
    """Make the rows and sealed secrets what `printers` holds; a changed row's revision goes up."""
    sealed = moved_store.forms().Sealed("S04")
    before = {pid: (family, body) for pid, family, body, _revision, _seq in _db_rows(tx)}
    secrets = {key: sealed.get(tx, key) for key in sealed.keys(tx)}
    for pid in before.keys() - printers.keys():
        tx.cur.execute("DELETE FROM printer.registry WHERE printer_id = %s", (pid,))
    for key in secrets:
        if key.rsplit(":", 1)[0] not in printers:
            sealed.delete(tx, key)
    actor = _db_actor()
    for pid, p in printers.items():
        family, body = p.family or "bambu", _db_body(p)
        changed = False
        for name in _SECRET_FIELDS:
            key, value = f"{pid}:{name}", getattr(p, name) or ""
            if value != (secrets.get(key) or ""):
                if value:
                    sealed.put(tx, key, value, actor=actor)
                else:
                    sealed.delete(tx, key)
                changed = True
        if pid not in before:
            tx.cur.execute("INSERT INTO printer.registry (printer_id, family, body) VALUES (%s, %s, %s::jsonb)",
                           (pid, family, json.dumps(body)))
        elif changed or before[pid] != (family, body):
            tx.cur.execute("UPDATE printer.registry SET family = %s, body = %s::jsonb, revision = revision + 1 "
                           "WHERE printer_id = %s", (family, json.dumps(body), pid))


def _read(write: bool = True) -> dict[str, Printer]:
    """Read the registry (printers.json: see the module docstring). Raises RegistryError when the file in use exists
    but cannot be understood; caller holds _locked(), and `write=False` (peek) is what needs no lock."""
    if _db():
        tx = _TX.get()
        if tx is not None:
            return _db_printers(tx, _db_rows(tx))
        with moved_store.read() as tx:
            return _db_printers(tx, _db_rows(tx))
    state = _guard_registry()
    f, old = state / FILE, state / OLD_FILE
    if not f.exists():
        try:
            raw = safe_fs.read_bytes(old)          # as root never through a link or a second name (E16)
        except FileNotFoundError:
            return {}
        try:
            printers = _from_json(raw)
        except (OSError, ValueError, TypeError, AttributeError) as e:
            raise RegistryError(f"{old} is unreadable ({e}); fix or remove it, nothing was changed") from e
        if not write:
            return printers
        try:
            _write(printers)
            log.info("printer registry: %s written from %s (%s is kept for a rollback)", FILE, OLD_FILE, OLD_FILE)
        except OSError as e:
            log.error("printer registry: cannot write %s (%s); reading %s until it can", FILE, e, OLD_FILE)
        return printers
    try:
        printers, sha = _from_xml_sha(f.read_bytes(), f)
    except Exception as e:  # noqa: BLE001 - ParseError, DTDForbidden, ValueError ...
        raise RegistryError(f"{f} is unreadable ({e}); fix or remove it, nothing was changed") from e
    _guard_registry()
    try:
        raw = old.read_bytes()
    except FileNotFoundError:
        return printers                           # printers.json is written again at the next change
    except OSError as e:
        log.error("printer registry: cannot read %s (%s); using %s", OLD_FILE, e, FILE)
        return printers
    if sha is not None and _sha(raw) == sha:
        return printers
    try:
        bambu = {s: p for s, p in _from_json(raw).items() if p.family == "bambu"}
    except (ValueError, TypeError, AttributeError) as e:
        log.error("printer registry: %s is unreadable (%s); using %s (%s is rewritten at the next change)",
                  OLD_FILE, e, FILE, OLD_FILE)
        return printers
    mine = {s: p for s, p in printers.items() if p.family == "bambu"}
    if {s: _old_view(p) for s, p in bambu.items()} == {s: _old_view(p) for s, p in mine.items()}:
        return printers                           # the same Bambu printers (no hash recorded yet, or rewritten)
    merged = {s: p for s, p in printers.items() if p.family != "bambu"}
    merged.update({s: p for s, p in bambu.items() if s not in merged})
    log.warning("printer registry: %s was changed by another program (an older Spoolwarden after a rollback?); "
                "its Bambu printers replace those in %s", OLD_FILE, FILE)
    if not write:
        return merged
    try:
        _write(merged)
    except OSError as e:
        log.error("printer registry: cannot update %s (%s)", FILE, e)
    return merged


def _write(printers: dict[str, Printer]) -> None:
    """printers.json first (the release before this one reads it), then printers.xml with that file's hash: a stop
    in between leaves a hash that doesn't match, and the next read takes the newer JSON's Bambu printers."""
    if _db():
        _LABELS.clear()
        tx = _TX.get()
        if tx is not None:
            _db_write(tx, printers)
            return
        with moved_store.write() as tx:      # a caller outside _locked(): a locked transaction of its own
            tx.cur.execute(LOCK_SQL)
            _db_write(tx, printers)
        return
    state = _guard_registry()
    _LABELS.clear()            # a log line names the printer by its place and model in the list as it is now
    state.mkdir(parents=True, exist_ok=True)
    js = _to_json(printers)
    _guard_registry()
    _write_atomic(state / OLD_FILE, js, 0o600, state_owned=True)
    _guard_registry()
    _write_atomic(state / FILE, _to_xml(printers, _sha(js)), 0o600, state_owned=True)


@contextmanager
def _write_with_event(printers: dict[str, Printer], pending: bool = False, actor=None):
    """Keep registry changes and their audit event together under the caller's registry lock.

    A rename may already have moved inventory slots. Restore its pending intent as well so a
    retry can finish the move. Never restore across a newly closed registry or intent guard.
    In the database the rows go back with the transaction of `_locked()`, which the refusal ends.
    """
    if _db():
        token = _ACTOR.set(actor)    # the sealed rows name who the change is for (T05-3)
        try:
            _write_after_slot_rename(printers, pending)
        finally:
            _ACTOR.reset(token)
        try:
            yield
        except datastore_mode.DatastoreRefused:
            _LABELS.clear()
            raise
        return
    state = _guard_registry()
    paths = [state / OLD_FILE, state / FILE]
    intent = None      # the rename intent kept in the database, to put back like the files
    if pending:
        rename_path = _guard_rename()
        if rename_path is None:
            intent = _pending_slot_rename()
        else:
            paths.append(rename_path)
    before = {}
    for path in paths:
        try:
            before[path] = safe_fs.read_bytes(path)
        except FileNotFoundError:
            before[path] = None
    _write_after_slot_rename(printers, pending)
    try:
        yield
    except datastore_mode.DatastoreRefused:
        _LABELS.clear()
        for path, data in before.items():
            if path == state / _RENAME_FILE:
                _guard_rename()
            else:
                _guard_registry()
            if data is None:
                safe_fs.unlink(path, missing_ok=True)
            else:
                _write_atomic(path, data, 0o600, state_owned=True)
        if intent is not None:
            _save_rename(intent, json.dumps(intent).encode("utf-8"))
        raise


def _demo_printers() -> dict[str, Printer]:
    from ..demo import printers     # not at the top: demo.printers imports this module
    return printers.registry_printers()


def peek() -> dict[str, Printer]:
    """The registry as load() would see it, for a dry run: no lock file, no migration, nothing written."""
    if demo.is_on():
        return _demo_printers()
    return _read(write=False)


_cache: tuple | None = None    # (signature of the two files, the registry read under it)


def _signature() -> tuple | None:
    """Where the registry files stand (path, mtime, size, inode of both), or None when printers.xml is not there:
    then a read may have to migrate printers.json and nothing is cached."""
    state = _guard_registry(read=True)
    sig: list = [str(state)]
    for name in (FILE, OLD_FILE):
        try:
            st = (state / name).stat()
        except OSError:
            if name == FILE:
                return None
            sig.append(None)
            continue
        sig.append((st.st_mtime_ns, st.st_size, st.st_ino))
    return tuple(sig)


def load() -> dict[str, Printer]:
    """All printers. A corrupt file is logged and read as empty; it is never overwritten by a read.
    The parsed registry is kept while both files stay as they were (a write replaces the file, so its inode, mtime
    or size moves): the phone and the app poll this several times a second, the file changes on an owner's edit.
    A hit takes no lock and returns a copy, so a caller can change what it gets."""
    global _cache
    if demo.is_on():
        return _demo_printers()
    if _db():
        tx = _TX.get()
        with (nullcontext(tx) if tx is not None else moved_store.read()) as tx:
            rows = _db_rows(tx)
            sig = ("database", *((pid, revision, seq) for pid, _family, _body, revision, seq in rows))
            cached = _cache
            if cached is not None and cached[0] == sig:
                return deepcopy(cached[1])       # no change since: the sealed secrets are not opened again
            printers = _db_printers(tx, rows)
        if _TX.get() is None:       # never what an open change shows: it may still be rolled back
            _cache = (sig, deepcopy(printers))
        return printers
    sig = _signature()
    cached = _cache
    if sig is not None and cached is not None and cached[0] == sig:
        return deepcopy(cached[1])
    with _locked():
        sig = _signature()
        try:
            printers = _read()
        except RegistryError as e:
            log.error("%s", e)
            _cache = None
            return {}
        _cache = (sig, deepcopy(printers)) if sig is not None and sig == _signature() else None
        return printers


def add_extension(p: Printer, *, actor=None) -> Printer:
    """Atomically add an extension identity; never replace another family's entry."""
    if (type(p) is not Printer or not isinstance(p.serial, str) or not SERIAL.fullmatch(p.serial)
            or not isinstance(p.family, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", p.family)
            or p.family in FAMILIES or not p.configured
            or p.ip or p.access_code or p.cert_fp or p.api_key
            or not isinstance(p.name, str) or not p.name.strip() or len(p.name) > 64
            or not p.name.isprintable()):
        raise ValueError("invalid extension printer")
    with _locked():
        printers = _read()
        if p.serial in printers:
            raise AlreadyConfigured(p.serial)
        p = replace(p, name=_free_name(p.name, printers))
        printers[p.serial] = p
        with _write_with_event(printers, actor=actor):
            if actor is not None or event_sink._actor.get() is not None:
                event_sink.emit("printer.added", {"type": "printer", "id": p.serial, "name": display_name(p)},
                                {"family": p.family}, actor=actor)
        return p


def upsert(p: Printer) -> None:
    with _locked():
        printers = _read()
        printers[p.serial] = p
        _write(printers)


def _follow_listener(printer_id: str, *, added: bool, moved: bool = False) -> None:
    """Tell the Klipper compatibility listener a Klipper printer came, went or `moved` (outside the registry lock)."""
    from .. import moonraker_takeover

    moonraker_takeover.follow_registration(added=added, printer_id=printer_id, moved=moved)


def remove(serial: str, *, actor=None) -> bool:
    with _locked():
        printers = _read()
        if serial not in printers:
            return False
        _check_reset_allowed(serial)
        old = printers[serial]
        del printers[serial]
        with _write_with_event(printers, actor=actor):
            if old.configured and (actor is not None or event_sink._actor.get() is not None):
                event_sink.emit("printer.removed", {"type": "printer", "id": serial, "name": display_name(old)},
                                {"family": old.family}, actor=actor)
    if old.family == "klipper":
        from .klipper import usage as kusage
        kusage.forget(serial)
        if old.configured:
            _follow_listener(serial, added=False)
    return True


def _rename_path():
    return config.paths().state / _RENAME_FILE


def _rename_tables():
    from ..enterprise.store.repos import intake_state_b
    return intake_state_b


def _guard_rename():
    """The intent's file, guarded; None when the intent lives in the database."""
    if moved_store.in_database("M07"):
        return None
    path = _rename_path()
    datastore_mode.guard_store("M07", path)
    return path


def _save_rename(plan: dict, data: bytes) -> None:
    """Keep the intent (`data` is `plan` as the file holds it). In the database it commits at once, outside the
    registry's open write: the spools move after this, so a stop or a refused move must still find the plan."""
    path = _guard_rename()
    if path is None:
        with moved_store.write(own=True) as tx:
            _rename_tables().RENAME_INTENT.put(tx, {"singleton": True, "doc": plan, "unreadable": False})
    else:
        _write_atomic(path, data, 0o600, state_owned=True)


def _pending_slot_rename():
    try:
        path = _guard_rename()
        if path is None:
            with moved_store.reading() as tx:
                row = _rename_tables().RENAME_INTENT.get(tx, True)
            if row is not None and row["unreadable"]:
                raise ValueError("the stored intent is marked unreadable")
            return None if row is None else row["doc"]
        return json.loads(safe_fs.read_bytes(path, max_bytes=_RENAME_MAX_BYTES))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise RenameBlocked("The unfinished printer rename could not be read.") from e


def _sound_plan(plan: object) -> bool:
    """Whether a recorded printer rename has what finishing or discarding it reads."""
    return (isinstance(plan, dict) and all(isinstance(plan.get(k), str) for k in ("serial", "old", "new"))
            and isinstance(plan.get("moves"), list)
            and all(isinstance(m, list) and len(m) == 3 for m in plan["moves"]))


def slot_rename_plan() -> dict | None:
    """The recorded plan of an unfinished printer rename, None without one; RenameBlocked when it cannot be read."""
    path = _guard_rename()
    plan = _pending_slot_rename()
    recorded = plan is not None or (path is not None and os.path.lexists(path))
    if recorded and not _sound_plan(plan):
        raise RenameBlocked("The unfinished printer rename could not be read.")
    return plan


def discard_slot_rename() -> str | None:
    """Forget the unfinished printer rename; nothing is moved. A plan that cannot be read is first kept beside the
    state files, and that copy's path is returned."""
    with _locked():
        path = _guard_rename()
        try:
            slot_rename_plan()
            unreadable = False
        except RenameBlocked:
            unreadable = True
        copy = None
        if unreadable:
            copy = (path or _rename_path()).with_name(f"{_RENAME_FILE}.discarded-{time.time_ns()}")
        if path is None:
            with moved_store.write() as tx:
                if copy is not None:
                    row = _rename_tables().RENAME_INTENT.get(tx, True)
                    _write_atomic(copy, json.dumps(row and row["doc"], default=str).encode("utf-8"), 0o600,
                                  state_owned=True)
                _rename_tables().RENAME_INTENT.delete(tx, {"singleton": True})
        elif copy is not None:
            path.replace(copy)
        else:
            safe_fs.unlink(path, missing_ok=True)
        return None if copy is None else str(copy)


def slot_rename_pending(serial: str) -> bool:
    plan = _pending_slot_rename()
    return bool(plan and plan["serial"] == serial)


def require_no_slot_rename() -> None:
    if _pending_slot_rename() is not None:
        raise RenameBlocked("Retry the unfinished printer rename before replacing the inventory.")


def _check_reset_allowed(serial: str) -> None:
    if slot_rename_pending(serial):
        raise RenameBlocked("Retry the unfinished printer rename before forgetting or adding this printer again.")


@contextmanager
def _slot_rename_lease(active: bool):
    from .. import work_admission

    try:
        with (work_admission.lease(work_admission.printer_lock()) if active else nullcontext()):
            yield
    except work_admission.WorkBusy as e:
        raise RenameBlocked("Inventory maintenance is in progress. Retry the printer rename when it is done.") from e


def _slot_prefix(name: str) -> str:
    from . import status
    return status.location(name, "")


def _slot_suffix(location: str, prefix: str) -> str | None:
    if location.startswith(prefix) and _SLOT_LABEL.fullmatch(location[len(prefix):]):
        return location[len(prefix):]
    return None


def _move_plan(serial: str, old: str, new: str, rows: list[dict], authority: str | None) -> dict:
    old_prefix, new_prefix = _slot_prefix(old), _slot_prefix(new)
    moves = []
    for row in rows:
        location = str(row.get("location") or "")
        if _slot_suffix(location, new_prefix) is not None:
            raise RenameBlocked("A spool already uses a slot under that printer name. Move it before renaming.")
        if (label := _slot_suffix(location, old_prefix)) is not None:
            moves.append([row["id"], location, new_prefix + label])
    return {"serial": serial, "old": old, "new": new, "authority": authority, "moves": moves}


def _move_slot_locations(p: Printer, name: str, printers: dict[str, Printer], sm) -> bool:
    """Keep the source and destination stable until every originally selected spool has moved."""
    from ..inventory_identity import client_authority
    from ..inventory_port import inventory_provider

    old = display_name(p)
    plan = _pending_slot_rename()
    if plan is None and old == name:
        return False
    if any(other.configured and other.serial != p.serial and display_name(other).casefold() == old.casefold()
           for other in printers.values()):
        raise RenameBlocked("Two printers share the old name. Resolve that conflict before moving their spools.")
    inventory = inventory_provider(sm)
    authority = client_authority(sm)
    if plan is not None and (plan["serial"] != p.serial or plan["new"] != name
                             or old not in (plan["old"], plan["new"])):
        raise RenameBlocked("Retry the unfinished printer rename before starting another.")
    if plan is not None and plan["authority"] != authority:
        raise RenameBlocked("The inventory changed during the unfinished printer rename.")
    rows = inventory.list_spools()
    if plan is None:
        plan = _move_plan(p.serial, old, name, rows, authority)
        if not plan["moves"]:
            return False
        data = json.dumps(plan).encode("utf-8")
        if len(data) > _RENAME_MAX_BYTES:
            raise RenameBlocked("There are too many spool locations to rename in one operation.")
        _guard_registry()
        _save_rename(plan, data)
    here = {row["id"]: row.get("location") for row in rows}
    moved_ids = {sid for sid, _, _ in plan["moves"]}
    target_prefix = _slot_prefix(name)
    if any(sid not in moved_ids and _slot_suffix(str(location or ""), target_prefix) is not None
           for sid, location in here.items()):
        raise RenameBlocked("A spool now uses a destination slot. Move it and retry the printer rename.")
    for sid, previous, target in plan["moves"]:
        if here.get(sid) == previous:
            _guard_registry()
            _guard_rename()
            inventory.update_spool(sid, {"location": target})
    return True


def usage_slot_locations(p: Printer, rows: list[dict], sm) -> dict[str, list[dict]]:
    """Join the two locations only for a recorded spool while a recoverable rename is pending."""
    from ..inventory_identity import client_authority

    plan = _pending_slot_rename()
    alternate = {}
    if plan and plan["serial"] == p.serial and plan["authority"] == client_authority(sm):
        name = display_name(p)
        if name == plan["old"]:
            alternate = {sid: (after, before) for sid, before, after in plan["moves"]}
        elif name == plan["new"]:
            alternate = {sid: (before, after) for sid, before, after in plan["moves"]}
    spools: dict[str, list[dict]] = {}
    for row in rows:
        location = str(row.get("location") or "")
        other, current = alternate.get(row.get("id"), (None, None))
        spools.setdefault(current if location == other else location, []).append(row)
    return spools


@contextmanager
def _name_change_lock(inventory_client):
    from .. import inventory

    move_slots = inventory_client is not None
    if move_slots:
        demo.stop()
        _guard_registry()
        _guard_rename()
    with _slot_rename_lease(move_slots), (inventory._LOCK if move_slots else nullcontext()), _locked():
        yield


def _prepare_slot_rename(p: Printer, name: str, printers: dict[str, Printer], inventory_client) -> bool:
    from ..inventory_client import InventoryError

    try:
        return _move_slot_locations(p, name, printers, inventory_client)
    except InventoryError as e:
        refused = datastore_mode.refusal_from(e)
        if refused is not None:
            raise refused from e
        raise RenameBlocked("The inventory could not finish moving the printer slots. Retry the same name.") from e


def _replacement_name(p: Printer, name: str, printers: dict[str, Printer], inventory_client) -> tuple[str, bool]:
    """An explicit name on credential repair has the same slot-location semantics as Rename."""
    current = display_name(p)
    target = current if name == current else _free_name(name, printers, p.serial)
    if _prepare_slot_rename(p, target, printers, inventory_client):
        return target, True
    return p.name if target == current else target, False


def _write_after_slot_rename(printers: dict[str, Printer], pending: bool) -> None:
    if pending:
        _guard_rename()
    _write(printers)
    if pending:
        path = _guard_rename()
        if path is None:
            # inside _locked(): cleared with the registry rows, so a refused change keeps the intent
            held = _TX.get()
            with (nullcontext(held) if held is not None else moved_store.write()) as tx:
                _rename_tables().RENAME_INTENT.delete(tx, {"singleton": True})
        else:
            safe_fs.unlink(path, missing_ok=True)


@dataclass(frozen=True)
class RenameResult:
    previous: str  # the printer's display name before the rename
    current: str  # its display name after it
    changed: bool  # False: it already had that name and no rename was pending


def rename(serial: str, name: str, *, actor=None, inventory_client=None) -> bool:
    return rename_with_result(serial, name, actor=actor, inventory_client=inventory_client) is not None


def rename_with_result(serial: str, name: str, *, actor=None, inventory_client=None) -> RenameResult | None:
    """Report the resolved names from the same locked operation that checks pending moves."""
    with _name_change_lock(inventory_client):
        printers = _read()
        if serial not in printers:
            return None
        p = printers[serial]
        previous = display_name(p)
        name = _free_name(name, printers, serial)
        pending = False
        if p.family == "bambu" and p.configured and inventory_client is not None:
            pending = _prepare_slot_rename(p, name, printers, inventory_client)
        else:
            _check_reset_allowed(serial)
        if not pending and p.name == name:
            return RenameResult(previous, previous, False)
        p.name = name
        with _write_with_event(printers, pending, actor=actor):
            if p.configured and (actor is not None or event_sink._actor.get() is not None):
                event_sink.emit("printer.changed", {"type": "printer", "id": serial, "name": display_name(p)},
                                {"family": p.family, "names": "name"}, actor=actor)
    if p.family == "klipper":       # outside the lock: it looks up names and calls the inventory
        from .. import reused_usage
        reused_usage.publish_rename(serial, previous)
    return RenameResult(previous, display_name(p), True)


def detected(serial: str, ip: str, model: str = "", name: str = "", keep_ip: bool = False) -> Printer:
    """Record an SSDP announcement. New printer: unconfigured entry. Known one: IP follows the announcement
    (unless `keep_ip`: the caller has a live connection to the old IP, so a moved announce is ignored);
    only an unconfigured entry also takes model/name. A configured entry's Access Code and name are untouched.
    Every IP change of a configured printer is logged as a warning (serial and both IPs, never the code).
    At most MAX_FOUND unconfigured Bambu entries stay (a new one pushes the oldest out)."""
    with _locked():
        printers = _read()
        p = printers.get(serial)
        # A Bambu announcement must never change a different provider's address or credentials.
        if p is not None and p.family != "bambu":
            return p
        if p is None:
            p = Printer(serial=serial, name=name or serial, model=model, ip=ip)
            # anything on the LAN can announce itself: keep at most MAX_FOUND unadded entries, the oldest goes
            found = [s for s, o in printers.items() if _unadded_bambu(o)]
            for s in found[:max(0, len(found) + 1 - MAX_FOUND)]:
                del printers[s]
        else:
            before = (p.ip, p.model, p.name)
            by_name = p.configured and p.ip and not hostaddr.is_literal(p.ip)   # a name the owner typed stays: it resolves at use
            if p.configured and ip != p.ip and not by_name:
                log.warning("printer %s announced itself at %s (registry has %s)%s", serial, ip, p.ip,
                            "; ignored while the printer is connected at the old address" if keep_ip else
                            "; following it")
            if not (p.configured and keep_ip) and not by_name:
                p.ip = ip
            if not p.configured:
                p.model = model or p.model
                p.name = name or p.name
            if (p.ip, p.model, p.name) == before:
                return p
        printers[serial] = p
        _write(printers)
        return p


class AlreadyConfigured(RegistryError):
    pass


def set_code(serial: str, code: str, name: str | None = None, replace: bool = False, *, actor=None,
             inventory_client=None) -> Printer:
    """Atomically configure `serial` with an Access Code (creating the entry if needed). A printer that is
    already configured raises AlreadyConfigured unless `replace`. An explicit name with an inventory
    client first moves the configured printer's slot locations. Clears
    the TLS pin: the next connection pins the leaf the printer presents then."""
    given = (name or "").strip()
    with _name_change_lock(inventory_client if replace and given else None):
        printers = _read()
        p = printers.get(serial) or Printer(serial=serial)
        if p.family != "bambu":
            raise AlreadyConfigured(serial)
        if p.configured and not replace:
            raise AlreadyConfigured(serial)
        first = not p.configured
        pending = False
        if first:
            p.name = _free_name(given or p.name or serial, printers, serial)
        elif given and inventory_client is not None:
            p.name, pending = _replacement_name(p, given, printers, inventory_client)
        p.access_code = code
        p.configured = True
        p.cert_fp = ""          # adding the printer again with its code = trust the leaf it presents next
        printers[serial] = p
        with _write_with_event(printers, pending, actor=actor):
            if actor is not None or event_sink._actor.get() is not None:
                event_sink.emit("printer.added" if first else "printer.changed",
                                {"type": "printer", "id": serial, "name": display_name(p)},
                                {"family": p.family, **({} if first else {"names": "access_code"})}, actor=actor)
        return p


def add_bambu(serial: str, name: str, model: str, ip: str, code: str, *, actor=None, inventory_client=None) -> Printer:
    """Add a Bambu printer with a unique name, or refresh an existing entry's connection and clear its TLS pin.
    A configured entry changes its name only through an explicit, inventory-aware rename."""
    given = (name or "").strip()
    with _name_change_lock(inventory_client if given else None):
        printers = _read()
        old = printers.get(serial)
        pending = False
        if old is not None and old.configured:
            if given and inventory_client is not None:
                name, pending = _replacement_name(old, given, printers, inventory_client)
            else:
                _check_reset_allowed(serial)
                name = old.name
        else:
            name = _free_name(given or serial, printers, serial)
        p = Printer(serial, name, model, ip, code, True)
        printers[serial] = p
        with _write_with_event(printers, pending, actor=actor):
            if actor is not None or event_sink._actor.get() is not None:
                event_sink.emit("printer.added" if (old is None or not old.configured) else "printer.changed",
                                {"type": "printer", "id": serial, "name": display_name(p)},
                                {"family": "bambu"}, actor=actor)
        return p


def pin(serial: str, fp: str) -> str:
    """Pin `fp` as `serial`'s TLS leaf unless one is pinned already; returns the pin now in force (the earlier
    one wins). A printer no longer in the registry is not written; `fp` is returned as is."""
    with _locked():
        printers = _read()
        p = printers.get(serial)
        if p is None or p.family != "bambu":
            return fp
        if p.cert_fp:
            return p.cert_fp
        p.cert_fp = fp
        _write(printers)
        return fp


def clear_pin(serial: str) -> bool:
    """Forget `serial`'s pinned leaf; the next connection pins again. False when there is no such printer."""
    with _locked():
        printers = _read()
        p = printers.get(serial)
        if p is None or p.family != "bambu":
            return False
        if p.cert_fp:
            p.cert_fp = ""
            _write(printers)
        return True


_SLUG_RUN = re.compile(r"[^a-z0-9]+")


def slug(name: str, taken: set[str]) -> str:
    """A Klipper printer's id from its name: lower case, other characters -> "-", at most 48; "-2", "-3" ... on a
    clash with `taken`; "printer" when nothing is left."""
    base = _SLUG_RUN.sub("-", (name or "").lower()).strip("-")[:48].strip("-") or "printer"
    out, n = base, 1
    while out in taken:
        n += 1
        out = f"{base}-{n}"
    return out


def _host_key(host: str) -> str:
    """A host name as DNS compares it. Only the same text matches: an address and a name for it are the manager's job."""
    return (host or "").strip().rstrip(".").lower()


def _at(printers: dict[str, Printer], host: str, port: int) -> Printer | None:
    for p in printers.values():
        if p.family == "klipper" and p.port == int(port) and _host_key(p.host) == _host_key(host):
            return p
    return None


def _free_name(name: str, printers: dict[str, Printer], me: str = "") -> str:
    """`name`, or "name 2", "name 3" ...: Spoolman slot locations join on the display name (see display_name), so two
    printers with one name would share spools."""
    taken = {display_name(p).lower() for s, p in printers.items() if s != me and p.configured}
    out, n = name, 1
    while out.lower() in taken:
        n += 1
        suffix = f" {n}"
        out = name[:NAME_MAX - len(suffix)].rstrip() + suffix   # stays within what a rename accepts
    return out


def add_klipper(name: str, host: str, port: int = 7125, *, actor=None) -> Printer:
    """Add a configured Klipper printer (host = Moonraker's host name or address). The entry discovery made for the same
    host and port becomes this one. DuplicatePrinter when that host and port is already added."""
    host, name = host.strip(), (name or host).strip()
    with _locked():
        printers = _read()
        old = _at(printers, host, port)
        if old is not None and old.configured:
            raise DuplicatePrinter(f"{host}:{port} is already added as {display_name(old)}")
        if old is not None:
            p = replace(old, name=_free_name(name, printers, old.serial), host=host, configured=True)
        else:
            p = Printer(serial=slug(name, set(printers)), name=_free_name(name, printers), family="klipper",
                        host=host, port=int(port), configured=True)
        printers[p.serial] = p
        with _write_with_event(printers, actor=actor):
            if actor is not None or event_sink._actor.get() is not None:
                event_sink.emit("printer.added", {"type": "printer", "id": p.serial, "name": display_name(p)},
                                {"family": "klipper"}, actor=actor)
    _follow_listener(p.serial, added=True)
    return p


def set_api_key(pid: str, key: str, *, actor=None) -> bool:
    """Store (or clear, with "") a Klipper printer's Moonraker API key. False when there is no such printer."""
    with _locked():
        printers = _read()
        p = printers.get(pid)
        if p is None or p.family != "klipper":
            return False
        p.api_key = key.strip()
        with _write_with_event(printers, actor=actor):
            if p.configured and (actor is not None or event_sink._actor.get() is not None):
                event_sink.emit("printer.changed", {"type": "printer", "id": pid, "name": display_name(p)},
                                {"family": p.family, "names": "api_key"}, actor=actor)
        return True


def configure_klipper(pid: str, name: str = "", *, actor=None) -> bool:
    """A Klipper printer a scan found goes into use. False when there is no such printer."""
    with _locked():
        printers = _read()
        p = printers.get(pid)
        if p is None or p.family != "klipper":
            return False
        first = not p.configured
        p.configured = True
        p.name = name.strip() or p.name
        with _write_with_event(printers, actor=actor):
            if first and (actor is not None or event_sink._actor.get() is not None):
                event_sink.emit("printer.added", {"type": "printer", "id": pid, "name": display_name(p)},
                                {"family": p.family}, actor=actor)
    if first:
        _follow_listener(pid, added=True)       # a scan-found printer goes into use: the listener follows like an add
    return True


def set_address(serial: str, host: str, port: int | None = None, *, actor=None) -> bool:
    """Where the printer is, as typed: Bambu's `ip`, Klipper's `host` and `port`. Its pinned certificate stays: the pin is
    of the printer, not of its address. False when there is no such printer."""
    with _locked():
        printers = _read()
        p = printers.get(serial)
        if p is None or p.family not in FAMILIES:
            return False
        if p.family == "klipper":
            p.host = host
            p.port = int(port) if port else p.port
        else:
            p.ip = host
        with _write_with_event(printers, actor=actor):
            if p.configured and (actor is not None or event_sink._actor.get() is not None):
                event_sink.emit("printer.changed", {"type": "printer", "id": serial, "name": display_name(p)},
                                {"family": p.family, "names": "address"}, actor=actor)
    if p.family == "klipper" and p.configured:
        _follow_listener(serial, added=True, moved=True)    # the old address goes out and the new one comes in, in one policy write
    return True


def klipper_names() -> set[str]:
    """Display names of the Klipper printers (their Spoolman slot locations start with "<name> – ")."""
    return {display_name(p) for p in load().values() if p.family == "klipper"}


def set_lane_data(pid: str, mode: str, *, actor=None) -> bool:
    """Set a Klipper printer's lane_data publishing (auto | on | off). False when there is no such printer."""
    if mode not in LANE_DATA:
        raise ValueError(f"lane_data must be one of {', '.join(LANE_DATA)}")
    with _locked():
        printers = _read()
        p = printers.get(pid)
        if p is None or p.family != "klipper":
            return False
        p.lane_data = mode
        with _write_with_event(printers, actor=actor):
            if p.configured and (actor is not None or event_sink._actor.get() is not None):
                event_sink.emit("printer.changed", {"type": "printer", "id": pid, "name": display_name(p)},
                                {"family": p.family, "names": "lane_data"}, actor=actor)
        return True


def klipper_at(printers: dict, host: str, port: int) -> Printer | None:
    """The configured Klipper printer at `host:port`, by text or because `host` and its typed name or address resolve to
    an address in common right now; else the unconfigured entry at that text, if any: a scan and an announcement report
    addresses, the owner types names or addresses, and one printer is one entry, so a twin must not hide what it's a twin
    of. A name that won't resolve matches by text only. No lookups unless a printer on that port is there to compare;
    call it outside the lock, as each name can take hostaddr.LOOKUP_WAIT."""
    port = int(port)
    here = [p for p in printers.values() if p.family == "klipper" and p.port == port]
    same = next((p for p in here if _host_key(p.host) == _host_key(host)), None)
    if same is not None and same.configured:
        return same
    added = [p for p in here if p.configured]
    mine = hostaddr.addresses(host) if added else set()
    if mine:
        for p in added:
            if mine & hostaddr.addresses(p.host):
                return p
    return same


def detected_klipper(host: str, port: int, name: str = "", lookups: bool = True) -> Printer:
    """Record a Klipper printer found on the LAN (mDNS or a scan): a new one is added unconfigured (the owner adds it
    with `spoolwarden klipper add` or the app); a known host:port, or a configured name that resolves to it, is left
    as it is. `lookups` False compares text only, for a caller that has looked or can't wait: an unconfigured twin the
    sync's next round removes. Anything on the LAN can announce itself, so at most MAX_FOUND such entries stay in this
    file, which also holds the Access Codes: the oldest goes."""
    known = klipper_at(load(), host, port) if lookups else None      # the name lookups run outside the lock
    with _locked():
        printers = _read()
        if known is not None and known.serial in printers:
            return printers[known.serial]
        known = _at(printers, host, port)
        if known is not None:
            return known
        p = Printer(serial=slug(name or host, set(printers)), name=(name or host).strip(), family="klipper",
                    host=host, port=int(port), configured=False)
        printers[p.serial] = p
        found = [s for s, o in printers.items() if _forgettable(o) and s != p.serial]
        for s in found[:max(0, len(found) + 1 - MAX_FOUND)]:
            del printers[s]
        _write(printers)
        return p


def _unadded_bambu(p: Printer) -> bool:
    return p.family == "bambu" and not p.configured and not p.access_code


def _forgettable(p: Printer) -> bool:
    return p.family == "klipper" and not p.configured and not p.api_key


def forget_found_at(addrs: set[tuple[str, int]]) -> int:
    """Remove the entries discovery made at these (host, port) pairs: printers already added under another name.
    An entry the owner gave an API key stays. How many went."""
    with _locked():
        printers = _read()
        gone = [s for s, p in printers.items() if _forgettable(p) and (p.host, p.port) in addrs]
        for s in gone:
            del printers[s]
        if gone:
            _write(printers)
        return len(gone)
