"""The station's save with an id: kept before it is sent, sent again unchanged after a lost answer or a restart, and dropped
only when the Hub says how it ended."""
import json
from uuid import UUID

import pytest
from test_save_clients import Door, hub  # noqa: F401
from test_save_replay import rig  # noqa: F401
from test_station_flow_panel import FIL, scale
from test_station_flow_panel import rig as panel_rig  # noqa: F401

from spoolwarden.station import flow, nfc, panel, server_api, waiting
from spoolwarden.station import state as st

TAG = "4:bb:bb:bb:bb:bb:bb"  # the new spool's tag
LINK = server_api.Link("hub", 443, "original-token", "1" * 64, ["127.0.0.1"])  # a pairing


class Wire(server_api.ServerApi):
    """The station's real client with the answers of a test: `answers` in order, the last one again and again."""

    def __init__(self, recognize, *answers):
        self.fp, self.token, self.paired = LINK.fp, LINK.token, True  # the pairing
        self.read, self.answers, self.sent = recognize, list(answers), []  # the photo's reading, the answers, the saves
        self.known, self.keyed = False, True  # whether the tag has its spool, and whether the Hub knows ids

    def recognize(self, photos, uid=None):
        return self.read(photos, uid)

    def _call(self, method, path, body=None, ctype=None):
        if "/tag/" in path:
            assert path.endswith("?save_replay_v1=1")
            found = {"known": True, "spool": {"id": 9, "name": "PLA"}, "display": ["PLA"]} if self.known else {"known": False}
            return 200, {**found, **({"save_replay_v1": True} if self.keyed and not self.known else {})}
        self.sent.append(json.loads(body))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


LOST = (0, {"error": "timeout", "display": ["No answer"]})  # the request left and nothing came back
SAVED = (200, {"spool_id": 9, "display": ["Saved"]})  # the Hub has the spool


@pytest.fixture
def station(panel_rig, monkeypatch, tmp_path):  # noqa: F811
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    recognize = panel_rig.api.recognize

    def start(*answers):
        panel_rig.api = Wire(recognize, *answers)
        monkeypatch.setattr(flow, "api", lambda: panel_rig.api)
        return panel_rig
    yield start
    with st.lock:
        st.flow.update(keyed=False, waiting=None)


def recognised_and_weighed(rig):
    nfc.on_tag(TAG)
    panel.on_line(b"L H")
    scale(1098.0)
    panel.on_line(b"P H")
    assert rig.step() == "ready"


def press_save():
    panel.on_line(b"L H")


def restart():
    """The station's process starts again: only its files are left."""
    with st.lock:
        flow.reset()
    flow.go("idle")


def files(tmp_path):
    return [p.name for p in (tmp_path / "state" / "station-saves").glob("*")]


def test_a_lost_answer_is_followed_by_exactly_the_same_save_also_after_a_restart(station, tmp_path):
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    assert rig.step() == "ready" and len(files(tmp_path)) == 1
    press_save()
    restart()
    nfc.on_tag(TAG)
    assert rig.step() == "ready" and rig.row(0) == "1098 g"
    rig.api.answers = [SAVED]
    press_save()
    first, second, third = rig.api.sent
    assert first == second == third and set(first) == {"save_replay_v1"}
    body = first["save_replay_v1"]
    assert UUID(body["save_id"]) and body["filament"] == FIL and body["gross_g"] == 1098.0
    assert rig.step() == "done" and files(tmp_path) == []


def test_a_new_spool_gets_a_new_id(station):
    rig = station(SAVED)
    for _ in range(2):
        recognised_and_weighed(rig)
        press_save()
    first, second = (s["save_replay_v1"] for s in rig.api.sent)
    assert first["save_id"] != second["save_id"] and {**first, "save_id": ""} == {**second, "save_id": ""}


def test_a_waiting_save_is_not_weighed_again(station):
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    scale(500.0)
    panel.on_line(b"P H")
    assert rig.step() == "ready" and st.state["held"] == 1098.0 and rig.row(4) == "Retry last save"
    press_save()
    assert rig.api.sent[0] == rig.api.sent[1]


@pytest.mark.parametrize("status,reply,over", [
    (409, {"error": "tag_conflict", "save_state": "none"}, True), (409, {"error": "save_conflict", "save_state": "over"}, True),
    (503, {"error": "save_pending", "save_state": "open"}, False), (500, {"error": "internal"}, False),
    (400, {"error": "bad_request"}, False), (401, {"error": "unauthorized"}, False), LOST + (False,), SAVED + (True,)])
def test_only_the_hubs_word_ends_a_waiting_save(station, tmp_path, status, reply, over):
    rig = station((status, reply))
    recognised_and_weighed(rig)
    press_save()
    assert files(tmp_path) == [] if over else len(files(tmp_path)) == 1
    assert (st.flow["waiting"] is None) is over


def test_an_older_hub_never_gets_the_waiting_save_without_its_id(station, tmp_path):
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    restart()
    rig.api.keyed, rig.api.answers = False, [(400, {"error": "bad_request", "display": ["No tag", "scan a tag first"]})]
    nfc.on_tag(TAG)
    press_save()
    assert rig.api.sent[0] == rig.api.sent[1] and rig.row(4) == "Hold red, scan again" and len(files(tmp_path)) == 1


def test_at_an_older_hub_the_way_out_of_an_offered_save_is_a_plain_one(station, tmp_path):
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    restart()
    rig.api.keyed, rig.api.answers = False, [SAVED]
    nfc.on_tag(TAG)                     # the old save is offered again
    panel.on_line(b"L D")               # long red: the user gives it up
    panel.on_line(b"L H")
    scale(1098.0)
    panel.on_line(b"P H")
    press_save()
    assert "save_replay_v1" not in rig.api.sent[-1] and rig.step() == "done" and files(tmp_path) == []


def test_at_an_older_hub_the_scan_does_not_offer_to_send_again(station, monkeypatch):
    said = []  # what the station speaks
    monkeypatch.setattr(flow.speech, "say", lambda text, opts=None: said.append(text))
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    restart()
    rig.api.keyed = False
    nfc.on_tag(TAG)
    for _ in range(2):                  # the scan, then a short yellow press
        assert (rig.step(), rig.row(3), rig.row(4)) == ("ready", "Older Hub", "Hold red, scan again")
        assert "spool list" in said[-1] and "yellow" not in said[-1]
        panel.on_line(b"P H")


def test_a_hub_that_fell_back_after_the_tap_is_left_by_red_and_a_new_scan(station, tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(flow.speech, "say", lambda text, opts=None: said.append(text))
    rig = station((400, {"error": "bad_request"}), SAVED)
    recognised_and_weighed(rig)         # the tap was answered by the newer Hub
    press_save()
    assert rig.row(4) == "Hold red, scan again" and "spool list" in said[-1]
    rig.api.keyed = False
    panel.on_line(b"L D")
    recognised_and_weighed(rig)
    press_save()
    assert "save_replay_v1" not in rig.api.sent[-1] and rig.step() == "done" and files(tmp_path) == []


def test_a_hub_that_knows_no_ids_gets_the_plain_save(station, tmp_path):
    rig = station(SAVED)
    rig.api.keyed = False
    recognised_and_weighed(rig)
    press_save()
    body, = rig.api.sent
    assert "save_id" not in json.dumps(body) and body["uid"] == TAG and files(tmp_path) == []


def test_a_rejected_match_leaves_the_waiting_save_and_the_next_one_has_its_own_id(station, tmp_path):
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    restart()
    nfc.on_tag(TAG)
    panel.on_line(b"L D")
    assert rig.step() == "camera" and files(tmp_path) == []
    panel.on_line(b"L H")
    scale(1098.0)
    panel.on_line(b"P H")
    press_save()
    first, second = (s["save_replay_v1"]["save_id"] for s in rig.api.sent)
    assert first != second


def test_a_tag_that_has_its_spool_by_now_ends_the_waiting_save(station, tmp_path):
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    restart()
    rig.api.known = True
    nfc.on_tag(TAG)
    assert rig.step() == "weigh" and st.flow["spool"]["id"] == 9 and files(tmp_path) == []


def test_a_save_that_cannot_be_stored_is_not_sent(station, monkeypatch):
    rig = station(SAVED)
    recognised_and_weighed(rig)

    def full(*_args, **_kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(waiting.pairing, "_write_atomic", full)
    press_save()
    assert rig.api.sent == [] and rig.step() == "ready"


def test_an_answer_that_comes_after_red_ends_the_save_and_not_the_next_one(station, tmp_path):
    rig = station(SAVED)
    recognised_and_weighed(rig)
    call = rig.api._call

    def late(method, path, body=None, ctype=None):
        if "/save" in path:
            panel.on_line(b"P D")
        return call(method, path, body, ctype)
    rig.api._call = late
    press_save()
    assert rig.step() == "idle" and files(tmp_path) == [] and st.flow["waiting"] is None


def test_another_pairing_does_not_find_the_save_and_a_damaged_file_is_none(station, tmp_path):
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    assert waiting.load(rig.api, TAG.replace("4:", "04:", 1).upper())["filament"] == FIL         # the tag in another spelling
    rig.api.token = "replacement"
    assert waiting.load(rig.api, TAG) is None
    rig.api.token = LINK.token
    path, = (tmp_path / "state" / "station-saves").iterdir()
    path.write_bytes(path.read_bytes()[:40])
    assert waiting.load(rig.api, TAG) is None


def test_the_stations_state_page_does_not_show_the_waiting_save(station):
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    assert "save_id" not in json.dumps(st.view()["flow"])


def test_a_stations_save_at_the_real_hub(hub, rig, station):  # noqa: F811
    door = Door("station", hub, rig)
    panel_side = station(SAVED)
    lose = [True]

    def call(method, path, body=None, ctype=None):
        reply = hub.request(method, path, content=body, headers={**door.head, "Content-Type": "application/json"})
        if "/save" in path and lose:
            lose.pop()
            return LOST
        return reply.status_code, reply.json()
    panel_side.api._call = call
    for _ in range(2):
        if lose:
            recognised_and_weighed(panel_side)
        press_save()
    spool, = rig.spools()
    assert panel_side.step() == "done" and len(rig.events()) == 1 and spool["extra"]["nfc_id"] == json.dumps(TAG)


def test_a_hub_that_was_updated_is_no_longer_called_older(station, monkeypatch):
    rig = station(LOST)
    recognised_and_weighed(rig)
    press_save()
    restart()
    rig.api.keyed, rig.api.answers = False, [SAVED]
    nfc.on_tag(TAG)                             # the older Hub: the waiting save is not sent again
    panel.on_line(b"L D")
    recognised_and_weighed(rig)
    press_save()
    rig.api.keyed, rig.api.answers = True, [LOST]  # the Hub is updated; the station runs on
    recognised_and_weighed(rig)
    press_save()
    assert rig.row(3) != "Older Hub"
    panel.on_line(b"P H")
    assert (rig.row(3), rig.row(4)) == ("Hold yellow: save", "Retry last save")
