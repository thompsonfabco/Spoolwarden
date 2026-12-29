"""The command line, run as the service user, hands its events to the running Hub (F40): the Hub records them under the command
line's own pairing with "command line" as the origin, and a hand-over that fails is said, never silent. The cases with the real
wrapper, a real PostgreSQL and the service account are in the report of this change."""
from __future__ import annotations

import os
import types

import pytest
from test_alerts_api import env, hub, phone, sm, store, web, _redeem_quietly  # noqa: F401 - the Hub, its stores and its pairings

from spoolwarden import audit_read, cli, event_kinds, event_sink, pairing
from spoolwarden.cli import context, event_handover
from spoolwarden.web.slots import CLI_DEVICE, SlotError

RENAMED = {"kind": "printer.changed", "at": "2026-11-16T10:00:00Z", "subject": {"type": "printer", "id": "SN1", "name": "Annex"},
           "data": {"family": "bambu", "names": "name"}, "actor": {"type": "cli"}}      # what a rename reports


def command_line() -> dict:
    return _redeem_quietly(CLI_DEVICE)


def flat(text: str) -> str:
    """Standard error with its wrapped lines joined: `output.err` wraps running text at the width."""
    return " ".join(text.split())


# ---------- the Hub's side ----------

def test_the_command_line_hands_over_and_the_hub_names_it_as_the_origin(hub, store):  # noqa: F811
    r = hub.post("/api/events/cli", json={"events": [RENAMED, {**RENAMED, "actor": {"type": "page"}}]}, headers=command_line())
    assert r.status_code == 200 and r.json()["ok"] is True and len(r.json()["ids"]) == 2
    first, second = store.read()["events"][:2]
    assert first["kind"] == "printer.changed" and first["at"] == "2026-11-16T10:00:00Z"
    assert first["actor"]["type"] == "device" and first["actor"]["name"] == "command line"
    assert second["actor"]["name"] == "command line (Hub page job)"
    assert first["actor"]["type"] != "cli"          # the actor cli stays the root helper's alone


def test_nobody_else_may_hand_over_command_line_events(hub, store):  # noqa: F811
    for who in (phone(), web()):
        assert hub.post("/api/events/cli", json={"events": [RENAMED]}, headers=who).status_code == 403
    assert hub.post("/api/events/cli", json={"events": [RENAMED]}).status_code == 401
    assert store.last_id() == 0


@pytest.mark.parametrize("kind", ["spool.moved", "auth.denied", "enterprise.session_revoked", "hub.started", "audit.spool_broken"])
def test_only_the_listed_kinds_pass_and_all_or_none(hub, store, kind):  # noqa: F811
    r = hub.post("/api/events/cli", json={"events": [RENAMED, {**RENAMED, "kind": kind}]}, headers=command_line())
    assert r.status_code == 400 and store.last_id() == 0        # not even the good one before it


def test_an_event_dated_ahead_is_refused_with_400_and_a_near_one_passes(hub, store):  # noqa: F811
    from datetime import datetime, timedelta, timezone
    def stamp(delta):
        return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")
    for at in ("2099-01-01T00:00:00Z", stamp(timedelta(minutes=6))):
        r = hub.post("/api/events/cli", json={"events": [{**RENAMED, "at": at}]}, headers=command_line())
        assert r.status_code == 400
    assert store.last_id() == 0
    r = hub.post("/api/events/cli", json={"events": [{**RENAMED, "at": stamp(timedelta(minutes=4))}]}, headers=command_line())
    assert r.status_code == 200 and store.last_id() == 1


def test_an_unpairing_with_data_that_fits_it_is_refused(hub, store):  # noqa: F811
    unpaired = {"kind": "device.removed", "at": RENAMED["at"], "subject": {"type": "device", "id": "d1", "name": "Phone"},
                "data": {"kind": "phone"}, "actor": {"type": "cli"}}
    r = hub.post("/api/events/cli", json={"events": [RENAMED, unpaired]}, headers=command_line())
    assert r.status_code == 400 and store.last_id() == 0


def test_a_malformed_hand_over_is_refused(hub, store):  # noqa: F811
    for body in ({"events": "x"}, {"events": [{"kind": "printer.changed"}] * 501}, {"events": ["x"]}, {"events": [{**RENAMED, "data": {"nope": 1}}]}):
        assert hub.post("/api/events/cli", json=body, headers=command_line()).status_code == 400
    assert store.last_id() == 0


def test_the_listed_kinds_are_no_security_kind_and_all_exist():
    assert not any(event_kinds.is_security(k) for k in event_kinds.CLI_HANDOVER_KINDS)
    assert {k for k in event_kinds.CLI_HANDOVER_KINDS if event_kinds.get(k) is None} <= {"extension.presets.export_failed"}


def test_the_route_is_the_command_lines_right_and_no_new_one():
    from spoolwarden.enterprise import rbac
    assert rbac.route_permission("POST", "/api/events/cli") == ("printers.manage", rbac.RW)
    assert rbac.DEVICE_ROLES["device-cli"]["functions"]["printers.manage"] == rbac.RW


# ---------- the command line's side ----------

class Api:
    """A Hub as the command line sees it: records what is posted, or fails the way `fail` says."""

    def __init__(self, fail=None, reply=None):
        self.posts, self.fail, self.reply = [], fail, reply

    def post(self, path, body):
        self.posts.append((path, body))
        if self.fail is not None:
            raise self.fail
        return self.reply if self.reply is not None else {"ok": True, "ids": list(range(len(body["events"])))}


def sink_with(*events) -> event_handover.HandoverSink:
    sink = event_handover.HandoverSink()
    for kind, subject, actor, data in events:
        sink.write(kind, subject, actor, data)
    return sink


RENAME = ("printer.changed", {"type": "printer", "id": "SN1", "name": "Annex"}, {"type": "cli"}, {"family": "bambu", "names": "name"})  # a rename as `sink.write` takes it


def test_the_sink_keeps_the_listed_events_in_order_with_their_time_and_origin():
    sink = sink_with(RENAME, ("printer.removed", "printer", {"type": "hub"}, {"family": "bambu"}))
    assert [i["kind"] for i in sink.items] == ["printer.changed", "printer.removed"]
    assert sink.items[0]["actor"] == {"type": "cli"} and sink.items[1]["actor"] == {"type": "hub"}
    assert sink.items[1]["subject"] == {"type": "printer"} and sink.items[0]["at"].endswith("Z")


def test_the_sink_hands_everything_over_in_one_call_and_says_nothing_when_it_arrived(capsys):
    sink, api = sink_with(RENAME), Api()
    event_handover.finish(sink, lambda: api)
    assert api.posts == [(event_handover.PATH, {"events": sink.items})]
    assert capsys.readouterr().err == ""


def test_nothing_to_hand_over_never_asks_for_the_hub(capsys):
    event_handover.finish(sink_with(), lambda: pytest.fail("the Hub was asked"))
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("failure, text", [
    (None, "the Hub is not running or does not answer"),         # no api: the Hub does not answer
    (SlotError("down", code="unreachable"), "the Hub is not running or does not answer"),
    (SlotError("no", code="unpaired"), "the Hub is not running or does not answer"),
    (SlotError("bad event", http=400, code="invalid"), "the Hub refused them (bad event)"),
    (SlotError("forbidden", http=403), "the Hub refused them (forbidden)"),
])
def test_a_hand_over_that_does_not_arrive_is_said_with_its_reason(capsys, failure, text):
    sink = sink_with(RENAME)
    event_handover.finish(sink, lambda: None if failure is None else Api(fail=failure))
    err = flat(capsys.readouterr().err)
    assert "Warning: the change was made, but 1 event log entries were not recorded: " + text in err
    assert "Fix: check that the Hub is running" in err and "not repeated" in err


def test_a_hub_that_does_not_confirm_is_not_taken_for_a_yes(capsys):
    for reply in ({"ok": True, "ids": []}, {"ok": False, "ids": [1]}, "ok"):
        event_handover.finish(sink_with(RENAME), lambda reply=reply: Api(reply=reply))
        assert "were not recorded" in flat(capsys.readouterr().err)


def test_an_event_the_command_line_may_not_hand_over_is_named_not_dropped(capsys):
    sink = sink_with(("spool.moved", "spool", {"type": "cli"}, {}), RENAME)
    api = Api()
    event_handover.finish(sink, lambda: api)
    assert [i["kind"] for i in api.posts[0][1]["events"]] == ["printer.changed"]       # the listed one still goes
    err = flat(capsys.readouterr().err)
    assert "Warning: the change was made, but this event is not in the log: spool.moved" in err
    assert "check that the Hub is running" not in err and "security" not in err


def test_a_security_event_is_named_in_the_warning_and_never_handed_over(capsys):
    sink = sink_with(("device.removed", {"type": "device", "id": "d1", "name": "Phone"}, {"type": "cli"}, {"kind": "phone"}), RENAME)
    api = Api()
    event_handover.finish(sink, lambda: api)
    assert [i["kind"] for i in api.posts[0][1]["events"]] == ["printer.changed"]
    err = flat(capsys.readouterr().err)
    assert "Warning: the change was made, but this security event is not in the log: device.removed" in err
    assert "Fix: to have an unpairing in the log, unpair devices on the Hub's web page" in err
    assert "check that the Hub is running" not in err


def test_the_web_page_advice_is_given_for_an_unpairing_only(capsys):
    event_handover.finish(sink_with(("settings.changed", "hub", {"type": "cli"}, {"group": "general"})), lambda: pytest.fail("the Hub was asked"))
    err = flat(capsys.readouterr().err)
    assert "this security event is not in the log: settings.changed" in err and "Fix:" not in err


def test_a_failure_of_the_hand_over_itself_is_a_notice_not_a_crash(capsys):
    def broken():
        raise RuntimeError("boom")

    event_handover.finish(sink_with(RENAME), broken)
    assert "were not recorded" in capsys.readouterr().err


def test_more_than_a_batch_goes_in_several_calls():
    sink, api = sink_with(*[RENAME] * (event_handover.BATCH + 1)), Api()
    assert sink.send(api) == "" and [len(b["events"]) for _, b in api.posts] == [event_handover.BATCH, 1]


# ---------- a command run as the service user ----------

@pytest.fixture
def as_service_user(monkeypatch):
    """No root, systemd present: what `sudo spoolwarden ...` becomes after the wrapper's runuser."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.delenv("SPOOLWARDEN_NO_SYSTEMD", raising=False)
    monkeypatch.setattr(context, "_is_root", lambda: False)
    monkeypatch.setattr(context, "_no_systemd", lambda: False)


def _command(monkeypatch, *events):
    """Make `printer list` report `events`, as a command that changed something would."""
    def dispatch(args, **kw):
        for kind, subject, data in events:
            event_sink.emit(kind, subject, data)
        return 0

    monkeypatch.setattr(cli.registry, "dispatch_spec", dispatch)


def test_a_command_as_the_service_user_hands_its_event_to_the_hub(as_service_user, monkeypatch, capsys):
    api = Api()
    monkeypatch.setattr(context, "_server_api", lambda: api)
    _command(monkeypatch, ("printer.changed", {"type": "printer", "id": "SN1", "name": "Annex"}, {"family": "bambu", "names": "name"}))
    before = event_sink.sink()
    assert cli.main(["printer", "list"]) == 0
    assert event_sink.sink() is before                      # the sink of the run is gone with the run
    (path, body), = api.posts
    assert path == event_handover.PATH and body["events"][0]["kind"] == "printer.changed"
    assert body["events"][0]["actor"] == {"type": "cli"}     # the origin the command ran as
    assert capsys.readouterr().err == ""


def test_a_command_whose_event_is_lost_still_succeeds_and_says_so(as_service_user, monkeypatch, capsys):
    monkeypatch.setattr(context, "_server_api", lambda: None)
    _command(monkeypatch, ("printer.changed", {"type": "printer", "id": "SN1", "name": "Annex"}, {"family": "bambu", "names": "name"}))
    assert cli.main(["printer", "list"]) == 0               # the change stands: the exit code is the command's own
    assert "were not recorded: the Hub is not running or does not answer" in flat(capsys.readouterr().err)


def test_a_command_that_reports_nothing_never_asks_for_the_hub(as_service_user, monkeypatch, capsys):
    monkeypatch.setattr(context, "_server_api", lambda: pytest.fail("the Hub was asked"))
    _command(monkeypatch)
    assert cli.main(["printer", "list"]) == 0 and capsys.readouterr().err == ""


def test_root_and_a_run_without_systemd_still_write_the_store_themselves(monkeypatch):
    seen = []
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(context, "_is_root", lambda: True)

    def dispatch(args, **kw):
        seen.append(type(event_sink.sink()).__name__)
        return 0

    monkeypatch.setattr(cli.registry, "dispatch_spec", dispatch)
    monkeypatch.setattr(context, "_server_api", lambda: pytest.fail("the Hub was asked"))
    assert cli.main(["printer", "list"]) == 0 and seen == ["StoreSink"]


SERVER_API = context._server_api      # the real one: conftest stands in "no Hub runs" for every test


def test_the_command_line_s_own_pairing_is_recorded_by_the_hub_and_not_called_missing(hub, store, monkeypatch):  # noqa: F811
    before = event_sink.sink()
    sink = event_handover.HandoverSink()
    event_sink.set_sink(sink)
    try:
        monkeypatch.setattr(context, "_api_answers", lambda port: (True, None))     # the Hub is up
        token = SERVER_API()._token()                     # the first command on a new Hub: it pairs itself
    finally:
        event_sink.set_sink(before)
    assert sink.unlisted == [] and sink.items == []
    hub.get("/api/printers", headers={"Authorization": f"Bearer {token}"})      # its first call claims the device
    events = store.read(audit=audit_read.decide({"role": "administrator"}))["events"]     # device.paired is a security event
    paired = [e for e in events if e["kind"] == "device.paired"]
    assert [e["subject"]["name"] for e in paired] == [CLI_DEVICE]
