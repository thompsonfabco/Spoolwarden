import pytest

from spoolwarden.station import stt
from spoolwarden.station_p4 import Refused, Sessions


PROFILE = {"version": {"major": 1}, "profile": "crowpanel-p4-5-v1",
           "subtype": "intake-station-p4", "firmware": "0.1.0-dev",
           "boot_nonce": "boot", "usb": True, "audio": True, "microphone": True,
           "max_photo_bytes": 2097152, "max_photos": 8}


@pytest.mark.parametrize(("text", "expected"), [
    ("correct name to ocean blue", ("name", "ocean blue")),
    ("correct vendor to polymaker", ("vendor", "polymaker")),
    ("correct material to p e t g", ("material", "PETG")),
    ("correct material to unknown", None),
    ("correct tare to 155", None),
    ("save", None), ("confirm save", None), ("return without weight", None),
    ("accept label", None), ("correct name to ", None), ("correct name to " + "x" * 180, None),
])
def test_spoken_commands_are_only_review_corrections(text, expected):
    assert stt.parse_correction(text) == expected


def review(book, device, *, enabled=True):
    start = book.start_session(device, PROFILE, microphone_available=enabled)
    sid = start["session_id"]
    def event(snap, kind, payload, seq):
        return book.event(device, sid, {"version": {"major": 1}, "type": kind,
                          "session_id": sid, "flow_id": snap["flow_id"], "revision": snap["revision"],
                          "sequence": seq, "action_id": f"event-{seq}", "payload": payload})
    _, lookup = event(start, "nfc", {"uid": "a:b:c:d"}, 1)
    book.finish(lookup, {"known": False})
    camera = book.poll(device, sid, 0)
    grant, _ = event(camera, "capture", {}, 2)
    photo = book.photo(device, sid, grant["projection"]["photo_id"], grant["flow_id"], grant["revision"], b"image")
    _, job = event(photo, "recognize", {}, 3)
    book.finish(job, {"item": {"name": "Black", "material": "PLA", "vendor": "Maker", "tare": 155}})
    return book.poll(device, sid, 0)


def grant_args(snap):
    return (snap["session_id"], snap["projection"]["request_id"], snap["flow_id"], snap["revision"])


def test_microphone_requires_backend_and_grant_is_single_use_and_owner_bound():
    book = Sessions()
    disabled = review(book, "disabled", enabled=False)
    assert "request_id" not in disabled["projection"]
    a, b = review(book, "a"), review(book, "b")
    sid, mid, flow, revision = grant_args(a)
    with pytest.raises(Refused):
        book.check_microphone("b", b["session_id"], mid, b["flow_id"], b["revision"])
    claim = book.begin_microphone("a", sid, mid, flow, revision)
    with pytest.raises(Refused):
        book.begin_microphone("a", sid, mid, flow, revision)
    out = book.finish_microphone("a", sid, flow, claim, ("material", "PETG"))
    assert out["projection"]["stage"] == "review"
    assert "PETG" in out["projection"]["details"]
    assert out["projection"]["request_id"] != mid
    assert "confirm_save" not in out["projection"]["actions"]
    book.abandon_microphone("a", sid, flow, claim)
    assert book.poll("a", sid, 0) == out


def test_expiry_and_cancel_fence_inflight_voice_results():
    now = [0]
    book = Sessions(lambda: now[0])
    a = review(book, "a")
    now[0] = 61
    with pytest.raises(Refused):
        book.begin_microphone("a", *grant_args(a))
    renewed = book.poll("a", a["session_id"], 0)
    sid, mid, flow, revision = grant_args(renewed)
    claim = book.begin_microphone("a", sid, mid, flow, revision)
    current = book.poll("a", sid, 0)
    book.event("a", sid, {"version": {"major": 1}, "type": "cancel", "session_id": sid,
               "flow_id": flow, "revision": current["revision"], "sequence": 4,
               "action_id": "cancel", "payload": {}})
    with pytest.raises(Refused):
        book.finish_microphone("a", sid, flow, claim, ("name", "stale"))
    book.abandon_microphone("a", sid, flow, claim)
    idle = book.poll("a", sid, 0)
    assert idle["projection"]["stage"] == "idle"
    assert "request_id" not in idle["projection"]

def test_adapter_uses_only_explicit_local_model_and_pcm(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    monkeypatch.delenv(stt.MODEL_ENV, raising=False)
    assert not stt.available()
    with pytest.raises(stt.Unavailable):
        stt.correction(b"audio")
    monkeypatch.setenv(stt.MODEL_ENV, str(tmp_path))
    assert not stt.available()
    for name in ("am/final.mdl", "conf/model.conf"):
        model_file = tmp_path / name
        model_file.parent.mkdir()
        model_file.touch()
    calls = []
    class Recognizer:
        def __init__(self, model, rate):
            assert model is tmp_path and rate == 16000
        def AcceptWaveform(self, data):
            calls.append(data)
            return len(calls) == 1
        def Result(self):
            return '{"text":"correct name"}'
        def FinalResult(self):
            return '{"text":"to ocean blue"}'
    monkeypatch.setitem(sys.modules, "vosk", SimpleNamespace(KaldiRecognizer=Recognizer))
    monkeypatch.setattr(stt, "_model", lambda path: tmp_path if path == tmp_path else None)
    pcm = b"\x00\x01" * 4000
    assert stt.correction(pcm) == ("name", "ocean blue")
    assert b"".join(calls) == pcm

def test_model_constructor_never_uses_name_or_language_download(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    calls = []
    model = object()
    def make_model(**kwargs):
        calls.append(kwargs)
        return model
    monkeypatch.setitem(sys.modules, "vosk", SimpleNamespace(Model=make_model, SetLogLevel=lambda _: None))
    stt._model.cache_clear()
    try:
        assert stt._model(tmp_path) is model
        assert calls == [{"model_path": str(tmp_path)}]
    finally:
        stt._model.cache_clear()
