"""Module-off and availability paths.

- `modules apply` with the module off but configured carries the events to the file store only at the apply that
  turns Enterprise off; a later apply connects to nothing and leaves the file store's ids and chain head alone.
- `config.save` sets a damaged settings file aside, whatever the module-off notice could read.
- A settings read that fails never sends an event to the file store by itself.
- The root helper's Enterprise ops that need no setup code are refused with the module off, before any store opener.
- The kit server starts with the database down and break-glass off (design 10.1).
"""
from __future__ import annotations

import ssl

import pytest
from types import SimpleNamespace

from spoolwarden import __main__ as kit_main
from spoolwarden import apply, config, datastore_mode, enterprise_removal, events, helper as setup_helper, modules
from spoolwarden.cli import context
from spoolwarden.events import sink as events_sink
from spoolwarden.helper import tx as helper_tx
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store import cluster, event_import, trail_word
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.apply import executor as apply_executor, systemd_units as apply_systemd_units

DB_DROPIN = apply_systemd_units.ENTERPRISE_DB_DROPIN.format(unit="filament-kit.service")


@pytest.fixture(autouse=True)
def dirs(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    return tmp_path


def _database_xml() -> None:
    f = config.paths().etc / "enterprise" / "database.xml"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('<enterprise-database version="1">\n  <server mode="local" cluster="spoolwarden" major="18" '
                 'socket_dir="/nonexistent/spoolwarden-db" port="5999" dbname="spoolwarden"/>\n'
                 "</enterprise-database>\n", encoding="utf-8")


def _exec(tmp_path):
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    ex = apply._Exec(lambda cmd: None, tmp_path, root)
    ex.dry = False
    return ex


# ---------------------------------------------------------------------------
# modules apply with the module off but configured
# ---------------------------------------------------------------------------


def test_only_the_apply_that_turns_enterprise_off_carries_the_events(dirs, monkeypatch):
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
    _database_xml()
    monkeypatch.setattr(cluster, "cluster_info", lambda **kw: None)
    carried: list[int] = []
    monkeypatch.setattr(cluster, "carry_events_to_files", lambda **kw: carried.append(1) or 0)
    ex = _exec(dirs)
    dropin = ex.root / DB_DROPIN.lstrip("/")
    dropin.parent.mkdir(parents=True)
    dropin.write_text("[Service]\n", encoding="utf-8")          # what the apply that had Enterprise on wrote
    assert "enterprise_db" in {a.kind for a in apply.plan(config.load())}
    apply_executor._enterprise_db(ex, "off")
    assert carried == [1] and not dropin.exists()
    apply_executor._enterprise_db(ex, "off")
    apply_executor._enterprise_db(ex, "off")
    assert carried == [1]


def test_a_later_apply_leaves_the_file_stores_ids_and_chain_head_alone(dirs, monkeypatch):
    """Before: every apply connected to the (stopped) database, added 10,000 to the event id and wrote a stale
    chain-head.xml."""
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
    _database_xml()
    monkeypatch.setattr(cluster, "cluster_info", lambda **kw: None)
    events.EventStore().write("hub.started", {"type": "hub"}, {"type": "hub"})
    before = events.EventStore().last_id()
    ex = _exec(dirs)
    for _ in range(2):
        apply_executor._enterprise_db(ex, "off")
    assert events.EventStore().last_id() == before
    assert not list((dirs / "state").rglob("chain-head.xml"))


# ---------------------------------------------------------------------------
# config.save and a damaged settings file
# ---------------------------------------------------------------------------


def test_save_sets_a_damaged_settings_file_aside(dirs):
    """Before: the module-off notice read the settings outside any try, so the save raised ValueError and never
    reached the set-aside."""
    xf = config._xml_file()
    xf.write_bytes(b"<config><broken")
    config.save({"placement": {"box_count": 3}})
    assert xf.with_name("config.xml.unreadable").read_bytes() == b"<config><broken"
    assert config.load()["placement"]["box_count"] == 3


# ---------------------------------------------------------------------------
# events: a settings read that fails
# ---------------------------------------------------------------------------


def test_a_settings_read_that_fails_keeps_the_events_in_the_store_last_used(dirs, monkeypatch):
    """Before: any error reading the settings sent the event to the file store, outside the audit chain."""
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(events_sink, "_USE_PG_LAST", [])
    assert events._use_pg() is True

    def broken():
        raise OSError(24, "Too many open files")
    monkeypatch.setattr(config, "load", broken)
    assert events._use_pg() is True
    assert isinstance(events.store(), events.PgEventStore)


def test_a_process_that_never_read_the_settings_refuses_rather_than_guess(dirs, monkeypatch):
    def broken():
        raise OSError(24, "Too many open files")
    monkeypatch.setattr(config, "load", broken)
    monkeypatch.setattr(events_sink, "_USE_PG_LAST", [])
    _database_xml()
    with pytest.raises(events.EventError):
        events._use_pg()
    (config.paths().etc / "enterprise" / "database.xml").unlink()
    with pytest.raises(events.EventStoreUnknown):             # the record says LEGACY_SPLIT: never the file store
        events._use_pg()
    monkeypatch.setattr(datastore_mode, "read_mode", lambda: datastore_mode.ModeState(datastore_mode.HOME))
    assert events._use_pg() is False                          # the base install: the file store, as always


# ---------------------------------------------------------------------------
# the helper's Enterprise ops without the code
# ---------------------------------------------------------------------------


BASE_NO_CODE = ("trust_status", "backup_last")
ENTERPRISE_NO_CODE = [op for op in setup_helper.NO_CODE_OPS if op not in BASE_NO_CODE]


@pytest.mark.parametrize("op", ENTERPRISE_NO_CODE)
def test_enterprise_ops_without_the_code_are_refused_with_the_module_off(op, dirs, monkeypatch):
    """Before: enterprise_scim_op, enterprise_approver_check, enterprise_sso_status and enterprise_change_password had
    no module-off gate and went to the store (`_pg_get_toggles`, the helper's store) on a base install; the others
    had a gate of their own each. Now one gate in front of every one of them."""
    from spoolwarden.enterprise import store
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
    _database_xml()                                           # configured once, now off
    opened: list[str] = []

    def record(*a, **k):
        opened.append(op)
        raise StoreUnavailable("opened", reason="test")
    monkeypatch.setattr(helper_tx, "_pg_get_toggles", record)
    monkeypatch.setattr(helper_tx, "_store", record)
    monkeypatch.setattr(store, "get", record)
    reply = setup_helper.handle({"op": op, "client": "loopback"})
    assert reply["ok"] is False and reply["status"] == 409 and reply["error"] == "the Enterprise Feature is off", reply
    assert opened == []
    from spoolwarden.enterprise.store import audit_spool
    assert not any(audit_spool.spool_dir(s).exists() for s in ("root", "service"))


def test_the_base_installs_no_code_ops_still_answer_with_the_module_off(dirs):
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
    assert setup_helper.BASE_NO_CODE_OPS == BASE_NO_CODE
    for op in BASE_NO_CODE:
        reply = setup_helper.handle({"op": op, "client": "loopback"})
        assert reply["status"] != 409, (op, reply)


# ---------------------------------------------------------------------------
# the kit server starts with the database down
# ---------------------------------------------------------------------------


def _down(*a, **k):
    raise StoreUnavailable("the Enterprise database is unreachable", reason="unreachable")


def test_the_kit_server_starts_with_the_database_down(dirs, monkeypatch):
    """Before: serve_options let StoreUnavailable from get_toggles out, so main() stopped and the base functions with
    it."""
    from spoolwarden.enterprise.auth.signin import factor_dispatch as signin_fd
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(policy, "get_toggles", _down)
    spooled: list[tuple[bool, str]] = []
    monkeypatch.setattr(signin_fd, "_spool_store_state", lambda down, reason: spooled.append((down, reason)))
    monkeypatch.setitem(signin_fd._STORE_STATE, "down", False)
    etc = config.paths().etc
    opts = kit_main.serve_options(config.load(), etc)
    assert "ssl_cert_reqs" not in opts and opts["port"] == config.load()["port"]
    assert spooled == [(True, "unreachable")]                 # one enterprise.db_state event for this process


def test_with_the_database_down_client_certificates_stay_required_where_they_could_be_on(dirs, monkeypatch):
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(policy, "get_toggles", _down)
    etc = config.paths().etc
    (etc / "enterprise").mkdir(parents=True, exist_ok=True)
    (etc / "enterprise" / "mtls_ca.pem").write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    opts = kit_main.serve_options(config.load(), etc)
    assert opts["ssl_cert_reqs"] == ssl.CERT_REQUIRED
    assert opts["ssl_ca_certs"] == str(etc / "enterprise" / "mtls_ca.pem")


def test_the_kit_server_starts_against_a_real_store_that_cannot_be_reached(dirs, monkeypatch):
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.auth.signin import factor_dispatch as signin_fd
    store.reset_for_tests()
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    _database_xml()
    monkeypatch.setattr(signin_fd, "_spool_store_state", lambda down, reason: None)
    try:
        opts = kit_main.serve_options(config.load(), config.paths().etc)
    finally:
        store.reset_for_tests()
    assert "ssl_cert_reqs" not in opts


@pytest.fixture
def stopped_switch_on(dirs, monkeypatch):
    """A switch on, saved as on, that stops at a break in the event history before any unit got the database."""
    monkeypatch.setattr(trail_word, "_path", lambda: dirs / "authority" / trail_word.WORD_FILE)
    monkeypatch.setattr(cluster, "read_database_config", lambda: None)
    monkeypatch.setattr(cluster, "provision_local_cluster", lambda **kw: (SimpleNamespace(major=18), False))
    monkeypatch.setattr(apply_executor, "_ensure_service_spool_parent", lambda: None)

    def stop(**kw):
        raise event_import.SwitchOnStopped("the list")

    monkeypatch.setattr(cluster, "migrate_and_import_events", stop)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    with pytest.raises(apply.ApplyError, match="the list"):
        apply_executor._enterprise_db(_exec(dirs), "on")


def _enterprise_saved_on() -> bool:
    return "enterprise" in modules.enabled(config.load())


def test_a_switch_on_stopped_at_a_break_is_saved_as_off_again(stopped_switch_on):
    assert not _enterprise_saved_on()


@pytest.mark.parametrize("word", ["", "0A1B2-C3D4E"], ids=["no-word", "word"])
def test_only_an_apply_with_the_word_takes_the_stopped_switch_on_up_again(stopped_switch_on, monkeypatch, word):
    planned = []

    def plan():
        planned.append(_enterprise_saved_on())
        raise apply.ApplyError("the test ends here")

    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(enterprise_removal, "settle", lambda: "")
    monkeypatch.setattr(context, "_plan_after_migration", plan)
    if word:
        trail_word.give(word, "owner")
    assert context._run_apply(pairing=False) == 1
    assert planned == [bool(word)]
