"""Restore source eligibility, managed writer freeze ordering and native authority enrollment."""
from contextlib import contextmanager, nullcontext
import os
import sqlite3
from types import SimpleNamespace

import pytest

from spoolwarden import backup_io as bio, config, datastore_mode as dm
from spoolwarden import inventory_migration as mig, native_inventory_service as native
from spoolwarden import update_migration as update, work_admission
from spoolwarden.backup import archive
from spoolwarden.plugins.print_management import usage_cutover as usage
from test_datastore_guard_g3 import rec  # noqa: F401  own authority record, never the host's
from test_inventory_backends import OLD
from test_inventory_migration import managed  # noqa: F401  managed SQLite source and local API doubles

# These tests create seals or take a POSIX transition lock on a Linux Hub.
pytestmark = [pytest.mark.datastore_record,
              pytest.mark.skipif(os.name == "nt", reason="Windows stays in HOME and has no transition lock")]


def _forbidden(*args, **kwargs):
    pytest.fail("an ineligible source was touched")


def _seal(path):
    dm.seal_path(path).write_text("cutover", encoding="utf-8")


@pytest.mark.parametrize("mode", [dm.HOME, dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_managed_refuses_before_source_pin(rec, managed, monkeypatch, mode):
    if mode == dm.HOME:
        rec(mode)
        _seal(mig.backup.spoolman_db())
    elif mode == dm.MIGRATING:
        rec(mode, earlier_mode=dm.HOME, generation=2)
    else:
        rec(mode, reason="cutover_row")
    monkeypatch.setattr(mig, "_spoolman_pin", _forbidden)
    monkeypatch.setattr(mig, "_download", _forbidden)
    with pytest.raises(dm.DatastoreRefused) as err:
        mig._capture_managed()
    assert err.value.reason == {dm.HOME: "sealed_source", dm.MIGRATING: "migrating",
                                dm.RECOVERY_REQUIRED: "cutover_row"}[mode]
    assert not mig._FREEZE


def _assert_locked():
    with pytest.raises(dm.TransitionBusy), dm.transition_lock():
        pytest.fail("the transition lock is not held")


@pytest.mark.parametrize("change", ["seal", "mode"])
def test_managed_rechecks_after_wait_before_sqlite(rec, managed, monkeypatch, change):
    rec(dm.HOME)
    monkeypatch.setattr(mig.registry, "load", lambda: {})
    monkeypatch.setattr(sqlite3, "connect", _forbidden)

    def download(port, path):
        _assert_locked()
        if change == "seal":
            _seal(mig.backup.spoolman_db())
        else:
            rec(dm.MIGRATING, earlier_mode=dm.HOME, generation=2)
        return {"version": mig.SUPPORTED_VERSIONS[0]}, None, None

    monkeypatch.setattr(mig, "_download", download)
    with pytest.raises(dm.DatastoreRefused) as err:
        mig._capture_managed()
    assert err.value.reason == ("sealed_source" if change == "seal" else "migrating")
    assert not mig._FREEZE
    with dm.transition_lock():
        pass


def test_managed_competing_transition_blocks_before_pin(rec, managed, monkeypatch):
    rec(dm.HOME)
    monkeypatch.setattr(mig, "_spoolman_pin", _forbidden)
    with dm.transition_lock(), pytest.raises(dm.TransitionBusy):
        mig._capture_managed()


def test_managed_capture_borrows_parent_transition_lock(rec, managed, monkeypatch):
    rec(dm.HOME)
    _seal(mig.backup.spoolman_db())
    monkeypatch.setattr(mig, "_spoolman_pin", _forbidden)
    with dm.transition_lock() as parent:
        child_fd = os.dup(parent.fd)
        monkeypatch.setenv(dm.TRANSITION_FD_ENV, str(child_fd))
        try:
            with pytest.raises(dm.DatastoreRefused) as err:
                mig._capture_managed()
            assert err.value.reason == "sealed_source"
        finally:
            monkeypatch.delenv(dm.TRANSITION_FD_ENV, raising=False)
            try:
                os.close(child_fd)
            except OSError:
                pass  # a validated inherited descriptor is closed by the child
        _assert_locked()


def test_update_holds_transition_outside_leases_and_releases_freeze_on_stage_failure(rec, managed, monkeypatch):
    rec(dm.HOME)
    cfg = {"inventory_backend": OLD["inventory_backend"]}
    monkeypatch.setattr(config, "load_raw", lambda: cfg)
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(update, "pick_source", lambda raw: mig.Source("managed", "test", None))
    monkeypatch.setattr(mig, "_require_no_slot_rename", lambda: None)
    monkeypatch.setattr(mig, "cleanup_at_start", lambda cfg: [])
    monkeypatch.setattr(mig.registry, "load", lambda: {})
    trace = []

    @contextmanager
    def leases():
        _assert_locked()
        trace.append("enter")
        try:
            yield
        finally:
            _assert_locked()
            assert not mig._FREEZE
            trace.append("exit")

    def fail_stage(snapshot):
        _assert_locked()
        assert mig._FREEZE
        trace.append("stage")
        raise mig.MigrationError("stage failed")

    monkeypatch.setattr(update, "leases", leases)
    monkeypatch.setattr(mig, "stage", fail_stage)
    with pytest.raises(update.UpdateMigrationError, match="stage failed"):
        update.run(update.Flags(), out=lambda line: None)
    assert trace == ["enter", "stage", "exit"]
    assert not mig._FREEZE
    with dm.transition_lock():
        pass


def test_update_recovery_reports_refused_cleanup_without_touching_inventory(rec, tmp_path, monkeypatch):
    rec(dm.HOME)
    cfg = {"inventory_backend": OLD["inventory_backend"]}
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(config, "load_raw", lambda: cfg)
    monkeypatch.setattr(update, "leases", lambda *, prepare: nullcontext())
    target = tmp_path / "inventory.db"
    monkeypatch.setattr(mig, "native_db", lambda: target)
    _seal(target)
    monkeypatch.setattr(mig, "_store_files", _forbidden)

    with pytest.raises(update.UpdateMigrationError) as err:
        update.recover(out=_forbidden)
    refusal = err.value.__cause__
    assert isinstance(refusal, dm.DatastoreRefused)
    assert refusal.reason == "sealed_source"
    assert str(err.value) == mig.refusal_text(refusal)
    assert str(target) not in str(err.value)


@pytest.mark.parametrize("reader", [bio.sqlite_ro, native._check_store, mig._store_state])
def test_sealed_sqlite_validation_never_opens(rec, tmp_path, monkeypatch, reader):
    rec(dm.HOME)
    path = tmp_path / "inventory.db"
    _seal(path)
    monkeypatch.setattr(sqlite3, "connect", _forbidden)
    with pytest.raises(dm.DatastoreRefused, match=".+") as err:
        reader(path)
    assert err.value.reason == "sealed_source"


@pytest.mark.parametrize("kind", [OLD["inventory_backend"], "meta", "webhook"])
def test_archive_refuses_sealed_source_before_probe(rec, tmp_path, monkeypatch, kind):
    rec(dm.HOME)
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path))
    monkeypatch.setattr(config, "load", lambda: {"inventory_backend": "spoolman", "spoolman_url": mig.SOURCE_URL})
    monkeypatch.setattr(archive, "meta_db", lambda: tmp_path / "meta.db")
    monkeypatch.setattr(archive, "spoolman_db", lambda: tmp_path / "source.db")
    monkeypatch.setattr(archive, "_spoolman_pin", _forbidden)
    monkeypatch.setattr(bio, "is_file", _forbidden)
    path, copy = {OLD["inventory_backend"]: (archive.spoolman_db(), archive._spoolman_copy),
                  "meta": (archive.meta_db(), archive._meta_copy),
                  "webhook": (config.paths().state / archive.WEBHOOK_DB, archive._webhook_copy)}[kind]
    _seal(path)
    with pytest.raises(dm.DatastoreRefused) as err:
        copy(None, tmp_path)
    assert err.value.reason == "sealed_source"


@pytest.mark.parametrize("flatten", [True, False])
def test_sealed_scratch_is_not_opened(rec, tmp_path, monkeypatch, flatten):
    rec(dm.HOME)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    target = scratch / ("flat.db" if flatten else "spoolman.db")
    _seal(target)
    monkeypatch.setattr(sqlite3, "connect", _forbidden)
    with pytest.raises(dm.DatastoreRefused) as err:
        if flatten:
            mig._flatten(None, scratch, tmp_path / "destination")
        else:
            source = tmp_path / "input.db"
            source.write_bytes(b"source")
            monkeypatch.setattr(mig, "_writer_holds", lambda path: False)
            mig.read_database_file(source, scratch)
    assert err.value.reason == "sealed_source"


def test_scratch_read_rechecks_seal_after_copy(rec, tmp_path, monkeypatch):
    rec(dm.HOME)
    source = tmp_path / "upload.db"
    source.write_bytes(b"source")
    scratch = tmp_path / "private"
    scratch.mkdir()
    monkeypatch.setattr(mig, "_writer_holds", lambda path: False)
    monkeypatch.setattr(sqlite3, "connect", _forbidden)

    def digest(path):
        copy = scratch / "spoolman.db"
        assert copy.read_bytes() == source.read_bytes()
        _seal(copy)
        return "unused"

    monkeypatch.setattr(mig, "_sha_file", digest)
    with pytest.raises(dm.DatastoreRefused) as err:
        mig.read_database_file(source, scratch)
    assert err.value.reason == "sealed_source"


def test_authority_verification_refuses_before_reading_capture(rec, tmp_path, monkeypatch):
    rec(dm.HOME)
    monkeypatch.setattr(usage, "native_db", lambda: tmp_path / "inventory.db")
    _seal(usage.native_db())
    monkeypatch.setattr(usage.inventory_identity, "authority_id", _forbidden)
    with pytest.raises(dm.DatastoreRefused) as err:
        usage.verify({"inventory_backend": "native"}, tmp_path / "absent.json")
    assert err.value.reason == "sealed_source"


@pytest.mark.parametrize("failure", ["before", "after", "remote"])
def test_authority_command_guards_inventory_and_preserves_refusal(rec, tmp_path, monkeypatch, failure):
    rec(dm.HOME)
    monkeypatch.setattr(usage.context, "_require_root", lambda: True)
    monkeypatch.setattr(usage.service, "require_capability", lambda *a, **k: {"inventory_backend": "native"})
    monkeypatch.setattr(usage.service, "capability_enabled", lambda *a, **k: True)
    monkeypatch.setattr(usage, "native_db", lambda: tmp_path / "inventory.db")
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----", encoding="ascii")
    monkeypatch.setattr(usage.ssl, "create_default_context", lambda **kw: None)
    monkeypatch.setattr(usage.ssl, "PEM_cert_to_DER_cert", lambda pem: b"certificate")
    args = SimpleNamespace(snapshot=tmp_path / "capture.json", writers_quiesced=True, expected_generation=0,
                           client_ca=ca, custody_reference="witness", accept_all_spool_ca=True)
    if failure == "before":
        _seal(usage.native_db())
        monkeypatch.setattr(work_admission, "lease", _forbidden)
    elif failure == "after":
        def lease(*a, **kw):
            _seal(usage.native_db())
            return nullcontext()
        monkeypatch.setattr(work_admission, "lease", lease)
    else:
        def refused(*a):
            raise usage.InventoryError("remote", 503, dm.refusal_fields(dm.DatastoreRefused("sealed_source")))
        monkeypatch.setattr(work_admission, "lease", lambda *a, **kw: nullcontext())
        monkeypatch.setattr(usage, "verify", refused)
    with pytest.raises(dm.DatastoreRefused) as err:
        usage.command(args)
    assert err.value.reason == "sealed_source" and err.value.action == dm.ACTIONS["sealed_source"]
