"""The trust cookie when answers reach the browser late: an answer about an older trust never takes a newer one away.

Owns the Hub's side: the cookies an answer sets and removes, applied in the order a browser gets them. What trust means is
covered by test_setup_trusted.py, the page's side by test_hub_trust_late.py."""
from __future__ import annotations

import pytest

from spoolwarden import trusted
from test_setup_trusted import AGENT, _change, app, client, env, helper, manager  # noqa: F401
from test_setup_page import CODE, H


class Browser:
    """A browser whose answers can be held back: the Hub has answered, the cookies have not arrived."""

    def __init__(self, app):  # noqa: F811
        self.app, self.jar = app, {}

    def send(self, method, path, body=None):
        """(the answer, deliver): the request goes out with the cookies held now; deliver() applies the answer's."""
        c = client(self.app)
        for name, value in self.jar.items():
            c.cookies.set(name, value, domain="kit.local", path="/setup")
        r = c.request(method, "/setup/api/" + path, headers={**H, **AGENT}, **({} if body is None else {"json": body}))

        def deliver():
            for line in r.headers.get_list("set-cookie"):
                name, _, rest = line.partition("=")
                value = rest.split(";", 1)[0].strip('"')
                if not value or "max-age=0" in line.lower():
                    self.jar.pop(name, None)
                else:
                    self.jar[name] = value
        return r, deliver

    def now(self, method, path, body=None):
        r, deliver = self.send(method, path, body)
        deliver()
        return r

    def trust(self) -> str:
        r = self.now("POST", "trust", {"code": CODE})
        assert r.status_code == 200, r.text
        return r.json()["id"]

    def held(self):
        """The id the Hub trusts this browser under, or None."""
        return self.now("GET", "trust").json()["id"]

    def own(self) -> list[str]:
        return [name for name in self.jar if name not in (trusted.COOKIE, trusted.LEGACY_COOKIE)]


@pytest.fixture
def browser(app):  # noqa: F811
    return Browser(app)


def test_a_late_refusal_of_an_older_trust_keeps_the_newer_one(browser):
    old = browser.trust()
    assert trusted.revoke(old)
    r, late = browser.send("POST", "readers", {"name": "bench"})
    assert r.status_code == 403 and r.json()["trust_gone"] is True
    new = browser.trust()
    late()
    assert browser.held() == new != old
    assert browser.now("POST", "readers", {"name": "bench"}).status_code == 200
    assert trusted.COOKIE in browser.jar and trusted.LEGACY_COOKIE in browser.jar       # the shared names are back after a use


def test_a_late_answer_that_renews_an_older_trust_keeps_the_newer_one(browser):
    old = browser.trust()
    r, late = browser.send("POST", "readers", {"name": "bench"})
    assert r.status_code == 200 and trusted.revoke(old)
    new = browser.trust()
    late()
    assert browser.now("POST", "readers", {"name": "other"}).json()["trust_gone"] is True      # the shared names hold the old one once
    assert browser.held() == new


def test_a_real_loss_leaves_no_trust_in_the_browser(browser):
    assert trusted.revoke(browser.trust())
    assert browser.now("POST", "readers", {"name": "bench"}).json()["trust_gone"] is True
    assert browser.jar == {}


@pytest.mark.parametrize("how", ["this one", "all", "off"])
def test_giving_up_trust_removes_every_token_the_browser_holds(browser, how):
    first = Browser(browser.app)
    first.trust()
    browser.trust()
    browser.jar = {**first.jar, **browser.jar}      # two tabs trusted the browser at the same time
    assert len(browser.own()) == 2
    path, body = {"this one": (f"trust/{browser.held()}/revoke", {}), "all": ("trust/revoke_all", {}), "off": ("trust/enabled", {"enabled": False})}[how]
    assert browser.now("POST", path, body).status_code == 200
    assert browser.jar == {} and browser.held() is None


def test_a_newer_trust_takes_the_place_of_the_older_one(browser):
    for _ in range(3):
        browser.trust()
    assert len(browser.own()) == 1


def test_a_browser_trusted_by_an_older_release_gets_its_own_name_at_the_next_use(browser):
    did = browser.trust()
    browser.jar = {trusted.LEGACY_COOKIE: browser.jar[trusted.LEGACY_COOKIE]}
    assert browser.held() == did and browser.now("POST", "readers", {"name": "bench"}).status_code == 200
    assert len(browser.own()) == 1


def test_a_token_is_read_only_under_the_name_that_belongs_to_it():
    token = "A" * 43
    assert trusted.cookie_token({trusted.COOKIE + "_000000000000": token}) is None
    assert trusted.cookie_token({trusted._own_name(token): token}) == token
