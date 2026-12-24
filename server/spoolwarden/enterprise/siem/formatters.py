"""Declarative SIEM payload formatter registry (CEF/LEEF/JSON/JSON-v2/Syslog) and hash-chain export/verification."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Callable

from ... import event_kinds, events, iso_time
from .config import CERT_FIELDS, SECRET_FIELDS, URL_FIELDS, _int, _strip_crlf


def _cef_escape_header(value: str) -> str:
    return _strip_crlf(value).replace("\\", "\\\\").replace("|", "\\|")


def _cef_escape_ext(value: str) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("=", "\\=")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _leef_escape(value: str) -> str:
    return _strip_crlf(value).replace("\\", "\\\\").replace("|", "\\|").replace("\t", " ")


def _client_address(event: dict) -> str:
    """The client's address an event names (`ip`), or "" when it names none or it is no IP address."""
    raw = str((event.get("data") or {}).get("ip") or "").strip()
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return ""


def _format_cef(event: dict) -> str:
    kind = _cef_escape_header(str(event.get("kind") or "event"))
    ts = _cef_escape_ext(str(event.get("at") or event.get("ts") or ""))
    actor = event.get("actor") or {}
    subject = event.get("subject") or {}
    actor_name = _cef_escape_ext(str(actor.get("name") or actor.get("type") or ""))
    actor_type = _cef_escape_ext(str(actor.get("type") or ""))
    subj_id = _cef_escape_ext(str(subject.get("id") or ""))
    msg = _cef_escape_ext(json.dumps(event.get("data") or {}, separators=(",", ":"), default=str))
    src = _client_address(event)  # src is an address field: the client's, or left out
    return (
        f"CEF:0|ThompsonFab|Spoolwarden|1.0|{kind}|{kind}|5|rt={ts} suser={actor_name}"
        + (f" src={src}" if src else "")
        + f" cs1={subj_id} cs2={actor_type} cs2Label=actorType msg={msg}"
    )


def _format_leef(event: dict) -> str:
    kind = _leef_escape(str(event.get("kind") or "event"))
    ts = _leef_escape(str(event.get("at") or event.get("ts") or ""))
    actor = event.get("actor") or {}
    actor_name = _leef_escape(str(actor.get("name") or actor.get("type") or ""))
    src = _client_address(event)
    parts = [f"LEEF:2.0|ThompsonFab|Spoolwarden|1.0|{kind}|", f"devTime={ts}", f"usrName={actor_name}"]
    if src:
        parts.append(f"src={src}")
    return parts[0] + "\t".join(parts[1:])


def _format_json(event: dict) -> str:
    return json.dumps(event, separators=(",", ":"), default=str)


def _format_json_v2(event: dict) -> str:
    return json.dumps(
        {
            "schema": "sw-event-v2",
            "id": event.get("id"),
            "at": event.get("at") or event.get("ts"),
            "kind": event.get("kind"),
            "severity": event.get("severity"),
            "actor": event.get("actor") or {},
            "subject": event.get("subject") or {},
            "data": event.get("data") or {},
        },
        separators=(",", ":"),
        default=str,
    )


def _format_syslog(event: dict, fmt: str = "json") -> str:
    ts = _strip_crlf(str(event.get("at") or event.get("ts") or datetime.now(timezone.utc).isoformat())).replace(" ", "_")
    hostname = (_strip_crlf(socket.gethostname() or "localhost").split() or ["localhost"])[0]
    kind = _strip_crlf(str(event.get("kind") or "event")).replace(" ", "_")[:32] or "-"
    payload = _strip_crlf(_format_payload(event, fmt))
    return f"<134>1 {ts} {hostname} spoolwarden - {kind} - {payload}"


# Declarative formatter registry keyed by lowercase format name.
FORMATTERS: dict[str, Callable[[dict], str]] = {
    "cef": _format_cef,
    "leef": _format_leef,
    "json": _format_json,
    "json-v2": _format_json_v2,
    "syslog": lambda ev: _format_syslog(ev, "json"),
}


def _format_payload(event: dict, fmt: str) -> str:
    fn = FORMATTERS.get(str(fmt or "json").lower(), _format_json)
    return fn(event)


def _cert_fingerprints(v) -> str:
    """`sha256:<first 16 hex>` of each PEM certificate in `v` (a text or a list of texts), or "none"."""
    import base64

    texts = v if isinstance(v, list) else [v]
    out = []
    for t in texts:
        for body in re.findall(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", str(t or ""), re.S):
            try:
                der = base64.b64decode("".join(body.split()), validate=False)
            except ValueError:
                der = body.encode("utf-8")
            out.append("sha256:" + hashlib.sha256(der).hexdigest()[:16])
    return ",".join(out) or "none"


def _safe_url(v) -> str:
    """scheme://host:port of an address, nothing else (collectors carry tokens in the path and query); never raises."""
    if not v:
        return '""'
    try:
        u = urllib.parse.urlsplit(str(v))
        host = u.hostname or ""
        try:
            port = f":{u.port}" if u.port else ""
        except ValueError:
            port = ":(invalid port)"
        return f"{u.scheme}://{host}{port}" if u.scheme else "(not an address)"
    except ValueError:
        return "(not an address)"


def policy_changes(before: dict | None, after: dict | None, *, limit: int = 1500) -> str:
    """The changed policy fields as `section.field: old -> new` lines joined by "; " (what `enterprise.policy_changed`
    carries in `changes`). A field of SECRET_FIELDS is named without its values; certificates show as fingerprints;
    the webhook address without user info or query."""
    before, after = before or {}, after or {}
    parts: list[str] = []
    for section in sorted(set(before) | set(after)):
        b, a = before.get(section), after.get(section)
        if not isinstance(b, dict) and not isinstance(a, dict):
            if b != a:
                parts.append(f"{section}: {_short(b)} -> {_short(a)}")
            continue
        b, a = b if isinstance(b, dict) else {}, a if isinstance(a, dict) else {}
        for field in sorted(set(b) | set(a)):
            try:
                same = b.get(field) == a.get(field)
            except Exception:  # noqa: BLE001
                same = False
            if same:
                continue
            name = f"{section}.{field}"
            try:
                parts.append(_one_change(name, b.get(field), a.get(field)))
            except Exception:  # noqa: BLE001 - the event is never lost to how a value is shown
                parts.append(f"{name}: (changed)")
    text = "; ".join(parts)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _one_change(name: str, old, new) -> str:
    if name in SECRET_FIELDS:
        return f"{name}: (redacted) -> (redacted)"
    if name in CERT_FIELDS:
        return f"{name}: {_cert_fingerprints(old)} -> {_cert_fingerprints(new)}"
    if name in URL_FIELDS:
        return f"{name}: {_safe_url(old)} -> {_safe_url(new)}"
    return f"{name}: {_short(old)} -> {_short(new)}"


def _short(v) -> str:
    text = json.dumps(v, separators=(",", ":"), default=str, sort_keys=True) if not isinstance(v, str) else v
    text = _strip_crlf(text)
    return text if len(text) <= 120 else text[:117] + "..."


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else text


EXPORT_COLUMNS = ("id", "at", "kind", "actor_name", "subject_name", "details")
OUTSIDE_CHAIN = "outside-chain"  # prev_hash of an exported event written before chaining covered its kind (E10)
CHAIN_COLUMNS = ("prev_hash", "entry_hash", "payload")


def export_cells(ev: dict) -> dict:
    """The shown columns of one exported event, every one built from fields the hash covers (so `verify_chain` can
    build them again from `payload` and compare), as CSV-safe text."""
    from ... import alerts_api

    actor, subject = ev.get("actor") or {}, ev.get("subject") or {}
    title, text = alerts_api.words(ev)
    return {
        "id": _csv_safe(ev.get("id", "")),
        "at": _csv_safe(ev.get("at", "")),
        "kind": _csv_safe(ev.get("kind", "")),
        "actor_name": _csv_safe(actor.get("name") or actor.get("id") or actor.get("type") or ""),
        "subject_name": _csv_safe(subject.get("name") or subject.get("id") or ""),
        "details": _csv_safe(text or title),
    }


def _f_v2(text: str | None) -> str:
    """Byte-length-prefixed field encoding matching PostgreSQL `audit._f`."""
    s = "" if text is None else str(text)
    return f"{len(s.encode('utf-8'))}:{s}"


def _at_v2(at_val) -> str:
    if isinstance(at_val, datetime):
        dt = at_val.astimezone(timezone.utc) if at_val.tzinfo else at_val.replace(tzinfo=timezone.utc)
    else:
        dt = iso_time.parse_utc(str(at_val or ""))
        if dt is None:
            raise ValueError(f"invalid event timestamp: {at_val!r}")
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def payload_v2(ev: dict) -> bytes:
    """Byte-exact Python mirror of PostgreSQL `audit.payload_v2`."""
    sub = ev.get("subject") or {}
    act = ev.get("actor") or {}
    cond = ev.get("condition")
    cond_key = cond.get("key") if isinstance(cond, dict) else None
    cond_state = cond.get("state") if isinstance(cond, dict) else None
    undo_of = ev.get("undo_of")
    undo_txt = None if undo_of is None else str(int(undo_of))
    data = ev.get("data") or {}
    items = sorted(((str(k), "" if v is None else str(v)) for k, v in data.items()), key=lambda kv: kv[0])
    parts = [
        "sw-event-v2|",
        _f_v2(str(int(ev["id"]))),
        _f_v2(_at_v2(ev["at"])),
        _f_v2(str(ev["kind"])),
        _f_v2(str(ev["severity"])),
        _f_v2(str(sub.get("type") or "")),
        _f_v2(str(sub.get("id") or "")),
        _f_v2(str(sub.get("name") or "")),
        _f_v2(str(act.get("type") or "")),
        _f_v2(str(act.get("id") or "")),
        _f_v2(str(act.get("name") or "")),
        _f_v2(cond_key),
        _f_v2(cond_state),
        _f_v2(undo_txt),
        _f_v2(str(len(items))),
    ]
    for k, v in items:
        parts.append(_f_v2(k))
        parts.append(_f_v2(v))
    return "".join(parts).encode("utf-8")


def chain_hash_v2(prev_hash: str | bytes, payload: bytes) -> str:
    """Compute PostgreSQL `sha256(prev_hash_bytes || payload_v2)` as 64 lowercase hex characters."""
    prev_bytes = bytes.fromhex(prev_hash) if isinstance(prev_hash, str) else bytes(prev_hash)
    if len(prev_bytes) != 32:
        raise ValueError("prev_hash must be 32 bytes (64 hex chars)")
    return hashlib.sha256(prev_bytes + payload).hexdigest()


def _parse_payload_v2_body(raw: bytes | str) -> dict | None:
    """Decode `sw-event-v2|...` bytes back into an event body dict, or None if malformed."""
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    if not text.startswith("sw-event-v2|"):
        return None
    buf = text[len("sw-event-v2|"):].encode("utf-8")
    pos = 0

    def take() -> str | None:
        nonlocal pos
        colon = buf.find(b":", pos)
        if colon < 0:
            return None
        try:
            n = int(buf[pos:colon].decode("ascii"))
        except ValueError:
            return None
        start = colon + 1
        end = start + n
        if n < 0 or end > len(buf):
            return None
        pos = end
        return buf[start:end].decode("utf-8")

    fields = [take() for _ in range(14)]
    if any(f is None for f in fields):
        return None
    (eid_s, at_s, kind, sev, stype, sid, sname, atype, aid, aname, ckey, cstate, undo_s, count_s) = fields
    try:
        eid = int(eid_s)
        count = int(count_s)
    except ValueError:
        return None
    data: dict[str, str] = {}
    for _ in range(count):
        k, v = take(), take()
        if k is None or v is None:
            return None
        data[k] = v
    if pos != len(buf):
        return None
    # Normalize whole-second microsecond timestamps for export_cells parity
    at_norm = at_s[:-8] + "Z" if at_s.endswith(".000000Z") else at_s
    body: dict = {
        "id": eid,
        "at": at_norm,
        "kind": kind,
        "severity": sev,
        "subject": {"type": stype, "id": sid, "name": sname},
        "actor": {"type": atype, "id": aid, "name": aname},
        "data": data,
        "condition": {"key": ckey, "state": cstate} if ckey else None,
    }
    if undo_s:
        try:
            body["undo_of"] = int(undo_s)
        except ValueError:
            return None
    return body


def _verify_one_row(r: dict) -> tuple[bool, dict | None]:
    """Verify one chained row (v1 JSON or v2 PG/export); returns `(ok, parsed_event_body)`."""
    entry_hash = r.get("entry_hash")
    prev_hash = r.get("prev_hash", "")
    if not entry_hash or not isinstance(prev_hash, str):
        return False, None
    try:
        ver_raw = r.get("chain_version")
        chain_ver = int(ver_raw) if ver_raw not in (None, "") else None
    except (TypeError, ValueError):
        return False, None

    if "payload" in r:
        pay = r["payload"]
        if isinstance(pay, (bytes, bytearray)) or (isinstance(pay, str) and pay.startswith("sw-event-v2|")):
            pay_bytes = bytes(pay) if isinstance(pay, (bytes, bytearray)) else pay.encode("utf-8")
            try:
                if chain_hash_v2(prev_hash, pay_bytes) != entry_hash:
                    return False, None
            except ValueError:
                return False, None
            body = _parse_payload_v2_body(pay_bytes)
            if body is None or body.get("id") != int(r["id"]):
                return False, None
        else:
            if not isinstance(pay, str):
                return False, None
            try:
                body = json.loads(pay)
            except (TypeError, ValueError):
                return False, None
            if not isinstance(body, dict) or body.get("id") != int(r["id"]):
                return False, None
            if chain_ver == 2:
                try:
                    if chain_hash_v2(prev_hash, payload_v2(body)) != entry_hash:
                        return False, None
                except ValueError:
                    return False, None
            else:
                if events.chain_hash(prev_hash, pay) != entry_hash:
                    return False, None
        shown = {k: v for k, v in r.items() if k not in (*CHAIN_COLUMNS, "chain_version")}
        if set(shown) - set(EXPORT_COLUMNS):
            return False, None  # a column the hash does not cover
        expected = export_cells(body)
        if any(str(v) != (str(int(r["id"])) if k == "id" else expected[k]) for k, v in shown.items()):
            return False, None
        return True, body

    # Direct event dict form (read from PostgreSQL or file store without separate export payload column)
    if not {"id", "at", "kind", "severity", "subject", "actor", "data"} <= set(r):
        return False, None
    if chain_ver == 2:
        try:
            if chain_hash_v2(prev_hash, payload_v2(r)) != entry_hash:
                return False, None
        except ValueError:
            return False, None
    else:
        if events.chain_hash(prev_hash, events.chain_payload(r)) != entry_hash:
            return False, None
    return True, r


_SIEM_SLACK = timedelta(days=1)  # clock and heartbeat slack when comparing SIEM times with retention
_AUDIT_PART_RE = re.compile(r"^audit\.event_y(\d{4})m(\d{2})$")
AUDIT_KEEP_FLOOR_DAYS = 365  # the Enterprise retention floor (health.effective_audit_keep_days)


def anchor_time(a: dict) -> datetime | None:
    """The SIEM's time for an anchor: `received_at` when the anchor has one (the SIEM's own receipt time; then only
    that), else `at` (the time of the forwarded `siem.anchor` event as the SIEM holds it), as UTC; None when it does
    not parse."""
    key = "received_at" if a.get("received_at") else "at"
    return iso_time.parse_utc(str(a[key])) if a.get(key) else None


def usable_anchor_times(anchors: list[dict], now: datetime | None = None) -> list[datetime | None]:
    """`anchor_time` of each anchor (same order), or None where it cannot be used: later than the verification time
    plus the slack (a database writer can plant a chained `siem.anchor` row with any `at`, and the forwarder sends it
    as stored), or out of order (earlier than a usable time of an anchor with a lower `head_id`)."""
    limit = (now or datetime.now(timezone.utc)) + _SIEM_SLACK
    times: list[datetime | None] = [None] * len(anchors)
    latest: datetime | None = None
    for i in sorted(range(len(anchors)), key=lambda j: _int(anchors[j].get("head_id"), -1)):
        t = anchor_time(anchors[i])
        if t is None or t > limit or (latest is not None and t < latest):
            continue
        times[i] = latest = t
    return times


def _partition_end(part: str) -> datetime:
    m = _AUDIT_PART_RE.match(part)
    year, month = int(m.group(1)), int(m.group(2))
    return datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=timezone.utc)


def hole_note(first: int, last: int, record: int, kept: str = "", old: bool = False) -> str:
    """How a recorded gap is named to the owner. `kept`: the ids inside it that are there without a chain hash. `old`:
    a break older than the database heads (partition `events-old`)."""
    spans = _spans(kept) or []
    count = last - first + 1 - sum(b - a + 1 for a, b in spans)
    why = ("an earlier version's switch off of Enterprise leaves such a gap, and a removal looks the same here"
           if old else "the file store's record accounts for them")
    text = f"events {first} to {last} ({count} ids) are missing; {why}, recorded at event {record}"
    return text + (f"; not missing, kept without a chain hash: ids {kept}" if kept else "")


def unexplained_note(first: int, last: int, record: int, by: str, what: str = "link") -> str:
    """How an entry the owner's word let pass is named, for as long as its record is kept."""
    from ..store import trail_word

    ids = f"events {first} to {last}" if first <= last else f"before event {first}"
    why = ("these events may have been removed by someone, and nobody can tell afterwards"
           if what in trail_word.GAPS else trail_word.KINDS.get(what, what))
    return f"{ids}: not explained; {why}; accepted by {by}, recorded at event {record}"


def named_note(partition: str, ids: str, record: int) -> str:
    """How events that are named and not in the trail are told."""
    why = ("are in the event files and were not taken into the event trail" if partition == PASSED_PARTITION
           else "are named by the event files and are not in the event trail")
    return f"events {ids} {why}, recorded at event {record}"


def _spans(text: str) -> list[tuple[int, int]] | None:
    """The ascending ranges of "8-10,12", None when `text` is not that."""
    out: list[tuple[int, int]] = []
    for part in text.split(",") if text else []:
        found = re.fullmatch(r"([0-9]{1,19})(?:-([0-9]{1,19}))?", part)
        if found is None:
            return None
        low, high = int(found[1]), int(found[2] or found[1])
        if high < low or (out and low <= out[-1][1]):
            return None
        out.append((low, high))
    return out


def _broken_at(broken: list[int] | None, row: dict) -> bool:
    """False, with the id of the row the trail breaks at added to `broken`."""
    if broken is not None:
        broken.append(int(row["id"]))
    return False


def _prune_holds(rid: int, body: dict, rows: list[dict]) -> bool:
    """A verified chained `audit.pruned` event is a prune the retention rule allows: a monthly `audit.event` partition
    that had ended at least `keep_days` (>= the Enterprise floor) before the event's own time, the time not in the
    future; or the record of an imported file trail (`events-files`), written before any database-chained event the
    rows hold."""
    data = body.get("data") or {}
    part = str(data.get("partition") or "")
    if part == "events-files":
        return not any(int(r["id"]) < rid and not _is_file_row(r) for r in rows)
    m = _AUDIT_PART_RE.match(part)
    keep = _int(data.get("keep_days"), 0) or 0
    at = iso_time.parse_utc(str(body.get("at") or ""))
    if m is None or keep < AUDIT_KEEP_FLOOR_DAYS or at is None:
        return False
    year, month = int(m.group(1)), int(m.group(2))
    if not 1 <= month <= 12:
        return False
    try:  # a partition or keep_days no calendar holds is no prune
        month_end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=timezone.utc)
        return month_end + timedelta(days=keep) <= at <= datetime.now(timezone.utc) + timedelta(days=1)
    except (ValueError, OverflowError):
        return False


def _is_file_row(r: dict) -> bool:
    """A row the file store chained (chain_version 1): the only rows an honest `audit.chain_merge` branch holds."""
    ver = r.get("chain_version")
    return ver in (None, "") or _int(ver, 0) == 1


def _is_db_row(r: dict) -> bool:
    """A row hashed as the database chains it (chain_version 2, or a v2 export payload): only those can be an
    `audit.chain_merge`, `audit.pruned` or `audit.restored` the verifier acts on. A chain_version 1 row is the file
    store's, which the service writes, carried into the trail by the import."""
    pay = r.get("payload")
    if isinstance(pay, (bytes, bytearray)) or (isinstance(pay, str) and pay.startswith("sw-event-v2|")):
        return True
    return _int(r.get("chain_version"), 0) == 2


def _restore_erased(head: int, anchors: list[dict], bodies: dict[int, dict],
                    rows_by_id: dict[int, dict]) -> tuple[int, int, int] | None:
    """The verified chained `audit.restored` that erased anchored id `head`, as `(event id, erased_from, erased_to)`,
    or None. The restore's event follows the dump's head (`dump_chain_hash`), its erased range holds `head`, and the
    live head it names agrees with the SIEM: the newest anchor below the event is not past that head, and an anchor
    at the head's id has its hash."""
    for rid in sorted(bodies):
        body = bodies[rid]
        if rid <= head or body.get("kind") != "audit.restored" or not _is_db_row(rows_by_id[rid]):
            continue
        data = body.get("data") or {}
        lo, hi = _int(data.get("erased_from_id"), 0) or 0, _int(data.get("erased_to_id"), 0) or 0
        live_id, live_hash = _int(data.get("live_chain_id"), 0) or 0, str(data.get("live_chain_hash") or "")
        if not (0 < lo <= head <= live_id <= hi) or rows_by_id[rid].get("prev_hash") != data.get("dump_chain_hash"):
            continue
        below = [a for a in anchors if _int(a.get("head_id"), -1) < rid]
        newest = max(below, key=lambda a: _int(a.get("head_id"), -1))
        n_id = _int(newest.get("head_id"), -1)
        if n_id > live_id or (n_id == live_id and newest.get("head_hash") != live_hash):
            continue
        return rid, lo, hi
    return None


_HASH_RE = re.compile(r"[0-9a-f]{64}")   # a chain hash as text
HOLE_PARTITION = "events-hole"  # partition of the audit.pruned record of a gap the file store's retention left
HOLE_KEEP_FLOOR_DAYS = 30       # the file store never removes a month that ended less than this long ago
HEAD_PARTITION = "events-head"  # partition of the record of a file chain break at a database head (no retention rule)
UNEXPLAINED_PARTITION = "events-unexplained"    # record of a break the owner's word let pass
PASSED_PARTITION = "events-passed"      # record naming file events not taken into the trail; it accounts for nothing
LOST_PARTITION = "events-lost"          # record naming events a note or head names; it accounts for nothing
OLD_PARTITION = "events-old"    # partition of the record of a file chain break older than the heads (no retention rule)


def _hole(body: dict) -> tuple[int, int, str, str, str] | None:
    """The gap an `events-hole`, `events-head` or `events-old` record names as (first id, last id, hash before, hash after, the ids inside it kept
    without a hash), None when it names none."""
    data = body.get("data") or {}
    first, last = _int(data.get("first_id"), 0) or 0, _int(data.get("below_id"), 0) or 0
    before, after = str(data.get("before_hash") or ""), str(data.get("anchor_hash") or "")
    kept = str(data.get("unchained") or "")
    spans = _spans(kept)
    if spans is None or any(a < first or b > last for a, b in spans):
        return None
    removed = last - first + 1 - sum(b - a + 1 for a, b in spans)
    if (not 0 < first <= last or removed <= 0 or (_int(data.get("removed"), 0) or 0) != removed
            or (data.get("partition") == HOLE_PARTITION
                and (_int(data.get("keep_days"), 0) or 0) < HOLE_KEEP_FLOOR_DAYS)
            or not _HASH_RE.fullmatch(before) or not _HASH_RE.fullmatch(after)):
        return None
    return first, last, before, after, kept


def _failed_as(r: dict) -> str:
    """The kind of entry for a row that fails its own check."""
    if not all(_HASH_RE.fullmatch(str(r.get(k) or "")) for k in ("entry_hash", "prev_hash")):
        return "unhashed"
    texts = [str((r.get(who) or {}).get(k) or "") for who in ("subject", "actor") for k in ("id", "name")
             if isinstance(r.get(who), dict)]
    values = [str(v) for v in r["data"].values()] if isinstance(r.get("data"), dict) else []
    if any(len(t) == 1000 and t.endswith("...") for t in texts) \
            or any(len(v) == 4000 and v.endswith("...") for v in values) or len(values) == 32:
        return "too_long"
    return "changed"


def word_records(rows: list[dict]) -> list[dict]:
    """The values of each record of the owner's word that is a database row and matches its hash."""
    out = []
    for r in rows:
        if r.get("kind") == "audit.pruned" and r.get("entry_hash") and _is_db_row(r):
            ok, body = _verify_one_row(r)
            data = (body or {}).get("data") or {}
            if ok and data.get("partition") == UNEXPLAINED_PARTITION:
                out.append(data)
    return out


def failing_rows(rows: list[dict], accepted: set[tuple[str, str]]) -> list[dict]:
    """One entry for each row that fails by itself. What is told when the check of the links cannot run."""
    from ..store import trail_word

    out = []
    for r in rows:
        try:
            ok = _verify_one_row(r)[0] or r.get("prev_hash") == OUTSIDE_CHAIN
            kind = "" if ok else _failed_as(r)
        except Exception:  # noqa: BLE001 - a row that cannot be checked is listed too
            kind = "other"
        mark = trail_word.mark_of(r) if kind else ""
        if kind and (kind, mark) not in accepted:
            out.append(trail_word.entry(kind, int(r["id"]), int(r["id"]), mark=mark, since=r.get("at"), to=r.get("at")))
    return out


def verify_chain(rows: list[dict], anchors: list[dict] | None = None, *, whole: bool = False,
                 notes: list[str] | None = None, broken: list[int] | None = None,
                 breaks: list[dict] | None = None) -> bool:
    """Check exported or stored chained events across chain_version 1 (file store), chain_version 2 (PostgreSQL
    `audit.payload_v2`), cross-version transitions, and `audit.chain_merge` branch merges.

    `breaks`: everything that fails is added there as an entry (`trail_word.entry`) instead of failing, and the check
    goes on. A record of partition `events-unexplained` accounts for exactly the entry it names."""
    from ..store import trail_word

    left_out = [r for r in rows if r.get("prev_hash") == OUTSIDE_CHAIN and not r.get("entry_hash")]
    bare = [r for r in left_out if str(r.get("kind")) not in event_kinds.LATE_SECURITY_KINDS]    # hash taken off
    if bare and breaks is None:
        return False
    outside_ids = {int(r["id"]) for r in left_out}
    anchored_outside = any(_int(a.get("head_id"), -1) in outside_ids for a in anchors or [])
    if anchored_outside and breaks is None:
        return False
    rows = sorted(
        (r for r in rows if not (r.get("prev_hash") == OUTSIDE_CHAIN and not r.get("entry_hash"))),
        key=lambda r: int(r["id"]),
    )
    if not rows and not bare:
        if anchors and breaks is not None:
            breaks.append(trail_word.entry("anchor", 1, 0, mark=trail_word.mark_of(anchors)))
            return True
        return not anchors

    verified_bodies: dict[int, dict] = {}
    merges: list[tuple[int, dict, dict]] = []  # (merge_id, row, body)
    failed: list[tuple[dict, str, str, str]] = []    # (row, kind of entry, mark, detail) of rows that fail by themselves
    for r in rows:
        try:
            ok, body = _verify_one_row(r)
            kind, detail = "" if ok and body is not None else _failed_as(r), ""
            mark = trail_word.mark_of(r) if kind else ""
        except Exception as exc:  # noqa: BLE001 - whatever fails is an entry of the list
            body, kind, detail = None, "other", f"{type(exc).__name__}: {exc}"
            mark = trail_word.mark_of([trail_word.mark_of(r), trail_word.other_mark(exc)])
        if kind:
            failed.append((r, kind, mark, detail))
            continue
        rid = int(r["id"])
        verified_bodies[rid] = body
        if body.get("kind") == "audit.chain_merge" and _is_db_row(r):
            merges.append((rid, r, body))
    failed += [(r, "unhashed", trail_word.mark_of(r), "") for r in bare]

    accepted: dict[tuple[str, str, int, int], tuple[int, dict]] = {}    # gap the owner's word let pass -> record
    marked: dict[tuple[str, str], tuple[int, dict]] = {}    # other entry the word let pass -> record
    named: list[tuple[int, str, str]] = []      # (record id, partition, ids) of events named and not in the trail
    cuts: list[tuple[int, int, str]] = []       # (record id, events removed, last hash removed) of dropped months
    rows_by_id = {int(r["id"]): r for r in rows}
    for rid, body in sorted(verified_bodies.items()):
        data = body.get("data") or {}
        if body.get("kind") != "audit.pruned" or not _is_db_row(rows_by_id[rid]):
            continue
        part, what = str(data.get("partition")), str(data.get("what") or "link")
        if part == UNEXPLAINED_PARTITION:
            if what in trail_word.GAPS:
                key = (str(data.get("before_hash") or ""), str(data.get("anchor_hash") or ""),
                       _int(data.get("first_id"), 0) or 0, _int(data.get("below_id"), -1))
                accepted[key] = (rid, data)
            else:
                marked[what, str(data.get("mark") or "")] = (rid, data)
        elif part in (PASSED_PARTITION, LOST_PARTITION):
            named.append((rid, part, str(data.get("ids") or "")))
        elif _AUDIT_PART_RE.match(part):
            cuts.append((rid, _int(data.get("removed"), 0) or 0, str(data.get("anchor_hash") or "")))

    def stops(kind: str, row: dict, first: int, last: int, mark: str, detail: str = "", **gap) -> bool:
        """True when the check ends here. Else: the entry is listed, unless the word let it pass before."""
        if (kind, mark) in marked:
            return False
        if breaks is None:
            _broken_at(broken, row)
            return True
        gap.setdefault("to", row.get("at") or "")
        gap.setdefault("since", row.get("at") or "")
        breaks.append(trail_word.entry(kind, first, last, mark=mark, detail=detail, **gap))
        return False

    def merge_stops(row: dict) -> bool:
        return stops("merge", row, int(row["id"]), int(row["id"]), trail_word.mark_of(row))

    def anchor_stops(anchor: dict) -> bool:
        """A failed anchor: the answer is no, or it is one entry of the list."""
        if breaks is None:
            return True
        head = _int(anchor.get("head_id"), 0) or 0
        breaks.append(trail_word.entry("anchor", head, head, mark=trail_word.mark_of(anchor)))
        return False

    if anchored_outside and any(anchor_stops(a) for a in anchors or [] if _int(a.get("head_id"), -1) in outside_ids):
        return False

    for r, kind, mark, detail in failed:
        if stops(kind, r, int(r["id"]), int(r["id"]), mark, detail):
            return False
    # a row without a hash is no link of the chain: the gap it leaves is told beside it
    rows = [r for r in rows if r.get("entry_hash") and isinstance(r.get("prev_hash"), str)]
    if not rows:
        return True

    first = int(rows[0]["id"])
    first_prev = rows[0].get("prev_hash", "")
    holes: dict[int, tuple[int, int, str, str, str]] = {}    # record id -> the gap it names
    for rid, body in sorted(verified_bodies.items()):
        if (body.get("kind") != "audit.pruned"
                or str((body.get("data") or {}).get("partition")) not in (HOLE_PARTITION, HEAD_PARTITION, OLD_PARTITION)):
            continue
        found = _hole(body) if _is_db_row(rows_by_id[rid]) else None
        if (found is None or rid <= found[1] or any(found[0] <= i <= found[1] for i in verified_bodies)
                or any(found[0] <= i <= found[1] and not any(a <= i <= b for a, b in _spans(found[4]))
                       for i in outside_ids)
                or any(found[0] <= h[1] and h[0] <= found[1] for h in holes.values())):
            if stops("record", rows_by_id[rid], rid, rid, trail_word.mark_of(rows_by_id[rid])):
                return False
            continue
        holes[rid] = found
    unused = set(holes)         # records that have not accounted for a gap yet
    known = ([(rid, h[0], h[1], h[2], h[3]) for rid, h in holes.items()]      # gaps a record names
             + [(rid, key[2], key[3], key[0], key[1]) for key, (rid, _data) in accepted.items()])

    def grown(low: int, high: int, before: str, after: str) -> int | None:
        """The record of a named gap that retention has since widened to `low`..`high`: every id more was removed by a
        month dropped after that record, and on a side where it grew the gap meets what such a drop removed last."""
        for rid, f, l, was_before, was_after in sorted(known):
            later = [(count, anchor) for pid, count, anchor in cuts if pid > rid]
            extra = (high - low) - (l - f)
            anchors_cut = {anchor for _c, anchor in later}
            if low <= f and l <= high and 0 < extra <= sum(count for count, _a in later) \
                    and (low == f or not was_before or was_before in anchors_cut) \
                    and (after == was_after if high == l else after in anchors_cut):
                return rid
        return None

    anchor_list = list(anchors or [])
    a_times = usable_anchor_times(anchor_list)
    held = sorted(
        (_int(a.get("head_id"), -1), a_times[i])
        for i, a in enumerate(anchor_list)
        if _int(a.get("head_id"), -1) in rows_by_id
        and rows_by_id[_int(a.get("head_id"), -1)].get("entry_hash") == a.get("head_hash")
    )
    siem_checked = whole and bool(anchor_list)
    pruned_below = 0
    start_hashes = {events.ZERO_HASH}
    prunes: list[tuple[int, int, int, datetime | None, bool]] = []
    for rid, body in verified_bodies.items():
        if body.get("kind") != "audit.pruned" or not _is_db_row(rows_by_id[rid]):
            continue
        p_data = body.get("data") or {}
        below = _int(p_data.get("below_id"), 0) or 0
        if not (0 < below < first and _prune_holds(rid, body, rows)):
            continue
        files = str(p_data.get("partition") or "") == "events-files"
        keep = max(_int(p_data.get("keep_days"), 0) or 0, AUDIT_KEEP_FLOOR_DAYS)
        told = next((t for h, t in held if h >= rid and t is not None), None)
        if siem_checked:
            if told is None:
                continue  # the SIEM holds no time for a head that covers this prune
            if not files and _partition_end(str(p_data.get("partition"))) + timedelta(days=keep) > told + _SIEM_SLACK:
                continue  # by the SIEM's clock the partition was not yet past retention
        prunes.append((rid, below, keep, told, files))
        pruned_below = max(pruned_below, below)
        if p_data.get("anchor_hash"):
            start_hashes.add(str(p_data["anchor_hash"]))
    for last, before, after in sorted([(h[1], h[2], h[3]) for h in holes.values()]
                                      + [(k[3], k[0], k[1]) for k in accepted]):
        if first == last + 1 and before in start_hashes:    # retention has since removed what came before the gap
            start_hashes.add(after)
    if whole and first_prev not in start_hashes and ("", first_prev, 1, first - 1) not in accepted \
            and grown(1, first - 1, "", first_prev) is None:
        # the oldest kept row follows nothing the trail accounts for
        if breaks is None:
            return _broken_at(broken, rows[0])
        breaks.append(trail_word.entry("start", 1, first - 1, after=first_prev, to=rows[0].get("at")))
    if whole and notes is not None and first_prev != events.ZERO_HASH and not any(
        not files and str((verified_bodies[p_id].get("data") or {}).get("anchor_hash") or "") == first_prev
        for p_id, _below, _keep, _told, files in prunes
    ):
        notes.append(
            f"the trail starts at the imported file-store history (event {first}); the file store, which "
            "the service writes, cannot prove what it held before"
        )

    by_id: dict[int, dict] = {}
    seen_hashes: dict[str, int] = {events.ZERO_HASH: 0}
    prev = None
    pending_merge: tuple[int, dict, dict] | None = None
    consumed_merges: set[int] = set()

    for r in rows:
        rid = int(r["id"])
        r_prev = r.get("prev_hash", "")
        gap = None
        if prev is not None and r_prev != prev["entry_hash"] and pending_merge is None:
            gap = next((h for h in sorted(unused) if holes[h][2] == prev["entry_hash"] and holes[h][3] == r_prev
                        and int(prev["id"]) + 1 == holes[h][0] and holes[h][1] + 1 == rid), None)
        wider = None
        if gap is None and prev is not None and r_prev != prev["entry_hash"] and pending_merge is None:
            wider = grown(int(prev["id"]) + 1, rid - 1, prev["entry_hash"], r_prev)
        if gap is not None:
            unused.discard(gap)
        elif wider is not None:
            unused.discard(wider)
        elif prev is not None and r_prev != prev["entry_hash"]:
            matched = None
            for m_id, m_row, m_body in merges:
                if pending_merge is not None or m_id <= rid or m_id in consumed_merges:
                    continue
                m_data = m_body.get("data") or {}
                if m_data.get("db_head_hash") == prev["entry_hash"] and m_data.get("file_base_hash") == r_prev:
                    base_id = _int(m_data.get("file_base_id"), 0) or 0
                    if r_prev in seen_hashes:
                        based = base_id <= 0 or seen_hashes[r_prev] in (0, base_id)
                    else:
                        based = r_prev == first_prev or (whole and 0 < base_id <= pruned_below)
                    if based:
                        matched = (m_id, m_row, m_body)
                        break
            if matched is not None:
                pending_merge = matched
                consumed_merges.add(matched[0])
            elif (prev["entry_hash"], r_prev, int(prev["id"]) + 1, rid - 1) not in accepted:
                if breaks is None:
                    return _broken_at(broken, r)
                breaks.append(trail_word.entry("link", int(prev["id"]) + 1, rid - 1, before=prev["entry_hash"],
                                               after=r_prev, since=prev.get("at"), to=r.get("at")))
        if pending_merge is not None and rid == pending_merge[0]:
            m_data = pending_merge[2].get("data") or {}
            if prev is None or r_prev != prev["entry_hash"] or m_data.get("file_head_hash") != prev["entry_hash"]:
                if merge_stops(r):
                    return False
            pending_merge = None
        elif pending_merge is not None and not _is_file_row(r):
            if merge_stops(r):      # a branch of database rows: a merge cannot account for it
                return False
            pending_merge = None
        by_id[rid] = r
        seen_hashes[r["entry_hash"]] = rid
        prev = r

    if pending_merge is not None and merge_stops(rows[-1]):
        return False
    for rid in sorted(unused):  # a record that accounts for nothing is only one whose gap lies before the trail's start
        if holes[rid][1] >= first and stops("record", rows_by_id[rid], rid, rid, trail_word.mark_of(rows_by_id[rid])):
            return False
    if notes is not None:
        notes.extend(hole_note(holes[rid][0], holes[rid][1], rid, holes[rid][4],
                               (verified_bodies[rid].get("data") or {}).get("partition") == OLD_PARTITION)
                     for rid in sorted(holes))
        told = [(rid, key[2], key[3], data) for key, (rid, data) in accepted.items()]
        told += [(rid, _int(data.get("first_id"), 0) or 0, _int(data.get("below_id"), 0) or 0, data)
                 for rid, data in marked.values()]
        notes.extend(unexplained_note(low, high, rid, str(data.get("by") or ""), str(data.get("what") or "link"))
                     for rid, low, high, data in sorted(told, key=lambda item: item[0]))
        notes.extend(named_note(part, ids, rid) for rid, part, ids in named)

    last = int(rows[-1]["id"])
    for a in anchor_list:
        head = _int(a.get("head_id"), -1)
        if head < first:
            continue
        if head > last:
            if anchor_stops(a):
                return False  # the chain ends before an event the SIEM was told of
            continue
        row = by_id.get(head)
        if row is None:
            if any(key[2] <= head <= key[3] for key in accepted):
                if notes is not None:
                    notes.append(f"anchored event {head} lies in a gap accepted as not explained")
                continue
            restored = _restore_erased(head, anchor_list, verified_bodies, rows_by_id)
            if restored is None:
                if anchor_stops(a):
                    return False
                continue
            if notes is not None:
                notes.append(
                    f"anchored event {head} was erased by the restore recorded at event {restored[0]} "
                    f"(events {restored[1]} to {restored[2]})"
                )
            continue
        if row["entry_hash"] != a.get("head_hash"):
            if anchor_stops(a):
                return False
    if whole:
        for i, a in enumerate(anchor_list):
            head = _int(a.get("head_id"), -1)
            if head >= first or any(key[2] <= head <= key[3] for key in accepted):
                continue
            a_at = a_times[i]
            if a_at is None or not any(
                not files and below >= head and told is not None and a_at + timedelta(days=keep) <= told + _SIEM_SLACK
                for _p_id, below, keep, told, files in prunes
            ):
                if anchor_stops(a):
                    return False
    return True
