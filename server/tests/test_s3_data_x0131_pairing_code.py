"""RTA-X0131: a new pairing code is not one a live pairing holds or a recent one spent."""
import pytest

from spoolwarden import config, pairing


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k in ("ETC", "STATE", "BACKUPS", "OPT"):
        monkeypatch.setenv(f"FK_{k}", str(tmp_path / k.lower()))
    (tmp_path / "state").mkdir()
    pairing.make_cert("fkhost", [], config.paths().etc)


def _draws(monkeypatch, numbers):
    seq = iter(numbers)   # the numbers the code generator hands out, in order
    monkeypatch.setattr(pairing.secrets, "randbelow", lambda n: next(seq))


def test_x0131_a_code_a_live_pairing_holds_is_drawn_again(monkeypatch):
    _draws(monkeypatch, [123456, 123456, 654321])
    first, second = pairing.issue("a"), pairing.issue("b")
    assert (first.code, second.code) == ("123456", "654321")


def test_x0131_a_recently_spent_code_is_drawn_again(monkeypatch):
    _draws(monkeypatch, [111111, 111111, 222222])
    first = pairing.issue("a")
    pairing.redeem_code(first.code)
    assert pairing.issue("b").code == "222222"


def test_x0131_when_every_draw_collides_the_pairing_is_still_issued(monkeypatch):
    monkeypatch.setattr(pairing.secrets, "randbelow", lambda n: 7)
    pairing.issue("a")
    assert pairing.issue("b").code == "000007"
