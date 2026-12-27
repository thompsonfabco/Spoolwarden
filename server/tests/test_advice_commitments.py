"""EI-8 (STAB-05): the stock advice subtracts the filament reserved for print jobs, from the database to the page."""
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import enterprise_seal
from fakes.workshop_hub import hub_app  # noqa: F401 -- a Hub without Enterprise, inventory in its file
from spoolwarden import config, events, helper, inventory_identity, pairing, setup_page
from spoolwarden.enterprise import policy, rbac, sessions, store, users
from spoolwarden.enterprise.store import migrate
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.repos import production_reservations as repo
from spoolwarden.events import sink
from spoolwarden.inventory_backends import configured_client
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.inventory_identity import observation
from spoolwarden.inventory_port import inventory_provider
from spoolwarden.setup_console import inventory_advice_tab
from test_enterprise_pg_job_lifecycle import _session
from test_enterprise_pg_migrations import _fresh_owner_db
from test_enterprise_pg_reservations import _plan_and_assign, _ready_assignment
from test_hub_analytics import _drive
from test_hub_page_audit import _serve
from test_hub_presets_ui import AsHttps
from test_print_management_uploads import uploads  # noqa: F401 -- Enterprise and Print Management on a database

_STRINGS = Path(__file__).parents[2] / "strings"  # the page's texts, one file a language
_PRODUCT = {"id": 3, "name": "PETG black", "material": "PETG", "color_hex": "000000"}  # the product of spool 7
# 90 g of print reserve 100 g: the reservation adds 10 percent or 10 g, whichever is more
_CHANNELS = [{"channel": 0, "material": "PETG", "color": "black", "estimated_print_g": 90, "estimated_purge_g": 0}]


def _serve_stock(monkeypatch, stock):
    """Let the inventory answer the advice with one product and the spool row `stock` (read at each call)."""
    def fetch(client, method, path, body=None):
        assert method == "GET" and path in ("filament", "spool"), (method, path)
        return [dict(_PRODUCT)] if path == "filament" else [dict(stock)]
    monkeypatch.setattr(InventoryClient, "_request", fetch)


def _reserve(owner, pg_store, monkeypatch, name="other-person"):
    """A real reservation of 100 g on spool 7 (300 g, mark "birth") for a job of `name`; the stock the advice reads."""
    uid, token = _session(owner, name)
    plate, body, _ = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=300, material_channels=_CHANNELS)
    result = _plan_and_assign(pg_store["service"].write, token, uid, plate, body)
    assert result["outcome"] == "ok", result
    assert owner.execute("SELECT sum(reserved_g) FROM production.material_reservation").fetchone() == (100,)
    stock = {"id": 7, "registered": "birth", "location": "A1", "remaining_weight": 300, "archived": False,
             "filament": dict(_PRODUCT)}
    _serve_stock(monkeypatch, stock)
    return uid, token, plate, body, stock


def _authority():
    return inventory_identity.authority_id(config.load())


def _rank(grams):
    return inventory_advice_tab.perform("rank", {"authority": _authority(), "filament_id": 3, "grams": grams})


def _copies():
    tool = {"filament_id": 3, "part_g": 90, "fixed_purge_g": 0, "purge_per_copy_g": 0, "support_per_copy_g": 0,
            "profile_confirmed": True}
    return inventory_advice_tab.perform("coverage", {"authority": _authority(), "tools": [tool]})


def _usable(answer):
    """(usable grams, reserved grams) of the one spool in a rank answer."""
    (row,) = answer["eligible"] + answer["excluded"]
    return row["usable_g"], row["committed_g"]


def test_a_reservation_is_taken_off_the_usable_stock_and_comes_back_when_released(uploads, pg_store, monkeypatch):
    owner = uploads[1]
    uid, token, plate, body, _ = _reserve(owner, pg_store, monkeypatch)
    over = _rank(250)
    assert not over["eligible"] and over["excluded"][0]["reason"] == "insufficient_mass"
    assert _usable(over) == (200, 100)
    assert over["basis"] == "net_other_commitments" and over["reserved"] == "net"
    assert [row["id"] for row in _rank(150)["eligible"]] == [7]
    report = _copies()
    (tool,) = report["tools"]
    assert tool["available_g"] == 200 and report["copies"] == 2 and report["basis"] == "net_other_commitments"
    assert tool["allocation"] == [{"id": 7, "grams": 200, "match": "exact", "committed_g": 100}]

    revision = owner.execute("SELECT revision FROM production.plate WHERE plate_id=%s", (plate,)).fetchone()[0]
    with pg_store["service"].write.user(token, expected_user_id=uid) as (tx, _):
        released = repo.unassign(tx, plate, body["attempt_id"], revision, "not needed")
    assert released["outcome"] == "ok", released
    assert _usable(_rank(250)) == (300, 0) and _rank(250)["reserved"] == "net"


def test_an_uncertain_reservation_still_counts(uploads, pg_store, monkeypatch):
    owner = uploads[1]
    _reserve(owner, pg_store, monkeypatch)
    owner.execute("UPDATE production.material_reservation SET state='uncertain'")
    assert owner.execute("SELECT uncertain_count FROM production.spool_guard").fetchone() == (1,)
    assert _usable(_rank(250)) == (200, 100)


def test_another_registration_or_inventory_does_not_count(uploads, pg_store, monkeypatch):
    owner = uploads[1]
    *_, stock = _reserve(owner, pg_store, monkeypatch)
    owner.execute("INSERT INTO production.spool_guard(authority_id,spool_id,registration_marker,outstanding_g) "
                  "VALUES('another-inventory','7','birth',250)")
    assert _usable(_rank(150)) == (200, 100)
    stock["registered"] = "a later spool with the same number"
    assert _usable(_rank(250)) == (300, 0)


def test_the_function_answers_only_a_verified_context_and_the_service_reader(uploads, pg_store, pg_role_conn,
                                                                            monkeypatch):
    owner = uploads[1]
    _reserve(owner, pg_store, monkeypatch)
    authority = _authority()
    query = "SELECT * FROM ctx.production_commitments(%s)"
    assert pg_role_conn("sw_service_r", autocommit=True).execute(query, (authority,)).fetchall() == []
    with store.get("service").read.task("status") as tx:
        tx.cur.execute(query, (authority,))
        assert [c.name for c in tx.cur.description] == [
            "spool_id", "registration_marker", "outstanding_g", "uncertain_count"]
        assert tx.cur.fetchall() == [("7", "birth", 100, 0)]
    for role in ("sw_web_r", "public"):
        assert owner.execute("SELECT has_function_privilege(%s,'ctx.production_commitments(text)','EXECUTE')",
                             (role,)).fetchone() == (False,), role


def test_a_stock_reader_sees_the_total_of_another_persons_job_and_nothing_else(uploads, pg_store, monkeypatch,
                                                                              tmp_path, caplog):
    owner = uploads[1]
    uid, _, plate, body, _ = _reserve(owner, pg_store, monkeypatch)
    private = [uid, str(plate), body["attempt_id"], str(body["printer_id"]), "other-person",
               *(str(v) for v in owner.execute("SELECT reservation_id, attempt_id FROM production.material_reservation"
                                               ).fetchone()),
               str(owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s", (plate,)).fetchone()[0])]
    pairing.make_cert("workshop-hub", [], config.paths().etc)
    enterprise_seal.fast_scrypt(monkeypatch)
    sessions.clear_rate_limits()
    monkeypatch.setattr(events, "_is_root", lambda: False)
    monkeypatch.setattr(sink, "_is_root", lambda: False)
    rules = policy.load_policy()
    rules["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True, setup_code_fallback=False)
    policy.save_policy(rules)
    rbac.create_role("stock_reader", "Stock reader", sections={}, functions={"spools.inventory": rbac.RO})
    reader = users.create_user("stockreader", "stock_reader", password="temporary-fixture-password-123")
    token, _ = enterprise_seal.mint_test_session(reader)
    base = "https://workshop-hub:8710"
    app = Starlette(routes=setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"}).routes())
    caplog.set_level(logging.DEBUG)
    with TestClient(app, base_url=base, client=("127.0.0.1", 5000)) as hub:
        hub.headers.update({"Origin": base})
        hub.cookies.set(sessions.SESSION_COOKIE, token)
        reply = hub.post("/setup/api/spools/advice/rank",
                         json={"authority": _authority(), "filament_id": 3, "grams": 250})
    assert reply.status_code == 200, reply.text
    assert _usable(reply.json()) == (200, 100) and reply.json()["reserved"] == "net"
    for secret in private:
        assert secret not in reply.text and secret not in caplog.text, secret


def test_the_migration_goes_up_and_down_over_the_schema_of_0_8_2_with_rows(pg_cluster, pg_template_db):
    name = "0086_w01_production_commitments.sql"
    up = (migrate.MIGRATIONS_DIR / name).read_text(encoding="utf-8")
    down = (migrate.MIGRATIONS_DIR.parent / "migrations_down" / name).read_text(encoding="utf-8")
    present = "SELECT to_regprocedure('ctx.production_commitments(text)') IS NOT NULL"
    rows = "SELECT outstanding_g FROM production.spool_guard"
    with _fresh_owner_db(pg_cluster) as (_, owner):
        assert migrate.run_migrations(owner, to_version=38, render=False, pre_dump=False) == 38  # 0.8.2
        owner.execute("INSERT INTO production.spool_guard(authority_id,spool_id,registration_marker,outstanding_g) "
                      "VALUES('inventory','7','birth',100)")
        owner.commit()
        migrate.run_migrations(owner, pre_dump=False)
        assert owner.execute(present).fetchone() == (True,) and owner.execute(rows).fetchall() == [(100,)]
        for script, there in ((down, False), (up, True)):
            owner.execute(script)
            owner.commit()
            assert owner.execute(present).fetchone() == (there,) and owner.execute(rows).fetchall() == [(100,)]


def _file_stock(monkeypatch, enterprise_on):
    """A Hub with its inventory in its file, one spool of 300 g, and the given Enterprise switch."""
    cfg = config.load()
    cfg["modules"]["enterprise"] = enterprise_on
    stock = {"id": 7, "registered": "birth", "location": "A1", "remaining_weight": 300, "archived": False,
             "filament": dict(_PRODUCT)}
    _serve_stock(monkeypatch, stock)
    body = {"authority": inventory_identity.authority_id(cfg), "filament_id": 3, "grams": 250}
    return cfg, body


def _no_database(monkeypatch):
    def down(process="service"):
        raise StoreUnavailable("no database", reason="test")
    monkeypatch.setattr(store, "get", down)


def test_a_database_that_does_not_answer_gives_physical_stock_and_says_so(hub_app, monkeypatch):
    cfg, body = _file_stock(monkeypatch, True)
    _no_database(monkeypatch)
    answer = inventory_advice_tab.perform("rank", body, cfg)
    assert answer["reserved"] == "unread" and answer["basis"] == "physical_stock"
    assert _usable(answer) == (300, 0)


@pytest.mark.parametrize("case", ["enterprise off", "demo"])
def test_without_reservations_no_database_is_asked(hub_app, monkeypatch, case):
    cfg, body = _file_stock(monkeypatch, case == "demo")
    asked = []
    monkeypatch.setattr(repo, "commitments", lambda authority: asked.append(authority) or [])
    if case == "demo":
        # only the advice is told of the demo: the demo's own files are not made here
        monkeypatch.setattr(inventory_advice_tab, "demo", SimpleNamespace(is_on=lambda: True))
    answer = inventory_advice_tab.perform("rank", body, cfg)
    assert not asked and answer["reserved"] == "none" and answer["basis"] == "physical_stock"
    assert _usable(answer) == (300, 0)


def _spools(cfg):
    """The spool rows of the Hub's inventory, as the advice reads them."""
    return inventory_provider(configured_client(cfg)).list_spools()


class _Language:
    """ASGI wrapper that asks for the page in one language, as the browser's own choice does."""

    def __init__(self, app, code):
        self.app = app  # the Hub page
        self.code = code  # the language every request asks for

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = [(k, v) for k, v in scope["headers"] if k != b"accept-language"]
            scope["headers"] = [*headers, (b"accept-language", self.code.encode())]
        await self.app(scope, receive, send)


# page script: ask for compatible spools and for the copy calculation; the texts and the sideways overflow
_PAGE = r"""
location.hash = "#spools";
const find = (label) => $$("button").find((b) => b.textContent.trim() === SW.t(label));
const panel = await until(() => $$("details.inventory-health").find((d) => text(d.querySelector("summary")) === SW.t("adv_title")), "the advice");
panel.open = true;
(await until(() => find("adv_rank"), "the search button")).click();
const ranked = await until(() => panel.querySelector("ol li"), "a ranked spool");
const out = { lang: document.documentElement.lang, row: text(ranked), top: text(ranked.closest("div").querySelector("p")) };
const coverage = $$("details", panel).find((d) => text(d.querySelector("summary")) === SW.t("adv_coverage"));
coverage.open = true;
$$('fieldset input[type="number"]', coverage).forEach((input, i) => { input.value = i ? "0" : "90"; });
$$('fieldset input[type="checkbox"]', coverage)[0].click();
find("adv_calculate").click();
const tool = await until(() => $$("p", coverage).find((p) => text(p).includes("#")), "the copy calculation");
out.tool = text(tool);
out.copyTop = text(tool.previousElementSibling);
out.overflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
return out;
"""


@pytest.mark.browser_audit
@pytest.mark.parametrize("lang,state", [("en", "net"), ("de", "net"), ("ru", "net"), ("en", "unread")])
def test_the_page_shows_usable_and_reserved_grams_at_390_px(hub_app, tmp_path, monkeypatch, lang, state):
    def reserved(cfg, authority):
        totals = [(str(r["id"]), observation(r).get("spool_registered"), 100, 0) for r in _spools(cfg)]
        return (totals, "net") if state == "net" else (None, "unread")

    monkeypatch.setattr(inventory_advice_tab, "_reserved", reserved)
    (spool,) = _spools(config.load())
    assert observation(spool).get("spool_registered"), spool
    running = _serve(_Language(AsHttps(hub_app[0]), lang), hub_app[1])
    try:
        out = _drive(running.url + "/setup", tmp_path, _PAGE, width=390)
    finally:
        running.stop()
    words = json.loads((_STRINGS / f"{lang}.json").read_text(encoding="utf-8"))
    words = words.get("strings", words)
    held = words["adv_reserved"].replace("{grams}", "100")
    top = words["adv_stock_net" if state == "net" else "adv_stock"]
    assert out["lang"] == lang and out["top"] == top and out["copyTop"] == top, out
    if state == "net":
        assert "520 g · " + held in out["row"] and "(520 g · " + held + ")" in out["tool"], out
    else:
        assert "620 g" in out["row"] and held not in out["row"] + out["tool"], out
    assert out["overflow"] <= 0, out
