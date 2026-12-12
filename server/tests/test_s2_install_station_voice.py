"""RTA-X0013: the Voice row of the Settings page may write station.voice (a Piper voice the Hub knows)."""
import pytest
from test_console_general import _group, _set, app, applies, restarts  # noqa: F401
from test_setup_page import env  # noqa: F401

from spoolwarden import config
from spoolwarden.station import voice


@pytest.mark.parametrize("name", sorted(voice.VOICES))
def test_x0013_a_known_voice_is_saved_and_applied(app, applies, restarts, name):  # noqa: F811
    r = _set(app, "station.voice", name)
    assert r.status_code == 200 and r.json()["applies"] is True
    assert config.load()["station"]["voice"] == name
    assert len(applies) == 1 and not restarts


def test_x0013_the_pages_two_choices_go_through_as_one_group(app, applies, restarts):  # noqa: F811
    r = _group(app, {"station.tts": "auto", "station.voice": "en_US-ljspeech-medium"})
    assert r.status_code == 200 and r.json()["applies"] is True
    assert config.load()["station"]["voice"] == "en_US-ljspeech-medium" and len(applies) == 1


@pytest.mark.parametrize("value", ["other-voice", "", 5, True, "../x", ["en_US-ljspeech-medium"]])
def test_x0013_an_unknown_voice_is_refused_and_nothing_saved(app, applies, restarts, value):  # noqa: F811
    before = config.load()
    assert _set(app, "station.voice", value).status_code == 400
    assert config.load() == before and not applies


def test_x0013_none_gives_back_the_default_voice(app, applies, restarts):  # noqa: F811
    _set(app, "station.voice", "en_US-ljspeech-medium")
    assert _set(app, "station.voice", None).status_code == 200
    assert config.load()["station"]["voice"] is None
