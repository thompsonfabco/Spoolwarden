"""Rendered acceptance of palette data, grouped ratings, retained lineage and reviewed inventory operations."""
import io
import json
import zipfile

import httpx
import pytest

from spoolwarden import config, event_sink, events, tags, tagsources
from spoolwarden.inventory import observations
from spoolwarden.inventory_identity import authority_id
from spoolwarden.profiles import builds
from test_hub_inventory_panels import PRELUDE, _drive, hub, hub_app  # noqa: F401 -- disposable Hub and browser
from test_hub_spools import stock  # noqa: F401 -- persisted HTTP inventory records

pytestmark = pytest.mark.browser_audit  # Each check exercises the normal Hub through a real browser.


def test_inventory_palette_and_per_profile_rating_ranges(hub, spoolman_url, tmp_path):
    endpoint = spoolman_url + "/api/v1"
    product = httpx.get(endpoint + "/filament").raise_for_status().json()[0]
    unknown = httpx.post(endpoint + "/filament", json={"vendor_id": product["vendor"]["id"], "name": "Unrecorded",
                         "material": "PLA", "diameter": 1.75, "density": 1.24}).raise_for_status().json()
    httpx.post(endpoint + "/spool", json={"filament_id": unknown["id"], "remaining_weight": 500}).raise_for_status()
    for i, (nozzle, score) in enumerate(((0.4, 1), (0.4, 5), (0.6, 3), (0.6, 5))):
        observations.ratings(authority_id(config.load()), product,
                             {"entry": str(i), "printer": "Workshop X1", "preset": "Bench", "nozzle_mm": nozzle,
                              "conditions": "dry", "quality": score, "adhesion": score,
                              "stringing": score, "dimensions": score}, add=True)
    result = _drive(hub, tmp_path, PRELUDE + """
await ready("console"); await unlock();
const open = async title => {
  const summary = await until(() => $$("summary").find(el => text(el) === title), title);
  summary.click(); return summary.parentElement;
};
await open("Spool recommendations");
const palette = await open("Stock color palette");
$$("button", palette).find(el => text(el) === "Show colors").click();
const recorded = await until(() => $(".swatch", palette), "catalog swatch");
const unknown = $$("li", palette).find(el => el.textContent.startsWith("Unknown"));
const ratings = await open("Manual print ratings");
const product = $("select", ratings);
product.value = [...product.options].find(o => o.textContent.includes("PolyTerra")).value;
$$("button", ratings).find(el => text(el) === "Show observations").click();
await until(() => $$("h4", ratings).length === 2, "two recorded profiles");
return {swatch: recorded.getAttribute("aria-hidden"), recorded: text(recorded.parentElement),
  unknown: unknown?.innerText, unknownSwatch: !!unknown?.querySelector(".swatch"),
  note: palette.innerText.includes("Swatches show recorded colors"),
  ratings: $$("h4", ratings).map(h => h.parentElement.innerText)};
""")
    assert result["swatch"] == "true" and "#2B2B2E" in result["recorded"] and result["note"]
    assert "Unknown" in result["unknown"] and "Unrecorded" in result["unknown"] and not result["unknownSwatch"]
    for nozzle, median, bounds in (("0.4", "3", "1–5"), ("0.6", "4", "3–5")):
        row, = [row for row in result["ratings"] if nozzle + " mm" in row]
        assert "2 observations" in row and "Median and observed range" in row
        assert f"Adhesion (1–5) · {median} ({bounds})" in row


def test_hub_field_sources_displays_an_uploaded_slicer_edit(hub, tmp_path):
    import test_builds as tb
    import test_generate as tg
    from spoolwarden.bridge import registry
    from test_presets_updates import N04, _rebuild

    # The uploaded test system catalog has H2D parents. Register that exact model in this disposable Hub.
    registry.upsert(registry.Printer("S1", "H2D", "O1D", "192.0.2.41", "", True))
    sm = tb.FakeSm(json.loads(json.dumps(tb.SUNLU)))
    tb.synced(sm)
    first = _rebuild(sm, 1.24, tg.NOW + 2)
    name = N04
    with zipfile.ZipFile(io.BytesIO(builds.build_zip(first))) as archive:
        path = f"base/{name}.json"
        assert path in archive.namelist(), (archive.namelist()[:30], builds.manifest(first).get("problems"))
        generated = json.loads(archive.read(path))
    assert "filament_flow_ratio" in generated, sorted(generated)
    names = sorted(row["name"] for row in builds.manifest(first)["presets"])
    builds.record_installed(first, "a", ["base"], {"base": names})
    override = ["0.91"] * len(generated["filament_flow_ratio"])
    tb.tick()
    payload = tb._live_zip_of(first, edit={name: {"filament_flow_ratio": override}})
    builds.store_upload("live", io.BytesIO(payload), device_id="a", user_id="1")
    stamp = _rebuild(sm, 1.31, tg.NOW + 3)
    result = _drive(hub, tmp_path, PRELUDE + """
location.hash = "#presets"; await unlock();
const choose = await until(() => $$("button").find(el => text(el) === "Preset field sources"), "field sources");
choose.click();
const preset = await until(() => $$("select").find(el => [...el.options].some(o => o.value === NAME)), "preset list");
preset.value = NAME; preset.dispatchEvent(new Event("change", {bubbles:true}));
const row = await until(() => $$("dt").find(el => text(el) === "filament_flow_ratio" &&
  text(el.nextElementSibling) === "slicer_edit"), "edited flow ratio");
return {source: text(row.nextElementSibling), build: document.querySelector("main").innerText.includes(STAMP)};
""".replace("NAME", json.dumps(name)).replace("STAMP", json.dumps(stamp)))
    assert result == {"source": "slicer_edit", "build": True}


def test_mixed_tag_session_retries_only_refused_spool(hub, stock, monkeypatch, tmp_path):
    samples = iter([("AABBCCDD", 1), ("AABBCCDD", 1), ("11223344", 1),
                    ("11223344", tagsources.TAG_FRESH + 1), ("11223344", 1), ("11223344", 1)])
    scans = []

    def scan(cfg):
        uid, age = next(samples)
        scans.append(uid)
        return {"nfc_id": uid, "reader": "station", "age_seconds": age}

    monkeypatch.setattr(tagsources, "latest", scan)
    result = _drive(hub, tmp_path, PRELUDE + """
await ready("console"); await unlock();
for (const id of [2,3]) $(".spools-pick", rowOf(id)).click();
$$("button").find(el => text(el) === "Review selected spools").click();
const dlg = await until(() => $("dialog[open]"), "bulk review");
const op = $("select", dlg); op.value = "tag"; op.dispatchEvent(new Event("change"));
const row = id => $$("li", dlg).find(el => text($("strong", el)).startsWith("#" + id + " "));
const step = async (id, label, state) => {
  $$("button", row(id)).find(el => text(el) === label).click();
  await until(() => text($("strong", row(id))).includes(state), state);
};
await step(2, "Read latest tag", "Ready for confirmation");
await step(2, "Confirm this change", "Confirmed by readback");
await step(3, "Read latest tag", "Ready for confirmation");
await step(3, "Confirm this change", "Unavailable");
const sealed = $$("button", row(2)).every(b => b.disabled);
await step(3, "Read latest tag", "Ready for confirmation");
await step(3, "Confirm this change", "Confirmed by readback");
return {sealed, rows: $$("strong", dlg).map(text)};
""")
    assert result["sealed"] and all("Confirmed by readback" in row for row in result["rows"])
    assert len(scans) == 6
    for sid, raw in ((2, "AABBCCDD"), (3, "11223344")):
        row = httpx.get(f"{stock}/api/v1/spool/{sid}").raise_for_status().json()
        assert tags.stored(row) == tags.normalize_uid(raw) and not row.get("first_used")


def test_bulk_archive_keeps_spool_passport_reachable(hub, stock, tmp_path):
    origin = authority_id(config.load())
    sid = 11
    raw = httpx.get(f"{stock}/api/v1/spool/{sid}").raise_for_status().json()
    journal = events.EventStore()
    before = journal.write("spool.moved", {"type": "spool", "id": str(sid)}, {"type": "hub"},
                           {"spool": sid, "after_location": "Rack 1", "inventory_authority": origin,
                            "spool_registered": raw.get("registered")})
    prior = event_sink.sink()
    try:
        event_sink.set_sink(event_sink.StoreSink(journal))
        result = _drive(hub, tmp_path, PRELUDE + """
await ready("console"); await unlock();
$(".spools-pick", rowOf(11)).click();
$$("button").find(el => text(el) === "Review selected spools").click();
const dlg = await until(() => $("dialog[open]"), "bulk review");
const op = $("select", dlg); op.value = "empty"; op.dispatchEvent(new Event("change"));
const row = $("ul", dlg);
const click = label => $$("button", dlg).find(b => text(b) === label).click();
click("Preview remaining rows");
await until(() => text(row).includes("Ready for confirmation"), "archive preview");
click("Apply reviewed changes");
await until(() => text(row).includes("Confirmed by readback"), "archive result");
click("Close");
const {api} = await import("/setup/setup_core.js");
const passport = await api("spools/11/passport?authority=" + encodeURIComponent(AUTHORITY));
return passport.events.map(e => [e.id, e.kind, e.after_location || null]);
""".replace("AUTHORITY", json.dumps(origin)))
    finally:
        event_sink.set_sink(prior)
    assert httpx.get(f"{stock}/api/v1/spool/{sid}").raise_for_status().json()["archived"] is True
    assert [f"event-{before['id']}", "spool.moved", "Rack 1"] in result
    assert [kind for _, kind, _ in result].count("spool.emptied") == 1
