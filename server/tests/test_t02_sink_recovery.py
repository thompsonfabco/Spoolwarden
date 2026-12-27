"""One inventory move through the real journal and the restartable Web handover.

The local EventStore uses monthly XML. Only PostgreSQL has a SQL rollback.
The inventory fixture stays alive across independent sender/receiver processes.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from spoolwarden import config, datastore_mode as dm, event_sink, events, inventory, pairing, webhooks
from spoolwarden.enterprise.store.repos import events as repo
from spoolwarden.events import sink as routing
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.web import event_outbox as eo


BACKENDS = [pytest.param(False, id='home')]  # what the `kit` fixture is given here: False, the HOME store
MOVE = "spool.moved"  # the event that a spool move records
FIELDS = ("id", "kind", "at", "severity", "subject", "actor", "data")  # the parts of an event that must be the same after recovery
RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2,  # storage rules for the spools the test adds
         "overflow": "Overflow", "sealed_location": "Sealed stock"}


def _identity(event):
    return {key: event[key] for key in FIELDS}


def _read(pg):
    store = events.store()
    assert type(store) is (events.PgEventStore if pg else events.EventStore)
    rows = store._events_after(0, (MOVE,))
    assert all(_identity(events.get(row["id"])) == _identity(row) for row in rows)
    return [_identity(row) for row in rows]


def _child():
    """Each call starts without cached settings, journal, sender, app or DB pool."""
    from spoolwarden.api import create_app
    from spoolwarden.web.slots import SlotError

    cfg = json.load(sys.stdin)
    pg, stage = cfg["pg"], cfg["stage"]
    # The child hook redirects record_path but Windows starts with fixed HOME.
    # Validate the actual temporary record before binding this child alone.
    expected = dm.LEGACY_SPLIT if pg else dm.HOME
    path = Path(os.environ["SPOOLWARDEN_TEST_DATASTORE_RECORD"])
    assert path == dm.record_path() and path.is_file()
    recorded = dm._read_uncached(path)
    assert recorded.mode == expected, (recorded.mode, recorded.reason)
    if os.name == "nt" and pg:
        dm._WINDOWS_STATE = recorded
    assert dm.read_mode().mode == (dm.LEGACY_SPLIT if pg else dm.HOME)
    box = eo.Outbox(cfg["path"])
    result = {"record": recorded.mode, "mode": dm.read_mode().mode,
              "before": _read(pg), "pending": box.pending(), "posts": [], "fault": [],
              "preflight": [], "enqueue": []}
    if stage != "inspect":
        app = create_app(sm=InventoryClient(cfg["url"]))
        client = TestClient(app, raise_server_exceptions=False)
        append = repo.append_via_api
        check = webhooks.check_delivery

        def preflight(kind, subject):
            result["preflight"].append(kind)
            return check(kind, subject)

        def abort_pg(tx, **kwargs):
            provisional = append(tx, **kwargs)
            if kwargs["kind"] == MOVE:
                result["fault"].append(provisional)
                raise RuntimeError("abort provisional move")
            return provisional

        def abort_local(self, directory, n):
            result["fault"].append(n - 1)
            raise OSError("stop before counter and month publication")

        class Receiver:
            def post(self, path, body):
                response = client.post(path, headers=cfg["headers"], json=body)
                record = {"path": path, "body": body, "status": response.status_code}
                result["posts"].append(record)
                if response.status_code != 200:
                    raise SlotError("receiver refused", http=response.status_code)
                record["reply"] = response.json()
                if stage == "lost":
                    raise SlotError("reply withheld", code="unreachable")
                return record["reply"]

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(webhooks, "check_delivery", preflight)
            mp.setattr(webhooks, "enqueue", lambda ev: result["enqueue"].append(ev["kind"]))
            if stage == "abort":
                if pg:
                    mp.setattr(repo, "append_via_api", abort_pg)
                else:
                    mp.setattr(events.EventStore, "_put_counter", abort_local)
            sender = eo.Sender(box, Receiver())
            result["flushed"] = sender.flush()
            if result["flushed"]:
                result["idle"] = sender.flush()
        client.close()
    result["after"] = _read(pg)
    result["remaining"] = eo.Outbox(cfg["path"]).pending()
    print("SINK-RESULT " + json.dumps(result))


def _fresh(pg, path, stage="inspect", headers=None, url=None):
    args = dict(pg=pg, path=str(path), stage=stage, headers=headers, url=url)
    run = subprocess.run([sys.executable, "-c", "import runpy,sys; runpy.run_path(sys.argv[1], run_name='__main__')", str(Path(__file__).resolve())],
                         cwd=Path(__file__).resolve().parents[1], text=True,
                         input=json.dumps(args), capture_output=True, timeout=50)
    assert run.returncode == 0, run.stderr
    line, = [s for s in run.stdout.splitlines() if s.startswith("SINK-RESULT ")]
    result = json.loads(line.removeprefix("SINK-RESULT "))
    print(stage, result, flush=True)
    return result


@pytest.fixture
def kit(request, tmp_path, monkeypatch, spoolman_url):
    assert request.param is False and dm.read_mode().mode == dm.HOME
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    return _prepare(False, None, tmp_path, monkeypatch, spoolman_url)


def _prepare(pg, connect, tmp_path, monkeypatch, spoolman_url):
    from spoolwarden.__main__ import event_parts

    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": pg}})
    pairing.make_cert("fkhost", [], config.paths().etc)
    monkeypatch.setattr(event_sink, "_sink", event_sink.NullSink())
    monkeypatch.setattr(event_sink, "_weight_hook", None)
    monkeypatch.setattr(routing, "_USE_PG_LAST", [])
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    sid, = inventory.add_spools(sm, [{"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA",
                                      "color_hex": "8A8C8E", "net": 1000, "tare": 213,
                                      "density": 1.27, "location": "Rack 1", "count": 1, "sealed": False}], RULES, dry=False).spool_ids
    assert sm.get(f"spool/{sid}")["location"] == "Rack 1"
    event_parts(sm)
    assert isinstance(event_sink.sink(), event_sink.StoreSink)
    assert _read(pg) == []
    return pg, sm, sid, tmp_path / "web" / "events-outbox.xml", connect


def _move(sm, sid, dry):
    with event_sink.acting(eo.ACTOR_PHONE):
        return inventory.edit_spool(sm, sid, location="Shelf B", dry=dry)


def _check_move(sm, sid, event):
    assert sm.get(f"spool/{sid}")["location"] == "Shelf B"
    assert event["kind"] == MOVE and event["subject"]["id"] == str(sid)
    assert event["actor"] == eo.ACTOR_PHONE
    data = event["data"]
    assert data["batch"] and data["spool"] == str(sid)
    assert (data["before_location"], data["after_location"]) == ("Rack 1", "Shelf B")


def _writer(connect, rows, writer="sw_service_w"):
    if connect:
        with connect("sw_owner") as db:
            assert db.execute("SELECT id,written_by FROM audit.event WHERE kind=%s ORDER BY id",
                              (MOVE,)).fetchall() == [(e["id"], writer) for e in rows]
        assert not list(events.EventStore().root.glob("????-??.xml"))


def _direct_move(kit):
    pg, sm, sid, path, connect = kit
    with patch.object(webhooks, "check_delivery", wraps=webhooks.check_delivery) as check, \
            patch.object(webhooks, "enqueue") as enqueue:
        assert _move(sm, sid, True)["dry"]
        assert sm.get(f"spool/{sid}")["location"] == "Rack 1" and _read(pg) == []
        response = _move(sm, sid, False)
        original = response["event"]
        assert response["event_id"] == original["id"] > 0
        check.assert_called_once_with(MOVE, original["subject"])
        enqueue.assert_called_once_with(original)
    _check_move(sm, sid, original)
    assert _fresh(pg, path)["before"] == [_identity(original)]
    _writer(connect, [original])


def _web_move_reconciliation(kit, stage):
    pg, sm, sid, path, connect = kit
    event_sink.set_sink(None)
    token = pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)
    headers = {"Authorization": "Bearer " + token}
    event_sink.set_sink(eo.OutboxSink(eo.Outbox(path)))
    with patch.object(webhooks, "enqueue") as enqueue:
        assert "event_id" not in _move(sm, sid, False)
        enqueue.assert_not_called()
    item, = eo.Outbox(path).pending()
    _check_move(sm, sid, item)
    pending_bytes = path.read_bytes()
    body = {"events": [eo.Outbox.body(item)]}
    assert "n" not in body["events"][0] and not _read(pg)
    first = _fresh(pg, path, stage, headers, sm.base_url)
    assert first["before"] == [] and first["pending"] == first["remaining"] == [item]
    assert not first["flushed"] and path.read_bytes() == pending_bytes
    post, = first["posts"]
    assert post["body"] == body and post["path"] == eo.PATH
    assert MOVE not in first["enqueue"] + first["preflight"]
    if stage == "lost":
        assert post["status"] == 200 and not first["fault"]
        accepted, = first["after"]
        assert post["reply"] == {"ok": True, "ids": [accepted["id"]]}
        assert all(accepted[k] == v for k, v in body["events"][0].items())
    else:
        assert len(first["fault"]) == 1 and first["fault"][0] > 0
        assert post["status"] >= 500 and first["after"] == []
    _writer(connect, first["after"])
    reopened = _fresh(pg, path)
    assert reopened["before"] == first["after"] and reopened["pending"] == [item]
    assert sm.get(f"spool/{sid}")["location"] == "Shelf B"
    retry = _fresh(pg, path, "recover", headers, sm.base_url)
    assert retry["before"] == first["after"] and retry["pending"] == [item]
    assert retry["flushed"] and retry["idle"] and retry["remaining"] == []
    assert MOVE not in retry["enqueue"] + retry["preflight"]
    final, = retry["after"]
    assert final["id"] > 0 and all(final[k] == v for k, v in body["events"][0].items())
    assert retry["posts"] == [{"path": eo.PATH, "body": body, "status": 200,
                               "reply": {"ok": True, "ids": [final["id"]]}}]
    if stage == "lost":
        assert first["after"] == [final]
    _check_move(sm, sid, final)
    _writer(connect, [final])
    assert _read(pg) == [final] and not eo.Outbox(path).pending()


def _move_refused_before_inventory_change(kit, monkeypatch):
    pg, sm, sid, path, connect = kit
    assert routing._USE_PG_LAST == [pg]
    with monkeypatch.context() as fault, patch.object(webhooks, "enqueue") as enqueue:
        fault.setattr(dm, "read_mode", lambda: dm.ModeState(dm.MIGRATING))
        with pytest.raises(dm.DatastoreRefused) as error:
            _move(sm, sid, False)
        assert error.value.reason == "migrating"
        assert not routing._USE_PG_LAST
        enqueue.assert_not_called()
    assert sm.get(f"spool/{sid}")["location"] == "Rack 1"
    assert not path.exists() and not _fresh(pg, path)["before"]
    _writer(connect, [])


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
def test_direct_move(kit):
    _direct_move(kit)


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
@pytest.mark.parametrize("stage", ["lost", "abort"])
def test_web_move_reconciliation(kit, stage):
    _web_move_reconciliation(kit, stage)


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
def test_move_refused_before_inventory_change(kit, monkeypatch):
    _move_refused_before_inventory_change(kit, monkeypatch)


if __name__ == "__main__":
    _child()
