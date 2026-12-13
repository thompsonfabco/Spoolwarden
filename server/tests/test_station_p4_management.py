"""Embedded station registration, transport dispatch, voice settings and presence."""
import struct

import pytest

from spoolwarden import config, pairing, station_client, voice_state
from spoolwarden.station import speech
from spoolwarden.station_p4 import Refused, Sessions

import test_setup_page as SP
from test_setup_page import app, env, helper, manager  # noqa: F401


PROFILE = {"version": {"major": 1, "minor": 0}, "profile": "crowpanel-p4-5-v1",
           "subtype": "intake-station-p4", "firmware": "0.1.0-dev",
           "boot_nonce": "boot", "usb": False, "audio": True, "microphone": False,
           "max_photo_bytes": 2097152, "max_photos": 8}
BASE = "/api/station/p4/v1"


def paired(name, scope="station"):
    token = pairing.redeem_code(pairing.issue(name, scope=scope).code)
    device, _ = pairing.authorize(token)
    return device, {"Authorization": "Bearer " + token}


def opening(c, headers, **overrides):
    return c.post(BASE + "/session", headers=headers, json={**PROFILE, **overrides})


def test_embedded_registration_does_not_repurpose_legacy_credentials(app, monkeypatch):
    pairing.make_cert("test-hub", [], config.paths().etc)
    p4, headers = paired("Embedded")
    legacy, old_headers = paired("Linux station")
    phone, phone_headers = paired("Phone", scope=None)
    c = SP.client(app)
    assert opening(c, headers, profile="invalid").status_code == 422
    assert all("transport" not in d for d in pairing.devices())
    assert opening(c, phone_headers).status_code == 403
    assert not pairing.record_p4_station(phone, "0.1.0-dev")
    assert pairing.record_station_hello(legacy, "a"*64, 5003, "0.8.1")
    assert opening(c, old_headers).status_code == 409
    assert opening(c, headers).status_code == 200
    assert opening(c, headers, firmware="0.1.1-dev", boot_nonce="reboot").status_code == 200
    assert not pairing.record_station_hello(p4, "b"*64, 5003, "0.1.1-dev")
    rows = {d["id"]: d for d in pairing.devices()}
    assert rows[p4]["transport"] == "p4" and rows[p4]["version"] == "0.1.1-dev"
    assert rows[legacy]["version"] == "0.8.1" and "transport" not in rows[legacy]
    assert pairing.station_info()["fp"] == "a"*64

    seen = []
    monkeypatch.setattr(station_client.StationClient, "state", lambda self: seen.append(self.url) or {})
    station_client._reach.clear()
    reach = station_client.station_reach(list(rows.values()), "https://legacy.invalid:5003")
    assert reach == {legacy: True}
    assert seen == ["https://legacy.invalid:5003"]


def test_hub_only_voice_management_and_targeted_test(app, monkeypatch):
    from spoolwarden.api import routes_station_p4

    pairing.make_cert("test-hub", [], config.paths().etc)
    cfg = config.load()
    cfg["station"]["url"] = None
    config.save(cfg)
    clock = [0]
    book = app.state.ctx.p4_sessions
    book.clock = lambda: clock[0]
    a, ah = paired("Embedded A")
    b, bh = paired("Embedded B")
    c = SP.client(app)
    first = opening(c, ah).json()
    second = opening(c, bh).json()
    assert first["projection"]["stage"] == second["projection"]["stage"] == "idle"

    def reject_legacy_calls(*args, **kwargs):
        raise AssertionError("embedded station must never use legacy HTTP")
    monkeypatch.setattr(station_client, "send_voice", reject_legacy_calls)
    monkeypatch.setattr(station_client, "voice_test", reject_legacy_calls)
    settings = c.get("/setup/api/station/voice").json()
    assert settings["station"] is True and settings["embedded"] is True and settings["legacy"] is False
    changed = SP.post(c, "station/voice", {"volume": 25, "speech": True})
    assert changed.status_code == 200
    assert voice_state.values(config.load())["volume"] == 25
    assert SP.post(c, "station/voice/test", {}).status_code == 409
    assert c.get("/setup/api/settings/general").json()["station_on"] is True

    rows = {d["id"]: d for d in c.get("/setup/api/devices").json()["devices"]}
    assert rows[a]["reachable"] and rows[b]["reachable"]
    assert rows[a]["transport"] == "p4" and not rows[a]["page"] and not rows[a]["out_of_date"]
    detail = c.get("/setup/api/device/" + a).json()
    assert detail["status"]["usb_profile"] == "standard"
    assert detail["status"]["online"] and detail["voice_test_available"]
    assert not detail["photo"] and "own_page" not in detail and "ota_capable" not in detail
    assert "uid" not in detail["status"] and "session_id" not in detail["status"]
    assert SP.post(c, "device/" + a + "/ota", {}).status_code == 409
    assert SP.post(c, "device/" + a + "/restart", {}).status_code == 409
    assert SP.post(c, "device/" + a + "/voice-test", {}, code=None).status_code == 403
    queued = SP.post(c, "device/" + a + "/voice-test", {})
    assert queued.status_code == 200 and queued.json() == {"queued": True}
    event_path = BASE + "/events?after=0&wait=0"
    first_headers = {**ah, "X-Session": first["session_id"]}
    second_headers = {**bh, "X-Session": second["session_id"]}
    updated = c.get(event_path, headers=first_headers).json()
    assert updated["projection"]["stage"] == "idle"
    assert updated["revision"] > first["revision"]
    phrase_id = updated["projection"]["phrase_id"]
    assert "phrase_id" not in c.get(event_path, headers=second_headers).json()["projection"]
    monkeypatch.setattr(routes_station_p4, "synthesize_phrase", lambda text: b"\x01\x00" if text == speech.SENTENCE else None)
    phrase_path = BASE + "/speech/" + phrase_id
    assert c.get(phrase_path, headers=first_headers).content == b"\x01\x00"
    assert c.get(phrase_path, headers=second_headers).status_code == 404
    assert SP.post(c, "station/voice", {"speech": False}).status_code == 200
    assert SP.post(c, "device/" + a + "/voice-test", {}).status_code == 409
    assert SP.post(c, "station/voice", {"speech": True}).status_code == 200

    clock[0] = 46
    detail = c.get("/setup/api/device/" + a).json()
    assert detail["device"]["reachable"] is False and not detail["voice_test_available"]
    assert SP.post(c, "device/" + a + "/voice-test", {}).status_code == 502
    clock[0] = 601
    assert c.get("/setup/api/device/" + a).json()["status"]["online"] is False
    assert c.get("/setup/api/station/voice").json()["station"] is True
    # A new authenticated session restores presence; administrative revoke clears it.
    assert opening(c, ah, boot_nonce="again").status_code == 200
    assert a in book.statuses()
    assert SP.post(c, "devices/" + a + "/revoke", {}).status_code == 200
    assert a not in book.statuses() and opening(c, ah).status_code == 401
    assert c.get("/setup/api/device/" + a).status_code == 404


def test_voice_test_cannot_disturb_busy_or_replaced_work():
    clock = [0]
    book = Sessions(lambda: clock[0])
    snap = book.start_session("a", PROFILE)
    sid = snap["session_id"]
    book.queue_voice_test("a", speech.SENTENCE)
    updated = book.poll("a", sid, 0)
    assert updated["revision"] > snap["revision"]
    assert updated["projection"]["stage"] == "idle"
    assert book.phrase("a", sid, updated["projection"]["phrase_id"]) == speech.SENTENCE
    event = {"version": {"major": 1}, "type": "nfc", "session_id": sid,
             "flow_id": updated["flow_id"], "revision": updated["revision"], "sequence": 1,
             "action_id": "lookup", "payload": {"uid": "a:b:c:d"}}
    _, job = book.event("a", sid, event)
    before = book.poll("a", sid, 0)
    with pytest.raises(Refused) as exc:
        book.queue_voice_test("a", speech.SENTENCE)
    assert exc.value.status == 409
    assert book.poll("a", sid, 0) == before
    book.forget_device("a")
    book.finish(job, {"known": False})
    assert "a" not in book.statuses() and not book.jobs


def test_hub_volume_scales_signed_little_endian_samples():
    source = struct.pack("<5h", -32768, -1000, 0, 1000, 32767)
    assert speech.scale_p4_pcm(source, 100) == source
    assert struct.unpack("<5h", speech.scale_p4_pcm(source, 25)) == (-8192, -250, 0, 250, 8192)
    assert speech.scale_p4_pcm(source, 0) == bytes(len(source))
