"""A print's deductions across real process stops with the events in PostgreSQL (a disposable server): the event of each
deduction is stored once, also when the database is away and the event waits in the audit spool."""
import pytest
import sw_pg

from spoolwarden import config
from test_print_settlement import A, B, UNCERTAIN, Hub, _check_records, _errors, _one_answer


@pytest.fixture
def hub(tmp_path, monkeypatch, pg_cluster, pg_db):
    """The child processes of `test_print_settlement` on a Hub with Enterprise on."""
    root = tmp_path / "hub"
    for name in ("etc", "state"):
        (root / name).mkdir(parents=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(root / name))
    (root / "state" / "enterprise").mkdir()         # what the installation provides
    sw_pg.write_database_xml(root / "etc", pg_cluster, pg_db)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    return Hub(root, pg=True)


@pytest.mark.parametrize("cut,used_a,error_a", [
    (None, 21.92, None),
    ("confirmed", 21.92, None),
    ("row written", 21.92, None),
    ("before event", 21.92, None),
    ("after event", 21.92, None),
    ("committed", 21.92, UNCERTAIN),
    ("lost committed", 21.92, UNCERTAIN),
    ("marked", 0, UNCERTAIN),
    ("refused", 0, "spoolman_failed"),
])
def test_each_deduction_and_its_event_are_made_once_over_two_restarts(hub, cut, used_a, error_a):
    hub.run("print", cut=cut)
    for _ in range(2):
        result = hub.run("restart")
        assert hub.sent() == [A, B] and result["used"] == {str(A): used_a, str(B): 9.6}
        assert _errors(result) == {A: error_a, B: None} and result["waiting"] == 0
        _check_records(result)


@pytest.mark.parametrize("cut,spooled", [(None, 2), ("after event", 2), ("before event", 1)])
def test_an_event_that_waits_in_the_audit_spool_is_not_written_again(hub, pg_cluster, cut, spooled):
    pg_cluster.stop()
    try:
        hub.run("print", cut=cut, events_down=True)
        away = hub.run("restart", events_down=True)
    finally:
        pg_cluster.start()
    assert hub.sent() == [A, B] and _errors(away) == {A: None, B: None} and away["plans"] == 1
    assert away["waiting"] == spooled       # B's always; A's unless the stop came before it was reported
    back = hub.run("restart")               # the database is back, the spool is not drained: nobody knows yet
    assert back["waiting"] == away["waiting"] and back["events"] == [] and back["plans"] == 1
    for _ in range(2):
        result = hub.run("restart", drain=True)
        assert hub.sent() == [A, B] and result["used"] == {str(A): 21.92, str(B): 9.6}
        assert result["waiting"] == 0 and result["plans"] == 0
        _check_records(result)


def test_the_owners_answer_publishes_one_event(hub):
    hub.run("print", cut="committed")
    _one_answer(hub.run("restart", answer=True))
    for _ in range(2):
        result = hub.run("restart")
        assert hub.sent() == [A, B] and _errors(result) == {A: None, B: None}
        _check_records(result)
