"""Integrity checks and isolated data restores operate on retained test archives only."""
import json
import sqlite3
from contextlib import closing

import pytest

from filament_kit import backup, config
from filament_kit.backup import assurance
from test_backup import _rewrite, kit  # noqa: F401


def test_isolated_copy_verifies_inventory_and_leaves_live_state_untouched(kit, monkeypatch):
    from filament_kit import inventory_identity
    aid = inventory_identity.authority_id(config.load())
    epoch = inventory_identity._epoch_path("spoolman", config.load()["spoolman_url"], False)
    historical = kit / "state" / "example-transaction.json"
    historical.write_text(json.dumps({"authority": aid}))
    from filament_kit.rule_journal import FILE as rule_journal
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
    assert trial["drill"] == "isolated" and trial["inventory"] == "spoolman"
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
    cfg["spoolman_url"] = "https://remote.example.invalid"
    config.save(cfg)
    archived = backup.create()
    report = assurance.inspect_retained(archived.name, drill=True)
    assert report["inventory"] == "external" and not backup.verify(archived).inventory
    backup.write_password("fixture-only-123")
    encrypted = backup.create()
    assert backup.remove_password()
    result = assurance.inspect_retained(encrypted.name, drill=True)
    assert result["integrity"] == result["drill"] == "unverified"

def test_native_drill_validates_the_archived_native_schema(kit, monkeypatch):
    from filament_kit.inventory_backends import NATIVE_URL
    from filament_kit.inventory_database import import_inventory
    target = kit / "native" / "inventory.db"
    target.parent.mkdir()
    monkeypatch.setenv("FK_NATIVE_INVENTORY_DB", str(target))
    cfg = config.load()
    cfg.update(spoolman_url=NATIVE_URL, inventory_backend="native")
    config.save(cfg)
    with closing(sqlite3.connect(target)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 5, "name": "PLA", "weight": 1000}],
                         spools=[{"id": 9, "filament_id": 5, "initial_weight": 1000, "used_weight": 12}])
    archived = backup.create()
    assert assurance.inspect_retained(archived.name, drill=True)["inventory"] == "native"


def test_update_backup_requires_trusted_capture_time_and_current_inventory_generation(kit, monkeypatch):
    import os
    import time
    from filament_kit import inventory_identity, release, update_preflight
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
    from filament_kit import inventory_identity
    daily = config.paths().backups / time.strftime("%Y-%m-%d.tar.gz", time.gmtime())
    daily.parent.mkdir(exist_ok=True)
    daily.touch(mode=0o600)  # The nightly runner pre-creates its private destination before handing over the descriptor.
    before = int(time.time())
    with backup.bio.scratch_dir(daily.parent, ".fixture-") as scratch:
        backup.archive.nightly_tar(daily, scratch)
    os.utime(daily, (before-5*86400, before-5*86400))
    evidence = assurance.inspect_retained(daily.name)
    from filament_kit.iso_time import parse_utc
    assert before <= parse_utc(evidence["created"]).timestamp() <= time.time()
    assert evidence["source"].startswith("daily captured ") and evidence["generation"] == inventory_identity.authority_id(config.load())


def test_isolated_webhook_restore_preserves_dormant_settings_and_revokes_pending_delivery(kit, monkeypatch):
    from filament_kit import webhooks, webhook_transport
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
