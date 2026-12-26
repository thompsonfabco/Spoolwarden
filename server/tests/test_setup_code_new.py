"""A new setup code from the Hub page (setup_console/setup_code_tab.py): offered without a change, taken into use by a second
press; refused for a trusted computer and for anything but the offer just made; the new code is written nowhere else."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from spoolwarden import demo, event_sink, setup_code, trusted
from test_setup_page import CODE, H, client, env, helper, make, manager, post  # noqa: F401

OTHER = "8765-4321"     # a well-formed code that was never offered


@pytest.fixture
def app(env, helper, manager):
    return make(env, helper, manager)


def _new(c, code=CODE):
    return c.post("/setup/api/setup-code/new", json={"code": code}, headers=H)


def _use(c, offer, code=CODE, **changed):
    body = {"code": code, "new": offer["new"], "expires": offer["expires"], "proof": offer["proof"], **changed}
    return c.post("/setup/api/setup-code/use", json=body, headers=H)


def _files() -> tuple[bytes, bytes]:
    return setup_code.hash_file().read_bytes(), setup_code.plain_file().read_bytes()


def _works(c, code) -> int:
    return post(c, "readers", {"name": "bench"}, code=code).status_code


def _clock(monkeypatch, later: float) -> None:
    now = setup_code.time.time()
    monkeypatch.setattr(setup_code, "time", SimpleNamespace(time=lambda: now + later))


def test_make_then_use_replaces_the_code_and_the_command_shows_it(app):
    c = client(app)
    assert _works(c, "00000000") == 403         # one wrong try on record
    r = _new(c)
    assert r.status_code == 200, r.text
    offer = r.json()
    assert len(offer["new"]) == 9 and offer["new"][4] == "-" and setup_code.normalize(offer["new"])
    assert 590 <= offer["expires"] - setup_code.time.time() <= 600
    done = _use(c, offer)
    assert done.status_code == 200, done.text
    assert setup_code.read() == setup_code.normalize(offer["new"])
    assert not setup_code.lockout_file().exists()
    assert _works(c, CODE) == 403
    assert _works(c, offer["new"]) == 200


def test_make_alone_changes_nothing(app):
    c = client(app)
    before = _files()
    assert _new(c).status_code == 200
    assert _files() == before
    assert _works(c, CODE) == 200


@pytest.mark.parametrize("case", ["another_code", "altered_expiry", "altered_proof", "too_old"])
def test_use_refuses_what_was_not_offered_and_changes_nothing(app, monkeypatch, case):
    c = client(app)
    offer = _new(c).json()
    before = _files()
    changed = {"another_code": {"new": OTHER}, "altered_expiry": {"expires": offer["expires"] + 60},
               "altered_proof": {"proof": "0" * 64}, "too_old": {}}[case]
    if case == "too_old":
        _clock(monkeypatch, setup_code.OFFER_SECONDS + 1)
    r = _use(c, offer, **changed)
    assert r.status_code == 409 and "make a new one" in r.json()["error"], r.text
    assert _files() == before


def test_an_offer_is_good_once(app):
    c = client(app)
    offer = _new(c).json()
    assert _use(c, offer).status_code == 200
    before = _files()
    r = _use(c, offer, code=offer["new"])
    assert r.status_code == 409 and "make a new one" in r.json()["error"], r.text
    assert _files() == before


def test_an_offer_made_before_the_command_is_refused(app):
    c = client(app)
    offer = _new(c).json()
    fresh = setup_code.generate()
    setup_code.write(fresh)                     # what `sudo spoolwarden setup-code --new` stores
    before = _files()
    r = _use(c, offer, code=fresh)
    assert r.status_code == 409, r.text
    assert _files() == before


@pytest.mark.parametrize("path", ["setup-code/new", "setup-code/use"])
def test_a_wrong_code_is_refused_and_counts(app, path):
    c = client(app)
    offer = _new(c).json()
    body = {k: offer[k] for k in ("new", "expires", "proof")}
    for _ in range(setup_code.LOCK_MAX):
        assert post(c, path, body, code="00000000").status_code == 403
    assert post(c, path, body).status_code == 429
    assert setup_code.read() == CODE


@pytest.mark.parametrize("path", ["setup-code/new", "setup-code/use"])
def test_a_trusted_computer_cannot_make_or_use_a_code(app, path):
    c = client(app)
    offer = _new(c).json()
    assert post(c, "trust", {}).status_code == 200
    assert trusted.COOKIE in c.cookies
    before = _files()
    r = post(c, path, {k: offer[k] for k in ("new", "expires", "proof")}, code=None)
    assert r.status_code == 403 and r.json()["error"] == "type the setup code to make a new one", r.text
    assert _files() == before


def test_the_new_code_is_written_nowhere_but_the_answer(app, tmp_path, caplog, monkeypatch):
    events: list = []
    monkeypatch.setattr(event_sink, "emit_stored", lambda *a, **k: events.append((a, k)))
    caplog.set_level(logging.DEBUG)
    c = client(app)
    made = _new(c)
    offer = made.json()
    done = _use(c, offer)
    assert done.status_code == 200
    assert made.headers["cache-control"] == "no-store" and done.headers["cache-control"] == "no-store"
    digits, shown = setup_code.normalize(offer["new"]), offer["new"]
    assert "setup: new setup code offered" in caplog.text and "setup: setup code changed" in caplog.text
    assert "setup_code" in str(events)
    for text in (caplog.text, str(events), done.text):
        assert digits not in text and shown not in text
    for f in tmp_path.rglob("*"):
        if f.is_file() and f != setup_code.plain_file():
            data = f.read_bytes()
            assert digits.encode() not in data and shown.encode() not in data, f


@pytest.mark.parametrize("path", ["setup-code/new", "setup-code/use"])
def test_the_demo_refuses_both(app, monkeypatch, path):
    before = _files()
    monkeypatch.setattr(demo, "is_on", lambda: True)
    r = post(client(app), path, {})
    assert r.status_code == 409 and r.json()["error"] == demo.NOT_IN_DEMO, r.text
    assert _files() == before
