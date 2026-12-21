"""Queueing corrections for the Share corrections setting (plan 2026-11-14-2200 section 5, V1.3; the design, Hub page.x, 10.5.2).

When `label_reader.share_corrections` is on and the reader on this Hub keeps a correction queue (API 1.1), a record
whose saved values differ from what the label reader read is queued on the reader: the record's stored photos, the
reading as predicted, the values as saved now (corrected), where the reading came from (`local` or `cloud`) and the
record id (the last two only when the reader says it takes them). One entry per record item: the key is the record
id for the first item, `<id>.<n>` for the others; the reader replaces an entry of the same key.

`schedule(rid)` is called after a save by intake_history: `record_save` (a field changed before Add), `apply` (a hand
edit or an accepted suggestion) and `undo`. All three come to `sync`, which makes the record's entries match its
values: queue what differs, delete the entry of an item that no longer differs. It runs in a background thread and
never raises into the save.

The record keeps `share.xml` beside its record (so retention removes it with the record: it was
`share.json`, which is read when there is no XML yet and moved once, by profiles/statexml.py):
    {"entries": {key: reader entry id | None}, "failed": {"reason": str, "at": iso} | None}
and `state(rid)` is what a record's reply shows: {"state": "waiting" | "not_queued" | "none", "reason": str | None,
"entries": int}. "not_queued" is a failure to talk to the reader (it did not answer, refused, was too small ...);
the settings that make queueing not apply (off, no reader here, no feedback capability, no photo, nothing differs)
are "none", never an error. `retry(rid)` runs `sync` again at once and returns the new state.

In ENTERPRISE_PG the same state is one row of `delivery.share_state` (O22) per record, with the same meaning: both
empty is no row, the reason is cut to 300 characters. A database that does not answer raises `moved_store.Unreachable`,
never "nothing queued". Records are still folders, so `forget` deletes the rows of deleted records and of records
whose folder is gone (orphans).

No address is ever in a request body (local_reader._check_body)."""
from __future__ import annotations

import json
import logging
import threading

from . import config, datastore_mode, local_reader, moved_store
from .enterprise.store.repos import forms
from .profiles import statexml

log = logging.getLogger(__name__)  # this module's logger

CODE = "O22"                        # the store's guard-list code
FILE = "share.json"                 # the name statexml goes by: the state is share.xml, an old file share.json
_TABLE = forms.Records("delivery.share_state", ("record_id",), json_columns=("entries",))  # O22 in ENTERPRISE_PG
SENDING_RECHECK = 15.0              # seconds until a record is looked at again when its entry was being sent
INLINE = False                      # tests: run the queueing in the caller's thread
_LOCKS: dict[str, threading.Lock] = {}  # one lock per record id: one sync at a time in this process
_LOCKS_LOCK = threading.Lock()  # guards _LOCKS and _RECHECKS
_RECHECKS: set[str] = set()         # the records with such a look ahead of them


def _lock(rid: str) -> threading.Lock:
    with _LOCKS_LOCK:
        return _LOCKS.setdefault(rid, threading.Lock())


def _path(rid: str):
    from . import intake_history
    return intake_history._dir(rid) / FILE


def _in_db() -> bool:
    """The state is in PostgreSQL (ENTERPRISE_PG); False: the files, as today."""
    return moved_store.in_database(CODE)


def _guard_path(rid: str):
    from . import intake_history
    path = _path(rid)                       # a bad id raises here in every mode
    if _in_db():
        return path                         # the store is the table: in_database has guarded it
    datastore_mode.guard_store("O22", statexml.xml_path(path))
    datastore_mode.guard_store("O22", path)
    intake_history._guard_record(path.parent)
    return path


def _state_of(row: dict | None) -> dict:
    """A table row as the file's dict: {"entries": {...}, "failed": {"reason", "at"} | None}."""
    if row is None:
        return {"entries": {}, "failed": None}
    ent = row.get("entries")
    if isinstance(ent, str):
        ent = json.loads(ent)
    failed = None
    if row.get("failed_reason") is not None or row.get("failed_at") is not None:
        failed = {"reason": row.get("failed_reason"), "at": row.get("failed_at")}
    return {"entries": dict(ent) if isinstance(ent, dict) else {}, "failed": failed}


def _db_read(rid: str) -> dict:
    with moved_store.read() as tx:
        return _state_of(_TABLE.get(tx, rid))


def _merged(current: dict, base: dict, st: dict) -> dict:
    """Another process changed the row since `base` was read: keep its entries, apply only this run's changes."""
    entries = dict(current["entries"])
    for key in base["entries"].keys() - st["entries"].keys():
        entries.pop(key, None)              # this run deleted it
    for key, eid in st["entries"].items():
        if key not in base["entries"] or base["entries"][key] != eid:
            entries[key] = eid              # this run set it
    return {"entries": entries, "failed": st["failed"]}


def _db_write(rid: str, st: dict, base: dict | None) -> None:
    """One transaction, serialized across processes (a table lock also covers a row not there yet);
    the row is never written over a change this run did not see."""
    with moved_store.write() as tx:
        tx.cur.execute("LOCK TABLE delivery.share_state IN SHARE ROW EXCLUSIVE MODE")    # the service role has no advisory locks
        current = _state_of(_TABLE.get(tx, rid, lock=True))
        if base is not None and current != base:
            st = _merged(current, base, st)
        if not st["entries"] and not st["failed"]:
            _TABLE.delete(tx, {"record_id": rid})
            return
        failed = st["failed"] or {}
        reason = failed.get("reason")
        _TABLE.put(tx, {"record_id": rid, "entries": st["entries"],
                        "failed_reason": None if reason is None else str(reason)[:300],
                        "failed_at": None if failed.get("at") is None else str(failed["at"])})


def forget(rids) -> int:
    """ENTERPRISE_PG: delete the rows of the deleted records `rids` and of every record whose folder is gone (an
    orphan a failed earlier delete left); returns how many. Files: nothing to do, the file went with its folder.
    Without the records' root folder (not mounted) no row counts as an orphan."""
    from . import intake_history
    if not _in_db():
        return 0
    gone = {rid for rid in rids if isinstance(rid, str)}
    seen = intake_history._root().is_dir()    # False: the records cannot be seen, which is not "deleted"
    with moved_store.write() as tx:
        for row in _TABLE.rows(tx):
            rid = row["record_id"]
            if rid in gone or not seen:
                continue
            try:
                if not intake_history._dir(rid).is_dir():
                    gone.add(rid)
            except intake_history.HistoryError:
                gone.add(rid)               # not a record id at all
        return sum(_TABLE.delete(tx, {"record_id": rid}) for rid in sorted(gone))


def _read(rid: str) -> dict:
    try:
        path = _guard_path(rid)
    except datastore_mode.DatastoreRefused:
        raise
    except Exception:  # noqa: BLE001 - a bad id: nothing waits
        return {"entries": {}, "failed": None}
    if _in_db():
        return _db_read(rid)                # Unreachable propagates: never "nothing waits"
    try:
        d = statexml.read(path, mode=0o600)
    except datastore_mode.DatastoreRefused:
        raise
    except Exception:  # noqa: BLE001 - a bad file: nothing waits
        return {"entries": {}, "failed": None}
    ent = d.get("entries") if isinstance(d, dict) and isinstance(d.get("entries"), dict) else {}
    failed = d.get("failed") if isinstance(d, dict) and isinstance(d.get("failed"), dict) else None
    return {"entries": ent, "failed": failed}


def _snapshot(st: dict) -> dict:
    """A copy of the state as read, which the database write compares against."""
    return {"entries": dict(st["entries"]), "failed": dict(st["failed"]) if st["failed"] else None}


def _write(rid: str, st: dict, base: dict | None = None) -> None:
    p = _guard_path(rid)
    if _in_db():
        _db_write(rid, st, base)
        return
    if not st["entries"] and not st["failed"]:
        statexml.unlink(p)                  # both forms: a left-over share.json would be read back
        return
    # one release: v0.6.2 reads share.json after a rollback, as it wrote it: json.dumps(st, indent=1), no newline
    statexml.write(p, st, mode=0o600, state_owned=True, old_format=lambda d: json.dumps(d, indent=1).encode("utf-8"))


def state(rid: str) -> dict:
    """What a record shows: {"state": "waiting" | "not_queued" | "none", "reason", "entries"}. Datastore refusals propagate."""
    st = _read(rid)
    if st["failed"]:
        return {"state": "not_queued", "reason": str(st["failed"].get("reason") or "not queued"),
                "entries": len(st["entries"])}
    if st["entries"]:
        return {"state": "waiting", "reason": None, "entries": len(st["entries"])}
    return {"state": "none", "reason": None, "entries": 0}


def entry_records() -> dict[str, str]:
    """{reader entry id: the record's id} for every kept record that has queued entries (what share.xml holds)."""
    from . import intake_history
    out: dict[str, str] = {}
    try:
        ids = intake_history._ids_newest_first()
        rows = None
        if _in_db():
            with moved_store.read() as tx:
                rows = {row["record_id"]: _state_of(row) for row in _TABLE.rows(tx)}
        for rid in ids:
            st = _read(rid) if rows is None else rows.get(rid, {"entries": {}})
            for eid in st["entries"].values():
                if eid:
                    out[str(eid)] = rid
    except moved_store.Unreachable:
        raise                               # never an empty map
    except OSError:
        pass
    return out


def want(cfg: dict) -> bool:
    """Queueing applies: the setting is on, and the reader is the one the kit installed on this Hub."""
    from . import share_corrections
    return share_corrections.saved(cfg) and share_corrections.refusal(cfg) is None


# ---------------------------------------------------------------- what differs

def _norm(k: str, v):
    if v is None or v == "":
        return None
    if k == "color_hex":
        return str(v).lstrip("#").upper()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return round(float(v), 3)
    return v.strip() if isinstance(v, str) else v


def _key(rid: str, n: int) -> str:
    return rid if n == 0 else f"{rid}.{n}"


def _wanted(rec: dict) -> dict:
    """{key: (predicted, corrected, source)} for each saved item whose values differ from the stored reading."""
    from .intake_history import FIELDS
    read = rec.get("read") if isinstance(rec.get("read"), dict) else None
    if not read:
        return {}
    items = [i for i in read.get("items") or [] if isinstance(i, dict)]
    eng = read.get("engine") if isinstance(read.get("engine"), dict) else {}
    source = "cloud" if eng.get("reader") == "cloud" else "local"
    out = {}
    for n, s in enumerate(rec.get("saved") or []):
        if n >= len(items) or not isinstance(s, dict) or not s.get("spool_ids"):
            continue
        pred = {k: items[n].get(k) for k in FIELDS}
        cur = {k: (s.get("values") or {}).get(k) for k in FIELDS}
        if any(_norm(k, pred[k]) != _norm(k, cur[k]) for k in FIELDS):
            out[_key(rec["id"], n)] = (pred, cur, source)
    return out


def _wanted_keys(rec: dict) -> list[str]:
    read = rec.get("read") if isinstance(rec.get("read"), dict) else {}
    return [_key(rec["id"], n) for n in range(min(len(read.get("items") or []), len(rec.get("saved") or [])))]


def _note(rec: dict) -> str:
    live = [r for r in rec.get("revisions") or [] if isinstance(r, dict) and not r.get("undone")]
    return str(live[-1].get("note") or "")[:500] if live else ""


# ---------------------------------------------------------------- the queue

def _find(cfg: dict, key: str) -> str | None:
    for e in local_reader.feedback_list(cfg)["entries"]:
        if e.get("record") == key and e.get("id") not in (None, ""):
            return str(e["id"])
    return None


def _has_revisions(cfg: dict, eid: str) -> bool:
    """The reader still has the entry and can put a newer revision in its place."""
    return any(str(e.get("id")) == eid and "revision" in e for e in local_reader.feedback_list(cfg)["entries"])


def _forget(cfg: dict, key: str, eid, rid: str) -> None:
    """Delete the reader's entry for `key`; an entry that is gone already is fine."""
    eid = eid or _find(cfg, key)
    if not eid:
        return
    try:
        _guard_path(rid)
        local_reader.feedback_delete(cfg, str(eid))
    except local_reader.LocalReaderError as e:
        if e.code != "not_found":
            raise


def sync(rid: str, cfg: dict | None = None) -> dict:
    """Make the reader's entries for the record match its values now; returns `state(rid)`. Datastore refusals propagate."""
    try:
        _guard_path(rid)
        with _lock(rid):
            return _sync(rid, cfg if cfg is not None else config.load())
    except (datastore_mode.DatastoreRefused, moved_store.Unreachable):
        raise
    except Exception:  # noqa: BLE001 - queueing must never reach the save
        log.exception("share corrections: record %s", rid)
        return state(rid)


def _sync(rid: str, cfg: dict) -> dict:
    from . import intake_history as ih
    _guard_path(rid)
    try:
        rec = ih._load(rid)
    except ih.HistoryError:
        return {"state": "none", "reason": None, "entries": 0}
    st = _read(rid)
    base = _snapshot(st)                    # as read: a write in the database applies only this run's changes
    on = want(cfg)
    wanted = _wanted(rec) if on else {}
    if wanted and not ih._photos(ih._dir(rid)):
        wanted = {}                         # no photo, no entry
    # the Hub's map is lost (or never was): the reader's list knows the entries of a record that was revised
    lookup = (on and not wanted and not st["entries"] and not st["failed"] and bool(rec.get("revisions"))
              and bool(_wanted_keys(rec)))
    if not wanted and not st["entries"] and not st["failed"] and not lookup:
        return state(rid)
    if wanted or lookup:
        from . import share_corrections
        h = local_reader.health(cfg)
        share_corrections.check_health_refusal(h)
        caps = h["capabilities"]
        if not caps.get("feedback"):
            if lookup:
                return state(rid)           # nothing was queued that we know of, and the reader is not asked twice
            if h.get("ok") or caps.get("known_from") != "none":
                wanted = {}                 # a reader without the queue: nothing to do
            else:
                return _fail(rid, st, "the Label Reader did not answer: " + str(h.get("error") or "no answer"), base)
    try:
        if lookup and caps.get("source_record"):
            for key in _wanted_keys(rec):
                _guard_path(rid)
                if _find(cfg, key):
                    st["entries"][key] = None
        for key, eid in list(st["entries"].items()):
            _guard_path(rid)
            if key not in wanted:           # no longer differs (Undo, or edited back): its entry goes
                _forget(cfg, key, eid, rid)
                del st["entries"][key]
        if wanted:
            images = []
            for photo in ih._photos(ih._dir(rid)):
                _guard_path(rid)
                images.append(photo.read_bytes())
            for key, (pred, cur, source) in wanted.items():
                _guard_path(rid)
                old = {}
                if st["entries"].get(key) and not caps.get("source_record"):
                    if _has_revisions(cfg, st["entries"][key]):
                        old = {"replaces": st["entries"][key]}      # keeps its id: the recipient may have the older one
                    else:
                        _forget(cfg, key, st["entries"][key], rid)  # a reader that cannot replace an entry
                _guard_path(rid)
                out = local_reader.feedback_add(cfg, images, pred, cur, _note(rec), source=source, record=key,
                                                caps=caps, **old)
                eid = out.get("id") if isinstance(out, dict) else None
                st["entries"][key] = str(eid) if eid not in (None, "") else None
    except local_reader.LocalReaderError as e:
        if e.code == "send_running":        # its entry is in the package on its way: it cannot be taken out until that ends
            _recheck(rid)
        return _fail(rid, st, str(e), base)
    st["failed"] = None
    _write(rid, st, base)
    return state(rid)


def _fail(rid: str, st: dict, reason: str, base: dict | None = None) -> dict:
    import datetime
    _guard_path(rid)
    log.warning("share corrections: record %s not queued: %s", rid, reason)
    st["failed"] = {"reason": reason[:300], "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
    try:
        _write(rid, st, base)
    except (datastore_mode.DatastoreRefused, moved_store.Unreachable):
        raise
    except Exception:  # noqa: BLE001
        log.exception("share corrections: cannot keep the state of record %s", rid)
    return state(rid)


def _background_sync(rid: str) -> None:
    try:
        sync(rid)
    except datastore_mode.DatastoreRefused as exc:
        log.warning("share corrections: background sync refused (%s). %s", exc.reason, exc.action)
    except moved_store.Unreachable as exc:
        log.warning("share corrections: record %s not synced, the database did not answer: %s", rid, exc)


def _recheck(rid: str) -> None:
    """Run `sync` again a little later, once for a record however often it is asked."""
    def again() -> None:
        with _LOCKS_LOCK:
            _RECHECKS.discard(rid)
        _background_sync(rid)
    with _LOCKS_LOCK:
        if rid in _RECHECKS:
            return
        _RECHECKS.add(rid)
    timer = threading.Timer(SENDING_RECHECK, again)
    timer.daemon = True
    timer.start()


def schedule(rid) -> None:
    """After a save: queue in the background when it applies. Refuses blocked stores before scheduling."""
    try:
        if not isinstance(rid, str):
            return
        _guard_path(rid)
        if not (want(config.load()) or _read(rid)["entries"] or _read(rid)["failed"]):
            return
        if INLINE:
            sync(rid)
        else:
            threading.Thread(target=_background_sync, args=(rid,), name="share-corrections", daemon=True).start()
    except datastore_mode.DatastoreRefused:
        raise
    except moved_store.Unreachable as exc:   # after a committed save: logged, the stored state is left as it is
        log.warning("share corrections: record %s not scheduled, the database did not answer: %s", rid, exc)
    except Exception:  # noqa: BLE001
        log.exception("share corrections: cannot schedule record %s", rid)


def retry(rid: str) -> dict:
    """Try again now (V1.4's route calls this for a record shown as not queued); returns `state(rid)`."""
    return sync(rid)
