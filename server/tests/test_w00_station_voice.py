"""Station page speaker access and the remote station's effective voice."""

import sys
import types

import pytest
from test_ev3_station_page import Station
from test_setup_page import env  # noqa: F401

from spoolwarden import config, station_client
from spoolwarden.setup_console import voice_tab
from spoolwarden.station import speech, state as st


@pytest.fixture
def listener(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "live", {})
    monkeypatch.setattr(st, "settings", dict(st.settings, speech=True, tts="espeak",
                                            piper_voice=str(tmp_path / "absent.onnx")))
    monkeypatch.setitem(st.flow, "step", "idle")
    monkeypatch.setattr(speech, "piper", {})
    monkeypatch.setattr(speech, "_piper_path", [None])
    station = Station(tmp_path, {"127.0.0.1"})
    try:
        yield station
    finally:
        station.close()


def test_station_page_session_can_play_only_the_fixed_test_phrase(listener, monkeypatch):
    calls = []
    monkeypatch.setattr(speech, "say", lambda text, opts=None: calls.append((text, opts)))
    origin = {"Origin": f"http://127.0.0.1:{listener.port}"}
    session = {**listener.session(), **origin}
    path = "/voice/test"
    assert listener.json("POST", path, {}, origin)[0] == 403
    assert listener.json("POST", path, {}, {**session, "Origin": "https://other.invalid"})[0] == 403
    assert listener.json("POST", path, {}, {**session, "Content-Type": "text/plain"})[0] == 403
    assert listener.json("POST", "/voice", {"volume": 10}, session)[0] == 403
    assert listener.json("POST", path, {"volume": 10}, session)[0] == 403
    assert calls == []
    assert listener.json("POST", path, {}, session)[:2] == (200, {})
    assert calls == [(speech.SENTENCE, {})]
    assert st.live == {}


def test_home_browser_with_ticket_can_test_but_not_change_voice(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(speech, "say", lambda text, opts=None: calls.append((text, opts)))
    monkeypatch.setattr(st, "live", {"speech": True})
    monkeypatch.setitem(st.flow, "step", "idle")
    station = Station(tmp_path, set())
    try:
        origin = {"Origin": f"http://127.0.0.1:{station.port}"}
        assert station.json("POST", "/voice/test", {}, origin)[0] == 403
        status, _, response = station.json("POST", "/session", {"ticket": station.access.new_ticket()}, origin)
        assert status == 200
        session = {**origin, "Cookie": response.getheader("Set-Cookie").split(";")[0]}
        assert station.json("POST", "/voice", {"speech": False}, session)[0] == 403
        assert station.json("POST", "/voice/test", {}, {"Cookie": session["Cookie"]})[0] == 403
        assert station.json("POST", "/voice/test", {"text": "other"}, session)[0] == 403
        assert station.json("POST", "/voice/test", {}, session)[:2] == (200, {})
        station.clock.t += 3601
        assert station.json("POST", "/voice/test", {}, session)[0] == 403
        assert calls == [(speech.SENTENCE, {})]
    finally:
        station.close()


@pytest.fixture
def remote(listener, env, monkeypatch):  # noqa: F811
    cfg = config.load()
    cfg["station"].update(url="http://station.example:5003", tts="auto", voice="en_US-libritts_r-medium")
    monkeypatch.setattr(voice_tab, "_this_computer", lambda host: False)

    def call(url, method, path, body=None, **kwargs):
        assert url == cfg["station"]["url"]
        headers = listener.proof("voice", body) if method == "POST" else {}
        status, response, data = listener.call(method, path, raw=body, headers=headers)
        return status, response.getheader("Content-Type"), data

    monkeypatch.setattr(station_client, "call", call)
    return cfg


def test_uninstalled_remote_model_does_not_claim_piper_playback(remote):
    result = voice_tab.save_voice({"tts": "auto", "voice": "en_US-ljspeech-medium"}, load=lambda: remote)
    assert result["remote"]
    assert speech.engine() == "espeak-ng"
    assert result["voice"] == voice_tab.VOICE_ESPEAK
    assert result["speaker_range"] is None


@pytest.mark.parametrize("remote_many", [True, False])
def test_remote_speaker_choices_follow_station_not_hub(remote, remote_many, tmp_path, monkeypatch):
    if remote_many:
        model = tmp_path / "en_US-libritts_r-medium.onnx"
        model.write_bytes(b"fixture")
        loaded = types.SimpleNamespace(config=types.SimpleNamespace(num_speakers=904))
        module = types.SimpleNamespace(PiperVoice=types.SimpleNamespace(load=lambda path: loaded))
        monkeypatch.setitem(sys.modules, "piper", module)
        st.settings.update(tts="auto", piper_voice=str(model))
        remote["station"]["tts"] = "espeak"
    result = voice_tab.get_voice(remote)
    assert result["remote"]
    assert result["speaker_range"] == ([0, 903] if remote_many else None)
    assert result["voice"] == (voice_tab.VOICE_MANY if remote_many else voice_tab.VOICE_ESPEAK)
