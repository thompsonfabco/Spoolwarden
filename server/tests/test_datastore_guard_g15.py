"""Single-file Hub state and storage.xml (C36, I06, I08, M12-M16, M19-M22) are guarded by
datastore_mode, and storage.migrate_at_start() logs a refusal once without crashing Hub startup."""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from spoolwarden import (
    config,
    datastore_mode as dm,
    firstrun,
    inventory_api_clients,
    inventory_health,
    languages,
    native_inventory_service,
    safe_fs,
    shopping_list,
    status,
    storage,
    usage_cost,
    voice_state,
)
from spoolwarden.api import context as api_context
from spoolwarden.apply.plan import _api_clients
from spoolwarden.enterprise.store.errors import Unreachable
from spoolwarden.inventory import advice, recalls
from spoolwarden.setup_console import inventory_preferences_tab, overview_layout

pytestmark = pytest.mark.datastore_record   # these tests write their own record
posix_only = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")  # mark

_FIELDS = {                                 # valid record fields per mode
    dm.HOME: {},
    dm.LEGACY_SPLIT: {},
    dm.ENTERPRISE_PG: {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"},
    dm.MIGRATING: {"earlier_mode": dm.HOME, "generation": 2},
    dm.RECOVERY_REQUIRED: {"reason": "cutover_row", "generation": 2},
}
_REFUSED_MODES = [                          # modes and expected refusal reasons
    (dm.RECOVERY_REQUIRED, "cutover_row"),
    (dm.ENTERPRISE_PG, "sealed_source"),
    (dm.MIGRATING, "migrating"),
]
_AUTH = "auth1"                             # test inventory authority key
_SHA = hashlib.sha256(_AUTH.encode()).hexdigest()  # digest for M21 per-authority filename


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolate config.paths() and the datastore record in tmp_path; return a record writer."""
    auth_dir = tmp_path / "authority"
    auth_dir.mkdir()
    rec_path = auth_dir / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: rec_path)
    paths = config.Paths(
        etc=tmp_path / "etc",
        state=tmp_path / "state",
        backups=tmp_path / "backups",
        opt=tmp_path / "opt",
        web=tmp_path / "web",
    )
    monkeypatch.setattr(config, "paths", lambda: paths)
    monkeypatch.setattr(storage, "_cache", None)
    monkeypatch.setattr(storage, "_save_failed", None)
    monkeypatch.setattr(storage, "_logged", set())
    dm.forget_cache()

    def write(mode: str):
        rec_path.write_bytes(dm.render(dm.Record(mode=mode, **_FIELDS[mode])))
        dm.forget_cache()

    yield write, paths
    dm.forget_cache()


def _user_request():
    principal = SimpleNamespace(type="user", id="u1", session_id="s1")
    return SimpleNamespace(cookies={}, url=SimpleNamespace(scheme="http"), state=SimpleNamespace(principal=principal))


def _store_ops(paths, monkeypatch):
    """Return `(code, target_path, reader, writer)` for every guarded store."""
    monkeypatch.setattr(inventory_health, "findings", lambda *a, **kw: [])
    monkeypatch.setattr(
        inventory_preferences_tab,
        "inventory_provider",
        lambda _client: SimpleNamespace(list_filaments=lambda: []),
    )
    clients = inventory_api_clients.ClientList(
        inventory_api_clients.BIND,
        (inventory_api_clients.Client("192.168.1.40", "HA", "read"),),
    )
    products_adv = {1: {"id": 1, "material": "PLA", "name": "A"}, 2: {"id": 2, "material": "PLA", "name": "B"}}
    products_rec = {1: {"id": 1, "material": "PLA", "name": "A", "vendor": {"id": 1, "name": "V"}}}
    return [
        ("C36", paths.state / "overview-layout.sqlite3",
         lambda: overview_layout._layout(_user_request()),
         lambda: overview_layout._layout(_user_request())),
        ("I06", paths.etc / "inventory-api-clients.xml",
         inventory_api_clients.load,
         lambda: inventory_api_clients.save(clients)),
        ("I08", paths.state / "storage.xml",
         storage.load,
         lambda: storage.save(storage.migrate(config.DEFAULTS))),
        ("M12", paths.state / "firstrun.xml",
         firstrun._read,
         lambda: firstrun._write(firstrun.FirstRun(hidden=False, present=True))),
        ("M13", paths.state / "inventory-equivalence.json",
         lambda: advice.policy(_AUTH),
         lambda: advice.revise(_AUTH, products_adv, {
             "name": "g1", "ids": [1, 2], "hardened": False, "color_delta": 10, "nozzle_min_mm": 0.4, "revision": 0,
         })),
        ("M14", paths.state / "inventory-recalls.json",
         lambda: recalls.view(_AUTH, [], {}),
         lambda: recalls.update(_AUTH, products_rec, {
             "revision": 0, "filament_id": 1, "date": "2026-01-01", "scope": "product", "source": "notice",
         })),
        ("M15", paths.state / "inventory-health.sqlite3",
         lambda: inventory_health.dashboard(None, _AUTH, None),
         lambda: inventory_health.dashboard(None, _AUTH, None)),
        ("M16", paths.state / "languages.xml",
         languages._read_state,
         lambda: languages._write_state("en", set())),
        ("M19", paths.state / "inventory-preferences.sqlite3",
         lambda: inventory_preferences_tab.preferences(None, "u1", _AUTH),
         lambda: inventory_preferences_tab.preferences(None, "u1", _AUTH)),
        ("M20", paths.state / "shopping-list.json",
         lambda: shopping_list.policies(_AUTH),
         lambda: shopping_list.save(_AUTH, {"id": 1, "name": "PLA"}, {"unit": "spools", "target": 2})),
        ("M21", paths.state / f"cost-currency-{_SHA}.json",
         lambda: usage_cost.inventory_currency(_AUTH),
         lambda: usage_cost.inventory_currency(_AUTH, "USD")),
        ("M22", paths.state / "voice.xml",
         voice_state._read,
         lambda: (voice_state._set_aside(), voice_state._write({"speech": True}))),
    ]


@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_g15_stores_allow_reads_and_writes_in_home_and_legacy_split(env, monkeypatch, mode):
    write, paths = env
    write(mode)
    for _code, target, reader, writer in _store_ops(paths, monkeypatch):
        writer()
        assert target.is_file()
        reader()


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_g15_stores_refuse_and_create_nothing_when_mode_blocks(env, monkeypatch, mode, reason):
    write, paths = env
    write(mode)
    for code, target, reader, writer in _store_ops(paths, monkeypatch):
        if mode == dm.ENTERPRISE_PG and code == "C36":     # the layouts are in PostgreSQL there (test_t04_6_c.py)
            continue
        if mode == dm.ENTERPRISE_PG:
            # All g15 stores moved to PostgreSQL and fail closed without database.xml.
            for fn in (reader, writer):
                with pytest.raises((Unreachable, storage.Unanswered, storage.StorageError)):
                    fn()
        else:
            for fn in (reader, writer):
                with pytest.raises(dm.DatastoreRefused) as exc:
                    fn()
                assert exc.value.reason == reason
                assert exc.value.action
                assert code in exc.value.detail
        assert not target.exists()
        assert not target.parent.exists()


@posix_only
def test_g15_sealed_stores_refuse_reads_and_writes_in_home(env, monkeypatch):
    write, paths = env
    write(dm.HOME)
    for code, target, reader, writer in _store_ops(paths, monkeypatch):
        writer()
        dm.seal_path(target).write_text("c1", encoding="utf-8")
        for fn in (reader, writer):
            with pytest.raises(dm.DatastoreRefused) as exc:
                fn()
            assert exc.value.reason == "sealed_source"
            assert exc.value.action
            assert code in exc.value.detail


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_storage_migrate_at_start_logs_refusal_without_crashing_context_startup(env, monkeypatch, caplog, mode, reason):
    write, paths = env
    write(mode)
    monkeypatch.setattr(api_context.config, "load", lambda: dict(config.DEFAULTS))
    monkeypatch.setattr(api_context.modules, "enabled", lambda _cfg: frozenset())
    monkeypatch.setattr(api_context, "configured_client", lambda _cfg, default=None: object())
    monkeypatch.setattr(api_context, "telemetry_registry", lambda _cfg: SimpleNamespace(keys=lambda: ()))

    with caplog.at_level(logging.WARNING, logger="spoolwarden.storage"):
        ctx = api_context.build_context()
        storage.migrate_at_start()

    assert ctx is not None
    assert not (paths.state / "storage.xml").exists()
    if mode == dm.ENTERPRISE_PG:
        # I08 moved to PostgreSQL: missing database.xml fails closed with Unreachable/Unanswered logging.
        assert storage._save_failed is not None and "database.xml" in storage._save_failed
        lines = [r.getMessage() for r in caplog.records if "database.xml" in r.getMessage()]
        assert len(lines) == 1
        assert "..)" not in lines[0]
        with pytest.raises(storage.Unanswered):
            storage.load()
        with pytest.raises(storage.StorageError):
            storage.save(storage.migrate(config.DEFAULTS))
        return
    reason_text = dm.REASONS[reason].rstrip(".")
    assert storage._save_failed == reason_text
    lines = [r.getMessage() for r in caplog.records if reason_text in r.getMessage()]
    assert len(lines) == 1
    assert "..)" not in lines[0]
    assert dm.ACTIONS[reason] in lines[0]
    row = storage.checks_row()
    assert row is not None and row["group"] == "Hub"
    assert reason_text in row["text"] and "..)" not in row["text"]
    assert dm.ACTIONS[reason] in row["fix"]
    rows = list(status.storage_rows())
    assert len(rows) == 1 and rows[0].text == row["text"] and rows[0].fix == row["fix"]
    monkeypatch.setattr(storage, "_save_failed", None)
    row_fresh = storage.checks_row()
    assert row_fresh is not None and reason_text in row_fresh["text"] and dm.ACTIONS[reason] in row_fresh["fix"]
    with pytest.raises(dm.DatastoreRefused):
        storage.load()
    with pytest.raises(dm.DatastoreRefused):
        storage.save(storage.migrate(config.DEFAULTS))


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_g15_public_entry_points_refuse_before_lock_or_state_dir(env, mode, reason):
    write, paths = env
    write(mode)
    calls = [
        ("M12", lambda: firstrun.set_hidden(True)),
        ("M12", firstrun.install_first),
        ("M16", lambda: languages.set_hub_language("en")),
        ("M16", lambda: languages.install_language("en")),
        ("M16", lambda: languages.remove_language("de")),
        ("M22", lambda: voice_state.save({"speech": True}, dict(config.DEFAULTS))),
        ("I06", lambda: inventory_api_clients.change("add", "192.168.1.40", sync=False)),
        ("I08", lambda: storage.set_rename_plan({"renames": [], "spools": []})),
    ]
    for code, fn in calls:
        if mode == dm.ENTERPRISE_PG:
            if code in ("M12", "M22"):
                # firstrun and voice_state catch OSError (Unreachable) and return False without creating state.
                assert fn() is False
            else:
                with pytest.raises((Unreachable, storage.StorageError)):
                    fn()
        else:
            with pytest.raises(dm.DatastoreRefused) as exc:
                fn()
            assert exc.value.reason == reason
            assert code in exc.value.detail
    if mode == dm.ENTERPRISE_PG:
        # conninfo._report_config_missing calls audit_spool.spool_event, which creates state/enterprise/audit-spool
        # before datastore_mode rejects the spool write with E10; firstrun/languages/voice acquire their locks before
        # database.xml is read (Unreachable). No store data file may exist.
        if paths.state.exists():
            allowed = {
                Path("enterprise"),
                Path("enterprise/audit-spool"),
                Path("firstrun.lock"),
                Path("languages.lock"),
                Path("voice.lock"),
            }
            created = {p.relative_to(paths.state) for p in paths.state.rglob("*")}
            assert created <= allowed
    else:
        assert not paths.state.exists()
    assert not paths.etc.exists()


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_firstrun_install_first_refuses_even_when_file_exists(env, mode, reason):
    write, paths = env
    write(dm.HOME)
    assert firstrun.install_first() is True
    assert (paths.state / "firstrun.xml").is_file()
    write(mode)
    if mode == dm.ENTERPRISE_PG:
        # M12 moved to PostgreSQL: missing database.xml is caught as OSError and returns False.
        assert firstrun.install_first() is False
    else:
        with pytest.raises(dm.DatastoreRefused) as exc:
            firstrun.install_first()
        assert exc.value.reason == reason
        assert "M12" in exc.value.detail


@posix_only
@pytest.mark.parametrize("mode,_reason", _REFUSED_MODES)
def test_languages_hub_code_returns_none_without_traceback_under_refusal(env, caplog, mode, _reason):
    write, _paths = env
    write(mode)
    with caplog.at_level(logging.WARNING, logger="spoolwarden.languages"):
        assert languages.hub_code() is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    if mode == dm.ENTERPRISE_PG:
        assert warnings[0].exc_info is not None and issubclass(warnings[0].exc_info[0], Unreachable)
    else:
        assert warnings[0].exc_info is None


@posix_only
@pytest.mark.parametrize("mode,_reason", _REFUSED_MODES)
def test_languages_language_for_returns_en_without_traceback_under_refusal(env, caplog, mode, _reason):
    write, _paths = env
    write(mode)
    req_de = SimpleNamespace(cookies={}, headers={"Accept-Language": "de,en;q=0.9"})
    req_bare = SimpleNamespace(cookies={}, headers={})
    with caplog.at_level(logging.WARNING, logger="spoolwarden.languages"):
        assert languages.language_for(req_de) == "en"
        assert languages.language_for(req_bare) == "en"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    if mode == dm.ENTERPRISE_PG:
        # languages.language_for logs the Unreachable message without a traceback (exc_info=None).
        assert all(w.exc_info is None and "database.xml" in w.getMessage() for w in warnings)
    else:
        assert all(w.exc_info is None for w in warnings)


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_firstrun_load_returns_hidden_without_traceback_under_refusal(env, caplog, mode, reason):
    write, paths = env
    write(mode)

    with caplog.at_level(logging.WARNING, logger="spoolwarden.firstrun"):
        st = firstrun.load()

    assert st == firstrun.FirstRun()
    assert not paths.state.exists()
    if mode == dm.ENTERPRISE_PG:
        # M12 moved to PostgreSQL: conninfo logs alongside firstrun's Unreachable warning.
        firstrun_warnings = [r for r in caplog.records if r.name == "spoolwarden.firstrun"]
        assert len(firstrun_warnings) == 1
        assert firstrun_warnings[0].exc_info is None
        assert "database.xml" in firstrun_warnings[0].getMessage()
    else:
        assert len(caplog.records) == 1
        assert caplog.records[0].exc_info is None
        assert dm.REASONS[reason] in caplog.records[0].getMessage()


@posix_only
def test_i06_read_refuses_sealed_home_and_listener_cache(env):
    write, paths = env
    write(dm.HOME)
    clients = inventory_api_clients.ClientList(
        inventory_api_clients.BIND,
        (inventory_api_clients.Client("192.168.1.40", "HA", "read"),),
    )
    inventory_api_clients.save(clients)
    target = paths.etc / inventory_api_clients.FILE_NAME
    listener_reader = native_inventory_service.clients_from_file(target)
    assert listener_reader() == clients
    dm.seal_path(target).write_text("c1", encoding="utf-8")

    with pytest.raises(dm.DatastoreRefused) as exc:
        inventory_api_clients.read()
    assert exc.value.reason == "sealed_source"
    assert "I06" in exc.value.detail

    with pytest.raises(dm.DatastoreRefused) as listener_exc:
        listener_reader()
    assert listener_exc.value.reason == "sealed_source"
    assert "I06" in listener_exc.value.detail


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_i06_read_refuses_blocked_modes(env, mode, reason):
    write, paths = env
    write(mode)
    if mode == dm.ENTERPRISE_PG:
        # I06 moved to PostgreSQL: the old file still names a client, and read() must not answer with it.
        target = paths.etc / inventory_api_clients.FILE_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(inventory_api_clients.dump(inventory_api_clients.ClientList(
            inventory_api_clients.BIND, (inventory_api_clients.Client("192.168.1.40", "HA", "read"),))))
        with pytest.raises(Unreachable):
            inventory_api_clients.load()
        assert inventory_api_clients.read() == inventory_api_clients.EMPTY
        return
    with pytest.raises(dm.DatastoreRefused) as exc:
        inventory_api_clients.read()
    assert exc.value.reason == reason
    assert "I06" in exc.value.detail


@posix_only
def test_i06_read_allows_unsealed_bootstrap_before_record_exists(env):
    write, paths = env
    assert not dm.record_path().exists()
    assert _api_clients() == inventory_api_clients.EMPTY

    target = paths.etc / inventory_api_clients.FILE_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    clients = inventory_api_clients.ClientList(
        inventory_api_clients.BIND,
        (inventory_api_clients.Client("192.168.1.40", "HA", "read"),),
    )
    target.write_bytes(inventory_api_clients.dump(clients))
    assert _api_clients() == clients
    with pytest.raises(dm.DatastoreRefused) as runtime_exc:
        inventory_api_clients.read()
    assert runtime_exc.value.reason == "record_missing"

    dm.seal_path(target).write_text("c1", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as exc:
        _api_clients()
    assert exc.value.reason == "record_missing"
    assert "I06" in exc.value.detail

    write(dm.HOME)
    with pytest.raises(dm.DatastoreRefused) as sealed_exc:
        _api_clients()
    assert sealed_exc.value.reason == "sealed_source"
    assert "I06" in sealed_exc.value.detail


@posix_only
@pytest.mark.parametrize("mode,reason", [*_REFUSED_MODES, (None, "record_missing")])
def test_i06_warm_credential_cannot_authorize_after_mode_change(env, tmp_path, monkeypatch, mode, reason, inventory_api):
    write, _paths = env
    write(dm.HOME)
    address = "192.168.1.40"
    clients = inventory_api_clients.add(inventory_api_clients.EMPTY, address, "HA")
    inventory_api_clients.save(clients)
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    copy = inventory_api_clients.listener_path()
    copy.write_bytes(inventory_api_clients.dump(clients))
    clock = [100.0]
    monkeypatch.setattr(native_inventory_service, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    reader = native_inventory_service.clients_from_file(copy)
    assert reader() == clients
    monkeypatch.setattr(native_inventory_service.takeover, "read_admission", lambda path: (None, True))
    app = native_inventory_service.create_app(
        tmp_path / "unused.sqlite", legacy_policy=tmp_path / "policy", api_clients=reader)
    if mode is None:
        dm.record_path().unlink()
    else:
        write(mode)
    if mode == dm.ENTERPRISE_PG:
        # I06 moved to PostgreSQL: the warm reader drops the file's list at once, inside SWITCH_TTL too.
        with TestClient(app, client=(address, 4000)) as client:
            for elapsed in (0, native_inventory_service.SWITCH_TTL + 1):
                clock[0] = 100.0 + elapsed
                response = client.get(inventory_api + "info")
                assert response.status_code == 503
                # The client list's own refusal: an admitted client would get a later store's answer instead.
                assert response.json() == {"message": "printer not allowed or inventory not ready"}
                assert str(copy) not in response.text
        with pytest.raises(Unreachable):
            reader()
        return
    with pytest.raises(dm.DatastoreRefused) as exc:
        reader()
    assert exc.value.reason == reason
    assert "I06" in exc.value.detail
    with TestClient(app, client=(address, 4000)) as client:
        for elapsed in (0, native_inventory_service.SWITCH_TTL + 1):
            clock[0] = 100.0 + elapsed
            response = client.get(inventory_api + "info")
            assert response.status_code == 503
            body = response.json()
            assert body["code"] == dm.REFUSAL_CODE
            assert body["reason"] == reason
            assert body["action"] == dm.ACTIONS[reason]
            assert str(copy) not in response.text


@posix_only
@pytest.mark.parametrize("mode,reason", [*_REFUSED_MODES, (dm.HOME, "sealed_source")])
def test_i06_root_prestart_guards_original_before_listener_uses_credential(env, tmp_path, monkeypatch, mode, reason):
    from spoolwarden import hostlayout
    unit = Path(__file__).resolve().parents[2] / "install/systemd" / hostlayout.MOONRAKER_INVENTORY_UNIT
    lines = unit.read_text(encoding="utf-8").splitlines()
    check = next(line for line in lines if line.startswith("ExecStartPre=+") and "check_listener_credential()" in line)
    assert lines.index(check) < next(i for i, line in enumerate(lines) if line.startswith("ExecStart="))
    write, paths = env
    write(dm.HOME)
    original = paths.etc / inventory_api_clients.FILE_NAME
    inventory_api_clients.save(inventory_api_clients.add(inventory_api_clients.EMPTY, "192.168.1.40", "HA"))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path / "credentials"))
    assert not inventory_api_clients.listener_path().exists()
    native_inventory_service.takeover.check_listener_credential()
    if mode == dm.HOME:
        dm.seal_path(original).write_text("c1", encoding="utf-8")
    else:
        write(mode)
    if mode == dm.ENTERPRISE_PG:
        # I06 moved to PostgreSQL: the root check has no file to guard, so the unit loads none and serves none.
        native_inventory_service.takeover.check_listener_credential()
        clients = inventory_api_clients.ClientList(
            inventory_api_clients.BIND, (inventory_api_clients.Client("192.168.1.40", "HA", "read"),))
        assert "LoadCredential" not in native_inventory_service.takeover.dropin_text(None, clients)
        copy = inventory_api_clients.listener_path()
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(inventory_api_clients.dump(clients))
        with pytest.raises(Unreachable):
            native_inventory_service.clients_from_file(copy)()
        return
    with pytest.raises(SystemExit) as exc:
        native_inventory_service.takeover.check_listener_credential()
    assert reason in str(exc.value)
    assert dm.ACTIONS[reason] in str(exc.value)


@posix_only
def test_interleaved_seal_before_atomic_write_leaves_file_intact(env, monkeypatch):
    write, paths = env
    write(dm.HOME)
    products_adv = {1: {"id": 1, "material": "PLA", "name": "A"}, 2: {"id": 2, "material": "PLA", "name": "B"}}
    products_rec = {1: {"id": 1, "material": "PLA", "name": "A", "vendor": {"id": 1, "name": "V"}}}

    advice.revise(_AUTH, products_adv, {
        "name": "g1", "ids": [1, 2], "hardened": False, "color_delta": 10, "nozzle_min_mm": 0.4, "revision": 0,
    })
    recalls.update(_AUTH, products_rec, {
        "revision": 0, "filament_id": 1, "date": "2026-01-01", "scope": "product", "source": "notice",
    })
    shopping_list.save(_AUTH, {"id": 1, "name": "PLA"}, {"unit": "spools", "target": 2})

    cases = [
        ("M13", paths.state / "inventory-equivalence.json", lambda: advice.revise(_AUTH, products_adv, {
            "name": "g2", "ids": [1, 2], "hardened": False, "color_delta": 10, "nozzle_min_mm": 0.4, "revision": 1,
        })),
        ("M14", paths.state / "inventory-recalls.json", lambda: recalls.update(_AUTH, products_rec, {
            "revision": 1, "filament_id": 1, "date": "2026-01-02", "scope": "product", "source": "notice-2",
        })),
        ("M20", paths.state / "shopping-list.json", lambda: shopping_list.save(
            _AUTH, {"id": 1, "name": "PLA"}, {"unit": "spools", "target": 3, "revision": 1},
        )),
    ]

    orig_read_bytes = safe_fs.read_bytes
    for code, target, writer in cases:
        before = target.read_bytes()

        def _seal_after_read(path, _target=target):
            raw = orig_read_bytes(path)
            if path == _target:
                dm.seal_path(_target).write_text("c1", encoding="utf-8")
            return raw

        monkeypatch.setattr(safe_fs, "read_bytes", _seal_after_read)
        with pytest.raises(dm.DatastoreRefused) as exc:
            writer()
        assert exc.value.reason == "sealed_source"
        assert code in exc.value.detail
        assert target.read_bytes() == before
