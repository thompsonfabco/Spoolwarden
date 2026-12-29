"""Enable-import and disable-carry continuity between the XML event store and PostgreSQL `audit.*` (§3.4)."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ... import event_kinds, events, iso_time
from . import trail_word
from .repos.events import DB_HIGH_NOTE, _clean_text, _truncate_party

log = logging.getLogger("spoolwarden.enterprise.store.event_import")

UNREACHABLE_CARRY_MARGIN = 10000
REMOVED_MIN_DAYS = 30   # the file store's retention never removes a month that ended less than this long ago
VALUE_MAX, VALUES_MAX = 4000, 32     # what audit.event takes: a value's characters, an event's values
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class SwitchOnStopped(RuntimeError):
    """The switch on would leave a trail that does not verify; nothing of it is kept. The text tells the owner."""


def _read_all_file_events(file_store: events.EventStore) -> list[dict[str, Any]]:
    """Read all kept events directly from the XML month files, oldest id first."""
    out: list[dict[str, Any]] = []
    with file_store._reader() as d:
        if d is None:
            return []
        for name in file_store._months(d):
            out.extend(events._read_file(d, name))
    out.sort(key=lambda e: (e["id"], e["at"]))
    return [e for i, e in enumerate(out) if i == 0 or e["id"] != out[i - 1]["id"]]


def _chain_starts_from_file(file_store: events.EventStore) -> dict[str, int]:
    el = file_store.read_note("chain-start.xml")
    if el is None:
        return {}
    out: dict[str, int] = {}
    for k in el.findall("kind"):
        try:
            out[str(k.get("name"))] = int(k.get("from"))
        except (TypeError, ValueError):
            continue
    return out


def _read_db_high_note(file_store: events.EventStore) -> tuple[int, int, str]:
    """Return `(last_id, chain_id, hash_hex)` from `events/db-high.xml`, or `(0, 0, ZERO_HASH)`."""
    el = file_store.read_note(DB_HIGH_NOTE)
    if el is None:
        return 0, 0, events.ZERO_HASH
    try:
        high_id = max(int(el.get("id", "0")), 0)
    except ValueError:
        high_id = 0
    try:
        chain_id = max(int(el.get("chain-id", el.get("id", "0"))), 0)
    except ValueError:
        chain_id = high_id
    hash_hex = str(el.get("hash") or "").strip().lower()
    if not _HEX64.match(hash_hex):
        hash_hex = events.ZERO_HASH
    return high_id, chain_id, hash_hex


def _verify_file_events(
    file_events: list[dict[str, Any]],
    chain_starts: dict[str, int],
    heads: frozenset[str] = frozenset(),
    old_until: int = 0,
    removals: tuple[tuple[int, str, int], ...] = (),
) -> tuple[list[dict[str, str]], int | None]:
    """The chain of `file_events` as their hashes give it. Returns the records of the links that
    break and pass, as `import_adapters.events.chain_gaps` says (`removals`: the prune note's), and the first event of
    a break that does not (None without one). Nothing stops here: a changed or unhashed event is imported as it is, and
    the check of the finished trail lists every one of them and every such break (`trail_word`)."""
    from ...import_adapters.events import chain_gaps

    chain: list[tuple[int, str, str]] = []  # the chained events as (id, hash it follows, own hash)
    unchained: list[int] = []               # ids of the events without a hash
    for ev in file_events:
        entry_hash = str(ev.get("entry_hash") or "")
        ev_prev = str(ev.get("prev_hash") or "")
        if _HEX64.match(ev_prev) and _HEX64.match(entry_hash):
            chain.append((int(ev["id"]), ev_prev, entry_hash))
        else:
            unchained.append(int(ev["id"]))
    return chain_gaps(chain, heads, unchained, old_until=old_until, removals=removals)


def _file_high_water(file_store: events.EventStore) -> int:
    """The file store's high-water mark: the highest id its prune, a restore or a disable's carry accounted for."""
    with file_store._reader() as d:
        return file_store._high_water(d)


def _owner_kinds(cur: Any) -> set[str]:
    """The kinds only the database owner writes (`audit.kind.writer = 'owner'`: a merge, a prune, a restore): the file
    store never writes one, and imported as is it would bypass the writer check of `api.event_append`."""
    cur.execute("SELECT name FROM audit.kind WHERE writer = 'owner'")
    return {str(r[0]) for r in cur.fetchall()}


def _value_columns(data: dict) -> tuple[list[str], list[str]]:
    """Names and values as `audit.event` takes them: what is over a limit is cut, and the chain hash stays the one of
    the full text, so the check of the trail names the event."""
    kept = [(str(k), _clean_text(v)) for k, v in data.items() if v is not None][:VALUES_MAX]
    return ([k for k, _v in kept],
            [v if len(v) <= VALUE_MAX else v[:VALUE_MAX - 3] + "..." for _k, v in kept])


def _backup_role_name(cur: Any) -> str | None:
    cur.execute("SELECT role FROM ops.process_role WHERE process = 'backup' LIMIT 1")
    row = cur.fetchone()
    if row and row[0]:
        return str(row[0])
    cur.execute("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'sw_backup'")
    if cur.fetchone():
        return "sw_backup"
    return None


def _ensure_event_month_partition(cur: Any, dt: datetime, backup_role: str | None) -> None:
    from psycopg import sql

    utc = dt.astimezone(timezone.utc)
    start = datetime(utc.year, utc.month, 1, tzinfo=timezone.utc)
    if utc.month == 12:
        end = datetime(utc.year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(utc.year, utc.month + 1, 1, tzinfo=timezone.utc)
    part_name = f"event_y{utc.year:04d}m{utc.month:02d}"
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"audit.{part_name}",))
    exists = bool((cur.fetchone() or [False])[0])
    if not exists:
        # DDL takes no bound parameters: the bounds go in as literals
        stmt = sql.SQL("CREATE TABLE {} PARTITION OF audit.event FOR VALUES FROM ({}) TO ({})").format(
            sql.Identifier("audit", part_name), sql.Literal(start.isoformat()), sql.Literal(end.isoformat())
        )
        cur.execute(stmt)
    cur.execute(sql.SQL("REVOKE ALL ON TABLE ") + sql.Identifier("audit", part_name) + sql.SQL(" FROM PUBLIC"))
    if backup_role:
        cur.execute(
            sql.SQL("GRANT SELECT ON TABLE ")
            + sql.Identifier("audit", part_name)
            + sql.SQL(" TO ")
            + sql.Identifier(backup_role)
        )


def _parse_ev_at(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    parsed = iso_time.parse_utc(str(raw or ""))
    if parsed is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    return parsed


def _insert_file_event(cur: Any, ev: dict[str, Any], ev_at: datetime) -> None:
    sub = ev.get("subject") or {}
    act = ev.get("actor") or {}
    cond = ev.get("condition")
    cond_key = str(cond["key"]) if isinstance(cond, dict) and cond.get("key") else None
    cond_state = str(cond["state"]) if isinstance(cond, dict) and cond.get("state") in ("raised", "cleared") else None
    data = ev.get("data") or {}
    names, values = _value_columns(data)
    entry_hash = str(ev.get("entry_hash") or "")
    prev_hash = str(ev.get("prev_hash") or events.ZERO_HASH)
    has_hash = bool(_HEX64.match(entry_hash) and _HEX64.match(prev_hash))
    prev_bytes = bytes.fromhex(prev_hash) if has_hash else None
    hash_bytes = bytes.fromhex(entry_hash) if has_hash else None
    undo_of = int(ev["undo_of"]) if ev.get("undo_of") is not None else None

    cur.execute(
        "INSERT INTO audit.event ("
        "id, stored_at, at, kind, severity, "
        "subject_type, subject_id, subject_name, "
        "actor_type, actor_id, actor_name, "
        "actor_user_id, condition_key, condition_state, undo_of, security, "
        "value_names, value_values, chain_version, prev_hash, hash"
        ") VALUES ("
        "%s, %s, %s, %s, %s, "
        "%s, %s, %s, "
        "%s, %s, %s, "
        "NULL, %s, %s, %s, %s, "
        "%s, %s, 1, %s, %s"
        ")",
        (
            int(ev["id"]),
            ev_at,
            ev_at,
            str(ev["kind"]),
            str(ev.get("severity") or "info"),
            _clean_text(sub.get("type") or "hub"),
            _truncate_party(sub.get("id") or ""),
            _truncate_party(sub.get("name") or ""),
            _clean_text(act.get("type") or "hub"),
            _truncate_party(act.get("id") or ""),
            _truncate_party(act.get("name") or ""),
            cond_key,
            cond_state,
            undo_of,
            has_hash,
            names,
            values,
            prev_bytes,
            hash_bytes,
        ),
    )


def _upsert_condition(cur: Any, ev: dict[str, Any]) -> None:
    cond = ev.get("condition")
    if not isinstance(cond, dict) or not cond.get("key"):
        return
    sub = ev.get("subject") or {}
    act = ev.get("actor") or {}
    data = ev.get("data") or {}
    names, values = _value_columns(data)
    ev_at = _parse_ev_at(ev.get("at"))
    cur.execute(
        "INSERT INTO audit.condition ("
        "key, state, event_id, event_at, event_kind, event_severity, "
        "subject_type, subject_id, subject_name, "
        "actor_type, actor_id, actor_name, "
        "value_names, value_values"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (key) DO UPDATE SET "
        "state = EXCLUDED.state, event_id = EXCLUDED.event_id, event_at = EXCLUDED.event_at, "
        "event_kind = EXCLUDED.event_kind, event_severity = EXCLUDED.event_severity, "
        "subject_type = EXCLUDED.subject_type, subject_id = EXCLUDED.subject_id, "
        "subject_name = EXCLUDED.subject_name, actor_type = EXCLUDED.actor_type, "
        "actor_id = EXCLUDED.actor_id, actor_name = EXCLUDED.actor_name, "
        "value_names = EXCLUDED.value_names, value_values = EXCLUDED.value_values "
        "WHERE audit.condition.event_id <= EXCLUDED.event_id",
        (
            str(cond["key"]),
            "raised" if cond.get("state") != "cleared" else "cleared",
            int(ev["id"]),
            ev_at,
            str(ev["kind"]),
            str(ev.get("severity") or "info"),
            _clean_text(sub.get("type") or "hub"),
            _truncate_party(sub.get("id") or ""),
            _truncate_party(sub.get("name") or ""),
            _clean_text(act.get("type") or "hub"),
            _truncate_party(act.get("id") or ""),
            _truncate_party(act.get("name") or ""),
            names,
            values,
        ),
    )


def removal(cur: Any, trail: Any, keep_days: int, trail_holds: Callable[[], bool],
            way: list | None = None) -> dict[str, str] | None:
    """The values of the `audit.pruned` record for the events the file store's retention removed between the database's
    trail and the kept files (`trail`: `import_adapters.events.file_trail`), None when nothing is to be recorded or a
    condition is missing: the verifier then reports the gap. Read before the file events are imported. `trail_holds`
    verifies the database's own trail.

    The high-water mark covers every missing id, and where the prune's note has an entry older than the first kept
    chained event, that event follows exactly the hash of one. Without a database trail only the start is recorded
    (partition `events-files`), and a database head in the note explains it too (`FileTrail.unexplained_start`).
    Behind one (`events-hole`) also: every kept file event is newer than the database's
    newest id; the first chained one follows a hash the database does not hold; the database's trail, which holds the
    event before the gap, verifies. A Hub that pruned before the note existed has no such entry: then the month of the
    first kept chained event began more than `keep_days` (at least 30) ago, after the event before the gap. When that
    alone is missing, `way` gets (that event's id, the day from which it holds, the days that hold today)."""
    if trail is None:
        return None
    cur.execute("SELECT last_id, chain_id, chain_hash FROM audit.chain_head")
    row = cur.fetchone()
    last_id, chain_id, chain_hash = (int(row[0]), int(row[1]), bytes(row[2]).hex()) if row else (0, 0, events.ZERO_HASH)
    from ...import_adapters.events import id_ranges, mark_covers

    after = trail.after
    if not _HEX64.match(after) or after == events.ZERO_HASH:
        return None
    if not mark_covers(trail.high_water, trail.first, trail.unchained):
        return None
    speaking = [e for e in trail.note if e[0] < trail.first]       # what the note says lies before the kept files
    noted = next((e for e in speaking if e[1] == after and e[0] > chain_id), None)
    if noted is None and (speaking if chain_id else trail.unexplained_start()):
        return None
    if not chain_id:
        if last_id or trail.first <= 1:
            return None
        return {"anchor_hash": after, "below_id": str(trail.first - 1), "keep_days": "0",
                "partition": "events-files", "removed": "0"}
    first, last = chain_id + 1, trail.first - 1
    if trail.oldest <= last_id or after == chain_hash:
        return None
    cur.execute("SELECT 1 FROM audit.event WHERE hash = %s", (bytes.fromhex(after),))
    if cur.fetchone() is not None:
        return None
    cur.execute("SELECT at FROM audit.event WHERE id = %s AND hash = %s", (chain_id, bytes.fromhex(chain_hash)))
    before_row = cur.fetchone()
    cur.execute("SELECT id FROM audit.event WHERE id >= %s AND id <= %s ORDER BY id", (first, last))
    kept = sorted({int(r[0]) for r in cur.fetchall()} | {i for i in trail.unchained if first <= i <= last})
    removed = last - first + 1 - len(kept)
    if before_row is None or removed <= 0 or not trail_holds():
        return None
    keep = max(noted[2] if noted else int(keep_days), REMOVED_MIN_DAYS)
    if noted is None:
        month = _parse_ev_at(trail.at).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if before_row[0] >= month:
            return None
        now = datetime.now(timezone.utc)
        if month > now - timedelta(days=keep):
            if way is not None:
                way.append((trail.first, month + timedelta(days=keep), (now - month).days))
            return None
    values = {"anchor_hash": after, "before_hash": chain_hash, "below_id": str(last), "first_id": str(first),
              "keep_days": str(keep), "partition": "events-hole", "removed": str(removed)}
    if kept:
        values["unchained"] = id_ranges(kept)
    return values


def stop_words(event_id: int, way: list, listed: bool = False) -> str:
    """Why the trail does not verify and the way on that is true for it. `way`: what `removal` filled. `listed`: a list
    and its word follow, so support is not the way on."""
    if way and way[0][0] == event_id:
        _first, day, days = way[0]
        text = (f"The event trail stops verifying at event {event_id}: the events before it are missing, and they are "
                "not yet old enough for the file store's retention to account for them.")
        if days >= REMOVED_MIN_DAYS:
            from ... import config

            text += (f" In {config.paths().etc / 'config.xml'}, set keep-days of the events element to {days} or less, "
                     "as it was before it was raised, or wait.")
        return text + f" It passes from {day:%Y-%m-%d} (UTC)."
    where = f"stops verifying at event {event_id}" if event_id else "does not verify"
    return (f"The event trail {where}: an event is missing with nothing that accounts for it, or the trail was "
            "changed. Do not change the event files" + ("." if listed else "; ask for support."))


def open_trail(conn: Any) -> None:
    """Let the event writers in again (`cluster._close_event_trail` shut them out), with the caller's transaction;
    nothing to do on a database that was never shut."""
    with conn.cursor() as cur:
        cur.execute("DROP FUNCTION IF EXISTS audit.event_closed() CASCADE")    # CASCADE: the trigger goes with it


def check_switch_on(conn: Any, *, events_dir: Path | None = None) -> None:
    """The import of a switch on, rolled back: SwitchOnStopped, before the switch on has changed anything, for all the
    import would refuse. Other failures are left to the import itself, which comes after the sessions have ended."""
    import psycopg

    try:
        with conn.transaction() as trial:
            import_from_files(conn, events_dir=events_dir)
            raise psycopg.Rollback(trial)
    except SwitchOnStopped:
        raise
    except (ValueError, psycopg.DataError, psycopg.IntegrityError) as exc:     # what the files hold is refused
        raise SwitchOnStopped(f"Enterprise was not switched on and no event was imported. {exc}") from exc
    except Exception:  # noqa: BLE001 - whatever else fails, fails again in the import
        log.debug("The trial import failed; the import reports it", exc_info=True)


def import_from_files(conn: Any, *, events_dir: Path | None = None) -> int:
    """Import kept XML file events into PostgreSQL `audit.event` (preserving ids and v1 hashes).

    On first enable (`audit.chain_head.last_id == 0`), imports all kept file events and sets
    `audit.chain_head` to the file store's head. On re-enable, imports only file events with
    `id > audit.chain_head.last_id`; if the file chain diverged from the database head (after
    an unreachable disable), appends an `audit.chain_merge` v2 security event committing both heads.

    Where the database holds a trail that the file events do not follow on directly, the trail this leaves is verified,
    and SwitchOnStopped undoes the import when it does not hold, or when a file event cannot be taken, unless the word
    for exactly the list was given.

    Returns the number of file events imported.
    """
    file_store = events.EventStore(events_dir)
    all_file_events = _read_all_file_events(file_store)
    file_last_id = file_store.last_id()
    file_head = file_store.chain_head()
    file_conditions = file_store.conditions()
    chain_starts = _chain_starts_from_file(file_store)
    _note_id, note_chain_id, note_hash = _read_db_high_note(file_store)
    high_water = _file_high_water(file_store)

    import psycopg

    with conn.transaction():
        with conn.cursor() as cur:
            # checking a large file trail happens between statements and may pass the owner's idle limit
            cur.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
            cur.execute("INSERT INTO audit.chain_head (singleton) VALUES (true) ON CONFLICT (singleton) DO NOTHING")
            cur.execute("SELECT last_id, chain_id, chain_hash FROM audit.chain_head FOR UPDATE")
            hrow = cur.fetchone()
            db_last_id = int(hrow[0])
            db_chain_id = int(hrow[1])
            db_chain_hash = bytes(hrow[2])
            db_chain_hash_hex = db_chain_hash.hex()
            open_trail(conn)    # after the head's lock: a writer let in waits for it, and for this import's commit

            to_import = [ev for ev in all_file_events if int(ev["id"]) > db_last_id]
            from ...import_adapters.events import (chain_gaps, file_trail, id_ranges, mark_covers, note_heads,
                                                   old_break_until)

            heads = note_heads(file_store.root)
            trail = file_trail(file_store.root)
            gaps, broken = _verify_file_events(to_import, chain_starts, heads, old_break_until(file_store.root),
                                       trail.note if trail else ())

            from .conversion_validate import _database_trail, _verdict

            hole = None     # the record of a gap the file store's retention left behind the database's trail
            way: list = []  # filled when only waiting keeps that gap from being recorded
            if not ((db_chain_id or db_last_id == 0) and to_import):
                trail = None
            if db_chain_id and to_import:       # only then: a first switch on reads no settings here
                from ... import config, watch

                hole = removal(cur, trail, watch.keep_days_now(config.load(), cur), lambda: _database_trail(conn), way)

            backup_role = _backup_role_name(cur)
            ensured_months: set[tuple[int, int]] = set()
            owner_kinds = _owner_kinds(cur)
            not_taken: list[dict] = []      # entries of the list for the events the database does not take
            taken: list[dict] = []
            for ev in to_import:
                kind, detail = ("owner_kind" if str(ev.get("kind") or "") in owner_kinds else ""), ""
                if not kind:
                    ev_at = _parse_ev_at(ev.get("at"))
                    ym = (ev_at.year, ev_at.month)
                    if ym not in ensured_months:
                        _ensure_event_month_partition(cur, ev_at, backup_role)
                        ensured_months.add(ym)
                    try:
                        with conn.transaction():
                            _insert_file_event(cur, ev, ev_at)
                        taken.append(ev)
                    except (psycopg.DataError, psycopg.IntegrityError, ValueError, TypeError, OverflowError) as exc:
                        kind, detail = "refused", str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                if kind:
                    ident = int(ev["id"])
                    not_taken.append(trail_word.entry(kind, ident, ident, mark=trail_word.mark_of(ev),
                                                      since=ev.get("at"), to=ev.get("at"), detail=detail))
            refused_ids = {e["first"] for e in not_taken}

            for kind_name, from_id in chain_starts.items():
                cur.execute(
                    "INSERT INTO audit.chain_start (kind, from_id) VALUES (%s, %s) ON CONFLICT (kind) DO NOTHING",
                    (kind_name, int(from_id)),
                )

            for cond_ev in file_conditions:
                if (db_last_id == 0 or int(cond_ev["id"]) > db_last_id) and int(cond_ev["id"]) not in refused_ids:
                    _upsert_condition(cur, cond_ev)

            max_imported_id = max((int(e["id"]) for e in to_import), default=0)
            new_last_id = max(db_last_id, file_last_id, max_imported_id)
            chained_imported = [e for e in taken if _HEX64.match(str(e.get("entry_hash") or ""))
                                and _HEX64.match(str(e.get("prev_hash") or ""))]

            # first enable of a file trail whose oldest events were pruned: its first chained event follows a hash
            # the database never holds, so record it as a prune (prune_log, the chain head, and a chained
            # audit.pruned event appended below: the only record the verifier trusts). Only when the file store's
            # own high-water mark (its prune, a restore or a disable's carry) covers the missing ids: a start missing
            # otherwise was never pruned, and stays unaccounted for, so `enterprise audit verify` reports it
            first_prev = str(chained_imported[0].get("prev_hash") or "") if chained_imported else ""
            files_pruned_below = 0
            if db_last_id == 0 and _HEX64.match(first_prev) and first_prev != events.ZERO_HASH:
                first_id = int(chained_imported[0]["id"])
                unchained = (int(e["id"]) for e in to_import if int(e["id"]) < first_id)
                if not mark_covers(high_water, first_id, unchained) or (trail and trail.unexplained_start()):
                    log.warning("the imported file trail starts at event %s after a hash nothing in the file store "
                                "accounts for; it is not recorded as a prune", chained_imported[0]["id"])
                else:
                    files_pruned_below = int(chained_imported[0]["id"]) - 1
            if files_pruned_below:
                below_id = files_pruned_below
                anchor = bytes.fromhex(first_prev)
                cur.execute(
                    "INSERT INTO audit.prune_log (partition_name, below_id, anchor_hash, removed, keep_days) "
                    "VALUES ('events-files', %s, %s, 0, 0)",
                    (below_id, anchor),
                )
                cur.execute(
                    "UPDATE audit.chain_head SET pruned_below = greatest(pruned_below, %s), "
                    "pruned_anchor_hash = coalesce(pruned_anchor_hash, %s)",
                    (below_id, anchor),
                )

            needs_merge = bool(
                hole is None
                and db_chain_id > 0
                and chained_imported
                and str(chained_imported[0].get("prev_hash") or "") != db_chain_hash_hex
            )
            if needs_merge:     # a branch from an event the database does not hold, after a head it has lost
                first = chained_imported[0]
                cur.execute("SELECT 1 FROM audit.event WHERE hash = %s", (bytes.fromhex(str(first["prev_hash"])),))
                if cur.fetchone() is None:
                    lost, broken = chain_gaps(
                        [(int(first["id"]), str(first["prev_hash"]), str(first["entry_hash"]))], heads,
                        (int(e["id"]) for e in to_import if not e.get("entry_hash")), (db_chain_id, db_chain_hash_hex))
                    if not broken:
                        gaps, needs_merge = lost + gaps, False

            if needs_merge:
                file_base_hash = str(chained_imported[0]["prev_hash"])
                file_base_id = note_chain_id if file_base_hash == note_hash else 0
                file_head_ev = chained_imported[-1]
                file_head_id = int(file_head_ev["id"])
                file_head_hash = str(file_head_ev["entry_hash"])
                file_head_bytes = bytes.fromhex(file_head_hash)

                merge_id = new_last_id + 1
                merge_at = datetime.now(timezone.utc).replace(microsecond=0)
                if (merge_at.year, merge_at.month) not in ensured_months:
                    _ensure_event_month_partition(cur, merge_at, backup_role)

                merge_data = {
                    "db_head_id": str(db_chain_id),
                    "db_head_hash": db_chain_hash_hex,
                    "file_base_id": str(file_base_id),
                    "file_base_hash": file_base_hash,
                    "file_head_id": str(file_head_id),
                    "file_head_hash": file_head_hash,
                    "imported": str(len(to_import)),
                }
                m_names = list(merge_data.keys())
                m_values = list(merge_data.values())
                subj_arr = ["hub", "audit", ""]
                act_arr = ["hub", "", ""]

                cur.execute(
                    "SELECT sha256(%s || audit.payload_v2(%s, %s, %s, %s, %s, %s, NULL, NULL, %s, %s))",
                    (
                        file_head_bytes,
                        merge_id,
                        merge_at,
                        "audit.chain_merge",
                        "warn",
                        subj_arr,
                        act_arr,
                        m_names,
                        m_values,
                    ),
                )
                merge_hash = bytes(cur.fetchone()[0])

                cur.execute(
                    "INSERT INTO audit.event ("
                    "id, stored_at, at, kind, severity, "
                    "subject_type, subject_id, subject_name, "
                    "actor_type, actor_id, actor_name, "
                    "actor_user_id, condition_key, condition_state, undo_of, security, "
                    "value_names, value_values, chain_version, prev_hash, hash"
                    ") VALUES ("
                    "%s, %s, %s, 'audit.chain_merge', 'warn', "
                    "'hub', 'audit', '', 'hub', '', '', "
                    "NULL, NULL, NULL, NULL, true, "
                    "%s, %s, 2, %s, %s"
                    ")",
                    (merge_id, merge_at, merge_at, m_names, m_values, file_head_bytes, merge_hash),
                )
                cur.execute(
                    "UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s",
                    (merge_id, merge_id, merge_hash),
                )
            else:
                if chained_imported:
                    new_chain_id = int(chained_imported[-1]["id"])
                    new_chain_hash = bytes.fromhex(str(chained_imported[-1]["entry_hash"]))
                elif db_last_id == 0 and int(file_head.get("id") or 0) > 0:
                    new_chain_id = int(file_head["id"])
                    new_chain_hash = bytes.fromhex(str(file_head["hash"]))
                else:
                    new_chain_id = db_chain_id
                    new_chain_hash = db_chain_hash
                cur.execute(
                    "UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s",
                    (new_last_id, new_chain_id, new_chain_hash),
                )

            if files_pruned_below:
                hole = {"anchor_hash": first_prev, "below_id": str(files_pruned_below), "keep_days": "0",
                        "partition": "events-files", "removed": "0"}
            named = trail_word.named_records(
                cur, [(int(e["id"]), str(e["entry_hash"]) if e.get("entry_hash") else None, str(e.get("kind") or ""),
                       str(e.get("at") or "")) for e in all_file_events],
                trail_word.claimed_heads(file_store.root), db_last_id)
            # the start first: its rule allows no database row before it
            for record in ([hole] if hole else []) + gaps + named:
                append_pruned(cur, record, ensured_months, backup_role)
            word, who = trail_word.given()
            if to_import or gaps or word or db_chain_id:     # a held trail is checked at every switch on
                verdict = _verdict(conn)
                breaks = list(verdict.breaks) + not_taken
                # the list is worked out again here, under the chain head's lock and in the transaction that writes
                if breaks and word == trail_word.code_of(breaks):
                    records = trail_word.records(breaks, word, who)
                    if refused_ids:     # named for ever as not taken, like any other file event left out
                        records.append({"partition": trail_word.PASSED, "ids": id_ranges(sorted(refused_ids))})
                    for record in records:
                        append_pruned(cur, record, ensured_months, backup_role)
                    verdict = _verdict(conn)
                    breaks = list(verdict.breaks)
                if not verdict.ok or breaks:
                    raise SwitchOnStopped(
                        "Enterprise was not switched on and no event was imported. "
                        + (f"File event {broken} prev_hash does not match preceding chained file event. "
                           if broken else "")
                        + (stop_words(verdict.broken_id, way, bool(breaks)) if not verdict.ok else
                           "A file event cannot be taken into the event trail. Do not change the event files.")
                        + trail_word.listing(breaks, "features apply"))

    return len(taken)


def append_pruned(
    cur: Any, values_map: dict[str, str], ensured_months: set, backup_role: str | None
) -> None:
    """Append the chained `audit.pruned` event with these values (what is not in the trail: partition `events-files` or
    `events-hole` for what the file store's retention removed, `events-head` for a break at a database head, `events-old` for one older than the heads; `trail_word` has the
    partitions for what the word let pass and for named events) on the
    chain head, as the owner's retention job does for a dropped partition."""
    # stored no earlier than the event before it (api.event_append's rule): ids and partitions advance together
    cur.execute("SELECT last_id, chain_hash, greatest(clock_timestamp(), last_stored_at) FROM audit.chain_head "
                "FOR UPDATE")
    last_id, chain_hash, stored_at = cur.fetchone()
    nid = int(last_id) + 1
    at = datetime.now(timezone.utc).replace(microsecond=0)
    stored_at = stored_at or at
    if (stored_at.year, stored_at.month) not in ensured_months:
        _ensure_event_month_partition(cur, stored_at, backup_role)
    names = sorted(values_map)
    vals = [values_map[k] for k in names]
    subject, actor = ["hub", "audit", "audit"], ["hub", "import", "import"]
    cur.execute(
        "SELECT sha256(%s || audit.payload_v2(%s, %s, 'audit.pruned', 'info', %s, %s, NULL, NULL, %s, %s))",
        (bytes(chain_hash), nid, at, subject, actor, names, vals),
    )
    new_hash = bytes(cur.fetchone()[0])
    cur.execute(
        "INSERT INTO audit.event ("
        "id, stored_at, at, kind, severity, subject_type, subject_id, subject_name, "
        "actor_type, actor_id, actor_name, actor_user_id, condition_key, condition_state, "
        "undo_of, security, value_names, value_values, chain_version, prev_hash, hash"
        ") VALUES (%s, %s, %s, 'audit.pruned', 'info', %s, %s, %s, %s, %s, %s, NULL, NULL, NULL, NULL, true, "
        "%s, %s, 2, %s, %s)",
        (nid, stored_at, at, *subject, *actor, names, vals, bytes(chain_hash), new_hash),
    )
    cur.execute("UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s, last_stored_at = %s",
                (nid, nid, new_hash, stored_at))


def carry_to_files(*, conn: Any | None = None, events_dir: Path | None = None) -> int:
    """Carry the event id high-water mark and chain head from PostgreSQL back to the XML file store on disable.

    - Database reachable (`conn` provided and readable): carries `max(file_last_id, db_last_id)` and
      writes the database's `chain_head` to `chain-head.xml` so the next v1 file security event chains from it.
    - Database unreachable (`conn is None` or unreadable): reads `events/db-high.xml`, carries
      `max(file_last_id, db_high_id) + 10000`, and seeds `chain-head.xml` with the note's hash so re-enable
      can record `audit.chain_merge`.

    Returns the carried high-water event id.
    """
    file_store = events.EventStore(events_dir)
    file_last_id = file_store.last_id()

    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT last_id, chain_id, chain_hash FROM audit.chain_head LIMIT 1")
                row = cur.fetchone()
            if row is not None:
                db_last_id = int(row[0])
                db_chain_id = int(row[1])
                db_chain_hash_hex = bytes(row[2]).hex()
                high_id = max(file_last_id, db_last_id)
                file_store.carry(high_id)
                if db_chain_id > 0 and _HEX64.match(db_chain_hash_hex) and db_chain_hash_hex != events.ZERO_HASH:
                    file_store.note_database_head(db_chain_id, db_chain_hash_hex)    # before a file event follows it
                    file_store._put_chain_head_raw(db_chain_id, db_chain_hash_hex)
                return high_id
        except Exception as exc:  # noqa: BLE001 - fall back to unreachable carry path
            log.warning("Enterprise database unreachable during disable carry (%s); using db-high note", exc)

    db_high_id, note_chain_id, note_hash = _read_db_high_note(file_store)
    high_id = max(file_last_id, db_high_id) + UNREACHABLE_CARRY_MARGIN
    file_store.carry(high_id)
    if _HEX64.match(note_hash) and note_hash != events.ZERO_HASH:
        file_store.note_database_head(note_chain_id or db_high_id, note_hash)
        file_store._put_chain_head_raw(note_chain_id or db_high_id, note_hash)
    return high_id
