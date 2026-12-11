"""RTA-X0045 (station half): the station sees the Hub's refusal of an environmental observation.

send_air dropped the answer, so a 400 (the Hub compares the running firmware version with the enrolled one and refuses
after a station update) was invisible. send_air now returns the Hub's answer and the check-in loop logs a non-200."""
from __future__ import annotations

import logging

from spoolwarden.station import air, server_api

FP = "ab" * 32  # a well-formed station fingerprint (64 hex characters)


def _api(answer):
    api = server_api.ServerApi.__new__(server_api.ServerApi)       # no pairing files: only the call is replaced
    api.calls = []
    api._call = lambda method, path, body=None, ctype=None: (api.calls.append((method, path)), answer)[1]
    return api


def test_send_air_returns_the_hubs_answer(monkeypatch):
    monkeypatch.setattr(air, "observation", lambda epoch: {"epoch": epoch})
    api = _api((400, {"error": "bad_request"}))
    assert api.send_air("e1") == (400, {"error": "bad_request"})
    assert api.calls == [("POST", "/api/station/telemetry")]


def test_send_air_without_a_reading_sends_nothing(monkeypatch):
    monkeypatch.setattr(air, "observation", lambda epoch: None)
    api = _api((200, {}))
    assert api.send_air("e1") is None and api.calls == []


class _Checkin:
    paired = True  # the station is paired, so check-in sends the observation

    def __init__(self, sent):
        self.sent = sent

    def hello(self, values=None):
        return 200, {"environment": {"epoch": "e1"}}

    def send_air(self, epoch):
        return self.sent


def test_a_refused_observation_is_logged_by_the_check_in(caplog):
    api = _Checkin((400, {"error": "bad_request"}))
    with caplog.at_level(logging.WARNING, logger="intake-station"):
        server_api.checkin(lambda: api, FP, 5003, sleep=lambda s: None, rounds=1)
    assert any("refused by the Hub" in r.getMessage() and "400" in r.getMessage() for r in caplog.records)


def test_an_accepted_observation_logs_nothing(caplog):
    api = _Checkin((200, {"accepted": 1}))
    with caplog.at_level(logging.WARNING, logger="intake-station"):
        server_api.checkin(lambda: api, FP, 5003, sleep=lambda s: None, rounds=1)
    assert not caplog.records
