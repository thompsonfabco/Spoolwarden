"""Server wave 1, auth group: a queued reader tap is sent under the reader that made it (RTA-X0317)."""
from __future__ import annotations

from spoolwarden import reader_api as reader


class _ReaderKit:
    """One reader's view of the kit API: every call it makes is logged with the reader id."""

    def __init__(self, kit, reader_id):
        self.kit, self.reader_id = kit, reader_id

    def get(self, path):
        self.kit.calls.append(("GET", path, self.reader_id))
        return self.kit.view

    def post(self, path, body):
        self.kit.calls.append(("POST", path, self.reader_id))
        return {"preset": {"filament_id": "P", "name": "PLA", "filament_type": "PLA"}}


class _Kit:
    """The web unit's kit API: plain calls carry the web role, for_reader() calls carry the reader role."""

    def __init__(self):
        self.calls = []   # (method, path, reader id or "" for the web role)
        self.view = {"printer": {"id": "P1", "state": "connected"},
                     "status": {"ams": [{"unit": 0, "label": "A", "kind": "ams", "slots": [
                         {"label": "A1", "present": True, "reading": False, "type": "", "rfid": False}]}]}}

    def get(self, path):
        self.calls.append(("GET", path, ""))
        return self.view

    def post(self, path, body):
        self.calls.append(("POST", path, ""))
        return {"preset": {"filament_id": "P", "name": "PLA", "filament_type": "PLA"}}

    def for_reader(self, reader_id):
        return _ReaderKit(self, reader_id)


class _Clock:
    def __init__(self):
        self.t = 1000.0   # the queue's notion of now, moved by the test

    def __call__(self):
        return self.t


def _send_a_job(tid):
    kit, clock = _Kit(), _Clock()
    queue = reader.LoadQueue(lambda: kit, clock=clock, start_thread=False)
    queue.add("P1", "A1", 7, None, None, tid=tid)
    for _ in range(4):
        queue.tick()
        clock.t += 3
    return kit.calls


def test_x0317_a_queued_tap_is_sent_under_the_reader_that_tapped():
    calls = _send_a_job("rdr_bench")
    assert calls and ("POST", "/api/printers/P1/slots/A1/load", "rdr_bench") in calls
    assert all(who == "rdr_bench" for _m, _p, who in calls), calls


def test_x0317_a_queued_tap_without_a_reader_keeps_the_web_role():
    calls = _send_a_job("")
    assert ("POST", "/api/printers/P1/slots/A1/load", "") in calls
