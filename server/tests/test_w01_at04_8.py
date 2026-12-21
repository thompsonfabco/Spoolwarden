"""AT04-8: the one store classed a rebuildable cache, O04a `events/db-high.xml`, is removed and written again by the
next event with the id, chain id and hash of the newest `audit.event` rows (LEGACY_SPLIT, Enterprise on)."""
from __future__ import annotations

from datetime import datetime, timezone

from spoolwarden import events
from spoolwarden.enterprise.store.repos import events as events_repo


def _append(pg_store) -> int:
    with pg_store["service"].write.task("maintenance") as tx:
        return events_repo.append_via_api(
            tx, at=datetime.now(timezone.utc), kind="auth.login", severity="info", subject=("hub", "u", "User"),
            actor=("user", "usr_0000000000000001", "User"),
            data={"method": "local", "surface": "hub", "ip": "192.0.2.10"})


def _note() -> tuple[int, int, str]:
    found = events.EventStore().read_note(events_repo.DB_HIGH_NOTE)
    assert found is not None
    return int(found.get("id")), int(found.get("chain-id")), found.get("hash")


def _newest(pg_role_conn) -> tuple[int, int, str]:
    """(highest event id, highest chained event id, its hash) as the table holds them."""
    with pg_role_conn("postgres", autocommit=True) as connection:
        high = connection.execute("SELECT max(id) FROM audit.event").fetchone()[0]
        chain_id, digest = connection.execute(
            "SELECT id, hash FROM audit.event WHERE security ORDER BY id DESC LIMIT 1").fetchone()
    return int(high), int(chain_id), bytes(digest).hex()


def test_the_removed_high_water_note_is_rebuilt_from_the_newest_event(pg_store, pg_role_conn):
    events_repo.reset_high_note_throttle()
    _append(pg_store)
    before = _note()
    assert before == _newest(pg_role_conn)
    (events.EventStore().root / events_repo.DB_HIGH_NOTE).unlink()

    events_repo.reset_high_note_throttle()     # as a restarted process: nothing else remembers the removed note
    newest = _append(pg_store)
    after = _note()
    assert after == _newest(pg_role_conn)
    assert after[0] == newest and after[0] > before[0]
