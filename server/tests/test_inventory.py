import json
import threading
import time

import pytest

from spoolwarden import inventory, tags
from spoolwarden.spoolman import EXTRA_FIELDS, Spoolman, SpoolmanError

RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2,
         "overflow": "Overflow", "sealed_location": "Sealed stock"}


@pytest.fixture
def sm(spoolman_url):
    s = Spoolman(spoolman_url)
    s.ensure_fields()
    return s


def item(**kw):
    base = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000,
            "tare": 213, "density": 1.27, "nozzle": 220, "bed": 55, "nozzle_range": "200-260",
            "lot": "L1", "count": 1, "price_per_kg": 12.5}
    base.update(kw)
    return base


UID = "a:b:c:d:e:f:1"
UID2 = "a:b:b:d:e:f:1"


def test_add_new_vendor_and_filament(sm, spoolman_fake_store):
    r = inventory.add_spools(sm, [item(count=2)], RULES, dry=False)
    assert len(r.spool_ids) == 2 and not r.dry
    assert any("new vendor" in ln for ln in r.lines)
    (v,) = spoolman_fake_store["vendors"].values()
    assert v["name"] == "SUNLU" and v["empty_spool_weight"] == 213
    (f,) = spoolman_fake_store["filaments"].values()
    assert f["price"] == 12.5 and f["settings_extruder_temp"] == 220
    assert json.loads(f["extra"]["nozzle_range"]) == "200-260"
    s = sm.get(f"spool/{r.spool_ids[0]}")
    assert s["location"] == "Sealed stock" and s["comment"] == inventory.SEALED_COMMENT
    assert s["remaining_weight"] == 1000


def test_add_existing_filament_joins(sm, spoolman_fake_store):
    inventory.add_spools(sm, [item()], RULES, dry=False)
    before = json.dumps(list(spoolman_fake_store["filaments"].values()), sort_keys=True)
    r = inventory.add_spools(sm, [item(vendor="sunlu", name="pla+ grey", tare=999, net=750)], RULES, dry=False)
    assert len(spoolman_fake_store["vendors"]) == 1 and len(spoolman_fake_store["filaments"]) == 1
    assert json.dumps(list(spoolman_fake_store["filaments"].values()), sort_keys=True) == before
    assert any("existing filament" in ln for ln in r.lines)
    assert len(spoolman_fake_store["spools"]) == 2


def test_the_result_lines_read_as_sentences(sm, spoolman_fake_store):
    """Emulator finding 7 (v0.4.2): the app shows these lines as Add's result, so they are sentences, not log lines."""
    r = inventory.add_spools(sm, [item(count=2)], RULES, dry=True)
    assert r.lines[-1] == ("Would add 2 spools of SUNLU PLA+ Grey (new filament) at Sealed stock (where sealed spools "
                           "go, since no location was given), 1000 g each")
    r = inventory.add_spools(sm, [item(count=2)], RULES, dry=False)
    a, b = r.spool_ids
    assert r.lines[-1] == (f"Added 2 spools of SUNLU PLA+ Grey (new filament), spool ids {a}, {b}, at Sealed stock "
                           "(where sealed spools go, since no location was given), 1000 g each")
    r = inventory.add_spools(sm, [item(sealed=False, gross=1150, location="Rack 1")], RULES, dry=False)
    (f,) = spoolman_fake_store["filaments"].values()
    assert r.lines[-1] == (f"Added 1 spool of SUNLU PLA+ Grey (existing filament F{f['id']}), spool id {r.spool_ids[0]}, "
                           "at Rack 1, opened, 937 g (weighed 1150 g, the spool itself 213 g)")
    assert "@" not in r.lines[-1] and "spool(s)" not in r.lines[-1] and "[" not in r.lines[-1]


def test_a_location_the_rules_chose_says_why(sm, spoolman_fake_store):
    """Finding 7, its second half: the location was left blank and the line said Sealed stock with no sign why."""
    r = inventory.add_spools(sm, [item(sealed=False, material="PETG", name="petg black", count=2)], RULES, dry=True)
    assert "at Storage box 01 (the first place with room, since no location was given), opened" in r.lines[-2]
    assert "at Storage box 02 (the first place with room, since no location was given)" in r.lines[-1]
    r = inventory.add_spools(sm, [item(sealed=False)], RULES, dry=True)
    assert "at Rack 1 (the first place for PLA with room, since no location was given)" in r.lines[-1]
    # the default install has no storage boxes (box_count 0): opened PETG has no place of its own, so overflow
    r = inventory.add_spools(sm, [item(sealed=False, material="PETG", name="petg red")], {**RULES, "box_count": 0},
                             dry=True)
    assert "at Overflow (no place takes PETG automatically, since no location was given)" in r.lines[-1]
    r = inventory.add_spools(sm, [item(location="Shelf")], RULES, dry=True)
    assert "at Shelf, " in r.lines[-1] and "no location was given" not in r.lines[-1]


def test_add_dry_run_writes_nothing(sm, spoolman_fake_store):
    r = inventory.add_spools(sm, [item(count=3)], RULES, dry=True)
    assert r.dry and r.spool_ids == [] and r.lines
    assert not any("None" in line for line in r.lines)  # no placeholder ids in the preview
    assert not spoolman_fake_store["vendors"] and not spoolman_fake_store["filaments"]
    assert not spoolman_fake_store["spools"]


def test_gross_requires_count_1(sm, spoolman_fake_store):
    with pytest.raises(ValueError):
        inventory.add_spools(sm, [item(sealed=False, gross=500, count=2)], RULES, dry=False)
    with pytest.raises(ValueError):
        inventory.add_spools(sm, [item(sealed=False, gross=100)], RULES, dry=False)
    assert not spoolman_fake_store["spools"] and not spoolman_fake_store["vendors"]


def test_gross_sets_remaining(sm):
    r = inventory.add_spools(sm, [item(sealed=False, gross=500)], RULES, dry=False)
    s = sm.get(f"spool/{r.spool_ids[0]}")
    assert s["remaining_weight"] == 287 and s["comment"] in (None, "")
    assert s["location"] == "Rack 1"


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "2", None])
def test_count_validated(sm, spoolman_fake_store, bad):
    with pytest.raises(ValueError):
        inventory.add_spools(sm, [item(), item(name="Other", count=bad)], RULES, dry=False)
    assert not spoolman_fake_store["spools"]


def test_missing_required_key(sm):
    it = item()
    del it["density"]
    with pytest.raises(ValueError):
        inventory.add_spools(sm, [it], RULES, dry=False)


def test_spool_note_appended(sm):
    r = inventory.add_spools(sm, [item(spool_note="UNVERIFIED")], RULES, dry=False)
    assert sm.get(f"spool/{r.spool_ids[0]}")["comment"] == "SEALED - tag when opened | UNVERIFIED"


def _slow_spool_post(sm, monkeypatch):
    """Widen the race window: every spool POST sleeps, so an unlocked second add would read stale locations."""
    real_post = sm.post

    def post(path, body):
        if path == "spool":
            time.sleep(0.3)
        return real_post(path, body)

    monkeypatch.setattr(sm, "post", post)


def test_concurrent_adds_get_distinct_boxes(sm, monkeypatch):
    _slow_spool_post(sm, monkeypatch)
    results = []
    barrier = threading.Barrier(2)

    def go():
        barrier.wait()
        results.append(inventory.add_spools(
            sm, [item(material="PETG", name="PETG Blue", sealed=False)], RULES, dry=False))

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    locs = {sm.get(f"spool/{r.spool_ids[0]}")["location"] for r in results}
    assert locs == {"Storage box 01", "Storage box 02"}


def test_add_missing_readback_raises(sm, monkeypatch):
    real_get = sm.get

    def get(path):
        if path.startswith("spool/"):
            raise SpoolmanError("gone", status=404)
        return real_get(path)

    monkeypatch.setattr(sm, "get", get)
    with pytest.raises(inventory.AddFailed, match="not found after writing") as e:
        inventory.add_spools(sm, [item()], RULES, dry=False)
    assert len(e.value.partial.spool_ids) == 1


def _spool(sm, **kw):
    return sm.get(f"spool/{inventory.add_spools(sm, [item(**kw)], RULES, dry=False).spool_ids[0]}")


def test_link_same_spool_twice_is_noop(sm):
    s = _spool(sm)
    r1 = inventory.link_tag(sm, s["id"], "0A:0B:0C:0D:0E:0F:01", force=False, dry=False)
    assert not r1.noop
    after = sm.get(f"spool/{s['id']}")
    assert tags.stored(after) == UID and after["first_used"] and after["comment"] in (None, "")
    r2 = inventory.link_tag(sm, s["id"], UID, force=False, dry=False)
    assert r2.noop
    assert sm.get(f"spool/{s['id']}") == after


def test_link_conflict_refused_names_other_spool(sm):
    a, b = _spool(sm), _spool(sm)
    inventory.link_tag(sm, a["id"], UID, force=False, dry=False)
    with pytest.raises(inventory.TagConflict) as e:
        inventory.link_tag(sm, b["id"], UID, force=False, dry=False)
    assert e.value.other["id"] == a["id"] and f"{a['id']}" in str(e.value)
    assert tags.stored(sm.get(f"spool/{b['id']}")) is None
    assert tags.stored(sm.get(f"spool/{a['id']}")) == UID


def test_link_conflict_on_archived_spool(sm):
    a, b = _spool(sm), _spool(sm)
    inventory.link_tag(sm, a["id"], UID, force=False, dry=False)
    sm.patch(f"spool/{a['id']}", {"archived": True})
    with pytest.raises(inventory.TagConflict):
        inventory.link_tag(sm, b["id"], UID, force=False, dry=False)


def test_link_force_moves_tag(sm):
    a, b = _spool(sm), _spool(sm)
    inventory.link_tag(sm, a["id"], UID, force=False, dry=False)
    inventory.link_tag(sm, b["id"], UID, force=True, dry=False)
    assert tags.stored(sm.get(f"spool/{a['id']}")) is None
    assert tags.stored(sm.get(f"spool/{b['id']}")) == UID


def test_link_spool_with_other_tag_refused_unless_force(sm):
    a = _spool(sm)
    inventory.link_tag(sm, a["id"], UID, force=False, dry=False)
    with pytest.raises(inventory.TagConflict):
        inventory.link_tag(sm, a["id"], UID2, force=False, dry=False)
    inventory.link_tag(sm, a["id"], UID2, force=True, dry=False)
    assert tags.stored(sm.get(f"spool/{a['id']}")) == UID2


def test_link_dry_and_bad_uid(sm):
    a = _spool(sm)
    r = inventory.link_tag(sm, a["id"], UID, force=False, dry=True)
    assert r.dry and tags.stored(sm.get(f"spool/{a['id']}")) is None
    with pytest.raises(ValueError):
        inventory.link_tag(sm, a["id"], "zz", force=False, dry=False)


def test_link_keeps_first_used(sm):
    a = _spool(sm)
    sm.patch(f"spool/{a['id']}", {"first_used": "2026-01-01T00:00:00Z"})
    inventory.link_tag(sm, a["id"], UID, force=False, dry=False)
    assert sm.get(f"spool/{a['id']}")["first_used"] == "2026-01-01T00:00:00Z"


def test_link_tag_did_not_land(sm, monkeypatch):
    a = _spool(sm)
    real_get = sm.get
    state = {"patched": False}
    real_patch = sm.patch

    def patch(path, body):
        state["patched"] = True
        return real_patch(path, body)

    def get(path):
        out = real_get(path)
        if state["patched"] and path == f"spool/{a['id']}":
            out["extra"] = {}
        return out

    monkeypatch.setattr(sm, "patch", patch)
    monkeypatch.setattr(sm, "get", get)
    with pytest.raises(RuntimeError, match="tag did not land"):
        inventory.link_tag(sm, a["id"], UID, force=False, dry=False)


def test_add_and_link_only_single_opened(sm):
    r = inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid=UID)
    assert tags.stored(sm.get(f"spool/{r.spool_ids[0]}")) == UID
    r2 = inventory.add_and_link(sm, [item(count=2, name="Two")], RULES, dry=False, uid=UID2)
    assert all(tags.stored(sm.get(f"spool/{i}")) is None for i in r2.spool_ids)
    r3 = inventory.add_and_link(sm, [item(sealed=True, name="Sealed one")], RULES, dry=False, uid=UID2)
    assert tags.stored(sm.get(f"spool/{r3.spool_ids[0]}")) is None
    r4 = inventory.add_and_link(sm, [item(sealed=False, name="No tag")], RULES, dry=False, uid=None)
    assert tags.stored(sm.get(f"spool/{r4.spool_ids[0]}")) is None


def test_add_and_link_bad_uid_writes_nothing(sm, spoolman_fake_store):
    with pytest.raises(ValueError):
        inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid="zz")
    assert not spoolman_fake_store["spools"]


def test_update_gross_below_tare_refused(sm):
    s = _spool(sm)
    with pytest.raises(ValueError):
        inventory.update_spool(sm, s["id"], gross=100, dry=False)
    assert sm.get(f"spool/{s['id']}")["remaining_weight"] == 1000


def test_update_gross_location_empty(sm):
    s = _spool(sm)
    out = inventory.update_spool(sm, s["id"], gross=513, location="Rack 1", dry=False)
    assert out["remaining_weight"] == 300 and out["location"] == "Rack 1"
    dry = inventory.update_spool(sm, s["id"], remaining=50, dry=True)
    assert dry["remaining_weight"] == 50 and sm.get(f"spool/{s['id']}")["remaining_weight"] == 300
    out = inventory.update_spool(sm, s["id"], empty=True, dry=False)
    assert out["remaining_weight"] == 0 and out["archived"] is True


def test_find_by_tag(sm):
    a, b = _spool(sm), _spool(sm, vendor="Other", name="Red")
    inventory.link_tag(sm, b["id"], UID, force=False, dry=False)
    assert inventory.by_tag(sm, "0a:0b:0c:0d:0e:0f:01")["id"] == b["id"]
    assert inventory.by_tag(sm, UID2) is None
    assert [s["id"] for s in inventory.find(sm, "a:b:c", sealed_only=False)] == [b["id"]]
    assert {s["id"] for s in inventory.find(sm, "SUNLU grey", sealed_only=False)} == {a["id"]}
    assert [s["id"] for s in inventory.find(sm, "sealed stock", sealed_only=True)] == [a["id"]]


def test_add_and_link_conflict_writes_nothing(sm, spoolman_fake_store):
    a = _spool(sm)
    inventory.link_tag(sm, a["id"], UID, force=False, dry=False)
    n = len(spoolman_fake_store["spools"])
    with pytest.raises(inventory.TagConflict) as e:
        inventory.add_and_link(sm, [item(sealed=False, name="New one")], RULES, dry=False, uid=UID)
    assert e.value.other["id"] == a["id"] and e.value.reason == "tag_on_other_spool"
    assert len(spoolman_fake_store["spools"]) == n
    assert not [f for f in spoolman_fake_store["filaments"].values() if f["name"] == "New one"]


@pytest.mark.parametrize("bad", [
    {"vendor": 5}, {"name": ["x"]}, {"material": None}, {"price_per_kg": "12"}, {"nozzle": "220"},
    {"bed": [1]}, {"location": 3}, {"color_hex": 1}, {"lot": 1}, {"note": 1}, {"nozzle_range": 1},
    {"bed_range": 1}, {"spool_note": 1}, {"gross": "5"}, {"sealed": "no"}, {"net": 0}, {"density": "1.2"},
    {"color_hex": "#8A8C8E"}, {"color_hex": "GG0000"}, {"color_hex": "8A8C8"}, {"nozzle": 2200}, {"nozzle": -5},
    {"bed": 600}, {"nozzle": 215.5}, {"bed": 60.5},
])
def test_validation_covers_every_item_before_any_write(sm, spoolman_fake_store, bad):
    with pytest.raises(ValueError):
        inventory.add_spools(sm, [item(name="Good"), item(**{"name": "Bad", **bad})], RULES, dry=False)
    assert not spoolman_fake_store["spools"] and not spoolman_fake_store["filaments"]
    assert not spoolman_fake_store["vendors"]


def test_zero_temperatures_are_accepted_and_left_out(sm, spoolman_fake_store):
    inventory.add_spools(sm, [item(nozzle=0, bed=0)], RULES, dry=False)
    (f,) = spoolman_fake_store["filaments"].values()
    assert not f.get("settings_extruder_temp") and not f.get("settings_bed_temp"), f


def test_mid_batch_spoolman_error_reports_partial(sm, monkeypatch):
    real_post = sm.post
    calls = {"n": 0}

    def post(path, body):
        if path == "spool":
            calls["n"] += 1
            if calls["n"] == 2:
                raise SpoolmanError("boom", status=500)
        return real_post(path, body)

    monkeypatch.setattr(sm, "post", post)
    with pytest.raises(inventory.AddFailed) as e:
        inventory.add_spools(sm, [item(count=3)], RULES, dry=False)
    assert len(e.value.partial.spool_ids) == 1


def test_gross_checked_against_existing_filament_tare(sm, spoolman_fake_store):
    inventory.add_spools(sm, [item(tare=213)], RULES, dry=False)
    n = len(spoolman_fake_store["spools"])
    # item tare 100 would allow gross 150, but the existing filament's tare (213) will be used
    with pytest.raises(ValueError):
        inventory.add_spools(sm, [item(tare=100, sealed=False, gross=150)], RULES, dry=False)
    assert len(spoolman_fake_store["spools"]) == n


def test_link_tag_is_serialized(sm, monkeypatch):
    a, b = _spool(sm), _spool(sm)
    real_patch = sm.patch

    def patch(path, body):
        time.sleep(0.3)
        return real_patch(path, body)

    monkeypatch.setattr(sm, "patch", patch)
    outcomes = []
    barrier = threading.Barrier(2)

    def go(sid):
        barrier.wait()
        try:
            inventory.link_tag(sm, sid, UID, force=False, dry=False)
            outcomes.append("ok")
        except inventory.TagConflict:
            outcomes.append("conflict")

    ts = [threading.Thread(target=go, args=(s["id"],)) for s in (a, b)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(outcomes) == ["conflict", "ok"]


def test_tag_conflict_reason_for_spool_with_other_tag(sm):
    a = _spool(sm)
    inventory.link_tag(sm, a["id"], UID, force=False, dry=False)
    with pytest.raises(inventory.TagConflict) as e:
        inventory.link_tag(sm, a["id"], UID2, force=False, dry=False)
    assert e.value.other is None and e.value.reason == "spool_has_other_tag"


def test_open_spool_petg_gets_lowest_free_box(sm):
    taken = _spool(sm, material="PETG", name="P1", sealed=False)
    assert taken["location"] == "Storage box 01"
    s = _spool(sm, material="PETG", name="P2")
    assert s["location"] == "Sealed stock"
    out = inventory.open_spool(sm, s["id"], UID, RULES, gross=500, dry=False)
    assert out["location"] == "Storage box 02" and tags.stored(out) == UID
    assert out["first_used"] and out["comment"] in (None, "") and out["remaining_weight"] == 287


def test_open_spool_pla_goes_to_rack_and_explicit_location_wins(sm):
    s = _spool(sm)
    out = inventory.open_spool(sm, s["id"], UID, RULES, dry=False)
    assert out["location"] == "Rack 1"
    s2 = _spool(sm, name="P3", material="PETG")
    out = inventory.open_spool(sm, s2["id"], UID2, RULES, location="Dry box", dry=False)
    assert out["location"] == "Dry box"


def test_open_spool_dry_and_conflict_and_low_gross(sm):
    s, t = _spool(sm, material="PETG", name="Q"), _spool(sm, material="PETG", name="R")
    dry = inventory.open_spool(sm, s["id"], UID, RULES, dry=True)
    assert dry["location"] == "Storage box 01"
    assert sm.get(f"spool/{s['id']}")["location"] == "Sealed stock"
    inventory.open_spool(sm, s["id"], UID, RULES, dry=False)
    with pytest.raises(inventory.TagConflict):
        inventory.open_spool(sm, t["id"], UID, RULES, dry=False)
    assert sm.get(f"spool/{t['id']}")["location"] == "Sealed stock"
    with pytest.raises(ValueError):
        inventory.open_spool(sm, t["id"], UID2, RULES, gross=10, dry=False)


def test_concurrent_open_spool_distinct_boxes(sm, monkeypatch):
    a = _spool(sm, material="PETG", name="A1")
    b = _spool(sm, material="PETG", name="B1")
    real_patch = sm.patch

    def patch(path, body):
        time.sleep(0.3)
        return real_patch(path, body)

    monkeypatch.setattr(sm, "patch", patch)
    barrier = threading.Barrier(2)

    def go(sid, uid):
        barrier.wait()
        inventory.open_spool(sm, sid, uid, RULES, dry=False)

    ts = [threading.Thread(target=go, args=(a["id"], UID)), threading.Thread(target=go, args=(b["id"], UID2))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    locs = {sm.get(f"spool/{i}")["location"] for i in (a["id"], b["id"])}
    assert locs == {"Storage box 01", "Storage box 02"}


def test_add_and_link_tag_not_landing_reports_created_spool(sm, monkeypatch):
    real_get = sm.get

    def get(path):
        out = real_get(path)
        if path.startswith("spool/") and isinstance(out, dict):
            out["extra"] = {}
        return out

    monkeypatch.setattr(sm, "get", get)
    with pytest.raises(inventory.AddFailed, match="tag did not land") as e:
        inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid=UID)
    assert len(e.value.partial.spool_ids) == 1


def test_add_and_link_spoolman_error_while_linking_reports_created_spool(sm, monkeypatch):
    def patch(path, body):
        raise SpoolmanError("down", status=None)

    monkeypatch.setattr(sm, "patch", patch)
    with pytest.raises(inventory.AddFailed) as e:
        inventory.add_and_link(sm, [item(sealed=False)], RULES, dry=False, uid=UID)
    assert len(e.value.partial.spool_ids) == 1


# ---------- Task 7b: product lines on add ----------

from spoolwarden import config  # noqa: E402
from spoolwarden.profiles import builds, errors as profile_errors, lines as lines_mod  # noqa: E402


def _request_file():
    return config.paths().state / "profiles" / "rebuild-request"


def _hf(**kw):
    return item(**{"vendor": "ELEGOO", "name": "PETG HF Black", "material": "PETG", "tare": 154,
                   "line": "PETG HF", "bambu_parent": "Generic PETG", **kw})


def test_add_with_line_writes_extra_line_and_creates_line(sm, spoolman_fake_store):
    inventory.add_and_link(sm, [_hf()], RULES, dry=False, uid=None)
    (f,) = spoolman_fake_store["filaments"].values()
    assert f["extra"]["line"] == "\"PETG HF\""
    line = lines_mod.load()["elegoo--petg-hf"]
    assert (line.bambu_parent, line.parent_source) == ("Generic PETG", "user")
    req = json.loads(_request_file().read_text(encoding="utf-8"))
    assert req["reason"] == "intake"


def test_add_dry_run_writes_no_line_and_no_request(sm, spoolman_fake_store):
    inventory.add_and_link(sm, [_hf()], RULES, dry=True, uid=None)
    assert lines_mod.load() == {}
    assert not _request_file().exists()
    assert spoolman_fake_store["filaments"] == {}


def test_add_without_line_derives_one(sm):
    inventory.add_and_link(sm, [item(name="PLA+ 2.0 Grey")], RULES, dry=False, uid=None)
    line = lines_mod.load()["sunlu--pla-plus-2-0"]
    assert line.parent_source == "library"


@pytest.mark.parametrize("bad", [{"bambu_parent": "X @BBL H2D"}, {"bambu_parent": "x" * 101},
                                 {"line": "PETG @HF"}, {"line": "y" * 101}, {"bambu_parent": 5}])
def test_line_and_parent_validated(sm, spoolman_fake_store, bad):
    with pytest.raises(ValueError):
        inventory.add_and_link(sm, [item(**bad)], RULES, dry=False, uid=None)
    assert spoolman_fake_store["spools"] == {}


def test_line_failure_never_fails_the_add(sm, spoolman_fake_store, monkeypatch, caplog):
    def boom(*a, **k):
        raise lines_mod.LineStoreError("lines.json is unusable")

    monkeypatch.setattr(lines_mod, "load", boom)
    r = inventory.add_and_link(sm, [_hf()], RULES, dry=False, uid=None)
    assert len(r.spool_ids) == 1
    assert "lines.json is unusable" in caplog.text


def _upload_store():
    import io

    import test_builds as TB
    TB.pair("a")
    from spoolwarden.profiles import builds
    builds.store_upload("system", io.BytesIO(TB.system_zip()), device_id="a")


def test_unknown_parent_with_store_is_refused(sm, spoolman_fake_store):
    _upload_store()
    for dry in (True, False):
        with pytest.raises(profile_errors.ProfileError) as e:
            inventory.add_and_link(sm, [_hf(bambu_parent="No Such Preset")], RULES, dry=dry, uid=None)
        assert (e.value.status, e.value.code) == (400, "unknown_parent")
    assert spoolman_fake_store["spools"] == {} and spoolman_fake_store["filaments"] == {}


def test_known_parent_with_store_is_accepted(sm):
    _upload_store()
    store = builds.system_store()
    parent = next(n for n in sorted(store.bases()) if lines_mod.usable(store, n))
    inventory.add_and_link(sm, [_hf(bambu_parent=parent)], RULES, dry=False, uid=None)
    assert lines_mod.load()["elegoo--petg-hf"].bambu_parent == parent


def test_no_store_any_parent_accepted(sm):
    assert builds.system_store() is None
    inventory.add_and_link(sm, [_hf(bambu_parent="Typo Preset")], RULES, dry=False, uid=None)


# ---------- Task 7c: one store definition, edited lines on existing filaments, lines after a failed link ----------

def _imported_modules(module):
    """Every module `module` imports anywhere, as dotted names relative to the spoolwarden package."""
    import ast
    import inspect

    found = set()
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.Import):
            found.update(a.name.removeprefix("spoolwarden.") for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = "" if node.module == "spoolwarden" else (node.module or "").removeprefix("spoolwarden.")
            found.add(base)
            found.update(f"{base}.{a.name}".strip(".") for a in node.names)
    return found


def test_inventory_has_no_own_store_or_parent_check():
    from spoolwarden import intake
    assert not hasattr(inventory, "system_store") and not hasattr(inventory, "check_parent")
    assert not hasattr(inventory, "UnknownParent")
    found = _imported_modules(intake)
    assert "inventory_client" in found and "inventory_port" in found       # the check sees the imports it is about
    assert not {name for name in found if name == "inventory" or name.startswith("inventory.")}


def test_system_folder_without_hash_is_no_store(sm):
    """Same definition as the profiles API: a store is uploaded only when meta.json has a system_hash."""
    import test_generate as TG
    folder = config.paths().state / "profiles" / "live" / "system"
    folder.mkdir(parents=True)
    for n, cfg in TG.presets().items():
        (folder / f"{n}.json").write_text(json.dumps(cfg), encoding="utf-8")
    inventory.add_and_link(sm, [_hf(bambu_parent="Typo Preset")], RULES, dry=False, uid=None)
    assert lines_mod.load()["elegoo--petg-hf"].bambu_parent == "Typo Preset"


def _existing(spoolman_fake_store, sm, line=None):
    inventory.add_and_link(sm, [_hf(line=line, bambu_parent=None)], RULES, dry=False, uid=None)
    (f,) = spoolman_fake_store["filaments"].values()
    return f


def test_edited_line_on_existing_filament_sets_its_extra_line(sm, spoolman_fake_store):
    f = _existing(spoolman_fake_store, sm, line=None)
    assert "line" not in f["extra"]
    r = inventory.add_and_link(sm, [_hf(line="PETG High Flow", bambu_parent=None)], RULES, dry=False, uid=None)
    assert json.loads(f["extra"]["line"]) == "PETG High Flow"
    assert any(f"F{f['id']}" in ln and "line set to PETG High Flow" in ln for ln in r.lines)
    assert "elegoo--petg-high-flow" in lines_mod.load()
    assert len(spoolman_fake_store["filaments"]) == 1 and len(spoolman_fake_store["spools"]) == 2


def test_edited_line_replaces_a_different_extra_line(sm, spoolman_fake_store):
    f = _existing(spoolman_fake_store, sm, line="PETG HF")
    f["extra"]["nozzle_range"] = json.dumps("230-260")
    inventory.add_and_link(sm, [_hf(line="PETG HF Pro", bambu_parent=None)], RULES, dry=False, uid=None)
    assert json.loads(f["extra"]["line"]) == "PETG HF Pro"
    assert json.loads(f["extra"]["nozzle_range"]) == "230-260"      # other extra fields are kept


def test_same_line_on_existing_filament_writes_nothing(sm, spoolman_fake_store):
    f = _existing(spoolman_fake_store, sm, line="PETG HF")
    before = json.dumps(f, sort_keys=True)
    r = inventory.add_and_link(sm, [_hf(line="petg hf", bambu_parent=None)], RULES, dry=False, uid=None)
    assert json.dumps(f, sort_keys=True) == before
    assert not any("line set to" in ln for ln in r.lines)


def test_derived_line_on_existing_filament_writes_nothing(sm, spoolman_fake_store):
    """The read proposes the derived line for an existing filament without extra.line: sending it back unedited
    must not pin the filament."""
    inventory.add_and_link(sm, [item(name="PLA+ 2.0 Grey")], RULES, dry=False, uid=None)
    (f,) = spoolman_fake_store["filaments"].values()
    inventory.add_and_link(sm, [item(name="PLA+ 2.0 Grey", line="PLA+ 2.0")], RULES, dry=False, uid=None)
    assert "line" not in f["extra"]


def test_edited_line_dry_run_only_reports(sm, spoolman_fake_store):
    f = _existing(spoolman_fake_store, sm, line=None)
    r = inventory.add_and_link(sm, [_hf(line="PETG High Flow", bambu_parent=None)], RULES, dry=True, uid=None)
    assert "line" not in f["extra"]
    assert any("would set line to PETG High Flow" in ln for ln in r.lines)


def test_lines_recorded_when_the_tag_link_fails(sm, spoolman_fake_store, monkeypatch):
    def patch(path, body):
        raise SpoolmanError("down", status=None)

    monkeypatch.setattr(sm, "patch", patch)
    with pytest.raises(inventory.AddFailed) as e:
        inventory.add_and_link(sm, [_hf(sealed=False)], RULES, dry=False, uid=UID)
    assert len(e.value.partial.spool_ids) == 1
    line = lines_mod.load()["elegoo--petg-hf"]
    assert line.bambu_parent == "Generic PETG"
    assert json.loads(_request_file().read_text(encoding="utf-8"))["reason"] == "intake"


def test_lines_recorded_only_for_items_added_before_spoolman_failed(sm, spoolman_fake_store, monkeypatch):
    real_post = sm.post
    spools = []

    def post(path, body):
        if path == "spool":
            spools.append(body)
            if len(spools) == 2:
                raise SpoolmanError("down", status=None)
        return real_post(path, body)

    monkeypatch.setattr(sm, "post", post)
    second = item(vendor="ACME", name="PLA Matte Red", material="PLA", line="PLA Matte")
    with pytest.raises(inventory.AddFailed) as e:
        inventory.add_and_link(sm, [_hf(), second], RULES, dry=False, uid=None)
    assert len(e.value.partial.spool_ids) == 1
    ls = lines_mod.load()
    assert "elegoo--petg-hf" in ls and "acme--pla-matte" not in ls


# ---------- final review I6: an intake add never blocks spool loads during a build ----------

def test_add_never_holds_the_inventory_lock_while_a_build_holds_its_locks(sm, spoolman_fake_store):
    """The build service holds live.lock and the lines lock for the whole build; a spool load (bridge loading)
    needs inventory._LOCK. An add checks parents before taking _LOCK and records lines after releasing it, so
    _LOCK stays free and the spools are added while the build runs."""
    _upload_store()
    store = builds.system_store()
    parent = next(n for n in sorted(store.bases()) if lines_mod.usable(store, n))
    held, release = threading.Event(), threading.Event()

    def the_build():
        with builds._locked("live.lock"), lines_mod.locked():
            held.set()
            release.wait(20)

    b = threading.Thread(target=the_build, daemon=True)
    b.start()
    assert held.wait(5)
    errs = []

    def the_add():
        try:
            inventory.add_and_link(sm, [_hf(bambu_parent=parent)], RULES, dry=False, uid=None)
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    a = threading.Thread(target=the_add, daemon=True)
    try:
        a.start()
        deadline = time.time() + 5
        while not spoolman_fake_store["spools"] and time.time() < deadline:
            time.sleep(0.02)
        assert spoolman_fake_store["spools"], "the add's inventory phase did not finish while the build ran"
        for _ in range(10):                                     # a spool load could take the lock meanwhile
            assert inventory._LOCK.acquire(timeout=1), "inventory._LOCK held while waiting for build locks"
            inventory._LOCK.release()
            time.sleep(0.02)
        assert a.is_alive()                                     # still waiting to record its line
    finally:
        release.set()
        b.join(5)
        a.join(10)
    assert not errs, errs
    assert lines_mod.load()["elegoo--petg-hf"].bambu_parent == parent


def test_system_store_cache_hit_needs_no_live_lock():
    _upload_store()
    first = builds.system_store()
    got = []
    held, release = threading.Event(), threading.Event()

    def holder():
        with builds._locked("live.lock"):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder, daemon=True)
    t.start()
    assert held.wait(5)
    r = threading.Thread(target=lambda: got.append(builds.system_store()), daemon=True)
    r.start()
    r.join(2)
    quick = list(got)                                           # before live.lock is released
    release.set()
    t.join(5)
    r.join(5)
    assert quick and quick[0] is first


# ---------- merge-ops: open_spool humidity/remaining, pick by filament, one-byte-apart tags ----------

def test_open_spool_humidity_and_remaining(sm):
    s = _spool(sm, material="PETG", name="H1")
    out = inventory.open_spool(sm, s["id"], UID, RULES, humidity=38.5, remaining=640, dry=False)
    ex = out["extra"]
    assert json.loads(ex["box_humidity"]) == 38.5
    checked = json.loads(ex["humidity_checked"])
    assert checked.endswith("Z") and checked[:4].isdigit()
    assert tags.stored(out) == UID                      # the tag patch is kept beside the humidity fields
    assert out["remaining_weight"] == 640


def test_open_spool_humidity_dry_run_writes_nothing(sm):
    s = _spool(sm, material="PETG", name="H2")
    dry = inventory.open_spool(sm, s["id"], UID, RULES, humidity=40, dry=True)
    assert json.loads(dry["extra"]["box_humidity"]) == 40
    assert "box_humidity" not in (sm.get(f"spool/{s['id']}").get("extra") or {})


def test_open_spool_gross_and_remaining_conflict_and_negative(sm):
    s = _spool(sm, material="PETG", name="H3")
    with pytest.raises(ValueError):
        inventory.open_spool(sm, s["id"], UID, RULES, gross=900, remaining=600, dry=False)
    with pytest.raises(ValueError):
        inventory.open_spool(sm, s["id"], UID, RULES, remaining=-1, dry=False)
    for bad in (True, "40", 101):
        with pytest.raises(ValueError):
            inventory.open_spool(sm, s["id"], UID, RULES, humidity=bad, dry=False)
    for bad in (True, "600", [1]):                          # remaining must be a number too
        with pytest.raises(ValueError, match="remaining"):
            inventory.open_spool(sm, s["id"], UID, RULES, remaining=bad, dry=False)
    assert tags.stored(sm.get(f"spool/{s['id']}")) is None   # refused before linking


def test_pick_sealed_lowest_id_sealed_spool(sm):
    r = inventory.add_spools(sm, [item(name="Pick", count=3)], RULES, dry=False)
    a, b, c = r.spool_ids
    fid = sm.get(f"spool/{a}")["filament"]["id"]
    inventory.open_spool(sm, a, UID, RULES, dry=False)       # a is opened: no longer sealed
    assert inventory.pick_sealed(sm, fid) == b
    assert inventory.pick_sealed(sm, 9999) is None
    inventory.open_spool(sm, b, UID2, RULES, dry=False)
    inventory.open_spool(sm, c, "a:b:d:d:e:f:1", RULES, dry=False)
    assert inventory.pick_sealed(sm, fid) is None


def test_tag_neighbours_one_byte_apart(sm):
    a, b, c = (_spool(sm, name=n) for n in ("N1", "N2", "N3"))
    inventory.link_tag(sm, a["id"], UID, force=False, dry=False)               # a:b:c:d:e:f:1
    inventory.link_tag(sm, b["id"], "a:b:c:d:e:f:2", force=False, dry=False)  # last byte differs
    inventory.link_tag(sm, c["id"], "a:c:d:d:e:f:1", force=False, dry=False)  # two bytes differ
    assert inventory.tag_neighbours(sm, UID2) == [a["id"]]                     # a:b:b:... vs a:b:c:...
    assert sorted(inventory.tag_neighbours(sm, "0A:0B:0C:0D:0E:0F:03")) == [a["id"], b["id"]]
    assert inventory.tag_neighbours(sm, UID) == [b["id"]]                      # its own spool is not a neighbour


def test_problems_name_the_item_and_the_field(sm, spoolman_fake_store):
    inventory.add_spools(sm, [item()], RULES, dry=False)
    with pytest.raises(inventory.ItemsInvalid) as e:        # the re-check of gross against the existing spool weight
        inventory.add_spools(sm, [item(tare=100, gross=150, count=1, sealed=False)], RULES, dry=True)
    assert [(p["item"], p["field"]) for p in e.value.problems] == [(0, "gross")]
    with pytest.raises(inventory.ItemsInvalid) as e:
        inventory.add_spools(sm, [item(), 5], RULES, dry=True)
    assert e.value.problems == [{"item": 1, "field": None, "message": "each item must be an object"}]
    with pytest.raises(inventory.ItemsInvalid) as e:        # a line that is not text is one problem, not two
        inventory.add_spools(sm, [item(line=5)], RULES, dry=True)
    assert [(p["item"], p["field"]) for p in e.value.problems] == [(0, "line")]


def test_open_spool_refuses_an_archived_spool(sm):
    s = _spool(sm, material="PETG", name="Z")
    sm.patch(f"spool/{s['id']}", {"archived": True})
    with pytest.raises(ValueError, match="marked empty"):
        inventory.open_spool(sm, s["id"], UID, RULES, dry=False)
    assert tags.stored(sm.get(f"spool/{s['id']}")) is None


def test_open_spool_weight_is_capped_at_a_full_spool_like_the_edit(sm):
    s = _spool(sm, material="PETG", name="Y")
    dry = inventory.open_spool(sm, s["id"], UID, RULES, gross=4800, dry=True)
    assert dry["remaining_weight"] == 1000
    assert inventory.open_spool(sm, s["id"], UID, RULES, remaining=4000, dry=False)["remaining_weight"] == 1000


# ---------- the spool view's `loaded` and `low`, the search `filter` ----------

@pytest.fixture
def printers(tmp_path, monkeypatch):
    from spoolwarden.bridge import registry
    from spoolwarden.bridge.registry import Printer
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    registry.upsert(Printer("S1", "Office H2D", "O1D", "10.0.0.5", "13572468", True))
    registry.upsert(Printer("K1", "Big Sovol", family="klipper", host="sv.local"))
    return registry


def _opened(sm, remaining, **kw):
    s = _spool(sm, **kw)
    inventory.link_tag(sm, s["id"], f"a:b:c:d:e:f:{s['id']:02x}", force=False, dry=False)
    return sm.patch(f"spool/{s['id']}", {"remaining_weight": remaining, "location": "Rack 1"})


def test_the_view_says_where_a_spool_is_loaded_and_whether_it_is_low(sm, printers):
    a = _opened(sm, 500, name="PLA Red")
    b = _opened(sm, 90, name="PLA Blue")
    c = _opened(sm, 800, name="PLA Green")
    sm.patch(f"spool/{b['id']}", {"location": "Office H2D \u2013 AMS A2"})
    sm.patch(f"spool/{c['id']}", {"location": "Big Sovol \u2013 T0"})
    va, vb, vc = (inventory.spool_view(sm.get(f"spool/{s['id']}")) for s in (a, b, c))
    assert (va["loaded"], va["low"]) == (None, False)
    assert vb["loaded"] == {"printer_id": "S1", "printer": "Office H2D", "slot": "A2"} and vb["low"] is True
    assert vc["loaded"] == {"printer_id": "K1", "printer": "Big Sovol", "slot": "T0"} and vc["low"] is False


def test_a_sealed_or_empty_spool_is_never_low_and_a_shelf_is_not_a_slot(sm, printers):
    s = _spool(sm)
    sm.patch(f"spool/{s['id']}", {"remaining_weight": 10, "location": "Office H2D shelf"})
    v = inventory.spool_view(sm.get(f"spool/{s['id']}"))
    assert v["loaded"] is None and v["low"] is False and v["state"] == "sealed"
    o = _opened(sm, 0, name="Used up")
    assert inventory.spool_view(sm.get(f"spool/{o['id']}"))["low"] is False


def test_the_low_threshold_is_the_alert_setting(sm, printers):
    from spoolwarden import alerts
    s = _opened(sm, 300)
    assert inventory.spool_view(sm.get(f"spool/{s['id']}"))["low"] is False
    alerts.save({"running_low_g": 400})
    assert inventory.spool_view(sm.get(f"spool/{s['id']}"))["low"] is True


def test_search_filters(sm, printers):
    sealed = _spool(sm, name="Sealed one")
    opened = _opened(sm, 700, name="Opened one")
    low = _opened(sm, 50, name="Low one")
    loaded = _opened(sm, 600, name="Loaded one")
    empty = _opened(sm, 0, name="Empty one")
    sm.patch(f"spool/{loaded['id']}", {"location": "Office H2D \u2013 AMS A1"})

    def ids(flt=None, q=""):
        return {s["id"] for s in inventory.search(sm, q, False, flt)}
    assert ids() == {sealed["id"], opened["id"], low["id"], loaded["id"]}            # every spool not empty
    assert ids("sealed") == {sealed["id"]}
    assert ids("opened") == {opened["id"], low["id"], loaded["id"]}
    assert ids("loaded") == {loaded["id"]} and ids("low") == {low["id"]}
    assert ids("low", "one") == {low["id"]} and ids(None, "loaded") == {loaded["id"]}
    assert empty["id"] not in ids("opened")
    row = next(iter(inventory.search(sm, "Loaded", False, "loaded")))
    assert row["view"]["loaded"]["slot"] == "A1" and row["id"] == loaded["id"] and "filament" in row
    with pytest.raises(inventory.FilterError):
        inventory.search(sm, "", False, "everything")


def test_search_matches_material_and_spool_number(sm, printers):
    a, b = _spool(sm), _spool(sm, material="PETG", name="Other")
    assert {s["id"] for s in inventory.find(sm, "petg", False)} == {b["id"]}
    assert [s["id"] for s in inventory.find(sm, f"#{a['id']}", False)] == [a["id"]]
    assert [s["id"] for s in inventory.find(sm, str(b["id"]), False)] == [b["id"]]


# ---------- checked out, the one send-back, Return, the home edit ----------

SINCE = "2026-11-20T10:00:00Z"
SLOT = "Office H2D \u2013 AMS A2"


@pytest.fixture
def store(printers):
    from spoolwarden import event_sink, events
    st = events.store()
    event_sink.set_sink(event_sink.StoreSink(st))
    yield st
    event_sink.set_sink(None)


def _out(sm, home="Rack 1", since=SINCE, **kw):
    """An opened spool recorded in a printer slot, checked out from `home`."""
    s = _opened(sm, 700, **kw)
    return sm.patch(f"spool/{s['id']}", {"location": SLOT, "extra": {
        **(s.get("extra") or {}), **inventory.prev_extra(home, since)}})


def test_prev_location_is_read_with_and_without_since():
    def x(v):
        return inventory.prev_entry({"extra": {"prev_location": v}})
    assert x(json.dumps({"location": "Rack 1", "since": SINCE})) == ("Rack 1", SINCE)
    assert x(json.dumps({"location": "Rack 1"})) == ("Rack 1", None)
    assert x(json.dumps("Rack 1")) == ("Rack 1", None)                       # an older entry
    assert x("Rack 1") == ("Rack 1", None)                                   # plain text
    assert x(json.dumps("")) == ("", None) and x(None) == ("", None) and x("7") == ("", None)
    assert inventory.prev_entry({}) == ("", None)
    # the new form: prev_location is the plain place exactly as 0.6.x wrote it (json.dumps(home)), the time beside it
    x1 = inventory.prev_extra("Rack 1", SINCE)
    assert x1["prev_location"] == json.dumps("Rack 1") == b5908_prev_text("Rack 1")
    assert json.loads(json.loads(x1["prev_since"])) == {"location": "Rack 1", "since": SINCE}
    assert inventory.prev_entry({"extra": x1}) == ("Rack 1", SINCE)
    assert inventory.prev_extra("Rack 1")["prev_location"] == json.dumps("Rack 1")
    assert inventory.prev_entry({"extra": inventory.prev_extra("Rack 1")}) == ("Rack 1", None)
    assert inventory.prev_extra("") == {"prev_location": json.dumps(""), "prev_since": json.dumps("")}
    # an older release moved the spool and rewrote prev_location alone: the stale time is not used
    assert inventory.prev_entry({"extra": {**x1, "prev_location": json.dumps("Rack 2")}}) == ("Rack 2", None)
    # an old-release spool: plain prev_location, no new field
    assert inventory.prev_entry({"extra": {"prev_location": json.dumps("Rack 1")}}) == ("Rack 1", None)
    assert "prev_since" in [k for _e, k, _t in EXTRA_FIELDS]


def b5908_prev_text(home):
    """What b5908f08's code wrote into prev_location (loading._target_patch, inventory send-back): json.dumps(home)."""
    return json.dumps(home)


def test_a_checked_out_spool_stays_readable_by_the_older_release_and_send_back_empties_both(sm, printers):
    s = _out(sm, home="Rack 2")
    ex = sm.get(f"spool/{s['id']}")["extra"]
    assert ex["prev_location"] == json.dumps("Rack 2")                       # the old form, untouched by the new data
    assert json.loads(json.loads(ex["prev_since"])) == {"location": "Rack 2", "since": SINCE}
    old = {"extra": {"prev_location": ex["prev_location"]}}                  # all the older release looks at
    assert inventory.prev_entry(old) == ("Rack 2", None)
    assert inventory.spool_view({**sm.get(f"spool/{s['id']}"), **old})["checked_out"] is True
    inventory.send_back(sm, sm.get(f"spool/{s['id']}"))
    back = sm.get(f"spool/{s['id']}")["extra"]
    assert json.loads(back["prev_location"]) == "" and json.loads(back["prev_since"]) == ""


def test_the_view_and_the_filter_know_checked_out_spools(sm, printers):
    out = _out(sm, name="Out one")
    older = _opened(sm, 600, name="Older one")
    sm.patch(f"spool/{older['id']}", {"location": "Big Sovol \u2013 T0",
                                      "extra": {"prev_location": json.dumps("Rack 2")}})
    home = _opened(sm, 500, name="At home")
    gone = _out(sm, name="Used up")
    sm.patch(f"spool/{gone['id']}", {"remaining_weight": 0})
    v = inventory.spool_view(sm.get(f"spool/{out['id']}"))
    assert (v["checked_out"], v["home"], v["checked_out_since"]) == (True, "Rack 1", SINCE)
    vo = inventory.spool_view(sm.get(f"spool/{older['id']}"))
    assert (vo["checked_out"], vo["home"], vo["checked_out_since"]) == (True, "Rack 2", None)
    vh = inventory.spool_view(sm.get(f"spool/{home['id']}"))
    assert (vh["checked_out"], vh["home"], vh["checked_out_since"]) == (False, None, None)
    assert {s["id"] for s in inventory.search(sm, "", False, "checked_out")} == {out["id"], older["id"]}
    assert "checked_out" in inventory.FILTERS


def test_send_back_goes_home_else_by_the_placement_rules(sm, printers):
    from spoolwarden import storage
    s = _out(sm, home="Rack 2")
    assert inventory.send_back(sm, sm.get(f"spool/{s['id']}"), dry=True) == "Rack 2"
    assert sm.get(f"spool/{s['id']}")["location"] == SLOT                    # a dry run writes nothing
    assert inventory.send_back(sm, sm.get(f"spool/{s['id']}")) == "Rack 2"
    back = sm.get(f"spool/{s['id']}")
    assert back["location"] == "Rack 2" and inventory.prev_entry(back) == ("", None)
    nohome = _opened(sm, 400, name="No home")
    sm.patch(f"spool/{nohome['id']}", {"location": SLOT})
    cur = sm.get(f"spool/{nohome['id']}")
    expect = inventory.auto_place(sm, cur, storage.current())[0]
    assert inventory.send_back(sm, cur) == expect != "Sealed stock"          # an opened spool is not sealed stock
    assert sm.get(f"spool/{nohome['id']}")["location"] == expect


def test_return_spool_reports_spool_returned(sm, store):
    s = _out(sm)
    r = inventory.return_spool(sm, s["id"], grams=640)
    assert r["spool"]["location"] == "Rack 1" and r["view"]["checked_out"] is False
    assert r["before"]["checked_out"] is True and r["dry"] is False
    ev = r["event"]
    assert ev["kind"] == "spool.returned" and r["event_id"] == ev["id"]
    d = ev["data"]
    assert (d["before_location"], d["after_location"], d["before_slot"]) == (SLOT, "Rack 1", "A2")
    assert str(d["after_grams"]) in ("640", "640.0")
    assert inventory.RETURNED_TEXT.format(spool="x", slot="A2", location="Rack 1") == "Returned x from A2 to Rack 1."
    again = pytest.raises(inventory.NotCheckedOut, inventory.return_spool, sm, s["id"])
    assert str(again.value) == "This spool is not checked out."


def test_return_spool_without_a_weight_leaves_after_grams_out_and_dry_writes_nothing(sm, store):
    s = _out(sm)
    d = inventory.return_spool(sm, s["id"], dry=True)
    assert d["dry"] is True and d["spool"]["location"] == "Rack 1" and "event" not in d
    assert sm.get(f"spool/{s['id']}")["location"] == SLOT
    r = inventory.return_spool(sm, s["id"])
    assert "after_grams" not in r["event"]["data"]


def test_a_checked_out_spools_home_can_be_changed(sm, printers):
    s = _out(sm)
    r = inventory.edit_spool(sm, s["id"], home="Overflow", dry=False, rules=RULES)
    assert r["view"]["home"] == "Overflow" and r["view"]["checked_out_since"] == SINCE    # the time stays
    assert r["spool"]["location"] == SLOT                                               # the spool itself is not moved
    d = inventory.edit_spool(sm, s["id"], home="Rack 1", dry=True, rules=RULES)
    ex = sm.get(f"spool/{s['id']}")["extra"]
    assert d["view"]["home"] == "Rack 1" and ex["prev_location"] == json.dumps("Overflow")    # the dry run wrote nothing
    assert json.loads(json.loads(ex["prev_since"])) == {"location": "Overflow", "since": SINCE}
    with pytest.raises(inventory.SpoolEditError) as e:
        inventory.edit_spool(sm, s["id"], home="Nowhere", dry=False, rules=RULES)
    assert e.value.field == "home"
    with pytest.raises(inventory.SpoolEditError):
        inventory.edit_spool(sm, s["id"], home="Nowhere", dry=False, locations=["Rack 1"])
    plain = _opened(sm, 300, name="Not out")
    with pytest.raises(inventory.NotCheckedOut):
        inventory.edit_spool(sm, plain["id"], home="Rack 1", dry=False, rules=RULES)


def test_the_filter_names_and_counts(sm, printers):
    assert inventory.filter_names() == ["sealed", "opened", "loaded", "low", "checked_out"]
    s = _out(sm, name="Out one")
    _opened(sm, 50, name="Low one")
    c = inventory.filter_counts(sm)
    assert c["checked_out"] == 1 and c["loaded"] == 1 and c["low"] == 1 and c["opened"] == 2 and c["sealed"] == 0
    r = inventory.edit_spool(sm, s["id"], home="Overflow", dry=False, rules=RULES)
    assert r["home_text"] == "Home is now Overflow."


def test_send_back_with_no_home_and_no_place_for_it_empties_the_location_and_does_not_raise(sm, printers, monkeypatch):
    nohome = _opened(sm, 400, name="No home")
    sm.patch(f"spool/{nohome['id']}", {"location": SLOT})
    cur = sm.get(f"spool/{nohome['id']}")
    assert inventory.send_back(sm, cur, rules=None, dry=True) != ""            # the rules do place it
    monkeypatch.setattr(inventory, "auto_place", lambda *a, **k: (_ for _ in ()).throw(
        inventory.SpoolEditError("there is no storage rule to place it by", "location")))
    assert inventory.send_back(sm, cur, dry=True) == "" and sm.get(f"spool/{nohome['id']}")["location"] == SLOT
    assert inventory.send_back(sm, cur) == ""
    got = sm.get(f"spool/{nohome['id']}")
    assert (got.get("location") or "") == "" and inventory.prev_entry(got) == ("", None)


def test_the_returned_sentence_without_a_place_is_just_returned_from_the_slot():
    assert inventory.RETURNED_TEXT_NO_HOME.format(spool="x", slot="A2") == "Returned x from A2."


def _out_no_home(sm, **kw):
    """An opened spool loaded into a printer slot from no recorded place: checked out, with no home."""
    return _out(sm, home="", **kw)


def test_a_spool_loaded_from_no_place_is_checked_out_with_no_home(sm, printers):
    s = _out_no_home(sm, name="No place")
    got = sm.get(f"spool/{s['id']}")
    assert got["extra"]["prev_location"] == json.dumps("")                   # the old form: empty with no place
    assert json.loads(json.loads(got["extra"]["prev_since"])) == {"location": "", "since": SINCE}
    v = inventory.spool_view(got)
    assert (v["checked_out"], v["home"], v["checked_out_since"]) == (True, None, SINCE)
    assert inventory.prev_entry(got) == ("", SINCE)
    assert [x["id"] for x in inventory.search(sm, "", False, "checked_out")] == [s["id"]]
    assert inventory.filter_counts(sm)["checked_out"] == 1


def test_an_older_release_spool_still_reads_checked_out_and_an_empty_unmarked_one_does_not(sm, printers):
    old = _opened(sm, 600, name="Older")
    sm.patch(f"spool/{old['id']}", {"location": SLOT, "extra": {"prev_location": json.dumps("Rack 2")}})
    v = inventory.spool_view(sm.get(f"spool/{old['id']}"))
    assert (v["checked_out"], v["home"], v["checked_out_since"]) == (True, "Rack 2", None)
    plain = _opened(sm, 600, name="Plain")
    sm.patch(f"spool/{plain['id']}", {"location": SLOT, "extra": {"prev_location": json.dumps("")}})
    v = inventory.spool_view(sm.get(f"spool/{plain['id']}"))
    assert (v["checked_out"], v["home"], v["checked_out_since"]) == (False, None, None)
    assert not inventory.search(sm, "Plain", False, "checked_out")


def test_return_of_a_spool_with_no_home_places_it_by_the_rules_and_answers_that_place(sm, store):
    from spoolwarden import storage
    s = _out_no_home(sm)
    expect = inventory.auto_place(sm, sm.get(f"spool/{s['id']}"), storage.current())[0]
    r = inventory.return_spool(sm, s["id"], grams=640)
    assert r["spool"]["location"] == expect and r["view"]["checked_out"] is False
    assert r["event"]["data"]["after_location"] == expect and r["before"]["checked_out"] is True
    assert inventory.prev_entry(sm.get(f"spool/{s['id']}")) == ("", None)
    with pytest.raises(inventory.NotCheckedOut):
        inventory.return_spool(sm, s["id"])


def test_return_of_a_spool_with_no_home_and_no_place_for_it_clears_the_mark_and_answers_no_place(sm, store, monkeypatch):
    s = _out_no_home(sm)
    monkeypatch.setattr(inventory, "auto_place", lambda *a, **k: (_ for _ in ()).throw(
        inventory.SpoolEditError("no rule", "location")))
    r = inventory.return_spool(sm, s["id"])
    assert (r["spool"].get("location") or "") == "" and "after_location" not in r["event"]["data"]
    got = sm.get(f"spool/{s['id']}")
    assert inventory.spool_view(got)["checked_out"] is False and inventory.prev_entry(got) == ("", None)


# ---------- prev_since is a Spoolman "text" extra: its value must be a JSON string, never an object ----------

@pytest.mark.parametrize("home", ["Rack 1", "", 'He said "hi"', "a|b|c", "Regal üß – 日本", "{\"x\": 1}", "back\\slash"])
def test_prev_since_round_trips_as_a_json_string(home):
    ex = inventory.prev_extra(home, SINCE)
    assert isinstance(json.loads(ex["prev_since"]), str)                      # what Spoolman's text validator demands
    assert inventory.prev_entry({"extra": ex}) == (home, SINCE)
    assert inventory.checked_out({"extra": ex})


def test_prev_since_old_shapes_still_read():
    pl = json.dumps("Rack 1")
    obj = json.dumps({"location": "Rack 1", "since": SINCE})                  # written directly by the broken builds
    assert inventory.prev_entry({"extra": {"prev_location": pl, "prev_since": obj}}) == ("Rack 1", SINCE)
    assert inventory.prev_entry({"extra": {"prev_location": pl}}) == ("Rack 1", None)   # 0.6.x: plain prev_location only
    assert inventory.prev_entry({"extra": {"prev_location": pl, "prev_since": json.dumps("")}}) == ("Rack 1", None)
    assert inventory.prev_entry({"extra": {"prev_location": pl, "prev_since": json.dumps("not json")}}) == ("Rack 1", None)


def test_the_load_patch_passes_a_validating_spoolman(sm, printers):
    """The fake now validates extra values by the registered type like Spoolman 0.27.0: the load's PATCH is accepted."""
    s = _out(sm, home="Rack 2")
    ex = sm.get(f"spool/{s['id']}")["extra"]
    assert inventory.prev_entry({"extra": ex}) == ("Rack 2", SINCE)


def test_every_extra_the_kit_writes_matches_its_registered_type():
    import datetime
    types = {k: t for _e, k, t in EXTRA_FIELDS}
    written = {"nfc_id": json.dumps("04A1"), "box_humidity": json.dumps(38.5), "humidity_checked": json.dumps(inventory._now()),
               "nozzle_range": json.dumps("190-230"), "bed_range": json.dumps("50-60"), "line": json.dumps("PLA Basic"),
               **inventory.prev_extra("Rack 1", SINCE)}
    assert set(written) == set(types)
    for k, v in [*written.items(), ("prev_since", inventory.prev_extra("")["prev_since"])]:
        data = json.loads(v)
        if types[k] == "text":
            assert isinstance(data, str), k
        elif types[k] == "float":
            assert isinstance(data, (int, float)) and not isinstance(data, bool), k
        elif types[k] == "datetime":
            assert isinstance(data, str) and datetime.datetime.fromisoformat(data.replace("Z", "+00:00")), k


def test_duplicate_draft_creates_new_identity_and_requires_original_authority(spoolman_url):
    from spoolwarden.inventory_backends import configured_client
    from spoolwarden.inventory_identity import authority_id
    cfg = {"inventory_backend": "native", "spoolman_url": spoolman_url}   # the fake answers as the built-in inventory (conftest.spoolman_url)
    sm = configured_client(cfg)
    sm.ensure_fields()
    original, = inventory.add_spools(sm, [item()], RULES, dry=False).spool_ids
    sm.patch(f"spool/{original}", {"remaining_weight": 24, "location": "Printer", "extra": {"nfc_id": json.dumps(UID)}})
    before = sm.get(f"spool/{original}")
    ref = {"authority": authority_id(cfg), "id": before["filament"]["id"]}
    draft = item(duplicate_product=ref, net=650, count=1, sealed=True)
    assert inventory.add_spools(sm, [draft], RULES, dry=True).spool_ids == []
    with pytest.raises(inventory.ItemsInvalid, match="source inventory"):
        inventory.add_spools(sm, [item(duplicate_product={**ref, "authority": "previous"})], RULES, dry=False)
    sid, = inventory.add_spools(sm, [draft], RULES, dry=False).spool_ids
    assert sid != original and sm.get(f"spool/{original}") == before
    new = sm.get(f"spool/{sid}")
    assert new["filament"]["id"] == ref["id"] and new["remaining_weight"] == 650
    assert new["location"] == "Sealed stock" and not tags.stored(new) and not inventory.checked_out(new)


def test_duplicate_from_selected_native_source_preserves_exact_product_and_mass(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from starlette.testclient import TestClient
    from spoolwarden.inventory_backends import NATIVE_URL, configured_client
    from spoolwarden.inventory_database import import_inventory
    from spoolwarden.inventory_identity import authority_id
    from spoolwarden.native_inventory_service import create_app

    path = tmp_path / "inventory.db"
    products = [{"id": n, "vendor_id": 1, "name": "PLA+ Grey", "color_hex": color, "spool_weight": 210}
                for n, color in [(1, "AAAAAA"), (2, "BBBBBB")]]
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[{"id": 1, "name": "SUNLU"}], filaments=products,
                         spools=[{"id": 12, "filament_id": 1, "remaining_weight": 21, "archived": True}])
    cfg = {"inventory_backend": "native", "spoolman_url": NATIVE_URL}
    sm = configured_client(cfg)
    with TestClient(create_app(path), base_url="http://localhost") as http:
        def request(method, route, body=None):
            response = http.request(method, "/api/v1/" + route, json=body)
            response.raise_for_status()
            return response.json()
        monkeypatch.setattr(sm, "_request", request)
        new_id, = inventory.add_spools(sm, [item(duplicate_product={"id": 1, "authority": authority_id(cfg)},
                                                  net=890, count=1)], RULES, dry=False).spool_ids
        created = sm.get(f"spool/{new_id}")
        assert new_id != 12 and (created["filament"]["id"], created["remaining_weight"]) == (1, 890)
        assert sm.get("spool/12")["remaining_weight"] == 21 and not tags.stored(created)
