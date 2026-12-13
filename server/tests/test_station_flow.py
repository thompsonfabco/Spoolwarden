"""The intake station's button flow, server side: /api/station/tag, /recognize, /save (station_flow.py)."""
import copy

import pytest
from fakes.claude_fake import FakeClaude
from starlette.testclient import TestClient

from spoolwarden import config, inventory, pairing, station_flow, tags
from spoolwarden.api import create_app
from spoolwarden.inventory import mutations as inventory_mutations
from spoolwarden.inventory_client import InventoryClient, InventoryError

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100
UID = "a:b:c:d:e:f:1"
NATIVE_API = "/api/v1/"
ITEM = {"photos": [0], "existing_filament_id": None, "vendor": "OVERTURE", "name": "PETG Black",
        "material": "PETG", "color_hex": "111111", "net": 1000, "tare": 155, "density": 1.27, "count": 1,
        "nozzle": 240, "bed": 75, "nozzle_range": "230-250", "bed_range": "70-80", "lot": None, "note": "SKU X",
        "estimates": [], "sealed": False, "sealed_reason": "bare spool", "line": "PETG"}


def read_reply(**over):
    return {"questions": [], "items": [{**ITEM, **over}]}


@pytest.fixture(autouse=True)
def fk_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}})  # a legacy config: ai_intake on


@pytest.fixture(autouse=True)
def no_lines(monkeypatch):  # recording product lines needs the library and a build store: not this test's concern
    monkeypatch.setattr(inventory_mutations, "_record_lines", lambda items: None)
    monkeypatch.setattr(inventory_mutations, "_check_parents", lambda items: None)


@pytest.fixture
def sm(fake_inventory):
    s = InventoryClient(fake_inventory)
    s.ensure_fields()
    return s


def auth() -> dict:
    return {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue('station').code)}"}


def client(sm, claude=None) -> TestClient:
    return TestClient(create_app(sm=sm, claude=claude))


def recognize(c, h, image=JPEG):
    return c.post("/api/station/recognize", headers=h, files=[("image", ("s.jpg", image, "image/jpeg"))])


def save(c, h, **body):
    return c.post("/api/station/save", headers=h, json={"uid": UID, **body})


# ---------- screen lines ----------

def test_lines_title_then_two_wrapped_lines_ascii_only():
    out = station_flow.lines("A very long spool title here", "Polymaker Panchroma Matte PLA Galaxy Black", "3rd")
    assert out[0] == "A very long spool"[:16] and len(out) == 3
    assert all(len(x) <= 21 for x in out[1:])
    assert station_flow.lines("Café", "naïve") == ["Cafe", "naive"]
    assert all(all(" " <= ch <= "~" for ch in line) for line in station_flow.lines("Café ✓", "naïve ✓ x"))


# ---------- auth ----------

def test_routes_need_a_paired_device(sm):
    c = client(sm)
    for method, path in (("GET", f"/api/station/tag/{UID}"), ("POST", "/api/station/recognize"),
                         ("POST", "/api/station/save")):
        assert c.request(method, path).status_code == 401, path


# ---------- tag ----------

def test_unknown_tag_is_new(sm):
    r = client(sm).get(f"/api/station/tag/{UID}", headers=auth())
    assert r.status_code == 200
    assert r.json() == {"known": False, "uid": tags.normalize_uid(UID), "display": ["New Tag Scanned"],
                  "speak": "New Tag Scanned"}


def test_known_tag_shows_the_spool(sm):
    c, h = client(sm), auth()
    assert save(c, h, gross_g=900, item=ITEM).status_code == 200
    r = c.get(f"/api/station/tag/{UID}", headers=h).json()
    assert r["known"] is True and r["spool"]["name"] == "PETG Black" and r["spool"]["remaining_g"] == 745
    assert r["display"][0] == "PETG Black" and "745 g left" in r["display"][2]
    assert r["speak"] == "P E T G Black OVERTURE P E T G"


# ---------- recognize ----------

def test_recognize_with_claude(sm):
    fake = FakeClaude(read_reply())
    r = recognize(client(sm, fake), auth())
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["source"] == "claude" and b["confidence"] == "high" and b["item"]["vendor"] == "OVERTURE"
    assert b["display"] == ["PETG Black", "OVERTURE PETG", "opened"]  # the screen keeps "PETG"
    assert b["speak"] == "P E T G Black OVERTURE P E T G"  # the name says it too; the maker in capitals is not spelled
    assert len(fake.calls) == 1


def test_recognize_ignores_a_fresh_tap_so_the_photo_decides_sealed(sm, monkeypatch):
    from spoolwarden import tagsources
    monkeypatch.setattr(tagsources, "fresh_unknown_tag", lambda cfg, sm: {"nfc_id": UID, "age_seconds": 2})
    b = recognize(client(sm, FakeClaude(read_reply(sealed=True, sealed_reason="in vacuum bag"))), auth()).json()
    assert b["item"]["sealed"] is True and b["display"][2] == "sealed"


def test_unsure_read_is_low_confidence_with_a_question_mark(sm):
    b = recognize(client(sm, FakeClaude(read_reply(sealed_reason="unsure", estimates=["vendor"]))), auth()).json()
    assert b["confidence"] == "low" and b["display"][0].endswith("?") and b["display"][2] == "?"


def test_no_recognizer_says_use_phone(sm):
    cfg = config.load()
    cfg["modules"] = {"spoolman": True, "server": True, "ai_intake": False}
    config.save(cfg)
    r = recognize(client(sm, FakeClaude(read_reply())), auth())
    assert r.status_code == 409 and r.json()["error"] == "no_recognizer"
    assert r.json()["display"] == ["No AI on server", "use phone"]


def test_local_reader_first_then_claude(sm, fake_reader):
    from fakes import local_reader_fake
    url, data = fake_reader
    cfg = config.load()
    cfg["modules"] = {"spoolman": True, "server": True, "ai_intake": True, "local_intake": True}
    cfg["local_intake"] = {"url": url}
    config.save(cfg)
    assert station_flow.recognizers(config.load()) == ["local", "claude"]
    fake = FakeClaude(read_reply())
    b = recognize(client(sm, fake), auth()).json()
    assert b["source"] == "local" and b["item"]["vendor"] == "SUNLU" and len(data["reads"]) == 1 and not fake.calls
    data["read"] = local_reader_fake.reply(confidence=0.3)       # the local reader is unsure: Claude reads it
    b = recognize(client(sm, fake), auth()).json()
    assert b["source"] == "claude" and len(fake.calls) == 1


def test_local_reader_alone(sm, fake_reader):
    url, _ = fake_reader
    cfg = config.load()
    cfg["modules"] = {"spoolman": True, "server": True, "local_intake": True}
    cfg["local_intake"] = {"url": url}
    config.save(cfg)
    assert station_flow.recognizers(config.load()) == ["local"]
    assert recognize(client(sm), auth()).json()["source"] == "local"


def test_read_failure_is_502_with_a_display(sm):
    import anthropic
    r = recognize(client(sm, FakeClaude(raises=anthropic.APIConnectionError(request=None))), auth())
    assert r.status_code == 502 and r.json()["error"] == "read_failed"
    assert r.json()["display"] == ["Read failed", "try again, or", "use the phone"]


def test_bad_photo_is_400(sm):
    r = recognize(client(sm, FakeClaude(read_reply())), auth(), image=b"not an image")
    assert r.status_code == 400 and r.json()["display"][0] == "Bad photo"


def test_recognize_accepts_multiple_images(sm, monkeypatch):
    from spoolwarden import intake
    seen_images = []
    real_read = intake.read_labels

    def spy_read(sm_arg, images, *args, **kwargs):
        seen_images.append(list(images))
        return real_read(sm_arg, images, *args, **kwargs)

    monkeypatch.setattr(intake, "read_labels", spy_read)
    img1 = b"\xff\xd8\xff\xe0" + b"a" * 100
    img2 = b"\xff\xd8\xff\xe0" + b"b" * 100
    r = client(sm, FakeClaude(read_reply())).post(
        "/api/station/recognize",
        headers=auth(),
        files=[("image", ("s1.jpg", img1, "image/jpeg")), ("image", ("s2.jpg", img2, "image/jpeg"))],
    )
    assert r.status_code == 200, r.text
    assert seen_images == [[img1, img2]]


# ---------- save ----------

def test_save_new_opened_spool_links_the_tag_and_places_it(sm):
    c, h = client(sm), auth()
    r = save(c, h, gross_g=900, item=ITEM)
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["created"] is True and b["sealed"] is False and b["remaining_g"] == 745 and b["location"]
    s = sm.get(f"spool/{b['spool_id']}")
    assert tags.stored(s) == tags.normalize_uid(UID) and s["first_used"]
    assert b["display"][0] == "Saved" and b["speak"] == "Saved P E T G Black"


def test_save_new_sealed_spool_links_the_tag_and_stays_sealed(sm):
    c, h = client(sm), auth()
    b = save(c, h, gross_g=1180, item={**ITEM, "sealed": True, "sealed_reason": "in vacuum bag"}).json()
    s = sm.get(f"spool/{b['spool_id']}")
    assert b["sealed"] is True and s["remaining_weight"] == 1000
    assert tags.stored(s) == tags.normalize_uid(UID) and not s.get("first_used")
    assert inventory.SEALED_COMMENT in (s.get("comment") or "")


@pytest.mark.parametrize("gross,sealed", [(1150, True), (1140, True), (1100, False)])
def test_unsure_photo_falls_back_to_the_weight(sm, gross, sealed):
    b = save(client(sm), auth(), gross_g=gross, item={**ITEM, "sealed_reason": "unsure"}).json()
    assert b["sealed"] is sealed  # full = net 1000 + tare 155; within 20 g counts as sealed


def test_save_existing_spool_updates_only_the_weight(sm):
    c, h = client(sm), auth()
    sid = save(c, h, gross_g=900, item=ITEM).json()["spool_id"]
    loc = sm.get(f"spool/{sid}")["location"]
    b = save(c, h, gross_g=500, spool_id=sid).json()
    assert b["created"] is False and b["remaining_g"] == 345 and b["location"] == loc
    b = save(c, h, gross_g=400).json()  # the tag alone finds the spool
    assert b["spool_id"] == sid and b["remaining_g"] == 245


def test_save_refusals(sm):
    c, h = client(sm), auth()
    r = save(c, h, gross_g=900)
    assert r.status_code == 409 and r.json()["error"] == "no_filament"
    r = save(c, h, gross_g=0, item=ITEM)
    assert r.status_code == 422 and r.json()["error"] == "no_weight"
    r = save(c, h, gross_g="heavy", item=ITEM)
    assert r.status_code == 400
    sid = save(c, h, gross_g=900, item=ITEM).json()["spool_id"]
    r = save(c, h, gross_g=100)  # below the spool's tare
    assert r.status_code == 422 and r.json()["error"] == "weight_out_of_range"
    r = c.post("/api/station/save", headers=h, json={"uid": "4:1:2:3:4:5:6", "gross_g": 900, "spool_id": sid})
    assert r.status_code == 409 and r.json()["error"] == "tag_mismatch"


def test_dry_run_writes_nothing(sm):
    c, h = client(sm), auth()
    b = save(c, h, gross_g=900, item=ITEM, dry_run=True).json()
    assert b["dry"] is True and b["display"][0] == "Would save"
    assert inventory.by_tag(sm, UID) is None and sm.get("spool") == []


def _unlinked_sealed_spool(sm, monkeypatch):
    """A sealed spool Spoolman holds with no tag: the save whose link step failed (the retry's starting point)."""
    real = inventory.link_tag
    monkeypatch.setattr(inventory, "link_tag", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("tag did not land")))
    sid = save(client(sm), auth(), gross_g=1180, item={**ITEM, "sealed": True, "sealed_reason": "bag"}).json()["spool_id"]
    monkeypatch.setattr(inventory, "link_tag", real)
    s = sm.get(f"spool/{sid}")
    assert tags.stored(s) is None and inventory.SEALED_COMMENT in s["comment"] and not s.get("first_used")
    return sid


def test_keep_sealed_link_does_not_open(sm, monkeypatch):
    sid = _unlinked_sealed_spool(sm, monkeypatch)
    inventory.link_tag(sm, sid, UID, force=False, dry=False, keep_sealed=True)
    s = sm.get(f"spool/{sid}")
    assert tags.stored(s) == tags.normalize_uid(UID)
    assert inventory.SEALED_COMMENT in s["comment"] and not s.get("first_used")        # linked, still sealed


def test_link_without_keep_sealed_opens_the_spool(sm, monkeypatch):
    sid = _unlinked_sealed_spool(sm, monkeypatch)
    inventory.link_tag(sm, sid, UID, force=False, dry=False, keep_sealed=False)
    s = sm.get(f"spool/{sid}")
    assert tags.stored(s) == tags.normalize_uid(UID)
    assert inventory.SEALED_COMMENT not in (s.get("comment") or "") and s["first_used"]


def test_linking_a_tag_the_spool_already_holds_changes_nothing(sm):
    sid = save(client(sm), auth(), gross_g=1180, item={**ITEM, "sealed": True, "sealed_reason": "bag"}).json()["spool_id"]
    before = copy.deepcopy(sm.get(f"spool/{sid}"))
    assert inventory.link_tag(sm, sid, UID, force=False, dry=False, keep_sealed=False).noop is True
    assert sm.get(f"spool/{sid}") == before


def test_save_accepts_the_panels_filament_key(sm):
    b = save(client(sm), auth(), gross_g=900, filament=ITEM).json()
    assert b["created"] is True and b["remaining_g"] == 745


# ---------- fix round 1 ----------

SEALED = {**ITEM, "sealed": True, "sealed_reason": "in vacuum bag"}


def _spools(sm):
    return len(sm.get("spool?allow_archived=true"))


def test_sealed_save_refuses_a_tag_linked_meanwhile_before_adding(sm, monkeypatch):
    """M1: the by_tag check, the add and the link run under one inventory lock: a tag another save linked since
    station_flow looked (a race) is refused before a second spool is written."""
    c, h = client(sm), auth()
    first = save(c, h, gross_g=1180, item=SEALED).json()["spool_id"]
    n = _spools(sm)
    real, calls = inventory.by_tag, []

    def stale_first_look(s, uid):  # station_flow's own look misses the link; the locked check sees it
        calls.append(uid)
        return None if len(calls) == 1 else real(s, uid)
    monkeypatch.setattr(inventory, "by_tag", stale_first_look)
    r = save(c, h, gross_g=1180, item=SEALED)
    assert r.status_code == 409 and r.json()["error"] == "tag_in_use", r.json()
    assert _spools(sm) == n and tags.stored(sm.get(f"spool/{first}")) == tags.normalize_uid(UID)


def test_sealed_save_link_failure_reports_the_added_spool(sm, monkeypatch):
    """M1: a link that fails after the add says which spool exists, so the panel doesn't invite a blind retry."""
    def broken_link(*a, **kw):
        raise RuntimeError("tag did not land")
    monkeypatch.setattr(inventory, "link_tag", broken_link)
    r = save(client(sm), auth(), gross_g=1180, item=SEALED)
    body = r.json()
    assert r.status_code == 502 and body["error"] == "tag_not_linked", body
    sid = body["spool_id"]
    assert sm.get(f"spool/{sid}") and body["display"][0] == f"Saved #{sid}"[:16]


def test_sealed_by_weight_counts_a_bagged_spool_as_sealed():
    """M2: a spool still in its bag or box weighs more than a bare full spool: heavier is sealed too."""
    it = {"net": 1000, "tare": 155}
    assert station_flow.sealed_by_weight(it, 1300) and station_flow.sealed_by_weight(it, 1135)
    assert not station_flow.sealed_by_weight(it, 1134)


# ---------- final fix wave: the retry after tag_not_linked links that spool, never a second one ----------

@pytest.mark.parametrize("item", [ITEM, SEALED], ids=["opened", "sealed"])
def test_the_retry_after_tag_not_linked_links_the_same_spool(sm, monkeypatch, item):
    c, h = client(sm), auth()
    real = inventory.link_tag
    monkeypatch.setattr(inventory, "link_tag", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("tag did not land")))
    first = save(c, h, gross_g=1180, item=item).json()
    assert first["error"] == "tag_not_linked"
    sid, n = first["spool_id"], _spools(sm)
    before = sm.get(f"spool/{sid}")
    monkeypatch.setattr(inventory, "link_tag", real)
    r = save(c, h, gross_g=1180, spool_id=sid)  # the panel's next long press sends the spool it was told about
    assert r.status_code == 200 and r.json()["spool_id"] == sid and r.json()["created"] is False, r.json()
    assert _spools(sm) == n and tags.stored(sm.get(f"spool/{sid}")) == tags.normalize_uid(UID)
    after = sm.get(f"spool/{sid}")
    assert after["comment"] == before["comment"]  # a sealed spool stays sealed
    if item is SEALED:
        assert after["remaining_weight"] == before["remaining_weight"]


def test_the_retry_never_takes_a_spool_with_another_tag(sm):
    c, h = client(sm), auth()
    sid = c.post("/api/station/save", headers=h, json={"uid": "4:1:2:3:4:5:6", "gross_g": 900,
                                                       "item": ITEM}).json()["spool_id"]
    r = save(c, h, gross_g=900, spool_id=sid)
    assert r.status_code == 409 and r.json()["error"] == "tag_mismatch"
    assert inventory.by_tag(sm, UID) is None


def test_the_retry_gives_an_opened_spool_its_first_used(sm, monkeypatch):
    c, h = client(sm), auth()
    real = inventory.link_tag
    monkeypatch.setattr(inventory, "link_tag", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("tag did not land")))
    sid = save(c, h, gross_g=900, item=ITEM).json()["spool_id"]
    assert not sm.get(f"spool/{sid}").get("first_used")
    monkeypatch.setattr(inventory, "link_tag", real)
    assert save(c, h, gross_g=900, spool_id=sid).status_code == 200
    assert sm.get(f"spool/{sid}")["first_used"]


# ---------- refusals and fall-throughs ----------

def test_a_local_reader_that_errors_falls_through_to_claude(sm, fake_reader):
    url, data = fake_reader
    data["errors"] = [(500, "model_error", None)]             # the local reader answers with an error
    cfg = config.load()
    cfg["modules"] = {"spoolman": True, "server": True, "ai_intake": True, "local_intake": True}
    cfg["local_intake"] = {"url": url}
    config.save(cfg)
    fake = FakeClaude(read_reply(vendor="SUNLU"))
    r = recognize(client(sm, fake), auth())
    assert r.status_code == 200 and r.json()["source"] == "claude" and fake.calls


@pytest.mark.parametrize("uid", ["", "   ", None, 5])
def test_save_needs_a_tag(sm, uid):
    r = save(client(sm), auth(), gross_g=900, item=ITEM, uid=uid)
    assert r.status_code == 400 and r.json()["error"] == "bad_request" and _spools(sm) == 0


@pytest.mark.parametrize("sid", ["7", 7.5, True, [1]])
def test_the_retry_takes_only_a_whole_number_spool_id(sm, sid):
    r = save(client(sm), auth(), gross_g=900, spool_id=sid)
    assert r.status_code == 400 and r.json()["error"] == "bad_request"


def test_inventory_failing_before_any_spool_exists_is_a_502_without_a_spool_id(sm, monkeypatch):
    def fail(*a, **kw):
        raise inventory.AddFailed("spoolman said no", inventory.AddResult())
    monkeypatch.setattr(inventory, "add_and_link", fail)
    r = save(client(sm), auth(), gross_g=900, item=ITEM)
    assert r.status_code == 502 and r.json()["error"] == "spoolman_error" and "spool_id" not in r.json()


def test_a_rejected_item_is_a_422(sm, monkeypatch):
    def reject(*a, **kw):
        raise ValueError("net weight must be positive")
    monkeypatch.setattr(inventory, "add_and_link", reject)
    r = save(client(sm), auth(), gross_g=900, item=ITEM)
    assert r.status_code == 422 and r.json()["error"] == "invalid" and "net weight" in r.json()["message"]


def test_dry_run_save_speaks_what_it_would_save(sm):
    b = save(client(sm), auth(), gross_g=900, item=ITEM, dry_run=True).json()
    assert b["speak"] == "Would save OVERTURE P E T G Black"


# ---------- the inventory changing under a read is an inventory that failed, never a weight problem

CHANGED = "Inventory generation changed during the read."      # what the inventory provider raises for a read it drops


class DriftingInventory:
    """An InventoryProvider whose `get_spool` answers `answers` in turn, then raises the generation-changed ValueError."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def get_spool(self, spool_id):
        if not self.answers:
            raise ValueError(CHANGED)
        return self.answers.pop(0)

    def _unused(self, *a, **kw):
        raise AssertionError("not called by the save")

    list_spools = list_filaments = get_filament = record_usage = list_vendors = _unused      # provider methods the save never calls
    create_spool = create_filament = create_vendor = update_spool = update_filament = _unused      # same


def test_a_retry_save_whose_spool_read_is_dropped_is_an_inventory_error_not_a_422(monkeypatch):
    monkeypatch.setattr(inventory, "by_tag", lambda sm, uid: None)
    with pytest.raises(InventoryError, match=CHANGED):
        station_flow.save(DriftingInventory(), {}, {"uid": UID, "gross_g": 500, "spool_id": 3})


def test_a_sealed_retry_save_whose_second_read_is_dropped_is_not_weight_out_of_range(monkeypatch):
    monkeypatch.setattr(inventory, "by_tag", lambda sm, uid: None)
    monkeypatch.setattr(inventory, "link_tag", lambda *a, **kw: None)
    sealed = {"id": 3, "comment": inventory.SEALED_COMMENT}
    with pytest.raises(InventoryError, match=CHANGED):      # not a FlowError 422 weight_out_of_range
        station_flow.save(DriftingInventory(sealed), {}, {"uid": UID, "gross_g": 500, "spool_id": 3})


def test_a_new_spool_whose_read_back_is_dropped_is_an_inventory_error(monkeypatch):
    from types import SimpleNamespace
    from spoolwarden import intake_history
    monkeypatch.setattr(inventory, "by_tag", lambda sm, uid: None)
    monkeypatch.setattr(inventory, "add_and_link", lambda *a, **kw: SimpleNamespace(saved=[], spool_ids=[5], lines=[]))
    monkeypatch.setattr(intake_history, "record_save", lambda *a, **kw: None)
    with pytest.raises(InventoryError, match=CHANGED):
        station_flow.save(DriftingInventory(), {}, {"uid": UID, "gross_g": 500, "item": {**ITEM, "sealed": True}})

# P4 session integration: existing routes and authentication remain unchanged.
def _p4_open(c, h, nonce="boot-1"):
    return c.post("/api/station/p4/v1/session", headers=h, json={
        "version": {"major": 1, "minor": 0}, "profile": "crowpanel-p4-5-v1",
        "subtype": "intake-station-p4", "firmware": "0.1.0-dev", "boot_nonce": nonce,
        "usb": True, "audio": True, "max_photo_bytes": 2097152, "max_photos": 8,
    })


def _p4_event(c, h, snapshot, kind, payload, seq=1, action_id=None):
    return c.post("/api/station/p4/v1/events", headers={**h, "X-Session": snapshot["session_id"]}, json={
        "version": {"major": 1, "minor": 0}, "type": kind, "session_id": snapshot["session_id"],
        "flow_id": snapshot["flow_id"], "revision": snapshot["revision"], "sequence": seq,
        "action_id": action_id or f"action-{seq}", "payload": payload,
    })


def _p4_poll(c, h, snapshot, after=0):
    return c.get(f"/api/station/p4/v1/events?after={after}&wait=0",
                 headers={**h, "X-Session": snapshot["session_id"]})


def test_p4_requires_native_station_scope(sm):
    c = client(sm)
    assert _p4_open(c, {}).status_code == 401
    phone = {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue('phone').code)}"}
    assert _p4_open(c, phone).status_code == 403
    station = {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue('P4', scope='station').code)}"}
    assert _p4_open(c, station).json()["projection"]["stage"] == "idle"


def test_p4_session_ownership_replay_and_stale_revision(sm):
    c = client(sm)
    a, b = ({"Authorization": f"Bearer {pairing.redeem_code(pairing.issue(name, scope='station').code)}"}
            for name in ("P4 one", "P4 two"))
    start = _p4_open(c, a).json()
    assert _p4_open(c, a).json() == start
    other = _p4_open(c, b).json()
    assert other["session_id"] != start["session_id"]
    assert _p4_poll(c, b, start).status_code == 409
    r = _p4_event(c, a, start, "nfc", {"uid": UID})
    assert r.status_code == 200, r.text
    assert r.json()["projection"]["stage"] == "lookup"
    current = _p4_poll(c, a, start).json()
    assert current["projection"]["stage"] == "camera"
    assert _p4_event(c, a, start, "nfc", {"uid": UID}).json() == current
    assert _p4_event(c, a, start, "nfc", {"uid": UID}, seq=2).status_code == 409
    assert _p4_poll(c, a, current, current["cursor"]).status_code == 204
    replacement = _p4_open(c, a, "boot-2").json()
    assert replacement["session_id"] != start["session_id"]
    assert _p4_poll(c, a, start).status_code == 409
    assert _p4_poll(c, b, other).json() == other


def test_p4_read_only_known_spool_and_bad_proof(sm):
    c, h = client(sm), {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue('P4', scope='station').code)}"}
    saved = save(c, h, gross_g=900, item=ITEM)
    assert saved.status_code == 200
    start = _p4_open(c, h).json()
    assert _p4_event(c, h, start, "nfc", {"uid": UID}).status_code == 200
    weighing = _p4_poll(c, h, start).json()
    assert weighing["projection"]["stage"] == "weigh"
    assert weighing["projection"]["title"] == "PETG Black"
    sample = {"epoch": 1, "placement_id": 1, "sample_sequence": 3, "age_ms": 3001,
              "unit": 2, "gross_g": 600, "status": "stable"}
    assert _p4_event(c, h, weighing, "weigh", {"proof": sample}, seq=2).status_code == 422
    sample["age_ms"] = 8
    ready = _p4_event(c, h, weighing, "weigh", {"proof": sample}, seq=2).json()
    assert ready["projection"]["stage"] == "ready"
    assert "confirm_save" not in ready["projection"]["actions"]
    assert c.post("/api/station/p4/v1/actions", headers=h, json={}).status_code == 503
    assert c.get("/api/station/p4/v1/actions/missing", headers=h).status_code == 404
    assert c.get(f"/api/station/tag/{UID}", headers=h).json()["spool"]["remaining_g"] == 745


def test_p4_grant_hash_and_single_use(sm):
    import hashlib
    import io
    from PIL import Image
    c, h = client(sm), {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue('P4', scope='station').code)}"}
    start = _p4_open(c, h).json()
    assert _p4_event(c, h, start, "nfc", {"uid": UID}).status_code == 200
    camera = _p4_poll(c, h, start).json()
    grant = _p4_event(c, h, camera, "capture", {}, seq=2).json()
    image = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
    data = image.getvalue()
    path = "/api/station/p4/v1/photos/" + grant["projection"]["photo_id"]
    headers = {**h, "X-Session": grant["session_id"], "X-Flow": grant["flow_id"],
               "X-Revision": str(grant["revision"]), "X-SHA256": "0" * 64, "Content-Type": "image/jpeg"}
    assert c.put(path, headers=headers, content=data).status_code == 422
    headers["X-SHA256"] = hashlib.sha256(data).hexdigest()
    uploaded = c.put(path, headers=headers, content=data)
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["projection"]["photo_count"] == 1
    assert c.put(path, headers=headers, content=data).status_code == 409

def test_p4_photo_recognition_and_review(sm):
    import hashlib
    import io
    from PIL import Image

    c = client(sm, FakeClaude(read_reply()))
    h = {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue('P4', scope='station').code)}"}
    start = _p4_open(c, h).json()
    assert _p4_event(c, h, start, "nfc", {"uid": UID}).status_code == 200
    camera = _p4_poll(c, h, start).json()
    grant = _p4_event(c, h, camera, "capture", {}, seq=2).json()
    image = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
    data = image.getvalue()
    headers = {**h, "X-Session": grant["session_id"], "X-Flow": grant["flow_id"],
               "X-Revision": str(grant["revision"]), "X-SHA256": hashlib.sha256(data).hexdigest(),
               "Content-Type": "image/jpeg"}
    photo = c.put("/api/station/p4/v1/photos/" + grant["projection"]["photo_id"], headers=headers, content=data)
    assert photo.status_code == 200, photo.text
    reading = _p4_event(c, h, photo.json(), "recognize", {}, seq=3)
    assert reading.status_code == 200, reading.text
    assert reading.json()["projection"]["stage"] == "recognizing"
    review = _p4_poll(c, h, start).json()
    assert review["projection"]["stage"] == "review", review
    assert review["projection"]["title"] == "PETG Black"
    corrected = _p4_event(c, h, review, "correct", {"field": "name", "value": "PETG Blue"}, seq=4)
    assert corrected.json()["projection"]["title"] == "PETG Blue"
    accepted = _p4_event(c, h, corrected.json(), "accept", {}, seq=5)
    assert accepted.json()["projection"]["stage"] == "weigh"
    assert c.get(f"/api/station/tag/{UID}", headers=h).json()["known"] is False

def test_p4_speech_is_bound_to_current_station_and_flow(sm, monkeypatch):
    from spoolwarden.api import routes_station_p4

    c = client(sm)
    a, b = ({"Authorization": f"Bearer {pairing.redeem_code(pairing.issue(name, scope='station').code)}"}
            for name in ("P4 audio one", "P4 audio two"))
    start, other = _p4_open(c, a).json(), _p4_open(c, b).json()
    assert _p4_event(c, a, start, "nfc", {"uid": UID}).status_code == 200
    camera = _p4_poll(c, a, start).json()
    pid = camera["projection"]["phrase_id"]
    path = "/api/station/p4/v1/speech/" + pid
    sent = []
    def synth(text):
        sent.append(text)
        return b"\x01\x00" * 100
    monkeypatch.setattr(routes_station_p4, "synthesize_phrase", synth)
    assert c.get(path).status_code == 401
    assert c.get(path, headers={**b, "X-Session": start["session_id"]}).status_code == 409
    assert c.get(path, headers={**b, "X-Session": other["session_id"]}).status_code == 404
    assert not sent
    headers = {**a, "X-Session": start["session_id"]}
    out = c.get(path, headers=headers)
    assert out.status_code == 200 and out.content == b"\x01\x00" * 100
    assert out.headers["content-type"] == "application/octet-stream"
    assert sent == ["New spool. Capture label photos."]
    assert _p4_event(c, a, camera, "cancel", {}, seq=2).status_code == 200
    assert c.get(path, headers=headers).status_code == 404
    assert len(sent) == 1


def test_p4_synthesis_uses_hub_voice_preferences(monkeypatch):
    from spoolwarden.api import routes_station_p4 as route

    monkeypatch.setattr(route.config, "load", lambda: {"station": {"tts": "espeak"}})
    monkeypatch.setattr(route.voice_state, "handover_values",
                        lambda cfg: {"speech": True, "speaker": 7, "speed": 120, "volume": 60})
    seen = []
    def fake(text, opts):
        seen.append((text, opts.copy()))
        return b"wav"
    monkeypatch.setattr(route.speech, "synth", fake)
    monkeypatch.setattr(route.speech, "to_p4_pcm", lambda wav: b"\x01\x00" if wav == b"wav" else b"")
    assert route.synthesize_phrase("New spool.") == b"\x01\x00"
    assert seen[0][1]["tts"] == "espeak"
    assert seen[0][1]["speaker"] == 7 and seen[0][1]["speed"] == 120
    monkeypatch.setattr(route.voice_state, "handover_values",
                        lambda cfg: {"speech": False, "volume": 60})
    assert route.synthesize_phrase("New spool.") is None
    assert len(seen) == 1

def test_p4_receipt_recovery_uses_native_authority_and_device_without_session(sm, monkeypatch, tmp_path):
    import json
    import sqlite3
    from contextlib import closing
    from spoolwarden import inventory_identity
    from spoolwarden.inventory_backends import NATIVE_URL
    from spoolwarden.inventory_database import NativeInventory, import_inventory, upgrade_station_receipts, station_snapshot_digest
    from spoolwarden.native_inventory_service import create_app as native_app

    c = client(sm)
    cfg = config.load()
    config.save({**cfg, "inventory_backend": "native", "inventory_url": NATIVE_URL})
    authority = inventory_identity.authority_id(config.load())
    pair = pairing.issue("P4 receipt owner", scope="station")
    token = pairing.redeem_code(pair.code)
    owner = pairing.authorize(token)[0]
    other = pairing.redeem_code(pairing.issue("Other station", scope="station").code)
    phone = pairing.redeem_code(pairing.issue("Phone").code)
    db_path = tmp_path / "receipt-inventory.db"
    with closing(sqlite3.connect(db_path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 2, "weight": 1000}],
                         spools=[{"id": 9, "filament_id": 2, "remaining_weight": 800,
                                  "initial_weight": 1000, "extra": {"nfc_id": json.dumps(UID)}}])
        upgrade_station_receipts(db)
        native = NativeInventory(db)
        expected = native.station_weight_receipt(owner, "action-1", authority,
            uid=UID, spool_id=9, expected_digest=station_snapshot_digest(native.get_spool(9)), remaining_g=600)
    with TestClient(native_app(db_path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        transport = InventoryClient(NATIVE_URL)
        transport.inventory_backend_key = "native"
        def get(path):
            response = local.get(NATIVE_API + path)
            if not response.is_success:
                raise InventoryError("native recovery refusal", status=response.status_code)
            return response.json()
        monkeypatch.setattr(transport, "get", get)
        c.app.state.ctx.sm = transport
        path = "/api/station/p4/v1/actions/action-1"
        def headers(value):
            return {"Authorization": "Bearer " + value}
        assert c.get(path).status_code == 401
        assert c.get(path, headers=headers(phone)).status_code == 403
        assert c.get(path, headers=headers(other)).status_code == 404
        assert c.get(path, headers=headers(token)).json() == expected
        assert c.get(path.replace("action-1", "missing"), headers=headers(token)).status_code == 404
        assert c.post("/api/station/p4/v1/actions", headers=headers(token), json={}).status_code == 503
        inventory_identity.rotate(config.load())
        assert c.get(path, headers=headers(token)).status_code == 404

def test_p4_v2_confirmed_weight_end_to_end_and_lost_reply_recovery(sm, monkeypatch, tmp_path):
    import json
    import sqlite3
    from contextlib import closing
    from spoolwarden.inventory_backends import NATIVE_URL
    from spoolwarden.inventory_database import import_inventory, upgrade_station_receipts
    from spoolwarden.native_inventory_service import create_app as native_app

    c = client(sm)
    config.save({**config.load(), "inventory_backend": "native", "inventory_url": NATIVE_URL})
    token = pairing.redeem_code(pairing.issue("P4 confirmed", scope="station").code)
    h = {"Authorization": "Bearer " + token}
    db_path = tmp_path / "confirmed-inventory.db"
    with closing(sqlite3.connect(db_path)) as db:
        import_inventory(db, vendors=[{"id": 1, "name": "Maker"}],
                         filaments=[{"id": 2, "vendor_id": 1, "name": "PLA blue", "material": "PLA",
                                     "weight": 1000, "spool_weight": 155}],
                         spools=[{"id": 9, "filament_id": 2, "initial_weight": 1000,
                                  "remaining_weight": 800, "extra": {"nfc_id": json.dumps(UID)}}])
        upgrade_station_receipts(db)
    with TestClient(native_app(db_path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        transport = InventoryClient(NATIVE_URL)
        transport.inventory_backend_key = "native"
        calls = []
        def request(method, path, body=None):
            response = local.request(method, NATIVE_API + path, json=body)
            if not response.is_success:
                raise InventoryError("native refusal", status=response.status_code)
            if path.startswith("station-actions/") and method == "POST":
                calls.append(path)
                raise InventoryError("lost response")
            return response.json()
        monkeypatch.setattr(transport, "_request", request)
        c.app.state.ctx.sm = transport
        start = _p4_open(c, h).json()
        assert _p4_event(c, h, start, "nfc", {"uid": UID}).status_code == 200
        weighing = _p4_poll(c, h, start).json()
        sample = {"epoch": 1, "placement_id": 2, "sample_sequence": 3, "age_ms": 8,
                  "unit": 2, "gross_g": 755, "status": "stable"}
        ready = _p4_event(c, h, weighing, "weigh", {"proof": sample}, seq=2).json()
        projection = ready["projection"]
        assert "confirm_save" in projection["actions"], ready
        assert "Remaining 600 g" in projection["message"]
        action = {"version": {"major": 1, "minor": 0}, "type": "confirm_save",
                  "session_id": ready["session_id"], "flow_id": ready["flow_id"],
                  "revision": ready["revision"], "sequence": 3, "action_id": "confirmed-weight",
                  "payload": {"hold_id": projection["hold_id"], "confirmation_id": projection["confirmation_id"],
                              "proof": {**sample, "sample_sequence": 4}}}
        headers = {**h, "X-Session": ready["session_id"]}
        endpoint = "/api/station/p4/v1/actions"
        changed = {**action, "payload": {**action["payload"], "proof": {**sample, "gross_g": 754}}}
        assert c.post(endpoint, headers=headers, json=changed).status_code == 409
        assert not calls
        assert c.post(endpoint, headers=headers, json=action).status_code == 503
        assert len(calls) == 1
        assert local.get(NATIVE_API + "spool/9").json()["remaining_weight"] == 600
        assert _p4_open(c, h, "reboot").status_code == 409
        recovered = c.get(endpoint + "/confirmed-weight", headers=h)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["outcome"] == "effects_pending" and recovered.json()["spool_id"] == 9
        assert c.post(endpoint, headers=headers, json=action).json() == recovered.json()
        assert len(calls) == 1
        assert _p4_open(c, h, "reboot").json()["projection"]["stage"] == "idle"

@pytest.mark.parametrize("gross,sealed,expected", [(900, False, 745), (1150, True, 1000)])
def test_station_create_plan_reuses_legacy_sealed_and_weight_rules(gross, sealed, expected):
    item = station_flow.prepare_new_item({**ITEM, "sealed": sealed}, gross)
    catalog = {"vendors": [], "filaments": [], "spools": []}
    rules = {"box_count": 2}
    plan = inventory_mutations.station_add_plan(catalog, item, rules)
    assert plan["sealed"] is sealed
    assert plan["spool"]["remaining_weight"] == expected
    assert plan["spool"]["spool_weight"] == 155
    assert plan["filament"]["values"]["name"] == ITEM["name"]
    assert plan["vendor"]["values"]["name"] == ITEM["vendor"]
    from spoolwarden import placement
    assert plan["spool"]["location"] == placement.place([item], {}, rules)[0]["location"]


def test_station_create_plan_uses_existing_filament_tare_and_rejects_equal_tare():
    vendor = {"id": 1, "name": ITEM["vendor"]}
    filament = {"id": 2, "name": ITEM["name"], "vendor": vendor, "spool_weight": 200,
                "extra": {"line": '"PETG"'}}
    catalog = {"vendors": [vendor], "filaments": [filament], "spools": []}
    item = station_flow.prepare_new_item(ITEM, 900)
    plan = inventory_mutations.station_add_plan(catalog, item, {"box_count": 2})
    assert plan["filament"]["id"] == 2 and plan["vendor"] is None
    assert plan["spool"]["remaining_weight"] == 700
    with pytest.raises(inventory.ItemsInvalid):
        inventory_mutations.station_add_plan(catalog, station_flow.prepare_new_item(ITEM, 200), {"box_count": 2})

@pytest.mark.parametrize("mode", ["new-open", "new-sealed", "weighed-return", "bare-return"])
def test_p4_native_intake_and_return_actions(sm, monkeypatch, tmp_path, mode):
    import hashlib
    import io
    import json
    import sqlite3
    from contextlib import closing
    from PIL import Image
    from spoolwarden.inventory_backends import NATIVE_URL
    from spoolwarden.inventory_database import import_inventory, upgrade_station_receipts, NativeInventory
    from spoolwarden.native_inventory_service import create_app as native_app

    returning = mode.endswith("return")
    sealed = mode == "new-sealed"
    c = client(sm, FakeClaude(read_reply(sealed=sealed)))
    config.save({**config.load(), "inventory_backend": "native", "inventory_url": NATIVE_URL})
    h = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue("P4 intake", scope="station").code)}
    path = tmp_path / "intake.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[{"id": 1, "name": "Maker"}] if returning else [],
                         filaments=[{"id": 2, "vendor_id": 1, "name": "PLA blue", "material": "PLA",
                                     "weight": 1000, "spool_weight": 155}] if returning else [],
                         spools=[{"id": 9, "filament_id": 2, "initial_weight": 1000, "remaining_weight": 800,
                                  "location": "Printer", "extra": {"nfc_id": json.dumps(UID),
                                  **inventory.prev_extra("Shelf", "2026-01-01T00:00:00Z")}}] if returning else [])
        upgrade_station_receipts(db)
    with TestClient(native_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        transport = InventoryClient(NATIVE_URL)
        transport.inventory_backend_key = "native"
        submits = []
        def request(method, resource, body=None):
            response = local.request(method, NATIVE_API + resource, json=body)
            if method == "POST" and resource.startswith("station-actions/"):
                submits.append(resource)
            if not response.is_success:
                raise InventoryError("native refusal", status=response.status_code)
            return response.json()
        monkeypatch.setattr(transport, "_request", request)
        c.app.state.ctx.sm = transport
        start = _p4_open(c, h).json()
        assert _p4_event(c, h, start, "nfc", {"uid": UID}).status_code == 200
        snap = _p4_poll(c, h, start).json()
        seq = 2
        if not returning:
            grant = _p4_event(c, h, snap, "capture", {}, seq=seq).json()
            image = io.BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            data = image.getvalue()
            headers = {**h, "X-Session": grant["session_id"], "X-Flow": grant["flow_id"],
                       "X-Revision": str(grant["revision"]), "Content-Type": "image/jpeg",
                       "X-SHA256": hashlib.sha256(data).hexdigest()}
            uploaded = c.put("/api/station/p4/v1/photos/" + grant["projection"]["photo_id"], headers=headers, content=data)
            assert uploaded.status_code == 200, uploaded.text
            assert _p4_event(c, h, uploaded.json(), "recognize", {}, seq=3).status_code == 200
            review = _p4_poll(c, h, start).json()
            accepted = _p4_event(c, h, review, "accept", {}, seq=4)
            assert accepted.status_code == 200, accepted.text
            snap, seq = accepted.json(), 5
        bare = mode == "bare-return"
        sample = {"epoch": 1, "placement_id": 2, "sample_sequence": 3, "age_ms": 8,
                  "unit": 2, "gross_g": 1155 if sealed else 755, "status": "stable"}
        ready = _p4_event(c, h, snap, "return_without_weight" if bare else "weigh",
                          {} if bare else {"proof": sample}, seq=seq)
        assert ready.status_code == 200, ready.text
        snap = ready.json()
        projection = snap["projection"]
        kind = "confirm_unweighed_return" if bare else "confirm_weighed_return" if returning else "confirm_save"
        assert kind in projection["actions"], snap
        assert projection["stage"] == ("return_check" if bare else "ready")
        payload = {"confirmation_id": projection["confirmation_id"]}
        if not bare:
            payload.update(hold_id=projection["hold_id"], proof={**sample, "sample_sequence": 4})
        action = {"version": {"major": 1, "minor": 0}, "type": kind, "session_id": snap["session_id"],
                  "flow_id": snap["flow_id"], "revision": snap["revision"], "sequence": seq+1,
                  "action_id": "intake-action", "payload": payload}
        headers = {**h, "X-Session": snap["session_id"]}
        endpoint = "/api/station/p4/v1/actions"
        if returning:
            wrong = {**action, "type": "confirm_save"}
            assert c.post(endpoint, headers=headers, json=wrong).status_code in (409, 422)
            assert not submits
        out = c.post(endpoint, headers=headers, json=action)
        assert out.status_code == 200, out.text
        receipt = out.json()
        assert receipt["durable"] and receipt["outcome"] == "effects_pending"
        assert c.post(endpoint, headers=headers, json=action).json() == receipt
        assert len(submits) == 1
        assert c.get(endpoint + "/intake-action", headers=h).json() == receipt
        with closing(sqlite3.connect(path)) as db:
            inv = NativeInventory(db)
            spool, = inv.list_spools()
            assert spool["id"] == receipt["spool_id"] and tags.stored(spool) == UID
            assert spool["remaining_weight"] == (800 if bare else 1000 if sealed else 600)
            assert not inventory.checked_out(spool)
            if returning:
                assert spool["id"] == 9 and spool["location"] == "Shelf"
            else:
                assert bool(spool.get("first_used")) is not sealed
                assert (inventory.SEALED_COMMENT in spool.get("comment", "")) is sealed

def test_station_operator_reconciliation_recovers_missing_action_without_active_session(sm, monkeypatch, tmp_path):
    import sqlite3
    from contextlib import closing
    from spoolwarden.cli import cmd_inventory
    from spoolwarden.inventory_backends import NATIVE_URL
    from spoolwarden.inventory_database import import_inventory, upgrade_station_receipts
    from spoolwarden.native_inventory_service import create_app as native_app

    c = client(sm)
    config.save({**config.load(), "inventory_backend": "native", "inventory_url": NATIVE_URL})
    token = pairing.redeem_code(pairing.issue("P4 operator recovery", scope="station").code)
    owner = pairing.authorize(token)[0]
    headers = {"Authorization": "Bearer " + token}
    db_path = tmp_path / "reconcile.db"
    with closing(sqlite3.connect(db_path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        upgrade_station_receipts(db)
    with TestClient(native_app(db_path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        transport = InventoryClient(NATIVE_URL)
        transport.inventory_backend_key = "native"
        def request(method, path, body=None):
            response = local.request(method, NATIVE_API + path, json=body)
            if not response.is_success:
                raise InventoryError("native refusal", status=response.status_code)
            return response.json()
        monkeypatch.setattr(transport, "_request", request)
        c.app.state.ctx.sm = transport
        monkeypatch.setattr(cmd_inventory, "_client", lambda: transport)
        audit = []
        monkeypatch.setattr(cmd_inventory.context, "_hub_audit", audit.append)
        endpoint = "/api/station/p4/v1/actions/not-sent"
        assert c.get(endpoint, headers=headers).status_code == 404
        monkeypatch.setattr(cmd_inventory.context, "_require_root", lambda: False)
        assert cmd_inventory.cmd_station_reconcile(owner, "not-sent", True) != 0
        assert c.get(endpoint, headers=headers).status_code == 404
        monkeypatch.setattr(cmd_inventory.context, "_require_root", lambda: True)
        assert cmd_inventory.cmd_station_reconcile(owner, "not-sent", True) == 0
        result = c.get(endpoint, headers=headers).json()
        assert result["outcome"] == "rejected" and result["durable"] is True
        assert len(audit) == 1 and "reconciled" in audit[0]
        assert local.get(NATIVE_API + "spool").json() == []

def test_station_enable_receipts_requires_verified_backup_and_uses_native_store(sm, tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing, nullcontext
    from spoolwarden import backup, inventory_identity
    from spoolwarden.backup import assurance, policy
    from spoolwarden.cli import cmd_inventory
    from spoolwarden.inventory_backends import NATIVE_URL
    from spoolwarden.inventory_database import import_inventory, verify_snapshot
    from spoolwarden.native_inventory_service import create_app as native_app, upgrade_existing_receipts
    from spoolwarden.station_p4 import Refused

    config.save({**config.load(), "inventory_backend": "native", "inventory_url": NATIVE_URL})
    authority = inventory_identity.authority_id(config.load())
    path = tmp_path / "provision.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
    monkeypatch.setattr(policy, "native_db", lambda: path)
    monkeypatch.setattr(cmd_inventory.inventory_migration, "leases", lambda: nullcontext())
    calls = []
    def archive():
        calls.append("backup")
        return tmp_path / "backup.zip"
    monkeypatch.setattr(backup, "create", archive)
    monkeypatch.setattr(assurance, "inspect_retained", lambda *a, **kw: {"integrity": "unverified"})
    def migrate(db_path, store):
        calls.append("migrate")
        upgrade_existing_receipts(db_path, store)
    monkeypatch.setattr(cmd_inventory, "_migrate_station_store", migrate)
    with TestClient(native_app(path), base_url="http://localhost", client=("127.0.0.1", 4000)) as local:
        transport = InventoryClient(NATIVE_URL)
        transport.inventory_backend_key = "native"
        def get(resource):
            result = local.get(NATIVE_API + resource)
            if not result.is_success:
                raise InventoryError("native refusal", status=result.status_code)
            return result.json()
        monkeypatch.setattr(transport, "get", get)
        with pytest.raises(Refused):
            cmd_inventory.enable_station_receipts(transport)
        assert calls == ["backup"]
        with closing(sqlite3.connect(path)) as db:
            verify_snapshot(db, expected_version=1)
        monkeypatch.setattr(assurance, "inspect_retained", lambda *a, **kw: {
            "integrity": "verified", "drill": "isolated", "inventory": "native", "generation": authority})
        assert cmd_inventory.enable_station_receipts(transport) == {"version": 2, "already_enabled": False, "backup": "backup.zip"}
        assert calls == ["backup", "backup", "migrate"]
        assert cmd_inventory.enable_station_receipts(transport) == {"version": 2, "already_enabled": True}

def test_p4_ota_route_requires_paired_idle_session_and_binds_image(sm, monkeypatch):
    from spoolwarden.api import routes_station_p4

    c = client(sm)
    a, b = ({"Authorization": "Bearer " + pairing.redeem_code(pairing.issue(name, scope="station").code)}
            for name in ("P4 update one", "P4 update two"))
    owner = pairing.authorize(a["Authorization"].split()[1])[0]
    seen = []
    def package(device, identity, requested):
        seen.append((device, identity, requested))
        return b"image" if device == owner and requested else b'{"manifest":"test"}' if device == owner else None
    monkeypatch.setattr(routes_station_p4.station_p4_ota, "package", package)
    root = "/api/station/p4/v1/update/"
    assert c.get(root + "manifest.json").status_code == 401
    assert c.get(root + "manifest.json", headers=a).status_code == 409
    start = _p4_open(c, a).json()
    _p4_open(c, b)
    assert c.get(root + "manifest.json", headers=a).status_code == 200
    assert c.get(root + "manifest.json", headers=b).status_code == 204
    image = c.get(root + "images/" + "a"*64 + ".bin", headers=a)
    assert image.content == b"image" and image.headers["content-encoding"] == "identity"
    assert c.get(root + "manifest.json", headers={**a, "Range": "bytes=0-1"}).status_code == 416
    assert _p4_event(c, a, start, "nfc", {"uid": UID}).status_code == 200
    assert c.get(root + "manifest.json", headers=a).status_code == 409
    assert len(seen) == 3

def test_p4_local_voice_review_route(sm, monkeypatch):
    import hashlib
    import io
    from PIL import Image
    from spoolwarden.api import routes_station_p4 as routes

    monkeypatch.setattr(routes.stt, "available", lambda: True)
    c = client(sm, FakeClaude(read_reply()))
    a, b = ({"Authorization": f"Bearer {pairing.redeem_code(pairing.issue(name, scope='station').code)}"}
            for name in ("P4 voice one", "P4 voice two"))
    start = c.post("/api/station/p4/v1/session", headers=a, json={
        "version": {"major": 1}, "profile": "crowpanel-p4-5-v1", "subtype": "intake-station-p4",
        "firmware": "0.1.0-dev", "boot_nonce": "voice", "usb": True, "audio": True, "microphone": True,
        "max_photo_bytes": 2097152, "max_photos": 8}).json()
    other = _p4_open(c, b).json()
    assert _p4_event(c, a, start, "nfc", {"uid": UID}).status_code == 200
    camera = _p4_poll(c, a, start).json()
    assert "request_id" not in camera["projection"]
    grant = _p4_event(c, a, camera, "capture", {}, seq=2).json()
    image = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
    data = image.getvalue()
    headers = {**a, "X-Session": grant["session_id"], "X-Flow": grant["flow_id"],
               "X-Revision": str(grant["revision"]), "X-SHA256": hashlib.sha256(data).hexdigest(),
               "Content-Type": "image/jpeg"}
    photo = c.put("/api/station/p4/v1/photos/" + grant["projection"]["photo_id"], headers=headers, content=data)
    assert photo.status_code == 200
    assert _p4_event(c, a, photo.json(), "recognize", {}, seq=3).status_code == 200
    review = _p4_poll(c, a, start).json()
    path = "/api/station/p4/v1/speech/" + review["projection"]["request_id"]
    headers = {**a, "X-Session": review["session_id"], "X-Flow": review["flow_id"],
               "X-Revision": str(review["revision"]), "Content-Type": "application/octet-stream"}
    heard = []
    def recognize(data):
        heard.append(len(data))
        return ("name", "Ocean Blue")
    monkeypatch.setattr(routes.stt, "correction", recognize)
    pcm = b"\x01\x00" * 1600
    assert c.put(path, headers={**headers, **b, "X-Session": other["session_id"]}, content=pcm).status_code == 409
    assert c.put(path, headers=headers, content=b"x").status_code == 422
    assert c.put(path, headers=headers, content=b"\x00" * 320002).status_code == 413
    assert not heard
    out = c.put(path, headers=headers, content=pcm)
    assert out.status_code == 200, out.text
    updated = out.json()
    assert updated["projection"]["title"] == "Ocean Blue"
    assert updated["projection"]["stage"] == "review"
    assert "confirm_save" not in updated["projection"]["actions"]
    assert heard == [3200]
    assert c.put(path, headers=headers, content=pcm).status_code == 409
    assert c.get(f"/api/station/tag/{UID}", headers=a).json()["known"] is False
    new_path = "/api/station/p4/v1/speech/" + updated["projection"]["request_id"]
    headers["X-Revision"] = str(updated["revision"])
    def revoke_during_recognition(data):
        device, _ = pairing.authorize(a["Authorization"].split()[1])
        assert pairing.revoke(device)
        return ("name", "Must not apply")
    monkeypatch.setattr(routes.stt, "correction", revoke_during_recognition)
    assert c.put(new_path, headers=headers, content=pcm).status_code == 403
    assert _p4_poll(c, a, updated).status_code == 401
