"""ENTERPRISE_PG: the reader tokens (C17), what the readers reported (C18), the reader configs (C19), the Overview
layouts (C36) and the printer registry (S04, secrets sealed) are kept in PostgreSQL; no state file is written."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import datastore_mode, moved_store, reader_config, reader_tokens
from spoolwarden.bridge import registry

SERIAL = "01P00A000000001"  # a Bambu serial of these tests
CODE = "12345678"  # its Access Code (a test value)


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(registry, "_cache", None)
    monkeypatch.setattr(registry, "_follow_listener", lambda *a, **kw: None)  # no Klipper listener here
    return tmp_path


def state_files(tmp_path) -> list:
    root = tmp_path / "state"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


def query(sql: str, args: tuple = ()) -> list:
    with moved_store.read() as tx:
        tx.cur.execute(sql, args)
        return tx.cur.fetchall()


# ---------- C17 and C18 ----------

def test_tokens_issue_check_revoke_and_ids_never_reused(moved_pg, tmp_path):
    store = reader_tokens.TokenStore()
    tid1, tok1 = store.issue("Bench")
    tid2, tok2 = store.issue("Shelf")
    assert (tid1, tid2) == ("r1", "r2")
    assert store.check(tok1) and store.identify(tok2) == "r2" and not store.check("nope")
    assert [t["id"] for t in store.list()] == ["r1", "r2"]
    assert query("SELECT count(*) FROM devices.reader_token WHERE token_sha256 = %s", (tok1,)) == [(0,)]
    assert store.revoke("r2")
    assert store.identify(tok2) is None                     # a revoked token is refused at once (no cache)
    assert reader_tokens.TokenStore().identify(tok2) is None  # and in another store object (another process)
    tid3, _ = store.issue("Again")
    assert tid3 == "r3"                                     # the revoked id is not given again
    assert not store.revoke("r9") and not store.revoke("Bench2")
    assert state_files(tmp_path) == []


def test_token_check_refuses_when_the_database_does_not_answer(moved_unreachable):
    store = reader_tokens.TokenStore()
    with pytest.raises(moved_store.Unreachable):
        store.check("anything")
    with pytest.raises(moved_store.Unreachable):
        store.list()
    with pytest.raises(moved_store.Unreachable):
        reader_tokens.SeenStore().read()                # never "nothing known"


def test_seen_merge_keeps_newest_and_follows_revocation(moved_pg, tmp_path):
    store = reader_tokens.TokenStore()
    tid, _ = store.issue("Bench")
    other, _ = store.issue("Shelf")
    now = 1767225600.0  # 2026-01-01T00:00:00Z
    batch = [{"id": tid, "build": 7, "seen_at": "2025-12-31T23:00:00Z"},
             {"id": other, "seen_at": "2025-12-31T22:00:00Z"}, {"id": "r99", "seen_at": "2025-12-31T22:00:00Z"}]
    assert reader_tokens.record_seen(batch, store, now=now) == {"ok": True, "ignored": ["r99"]}
    older = [{"id": tid, "seen_at": "2025-12-31T21:00:00Z"}]
    reader_tokens.record_seen(older, store, now=now)
    seen = reader_tokens.SeenStore().read()
    assert seen[tid] == {"build": 7, "last_seen": "2025-12-31T23:00:00+00:00"}
    assert seen[other]["build"] is None
    rows = {r["id"]: r for r in reader_tokens.reported_readers(store)}
    assert rows[tid]["build"] == 7
    store.revoke(other)
    assert other not in reader_tokens.SeenStore().read()   # its row went with the token
    assert state_files(tmp_path) == []


# ---------- C19 ----------

def test_reader_config_round_trip(moved_pg, tmp_path):
    assert reader_config.pending("r1") == {"config_version": 0, "ota_now": False, "reboot_now": False}
    listing = {s["id"]: s["value"] for s in reader_config.update("r1", {"dim_after_s": 300, "hub_ip": "192.0.2.5"})}
    assert listing["dim_after_s"] == 300 and listing["hub_ip"] == "192.0.2.5"
    reader_config.queue_command("r1", "ota")
    assert reader_config.pending("r1") == {"config_version": 1, "ota_now": True, "reboot_now": False}
    reader_config.ack_command("r1", "ota")
    assert reader_config.pending("r1")["ota_now"] is False
    assert reader_config.effective("r1")["dim_after_s"] == 300
    reader_config.reset("r1")
    assert reader_config.pending("r1")["config_version"] == 2
    assert reader_config.effective("r1")["dim_after_s"] == 120
    assert query("SELECT settings FROM devices.reader_config WHERE token_id = 'r1'") == [({},)]
    with pytest.raises(reader_config.ReaderConfigError):
        reader_config.update("r1", {"hub_ip": "not an address"})
    assert state_files(tmp_path) == []


def test_reader_config_drops_a_bad_stored_value_once(moved_pg):
    with moved_store.write() as tx:
        tx.cur.execute("INSERT INTO devices.reader_config (token_id, config_version, settings) "
                       "VALUES ('r2', 4, '{\"hub_ip\": \"hub.local\", \"dim_after_s\": 60}'::jsonb)")
    eff = reader_config.effective("r2")
    assert eff["hub_ip"] == "" and eff["dim_after_s"] == 60
    assert reader_config.pending("r2")["config_version"] == 5        # raised once, then served as stored
    assert reader_config.pending("r2")["config_version"] == 5


def test_reader_config_refuses_when_the_database_does_not_answer(moved_unreachable):
    with pytest.raises(moved_store.Unreachable):
        reader_config.effective("r1")                  # never the defaults


# ---------- C36 ----------

def _request(user: str = "u1"):
    principal = SimpleNamespace(type="user", id=user, session_id="s1")
    return SimpleNamespace(cookies={}, url=SimpleNamespace(scheme="http"), state=SimpleNamespace(principal=principal))


def test_overview_layout_saved_per_account(moved_pg, tmp_path):
    pytest.importorskip("starlette")
    from spoolwarden.setup_console import overview_layout
    from spoolwarden.setup_page import Refused
    first = overview_layout._layout(_request())
    widgets = [{"id": w["id"], "visible": w["id"] != "usage"} for w in first["widgets"]]
    saved = overview_layout._layout(_request(), {"revision": first["revision"], "widgets": widgets})
    assert saved["widgets"] == widgets
    assert overview_layout._layout(_request())["widgets"] == widgets
    assert overview_layout._layout(_request("u2"))["widgets"] == first["widgets"]
    with pytest.raises(Refused):
        overview_layout._layout(_request(), {"revision": first["revision"], "widgets": widgets})   # stale revision
    assert len(query("SELECT account_hash FROM devices.overview_layout")) == 1
    assert state_files(tmp_path) == []


# ---------- S04 ----------

def test_registry_rows_and_sealed_secrets(moved_pg, tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "_pending_slot_rename", lambda: None)   # M07 moves on another branch
    registry.add_bambu(SERIAL, "Bench", "X1C", "192.0.2.10", CODE)
    p = registry.load()[SERIAL]
    assert (p.name, p.ip, p.access_code, p.configured) == ("Bench", "192.0.2.10", CODE, True)
    (body,), = query("SELECT body::text FROM printer.registry WHERE printer_id = %s", (SERIAL,))
    assert CODE not in body                                              # the code is sealed, not in the row
    (sealed,), = query("SELECT value_enc FROM ops.sealed_secret WHERE store = 'S04' AND key = %s",
                       (f"{SERIAL}:access_code",))
    assert sealed.startswith("enc:v1:") and CODE not in sealed
    k = registry.add_klipper("Voron", "voron.invalid", 7125)
    assert registry.set_api_key(k.serial, "moonraker-test-key")
    assert registry.load()[k.serial].api_key == "moonraker-test-key"
    assert list(registry.load()) == [SERIAL, k.serial]                   # file order kept
    assert registry.pin(SERIAL, "ab" * 32) == "ab" * 32 and registry.load()[SERIAL].cert_fp == "ab" * 32
    assert registry.remove(SERIAL)
    assert SERIAL not in registry.load()
    assert query("SELECT count(*) FROM ops.sealed_secret WHERE store = 'S04' AND key LIKE %s",
                 (SERIAL + ":%",)) == [(0,)]
    assert registry.set_api_key(k.serial, "")
    assert query("SELECT count(*) FROM ops.sealed_secret WHERE store = 'S04'") == [(0,)]
    assert registry.peek() == registry.load()
    assert state_files(tmp_path) == []


def test_registry_change_rolls_back_with_a_refused_event(moved_pg, monkeypatch):
    from spoolwarden import event_sink
    monkeypatch.setattr(registry, "_pending_slot_rename", lambda: None)
    registry.add_bambu(SERIAL, "Bench", "X1C", "192.0.2.10", CODE)

    def refuse(*a, **kw):
        raise datastore_mode.DatastoreRefused("migrating", "event", mode=datastore_mode.MIGRATING)

    monkeypatch.setattr(event_sink, "emit", refuse)
    with pytest.raises(datastore_mode.DatastoreRefused):
        registry.remove(SERIAL, actor="cli")
    assert SERIAL in registry.load()                                    # the delete went back with the transaction


def test_registry_read_refuses_when_the_database_does_not_answer(moved_unreachable):
    with pytest.raises(moved_store.Unreachable):
        registry.load()                                                 # never "no printers"
