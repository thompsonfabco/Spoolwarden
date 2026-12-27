"""The intake history (intake_history.py): records from saves, photos from reads, revisions, undo, retention."""
import copy
import json
import os
import stat
from datetime import datetime, timezone

import pytest
from fakes.claude_fake import FakeClaude
from starlette.testclient import TestClient

from fakes.hub_settings import native_at
from spoolwarden import alerts_api, config, events, intake_history, inventory, pairing
from spoolwarden.api import create_app
from spoolwarden.intake import read_labels
from spoolwarden.profiles import statexml
from spoolwarden.inventory_client import InventoryClient, InventoryError

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100
JPEG2 = b"\xff\xd8\xff\xe0" + b"y" * 120
RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2,
         "overflow": "Overflow", "sealed_location": "Sealed stock"}
ITEM = {"photos": [0], "existing_filament_id": None, "vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA",
        "color_hex": "8A8C8E", "net": 1000, "tare": 213, "density": 1.24, "count": 1, "nozzle": 220, "bed": 55,
        "nozzle_range": "200-230", "bed_range": "50-60", "lot": None, "note": "label", "estimates": [],
        "sealed": True, "sealed_reason": "bag"}
READ = {"questions": [], "items": [ITEM]}


@pytest.fixture(autouse=True)
def fk_env(tmp_path, monkeypatch, fake_inventory):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    (tmp_path / "etc" / "anthropic_key").write_text("sk-test\n")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({**native_at(fake_inventory), "placement": {"box_count": 2}})


@pytest.fixture
def sm(spoolman_url):
    s = InventoryClient(spoolman_url)
    s.ensure_fields()
    return s


def add(sm, it=None, read_id=None, source="phone", count=1):
    it = {k: v for k, v in (it or ITEM).items() if k not in ("photos", "existing_filament_id", "estimates",
                                                             "sealed_reason")}
    it["count"] = count
    r = inventory.add_and_link(sm, [it], RULES, False, None)
    return r, intake_history.record_save(r.saved, source=source, device="test phone", read_id=read_id)


def read(sm, images=(JPEG, JPEG2), reply=READ):
    return read_labels(sm, list(images), "", None, client=FakeClaude(copy.deepcopy(reply)))


# ---------------------------------------------------------------- records

def test_a_save_after_a_read_keeps_its_photos_and_what_the_ai_read(sm):
    out = read(sm)
    rid = out["read_id"]
    assert (config.paths().state / "intake-history" / "pending" / rid / "photo2.jpg").is_file()
    r, hid = add(sm, read_id=rid)
    rec = intake_history.get(hid)
    assert rec["source"] == "phone" and rec["state"] == "detected" and rec["photos"] == 2
    assert intake_history.photo(hid, 1) == JPEG and intake_history.photo(hid, 2) == JPEG2
    assert rec["read"]["items"][0]["vendor"] == "SUNLU" and rec["device"] == "test phone"
    assert rec["saved"][0]["spool_ids"] == r.spool_ids and rec["saved"][0]["filament_id"]
    assert rec["spools"][0]["name"] == "PLA+ Grey"
    assert not (config.paths().state / "intake-history" / "pending" / rid).exists()


def test_a_save_by_hand_is_a_record_with_no_photo(sm):
    _, hid = add(sm)
    rec = intake_history.get(hid)
    assert rec["photos"] == 0 and rec["read"] is None
    with pytest.raises(intake_history.HistoryError):
        intake_history.photo(hid, 1)


def test_retention_keeps_the_newest_and_deletes_old_photos(sm):
    config.save({**config.load_raw(), "placement": {"box_count": 2}, "intake": {"history_keep": 2}})
    ids = []
    for _ in range(3):
        ids.append(add(sm, read_id=read(sm)["read_id"])[1])
    listed = intake_history.list_records(True)
    assert [x["id"] for x in listed["records"]] == [ids[2], ids[1]] and listed["keep"] == 2
    assert not (config.paths().state / "intake-history" / ids[0]).exists()
    assert listed["photo_bytes"] == 2 * (len(JPEG) + len(JPEG2))


def test_retention_zero_keeps_nothing_not_even_the_read(sm):
    config.save({**config.load_raw(), "placement": {"box_count": 2}, "intake": {"history_keep": 0}})
    rid = read(sm)["read_id"]
    assert not (config.paths().state / "intake-history" / "pending" / rid).exists()
    assert add(sm, read_id=rid)[1] is None and intake_history.list_records(True)["count"] == 0


# ---------------------------------------------------------------- revisions

def test_a_wrong_brand_relinks_the_spool_and_reports_the_orphan(sm, spoolman_fake_store):
    r, hid = add(sm)
    sid = r.spool_ids[0]
    sm.patch(f"spool/{sid}", {"location": "Shelf 3", "remaining_weight": 700,
                              "extra": {"nfc_id": json.dumps("04aabbccddeeff")}})
    old_fid = sm.get(f"spool/{sid}")["filament"]["id"]
    rec = intake_history.apply(sm, hid, item=0, values={"vendor": "Polymaker", "nozzle": 215})
    rev = rec["revisions"][-1]
    s = sm.get(f"spool/{sid}")
    assert s["filament"]["vendor"]["name"] == "Polymaker" and s["filament"]["settings_extruder_temp"] == 215
    assert s["location"] == "Shelf 3" and s["remaining_weight"] == 700
    assert json.loads(s["extra"]["nfc_id"]) == "04aabbccddeeff"
    assert rev["filaments"] == {"from": old_fid, "to": s["filament"]["id"], "created": True, "edited": {},
                                "orphaned": [old_fid]}
    assert old_fid in {f["id"] for f in sm.get("filament")}                  # reported, never deleted
    assert rec["state"] == "edited" and rec["saved"][0]["values"]["vendor"] == "Polymaker"


def test_a_shared_filament_is_never_edited(sm):
    _, other = add(sm)          # another spool of the same filament, from another intake
    r, hid = add(sm)
    shared = sm.get(f"spool/{r.spool_ids[0]}")["filament"]["id"]
    intake_history.apply(sm, hid, item=0, values={"nozzle": 230})
    f = sm.get(f"filament/{shared}")
    assert f["settings_extruder_temp"] == 220                                 # the other spool's filament as it was
    assert sm.get(f"spool/{r.spool_ids[0]}")["filament"]["settings_extruder_temp"] == 230
    other_sid = intake_history.get(other)["saved"][0]["spool_ids"][0]
    assert sm.get(f"spool/{other_sid}")["filament"]["id"] == shared


def test_a_filament_only_this_intake_uses_is_edited_in_place_and_undone(sm):
    r, hid = add(sm, count=2)
    fid = sm.get(f"spool/{r.spool_ids[0]}")["filament"]["id"]
    rec = intake_history.apply(sm, hid, item=0, values={"nozzle": 230, "density": 1.25})
    assert rec["revisions"][-1]["filaments"]["to"] == fid
    assert sm.get(f"filament/{fid}")["settings_extruder_temp"] == 230
    rec = intake_history.undo(sm, hid, None)
    assert sm.get(f"filament/{fid}")["settings_extruder_temp"] == 220 and sm.get(f"filament/{fid}")["density"] == 1.24
    assert rec["state"] == "detected" and rec["revisions"][-1]["undone"] is True
    assert rec["saved"][0]["values"]["nozzle"] == 220


def test_apply_to_some_of_an_intakes_spools_splits_them_off(sm):
    """The record says what each spool is, and the others can get the same change later."""
    r, hid = add(sm, count=3)
    a, b, c = r.spool_ids
    rec = intake_history.apply(sm, hid, item=0, values={"color_hex": "FF0000"}, spool_ids=[c])
    fids = [sm.get(f"spool/{s}")["filament"]["id"] for s in r.spool_ids]
    assert fids[0] == fids[1] != fids[2] and rec["revisions"][-1]["spool_ids"] == [c]
    by_spool = {sid: s["values"]["color_hex"] for s in rec["saved"] for sid in s["spool_ids"]}
    assert by_spool == {a: "8A8C8E", b: "8A8C8E", c: "FF0000"}
    assert [x["spool_id"] for x in rec["spools"]] == [a, b, c]
    rec = intake_history.apply(sm, hid, item=0, values={"color_hex": "FF0000"}, spool_ids=[a, b])
    assert {sm.get(f"spool/{s}")["filament"]["color_hex"] for s in r.spool_ids} == {"FF0000"}
    rec = intake_history.undo(sm, hid, None)                  # the second split goes back
    rec = intake_history.undo(sm, hid, None)                  # the first too: one item of three again
    assert [s["spool_ids"] for s in rec["saved"]] == [[a, b, c]]
    assert {sm.get(f"spool/{s}")["filament"]["color_hex"] for s in r.spool_ids} == {"8A8C8E"}


def test_undo_never_edits_a_filament_that_became_shared(sm):
    """An in-place edit, then another intake joins the filament; the undo gives this record's
    spool a copy with the earlier values and leaves the other spool's filament alone."""
    r, hid = add(sm)
    fid = sm.get(f"spool/{r.spool_ids[0]}")["filament"]["id"]
    intake_history.apply(sm, hid, item=0, values={"nozzle": 230})
    r2, _ = add(sm, it={**ITEM, "nozzle": 230})
    assert sm.get(f"spool/{r2.spool_ids[0]}")["filament"]["id"] == fid
    rec = intake_history.undo(sm, hid, None)
    assert sm.get(f"filament/{fid}")["settings_extruder_temp"] == 230               # the other spool's, untouched
    mine = sm.get(f"spool/{r.spool_ids[0]}")["filament"]
    assert mine["id"] != fid and mine["settings_extruder_temp"] == 220
    assert rec["saved"][0]["filament_id"] == mine["id"] and rec["revisions"][-1]["filaments"]["undo_to"] == mine["id"]


def test_undo_leaves_a_spool_weight_the_revision_did_not_change(sm):
    """A weight measured after the intake survives undoing a nozzle edit."""
    r, hid = add(sm)
    sid = r.spool_ids[0]
    sm.patch(f"spool/{sid}", {"spool_weight": 250})
    intake_history.apply(sm, hid, item=0, values={"nozzle": 230})
    intake_history.undo(sm, hid, None)
    assert sm.get(f"spool/{sid}")["spool_weight"] == 250


def test_a_tare_correction_is_undone_to_the_spools_own_weight(sm):
    r, hid = add(sm)
    sid = r.spool_ids[0]
    sm.patch(f"spool/{sid}", {"spool_weight": 250})
    intake_history.apply(sm, hid, item=0, values={"tare": 180})
    assert sm.get(f"spool/{sid}")["spool_weight"] == 180
    intake_history.undo(sm, hid, None)
    assert sm.get(f"spool/{sid}")["spool_weight"] == 250


def test_an_ai_answer_that_fails_the_checks_is_not_proposed(sm):
    """The proposal passes the same checks as an edit by hand."""
    _, hid = add(sm, read_id=read(sm)["read_id"])
    for change in ({"net": -5}, {"vendor": "x" * 150}):
        bad = copy.deepcopy(READ)
        bad["items"][0].update(change)
        with pytest.raises(intake_history.HistoryError) as e:
            intake_history.revise(sm, hid, "it is wrong", client=FakeClaude(bad))
        assert e.value.code == "api_error" and "not usable" in str(e.value), change
    assert intake_history.get(hid)["revisions"] == []


def test_a_proposal_must_be_text(sm):
    _, hid = add(sm)
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.apply(sm, hid, proposal=["p-1"])
    assert e.value.status == 400


def test_the_add_tool_says_nothing_of_the_history_to_other_callers(sm):
    """The MCP tool result carries no `saved` / `tag`: the kit's own page writes its history in its `save`."""
    from spoolwarden.web import mcp_tools
    tools = mcp_tools.Tools(sm)
    it = {k: v for k, v in ITEM.items() if k not in ("photos", "existing_filament_id", "estimates", "sealed_reason")}
    out = tools.add_spools([it], True)
    assert "saved" not in out and "tag" not in out


def test_undo_goes_back_one_revision_at_a_time(sm):
    r, hid = add(sm)
    sid = r.spool_ids[0]
    f0 = sm.get(f"spool/{sid}")["filament"]["id"]
    intake_history.apply(sm, hid, item=0, values={"vendor": "Polymaker"})
    intake_history.apply(sm, hid, item=0, values={"name": "PolyLite PLA Grey"})
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.undo(sm, hid, 1)
    assert e.value.code == "not_latest"
    intake_history.undo(sm, hid, 2)
    rec = intake_history.undo(sm, hid, 1)
    assert sm.get(f"spool/{sid}")["filament"]["id"] == f0 and rec["saved"][0]["values"]["vendor"] == "SUNLU"


@pytest.mark.parametrize("values, says", [({}, "at least one"), ({"colour": "x"}, "unknown field"),
                                          ({"nozzle": "hot"}, "whole number"), ({"color_hex": "red"}, "hex digits"),
                                          ({"net": -1}, "positive"), ({"vendor": ""}, "text")])
def test_bad_values_change_nothing(sm, values, says):
    r, hid = add(sm)
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.apply(sm, hid, item=0, values=values)
    assert e.value.status == 400 and says in str(e.value)
    assert intake_history.get(hid)["revisions"] == []


def test_check_values_matches_inventory_color_hex_and_temp_ranges():
    got = intake_history._check_values({"color_hex": "#8a8c8eff", "nozzle": 500, "bed": 200})
    assert got == {"color_hex": "8A8C8EFF", "nozzle": 500, "bed": 200}
    for bad in ({"nozzle": 501}, {"bed": 201}, {"color_hex": "1234567"}):
        with pytest.raises(intake_history.HistoryError) as e:
            intake_history._check_values(bad)
        assert e.value.status == 400


def test_ai_revision_proposes_then_applies_as_shown(sm):
    rid = read(sm)["read_id"]
    _, hid = add(sm, read_id=rid)
    fixed = copy.deepcopy(READ)
    fixed["items"][0].update(vendor="Polymaker", name="PolyLite PLA Grey", nozzle=215)
    fake = FakeClaude(fixed)
    p = intake_history.revise(sm, hid, "brand is Polymaker", client=fake)
    assert {"vendor", "name", "nozzle"} <= set(p["changes"]) and p["before"]["vendor"] == "SUNLU"
    assert p["after"]["vendor"] == "Polymaker" and p["no_photo"] is False
    sent = fake.calls[0]["messages"][0]["content"]
    assert sum(1 for c in sent if c.get("type") == "image") == 2
    assert any("brand is Polymaker" in (c.get("text") or "") for c in sent)
    assert intake_history.get(hid)["revisions"] == []                         # nothing written yet
    rec = intake_history.apply(sm, hid, proposal=p["proposal"])
    assert rec["state"] == "revised_ai" and rec["revisions"][-1]["note"] == "brand is Polymaker"
    with pytest.raises(intake_history.HistoryError):                          # used up with the revision
        intake_history.apply(sm, hid, proposal=p["proposal"])


def test_an_old_proposal_is_stale_after_another_change(sm):
    _, hid = add(sm, read_id=read(sm)["read_id"])
    fixed = copy.deepcopy(READ)
    fixed["items"][0]["vendor"] = "Polymaker"
    p = intake_history.revise(sm, hid, "brand is Polymaker", client=FakeClaude(fixed))
    rec = intake_history._load(hid)
    keep = rec["proposals"]
    intake_history.apply(sm, hid, item=0, values={"nozzle": 230})
    rec = intake_history._load(hid)
    rec["proposals"] = keep                                                   # as if still held
    intake_history._save(rec)
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.apply(sm, hid, proposal=p["proposal"])
    assert e.value.code == "stale"


def _fixed():
    fixed = copy.deepcopy(READ)
    fixed["items"][0].update(vendor="Polymaker", nozzle=245)
    return fixed


def _overtaken(change):
    """A reader that is overtaken: `change` lands while it is still "reading"."""
    fake = FakeClaude(_fixed())
    real = fake.beta.messages.create

    def create(**kw):
        change()
        return real(**kw)
    fake.beta.messages.create = create
    return fake


def test_an_ask_made_before_an_undo_is_refused_after_it(sm):
    _, hid = add(sm, read_id=read(sm)["read_id"])
    intake_history.apply(sm, hid, item=0, values={"nozzle": 240})
    fake = _overtaken(lambda: intake_history.undo(sm, hid, 1))
    p = intake_history.revise(sm, hid, "nozzle is 245", client=fake)
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.apply(sm, hid, proposal=p["proposal"])
    assert e.value.status == 409 and e.value.code == "stale"
    assert intake_history.get(hid)["saved"][0]["values"]["nozzle"] == 220


def test_an_ask_made_before_a_hand_save_is_refused_after_it(sm):
    _, hid = add(sm, read_id=read(sm)["read_id"])
    fake = _overtaken(lambda: intake_history.apply(sm, hid, item=0, values={"bed": 60}))
    p = intake_history.revise(sm, hid, "nozzle is 245", client=fake)
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.apply(sm, hid, proposal=p["proposal"])
    assert e.value.status == 409 and e.value.code == "stale"
    assert intake_history.get(hid)["saved"][0]["values"]["nozzle"] == 220


def test_an_ask_then_a_hand_save_then_accept_is_refused(sm):
    _, hid = add(sm, read_id=read(sm)["read_id"])
    p = intake_history.revise(sm, hid, "nozzle is 245", client=FakeClaude(_fixed()))
    intake_history.apply(sm, hid, item=0, values={"bed": 60})
    with pytest.raises(intake_history.HistoryError) as e:                    # a write drops the held proposals
        intake_history.apply(sm, hid, proposal=p["proposal"])
    assert e.value.status in (404, 409)
    assert intake_history.get(hid)["saved"][0]["values"]["nozzle"] == 220


def test_an_ask_then_accept_with_nothing_between_is_applied(sm):
    _, hid = add(sm, read_id=read(sm)["read_id"])
    p = intake_history.revise(sm, hid, "nozzle is 245", client=FakeClaude(_fixed()))
    rec = intake_history.apply(sm, hid, proposal=p["proposal"])
    assert rec["saved"][0]["values"]["nozzle"] == 245


def test_ai_off_refuses_a_revision():
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.revise(None, "0" * 12, "brand is X", ai_on=False)
    assert e.value.code == "ai_off"


# ---------------------------------------------------------------- the API and the command line

def _client(sm, claude=None):
    c = TestClient(create_app(sm=sm, claude=claude))
    c.headers["Authorization"] = "Bearer " + pairing.redeem_code(pairing.issue("Pixel").code)
    return c


def test_the_api_records_an_add_with_its_read_and_serves_history(sm):
    c = _client(sm, FakeClaude(copy.deepcopy(READ)))
    files = [("photo", ("a.jpg", JPEG, "image/jpeg"))]
    rid = c.post("/api/intake/read", files=files).json()["read_id"]
    it = {k: v for k, v in ITEM.items() if k not in ("photos", "existing_filament_id", "estimates", "sealed_reason")}
    r = c.post("/api/intake/add", json={"items": [it], "dry_run": False, "read_id": rid}).json()
    hid = r["history_id"]
    lst = c.get("/api/intake/history").json()
    assert lst["records"][0]["id"] == hid and lst["keep"] == 20
    full = c.get(f"/api/intake/history/{hid}").json()
    assert full["device"] == "Pixel" and full["photos"] == 1
    ph = c.get(f"/api/intake/history/{hid}/photos/1")
    assert ph.status_code == 200 and ph.headers["content-type"] == "image/jpeg" and ph.content == JPEG
    assert c.get(f"/api/intake/history/{hid}/photos/2").status_code == 404
    done = c.post(f"/api/intake/history/{hid}/apply", json={"item": 0, "values": {"nozzle": 230}}).json()
    assert done["state"] == "edited" and done["revisions"][0]["device"] == "Pixel"
    assert c.post(f"/api/intake/history/{hid}/undo", json={}).json()["state"] == "detected"
    assert c.post(f"/api/intake/history/{hid}/apply", json={"item": 0, "values": {"x": 1}}).json()["error"] \
        == "bad_request"
    assert c.get("/api/intake/history/zzz").status_code == 404
    dry = c.post("/api/intake/add", json={"items": [it], "dry_run": True}).json()
    assert "history_id" not in dry


def test_the_api_refuses_a_revision_when_ai_is_off(sm):
    config.save({**config.load_raw(), "placement": {"box_count": 2}, "modules": {"server": True}})
    c = _client(sm)
    _, hid = add(sm)
    r = c.post(f"/api/intake/history/{hid}/revise", json={"note": "brand is X"})
    assert r.status_code == 409 and r.json()["error"] == "ai_off"
    assert c.get("/api/intake/history").json()["ai"] is False


def test_history_needs_a_token(sm):
    c = TestClient(create_app(sm=sm))
    assert c.get("/api/intake/history").status_code == 401


def test_cli_lists_records_with_their_photo_paths(sm, capsys, monkeypatch):
    from spoolwarden import cli
    from spoolwarden.cli import intake_recent
    monkeypatch.setattr(cli.cmd_intake, "Spoolman", lambda url: sm)
    monkeypatch.setattr(intake_recent, "Spoolman", lambda url: sm)
    _, hid = add(sm, read_id=read(sm)["read_id"])
    assert cli.main(["intake", "history"]) == 0
    out = capsys.readouterr().out
    assert hid in out and "SUNLU PLA+ Grey" in out
    assert cli.main(["intake", "show", hid, "--photos"]) == 0
    assert "photo1.jpg" in capsys.readouterr().out
    assert cli.main(["intake", "edit", hid, "nozzle=230"]) == 0
    assert "Nozzle 220 C -> 230 C" in capsys.readouterr().out
    assert cli.main(["intake", "show", hid]) == 0
    assert "  1  " in capsys.readouterr().out
    assert cli.main(["intake", "undo", hid]) == 0
    assert cli.main(["intake", "edit", hid, "nozzle"]) == 2


def test_cli_edits_some_of_the_spools(sm, capsys, monkeypatch):
    from spoolwarden import cli
    from spoolwarden.cli import intake_recent
    monkeypatch.setattr(cli.cmd_intake, "Spoolman", lambda url: sm)
    monkeypatch.setattr(intake_recent, "Spoolman", lambda url: sm)
    r, hid = add(sm, count=2)
    assert cli.main(["intake", "edit", hid, "color_hex=FF0000", "--spools", str(r.spool_ids[1])]) == 0
    assert sm.get(f"spool/{r.spool_ids[0]}")["filament"]["color_hex"] == "8A8C8E"
    assert sm.get(f"spool/{r.spool_ids[1]}")["filament"]["color_hex"] == "FF0000"
    assert cli.main(["intake", "edit", hid, "color_hex=00FF00", "--spools", "x"]) == 2


def test_a_corrected_brand_joins_the_filament_that_has_it_and_takes_its_values(sm):
    _, other = add(sm, it={**ITEM, "vendor": "Polymaker", "nozzle": 210, "density": 1.20})
    pf = sm.get(f"spool/{intake_history.get(other)['saved'][0]['spool_ids'][0]}")["filament"]["id"]
    r, hid = add(sm)
    rec = intake_history.apply(sm, hid, item=0, values={"vendor": "Polymaker"})
    assert sm.get(f"spool/{r.spool_ids[0]}")["filament"]["id"] == pf
    v = rec["saved"][0]["values"]
    assert v["nozzle"] == 210 and v["density"] == 1.20 and rec["revisions"][-1]["filaments"]["created"] is False


def test_the_intake_station_save_is_recorded_with_its_photo(sm, monkeypatch):
    from spoolwarden import station_flow
    out = read(sm, images=(JPEG,))
    item = {k: v for k, v in ITEM.items() if k not in ("photos", "estimates")}
    item["read_id"] = out["read_id"]
    r = station_flow.save(sm, RULES, {"uid": "a:b:c:d:e:f:1", "gross_g": 1300, "filament": item, "dry_run": False})
    (s,) = intake_history.list_records(True)["records"]
    rec = intake_history.get(s["id"])
    assert rec["source"] == "station" and rec["photos"] == 1 and rec["weight"] == 1300
    assert rec["saved"][0]["spool_ids"] == [r["spool_id"]]


# ---------------------------------------------------------------- records as XML

def test_a_record_and_a_pending_read_are_xml_files(sm):
    out = read(sm)
    pend = config.paths().state / "intake-history" / "pending" / out["read_id"]
    assert (pend / "read.xml").is_file() and (pend / "read.json").is_file()          # both forms for one release
    r, hid = add(sm, read_id=out["read_id"])
    assert not pend.exists()                                                    # taken: both forms of the read are gone
    d = intake_history._dir(hid)
    assert (d / "record.xml").is_file() and (d / "record.json").is_file()        # both forms for one release
    rec = intake_history.get(hid)
    assert rec["read"]["items"][0]["vendor"] == "SUNLU" and rec["photos"] == 2
    assert intake_history.list_records(True)["count"] == 1


def test_a_record_json_is_read_moved_once_and_keeps_its_version_count(sm):
    r, hid = add(sm)
    d = intake_history._dir(hid)
    rec = intake_history._load(hid)
    assert intake_history._version(rec) == 0
    (d / "record.xml").unlink()
    (d / "record.json").write_text(json.dumps(rec), encoding="utf-8")
    got = intake_history._load(hid)
    assert got == rec and intake_history._version(got) == 0
    assert (d / "record.xml").is_file() and (d / "record.json").is_file()
    assert intake_history.list_records(True)["count"] == 1


def test_a_damaged_record_xml_with_its_json_beside_it_serves_the_json_and_keeps_the_xml_aside(sm):
    r, hid = add(sm)
    d = intake_history._dir(hid)
    assert (d / "record.json").is_file()                          # both forms, the usual state for one release
    (d / "record.xml").write_text("<record", encoding="utf-8")
    assert intake_history._load(hid)["id"] == hid
    assert any("record.xml" in p for p in statexml.problems())
    assert (d / "record.xml").read_text(encoding="utf-8") == "<record"       # a read never writes over it
    rec = intake_history._load(hid)
    intake_history._save(rec)                                     # the next save keeps the damaged file aside
    assert (d / "record.xml.unreadable").read_text(encoding="utf-8") == "<record"
    assert intake_history._load(hid)["id"] == hid and (d / "record.xml").is_file()


def test_a_damaged_record_xml_is_no_such_record_not_a_crash(sm):
    r, hid = add(sm)
    (intake_history._dir(hid) / "record.json").unlink()          # with no JSON form beside it there is nothing to read
    (intake_history._dir(hid) / "record.xml").write_text("<record", encoding="utf-8")
    with pytest.raises(intake_history.HistoryError):
        intake_history._load(hid)
    assert any("record.xml" in p for p in statexml.problems())


# ---------------------------------------------------------------- rework: the mode, and the old form for one release

@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="file modes are the Hub's on Linux")
def test_a_record_json_moved_to_xml_keeps_its_private_mode(sm):
    r, hid = add(sm)
    d = intake_history._dir(hid)
    rec = intake_history._load(hid)
    (d / "record.xml").unlink()
    rec.pop("version")
    (d / "record.json").write_text(json.dumps(rec), encoding="utf-8")
    os.chmod(d / "record.json", 0o600)
    got = intake_history._load(hid)
    assert stat.S_IMODE(os.stat(d / "record.xml").st_mode) == 0o600
    assert intake_history._version(got) == 0                    # a record with no counter keeps counting from 0


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="file modes are the Hub's on Linux")
def test_a_pending_read_json_moved_to_xml_keeps_its_private_mode(sm, monkeypatch):
    out = read(sm)
    pend = config.paths().state / "intake-history" / "pending" / out["read_id"]
    body = statexml.read(pend / "read.json")
    (pend / "read.xml").unlink()
    (pend / "read.json").write_text(json.dumps(body), encoding="utf-8")
    os.chmod(pend / "read.json", 0o600)
    modes = []
    real = intake_history.shutil.rmtree

    def rmtree(path, *a, **kw):                                 # the pending folder is deleted right after the read
        if os.path.exists(os.path.join(path, "read.xml")):
            modes.append(stat.S_IMODE(os.stat(os.path.join(path, "read.xml")).st_mode))
        return real(path, *a, **kw)

    monkeypatch.setattr(intake_history.shutil, "rmtree", rmtree)
    r, hid = add(sm, read_id=out["read_id"])                    # record_save reads the pending read
    assert modes == [0o600]                                     # moved to XML at the private mode, not 0644
    assert intake_history.get(hid)["read"]["items"][0]["vendor"] == "SUNLU"


def test_a_record_keeps_record_json_beside_record_xml_for_one_release(sm):
    r, hid = add(sm)
    d = intake_history._dir(hid)
    if hasattr(os, "geteuid"):                                              # modes are the Hub's on Linux; the content runs everywhere
        assert stat.S_IMODE(os.stat(d / "record.json").st_mode) == 0o600
    old = json.loads((d / "record.json").read_text(encoding="utf-8"))      # what v0.6.2 reads after a rollback
    assert old == intake_history._load(hid) and old["id"] == hid and old["saved"]
    rec = intake_history._load(hid)
    rec["device"] = "changed"
    intake_history._save(rec)
    assert json.loads((d / "record.json").read_text(encoding="utf-8"))["device"] == "changed"
    assert intake_history.list_records(True)["count"] == 1


def test_photo_thumb_bounds_size_and_sets_cache_headers(sm):
    _, hid = add(sm, read_id=read(sm)["read_id"])
    small = intake_history.photo_thumb(hid, 1)
    assert small == JPEG
    hdrs = intake_history.photo_headers(small, thumb=True)
    assert hdrs["Cache-Control"] == intake_history.PHOTO_CACHE
    assert hdrs["Content-Length"] == str(len(small))
    assert hdrs["ETag"].startswith('"') and hdrs["ETag"].endswith('"')
    assert hdrs["X-Content-Type-Options"] == "nosniff"
    with pytest.raises(intake_history.HistoryError) as exc:
        intake_history.photo_thumb(hid, 1, max_bytes=2)
    assert exc.value.status == 413 and exc.value.code == "too_large"
    (intake_history._dir(hid) / "photo1.jpg").write_bytes(b"not-a-jpeg")
    with pytest.raises(intake_history.HistoryError) as bad:
        intake_history.photo_thumb(hid, 1)
    assert bad.value.status == 415 and bad.value.code == "bad_image"


def test_record_locks_reject_invalid_ids_and_prune_removes_deleted_locks(sm, monkeypatch):
    intake_history._RECORD_LOCKS.clear()
    with pytest.raises(intake_history.HistoryError) as exc:
        intake_history._record_lock("not-a-valid-rid!")
    assert exc.value.status == 404 and "not-a-valid-rid!" not in intake_history._RECORD_LOCKS
    _, hid1 = add(sm)
    _, hid2 = add(sm)
    intake_history._record_lock(hid1)
    intake_history._record_lock(hid2)
    assert hid1 in intake_history._RECORD_LOCKS and hid2 in intake_history._RECORD_LOCKS
    monkeypatch.setattr(intake_history, "keep", lambda cfg=None: 1)
    gone = intake_history.prune()
    assert len(gone) == 1 and gone[0] not in intake_history._RECORD_LOCKS


# ---------------------------------------------------------------- a save with an id

def _keyed(saved, key="save-1", **more):
    return intake_history.record_save(saved, source="phone", save_key=key, **more)


def test_a_save_with_an_id_has_one_record_however_often_it_is_asked(sm):
    res = read(sm)
    r, _ = add(sm, read_id=None)
    before = len(intake_history._ids_newest_first())
    rid = _keyed(r.saved, read_id=res["read_id"], at="2026-12-01T10:00:00+00:00")
    rec = intake_history._load(rid)
    assert rec["at"] == "2026-12-01T10:00:00+00:00" and len(intake_history._photos(intake_history._dir(rid))) == 2
    assert _keyed(r.saved, read_id=res["read_id"]) == rid and intake_history._load(rid) == rec
    assert len(intake_history._ids_newest_first()) == before + 1 and _keyed(r.saved, key="save-2") != rid


@pytest.mark.parametrize("stop", ["photo", "record", "publish", "marker"])
def test_a_record_that_was_interrupted_is_finished(sm, monkeypatch, stop):
    res = read(sm)
    r, _ = add(sm, read_id=None)
    before = len(intake_history._ids_newest_first())

    class Stop(BaseException):
        """The process ends here: nothing of it is cleaned up."""

    def halt(*_args, **_kw):
        raise Stop
    with monkeypatch.context() as cut:
        cut.setattr(intake_history.safe_fs, "rmtree", lambda path: None)
        if stop == "record":
            cut.setattr(intake_history, "_write_record", halt)
        elif stop == "publish":
            cut.setattr(intake_history.safe_fs, "rename", halt)
        else:
            write, name = intake_history._write_atomic, {"photo": "photo2.jpg", "marker": "made"}[stop]
            cut.setattr(intake_history, "_write_atomic", lambda path, *a, **kw: halt() if path.name == name else write(path, *a, **kw))
        with pytest.raises(Stop):
            _keyed(r.saved, read_id=res["read_id"])
    rid = _keyed(r.saved, read_id=res["read_id"])
    assert len(intake_history._photos(intake_history._dir(rid))) == 2 and (intake_history._dir(rid) / "made").is_file()
    assert len(intake_history._ids_newest_first()) == before + 1
    assert [p.name for p in intake_history._root().iterdir() if p.name.startswith(".record-")] == []


def test_a_save_with_an_id_says_that_its_record_failed(sm, monkeypatch):
    r, _ = add(sm)

    def fail(*_args, **_kw):
        raise OSError("a full disk")
    monkeypatch.setattr(intake_history, "_write_record", fail)
    with pytest.raises(OSError):
        _keyed(r.saved)
    assert intake_history.record_save(r.saved, source="phone") is None       # without an id the save goes on, as before


def test_undo_refuses_when_the_number_belongs_to_another_spool_by_now(sm, monkeypatch):
    """The record is older than the spool that has its number: nothing is written."""
    monkeypatch.setattr(intake_history, "_now", lambda: "2020-01-01T00:00:00Z")
    r = inventory.add_and_link(sm, [{**{k: ITEM[k] for k in ("vendor", "name", "material", "color_hex", "net", "tare",
                                                             "density")}, "count": 1}], RULES, False, None)
    hid = intake_history.record_save([{k: v for k, v in s.items() if k != "registered"} for s in r.saved],
                                     source="phone")        # a record from before the spools' `registered` was kept
    with monkeypatch.context() as m:                        # changed while the number was still the entry's spool
        m.setattr(intake_history.spool_reuse, "other_than_saved", lambda *_: False)
        intake_history.apply(sm, hid, item=0, values={"nozzle": 230})
    before = sm.get(f"spool/{r.spool_ids[0]}")
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.undo(sm, hid, None)
    assert e.value.code == "spool_changed"
    assert sm.get(f"spool/{r.spool_ids[0]}") == before
    assert not intake_history.get(hid)["revisions"][-1].get("undone")


@pytest.mark.parametrize("way", ["hand", "reader", "some"])
def test_a_change_refuses_when_the_number_belongs_to_another_spool_by_now(sm, monkeypatch, way):
    """Edit by hand, a Label Reader correction and a change to some of the spools: the check of undo, before a write."""
    monkeypatch.setattr(intake_history, "_now", lambda: "2020-01-01T00:00:00Z")
    rid = read(sm)["read_id"]
    r = inventory.add_and_link(sm, [{**{k: ITEM[k] for k in ("vendor", "name", "material", "color_hex", "net", "tare",
                                                             "density")}, "count": 2}], RULES, False, None)
    hid = intake_history.record_save([{k: v for k, v in s.items() if k != "registered"} for s in r.saved],
                                     source="phone", read_id=rid)
    if way == "reader":
        p = intake_history.revise(sm, hid, "brand is Polymaker", client=FakeClaude(_fixed()))
        change = {"proposal": p["proposal"]}
    else:
        change = {"item": 0, "values": {"vendor": "Polymaker"}}
        if way == "some":
            change["spool_ids"] = r.spool_ids[:1]
    before = [sm.get(f"spool/{s}") for s in r.spool_ids], sm.get("filament"), intake_history.get(hid)
    with pytest.raises(intake_history.HistoryError) as e:
        intake_history.apply(sm, hid, **change)
    assert (e.value.status, e.value.code) == (409, "spool_changed")
    assert ([sm.get(f"spool/{s}") for s in r.spool_ids], sm.get("filament"), intake_history.get(hid)) == before


def test_undo_goes_on_for_the_spools_of_the_entry_when_one_was_deleted(sm, monkeypatch):
    r, hid = add(sm, count=2)
    intake_history.apply(sm, hid, item=0, values={"nozzle": 230})
    provider = type(intake_history.inventory_provider(sm))
    real = provider.get_spool

    def get_spool(self, number):
        if number == r.spool_ids[0]:
            raise InventoryError("deleted", 404)
        return real(self, number)

    monkeypatch.setattr(provider, "get_spool", get_spool)
    intake_history.undo(sm, hid, None)
    assert intake_history.get(hid)["revisions"][-1]["undone"]


def test_the_history_of_a_spool_leaves_out_the_spool_that_had_its_number_before(sm):
    """The details of a spool (web, phone app, command line) ask the events of `spool:<id>`."""
    r, _ = add(sm)
    number = r.spool_ids[0]
    subject = {"type": "spool", "id": str(number), "name": "x"}
    then = datetime(2020, 1, 1, tzinfo=timezone.utc)
    old = events.store().write("spool.opened", subject, {"type": "hub"}, now=then)
    new = events.store().write("spool.moved", subject, {"type": "hub"})
    for window in ({"newest": 10}, {"since": old["id"] - 1}):
        got = alerts_api.events_answer(subject=f"spool:{number}", activity=True, **window)["events"]
        assert new["id"] in [e["id"] for e in got] and old["id"] not in [e["id"] for e in got]
    assert old["id"] in [e["id"] for e in alerts_api.events_answer(activity=True, newest=20)["events"]]
