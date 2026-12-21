"""T04-3 (AT04-3): in ENTERPRISE_PG the printer listener, the library actions and web_state run from PostgreSQL.

The listener's client list (I06) is read from the database; its drop-in names a policy generation instead of a
credential file; `/api/ready` answers 503 `listener_pending` until the listener reports that generation; a Moonraker
usage report on the printer listener is billed once with its receipt. HOME and LEGACY_SPLIT keep their plans (the SHA test in
test_datastore_bound_apply.py) and their drop-in."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fakes.hub_settings import NATIVE, hub_modules
from spoolwarden import config, datastore_mode as dm, inventory_api_clients as clients_mod, library, moved_store
from spoolwarden import moonraker_takeover as takeover, readiness
from spoolwarden import apply
from spoolwarden.apply import executor
from spoolwarden.apply.plan import ENTERPRISE_PG_SKIPS, LISTENER_SOURCE, Action, bound_actions
from spoolwarden.cli import context
from test_w01_t03_4 import pg  # noqa: F401  (fixture: the PostgreSQL inventory provider)

PRINTER = "192.168.1.30"        # a registered Klipper printer the policy admits
TOOL = "192.168.1.40"           # a tool on the D12 client list
POLICY = {"bind": "0.0.0.0", "clients": [PRINTER]}    # the printer policy in the settings (native_moonraker)
GEN_OLD = "a" * 32              # a policy generation the running listener still serves
GEN_NEW = "b" * 32              # the generation a new drop-in asks for


def _list(role: str = "read") -> clients_mod.ClientList:
    """A client list with the one tool, in `role`."""
    return clients_mod.ClientList(clients_mod.BIND, (clients_mod.Client(TOOL, "Home Assistant", role),))


def _cfg(*on: str, printer: bool = True) -> dict:
    """The settings of a native Hub with the modules `on` (and server), the printer policy when `printer`."""
    extra = {"native_moonraker": POLICY} if printer else {}
    return config._merge(config.DEFAULTS, {**NATIVE, **extra, "modules": hub_modules({"server", *on}),
                                           "web": {"lan": ["192.168.1.0/24"]}})


@pytest.fixture
def mode(tmp_path, monkeypatch):
    """Sets the mode every reader sees; ENTERPRISE_PG first. The file client list must never be read in it."""
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", "/var/lib/spoolwarden-inventory/inventory.db")
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))

    def set_mode(name):
        monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(name))
    set_mode(dm.ENTERPRISE_PG)
    monkeypatch.setattr(clients_mod, "read_for_install", Mock(side_effect=AssertionError("read the retired client file")))
    return set_mode


def _dropin(actions) -> str:
    return next(a.arg[1] for a in actions if a.kind == "install_file" and a.arg[0] == takeover.DROPIN)


def test_the_listener_is_planned_from_the_database_list_without_a_credential(mode, monkeypatch):
    load = Mock(return_value=_list())
    monkeypatch.setattr(clients_mod, "load", load)
    actions = apply.plan(_cfg())
    load.assert_called_once_with()
    dropin = _dropin(actions)
    assert "LoadCredential" not in dropin
    assert f"IPAddressAllow={PRINTER}/32 {TOOL}/32\n" in dropin
    assert takeover.GENERATION_LINE.fullmatch(dropin.splitlines()[-1])
    # The listener is installed, started and armed: no longer skipped in ENTERPRISE_PG.
    assert actions.index(LISTENER_SOURCE) < actions.index(Action("install_unit", takeover.UNIT))
    assert Action("enable", takeover.UNIT) in actions
    assert Action("wait_http", takeover.URL + takeover.READY) in actions
    assert any(a.kind == "install_file" and a.arg[0] == str(takeover.POLICY) and '"armed": true' in a.arg[1]
               for a in actions)


def test_a_changed_policy_gives_a_new_generation_and_the_same_one_stays(mode, monkeypatch):
    def generation(listed, cfg):
        monkeypatch.setattr(clients_mod, "load", lambda: listed)
        return takeover.GENERATION_LINE.fullmatch(_dropin(apply.plan(cfg)).splitlines()[-1])[1]

    first = generation(_list(), _cfg())
    assert generation(_list(), _cfg()) == first
    assert generation(_list("read-write"), _cfg()) != first     # a role change: the listener must restart with it
    moved = _cfg()
    moved["native_moonraker"] = {"bind": "0.0.0.0", "clients": ["192.168.1.31"]}
    assert generation(_list(), moved) != first                # a printer change


@pytest.mark.parametrize("error", [OSError("the database did not answer"), clients_mod.ClientsError("broken")])
def test_a_list_the_database_cannot_give_stops_the_plan(mode, monkeypatch, error):
    monkeypatch.setattr(clients_mod, "load", Mock(side_effect=error))
    with pytest.raises(type(error)):
        apply.plan(_cfg())          # never planned as "no client": that would switch the listener off


def test_no_listener_removes_the_drop_in_so_readiness_waits_for_nothing(mode, monkeypatch):
    monkeypatch.setattr(clients_mod, "load", lambda: clients_mod.EMPTY)
    actions = apply.plan(_cfg(printer=False))
    at = actions.index(LISTENER_SOURCE)
    assert actions[at:at + 3] == [LISTENER_SOURCE, Action("disable", takeover.UNIT),
                                  Action("remove_file", takeover.DROPIN)]


def test_a_plan_made_from_files_keeps_the_listener_untouched_in_enterprise_pg():
    listener = [Action("install_unit", takeover.UNIT),
                Action("install_file", (takeover.DROPIN, "[Service]\nLoadCredential=x:/etc/y\n", "0644", "root:root")),
                Action("enable", takeover.UNIT), Action("wait_http", takeover.URL + takeover.READY)]
    others = [Action("datastore_record"), Action("library_fetch"), Action("web_state")]
    assert bound_actions(others + listener) == others       # stale: planned before the cutover
    assert bound_actions([LISTENER_SOURCE, *others, *listener]) == [LISTENER_SOURCE, *others, *listener]


def test_the_skip_table_keeps_only_actions_without_a_postgresql_path():
    # `ensure_fields` (T03-5): the inventory service adds its own fields at its start, after an update's window
    assert set(ENTERPRISE_PG_SKIPS) == {"native_init", "native_meta_init", "ensure_fields",
                                        "import_from_files"}


def test_home_keeps_the_credential_drop_in(mode, monkeypatch):
    mode(dm.HOME)       # control: the file modes are unchanged
    text = takeover.dropin_text(takeover.Policy.parse(POLICY), _list())
    assert f"LoadCredential={clients_mod.CREDENTIAL}:{clients_mod.path()}\n" in text
    assert takeover.GENERATION_ENV not in text


@pytest.mark.parametrize(("source", "fetch"), [("none", True), ("updated", False)])
def test_the_library_is_read_from_the_database(mode, monkeypatch, source, fetch):
    monkeypatch.setattr(clients_mod, "load", lambda: clients_mod.EMPTY)
    monkeypatch.setattr(library, "load", Mock(return_value=SimpleNamespace(source=source)))
    actions = apply.plan(_cfg("library", printer=False))
    assert (Action("library_fetch") in actions) == fetch


def test_a_library_the_database_cannot_give_stops_the_plan(mode, monkeypatch):
    monkeypatch.setattr(clients_mod, "load", lambda: clients_mod.EMPTY)
    monkeypatch.setattr(library, "load", Mock(side_effect=OSError("the database did not answer")))
    with pytest.raises(OSError):
        apply.plan(_cfg("library", printer=False))


def test_web_state_is_planned_in_enterprise_pg(mode, monkeypatch):
    monkeypatch.setattr(clients_mod, "load", lambda: clients_mod.EMPTY)
    cfg = _cfg("web", printer=False)
    cfg["web"]["public_url"] = "https://hub.example.test"
    assert Action("web_state") in apply.plan(cfg)


# ---------- the listener's readiness and the Hub's /api/ready ----------

def test_the_listener_reports_the_generation_it_was_started_with(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from spoolwarden import inventory_meta, native_inventory_service as nis
    from spoolwarden.inventory_database import create_empty

    store = tmp_path / "inventory.db"
    create_empty(store)
    inventory_meta.create(tmp_path / inventory_meta.PATH.name)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({**POLICY, "armed": True}), encoding="utf-8")
    monkeypatch.setenv(takeover.GENERATION_ENV, GEN_NEW)
    for generation, expected in ((takeover.started_generation(), {"name": takeover.NAME, "generation": GEN_NEW}),
                                 ("", {"name": takeover.NAME})):      # control: a file-mode start names none
        app = nis.create_app(store, legacy_policy=policy, generation=generation)
        with TestClient(app, client=("127.0.0.1", 5000)) as local:
            assert local.get(takeover.READY).json() == expected


def test_a_generation_that_is_not_hex_is_not_reported(monkeypatch):
    monkeypatch.setenv(takeover.GENERATION_ENV, "not-a-generation")
    assert takeover.started_generation() == ""


@pytest.fixture
def bound_ready(tmp_path, monkeypatch):
    """/api/ready in ENTERPRISE_PG with a reachable database and inventory; the listener's drop-in at a test path."""
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.ENTERPRISE_PG))
    monkeypatch.setattr(readiness, "_cache", None)
    monkeypatch.setattr(readiness, "_probe_database", lambda: {"ready": True, "mode": dm.ENTERPRISE_PG})
    monkeypatch.setattr(readiness, "_probe_inventory", lambda: None)    # the inventory answers (T03-7's tests probe it)
    dropin = tmp_path / "50-printers.conf"
    monkeypatch.setattr(takeover, "DROPIN", str(dropin))
    return dropin


def test_ready_is_listener_pending_until_the_new_generation_is_reported(bound_ready, monkeypatch):
    bound_ready.write_text(f"[Service]\nIPAddressAllow=localhost\nEnvironment={takeover.GENERATION_ENV}={GEN_NEW}\n",
                           encoding="utf-8")
    reported = iter([GEN_OLD, None, GEN_NEW])     # the old start, the restart, the new start
    monkeypatch.setattr(takeover, "reported_generation", lambda: next(reported))
    pending = {"ready": False, "mode": dm.ENTERPRISE_PG, "reason": "listener_pending",
               "action": readiness.LISTENER_ACTION}
    assert readiness.probe() == pending
    assert readiness.probe() == pending
    assert readiness.probe() == {"ready": True, "mode": dm.ENTERPRISE_PG}


def test_ready_without_a_listener_does_not_ask_it(bound_ready, monkeypatch):
    asked = Mock(side_effect=AssertionError("asked a listener that is off"))
    monkeypatch.setattr(takeover, "reported_generation", asked)
    assert readiness.probe() == {"ready": True, "mode": dm.ENTERPRISE_PG}       # no drop-in
    bound_ready.write_text("[Service]\nIPAddressAllow=localhost\n", encoding="utf-8")
    assert readiness.probe() == {"ready": True, "mode": dm.ENTERPRISE_PG}       # a drop-in without a generation


def test_an_unreadable_drop_in_is_pending(bound_ready, monkeypatch):
    bound_ready.mkdir()     # reading it fails with an OSError other than "not there"
    monkeypatch.setattr(takeover, "reported_generation", lambda: GEN_NEW)
    assert readiness.probe()["reason"] == "listener_pending"


def test_a_database_failure_keeps_its_own_reason(bound_ready, monkeypatch):
    bound_ready.write_text(f"Environment={takeover.GENERATION_ENV}={GEN_NEW}\n", encoding="utf-8")
    monkeypatch.setattr(readiness, "_probe_database", lambda: {"ready": False, "mode": dm.ENTERPRISE_PG,
                                                               "reason": "database_unreachable", "action": "x"})
    monkeypatch.setattr(takeover, "reported_generation", Mock(side_effect=AssertionError("asked the listener")))
    assert readiness.probe()["reason"] == "database_unreachable"


def test_the_ready_route_answers_503_listener_pending(bound_ready, monkeypatch):
    from starlette.testclient import TestClient

    from spoolwarden import api

    bound_ready.write_text(f"Environment={takeover.GENERATION_ENV}={GEN_NEW}\n", encoding="utf-8")
    monkeypatch.setattr(takeover, "reported_generation", lambda: GEN_OLD)
    monkeypatch.setattr(config, "load", config.load_bootstrap)    # the app is built here without a database
    response = TestClient(api.create_app(sm=object())).get("/api/ready", follow_redirects=False)
    assert response.status_code == 503 and response.json()["reason"] == "listener_pending"
    assert response.headers["cache-control"] == "no-store"


# ---------- Moonraker usage through the printer listener: billed once, with its receipt (PostgreSQL) ----------

LISTENER_PRINTER = "192.168.50.18"      # the printer that reports usage in the receipt tests
SPOOL = "/api/v1/spool"                 # the route Moonraker itself calls


@pytest.fixture
def printer_listener(pg, tmp_path, monkeypatch):
    """The printer listener on the PostgreSQL inventory (spool 1, 100 g, of a filament with density and diameter)."""
    from starlette.testclient import TestClient

    from spoolwarden import native_inventory_service as nis
    from spoolwarden.inventory_database import NativeInventory

    with pg.open() as repo:
        inventory = NativeInventory(repo)
        inventory.create_filament({"name": "PLA", "weight": 1000, "density": 1.24, "diameter": 1.75})
        inventory.create_spool({"filament_id": 1, "remaining_weight": 100})
    monkeypatch.setattr(nis, "_installation", lambda: "cutover-test")
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"bind": "0.0.0.0", "clients": [LISTENER_PRINTER], "armed": True}), encoding="utf-8")
    app = nis.create_app(tmp_path / "inventory.db", legacy_policy=policy, provider=pg,
                         api_clients=lambda: clients_mod.EMPTY)
    with TestClient(app, base_url=f"http://print-hub.home.arpa:{takeover.PORT}", client=(LISTENER_PRINTER, 4000)) as printer:
        yield printer


def _receipts(pg_role_conn) -> list:
    return pg_role_conn("postgres", autocommit=True).execute(
        "SELECT producer, operation_kind, result_id FROM inventory.receipt ORDER BY created_at").fetchall()


def _left(printer) -> float:
    return printer.get(f"{SPOOL}/1").json()["remaining_weight"]


def test_a_moonraker_report_is_billed_once_with_its_receipt(printer_listener, pg_role_conn):
    assert printer_listener.put(f"{SPOOL}/1/use", json={"use_length": 1000}).json() == {"id": 1}
    once = _left(printer_listener)
    assert 96.9 < once < 97.1       # 1000 mm of 1.75 mm PLA at 1.24 g/cm3 is about 2.98 g
    assert _receipts(pg_role_conn) == [(f"moonraker:{LISTENER_PRINTER}", "use", "1")]
    printer_listener.put(f"{SPOOL}/1/use", json={"use_length": 1000})
    assert len(_receipts(pg_role_conn)) == 2 and _left(printer_listener) < once     # a second report is a second use


def test_a_refused_report_leaves_no_receipt_and_a_resent_key_bills_once(printer_listener, pg_role_conn):
    assert printer_listener.put(f"{SPOOL}/99/use", json={"use_length": 10}).status_code == 404
    assert _receipts(pg_role_conn) == []
    for _ in range(2):
        assert printer_listener.put(f"{SPOOL}/1/use", json={"use_length": 1000},
                                    headers={"Idempotency-Key": "report-1"}).status_code == 200
    assert len(_receipts(pg_role_conn)) == 1 and 96.9 < _left(printer_listener) < 97.1


# ---------- web_state in ENTERPRISE_PG ----------

@pytest.mark.skipif(os.name != "posix", reason="the web unit's user and folders are Linux only")
def test_web_state_runs_from_the_database_without_touching_store_files(tmp_path, monkeypatch):
    import pwd

    from spoolwarden import web_access

    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))     # the new name is read first
    monkeypatch.setenv("SPOOLWARDEN_WEB_STATE", str(tmp_path / "web"))
    monkeypatch.setattr(moved_store, "in_database", lambda code: code == "C17")
    me = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
    monkeypatch.setattr(pwd, "getpwnam", lambda user: me)
    calls = []
    for name in ("shared_files", "mark_web_device", "pair", "grant"):
        monkeypatch.setattr(web_access, name, lambda *a, _n=name, **k: calls.append(_n))
    for name in ("guard_migration", "migrate"):
        monkeypatch.setattr(web_access, name, Mock(side_effect=AssertionError(f"{name} touched a store file")))
    ex = SimpleNamespace(dry=False, ok=Mock(), cmd=Mock())
    executor._web_state(ex)
    assert calls == ["shared_files", "mark_web_device", "pair", "grant"]
    ex.ok.assert_not_called()       # the web unit is not stopped: nothing is copied
    assert (tmp_path / "web").stat().st_mode & 0o777 == 0o750


@pytest.mark.skipif(os.name != "posix", reason="the web unit's user and folders are Linux only")
def test_web_state_stops_when_the_database_does_not_answer(tmp_path, monkeypatch):
    import pwd

    from spoolwarden import web_access

    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))     # the new name is read first
    monkeypatch.setenv("SPOOLWARDEN_WEB_STATE", str(tmp_path / "web"))
    monkeypatch.setattr(moved_store, "in_database", lambda code: code == "C17")
    monkeypatch.setattr(pwd, "getpwnam", lambda user: SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()))
    monkeypatch.setattr(web_access, "shared_files", lambda *a: None)
    monkeypatch.setattr(web_access, "mark_web_device", Mock(side_effect=OSError("the database did not answer")))
    grant = Mock()
    monkeypatch.setattr(web_access, "grant", grant)
    with pytest.raises(OSError):
        executor._web_state(SimpleNamespace(dry=False, ok=Mock(), cmd=Mock()))
    grant.assert_not_called()


# ---------- the Label Reader key step (S08) ----------

@pytest.fixture
def key_step(tmp_path, monkeypatch):
    """The key step with its file at a test path; no file store may be guarded unless the case allows it."""
    key = tmp_path / "anthropic_key"
    guard = Mock()
    monkeypatch.setattr(dm, "guard_store", guard)
    owned = []
    monkeypatch.setattr(executor, "_own_by_table", lambda ex, path: owned.append(path))
    asked = Mock(return_value="sk-test")
    monkeypatch.setattr(executor.secret_input, "ask", asked)
    write = Mock()
    monkeypatch.setattr("spoolwarden.cli.write_key", write)
    return SimpleNamespace(key=key, guard=guard, owned=owned, asked=asked, write=write)


def test_the_key_step_leaves_the_file_alone_when_the_key_is_a_row(key_step, monkeypatch):
    monkeypatch.setattr(context, "_key_in_database", lambda: True)
    key_step.key.write_text("old", encoding="utf-8")        # a leftover file: never stat-ed, guarded or owned
    stat = Mock(side_effect=AssertionError("looked at the key file"))
    monkeypatch.setattr(Path, "stat", stat)
    executor._ask_label_reader_key(key_step.key)
    executor._own_label_reader_key(None, key_step.key)
    key_step.guard.assert_not_called()
    key_step.asked.assert_not_called()
    key_step.write.assert_not_called()
    assert key_step.owned == []


def test_the_key_step_still_guards_asks_and_owns_the_file_in_the_file_modes(key_step, monkeypatch):
    monkeypatch.setattr(context, "_key_in_database", lambda: False)     # control: HOME and LEGACY_SPLIT as before
    executor._ask_label_reader_key(key_step.key)
    key_step.write.assert_called_once_with("sk-test")
    key_step.key.write_text("sk-test", encoding="utf-8")
    executor._own_label_reader_key(None, key_step.key)
    key_step.guard.assert_called_with("S08", key_step.key)
    assert key_step.owned == [key_step.key]
