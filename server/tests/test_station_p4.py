import pytest

from spoolwarden.station_p4 import Refused, Sessions, parse, proof, validate_photo


@pytest.mark.parametrize("raw", [b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":1e999}',
                                  b'{"x":"\\u0000"}', b'[]', b'{"x":' + b'['*20 + b'0' + b']'*20+b'}'])
def test_strict_control_json(raw):
    with pytest.raises(Refused) as exc:
        parse(raw)
    assert exc.value.status == 400


def test_bad_jpeg_refused_before_decoder():
    with pytest.raises(Refused) as exc:
        validate_photo(b"not a JPEG")
    assert exc.value.status == 422


def test_weight_bounds_and_boolean_rejection():
    value = {"epoch": 1, "placement_id": 1, "sample_sequence": 3, "age_ms": 3000,
             "unit": 2, "gross_g": 4500, "status": "stable"}
    assert proof(value, 20) == 4500
    for change in ({"age_ms": 3001}, {"gross_g": 4501}, {"unit": True}, {"epoch": 0},
                   {"gross_g": float("nan")}, {"gross_g": 10**1000}, {"status": "moving"}):
        with pytest.raises(Refused):
            proof({**value, **change}, 20)


def test_expired_session_and_bounded_admission():
    now = [0]
    book = Sessions(lambda: now[0])
    body = {"version": {"major": 1}, "profile": "crowpanel-p4-5-v1", "subtype": "intake-station-p4",
            "firmware": "0.1.0-dev", "boot_nonce": "boot", "usb": True, "audio": True,
            "max_photo_bytes": 2097152, "max_photos": 8}
    initial = book.start_session("station-0", body)
    for i in range(1, 8):
        book.start_session(f"station-{i}", body)
    with pytest.raises(Refused) as exc:
        book.start_session("overflow", body)
    assert exc.value.status == 429
    now[0] = 601
    with pytest.raises(Refused) as exc:
        book.poll("station-0", initial["session_id"], 0)
    assert exc.value.status == 409
    assert book.start_session("overflow", body)["projection"]["stage"] == "idle"

def test_decoder_checks_image_and_pixel_limit():
    import io
    from PIL import Image

    image = io.BytesIO()
    Image.new("RGB", (16, 16), "white").save(image, format="JPEG")
    validate_photo(image.getvalue())
    with pytest.raises(Refused) as exc:
        validate_photo(b"\xff\xd8\xff\xd9")
    assert exc.value.status == 422
    image = io.BytesIO()
    Image.new("RGB", (4097, 1), "white").save(image, format="JPEG")
    with pytest.raises(Refused) as exc:
        validate_photo(image.getvalue())
    assert exc.value.status == 422


def test_abandoned_background_job_releases_slot_and_cannot_overwrite_new_session():
    book = Sessions()
    body = {"version": {"major": 1}, "profile": "crowpanel-p4-5-v1", "subtype": "intake-station-p4",
            "firmware": "0.1.0-dev", "boot_nonce": "boot", "usb": True, "audio": True,
            "max_photo_bytes": 2097152, "max_photos": 8}
    start = book.start_session("station", body)
    event = {"version": {"major": 1}, "type": "nfc", "session_id": start["session_id"],
             "flow_id": start["flow_id"], "revision": start["revision"], "sequence": 1,
             "action_id": "action", "payload": {"uid": "a:b:c:d"}}
    _, job = book.event("station", start["session_id"], event)
    new = book.start_session("station", {**body, "boot_nonce": "new-boot"})
    book.finish(job, error="Interrupted")
    assert not book.jobs
    book.finish(job, {"known": False})
    assert book.poll("station", new["session_id"], 0) == new

def test_p4_photo_grant_does_not_authorize_another_station():
    book = Sessions()
    body = {"version": {"major": 1}, "profile": "crowpanel-p4-5-v1", "subtype": "intake-station-p4",
            "firmware": "0.1.0-dev", "boot_nonce": "boot", "usb": True, "audio": True,
            "max_photo_bytes": 2097152, "max_photos": 8}
    a = book.start_session("station-a", body)
    b = book.start_session("station-b", body)
    def send(snapshot, kind, payload, seq):
        return book.event("station-a", snapshot["session_id"], {
            "version": {"major": 1}, "type": kind, "session_id": snapshot["session_id"],
            "flow_id": snapshot["flow_id"], "revision": snapshot["revision"], "sequence": seq,
            "action_id": f"event-{seq}", "payload": payload})
    _, job = send(a, "nfc", {"uid": "a:b:c:d"}, 1)
    book.finish(job, {"known": False})
    a = book.poll("station-a", a["session_id"], 0)
    grant, _ = send(a, "capture", {}, 2)
    photo = grant["projection"]["photo_id"]
    for sid in (grant["session_id"], b["session_id"]):
        with pytest.raises(Refused) as exc:
            book.photo_limit("station-b", sid, photo, grant["flow_id"], grant["revision"])
        assert exc.value.status == 409
    assert book.photo_limit("station-a", grant["session_id"], photo, grant["flow_id"], grant["revision"]) == 2097152
