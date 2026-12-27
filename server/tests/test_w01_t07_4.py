"""T07-4 (AT07-4): an update or rollback to a release that does not fit the database is refused before anything is
stopped or the settings are rewritten, naming the reverse export."""
from __future__ import annotations

from pathlib import Path

import pytest

from spoolwarden import config, datastore_mode as dm, updates
from spoolwarden.enterprise.store import migrate

DECLARES = b'<schema version="4" compatible_from="4" datastore_capability="1" datastore_modes="ENTERPRISE_PG"/>'    # fits
SILENT = b'<schema version="4" compatible_from="4"/>'    # a release from before the declaration


@pytest.fixture
def kept(monkeypatch):
    """A kept release and an ENTERPRISE_PG record; the returned call sets the target's schema.xml, minimum and mode."""
    def set_target(xml=DECLARES, minimum=None, mode=dm.ENTERPRISE_PG):
        monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(mode))
        monkeypatch.setattr(updates, "_target_schema_xml", lambda target: xml)
        monkeypatch.setattr(migrate, "read_minimum_release", lambda: minimum)
        monkeypatch.setattr(migrate, "read_schema_state", lambda: (4, 4))
    return set_target


def test_the_bundled_release_declares_enterprise_pg():
    assert dm.ENTERPRISE_PG in migrate.parse_datastore_modes(migrate.SCHEMA_XML.read_bytes())


@pytest.mark.parametrize("xml", [SILENT, None, b"<schema", DECLARES.replace(b'capability="1"', b'capability="2"')],
                         ids=["silent", "absent", "malformed", "other-version"])
@pytest.mark.parametrize("mode", [dm.ENTERPRISE_PG, dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_at07_4_an_undeclared_target_is_refused(kept, xml, mode):
    kept(xml, mode=mode)
    assert "export-legacy" in updates._schema_unfit_text("1.0.0")


def test_the_refusal_offers_the_export_for_no_older_release(kept):
    """A Hub takes the exported files on the same or a later release only (docs/enterprise.md)."""
    kept(minimum="1.0.1")
    told = updates._schema_unfit_text("1.0.0")
    assert "this release or a later one" in told and "To run an older release" not in told


def test_at07_4_the_minimum_release_marker(kept):
    kept(minimum="1.0.1")
    assert "older than 1.0.1" in updates._schema_unfit_text("1.0.0")
    assert updates._schema_unfit_text("1.0.1") is None


def test_an_unreadable_marker_refuses(kept, monkeypatch):
    kept()

    def unreadable():
        raise OSError("no database")

    monkeypatch.setattr(migrate, "read_minimum_release", unreadable)
    assert "Start the database" in updates._schema_unfit_text("1.0.0")


@pytest.mark.parametrize("mode", dm.FILE_MODES)
def test_file_modes_need_no_declaration(kept, mode):
    kept(SILENT, mode=mode)
    assert updates._mode_unfit_text("1.0.0") is None


@pytest.mark.parametrize("saved", [True, False], ids=["saved-on", "saved-off"])
def test_at07_4_cli_and_setup_rollback_change_and_stop_nothing(kept, tmp_path, monkeypatch, capsys, saved):
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    kept(SILENT)
    monkeypatch.setattr(config, "load_bootstrap", lambda: {"modules": {"server": True, "enterprise": saved}})
    touched = []    # every step a refused rollback must not reach
    monkeypatch.setattr(updates, "_require_root", lambda: True)
    monkeypatch.setattr(updates, "_read_state", lambda: {"previous": "1.0.0"})
    monkeypatch.setattr(updates, "_kept", lambda version: Path("kept"))
    monkeypatch.setattr(updates, "idle_problem", lambda: None)
    monkeypatch.setattr(updates, "_modules_fit", lambda target: touched.append("settings") or True)
    monkeypatch.setattr(updates, "printers_idle", lambda: touched.append("stop"))
    assert "export-legacy" in updates.job_refusal("rollback", verified="1.0.0")
    assert updates.rollback({}, run=lambda cmd: touched.append("run") or 0) == 1
    assert "export-legacy" in capsys.readouterr().err
    assert touched == []
