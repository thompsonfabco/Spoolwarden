"""A preset stays "installed" over a later build while its content is what the PC installed (files and PostgreSQL,
Bambu Studio and Orca Slicer)."""
import io
import json

import pytest
import test_builds as TB
import test_builds_orca as TBO
import test_generate as TG
import test_generate_orca as TGO
from test_builds import env  # noqa: F401  (the fixture)
from test_builds_orca import orca_cfg  # noqa: F401  (the fixture)

from spoolwarden.profiles import builds, generate as G

from moved_store_fixtures import moved_pg  # noqa: F401

TREES = ["base", G.ORCA]  # what a PC with both slicers reports
# per slicer: the preset the owner edits, another one, the key and its in-app value
EDITS = {"base": (TG.sunlu(TG.H2D, "0.4"), TG.sunlu(TG.H2D, "0.6"), "filament_flow_ratio", "0.91"),
         G.ORCA: (TGO.sv08("0.4"), TGO.sv08("1.0"), "nozzle_temperature", "199")}


@pytest.fixture(params=["files", "postgres"])
def hub(request):
    """The owner's inventory with both slicers synced, on either store (the database is set up first)."""
    if request.param == "postgres":
        request.getfixturevalue("moved_pg")
    sm = request.getfixturevalue("orca_cfg")
    TB.synced(sm)
    TBO.orca_synced()
    return sm


def build(sm, n: int) -> str:
    TB.tick()
    result = builds.run_build(sm, now=TG.NOW + n)
    assert result["ok"] is True, result
    return result["stamp"]


def preset(stamp: str, tree: str, name: str) -> dict:
    return json.loads((builds._build_folder(stamp) / tree / f"{name}.json").read_text(encoding="utf-8"))


def upload(stamp: str, device: str = "a", edit: dict | None = None):
    """The PC's live folders, holding build `stamp` with `edit` ({preset name: {key: value}}) typed in the app."""
    for kind, tree, prefix, user in (("live", "base", "base/", "1"), ("orca_live", G.ORCA, "", TBO.OUSER)):
        files = {}
        for path in sorted((builds._build_folder(stamp) / tree).iterdir()):
            data = path.read_bytes()
            if path.suffix == ".json" and edit and path.stem in edit:
                data = json.dumps({**json.loads(data), **edit[path.stem]}).encode()
            files[prefix + path.name] = data
        TB.tick()
        builds.store_upload(kind, io.BytesIO(TB.zip_of(files)), device_id=device, user_id=user)


def states(tree: str) -> dict[str, str]:
    target = G.BAMBU_STUDIO if tree == "base" else G.ORCA
    return {row["name"]: row["state"] for row in builds.preset_lineage(target)["presets"]}


def install(stamp: str, written: dict | None = None, device: str = "a"):
    TB.tick()
    builds.record_installed(stamp, device, TREES, written)


def typed(tree: str) -> dict:
    name, _, key, value = EDITS[tree]
    cfg = preset(builds.current()["stamp"], tree, name)
    return {name: {key: [value] * len(cfg.get(key, [value]))}}    # Orca leaves out what its parent says


def test_unchanged_presets_stay_installed_and_changed_ones_do_not(hub):
    b1 = build(hub, 0)
    install(b1)
    upload(b1)
    build(hub, 1)
    for tree in TREES:
        assert set(states(tree).values()) == {"installed"}, tree

    edit = {**typed("base"), **typed(G.ORCA)}
    upload(b1, edit=edit)
    b3 = build(hub, 2)
    for tree in TREES:
        name, other = EDITS[tree][:2]
        assert states(tree)[name] == "unconfirmed" and states(tree)[other] == "installed", tree

    install(b3, {"base": [], "orca": []})               # the PC kept what it has: nothing new is proven
    for tree in TREES:
        name, other = EDITS[tree][:2]
        assert states(tree)[name] == "unconfirmed" and states(tree)[other] == "installed", tree

    upload(b3, edit=edit)
    hub.filaments = [dict(f, density=1.31) for f in TB.SUNLU]
    b4 = build(hub, 3)
    for tree in TREES:
        assert set(states(tree).values()) == {"unconfirmed"}, tree      # the same names, other content

    install(b4, {"base": [EDITS["base"][0]], "orca": []})
    assert states("base")[EDITS["base"][0]] == "installed"
    assert states("base")[EDITS["base"][1]] == "unconfirmed"
    assert set(states(G.ORCA).values()) == {"unconfirmed"}


def test_a_record_from_before_the_update_keeps_its_presets_installed(hub):
    b1 = build(hub, 0)
    install(b1)
    old = {k: v for k, v in builds._state_obj(builds._dir() / "installed.json").items() if not k.endswith("hashes")}
    builds._write_json(builds._dir() / "installed.json", old)
    upload(b1)
    b2 = build(hub, 1)
    for tree in TREES:
        assert set(states(tree).values()) == {"installed"}, tree
    install(b2, {"base": [], "orca": []})               # the first report after the update keeps them
    upload(b2)
    build(hub, 2)
    for tree in TREES:
        assert set(states(tree).values()) == {"installed"}, tree


@pytest.mark.parametrize("upload_first", [False, True], ids=["report-first", "upload-first"])
def test_a_new_pc_reporting_an_older_build_keeps_the_owners_edits(hub, upload_first):
    b1 = build(hub, 0)
    install(b1)
    upload(b1)
    name, gone = EDITS["base"][0], {tree: EDITS[tree][0] for tree in TREES}
    note = "dry 8 h first"
    notes = preset(b1, "base", name)["filament_notes"].replace("Inventory filament ids", f"{note}\nInventory filament ids")
    edit = {**typed("base"), **typed(G.ORCA)}
    edit[name]["filament_notes"] = notes
    upload(b1, edit=edit)
    b2 = build(hub, 1)
    install(b2)
    upload(b2)

    def kept_in(stamp: str):
        manifest = builds.manifest(stamp)
        for tree, record in (("base", "inapp"), (G.ORCA, "orca_inapp")):
            key = EDITS[tree][2]
            assert manifest[record][gone[tree]][key] == edit[gone[tree]][key], (tree, manifest[record])
            assert preset(stamp, tree, gone[tree])[key] == edit[gone[tree]][key], tree
        assert note in preset(stamp, "base", name)["filament_notes"]

    def new_pc(device: str):
        """A new device id (the same PC paired again) that has the presets of the older build `b1`."""
        TB.pair(device)
        if upload_first:
            upload(b1, device)
        install(b1, device=device)
        upload(b1, device)

    new_pc("b")
    kept_in(build(hub, 2))
    new_pc("c")                                          # changed again before the edits' build went in
    b4 = build(hub, 3)
    kept_in(b4)
    install(b4, device="c")
    assert builds._owner_edits() is None                 # that build's record carries them from here on
    upload(b4, "c")
    kept_in(build(hub, 4))
