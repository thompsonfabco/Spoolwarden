"""Scoped search, restricted display pairing and browser-only unit conversions."""
import base64
from pathlib import Path
import shutil
import subprocess

import pytest

from spoolwarden import modules
from spoolwarden.setup_console import kiosk, workbench_search
from spoolwarden.spoolman import Spoolman
from test_setup_page import H, app, client, env, helper, manager, post  # noqa: F401


def test_live_search_filters_before_matching_or_limiting(monkeypatch):
    cfg = modules.set_mode({}, "server", say=None)  # what a 0.8.0 Hub writes: the built-in inventory
    fil = {"id": 3, "name": "Clay", "material": "PLA"}
    private = {"id": 1, "filament": fil, "project_id": "secret", "location": "clay-closet"}
    rows = [private, {"id": 2, "filament": fil, "comment": "secret-token"}]
    monkeypatch.setattr(Spoolman, "get", lambda self, route: rows)
    result = workbench_search.search("clay", {"spools"}, cfg, limit=1)["results"]
    assert len(result) == 1 and "#2" in result[0]["label"] and result[0]["href"].startswith("#spools/q/s")
    assert workbench_search.search("secret", {"spools"}, cfg)["results"] == []
    assert workbench_search.search("clay", set(), cfg)["results"] == []
    rows.pop()
    assert workbench_search.search("clay", {"spools"}, cfg)["results"] == []


def test_display_route_redeem_replay_expire_revoke_and_write_denial(app, monkeypatch):
    owner, screen = client(app), client(app)
    monkeypatch.setattr(Spoolman, "get", lambda self, route: [{"id": 1}, {"id": 2, "owner_id": "staff"}])
    assert screen.get("/setup/display").status_code == 200
    assert post(screen, "kiosk/issue", code=None).status_code == 403
    def pair():
        issued = post(owner, "kiosk/issue")
        assert issued.status_code == 200, issued.text
        headers = {**H, "X-Display-Pairing": issued.json()["pairing_code"]}
        reply = screen.post("/setup/api/display/status", headers=headers)
        assert reply.status_code == 200, reply.text
        assert screen.post("/setup/api/display/status", headers=headers).status_code == 401
        return {"X-Display-Session": reply.json()["session"]}
    display = pair()
    assert screen.get("/setup/api/display/status", headers=display).json() == {"active_spools": 1}
    assert post(screen, "kiosk/issue", headers={**H, **display}).status_code == 403
    assert screen.get("/setup/api/display/status", headers={**display, "X-Setup-Code": "unused"}).status_code == 401
    assert post(owner, "kiosk/revoke").status_code == 200
    assert screen.get("/setup/api/display/status", headers=display).status_code == 401
    display = pair()
    now = kiosk.time.monotonic()
    monkeypatch.setattr(kiosk, "time", type("Clock", (), {"monotonic": staticmethod(lambda: now + 3601)}))
    assert screen.get("/setup/api/display/status", headers=display).status_code == 401


def test_display_units_round_trip_without_modifying_source_or_converting_currency():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to exercise Hub rendering")
    path = Path(__file__).parents[1] / "spoolwarden" / "setup_static" / "setup_display_units.js"
    url = "data:text/javascript;base64," + base64.b64encode(path.read_bytes()).decode("ascii")
    code = """
    import assert from 'node:assert/strict';
    globalThis.document = {documentElement: {lang: 'en-US'}};
    const {displayMass, displayTemperature, displayPreferences, displayMoney} = await import(process.argv[1]);
    const record = Object.freeze({mass: 1000, c: 20, cost: 15});
    const format = label => displayMass(record.mass, String, displayPreferences({mass: label}));
    assert.match(format('kg'), /^1 kg$/);
    assert.match(format('lb'), /^2.205 lb$/);
    assert.equal(format('g'), '1,000 g');
    assert.equal(format('auto'), '1000');
    assert.equal(displayPreferences({mass:'stones'}).mass, 'auto');
    assert.match(displayTemperature(record.c, {temperature:'F'}), /^68/);
    assert.match(displayTemperature(record.c, {temperature:'C'}), /^20/);
    for (const currency of ['USD','EUR']) {
      assert.match(displayMoney(record.cost, currency, {currency:'code'}), new RegExp(currency));
    }
    assert.equal(displayMoney(record.cost, '', {currency:'symbol'}), null);
    assert.equal(record.mass,1000);
    """
    subprocess.run([node, "--input-type=module", "-e", code, url], check=True, timeout=15)

def test_normal_analytics_month_and_period_keep_original_currencies(monkeypatch):
    import datetime as dt
    from spoolwarden import analytics
    inputs = [("1", "A", {"at": "2026-12-01", "grams": 200, "price_weight_g": 1000, "price_amount": 20,
                           "price_currency": code, "outcome": "failed"}) for code in ("USD", "EUR")]
    monkeypatch.setattr(analytics, "_collect_entries", lambda *a: inputs)
    result = analytics.view(months=1, now=dt.datetime(2026, 12, 3, tzinfo=dt.timezone.utc).timestamp(), sm=object())
    for scope in (result["months"][0], result["totals"]):
        assert scope["cost"] is None and scope["unfinished_cost"] is None
        assert {k: v["cost"] for k, v in scope["by_currency"].items()} == {"USD": 4, "EUR": 4}
