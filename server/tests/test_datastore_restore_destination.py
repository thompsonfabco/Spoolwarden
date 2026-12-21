"""A modeless dump cannot replace a cut-over datastore, even through a drill."""
from __future__ import annotations

import sys
from unittest.mock import MagicMock, Mock, call

import pytest

from spoolwarden import backup, backup_crypt, backup_io as bio, datastore_mode as dm
from spoolwarden.enterprise.store import conninfo, restore as pg_restore
from spoolwarden.enterprise.store.restore import steps
from test_backup import Runner, kit  # noqa: F401 - temporary Hub and native inventory
from test_mr_x0007_enterprise_restore_preflight import _add_enterprise_dump

# The configured remote server, with independent pins for its address, owner and TLS trust.
LIVE_XML = (
    b'<enterprise-database version="1">'
    b'<server mode="remote" host="pg1.corp.example" hostaddr="10.20.0.15" port="5432" '
    b'sslmode="verify-full" sslrootcert="/etc/live-ca.pem" auth="cert" credentials_dir="/etc/live-db"/>'
    b'<roles owner="live_owner"/></enterprise-database>'
)
OWNER = "dbname=spoolwarden user=live_owner"  # stand-in for the live owner's connection
TABLE = "sw_meta.datastore_singleton"  # the destination's cutover record


@pytest.fixture
def probe(monkeypatch):
    """Capture the owner connection and give the real probe a read-only cursor."""
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.LEGACY_SPLIT))
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    connect = Mock(return_value=conn)
    monkeypatch.setattr(steps, "_connect", connect)
    return connect, cursor


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
@pytest.mark.parametrize("table", [None, TABLE])
def test_legacy_without_cutover_is_allowed(monkeypatch, probe, mode, table):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(mode))
    connect, cursor = probe
    cursor.fetchone.side_effect = [(table,), (False,)]
    assert pg_restore.destination_refusal(target_conninfo=OWNER) == ""
    connect.assert_called_once_with(OWNER, autocommit=True)
    queries = [args[0] for args, _ in cursor.execute.call_args_list]
    assert len(queries) == (1 if table is None else 2)
    assert all(q.startswith("SELECT") and TABLE in q for q in queries)
    connect.return_value.close.assert_called_once()


@pytest.mark.parametrize("mode,reason", [
    (dm.ENTERPRISE_PG, ""), (dm.MIGRATING, "migrating"), (dm.RECOVERY_REQUIRED, "record_unreadable"),
])
def test_blocked_authority_needs_no_database_access(monkeypatch, probe, mode, reason):
    state = dm.ModeState(mode, reason=reason, detail="private-marker")
    monkeypatch.setattr(dm, "read_mode", lambda: state)
    why = pg_restore.destination_refusal(target_conninfo=OWNER)
    assert mode in why and "private-marker" not in why
    if mode == dm.ENTERPRISE_PG:
        assert "reverse export" in why
    else:
        assert reason in why and state.action and state.action in why
    probe[0].assert_not_called()


@pytest.mark.parametrize("failure", ["config", "connect", "query", "invalid XML"])
def test_unverifiable_target_fails_closed_without_diagnostics(monkeypatch, probe, failure):
    connect, cursor = probe
    broken = OSError("password=private-marker")
    live = Mock(return_value=conninfo.parse_database_xml(LIVE_XML.decode()))
    monkeypatch.setattr(conninfo, "load_config", live)
    monkeypatch.setattr(conninfo, "build_conninfo", lambda cfg, role: OWNER)
    if failure == "config":
        live.side_effect = broken
    elif failure == "connect":
        connect.side_effect = broken
    elif failure == "query":
        cursor.fetchone.side_effect = [(TABLE,), broken]
    xml = b"<private-marker/>" if failure == "invalid XML" else None
    why = pg_restore.destination_refusal(xml)
    assert "private-marker" not in why and "Check" in why and "destination" in why
    if failure == "query":
        connect.return_value.close.assert_called_once()
    elif failure == "connect":
        connect.assert_called_once_with(OWNER, autocommit=True)
    else:
        connect.assert_not_called()


@pytest.mark.parametrize("field", [b"pg1.corp.example", b"live_owner", b"live-ca.pem", b"live-db"])
def test_archive_cannot_supply_destination_or_credentials(monkeypatch, probe, field):
    live = conninfo.parse_database_xml(LIVE_XML.decode())
    monkeypatch.setattr(conninfo, "load_config", lambda: live)
    build = Mock(return_value=OWNER)
    monkeypatch.setattr(conninfo, "build_conninfo", build)
    connect, cursor = probe
    changed = LIVE_XML.replace(field, b"other")
    why = pg_restore.destination_refusal(changed)
    assert "--with-host-files" in why and "other" not in why
    build.assert_not_called()
    connect.assert_not_called()

    cursor.fetchone.side_effect = [(TABLE,), (False,)]
    assert pg_restore.destination_refusal(LIVE_XML + b"<!-- archived -->") == ""
    build.assert_called_once_with(live, "owner")
    assert build.call_args.args[0] is live
    connect.assert_called_once_with(OWNER, autocommit=True)


@pytest.mark.parametrize("disaster,drill", [(False, False), (True, False), (False, True)])
def test_apply_rechecks_the_actual_target_before_writing(tmp_path, monkeypatch, probe, disaster, drill):
    connect, cursor = probe
    cursor.fetchone.side_effect = [(TABLE,), (False,), (TABLE,), (True,)]
    target = "dbname=drill user=drill_owner" if drill else OWNER
    assert pg_restore.destination_refusal(target_conninfo=target) == ""
    monkeypatch.setattr(steps, "_build_conninfo_for_role", lambda role: (OWNER, {}, "live_owner"))
    monkeypatch.setattr(steps, "_params_from_conninfo", lambda ci: {"user": "drill_owner"})
    write_marker = Mock()
    monkeypatch.setattr(steps, "_write_marker", write_marker)
    dump = tmp_path / "modeless.dump"
    dump.write_bytes(b"stand-in dump")
    work, marker = tmp_path / "work", tmp_path / "restore-pending.xml"
    with pytest.raises(pg_restore.DestinationRefused) as exc:
        steps.run(dump, marker_path=marker, work_dir=work, disaster=disaster,
                  target_conninfo=target if drill else None, live_conninfo=OWNER if drill else None)
    assert "cutover row" in str(exc.value) and "reverse export" in str(exc.value)
    assert connect.call_args_list == [call(target, autocommit=True)] * 2
    assert all(args[0].startswith("SELECT") for args, _ in cursor.execute.call_args_list)
    write_marker.assert_not_called()
    assert not marker.exists() and not work.exists()


@pytest.fixture
def live_xml(kit, monkeypatch):
    """Use absolute credential paths outside the restored roots on either platform."""
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    return LIVE_XML.replace(b"/etc/", (kit / "trusted").as_posix().encode() + b"/")


@pytest.mark.parametrize("with_host_files", [False, True])
def test_zip_checks_effective_destination_before_swap(kit, monkeypatch, probe, live_xml, with_host_files):
    xml = kit / "etc" / "enterprise" / "database.xml"
    xml.parent.mkdir(exist_ok=True)
    xml.write_bytes(live_xml.replace(b"live_owner", b"archive_owner"))
    plain = kit / "enterprise.zip"
    _add_enterprise_dump(backup.create(), plain)
    assert "enterprise/database.xml" in backup.verify(plain, with_host_files=True).etc_files()
    archive = kit / "enterprise.zip.enc"
    password = "test-only-backup-password"
    backup_crypt.encrypt_file(plain, archive, password)
    xml.write_bytes(live_xml)
    devices = kit / "state" / "devices.json"
    devices.write_bytes(b"[]\n")
    before = {p: p.read_bytes() for p in (xml, devices, kit / "native" / "inventory.db")}
    kept = sorted((kit / "backups").iterdir())

    monkeypatch.setattr(backup.restore_flow, "_modules_here", lambda: ["server", "enterprise"])
    monkeypatch.setattr(pg_restore, "restore_pending_row", lambda: False)
    monkeypatch.setattr(conninfo, "build_conninfo", lambda cfg, role: OWNER)
    monkeypatch.setattr(bio, "enterprise_restore", lambda *a, **kw: pytest.fail("reached dump restore"))
    connect, cursor = probe
    cursor.fetchone.side_effect = [(TABLE,), (True,)]
    run, said = Runner(), []
    assert backup.restore(archive, yes=True, password=password, run=run, out=said.append,
                          with_host_files=with_host_files) == 1, said
    text = "\n".join(said)
    assert "Nothing was changed" in text and "archive_owner" not in text
    if with_host_files:
        assert "--with-host-files" in text
        connect.assert_not_called()
    else:
        assert "cutover row" in text and "reverse export" in text
        assert "not restored over a sealed store" in text and "--abandon" not in text      # D489, D491
        connect.assert_called_once_with(OWNER, autocommit=True)
    assert not run.cmds and sorted((kit / "backups").iterdir()) == kept
    assert {p: p.read_bytes() for p in before} == before


def test_disabled_enterprise_still_checks_configured_database_before_file_restore(kit, monkeypatch, probe, live_xml):
    archive = backup.create()
    xml = kit / "etc" / "enterprise" / "database.xml"
    xml.parent.mkdir(exist_ok=True)
    xml.write_bytes(live_xml)
    monkeypatch.setattr(pg_restore, "restore_pending_row", lambda: False)
    monkeypatch.setattr(conninfo, "build_conninfo", lambda cfg, role: OWNER)
    connect, cursor = probe
    cursor.fetchone.side_effect = [(TABLE,), (True,)]
    run, said = Runner(), []
    assert backup.restore(archive, yes=True, run=run, out=said.append) == 1, said
    assert any("cutover row" in line and "Nothing was changed" in line for line in said), said
    connect.assert_called_once_with(OWNER, autocommit=True)
    assert not run.cmds and xml.read_bytes() == live_xml


def _configure_default_credentials(kit, live_xml, explicit=False):
    kept = conninfo.credentials_dir_path()
    kept.parent.mkdir(parents=True, exist_ok=True)
    directory = kept.as_posix().encode() if explicit else b""
    xml = live_xml.replace((kit / "trusted" / "live-db").as_posix().encode(), directory)
    conninfo.database_xml_path().write_bytes(xml)
    return kept


@pytest.mark.parametrize("explicit", [False, True])
def test_regular_default_credentials_are_preserved_by_preflight(kit, live_xml, explicit):
    kept = _configure_default_credentials(kit, live_xml, explicit)
    kept.mkdir(exist_ok=True)
    (kept / "owner.key").write_bytes(b"live")
    assert not bio._restore_credentials_at_risk((kit / "etc",))
    assert not bio._restore_credentials_at_risk((kit / "state",))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("directory_link", [False, True])
def test_state_only_restore_refuses_default_credentials_targeting_state(kit, live_xml, explicit, directory_link):
    kept = _configure_default_credentials(kit, live_xml, explicit)
    state = kit / "state"
    pin = state / "owner.key"
    pin.write_bytes(b"live")
    if directory_link:
        kept.symlink_to(state, target_is_directory=True)
    else:
        kept.mkdir(exist_ok=True)
        (kept / "owner.key").symlink_to(pin)
    assert bio._restore_credentials_at_risk((state,))


def test_hardlinked_default_credential_refused_only_when_carried(kit, live_xml):
    kept = _configure_default_credentials(kit, live_xml)
    kept.mkdir(exist_ok=True)
    key = kept / "owner.key"
    key.write_bytes(b"live")
    (kit / "other-name").hardlink_to(key)
    assert bio._restore_credentials_at_risk((kit / "etc",))
    assert not bio._restore_credentials_at_risk((kit / "state",))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
@pytest.mark.parametrize("link", ["owner.key", "ca.pem", "directory", "db_r.crt", "db_w.pass"])
def test_linked_credentials_refused_before_swap(kit, monkeypatch, live_xml, link):
    archive = backup.create()
    kept = _configure_default_credentials(kit, live_xml)
    external = kit / "outside"
    external.mkdir()
    if link == "directory":
        kept.symlink_to(external, target_is_directory=True)
        path = kept
    elif link.startswith("db_"):
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(external))
        path = external / link
        path.symlink_to(kit / "etc" / "enterprise" / "pin")
        (kit / "etc" / "enterprise" / "pin").write_bytes(b"live")
    else:
        kept.mkdir(exist_ok=True)
        path = kept / link
        (external / link).write_bytes(b"live")
        path.symlink_to(external / link)
    monkeypatch.setattr(pg_restore, "restore_pending_row", lambda: pytest.fail("opened database"))
    run, said = Runner(), []
    assert backup.restore(archive, yes=True, run=run, out=said.append) == 1, said
    assert any("database credentials or TLS" in line and "Nothing was changed" in line for line in said), said
    assert not run.cmds and path.is_symlink()


@pytest.mark.parametrize("setting", [b"live-ca.pem", b"live-db"])
def test_matching_xml_cannot_replace_trusted_files_in_swapped_root(kit, monkeypatch, probe, live_xml, setting):
    root = kit / "etc"
    xml = root / "enterprise" / "database.xml"
    xml.parent.mkdir(exist_ok=True)
    target = root / "private-pin"
    xml.write_bytes(live_xml.replace((kit / "trusted" / setting.decode()).as_posix().encode(), target.as_posix().encode()))
    pin = target if setting.endswith(b".pem") else target / "owner.crt"
    pin.parent.mkdir(exist_ok=True)
    pin.write_bytes(b"archived")
    archive = backup.create()
    pin.write_bytes(b"live")
    monkeypatch.setattr(backup.restore_flow, "_modules_here", lambda: ["server", "enterprise"])
    monkeypatch.setattr(pg_restore, "restore_pending_row", lambda: False)
    monkeypatch.setattr(conninfo, "build_conninfo", lambda cfg, role: OWNER)
    probe[1].fetchone.side_effect = [(TABLE,), (False,)]
    run, said = Runner(), []
    assert backup.restore(archive, yes=True, with_host_files=True, run=run, out=said.append) == 1, said
    text = "\n".join(said)
    assert "database credentials or TLS" in text and "Nothing was changed" in text
    assert "private-pin" not in text
    assert not run.cmds and pin.read_bytes() == b"live"


@pytest.mark.parametrize("row", [False, True])
def test_schema_transaction_locks_before_rechecking_cutover(probe, row):
    cursor = probe[1]
    cursor.fetchone.side_effect = [(TABLE,), (row,)]
    if row:
        with pytest.raises(pg_restore.DestinationRefused, match="cutover row"):
            steps._guard_restore_transaction(cursor)
    else:
        steps._guard_restore_transaction(cursor)
    lookup, lock, check = [args[0] for args, _ in cursor.execute.call_args_list]
    assert "to_regclass" in lookup and TABLE in lookup
    assert lock == f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE NOWAIT"
    assert "EXISTS" in check and TABLE in check


def test_schema_transaction_lock_failure_hides_driver_details(probe):
    cursor = probe[1]
    cursor.fetchone.return_value = (TABLE,)
    cursor.execute.side_effect = [None, OSError("private-marker")]
    with pytest.raises(pg_restore.DestinationRefused, match="lock") as exc:
        steps._guard_restore_transaction(cursor)
    assert "private-marker" not in str(exc.value)
    assert cursor.execute.call_count == 2


@pytest.mark.parametrize("action", ["resume", "abandon", "marker-only"])
def test_only_marker_cleanup_can_skip_cutover_check(tmp_path, monkeypatch, probe, action):
    work = tmp_path / "work"
    work.mkdir()
    pre = work / "pre.dump"
    pre.write_bytes(b"previous")
    (work / "live.xml").write_bytes(b"<live/>")
    marker = tmp_path / "restore-pending.xml"
    marker.write_bytes(b"<restore-pending/>")
    state = dict(step="schema", restore_id="id", work_dir=work, pre_restore_dump=pre,
                 started_at="2026-12-14T00:00:00Z", disaster=False)
    monkeypatch.setattr(steps, "_read_marker", lambda path: state)
    monkeypatch.setattr(steps, "_params_from_conninfo", lambda ci: {"user": "live_owner"})
    monkeypatch.setattr(steps, "_restore_pending_row_state", lambda ci: action != "marker-only")
    connect, cursor = probe
    cursor.fetchone.side_effect = [(TABLE,), (True,)]
    if action == "marker-only":
        result = steps.run(None, abandon=True, target_conninfo=OWNER, marker_path=marker)
        assert result.ok and not marker.exists()
        connect.assert_not_called()
    else:
        with pytest.raises(pg_restore.DestinationRefused, match="cutover row"):
            steps.run(None, resume=action == "resume", abandon=action == "abandon",
                      target_conninfo=OWNER, marker_path=marker)
        assert marker.exists() and pre.read_bytes() == b"previous"
        connect.assert_called_once_with(OWNER, autocommit=True)


def test_seal_beside_non_native_store_blocks_folder_swap(kit):
    archive = backup.create()
    store = kit / "state" / "devices.json"
    store.write_bytes(b"[]\n")
    seal = dm.seal_path(store)
    seal.write_bytes(b"private-marker")
    run, said = Runner(), []
    assert backup.restore(archive, yes=True, run=run, out=said.append) == 1, said
    text = "\n".join(said)
    assert "sealed_source" in text and "reverse export" in text and "Nothing was changed" in text
    assert "private-marker" not in text and str(store) not in text
    assert not run.cmds and store.read_bytes() == b"[]\n" and seal.is_file()
