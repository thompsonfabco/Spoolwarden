"""A Hub moved to PostgreSQL: a restore clears the failed-backup row, "disable backup" says the nightly stays, and the
telemetry measuring tool writes nothing into the Hub's readings."""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import config, datastore_mode as dm, modules, status, telemetry
from spoolwarden.backup import policy
from spoolwarden.cli import cmd_features, context
from spoolwarden.telemetry_history import TelemetryHistory

TOOL = Path(__file__).resolve().parents[2] / "tools" / "qualify-telemetry.py"  # the developer's measuring tool
NOTE = "The nightly backup stays on: the Hub's data is in PostgreSQL"  # what "disable backup" says on a moved Hub


def test_a_restore_of_a_moved_hub_clears_an_older_failure(moved_pg, pg_role_conn, monkeypatch):  # noqa: F811
    from spoolwarden.enterprise.store.restore import steps

    micro = str(int((time.monotonic() - 600) * 1e6))       # systemd still holds the run that failed
    monkeypatch.setattr(status, "_unit_values", lambda unit, *names: {
        "ActiveState": "failed", "Result": "exit-code", "ExecMainStartTimestampMonotonic": micro,
        "InactiveEnterTimestampMonotonic": micro})
    policy._emit_event("backup.failed", "hub", {"reason": "x", "nightly": "true"})
    assert [row.text for row in status.backup_rows()] == ["the last backup failed: x"]
    time.sleep(1.1)                                       # an event's time has whole seconds
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            steps._append_owner_security_event(
                cur, kind="audit.restored", severity="warn", subject=("hub", "restore", "restore"),
                actor=("cli", "restore", "restore"), values={"mode": "full"})
    assert not list(status.backup_rows())


@pytest.fixture
def toggled(monkeypatch):
    """`modules disable backup` with nothing applied."""
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(context, "_save_and_apply", lambda cfg, notes=(), *, before: 0)

    def run() -> int:
        assert "backup" in modules.enabled(config.load())
        return cmd_features.cmd_modules_toggle("backup", False, yes=True)
    return run


def test_disable_backup_on_a_moved_hub_says_that_the_nightly_stays(moved_pg, toggled, capsys):  # noqa: F811
    assert toggled() == 0
    assert NOTE in " ".join(capsys.readouterr().out.split())


def test_disable_backup_on_another_hub_says_nothing_of_a_nightly(toggled, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path))
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.HOME, record=None))
    assert toggled() == 0
    assert NOTE not in " ".join(capsys.readouterr().out.split())


def _tool():
    spec = importlib.util.spec_from_file_location("qualify_telemetry", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    return tool


def _readings(pg_role_conn) -> list:
    return pg_role_conn("postgres", autocommit=True).execute(
        "SELECT source, value FROM monitoring.sample ORDER BY id").fetchall()


def test_the_measuring_tool_leaves_a_moved_hubs_readings(moved_pg, pg_role_conn, monkeypatch, tmp_path):  # noqa: F811
    registry = telemetry.build_registry((telemetry.MetricSpec("sequence", "count"),))
    TelemetryHistory(registry, path=tmp_path / "history.json").record_many([("sequence", "real", 7)])
    before = _readings(pg_role_conn)
    assert before
    monkeypatch.setattr("sys.argv", ["qualify-telemetry.py", "--directory", str(tmp_path), "--samples", "20"])
    with pytest.raises(SystemExit) as stopped:
        _tool().main()
    assert stopped.value.code and _readings(pg_role_conn) == before


@pytest.mark.parametrize("reason, refused", [("record_unreadable", True), ("record_missing", False)])
def test_the_measuring_tool_and_a_record_that_is_not_there(tmp_path, monkeypatch, capsys, reason, refused):
    monkeypatch.setattr(dm, "windows", lambda: False)
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.RECOVERY_REQUIRED, reason))
    monkeypatch.setattr("sys.argv", ["qualify-telemetry.py", "--directory", str(tmp_path), "--samples", "20"])
    tool = _tool()
    monkeypatch.setattr(tool, "qualify", lambda path, count, batch: {"samples_per_second": 1, "recovery_ms": 1})
    if refused:
        with pytest.raises(SystemExit) as stopped:
            tool.main()
        assert stopped.value.code and "cannot be read" in capsys.readouterr().err and not list(tmp_path.iterdir())
    else:
        tool.main()
