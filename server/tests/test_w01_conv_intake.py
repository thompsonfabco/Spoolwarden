"""F78: a Hub with finished intake saves is converted by the real `datastore migrate` steps, and a save that is sent
again afterwards gets its first answer and books nothing."""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from test_w01_t06_3 import Units, posix_only

from fakes.local_inventory import Local
from spoolwarden import config, datastore_mode as dm, hostlayout, native_inventory_service as nis
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store import activation, conversion_freeze as freezer, conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_import as ci, conversion_preflight as preflight
from spoolwarden.enterprise.store.inventory_repo.provider import PostgresStoreProvider
from spoolwarden.import_adapters import core
from spoolwarden.inventory import save_records, save_replay, save_request
from spoolwarden.inventory_client import InventoryClient

FILLED = ("split_enterprise", "home_turned_enterprise")   # the two filled source Hubs
ITEM = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000, "tare": 213,
        "density": 1.27, "count": 1, "sealed": False}  # one opened spool
RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
         "sealed_location": "Sealed stock"}  # where spools go
# name -> (sender, save id, tag, items, history): the reader and the page, with and without a tag, and two spools at once
SAVES = {
    "reader, tag": ("station:one", "11111111-1111-4111-8111-111111111111", "04:aa:bb:01", [ITEM],
                    {"source": "station", "weight": 900}),
    "reader, no tag": ("station:one", "22222222-2222-4222-8222-222222222222", None, [ITEM],
                       {"source": "station", "weight": 900}),
    "reader, sealed with a tag it does not link": (
        "station:one", "66666666-6666-4666-8666-666666666666", "04:aa:bb:06", [{**ITEM, "sealed": True}],
        {"source": "station", "weight": 900}),
    "page, tag": ("page", "33333333-3333-4333-8333-333333333333", "04:aa:bb:03", [ITEM], {"source": "web"}),
    "page, no tag": ("page", "44444444-4444-4444-8444-444444444444", None, [ITEM], {"source": "web"}),
    "page, two spools": ("page", "55555555-5555-4555-8555-555555555555", None, [{**ITEM, "count": 2, "sealed": True}],
                         {"source": "web"}),
}


def _save(sm, name: str):
    scope, save_id, uid, items, history = SAVES[name]
    return save_request.save(sm, [dict(it) for it in items], RULES, uid, save=(scope, save_id), history=dict(history))


@pytest.fixture(params=FILLED)
def filled(request, tmp_path, monkeypatch):
    """A filled Hub with one finished save of each kind, and what `migrate` needs to run on it."""
    own = pytest.MonkeyPatch()      # the record's patches, undone before the harness's own check
    hub = request.getfixturevalue(request.param)
    record = tmp_path / "authority" / dm.RECORD_NAME
    own.setattr(dm, "record_path", lambda: record)
    paths = config.paths()
    own.setattr(dm, "seal_roots", lambda: (paths.etc, paths.state))
    dm.forget_cache()
    dm.ensure_folder()
    with dm.record_lock():
        dm.write_record(dm.transition(None, dm.LEGACY_SPLIT))
    live = core.Source(paths.etc, paths.state, paths.web, hub.inventory, paths.backups)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: live))
    cluster = request.getfixturevalue("pg_cluster")
    import psycopg

    with psycopg.connect(cluster.conninfo(dbname=request.getfixturevalue("pg_db"), user="postgres"),
                         autocommit=True) as admin:     # what bootstrap.sql grants on a real Hub
        admin.execute("GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO sw_owner")
    refusals = preflight._data_refusals     # the verified backup is not this test's subject
    monkeypatch.setattr(preflight, "_data_refusals", lambda facts, now: (
        r for r in refusals(facts, now) if not r.code.startswith("backup")))
    sm = InventoryClient(hub.url)
    sm.inventory_backend_key = "native"
    first = {name: _save(sm, name) for name in SAVES}
    secrets_store.encrypt_secret("made", "up")     # a Hub with Enterprise has its master key before the move
    units = Units(hostlayout.HUB_UNIT)
    move = {"run": units.run, "is_active": units.active, "proc_root": tmp_path / "none"}
    yield hub, live, first, move, tmp_path
    own.undo()
    dm.forget_cache()


def _start(live, move, tmp_path):
    return recovery.start(live, accept=lambda report: True, confirm=lambda lines: True, activate=activation.activate,
                          work=tmp_path / "work", siem_targets=(), dump=lambda path, *, holder: path.write_bytes(b"d"),
                          **move)


def _after(hub, first):
    """Each save sent again to the inventory service on PostgreSQL."""
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    provider = PostgresStoreProvider()
    try:
        with TestClient(nis.create_app(hub.inventory / "inventory.db", provider=provider),
                        base_url="http://localhost") as service:
            sm = Local(service)
            sm.base_url = hub.url.rstrip("/")           # the Hub's own address: the same inventory authority
            before = sorted(s["id"] for s in sm.get("spool?allow_archived=true"))
            again = {name: _save(sm, name) for name in SAVES}
            scope, save_id = SAVES["reader, tag"][:2]       # the service looks only among this installation's saves
            found = sm.get(f"spool/intent?producer=import&save_id={save_records.key_of(scope, save_id)}")["intent"]
            assert found is not None and found["link_state"] == "linked"
            scope, save_id, _uid, items, history = SAVES["page, no tag"]
            with pytest.raises(save_replay.SaveConflict):      # the same id for other values is still refused
                save_request.save(sm, [{**items[0], "name": "other"}], RULES, None, save=(scope, save_id),
                                  history=dict(history))
            assert sorted(s["id"] for s in sm.get("spool?allow_archived=true")) == before, "a repeat booked a spool"
    finally:
        provider.close()
    for name, answer in again.items():
        assert answer.spool_ids == first[name].spool_ids, name
        assert bool(answer.tag_refused) == bool(first[name].tag_refused), name


@posix_only
def test_a_hub_with_finished_saves_converts_and_answers_a_repeat_as_before(filled):
    hub, live, first, move, tmp_path = filled
    assert sum(len(r.spool_ids) for r in first.values()) == 7
    _start(live, move, tmp_path)
    _after(hub, first)


@posix_only
def test_stopped_in_the_import_and_resumed(filled, monkeypatch):
    hub, live, first, move, tmp_path = filled
    real, stopped = ci._advance, []

    def stop(*args, **kwargs):
        if not stopped:
            stopped.append(True)
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(ci, "_advance", stop)
    with pytest.raises(KeyboardInterrupt):
        _start(live, move, tmp_path)
    assert stopped and dm.read_mode().mode == dm.MIGRATING
    recovery.resume(live, confirm=lambda lines: True, activate=activation.activate,
                    dump=lambda path, *, holder: path.write_bytes(b"d"), **move)
    _after(hub, first)
