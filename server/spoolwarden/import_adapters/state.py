"""The state files of the Hub's operational stores (T06-1): O06 to O15 and O23 to O29.

Each row is what the PostgreSQL branch of the module that owns the store would have written. A time the file holds as
seconds or ISO text becomes an aware time; a column that keeps the exact number keeps it. No source here needs a time
it does not hold, so no file time is read. A calendar day is yielded as ISO text, which the column takes."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from datetime import date, datetime, timezone

from .. import alert_delivery, alerts, operational_state, printer_care_baseline, telemetry_pages
from .. import telemetry_projection_pages
from ..iso_time import parse_utc
from . import core

_HEX = re.compile(r"[0-9a-f]{64}")                      # a SHA-256 in lower case
_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,95}")           # a rule, action, argument or task name
_INVALID = object()                                     # a time that cannot be read; no column accepts it
_ALWAYS = "a field is missing or holds a value the column cannot take"  # the reason of a row that does not fit
_NOT_RECORD = "not a record of this store"              # the reason of a record with the wrong shape
_UNKNOWN_FIELD = "holds a field that is not known"      # the reason of a record with more than the program writes
_VERSION = "not a file version this import reads"       # the reason of a file with another version
_NAMED = "not a file name this store writes"            # the reason of a stray file in a store's folder
UNNAMED = "nothing on this Hub names whose file this is"  # a scoped file no scope and inventory generation gives
_MISSING_PAGE = "the page the index names is missing"   # the reason of a dangling page reference
_NO_INDEX = "no readable index names this page"         # the reason of a page whose index is gone or damaged

_COLUMNS = {  # table -> column -> kind; a kind that ends in "?" also takes NULL
    "ops.rule_cursor": {"singleton": "bool", "event_id": "big"},
    "ops.rule_intent": {"rule": "text", "event_id": "big", "action": "text", "arguments": "json", "status": "text",
                        "definition": "text?", "event_digest": "text?", "reason": "text?"},
    "ops.digest_schedule": {"user_ref": "text", "cadence": "text", "quiet": "json?", "since": "time?",
                            "period": "day?", "start_date": "day?", "inbox_ref": "text?"},
    "ops.maintenance_attempt": {"task_key": "text", "revision": "int", "attempted_at": "time"},
    "ops.assurance_setting": {"singleton": "bool", "enabled": "bool"},
    "ops.assurance_sample": {"bucket": "big", "at": "time", "authority": "text", "document": "json"},
    "ops.command_barrier": {"printer_ref": "text", "wall": "real", "mark": "real?"},
    "ops.printer_maintenance_request": {"singleton": "bool", "requested_at": "real"},
    "ops.printer_maintenance_publication": {"singleton": "bool", "sampled": "real?", "sampled_mark": "real?"},
    "ops.printer_maintenance_status": {"printer_id": "text", "family": "text", "state": "text?", "online": "bool?",
                                       "observed": "real?", "mark": "real?"},
    "monitoring.sample": {"metric": "text", "source": "text", "value": "real", "at": "time", "observation": "json?"},
    "monitoring.observation_day": {"utc_day": "int", "source": "text", "metric": "text", "samples": "int",
                                   "valid": "int", "minimum": "real?", "maximum": "real?", "first_received": "time?",
                                   "last_received": "time?", "projection": "json?"},
    "monitoring.observation_cursor": {"source": "text", "epoch": "text", "sequence": "big"},
    "monitoring.projection_evidence": {
        "utc_day": "int", "source": "text", "receiver": "text", "epoch": "text", "sequence": "big",
        "binding_revision": "int", "location": "text?", "observed_at": "time", "received_at": "time",
        "quality": "text", "humidity_pct": "real?", "temperature_c": "real?", "transition": "text?",
        "reference": "text?", "policy_revision": "int?", "policy_authority": "text?"},
    "monitoring.sensor_binding": {
        "device": "text", "revision": "int", "scope": "text", "epoch": "text", "model": "text?", "firmware": "text?",
        "location": "text?", "reference": "text?", "contact": "text?", "battery": "json?", "calibration": "json?",
        "effective_at": "time"},
    "monitoring.battery_state": {"device": "text", "epoch": "text", "sequence": "big", "low": "bool",
                                 "reported_at": "time", "last_low_at": "time?", "policy": "json?",
                                 "pending_incident": "text?"},
    "monitoring.drying_session": {
        "scope": "text", "authority": "text", "id": "text", "spool_ids": "bigs", "temperature_kind": "text?",
        "temperature_c": "real?", "dryer_location": "text?", "source": "text?", "state": "text", "started_at": "time",
        "ended_at": "time?", "duration_seconds": "int?", "outcome": "text?"},
    "monitoring.environment_policy": {"scope": "text", "authority": "text", "revision": "int", "document": "json"},
    "monitoring.alert_settings": {"singleton": "bool", "document": "json"},
    "monitoring.alert_schedule": {"user_ref": "text", "schedule": "json"},
    "printer.care_record": {"printer_id": "text", "version": "int", "document": "json"},
    "printer.care_entry": {"printer_id": "text", "kind": "text", "entry_id": "text", "at": "real", "body": "json"},
    "printer.care_meter_reading": {"printer_id": "text", "unit": "text", "at": "real", "total": "real",
                                   "source": "text"},
    "printer.observed_interval": {"printer_ref": "text", "started_at": "real", "ended_at": "real", "state": "text"},
    "printer.observed_total": {"printer_ref": "text", "busy_seconds": "real?"},
}


# ---------------------------------------------------------------- values

def _plain(value) -> bool:
    """Whether the database can hold this JSON value: finite numbers, and text without NUL or lone surrogates."""
    if value is None or isinstance(value, (bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return "\x00" not in value
    if isinstance(value, list):
        return all(map(_plain, value))
    return isinstance(value, dict) and all(_plain(k) and _plain(v) for k, v in value.items())


def _integer(value, bits) -> bool:
    return type(value) is int and -(1 << bits - 1) <= value < 1 << bits - 1


def _fits(kind, value) -> bool:
    if value is None:
        return kind.endswith("?")
    kind = kind.rstrip("?")
    if kind == "text":
        return isinstance(value, str) and _plain(value)
    if kind == "bool":
        return type(value) is bool
    if kind in ("int", "big"):
        return _integer(value, 32 if kind == "int" else 64)
    if kind == "real":
        return type(value) in (int, float) and -1e308 < value < 1e308
    if kind == "time":
        return isinstance(value, datetime)
    if kind == "day":
        try:
            return date.fromisoformat(value).isoformat() == value
        except (TypeError, ValueError):
            return False
    if kind == "bigs":
        return isinstance(value, list) and all(_integer(item, 64) for item in value)
    return _plain(value)


def _seconds(value):
    """The aware time of Unix seconds; None stays None."""
    if value is None:
        return None
    if type(value) not in (int, float):
        return _INVALID
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return _INVALID


def _iso(value):
    """The aware time of ISO text; None stays None."""
    if value is None:
        return None
    parsed = parse_utc(value)
    return _INVALID if parsed is None else parsed


def _row(code, place, table, keys, values):
    """The row, or why it cannot be stored. `keys` are the values that make it unique."""
    if all(_fits(kind, values.get(name)) for name, kind in _COLUMNS[table].items() if name in values
           or not kind.endswith("?")):
        return core.Row(table, keys, values)
    return core.Refused(code, place, _ALWAYS)


def _shape(code, place, record, known):
    """Why this is not a record with only the known fields, or None."""
    if not isinstance(record, dict):
        return core.Refused(code, place, _NOT_RECORD)
    if set(record) - set(known):
        return core.Refused(code, place, _UNKNOWN_FIELD)
    return None


# ---------------------------------------------------------------- files

def _load(code, path):
    """(value,) of a JSON state file, a Refused when it cannot be used, None when it is not there."""
    try:
        data = core.read_bytes(path, operational_state.MAX_BYTES)
        return None if data is None else (json.loads(data.decode("utf-8")),)
    except core.Unreadable as exc:
        return core.Refused(code, path.name, str(exc))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return core.Refused(code, path.name, "not valid JSON")


def _names(code, folder):
    """The paths of a folder, or one Refused when it cannot be listed."""
    try:
        return core.entries(folder)
    except core.Unreadable as exc:
        return [core.Refused(code, folder.name, str(exc))]


def _files(code, folder, pattern, stray=r".*\.json"):
    """(path, match) of the store's files. A file that matches `stray` but not `pattern` is refused."""
    for path in _names(code, folder):
        if isinstance(path, core.Refused):
            yield path
            continue
        match = re.fullmatch(pattern, path.name)
        if match:
            yield path, match
        elif re.fullmatch(stray, path.name):
            yield core.Refused(code, path.name, _NAMED)


# ---------------------------------------------------------------- O06 rule journal

def _scalar(value) -> bool:
    return (value is None or type(value) is bool or (type(value) is str and len(value) <= 512)
            or (type(value) is int and abs(value) <= 10**15) or (type(value) is float and math.isfinite(value)))


def _intent(row, cursor) -> bool:
    """The checks the journal makes of one pending intent before it uses it."""
    named = lambda value: isinstance(value, str) and _NAME.fullmatch(value) is not None
    arguments = row.get("arguments")
    return (row.get("status") in ("pending", "claimed", "denied")
            and type(row.get("event_id")) is int and 0 < row["event_id"] <= cursor
            and named(row.get("rule")) and named(row.get("action"))
            and isinstance(arguments, list) and len(arguments) <= 16
            and all(isinstance(pair, list) and len(pair) == 2 and named(pair[0]) and _scalar(pair[1])
                    for pair in arguments)
            and all(row.get(key) is None or isinstance(row[key], str) and _HEX.fullmatch(row[key])
                    for key in ("definition", "event_digest")))


def _rules(source):
    path = source.state / "operational-rules.json"
    found = _load("O06", path)
    if not isinstance(found, tuple):
        if found:
            yield found
        return
    from .. import rule_journal

    state = found[0]
    if not isinstance(state, dict) or state.get("version") != 1:
        yield core.Refused("O06", path.name, _VERSION)
        return
    cursor, pending = state.get("cursor"), state.get("pending")
    if not _integer(cursor, 64) or cursor < 0 or not isinstance(pending, list) or len(pending) > 1000:
        yield core.Refused("O06", path.name, _NOT_RECORD)
        return
    if set(state) - {"version", "cursor", "pending"}:
        yield core.Refused("O06", path.name, _UNKNOWN_FIELD)
    yield _row("O06", path.name, "ops.rule_cursor", (True,), {"singleton": True, "event_id": cursor})
    fields = ("rule", "event_id", "action", "arguments", "status", "definition", "event_digest")  # as stored
    for index, row in enumerate(pending):
        place = f"{path.name} pending {index}"
        refused = _shape("O06", place, row, fields + ("reason",))
        if refused or not _intent(row, cursor):
            yield refused or core.Refused("O06", place, _NOT_RECORD)
            continue
        yield _row("O06", place, "ops.rule_intent", (row["rule"], row["event_id"]),
                   {**{key: row.get(key) for key in fields}, "reason": rule_journal.reason_of(row.get("reason"))})


# ---------------------------------------------------------------- O07 O08 telemetry history, O09 evidence

_INDEX = "telemetry-history.json"                       # the telemetry index in the state folder


def _index(code, path):
    """(value,) of the telemetry index with its pages unpacked as (document, pages, tail), a Refused, or None."""
    found = _load(code, path)
    if not isinstance(found, tuple):
        return found
    try:
        return ((found[0], *telemetry_pages.unpack(found[0])),)
    except ValueError:
        return core.Refused(code, path.name, "not a telemetry index")


def _buckets(code, document):
    """(day, source, bucket) of the index's daily observation buckets, and a Refused for each that is none."""
    days = document.get("observation_days", {})
    if not isinstance(days, dict):
        yield core.Refused(code, f"{_INDEX} observation_days", _NOT_RECORD)
        return
    for number, (day, series) in enumerate(sorted(days.items())):
        place = f"{_INDEX} observation day {number}"
        if not re.fullmatch(r"[0-9]{1,9}", day) or not isinstance(series, dict):
            yield core.Refused(code, place, _NOT_RECORD)
            continue
        for position, (name, bucket) in enumerate(sorted(series.items())):
            if isinstance(bucket, dict):
                yield int(day), name, bucket
            else:
                yield core.Refused(code, f"{place} source {position}", _NOT_RECORD)


def _telemetry(source):
    path = source.state / _INDEX
    found = _index("O07", path)
    if not isinstance(found, tuple):
        if found:
            yield found
        for item in _names("O08", source.state):
            if isinstance(item, core.Refused):
                yield item
            elif re.fullmatch(re.escape(_INDEX) + r"\.page-[0-9]{2}", item.name):
                yield core.Refused("O08", item.name, _NO_INDEX)
        return
    document, pages, tail = found[0]
    if set(document) - {"version", "samples", "pages", "tail", "observation_days", "observation_cursors"}:
        yield core.Refused("O07", path.name, _UNKNOWN_FIELD)
    seen = Counter()  # (metric, source, seconds) -> rows so far: the database numbers the rows itself

    def sample(code, place, row):
        refused = _shape(code, place, row, ("metric", "source", "value", "at", "observation"))
        if refused:
            return refused
        values = {"metric": row.get("metric"), "source": row.get("source"), "value": row.get("value"),
                  "at": _seconds(row.get("at")), "observation": row.get("observation")}
        if not isinstance(values["source"], str) or len(values["source"]) > 128:
            return core.Refused(code, place, _ALWAYS)
        natural = (str(values["metric"]), values["source"], str(row.get("at")))
        seen[natural] += 1
        return _row(code, place, "monitoring.sample", (*natural, seen[natural]), values)

    for slot, skip in pages:
        page = telemetry_pages.page_path(path, slot)
        held = _load("O08", page)
        if not isinstance(held, tuple):
            yield held or core.Refused("O08", page.name, _MISSING_PAGE)
            continue
        if not isinstance(held[0], list) or len(held[0]) != telemetry_pages.PAGE:
            yield core.Refused("O08", page.name, "not a full page")
            continue
        for index, row in enumerate(held[0][skip:], skip):
            yield sample("O08", f"{page.name} row {index}", row)
    for index, row in enumerate(tail):
        yield sample("O07", f"{path.name} row {index}", row)

    counted = ("metric", "samples", "valid", "minimum", "maximum")  # bucket fields stored as they are
    times = ("first_received", "last_received")                     # bucket fields stored as times
    carried = ("projection_copy", "projection_from")                # bucket fields of the `projection` column
    for item in _buckets("O07", document):
        if isinstance(item, core.Refused):
            yield item
            continue
        day, name, bucket = item
        place = f"{path.name} observation day {day} source {name!r}"
        refused = _shape("O07", place, bucket, (*counted, *times, *carried))
        yield refused or _row("O07", place, "monitoring.observation_day", (day, name), {
            "utc_day": day, "source": name, **{key: bucket.get(key) for key in counted},
            **{key: _seconds(bucket.get(key)) for key in times},
            "projection": {key: bucket[key] for key in carried if key in bucket} or None})

    cursors = document.get("observation_cursors", {})
    if not isinstance(cursors, dict):
        yield core.Refused("O07", f"{path.name} observation_cursors", _NOT_RECORD)
        return
    for index, (name, cursor) in enumerate(sorted(cursors.items())):
        place = f"{path.name} observation cursor {index}"
        if not isinstance(cursor, list) or len(cursor) != 2:
            yield core.Refused("O07", place, _NOT_RECORD)
            continue
        yield _row("O07", place, "monitoring.observation_cursor", (name,),
                   {"source": name, "epoch": cursor[0], "sequence": cursor[1]})


def _evidence(source):
    path = source.state / _INDEX
    pattern = re.escape(_INDEX) + r"\.projection-[0-9]+-[0-9a-f]{64}-[01]"  # a projection copy
    found = _index("O09", path)
    if not isinstance(found, tuple):
        for item in _names("O09", source.state):
            if isinstance(item, core.Refused):
                yield item
            elif re.fullmatch(pattern, item.name):
                yield core.Refused("O09", item.name, _NO_INDEX)
        return
    for item in _buckets("O09", found[0][0]):
        if isinstance(item, core.Refused):
            yield item
            continue
        day, name, bucket = item
        if "projection_copy" not in bucket:
            continue
        copy = bucket["projection_copy"]
        if type(copy) is not int or copy not in (0, 1) or not _plain(name):
            yield core.Refused("O09", f"{path.name} observation day {day}", _NOT_RECORD)
            continue
        page = path.with_name(f"{path.name}.projection-{day}-{hashlib.sha256(name.encode()).hexdigest()}-{copy}")
        held = _load("O09", page)
        if not isinstance(held, tuple):
            yield held or core.Refused("O09", page.name, _MISSING_PAGE)
            continue
        if not isinstance(held[0], list) or not 1 <= len(held[0]) <= 1024:
            yield core.Refused("O09", page.name, "not a projection page")
            continue
        for index, row in enumerate(held[0]):
            yield _projected(f"{page.name} row {index}", day, name, row)


def _projected(place, day, name, row):
    refused = _shape("O09", place, row, telemetry_projection_pages.FIELDS)
    if refused:
        return refused
    values = {key: row.get(key) for key in telemetry_projection_pages.FIELDS if key != "observed_at_estimate"}
    values.update(utc_day=day, source=name, observed_at=_seconds(row.get("observed_at_estimate")),
                  received_at=_seconds(row.get("received_at")),
                  quality="" if row.get("quality") is None else row["quality"])
    return _row("O09", place, "monitoring.projection_evidence",
                (name, str(values["epoch"]), str(values["sequence"]), str(values["receiver"])), values)


# ---------------------------------------------------------------- O10 to O13 environment

def _bound(source):
    """The sensor file as {device: versions}, or a Refused, or None."""
    path = source.state / "environment" / "sensors.json"
    found = _load("O10", path)
    if not isinstance(found, tuple):
        return found
    return found[0] if isinstance(found[0], dict) else core.Refused("O10", path.name, _NOT_RECORD)


def _sensors(source):
    data = _bound(source)
    if not isinstance(data, dict):
        if data:
            yield data
        return
    fields = tuple(_COLUMNS["monitoring.sensor_binding"])  # a stored version has exactly the columns
    for number, (device, versions) in enumerate(data.items()):
        if not isinstance(versions, list):
            yield core.Refused("O10", f"sensors.json device {number}", _NOT_RECORD)
            continue
        for index, row in enumerate(versions):
            place = f"sensors.json device {number} version {index}"
            refused = _shape("O10", place, row, fields)
            if refused or row.get("device") != device:
                yield refused or core.Refused("O10", place, _NOT_RECORD)
                continue
            yield _row("O10", place, "monitoring.sensor_binding", (device, row.get("revision")),
                       {**row, "effective_at": _iso(row.get("effective_at"))})


def _batteries(source):
    path = source.state / "environment" / "battery.json"
    found = _load("O11", path)
    if not isinstance(found, tuple):
        if found:
            yield found
        return
    if not isinstance(found[0], dict):
        yield core.Refused("O11", path.name, _NOT_RECORD)
        return
    fields = ("sequence", "epoch", "low", "reported_at", "policy", "last_low_at", "pending")  # as the file has them
    for number, (device, row) in enumerate(found[0].items()):
        place = f"{path.name} device {number}"
        refused = _shape("O11", place, row, fields)
        yield refused or _row("O11", place, "monitoring.battery_state", (device,), {
            "device": device, "epoch": row.get("epoch"), "sequence": row.get("sequence"), "low": row.get("low"),
            "reported_at": _seconds(row.get("reported_at")), "last_low_at": _seconds(row.get("last_low_at")),
            "policy": row.get("policy"), "pending_incident": row.get("pending")})


def _user_ids():
    """The ids of every account in the identity store, disabled ones too; none on a Hub without a database. Read from
    the database, not the source folders: a signed-in user's files carry only a hash of the id (F86)."""
    from ..enterprise.store import conninfo

    if not conninfo.database_xml_path().exists():
        return ()
    from ..enterprise.store.repos import users
    from ..enterprise.store.restore.models import _build_conninfo_for_role, _connect

    with _connect(_build_conninfo_for_role("helper_w")[0], autocommit=True) as connection:
        return users.all_ids(connection)


def _owners(source):
    """File stem -> (scope, inventory authority), for every pair the Hub can name.

    A scoped file is named by the hash of its pair. The authorities are the stored inventory generations; the scopes
    are the workshop, every scope a sensor binding names and every account of the identity store."""
    scopes, authorities = {"workshop", *(f"user:{user_id}" for user_id in _user_ids())}, set()
    data = _bound(source)
    for versions in data.values() if isinstance(data, dict) else ():
        for row in versions if isinstance(versions, list) else ():
            if isinstance(row, dict) and isinstance(row.get("scope"), str) and _plain(row["scope"]):
                scopes.add(row["scope"])
    for path in _names("O12", source.state / "inventory-epochs"):
        if isinstance(path, core.Refused):
            continue
        try:
            value = (core.read_bytes(path, 64) or b"").decode("ascii")
        except (core.Unreadable, UnicodeDecodeError):
            continue  # a scoped file that needs it is refused below
        if _HEX.fullmatch(value):
            authorities.add(value)
    return {hashlib.sha256(f"{scope}:{authority}".encode()).hexdigest(): (scope, authority)
            for scope in scopes for authority in authorities}


def _scoped(code, source, folder):
    """(file name, scope, authority, content) of the scoped files of an environment folder."""
    owners = None
    for item in _files(code, source.state / "environment" / folder, r"([0-9a-f]{64})\.json"):
        if isinstance(item, core.Refused):
            yield item
            continue
        path, match = item
        owners = _owners(source) if owners is None else owners
        if match[1] not in owners:
            yield core.Refused(code, path.name, UNNAMED, stops=True)    # never left out unsaid (D732)
            continue
        found = _load(code, path)
        if isinstance(found, tuple) and isinstance(found[0], dict):
            yield path.name, *owners[match[1]], found[0]
        else:
            yield found if isinstance(found, core.Refused) else core.Refused(code, path.name, _NOT_RECORD)


def _drying(source):
    fields = ("spool_ids", "temperature_kind", "temperature_c", "dryer_location", "id", "source", "state",
              "started_at", "ended_at", "duration_seconds", "outcome")  # a stored session
    for item in _scoped("O12", source, "drying"):
        if isinstance(item, core.Refused):
            yield item
            continue
        name, scope, authority, sessions = item
        for number, (sid, record) in enumerate(sessions.items()):
            place = f"{name} session {number}"
            refused = _shape("O12", place, record, fields)
            if refused or record.get("id") != sid:
                yield refused or core.Refused("O12", place, _NOT_RECORD)
                continue
            yield _row("O12", place, "monitoring.drying_session", (scope, authority, sid), {
                **record, "scope": scope, "authority": authority, "started_at": _iso(record.get("started_at")),
                "ended_at": _iso(record.get("ended_at"))})


def _policies(source):
    for item in _scoped("O13", source, "policies"):
        if isinstance(item, core.Refused):
            yield item
            continue
        name, scope, authority, document = item
        yield _row("O13", name, "monitoring.environment_policy", (scope, authority), {
            "scope": scope, "authority": authority, "revision": document.get("revision"), "document": document})


# ---------------------------------------------------------------- O14 O15 alerts

def _alerts(source):
    path = source.state / alerts.FILE
    try:
        data = core.read_bytes(path, operational_state.MAX_BYTES)
        if data is None:
            return
        document = alerts.from_xml(data)
    except core.Unreadable as exc:
        yield core.Refused("O14", path.name, str(exc))
        return
    except alerts.AlertsError:
        yield core.Refused("O14", path.name, "not an alerts file the program accepts")
        return
    from defusedxml.ElementTree import fromstring  # as `from_xml` does: only a source that is there needs it
    for index, element in enumerate(fromstring(data, forbid_dtd=True).findall("type")):
        if element.get("key") not in document["types"]:
            yield core.Refused("O14", f"{path.name} type {index}", "an alert type this version does not know")
    yield _row("O14", path.name, "monitoring.alert_settings", (True,), {"singleton": True, "document": document})


def _schedules(source):
    for item in _files("O15", source.state, r"alert-schedule-([0-9a-f]{64})\.json", r"alert-schedule-.*\.json"):
        if isinstance(item, core.Refused):
            yield item
            continue
        path, match = item
        found = _load("O15", path)
        if not isinstance(found, tuple):
            if found:
                yield found
            continue
        refused = _shape("O15", path.name, found[0], ("version", "schedule"))
        if refused or found[0].get("version") != 1:
            yield refused or core.Refused("O15", path.name, _VERSION)
            continue
        try:
            schedule = alert_delivery.schedule(found[0].get("schedule"))
        except ValueError:
            yield core.Refused("O15", path.name, "not a schedule the program accepts")
            continue
        yield _row("O15", path.name, "monitoring.alert_schedule", (match[1],),
                   {"user_ref": match[1], "schedule": schedule})


# ---------------------------------------------------------------- O23 O24 digests and maintenance

def _map(code, path, field):
    """The `field` map of a version 1 file; yields refusals and returns the map, empty when unusable."""
    found = _load(code, path)
    if not isinstance(found, tuple):
        if found:
            yield found
        return {}
    state = found[0]
    if not isinstance(state, dict) or state.get("version") != 1 or not isinstance(state.get(field), dict):
        yield core.Refused(code, path.name, _VERSION)
        return {}
    if set(state) - {"version", field}:
        yield core.Refused(code, path.name, _UNKNOWN_FIELD)
    return state[field]


def _digests(source):
    path = source.state / "workshop-digests.json"
    users = yield from _map("O23", path, "users")
    for number, (owner, spec) in enumerate(users.items()):
        place = f"{path.name} user {number}"
        refused = _shape("O23", place, spec, ("cadence", "quiet", "since", "period", "start", "inbox"))
        if refused or not _HEX.fullmatch(owner) or spec.get("cadence") not in ("daily", "weekly"):
            yield refused or core.Refused("O23", place, _NOT_RECORD)
            continue
        yield _row("O23", place, "ops.digest_schedule", (owner,), {
            "user_ref": owner, "cadence": spec["cadence"], "quiet": spec.get("quiet"),
            "since": _seconds(spec.get("since")), "period": spec.get("period"), "start_date": spec.get("start"),
            "inbox_ref": spec.get("inbox")})


def _maintenance(source):
    path = source.state / "maintenance-schedule.json"
    tasks = yield from _map("O24", path, "tasks")
    for number, (key, row) in enumerate(tasks.items()):
        place = f"{path.name} task {number}"
        refused = _shape("O24", place, row, ("revision", "attempted_at"))
        if (refused or not _NAME.fullmatch(key) or type(row.get("revision")) is not int
                or not 1 <= row["revision"] <= 1_000_000 or type(row.get("attempted_at")) not in (int, float)
                or not 0 <= row["attempted_at"] <= 10**12):
            yield refused or core.Refused("O24", place, _NOT_RECORD)
            continue
        yield _row("O24", place, "ops.maintenance_attempt", (key,), {
            "task_key": key, "revision": row["revision"], "attempted_at": _seconds(row["attempted_at"])})


# ---------------------------------------------------------------- O25 O26 printers

_SPLIT = ("completions", "downtime", "failures", "capability_history", "meter_history")  # not part of the document


def _care(source):
    for item in _files("O25", source.state / "printer-care", r"([0-9a-f]{64})\.json"):
        if isinstance(item, core.Refused):
            yield item
            continue
        path, match = item
        found = _load("O25", path)
        if not isinstance(found, tuple):
            if found:
                yield found
            continue
        state = found[0]
        pid = state.get("printer") if isinstance(state, dict) else None
        if (not isinstance(pid, str) or not _plain(pid) or hashlib.sha256(pid.encode()).hexdigest() != match[1]
                or state.get("version") != 1):
            yield core.Refused("O25", path.name, "not the record of the printer this file is named for")
            continue
        yield _row("O25", path.name, "printer.care_record", (pid,), {
            "printer_id": pid, "version": 1, "document": {k: v for k, v in state.items() if k not in _SPLIT}})
        yield from _care_entries(path.name, pid, state)
        yield from _care_readings(path.name, pid, state.get("meter_history", {}))


def _care_entries(name, pid, state):
    for field, kind in (("completions", "completion"), ("downtime", "downtime"), ("failures", "failure"),
                        ("capability_history", "capability")):
        rows = state.get(field, {} if field == "failures" else [])
        if not isinstance(rows, dict if field == "failures" else list):
            yield core.Refused("O25", f"{name} {field}", _NOT_RECORD)
            continue
        for index, (entry, body) in enumerate(rows.items() if field == "failures" else enumerate(rows)):
            place = f"{name} {field} {index}"
            if not isinstance(body, dict):
                yield core.Refused("O25", place, _NOT_RECORD)
                continue
            entry = entry if field == "failures" else body.get("id")
            yield _row("O25", place, "printer.care_entry", (pid, kind, str(entry)),
                       {"printer_id": pid, "kind": kind, "entry_id": entry, "at": body.get("at"), "body": body})


def _care_readings(name, pid, histories):
    if not isinstance(histories, dict):
        yield core.Refused("O25", f"{name} meter_history", _NOT_RECORD)
        return
    for number, (unit, record) in enumerate(histories.items()):
        place = f"{name} meter history {number}"
        try:
            printer_care_baseline.restore_history(pid, unit, record)
        except (ValueError, TypeError):
            yield core.Refused("O25", place, "not a meter history the program accepts")
            continue
        seen = []  # readings already yielded: the same reading twice is one row, as in the database
        for index, row in enumerate(record["readings"]):
            if row in seen:
                continue
            seen.append(row)
            yield _row("O25", f"{place} reading {index}", "printer.care_meter_reading",
                       (pid, unit, row["at"], row["source"]), {"printer_id": pid, "unit": unit, **row})


def _observed(source):
    for item in _files("O26", source.state / "printer-observations", r"([0-9a-f]{64})\.json"):
        if isinstance(item, core.Refused):
            yield item
            continue
        path, match = item
        found = _load("O26", path)
        if not isinstance(found, tuple):
            if found:
                yield found
            continue
        data = found[0]
        refused = _shape("O26", path.name, data, ("version", "intervals", "busy_seconds"))
        if refused or data.get("version") != 1 or not isinstance(data.get("intervals"), list):
            yield refused or core.Refused("O26", path.name, _VERSION)
            continue
        for index, interval in enumerate(data["intervals"]):
            place = f"{path.name} interval {index}"
            if (not isinstance(interval, list) or len(interval) != 3
                    or interval[2] not in ("busy", "idle", "offline", "online", "fault")):
                yield core.Refused("O26", place, _NOT_RECORD)
                continue
            start, end, state = interval
            yield _row("O26", place, "printer.observed_interval", (match[1], start if _fits("real", start) else index),
                       {"printer_ref": match[1], "started_at": start, "ended_at": end, "state": state})
        if "busy_seconds" in data:
            yield _row("O26", f"{path.name} busy_seconds", "printer.observed_total", (match[1],),
                       {"printer_ref": match[1], "busy_seconds": data["busy_seconds"]})


# ---------------------------------------------------------------- O27 assurance, O28 barriers, O29 maintenance state

def _assurance(source):
    path = source.state / "operations-assurance.json"
    found = _load("O27", path)
    if not isinstance(found, tuple):
        if found:
            yield found
        return
    data = found[0]
    refused = _shape("O27", path.name, data, ("enabled", "samples"))
    if refused or not isinstance(data.get("samples", []), list):
        yield refused or core.Refused("O27", path.name, _NOT_RECORD)
        return
    yield _row("O27", path.name, "ops.assurance_setting", (True,),
               {"singleton": True, "enabled": data.get("enabled") is True})
    for index, row in enumerate(data.get("samples", [])):
        place = f"{path.name} sample {index}"
        at = row.get("at") if isinstance(row, dict) else None
        if not _fits("real", at) or _seconds(at) is _INVALID:
            yield core.Refused("O27", place, _NOT_RECORD)
            continue
        bucket = int(at // 21600)  # one sample in six hours, as the program keeps them
        yield _row("O27", place, "ops.assurance_sample", (bucket,),
                   {"bucket": bucket, "at": _seconds(at), "authority": row.get("authority"), "document": row})


def _barriers(source):
    pattern = r"command-([0-9a-f]{64})(\.mark)?\.json"  # the barrier, and the mark beside it
    files = {}  # printer reference -> {"" or ".mark": path}
    for item in _files("O28", source.state / "work-admission", pattern, r"command-.*\.json"):
        if isinstance(item, core.Refused):
            yield item
        else:
            files.setdefault(item[1][1], {})[item[1][2] or ""] = item[0]
    for ref, paths in sorted(files.items()):
        wall = mark = None
        if "" in paths:
            found = _load("O28", paths[""])
            if isinstance(found, core.Refused):
                yield found
            elif found and _fits("real", found[0]):
                wall = found[0]
            else:
                yield core.Refused("O28", paths[""].name, _NOT_RECORD)
        if ".mark" in paths:
            found = _load("O28", paths[".mark"])
            if isinstance(found, core.Refused):
                yield found
            elif (wall is not None and found and isinstance(found[0], dict) and found[0].get("wall") == wall
                    and _fits("real", found[0].get("mark"))):
                mark = found[0]["mark"]
            else:
                yield core.Refused("O28", paths[".mark"].name, "this mark does not belong to a readable barrier")
        if wall is not None:
            yield _row("O28", paths[""].name, "ops.command_barrier", (ref,),
                       {"printer_ref": ref, "wall": wall, "mark": mark})


def _printer_state(source):
    path = source.state / "printer-maintenance-request.json"
    found = _load("O29", path)
    if isinstance(found, core.Refused):
        yield found
    elif found:
        yield _row("O29", path.name, "ops.printer_maintenance_request", (True,),
                   {"singleton": True, "requested_at": found[0]})
    path = source.state / "printer-maintenance-status.json"
    found = _load("O29", path)
    if not isinstance(found, tuple):
        if found:
            yield found
        return
    data = found[0]
    refused = _shape("O29", path.name, data, ("sampled", "sampled_mark", "printers"))
    if refused or not isinstance(data.get("printers", {}), dict):
        yield refused or core.Refused("O29", path.name, _NOT_RECORD)
        return
    yield _row("O29", path.name, "ops.printer_maintenance_publication", (True,), {
        "singleton": True, "sampled": data.get("sampled"), "sampled_mark": data.get("sampled_mark")})
    fields = ("family", "state", "online", "observed", "mark")  # the columns of a printer's status
    for number, (pid, row) in enumerate(data.get("printers", {}).items()):
        place = f"{path.name} printer {number}"
        refused = _shape("O29", place, row, fields)
        yield refused or _row("O29", place, "ops.printer_maintenance_status", (pid,),
                              {"printer_id": pid, **{key: row.get(key) for key in fields}})


ADAPTERS: tuple[core.Adapter, ...] = (  # in import order: the bindings before what reads them
    core.Adapter(("O06",), 1, ("ops.rule_cursor", "ops.rule_intent"), _rules),
    core.Adapter(("O07", "O08"), 1, ("monitoring.sample", "monitoring.observation_day",
                                     "monitoring.observation_cursor"), _telemetry),
    core.Adapter(("O09",), 1, ("monitoring.projection_evidence",), _evidence),
    core.Adapter(("O10",), 1, ("monitoring.sensor_binding",), _sensors),
    core.Adapter(("O11",), 1, ("monitoring.battery_state",), _batteries),
    core.Adapter(("O12",), 1, ("monitoring.drying_session",), _drying),
    core.Adapter(("O13",), 1, ("monitoring.environment_policy",), _policies),
    core.Adapter(("O14",), 1, ("monitoring.alert_settings",), _alerts),
    core.Adapter(("O15",), 1, ("monitoring.alert_schedule",), _schedules),
    core.Adapter(("O23",), 1, ("ops.digest_schedule",), _digests),
    core.Adapter(("O24",), 1, ("ops.maintenance_attempt",), _maintenance),
    core.Adapter(("O25",), 1, ("printer.care_record", "printer.care_entry", "printer.care_meter_reading"), _care),
    core.Adapter(("O26",), 1, ("printer.observed_interval", "printer.observed_total"), _observed),
    core.Adapter(("O27",), 1, ("ops.assurance_setting", "ops.assurance_sample"), _assurance),
    core.Adapter(("O28",), 1, ("ops.command_barrier",), _barriers),
    core.Adapter(("O29",), 1, ("ops.printer_maintenance_request", "ops.printer_maintenance_publication",
                               "ops.printer_maintenance_status"), _printer_state),
)
