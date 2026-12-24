"""Enterprise switched on: until the record follows, the database is refused and the Hub says why, without an alarm."""
import os
import time

import pytest
from test_setup_page import CODE, H, client, env, helper, make, manager, post  # noqa: F401

from spoolwarden import config, datastore_mode as dm, event_sink
from spoolwarden.apply import executor, systemd_units
from spoolwarden.enterprise.store import audit_spool
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.events import sink
from spoolwarden.setup_page import proxy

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


def test_a_mark_from_before_a_reset_or_of_a_killed_run_says_nothing(env, monkeypatch, tmp_path):  # noqa: F811
    boot = tmp_path / "boot_id"
    boot.write_text("first", encoding="ascii")
    monkeypatch.setattr(dm, "_BOOT_ID", boot)
    dm.mark_switch_on()
    boot.write_text("second", encoding="ascii")
    assert _reason() == "recovery_required"
    dm.mark_switch_on()
    old = time.time() - dm.SWITCH_ON_SECONDS - 5
    os.utime(dm.record_path().with_name(MARK), (old, old))
    assert _reason() == "recovery_required"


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
    assert not dm.record_path().with_name(MARK).exists()
