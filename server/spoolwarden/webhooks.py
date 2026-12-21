"""Admin-owned subscriptions and their bounded delivery outbox, separate from the event journal."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import hashlib
import hmac
from http.client import HTTPException
import json
import os
import secrets
import sqlite3
import threading
import time

import logging

from . import config, datastore_mode, demo, event_sink, locks, moved_store, pairing, safe_fs, webhook_transport

KINDS = ("hub.started", "hub.updated", "backup.finished", "backup.failed")  # Public operational event types permitted for delivery.
MAX_TRIES = 4  # Stop automatic delivery after this many network attempts.
CATCH_UP_BATCH = 500  # ENTERPRISE_PG: most log events one catch-up pass reads
CATCH_UP_PASSES = 20  # ENTERPRISE_PG: most batches one catch-up call works through before it returns
log = logging.getLogger(__name__)  # this module's logger (the worker's refusal line)


def _path():
    return config.paths().state / "webhook-delivery.sqlite3"


_CONTROL = locks.ProcessLock(lambda: _path().with_suffix(".lock"))  # Serialize rule changes against an in-flight delivery.


def _db(code="O21"):
    """The delivery database, opened only when the database mode allows this file store (`code`: O20
    the rules, O21 the deliveries). A DatastoreRefused keeps its reason and action; nothing is created first."""
    path = _guarded_path(code)
    pairing.make_state_dir(path.parent)
    os.close(safe_fs.open_path(path, os.O_CREAT | os.O_RDWR, 0o600))
    db = sqlite3.connect(path, timeout=6)
    db.row_factory = sqlite3.Row
    _schema(db)
    return db


def _schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS rules (id TEXT PRIMARY KEY, version INTEGER, url TEXT, private_ip TEXT, "
               "kinds TEXT, enabled INTEGER, signing_key TEXT, enterprise INTEGER, issuer BLOB)")
    db.execute("CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY, rule TEXT, version INTEGER, event_id INTEGER, "
               "kind TEXT, stamp TEXT, fingerprint TEXT, state TEXT, attempts INTEGER, due REAL)")
    db.execute("CREATE INDEX IF NOT EXISTS webhook_due ON deliveries(state,due)")



def disarm_snapshot(db):
    """Verify the isolated queue schema before disabling restored rules and revoking old sends."""
    db.execute("PRAGMA trusted_schema=OFF")
    schema = "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
    with closing(sqlite3.connect(":memory:")) as expected:
        _schema(expected)
        if db.execute(schema).fetchall() != expected.execute(schema).fetchall():
            raise ValueError("invalid webhook database schema")
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("invalid webhook database contents")
    with db:
        db.execute("UPDATE rules SET enabled=0,version=version+1 WHERE enabled<>0")
        db.execute("UPDATE deliveries SET state='revoked' WHERE state IN ('ready','sending')")


def _json(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _signature_facts(event):
    # Compare the full original event internally; only the allowlisted envelope leaves the Hub.
    return hashlib.sha256(_json({k: event.get(k) for k in ("id", "at", "kind", "data", "subject", "actor")})).hexdigest()


def _public_event(event):
    if not isinstance(event, dict) or event.get("kind") not in KINDS or type(event.get("id")) is not int or event["id"] <= 0:
        return False
    try:
        stamp = datetime.fromisoformat(event["at"].replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError, KeyError):
        return False
    if stamp.tzinfo is None or len(event["at"]) > 40:
        return False
    subject = event.get("subject") or {}
    if not isinstance(subject, dict) or subject.get("type") not in (None, "hub"):
        return False
    for block in (event, subject, event.get("data") or {}):
        if (not isinstance(block, dict) or block.get("scope") not in (None, "", "public", "global")
                or any(block.get(k) for k in ("private", "owner_id", "project_id", "employee_id", "cost_center_id"))):
            return False
    return True


def _outbox():
    from .enterprise.store.repos import webhook_outbox
    return webhook_outbox


def _delivery_id(rule_id, event):
    """ENTERPRISE_PG: one delivery id per (rule, event), whichever pass queues it and whatever the rule's version."""
    return hashlib.sha256(_json([rule_id, event["id"], event["at"]])).hexdigest()


def _log_window(since):
    """ENTERPRISE_PG: (head, upto, events) from the event log on the primary. `head` is the newest committed event id
    (`audit.chain_head.last_id`); `events` are the public kinds in (since, upto], oldest first; `upto` is `head`, or the
    last id read when the batch is full. `since=None` reads the head only.

    Why nothing below `upto` can still appear later: api.event_append takes the chain head row FOR UPDATE before it
    numbers an event and keeps that lock until its transaction ends, so id n+1 is given out only after the transaction
    holding n committed (or rolled back, and n is given out again). A committed head of H therefore means every id up
    to H is committed and visible to the events read after it here; an event still in flight has an id above H and is
    taken by a later pass."""
    from .enterprise.store.errors import StoreUnavailable
    from .enterprise.store.repos import events as events_repo
    from .events.sink import PgEventStore, _record_to_event_dict
    try:
        st = PgEventStore._store()
        with PgEventStore._open_read(st, auditor=True, consistency="fresh") as tx:
            head = events_repo.chain_head(tx).last_id
            if since is None or head <= since:
                return head, head, []
            records = events_repo.read(tx, since_id=since, before_id=head + 1, kinds=KINDS, limit=CATCH_UP_BATCH)
    except moved_store.Unreachable:
        raise
    except StoreUnavailable as exc:
        raise moved_store.Unreachable(str(exc), reason=getattr(exc, "reason", "")) from exc
    upto = records[-1].id if len(records) >= CATCH_UP_BATCH else head
    return head, upto, [_record_to_event_dict(r) for r in records]


def _catch_up():
    """ENTERPRISE_PG: queue every public event the log holds past each enabled rule's stored position, and move the
    positions, in one transaction. Nothing is lost between an event's commit and its queueing (a stop, a database
    drop): the next pass of the delivery worker queues it. A repeat queues nothing (`_delivery_id`). A disabled rule
    is skipped; a rule gets a position when it is saved, so it never sees the log before that."""
    outbox = _outbox()
    for _ in range(CATCH_UP_PASSES):
        with moved_store.read() as tx:
            positions = [outbox.position(tx, r["id"]) for r in outbox.enabled_rules(tx)]
        if not positions:
            return
        known = [p for p in positions if p is not None]
        since = min(known) if known else None
        head, upto, found = _log_window(since)
        if None not in positions and all(p >= head for p in positions):
            return
        behind = False                  # a rule was left below this read: another pass reads from it
        with moved_store.write() as tx:
            outbox.lock_rules(tx)       # one catch-up or rule save at a time, so a position is read and moved once
            for rule in outbox.enabled_rules(tx):
                pos = outbox.position(tx, rule["id"])
                if pos is None:         # saved before positions were kept: it starts at the head
                    outbox.set_position(tx, rule["id"], head)
                    continue
                if since is None or pos < since:
                    behind = True       # saved after the read began, below it: the next pass reads from it
                    continue
                if pos >= upto:         # caught up, or saved after the head was read (a restore disarms every
                    continue            # rule, and saving one again starts it at the head of the restored log)
                for ev in found:
                    if pos < ev["id"] <= upto and ev["kind"] in rule["kinds"] and _public_event(ev):
                        outbox.add_delivery(tx, {"id": _delivery_id(rule["id"], ev), "rule": rule["id"],
                                                 "version": rule["version"], "event_id": ev["id"],
                                                 "kind": ev["kind"], "stamp": ev["at"],
                                                 "fingerprint": _signature_facts(ev)})
                outbox.set_position(tx, rule["id"], upto)
        if upto >= head and not behind:
            return


def _validated(data, ent, issuer):
    """The checked kinds, URL and private-address exception of a rule edit; a Refusal names the field to fix."""
    kinds = data.get("kinds")
    if (not isinstance(kinds, list) or not 1 <= len(kinds) <= len(KINDS)
            or any(k not in KINDS for k in kinds) or len(set(kinds)) != len(kinds)):
        raise webhook_transport.Refusal("Select supported public event types.")
    url, exception = data.get("url"), webhook_transport.private_exception(data.get("private_ip"))
    if ent:
        from .enterprise import egress
        if not issuer or egress.current_proxy():
            raise webhook_transport.Refusal("Delivery requires a verified administrator and direct pinned HTTPS policy.")
    parsed = webhook_transport.destination(url)
    webhook_transport.approve(parsed.hostname, parsed.port or 443, exception)
    return kinds, url, exception


def _configure_database(data, ent, issuer):
    """ENTERPRISE_PG: the same answers as the file store. Rule edits are serialised by a table lock around the count
    and the insert; the address check (DNS) runs between two transactions, never inside one."""
    outbox = _outbox()
    rid = data.get("id")

    def current(tx, lock):
        row = outbox.rule(tx, rid, lock=lock) if isinstance(rid, str) else None
        if rid is not None and (not row or type(data.get("version")) is not int or row["version"] != data["version"]):
            raise webhook_transport.Refusal("Subscription changed. Reload before editing.")
        return row

    if isinstance(rid, str) and data.get("disable") is True:
        with moved_store.write() as tx:
            outbox.lock_rules(tx)
            current(tx, True)
            outbox.disable_rule(tx, rid)
            outbox.revoke_pending(tx, rid)
        return {"id": rid}
    with moved_store.read() as tx:
        current(tx, False)          # a stale edit is refused before the fields are checked, as in the file store
    kinds, url, exception = _validated(data, ent, issuer)
    head = _log_window(None)[0]     # the saved rule starts here: no event before the save is sent to it
    with moved_store.write() as tx:
        outbox.lock_rules(tx)
        row = current(tx, True)
        if (not row or not row["enabled"]) and outbox.enabled_count(tx) >= outbox.RULE_LIMIT:
            raise webhook_transport.Refusal("The active subscription limit is 32.")
        key = secrets.token_urlsafe(32)
        rid = rid or secrets.token_hex(12)
        outbox.save_rule(tx, {"id": rid, "version": row["version"] + 1 if row else 1, "url": url, "private_ip": exception,
                              "kinds": kinds, "enabled": True, "enterprise": bool(ent), "issuer": issuer},
                         key, actor=event_sink.actor_ref(default="setup console"))
        outbox.set_position(tx, rid, head)
        if row:
            outbox.revoke_pending(tx, rid)
    return {"id": rid, "signing_key": key}


def configure(data, *, ent=False, issuer=None):
    if demo.is_on():
        raise webhook_transport.Refusal("Webhook delivery is disabled in demo mode.")
    if moved_store.in_database("O20"):
        return _configure_database(data, ent, issuer)
    with _CONTROL, closing(_db("O20")) as db, db:
        rid = data.get("id")
        row = db.execute("SELECT * FROM rules WHERE id=?", (rid,)).fetchone() if isinstance(rid, str) else None
        if rid is not None and (not row or type(data.get("version")) is not int or row["version"] != data["version"]):
            raise webhook_transport.Refusal("Subscription changed. Reload before editing.")
        if row and data.get("disable") is True:
            db.execute("UPDATE rules SET enabled=0,version=version+1 WHERE id=?", (rid,))
            db.execute("UPDATE deliveries SET state='revoked' WHERE rule=? AND state IN ('ready','sending')", (rid,))
            return {"id": rid}
        kinds, url, exception = _validated(data, ent, issuer)
        if (not row or not row["enabled"]) and db.execute("SELECT count(*) FROM rules WHERE enabled=1").fetchone()[0] >= 32:
            raise webhook_transport.Refusal("The active subscription limit is 32.")
        key = secrets.token_urlsafe(32)
        rid = rid or secrets.token_hex(12)
        db.execute("INSERT OR REPLACE INTO rules VALUES (?,?,?,?,?,?,?,?,?)",
                   (rid, row["version"] + 1 if row else 1, url, exception, json.dumps(kinds), 1, key, ent, issuer))
        if row:
            db.execute("UPDATE deliveries SET state='revoked' WHERE rule=? AND state IN ('ready','sending')", (rid,))
        return {"id": rid, "signing_key": key}


def _guarded_path(code):
    """A missing queue means no subscriptions only if we may consult this store."""
    path = _path()
    datastore_mode.guard_store(code, path, backend="sqlite")
    return path


def check_delivery(kind, subject) -> bool:
    """Refuse before journal append, or skip optional delivery when PostgreSQL has no local outbox."""
    subject_type = subject.get("type") if isinstance(subject, dict) else subject
    if kind in KINDS and subject_type in (None, "hub") and not demo.is_on():
        if moved_store.in_database("O21"):
            return True     # the outbox is in the database: the delivery worker queues from the event log
        path = _path()
        try:
            datastore_mode.guard_store("O21", path, backend="sqlite")
        except datastore_mode.DatastoreRefused as exc:
            if exc.mode == datastore_mode.ENTERPRISE_PG and exc.reason == "sealed_source":
                try:
                    path.lstat()
                except FileNotFoundError:
                    return False
                except OSError:
                    pass  # If absence cannot be proved, keep the original refusal.
            raise
    return True


def view():
    if moved_store.in_database("O20"):
        with moved_store.read() as tx:
            rules, deliveries = _outbox().listing(tx)
        for r in rules:
            r["kinds"], r["enabled"] = list(r["kinds"]), int(r["enabled"])   # the file store's shape
        return {"rules": rules, "kinds": KINDS, "deliveries": deliveries}
    if demo.is_on() or not _guarded_path("O20").is_file():
        return {"rules": [], "deliveries": [], "kinds": KINDS}
    with closing(_db("O20")) as db:
        rules = [dict(r) for r in db.execute("SELECT id, version, url, private_ip, kinds, enabled FROM rules ORDER BY rowid DESC LIMIT 100")]
        for r in rules:
            r["kinds"] = json.loads(r["kinds"])
        return {"rules": rules, "kinds": KINDS, "deliveries": [dict(r) for r in db.execute(
                "SELECT id, rule, kind, attempts, state FROM deliveries ORDER BY rowid DESC LIMIT 100")]}


def enqueue(event):
    if demo.is_on() or not _public_event(event):
        return
    if moved_store.in_database("O21"):
        _catch_up()         # the event is committed in the log: queue it (and anything missed) from the positions
        return
    if not _guarded_path("O21").is_file():
        return
    fp = _signature_facts(event)
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for rule in db.execute("SELECT id, version, kinds FROM rules WHERE enabled=1"):
            if event["kind"] not in json.loads(rule["kinds"]):
                continue
            key = hashlib.sha256(_json([rule["id"], rule["version"], event["id"], event["at"]])).hexdigest()
            db.execute("INSERT OR IGNORE INTO deliveries VALUES (?,?,?,?,?,?,?,'ready',0,?)",
                       (key, rule["id"], rule["version"], event["id"], event["kind"], event["at"], fp, time.time()))


def _original(rule, eid):
    from . import enterprise
    if bool(rule["enterprise"]) != enterprise.is_enabled():
        return None
    if not rule["enterprise"]:
        from . import events
        return events.store().get(eid)
    from .enterprise import egress, rbac, sessions, store
    from .enterprise.store.repos import events
    from .events.sink import _record_to_event_dict
    if egress.current_proxy():
        # Never route around the configured enterprise proxy.
        return None
    with store.get("service").read.user(rule["issuer"], consistency="fresh") as (tx, row):
        if not row:
            return None
        user = sessions.user_row_to_session_dict(row)
        if user["restrictions"] or not rbac.allows(user["role"], "system.settings", rbac.RW):
            return None
        record = events.get_by_id(tx, eid)
        return _record_to_event_dict(record) if record else None


def _settle(state, attempts, was):
    """The stored outcome: a failed or lapsed last attempt is dead."""
    if attempts >= MAX_TRIES and (state == "ready" or was == "sending" and state == "revoked"):
        return "dead"
    return state


def _pump_database():
    """ENTERPRISE_PG: claim one due delivery with a lease and commit, send with no transaction open, then record the
    result only if the claim still holds. A crash after the receiver answered leaves the lease to lapse: the same
    delivery id is sent again and stays one row. Each pass first queues what the event log holds past the rules'
    positions, so an event whose queueing was cut off is queued here."""
    outbox = _outbox()
    _catch_up()
    with moved_store.write() as tx:
        item = outbox.take_due(tx)
        if not item:
            return False
        rule = outbox.rule(tx, item["rule"])
        attempts = item["attempts"]
        if not (rule and rule["version"] == item["version"] and rule["enabled"] and item["kind"] in rule["kinds"]
                and attempts < MAX_TRIES):
            outbox.finish(tx, item["id"], _settle("revoked", attempts, item["state"]), 30 * 2 ** attempts)
            return True
        attempts += 1
        outbox.lease(tx, item["id"], attempts)
        key = outbox.signing_key(tx, rule["id"])
    state, body = "revoked", None
    try:
        event = _original(rule, item["event_id"])
        if (key is not None and _public_event(event) and _signature_facts(event) == item["fingerprint"]
                and not demo.is_on()):
            body = _json({"delivery_id": item["id"], "kind": item["kind"], "event_id": item["event_id"], "at": item["stamp"]})
    except ValueError:
        state = "denied"
    except (OSError, RuntimeError, sqlite3.Error, HTTPException):
        state = "ready"
    if body is not None:
        with moved_store.read() as tx:   # a revoke or rule change after the claim stops the send
            current = outbox.still_claimed(tx, item["id"], attempts, rule["id"], rule["version"])
        if current:
            try:
                signature = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
                ok = webhook_transport.deliver(rule["url"], rule["private_ip"], body, {"Content-Type": "application/json",
                      "Idempotency-Key": item["id"], "X-Spoolwarden-Signature": "sha256=" + signature})
                state = "delivered" if ok else "ready"
            except ValueError:
                state = "denied"
            except (OSError, RuntimeError, sqlite3.Error, HTTPException):
                state = "ready"
    with moved_store.write() as tx:  # a revoked or re-claimed delivery keeps the state it has now
        outbox.finish(tx, item["id"], _settle(state, attempts, item["state"]), 30 * 2 ** attempts, attempts=attempts)
    return True


def pump_one():
    if moved_store.in_database("O21"):
        return _pump_database()
    if demo.is_on() or not _guarded_path("O21").is_file():
        return False
    now = time.time()
    with _CONTROL, closing(_db()) as db, db:
        item = db.execute("SELECT * FROM deliveries WHERE state IN ('ready','sending') AND due<=? ORDER BY due,rowid LIMIT 1", (now,)).fetchone()
        if not item:
            return False
        rule = db.execute("SELECT * FROM rules WHERE id=? AND version=? AND enabled=1", (item["rule"], item["version"])).fetchone()
        state = "revoked"
        attempts = item["attempts"]
        if rule and item["kind"] in json.loads(rule["kinds"]) and attempts < MAX_TRIES:
            attempts += 1
            db.execute("UPDATE deliveries SET state='sending',attempts=?,due=? WHERE id=?", (attempts, now + 120, item["id"]))
            db.commit()
            try:
                event = _original(rule, item["event_id"])
                if _public_event(event) and _signature_facts(event) == item["fingerprint"] and not demo.is_on():
                    body = _json({"delivery_id": item["id"], "kind": item["kind"], "event_id": item["event_id"], "at": item["stamp"]})
                    signature = hmac.new(rule["signing_key"].encode(), body, hashlib.sha256).hexdigest()
                    ok = webhook_transport.deliver(rule["url"], rule["private_ip"], body, {"Content-Type": "application/json",
                          "Idempotency-Key": item["id"], "X-Spoolwarden-Signature": "sha256=" + signature})
                    state = "delivered" if ok else "ready"
            except ValueError:
                state = "denied"
            except (OSError, RuntimeError, sqlite3.Error, HTTPException):
                state = "ready"
        if attempts >= MAX_TRIES and (state == "ready" or item["state"] == "sending" and state == "revoked"):
            state = "dead"
        db.execute("UPDATE deliveries SET state=?,due=? WHERE id=?", (state, now + 30 * 2 ** attempts, item["id"]))
        return True


def start():
    stop = threading.Event()
    def work():
        refused = None                                  # the reason last logged, so a refusal is one line, not a flood
        failed = None                                   # the kind of fault last logged
        while not stop.is_set():
            try:
                delivered = pump_one()
                failed = None                           # a good pass: the next fault is logged again
                if refused is not None:                 # any pass that is not refused: delivery works again
                    log.warning("webhook delivery resumed: the database mode allows the delivery queue again")
                    refused = None
                if delivered:
                    continue
            except datastore_mode.DatastoreRefused as e:
                if e.reason != refused:                 # the database mode stops delivery: say why once, keep waiting
                    fields = datastore_mode.refusal_fields(e)
                    log.warning("webhook delivery paused: %s %s", fields["message"], fields["action"])
                    refused = e.reason
            except Exception as e:
                if type(e).__name__ != failed:          # say each kind of fault once, keep trying
                    log.warning("webhook delivery failed, will retry: %s", type(e).__name__)
                    failed = type(e).__name__
            stop.wait(5)
    worker = threading.Thread(target=work, daemon=True, name="webhook-delivery")
    worker.start()
    return stop
