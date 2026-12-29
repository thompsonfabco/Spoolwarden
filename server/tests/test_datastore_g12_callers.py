"""Datastore refusals at printer, maintenance, command and workshop boundaries."""
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import alerts_cli, cli, datastore_mode as dm, output, printer_care, rule_journal, updates, watch
from spoolwarden import work_admission
from spoolwarden.enterprise.store.repos import workshop


@pytest.fixture
def refused():
    return dm.DatastoreRefused("sealed_source", "/private/operational-state")


def _assert_pause_and_recovery(caplog, refused):
    records = [r for r in caplog.records if r.name == "spoolwarden.watch"]
    assert not any(r.exc_info for r in records)
    warnings = [r.getMessage() for r in records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert refused.reason in warnings[0] and refused.action in warnings[0]
    assert sum("resumed" in r.getMessage() for r in records) == 1


@pytest.mark.parametrize("blocked", ["request", "observe", "publish", "registry"])
def test_watch_isolates_refusal_and_keeps_ingesting(monkeypatch, refused, caplog, blocked):
    caplog.set_level(logging.INFO, logger="spoolwarden.watch")
    sink = Mock()
    sink.conditions.return_value = []
    sink.is_raised.return_value = False
    watcher = watch.Watcher(sink)
    watcher._thread = object()  # Enable live polling paths without starting a thread.
    watcher._production_ingest = Mock()
    watcher._observations = Mock()
    watcher._online = Mock(return_value=True)
    printers = {"one": SimpleNamespace(configured=True, family="klipper")}
    load = Mock(return_value=printers)
    request = Mock(return_value=1)
    publish = Mock()
    monkeypatch.setattr(watch.registry, "load", load)
    monkeypatch.setattr(work_admission, "request_time", request)
    monkeypatch.setattr(work_admission, "publish", publish)
    monkeypatch.setattr(work_admission, "source", lambda pid, marked=False: {"family": "klipper"})
    operation = {"request": request, "observe": watcher._observations.observe,
                 "publish": publish, "registry": load}[blocked]
    operation.side_effect = refused
    watcher.poll()
    watcher.poll()
    assert watcher._production_ingest.tick.call_count == 2
    if blocked != "registry":
        assert watcher._p["one"].online is True
    if blocked == "request":
        publish.assert_not_called()
    operation.side_effect = None
    watcher.poll()
    assert watcher._production_ingest.tick.call_count == 3
    assert watcher._p["one"].online is True and publish.called
    _assert_pause_and_recovery(caplog, refused)


@pytest.mark.parametrize("blocked", ["disk", "rules", "humidity"])
def test_loop_refused_step_does_not_suppress_maintenance(monkeypatch, refused, caplog, blocked):
    caplog.set_level(logging.INFO, logger="spoolwarden.watch")
    loop = watch.Loop(sink=Mock())
    loop.rule_journal = Mock()
    loop.maintenance = Mock()
    disk = Mock()
    monkeypatch.setattr(watch, "check_disk", disk)
    for method in ("_check_devices", "_check_humidity", "_prune"):
        monkeypatch.setattr(loop, method, Mock())
    operation = {"disk": disk, "rules": loop.rule_journal.poll, "humidity": loop._check_humidity}[blocked]
    operation.side_effect = [refused, refused, None]
    for _ in range(3):
        loop.tick()
    assert loop.maintenance.tick.call_count == 3
    _assert_pause_and_recovery(caplog, refused)


@pytest.mark.parametrize("rollback", [False, True])
def test_update_refusal_keeps_reason_and_action(monkeypatch, refused, capsys, rollback):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(cli.cmd_core.config, "load", lambda: {})
    monkeypatch.setattr(cli.cmd_core, "_confirm_update", lambda *a, **kw: None)
    attempt = Mock(side_effect=refused)
    monkeypatch.setattr(updates, "rollback", attempt)
    monkeypatch.setattr(updates, "update", attempt)
    try:
        args = ["update", "--json"] + (["--rollback"] if rollback else [])
        assert cli.main(args) == output.FAILED
        attempt.assert_called_once()
        captured = capsys.readouterr()
        body = json.loads(captured.out)
        assert body["ok"] is False and body["fix"] == refused.action
        assert dm.refusal_fields(refused).items() <= body.items()
        assert refused.detail not in captured.out + captured.err
    finally:
        output.reset()


@pytest.mark.parametrize("command", ["cmd_rule_queue", "cmd_list"])
def test_alerts_refusal_is_actionable(monkeypatch, refused, capsys, command):
    monkeypatch.setattr(alerts_cli, "_need_root", lambda _: None)
    monkeypatch.setattr(rule_journal.RuleJournal, "overview", Mock(side_effect=refused))
    monkeypatch.setattr(alerts_cli.alerts_api, "alerts_view", Mock(side_effect=refused))
    output.reset()
    assert getattr(alerts_cli, command)() == output.FAILED
    error = " ".join(capsys.readouterr().err.split())
    assert refused.reason in error and refused.action in error
    assert refused.detail not in error


@pytest.mark.parametrize("directory", [True, False])
def test_handoff_guards_care_before_file_probe(monkeypatch, tmp_path, refused, directory):
    tx = Mock()
    path = tmp_path / "care" / "one.json"
    monkeypatch.setattr(workshop, "_identity", lambda _: ("owner", True, True, True))
    monkeypatch.setattr(workshop, "_available_printers", lambda _: {"one": {}})
    monkeypatch.setattr(printer_care, "_path", lambda _: path)
    original = type(path).is_file

    def probe(candidate):
        if candidate == path:
            pytest.fail("probe before admission")
        return original(candidate)

    monkeypatch.setattr(type(path), "is_file", probe)

    def guard(code, target, **kw):
        assert code == "O25"
        if target == (path.parent if directory else path):
            raise refused

    monkeypatch.setattr(dm, "guard_store", guard)
    body = {"action": "handoff", "id": "51072c04-11c6-4a1d-a751-4fc6ed45cf83", "recipient": "next"}
    with pytest.raises(dm.DatastoreRefused) as caught:
        workshop._change(tx, body, [])
    assert caught.value is refused
    tx.cur.execute.assert_not_called()
