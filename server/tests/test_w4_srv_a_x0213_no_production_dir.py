"""RTA-X0213: a backup on a Hub where Print management was never on does not make the production state folder; the
artifact snapshot lock is still taken when Print management is on or the folder is already there."""
from __future__ import annotations

from spoolwarden import backup_io, config, modules


def _run(state):
    with backup_io.production_artifact_snapshot(state):
        pass


def test_x0213_a_home_backup_makes_no_production_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load", lambda *a, **k: {})
    monkeypatch.setattr(modules, "enabled", lambda cfg: frozenset({"server"}))
    _run(tmp_path)
    assert not (tmp_path / "production").exists()


def test_x0213_with_print_management_on_the_lock_is_taken(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load", lambda *a, **k: {})
    monkeypatch.setattr(modules, "enabled", lambda cfg: frozenset({"server", "print_management"}))
    _run(tmp_path)
    assert (tmp_path / "production" / ".artifact-snapshot.lock").exists()


def test_x0213_an_existing_production_folder_is_locked_even_with_the_feature_off(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load", lambda *a, **k: {})
    monkeypatch.setattr(modules, "enabled", lambda cfg: frozenset({"server"}))
    (tmp_path / "production").mkdir()
    _run(tmp_path)
    assert (tmp_path / "production" / ".artifact-snapshot.lock").exists()
