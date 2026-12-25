"""The local label reader (local_intake module): the module entry, the reader order, the shared post-processing,
the daily cap only for cloud reads, and the HTTP client, against the fake reader service (never real models)."""
from __future__ import annotations

import base64
import http.server
import json
import logging
import socket
import threading
import time
import urllib.request

import anthropic
import pytest
from fakes.hub_settings import NATIVE
from fakes import fake_certs, local_reader_fake as lrf
from fakes.claude_fake import FakeClaude
from starlette.testclient import TestClient

from spoolwarden import config, intake, local_reader, modules, pairing
from spoolwarden import secret_input
from spoolwarden import station_client
from spoolwarden.api import create_app
from spoolwarden.inventory_client import InventoryClient
from test_setup_page import env  # noqa: F401  (a fixture: the setup page's test settings)

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100
CLOUD = {"questions": [], "items": [{**lrf.ITEM, "vendor": "Polymaker", "name": "PolyLite PLA Grey",
                                     "color_hex": "808080"}]}
BOTH = {"server": True, "ai_intake": True, "local_intake": True}   # both label readers on, over the Hub service


@pytest.fixture(autouse=True)
def fk_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    (tmp_path / "etc" / "anthropic_key").write_text("sk-test\n")
    monkeypatch.setattr(local_reader, "CONNECT_TIMEOUT", 0.5)   # a dead address is known fast


@pytest.fixture
def dead_url():
    """An address where nothing listens: a port bound here and never listened on (refused at once)."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    yield f"http://127.0.0.1:{s.getsockname()[1]}"
    s.close()


@pytest.fixture
def sm(spoolman_fake_store, spoolman_url):
    st = spoolman_fake_store
    st["vendors"][1] = {"id": 1, "name": "SUNLU", "empty_spool_weight": 213}
    st["filaments"][1] = {"id": 1, "name": "PLA+ Grey", "vendor_id": 1, "material": "PLA", "weight": 1000,
                          "spool_weight": 213, "density": 1.24, "color_hex": "8A8C8E", "comment": "Price: $20/kg"}
    s = InventoryClient(spoolman_url)
    s.ensure_fields()
    return s


def setup(url: str, mods=None, reader="auto") -> None:
    cfg = config.load()
    cfg["modules"] = dict(mods or BOTH)
    cfg["local_intake"] = {"url": url, "tier": "auto"}
    cfg["intake"] = {**cfg.get("intake", {}), "reader": reader}
    config.save(cfg)


class Cap:
    def __init__(self, full=False):
        self.taken, self.refunded, self.full = 0, 0, full

    def charge(self):
        if self.full:
            raise intake.CapReached()
        self.taken += 1
        return self.refund

    def refund(self):
        self.refunded += 1


# ---------- the module entry ----------

def test_the_module_is_opt_in_last_and_newer():
    # positions 11:14: the canonical order lost its first entry (modules.py `_CANONICAL_ORDER`), so klipper moved from 12 to 11
    assert list(modules.MODULES)[11:14] == ["klipper", "local_intake", "enterprise"]
    assert "local_intake" in modules.OPT_IN and modules.NEWER["local_intake"] == (0, 5, 3)
    assert "enterprise" in modules.OPT_IN and modules.NEWER["enterprise"] == (0, 7, 0)
    assert all("local_intake" not in s for s in modules.MODES.values())
    assert modules.MODULES["local_intake"].optional_ai


def test_orders_needs_the_claude_reader():
    """The order history goes only into Claude's prompt, so orders needs ai_intake
    even with the local reader on, and every place that refuses or adds it says why."""
    base = {"server": True, "orders": True}
    modules.validate({**NATIVE, "modules": {**base, "ai_intake": True}, "orders": {"file": "/x.json"}})
    with pytest.raises(modules.ModuleError, match=r"orders needs ai_intake \(order matching needs the Claude reader\)"):
        modules.validate({**NATIVE, "modules": {**base, "local_intake": True}, "orders": {"file": "/x.json"}})
    on, notes = modules.toggle(frozenset({"server", "local_intake"}), "orders")
    assert "ai_intake" in on and "(ai_intake), now on too" in notes[0]
    assert modules.needs_of("orders") == ["ai_intake", "order matching needs the Claude reader"]
    on = frozenset({"server", "ai_intake", "local_intake", "orders"})
    assert "orders" in modules.toggle(on, "local_intake")[0]               # the local reader is not what it needs
    assert "orders" not in modules.toggle(on, "ai_intake")[0]
    assert any("order matching needs the Claude reader" in line for line in modules.menu_lines({}, on))


# ---------- the reader order ----------

@pytest.mark.parametrize("mods,reader,order", [
    (BOTH, "auto", ["local", "cloud"]),
    (BOTH, "cloud-then-local", ["cloud", "local"]),
    (BOTH, "cloud", ["cloud"]),
    (BOTH, "nonsense", ["local", "cloud"]),
    ({**BOTH, "ai_intake": False}, "cloud", []),               # explicit single reader is off: no silent fallback
    ({**BOTH, "local_intake": False}, "local", []),            # explicit single reader is off: no silent fallback
    ({**BOTH, "local_intake": False}, "auto", ["cloud"]),
    ({"server": True}, "auto", []),
])
def test_reader_order(mods, reader, order):
    assert intake.reader_order({"modules": mods, "intake": {"reader": reader}}) == order


# ---------- reads ----------

def test_a_sure_local_read_is_free_and_post_processed_like_a_cloud_read(sm, fake_reader):
    url, data = fake_reader
    setup(url)
    data["read"] = lrf.reply(existing_filament_id=1, color_hex="#ff0000", tare=999)
    fake, cap = FakeClaude(CLOUD), Cap()
    out = intake.read_labels(sm, [JPEG], "grey one", None, fake, charge=cap.charge)
    it = out["items"][0]
    assert out["reader"] == "local" and out["confidence"] == 0.93 and out["tier"] == "cpu" and not out["unsure"]
    assert it["match"] == "existing filament F1" and it["tare"] == 213 and it["color_hex"] == "8A8C8E"
    assert "line" in it and "bambu_parent" in it
    assert it["confidence"] == 0.93 and it["field_confidence"]["vendor"] == 0.97        # for the result screen
    assert it["color_name"] == "Grey" and it["color_family"] == "grey"                    # shown on the result screen
    assert out["usage"]["ms"] == 240 and out["usage"]["input_tokens"] == 0
    assert not fake.calls and cap.taken == 0
    body = data["reads"][0]["body"]
    assert body["hint"] == "grey one" and body["api_version"] == "1.0" and body["tier"] == "auto"
    assert base64.b64decode(body["images_b64"][0]) == JPEG
    f = body["filaments"][0]
    assert f["vendor"]["name"] == "SUNLU" and "comment" not in f and "orders" not in body
    assert data["reads"][0]["auth"] is None                                               # no token file: none sent


def test_the_least_sure_item_decides(sm, fake_reader):
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    data["read"] = {**lrf.reply(), "items": [{**lrf.ITEM, "confidence": 0.95}, {**lrf.ITEM, "confidence": 0.5}]}
    out = intake.read_labels(sm, [JPEG], "", None, None)
    assert out["confidence"] == 0.5 and out["unsure"]


def test_an_unsure_local_read_goes_to_the_cloud_and_takes_the_cap(sm, fake_reader):
    url, data = fake_reader
    setup(url)
    data["read"] = lrf.reply(confidence=0.4)
    fake, cap = FakeClaude(CLOUD), Cap()
    out = intake.read_labels(sm, [JPEG], "", None, fake, charge=cap.charge)
    assert out["reader"] == "cloud" and out["items"][0]["vendor"] == "Polymaker" and cap.taken == 1
    assert len(data["reads"]) == 1 and len(fake.calls) == 1


def test_an_unknown_brand_is_unsure_whatever_the_score(sm, fake_reader):
    url, data = fake_reader
    setup(url)
    data["read"] = lrf.reply(confidence=0.99, vendor="Unknown", note="BRAND UNKNOWN: no logo")
    out = intake.read_labels(sm, [JPEG], "", None, FakeClaude(CLOUD), charge=Cap().charge)
    assert out["reader"] == "cloud"


def test_an_unsure_local_read_is_kept_when_the_cap_is_used_up(sm, fake_reader):
    url, data = fake_reader
    setup(url)
    data["read"] = lrf.reply(confidence=0.4)
    out = intake.read_labels(sm, [JPEG], "", None, FakeClaude(CLOUD), charge=Cap(full=True).charge)
    assert out["reader"] == "local" and out["unsure"] and "used up" in out["note"]


def test_a_local_reader_that_is_down_gives_way_to_the_cloud(sm, dead_url):
    setup(dead_url)
    out = intake.read_labels(sm, [JPEG], "", None, FakeClaude(CLOUD), charge=Cap().charge)
    assert out["reader"] == "cloud" and "local reader" in out["note"] and "does not answer" in out["note"]


def test_local_only_and_down_is_a_clear_error_and_keeps_the_photos(sm, dead_url):
    setup(dead_url, {"server": True, "local_intake": True})
    with pytest.raises(intake.ReadError) as e:
        intake.read_labels(sm, [JPEG], "", None, None)
    assert e.value.code == "local_unreachable" and dead_url[7:] in str(e.value)
    assert intake.is_kept(e.value.read_id)


def test_cloud_then_local_falls_back_when_the_cloud_fails(sm, fake_reader):
    url, data = fake_reader
    setup(url, reader="cloud-then-local")
    cap = Cap()
    out = intake.read_labels(sm, [JPEG], "", None,
                             FakeClaude(raises=anthropic.APIConnectionError(request=None)), charge=cap.charge)
    assert out["reader"] == "local" and "cloud reader" in out["note"] and cap.taken == 1


def test_a_cloud_error_carries_its_refund(sm):
    cfg = config.load()
    cfg["modules"] = {"server": True, "ai_intake": True}
    config.save(cfg)
    cap = Cap()
    with pytest.raises(intake.ReadError) as e:
        intake.read_labels(sm, [JPEG], "", None, FakeClaude(raises=anthropic.APIConnectionError(request=None)),
                           charge=cap.charge)
    assert e.value.code == "unreachable" and cap.taken == 1
    e.value.refund()
    assert cap.refunded == 1


def test_a_local_answer_gets_the_cloud_readers_item_shape(sm, fake_reader):
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    data["read"] = {"items": [{"vendor": "SUNLU", "name": "PLA Matte Black", "material": "PLA", "confidence": 0.9}]}
    out = intake.read_labels(sm, [JPEG, JPEG], "", None, None)
    it = out["items"][0]
    assert set(intake.ITEM_PROPS) <= set(it) and out["confidence"] == 0.9
    assert it["tare"] == 213 and it["net"] == 1000 and it["density"] == 1.24 and it["photos"] == [0, 1]
    assert sorted(it["estimates"]) == ["density", "net", "tare"] and it["sealed_reason"] == "unsure"
    assert it["field_confidence"] == {} and it["color_name"] is None and it["color_family"] is None


@pytest.mark.parametrize("errors,code", [
    ([(400, "bad_image", None)], "local_refused"),
    ([(413, "too_large", None)], "local_refused"),
    ([(400, "unsupported_api_version", None)], "local_version"),
    ([(401, "unauthorized", None)], "local_unauthorized"),
    ([(503, "tier_unavailable", None)], "local_tier_unavailable"),
    ([(500, "read_failed", None)], "local_bad_answer"),
    ([(503, "busy", 0), (503, "busy", 0)], "local_busy"),            # retried once, then given up
])
def test_local_error_answers(sm, fake_reader, errors, code):
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    data["errors"] = list(errors)
    with pytest.raises(intake.ReadError) as e:
        intake.read_labels(sm, [JPEG], "", None, None)
    assert e.value.code == code and "Traceback" not in str(e.value)


def test_busy_is_retried_once(sm, fake_reader):
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    data["errors"] = [(503, "busy", 0)]
    assert intake.read_labels(sm, [JPEG], "", None, None)["reader"] == "local" and len(data["reads"]) == 2


@pytest.mark.parametrize("answer,code", [
    ({"items": "nope"}, "local_bad_answer"),
    ({"api_version": "2.0", "items": []}, "local_version"),
    ({"api_version": 9, "items": []}, "local_version"),
])
def test_bad_local_answers(sm, fake_reader, answer, code):
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    data["read"] = answer
    with pytest.raises(intake.ReadError) as e:
        intake.read_labels(sm, [JPEG], "", None, None)
    assert e.value.code == code


def test_the_token_goes_with_reads_only(sm, fake_reader):
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    (config.paths().etc / local_reader.TOKEN_FILE).write_text("tok-123\n")
    intake.read_labels(sm, [JPEG], "", None, None)
    assert data["reads"][0]["auth"] == "Bearer tok-123"


def test_health(fake_reader, dead_url):
    url, data = fake_reader
    h = local_reader_health(url)
    assert h["ok"] and not h["degraded"] and h["api_version"] == "1.0" and h["version"] == "0.2.2" and h["revise"]
    assert h["tiers"]["cpu"] == {"usable": True, "reason": None} and h["tiers"]["gpu"]["reason"] == "no CUDA device"
    data["health"] = {**data["health"], "status": "degraded"}
    h = local_reader_health(url)
    assert h["ok"] and h["degraded"] and "gpu: no CUDA device" in h["error"]
    data["health"] = {**data["health"], "status": "ok", "tiers": {"cpu": True, "gpu": False}, "api_version": 1}
    assert local_reader_health(url)["tiers"]["gpu"] == {"usable": False, "reason": None}      # the short form
    data["health"] = {**data["health"], "api_version": "2.1"}
    assert "update the kit" in local_reader_health(url)["error"]
    data["health"] = {**data["health"], "api_version": "1.4", "auth_required": True}
    assert "needs a token" in local_reader_health(url)["error"]
    data["health"], data["health_status"] = {"error": {"code": "starting", "message": "loading"}}, 503
    assert "HTTP 503" in local_reader_health(url)["error"]
    assert not local_reader_health(dead_url)["ok"]


def local_reader_health(url):
    return local_reader.health({"local_intake": {"url": url}}, timeout=2)


def test_revise(fake_reader):
    url, data = fake_reader
    cfg = {"local_intake": {"url": url}}
    out = local_reader.revise(cfg, [JPEG], dict(lrf.ITEM), "brand is Polymaker", [], [])
    assert out["items"][0]["vendor"] == "Polymaker"
    body = data["revises"][0]["body"]
    assert body["note"] == "brand is Polymaker" and body["previous"]["vendor"] == "SUNLU"
    data["revise"] = {"item": {**lrf.ITEM, "vendor": "eSUN", "confidence": 0.9}}        # the single-item form
    assert local_reader.revise(cfg, [JPEG], dict(lrf.ITEM), "eSUN", [], [])["items"][0]["vendor"] == "eSUN"


def test_revise_on_a_reader_without_it(dead_url):
    from fakes import readers_fake            # any server without /v1/revise answers 404
    from conftest import _serve
    for url in _serve(readers_fake.app(readers_fake.new_data())):
        with pytest.raises(local_reader.LocalReaderError) as e:
            local_reader.revise({"local_intake": {"url": url}}, [JPEG], dict(lrf.ITEM), "x", [], [])
        assert e.value.code == "revise_unsupported"


def test_check_url():
    assert local_reader.check_url("http://gpu-box.example:7915") is None
    assert local_reader.check_url("https://10.0.0.5:7915/") is None
    assert local_reader.check_url("gpu-box:7915") and local_reader.check_url("http://h:1/v1/read")


# ---------- the API: the cap only for cloud reads ----------

def _client(sm, claude=None):
    pairing.make_cert("fkhost", [], config.paths().etc)
    return TestClient(create_app(sm=sm, claude=claude)), {
        "Authorization": f"Bearer {pairing.redeem_code(pairing.issue('phone').code)}"}


def _read(c, h):
    return c.post("/api/intake/read", headers=h, files=[("photo", ("a.jpg", JPEG, "image/jpeg"))])


def test_api_reads_with_only_the_local_reader_and_uses_no_cap(sm, fake_reader):
    url, _ = fake_reader
    setup(url, {"server": True, "local_intake": True})
    c, h = _client(sm)
    r = _read(c, h)
    assert r.status_code == 200 and r.json()["reader"] == "local"
    assert intake.reads_today(config.paths().state / "reads.json") == 0


def test_api_counts_a_cloud_read(sm, fake_reader):
    url, data = fake_reader
    setup(url)
    data["read"] = lrf.reply(confidence=0.2)
    c, h = _client(sm, FakeClaude(CLOUD))
    assert _read(c, h).json()["reader"] == "cloud"
    assert intake.reads_today(config.paths().state / "reads.json") == 1


def test_api_with_no_reader_is_module_off(sm, dead_url):
    setup(dead_url, {"server": True})
    c, h = _client(sm)
    r = _read(c, h)
    assert r.status_code == 409 and r.json()["module"] == "ai_intake"


def test_a_mode_change_keeps_the_local_reader():
    cfg = {**NATIVE, "modules": {"server": True, "local_intake": True}}
    assert "local_intake" in modules.enabled(modules.set_mode(cfg, "all-in-one", say=None))


# ---------- status, the setup page's reader test, the CLI ----------

def test_status_rows(fake_reader, dead_url, monkeypatch):
    from spoolwarden import local_intake_install, status
    url, data = fake_reader
    setup(url)
    rows = list(status.local_reader_rows(config.load()))
    assert rows[0].state == status.OK and "cpu usable, gpu not usable" in rows[0].text
    assert rows[-1].text == "label reading: the local reader, then Claude"
    data["health"] = {**data["health"], "status": "degraded", "last_read_at": "2026-11-12T16:40:00Z"}
    texts = [r.text for r in status.local_reader_rows(config.load())]
    assert any("degraded: gpu: no CUDA device" in t for t in texts) and any("last read" in t for t in texts)
    setup(dead_url)
    monkeypatch.setattr(local_intake_install, "installed", lambda: {"version": "1.0.0", "tier": "cpu"})     # installed, not up
    bad = list(status.local_reader_rows(config.load()))[0]
    assert bad.state == status.FAIL and "does not answer" in bad.text and "9) Label reader" in bad.fix
    assert any("local label reader" in r.text for r in status.rows(config.load(), live_key=False))


def test_the_setup_page_tests_the_reader(fake_reader, env):
    from test_setup_page import Helper, client, make
    url, _ = fake_reader
    setup(url, {"server": True, "local_intake": True})
    app = make(env, Helper())
    r = client(app).get("/setup/api/settings/local-intake")
    assert r.status_code == 200 and r.json()["ok"] and r.json()["revise"] is True
    g = client(app).get("/setup/api/settings/general").json()
    assert g["local_intake_on"] and not g["ai_intake_on"]
    assert g["values"]["local_intake.url"] == url
    setup(url, {"server": True, "ai_intake": True})
    assert client(make(env, Helper())).get("/setup/api/settings/local-intake").status_code == 409


def test_cli_status_and_test(sm, spoolman_url, fake_reader, dead_url, capsys, tmp_path):
    from spoolwarden import cli
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=spoolman_url)   # the fake answers as the built-in inventory (conftest.spoolman_url)
    config.save(cfg)
    assert cli.main(["local-intake", "status"]) == 0
    assert "answering at" in capsys.readouterr().out
    photo = tmp_path / "label.jpg"
    photo.write_bytes(JPEG)
    data["read"] = lrf.reply(color_name="Charcoal")
    assert cli.main(["local-intake", "test", str(photo)]) == 0
    out = capsys.readouterr().out
    assert "Read by On this Hub (tier: cpu) in" in out and "Nothing was added." in out
    assert "Brand         SUNLU" in out and "Colour        #" in out and "(Charcoal)" in out
    assert intake.reads_today(config.paths().state / "reads.json") == 0
    setup(dead_url, {"server": True, "local_intake": True})
    assert cli.main(["local-intake", "status"]) == 1
    setup(url, {"server": True})
    assert cli.main(["local-intake", "test", str(photo)]) == 1


def test_cli_config_label_reader(monkeypatch):
    """5 Label Reader with both readers on: 1 Engine order, 5 Address, 6 Tier."""
    import io
    import sys
    from spoolwarden import cli, config
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    cfg = config.load()
    cfg["modules"] = {**{n: True for n in BOTH}, "local_intake": True}
    config.save(cfg)
    monkeypatch.setattr(sys, "stdin", io.StringIO("5\n1\n3\n5\nhttp://gpu-box.example:7915\n6\n3\nq\ns\nq\n"))
    assert cli.main(["config", "--numbered"]) == 0
    got = config.load()
    assert got["intake"]["reader"] == "cloud-then-local" and got["local_intake"] == {
        "url": "http://gpu-box.example:7915", "tier": "gpu"}
    monkeypatch.setattr(sys, "stdin", io.StringIO("5\n1\n\n5\nnot a url\n\n6\n\nq\nq\n"))   # empty answers keep
    assert cli.main(["config", "--numbered"]) == 0
    got = config.load()
    assert got["intake"]["reader"] == "cloud-then-local" and got["local_intake"]["tier"] == "gpu"


# ---------- the intake history's "correct it" with the local reader ----------

RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
         "sealed_location": "Sealed stock"}


def _record(sm, photo=True):
    from spoolwarden import intake_history, inventory
    it = {k: v for k, v in lrf.ITEM.items() if k not in ("photos", "existing_filament_id", "estimates",
                                                         "sealed_reason", "line")}
    if photo:
        intake_history.stash_read("r1", [JPEG], {"items": [dict(lrf.ITEM)]}, "", None)
    r = inventory.add_and_link(sm, [it], RULES, False, None)
    return intake_history.record_save(r.saved, source="phone", read_id="r1" if photo else None)


def test_the_local_reader_revises_a_record_for_free(sm, fake_reader):
    from spoolwarden import intake_history
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    hid, cap = _record(sm), Cap()
    p = intake_history.revise(sm, hid, "brand is Polymaker", charge=cap.charge)
    assert p["reader"] == "local" and p["after"]["vendor"] == "Polymaker" and "vendor" in p["changes"]
    assert cap.taken == 0
    body = data["revises"][0]["body"]
    assert body["note"] == "brand is Polymaker" and body["previous"]["vendor"] == "SUNLU"
    assert base64.b64decode(body["images_b64"][0]) == JPEG
    rec = intake_history.apply(sm, hid, proposal=p["proposal"])
    assert rec["state"] == "revised_ai"


def test_a_local_reader_without_revise_gives_way_to_claude(sm, fake_reader):
    from spoolwarden import intake_history
    url, data = fake_reader
    setup(url)
    data["errors"] = [(404, "not_found", None)]
    hid, cap = _record(sm), Cap()
    p = intake_history.revise(sm, hid, "brand is Polymaker", client=FakeClaude(CLOUD), charge=cap.charge)
    assert p["reader"] == "cloud" and cap.taken == 1 and "cannot revise" in p["note"]


def test_a_record_without_a_photo_is_not_sent_to_the_local_reader(sm, fake_reader):
    from spoolwarden import intake_history
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    hid = _record(sm, photo=False)
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.revise(sm, hid, "brand is X")
    assert e.value.status == 409 and e.value.code == "no_photo" and not data["revises"]
    setup(url)                                       # with Claude on as well, Claude revises it
    p = intake_history.revise(sm, hid, "brand is Polymaker", client=FakeClaude(CLOUD))
    assert p["reader"] == "cloud" and not data["revises"]


def test_api_revise_with_the_local_reader_uses_no_cap(sm, fake_reader):
    url, _ = fake_reader
    setup(url, {"server": True, "local_intake": True})
    hid = _record(sm)
    c, h = _client(sm)
    r = c.post(f"/api/intake/history/{hid}/revise", headers=h, json={"note": "brand is Polymaker"})
    assert r.status_code == 200, r.text
    assert r.json()["reader"] == "local" and intake.reads_today(config.paths().state / "reads.json") == 0


# ---------- review notes ----------

def test_a_redirect_is_never_followed_with_the_token(sm, tmp_path):
    """Note 1: a reader that answers 302 to another host is a failed read; the other host never gets the token."""
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, RedirectResponse
    from starlette.routing import Route
    from fakes import serving
    seen = []

    async def other(request):
        seen.append(request.headers.get("authorization"))
        return JSONResponse(lrf.reply())
    elsewhere = serving.start(Starlette(routes=[Route("/v1/read", other, methods=["GET", "POST"])]))

    async def redirect(request):
        await request.body()      # the whole photo first: an earlier answer can reach the Hub as a broken connection
        return RedirectResponse(f"{elsewhere.url}/v1/read", status_code=302)
    reader = serving.start(Starlette(routes=[Route("/v1/read", redirect, methods=["POST"])]))
    try:
        setup(reader.url, {"server": True, "local_intake": True})
        (config.paths().etc / local_reader.TOKEN_FILE).write_text("tok-123\n")
        with pytest.raises(intake.ReadError) as e:
            intake.read_labels(sm, [JPEG], "", None, None)
        assert e.value.code == "local_bad_answer" and "302" in str(e.value) and seen == []
    finally:
        reader.stop()
        elsewhere.stop()


class _EarlyReader(http.server.BaseHTTPRequestHandler):
    """The real reader's order: the token is checked before the body is read, and the connection closes after the answer.
    With `server.deaf` it closes every connection without an answer."""

    def do_POST(self):
        self.server.calls.append((self.path, int(self.headers["Content-Length"])))
        if self.server.deaf:
            return
        refused = self.headers.get("Authorization") != "Bearer right"
        if not refused:
            self.rfile.read(int(self.headers["Content-Length"]))
        answer = json.dumps({"error": {"code": "unauthorized" if refused else "no_photos", "message": "x"}}).encode()
        self.send_response(401 if refused else 400)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args):
        pass


@pytest.fixture(params=["http", "https"])
def early_reader(request, tmp_path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _EarlyReader)
    if request.param == "https":
        server.socket = fake_certs.Leaf("reader").server_ctx(tmp_path / "reader-tls").wrap_socket(server.socket, server_side=True)
    server.url = f"{request.param}://127.0.0.1:{server.server_address[1]}"
    server.calls, server.deaf = [], False
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


def _send_photo(server, size: int) -> str:
    """The code of the error a read of one photo of `size` bytes ends with."""
    setup(server.url, {"server": True, "local_intake": True})
    with pytest.raises(local_reader.LocalReaderError) as e:
        local_reader.read(config.load(), [b"x" * size], "", [], [], None)
    return e.value.code


@pytest.mark.parametrize("size", [100, 1_000_000, 2_900_000, 12_000_000])
def test_a_refused_token_is_named_whatever_the_size_of_the_photo(early_reader, size):
    (config.paths().etc / local_reader.TOKEN_FILE).write_text("wrong\n")
    assert _send_photo(early_reader, size) == "unauthorized"
    assert early_reader.calls[0][0] == "/v1/read" and early_reader.calls[0][1] > size
    assert early_reader.calls[1:] in ([], [("/v1/read", 2)])            # at most one small question after it


def test_a_reader_that_cuts_every_call_off_does_not_answer(early_reader):
    """No token is blamed for a reader that closes each connection without a word."""
    (config.paths().etc / local_reader.TOKEN_FILE).write_text("right\n")
    early_reader.deaf = True
    assert _send_photo(early_reader, 2_900_000) == "unreachable"
    assert early_reader.calls[1:] == [("/v1/read", 2)]


class _SlowSecondAnswer(http.server.BaseHTTPRequestHandler):
    """A device that cuts off the large photo, then answers the small question the way `server.mode` says."""

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        self.server.calls.append(size)
        self.server.paths.append(self.path)
        if size > 100:
            return                                      # closes: the photo is cut off
        self.rfile.read(size)                           # a close with the body unread resets the connection on Windows
        mode = self.server.mode
        head = b"HTTP/1.0 %d x\r\n" % (403 if mode == "forbidden" else self.server.status)
        if mode == "cut":                               # a body that ends before its length
            self.wfile.write(head + b"Content-Length: 100\r\n\r\n" + b"x" * 10)
        elif mode == "stall":                           # a body that never comes
            self.wfile.write(head + b"Content-Length: 100\r\n\r\n" + b"x" * 10)
            self.wfile.flush()
            self.server.release.wait(30)
        elif mode == "open":                            # no length, and the connection stays open
            self.wfile.write(head + b"\r\nxx")
            self.wfile.flush()
            self.server.release.wait(30)
        elif mode == "drip":                            # 8 bytes, one each 0.7 s
            self.wfile.write(head + b"Content-Length: 8\r\n\r\n")
            for _ in range(8):
                self.wfile.write(b"x")
                self.wfile.flush()
                if self.server.release.wait(0.7):
                    return
        elif mode == "redirect":                        # to another host
            self.wfile.write(b"HTTP/1.0 307 x\r\nLocation: %s\r\nContent-Length: 0\r\n\r\n" % self.server.elsewhere.encode())
        elif mode == "forbidden":                       # not a 401, whatever its code says
            body = json.dumps({"error": {"code": "unauthorized", "message": "x"}}).encode()
            self.wfile.write(head + b"Content-Length: %d\r\n\r\n" % len(body) + body)
        else:                                           # a complete 401
            self.wfile.write(head + b"Content-Length: 2\r\n\r\nno")

    def log_message(self, *args):
        pass


@pytest.fixture
def slow_reader(monkeypatch):
    monkeypatch.setattr(local_reader, "ASK_AGAIN_TIMEOUT", 1.5)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowSecondAnswer)
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    server.calls, server.paths, server.mode, server.status, server.release = [], [], "complete", 401, threading.Event()
    server.elsewhere = ""                       # where the mode "redirect" sends the caller
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.release.set()
    server.shutdown()
    thread.join()
    server.server_close()


def _first_error(server, mode: str, status: int = 401) -> str:
    """The code a read of a large photo ends with when the second question is met the way `mode` says."""
    (config.paths().etc / local_reader.TOKEN_FILE).write_text("wrong\n")
    server.mode, server.status = mode, status
    return _send_photo(server, 2_900_000)


@pytest.mark.parametrize("status", [401, 500])
@pytest.mark.parametrize("mode", ["cut", "stall", "open"])
def test_a_damaged_second_answer_leaves_the_first_error_as_it_was(slow_reader, mode, status):
    assert _first_error(slow_reader, mode, status=status) == "unreachable"
    assert slow_reader.calls[1:] == [2]


@pytest.mark.parametrize("status", [401, 500])
def test_the_small_question_has_one_limit_for_all_of_it(slow_reader, status):
    """A body of 8 bytes, one each 0.7 s, with a limit of 1.5 s for the question: no limit per socket step is enough."""
    began = time.monotonic()
    assert _first_error(slow_reader, "drip", status=status) == "unreachable"
    assert time.monotonic() - began < 4.0


def test_only_a_complete_401_names_the_token(slow_reader):
    assert _first_error(slow_reader, "complete") == "unauthorized"
    assert _first_error(slow_reader, "forbidden") == "unreachable"      # another status, whatever its code says


@pytest.fixture
def addressed(slow_reader, monkeypatch):
    """`slow_reader` with every connection sent to it whatever the address, the address asked for noted in `.asked`."""
    asked, real = [], socket.create_connection

    def connect(address, *args, **kwargs):
        asked.append(address)
        return real(("127.0.0.1", slow_reader.server_address[1]), *args, **kwargs)
    monkeypatch.setattr(socket, "create_connection", connect)
    bounded = station_client._connect_before            # the small question connects through this one

    def connect_before(address, deadline):
        asked.append(address)
        return bounded(("127.0.0.1", slow_reader.server_address[1]), deadline)
    monkeypatch.setattr(station_client, "_connect_before", connect_before)
    slow_reader.asked = asked
    return slow_reader


@pytest.mark.parametrize("address, expected", [
    ("http://[fd00::a1]", ("fd00::a1", 80)),                # no port: the last group is not one
    ("http://[fd00::1:80]", ("fd00::1:80", 80)),            # looks like an address and a port
    ("http://[fd00::a1]:8080", ("fd00::a1", 8080)),
    ("http://192.0.2.7", ("192.0.2.7", 80)),
    ("http://192.0.2.7:8080", ("192.0.2.7", 8080)),
    ("http://reader.example", ("reader.example", 80)),
    ("http://reader.example:8080", ("reader.example", 8080)),
])
def test_the_small_question_goes_where_the_first_request_went(addressed, address, expected):
    addressed.url = address
    assert _first_error(addressed, "complete") == "unauthorized"
    assert set(addressed.asked) == {expected}
    assert addressed.calls[1:] == [2] and addressed.paths == ["/v1/read", "/v1/read"]


@pytest.mark.parametrize("excluded", [False, True])
def test_the_small_question_takes_the_proxy_rules_of_the_first_request(addressed, monkeypatch, excluded):
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:3128")
    if excluded:
        monkeypatch.setenv("no_proxy", "reader.example")
    monkeypatch.setattr(local_reader, "_OPENER", urllib.request.build_opener(local_reader._NoRedirect))
    addressed.url = "http://reader.example"
    assert _first_error(addressed, "complete") == "unauthorized"
    expect = "/v1/read" if excluded else "http://reader.example/v1/read"          # the proxy gets the whole address
    assert addressed.paths == [expect, expect]


def test_the_small_question_is_not_sent_when_its_time_ran_out_while_connecting(addressed, monkeypatch):
    """The lookup and the connection take longer than the whole question may: nothing is sent, the time is not extended."""
    connect = station_client._connect_before

    def slow(address, deadline):
        sock = connect(address, deadline)
        if addressed.calls:                                         # the connection of the small question
            time.sleep(2.0)
        return sock
    monkeypatch.setattr(station_client, "_connect_before", slow)
    began = time.monotonic()
    assert _first_error(addressed, "drip") == "unreachable"
    assert addressed.calls[1:] == [] and time.monotonic() - began < 4.0


def test_a_redirect_of_the_small_question_never_carries_the_token(slow_reader):
    other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _EarlyReader)
    other.calls, other.deaf = [], False
    thread = threading.Thread(target=other.serve_forever)
    thread.start()
    try:
        slow_reader.elsewhere = f"http://127.0.0.1:{other.server_address[1]}/v1/read"
        assert _first_error(slow_reader, "redirect") == "unreachable"
        assert other.calls == []
    finally:
        other.shutdown()
        thread.join()
        other.server_close()


class _TakesTheSend(http.server.BaseHTTPRequestHandler):
    """A reader that takes the send whole, loses the answer, and refuses the token of the small question."""

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.paths.append(self.path)
        if self.path.endswith("/v1/read"):
            self.wfile.write(b"HTTP/1.0 401 x\r\nContent-Length: 2\r\n\r\nno")

    def do_GET(self):
        self.send_error(404)

    def log_message(self, *args):
        pass


def test_a_send_that_may_have_arrived_is_unknown_not_unauthorized(slow_reader, monkeypatch):
    slow_reader.RequestHandlerClass = _TakesTheSend
    monkeypatch.setattr(local_reader, "SUBMIT_LOST", 0.5)
    (config.paths().etc / local_reader.TOKEN_FILE).write_text("wrong\n")
    setup(slow_reader.url, {"server": True, "local_intake": True})
    with pytest.raises(local_reader.LocalReaderError) as e:
        local_reader.feedback_submit(config.load(), [{"id": "a", "revision": 1, "digest": "d"}], poll_interval=0.05)
    assert e.value.code == "unknown"
    assert slow_reader.paths == ["/v1/feedback/submit/reviewed"]        # the small question was not asked


def test_a_claude_call_that_never_reached_it_gives_its_read_back(sm, fake_reader):
    """Note 3: local unsure, Claude unreachable: the unsure local answer is returned and the cap ticket refunded."""
    url, data = fake_reader
    setup(url)
    data["read"] = lrf.reply(confidence=0.4)
    cap = Cap()
    out = intake.read_labels(sm, [JPEG], "", None, FakeClaude(raises=anthropic.APIConnectionError(request=None)),
                             charge=cap.charge)
    assert out["reader"] == "local" and cap.taken == 1 and cap.refunded == 1


# ---------- the reader's token from the page and the CLI ----------

def test_the_page_sets_and_removes_the_reader_token_with_the_code(env, caplog):
    from test_setup_page import Helper, client, make, post
    app = make(env, Helper())
    c = client(app)
    assert post(c, "local_intake_token", {"token": "tok-secret-1"}, code=None).status_code in (401, 403)
    assert not (config.paths().etc / local_reader.TOKEN_FILE).exists()
    with caplog.at_level(logging.INFO):
        r = post(c, "local_intake_token", {"token": "tok-secret-1"})
    assert r.status_code == 200 and r.json() == {"ok": True, "set": True} and "tok-secret-1" not in r.text
    assert (config.paths().etc / local_reader.TOKEN_FILE).read_text().strip() == "tok-secret-1"
    assert "tok-secret-1" not in caplog.text
    state = c.get("/setup/api/state")
    assert state.json()["local_intake_token"]["set"] is True and "tok-secret-1" not in state.text
    assert post(c, "local_intake_token", {"token": "has space"}).status_code == 400
    assert post(c, "local_intake_token/remove", {}).json() == {"ok": True, "set": False}
    assert not (config.paths().etc / local_reader.TOKEN_FILE).exists()


def test_the_cli_sets_the_reader_token_hidden(monkeypatch, capsys):
    from spoolwarden import cli
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(secret_input, "ask", lambda prompt: "tok-cli-2")
    assert cli.main(["local-intake", "token"]) == 0
    out = capsys.readouterr()
    assert "tok-cli-2" not in out.out + out.err
    assert (config.paths().etc / local_reader.TOKEN_FILE).read_text().strip() == "tok-cli-2"
    monkeypatch.setattr(secret_input, "ask", lambda prompt: "two words")
    assert cli.main(["local-intake", "token"]) == 1
    assert cli.main(["local-intake", "token", "--remove"]) == 0
    assert not (config.paths().etc / local_reader.TOKEN_FILE).exists()


def test_a_reader_that_needs_a_token_says_where_to_set_it(fake_reader):
    url, data = fake_reader
    data["health"] = {**data["health"], "auth_required": True}
    assert "set it on the setup page" in local_reader_health(url)["error"]


def test_the_cli_token_needs_root(monkeypatch, capsys):
    from spoolwarden import cli
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    monkeypatch.setattr(cli.context, "_is_root", lambda: False)
    assert cli.main(["local-intake", "token"]) == 3 and "administrator rights" in capsys.readouterr().err


# ---------- testing an address before it is saved ----------

TEST = "settings/local-intake/test"


def _ask(c, body, **kw):
    from test_setup_page import post
    return post(c, TEST, body, **kw)


def _page(env):
    from test_setup_page import Helper, client, make
    return client(make(env, Helper()))


def test_a_saved_and_an_unsaved_address_answer_the_same(fake_reader, env):
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    c = _page(env)
    saved = c.get("/setup/api/settings/local-intake").json()
    assert saved["ok"] and saved["url"] == url
    assert _ask(c, {"url": url, "tier": "auto"}).json() == {**saved, "url": url}
    other = lrf.new_data()
    other["health"] = {**other["health"], "module_version": "9.9.9"}
    from conftest import _serve
    for url2 in _serve(lrf.app(other)):
        got = _ask(c, {"url": url2 + "/", "tier": "cpu"}).json()
        assert got["ok"] and got["version"] == "9.9.9" and got["url"] == url2
    assert c.get("/setup/api/settings/local-intake").json()["url"] == url


def test_an_unsaved_address_that_does_not_answer_or_answers_wrongly(fake_reader, dead_url, env):
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    c = _page(env)
    r = _ask(c, {"url": dead_url}).json()
    assert not r["ok"] and "does not answer" in r["error"] and r["url"] == dead_url
    data["health"] = {**data["health"], "api_version": "2.0"}
    assert "API version" in _ask(c, {"url": url}).json()["error"]
    data["health"] = {**data["health"], "api_version": "1.0", "status": "degraded"}
    r = _ask(c, {"url": url}).json()
    assert r["ok"] and r["degraded"] and "gpu: no CUDA device" in r["error"]
    data["health_status"] = 500
    assert not _ask(c, {"url": url}).json()["ok"]


def test_a_bad_address_tier_or_a_module_that_is_off_is_refused(fake_reader, env):
    url, _ = fake_reader
    setup(url, {"server": True, "local_intake": True})
    c = _page(env)
    for bad in ("", "gpu-box:7915", "ftp://h:1", "http://h:1/v1", "http://"):
        assert _ask(c, {"url": bad}).status_code == 400, bad
    assert _ask(c, {"url": url, "tier": "tpu"}).status_code == 400
    setup(url, {"server": True, "ai_intake": True})
    assert _ask(_page(env), {"url": url}).status_code == 409


def test_testing_an_address_stores_nothing(fake_reader, env, tmp_path):
    url, _ = fake_reader
    setup(url, {"server": True, "local_intake": True})
    before = config.load()
    files = sorted(p.name for p in (tmp_path / "etc").iterdir())
    from conftest import _serve
    for url2 in _serve(lrf.app(lrf.new_data())):
        assert _ask(_page(env), {"url": url2, "tier": "gpu"}).json()["ok"]
    assert config.load() == before and config.load()["local_intake"] == {"url": url, "tier": "auto"}
    # the code check keeps its own lockout bookkeeping; nothing else is written (no token, no reader file)
    assert all(n.startswith("setup_lockout") for n in {p.name for p in (tmp_path / "etc").iterdir()} - set(files))


def _spy():
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, RedirectResponse
    from starlette.routing import Route
    seen = []

    async def health(request):
        seen.append(request.headers.get("authorization"))
        return JSONResponse(lrf.new_data()["health"])

    async def moved(request):
        seen.append("redirected")
        return RedirectResponse("/v1/health")

    return seen, Starlette(routes=[Route("/v1/health", health), Route("/other/v1/health", moved)])


def test_the_saved_token_is_not_sent_to_an_unsaved_address(fake_reader, env):
    url, _ = fake_reader
    setup(url, {"server": True, "local_intake": True})
    local_reader.write_token("s3cret-token")
    seen, spy = _spy()
    from conftest import _serve
    for url2 in _serve(spy):
        assert _ask(_page(env), {"url": url2}).json()["ok"]
    assert seen == [None]


def test_a_redirect_is_not_followed(env):
    from starlette.applications import Starlette
    from starlette.responses import RedirectResponse
    from starlette.routing import Route
    from conftest import _serve
    seen, spy = _spy()

    async def moved(request):
        seen.append("redirected")
        return RedirectResponse("/elsewhere/v1/health")
    spy.router.routes.insert(0, Route("/v1/health", moved))
    for url2 in _serve(spy):
        setup(url2, {"server": True, "local_intake": True})
        r = _ask(_page(env), {"url": url2}).json()
    assert not r["ok"] and "HTTP 307" in r["error"] and seen == ["redirected"]


def test_the_address_test_needs_the_setup_code_and_the_origin(fake_reader, env):
    from test_setup_page import H
    url, _ = fake_reader
    setup(url, {"server": True, "local_intake": True})
    c = _page(env)
    r = _ask(c, {"url": url}, code=None)
    assert r.status_code == 403 and "needs the setup code" in r.json()["error"]   # the guard gives no field here
    assert _ask(c, {"url": url}, code="0000-0000").status_code == 403
    r = _ask(c, {"url": url}, headers={**H, "Origin": "https://evil.example"})
    assert r.status_code == 403 and r.json()["error"] == "bad origin"
    assert c.get("/setup/api/" + TEST).status_code in (404, 405)


def test_feedback_image_and_async_submit_poll(fake_reader):
    url, data = fake_reader
    setup(url, {"server": True, "local_intake": True})
    cfg = config.load()
    lrf.feedback_health(data)
    added = local_reader.feedback_add(cfg, [b"JPEGDATA"], {"vendor": "X"}, {"vendor": "SUNLU"}, "fix")
    eid = added["id"]
    assert local_reader.feedback_image(cfg, eid, 0) == b"JPEGDATA"
    res = local_reader.feedback_submit(cfg, local_reader.feedback_list(cfg)["entries"], poll_interval=0.05)
    assert res["state"] == "completed" and res["submitted_count"] == 1 and data["queue"] == []
    # Polling error state surfaces upload_failed
    local_reader.feedback_add(cfg, [b"JPEG2"], {"vendor": "X"}, {"vendor": "eSUN"}, "fix2")
    data["submit"] = (502, "feedback_upload_failed")
    with pytest.raises(local_reader.LocalReaderError) as ei:
        local_reader.feedback_submit(cfg, local_reader.feedback_list(cfg)["entries"], poll_interval=0.05)
    assert ei.value.code == "upload_failed"
