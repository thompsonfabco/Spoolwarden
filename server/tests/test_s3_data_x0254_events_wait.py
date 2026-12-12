"""RTA-X0254: GET /api/events takes a NaN or negative wait as no waiting."""
import pytest
from starlette.testclient import TestClient

from spoolwarden import alerts_api, config, pairing
from spoolwarden.api import create_app
from spoolwarden.bridge import family
from spoolwarden.spoolman import Spoolman


@pytest.fixture(autouse=True)
def fk_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"modules": {"enabled": ["server"]}})


@pytest.mark.parametrize("wait", ["nan", "-5", "-0.5"])
def test_x0254_the_wait_that_reaches_the_events_answer_is_zero(spoolman_url, monkeypatch, wait):
    seen = []   # the wait the events answer was given
    monkeypatch.setattr(alerts_api, "events_answer", lambda **kw: seen.append(kw["wait"]) or {"events": []})
    app = create_app(sm=Spoolman(spoolman_url), printers=family.Printers(None, None), enabled_modules=frozenset({"server"}))
    c = TestClient(app, raise_server_exceptions=False)
    r = c.get(f"/api/events?wait={wait}", headers={"Authorization": "Bearer " + pairing.redeem_code(pairing.issue("p").code)})
    assert r.status_code == 200 and seen == [0], (r.text, seen)
