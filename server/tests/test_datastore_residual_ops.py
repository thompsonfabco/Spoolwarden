"""Datastore refusals at reader provisioning, cloud reads, restore and station update boundaries."""
import sys
from unittest.mock import Mock

import pytest

from spoolwarden import backup_io, config, datastore_mode as dm, intake, local_intake_install as install
from spoolwarden import local_reader, updates
from spoolwarden.enterprise.store import conninfo
from spoolwarden.station import ota_apply
from test_backup import kit  # noqa: F401 - temporary Hub
from test_datastore_restore_destination import _configure_default_credentials, live_xml  # noqa: F401


def test_station_update_does_not_expose_store_path(monkeypatch):
    exc = dm.DatastoreRefused("sealed_source", "private-store-path")
    monkeypatch.setattr(config, "load", lambda: {})
    monkeypatch.setattr(updates, "update", Mock(side_effect=exc))
    answer = ota_apply._do("update")
    assert exc.reason in answer and exc.action in answer
    assert "private-store-path" not in answer


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
def test_state_only_restore_refuses_linked_ca_under_linked_directory(kit, live_xml):
    kept = _configure_default_credentials(kit, live_xml)
    outside = kit / "outside"
    outside.mkdir()
    kept.symlink_to(outside, target_is_directory=True)
    cert = kit / "state" / "ca.pem"
    cert.write_bytes(b"live")
    (outside / "ca.pem").symlink_to(cert)
    xml = conninfo.database_xml_path()
    xml.write_bytes(xml.read_bytes().replace((kit / "trusted/live-ca.pem").as_posix().encode(),
                                             (kept / "ca.pem").as_posix().encode()))
    why = backup_io.enterprise_restore_unfinished(True, swapped_roots=(kit / "state",))
    assert "credentials or TLS" in why and cert.read_bytes() == b"live"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not use seals")
def test_reader_provision_refuses_before_download_or_service_config_read(kit, monkeypatch):
    dm.seal_path(config.paths().etc / local_reader.TOKEN_FILE).touch()
    monkeypatch.setattr(install, "_conflicting_server_install", lambda: None)
    fetch, read = Mock(), Mock()
    monkeypatch.setattr(install, "default_fetcher", fetch)
    monkeypatch.setattr(install, "_read_reader_config", read)
    with pytest.raises(dm.DatastoreRefused, match="sealed"):
        install.install({})
    with pytest.raises(dm.DatastoreRefused, match="sealed"):
        install._sync_reader_token()
    fetch.assert_not_called()
    read.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not use seals")
@pytest.mark.parametrize("late", [False, True])
def test_refused_cloud_key_costs_no_read(kit, monkeypatch, late):
    key = config.paths().etc / "anthropic_key"
    key.write_text("fixture", encoding="utf-8")
    assert intake._api_key() == "fixture"
    seal = dm.seal_path(key)
    if not late:
        seal.touch()
    refund = Mock()

    def charge():
        assert late
        seal.touch()
        return refund

    monkeypatch.setattr(intake, "inventory_provider", lambda sm: sm)
    monkeypatch.setattr(intake, "_cloud", lambda *args: intake._api_key())
    with pytest.raises(dm.DatastoreRefused, match="sealed"):
        intake._call(Mock(), [], "", None, None, readers=["cloud"], charge=charge)
    assert refund.call_count == int(late)
