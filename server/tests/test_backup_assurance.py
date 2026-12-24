"""Integrity checks and isolated data restores operate on retained test archives only."""
import json
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from spoolwarden import backup, config, datastore_mode
from spoolwarden.backup import assurance
from spoolwarden.enterprise.store.restore.models import ChainHeadRecord, DumpManifest
from test_backup import _rewrite, kit  # noqa: F401


def test_isolated_copy_verifies_inventory_and_leaves_live_state_untouched(kit, monkeypatch):
    from spoolwarden import inventory_identity
    aid = inventory_identity.authority_id(config.load())
    epoch = inventory_identity._epoch_path("native", config.load()["spoolman_url"], False)
    historical = kit / "state" / "example-transaction.json"
    historical.write_text(json.dumps({"authority": aid}))
    from spoolwarden.rule_journal import FILE as rule_journal
    (kit / "state" / rule_journal).write_text('{"pending":["example"]}')
    archived = backup.create()
    inventory_identity.rotate(config.load(), aid)
    live = inventory_identity.authority_id(config.load())
    devices = kit / "state" / "devices.json"
    devices.write_text("production sentinel")
    read = assurance._drill
    destinations = []

    def drill(zf, manifest, target, coverage):
        assert target.resolve() != config.paths().state.resolve()
        count = read(zf, manifest, target, coverage)
        assert (target / "var/lib/filament-kit/devices.json").read_text().startswith("[")
        assert (target / "inventory.db").is_file()
        assert not (target / "var/lib/filament-kit" / rule_journal).exists()
        records = target / "var/lib/filament-kit"
        assert json.loads((records / historical.name).read_text())["authority"] == aid != live
        assert (records / epoch.relative_to(kit / "state")).read_bytes() != epoch.read_bytes()
        destinations.append(target)
        return count

    monkeypatch.setattr(assurance, "_drill", drill)
    health = assurance.inspect_retained(archived.name)
    assert health["integrity"] == "verified" and health["drill"] == "unchecked"
    trial = assurance.inspect_retained(archived.name, drill=True)
    assert trial["drill"] == "isolated" and trial["inventory"] == "native"
    assert devices.read_text() == "production sentinel"
    assert inventory_identity.authority_id(config.load()) == live
    assert len(destinations) == 1 and not destinations[0].exists()
    changed = kit / "changed.zip"
    _rewrite(archived, changed, lambda name, body: b"damage" if name.endswith("/devices.json") else body)
    changed.replace(archived)
    with pytest.raises(backup.BackupError):
        assurance.inspect_retained(archived.name, drill=True)
    assert len(destinations) == 1 and devices.read_text() == "production sentinel"


def test_remote_inventory_obligation_and_keyless_encrypted_archive(kit):
    cfg = config.load()
    cfg.update(spoolman_url="https://remote.example.invalid", inventory_backend="spoolman")
    config.save(cfg)
    archived = backup.create()
    report = assurance.inspect_retained(archived.name, drill=True)
    assert report["inventory"] == "external" and not backup.verify(archived).inventory
    backup.write_password("fixture-only-123")
    encrypted = backup.create()
    assert backup.remove_password()
    result = assurance.inspect_retained(encrypted.name, drill=True)
    assert result["integrity"] == result["drill"] == "unverified"

def test_native_drill_validates_the_archived_native_schema(kit):
    archived = backup.create()
    assert assurance.inspect_retained(archived.name, drill=True)["inventory"] == "native"


def test_update_backup_requires_trusted_capture_time_and_current_inventory_generation(kit, monkeypatch):
    import os
    import time
    from spoolwarden import inventory_identity, release, update_preflight
    cfg = config.load()
    old = backup.create(now=time.time()-update_preflight.BACKUP_MAX_AGE-600)
    os.utime(old, None)
    with pytest.raises(release.ReleaseError, match="24 hours"):
        update_preflight.require_backup(cfg, "1.0.0")
    recent = backup.create()
    verified = assurance.inspect_retained(recent.name)
    assert verified["generation"] == inventory_identity.authority_id(cfg)
    update_preflight.require_backup(cfg, "1.0.0")
    inventory_identity.rotate(cfg)
    with pytest.raises(release.ReleaseError, match="generation"):
        update_preflight.require_backup(cfg, "1.0.0")


def test_nightly_capture_time_survives_repackaging_and_mtime_changes(kit):
    import os
    import time
    from spoolwarden import inventory_identity
    daily = config.paths().backups / time.strftime("%Y-%m-%d.tar.gz", time.gmtime())
    daily.parent.mkdir(exist_ok=True)
    daily.touch(mode=0o600)  # The nightly runner pre-creates its private destination before handing over the descriptor.
    before = int(time.time())
    with backup.bio.scratch_dir(daily.parent, ".fixture-") as scratch:
        backup.archive.nightly_tar(daily, scratch)
    os.utime(daily, (before-5*86400, before-5*86400))
    evidence = assurance.inspect_retained(daily.name)
    from spoolwarden.iso_time import parse_utc
    assert before <= parse_utc(evidence["created"]).timestamp() <= time.time()
    assert evidence["source"].startswith("daily captured ") and evidence["generation"] == inventory_identity.authority_id(config.load())


def test_isolated_webhook_restore_preserves_dormant_settings_and_revokes_pending_delivery(kit, monkeypatch):
    from spoolwarden import webhooks, webhook_transport
    from test_webhook_subscriptions import configure, event

    monkeypatch.setattr(webhook_transport, "deliver", lambda *args: pytest.fail("unexpected delivery"))
    rule = configure(monkeypatch)
    real_drill = assurance._drill
    observed = []

    def examine(zf, manifest, target, coverage):
        count = real_drill(zf, manifest, target, coverage)
        restored = target / "var/lib/filament-kit" / webhooks._path().name
        with monkeypatch.context() as local:
            local.setattr(webhooks, "_path", lambda: restored)
            assert not webhooks.pump_one()
            with closing(webhooks._db()) as db:
                assert tuple(db.execute("SELECT enabled, signing_key FROM rules WHERE id=?", (rule["id"],)).fetchone()) == (0, rule["signing_key"])
                assert {r[0] for r in db.execute("SELECT state FROM deliveries")} == {"revoked"}
            observed.append(True)
        return count

    monkeypatch.setattr(assurance, "_drill", examine)
    with closing(webhooks._db()) as live:
        live.execute("PRAGMA journal_mode=WAL")
        webhooks.enqueue(event(9))
        webhooks.enqueue(event(10))
        with live:
            live.execute("UPDATE deliveries SET state='sending' WHERE event_id=10")
        archived = backup.create()
        assert assurance.inspect_retained(archived.name, drill=True)["drill"] == "isolated" and observed
        assert live.execute("SELECT enabled FROM rules").fetchone()[0] == 1
        assert {r[0] for r in live.execute("SELECT state FROM deliveries")} == {"ready", "sending"}


@pytest.mark.parametrize("mode,tables,coverage", [
    (datastore_mode.ENTERPRISE_PG, {"inventory.spool": 0}, "native"),
    (datastore_mode.ENTERPRISE_PG, {"audit.event": 1}, "missing"),
    (datastore_mode.LEGACY_SPLIT, {"inventory.spool": 0}, "missing"),
    (None, {}, "missing"),
], ids=["in-the-dump", "dump-without-it", "dump-of-a-split-hub", "no-dump"])
def test_coverage_knows_an_inventory_kept_in_the_database(mode, tables, coverage):
    """A Hub that keeps its data in PostgreSQL has no inventory file in its backups."""
    held = SimpleNamespace(native_inventory=None, spoolman=None, enterprise_db=None, enterprise_db_xml=b"")
    if mode is not None:
        dump = DumpManifest(sha256="0" * 64, pg_major=16, schema_version=1, compatible_from=1, row_counts=tables,
                            chain_head=ChainHeadRecord(0, 0, bytes(32), 0, None), partition_ranges={}, mode=mode,
                            table_digests={name: "4" * 64 for name in tables})
        held.enterprise_db = object()
        held.enterprise_db_xml = backup.bio.tostring(backup.bio.enterprise_dump_manifest_element(dump))
    assert assurance._coverage(None, held, {"inventory_backend": "native"}) == coverage


@pytest.mark.skipif(os.name != "posix", reason="the folder's lock is flock")
def test_a_check_removes_what_an_ended_check_left_and_not_one_that_runs(kit):
    archived = backup.create()
    parent = config.paths().backups
    ended = parent / ".assurance-0123456789ab"
    ended.mkdir(mode=0o700)
    (ended / "candidate").write_bytes(b"decrypted copy")
    ended.with_name(ended.name + ".lock").touch(mode=0o600)
    with backup.bio.owned_scratch_dir(parent, ".assurance-") as running:
        assurance.inspect_retained(archived.name)
        assert not ended.exists() and running.is_dir()
    assert not list(parent.glob(".assurance-*"))
