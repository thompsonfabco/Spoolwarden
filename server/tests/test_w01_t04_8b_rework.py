"""T04-8b part 2 rework: callers of the settings split between the files and the database."""
from __future__ import annotations

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config, datastore_mode, moved_store


@pytest.fixture(autouse=True)
def folders(monkeypatch, tmp_path):
    for name in ("SPOOLWARDEN_STATE", "SPOOLWARDEN_ETC"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))


def test_apply_sees_the_name_saved_in_the_database(moved_pg):
    from spoolwarden.apply import executor
    config.save({"server_name": "Bench"})
    assert executor._raw_config()["server_name"] == "Bench"


def test_apply_stops_when_the_name_cannot_be_read(moved_unreachable):
    from spoolwarden.apply import executor
    with pytest.raises(moved_store.Unreachable):
        executor._raw_config()


def test_a_service_starts_on_the_bootstrap_keys_while_the_database_is_away(moved_unreachable):
    cfg = config.load_for_start()
    assert cfg["port"] == config.DEFAULTS["port"] and cfg["web"]["port"] == config.DEFAULTS["web"]["port"]
    assert "server_name" not in cfg            # missing, never a default


def test_abandon_reads_no_setting_from_the_database(moved_unreachable, monkeypatch, tmp_path):
    from spoolwarden.enterprise.store.errors import StoreError
    from spoolwarden.enterprise.store.restore import steps
    monkeypatch.setattr(steps, "_build_conninfo_for_role", lambda role: ("", {}, "owner"))
    with pytest.raises(StoreError, match="no restore-pending marker"):
        steps.run(None, abandon=True, marker_path=tmp_path / "no-marker")


def test_an_outage_is_not_lost_settings(moved_unreachable, monkeypatch):
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "config.json").write_text('{"modules": {"enterprise": true}}', encoding="utf-8")
    monkeypatch.setattr(datastore_mode, "windows", lambda: False)
    assert datastore_mode.db_unavailable_fields() == {}
    with pytest.raises(moved_store.Unreachable):
        datastore_mode.read_settings(config.load)


@pytest.mark.parametrize("mode", [datastore_mode.RECOVERY_REQUIRED, datastore_mode.MIGRATING])
def test_split_settings_are_refused_where_the_database_is_closed(monkeypatch, mode):
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "config.json").write_text('{"port": 9001}', encoding="utf-8")
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(mode, "recovery_required"))
    assert config.load()["port"] == 9001            # never split: as before
    (etc / config.SPLIT_MARKER).write_text("split", encoding="utf-8")
    with pytest.raises(datastore_mode.DatastoreRefused):
        config.load()
    with pytest.raises(datastore_mode.DatastoreRefused):
        config.save({"port": 9002})
    assert (etc / "config.json").read_text(encoding="utf-8") == '{"port": 9001}'
    assert config.load_for_start()["port"] == 9001


def test_a_database_save_marks_the_files_as_split(moved_pg):
    config.save({"server_name": "Bench"})
    assert (config.paths().etc / config.SPLIT_MARKER).exists()


def test_a_missing_settings_row_is_not_all_defaults(moved_pg):
    assert config.load()["port"] == config.DEFAULTS["port"]         # nothing saved, nothing to lose
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "config.json").write_text('{"server_name": "Bench"}', encoding="utf-8")
    with pytest.raises(datastore_mode.DatastoreRefused):
        config.load()
    with pytest.raises(datastore_mode.DatastoreRefused):
        config.save({"server_name": "Other"})


def test_an_outage_is_not_no_orca_printers(moved_unreachable):
    from spoolwarden.profiles import builds
    with pytest.raises(moved_store.Unreachable):
        builds._orca_config()


def test_the_old_slot_token_is_found_in_the_database(moved_pg, monkeypatch, tmp_path):
    from spoolwarden import web_access
    revoked = []  # the paths whose grant was taken back
    monkeypatch.setattr(web_access.acl, "revoke", lambda path, uids: revoked.append(path))
    token = tmp_path / "token"
    config.save({"slot_service": {"token_file": str(token)}})
    web_access._revoke_old_slot_token(1234)
    assert revoked == [token]
