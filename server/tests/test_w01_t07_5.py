"""T07-5 (AT07-7, AT07-9): data paths and required services follow the database mode, not the Enterprise module flag.

A settings file that says Enterprise off, or cannot be read, neither drops the database from a backup, a restore or an
update check nor lets them run unencrypted. HOME and LEGACY_SPLIT keep the module-flag rule."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden import config, datastore_mode as dm, events, status, update_preflight, updates
from spoolwarden.backup import archive, policy

BOUND_MODES = (dm.ENTERPRISE_PG, dm.MIGRATING, dm.RECOVERY_REQUIRED)    # every mode that keeps database protection


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """Empty Hub folders; the returned call sets the mode every reader sees and the saved modules (None: unreadable)."""
    for name in ("etc", "state", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(dm, "windows", lambda: False)

    def set_hub(mode, enterprise=False):
        monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(mode))
        if enterprise is None:
            def unreadable():
                raise OSError("unreadable")
            monkeypatch.setattr(config, "load_bootstrap", unreadable)
        else:
            monkeypatch.setattr(config, "load_bootstrap",
                                lambda: {"modules": {"server": True, "enterprise": enterprise}})
    return set_hub


@pytest.mark.parametrize("saved", [False, None], ids=["saved-off", "unreadable"])
@pytest.mark.parametrize("mode", BOUND_MODES)
def test_at07_9_bound_modes_keep_the_database_in_the_backup(hub, mode, saved):
    hub(mode, saved)
    assert dm.database_authoritative()
    assert "enterprise" in policy._modules_here()


@pytest.mark.parametrize("saved", [False, None], ids=["saved-off", "unreadable"])
@pytest.mark.parametrize("mode", dm.FILE_MODES)
def test_file_modes_keep_the_module_flag_rule(hub, mode, saved):
    hub(mode, saved)
    assert not dm.database_authoritative()
    assert "enterprise" not in policy._modules_here()


@pytest.mark.parametrize("saved", [False, None], ids=["saved-off", "unreadable"])
def test_at07_9_no_unencrypted_backup_is_written(hub, tmp_path, saved):
    hub(dm.ENTERPRISE_PG, saved)
    with pytest.raises(archive.BackupError, match="backup password is required"):
        archive.create(tmp_path / "backups")
    assert not list((tmp_path / "backups").glob("*.zip*"))
    plain = tmp_path / "plain.zip"
    plain.write_bytes(b"zip")
    assert archive.nightly_encrypt(plain, tmp_path / "nightly.enc") == 1
    assert not (tmp_path / "nightly.enc").exists()
    assert policy.backups_stalled()


def test_at07_9_the_writer_dumps_the_database_or_refuses(hub, tmp_path, monkeypatch):
    hub(dm.ENTERPRISE_PG, False)

    def fail(_path):
        raise RuntimeError("no database")

    monkeypatch.setattr(archive.bio, "enterprise_dump", fail)

    class Writer:
        with_database = False    # no explicit database request: the mode alone asks for the dump

    with pytest.raises(archive.BackupError, match="database dump failed"):
        archive._enterprise_dump(Writer(), tmp_path)


@pytest.mark.parametrize("saved", [False, None], ids=["saved-off", "unreadable"])
def test_at07_9_the_update_checks_read_the_database_schema(hub, monkeypatch, saved):
    from spoolwarden.enterprise.store import migrate

    hub(dm.ENTERPRISE_PG, saved)
    read = []    # one entry per schema-state read
    monkeypatch.setattr(migrate, "read_schema_state", lambda: read.append(1) or (9, 4))
    monkeypatch.setattr(migrate, "read_minimum_release", lambda: None)     # the mode check: a release that declares
    monkeypatch.setattr(updates, "_target_schema_xml", lambda target: migrate.SCHEMA_XML.read_bytes())
    monkeypatch.setattr(updates, "_target_schema_requirement", lambda target: (3, 3))
    assert "requires schema 3" in updates._schema_unfit_text("1.0.0")
    monkeypatch.setattr(update_preflight.moved_store, "in_database", lambda code: False)
    monkeypatch.setattr(update_preflight.datastore_mode, "guard_store", lambda *a, **k: None)
    monkeypatch.setattr(update_preflight, "listing", lambda: [])
    monkeypatch.setattr(updates, "_target_schema_requirement", lambda target: (10, 4))
    with pytest.raises(update_preflight.release.ReleaseError, match="would prevent rollback|verified backup"):
        update_preflight.require_backup({"inventory_backend": "none"}, "1.0.0")
    assert len(read) == 2


@pytest.mark.parametrize("optional", [False, True], ids=["all-off", "backup-on"])
def test_at07_7_bound_plan_keeps_the_database_units(hub, tmp_path, monkeypatch, optional):
    from spoolwarden import apply, inventory_api_clients, modules

    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(tmp_path / "state" / "inventory.db"))
    hub(dm.ENTERPRISE_PG, False)
    monkeypatch.setattr(inventory_api_clients, "load", lambda: inventory_api_clients.ClientList(bind=None))
    cfg = {"modules": {"server": True, "enterprise": False, "backup": optional}}
    modules.native_settings(cfg)
    acts = [(a.kind, a.arg) for a in apply.plan(cfg, resolve=lambda h: [h])]
    for name in ("enterprise", "backup"):
        for unit in modules.MODULES[name].units:
            assert ("enable", unit) in acts and ("disable", unit) not in acts
    assert ("enterprise_db", "on") in acts and ("enterprise_db", "off") not in acts
    assert ("enterprise_egress_dropin", "on") in acts


def test_at07_7_split_plan_still_turns_enterprise_off(hub, tmp_path, monkeypatch):
    from spoolwarden import apply, modules

    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(tmp_path / "state" / "inventory.db"))
    hub(dm.LEGACY_SPLIT, False)
    cfg = {"modules": {"server": True, "enterprise": False}}
    modules.native_settings(cfg)
    acts = [(a.kind, a.arg) for a in apply.plan(cfg, resolve=lambda h: [h])]
    assert ("enterprise_db", "off") in acts
    assert all(("disable", unit) in acts for unit in modules.MODULES["enterprise"].units)


def test_at07_7_the_scheduler_runs_when_bound_and_saved_off(hub, monkeypatch):
    from spoolwarden.enterprise import scheduler

    monkeypatch.setattr(config, "load", lambda: {"modules": {"server": True, "enterprise": False}})
    monkeypatch.setattr(scheduler.demo, "is_on", lambda: False)

    def reached():
        raise LookupError("policy read")

    monkeypatch.setattr(scheduler.policy, "load_policy", reached)
    hub(dm.LEGACY_SPLIT, False)
    assert scheduler.run_once() == {"skipped": "module_off"}
    hub(dm.ENTERPRISE_PG, False)
    with pytest.raises(LookupError):
        scheduler.run_once()


@pytest.mark.parametrize("last, shown", [("backup.failed", True), ("backup.finished", False)])
def test_a_converted_hub_shows_a_failed_backup_in_checks(hub, monkeypatch, last, shown):
    """D497: the nightly writes backup.failed when the dump fails; Checks show it with Enterprise saved off."""
    hub(dm.ENTERPRISE_PG, False)
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = {"events": [{"kind": last, "at": at, "data": {"reason": "Enterprise database dump failed"}},
                        {"kind": "backup.failed", "at": at, "data": {"reason": "the uploaded backup was refused: x"}}]}
    monkeypatch.setattr(events, "read", lambda **_kw: found)
    rows = list(status.backup_rows())
    assert [(r.state, "dump failed" in r.text) for r in rows] == ([(status.FAIL, True)] if shown else [])
    hub(dm.LEGACY_SPLIT, False)       # D1132: a failure shows on a Hub that is not moved too
    assert [r.state for r in status.backup_rows()] == ([status.FAIL] if shown else [])


def test_a_nightly_that_stopped_writing_shows(hub, monkeypatch):
    hub(dm.ENTERPRISE_PG, False)
    found = {"events": [{"kind": "backup.finished", "at": "2000-01-01T00:00:00Z", "data": {}}]}
    monkeypatch.setattr(events, "read", lambda **_kw: found)
    row, = status.backup_rows()
    assert row.state == status.FAIL and "since 2000-01-01" in row.text


def test_an_update_stops_the_units_kept_for_the_database(hub):
    from spoolwarden import hostlayout

    hub(dm.ENTERPRISE_PG, False)
    _services, timers = updates._units({"modules": {}})
    assert hostlayout.BACKUP_TIMER in timers


@pytest.mark.parametrize("mode, kept", [(dm.ENTERPRISE_PG, True), (dm.HOME, False)])
def test_protection_and_account_pages_follow_a_converted_hub(hub, monkeypatch, mode, kept):
    """D503: with Enterprise saved off, audit forwarding, the config-missing record and the account pages stay."""
    from spoolwarden.enterprise.siem import config as siem_config
    from spoolwarden.enterprise.store import conninfo
    from spoolwarden.setup_console import enterprise as pages

    hub(mode, False)
    saved = {"modules": {"server": True, "enterprise": False}}
    monkeypatch.setattr(config, "load", lambda: saved)
    monkeypatch.setattr(siem_config.policy, "load_policy", lambda *a, **k: {})
    assert siem_config.audit_state(saved)["module"] is kept
    assert conninfo._enterprise_on() is kept
    assert pages._enterprise_on() is kept


def test_a_converted_hub_with_no_backup_result_shows_it(hub, monkeypatch):
    hub(dm.ENTERPRISE_PG, False)
    monkeypatch.setattr(events, "read", lambda **_kw: {"events": []})
    row, = status.backup_rows()
    assert row.state == status.FAIL


@pytest.mark.parametrize("hours, state", [(23, status.INFO), (25, status.FAIL)], ids=["first-day", "later"])
def test_no_backup_result_is_a_note_on_the_first_day(hub, monkeypatch, hours, state):
    """F76: the row names the command, as a note until the database has been bound for a day."""
    hub(dm.ENTERPRISE_PG, False)
    at = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = dm.Record(dm.ENTERPRISE_PG, generation=1, changed_at=at)
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.ENTERPRISE_PG, record=record))
    monkeypatch.setattr(events, "read", lambda **_kw: {"events": []})
    row, = status.backup_rows()
    assert row.state == state and "sudo spoolwarden backup create" in (row.text if state == status.INFO else row.fix)


@pytest.mark.parametrize("mode", [dm.RECOVERY_REQUIRED, dm.MIGRATING])
def test_the_client_certificate_probe_survives_a_refused_store(hub, monkeypatch, mode):
    from spoolwarden import enterprise
    from spoolwarden.enterprise.store import network_lkg
    from spoolwarden.helper import _jobs

    hub(mode, False)

    def refused():
        raise dm.DatastoreRefused("recovery_required", "refused", mode=mode)

    monkeypatch.setattr(enterprise.policy, "get_toggles", refused)
    monkeypatch.setattr(network_lkg, "fallback", lambda: {"mtls_enabled": False})
    assert _jobs._probe_mtls({"modules": {}}) is False


@pytest.mark.parametrize("put_back", [True, False])
def test_putting_the_old_version_back_is_not_refused(hub, tmp_path, monkeypatch, put_back):
    """A failed update leaves the database stopped or half migrated; the old version must still go back."""
    hub(dm.ENTERPRISE_PG, False)
    monkeypatch.setattr(updates, "store", lambda: tmp_path / "releases")
    monkeypatch.setattr(updates.release, "verify_dir", lambda *a: tmp_path / "kit.tar.gz")
    monkeypatch.setattr(updates.release, "extract", lambda *a: tmp_path)
    monkeypatch.setattr(updates, "_units", lambda cfg: ([], []))
    monkeypatch.setattr(updates, "_take_transition_lock", lambda: None)
    monkeypatch.setattr(updates, "_mode_unfit_text", lambda version: "cannot verify")
    monkeypatch.setattr(updates, "_InstallerCommand", lambda *a: type("Cmd", (list,), {"take_lock": lambda self: None})())
    if put_back:
        assert updates._install({}, "1.0.0", lambda argv: 0, put_back=True)
    else:
        with pytest.raises(updates.ReleaseError, match="cannot verify"):
            updates._install({}, "1.0.0", lambda argv: 0)


@pytest.mark.parametrize("mode", [dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_no_backup_row_while_the_events_cannot_be_read(hub, monkeypatch, mode):
    hub(mode, False)

    def refused(**_kw):
        raise dm.DatastoreRefused("migrating")

    monkeypatch.setattr(events, "read", refused)
    assert not list(status.backup_rows())
