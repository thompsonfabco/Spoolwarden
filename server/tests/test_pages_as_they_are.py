"""The setup page and the phone page tell five states as they are: the inventory in maintenance, notifications the Hub has
forgotten, a "#10" search of the running-low list, an emptied spool, and a database that is busy again while a probe is out."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("mcp")

from moved_store_fixtures import moved_pg  # noqa: E402,F401 - fixture
from spoolwarden import alerts_api, config, inventory, modules, storage  # noqa: E402
from spoolwarden.bridge import registry  # noqa: E402
from spoolwarden.inventory import AddFailed, AddResult  # noqa: E402
from spoolwarden.inventory_client import MAINTENANCE_CODE, InventoryClient, InventoryError  # noqa: E402
from spoolwarden.setup_console import history_tab  # noqa: E402
from spoolwarden.web import mcp_tools, push  # noqa: E402
from spoolwarden.web.errors import UnknownSubscription  # noqa: E402
from test_setup_page import CODE, H, Helper, client, env, make, post  # noqa: E402,F401
from test_storage_api import body_of, listing  # noqa: E402
from test_w01_t04_5_push import _as, signed_in, sub  # noqa: E402,F401
from test_web_app_audit import PrintersKit, _drive, _serve_printers, served_printers, served_web  # noqa: E402,F401
from test_web_printers import H as WEB_H, P, PUBLIC, FakeKit, make_app, signed  # noqa: E402
from test_web_tools import RULES, item  # noqa: E402

SENTENCE = "The inventory is being maintained. Try again in a minute."  # the catalogue's words for that refusal


def _refusal(status: int = 503, code: str = MAINTENANCE_CODE) -> InventoryError:
    return InventoryError(f"inventory GET /x -> {status}: no", status=status, body={"code": code} if code else {})


def _fail_inventory(monkeypatch, error: InventoryError) -> None:
    def request(*_a, **_k):
        raise error
    monkeypatch.setattr(InventoryClient, "_request", request)


# ---------- a: a maintenance refusal on the setup page ----------

@pytest.fixture
def hub(env, fake_inventory):  # noqa: F811
    cfg = config.load()
    modules.native_settings(cfg)      # again: the fake now answers at the built-in inventory's address
    config.save(cfg)
    storage.save(listing())
    registry.upsert(registry.Printer("00M00A000000001", "Workshop X1", "X1C", "192.0.2.40", "12345678", True))
    return client(make(env, Helper()))


def _get(hub, path: str):
    return hub.get("/setup/api/" + path, headers={**H, "X-Setup-Code": CODE})


def _import(hub, kind: str, text: str):
    return hub.post(f"/setup/api/import/{kind}?dry_run=0", content=text.encode(), headers={**H, "X-Setup-Code": CODE})


def _maintenance_reply(reply) -> dict:
    assert reply.status_code == 503, reply.text
    out = reply.json()
    assert out["code"] == "inventory_maintenance" and out["error"] == SENTENCE, out
    return out


@pytest.mark.parametrize("path", ["spools", "inventory/vendors", "spools/low",
                                  "printers/00M00A000000001/care?matrix=1"],
                         ids=["spools", "inventory", "alerts", "printer_care"])
def test_a_tab_reading_an_inventory_in_maintenance_says_so(hub, monkeypatch, path):
    _fail_inventory(monkeypatch, _refusal())
    _maintenance_reply(_get(hub, path))


def test_a_storage_save_during_maintenance_says_so(hub, monkeypatch):
    body = body_of(_get(hub, "settings/storage").json(),
                   lambda rows: rows[1].update(name="Shelf renamed"))
    _fail_inventory(monkeypatch, _refusal())
    _maintenance_reply(post(hub, "settings/storage", body))


@pytest.mark.parametrize("call", ["undo", "import"])
def test_the_history_tab_says_maintenance(hub, monkeypatch, call):
    def fail(*_a, **_k):
        raise _refusal()
    monkeypatch.setattr(history_tab, "_call_undo" if call == "undo" else "_call_import", fail)
    _maintenance_reply(post(hub, "events/1/undo") if call == "undo" else _import(hub, "spools", "a\n1\n"))


def test_a_locations_import_during_maintenance_says_so(hub, monkeypatch):
    exported = _get(hub, "export/locations.csv")
    assert exported.status_code == 200, exported.text
    changed = exported.text.replace("Storage box ,", "Box ,")
    assert changed != exported.text, exported.text
    _fail_inventory(monkeypatch, _refusal())      # a renamed set of containers needs the spools, so the inventory is asked
    _maintenance_reply(_import(hub, "locations", changed))


def test_a_partly_done_add_keeps_its_spool_numbers(hub, monkeypatch):
    def fail(*_a, **_k):
        raise AddFailed("adding failed", AddResult(spool_ids=[41, 42])) from _refusal()
    monkeypatch.setattr(history_tab, "_call_import", fail)
    assert _maintenance_reply(_import(hub, "spools", "a\n1\n"))["partial_spool_ids"] == [41, 42]


@pytest.mark.parametrize("error,status", [(InventoryError("no answer", status=None), 502),
                                          (_refusal(409, ""), 502)], ids=["silent", "refused"])
def test_a_silent_inventory_and_a_refused_change_answer_as_before(hub, monkeypatch, error, status):
    _fail_inventory(monkeypatch, error)
    reply = _get(hub, "spools/low")
    assert reply.status_code == status and reply.json().get("code") != "inventory_maintenance", reply.text


# ---------- b: the Hub's "not known", and what the page does with it ----------

def test_the_file_store_names_an_unknown_subscription(tmp_path):
    store = push.Store(tmp_path / "push.xml")
    with pytest.raises(UnknownSubscription) as unknown:
        store.preferences(sub(), {})
    store.add(sub())
    with pytest.raises(UnknownSubscription) as other_keys:
        store.preferences(sub(keys={"p256dh": "other", "auth": "a9"}), {})
    assert unknown.value.code == other_keys.value.code == "unknown_subscription"


def test_the_web_app_answers_the_code(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    config.save({"modules": {**{n: True for n in modules.MODES["server"]}, "web": True},
                 "web": {"public_url": PUBLIC, "lan": ["192.168.1.0/24"]}})
    monkeypatch.setattr(push, "available", lambda: True)
    monkeypatch.setattr(push.Feed, "start", lambda self: None)
    pushapp = make_app(tmp_path, FakeKit(), push=True)
    body = {"subscription": {"endpoint": sub()["endpoint"], "keys": {"p256dh": "k", "auth": "a"}}}
    reply = signed(pushapp).post(P + "/push/preferences", json=body, headers=WEB_H)
    assert reply.status_code == 400 and reply.json()["code"] == "unknown_subscription", reply.text


def test_the_hub_database_answers_the_same_code(signed_in):  # noqa: F811
    c = signed_in
    unknown = _as(c, "preferences", "tok-ann", subscription=sub())
    assert _as(c, "add", "tok-ann", subscription=sub()).status_code == 200
    assert _as(c, "preferences", "tok-ann", subscription=sub()).status_code == 200
    other_keys = _as(c, "preferences", "tok-ann", subscription=sub(keys={"p256dh": "other", "auth": "a9"}))
    for reply in (unknown, other_keys):
        assert reply.status_code == 400 and reply.json()["error"] == "unknown_subscription", reply.text


# A stand-in for the push manager and the Hub's push routes: `__push.mode` is what the Hub answers about the subscription,
# `log` what the page posted to change it, `held` what the Hub keeps.
PUSH_STAND_IN = """
window.__push = { mode: "known", log: [], held: new Set(), sub: null, asked: 0 };
{
  const hub = window.__push;
  const make = (endpoint, key) => ({ endpoint, options: { applicationServerKey: new Uint8Array(key).buffer },
    toJSON: () => ({ endpoint }), unsubscribe: async () => { hub.log.push("browser-unsubscribe " + endpoint); hub.sub = null; } });
  hub.make = make;
  hub.sub = make("old", [9, 9, 9]);      // at load the Hub has another key ([1, 2, 3]) than this one was made with
  const reg = { scope: location.origin + "/intake", active: {}, pushManager: {
    getSubscription: async () => hub.sub,
    subscribe: async (o) => { hub.log.push("browser-subscribe"); return (hub.sub = make("new", o.applicationServerKey)); } } };
  const sw = navigator.serviceWorker;
  sw.getRegistrations = async () => [reg]; sw.getRegistration = async () => reg; sw.register = async () => reg;
  Object.defineProperty(sw, "ready", { get: () => Promise.resolve(reg) });
  Object.defineProperty(Notification, "permission", { get: () => "granted" });
  Notification.requestPermission = async () => "granted";
  const real = window.fetch;
  const answer = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  window.fetch = async (u, o) => {
    const at = String(u).indexOf("/printers/push/");
    if (at < 0) return real(u, o);
    const what = String(u).slice(at + 15), body = o && o.body ? JSON.parse(o.body) : {};
    if (what === "key") return answer({ key: "AQID" });
    if (what === "preferences") {
      hub.asked++;
      if (hub.mode === "cut") throw new TypeError("Failed to fetch");
      if (hub.mode === "503") return answer({ error: "the database is busy" }, 503);
      if (hub.mode === "unknown") return answer({ error: "Subscription is unavailable.", code: "unknown_subscription" }, 400);
      return answer({ schedule: {}, conditions: [] });
    }
    hub.log.push(what + " " + (body.endpoint || body.subscription.endpoint));
    if (what === "subscribe") hub.held.add(body.subscription.endpoint); else hub.held.delete(body.subscription.endpoint);
    return answer({ ok: true });
  };
}
"""

# The alerts panel in each of the Hub's answers, then one tap.
PANEL = """
const hub = window.__push, seen = {};
await until(() => window.alertsPanel, "the alerts panel");
await sleep(500);
hub.log = []; hub.held = new Set(["old"]);
const early = alertsPanel(); document.body.append(early);
await until(() => hub.log.includes("browser-unsubscribe old"), "the old subscription dropped at load"); await sleep(300);
seen.stale = { on: $(".toggle__input", early).checked, state: text($(".alerts__state", early)), log: [...hub.log], held: [...hub.held] };
early.remove();
hub.sub = hub.make("old", [1, 2, 3]); hub.log = [];      // from here: a subscription of the Hub's key
for (const mode of ["known", "503", "cut", "unknown"]) {
  hub.mode = mode;
  const panel = alertsPanel(); document.body.append(panel);
  const asked = hub.asked;
  await until(() => hub.asked > asked, "the panel asks the Hub"); await sleep(600);
  seen[mode] = { on: $(".toggle__input", panel).checked, state: text($(".alerts__state", panel)) };
  if (mode !== "unknown") panel.remove();
}
seen.beforeTap = [...hub.log];
hub.sub.options.applicationServerKey = new Uint8Array([9, 9, 9]).buffer;      // the Hub's key has changed by the tap
hub.mode = "known"; hub.held = new Set(["old"]);
$(".toggle__input", document.body.lastElementChild).click();
await until(() => hub.log.includes("subscribe new"), "the new subscription");
seen.afterTap = [...hub.log]; seen.held = [...hub.held];
return seen;
"""


@pytest.mark.browser_audit
def test_the_switch_is_off_only_when_the_hub_says_it_does_not_know_the_browser(served_printers, tmp_path):
    init = PUSH_STAND_IN + 'localStorage.setItem("spoolwarden.push_language", "en");'      # no language change here
    out = _drive(served_printers, tmp_path, PANEL, 1280, "light", init_js=init)
    stale = out["stale"]     # the Hub changed its key: the browser and the Hub drop the subscription, and the page says why
    assert not stale["on"] and "Switch them on again." in stale["state"], json.dumps(out)
    assert stale["log"] == ["unsubscribe old", "browser-unsubscribe old"] and stale["held"] == [], json.dumps(out)
    for mode in ("known", "503", "cut"):
        assert out[mode]["on"], json.dumps(out)
    assert not out["unknown"]["on"], json.dumps(out)
    assert "The Hub no longer knows this browser's notifications. Switch them on again." in out["unknown"]["state"]
    assert out["beforeTap"] == [], json.dumps(out)
    assert out["afterTap"] == ["unsubscribe old", "browser-unsubscribe old", "browser-subscribe", "subscribe new"]
    assert out["held"] == ["new"], json.dumps(out)


# The panel opened again after a dropped subscription, then after the switch was used.
AGAIN = """
window.__push.sub = window.__push.make("old", [9, 9, 9]);      // of an earlier key
const look = async () => {
  const panel = alertsPanel(); document.body.append(panel); await sleep(1200);
  const seen = text($(".alerts__state", panel)); return [panel, seen];
};
const [first, dropped] = await look(); first.remove();
const [second, again] = await look();
$(".toggle__input", second).click();
await until(() => window.__push.log.includes("subscribe new"), "the new subscription"); await sleep(600);
second.remove(); window.__push.sub = null;
const [, after] = await look();
return { dropped, again, after };
"""


@pytest.mark.browser_audit
def test_why_the_switch_is_off_is_said_until_it_is_used(served_printers, tmp_path):
    init = PUSH_STAND_IN + 'localStorage.setItem("spoolwarden.push_language", "en");'
    out = _drive(served_printers, tmp_path, AGAIN, 1280, "light", init_js=init)
    assert "Switch them on again." in out["dropped"] and "Switch them on again." in out["again"], out
    assert "Switch them on again." not in out["after"], out


# What a load after a language change posts.
LANGUAGE = """
await until(() => window.__push.asked, "the language change to ask the Hub");
await sleep(800);
return { log: window.__push.log };
"""


@pytest.mark.browser_audit
def test_a_language_change_does_not_subscribe_a_forgotten_browser(served_printers, tmp_path):
    init = (PUSH_STAND_IN + 'window.__push.sub = window.__push.make("old", [1, 2, 3]);'      # of the Hub's key
            'window.__push.mode = "unknown"; localStorage.setItem("spoolwarden.push_language", "xx");')
    out = _drive(served_printers, tmp_path, LANGUAGE, 1280, "light", init_js=init)
    assert out["log"] == []


# ---------- c and d: the phone page's spool list ----------

def _spool(url: str, **kw) -> int:
    sm = InventoryClient(url)
    return sm.post("spool", {"filament_id": sm.get("filament")[0]["id"], **kw})["id"]


# The Spools tab's own search field, typed into once the list has loaded.
SEARCH = """
location.hash = "#spools";
const box = await until(() => $(".spools__search input"), "the search field");
const go = () => box.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
const rows = () => [...document.querySelectorAll(".spools__row")].map(text);
await until(() => rows().length, "the list to load"); await sleep(800);      // a search typed while it loads is not taken
const look = async (q) => { box.value = q; go(); await sleep(1200); return rows(); };
"""


class LowKit(PrintersKit):
    """The fake Hub, with the running-low list read from the fake inventory."""

    def get(self, path):
        if path == "/api/spools/low":
            return alerts_api.low_view(InventoryClient(self.inventory))
        return super().get(path)


@pytest.fixture
def served_low(tmp_path, monkeypatch, fake_inventory):
    monkeypatch.setattr(LowKit, "inventory", fake_inventory, raising=False)
    running = _serve_printers(tmp_path, monkeypatch, fake_inventory, LowKit)
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


@pytest.mark.browser_audit
def test_a_number_with_a_hash_finds_that_spool_in_the_running_low_list(served_low, fake_inventory, tmp_path):
    made = 0
    while made < 9:
        made = _spool(fake_inventory, location="Rack 1", remaining_weight=900)
    assert [_spool(fake_inventory, location=at, remaining_weight=40) for at in ("Rack A", "Rack 10", "Shelf # 10")] \
        == [10, 11, 12]
    script = SEARCH + """
    (await until(() => [...document.querySelectorAll(".spools__low:not(.hidden)")].find((b) => text(b).startsWith("Running low")), "the running-low button")).click(); await sleep(800);
    return { hash: await look("#10"), plain: await look("10"), spaced: await look("# 10") };
    """
    out = _drive(served_low, tmp_path, script, 1280, "light")
    assert len(out["hash"]) == 1 and "Rack A" in out["hash"][0], json.dumps(out)
    assert any("Rack 10" in r for r in out["plain"]) and any("Rack A" in r for r in out["plain"]), json.dumps(out)
    assert len(out["spaced"]) == 1 and "Shelf # 10" in out["spaced"][0], json.dumps(out)


@pytest.mark.browser_audit
@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_an_emptied_spool_reads_empty_and_a_spool_at_zero_grams_reads_zero(served_web, fake_inventory, tmp_path):
    gone = _spool(fake_inventory, location="Rack 1", remaining_weight=0, archived=True)
    zero = _spool(fake_inventory, location="Rack 1", remaining_weight=0)
    script = SEARCH + f"""return {{ gone: await look("#{gone}"), zero: await look("#{zero}") }};"""
    out = _drive(served_web.url, tmp_path, script, 1280, "light")
    assert len(out["gone"]) == 1 and "Empty" in out["gone"][0] and "0 g" not in out["gone"][0], json.dumps(out)
    assert len(out["zero"]) == 1 and "0 g" in out["zero"][0] and "Empty" not in out["zero"][0], json.dumps(out)


def test_find_spools_says_which_spool_is_emptied(env, fake_inventory):  # noqa: F811
    sm = InventoryClient(fake_inventory)
    sm.ensure_fields()
    tools = mcp_tools.Tools(sm)
    gone, full = inventory.add_spools(sm, [item(count=2)], RULES, dry=False).spool_ids
    sm.patch(f"spool/{gone}", {"remaining_weight": 0, "archived": True})
    spool = lambda n: tools.find_spools(f"#{n}")["filaments"][0]["spools"][0]  # noqa: E731
    assert spool(gone)["emptied"] is True and spool(full)["emptied"] is False


# ---------- e: a probe that answers after the database said it is busy again ----------

# Answers "database busy" or holds the probe back, on demand.
BUSY_STAND_IN = """
window.__db = { busy: false, hold: false, release: null };
{
  const db = window.__db, real = window.fetch;
  window.fetch = (u, o) => {
    if (!String(u).includes("/api/")) return real(u, o);
    if (db.hold && String(u).includes("/api/vendors"))
      return new Promise((done) => { db.release = () => done(new Response("[]", { headers: { "Content-Type": "application/json" } })); });
    if (db.busy) return Promise.resolve(new Response(JSON.stringify({ error: "ent_db_unavailable", reason: "pool_exhausted" }),
      { status: 503, headers: { "Content-Type": "application/json" } }));
    return real(u, o);
  };
}
"""

# A probe whose good answer comes after a newer busy one.
SLOW_PROBE = """
const db = window.__db, banner = () => $(".ent-db-banner"), busy = () => api("storage").catch(() => {});
await sleep(1500);
db.busy = true; await busy(); await until(banner, "the busy banner");
db.busy = false; db.hold = true; $("button", banner()).click(); await until(() => db.release, "the probe");
db.busy = true; await busy();
db.release(); await sleep(600);
const stayed = !!banner();
db.busy = false; db.hold = false; $("button", banner() || document.body).click();
await until(() => !banner(), "the next good probe to take the banner away");
return { stayed };
"""


@pytest.mark.browser_audit
@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_a_probe_answered_before_the_last_busy_answer_leaves_the_banner(served_web, tmp_path):
    out = _drive(served_web.url, tmp_path, SLOW_PROBE, 1280, "light", init_js=BUSY_STAND_IN)
    assert out["stayed"], json.dumps(out)
