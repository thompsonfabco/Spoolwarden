"""MR-AT-X0160 / RTA-X0160: the station page on an allow-listed address gets no photo without its session.

Oracle (ACCEPTANCE.csv): an allow-listed (LISTED) caller asking as the station page (`?page=1`) without a session gets
no bytes for /photo and /photo/<n>; the known authorized path still works.
Real station listener and handler on loopback (helpers from server/tests/test_ev3_station_page.py), no mocks."""
from __future__ import annotations

import pytest

from spoolwarden.station import guard

from test_ev3_station_page import Station


@pytest.fixture
def listed(tmp_path):
    s = Station(tmp_path, {"127.0.0.1"})          # 127.0.0.1 on the allow-list = LISTED
    yield s
    s.close()


@pytest.fixture
def home(tmp_path):
    s = Station(tmp_path, set())                  # loopback, not listed = HOME
    yield s
    s.close()


def test_control_listed_page_call_to_photo_without_session_is_refused(listed):
    assert listed.call("GET", "/photo?page=1")[0] == 403                     # guard.py:83 SESSION_GET branch


def test_control_home_photo_index_without_session_is_refused(home):
    assert home.call("GET", "/photo/0?page=1")[0] == 403                     # guard.py:86


def test_control_listed_plain_photo_index_is_authorized(listed):
    status, _, body = listed.call("GET", "/photo/0")
    assert status == 200 and body.startswith(b"\xff\xd8")                    # the Hub's own call: authorized by design


def test_x0160_listed_page_call_to_photo_index_without_session_gets_no_bytes(listed):
    status, _, body = listed.call("GET", "/photo/0?page=1")
    assert status == 403, f"page-only call without session got {status} and {len(body)} image bytes"


def test_x0160_listed_page_call_with_session_still_gets_the_photo(listed):
    from test_ev3_station_guard import session_of
    cookie = session_of(listed)
    status, _, body = listed.call("GET", "/photo/0?page=1", None, cookie)
    assert status == 200 and body.startswith(b"\xff\xd8")


def test_x0160_rule_table():
    for path in ("/photo/0", "/photo/9", "/photo", "/state", "/settings"):
        assert guard.allowed(guard.LISTED, "GET", path, False, from_page=True) is False
        assert guard.allowed(guard.LISTED, "GET", path, True, from_page=True) is True
        assert guard.allowed(guard.LISTED, "GET", path, False, from_page=False) is True     # the Hub: as before
    assert guard.allowed(guard.LISTED, "GET", "/last-tag", False, from_page=True) is True    # not a page read
