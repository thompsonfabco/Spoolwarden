"""Positive and fail-closed update admission through the shared printer/native writer locks."""
from contextlib import closing
from types import SimpleNamespace
import io
import sqlite3
import tarfile
import time

import pytest

from spoolwarden import release, update_preflight as pre, work_admission as work


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_STATE", str(tmp_path))
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    return tmp_path


def test_genuine_idle_observation_and_matching_family_required(state):
    printer = SimpleNamespace(family="klipper", configured=True)
    now = time.time()
    row = {"family": "klipper", "online": True, "state": "IDLE", "observed": now-1}
    with pytest.raises(work.WorkBusy):
        work.check_idle({"printer": printer}, now=now)
    work.publish({"printer": row}, now)
    work.check_idle({"printer": printer}, now=now)
    with work.command("printer"):
        with pytest.raises(work.WorkBusy):
            with work.lease(work.printer_lock(), exclusive=True):
                pass
    with pytest.raises(work.WorkBusy):
        work.check_idle({"printer": printer}, now=now+1)
    for changed in ({"family": "other"}, {"online": False}, {"state": "RUNNING"}, {"observed": now-180}):
        work.publish({"printer": {**row, **changed}}, now)
        with pytest.raises(work.WorkBusy):
            work.check_idle({"printer": printer}, now=now+1)
    work.publish({"printer": {**row, "observed": now+1}}, now+1)
    work.check_idle({"printer": printer}, now=now+1)
    with pytest.raises(work.WorkBusy):
        work.check_idle({"printer": printer}, now=now+30)


def test_either_native_writer_is_excluded_during_maintenance(state):
    from starlette.testclient import TestClient
    from spoolwarden.inventory_database import import_inventory
    from spoolwarden.native_inventory_service import create_app
    db = state / "inventory.db"
    with closing(sqlite3.connect(db)) as conn:
        import_inventory(conn, vendors=[], filaments=[{"id": 1, "diameter": 1.75, "density": 1.24}],
                         spools=[{"id": 3, "filament_id": 1, "initial_weight": 100}])
    for remote in (False, True):
        with TestClient(create_app(db, moonraker_only=remote), base_url="http://localhost") as client:
            with work.lease(work.inventory_lock(db), exclusive=True):
                res = client.put("/api/v1/spool/3/use", json={"use_length": 1000})
                assert res.status_code == 503
                assert "maintenance" in res.json()["message"]
            assert client.put("/api/v1/spool/3/use", json={"use_length": 1000}).status_code == 200


def test_staging_capacity_and_signed_target_layout(state, monkeypatch):
    path = state / "archive.tgz"
    with tarfile.open(path, "w:gz") as tg:
        info = tarfile.TarInfo("spoolwarden-1.0.0/install.sh")
        info.size = 4097
        tg.addfile(info, io.BytesIO(b"x"*4097))
    monkeypatch.setattr(pre.shutil, "disk_usage", lambda p: SimpleNamespace(free=pre.RESERVE+4096))
    with pytest.raises(release.ReleaseError, match="staging space"):
        pre.package_space(path, "1.0.0", state)
    monkeypatch.setattr(pre.shutil, "disk_usage", lambda p: SimpleNamespace(free=pre.RESERVE+8192))
    pre.package_space(path, "1.0.0", state)
    with pytest.raises(release.ReleaseError, match="Unexpected entry"):
        pre.package_space(path, "2.0.0", state)


def test_configured_contributed_printer_downgrade_refused_without_manifest(state, monkeypatch):
    monkeypatch.setattr(pre.registry, "peek", lambda: {"extension": SimpleNamespace(family="extra", configured=False)})
    assert "contributed printer" in pre.site({"inventory_backend": "native", "spoolman_url": "http://127.0.0.1:7913"}, older=True, target="0.7.0")
    assert pre.site({"inventory_backend": "not-installed"})


def test_direct_source_refresh_rejects_merged_field_only_activity(state, monkeypatch):
    import threading
    import time
    printer = SimpleNamespace(family="klipper", configured=True)
    pid = "freshness-fixture"
    work.observe(pid, "klipper", "standby")
    earlier = work.source(pid)["observed"]
    # A later poll can report the transport online but is not a new print_stats.state receipt.
    work.publish({pid: {**work.source(pid), "online": True}}, time.time())
    captured = []
    def reporter():
        deadline = time.monotonic()+4
        while not work.request_time() and time.monotonic() < deadline:
            time.sleep(.02)
        captured.append(work.request_time())
        assert work.source(pid)["observed"] == earlier
        work.observe(pid, "klipper", "standby")
        work.publish({pid: {**work.source(pid), "online": True}}, time.time())
    with work.lease(work.printer_lock(), exclusive=True):
        thread = threading.Thread(target=reporter)
        thread.start()
        work.refresh({pid: printer})
        thread.join(5)
        assert captured and captured[0] > earlier
        work.check_idle({pid: printer})


def test_native_rollback_guard_does_not_require_any_telemetry(state):
    from spoolwarden.inventory_backends import NATIVE_URL
    cfg = {"inventory_backend": "native", "spoolman_url": NATIVE_URL}
    assert not (state / "telemetry-history.json").exists()
    assert "native inventory" in pre.site(cfg, older=True, target="0.7.4")


def test_migrated_moonraker_rollback_floor_only_applies_to_configured_listener(state):
    from spoolwarden.inventory_backends import NATIVE_URL

    native = {"inventory_backend": "native", "spoolman_url": NATIVE_URL}
    migrated = {**native, "native_moonraker": {"bind": "127.0.0.1", "clients": ["127.0.0.1"]}}
    assert "Moonraker compatibility listener" in pre.site(migrated, older=True, target="0.7.6")
    assert pre.site(native, older=True, target="0.7.6") is None
    assert pre.site(migrated, older=True, target="0.7.7") is None
