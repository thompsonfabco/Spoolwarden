"""Phone-assisted intake uses the same station flow, without inventory authority."""
import io

import pytest
from PIL import Image

from spoolwarden import config, pairing, station_flow, station_p4
from spoolwarden.api import routes_station_p4
from spoolwarden.station_p4 import Refused, Sessions, WeightTarget

import test_setup_page as SP
from test_setup_page import app, env, helper, manager  # noqa: F401

PROFILE = {"version": {"major": 1}, "profile": "crowpanel-p4-5-v1",
           "subtype": "intake-station-p4", "firmware": "0.1.0-dev",
           "boot_nonce": "boot", "usb": False, "audio": False, "microphone": False,
           "max_photo_bytes": 2097152, "max_photos": 8}
BASE = "/api/station/p4/v1"
ITEM = {"name": "Ocean blue", "vendor": "Maker", "material": "PETG", "tare": 155}


def envelope(snap, kind, seq, payload=None):
    return {"version": {"major": 1}, "type": kind, "session_id": snap["session_id"],
            "flow_id": snap["flow_id"], "revision": snap["revision"], "sequence": seq,
            "action_id": f"event-{seq}", "payload": payload or {}}


def command(snap, action, **extra):
    return {"action": action, "flow_id": snap["flow_id"], "revision": snap["revision"], **extra}


def jpeg():
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "blue").save(buf, format="JPEG")
    return buf.getvalue()


def begin_phone(book, device):
    start = book.start_session(device, PROFILE)
    sid = start["session_id"]
    _, job = book.event(device, sid, envelope(start, "nfc", 1, {"uid": "a:b:c:d"}))
    book.finish(job, {"known": False})
    camera = book.poll(device, sid, 0)
    book.event(device, sid, envelope(camera, "phone", 2))
    return sid, book.phone_view(device)


def test_phone_handoff_through_guarded_setup_routes(app, monkeypatch):
    pairing.make_cert("test-hub", [], config.paths().etc)
    c = SP.client(app)
    book = app.state.ctx.p4_sessions
    clock = [0]
    book.clock = lambda: clock[0]
    monkeypatch.setattr(routes_station_p4, "lookup_target", lambda client, uid: {"known": False})
    seen = []
    def read(sm, cfg, images, claude, cap, device, *, single_only=False):
        seen.append((device, list(images), single_only))
        return {"item": ITEM.copy()}
    monkeypatch.setattr(station_flow, "recognize", read)

    def paired(name):
        token = pairing.redeem_code(pairing.issue(name, scope="station").code)
        device, _ = pairing.authorize(token)
        headers = {"Authorization": "Bearer " + token}
        start = c.post(BASE + "/session", headers=headers, json=PROFILE)
        assert start.status_code == 200, start.text
        return device, {**headers, "X-Session": start.json()["session_id"]}, start.json()

    a, ah, start = paired("Bench")
    b, _, _ = paired("Other")
    path = "device/" + a + "/handoff"
    def panel(snap, kind, seq, payload=None):
        return c.post(BASE + "/events", headers=ah, json=envelope(snap, kind, seq, payload))
    def poll():
        return c.get(BASE + "/events?after=0&wait=0", headers=ah).json()
    def phone(action, snap=None, **extra):
        return SP.post(c, path, {"action": action} if snap is None else command(snap, action, **extra))
    def upload(snap, data, **extra):
        headers = {**SP.H, "X-Setup-Code": SP.CODE, "Content-Type": "image/jpeg",
                   "X-Flow": snap["flow_id"], "X-Revision": str(snap["revision"]), **extra}
        return c.post("/setup/api/" + path + "/photo", headers=headers, content=data)

    assert SP.post(c, path, {"action": "view"}, code=None).status_code == 403
    assert phone("view").status_code == 409
    assert panel(start, "nfc", 1, {"uid": "a:b:c:d"}).status_code == 200
    camera = poll()
    assert camera["projection"]["stage"] == "camera"
    assert panel(camera, "phone", 2).status_code == 200
    assert poll()["projection"]["stage"] == "phone"
    detail = c.get("/setup/api/device/" + a).json()
    assert detail["handoff_available"] is True
    current = phone("view").json()
    assert current["stage"] == "camera" and "session_id" not in current and "uid" not in current
    assert SP.post(c, "device/" + b + "/handoff", command(current, "resume")).status_code == 409
    assert upload(current, b"invalid").status_code == 422
    data = jpeg()
    assert upload(current, data, **{"Content-Type": "image/png"}).status_code == 422
    added = upload(current, data)
    assert added.status_code == 200, added.text
    assert added.json()["photo_count"] == 1
    assert upload(current, data).status_code == 409
    assert phone("recognize", added.json()).status_code == 200
    reviewed = phone("view").json()
    assert reviewed["stage"] == "review" and reviewed["item"] == ITEM
    assert seen == [(a, [data], True)]
    assert poll()["projection"]["stage"] == "phone"
    assert phone("confirm_save", reviewed).status_code == 409
    assert phone("correct", reviewed, field="name", value="bad\x00name").status_code == 422
    corrected = phone("correct", reviewed, field="name", value="Ocean Blue")
    assert corrected.status_code == 200, corrected.text
    assert phone("resume", reviewed).status_code == 409
    assert phone("resume", corrected.json()).json() == {"stage": "resumed"}
    local = poll()
    assert local["projection"]["stage"] == "review"
    assert local["projection"]["title"] == "Ocean Blue"
    assert "confirmation_id" not in local["projection"] and "hold_id" not in local["projection"]
    assert panel(local, "accept", 3).status_code == 200
    assert poll()["projection"]["stage"] == "weigh"
    assert "confirm_save" not in poll()["projection"]["actions"]
    assert phone("view").status_code == 409


def test_phone_handoff_invalidates_weight_hold_and_does_not_refresh_presence():
    now = [0]
    book = Sessions(lambda: now[0])
    start = book.start_session("station", {**PROFILE, "usb": True})
    sid = start["session_id"]
    _, job = book.event("station", sid, envelope(start, "nfc", 1, {"uid": "a:b:c:d"}))
    record = {"id": 9, "initial_weight": 1000, "spool_weight": 155, "remaining_weight": 800}
    book.finish(job, {"known": True, "spool": {"id": 9, "name": "PLA", "checked_out": False},
                      "weight_target": WeightTarget("a"*64, "b"*64, "c"*64, record)})
    weighing = book.poll("station", sid, 0)
    sample = {"epoch": 1, "placement_id": 2, "sample_sequence": 3, "age_ms": 8, "unit": 2,
              "gross_g": 755, "status": "stable"}
    ready, _ = book.event("station", sid, envelope(weighing, "weigh", 2, {"proof": sample}))
    proj = ready["projection"]
    old_confirm = envelope(ready, "confirm_save", 4, {
        "hold_id": proj["hold_id"], "confirmation_id": proj["confirmation_id"], "proof": sample})
    book.event("station", sid, envelope(ready, "phone", 3))
    handoff = book.phone_view("station")
    assert handoff["stage"] == "weigh" and "confirmation_id" not in handoff and "hold_id" not in handoff
    now[0] = 40
    assert book.phone_view("station") == handoff
    now[0] = 46
    with pytest.raises(Refused) as exc:
        book.phone_command("station", command(handoff, "resume"))
    assert exc.value.status == 409
    assert not book.statuses()["station"]["online"]
    book.poll("station", sid, 0)
    assert book.phone_command("station", command(handoff, "resume"))[0] == {"stage": "resumed"}
    assert book.poll("station", sid, 0)["projection"]["stage"] == "weigh"
    with pytest.raises(Refused):
        book.begin_weight_action("station", sid, old_confirm)


def test_cancelled_phone_job_keeps_media_admission_until_completion(monkeypatch):
    book = Sessions()
    a, view = begin_phone(book, "a")
    data = jpeg()
    monkeypatch.setattr(station_p4, "MAX_STAGED_PHOTOS", len(data) * 2 - 1)
    added = book.phone_photo("a", view["flow_id"], view["revision"], data)
    running, job = book.phone_command("a", command(added, "recognize"))
    assert running["stage"] == "recognizing"
    snap = book.poll("a", a, 0)
    book.event("a", a, envelope(snap, "cancel", 3))
    assert book.poll("a", a, 0)["projection"]["stage"] == "idle"
    b, view_b = begin_phone(book, "b")
    with pytest.raises(Refused) as exc:
        book.phone_photo("b", view_b["flow_id"], view_b["revision"], jpeg())
    assert exc.value.status == 429
    book.finish(job, {"item": ITEM})
    assert book.poll("a", a, 0)["projection"]["stage"] == "idle"
    assert not book.jobs
    assert book.phone_photo("b", view_b["flow_id"], view_b["revision"], jpeg())["photo_count"] == 1
    assert book.poll("b", b, 0)["projection"]["stage"] == "phone"
