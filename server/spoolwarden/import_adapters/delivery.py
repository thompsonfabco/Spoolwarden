"""Import adapters for the delivery stores (T06-1): push subscriptions (O16, C34), webhook rules and deliveries
(O20, O21), intake share state (O22) and print-management webhooks (O42).

The web unit's event hand-over files (O18, O19) have no adapter: they stay files in ENTERPRISE_PG
(`datastore_mode.PG_FILE_EXCEPTIONS`), so they need no rows.

Rows are what the PostgreSQL branch of each store writes. Nothing here enforces the count caps of the program."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..web import push
from . import core, events

PUSH = ("O16", "C34")               # the subscriptions and their keys: one file
HOOKS = ("O20", "O21")              # webhook rules and their deliveries: one database
SHARE = "O22"                       # intake share state
PM = "O42"                          # print-management webhooks
HISTORY = "intake-history"          # intake_history.HISTORY (not imported: that module needs defusedxml)
RECORD_ID = re.compile(r"[0-9a-f]{12}")             # intake_history.ID
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")        # a record id that may be named in the report
STATES = ("ready", "sending", "delivered", "denied", "revoked", "dead")  # delivery.webhook_delivery.state
QUEUED = ("queued", "retrying")     # statuses of a print-management delivery in the queue
DEAD_LETTER = "dead_letter"         # status of a print-management delivery in the dead letters
MAX_BODY = 16384                    # octets delivery.pm_webhook_delivery.body holds
MAX_INT = 2**31 - 1                 # largest value of an integer column
MAX_BIGINT = 2**63 - 1              # largest value of a bigint column


class _Bad(Exception):
    """A record that cannot be a row; the text is a fixed reason."""


def _text(value, *, optional: bool = False) -> str | None:
    """`value` as a text column takes it."""
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise _Bad("a text field is missing or not text")
    if "\x00" in value or any("\ud800" <= c <= "\udfff" for c in value):
        raise _Bad("a text field holds a character the database cannot store")
    return value


def _json(value):
    """`value` when every text in it can be stored as json."""
    if isinstance(value, str):
        _text(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            _text(key)
            _json(item)
    elif isinstance(value, list):
        for item in value:
            _json(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise _Bad("a number is not finite")
    return value


def _number(value, low: int = 0, high: int = MAX_INT, *, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if type(value) is not int or not low <= value <= high:
        raise _Bad("a number field is missing or out of range")
    return value


def _time(value, *, optional: bool = False) -> datetime | None:
    """Epoch seconds as an aware time."""
    if value is None and optional:
        return None
    if type(value) not in (int, float):
        raise _Bad("a time field is missing or not a number")
    try:
        return datetime.fromtimestamp(float(value), timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise _Bad("a time is outside the range") from None


def _place(name: str, kind: str, rid, number: int) -> str:
    """File name and record id; the position when the id is not one that may be printed."""
    safe = isinstance(rid, str) and SAFE_ID.fullmatch(rid)
    return f"{name} {kind} {rid}" if safe else f"{name} {kind} number {number}"


def _secret(store: str, key: str, value: str) -> core.Row:
    return core.Row("ops.sealed_secret", (store, key), {"store": store, "key": key, core.SECRET_COLUMN: value})


# ---- O16 C34: push.xml, or the push.json it is converted from

def _push_sub(endpoint, p256dh, auth, created: float, lang, delivery) -> tuple[str, dict, str]:
    """(row key, row values, sealed value) of one subscription, as `push_subscriptions.HubSubscriptions` writes it."""
    info = {"endpoint": _text(endpoint), "keys": {"p256dh": _text(p256dh), "auth": _text(auth)}}
    key = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()
    values = {"endpoint_sha256": key, "lang": lang, "delivery": _json(delivery) or None, "created_at": _time(created)}
    return key, values, json.dumps(info, separators=(",", ":"))


def _push_xml(data: bytes):
    """(place, subscription or _Bad) for each `sub` of push.xml."""
    from ..bridge import xmlfile                    # needs defusedxml
    try:
        root = xmlfile.fromstring(data)
    except Exception:   # noqa: BLE001 - ParseError, DTDForbidden, EntitiesForbidden
        raise core.Unreadable("not valid XML") from None
    if root.get("version", "1") not in ("1", "2"):
        raise core.Unreadable("unknown push store version")
    for number, element in enumerate(root.findall("sub"), 1):
        place = f"push.xml sub {number}"
        endpoint, p256dh, auth = element.get("endpoint"), element.get("p256dh"), element.get("auth")
        try:
            if not (push.endpoint_ok(endpoint) and p256dh and auth):
                raise _Bad("not a push service address with its keys")
            try:
                created = float(element.get("created") or 0)
            except ValueError:
                created = 0.0
            delivery = None
            if element.findtext("delivery"):
                try:
                    delivery = json.loads(element.findtext("delivery"))
                except ValueError:
                    delivery = None
                if not isinstance(delivery, dict):
                    raise _Bad("invalid subscription delivery settings")
            yield place, _push_sub(endpoint, p256dh, auth, created, push.language_ok(element.get("lang")), delivery)
        except _Bad as bad:
            yield place, bad


def _push_json(data):
    """(place, subscription or _Bad) for each entry of the old push.json."""
    subs = data.get("subs") if isinstance(data, dict) else None
    if not isinstance(subs, dict):
        raise core.Unreadable("holds no subscription list")
    for number, sub in enumerate(subs.values(), 1):
        place = f"push.json sub {number}"
        try:
            try:
                info = push.check_subscription(sub["info"])
                created = float(sub.get("created") or 0)
            except (KeyError, TypeError, ValueError, OverflowError):
                raise _Bad("not a push service address with its keys") from None
            keys = info["keys"]
            yield place, _push_sub(info["endpoint"], keys["p256dh"], keys["auth"], created, None, None)
        except _Bad as bad:
            yield place, bad


def _read_push(source: core.Source):
    aside = source.web / "push.xml.unreadable"
    if aside.exists():
        yield core.Refused("O16", aside.name, "a set-aside damaged file is not read")
    name = "push.xml"
    try:
        data = core.read_bytes(source.web / name)
        if data is not None:
            found = list(_push_xml(data))
        else:               # the program reads push.json only while there is no push.xml
            name = "push.json"
            old = core.read_json(source.web / name)
            found = [] if old is None else list(_push_json(old))
    except core.Unreadable as damage:
        yield core.Refused("O16", name, str(damage))
        return
    kept: dict[str, tuple] = {}     # row key -> (place, subscription): a later entry replaces, in the first one's place
    for place, item in found:
        if isinstance(item, _Bad):
            yield core.Refused("O16", place, str(item))
            continue
        if item[0] in kept:
            yield core.Refused("O16", kept[item[0]][0], "replaced by a later subscription with the same address")
        kept[item[0]] = (place, item)
    for _, (key, values, sealed) in kept.values():
        yield core.Row("delivery.push_subscription", (key,), values)
        yield _secret("O16", key, sealed)


# ---- O20 O21: webhook-delivery.sqlite3

def _hook_tables(path: Path) -> tuple[list[dict], list[dict]] | None:
    """(rules, deliveries) in row order, read without a lock or a new file; None when there is no database."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError:
        raise core.Unreadable("cannot be opened") from None
    if not stat.S_ISREG(mode):
        raise core.Unreadable("not a regular file")
    for suffix in ("-journal", "-wal"):
        beside = path.with_name(path.name + suffix)
        if beside.exists() and beside.stat().st_size:
            raise core.Unreadable("an unfinished write is beside it")
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.row_factory = sqlite3.Row
            names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            rules, deliveries = ([dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                                 if table in names else [] for table in ("rules", "deliveries"))
    except sqlite3.Error:
        raise core.Unreadable("not a readable database") from None
    return rules, deliveries


def _rule(row: dict) -> tuple[dict, str]:
    """(row values, signing key). `position` is left empty: the file store keeps none."""
    try:
        kinds = json.loads(row["kinds"])
    except (TypeError, ValueError):
        kinds = None
    if not isinstance(kinds, list):
        raise _Bad("the event kinds are not a list")
    issuer = row["issuer"]
    if issuer is not None and not isinstance(issuer, bytes):
        raise _Bad("the issuer is not bytes")
    values = {"id": _text(row["id"]), "version": _number(row["version"]), "url": _text(row["url"]),
              "private_ip": _text(row["private_ip"], optional=True), "kinds": [_text(k) for k in kinds],
              "enabled": bool(_number(row["enabled"], 0, 1)), "enterprise": bool(_number(row["enterprise"], 0, 1)),
              "issuer": issuer}
    if not isinstance(row["signing_key"], str) or not row["signing_key"]:
        raise _Bad("the rule has no signing key")
    return values, _text(row["signing_key"])


def _delivery(row: dict, rules: set[str]) -> dict:
    if row["rule"] not in rules:
        raise _Bad("its rule is not imported")
    if row["state"] not in STATES:
        raise _Bad("unknown delivery state")
    return {"id": _text(row["id"]), "rule": row["rule"], "version": _number(row["version"]),
            "event_id": _number(row["event_id"], -MAX_BIGINT, MAX_BIGINT), "kind": _text(row["kind"]),
            "stamp": _text(row["stamp"]), "fingerprint": _text(row["fingerprint"]), "state": row["state"],
            "attempts": _number(row["attempts"], 0, 4), "due": _time(row["due"])}


def _read_hooks(source: core.Source):
    name = "webhook-delivery.sqlite3"
    try:
        tables = _hook_tables(source.state / name)
    except core.Unreadable as damage:
        yield core.Refused("O20", name, str(damage))
        return
    if tables is None:
        return
    imported: set[str] = set()      # rule ids that became rows
    position = None                 # the last imported event, read once
    for number, row in enumerate(tables[0], 1):
        try:
            values, key = _rule(row)
        except (_Bad, KeyError) as bad:
            reason = str(bad) if isinstance(bad, _Bad) else "a column is missing"
            yield core.Refused("O20", _place(name, "rule", row.get("id"), number), reason)
            continue
        imported.add(values["id"])
        if position is None:        # later events are caught up, earlier ones are not sent again
            position = events.last_event_id(source)
        values["position"] = position
        yield core.Row("delivery.webhook_rule", (values["id"],), values)
        yield _secret("O20", values["id"], key)
    for number, row in enumerate(tables[1], 1):
        try:
            values = _delivery(row, imported)
        except (_Bad, KeyError) as bad:
            reason = str(bad) if isinstance(bad, _Bad) else "a column is missing"
            yield core.Refused("O21", _place(name, "delivery", row.get("id"), number), reason)
            continue
        yield core.Row("delivery.webhook_delivery", (values["id"],), values)


# ---- O22: share.xml (or share.json) in each intake record's folder

def _share_state(folder: Path) -> tuple[dict | None, str | None]:
    """(the state `share_queue` reads from the folder or None, why a form that is there was passed over)."""
    xml = core.read_bytes(folder / "share.xml")
    old = core.read_bytes(folder / "share.json")
    if xml is None and old is None:
        return None, None
    try:
        parsed = None if old is None else json.loads(old.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        parsed = None
    if not isinstance(parsed, dict):
        parsed = None
    damaged = None              # set when share.xml is there and cannot be read
    if xml is not None:
        from ..profiles import statexml         # needs defusedxml
        try:
            state = statexml.loads(xml, "share")
        except statexml.StateXmlError:
            damaged = "share.xml is not a readable state file"
        else:
            recorded = core.read_bytes(folder / "share.json.sha256")
            want = None if recorded is None else recorded.decode("ascii", "replace").strip()
            if want:
                if old is None:
                    return None, None           # an older release deleted the file after a rollback
                if hashlib.sha256(old).hexdigest() != want and parsed is not None:
                    return parsed, None         # an older release changed it after a rollback
            return state, None
    if parsed is None:
        raise core.Unreadable(damaged or "not a readable state file")
    return parsed, damaged


def _share_values(rid: str, state: dict) -> dict | None:
    """The row, as `share_queue._db_write` writes it; None for an empty state, which has no row."""
    entries, failed = state.get("entries"), state.get("failed")
    if not isinstance(entries, (dict, type(None))) or not isinstance(failed, (dict, type(None))):
        raise _Bad("the entries or the failure are not an object")
    if not entries and not failed:
        return None
    failed = failed or {}
    reason, at = failed.get("reason"), failed.get("at")
    return {"record_id": rid, "entries": _json(entries or {}),
            "failed_reason": None if reason is None else _text(str(reason)[:300]),
            "failed_at": None if at is None else _text(str(at))}


def _read_share(source: core.Source):
    try:
        folders = core.entries(source.state / HISTORY)
    except core.Unreadable as damage:
        yield core.Refused(SHARE, HISTORY, str(damage))
        return
    for number, folder in enumerate(folders, 1):
        if folder.is_symlink():
            yield core.Refused(SHARE, _place(HISTORY, "folder", folder.name, number), "a link instead of a folder")
            continue
        if not folder.is_dir():
            continue
        place = _place(HISTORY, "record", folder.name, number)
        try:
            state, damaged = _share_state(folder)
            if damaged:
                yield core.Refused(SHARE, place, damaged)
            if state is None:
                continue
            if not RECORD_ID.fullmatch(folder.name):
                raise _Bad("the folder name is not a record id")
            values = _share_values(folder.name, state)
        except (core.Unreadable, _Bad) as bad:
            yield core.Refused(SHARE, place, str(bad))
            continue
        if values is not None:
            yield core.Row("delivery.share_state", (folder.name,), values)


# ---- O42: print-management/webhooks.json, its secrets sealed under webhooks.key

def _pm_key(folder: Path) -> bytes | None:
    try:
        data = core.read_bytes(folder / "webhooks.key", 1024)
        key = None if data is None else base64.b64decode(data.strip(), validate=True)
    except (core.Unreadable, ValueError):
        return None
    return key if key is not None and len(key) == 32 else None


def _pm_secret(key: bytes | None, sealed, sub_id: str, digest: str) -> str:
    """The signing secret in the form `plugins.print_management.webhooks` seals it (nonce and AES-GCM text)."""
    if key is None:
        raise _Bad("webhooks.key is missing or unusable, so the secret cannot be opened")
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        blob = base64.b64decode(_text(sealed).encode("ascii"), validate=True)
        secret = AESGCM(key).decrypt(blob[:12], blob[12:], sub_id.encode("utf-8")).decode("utf-8")
    except (InvalidTag, ValueError):
        raise _Bad("the sealed secret does not open") from None
    if hashlib.sha256(secret.encode("utf-8")).hexdigest() != digest:
        raise _Bad("the sealed secret does not match its digest")
    return secret


def _pm_subscription(record: dict) -> dict:
    kinds = record.get("event_kinds")
    if not isinstance(kinds, list):
        raise _Bad("the event kinds are not a list")
    return {"id": _text(record.get("id")), "owner_id": _text(record.get("owner_id")),
            "project_key": _text(record.get("project_key"), optional=True),
            "pool_id": _text(record.get("pool_id"), optional=True), "url": _text(record.get("url")),
            "event_kinds": [_text(k) for k in kinds],
            "description": _text(record.get("description"), optional=True),
            "secret_fingerprint": _text(record.get("secret_fingerprint")),
            "secret_sha256": _text(record.get("secret_sha256")), "created_at": _time(record.get("created_at")),
            "revoked_at": _time(record.get("revoked_at"), optional=True)}


def _pm_delivery(record: dict, statuses: tuple, subscriptions: set[str]) -> dict:
    if record.get("subscription_id") not in subscriptions:
        raise _Bad("its subscription is not imported")
    if record.get("status") not in statuses:
        raise _Bad("the status does not fit the list it is in")
    body = _text(record.get("body"))
    if len(body.encode("utf-8")) > MAX_BODY:
        raise _Bad("the body is too large")
    return {"delivery_id": _text(record.get("delivery_id")), "subscription_id": record["subscription_id"],
            "owner_id": _text(record.get("owner_id")), "event_kind": _text(record.get("event_kind")),
            "idempotency_key": _text(record.get("idempotency_key")), "body": body,
            "attempt": _number(record.get("attempt")), "status": record["status"],
            "last_error": _text(record.get("last_error"), optional=True),
            "last_status_code": _number(record.get("last_status_code"), optional=True),
            "created_at": _time(record.get("created_at")),
            "next_attempt_at": _time(record.get("next_attempt_at"), optional=True),
            "lease_until": _time(record.get("claim_until"), optional=True),
            "failed_at": _time(record.get("failed_at"), optional=True)}


def _read_pm(source: core.Source):
    name = "webhooks.json"
    folder = source.state / "print-management"
    try:
        state = core.read_json(folder / name)
        if state is None:
            return
        if not isinstance(state, dict):
            raise core.Unreadable("not a JSON object")
        changed = (folder / name).stat().st_mtime       # the only time there is for the seen keys
    except core.Unreadable as damage:
        yield core.Refused(PM, name, str(damage))
        return

    def part(field: str, kind: type):
        """One of the document's collections; a Refused when it is something else."""
        value = state.get(field, kind())
        if isinstance(value, kind):
            return value, []
        return kind(), [core.Refused(PM, f"{name} {field}", "not the expected kind of collection")]

    subscriptions, refused = part("subscriptions", dict)
    yield from refused
    key = _pm_key(folder)
    imported: set[str] = set()      # subscription ids that became rows
    for number, (sub_id, record) in enumerate(subscriptions.items(), 1):
        try:
            if not isinstance(record, dict) or record.get("id") != sub_id:
                raise _Bad("not a subscription under its own id")
            values = _pm_subscription(record)
            secret = None       # a revoked subscription has none
            if record.get("secret_sealed"):
                secret = _pm_secret(key, record["secret_sealed"], sub_id, values["secret_sha256"])
            elif values["revoked_at"] is None:
                raise _Bad("an active subscription without a secret")
        except _Bad as bad:
            yield core.Refused(PM, _place(name, "subscription", sub_id, number), str(bad))
            continue
        imported.add(sub_id)
        yield core.Row("delivery.pm_webhook_subscription", (sub_id,), values)
        if secret is not None:
            yield _secret(PM, sub_id, secret)

    for field, statuses in (("queue", QUEUED), ("dead_letter_queue", (DEAD_LETTER,))):
        records, refused = part(field, list)
        yield from refused
        for number, record in enumerate(records, 1):
            try:
                if not isinstance(record, dict):
                    raise _Bad("not a delivery")
                values = _pm_delivery(record, statuses, imported)
            except _Bad as bad:
                rid = record.get("delivery_id") if isinstance(record, dict) else None
                yield core.Refused(PM, _place(name, field, rid, number), str(bad))
                continue
            yield core.Row("delivery.pm_webhook_delivery", (values["delivery_id"],), values)

    dropped, refused = part("dropped_by_owner", dict)
    yield from refused
    for number, (owner, count) in enumerate(dropped.items(), 1):
        try:
            values = {"owner_id": _text(owner), "dropped": _number(count, 0, MAX_BIGINT)}
        except _Bad as bad:
            yield core.Refused(PM, f"{name} dropped_by_owner number {number}", str(bad))
            continue
        yield core.Row("delivery.pm_webhook_dropped", (owner,), values)

    seen, refused = part("seen_idempotency_by_owner", dict)
    yield from refused
    for number, (owner, tokens) in enumerate(seen.items(), 1):
        place = f"{name} seen_idempotency_by_owner number {number}"
        if not isinstance(tokens, list):
            yield core.Refused(PM, place, "the keys are not a list")
            continue
        for index, token in enumerate(tokens):
            try:
                values = {"owner_id": _text(owner), "idempotency_key": _text(token),
                          # the file's time, a microsecond apart: the oldest keys are still the first to be evicted
                          "seen_at": _time(changed) - timedelta(microseconds=len(tokens) - 1 - index)}
            except _Bad as bad:
                yield core.Refused(PM, f"{place} key {index + 1}", str(bad))
                continue
            yield core.Row("delivery.pm_webhook_seen", (owner, token), values)

    addresses, refused = part("egress_allowlist", list)
    yield from refused
    for number, address in enumerate(addresses, 1):
        try:
            values = {"address": _text(address)}
        except _Bad as bad:
            yield core.Refused(PM, f"{name} egress_allowlist number {number}", str(bad))
            continue
        yield core.Row("delivery.pm_webhook_egress", (address,), values)


ADAPTERS: tuple[core.Adapter, ...] = (  # none depends on another's rows
    core.Adapter(PUSH, 1, ("delivery.push_subscription", "ops.sealed_secret"), _read_push),
    core.Adapter(HOOKS, 1, ("delivery.webhook_rule", "ops.sealed_secret", "delivery.webhook_delivery"), _read_hooks),
    core.Adapter((SHARE,), 1, ("delivery.share_state",), _read_share),
    core.Adapter((PM,), 1, ("delivery.pm_webhook_subscription", "ops.sealed_secret", "delivery.pm_webhook_delivery",
                            "delivery.pm_webhook_dropped", "delivery.pm_webhook_seen", "delivery.pm_webhook_egress"),
                 _read_pm),
)
