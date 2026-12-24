"""A Hub whose database is away says so quickly and plainly: the bloat row, `status` with a Weigh Station, a start and
a second `migrate`."""
import pytest

from spoolwarden import config, database_ask, datastore_mode as dm, datastore_status, moved_store, status
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.store import health
from spoolwarden.enterprise.store.errors import StoreUnavailable, Unreachable
from spoolwarden.enterprise.store.health import pg_checks


@pytest.fixture
def folders(tmp_path, monkeypatch):
    for name in ("etc", "state", "backups"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))


def _away(*_args, **_kwargs):
    raise moved_store.Unreachable("no database")


# ---- the bloat row ----

def _sql(conn, *statements):
    for statement in statements:
        conn.execute(statement)
    conn.execute("SELECT pg_catalog.pg_stat_force_next_flush()")


def _measure() -> float:
    conn = pg_checks._open_owner_conn()
    try:
        return pg_checks._measure_bloat_percent(conn)
    finally:
        conn.close()


def test_pg_lost_statistics_of_a_small_database_are_no_bloat(pg_db, pg_store, pg_role_conn):
    with pg_role_conn("sw_owner", autocommit=True) as owner:
        _sql(owner, "CREATE TABLE ops.small_t (id int, v int) WITH (autovacuum_enabled = false)",
             "INSERT INTO ops.small_t SELECT g, 0 FROM generate_series(1, 1099) g", "ANALYZE ops.small_t")
        with pg_role_conn("postgres", autocommit=True) as admin:
            admin.execute("SELECT pg_catalog.pg_stat_reset()")     # as a power cut: the counters are gone
        _sql(owner, "UPDATE ops.small_t SET v = 1 WHERE id <= 91")
        assert _measure() <= health.BLOAT_WARN_PERCENT


def test_pg_maintain_clears_a_bloated_table(pg_db, pg_store, pg_role_conn):
    with pg_role_conn("sw_owner", autocommit=True) as owner:
        _sql(owner, "CREATE TABLE ops.bloat_t (id int, v int) WITH (autovacuum_enabled = false)",
             "INSERT INTO ops.bloat_t SELECT g, 0 FROM generate_series(1, 200000) g", "ANALYZE ops.bloat_t",
             "UPDATE ops.bloat_t SET v = 1")
    assert _measure() > health.BLOAT_WARN_PERCENT
    assert health.run_maintenance(include_drill=False).bloat_percent <= health.BLOAT_WARN_PERCENT


# ---- `status` with the database away and the Weigh Station on ----

def test_status_names_the_database_on_every_row_it_cannot_make(folders, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    short = {**{k: v for k, v in config.DEFAULTS.items() if k != "server_name"}, "inventory_backend": "native",
             "modules": {m: True for m in ("server", "station", "printers", "enterprise", "library")},
             "station": {"url": "https://192.0.2.7:8711"},
             "tag_sources": [{"name": "reader", "url": "https://192.0.2.8/last-tag"}]}
    monkeypatch.setattr(dm, "read_mode", lambda *_a, **_kw: dm.ModeState(dm.ENTERPRISE_PG))
    monkeypatch.setattr(config, "load", _away)
    monkeypatch.setattr(config, "load_short", lambda own=None: dict(short))
    monkeypatch.setattr(moved_store, "in_database", lambda *_a, **_kw: True)
    monkeypatch.setattr(moved_store, "read", _away)
    monkeypatch.setattr(moved_store, "write", _away)
    rows = {row.key: row for row in status.rows(live_key=False)}
    for key in ("weigh-station.answering", "devices.station-https", "devices.tag-source-certificate"):
        assert rows[key].state == status.FAIL and "database does not answer" in rows[key].text, key


# ---- the start of a service ----

def _fails(reason="connect_failed", words="connection timeout expired"):
    def question():
        database_ask.check()     # as the real one: its own connect is checked like any other
        asked.append(1)
        raise StoreUnavailable(words, reason=reason)

    asked = []  # one entry per plain question put
    return question, asked


def test_a_start_waits_for_a_database_that_is_away_only_once(monkeypatch):
    question, asked = _fails()
    monkeypatch.setattr(database_ask, "_question", question)
    with database_ask.starting():
        database_ask.check()     # nothing has failed: the step connects
        database_ask.missed(StoreUnavailable(reason="connect_failed"))
        for _ in range(16):
            with pytest.raises(Unreachable):
                database_ask.check()
        assert len(asked) == 1
    database_ask.check()     # the process is past its start and its end


def test_a_database_that_comes_back_during_the_start_is_used(monkeypatch):
    question, asked = _fails()
    monkeypatch.setattr(database_ask, "_question", question)
    monkeypatch.setattr(database_ask, "START_ASK_EVERY", 0.0)
    with database_ask.starting():
        database_ask.missed(StoreUnavailable(reason="connect_failed"))
        with pytest.raises(Unreachable):
            database_ask.check()
        monkeypatch.setattr(database_ask, "_question", lambda: None)
        database_ask.check()
        database_ask.check()
    assert len(asked) == 2


def test_a_database_still_away_when_the_service_listens_is_waited_for_by_nobody(monkeypatch):
    question, asked = _fails()
    monkeypatch.setattr(database_ask, "_question", question)
    with database_ask.starting():
        database_ask.missed(StoreUnavailable(reason="connect_failed"))
        database_ask.started()
        with pytest.raises(Unreachable):
            database_ask.check()
        assert len(asked) == 1
        monkeypatch.setattr(database_ask, "START_ASK_EVERY", 0.0)
        monkeypatch.setattr(database_ask, "_question", lambda: None)
        database_ask.check()     # it answers: used, and the shared answer is gone
        database_ask.missed(StoreUnavailable(reason="connect_failed"))
        database_ask.check()


def test_a_start_with_the_database_there_shares_nothing_afterwards(monkeypatch):
    question, asked = _fails()
    monkeypatch.setattr(database_ask, "_question", question)
    with database_ask.starting():
        database_ask.started()
        database_ask.missed(StoreUnavailable(reason="connect_failed"))
        database_ask.check()
    assert not asked


@pytest.mark.parametrize("reason, words", [
    ("connect_failed", 'FATAL:  password authentication failed for user "x"'),
    ("pool_exhausted", "no connection is free"),
])
def test_a_server_that_answers_is_not_taken_for_away(monkeypatch, reason, words):
    question, _asked = _fails(reason, words)
    monkeypatch.setattr(database_ask, "_question", question)
    with database_ask.starting():
        database_ask.missed(StoreUnavailable(words, reason=reason))
        database_ask.check()


# ---- a second `migrate` while one runs ----

@pytest.mark.parametrize("running", [True, False])
def test_resume_is_not_advised_while_another_run_goes_on(folders, monkeypatch, capsys, running):
    from spoolwarden.enterprise.store import conversion_freeze

    monkeypatch.setattr(datastore_status, "is_running", lambda *_a: running)
    monkeypatch.setattr(dm, "read_mode", lambda *_a, **_kw: dm.ModeState(dm.MIGRATING))
    monkeypatch.setattr(conversion_freeze, "run_file", lambda: __file__)
    assert cmd_datastore._migrate_stopped("The database mode did not allow it.") == 1
    said = " ".join(capsys.readouterr().err.split())
    assert ("--resume" in said) is not running and ("wait for it to end" in said) is running
