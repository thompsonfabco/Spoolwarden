"""The device, pairing, reader, preset-state and printer stores (T06-1): C01 C03 C05 C06 C07 C08 C11 C12 C13 C14 C15
C16 C17 C18 C19 C21 C36 S04.

Each row is what the PostgreSQL branch of the module that owns the store would have written. State files are chosen
as statexml chooses them (the XML form wins unless an older release changed the JSON form afterwards), without the
program's writes. A pairing code is not carried: the database keeps only its HMAC, which needs the master key."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .. import library
from . import core

HEX32 = re.compile(r"[0-9a-f]{32}")                      # the Hub's pairing id
HEX64 = re.compile(r"[0-9a-f]{64}")                      # an account hash
SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")            # a record id that may be named in the report
PRINTER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")          # printer.registry.printer_id
FAMILY = re.compile(r"[a-z][a-z0-9_-]{0,47}")            # printer.registry.family
ENTRY_ID = re.compile(r"[a-z0-9-]+--[a-z0-9-]+")         # profiles.library_local_entry.entry_id
REQUEST_STATES = ("committed", "pending", "approved", "fetched", "refused", "revoke_pending")  # station_request.state
REQUEST_SECRETS = ("secret", "token")                    # station request fields sealed under store C15
PRINTER_SECRETS = ("access_code", "api_key")             # printer fields sealed under store S04
DEVICE_TEXT = {"id": "device_id", "name": "name", "hash": "token_hash", "scope": "scope", "role": "role"}  # key: column
DEVICE_TIMES = {"paired": "paired_at", "last_seen": "last_seen_at", "expires": "expires_at",
                "claimed": "claimed_at"}                 # record time (epoch seconds): column
WIDGETS = ("start", "low", "summary", "usage", "checks", "environment")  # as setup_console.overview_layout.WIDGETS
BROWSER_LAYOUTS = ("browser", "browser-demo")            # layouts without an account: they live in a cookie
DOCUMENTS = (                                            # (store, file in the profiles folder, profiles.document row)
    ("C03", "owner-edits.json", "owner_edits"),
    ("C05", "current.json", "current"),
    ("C05", "deleted.json", "deleted"),
    ("C05", "build-state.json", "build_state"),
    ("C06", "installed.json", "installed"),
    ("C07", "updates.json", "updates"),
    ("C08", "pc-heartbeat.json", "pc_heartbeat"),
)
MAX_STATE = 64 << 20                                     # no state file read by the program is larger
MAX_READER_FILE = 256 * 1024                             # reader_tokens.MAX_FILE
MAX_CONFIG_FILE = 128 * 1024                             # reader_config.MAX_BYTES

BAD_FILE = "not a readable state file"                   # a damaged file
BAD_RECORD = "not a record this store holds"             # a record of the wrong shape
BAD_VALUE = "a value the database cannot store"          # NUL, lone surrogate or a number that is not finite
LINE_ID = "the line's id is missing or is not text"     # a lines row nothing can name: it stops the conversion (D537)
BAD_TIME = "a time is missing or not a time"             # an epoch value that cannot be used
TWICE = "a second record with this key"                  # a unique value used again
PAIRING_CODE = ("a pairing code is not carried over (it lasts minutes and is stored keyed with the master key); "
                "for one not used yet, issue a new one")   # C14
UNFINISHED = "an unfinished write beside the database"   # a journal or log that is not empty


class _Bad(Exception):
    """One record that cannot be imported; the text is its fixed reason."""


def _storable(value) -> bool:
    """Whether the database can hold the value: finite numbers, text without NUL or lone surrogates."""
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


def _keep(value):
    if not _storable(value):
        raise _Bad(BAD_VALUE)
    return value


def _text(value, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise _Bad(BAD_RECORD)
    return _keep(value)


def _at(value) -> datetime:
    """Epoch seconds as an aware time."""
    if type(value) not in (int, float):
        raise _Bad(BAD_TIME)
    try:
        return datetime.fromtimestamp(float(value), timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise _Bad(BAD_TIME) from None


def _place(name: str, kind: str, rid, number: int) -> str:
    """File name and record id; the position when the id is not one that may be printed."""
    safe = isinstance(rid, str) and SAFE_ID.fullmatch(rid)
    return f"{name} {kind} {rid}" if safe else f"{name} {kind} number {number}"


def _secret(store: str, key: str, value: str) -> core.Row:
    return core.Row("ops.sealed_secret", (store, key), {"store": store, "key": key, core.SECRET_COLUMN: value})


def _object(raw: bytes) -> dict | None:
    """The JSON object in `raw`, or None when it is not one."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _json_form(raw: bytes, kind: type):
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, kind) else None


def _without_version(data):
    return {k: v for k, v in data.items() if k != "version"} if isinstance(data, dict) else data


class _Found(tuple):
    """What `_state` found: (data, the file that holds it), and the damaged XML form passed over, or None."""
    torn: Path | None = None        # to be reported


def _state(path: Path, *, tag: str | None = None, kind: type = dict, keep_version: bool = False):
    """(data, the file that holds it) of the state file `path`, given by its JSON name; None when there is none.

    A recorded JSON form that is gone means the file was deleted. A damaged XML form gives way to a good JSON form, as
    in the program, and is marked `torn`; with no good form the file is refused. `kind` is dict or list."""
    xml = path.with_suffix(".xml")
    torn = None
    try:
        raw = core.read_bytes(xml, MAX_STATE)
    except core.Unreadable:
        raw, torn = None, xml
    if raw is not None:
        from ..profiles import statexml     # not at the top: it needs defusedxml
        try:
            if kind is list:
                statexml.loads_list(raw, tag or statexml.tag_of(path))
            else:
                statexml.loads(raw, tag or statexml.tag_of(path))
        except (statexml.StateXmlError, RecursionError):
            raw, torn = None, xml
    if raw is None:
        old = core.read_bytes(path, MAX_STATE)
        if old is None:
            if torn:
                raise core.Unreadable(BAD_FILE)
            return None
        data, holder = _json_form(old, kind), path
    else:
        from ..profiles import statexml     # not at the top: it needs defusedxml
        name = tag or statexml.tag_of(path)
        try:
            data = (statexml.loads_list(raw, name) if kind is list
                    else statexml.loads(raw, name, keep_version=keep_version))
        except (statexml.StateXmlError, RecursionError):
            raise core.Unreadable(BAD_FILE) from None
        holder = xml
        recorded = core.read_bytes(path.with_name(path.name + ".sha256"), MAX_STATE)
        if recorded and recorded.strip():
            old = core.read_bytes(path, MAX_STATE)
            if old is None:
                return None
            changed = hashlib.sha256(old).hexdigest().encode() != recorded.strip()
            newer = _json_form(old, kind) if changed else None
            if newer is not None and _without_version(newer) != _without_version(data):
                data = {"version": 1, **newer} if keep_version else newer
                holder = path
    if data is None:
        raise core.Unreadable(BAD_FILE)
    found = _Found((data, holder))
    found.torn = torn
    return found


def _entries(code: str, path: Path) -> Iterator[tuple[str, int, dict] | core.Refused]:
    """(file name, position, entry) of a state list file; anything that is not an object is refused."""
    try:
        found = _state(path, kind=list)
    except core.Unreadable as error:
        yield core.Refused(code, path.name, str(error))
        return
    if found is None:
        return
    if found.torn:
        yield core.Refused(code, found.torn.name, core.TORN)
    items, holder = found
    for number, item in enumerate(items, 1):
        if isinstance(item, dict):
            yield holder.name, number, item
        else:
            yield core.Refused(code, f"{holder.name} entry number {number}", BAD_RECORD)


# ---- C12: pairing_hub_id.xml (the program's last write leaves the JSON form under that name)

def _read_hub(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.state / "pairing_hub_id.xml"
    try:
        raw = core.read_bytes(path, MAX_STATE)
        if raw is None:
            return
        data = _object(raw)
        if data is None:
            from ..profiles import statexml     # not at the top: it needs defusedxml
            try:
                data = statexml.loads(raw, "hub")
            except (statexml.StateXmlError, RecursionError):
                raise core.Unreadable(BAD_FILE) from None
    except core.Unreadable as error:
        yield core.Refused("C12", path.name, str(error))
        return
    hub_id = data.get("id")
    if not isinstance(hub_id, str) or not HEX32.fullmatch(hub_id):
        yield core.Refused("C12", path.name, "not a Hub pairing id")
        return
    yield core.Row("devices.hub", (True,), {"singleton": True, "hub_id": hub_id})


# ---- C13: devices.xml

def _read_devices(source: core.Source) -> Iterator[core.Row | core.Refused]:
    ids, hashes = set(), set()              # the unique values already yielded
    entries = list(_entries("C13", source.state / "devices.json"))
    used = Counter(str(e[2].get("id")) for e in entries if not isinstance(e, core.Refused))    # records per id
    for item in entries:
        if isinstance(item, core.Refused):
            yield item
            continue
        name, number, record = item
        try:
            values = {column: _text(record.get(key), optional=key in ("scope", "role"))
                      for key, column in DEVICE_TEXT.items()}
            for key, column in DEVICE_TIMES.items():
                values[column] = None if record.get(key) is None else _at(record[key])
            values["body"] = _keep({k: v for k, v in record.items() if k not in DEVICE_TEXT and k not in DEVICE_TIMES})
            if not values["device_id"]:
                raise _Bad(BAD_RECORD)
            if values["device_id"] in ids or values["token_hash"] in hashes:
                raise _Bad(TWICE)
        except _Bad as bad:
            rid = record.get("id") if used[str(record.get("id"))] == 1 else None    # a repeated id names neither
            yield core.Refused("C13", _place(name, "device", rid, number), str(bad))
            continue
        ids.add(values["device_id"])
        hashes.add(values["token_hash"])
        yield core.Row("devices.paired_device", (values["device_id"],), values)


# ---- C14: pending.xml and spent.xml

def _read_codes(source: core.Source) -> Iterator[core.Refused]:
    for file in ("pending.json", "spent.json"):
        for item in _entries("C14", source.state / file):
            if isinstance(item, core.Refused):
                yield item
            else:
                yield core.Refused("C14", f"{item[0]} entry number {item[1]}", PAIRING_CODE)


# ---- C16: pc-sync-bindings.xml

def _read_bindings(source: core.Source) -> Iterator[core.Row | core.Refused]:
    for item in _entries("C16", source.state / "pc-sync-bindings.json"):
        if isinstance(item, core.Refused):
            yield item
            continue
        name, number, record = item
        try:
            session = _text(record.get("session"))
            values = {"session_hash": session, "device_id": _text(record.get("device"), optional=True),
                      "verified_at": _at(record.get("at"))}
        except _Bad as bad:
            yield core.Refused("C16", f"{name} entry number {number}", str(bad))
            continue
        yield core.Row("devices.pc_sync_binding", (session,), values)


# ---- C15: station-requests.xml

def _read_requests(source: core.Source) -> Iterator[core.Row | core.Refused]:
    open_requests: set[str] = set()         # request ids of the rows that are not waiting for a revocation
    for item in _entries("C15", source.state / "station-requests.json"):
        if isinstance(item, core.Refused):
            yield item
            continue
        name, number, record = item
        try:
            rid, request_id, state = _text(record.get("id")), _text(record.get("request_id")), record.get("state")
            if state not in REQUEST_STATES:
                raise _Bad("not a station request state")
            expires = _at(record.get("expires", 0))
            body = _keep({k: v for k, v in record.items() if k not in REQUEST_SECRETS})
            secrets = {k: _text(record[k]) for k in REQUEST_SECRETS if record.get(k) is not None}
            if state != "revoke_pending":
                if request_id in open_requests:
                    raise _Bad(TWICE)
                open_requests.add(request_id)
        except _Bad as bad:
            yield core.Refused("C15", _place(name, "request", record.get("id"), number), str(bad))
            continue
        # the row number is given (the position in the file): the sealed secrets are filed under it
        yield core.Row("devices.station_request", (number,),
                       {"row_id": number, "id": rid, "request_id": request_id, "state": state,
                        "expires_at": expires, "body": body})
        for field, value in secrets.items():
            yield _secret("C15", f"{number}:{field}", value)


# ---- C17 C18: web/reader_tokens and reader-seen

def _read_readers(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.state / "web" / "reader_tokens"
    known: set[str] = set()                 # token ids imported: a reader-seen row points at one
    try:
        raw = core.read_bytes(path, MAX_READER_FILE)
    except core.Unreadable as error:
        yield core.Refused("C17", path.name, str(error))
        raw = None
    if raw is not None:
        from .. import reader_tokens        # not at the top: it needs defusedxml
        try:
            tokens, next_id = reader_tokens.parse_tokens(raw)
        except reader_tokens.TokenFileError:
            yield core.Refused("C17", path.name, "not a readable reader token file")
        else:
            digests: set[str] = set()
            for number, token in enumerate(tokens, 1):
                tid = token["id"]
                if token["sha256"] in digests or not _storable(token):
                    reason = TWICE if token["sha256"] in digests else BAD_VALUE
                    yield core.Refused("C17", _place(path.name, "token", tid, number), reason)
                    continue
                digests.add(token["sha256"])
                known.add(tid)
                yield core.Row("devices.reader_token", (tid,),
                               {"token_id": tid, "name": token["name"], "token_sha256": token["sha256"],
                                "created_at": token["created"]})
            yield core.Row("devices.reader_token_counter", (True,), {"singleton": True, "next_id": next_id})
    yield from _read_seen(source.state / "reader-seen", known)


def _read_seen(path: Path, known: set[str]) -> Iterator[core.Row | core.Refused]:
    try:
        raw = core.read_bytes(path, MAX_READER_FILE)
    except core.Unreadable as error:
        yield core.Refused("C18", path.name, str(error))
        return
    if raw is None:
        return
    from .. import reader_tokens            # not at the top: it needs defusedxml
    from ..bridge import xmlfile
    try:
        root = xmlfile.fromstring(raw)
        if root.tag != "reader-seen":
            raise ValueError
    except Exception:   # noqa: BLE001 - ParseError, DTDForbidden, EntitiesForbidden
        yield core.Refused("C18", path.name, BAD_FILE)
        return
    for number, element in enumerate(root, 1):
        tid = element.get("id") or ""
        place = _place(path.name, "reader", tid, number)
        if element.tag != "reader" or not reader_tokens.TOKEN_ID.fullmatch(tid):
            yield core.Refused("C18", place, BAD_RECORD)
        elif tid not in known:
            yield core.Refused("C18", place, "no reader token with this id")
        else:
            build = element.get("build") or ""
            yield core.Row("devices.reader_seen", (tid,),
                           {"token_id": tid, "build": int(build) if reader_tokens.BUILD.fullmatch(build) else None,
                            "last_seen": (element.get("last-seen") or "")[:40]})


# ---- C19: reader-config.xml

def _read_config(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.state / "reader-config.xml"
    try:
        raw = core.read_bytes(path, MAX_CONFIG_FILE)
    except core.Unreadable as error:
        yield core.Refused("C19", path.name, str(error))
        return
    if raw is None:
        return
    from .. import reader_config, reader_tokens     # not at the top: they need defusedxml
    from ..bridge import xmlfile
    try:
        root = xmlfile.fromstring(raw)
        if root.tag != "reader-config":
            raise ValueError
    except Exception:   # noqa: BLE001 - ParseError, DTDForbidden, EntitiesForbidden
        yield core.Refused("C19", path.name, BAD_FILE)
        return
    for number, element in enumerate(root, 1):
        tid = element.get("id") or ""
        place = _place(path.name, "reader", tid, number)
        if element.tag != "reader" or not reader_tokens.TOKEN_ID.fullmatch(tid):
            yield core.Refused("C19", place, BAD_RECORD)
            continue
        try:
            version = max(0, int(element.get("config-version") or "0"))
        except ValueError:
            version = 0
        settings, resend = {}, False
        for position, child in enumerate(element, 1):
            sid, value = child.get("id") or "", child.get("value")
            spec = reader_config._SPEC_MAP.get(sid)
            usable = child.tag == "setting" and spec is not None
            if usable:
                values, dropped = reader_config._stored_values([(sid, value)])
                resend = resend or dropped
                settings.update(values)
                try:
                    reader_config._clean_value(spec, value)
                except reader_config.ReaderConfigError:
                    usable = False
                usable = usable and not dropped
            if not usable:
                yield core.Refused("C19", f"{place} setting number {position}", "not a known setting with a valid value")
        version += 1 if resend else 0       # as the program does on load: the reader must fetch the config again
        if version > 2**31 - 1 or not _storable(settings):
            yield core.Refused("C19", place, BAD_VALUE)
            continue
        yield core.Row("devices.reader_config", (tid,),
                       {"token_id": tid, "config_version": version, "ota_now": element.get("ota-now") == "1",
                        "reboot_now": element.get("reboot-now") == "1", "settings": settings})


# ---- C21: pins.xml

def _read_pins(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.state / "pins.xml"
    try:
        raw = core.read_bytes(path, MAX_STATE)
        if raw is None:
            return
        from ..bridge import xmlfile        # not at the top: it needs defusedxml
        try:
            root = xmlfile.fromstring(raw)
        except Exception:   # noqa: BLE001 - ParseError, DTDForbidden, EntitiesForbidden
            raise core.Unreadable(BAD_FILE) from None
    except core.Unreadable as error:
        yield core.Refused("C21", path.name, str(error))
        return
    for number, element in enumerate(root.iter("pin"), 1):
        kind, key, fp = element.get("kind"), element.get("key") or "", (element.get("fp") or "").lower()
        if kind not in ("tag", "reader") or not fp:
            yield core.Refused("C21", f"{path.name} pin number {number}", BAD_RECORD)
            continue
        yield core.Row("devices.endpoint_pin", (kind, key), {"kind": kind, "key": key, "fingerprint": fp})


# ---- C36: overview-layout.sqlite3

def _layout(raw) -> list[dict]:
    """The stored widgets as overview_layout.normalize gives them; _Bad when the program could not read them."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        raise _Bad("not a dashboard layout") from None
    if not isinstance(value, list) or len(value) > len(WIDGETS):
        raise _Bad("not a dashboard layout")
    out, seen = [], set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {"id", "visible"} or row["id"] not in WIDGETS \
                or row["id"] in seen or type(row["visible"]) is not bool:
            raise _Bad("not a dashboard layout")
        seen.add(row["id"])
        out.append({"id": row["id"], "visible": row["visible"]})
    return out + [{"id": key, "visible": True} for key in WIDGETS if key not in seen]


def _layout_rows(path: Path) -> list[tuple]:
    """(account, widgets) of the database, read without a lock or a journal."""
    if core.read_bytes(path) is None:
        return []
    for suffix in ("-wal", "-journal"):
        side = path.with_name(path.name + suffix)
        if side.exists() and side.stat().st_size:
            raise core.Unreadable(UNFINISHED)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='layouts'").fetchone():
                return []
            return db.execute("SELECT account, widgets FROM layouts ORDER BY account").fetchall()
    except sqlite3.Error:
        raise core.Unreadable("not a readable database") from None


def _read_layouts(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.state / "overview-layout.sqlite3"
    try:
        rows = _layout_rows(path)
    except core.Unreadable as error:
        yield core.Refused("C36", path.name, str(error))
        return
    for number, (account, widgets) in enumerate(rows, 1):
        place = f"{path.name} layout number {number}"
        if account in BROWSER_LAYOUTS:
            yield core.Refused("C36", place, "a browser layout: the database keeps account layouts only")
            continue
        try:
            if not isinstance(account, str) or not HEX64.fullmatch(account):
                raise _Bad("not an account layout")
            layout = _layout(widgets)
        except _Bad as bad:
            yield core.Refused("C36", place, str(bad))
            continue
        yield core.Row("devices.overview_layout", (account,), {"account_hash": account, "widgets": layout})


# ---- S04: printers.xml, and the printers.json an older release reads and writes

def _registry(source: core.Source) -> tuple[dict, str, list[core.Refused]]:
    """(printers by id, the file named in the report, notes) as bridge.registry reads them, without its writes."""
    xml, old = source.state / "printers.xml", source.state / "printers.json"
    raw, mirror = core.read_bytes(xml, MAX_STATE), core.read_bytes(old, MAX_STATE)
    if raw is None and mirror is None:
        return {}, "", []
    from ..bridge import registry           # not at the top: it needs defusedxml
    if raw is None:
        try:
            return registry._from_json(mirror), old.name, []
        except (ValueError, TypeError, AttributeError, RecursionError):
            raise core.Unreadable(BAD_FILE) from None
    try:
        printers, sha = registry._from_xml_sha(raw, xml)
    except Exception:   # noqa: BLE001 - ParseError, DTDForbidden, ValueError ...
        raise core.Unreadable(BAD_FILE) from None
    if mirror is None or (sha is not None and hashlib.sha256(mirror).hexdigest() == sha):
        return printers, xml.name, []
    try:
        bambu = {s: p for s, p in registry._from_json(mirror).items() if p.family == "bambu"}
    except (ValueError, TypeError, AttributeError, RecursionError):
        note = core.Refused("S04", old.name, "not a readable state file: printers.xml is used")
        return printers, xml.name, [note]
    mine = {s: p for s, p in printers.items() if p.family == "bambu"}
    if ({s: registry._old_view(p) for s, p in bambu.items()}
            == {s: registry._old_view(p) for s, p in mine.items()}):
        return printers, xml.name, []
    merged = {s: p for s, p in printers.items() if p.family != "bambu"}
    merged.update({s: p for s, p in bambu.items() if s not in merged})
    return merged, old.name, []


def _read_printers(source: core.Source) -> Iterator[core.Row | core.Refused]:
    try:
        printers, name, notes = _registry(source)
    except core.Unreadable as error:
        yield core.Refused("S04", "printers.xml", str(error))
        return
    yield from notes
    if not printers:
        return
    from ..bridge import registry
    for number, (pid, printer) in enumerate(printers.items(), 1):
        try:
            family = printer.family or "bambu"
            if not isinstance(pid, str) or not PRINTER_ID.fullmatch(pid) \
                    or not isinstance(family, str) or not FAMILY.fullmatch(family):
                raise _Bad("not a printer id and family")
            try:
                body = _keep(registry._db_body(printer))
            except (ValueError, TypeError, OverflowError):
                raise _Bad(BAD_RECORD) from None
            secrets = {k: _text(getattr(printer, k)) for k in PRINTER_SECRETS if getattr(printer, k)}
        except _Bad as bad:
            yield core.Refused("S04", _place(name, "printer", pid, number), str(bad))
            continue
        yield core.Row("printer.registry", (pid,), {"printer_id": pid, "family": family, "body": body})
        for field, value in secrets.items():
            yield _secret("S04", f"{pid}:{field}", value)


# ---- C01: profiles/lines.xml

def _read_lines(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.state / "profiles" / "lines.json"
    try:
        found = _state(path, keep_version=True)
        if found is None:
            return
        data, holder = found
        if not isinstance(data.get("lines"), list):
            raise core.Unreadable("not a lines file")
    except core.Unreadable as error:
        yield core.Refused("C01", path.name, str(error))
        return
    if found.torn:
        yield core.Refused("C01", found.torn.name, core.TORN)
    from ..profiles import lines            # not at the top: it needs defusedxml
    valid, invalid = {}, []
    used = Counter(r.get("line_id") for r in data["lines"] if isinstance(r, dict) and isinstance(r.get("line_id"), str))
    for number, record in enumerate(data["lines"], 1):
        line = lines._row(record)
        if isinstance(record, dict) and not isinstance(record.get("line_id"), str):
            yield core.Refused("C01", _place(holder.name, "line", None, number), LINE_ID, stops=True)
        elif not _storable(record):
            rid = record.get("line_id") if isinstance(record, dict) else None
            rid = rid if isinstance(rid, str) and used[rid] == 1 else None      # a repeated id names neither row
            yield core.Refused("C01", _place(holder.name, "line", rid, number), BAD_VALUE)
        elif line is None or line.line_id in valid:
            invalid.append(record)          # the program keeps such a row as it is
        else:
            valid[line.line_id] = line
    for line_id in sorted(valid):
        body = asdict(valid[line_id])
        yield core.Row("profiles.line", (line_id,),
                       {"line_id": line_id, "filament_id": body["filament_id"], "body": body})
    for seq, record in enumerate(invalid):
        yield core.Row("profiles.line_invalid", (seq,), {"seq": seq, "raw": json.dumps(record, ensure_ascii=False)})


# ---- C03 C05 C06 C07 C08: the other state files of the profiles folder

def _document(name: str, body: dict) -> core.Row:
    return core.Row("profiles.document", (name,), {"name": name, "body": body})


def _read_documents(source: core.Source) -> Iterator[core.Row | core.Refused]:
    folder = source.state / "profiles"
    for code, file, name in DOCUMENTS:
        try:
            found = _state(folder / file)
            if found is None:
                continue
            if not _storable(found[0]):
                raise core.Unreadable(BAD_VALUE)
        except core.Unreadable as error:
            yield core.Refused(code, file, str(error))
            continue
        if found.torn:
            yield core.Refused(code, found.torn.name, core.TORN)
        yield _document(name, found[0])
    yield from _read_flags(folder)


def _read_flags(folder: Path) -> Iterator[core.Row | core.Refused]:
    """The two flag files. Their record's time is the file's mtime, or the later time the request itself holds."""
    for file, name in (("rebuild-request", "rebuild_request"), ("restore-deleted", "restore_deleted")):
        path = folder / file
        try:
            raw = core.read_bytes(path, MAX_STATE)
            if raw is None:
                continue
            at = path.lstat().st_mtime
            body = {"at": at}
            if name == "rebuild_request" and raw.strip():     # an empty file is a bare touch: still a request
                data = _object(raw)
                if data is None or not _storable(data):
                    raise core.Unreadable(BAD_FILE)
                own = data.get("at")
                body = {**data, "at": max(float(own), at) if type(own) in (int, float) else at}
        except core.Unreadable as error:
            yield core.Refused("C05", file, str(error))
            continue
        yield _document(name, body)


# ---- C11: library-local/<vendor>/<product>.xml or .json

def _read_library(source: core.Source) -> Iterator[core.Row | core.Refused]:
    root = source.state / "library-local"
    try:
        vendors = core.entries(root)
    except core.Unreadable as error:
        yield core.Refused("C11", root.name, str(error))
        return
    for number, vendor in enumerate(vendors, 1):
        place = f"{root.name} folder number {number}"
        if vendor.is_symlink():
            yield core.Refused("C11", place, "a link instead of a folder")
            continue
        if not vendor.is_dir():
            continue                        # the program reads `<vendor>/<product>` only
        try:
            files = core.entries(vendor)
        except core.Unreadable as error:
            yield core.Refused("C11", place, str(error))
            continue
        for position, stem in enumerate(sorted({f.stem for f in files if f.suffix in (".xml", ".json")}), 1):
            entry_id = f"{vendor.name}--{stem}"
            named = f"{root.name} {entry_id}" if ENTRY_ID.fullmatch(entry_id) else f"{place} entry number {position}"
            try:
                if not ENTRY_ID.fullmatch(entry_id):
                    raise _Bad("not an entry file name")
                found = _state(vendor / f"{stem}.json", tag="entry")
                if found is None:
                    continue
                if found.torn:
                    yield core.Refused("C11", f"{named} XML form", core.TORN)
                entry = _keep(found[0])
                if library.validate(entry, local=True):
                    raise _Bad("not a valid library entry")
            except (_Bad, core.Unreadable) as bad:
                yield core.Refused("C11", named, str(bad))
                continue
            yield core.Row("profiles.library_local_entry", (entry_id,), {"entry_id": entry_id, "body": entry})


ADAPTERS: tuple[core.Adapter, ...] = (  # parents before children
    core.Adapter(("C12",), 1, ("devices.hub",), _read_hub),
    core.Adapter(("C13",), 1, ("devices.paired_device",), _read_devices),
    core.Adapter(("C14",), 1, ("devices.pairing_invite", "devices.pairing_spent_code"), _read_codes),
    core.Adapter(("C16",), 1, ("devices.pc_sync_binding",), _read_bindings),
    core.Adapter(("C15",), 1, ("devices.station_request", "ops.sealed_secret"), _read_requests),
    core.Adapter(("C17", "C18"), 1,
                 ("devices.reader_token", "devices.reader_token_counter", "devices.reader_seen"), _read_readers),
    core.Adapter(("C19",), 1, ("devices.reader_config",), _read_config),
    core.Adapter(("C21",), 1, ("devices.endpoint_pin",), _read_pins),
    core.Adapter(("C36",), 1, ("devices.overview_layout",), _read_layouts),
    core.Adapter(("S04",), 1, ("printer.registry", "ops.sealed_secret"), _read_printers),
    core.Adapter(("C01",), 1, ("profiles.line", "profiles.line_invalid"), _read_lines),
    core.Adapter(("C03", "C05", "C06", "C07", "C08"), 1, ("profiles.document",), _read_documents),
    core.Adapter(("C11",), 1, ("profiles.library_local_entry",), _read_library),
)
