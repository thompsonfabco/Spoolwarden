"""Enterprise switched on: until the record follows, the database is refused and the Hub says why, without an alarm."""
import os
import time
from types import SimpleNamespace

import pytest
from test_setup_page import CODE, H, client, env, helper, make, manager, post  # noqa: F401

from spoolwarden import config, datastore_mode as dm, event_sink
from spoolwarden.apply import executor, systemd_units
from spoolwarden.cli import context
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import audit_spool, cluster, conversion_recovery
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.health import probes
from spoolwarden.events import sink
from spoolwarden.setup_page import auth_gate, proxy

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub has no record and no switch")  # Linux only

MARK = dm.SWITCH_ON_MARK    # the file name beside the record


@pytest.fixture(autouse=True)
def no_mark():
    """The record's folder may be shared with a test before this one."""
    dm.clear_switch_on()
    yield
    dm.clear_switch_on()


def _own_server():
    """An own PostgreSQL server is set up: database.xml is there before Enterprise is on."""
    path = config.paths().etc / "enterprise" / "database.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('<database mode="remote"/>', encoding="utf-8")


def _reason() -> str:
    with pytest.raises(dm.DatastoreRefused) as refused:
        dm.guard_store(dm.GUARD_GENERIC, backend="postgresql")    # refused with and without the mark
    return refused.value.reason


def test_a_running_switch_on_is_named_and_still_refused(env):  # noqa: F811
    assert _reason() == "recovery_required"
    dm.mark_switch_on()
    assert _reason() == "enterprise_starting"
    dm.clear_switch_on()
    assert _reason() == "recovery_required"


def _boot(monkeypatch, tmp_path):
    boot = tmp_path / "boot_id"    # stands for the running boot's id
    boot.write_text("first", encoding="ascii")
    monkeypatch.setattr(dm, "_BOOT_ID", boot)
    return boot


def test_a_mark_from_before_a_reset_or_that_no_job_took_is_unfinished(env, monkeypatch, tmp_path):  # noqa: F811
    boot = _boot(monkeypatch, tmp_path)
    dm.mark_switch_on()
    boot.write_text("second", encoding="ascii")
    assert _reason() == "enterprise_unfinished"
    dm.mark_switch_on()
    old = time.time() - dm.SWITCH_ON_SECONDS - 5
    os.utime(dm.record_path().with_name(MARK), (old, old))
    assert _reason() == "enterprise_unfinished"
    assert "modules apply" in dm.db_unavailable_text("banner")


def test_a_run_is_told_apart_from_a_dead_one_by_its_lock(env, monkeypatch, tmp_path):  # noqa: F811
    boot = _boot(monkeypatch, tmp_path)
    assert dm.claim_switch_on(True)
    boot.write_text("second", encoding="ascii")    # the lock alone tells: a long run is never taken for a dead one
    assert dm.switching_on()
    dm.end_switch_on(True)
    assert dm.switch_on_refusal() is None
    dm.record_path().with_name(MARK).write_text("second running", encoding="ascii")    # as a killed run leaves it
    assert _reason() == "enterprise_unfinished"


@pytest.mark.datastore_legacy_split
def test_a_record_that_has_changed_says_the_switch_not_the_outage(env):  # noqa: F811
    assert dm.db_unavailable_text("banner") == "banner"
    dm.mark_switch_on()
    assert dm.db_unavailable_text("banner") == dm.REASONS["enterprise_starting"]
    assert auth_gate.db_unavailable_body()["reason"] == "enterprise_starting"
    assert auth_gate._db_unavailable_banner() == dm.REASONS["enterprise_starting"]


@pytest.mark.parametrize("saved", [True, False])
def test_an_apply_that_fails_before_its_database_step_ends_the_mark(env, monkeypatch, saved):  # noqa: F811
    cfg = config.load()
    cfg["modules"]["enterprise"] = saved
    config.save(cfg)
    dm.mark_switch_on()

    def stops(**kw):
        assert dm.switching_on()
        return 1

    monkeypatch.setattr(context, "_apply_saved", stops)
    assert context._run_apply.__wrapped__(pairing=False) == 1
    left = dm.switch_on_refusal()
    assert (left.reason if left else None) == ("enterprise_unfinished" if saved else None)


def test_an_empty_database_has_no_schema_number(env, monkeypatch):  # noqa: F811
    _own_server()

    class Empty:
        def health(self):
            return {"reason": "schema_incompatible", "schema_incompatible": {"actual": None}}

    monkeypatch.setattr(store, "get", lambda *a, **k: Empty())
    snap = probes._collect_health_snapshot()
    assert snap["schema_new"] is None and snap["schema_old"] is None
    assert snap["store_refusal"]["reason"] == "enterprise_unfinished"


def test_an_apply_without_enterprise_leaves_the_spool_folder(env, monkeypatch, tmp_path):  # noqa: F811
    parent = audit_spool.spool_dir("service").parent    # the folder the first switch on keeps its event under
    assert not parent.exists()
    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)
    executor.finish({"modules": {}}, run=lambda cmd: None, pairing=False, root=tmp_path / "root")
    assert parent.is_dir()


def test_a_resume_starts_the_hubs_own_database(env, monkeypatch):  # noqa: F811
    started: list[int] = []    # the major of each cluster started
    monkeypatch.setattr(cluster, "read_database_config", lambda: {"mode": "local"})
    monkeypatch.setattr(cluster, "cluster_info", lambda: SimpleNamespace(running=False, major=17))
    monkeypatch.setattr(cluster, "start_cluster", lambda *, major: started.append(major))
    conversion_recovery._start_own_database()
    monkeypatch.setattr(cluster, "read_database_config", lambda: {"mode": "remote"})
    conversion_recovery._start_own_database()
    assert started == [17]


def test_the_event_of_the_window_waits_in_the_spool(env, monkeypatch):  # noqa: F811
    _own_server()
    spooled: list[str] = []     # the event kinds handed to the spool
    monkeypatch.setattr(audit_spool, "spool_event", lambda **kw: spooled.append(kw["kind"]))
    event = {"at": "2026-12-24T12:00:00Z", "kind": "settings.changed", "severity": "info", "data": {},
             "subject": {"type": "hub", "id": "settings", "name": ""}, "actor": {"type": "page", "id": "", "name": ""}}
    dm.mark_switch_on()
    with pytest.raises(StoreUnavailable):
        sink.PgEventStore()._pg_commit(event)
    assert spooled == ["settings.changed"]


def test_the_page_switch_answers_and_the_page_says_what_runs(env, helper, manager, monkeypatch):  # noqa: F811
    _own_server()
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())    # as the served page stores its events
    executor._keep_service_spool_parent()    # what the install's own apply left: the page's sandbox cannot make it
    hub = client(make(env, helper, manager))
    reply = post(hub, "modules", {"name": "enterprise", "on": True})
    assert reply.status_code == 200, reply.text
    assert list(audit_spool.spool_dir("service").glob("*.xml")), "the change's event waits in the spool"
    page = hub.get("/setup")
    assert page.status_code == 503
    assert dm.REASONS["enterprise_starting"] in page.text
    assert dm.REASONS["recovery_required"] not in page.text and "reset-password" not in page.text
    dm.clear_switch_on()    # the job ended and the record did not follow: the alarm is back
    monkeypatch.setitem(proxy._proxy_cache, "until", 0.0)    # the page keeps a network refusal for a short while
    assert dm.REASONS["recovery_required"] in hub.get("/setup").text


@pytest.mark.parametrize("ends", ["well", "badly"])
def test_the_apply_marks_the_switch_and_ends_it(env, monkeypatch, tmp_path, ends):  # noqa: F811
    cfg = config.load()
    cfg["modules"]["enterprise"] = True
    config.save(cfg)
    seen: list[bool] = []     # whether the switch was said to run while the database step ran

    def database_step(ex, arg, **kw):
        seen.append(dm.switching_on())
        if ends == "badly":
            raise executor.ApplyError("no database")

    monkeypatch.setattr(executor, "_enterprise_db", database_step)
    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)    # a real run: a dry one marks nothing
    actions = [executor.Action("enterprise_db", "on")]
    if ends == "badly":
        with pytest.raises(executor.ApplyError):
            executor.execute(actions, run=lambda cmd: None, resources=tmp_path, root=tmp_path / "root")
    else:
        executor.execute(actions, run=lambda cmd: None, resources=tmp_path, root=tmp_path / "root")
    assert seen == [True]
    left = dm.switch_on_refusal()
    assert (left.reason if left else None) == (None if ends == "well" else "enterprise_unfinished")
