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
import shlex
import sqlite3
import stat
import subprocess
import sys
import threading
import time

from . import config, demo, hostlayout, locks, pairing, safe_fs, webhook_transport

KINDS = ("hub.started", "hub.updated", "backup.finished", "backup.failed")  # Public operational event types permitted for delivery.
MAX_TRIES = 4  # Stop automatic delivery after this many network attempts.


def _path():
    return config.paths().state / "webhook-delivery.sqlite3"


_CONTROL = locks.ProcessLock(lambda: _path().with_suffix(".lock"))  # Serialize rule changes against an in-flight delivery.


def _db():
    path = _path()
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


def configure(data, *, ent=False, issuer=None):
    if demo.is_on():
        raise webhook_transport.Refusal("Webhook delivery is disabled in demo mode.")
    with _CONTROL, closing(_db()) as db, db:
        rid = data.get("id")
        row = db.execute("SELECT * FROM rules WHERE id=?", (rid,)).fetchone() if isinstance(rid, str) else None
        if rid is not None and (not row or type(data.get("version")) is not int or row["version"] != data["version"]):
            raise webhook_transport.Refusal("Subscription changed. Reload before editing.")
        if row and data.get("disable") is True:
            db.execute("UPDATE rules SET enabled=0,version=version+1 WHERE id=?", (rid,))
            db.execute("UPDATE deliveries SET state='revoked' WHERE rule=? AND state IN ('ready','sending')", (rid,))
            return {"id": rid}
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
        if (not row or not row["enabled"]) and db.execute("SELECT count(*) FROM rules WHERE enabled=1").fetchone()[0] >= 32:
            raise webhook_transport.Refusal("The active subscription limit is 32.")
        key = secrets.token_urlsafe(32)
        rid = rid or secrets.token_hex(12)
        db.execute("INSERT OR REPLACE INTO rules VALUES (?,?,?,?,?,?,?,?,?)",
                   (rid, row["version"] + 1 if row else 1, url, exception, json.dumps(kinds), 1, key, ent, issuer))
        if row:
            db.execute("UPDATE deliveries SET state='revoked' WHERE rule=? AND state IN ('ready','sending')", (rid,))
        return {"id": rid, "signing_key": key}


def view():
    if demo.is_on() or not _path().is_file():
        return {"rules": [], "deliveries": [], "kinds": KINDS}
    with closing(_db()) as db:
        rules = [dict(r) for r in db.execute("SELECT id, version, url, private_ip, kinds, enabled FROM rules ORDER BY rowid DESC LIMIT 100")]
        for r in rules:
            r["kinds"] = json.loads(r["kinds"])
        return {"rules": rules, "kinds": KINDS, "deliveries": [dict(r) for r in db.execute(
                "SELECT id, rule, kind, attempts, state FROM deliveries ORDER BY rowid DESC LIMIT 100")]}


# What a root process has run in its place (-I -c), the standard library only: the insert of `enqueue`. argv: the
# database; standard input: the event's id, at, kind and signature facts.
_ENQUEUE = """
import hashlib, json, sqlite3, sys, time
from contextlib import closing
ident, at, kind, fp = json.load(sys.stdin)
with closing(sqlite3.connect(sys.argv[1], timeout=6)) as db, db:
    db.execute("BEGIN IMMEDIATE")
    for rule, version, kinds in db.execute("SELECT id, version, kinds FROM rules WHERE enabled=1").fetchall():
        if kind not in json.loads(kinds):
            continue
        text = json.dumps([rule, version, ident, at], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        db.execute("INSERT OR IGNORE INTO deliveries VALUES (?,?,?,?,?,?,?,'ready',0,?)",
                   (hashlib.sha256(text.encode()).hexdigest(), rule, version, ident, kind, at, fp, time.time()))
"""
_ENQUEUE_TIMEOUT_S = 30  # the child is killed after this
_REASON_LIMIT = 200  # characters of a failure's reason that are logged
_SIDE_FILES = ("-journal", "-wal", "-shm")  # endings of the files SQLite keeps beside a database


def _as_owner():
    """The `subprocess` arguments that run a child with the rights of the Hub's service account: its user, its own group
    whatever group the queue has, and no others. Empty when this process is not root: the child is itself."""
    if not safe_fs.supported() or not safe_fs.really_root():
        return {}
    import pwd  # not on Windows

    account = pwd.getpwnam(hostlayout.HUB_USER)  # KeyError without it
    if account.pw_uid == 0:
        raise PermissionError(f"the account {hostlayout.HUB_USER} has root's rights")
    return {"user": account.pw_uid, "group": account.pw_gid, "extra_groups": [],
            "env": {"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")}}


def _failure_reason(exc):
    """One printable line of limited length that says why the child did not queue the event."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"the queue writer did not finish within {exc.timeout} s"
    if isinstance(exc, KeyError):
        return f"there is no account {hostlayout.HUB_USER}"
    text = str(exc)
    if isinstance(exc, subprocess.CalledProcessError):
        lines = (exc.stderr or "").strip().splitlines()  # the last one names the error
        text = lines[-1] if lines else f"the queue writer ended with status {exc.returncode}"
    # the child's error can quote what is stored in the queue
    return "".join(c if c.isprintable() else " " for c in text)[:_REASON_LIMIT]


def _lacks(found, account, need):
    """True when `account`, with its own group only, lacks the rights `need` on a file that has the stat `found`."""
    shift = 6 if found.st_uid == account.pw_uid else 3 if found.st_gid == account.pw_gid else 0
    return (found.st_mode >> shift) & need != need


def _repair_command(path):
    """The command that gives the queue, its side files and its folder back to the Hub's service account, when the
    account lacks rights on one of them; else empty (another fault, which the command would not correct)."""
    import pwd  # not on Windows

    user = hostlayout.HUB_USER  # the account and its group
    try:
        account = pwd.getpwnam(user)
        folder = os.lstat(path.parent)
        found = {name: os.lstat(name) for name in (path, *(path.with_name(path.name + end) for end in _SIDE_FILES))
                 if os.path.lexists(name)}
    except (KeyError, OSError):
        return ""
    if account.pw_uid == 0 or stat.S_ISLNK(folder.st_mode) or path not in found or stat.S_ISLNK(found[path].st_mode):
        return ""
    found = {name: at for name, at in found.items() if not stat.S_ISLNK(at.st_mode)}
    if not _lacks(folder, account, 0o3) and not any(_lacks(at, account, 0o6) for at in found.values()):
        return ""
    files = " ".join(shlex.quote(str(name)) for name in (path.parent, *found))  # the folder first: it must be enterable
    # chmod follows a link, so it runs with the account's rights, not root's
    return f"sudo chown -h {user}:{user} {files} && sudo -u {user} chmod u+rwX {files}"


def _enqueue_as_owner(event, fp):
    """Have a child queue `event`: this process, running as root, never opens the queue, whoever owns it. What the child
    cannot write is not queued; the error names the reason and, where one is known, the way to correct it."""
    path = _path()
    try:
        subprocess.run([sys.executable, "-I", "-c", _ENQUEUE, str(path)],
                       input=json.dumps([event["id"], event["at"], event["kind"], fp]), text=True, capture_output=True,
                       cwd="/", start_new_session=True, timeout=_ENQUEUE_TIMEOUT_S, check=True, **_as_owner())
    except (KeyError, OSError, subprocess.SubprocessError) as exc:
        advice = ""  # what the owner can do
        if isinstance(exc, KeyError):
            advice = " Run the installer again."
        elif command := _repair_command(path):
            advice = f" To correct the queue's rights, run: {command}"
        raise RuntimeError(f"{_failure_reason(exc)}. The event was not queued for delivery.{advice}") from exc


def _insert(event, fp):
    """Queue `event` for every enabled rule that wants it, in this process."""
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for rule in db.execute("SELECT id, version, kinds FROM rules WHERE enabled=1"):
            if event["kind"] not in json.loads(rule["kinds"]):
                continue
            key = hashlib.sha256(_json([rule["id"], rule["version"], event["id"], event["at"]])).hexdigest()
            db.execute("INSERT OR IGNORE INTO deliveries VALUES (?,?,?,?,?,?,?,'ready',0,?)",
                       (key, rule["id"], rule["version"], event["id"], event["kind"], event["at"], fp, time.time()))


def enqueue(event):
    if demo.is_on() or not _public_event(event) or not _path().is_file():
        return
    fp = _signature_facts(event)
    if safe_fs.really_root():
        _enqueue_as_owner(event, fp)
    else:
        _insert(event, fp)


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


def pump_one():
    if demo.is_on() or not _path().is_file():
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
        while not stop.is_set():
            try:
                if pump_one():
                    continue
            except Exception:
                pass
            stop.wait(5)
    worker = threading.Thread(target=work, daemon=True, name="webhook-delivery")
    worker.start()
    return stop
