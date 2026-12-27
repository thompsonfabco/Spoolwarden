"""Orca Slicer 2.5's packed Bambu presets (system/BBL.opc): the reader, which form wins, and the sync."""
import io
import json
import random
import struct
import zipfile

import pytest

import orca_fixture as F
from sw_sync import __main__ as cli, orca_opc, studio, sync, sync_slicers, zips
from sw_sync.store import data_dirs
from sw_sync.treehash import tree_hash
from test_sync import T0, FakeClient

V = F.VEC                                             # an option type that is a list
PACKED = F.vendor_opc(F.as_presets(F.BBL_SYSTEM))   # the fixture's folder, as Orca 2.5 packs it
NAN = float("nan")                                    # an unset number in the pack
NIL = 2147483647                                      # an unset whole number
# option -> (type, value in the pack, value in Orca's JSON)
TYPES = {
    "a_float": (1, 1.1, "1.1"), "a_int": (2, -3, "-3"), "a_text": (3, "x \u00e4", "x \u00e4"),
    "a_percent": (4, 50.0, "50%"), "a_either": (5, (0.4, 1), "0.4%"), "a_point": (6, (1.0, 2.5), "1x2.5"),
    "a_point3": (7, (1.0, 2.0, 3.0), "1x2x3"), "a_bool": (8, 1, "1"), "a_enum": (9, "nvtBrass", "nvtBrass"),
    "floats": (1 | V, [0.98, NAN], ["0.98", "nil"]), "ints": (2 | V, [220, NIL], ["220", "nil"]),
    "texts": (3 | V, ["PLA", ""], ["PLA", ""]), "percents": (4 | V, [10.0, NAN], ["10%", "nil"]),
    "eithers": (5 | V, [(2.0, 0), (3.0, 1), (NAN, 1)], ["2", "3%", "nil"]),
    "points": (6 | V, [(0.0, 0.0), (200.0, 0.0)], ["0x0", "200x0"]), "bools": (8 | V, [0, 1, 255], ["0", "1", "nil"]),
    "enums": (9 | V, ["nvtHardenedSteel", 7], ["nvtHardenedSteel", "7"]),
    "shapes": (10 | V, [[(1.0, 1.0)], []], [["1x1"], []]), "lists": (11 | V, [[1, 2], []], [[1, 2], []]),
}


def _zip(orca, **kw) -> dict:
    data, h = zips.orca_system(orca, **kw)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return {n: json.loads(zf.read(n)) for n in zf.namelist()}


def test_every_option_type_and_the_fields():
    full = F.preset("All @BBL H2D", options={k: (t, v) for k, (t, v, _w) in TYPES.items()}, inherits="Base",
                    includes=["tpl a", "tpl b"], description="d", instantiation="true", setting_id="S",
                    filament_id="F", renamed_from=["Old", "Older"])
    version, [got] = orca_opc.read_vendor(F.vendor_opc([full]), "BBL")
    assert version == "2.8.0.16"
    assert got["config"] == {k: want for k, (_t, _v, want) in TYPES.items()}
    j = orca_opc.as_json(got)
    assert {k: j[k] for k in j if k not in TYPES} == {
        "type": "filament", "from": "system", "name": "All @BBL H2D", "inherits": "Base",
        "include": ["tpl a", "tpl b"], "description": "d", "instantiation": "true", "setting_id": "S",
        "filament_id": "F", "renamed_from": "Old;Older"}


def test_the_pack_gives_the_presets_the_folder_gives(tmp_path):
    folder = F.make(tmp_path / "old")
    packed = F.make(tmp_path / "new", pack=PACKED)
    assert not packed.system_bbl.exists()
    assert _zip(packed) == _zip(folder)
    data, h = zips.orca_system(packed)
    zipfile.ZipFile(io.BytesIO(data)).extractall(tmp_path / "hub")
    assert h == tree_hash(tmp_path / "hub")


@pytest.mark.parametrize("pack,json_version,from_pack", [
    (False, None, False),           # no pack: the folder
    (True, None, True),             # no BBL.json: the pack
    (True, "02.08.00.16", True),    # the same version
    (True, "2.8.0.15", True),       # an older folder
    (True, "02.09.00.00", False),   # a newer folder: Orca uses it
])
def test_which_form_wins(tmp_path, pack, json_version, from_pack):
    orca = F.make(tmp_path, pack=F.vendor_opc([F.preset("Packed PLA")]) if pack else None, system=F.BBL_SYSTEM)
    if json_version:
        (orca.root / "system" / "BBL.json").write_text(json.dumps({"version": json_version}), encoding="utf-8")
    assert ("BBL/filament/Packed PLA.json" in _zip(orca)) is from_pack
    assert ("BBL/filament/Bambu PLA Basic @base.json" in _zip(orca)) is not from_pack


def test_names_the_hub_does_not_take_are_left_out(tmp_path):
    bad = ["filament/../../x.json", "/abs.json", "machine/m.json", "filament/a.txt", "filament/a:b.json",
           "filament\\b.json", "filament/OK.json"]
    presets = [F.preset("ok", "filament/ok.json")] + [F.preset(f"p{i}", sub) for i, sub in enumerate(bad)]
    orca = F.make(tmp_path, pack=F.vendor_opc(presets))
    info = {}
    assert list(_zip(orca, info=info)) == ["BBL/filament/ok.json"]
    assert info["left_out"] == bad


def test_the_fingerprint_follows_the_pack_the_json_and_the_reader(tmp_path, monkeypatch):
    orca = F.make(tmp_path, pack=PACKED)
    seen = {sync_slicers.orca_system_fingerprint(orca)}
    orca.system_opc.write_bytes(F.vendor_opc([F.preset("Other")]))
    seen.add(sync_slicers.orca_system_fingerprint(orca))
    (orca.root / "system" / "BBL.json").write_text('{"version": "9"}', encoding="utf-8")
    seen.add(sync_slicers.orca_system_fingerprint(orca))
    monkeypatch.setattr(orca_opc, "READER", orca_opc.READER + 1)
    seen.add(sync_slicers.orca_system_fingerprint(orca))
    assert len(seen) == 4


BODY = PACKED[20:]                                    # what the header of PACKED covers


@pytest.mark.parametrize("data,why", [
    (b"", "not a packed"), (PACKED[:len(PACKED) // 2], "size"), (PACKED[:-1] + b"\1", "checksum"),
    (F.seal(BODY, version=3), "newer than Slicer Sync knows"), (F.seal(BODY, version=1), "does not read"),
    (F.seal(struct.pack("<I", 3) + BODY[4:]), "newer than"), (F.vendor_opc([], vendor="XYZ"), "not BBL's"),
    (F.seal(BODY[:len(BODY) // 2]), ""), (F.seal(random.Random(1).randbytes(200_000)), ""),
    (F.vendor_opc([F.preset("x", options={"k" * 201: (3, "v")})]), "option names"),
    (F.vendor_opc([F.preset("x", options={"a": (9, 1)})]).replace(b"ZCRO", b"ZCRX"), "not a packed"),
], ids=["empty", "cut", "one byte", "version 3", "version 1", "body version", "other vendor", "half", "random",
        "long name", "magic"])
def test_damaged_packs_are_refused(data, why):
    with pytest.raises(orca_opc.OpcError, match=why):
        orca_opc.read_vendor(data, "BBL")


def test_a_count_beyond_the_file_and_the_size_limits(monkeypatch):
    keys = struct.pack("<I", 2) + F._s("BBL") + F._s("1")
    with pytest.raises(orca_opc.OpcError, match="more than the file holds"):
        orca_opc.read_vendor(F.seal(keys + b"\xff" * 8), "BBL")
    monkeypatch.setattr(orca_opc, "MAX_PACK", len(PACKED) - 1)
    with pytest.raises(orca_opc.OpcError, match="is over"):
        orca_opc.read_vendor(PACKED, "BBL")
    monkeypatch.undo()
    monkeypatch.setattr(orca_opc, "MAX_DECODED", 1000)
    with pytest.raises(orca_opc.OpcError, match="presets are over"):
        orca_opc.read_vendor(PACKED, "BBL")


def test_changed_bytes_are_read_or_refused_never_anything_else():
    rnd = random.Random(7)
    whole = F.vendor_opc([F.preset("All", options={k: (t, v) for k, (t, v, _w) in TYPES.items()})])[20:]
    for _ in range(3000):
        body = bytearray(whole)
        for _ in range(rnd.choice((1, 3, 30))):
            body[rnd.randrange(len(body))] = rnd.randrange(256)
        try:
            orca_opc.read_vendor(F.seal(bytes(body)), "BBL")
        except orca_opc.OpcError:
            pass


def test_discovery_finds_the_pack_in_the_system_folder_only(tmp_path):
    appdata = tmp_path / "appdata"
    orca = F.make(appdata, install=tmp_path / "pf" / "OrcaSlicer")
    (orca.install / "resources" / "profiles").mkdir(parents=True)
    (orca.install / "resources" / "profiles" / "BBL.opc").write_bytes(PACKED)

    def locate():
        return studio.locate_orca(appdata, {"orca_install": str(orca.install)}, program_files=(),
                                  registry=lambda: [])
    assert locate().system_opc is None
    F.make(appdata, pack=PACKED)
    assert locate().system_opc == appdata / "OrcaSlicer" / "system" / "BBL.opc"


# --- the sync -------------------------------------------------------------------------------------

class Hub(FakeClient):
    def rebuild(self, live_hash, orca_live_hash=None):
        return super().rebuild(live_hash)

def _pc(tmp_path, pack):
    orca = F.make(tmp_path / "appdata", pack=pack, install=tmp_path / "pf" / "OrcaSlicer",
                  opc=F.opc_blob(F.LIBRARY))
    dirs = data_dirs(tmp_path / "local")
    dirs.ensure()
    hub = Hub({"owner": "dev1", "you": "dev1", "user_id": None, "live_hash": None, "system_hash": None,
                      "orca_live_hash": None, "orca_system_hash": None, "orca_target": True, "build": None,
                      "installed": None})

    def run(at):
        sync.run_once(hub, None, dirs, running=lambda: False, now=at, orca=orca, orca_running=lambda: False)
        return [c[1] for c in hub.calls if c[0] == "upload"]
    return orca, dirs, hub, run


def _log(dirs):
    return dirs.log_file.read_text(encoding="utf-8")


def test_the_pack_is_sent_once_and_again_by_a_newer_reader(tmp_path, monkeypatch):
    orca, _dirs, hub, run = _pc(tmp_path, PACKED)
    assert run(T0).count("orca_system") == 1
    assert "BBL/filament/Bambu PLA Basic @base.json" in hub.uploaded["orca_system"]
    reads = []
    real = orca_opc.read_vendor
    monkeypatch.setattr(orca_opc, "read_vendor", lambda *a: reads.append(1) or real(*a))
    assert run(T0 + 60).count("orca_system") == 1 and not reads
    monkeypatch.setattr(orca_opc, "READER", orca_opc.READER + 1)
    run(T0 + 120)
    assert reads


def test_an_unreadable_pack_and_a_hub_without_presets_gets_the_library_list(tmp_path):
    orca, dirs, hub, run = _pc(tmp_path, F.seal(BODY, version=3))
    sent = run(T0)
    assert sent.count("orca_system") == 1 and "orca_live" in sent
    assert hub.uploaded["orca_system"] == [zips.LIBRARY_INDEX]
    assert "update Slicer Sync" in _log(dirs)
    assert run(T0 + 60).count("orca_system") == 1
    assert cli._orca_bambu(orca).startswith("not sent: BBL.opc cannot be read")


def test_an_unreadable_pack_is_not_sent_to_a_hub_that_still_stores_presets_of_an_earlier_pc(tmp_path):
    """A PC paired again: the Hub has no sync PC, so it gives no hash, but says it holds presets."""
    _orca, _dirs, hub, run = _pc(tmp_path, F.seal(BODY, version=3))
    hub.st["orca_system_stored"] = True
    sent = run(T0)
    assert "orca_system" not in sent and "orca_live" in sent


def test_an_unreadable_pack_is_not_sent_to_an_older_hub_that_shows_its_hash_without_a_sync_pc(tmp_path):
    """A 0.8.2 Hub has no `orca_system_stored`: the hash it still sends says it holds presets."""
    _orca, _dirs, hub, run = _pc(tmp_path, F.seal(BODY, version=3))
    hub.st.update(owner=None, orca_system_hash="a" * 64)
    sent = run(T0)
    assert "orca_system" not in sent and "orca_live" in sent


def test_an_unreadable_pack_keeps_the_hubs_presets_until_it_changes(tmp_path, monkeypatch):
    orca, dirs, hub, run = _pc(tmp_path, PACKED)
    run(T0)
    good = hub.st["orca_system_hash"]
    orca.system_opc.write_bytes(PACKED[:-5])
    (orca.user_filament / "New.json").write_text("{}", encoding="utf-8")
    sent = run(T0 + 60)
    assert sent.count("orca_system") == 1 and sent.count("orca_live") == 2
    assert hub.st["orca_system_hash"] == good
    reads = []
    real = orca_opc.read_vendor
    monkeypatch.setattr(orca_opc, "read_vendor", lambda *a: reads.append(1) or real(*a))
    run(T0 + 120)
    assert not reads and _log(dirs).count("Bambu presets not uploaded") == 1
    orca.system_opc.write_bytes(F.vendor_opc([F.preset("New PLA")]))
    assert run(T0 + 180).count("orca_system") == 2


def test_left_out_names_of_the_pack_are_listed(tmp_path):
    _orca, dirs, _hub, run = _pc(tmp_path, F.vendor_opc([F.preset("a", "filament/a:b.json"), F.preset("b")]))
    run(T0)
    assert "filament/a:b.json" in _log(dirs)


@pytest.mark.parametrize("where", ["pack", "BBL.json"])
def test_a_version_of_thousands_of_digits_does_not_end_the_run(tmp_path, where):
    huge = "1" * 5000
    orca, _dirs, _hub, run = _pc(tmp_path, F.vendor_opc([F.preset("a")], version=huge) if where == "pack" else PACKED)
    if where == "BBL.json":
        (orca.root / "system" / "BBL.json").write_text(json.dumps({"version": huge}), encoding="utf-8")
    sent = run(T0)
    assert "orca_live" in sent and "orca_system" in sent
    assert cli._orca_bambu(orca).endswith(huge if where == "pack" else "from BBL.opc 2.8.0.16")


@pytest.mark.parametrize("limit", ["per file", "count"])
def test_a_pack_over_an_upload_limit_is_treated_as_unreadable(tmp_path, monkeypatch, limit):
    text = "x" * (zips.MAX_FILE if limit == "per file" else 1)
    if limit == "count":
        monkeypatch.setattr(zips, "MAX_ENTRIES", 3)
    presets = [F.preset(n, options={"a": (3, text)}) for n in ("a", "b", "c")]
    orca, dirs, hub, run = _pc(tmp_path, F.vendor_opc(presets))
    sent = run(T0)
    assert "orca_live" in sent and hub.uploaded["orca_system"] == [zips.LIBRARY_INDEX]
    assert "upload limits" in _log(dirs)
    assert cli._orca_bambu(orca).startswith("not sent: ")


def test_status_says_where_the_bambu_presets_come_from(tmp_path):
    assert cli._orca_bambu(F.make(tmp_path / "a", pack=PACKED)) == "3 from BBL.opc 2.8.0.16"
    assert cli._orca_bambu(F.make(tmp_path / "b")).startswith("3 from the folder ")
    assert cli._orca_bambu(F.make(tmp_path / "c", system={})).startswith("none")
